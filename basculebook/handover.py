"""Interlocks computed from actual positions and their current evidence."""
from .model import SIDES, Denied, dumps, fraction, need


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


def _read(value):
    if isinstance(value, dict):
        return fraction(value)
    return value


def compatible_scenarios(round_row, check, reading):
    """Original scenarios still compatible with one named check's reading."""
    wanted = _read(reading)
    side = check.get('side')
    result = []
    for scenario in round_row['scenarios']:
        actual = _read(scenario['gaps'][side]) if side else scenario['label']
        if actual == wanted:
            result.append(scenario['id'])
    return result


def round_state(s, round_row):
    """Current adjudication of a time-boxed inspection round at the query clock."""
    limit = fraction(s.require('road_control')['gap_limit'])
    receipts = sorted(s.all('inspection_receipts'), key=lambda x: (x['completed_at'], x['seq']))
    receipts = [x for x in receipts if x['round'] == round_row['id']]
    remaining = [x['id'] for x in round_row['scenarios']]
    completed = []
    for receipt in receipts:
        completed.append({'check': receipt['check'], 'reading': receipt['reading'],
                          'completed_at': receipt['completed_at'], 'at': receipt['at']})
        check = next(x for x in round_row['checks'] if x['id'] == receipt['check'])
        remaining = [x for x in remaining
                     if x in compatible_scenarios(round_row, check, receipt['reading'])]
    scenarios = {x['id']: x for x in round_row['scenarios']}
    within = bool(remaining) and all(abs(fraction(scenarios[sid]['gaps'][side])) <= limit
                                     for sid in remaining for side in SIDES)
    now = s.at
    start, end = round_row['start'], round_row['end']
    dispatch_base = max([start] + [x['completed_at'] for x in receipts])
    used = {x['check'] for x in receipts}
    scenario_by_id = {x['id']: x for x in round_row['scenarios']}
    feasible = []
    for check in round_row['checks']:
        if check['id'] in used:
            continue
        if max(now, dispatch_base) + integer_duration(check) >= end:
            continue
        # A check is only actionable if a possible reading would still split the remaining
        # scenarios; a single surviving reading cannot change the adjudication.
        readings = set()
        for sid in remaining:
            scenario = scenario_by_id[sid]
            value = scenario['gaps'][check['side']] if check.get('side') else scenario['label']
            readings.add(dumps(value))
        if len(readings) > 1:
            feasible.append(check['id'])
    if round_row.get('status') == 'failed':
        effective = 'failed'
    elif now >= end:
        effective = 'expired'
    elif not remaining:
        effective = 'exhausted'
    elif within:
        effective = 'certifiable'
    elif not feasible:
        effective = 'no_feasible_check'
    else:
        effective = 'active'
    return {'id': round_row['id'], 'generation': round_row['generation'], 'start': start, 'end': end,
            'status': round_row.get('status', 'active'), 'effective_status': effective,
            'remaining': remaining, 'completed': completed, 'feasible_checks': feasible,
            'certifiable': effective == 'certifiable',
            'all_within_limit': within and bool(remaining)}


def integer_duration(check):
    return int(check['seconds'])


def gap_gate(s, generation):
    """Gap evidence: actual side receipts, or a certifiable inspection round conclusion."""
    r = s.require('road_control')
    limit = fraction(r['gap_limit'])
    receipts = {side: s.get('gap_receipts', f'{generation}:{side}') for side in SIDES}
    if all(receipts[side] and abs(fraction(receipts[side]['gap'])) <= limit for side in SIDES):
        return
    for round_row in s.all('inspection_rounds'):
        if round_row['generation'] != generation:
            continue
        state = round_state(s, round_row)
        if state['certifiable']:
            return
    need(False, 'GAP_UNPROVEN')


def opening(s):
    m = stationary(s)
    r = s.require('road_control')
    generation = r['generation']
    need(m['angle'] == 0, 'NOT_SEATED')
    need(not vessel(s) and r.get('channel_empty') is True and not r.get('channel_isolated'),
         'CHANNEL_OCCUPIED_OR_UNKNOWN')
    need(road_empty(s), 'ROAD_OCCUPIED_OR_UNKNOWN')
    need(not r.get('isolated') and not r.get('unlocking') and not r.get('tasks'), 'ROAD_TASK_PENDING')
    need(positions(s, 'deck_lockings', 'in', generation), 'PINS_NOT_IN')
    need('gap_limit' in r, 'GAP_LIMIT_UNKNOWN')
    gap_gate(s, generation)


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
