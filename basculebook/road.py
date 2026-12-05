"""Road-side commands and actual section, barrier and deck observations."""
from fractions import Fraction

from . import handover as h
from .model import SIDES, Denied, choice, exact, fraction, integer, need, quantity, text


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


def load_limit(s, d):
    limit = exact(quantity(d['limit'], positive=True))
    need(h.road_empty(s), 'ROAD_OCCUPIED_OR_UNKNOWN')
    s.put('road_control', load_limit=limit)


def path_for(s, direction):
    rows = sorted(s.all('road_sections'), key=lambda row: row['ordinal'], reverse=direction == 'reverse')
    return [row['id'] for row in rows]


def position_key(v):
    # Transition at an index stands beyond a section at the same index; earlier report leads a tie.
    status = v.get('prior_status', 'section') if v['status'] == 'unknown' else v['status']
    return (v['index'], status == 'transition', -v.get('seq', 0))


def manifest(d, path):
    raw = d.get('loads')
    need(raw is not None, 'LOAD_MANIFEST_REQUIRED')
    if not isinstance(raw, dict) or set(raw) != set(path):
        raise ValueError('loads must name every section exactly once')
    return {key: exact(quantity(raw[key])) for key in path}


def restated(d, path):
    return manifest(d, path) if 'loads' in d else None


def exit_failure(s, path, limit, extra):
    """First overload while the queued convoy files off in order, or None."""
    queue = []
    for v in h.vehicles(s):
        if not v.get('loads') or v['status'] == 'unknown' or v['direction'] != extra['direction']:
            return 'LOAD_EXIT_UNPROVEN', {'vehicle': v['id']}
        queue.append(v)
    queue.append(extra)
    total = sum((fraction(v['loads'][v['section']]) for v in queue), Fraction(0))
    if total > limit:
        return 'LOAD_LIMIT_EXCEEDED', {'total': exact(total), 'limit': exact(limit)}
    for v in sorted(queue, key=position_key, reverse=True):
        loads = v['loads']
        for target in range(v['index'] + 1, len(path)):
            total += fraction(loads[path[target]]) - fraction(loads[path[target - 1]])
            if total > limit:
                return 'LOAD_LIMIT_EXCEEDED', {'vehicle': v['id'], 'section': path[target],
                                               'total': exact(total), 'limit': exact(limit)}
        total -= fraction(loads[path[-1]])
    return None


def vehicle(s, d, exceptional=False):
    key, section = text(d['id']), text(d['section'])
    trip = integer(d['trip'], 1)
    action = choice(d['action'], ('enter', 'clear'))
    direction = choice(d['direction'], ('forward', 'reverse'))
    path = path_for(s, direction)
    need(section in path, 'UNKNOWN_SECTION')
    v = s.get('vehicle_occupancies', key)
    index = path.index(section)
    limit = s.get('road_control').get('load_limit')
    loads = None
    if action == 'enter':
        if not v or v['status'] == 'clear':
            need(trip == v.get('trip', 0) + 1 and (index == 0 or exceptional), 'VEHICLE_SEQUENCE')
            if not exceptional:
                entering(s)
            if limit is not None:
                need(exceptional or all(x['direction'] == direction for x in h.vehicles(s)),
                     'LOAD_CONVOY_DIRECTION', direction=direction)
                loads = manifest(d, path)
                if not exceptional:
                    failure = exit_failure(s, path, fraction(limit),
                                           {'id': key, 'index': index, 'status': 'section',
                                            'section': section, 'direction': direction,
                                            'loads': loads, 'seq': s.seq})
                    if failure:
                        code, details = failure
                        raise Denied(code, **details)
        else:
            need(v['status'] == 'transition' and v['index'] + 1 == index and
                 (v['trip'], v['direction']) == (trip, direction), 'VEHICLE_SEQUENCE')
            if limit is not None and not exceptional:
                need(restated(d, path) in (None, v.get('loads')), 'LOAD_MANIFEST_CONFLICT',
                     id=key, trip=trip)
                ahead = sorted((x for x in h.vehicles(s)
                                if x['id'] != key and position_key(x) > position_key(v)),
                               key=position_key, reverse=True)
                need(not ahead, 'LOAD_EXIT_ORDER', waiting=key, ahead=[x['id'] for x in ahead])
        need(not any(x['status'] in ('section', 'unknown') and x['section'] == section for x in h.vehicles(s)),
             'SECTION_OCCUPIED')
        status = 'section'
    else:
        if exceptional:
            raise ValueError('exceptional entry must enter')
        need(v.get('status') in ('section', 'unknown') and
             (v['trip'], v['direction'], v['section']) == (trip, direction, section), 'VEHICLE_SEQUENCE')
        if limit is not None:
            need(restated(d, path) in (None, v.get('loads')), 'LOAD_MANIFEST_CONFLICT',
                 id=key, trip=trip)
        status = 'clear' if index == len(path) - 1 else 'transition'
    violation = v.get('violation') if v.get('trip') == trip else None
    if exceptional:
        violation = s.put('incidents', f'road:{s.seq}', object=key, reason=text(d['reason']))['id']
    update = dict(trip=trip, direction=direction, section=section,
                  index=index, status=status, violation=violation)
    if loads is not None:
        update['loads'] = loads
    s.put('vehicle_occupancies', key, **update)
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


def load_view(s, v, queue):
    path = path_for(s, v['direction'])
    ahead = [x for x in queue if position_key(x) > position_key(v)]
    return {'load_reserved': v['loads'][v['section']],
            'load_remaining': [{'section': key, 'load': v['loads'][key]}
                               for key in path[v['index'] + 1:]],
            'load_exit_blocked_by': ahead[-1]['id'] if ahead else None}


def enrich(s, objects):
    """Derived load-limit view for handover queries; stored rows stay untouched."""
    if s.get('road_control').get('load_limit') is None:
        return
    queue = sorted((v for v in h.vehicles(s) if v.get('loads')), key=position_key, reverse=True)
    views = {v['id']: load_view(s, v, queue) for v in queue}
    total = sum((fraction(v['loads'][v['section']]) for v in queue), Fraction(0))
    for label, row in list(objects.items()):
        table, _, key = label.partition('/')
        if table == 'vehicle_occupancies' and row.get('id') in views:
            objects[label] = dict(row, **views[row['id']])
        elif table == 'road_control':
            objects[label] = dict(row, load_total=exact(total),
                                  load_queue=[v['id'] for v in queue])


REGISTER = {'configure': configure}
EXECUTE = {'seal': seal, 'barrier': barrier, 'exceptional_barrier': lambda s, d: barrier(s, d, True),
           'unlock': unlock, 'pin': pin, 'gap': gap, 'authorize': authorize, 'raise': raise_barriers,
           'load_limit': load_limit,
           'vehicle': vehicle, 'exceptional_vehicle': lambda s, d: vehicle(s, d, True),
           'pedestrian': pedestrian, 'conflict': conflict, 'inventory': inventory}
FACTS = {'barrier', 'exceptional_barrier', 'pin', 'gap', 'vehicle', 'exceptional_vehicle',
         'pedestrian', 'conflict', 'inventory', *REGISTER}
