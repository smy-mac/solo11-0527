"""Thermal duty: one persistent motor heat account across successive mechanical orders."""
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from basculebook.audit import audit
from basculebook.demo import Fixture
from basculebook.ledger import connect, initialize, query, submit

BALANCE = [[0, 1200], [40000, 800], [80000, 400]]
CLEARANCE = [[0, 2000], [40000, 6000], [80000, 10000]]

# Descend 40000 -> 30000 -> 20000 mdeg, deadline second 6.
LIFT = {'key': 'lift', 'from': 40000, 'to': 30000, 'start': 0, 'end': 2,
        'direction': 'down', 'energy': 6}
FAST = {'key': 'fast', 'from': 30000, 'to': 20000, 'start': 2, 'end': 4,
        'direction': 'down', 'energy': 4}
SLOW = {'key': 'slow', 'from': 30000, 'to': 20000, 'start': 2, 'end': 6,
        'direction': 'down', 'energy': 2}


def request(op, key, at=0, **data):
    return dict(op=op, request_id=key, at=at, expected_versions={}, data=data,
                source_id='thermal-observer', receipt_id=key)


class ThermalTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(tmp) / 'thermal.sqlite'
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.f = Fixture(self.db)

    def reopen(self):
        counter = self.f.counter
        self.db.close()
        self.db = connect(self.path)
        self.f = Fixture(self.db)
        self.f.counter, self.f.at = counter, self.f.at

    def ready(self, used=2, limit=10):
        """Bridge raised at 40000 with a vessel already inside, one heat account."""
        f = self.f
        f.opening('mechanical', 40000)
        f.send('mechanical', 'configure', 'register', low=0, high=80000,
               nodes=BALANCE, leaf_mass=10000, counterweight=6000, friction=200,
               motors=dict.fromkeys(('up', 'down'), dict(torque=1500, power=200)),
               brake=1300, thermal={'limit': limit, 'used': used})
        f.send('navigation', 'configure', 'register', nodes=CLEARANCE,
               min_width=500, max_width=3000, margin=400)
        f.send('navigation', 'vessel', 'register', id='boat', height=3300,
               width=1500, direction='left')
        f.water('cycle', 0, 20)
        f.apply('crossing')
        f.window(0, 10, key='crossing')
        f.send('navigation', 'enter', id='crossing', side='left')

    # -- scenario 1: incremental release, re-decide after the actual report -----
    def test_incremental_release_uses_actual_report_then_fails_next_order(self):
        self.ready()
        f = self.f
        f.send('mechanical', 'order', id='descend', target=20000)
        f.send('mechanical', 'plan', id='descend', segment=1, deadline=6,
               candidates=[LIFT, FAST, SLOW])
        view = f.view('thermal_permits/descend')
        self.assertEqual(view['view']['authorized']['key'], 'lift')
        self.assertEqual(view['view']['authorized']['energy'], {'numerator': 6, 'denominator': 1})
        self.assertTrue(view['view']['authorized']['reportable'])
        self.assertEqual([part['key'] for part in view['view']['support_course']], ['slow'])
        self.assertFalse(view['view']['support_course'][0]['reportable'])
        self.assertFalse(view['view']['alternatives']['fast']['reportable'])
        self.assertEqual(view['view']['account_used'], {'numerator': 2, 'denominator': 1})
        # A permit authorizes only the first segment; nothing is pre-charged.
        self.assertEqual(query(self.db, 'thermal_account/bridge')['objects']
                         ['thermal_account/bridge']['used'], {'numerator': 2, 'denominator': 1})

        f.send('mechanical', 'segment', at=2, energy=3, id='descend',
               **{k: LIFT[k] for k in ('from', 'to', 'start', 'end', 'direction')},
               segment=1)
        self.assertEqual(query(self.db, 'thermal_account/bridge')['objects']
                         ['thermal_account/bridge']['used'], {'numerator': 5, 'denominator': 1})

        # The slow support course is no longer taken; the fast branch is re-signed.
        f.send('mechanical', 'plan', id='descend', segment=2, deadline=6,
               candidates=[FAST, SLOW], at=2)
        view = f.view('thermal_permits/descend')
        self.assertEqual(view['view']['authorized']['key'], 'fast')
        self.assertFalse(view['view']['alternatives']['slow']['reportable'])
        f.send('mechanical', 'segment', at=4, energy=4, id='descend',
               **{k: FAST[k] for k in ('from', 'to', 'start', 'end', 'direction')},
               segment=2)
        self.assertEqual(view_used(self, 'thermal_account/bridge'), 9)

        f.send('navigation', 'clear', id='crossing', side='right', at=6)
        f.send('mechanical', 'stop', id='descend', angle=20000, generation=0, at=6)
        f.send('mechanical', 'brake', id='descend', angle=20000, generation=0, at=6)
        self.assertEqual(f.view('motion_orders/descend')['status'], 'complete')

        # The account survives the stop, brake and order change; only 1 J remains.
        f.send('mechanical', 'order', id='climb', target=30000, at=7)
        f.send('mechanical', 'plan', id='climb', segment=1, deadline=9, at=7, code='THERMAL_BUDGET',
               candidates=[{'key': 'up', 'from': 20000, 'to': 30000, 'start': 7, 'end': 9,
                            'direction': 'up', 'energy': 2}])
        self.assertEqual(audit(self.db)['code'], 'OK')

    # -- scenario 2: water correction after the first segment is already charged --
    def test_water_correction_disqualifies_slow_and_budget_disqualifies_fast(self):
        self.ready()
        f = self.f
        f.send('mechanical', 'order', id='descend', target=20000)
        f.send('mechanical', 'plan', id='descend', segment=1, deadline=6,
               candidates=[LIFT, FAST, SLOW])
        f.send('mechanical', 'segment', at=2, energy=6, id='descend', segment=1,
               **{k: LIFT[k] for k in ('from', 'to', 'start', 'end', 'direction')})
        self.assertEqual(view_used(self, 'thermal_account/bridge'), 8)
        self.assertEqual(f.view('mechanical_evidence/bridge')['angle'], 30000)
        self.assertEqual(f.view('motion_segments/descend:1')['energy'], {'numerator': 6, 'denominator': 1})

        # Correct [5,6): the 20000 mdeg margin drops from 400 mm to 399 mm.
        f.water('squeeze', 5, 6, 301, 'cycle')
        self.assertEqual(query(self.db, 'navigation_passes/crossing')['objects']
                         ['navigation_passes/crossing']['status'], 'inside')

        result = f.send('mechanical', 'plan', id='descend', segment=2, deadline=6,
                        candidates=[FAST, SLOW], code='CLEARANCE_LOW')
        causes = result['details']['causes']
        self.assertEqual(causes['slow'], 'CLEARANCE_LOW')
        self.assertEqual(causes['fast'], 'THERMAL_BUDGET')
        # The ordinary per-segment entry cannot fall back to the consumed permit.
        f.send('mechanical', 'plan', id='descend', segment=2, code='THERMAL_CANDIDATES_REQUIRED')
        self.assertEqual(view_used(self, 'thermal_account/bridge'), 8)

        # A new named water correction restores the gap: the slow segment signs from
        # the existing 30000 mdeg / 6 J record without redoing the first segment.
        f.water('relief', 5, 6, 300, 'squeeze')
        f.send('mechanical', 'plan', id='descend', segment=2, deadline=6,
               candidates=[SLOW])
        view = f.view('thermal_permits/descend')
        self.assertEqual(view['view']['authorized']['key'], 'slow')
        self.assertEqual(view['view']['authorized']['segment'], 2)
        self.assertEqual(view['view']['authorized']['energy'], {'numerator': 2, 'denominator': 1})
        f.send('mechanical', 'segment', at=6, energy=2, id='descend', segment=2,
               **{k: SLOW[k] for k in ('from', 'to', 'start', 'end', 'direction')})
        self.assertEqual(view_used(self, 'thermal_account/bridge'), 10)
        self.assertEqual(audit(self.db)['code'], 'OK')

    # -- scenario 3: refused ordinary report, then a truthful interrupt over-run --
    def test_refused_report_and_truthful_interrupt_record_overrun_once(self):
        self.ready()
        f = self.f
        f.send('mechanical', 'order', id='descend', target=20000)
        f.send('mechanical', 'plan', id='descend', segment=1, deadline=6,
               candidates=[LIFT, SLOW])
        f.send('mechanical', 'segment', at=2, energy=9, id='descend', segment=1,
               **{k: LIFT[k] for k in ('from', 'to', 'start', 'end', 'direction')},
               code='THERMAL_BUDGET')
        self.assertEqual(view_used(self, 'thermal_account/bridge'), 2)

        interrupt = request('interrupt', 'overrun-1', at=2, id='descend', segment=1,
                            energy=9, reason='drive tripped after over-current',
                            **{k: LIFT[k] for k in ('from', 'to', 'start', 'end', 'direction')})
        first = submit(self.db, 'mechanical', 'execute', interrupt)
        self.assertEqual(first['code'], 'OK')
        self.assertEqual(view_used(self, 'thermal_account/bridge'), 11)
        overrun = query(self.db, 'thermal_account/bridge')['objects']['thermal_account/bridge']['overrun']
        self.assertEqual(overrun['energy'], {'numerator': 9, 'denominator': 1})
        evidence = query(self.db, 'mechanical_evidence/bridge')['objects']['mechanical_evidence/bridge']
        self.assertIsNone(evidence['angle'])
        self.assertEqual(evidence['last_angle'], 30000)
        self.assertTrue(evidence['fault'])
        self.assertEqual(evidence['generation'], 1)

        # Close and reopen: the over-run is durable, not a natural-cooling reset.
        self.reopen()
        self.assertEqual(view_used(self, 'thermal_account/bridge'), 11)
        self.assertEqual(audit(self.db)['code'], 'OK')

        # Normal recovery entry points: locate, repair, prove the hold.
        f = self.f
        f.send('mechanical', 'locate', generation=1, angle=30000, at=2)
        f.send('mechanical', 'repair', generation=1, brake=1300, at=2)
        f.send('mechanical', 'brake', generation=1, angle=30000, at=2)
        self.assertFalse(f.view('mechanical_evidence/bridge')['fault'])

        # No heat left for the next segment from the same account.
        f.send('mechanical', 'plan', id='descend', segment=2, deadline=6, at=2,
               code='THERMAL_BUDGET', candidates=[SLOW])

        # Re-sending the interrupt receipt must not charge the account twice.
        self.assertEqual(submit(self.db, 'mechanical', 'execute', interrupt), first)
        self.assertEqual(view_used(self, 'thermal_account/bridge'), 11)
        self.assertEqual(query(self.db, 'motion_segments/descend:1')['objects']
                         ['motion_segments/descend:1']['energy'], {'numerator': 9, 'denominator': 1})
        self.assertEqual(audit(self.db)['code'], 'OK')

    # -- legacy books without an thermal account keep per-segment operation ------
    def test_legacy_book_without_account_still_plans_and_reports(self):
        f = self.f
        f.opening('mechanical', 20000)
        f.mechanical()
        f.send('mechanical', 'order', id='bench', target=40000)
        shape = f.shape('bench', 20000, 40000)
        f.send('mechanical', 'plan', **shape)
        f.send('mechanical', 'segment', at=10, energy=2000, **shape)
        self.assertEqual(view_used(self, 'mechanical_evidence/bridge', 'energy'), 2000)
        self.assertEqual(audit(self.db)['code'], 'OK')


def view_used(case, name, field='used'):
    row = query(case.db, name)['objects'][name]
    return row[field]['numerator'] if row[field] else None
