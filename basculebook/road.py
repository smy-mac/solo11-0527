"""Road-side commands and actual section, barrier and deck observations."""
from . import handover as h
from .model import (SIDES, LIMIT, choice, dumps, exact, fraction, integer, need, quantity,
                    text)

MAX_SCENARIOS, MAX_CHECKS = 8, 4
POLICY = 'max_scenarios_then_earliest'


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
        _check_windows(s, r)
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
    _fail_round_on_hard_evidence(s, r, gen)
    after = s.get('road_control')
    if s.get('inspection_rounds', str(gen)).get('status') == 'failed' and (
            after.get('opening_authorized') or after.get('raise_tasks')):
        _revoke_authorization(s, after)


def _active_round(s, generation):
    for row in s.all('inspection_rounds'):
        if row['generation'] == generation and row.get('status') != 'failed':
            return row
    return None


def _fail_round_on_hard_evidence(s, r, generation):
    """An actual gap receipt that contradicts a round conclusion invalidates the round."""
    round_row = _active_round(s, generation)
    if round_row is None:
        return
    limit = fraction(r['gap_limit'])
    over_limit = any(abs(fraction(x['gap'])) > limit
                     for side in SIDES
                     for x in (s.get('gap_receipts', f'{generation}:{side}'),) if x)
    if over_limit:
        s.put('inspection_rounds', round_row['id'], status='failed', fail_reason='witness_over_limit')


def _revoke_authorization(s, r):
    """Witness invalidation always withdraws the opening authority and pending raise tasks."""
    if r.get('opening_authorized') or r.get('raise_tasks'):
        s.put('road_control', opening_authorized=False, raise_tasks=[], sealed=True)


def _check_windows(s, r):
    """Expire any round whose witness window has lapsed at the current clock."""
    generation = r['generation']
    for round_row in s.all('inspection_rounds'):
        if round_row['generation'] != generation or round_row.get('status') == 'failed':
            continue
        if s.at >= round_row['end']:
            s.put('inspection_rounds', round_row['id'], status='failed', fail_reason='expired')
    latest = s.get('road_control')
    if latest.get('opening_authorized') and h.reason(h.opening, s):
        _revoke_authorization(s, s.get('road_control'))


def authorize(s, d):
    _check_windows(s, s.require('road_control'))
    h.opening(s)
    r = s.require('road_control')
    need(r.get('sealed') and not r.get('raise_tasks'), 'ROAD_NOT_READY')
    s.put('road_control', opening_authorized=True)


def raise_barriers(s, d):
    _check_windows(s, s.require('road_control'))
    h.opening(s)
    r = s.require('road_control')
    need(r.get('opening_authorized') and not r.get('raise_tasks'), 'NO_OPEN_AUTHORIZATION')
    s.put('road_control', raise_tasks=list(SIDES), barrier_cycle=r.get('barrier_cycle', 0) + 1)


def entering(s):
    r = s.require('road_control')
    _check_windows(s, r)
    r = s.require('road_control')
    need(r.get('sealed') is False, 'ROAD_CLOSED')
    # Occupants already admitted do not invalidate roadway admissibility.
    m = h.stationary(s)
    need(m['angle'] == 0 and not r.get('isolated'), 'ROAD_POSITION_UNKNOWN')
    need(h.positions(s, 'barrier_receipts', 'up'), 'BARRIERS_NOT_UP')
    need(h.positions(s, 'deck_lockings', 'in', r['generation']), 'PINS_NOT_IN')
    need(r.get('channel_empty') is True and not h.vessel(s), 'CHANNEL_OCCUPIED_OR_UNKNOWN')
    need('gap_limit' in r, 'GAP_LIMIT_UNKNOWN')
    h.gap_gate(s, r['generation'])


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


def _round_receipts(s, round_row):
    rows = [x for x in s.all('inspection_receipts') if x['round'] == round_row['id']]
    return sorted(rows, key=lambda x: (x['completed_at'], x['seq']))


def inspect(s, d):
    """Open one time-boxed inspection round synthesized for the current generation."""
    r = s.require('road_control')
    gen = integer(d['generation'])
    need(gen == r['generation'], 'STALE_GENERATION')
    need(r.get('sealed') and h.stationary(s)['angle'] == 0, 'NOT_SEATED_AND_SEALED')
    need('gap_limit' in r, 'GAP_LIMIT_UNKNOWN')
    start, end = (integer(d['start']), integer(d['end']))
    need(start < end, 'EMPTY_WINDOW')
    need(s.at <= start, 'WINDOW_START_PAST')
    need(_active_round(s, gen) is None, 'INSPECTION_EXISTS')
    raw_scenarios, raw_checks = d['scenarios'], d['checks']
    if not isinstance(raw_scenarios, list) or not isinstance(raw_checks, list):
        raise ValueError('scenarios and checks must be lists')
    need(1 <= len(raw_scenarios) <= MAX_SCENARIOS, 'INVALID_SCENARIO_COUNT')
    need(1 <= len(raw_checks) <= MAX_CHECKS, 'INVALID_CHECK_COUNT')
    label_checks = any(x.get('kind') == 'label' for x in raw_checks)
    scenarios, scenario_ids = [], set()
    for item in raw_scenarios:
        sid = text(item['id'])
        need(sid not in scenario_ids, 'DUPLICATE_SCENARIO_ID')
        scenario_ids.add(sid)
        gaps = item['gaps']
        if not isinstance(gaps, dict) or set(gaps) != set(SIDES):
            raise ValueError('each scenario needs left/right signed gaps')
        scenario = {'id': sid,
                    'gaps': {side: exact(quantity(gaps[side], signed=True)) for side in SIDES}}
        if label_checks:
            if 'label' not in item:
                raise ValueError('label checks require a label on every scenario')
            scenario['label'] = text(item['label'])
        elif 'label' in item:
            scenario['label'] = text(item['label'])
        else:
            scenario['label'] = sid
        scenarios.append(scenario)
    checks, check_ids = [], set()
    for item in raw_checks:
        cid = text(item['id'])
        need(cid not in check_ids, 'DUPLICATE_CHECK_ID')
        check_ids.add(cid)
        kind = choice(item['kind'], ('label', 'side'))
        check = {'id': cid, 'kind': kind, 'seconds': integer(item['seconds'], 1)}
        if kind == 'side':
            check['side'] = choice(item['side'], SIDES)
        else:
            check['side'] = None
        checks.append(check)
    s.put('inspection_rounds', str(gen), generation=gen, start=start, end=end,
          scenarios=scenarios, checks=checks, status='active')


def inspection_receipt(s, d):
    """Record one named check actually completed this round; only facts narrow the scenarios."""
    r = s.require('road_control')
    gen = integer(d['generation'])
    need(gen == r['generation'], 'STALE_GENERATION')
    need(r.get('sealed') and h.stationary(s)['angle'] == 0, 'NOT_SEATED_AND_SEALED')
    round_row = _active_round(s, gen)
    need(round_row, 'NO_INSPECTION')
    check_id = text(d['id'])
    check = next((x for x in round_row['checks'] if x['id'] == check_id), None)
    need(check, 'UNKNOWN_CHECK')
    prior = _round_receipts(s, round_row)
    need(not any(x['check'] == check_id for x in prior), 'CHECK_DONE')
    if check['kind'] == 'side':
        reading = exact(quantity(d['reading'], signed=True))
        possible = [sc['gaps'][check['side']] for sc in round_row['scenarios']]
        need(any(reading == value for value in possible), 'IMPOSSIBLE_READING')
    else:
        reading = text(d['reading'])
        possible = {sc['label'] for sc in round_row['scenarios']}
        need(reading in possible, 'IMPOSSIBLE_READING')
    base = max([round_row['start']] + [x['completed_at'] for x in prior])
    earliest = base + check['seconds']
    need(s.at >= earliest, 'INSPECTION_NOT_DUE', earliest=earliest)
    need(s.at < round_row['end'], 'INSPECTION_WINDOW_EXPIRED')
    s.put('inspection_receipts', f"{round_row['id']}:{check_id}", round=round_row['id'],
          generation=gen, check=check_id, reading=reading, at=s.at,
          completed_at=s.at, duration=check['seconds'])
    if check['kind'] == 'side':
        # A precise check is an actual side gap witness and inherits the hard-evidence rules.
        s.put('gap_receipts', f"{gen}:{check['side']}", generation=gen,
              side=check['side'], gap=reading)
        _fail_round_on_hard_evidence(s, r, gen)
    updated = s.get('inspection_rounds', round_row['id'])
    if updated.get('status') != 'failed' and not h.round_state(s, updated)['remaining']:
        s.put('inspection_rounds', round_row['id'], status='failed',
              fail_reason='all_scenarios_excluded')


def project_round(s, round_row):
    """Recompute the executable checking policy and branch plan from the current receipts."""
    r = s.require('road_control')
    limit = fraction(r['gap_limit'])
    state = h.round_state(s, round_row)
    scenarios = {x['id']: x for x in round_row['scenarios']}
    receipts = _round_receipts(s, round_row)
    base = max([round_row['start']] + [x['completed_at'] for x in receipts])

    def within(remaining):
        return bool(remaining) and all(
            abs(fraction(scenarios[sid]['gaps'][side])) <= limit
            for sid in remaining for side in SIDES)

    def outcomes(check, remaining):
        groups = {}
        for sid in remaining:
            scenario = scenarios[sid]
            reading = (scenario['gaps'][check['side']] if check['kind'] == 'side'
                       else scenario['label'])
            groups.setdefault(dumps(reading), {'reading': reading, 'scenarios': []})
            groups[dumps(reading)]['scenarios'].append(sid)
        return list(groups.values())

    def plan(remaining, used, dispatch_base):
        certifiable = within(remaining)
        node = {'remaining': list(remaining), 'used': sorted(used),
                'certifiable': certifiable,
                'earliest_authorization_at': dispatch_base if certifiable else None}
        candidates = []
        for check in round_row['checks']:
            cid = check['id']
            if cid in used:
                continue
            finish = dispatch_base + check['seconds']
            if finish >= round_row['end']:
                continue
            branches, opens, earliest = {}, 0, None
            for group in outcomes(check, remaining):
                child = plan(group['scenarios'], used | {cid}, finish)
                branches[dumps(group['reading'])] = dict(child, reading=group['reading'])
                branch_opens = len(group['scenarios']) if child['certifiable'] else child['opens']
                opens += branch_opens
                t = child['earliest_authorization_at']
                if t is not None:
                    earliest = t if earliest is None else min(earliest, t)
            candidates.append({'check': cid, 'finish_at': finish, 'opens': opens,
                               'earliest_authorization_at': earliest, 'branches': branches})
        # Default trade-off: maximize scenarios that can open this round, then earliest authority.
        candidates.sort(key=lambda c: (-c['opens'], c['earliest_authorization_at'] is None,
                                       c['earliest_authorization_at'] if
                                       c['earliest_authorization_at'] is not None else LIMIT,
                                       c['check']))
        node['candidates'] = candidates
        node['opens'] = (len(remaining) if certifiable else
                         max((c['opens'] for c in candidates), default=0))
        node['next_check'] = candidates[0]['check'] if candidates else None
        if not certifiable:
            reachable = [c['earliest_authorization_at'] for c in candidates
                         if c['earliest_authorization_at'] is not None]
            node['earliest_authorization_at'] = min(reachable) if reachable else None
        return node

    tree = plan(state['remaining'], {x['check'] for x in receipts}, base)
    chosen = tree['candidates'][0] if tree['candidates'] else None
    per_scenario = {}
    if chosen is not None:
        for branch in chosen['branches'].values():
            for sid in branch['remaining']:
                per_scenario[sid] = {'reading': branch['reading'],
                                     'certifiable': branch['certifiable'],
                                     'sealed_reason': None if branch['certifiable'] else 'cannot_finish_or_over_limit',
                                     'earliest_authorization_at': branch['earliest_authorization_at']}
    for sid in state['remaining']:
        per_scenario.setdefault(sid, {'reading': None, 'certifiable': False,
                                      'sealed_reason': state['effective_status'],
                                      'earliest_authorization_at': None})
    if state['certifiable']:
        earliest_now = s.at
    elif chosen is not None:
        earliest_now = chosen['earliest_authorization_at']
    else:
        earliest_now = None
    return {**state, 'policy': POLICY,
            'policy_rule': 'maximize scenarios certifiable before expiry, then earliest authorization',
            'dispatch_base': base, 'plan': tree,
            'next_check': tree['next_check'],
            'can_authorize': state['certifiable'],
            'earliest_authorization_at': earliest_now,
            'scenario_outcomes': per_scenario}


REGISTER = {'configure': configure}
EXECUTE = {'seal': seal, 'barrier': barrier, 'exceptional_barrier': lambda s, d: barrier(s, d, True),
           'unlock': unlock, 'pin': pin, 'gap': gap, 'inspect': inspect,
           'inspection_receipt': inspection_receipt,
           'authorize': authorize, 'raise': raise_barriers,
           'vehicle': vehicle, 'exceptional_vehicle': lambda s, d: vehicle(s, d, True),
           'pedestrian': pedestrian, 'conflict': conflict, 'inventory': inventory}
FACTS = {'barrier', 'exceptional_barrier', 'pin', 'gap', 'inspection_receipt', 'vehicle',
         'exceptional_vehicle', 'pedestrian', 'conflict', 'inventory', *REGISTER}
