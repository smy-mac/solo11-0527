"""Takeover adjudication for a replacement balance curve on an unfinished motion order.

Every request goes through the public ``ledger.submit`` entry point (the same path the
CLI and the transaction replay use), so the assertions cover live requests, fact
deduplication, request idempotency and audit replay together.
"""
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from basculebook.audit import audit
from basculebook.demo import BALANCE, Fixture
from basculebook.ledger import connect, initialize, query, submit

CANDIDATE_A = [[0, 1100], [20000, 950], [30000, 900], [40000, 700], [80000, 400]]
CANDIDATE_DRIVE_FAIL = [[0, 1100], [20000, 950], [30000, 1400], [40000, 700], [80000, 400]]
CANDIDATE_HOLD_FAIL = [[0, 1100], [20000, 1250], [30000, 900], [40000, 700], [80000, 400]]


class TakeoverTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(tmp) / 'takeover.sqlite'
        self.db = self.enterContext(closing(connect(self.path)))
        initialize(self.db)
        self.f = Fixture(self.db)
        self.serial = 0

    # -- helpers -----------------------------------------------------------

    def post(self, op, at, code='OK', **data):
        self.serial += 1
        key = f'take-{self.serial:03d}'
        req = dict(request_id=key, op=op, at=at, expected_versions=data.pop('expected', {}),
                   data=data, source_id='duty-log', receipt_id=key)
        result = submit(self.db, 'mechanical', 'execute', req)
        self.assertEqual(result['code'], code, result.get('details'))
        return req, result

    def resend(self, req, code='OK', **changes):
        copy = dict(req, **changes)
        result = submit(self.db, 'mechanical', 'execute', copy)
        self.assertEqual(result['code'], code, result.get('details'))
        return result

    def configure(self, up=1500, down=None, brake=1300):
        self.f.send('mechanical', 'configure', 'register', low=0, high=80000, nodes=BALANCE,
                    leaf_mass=10000, counterweight=6000, friction=200,
                    motors={'up': dict(torque=up, power=200),
                            'down': dict(torque=down if down is not None else up, power=200)},
                    brake=brake)

    def order_with_one_booked_segment(self):
        """Opening, road closure evidence, order and one completed, booked segment."""
        self.f.opening('mechanical', 0)
        self.configure()
        self.f.send('mechanical', 'order', id='lift', target=40000)
        first = self.f.shape('lift', 0, 20000)
        self.f.send('mechanical', 'plan', **first)
        self.f.send('mechanical', 'segment', at=10, energy=2000, **first)
        self.f.send('mechanical', 'stop', angle=20000, generation=0)
        self.f.send('mechanical', 'brake', angle=20000, generation=0)
        self.f.send('mechanical', 'maintenance', generation=0)
        return first

    def install(self, nodes, generation=0, **data):
        return self.f.send('mechanical', 'install', generation=generation, nodes=nodes,
                           counterweight=data.get('counterweight', '5700.5'),
                           leaf_mass=data.get('leaf_mass', '10000.25'))

    def view(self, name, seq=None):
        return query(self.db, name, seq=seq)['objects'][name]

    def history(self, code):
        return [event for event in query(self.db)['history'] if event['code'] == code]

    def reopen(self):
        self.db.close()
        self.db = self.enterContext(closing(connect(self.path)))
        self.f.db = self.db

    # -- chain A: candidate verified, next segment runs on the new table ---

    def test_successful_takeover_takes_effect_on_next_segment_only(self):
        self.order_with_one_booked_segment()
        self.install(CANDIDATE_A)

        # The replacement is a candidate only: the active table and old segment stay live.
        leaf = self.view('bridge_leaves/bridge')
        self.assertEqual(leaf['table'], '1')
        self.assertEqual(leaf['candidate'], '2')
        self.assertEqual(leaf['takeover']['status'], 'pending')
        self.assertEqual(self.view('balance_tables/1')['status'], 'active')
        candidate = self.view('balance_tables/2')
        self.assertEqual(candidate['status'], 'candidate')
        self.assertEqual(candidate['replaces'], '1')
        self.assertEqual(candidate['counterweight'], {'numerator': 11401, 'denominator': 2})
        self.assertEqual(candidate['leaf_mass'], {'numerator': 40001, 'denominator': 4})
        self.assertEqual(candidate['nodes'], [[a, {'numerator': int(v), 'denominator': 1}]
                                              for a, v in CANDIDATE_A])
        # The install-time holding preview is already queryable on the candidate curve.
        self.assertEqual(leaf['takeover']['holding_preview']['demand'],
                         {'numerator': 950, 'denominator': 1})

        order = self.view('motion_orders/lift')
        self.assertEqual(order['next_segment'], 2)
        self.assertIsNone(order['plan'])

        sh = self.f.shape('lift', 20000, 40000, segment=2)
        stale_leaf = self.view('bridge_leaves/bridge')['version']
        stale_candidate = self.view('balance_tables/2')['version']
        plan_req, plan_res = self.post('plan', 10, **sh)
        self.assertLessEqual({'balance_tables/1', 'balance_tables/2',
                              'bridge_leaves/bridge', 'motion_orders/lift'},
                             set(plan_res['affected']))

        # Takeover state and versions after verification.
        leaf = self.view('bridge_leaves/bridge')
        self.assertEqual(leaf['table'], '2')
        self.assertIsNone(leaf.get('candidate'))
        self.assertEqual(leaf['takeover']['status'], 'verified')
        self.assertEqual(leaf['takeover']['order'], 'lift')
        self.assertTrue(leaf['takeover']['drive']['ok'])
        self.assertTrue(leaf['takeover']['holding']['ok'])
        self.assertEqual(self.view('balance_tables/1')['status'], 'superseded')
        self.assertEqual(self.view('balance_tables/1')['replaced_by'], '2')
        self.assertEqual(self.view('balance_tables/2')['status'], 'active')

        plan = self.view('motion_orders/lift')['plan']
        self.assertEqual(plan['table'], '2')
        self.assertEqual(plan['table_version'], 2)
        self.assertEqual(plan['leaf_version'], leaf['version'])
        # Peak residual 950 at 20000 plus friction 200, recomputed on the candidate.
        self.assertEqual(plan['torque'], {'numerator': 1150, 'denominator': 1})

        # A resend pinned to the pre-takeover versions gets a stable stale result while
        # the order is still waiting on segment two.
        stale = self.resend(plan_req, 'VERSION_CONFLICT', request_id='take-stale-1',
                            receipt_id='take-stale-1',
                            expected_versions={'bridge_leaves/bridge': stale_leaf})
        self.assertEqual(stale['details']['entity'], 'bridge_leaves/bridge')
        self.assertEqual(stale['details']['expected'], stale_leaf)
        self.assertEqual(stale['details']['actual'], leaf['version'])
        again = self.resend(plan_req, 'VERSION_CONFLICT', request_id='take-stale-2',
                            receipt_id='take-stale-2',
                            expected_versions={'balance_tables/2': stale_candidate})
        self.assertEqual(again['details']['actual'], 2)
        self.assertEqual(again['details']['expected'], stale_candidate)

        # Booked segment one was never rewritten: it still cites table 1 as recorded.
        seg1 = self.view('motion_segments/lift:1')
        self.assertEqual(seg1['table'], '1')
        self.assertEqual(seg1['table_version'], 1)
        self.assertEqual(seg1['torque'], {'numerator': 1400, 'denominator': 1})
        self.assertEqual(seg1['energy'], {'numerator': 2000, 'denominator': 1})

        seg_req, seg_res = self.post('segment', 20, energy=2000, **sh)
        seg2 = self.view('motion_segments/lift:2')
        self.assertEqual(seg2['table'], '2')
        self.assertEqual(seg2['table_version'], 2)
        self.assertEqual(seg2['leaf_version'], leaf['version'])
        self.assertEqual(seg2['torque'], plan['torque'])
        self.assertEqual(seg2['average_power'], {'numerator': 200, 'denominator': 1})
        # Cumulative energy of the original order is preserved.
        self.assertEqual(self.view('mechanical_evidence/bridge')['energy'],
                         {'numerator': 4000, 'denominator': 1})
        self.assertEqual(self.view('motion_orders/lift')['next_segment'], 3)

        # Reopen the database and replay the same plan and segment: no second advance.
        self.reopen()
        self.assertEqual(self.resend(plan_req), plan_res)
        self.assertEqual(self.resend(seg_req), seg_res)
        order = query(self.db, 'motion_orders/lift')['objects']['motion_orders/lift']
        self.assertEqual(order['next_segment'], 3)
        self.assertIsNone(order['plan'])
        self.assertEqual(query(self.db, 'mechanical_evidence/bridge')
                         ['objects']['mechanical_evidence/bridge']['energy'],
                         {'numerator': 4000, 'denominator': 1})
        # The same fact under a new receipt cannot advance the order either.
        self.resend(seg_req, 'FACT_CONFLICT', request_id='take-dup-segment',
                    receipt_id='take-dup-segment')
        self.assertEqual(query(self.db, 'motion_orders/lift')
                         ['objects']['motion_orders/lift']['next_segment'], 3)
        self.assertEqual(audit(self.db)['code'], 'OK')

    def test_candidate_must_cover_full_stop_range_and_keeps_everything_else_intact(self):
        self.order_with_one_booked_segment()
        before = query(self.db)
        with self.assertRaises(ValueError):
            self.f.send('mechanical', 'install', generation=0,
                        nodes=[[0, 1100], [20000, 950], [40000, 700]],
                        counterweight=5700, leaf_mass=10000)
        self.assertEqual(query(self.db), before)
        self.assertNotIn('balance_tables/2', query(self.db, 'balance_tables')['objects'])
        self.install(CANDIDATE_A)
        self.assertEqual(self.view('balance_tables/2')['status'], 'candidate')

    def test_rejected_candidate_can_be_retired_by_a_second_release(self):
        self.order_with_one_booked_segment()
        self.install(CANDIDATE_DRIVE_FAIL)
        sh = self.f.shape('lift', 20000, 40000, segment=2)
        self.post('plan', 10, 'TAKEOVER_DRIVE_TORQUE', **sh)

        # A new maintenance window and a second release (new action_no) retires the first.
        self.f.send('mechanical', 'maintenance', generation=0)
        self.f.send('mechanical', 'install', generation=0, action_no=2, nodes=CANDIDATE_A,
                    counterweight='5700.5', leaf_mass='10000.25')
        tables = query(self.db, 'balance_tables')['objects']
        self.assertEqual(tables['balance_tables/1']['status'], 'active')
        self.assertEqual(tables['balance_tables/2']['status'], 'superseded')
        self.assertEqual(tables['balance_tables/2']['replaced_by'], '3')
        self.assertEqual(tables['balance_tables/3']['status'], 'candidate')
        leaf = self.view('bridge_leaves/bridge')
        self.assertEqual(leaf['table'], '1')
        self.assertEqual(leaf['candidate'], '3')
        self.assertEqual(leaf['takeover']['status'], 'pending')

        # The order never advanced and the fresh candidate can now take over segment two.
        self.assertEqual(self.view('motion_orders/lift')['next_segment'], 2)
        self.post('plan', 10, **sh)
        self.assertEqual(self.view('bridge_leaves/bridge')['table'], '3')
        self.assertEqual(self.view('balance_tables/3')['status'], 'active')
        self.post('segment', 20, energy=2000, **sh)
        self.assertEqual(audit(self.db)['code'], 'OK')

    # -- chain B: internal calibration node exceeds the directional motor ---

    def test_internal_node_drive_shortfall_rejects_plan_but_keeps_order_pending(self):
        self.order_with_one_booked_segment()
        self.install(CANDIDATE_DRIVE_FAIL)
        sh = self.f.shape('lift', 20000, 40000, segment=2)
        req, result = self.post('plan', 10, 'TAKEOVER_DRIVE_TORQUE', **sh)

        adjudication = result['details']['takeover']
        self.assertFalse(adjudication['drive']['ok'])
        self.assertTrue(adjudication['holding']['ok'])
        # 1400 residual at the internal 30000 node + 200 friction > 1500 motor torque.
        self.assertEqual(adjudication['drive']['demand'], {'numerator': 1600, 'denominator': 1})
        self.assertEqual(adjudication['drive']['capacity'], {'numerator': 1500, 'denominator': 1})
        self.assertEqual(adjudication['holding']['demand'], {'numerator': 950, 'denominator': 1})
        self.assertEqual(adjudication['holding']['capacity'], {'numerator': 1300, 'denominator': 1})

        # Rejection is durable and queryable in the history, and the order cannot proceed.
        self.assertEqual(len(self.history('TAKEOVER_DRIVE_TORQUE')), 1)
        leaf = self.view('bridge_leaves/bridge')
        self.assertEqual(leaf['table'], '1')
        self.assertEqual(leaf['candidate'], '2')
        self.assertEqual(self.view('balance_tables/2')['status'], 'candidate')
        order = self.view('motion_orders/lift')
        self.assertEqual(order['next_segment'], 2)
        self.assertIsNone(order['plan'])
        self.assertEqual(order['status'], 'active')
        self.assertEqual(self.view('mechanical_evidence/bridge')['energy'],
                         {'numerator': 2000, 'denominator': 1})

        # The same request replayed returns the stable rejection without any new event effect.
        self.assertEqual(self.resend(req, 'TAKEOVER_DRIVE_TORQUE'), result)
        self.assertEqual(len(self.history('TAKEOVER_DRIVE_TORQUE')), 1)

        # After the motor is upgraded the same next segment can be adjudicated again.
        self.f.send('mechanical', 'repair', generation=0, brake=1300,
                    motors={'up': dict(torque=1700, power=200),
                            'down': dict(torque=1700, power=200)})
        self.f.send('mechanical', 'brake', angle=20000, generation=0, action_no=2)
        self.post('plan', 10, **sh)
        self.assertEqual(self.view('bridge_leaves/bridge')['table'], '2')
        self.assertEqual(self.view('balance_tables/2')['status'], 'active')
        self.post('segment', 20, energy=2000, **sh)
        self.assertEqual(self.view('mechanical_evidence/bridge')['energy'],
                         {'numerator': 4000, 'denominator': 1})
        self.assertEqual(audit(self.db)['code'], 'OK')

    # -- chain C: drive is sufficient but brake holding at the parked angle fails ---

    def test_holding_shortfall_is_distinct_from_drive_shortfall(self):
        self.configure(brake=1100)
        self.f.opening('mechanical', 0)
        self.f.send('mechanical', 'order', id='lift', target=40000)
        first = self.f.shape('lift', 0, 20000)
        self.f.send('mechanical', 'plan', **first)
        self.f.send('mechanical', 'segment', at=10, energy=2000, **first)
        self.f.send('mechanical', 'stop', angle=20000, generation=0)
        self.f.send('mechanical', 'brake', angle=20000, generation=0)
        self.f.send('mechanical', 'maintenance', generation=0)
        self.install(CANDIDATE_HOLD_FAIL)

        sh = self.f.shape('lift', 20000, 40000, segment=2)
        _, result = self.post('plan', 10, 'TAKEOVER_HOLDING', **sh)
        adjudication = result['details']['takeover']
        self.assertTrue(adjudication['drive']['ok'])
        self.assertFalse(adjudication['holding']['ok'])
        # Drive peak 1450 fits the 1500 motor, but the 1250 residual exceeds the 1100 brake.
        self.assertEqual(adjudication['drive']['demand'], {'numerator': 1450, 'denominator': 1})
        self.assertEqual(adjudication['holding']['demand'], {'numerator': 1250, 'denominator': 1})
        self.assertEqual(adjudication['holding']['capacity'], {'numerator': 1100, 'denominator': 1})
        self.assertEqual(len(self.history('TAKEOVER_DRIVE_TORQUE')), 0)
        self.assertEqual(self.view('bridge_leaves/bridge')['table'], '1')
        self.assertEqual(self.view('motion_orders/lift')['next_segment'], 2)

        # A stronger brake turns the same candidate into a verified takeover.
        self.f.send('mechanical', 'repair', generation=0, brake=1300)
        self.f.send('mechanical', 'brake', angle=20000, generation=0, action_no=2)
        self.post('plan', 10, **sh)
        self.assertEqual(self.view('bridge_leaves/bridge')['table'], '2')
        self.post('segment', 20, energy=2000, **sh)
        self.assertEqual(audit(self.db)['code'], 'OK')

    # -- chain D: lowering order uses the down-direction motor capability ---

    def test_lowering_segment_adjudicates_the_down_direction_motor(self):
        self.f.opening('mechanical', 0)
        self.configure(up=1500, down=1000)
        self.f.send('mechanical', 'order', id='lift', target=40000)
        first = self.f.shape('lift', 0, 20000)
        self.f.send('mechanical', 'plan', **first)
        self.f.send('mechanical', 'segment', at=10, energy=2000, **first)
        self.f.send('mechanical', 'stop', angle=20000, generation=0)
        self.f.send('mechanical', 'brake', angle=20000, generation=0)
        self.f.send('mechanical', 'revise', id='lift', target=0)
        self.f.send('mechanical', 'maintenance', generation=0)
        self.install(CANDIDATE_A)

        sh = self.f.shape('lift', 20000, 0, segment=2)
        self.assertEqual(sh['direction'], 'down')
        _, result = self.post('plan', 10, 'TAKEOVER_DRIVE_TORQUE', **sh)
        drive = result['details']['takeover']['drive']
        # Peak on the lowering segment is 1100 + 200 friction; the down motor caps at 1000.
        self.assertEqual(drive['capacity'], {'numerator': 1000, 'denominator': 1})
        self.assertEqual(drive['demand'], {'numerator': 1300, 'denominator': 1})

        self.f.send('mechanical', 'repair', generation=0, brake=1300,
                    motors={'up': dict(torque=1700, power=200),
                            'down': dict(torque=1700, power=200)})
        self.f.send('mechanical', 'brake', angle=20000, generation=0, action_no=2)
        self.post('plan', 10, **sh)
        self.assertEqual(self.view('motion_orders/lift')['plan']['direction'], 'down')
        self.assertEqual(self.view('motion_orders/lift')['plan']['table'], '2')
        self.post('segment', 20, energy=2000, **sh)
        self.assertEqual(audit(self.db)['code'], 'OK')

    # -- chain E: fault, booked segments and energy survive in history -----

    def test_fault_state_and_booked_segments_remain_readable_after_rejected_takeover(self):
        self.f.opening('mechanical', 0)
        self.configure()
        self.f.send('mechanical', 'order', id='lift', target=40000)
        first = self.f.shape('lift', 0, 20000)
        self.f.send('mechanical', 'plan', **first)
        self.f.send('mechanical', 'segment', at=10, energy=2000, **first)
        # A real fault interrupts the second segment and locks a new generation.
        broken = self.f.shape('lift', 20000, 30000, segment=2)
        self.f.send('mechanical', 'interrupt', at=20, energy=1800,
                    reason='drive dropped midspan', **broken)
        self.assertEqual(self.view('mechanical_evidence/bridge')['generation'], 1)
        self.f.send('mechanical', 'locate', generation=1, angle=30000)
        self.f.send('mechanical', 'repair', generation=1, brake=1300)
        self.f.send('mechanical', 'brake', angle=30000, generation=1)
        self.f.send('mechanical', 'maintenance', generation=1)
        install = self.install(CANDIDATE_DRIVE_FAIL, generation=1)

        # Historical projection at install time still carries both segments and the energy.
        at_install = query(self.db, seq=install['seq'])
        evidence = at_install['objects']['mechanical_evidence/bridge']
        self.assertEqual(evidence['energy'], {'numerator': 3800, 'denominator': 1})
        self.assertEqual(evidence['generation'], 1)
        seg1 = at_install['objects']['motion_segments/lift:1']
        seg2 = at_install['objects']['motion_segments/lift:2']
        self.assertEqual(seg1['table'], '1')
        self.assertFalse(seg1['interrupted'])
        self.assertEqual(seg2['energy'], {'numerator': 1800, 'denominator': 1})
        self.assertTrue(seg2['interrupted'])
        self.assertEqual(seg2['violation']['code'], 'STALE_MOTION_PLAN')

        sh = self.f.shape('lift', 30000, 40000, segment=3)
        _, rejection = self.post('plan', 20, 'TAKEOVER_DRIVE_TORQUE', **sh)
        rejected_seq = rejection['seq']

        # The rejected takeover adds no fact; the same projection is reproducible afterwards.
        later = query(self.db, seq=rejected_seq)
        self.assertEqual(later['objects']['motion_segments/lift:1'], seg1)
        self.assertEqual(later['objects']['motion_segments/lift:2'], seg2)
        self.assertEqual(later['objects']['mechanical_evidence/bridge']['energy'],
                         {'numerator': 3800, 'denominator': 1})
        order = later['objects']['motion_orders/lift']
        self.assertEqual(order['next_segment'], 3)
        self.assertEqual(order['status'], 'active')
        self.assertIsNone(order['plan'])
        self.assertEqual(later['objects']['balance_tables/2']['status'], 'candidate')
        self.assertEqual(audit(self.db)['code'], 'OK')


if __name__ == '__main__':
    unittest.main()
