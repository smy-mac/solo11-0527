"""Acceptance tests for same-direction small-convoy clearance handling.

Every scenario drives the book only through the public write/query entry
points (``ledger.submit`` / ``ledger.query``) and finishes with the replay
audit.  The story mirrors the handover requirement:

* one named arrival receipt admits a whole convoy only after every member
  passes the actual-angle remaining-window clearance recheck;
* exit receipts are anonymous candidate sets checked by injective matching;
* the selected mechanics evidence standard is traceable single-vessel
  attribution (``navigation.EVIDENCE_POLICY == 'attributed'``), while the
  weaker whole-group conclusion remains visible in queries;
* the road stays closed until the last member's exit is evidenced.
"""
import tempfile
import unittest
from pathlib import Path

from basculebook import navigation
from basculebook.audit import audit
from basculebook.ledger import connect, initialize, load, query, submit
from basculebook.model import State

SOURCE = 'convoy-clearance-acceptance'

# Clearance node table: at angle 10000 the interpolated clearance is 3000 mm.
# With water offset 0: A (height 2601) has 399 mm, B/C (height 2600) have
# exactly 400 mm; at the current angle 20000 all three have ample margin.
CLEARANCE_MAIN = [[0, 2000], [40000, 6000], [80000, 10000]]
# For the final handover the seated angle 0 is the proposed lowered angle:
# interpolation at 0 is 3000, reproducing the same 399/400 boundary there.
CLEARANCE_SEATED = [[0, 3000], [40000, 7000], [80000, 11000]]
BALANCE = [[0, 1200], [40000, 800], [80000, 400]]
SIDES = ('left', 'right')


class ConvoyClearanceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='convoy-test-')
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'ledger.sqlite'
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        initialize(self.db)
        self._rid = 0

    def rid(self, prefix):
        self._rid += 1
        return f'{prefix}-{self._rid:03d}'

    def call(self, system, verb, op, at, code='OK', request_id=None, **data):
        request = dict(request_id=request_id or self.rid(op), op=op, at=at,
                       expected_versions={}, data=data,
                       source_id=SOURCE, receipt_id=request_id or f'{op}-{self._rid:03d}')
        result = submit(self.db, system, verb, request)
        if result['code'] != code:
            raise AssertionError(
                f'{system}/{verb}/{op} at={at}: expected {code}, got {result["code"]}; '
                f'details={result.get("details")}')
        return result

    def q(self, entity=None, at=None):
        return query(self.db, entity, at=at)

    def assertAuditOk(self):
        report = audit(self.db)
        self.assertEqual(report['code'], 'OK', report.get('differences'))
        self.assertEqual(report['differences'], [])

    # -- shared world construction -----------------------------------------

    def opening_nav(self, at=0, angle=20000):
        # Road sealed with barriers down and deck pins out, brake held at the
        # witnessed angle: exactly the gate state a navigation entry needs.
        self.call('navigation', 'register', 'opening', at,
                  observations=dict(angle=angle, stationary=True, held=True, sealed=True,
                                    road_empty=True, channel_empty=True,
                                    barriers={'left': 'down', 'right': 'down'},
                                    pins={'left': 'out', 'right': 'out'},
                                    gaps={}, gap_limit=5))

    def configure_world(self, table=CLEARANCE_MAIN, heights=None, water_offset=0,
                        water_end=1000, window_start=0, window_end=1000, at=0,
                        mechanical=True):
        heights = heights or {'A': 2601, 'B': 2600, 'C': 2600}
        self.call('navigation', 'register', 'configure', at,
                  nodes=table, min_width=500, max_width=3000, margin=400)
        for vessel_id, height in heights.items():
            self.call('navigation', 'register', 'vessel', at,
                      id=vessel_id, height=height, width=1500, direction='left')
        self.call('navigation', 'register', 'water', at,
                  id='water-main', start=0, end=water_end, offset=water_offset)
        for vessel_id in heights:
            pass_id = f'w-{vessel_id}'
            self.call('navigation', 'execute', 'apply', at,
                      id=pass_id, vessel=vessel_id, priority=10)
            self.call('navigation', 'execute', 'window', at,
                      id=pass_id, angle=20000, start=window_start, end=window_end)
        if mechanical:
            self.call('mechanical', 'register', 'configure', at,
                      low=0, high=80000, nodes=BALANCE, leaf_mass=10000,
                      counterweight=6000, friction=200, brake=1300,
                      motors=dict.fromkeys(('up', 'down'), dict(torque=1500, power=200)))
        return {vid: f'w-{vid}' for vid in heights}

    def accept_convoy(self, at=10, cid='convoy-1', members=('w-A', 'w-B', 'w-C'),
                      side='left', code='OK', request_id='convoy-in-1'):
        return self.call('navigation', 'execute', 'convoy_enter', at, code=code,
                         request_id=request_id, id=cid, members=list(members), side=side)

    def observe(self, oid, at, candidates, cid='convoy-1', side='right', code='OK'):
        return self.call('navigation', 'execute', 'convoy_observe', at, code=code,
                         request_id=oid, id=oid, convoy=cid, side=side,
                         candidates=list(candidates))

    def narrow(self, supplement_id, observation_id, at, candidates, code='OK'):
        return self.call('navigation', 'execute', 'convoy_narrow', at, code=code,
                         request_id=supplement_id, id=supplement_id,
                         observation=observation_id, candidates=list(candidates))

    def lower_segment(self, order_id, at_order, at_plan, at_segment, a, b,
                      start, end, plan_code='OK', segment_code='OK', energy=2000):
        self.call('mechanical', 'execute', 'order', at_order,
                  request_id=f'order-{order_id}', id=order_id, target=b)
        shape = dict(id=order_id, segment=1, direction='down', start=start, end=end)
        shape['from'] = a
        shape['to'] = b
        self.call('mechanical', 'execute', 'plan', at_plan, code=plan_code,
                  request_id=f'plan-{order_id}-{at_plan}', **shape)
        if segment_code is not None:
            self.call('mechanical', 'execute', 'segment', at_segment, code=segment_code,
                      request_id=f'seg-{order_id}-{at_segment}', energy=energy, **shape)
        return shape

    # -- scenario 1: atomic whole-team rejection ---------------------------

    def test_atomic_rejection_when_one_member_has_only_399mm(self):
        # Actual entry angle 10000: the third member (height 2601) has 399 mm.
        self.opening_nav(angle=10000)
        self.configure_world(heights={'A': 2000, 'B': 2000, 'C': 2601})

        result = self.accept_convoy(at=5, code='CLEARANCE_LOW')
        margins = [part['margin']['numerator'] for part in result['details']['coverage']
                   if 'margin' in part]
        self.assertIn(399, margins)

        # Nothing of the convoy was booked: all approved windows remain windows.
        passes = self.q('navigation_passes')['objects']
        for vessel in ('A', 'B', 'C'):
            row = passes[f'navigation_passes/w-{vessel}']
            self.assertEqual(row['status'], 'window')
            self.assertNotIn('convoy_id', row)
        self.assertEqual(self.q('convoys')['objects'], {})
        self.assertEqual(self.q('exit_observations')['objects'], {})
        # The rejected receipt is still part of the retained history.
        history_codes = [h['code'] for h in self.q()['history']]
        self.assertIn('CLEARANCE_LOW', history_codes)
        self.assertAuditOk()

    # -- scenario 2a: all qualified acceptance gives real team occupancy ------

    def test_all_qualified_convoy_takes_occupancy_and_blocks_single_entry(self):
        self.opening_nav(angle=20000)
        self.configure_world(heights={'A': 2601, 'B': 2600, 'C': 2600, 'D': 1500})
        accepted = self.accept_convoy(at=10)
        self.assertEqual(accepted['code'], 'OK')

        convoy = self.q('convoys/convoy-1')['objects']['convoys/convoy-1']
        self.assertEqual(convoy['status'], 'active')
        self.assertEqual([m['vessel'] for m in convoy['members']], ['A', 'B', 'C'])
        self.assertTrue(all(m['state'] == 'inside' for m in convoy['members']))
        # Three member passes are simultaneously inside (convoy-aware index).
        for vessel in ('A', 'B', 'C'):
            row = self.q(f'navigation_passes/w-{vessel}')['objects'][f'navigation_passes/w-{vessel}']
            self.assertEqual(row['status'], 'inside')
            self.assertEqual(row['convoy_id'], 'convoy-1')

        # A normal single boat with its own valid window cannot slip in while
        # the formation occupies the channel, even though no member has exited.
        blocked = self.call('navigation', 'execute', 'enter', 11,
                            code='CONVOY_ACTIVE', request_id='single-D-enter',
                            id='w-D', side='left')
        self.assertEqual(blocked['code'], 'CONVOY_ACTIVE')

        # Legacy single-boat books keep using the original path untouched.
        self.assertAuditOk()

    def test_legacy_single_boat_flow_without_convoy(self):
        self.opening_nav(angle=20000)
        self.call('navigation', 'register', 'configure', 0,
                  nodes=CLEARANCE_MAIN, min_width=500, max_width=3000, margin=400)
        self.call('navigation', 'register', 'vessel', 0,
                  id='boat', height=3300, width=1500, direction='left')
        self.call('navigation', 'register', 'water', 0,
                  id='water-1', start=0, end=100, offset=300)
        self.call('navigation', 'execute', 'apply', 0, id='cross', vessel='boat', priority=1)
        self.call('navigation', 'execute', 'window', 0,
                  id='cross', angle=20000, start=0, end=100)
        self.call('navigation', 'execute', 'enter', 5, id='cross', side='left')
        inside = self.q('navigation_passes/cross')['objects']['navigation_passes/cross']
        self.assertEqual(inside['status'], 'inside')
        self.call('navigation', 'execute', 'clear', 6, id='cross', side='right')
        cleared = self.q('navigation_passes/cross')['objects']['navigation_passes/cross']
        self.assertEqual(cleared['status'], 'clear')
        self.assertAuditOk()

    # -- scenario 2b: receipt matching, rejection, supplements, duplicates --

    def test_exit_receipts_matching_supplement_and_duplicates(self):
        self.opening_nav(angle=20000)
        self.configure_world()
        self.accept_convoy(at=10)

        r1 = self.observe('obs-1', 12, ['A', 'B'])
        r2 = self.observe('obs-2', 13, ['A', 'B'])
        self.assertEqual((r1['code'], r2['code']), ('OK', 'OK'))

        # A brand-new third receipt that only A can explain is impossible:
        # three exits could then only be covered by A and B.
        rejected = self.observe('obs-3', 14, ['A'], code='EXIT_EVIDENCE_UNMATCHABLE')
        self.assertEqual(rejected['code'], 'EXIT_EVIDENCE_UNMATCHABLE')
        self.assertEqual([o['id'] for o in rejected['details']['observations']],
                         ['obs-1', 'obs-2', 'obs-3'])

        # The two adopted receipts survive the rejection.
        convoy = self.q('convoys/convoy-1')['objects']['convoys/convoy-1']
        self.assertEqual(convoy['observation_ids'], ['obs-1', 'obs-2'])
        self.assertNotIn('exit_observations/obs-3', self.q('exit_observations')['objects'])

        # Re-reporting the same actual receipt (new request id, same fact
        # payload) returns the original result and does not add an exit.
        duplicate = dict(request_id='obs-1-rereport', op='convoy_observe', at=12,
                         expected_versions={},
                         data=dict(id='obs-1', convoy='convoy-1', side='right',
                                   candidates=['A', 'B']),
                         source_id=SOURCE, receipt_id='obs-1')
        dup_result = submit(self.db, 'navigation', 'execute', duplicate)
        self.assertEqual(dup_result['code'], 'OK')
        self.assertEqual(dup_result['seq'], r1['seq'])
        convoy = self.q('convoys/convoy-1')['objects']['convoys/convoy-1']
        self.assertEqual(convoy['observation_ids'], ['obs-1', 'obs-2'])

        # Receipts must come from the opposite bank of the entry side.
        self.observe('obs-wrong-bank', 15, ['A'], side='left',
                     code='OBSERVATION_WRONG_BANK')

        # A named supplement narrows obs-1 to the single high boat A; the full
        # evidence set then has exactly one reading (obs-1->A, obs-2->B).
        self.narrow('narrow-1', 'obs-1', 16, ['A'])
        convoy = self.q('convoys/convoy-1')['objects']['convoys/convoy-1']
        analysis = convoy['analysis']
        self.assertTrue(analysis['unique_assignment'])
        self.assertEqual(analysis['assignment'], {'obs-1': 'A', 'obs-2': 'B'})
        self.assertEqual(analysis['possible_inside'], ['C'])
        states = {m['vessel']: (m['state'], m.get('proven_by')) for m in convoy['members']}
        self.assertEqual(states['A'], ('out', 'obs-1'))
        self.assertEqual(states['B'], ('out', 'obs-2'))
        self.assertEqual(states['C'], ('inside', None))

        # The book keeps the evidence exactly as received: the narrowed
        # receipt carries its original candidate range in the history, and no
        # anonymous receipt was ever filled with a hull number by the query.
        obs1 = self.q('exit_observations/obs-1')['objects']['exit_observations/obs-1']
        self.assertEqual(obs1['candidates'], ['A'])
        self.assertEqual([h['candidates'] for h in obs1['candidate_history']],
                         [['A', 'B'], ['A']])
        supplement = self.q('exit_observations/narrow-1')['objects']['exit_observations/narrow-1']
        self.assertEqual(supplement['kind'], 'supplement')
        self.assertEqual(supplement['target'], 'obs-1')

        # A further supplement that would force obs-2 onto A as well leaves two
        # receipts explainable by one boat: it is checked against the whole set
        # and rejected without narrowing the old receipt.
        bad = self.narrow('narrow-bad', 'obs-2', 16, ['A'],
                          code='EXIT_EVIDENCE_UNMATCHABLE')
        self.assertEqual(bad['code'], 'EXIT_EVIDENCE_UNMATCHABLE')
        obs2 = self.q('exit_observations/obs-2')['objects']['exit_observations/obs-2']
        self.assertEqual(obs2['candidates'], ['A', 'B'])
        self.assertNotIn('exit_observations/narrow-bad', self.q('exit_observations')['objects'])

        # With A and B evidenced out but C still unaccounted for, the convoy
        # remains active and a normal single boat with a fresh window still
        # cannot enter through the channel.
        self.call('navigation', 'register', 'vessel', 17, request_id='vessel-D-late',
                  id='D', height=1500, width=1500, direction='left')
        self.call('navigation', 'execute', 'apply', 17, request_id='apply-D-late',
                  id='w-D', vessel='D', priority=10)
        self.call('navigation', 'execute', 'window', 17, request_id='window-D-late',
                  id='w-D', angle=20000, start=17, end=1000)
        self.call('navigation', 'execute', 'enter', 18, code='CONVOY_ACTIVE',
                  request_id='enter-D-late', id='w-D', side='left')
        self.assertAuditOk()

    # -- scenario 3a: ambiguous cross-candidates leave A possible --------

    def test_lowering_plan_rejected_when_high_boat_may_remain(self):
        self.opening_nav(angle=20000)
        self.configure_world()
        self.accept_convoy(at=10)
        self.observe('obs-1', 12, ['A', 'B'])
        self.observe('obs-2', 13, ['B', 'C'])

        convoy = self.q('convoys/convoy-1')['objects']['convoys/convoy-1']
        analysis = convoy['analysis']
        self.assertFalse(analysis['unique_assignment'])
        # Readings (obs-1=B, obs-2=C) leave A under the bridge.
        self.assertEqual(analysis['possible_inside'], ['A', 'B', 'C'])
        self.assertEqual(analysis['proven_out'], [])

        # Ordinary lowering plan 20000 -> 10000 must be refused: at the proposed
        # angle A's residual margin is 399 mm (< 400).
        result = self.call('mechanical', 'execute', 'order', 20,
                           request_id='order-lower', id='lower', target=10000)
        self.assertEqual(result['code'], 'OK')
        plan = self.call('mechanical', 'execute', 'plan', 20,
                         code='CLEARANCE_LOW', request_id='plan-lower',
                         id='lower', segment=1, direction='down',
                         **{'from': 20000, 'to': 10000}, start=20, end=30)
        self.assertEqual(plan['code'], 'CLEARANCE_LOW')
        margins = [p['margin']['numerator'] for p in plan['details']['coverage']
                   if 'margin' in p]
        self.assertIn(399, margins)
        # No plan was persisted, so there is nothing for a segment to rely on.
        order = self.q('motion_orders/lower')['objects']['motion_orders/lower']
        self.assertIsNone(order.get('plan'))
        self.assertAuditOk()

    # -- scenario 3b: group standard vs attributed standard ----------------

    def test_group_evidence_would_sign_but_selected_attribution_waits(self):
        self.opening_nav(angle=20000)
        self.configure_world()
        self.accept_convoy(at=10)
        self.observe('obs-1', 12, ['A', 'B'])
        self.observe('obs-2', 13, ['A', 'B'])

        convoy = self.q('convoys/convoy-1')['objects']['convoys/convoy-1']
        analysis = convoy['analysis']
        # As a set the two distinct receipts must be A and B: both are ruled
        # out of the bridge; C is the only possible residual occupant.
        group = analysis['policy']['group']
        self.assertTrue(group['authorizes'])
        self.assertEqual(group['references'], ['obs-1', 'obs-2'])
        self.assertTrue(group['attribution_blank'])
        self.assertEqual(group['proven_out'], ['A', 'B'])
        self.assertEqual(group['possible_inside'], ['C'])
        self.assertFalse(analysis['attribution_resolved'])

        # The selected mechanics standard is traceable attribution: the plan
        # is deferred and the missing attribution evidence is named.
        self.call('mechanical', 'execute', 'order', 20,
                  request_id='order-lower', id='lower', target=10000)
        deferred = self.call('mechanical', 'execute', 'plan', 20,
                             code='CONVOY_ATTRIBUTION_REQUIRED',
                             request_id='plan-ambiguous',
                             id='lower', segment=1, direction='down',
                             **{'from': 20000, 'to': 10000}, start=20, end=30)
        self.assertEqual(deferred['details']['unresolved'], ['obs-1', 'obs-2'])

        # The alternative whole-group rule, evaluated against the same fully
        # checked evidence set, would pass: residual C has exactly 400 mm at
        # the lowered angle. This is the branch the book deliberately does
        # NOT wire into mechanics signing.
        state = State(load(self.db), {'at': 20})
        active = navigation.active_convoy(state)
        group_parts = navigation.convoy_protect(
            state, active, 20000, 10000, 20, 30, policy='group')
        self.assertEqual(len(group_parts), 1)
        self.assertEqual(group_parts[0]['margin'], {'numerator': 400, 'denominator': 1})

        # Named evidence narrows obs-1 to A; obs-2 is then forced to B by the
        # injective matching. The selected standard can now sign the lowering.
        self.narrow('narrow-1', 'obs-1', 21, ['A'])
        shape = dict(id='lower', segment=1, direction='down', start=22, end=32)
        shape['from'], shape['to'] = 20000, 10000
        self.call('mechanical', 'execute', 'plan', 22, request_id='plan-attributed', **shape)
        order = self.q('motion_orders/lower')['objects']['motion_orders/lower']
        self.assertEqual([(p['code'], p['margin']) for p in order['plan']['clearance']],
                         [('OK', {'numerator': 400, 'denominator': 1})])

        # The actual segment report re-runs the same gate and is recorded.
        self.call('mechanical', 'execute', 'segment', 32, request_id='seg-lower',
                  energy=2000, **shape)
        self.call('mechanical', 'execute', 'stop', 32, request_id='stop-lower',
                  id='lower', generation=0, angle=10000)
        self.call('mechanical', 'execute', 'brake', 32, request_id='brake-lower',
                  id='lower', generation=0, angle=10000)
        order = self.q('motion_orders/lower')['objects']['motion_orders/lower']
        self.assertEqual(order['status'], 'complete')
        self.assertAuditOk()

    # -- segment reporting must recheck live evidence, not trust the plan --

    def test_segment_report_rechecks_clearance_at_report_time(self):
        self.opening_nav(angle=20000)
        self.configure_world()
        self.accept_convoy(at=10)
        self.observe('obs-1', 12, ['A', 'B'])
        self.observe('obs-2', 13, ['A', 'B'])
        self.narrow('narrow-1', 'obs-1', 14, ['A'])

        self.call('mechanical', 'execute', 'order', 20,
                  request_id='order-lower', id='lower', target=10000)
        shape = dict(id='lower', segment=1, direction='down', start=20, end=30)
        shape['from'], shape['to'] = 20000, 10000
        self.call('mechanical', 'execute', 'plan', 20, request_id='plan-lower', **shape)
        # A later certified water correction raises the level by 1 mm over the
        # segment range: C's live residual margin becomes 399 mm.
        self.call('navigation', 'register', 'water', 21,
                  request_id='water-rise', id='water-rise', start=20, end=30,
                  offset=1, replaces='water-main', replaces_version=1)
        self.call('mechanical', 'execute', 'segment', 30, code='CLEARANCE_LOW',
                  request_id='seg-lower', energy=2000, **shape)

        # The failed actual segment is not booked; the earlier plan remains.
        self.assertEqual(self.q('motion_segments')['objects'], {})
        order = self.q('motion_orders/lower')['objects']['motion_orders/lower']
        self.assertIsNotNone(order['plan'])
        self.assertEqual(order['next_segment'], 1)
        self.assertAuditOk()

    # -- final handover: C still inside blocks road opening; C receipt reopens

    def test_handover_blocked_by_last_member_then_reopens(self):
        # Table where the seated angle 0 gives A 399 and B/C exactly 400,
        # so the attributed lowering 20000 -> 0 is admissible with only C left.
        self.opening_nav(at=0, angle=0)
        self.configure_world(table=CLEARANCE_SEATED, at=0)
        self.call('road', 'register', 'configure', 0, request_id='road-config',
                  sections=['west', 'middle', 'east'], gap_limit=5)

        # Raise the leaf 0 -> 20000 before the convoy arrives (no occupant).
        raise_shape = dict(id='raise', segment=1, direction='up', start=0, end=10)
        raise_shape['from'], raise_shape['to'] = 0, 20000
        self.call('mechanical', 'execute', 'order', 0, request_id='order-raise',
                  id='raise', target=20000)
        self.call('mechanical', 'execute', 'plan', 0, request_id='plan-raise', **raise_shape)
        self.call('mechanical', 'execute', 'segment', 10, request_id='seg-raise',
                  energy=2000, **raise_shape)
        self.call('mechanical', 'execute', 'stop', 10, request_id='stop-raise',
                  id='raise', generation=0, angle=20000)
        self.call('mechanical', 'execute', 'brake', 10, request_id='brake-raise',
                  id='raise', generation=0, angle=20000)

        # Convoy admitted at the current high angle; evidence chain attributes
        # A and B as exited while C has no receipt yet.
        self.accept_convoy(at=11)
        self.observe('obs-1', 12, ['A', 'B'])
        self.observe('obs-2', 13, ['A', 'B'])
        self.narrow('narrow-1', 'obs-1', 14, ['A'])

        seat_shape = dict(id='seat', segment=1, direction='down', start=15, end=25)
        seat_shape['from'], seat_shape['to'] = 20000, 0
        self.call('mechanical', 'execute', 'order', 15, request_id='order-seat',
                  id='seat', target=0)
        self.call('mechanical', 'execute', 'plan', 15, request_id='plan-seat', **seat_shape)
        self.call('mechanical', 'execute', 'segment', 25, request_id='seg-seat',
                  energy=2000, **seat_shape)
        self.call('mechanical', 'execute', 'stop', 25, request_id='stop-seat',
                  id='seat', generation=0, angle=0)
        self.call('mechanical', 'execute', 'brake', 25, request_id='brake-seat',
                  id='seat', generation=0, angle=0)

        # Bridge is seated; both pins are placed in and both gap receipts pass.
        self.call('road', 'execute', 'pin', 26, request_id='pin-left-in',
                  side='left', position='in', generation=0)
        self.call('road', 'execute', 'pin', 27, request_id='pin-right-in',
                  side='right', position='in', generation=0)
        self.call('road', 'execute', 'gap', 28, request_id='gap-left-0',
                  side='left', generation=0, gap=0)
        self.call('road', 'execute', 'gap', 29, request_id='gap-right-0',
                  side='right', generation=0, gap=0)

        # The original window has long expired at t=1001 ...
        expired_view = self.q('navigation_passes/w-C', at=1001)['objects']['navigation_passes/w-C']
        self.assertTrue(expired_view['window_expired'])
        # ... yet ordinary road opening is refused specifically because C is
        # still the convoy's un-evidenced occupant.
        blocked = self.call('road', 'execute', 'authorize', 1001,
                            code='CHANNEL_OCCUPIED_OR_UNKNOWN', request_id='authorize-blocked')
        self.assertEqual(blocked['details']['occupants'], ['C'])

        # C's own opposite-bank exit actual receipt completes the team.
        self.observe('obs-c', 1050, ['C'])
        convoy = self.q('convoys/convoy-1')['objects']['convoys/convoy-1']
        self.assertEqual(convoy['status'], 'closed')
        self.assertEqual({m['vessel']: m['state'] for m in convoy['members']},
                         {'A': 'out', 'B': 'out', 'C': 'out'})

        # The original road authorization and both-side barrier raising then
        # reopen the road through the unchanged procedures.
        self.call('road', 'execute', 'authorize', 1051, request_id='authorize-open')
        self.call('road', 'execute', 'raise', 1052, request_id='raise-barriers')
        control = self.q('road_control/bridge')['objects']['road_control/bridge']
        cycle = control['barrier_cycle']
        self.assertEqual(control['raise_tasks'], ['left', 'right'])
        self.call('road', 'execute', 'barrier', 1053, request_id='barrier-left-up',
                  side='left', position='up', generation=0, cycle=cycle)
        self.call('road', 'execute', 'barrier', 1054, request_id='barrier-right-up',
                  side='right', position='up', generation=0, cycle=cycle)
        control = self.q('road_control/bridge')['objects']['road_control/bridge']
        self.assertFalse(control['sealed'])
        self.assertEqual(control['raise_tasks'], [])
        for side in SIDES:
            receipt = self.q(f'barrier_receipts/{side}')['objects'][f'barrier_receipts/{side}']
            self.assertEqual(receipt['position'], 'up')

        # Road traffic can flow again.
        self.call('road', 'execute', 'vehicle', 1060, request_id='van-west-enter',
                 id='van', trip=1, section='west', direction='forward', action='enter')
        vehicle = self.q('vehicle_occupancies/van')['objects']['vehicle_occupancies/van']
        self.assertEqual(vehicle['status'], 'section')
        self.assertAuditOk()


if __name__ == '__main__':
    unittest.main()
