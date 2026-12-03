"""Road-side commands and actual section, barrier and deck observations."""
from . import handover as h
from .model import SIDES, choice, exact, fraction, integer, need, quantity, text


def configure(s, d):
    sections = [text(v) for v in d['sections']]
    if len(sections) < 3 or len(set(sections)) != len(sections):
        raise ValueError('at least three unique sections required')
    need(not s.all('road_sections'), 'ROAD_CONFIG_EXISTS')
    for index, key in enumerate(sections):
        s.put('road_sections', key, ordinal=index)
    s.put('road_control', gap_limit=exact(quantity(d['gap_limit'], positive=True)))


def seal(s, d):
    r = s.require('road_control')
    tasks = [side for side in SIDES if s.get('barrier_receipts', side).get('position') != 'down']
    s.put('road_control', sealed=True, tasks=tasks, opening_authorized=False, raise_tasks=[],
          barrier_cycle=r.get('barrier_cycle', 0) + 1)


def barrier(s, d, exceptional=False):
    side = choice(d['side'], SIDES)
    pos = choice(d['position'], ('up', 'down'))
    r = s.require('road_control')
    need(integer(d['generation']) == r['generation'], 'STALE_GENERATION')
    need(integer(d['cycle']) == r.get('barrier_cycle', 0), 'STALE_BARRIER_CYCLE')
    if exceptional:
        s.put('incidents', f'road:{s.seq}', object=side, reason=text(d['reason']))
        s.put('road_control', sealed=True, opening_authorized=False, raise_tasks=[],
              tasks=[other for other in SIDES if (pos if other == side else
                     s.get('barrier_receipts', other).get('position')) != 'down'])
    elif pos == 'down':
        need(side in r.get('tasks', []), 'NO_BARRIER_TASK')
        s.put('road_control', tasks=[t for t in r['tasks'] if t != side])
    else:
        need(r.get('opening_authorized') and side in r.get('raise_tasks', []), 'NO_RAISE_TASK')
        h.opening(s)
        remaining = [t for t in r['raise_tasks'] if t != side]
        s.put('road_control', raise_tasks=remaining, sealed=bool(remaining), opening_authorized=bool(remaining))
    s.put('barrier_receipts', side, position=pos, generation=r['generation'], cycle=d['cycle'])


def unlock(s, d):
    h.closed_road(s)
    r = s.require('road_control')
    m = h.stationary(s)
    need(m['angle'] == 0, 'NOT_SEATED')
    need(not r.get('unlocking') and not r.get('raise_tasks'), 'ROAD_TASK_PENDING')
    s.put('road_control', generation=r['generation'] + 1, unlocking=True, opening_authorized=False)


def pin(s, d):
    side = choice(d['side'], SIDES)
    pos = choice(d['position'], ('in', 'out'))
    r = s.require('road_control')
    gen = integer(d['generation'])
    need(gen == r['generation'], 'STALE_GENERATION')
    h.closed_road(s)
    m = h.stationary(s)
    need(m['angle'] == 0, 'NOT_SEATED')
    if pos == 'out':
        need(r.get('unlocking'), 'NO_UNLOCK_TASK')
    else:
        need(not r.get('unlocking'), 'ROAD_TASK_PENDING')
    s.put('deck_lockings', side, position=pos, generation=gen)
    if pos == 'out' and h.positions(s, 'deck_lockings', 'out', gen):
        s.put('road_control', unlocking=False)


def gap(s, d):
    side = choice(d['side'], SIDES)
    gen = integer(d['generation'])
    gap_value = exact(quantity(d['gap'], signed=True))
    r = s.require('road_control')
    need(gen == r['generation'], 'STALE_GENERATION')
    need(r.get('sealed') and h.stationary(s)['angle'] == 0, 'NOT_SEATED_AND_SEALED')
    s.put('gap_receipts', f'{gen}:{side}', generation=gen, side=side, gap=gap_value)


def authorize(s, d):
    h.opening(s)
    r = s.require('road_control')
    need(r.get('sealed') and not r.get('raise_tasks'), 'ROAD_NOT_READY')
    s.put('road_control', opening_authorized=True)


def raise_barriers(s, d):
    h.opening(s)
    r = s.require('road_control')
    need(r.get('opening_authorized') and not r.get('raise_tasks'), 'NO_OPEN_AUTHORIZATION')
    s.put('road_control', raise_tasks=list(SIDES), barrier_cycle=r.get('barrier_cycle', 0) + 1)


def entering(s):
    r = s.require('road_control')
    need(r.get('sealed') is False, 'ROAD_CLOSED')
    # Occupants already admitted do not invalidate roadway admissibility.
    m = h.stationary(s)
    need(m['angle'] == 0 and not r.get('isolated'), 'ROAD_POSITION_UNKNOWN')
    need(h.positions(s, 'barrier_receipts', 'up'), 'BARRIERS_NOT_UP')
    need(h.positions(s, 'deck_lockings', 'in', r['generation']), 'PINS_NOT_IN')
    need(r.get('channel_empty') is True and not h.vessel(s), 'CHANNEL_OCCUPIED_OR_UNKNOWN')
    need('gap_limit' in r, 'GAP_LIMIT_UNKNOWN')
    for side in SIDES:
        receipt = s.get('gap_receipts', f"{r['generation']}:{side}")
        need(receipt and abs(fraction(receipt['gap'])) <= fraction(r['gap_limit']), 'GAP_UNPROVEN', side=side)


def vehicle(s, d, exceptional=False):
    key, section = text(d['id']), text(d['section'])
    trip = integer(d['trip'], 1)
    action = choice(d['action'], ('enter', 'clear'))
    direction = choice(d['direction'], ('forward', 'reverse'))
    sections = sorted(s.all('road_sections'), key=lambda row: row['ordinal'], reverse=direction == 'reverse')
    path = [row['id'] for row in sections]
    need(section in path, 'UNKNOWN_SECTION')
    v = s.get('vehicle_occupancies', key)
    index = path.index(section)
    if action == 'enter':
        if not v or v['status'] == 'clear':
            need(trip == v.get('trip', 0) + 1 and (index == 0 or exceptional), 'VEHICLE_SEQUENCE')
            if not exceptional:
                entering(s)
        else:
            need(v['status'] == 'transition' and v['index'] + 1 == index and
                 (v['trip'], v['direction']) == (trip, direction), 'VEHICLE_SEQUENCE')
        need(not any(x['status'] in ('section', 'unknown') and x['section'] == section for x in h.vehicles(s)),
             'SECTION_OCCUPIED')
        status = 'section'
    else:
        if exceptional:
            raise ValueError('exceptional entry must enter')
        need(v.get('status') in ('section', 'unknown') and
             (v['trip'], v['direction'], v['section']) == (trip, direction, section), 'VEHICLE_SEQUENCE')
        status = 'clear' if index == len(path) - 1 else 'transition'
    violation = v.get('violation') if v.get('trip') == trip else None
    if exceptional:
        violation = s.put('incidents', f'road:{s.seq}', object=key, reason=text(d['reason']))['id']
    s.put('vehicle_occupancies', key, trip=trip, direction=direction, section=section,
          index=index, status=status, violation=violation)
    r = s.get('road_control')
    if exceptional:
        s.put('road_control', isolated=True, sealed=True, opening_authorized=False, raise_tasks=[])
    elif r.get('isolated') and not r.get('road_conflict') and not any(v.get('violation') for v in h.vehicles(s)):
        s.put('road_control', isolated=False)


def pedestrian(s, d):
    key = text(d['id'])
    visit = integer(d['visit'], 1)
    action = choice(d['action'], ('enter', 'clear'))
    p = s.get('pedestrians', key)
    if action == 'enter':
        need(not p.get('inside') and visit == p.get('visit', 0) + 1, 'PEDESTRIAN_SEQUENCE')
        entering(s)
    else:
        need(p.get('inside') and visit == p['visit'], 'PEDESTRIAN_SEQUENCE')
    s.put('pedestrians', key, inside=action == 'enter', visit=visit)


def conflict(s, d):
    v = s.require('vehicle_occupancies', text(d['id']))
    need(v['status'] in ('section', 'transition'), 'VEHICLE_NOT_PRESENT')
    s.put('incidents', f'road:{s.seq}', object=v['id'], reason=text(d['reason']))
    s.put('vehicle_occupancies', v['id'], status='unknown', prior_status=v['status'])
    s.put('road_control', sealed=True, isolated=True, road_conflict=True)


def inventory(s, d):
    r = s.require('road_control')
    active = h.vehicles(s)
    need(sorted(d['vehicles']) == sorted(x['id'] for x in active) and
         sorted(d['pedestrians']) == sorted(x['id'] for x in s.all('pedestrians') if x['inside']),
         'INVENTORY_MISMATCH')
    for v in active:
        if v['status'] == 'unknown':
            need(d.get('positions', {}).get(v['id']) == v['section'], 'POSITION_UNCONFIRMED')
            s.put('vehicle_occupancies', v['id'], status=v['prior_status'])
    s.put('road_control', isolated=any(v.get('violation') for v in active), road_conflict=False, road_empty=True)


REGISTER = {'configure': configure}
EXECUTE = {'seal': seal, 'barrier': barrier, 'exceptional_barrier': lambda s, d: barrier(s, d, True),
           'unlock': unlock, 'pin': pin, 'gap': gap, 'authorize': authorize, 'raise': raise_barriers,
           'vehicle': vehicle, 'exceptional_vehicle': lambda s, d: vehicle(s, d, True),
           'pedestrian': pedestrian, 'conflict': conflict, 'inventory': inventory}
FACTS = {'barrier', 'exceptional_barrier', 'pin', 'gap', 'vehicle', 'exceptional_vehicle',
         'pedestrian', 'conflict', 'inventory', *REGISTER}
