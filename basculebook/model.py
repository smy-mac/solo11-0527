"""Shared validation and exact arithmetic for the synthetic rules."""
import json
import re
from fractions import Fraction

LIMIT = 10**9
SIDES = ('left', 'right')
TABLES = ('opening', 'bridge_leaves', 'balance_tables', 'motion_segments',
          'brake_receipts', 'motion_orders', 'mechanical_evidence', 'vessels',
          'water_levels', 'navigation_passes', 'clearance', 'applications',
          'road_sections', 'vehicle_occupancies', 'barrier_receipts',
          'deck_lockings', 'road_control', 'pedestrians', 'gap_receipts',
          'inspection_rounds', 'inspection_receipts', 'incidents', 'interlocks')


class Denied(Exception):
    def __init__(self, code, **details):
        self.code, self.details = code, details


def need(condition, code, **details):
    if not condition:
        raise Denied(code, **details)


def integer(value, low=0, high=LIMIT):
    if type(value) is not int or not low <= value <= high:
        raise ValueError('invalid integer')
    return value


def angle(value):
    return integer(value, 0, 85000)


def quantity(value, signed=False, positive=False):
    if type(value) is int or (isinstance(value, str) and
                              re.fullmatch(r'-?\d+(\.\d{1,6})?', value)):
        result = Fraction(value)
        if abs(result) <= LIMIT and (signed or result >= 0) and (not positive or result > 0):
            return result
    raise ValueError('invalid quantity')


def text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('nonempty string required')
    return value


def flag(value):
    if type(value) is not bool:
        raise ValueError('boolean required')
    return value


def choice(value, values):
    if value not in values:
        raise ValueError(f'expected one of {values}')
    return value


def interval(data):
    start, end = integer(data['start']), integer(data['end'])
    if start >= end:
        raise ValueError('empty interval')
    return start, end


def exact(value):
    if isinstance(value, Fraction):
        return {'numerator': value.numerator, 'denominator': value.denominator}
    raise TypeError(type(value))


def fraction(value):
    return Fraction(value['numerator'], value['denominator'])


def dumps(value):
    return json.dumps(value, default=exact, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'), allow_nan=False)


def nodes(raw, increasing=False):
    points = [(angle(a), exact(quantity(v, signed=not increasing))) for a, v in raw]
    if len(points) < 3 or any(a >= b or (increasing and fraction(x) >= fraction(y))
                             for (a, x), (b, y) in zip(points, points[1:])):
        raise ValueError('invalid calibration nodes')
    return points


def interpolate(points, position):
    for (a, x), (b, y) in zip(points, points[1:]):
        if a <= position <= b:
            return fraction(x) + (fraction(y) - fraction(x)) * Fraction(position - a, b - a)
    raise Denied('TABLE_DOMAIN', angle=position)


class State:
    def __init__(self, rows=None, request=None, seq=0):
        self.rows = {} if rows is None else rows
        self.request = request or {}
        self.seq = seq
        self.at = self.request.get('at', 0)
        self.changed = {}

    def get(self, table, key='bridge'):
        return self.rows.get((table, key), {})

    def require(self, table, key='bridge'):
        row = self.get(table, key)
        need(row, 'MISSING_ENTITY', entity=f'{table}/{key}')
        return row

    def all(self, table):
        return [self.rows[table, key] for name, key in sorted(self.rows) if name == table]

    def put(self, table, key='bridge', /, **fields):
        previous = self.get(table, key)
        row = dict(previous, **fields)
        version = previous.get('version', 0) + int((table, key) not in self.changed)
        row.update(id=key, version=version, seq=self.seq)
        if 'source_id' in self.request:
            row.update(source_id=self.request['source_id'], receipt_id=self.request['receipt_id'])
        self.rows[table, key] = self.changed[table, key] = row
        return row


def open_book(s, d):
    observations = d['observations']
    need(not s.get('opening'), 'OPENING_EXISTS')
    fields = {}
    for key in ('held', 'stationary'):
        if key in observations:
            fields[key] = flag(observations[key])
    if 'angle' in observations:
        fields['angle'] = fields['last_angle'] = angle(observations['angle'])
    s.put('opening', observations=observations)
    s.put('mechanical_evidence', generation=0, energy=exact(Fraction()), **fields)
    road = {'generation': 0}
    for key in ('sealed', 'road_empty', 'channel_empty'):
        if key in observations:
            road[key] = flag(observations[key])
    for key in ('barriers', 'pins', 'gaps'):
        for side, value in observations.get(key, {}).items():
            choice(side, SIDES)
            if key == 'gaps':
                s.put('gap_receipts', f'0:{side}', generation=0, side=side,
                      gap=exact(quantity(value, signed=True)))
            else:
                table, options = ('barrier_receipts', ('up', 'down')) if key == 'barriers' else (
                    'deck_lockings', ('in', 'out'))
                s.put(table, side, position=choice(value, options), generation=0)
    if 'gap_limit' in observations:
        road['gap_limit'] = exact(quantity(observations['gap_limit'], positive=True))
    s.put('road_control', **road)


def dispute(s, d):
    observed = integer(d['observed_at'])
    need(observed < s.at, 'NOT_LATE_EVIDENCE')
    entity = text(d['entity'])
    table, _, key = entity.partition('/')
    if table not in TABLES or not key or not isinstance(d['observation'], dict):
        raise ValueError('invalid disputed observation')
    s.require(table, key)
    s.put('incidents', f'dispute:{s.seq}', object=entity, observed_at=observed,
          reason=text(d['reason']), observation=d['observation'], usable=False)
