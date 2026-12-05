"""Synthetic handovers using the same public write interface as the CLI."""
import tempfile
from contextlib import closing
from pathlib import Path

from .audit import audit
from .ledger import connect, initialize, query, submit
from .model import SIDES

BALANCE = [[0, 1200], [40000, 800], [80000, 400]]
CLEARANCE = [[0, 2000], [40000, 6000], [80000, 10000]]


class Fixture:
    def __init__(self, db):
        self.db = db
        self.counter = 0
        self.at = 0
        self.results = []

    def send(self, system, op, verb='execute', code='OK', at=None, **data):
        self.counter += 1
        if at is not None:
            self.at = at
        key = f'{self.counter:03d}'
        request = dict(request_id=key, op=op, at=self.at, expected_versions={}, data=data,
                       source_id='synthetic-duty-log', receipt_id=key)
        result = submit(self.db, system, verb, request)
        if result['code'] != code:
            raise RuntimeError(f'{system}/{op} expected {code}, got {result["code"]} {result.get("details", {})}')
        self.results.append({'system': system, 'op': op, 'code': code, 'seq': result['seq']})
        return result

    def opening(self, system, position, road_open=False):
        return self.send(system, 'opening', 'register', observations=dict(
            angle=position, stationary=True, held=True, sealed=not road_open, road_empty=True,
            channel_empty=True, barriers=dict.fromkeys(SIDES, 'up' if road_open else 'down'),
            pins=dict.fromkeys(SIDES, 'in' if road_open else 'out'),
            gaps=dict.fromkeys(SIDES, 0) if road_open else {}, gap_limit=5))

    def mechanical(self, torque=1500, brake=1300):
        self.send('mechanical', 'configure', 'register', low=0, high=80000,
                  nodes=BALANCE, leaf_mass=10000, counterweight=6000, friction=200,
                  motors=dict.fromkeys(('up', 'down'), dict(torque=torque, power=200)), brake=brake)

    def nautical(self):
        self.send('navigation', 'configure', 'register', nodes=CLEARANCE, min_width=500, max_width=3000, margin=400)
        self.send('navigation', 'vessel', 'register', id='boat', height=3300, width=1500, direction='left')

    def water(self, key, start, end, offset=300, replaces=None):
        extra = {} if replaces is None else dict(replaces=replaces, replaces_version=1)
        self.send('navigation', 'water', 'register', id=key, start=start, end=end, offset=offset, **extra)

    def apply(self, key='crossing'):
        self.send('navigation', 'apply', id=key, vessel='boat', priority=10)

    def window(self, start, end, key='crossing', code='OK'):
        self.send('navigation', 'window', id=key, start=start, end=end, angle=20000, code=code)

    def sections(self):
        self.send('road', 'configure', 'register', sections=['west', 'middle', 'east'], gap_limit=5)

    def vehicle(self, key, section, action, code='OK', trip=1):
        self.send('road', 'vehicle', id=key, section=section, action=action, trip=trip,
                  direction='forward', code=code)

    def seal(self):
        self.send('road', 'seal')
        for side in SIDES:
            self.send('road', 'barrier', side=side, position='down', generation=0, cycle=1)

    def shape(self, key, start_angle, end_angle, segment=1):
        return {'id': key, 'from': start_angle, 'to': end_angle, 'start': self.at, 'end': self.at + 10,
                'direction': 'up' if end_angle > start_angle else 'down', 'segment': segment}

    def move(self, key, a, b, generation=0):
        self.send('mechanical', 'order', id=key, target=b)
        sh = self.shape(key, a, b)
        self.send('mechanical', 'plan', **sh)
        self.send('mechanical', 'segment', at=sh['end'], energy=2000, **sh)
        self.send('mechanical', 'stop', id=key, angle=b, generation=generation)
        self.send('mechanical', 'brake', id=key, angle=b, generation=generation)

    def view(self, name, at=None):
        return query(self.db, name, seq=self.results[-1]['seq'], at=at)['objects'][name]


def road_to_channel(f):
    f.opening('road', 0, road_open=True)
    f.sections()
    f.mechanical()
    f.nautical()
    f.water('normal', 0, 100)
    for section in ('west', 'middle'):
        f.vehicle('first', section, 'enter')
        f.vehicle('first', section, 'clear')
    f.vehicle('first', 'east', 'enter')
    f.vehicle('second', 'west', 'enter')
    f.send('road', 'pedestrian', id='walker', visit=1, action='enter')
    f.seal()
    f.send('road', 'unlock', code='ROAD_OCCUPIED_OR_UNKNOWN')
    f.vehicle('first', 'east', 'clear')
    f.vehicle('second', 'west', 'clear')
    f.vehicle('second', 'middle', 'enter')
    f.vehicle('second', 'middle', 'clear')
    f.vehicle('second', 'east', 'enter')
    f.send('road', 'pedestrian', id='walker', visit=1, action='clear')
    f.send('road', 'unlock', code='ROAD_OCCUPIED_OR_UNKNOWN')
    f.vehicle('second', 'east', 'clear')
    f.send('road', 'unlock')
    f.send('road', 'pin', side='left', position='out', generation=0, code='STALE_GENERATION')
    for side in SIDES:
        f.send('road', 'pin', side=side, position='out', generation=1)
    f.move('rise', 0, 20000)
    f.apply()
    f.window(10, 20)
    f.send('navigation', 'enter', id='crossing', side='left')
    f.send('navigation', 'cancel', id='crossing', code='CANNOT_CANCEL_PASS')
    f.send('navigation', 'clear', id='crossing', side='right')
    f.move('fall', 20000, 0)
    f.send('road', 'pin', side='left', position='in', generation=1)
    f.send('road', 'authorize', code='PINS_NOT_IN')
    f.send('road', 'pin', side='right', position='in', generation=1)
    f.send('road', 'gap', side='left', generation=1, gap=4)
    f.send('road', 'authorize', code='GAP_UNPROVEN')
    f.send('road', 'gap', side='right', generation=1, gap=7)
    f.send('road', 'authorize', code='GAP_UNPROVEN')
    f.send('road', 'gap', side='left', generation=1, gap=1, action_no=2)
    f.send('road', 'authorize', code='GAP_UNPROVEN')
    f.send('road', 'gap', side='right', generation=1, gap=5, action_no=2)
    f.send('road', 'authorize')
    f.send('road', 'raise')
    f.vehicle('new', 'west', 'enter', code='ROAD_CLOSED')
    for side in SIDES:
        f.send('road', 'barrier', side=side, position='up', generation=1, cycle=2)
    f.vehicle('new', 'west', 'enter')


def rising_water(f):
    f.opening('navigation', 20000)
    f.nautical()
    f.water('morning', 0, 5)
    f.water('late', 6, 100)
    f.apply()
    f.window(0, 10, code='WATER_GAP')
    f.water('bridge-second', 5, 6, 301)
    f.window(0, 10, code='CLEARANCE_LOW')
    f.water('correct-second', 5, 6, 300, 'bridge-second')
    f.window(0, 10)
    f.mechanical()
    f.send('navigation', 'enter', id='crossing', side='left')
    f.water('rise', 0, 5, 301, 'morning')
    f.water('rise-second', 5, 6, 301, 'correct-second')
    f.water('rise-late', 6, 100, 301, 'late')
    p = f.view('navigation_passes/crossing', at=10)
    assert p['status'] == 'inside' and p['window_expired']
    assert p['query_assessment'][0]['margin']['numerator'] == 399
    f.send('mechanical', 'order', id='relief', target=10000)
    f.send('mechanical', 'plan', code='CLEARANCE_LOW', **f.shape('relief', 20000, 10000))
    f.send('mechanical', 'revise', id='relief', target=40000)
    f.send('mechanical', 'plan', **f.shape('relief', 20000, 40000))
    f.send('mechanical', 'segment', at=10, energy=2000, id='relief', **{
        'from': 20000, 'to': 40000, 'start': 0, 'end': 10, 'segment': 1, 'direction': 'up'})
    f.send('mechanical', 'stop', angle=40000, generation=0)
    f.send('mechanical', 'brake', angle=40000, generation=0)
    assert not f.view('navigation_passes/crossing')['restricted']
    f.send('mechanical', 'order', id='return', target=0)
    sh = f.shape('return', 40000, 0)
    f.send('mechanical', 'plan', code='CLEARANCE_LOW', **sh)
    f.send('navigation', 'clear', id='crossing', side='right')
    f.send('mechanical', 'plan', **sh)
    f.send('mechanical', 'segment', at=20, energy=2000, **sh)
    f.send('mechanical', 'stop', id='return', angle=0, generation=0)
    f.send('mechanical', 'brake', id='return', angle=0, generation=0)


def mechanical_fault(f):
    f.opening('mechanical', 0)
    f.mechanical()
    f.send('mechanical', 'order', id='lift', target=40000)
    sh = f.shape('lift', 0, 40000)
    f.send('mechanical', 'plan', **sh)
    f.send('mechanical', 'interrupt', at=10, energy=1800, reason='drive dropped midspan', **dict(sh, to=20000))
    assert f.view('mechanical_evidence/bridge')['angle'] is None
    f.send('road', 'authorize', code='ANGLE_UNKNOWN')
    f.send('mechanical', 'repair', generation=1, brake=1100)
    sh = f.shape('lift', 20000, 40000, 2)
    f.send('mechanical', 'resume', code='MECHANICAL_PENDING', **sh)
    f.send('mechanical', 'locate', generation=0, angle=20000, code='STALE_GENERATION')
    f.send('mechanical', 'locate', generation=1, angle=20000)
    f.send('mechanical', 'brake', generation=1, angle=20000)
    f.send('mechanical', 'resume', **sh)
    f.send('mechanical', 'maintenance', generation=1)
    f.send('mechanical', 'install', generation=1, counterweight=5700, leaf_mass=10000,
           nodes=[[0, 1100], [20000, 1050], [40000, 1400], [80000, 400]])
    # An old kernel authorization cannot be used after installation.
    f.send('mechanical', 'segment', at=20, code='STALE_MOTION_PLAN', energy=2000, **sh)
    f.at = 10
    f.send('mechanical', 'resume', code='TAKEOVER_DRIVE_TORQUE', **sh)
    f.send('mechanical', 'repair', generation=1, action_no=2, brake=1500,
           motors=dict.fromkeys(('up', 'down'), dict(torque=1700, power=200)))
    f.send('mechanical', 'brake', generation=1, angle=20000, action_no=2)
    f.send('mechanical', 'resume', **sh)
    f.send('mechanical', 'segment', at=20, code='MOTION_POWER', energy=2001, **sh)
    f.send('mechanical', 'segment', energy=2000, **sh)
    f.send('mechanical', 'stop', generation=1, angle=40000)
    f.send('mechanical', 'brake', generation=1, angle=40000, action_no=3)
    assert f.view('mechanical_evidence/bridge')['energy']['numerator'] == 3800
    f.nautical()
    f.send('navigation', 'exceptional_enter', id='violation', vessel='boat', side='left', reason='entered outside any window')
    f.send('mechanical', 'order', id='return', target=0, code='CHANNEL_POSITION_UNKNOWN')
    f.send('navigation', 'clear', id='violation', side='right')
    f.move('return', 40000, 0, generation=1)


CASES = {'road-to-channel': road_to_channel, 'rising-water': rising_water, 'mechanical-fault': mechanical_fault}


def run(path=None):
    output = {}
    with tempfile.TemporaryDirectory(prefix='basculebook-') as tmp:
        for index, (name, case) in enumerate(CASES.items()):
            db_path = path if index == 0 and path is not None else Path(tmp) / f'{name}.sqlite'
            with closing(connect(db_path)) as db:
                initialize(db)
                fixture = Fixture(db)
                case(fixture)
                first = query(db)['seq']
                repeat = Fixture(db)
                case(repeat)
                verification = audit(db)
                if verification['code'] != 'OK' or query(db)['seq'] != first:
                    raise RuntimeError(f'demo replay mismatch for {name}')
                output[name] = {'steps': fixture.results, 'audit': verification, 'repeat_seq': first}
    return {'code': 'OK', 'cases': output}
