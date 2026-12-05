"""Interlocks computed from actual positions and their current evidence."""
from .model import SIDES, Denied, fraction, need


def convoy_occupants(s):
    """Vessel ids still occupying the channel under convoy evidence.

    A live convoy tracks its members in ``convoys``; members adjudicated out by
    the adopted exit receipts have their passes moved to ``clear``.  Without a
    convoy the legacy single inside pass is the occupant.
    """
    from . import navigation
    convoy = navigation.active_convoy(s)
    if convoy is not None:
        return [m['vessel'] for m in convoy.get('members', []) if m.get('state') == 'inside']
    p = vessel(s)
    return [p['vessel']] if p else []


def vehicles(s):
    return [v for v in s.all('vehicle_occupancies') if v['status'] != 'clear']


def road_empty(s):
    return (s.get('road_control').get('road_empty') is True and not vehicles(s)
            and not any(p['inside'] for p in s.all('pedestrians')))


def vessel(s):
    return next((p for p in s.all('navigation_passes') if p['status'] == 'inside'), None)


def positions(s, table, position, generation=None):
    return all(s.get(table, side).get('position') == position and
               (generation is None or s.get(table, side).get('generation') == generation)
               for side in SIDES)


def closed_road(s):
    r = s.get('road_control')
    need(r.get('sealed') is True, 'ROAD_NOT_SEALED')
    need(positions(s, 'barrier_receipts', 'down'), 'BARRIERS_NOT_DOWN')
    need(road_empty(s), 'ROAD_OCCUPIED_OR_UNKNOWN')
    need(not r.get('tasks') and not r.get('raise_tasks'), 'ROAD_TASK_PENDING')
    need(not r.get('isolated'), 'ROAD_POSITION_UNKNOWN')


def movement(s):
    closed_road(s)
    control = s.get('road_control')
    need(not control.get('unlocking'), 'ROAD_TASK_PENDING')
    need(positions(s, 'deck_lockings', 'out', control.get('generation')), 'PINS_NOT_OUT')
    need(control.get('channel_empty') is True, 'CHANNEL_UNKNOWN')
    need(not control.get('channel_isolated'), 'CHANNEL_POSITION_UNKNOWN')


def stationary(s):
    m = s.get('mechanical_evidence')
    need(m.get('angle') is not None, 'ANGLE_UNKNOWN')
    need(m.get('stationary') is True and not m.get('fault') and not m.get('maintenance'),
         'MECHANICAL_PENDING')
    order = s.get('motion_orders', m.get('order'))
    need(not order or order['status'] == 'complete', 'MOTION_UNFINISHED')
    return m


def opening(s):
    m = stationary(s)
    r = s.require('road_control')
    generation = r['generation']
    need(m['angle'] == 0, 'NOT_SEATED')
    occupants = convoy_occupants(s)
    need(not occupants and r.get('channel_empty') is True and not r.get('channel_isolated'),
         'CHANNEL_OCCUPIED_OR_UNKNOWN', occupants=occupants)
    need(road_empty(s), 'ROAD_OCCUPIED_OR_UNKNOWN')
    need(not r.get('isolated') and not r.get('unlocking') and not r.get('tasks'), 'ROAD_TASK_PENDING')
    need(positions(s, 'deck_lockings', 'in', generation), 'PINS_NOT_IN')
    need('gap_limit' in r, 'GAP_LIMIT_UNKNOWN')
    for side in SIDES:
        gap = s.get('gap_receipts', f'{generation}:{side}')
        need(gap and abs(fraction(gap['gap'])) <= fraction(r['gap_limit']), 'GAP_UNPROVEN', side=side)


def reason(rule, s):
    try:
        rule(s)
    except Denied as error:
        return error.code
    return None


def refresh(s):
    r = s.get('road_control')
    # An open road can have traffic. Revalidate structural gates during an opening handoff.
    if r.get('opening_authorized') and r.get('sealed') and reason(opening, s):
        s.put('road_control', opening_authorized=False, raise_tasks=[])
    if r.get('sealed') is False and (s.get('mechanical_evidence').get('angle') != 0 or
            s.get('mechanical_evidence').get('stationary') is not True or vessel(s) or
            r.get('isolated') or r.get('channel_isolated') or
            not positions(s, 'deck_lockings', 'in', r.get('generation')) or
            not positions(s, 'barrier_receipts', 'up')):
        s.put('road_control', sealed=True, opening_authorized=False, raise_tasks=[])
    gates = {'movement': reason(movement, s), 'road_opening': reason(opening, s),
             'navigation_road': reason(closed_road, s), 'stationary': reason(stationary, s)}
    if gates != s.get('interlocks').get('gates'):
        s.put('interlocks', gates=gates)
