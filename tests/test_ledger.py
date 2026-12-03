import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from basculebook import mechanics, navigation, road
from basculebook.audit import audit
from basculebook.demo import Fixture, run
from basculebook.ledger import connect, initialize, query, submit
from basculebook.model import interpolate, nodes, quantity


def setUpModule():
    root = Path(__file__).resolve().parents[1]
    for module in (mechanics, navigation, road):
        path = Path(module.__file__).resolve()
        print(f'{module.__name__}.__file__ = {path}', flush=True)
        if path != root / 'basculebook' / f'{module.__name__.split(".")[-1]}.py':
            raise AssertionError(f'wrong business module: {path}')


def request(op, key, at=0, expected=None, **data):
    return dict(op=op, request_id=key, at=at, expected_versions=expected or {}, data=data,
                source_id='test-observer', receipt_id=key)


class BookTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(tmp) / 'ledger.sqlite'
        self.db = self.enterContext(closing(connect(self.path)))
        initialize(self.db)
        self.f = Fixture(self.db)

    def test_precise_independent_mechanical(self):
        f = self.f
        f.opening('mechanical', 20000)
        f.mechanical(torque=1300, brake=900)
        self.assertEqual(interpolate(nodes([[0, 1200], [40000, 800], [80000, 400]]), 20000), 1000)
        for value in (True, 1.2, '1e3', '1.0000001', 10**9+1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                quantity(value)
        f.send('mechanical', 'brake', generation=0, angle=20000)
        brake = next(iter(query(self.db, 'brake_receipts')['objects'].values()))
        self.assertFalse(brake['accepted_hold'])
        self.assertEqual(brake['check']['demand']['numerator'], 1000)
        f.send('mechanical', 'order', id='bench', target=40000)
        f.send('mechanical', 'plan', code='BRAKE_UNPROVEN', **f.shape('bench', 20000, 40000))
        f.send('mechanical', 'repair', generation=0, brake=1100)
        f.send('mechanical', 'brake', generation=0, angle=20000, action_no=2)
        sh = f.shape('bench', 20000, 40000)
        f.send('mechanical', 'plan', **sh)
        self.assertEqual(f.view('motion_orders/bench')['plan']['torque']['numerator'], 1200)
        f.send('mechanical', 'segment', at=10, energy=2000, **sh)
        f.send('mechanical', 'stop', generation=0, angle=40000)
        f.send('mechanical', 'brake', generation=0, angle=40000, action_no=3)
        self.assertEqual(f.view('motion_orders/bench')['status'], 'complete')
        self.assertEqual(audit(self.db)['code'], 'OK')

    def test_drive_at_closed_angle_is_distinct(self):
        self.f.opening('mechanical', 0)
        self.f.mechanical(torque=1300, brake=900)
        self.f.send('mechanical', 'order', id='bench', target=20000)
        self.f.send('mechanical', 'plan', code='DRIVE_TORQUE', **self.f.shape('bench', 0, 20000))
        self.assertEqual(query(self.db)['history'][-1]['details']['demand']['numerator'], 1400)

    def navigation_ready(self):
        self.f.opening('navigation', 20000)
        self.f.nautical()
        self.f.water('level', 0, 20)
        for key in ('first', 'second'):
            self.f.apply(key)
            self.f.window(0, 20, key)

    def test_independent_navigation_recovery_and_versions(self):
        self.navigation_ready()
        original = request('enter', 'entry', id='first', side='left')
        accepted = submit(self.db, 'navigation', 'execute', original)
        self.assertEqual(accepted['code'], 'OK')
        retransmitted = dict(original, request_id='entry-copy', expected_versions={'navigation_passes/first': 0})
        self.assertEqual(accepted, submit(self.db, 'navigation', 'execute', retransmitted))
        self.assertEqual('FACT_CONFLICT', submit(self.db, 'navigation', 'execute',
                         dict(retransmitted, request_id='other', data={'id': 'first', 'side': 'right'}))['code'])
        self.assertEqual('REQUEST_CONFLICT', submit(self.db, 'navigation', 'execute',
                         dict(original, at=1))['code'])
        self.f.send('navigation', 'conflict', id='first', reason='contradicting position witness')
        self.f.send('navigation', 'clear', id='first', side='right')
        self.f.send('navigation', 'enter', id='second', side='left', code='CHANNEL_UNKNOWN')
        self.f.send('navigation', 'inventory', inside=None)
        self.f.send('navigation', 'enter', id='second', side='left')
        self.f.send('navigation', 'cancel', id='second', code='CANNOT_CANCEL_PASS', at=21)
        self.f.send('navigation', 'clear', id='second', side='right')
        historical = query(self.db, 'navigation_passes/first', seq=accepted['seq'])
        self.assertEqual(historical['objects']['navigation_passes/first']['status'], 'inside')
        self.assertEqual(audit(self.db)['code'], 'OK')

    def test_competing_connections_recheck_actual_occupancy(self):
        self.navigation_ready()
        gate = threading.Barrier(2)

        def race(key):
            with closing(connect(self.path)) as db:
                gate.wait(timeout=5)
                return submit(db, 'navigation', 'execute', request('enter', f'race-{key}', id=key, side='left'))

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(race, ('first', 'second')))
        self.assertCountEqual([r['code'] for r in results], ['OK', 'CHANNEL_OCCUPIED'])
        passes = query(self.db, 'navigation_passes')['objects']
        self.assertCountEqual([row['status'] for row in passes.values()], ['window', 'inside'])
        self.assertEqual(self.db.execute("SELECT count(*) FROM facts WHERE json_extract(body,'$.op')='enter'").fetchone()[0], 1)
        self.assertEqual(audit(self.db)['code'], 'OK')

    def test_transaction_rolls_back_cross_book_writes(self):
        self.navigation_ready()
        self.f.send('navigation', 'enter', id='first', side='left')
        before = query(self.db)
        update = request('water', 'fault-water', id='rise', start=0, end=20, offset=301,
                         replaces='level', replaces_version=1)
        self.db.execute("CREATE TRIGGER fail_pass BEFORE UPDATE ON navigation_passes BEGIN "
                        "SELECT CASE WHEN EXISTS(SELECT 1 FROM water_levels WHERE id='rise') "
                        "THEN RAISE(ABORT, 'synthetic cross-book write failure') END; END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'cross-book'):
            submit(self.db, 'navigation', 'register', update)
        self.db.close()
        with closing(connect(self.path)) as db:
            self.assertEqual(query(db), before)
            self.assertEqual(db.execute("SELECT count(*) FROM requests WHERE id='fault-water'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM facts WHERE receipt='fault-water'").fetchone()[0], 0)
            db.execute('DROP TRIGGER fail_pass')
            after = submit(db, 'navigation', 'register', update)
            self.assertEqual(after['seq'], before['seq']+1)
            self.assertEqual(after, submit(db, 'navigation', 'register', update))
            self.assertTrue(query(db, 'navigation_passes/first')['objects']['navigation_passes/first']['restricted'])
            self.assertEqual(audit(db)['code'], 'OK')
            db.execute("UPDATE navigation_passes SET payload=json_set(payload,'$.restricted',0) WHERE id='first'")
            self.assertIn('navigation_passes/first', audit(db)['differences'])

    def test_independent_road_transition_and_reopen(self):
        f = self.f
        f.opening('road', 0, road_open=True)
        f.sections()
        f.vehicle('car', 'middle', 'enter', code='VEHICLE_SEQUENCE')
        f.vehicle('car', 'west', 'enter')
        f.vehicle('car', 'west', 'clear')
        f.send('road', 'pedestrian', id='walker', visit=1, action='enter')
        f.seal()
        f.send('road', 'unlock', code='ROAD_OCCUPIED_OR_UNKNOWN')
        for section in ('middle', 'east'):
            f.vehicle('car', section, 'enter')
            f.vehicle('car', section, 'clear')
        f.send('road', 'authorize', code='ROAD_OCCUPIED_OR_UNKNOWN')
        f.send('road', 'pedestrian', id='walker', visit=1, action='clear')
        f.send('road', 'authorize')
        f.send('road', 'raise')
        f.send('road', 'barrier', side='left', position='up', generation=0, cycle=2)
        f.vehicle('car', 'west', 'enter', trip=2, code='ROAD_CLOSED')
        f.send('road', 'barrier', side='right', position='up', generation=0, cycle=2)
        f.vehicle('car', 'west', 'enter', trip=2)
        self.assertEqual(audit(self.db)['code'], 'OK')

    def test_three_cross_book_handoffs_and_replay(self):
        result = run(self.path)
        self.assertEqual(len(result['cases']), 3)
        for case in result['cases'].values():
            self.assertEqual(case['audit']['code'], 'OK')
            self.assertEqual(case['repeat_seq'], case['steps'][-1]['seq'])
            self.assertTrue(any(step['code'] != 'OK' for step in case['steps']))

    def test_mechanical_write_and_vessel_restriction_are_atomic(self):
        self.navigation_ready()
        f = self.f
        f.mechanical()
        f.send('navigation', 'enter', id='first', side='left')
        f.water('rise', 0, 20, 301, 'level')
        f.send('mechanical', 'order', id='relief', target=40000)
        sh = f.shape('relief', 20000, 40000)
        f.send('mechanical', 'plan', **sh)
        before = query(self.db)
        segment = request('segment', 'cross-book-motion', at=10, energy=2000, **sh)
        self.db.execute("CREATE TRIGGER fail_lift BEFORE UPDATE ON navigation_passes "
                        "WHEN EXISTS(SELECT 1 FROM motion_segments WHERE id='relief:1') "
                        "BEGIN SELECT RAISE(ABORT,'synthetic motion rollback'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'motion rollback'):
            submit(self.db, 'mechanical', 'execute', segment)
        self.db.close()
        with closing(connect(self.path)) as db:
            self.assertEqual(query(db), before)
            self.assertEqual(audit(db)['code'], 'OK')
            db.execute('DROP TRIGGER fail_lift')
            result = submit(db, 'mechanical', 'execute', segment)
            self.assertEqual(result['code'], 'OK')
            self.assertEqual(result, submit(db, 'mechanical', 'execute', segment))
            self.assertFalse(query(db, 'navigation_passes/first')['objects']['navigation_passes/first']['restricted'])
            self.assertEqual(query(db, 'mechanical_evidence/bridge')['objects']['mechanical_evidence/bridge']['energy']['numerator'], 2000)

    def test_same_second_water_order_and_conflict(self):
        self.navigation_ready()
        self.f.water('rise', 0, 20, 301, 'level')
        self.f.send('navigation', 'enter', id='first', side='left', code='CLEARANCE_LOW')
        self.f.water('conflicting', 0, 20, 300)
        self.f.send('navigation', 'enter', id='first', side='left', code='WATER_CONFLICT')
        self.f.water('fall', 0, 20, 300, 'rise')
        self.f.send('navigation', 'enter', id='first', side='left', code='WATER_CONFLICT')
        self.assertEqual(audit(self.db)['code'], 'OK')

    def test_anomalous_vehicle_keeps_physical_occupancy(self):
        f = self.f
        f.opening('road', 0, road_open=True)
        f.sections()
        f.seal()
        f.send('road', 'exceptional_vehicle', id='forced', section='east', action='enter',
               trip=1, direction='forward', reason='measured entry outside procedure')
        f.send('road', 'unlock', code='ROAD_OCCUPIED_OR_UNKNOWN')
        f.vehicle('forced', 'east', 'clear')
        f.send('road', 'unlock')
        self.assertEqual(audit(self.db)['code'], 'OK')
