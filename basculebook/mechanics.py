"""Mechanical calibration, motion orders, witnessed segments and fault recovery."""
from . import handover as h, navigation
from .model import (Denied, angle, choice, exact, fraction, integer, interpolate,
                    interval, need, nodes, quantity, text)


def motors(d):
    return {direction: {field: exact(quantity(d[direction][field], positive=True))
                        for field in ('torque', 'power')} for direction in ('up', 'down')}


def configure(s, d):
    need(not s.get('bridge_leaves'), 'MECHANICAL_CONFIG_EXISTS')
    low, high = angle(d['low']), angle(d['high'])
    table = nodes(d['nodes'])
    if low != 0 or not low < high or table[0][0] > low or table[-1][0] < high:
        raise ValueError('table must cover the stops including closed angle 0')
    s.put('balance_tables', '1', nodes=table, counterweight=exact(quantity(d['counterweight'], positive=True)),
          leaf_mass=exact(quantity(d['leaf_mass'], positive=True)))
    s.put('bridge_leaves', low=low, high=high, closed=0, motors=motors(d['motors']),
          friction=exact(quantity(d['friction'])), brake=exact(quantity(d['brake'], positive=True)), table='1')
    if 'thermal' in d:
        account = d['thermal']
        limit = quantity(account['limit'], positive=True)
        used = quantity(account['used'])
        s.put('thermal_account', 'bridge', limit=exact(limit), used=exact(used))
    m = s.get('mechanical_evidence')
    if m.get('angle') is not None:
        need(low <= m['angle'] <= high, 'STOP_RANGE')
        if m.get('held') and not holding(s, m['angle'])[0]:
            s.put('mechanical_evidence', held=False)


def holding(s, position):
    leaf = s.require('bridge_leaves')
    points = s.require('balance_tables', leaf['table'])['nodes']
    required = abs(interpolate(points, position))
    capacity = fraction(leaf['brake'])
    return required <= capacity, {'demand': exact(required), 'capacity': exact(capacity), 'table': leaf['table']}


def order(s, d):
    key, target = text(d['id']), angle(d['target'])
    m = h.stationary(s)
    leaf = s.require('bridge_leaves')
    need(not s.get('motion_orders', key), 'ORDER_EXISTS')
    need(leaf['low'] <= target <= leaf['high'] and target != m['angle'], 'TARGET_RANGE')
    h.movement(s)
    s.put('motion_orders', key, target=target, status='active', next_segment=1, plan=None)
    s.put('mechanical_evidence', order=key)


def current(s, d):
    key = text(d['id'])
    m = s.require('mechanical_evidence')
    o = s.require('motion_orders', key)
    need(m.get('order') == key and o['status'] != 'complete', 'ORDER_INACTIVE')
    return m, o


def shape(s, m, o, d, last=False):
    a, b = angle(d['from']), angle(d['to'])
    start, end = interval(d)
    number = integer(d['segment'], 1)
    direction = choice(d['direction'], ('up', 'down'))
    need(number == o['next_segment'], 'SEGMENT_SEQUENCE')
    need(a == m.get('angle'), 'SEGMENT_START_UNKNOWN' if m.get('angle') is None else 'SEGMENT_START_CHANGED')
    need(start >= m.get('last_end', 0), 'SEGMENT_OVERLAP')
    leaf = s.require('bridge_leaves')
    need(leaf['low'] <= min(a, b) <= max(a, b) <= leaf['high'], 'STOP_RANGE')
    if not last:
        need((direction == 'up' and a < b <= o['target']) or
             (direction == 'down' and a > b >= o['target']), 'SEGMENT_DIRECTION')
    else:
        need((direction == 'up' and b >= a) or (direction == 'down' and b <= a), 'SEGMENT_DIRECTION')
    return {'from': a, 'to': b, 'start': start, 'end': end, 'segment': number, 'direction': direction}


def drive(s, sh):
    leaf = s.require('bridge_leaves')
    a, b = sorted((sh['from'], sh['to']))
    points = s.require('balance_tables', leaf['table'])['nodes']
    angles = [a, b] + [p for p, _ in points if a < p < b]
    peak = max(abs(interpolate(points, p)) for p in angles) + fraction(leaf['friction'])
    limit = fraction(leaf['motors'][sh['direction']]['torque'])
    need(peak <= limit, 'DRIVE_TORQUE', demand=exact(peak), capacity=exact(limit))
    return exact(peak)


def plan(s, d):
    if s.get('thermal_account'):
        return thermal_plan(s, d)
    m, o = current(s, d)
    need(not m.get('fault') and not m.get('maintenance'), 'MECHANICAL_PENDING')
    sh = shape(s, m, o, d)
    need(sh['start'] >= s.at, 'SEGMENT_IN_PAST')
    h.movement(s)
    peak = drive(s, sh)
    need(not m.get('stationary') or m.get('held'), 'BRAKE_UNPROVEN')
    leaf = s.require('bridge_leaves')
    parts = navigation.protect(s, sh['from'], sh['to'], sh['start'], sh['end'])
    s.put('motion_orders', o['id'], plan=dict(sh, leaf_version=leaf['version'], table=leaf['table'],
          torque=peak, clearance=parts, issued=s.at), status='active')


def thermal_plan(s, d):
    """Sign only the next segment, after proving a worst-case course can finish.

    The account is never pre-charged. A permit authorizes exactly one reportable
    segment (its worst-case upper bound); the rest of the course is retained only
    as proof that the order can still be completed, and must be re-decided after
    the actual energy report comes back.
    """
    m, o = current(s, d)
    need(not m.get('fault') and not m.get('maintenance'), 'MECHANICAL_PENDING')
    need(not m.get('stationary') or m.get('held'), 'BRAKE_UNPROVEN')
    h.movement(s)
    leaf = s.require('bridge_leaves')
    account = s.require('thermal_account')
    limit = fraction(account['limit'])
    used = fraction(account['used'])
    target = o['target']
    need(isinstance(d.get('candidates'), list) and d['candidates'], 'THERMAL_CANDIDATES_REQUIRED')
    need('deadline' in d, 'THERMAL_DEADLINE')
    deadline = integer(d['deadline'])
    need(deadline >= s.at, 'THERMAL_DEADLINE')
    candidates = candidate_set(s, d)
    first_floor = max(s.at, m.get('last_end', 0))
    first_segment = o['next_segment']
    course, causes = search_course(s, candidates, m['angle'], used, limit, target,
                                   deadline, first_floor)
    if not course:
        code = next((value for value in causes.values() if value != 'THERMAL_BUDGET'),
                    'THERMAL_BUDGET' if causes else 'THERMAL_COURSE')
        raise Denied(code, target=target, deadline=deadline, causes=causes,
                     used=exact(used), limit=exact(limit))
    # Global segment numbers run across successive permits on the same order.
    for number, part in enumerate(course):
        part['segment'] = first_segment + number
    chosen = [part['key'] for part in course]
    previous = s.get('thermal_permits', o['id'])
    history = [] if not previous else previous.get('history', []) + [{
        'segment': previous['authorized']['segment'], 'energy': previous['authorized']['energy'],
        'from': previous['authorized']['from'], 'to': previous['authorized']['to'],
        'status': previous.get('status'), 'delivered': previous.get('delivered', 0)}]
    s.put('thermal_permits', o['id'], target=target, deadline=deadline, status='issued',
          leaf_version=leaf['version'], used_at_issue=exact(used), course=course,
          authorized=dict(course[0], reportable=True, source='permit'),
          support_course=[dict(part, reportable=False, source='support') for part in course[1:]],
          alternatives={key: dict(candidate_record(value), reportable=False, source='alternative')
                        for key, value in candidates.items() if key not in chosen},
          issued=s.at, delivered=0, history=history)
    s.put('motion_orders', o['id'], plan=segment_plan(s, course[0], leaf, s.at, o['id']),
          status='active')


def candidate_record(value):
    return {'key': value['key'], 'from': value['from'], 'to': value['to'],
            'start': value['start'], 'end': value['end'], 'direction': value['direction'],
            'energy': exact(fraction(value['energy']) if isinstance(value['energy'], dict)
            else value['energy'])}


def candidate_set(s, d):
    raw = d.get('candidates')
    need(isinstance(raw, list) and raw, 'THERMAL_CANDIDATES_REQUIRED')
    leaf = s.require('bridge_leaves')
    result = {}
    for item in raw:
        key = text(item['key'])
        need(key not in result, 'THERMAL_CANDIDATE_DUPLICATE')
        a, b = angle(item['from']), angle(item['to'])
        start, end = interval(item)
        direction = choice(item['direction'], ('up', 'down'))
        energy = quantity(item['energy'])
        need(leaf['low'] <= min(a, b) <= max(a, b) <= leaf['high'], 'STOP_RANGE')
        need((direction == 'up' and a < b) or (direction == 'down' and a > b),
             'SEGMENT_DIRECTION')
        result[key] = {'key': key, 'from': a, 'to': b, 'start': start, 'end': end,
                       'direction': direction, 'energy': energy}
    return result


def segment_capable(s, part, leaf):
    """All pre-existing per-segment gates: drive torque, motor power and vessel protection."""
    sh = {key: part[key] for key in ('from', 'to', 'start', 'end', 'direction')}
    torque = drive(s, sh)
    duration = part['end'] - part['start']
    cap = fraction(leaf['motors'][part['direction']]['power'])
    average = part['energy'] / duration
    need(average <= cap, 'MOTION_POWER', demand=exact(average), capacity=exact(cap))
    parts = navigation.protect(s, part['from'], part['to'], part['start'], part['end'])
    return {'torque': torque, 'clearance': parts}


def toward(part, target):
    """A course never overshoots the order target."""
    if part['direction'] == 'down':
        return part['to'] >= target and part['from'] >= target
    return part['to'] <= target and part['from'] <= target


def wait_capable(s, part, following_start):
    """A stop-and-wait at an intermediate angle needs a proven hold and safe vessel cover."""
    if following_start <= part['end']:
        return
    allowed, check = holding(s, part['to'])
    need(allowed, 'THERMAL_HOLD', demand=check['demand'], capacity=check['capacity'])
    ship = h.vessel(s)
    if ship:
        navigation.certify(navigation.assess(s, ship, part['to'], part['end'], following_start))


def search_course(s, candidates, position, used, limit, target, deadline, first_floor):
    """Depth-first search over a named candidate set from the actual angle.

    Returns the worst-case course (earliest arrival, then least upper-bound energy)
    and per-start causes when none reaches the target. A course may stop and wait
    at an intermediate angle only when that angle can hold and the vessel stays safe.
    """
    leaf = s.require('bridge_leaves')
    keys = sorted(candidates, key=lambda key: (candidates[key]['start'],
                                               candidates[key]['end'], key))
    best, causes = (None, {})

    def finish(path, spent):
        nonlocal best
        order = (path[-1]['end'], spent, tuple(part['key'] for part in path))
        if best is None or order < best[0]:
            best = (order, [dict(part) for part in path])

    def walk(path, spent):
        last = path[-1]
        try:
            segment_capable(s, last, leaf)
        except Denied as error:
            return error.code
        if last['to'] == target:
            if last['end'] > deadline:
                return 'THERMAL_DEADLINE'
            finish(path, spent)
            return None
        failure = None
        for key in keys:
            part = candidates[key]
            if not toward(part, target):
                continue
            if any(previous['key'] == part['key'] for previous in path):
                continue
            if part['from'] != last['to'] or part['start'] < last['end']:
                continue
            if part['end'] > deadline:
                continue
            try:
                wait_capable(s, last, part['start'])
            except Denied as error:
                failure = failure or error.code
                continue
            if spent + part['energy'] > limit:
                failure = failure or 'THERMAL_BUDGET'
                continue
            path.append(part)
            result = walk(path, spent + part['energy'])
            path.pop()
            failure = failure or result
        return failure

    ship = h.vessel(s)
    for key in keys:
        part = candidates[key]
        if not toward(part, target):
            continue
        if part['from'] != position or part['start'] < first_floor:
            continue
        # The vessel waits at the actual angle until this first segment starts.
        if ship and part['start'] > s.at:
            navigation.certify(navigation.assess(s, ship, position, s.at, part['start']))
        if part['end'] > deadline:
            causes[key] = 'THERMAL_DEADLINE'
            continue
        if used + part['energy'] > limit:
            causes[key] = 'THERMAL_BUDGET'
            continue
        failure = walk([part], used + part['energy'])
        if failure:
            causes[key] = failure
    return (best[1] if best else None), causes


def segment_plan(s, part, leaf, issued, order_key):
    sh = {key: part[key] for key in ('from', 'to', 'start', 'end', 'direction')}
    torque = drive(s, sh)
    parts = navigation.protect(s, part['from'], part['to'], part['start'], part['end'])
    number = s.require('motion_orders', order_key)['next_segment']
    need(number == part['segment'], 'SEGMENT_SEQUENCE')
    return dict(sh, segment=number, leaf_version=leaf['version'], table=leaf['table'],
                torque=torque, clearance=parts, issued=issued, thermal=order_key)


def record_segment(s, d, exceptional=False):
    m, o = current(s, d)
    sh = shape(s, m, o, d, last=exceptional)
    need(sh['end'] == s.at, 'SEGMENT_END_MISMATCH')
    energy = quantity(d['energy'])
    average = energy / (sh['end'] - sh['start'])
    leaf = s.require('bridge_leaves')
    p = o.get('plan')
    parts, violation, peak = [], None, None
    try:
        need(not m.get('fault') and not m.get('maintenance'), 'MECHANICAL_PENDING')
        need(p and p['leaf_version'] == leaf['version'], 'STALE_MOTION_PLAN')
        need(all(p[key] == value for key, value in sh.items()), 'SEGMENT_PLAN_MISMATCH')
        h.movement(s)
        peak = drive(s, sh)
        need(not m.get('stationary') or m.get('held'), 'BRAKE_UNPROVEN')
        parts = navigation.protect(s, sh['from'], sh['to'], sh['start'], sh['end'])
        cap = fraction(leaf['motors'][sh['direction']]['power'])
        need(average <= cap, 'MOTION_POWER', demand=exact(average), capacity=exact(cap))
        budget_check(s, p, sh, energy, exceptional)
    except Denied as error:
        if not exceptional:
            raise
        violation = {'code': error.code, **error.details}
    account = s.get('thermal_account')
    overrun = False
    if account:
        account = s.require('thermal_account')
        balance = fraction(account['used'])
        overrun = exceptional and balance + energy > fraction(account['limit'])
        if exceptional:
            s.put('thermal_account', 'bridge', used=exact(balance + energy))
            if overrun and not account.get('overrun'):
                s.put('thermal_account', 'bridge',
                      overrun=dict(segment=f"{o['id']}:{sh['segment']}", at=s.at,
                                   energy=exact(energy), used=exact(balance + energy),
                                   cause=violation['code'] if violation else None))
            ticket = s.get('thermal_permits', o['id']) if p and p.get('thermal') else None
            if ticket and ticket.get('delivered', 0) < sh['segment']:
                advance_permit(s, ticket, sh)
    if exceptional:
        s.put('incidents', f'mechanical:{s.seq}', object=o['id'], reason=text(d['reason']), violation=violation)
    s.put('motion_segments', f"{o['id']}:{sh['segment']}", **sh, order=o['id'], energy=exact(energy),
          average_power=exact(average), torque=peak, table=leaf['table'], leaf_version=leaf['version'],
          clearance=parts, interrupted=exceptional, violation=violation)
    s.put('motion_orders', o['id'], next_segment=sh['segment'] + 1, plan=None,
          status='fault' if exceptional else 'active')
    s.put('mechanical_evidence', angle=None if exceptional else sh['to'], last_angle=sh['to'],
          stationary=exceptional, held=False, fault=exceptional, last_end=sh['end'],
          generation=m['generation'] + int(exceptional), located=False, repaired=False,
          energy=exact(fraction(m['energy']) + energy))


def budget_check(s, p, sh, energy, exceptional):
    """Permitted or legacy segment reports must stay inside one heat account."""
    account = s.get('thermal_account')
    if not account:
        return
    limit = fraction(account['limit'])
    if exceptional:
        # An interruption records what actually happened; the over-run admission
        # happens after the violation is captured, and is idempotent per segment.
        return
    need(p.get('thermal'), 'THERMAL_PERMIT_REQUIRED')
    ticket = s.get('thermal_permits', p['thermal'])
    need(ticket and ticket['status'] in ('issued', 'active'), 'THERMAL_PERMIT_REQUIRED')
    need(ticket['leaf_version'] == p['leaf_version'], 'STALE_MOTION_PLAN')
    entry = next((part for part in ticket['course'] if part['segment'] == sh['segment']), None)
    need(entry and all(entry[key] == sh[key] for key in
         ('from', 'to', 'start', 'end', 'direction')), 'SEGMENT_PLAN_MISMATCH')
    balance = fraction(account['used'])
    need(balance + energy <= limit, 'THERMAL_BUDGET',
         used=exact(balance), energy=exact(energy), limit=exact(limit))
    s.put('thermal_account', 'bridge', used=exact(balance + energy))
    s.put('thermal_permits', ticket['id'], status='delivered',
          delivered_segments=ticket.get('delivered_segments', []) + [sh['segment']],
          delivered_at=s.at, used_after=exact(balance + energy))


def advance_permit(s, ticket, sh):
    remaining = [part for part in ticket['course'] if part['segment'] > sh['segment']]
    s.put('thermal_permits', ticket['id'], status='fault',
          delivered_segments=ticket.get('delivered_segments', []) + [sh['segment']],
          remaining_course=remaining)


def generation(s, d):
    m = s.require('mechanical_evidence')
    need(integer(d['generation']) == m['generation'], 'STALE_GENERATION')
    return m


def brake(s, d):
    m = generation(s, d)
    pos = angle(d['angle'])
    if 'id' in d:
        need(text(d['id']) == m.get('order'), 'ORDER_INACTIVE')
    need(pos == m.get('angle') and (not m.get('fault') or m.get('located')), 'ANGLE_UNKNOWN')
    need(m.get('stationary') is True, 'NOT_STOPPED')
    allowed, check = holding(s, pos)
    s.put('brake_receipts', str(s.seq), generation=m['generation'], angle=pos, accepted_hold=allowed, check=check)
    recovered = allowed and m.get('located') and m.get('repaired')
    fault = m.get('fault', False) and not recovered
    s.put('mechanical_evidence', held=allowed, fault=bool(fault), brake_evidence=str(s.seq))
    o = s.get('motion_orders', m.get('order'))
    if allowed and not fault and o and o['status'] != 'complete':
        s.put('motion_orders', o['id'], status='complete' if pos == o['target'] else 'active')


def stop(s, d):
    m = generation(s, d)
    pos = angle(d['angle'])
    need(not m.get('fault') and pos == m.get('angle'), 'ANGLE_UNKNOWN')
    s.put('mechanical_evidence', stationary=True, held=False)


def repair(s, d):
    m = generation(s, d)
    need(m.get('stationary'), 'NOT_STOPPED')
    s.require('bridge_leaves')
    fields = {'brake': exact(quantity(d['brake'], positive=True))}
    if 'motors' in d:
        fields['motors'] = motors(d['motors'])
    s.put('bridge_leaves', **fields)
    s.put('mechanical_evidence', repaired=True, held=False)


def locate(s, d):
    m = generation(s, d)
    pos = angle(d['angle'])
    leaf = s.require('bridge_leaves')
    need(m.get('fault'), 'NO_POSITION_CONFLICT')
    need(leaf['low'] <= pos <= leaf['high'], 'STOP_RANGE')
    s.put('mechanical_evidence', angle=pos, last_angle=pos, located=True, stationary=True, held=False)


def conflict(s, d):
    m = generation(s, d)
    s.put('incidents', f'mechanical:{s.seq}', reason=text(d['reason']), object='bridge')
    s.put('mechanical_evidence', angle=None, fault=True, held=False, located=False,
          repaired=False, stationary=True, generation=m['generation'] + 1)


def maintenance(s, d):
    m = generation(s, d)
    r = s.get('road_control')
    need(m.get('stationary') and not m.get('fault') and (m.get('held') or
         (m.get('angle') == 0 and h.positions(s, 'deck_lockings', 'in', r.get('generation')))), 'MAINTENANCE_UNSAFE')
    s.put('mechanical_evidence', maintenance=True)


def install(s, d):
    m = generation(s, d)
    need(m.get('maintenance'), 'NO_MAINTENANCE')
    leaf = s.require('bridge_leaves')
    points = nodes(d['nodes'])
    if points[0][0] > leaf['low'] or points[-1][0] < leaf['high']:
        raise ValueError('table must cover stops')
    key = str(int(leaf['table']) + 1)
    s.put('balance_tables', key, nodes=points, replaces=leaf['table'],
          counterweight=exact(quantity(d['counterweight'], positive=True)),
          leaf_mass=exact(quantity(d['leaf_mass'], positive=True)))
    s.put('bridge_leaves', table=key)
    allowed, check = holding(s, m['angle'])
    s.put('mechanical_evidence', maintenance=False, held=bool(m.get('held') and allowed), hold_check=check)


def revise(s, d):
    m, o = current(s, d)
    target = angle(d['target'])
    leaf = s.require('bridge_leaves')
    need(m.get('angle') is not None and leaf['low'] <= target <= leaf['high'] and target != m['angle'], 'TARGET_RANGE')
    s.put('motion_orders', o['id'], target=target, plan=None,
          previous_targets=o.get('previous_targets', []) + [o['target']])
    if s.get('thermal_permits', o['id']):
        s.put('thermal_permits', o['id'], status='superseded')



def thermal_view(permit, account):
    """Read-only distinction between the authorized report and its support proof."""
    authorized = None
    if permit.get('status') in ('issued', 'active'):
        entry = permit['course'][0] if permit.get('course') else permit['authorized']
        authorized = dict(candidate_record(entry), segment=entry['segment'],
                          reportable=True, source='permit')
    return {
        'authorized': authorized,
        'support_course': [dict(candidate_record(part), segment=part['segment'],
                                reportable=False, source='support')
                           for part in permit.get('support_course', [])],
        'alternatives': permit.get('alternatives', {}),
        'delivered_segments': permit.get('delivered_segments', []),
        'used_at_issue': permit.get('used_at_issue'),
        'account_used': account.get('used'),
        'status': permit.get('status'),
    }


REGISTER = {'configure': configure}
EXECUTE = {'order': order, 'plan': plan, 'resume': plan, 'segment': record_segment,
           'interrupt': lambda s, d: record_segment(s, d, True), 'stop': stop, 'brake': brake,
           'repair': repair, 'locate': locate, 'conflict': conflict, 'maintenance': maintenance,
           'install': install, 'revise': revise}
FACTS = {'segment', 'interrupt', 'stop', 'brake', 'repair', 'locate', 'conflict', 'install', *REGISTER}
