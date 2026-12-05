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
    m, o = current(s, d)
    need(not m.get('fault') and not m.get('maintenance'), 'MECHANICAL_PENDING')
    sh = shape(s, m, o, d)
    need(sh['start'] >= s.at, 'SEGMENT_IN_PAST')
    h.movement(s)
    peak = drive(s, sh)
    need(not m.get('stationary') or m.get('held'), 'BRAKE_UNPROVEN')
    leaf = s.require('bridge_leaves')
    # Plan-time adjudication: for an active convoy this applies the selected
    # attribution evidence standard and rechecks every still-possible member
    # against its own original clearance threshold over this segment's range.
    parts = navigation.protect(s, sh['from'], sh['to'], sh['start'], sh['end'])
    s.put('motion_orders', o['id'], plan=dict(sh, leaf_version=leaf['version'], table=leaf['table'],
          torque=peak, clearance=parts, issued=s.at), status='active')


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
        # Actual segment report re-runs the convoy clearance/evidence gate at
        # the reporting time; the stored plan and its clearance result do not
        # substitute for this live adjudication.
        parts = navigation.protect(s, sh['from'], sh['to'], sh['start'], sh['end'])
        cap = fraction(leaf['motors'][sh['direction']]['power'])
        need(average <= cap, 'MOTION_POWER', demand=exact(average), capacity=exact(cap))
    except Denied as error:
        if not exceptional:
            raise
        violation = {'code': error.code, **error.details}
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


REGISTER = {'configure': configure}
EXECUTE = {'order': order, 'plan': plan, 'resume': plan, 'segment': record_segment,
           'interrupt': lambda s, d: record_segment(s, d, True), 'stop': stop, 'brake': brake,
           'repair': repair, 'locate': locate, 'conflict': conflict, 'maintenance': maintenance,
           'install': install, 'revise': revise}
FACTS = {'segment', 'interrupt', 'stop', 'brake', 'repair', 'locate', 'conflict', 'install', *REGISTER}
