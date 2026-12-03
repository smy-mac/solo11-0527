"""Water evidence, window adjudication and witnessed channel occupancy."""
from . import handover as h
from .model import (Denied, angle, choice, exact, fraction, integer, interpolate,
                    interval, need, nodes, quantity, text)

DIRECTIONS = ('left', 'right')


def configure(s, d):
    lo = quantity(d['min_width'], positive=True)
    hi = quantity(d['max_width'], positive=True)
    if lo > hi:
        raise ValueError('invalid widths')
    s.put('clearance', nodes=nodes(d['nodes'], increasing=True), min_width=exact(lo),
          max_width=exact(hi), margin=exact(quantity(d['margin'], positive=True)))


def register_vessel(s, d):
    key = text(d['id'])
    need(not h.vessel(s) or h.vessel(s)['vessel'] != key, 'VESSEL_INSIDE')
    s.put('vessels', key, height=exact(quantity(d['height'], positive=True)),
          width=exact(quantity(d['width'], positive=True)), direction=choice(d['direction'], DIRECTIONS))


def water(s, d):
    key = text(d['id'])
    start, end = interval(d)
    offset = exact(quantity(d['offset'], signed=True))
    need(not s.get('water_levels', key), 'WATER_ID_EXISTS')
    parent = d.get('replaces')
    if parent is not None:
        prior = s.require('water_levels', text(parent))
        need(prior['version'] == integer(d['replaces_version'], 1), 'VERSION_CONFLICT')
        need(prior['start'] <= start < end <= prior['end'], 'INVALID_REPLACEMENT')
        need(all(part['water'] == [parent] or parent in part['water']
                 for part in coverage(s, start, end)), 'INVALID_REPLACEMENT')
    s.put('water_levels', key, start=start, end=end, offset=offset, replaces=parent)
    for seg in s.all('motion_segments'):
        if seg.get('clearance') and seg['start'] < end and start < seg['end']:
            s.put('motion_segments', seg['id'], dispute_evidence=seg.get('dispute_evidence', []) + [key])


def coverage(s, start, end):
    evidence = [w for w in s.all('water_levels') if w['start'] < end and start < w['end']]
    cuts = sorted({start, end} | {x for w in evidence for x in (w['start'], w['end']) if start < x < end})
    parts = []
    for a, b in zip(cuts, cuts[1:]):
        active = [w for w in evidence if w['start'] <= a < w['end']]
        replaced = {w['replaces'] for w in active}
        live = sorted(w['id'] for w in active if w['id'] not in replaced)
        parts.append({'start': a, 'end': b, 'water': live})
    return parts


def clearance(s, ship, position, start, end):
    config = s.require('clearance')
    width = fraction(ship['width'])
    need(fraction(config['min_width']) <= width <= fraction(config['max_width']), 'WIDTH_OUTSIDE')
    base = interpolate(config['nodes'], position) - fraction(ship['height'])
    parts = coverage(s, start, end)
    for part in parts:
        keys = part['water']
        part['evidence'] = [s.get('water_levels', key) for key in keys]
        if len(keys) == 1:
            margin = base - fraction(s.get('water_levels', keys[0])['offset'])
            part['margin'] = exact(margin)
            part['code'] = 'OK' if margin >= fraction(config['margin']) else 'CLEARANCE_LOW'
        else:
            part['code'] = 'WATER_CONFLICT' if keys else 'WATER_GAP'
    return parts


def certify(parts):
    for part in parts:
        need(part['code'] == 'OK', part['code'], coverage=parts)


def apply(s, d):
    key, ship = text(d['id']), text(d['vessel'])
    s.require('vessels', ship)
    need(not s.get('applications', key), 'APPLICATION_EXISTS')
    s.put('applications', key, vessel=ship, priority=integer(d['priority']), status='pending')


def window(s, d):
    key = text(d['id'])
    application = s.require('applications', key)
    need(application['status'] == 'pending', 'APPLICATION_ALREADY_DECIDED')
    ship = s.require('vessels', application['vessel'])
    position = angle(d['angle'])
    start, end = interval(d)
    need(s.at <= start, 'WINDOW_IN_PAST')
    parts = clearance(s, ship, position, start, end)
    certify(parts)
    s.put('navigation_passes', key, vessel=ship['id'], vessel_version=ship['version'],
          direction=ship['direction'], angle=position, start=start, end=end, status='window', coverage=parts)
    s.put('applications', key, status='issued')


def enter(s, d):
    key = text(d['id'])
    p = s.require('navigation_passes', key)
    need(p['status'] == 'window' and p['start'] <= s.at < p['end'], 'WINDOW_INACTIVE')
    need(not h.vessel(s), 'CHANNEL_OCCUPIED')
    road = s.get('road_control')
    need(road.get('channel_empty') is True and not road.get('channel_isolated'), 'CHANNEL_UNKNOWN')
    ship = s.require('vessels', p['vessel'])
    need(ship['version'] == p['vessel_version'], 'VESSEL_VERSION_CHANGED')
    need(choice(d['side'], DIRECTIONS) == ship['direction'], 'WRONG_SIDE')
    m = h.stationary(s)
    need(m.get('held') is True, 'BRAKE_UNPROVEN')
    h.closed_road(s)
    parts = clearance(s, ship, m['angle'], s.at, p['end'])
    certify(parts)
    s.put('navigation_passes', key, status='inside', entry=parts, entered_at=s.at)


def exceptional_enter(s, d):
    key, ship_id = text(d['id']), text(d['vessel'])
    ship = s.require('vessels', ship_id)
    side = choice(d['side'], DIRECTIONS)
    need(not h.vessel(s), 'CHANNEL_OCCUPIED')
    old = s.get('navigation_passes', key)
    need(not old or (old['status'] in ('window', 'cancelled', 'expired') and
         old['vessel'] == ship_id), 'PASS_EXISTS')
    record = s.put('incidents', f'navigation:{s.seq}', reason=text(d['reason']), object=key)
    s.put('navigation_passes', key, vessel=ship_id, vessel_version=ship['version'],
          status='inside', direction=side, violation=record['id'], entered_at=s.at,
          prior_status=old.get('status'))
    s.put('road_control', channel_isolated=True)


def clear(s, d):
    key = text(d['id'])
    p = s.require('navigation_passes', key)
    need(p['status'] == 'inside', 'VESSEL_NOT_INSIDE')
    need(choice(d['side'], DIRECTIONS) != p['direction'], 'WRONG_SIDE')
    s.put('navigation_passes', key, status='clear', cleared_at=s.at, restricted=False)
    control = s.get('road_control')
    if not control.get('channel_conflict'):
        s.put('road_control', channel_empty=True, channel_isolated=False)


def cancel(s, d):
    key = text(d['id'])
    app = s.require('applications', key)
    p = s.get('navigation_passes', key)
    need(not p or p['status'] == 'window', 'CANNOT_CANCEL_PASS')
    need(app['status'] in ('pending', 'issued'), 'APPLICATION_INACTIVE')
    s.put('applications', key, status='cancelled')
    if p:
        s.put('navigation_passes', key, status='cancelled')


def expire(s, d):
    key = text(d['id'])
    p = s.require('navigation_passes', key)
    need(p['status'] == 'window' and s.at >= p['end'], 'WINDOW_NOT_EXPIRABLE')
    s.put('navigation_passes', key, status='expired')
    s.put('applications', key, status='expired')


def assess(s, p, position, start, end):
    try:
        ship = s.require('vessels', p['vessel'])
        return clearance(s, ship, position, start, end)
    except Denied as error:
        return [{'code': error.code}]


def refresh(s):
    for p in s.all('navigation_passes'):
        if p['status'] == 'inside':
            position = s.get('mechanical_evidence').get('angle')
            parts = ([{'code': 'ANGLE_UNKNOWN'}] if position is None else
                     assess(s, p, position, s.at, s.at + 1))
            restricted = bool(p.get('violation') or p.get('position_unknown') or any(x['code'] != 'OK' for x in parts))
            # Normalize a point assessment so advancing the clock alone does not version it.
            for part in parts:
                part.pop('start', None)
                part.pop('end', None)
            if parts != p.get('current') or restricted != p.get('restricted'):
                s.put('navigation_passes', p['id'], current=parts, restricted=restricted)
        elif p['status'] == 'window' and s.request.get('op') in ('water', 'configure', 'vessel'):
            parts = assess(s, p, p['angle'], p['start'], p['end'])
            stale = s.get('vessels', p['vessel']).get('version') != p['vessel_version']
            if parts != p.get('coverage') or stale != p.get('vessel_stale', False):
                s.put('navigation_passes', p['id'], coverage=parts, vessel_stale=stale)


def protect(s, a, b, start, end):
    p = h.vessel(s)
    if not p:
        return []
    current = assess(s, p, a, s.at, s.at + 1)
    parts = assess(s, p, min(a, b), start, end)
    if b < a:
        certify(current)
        certify(parts)
    else:
        for part in current + parts:
            need(part['code'] in ('OK', 'CLEARANCE_LOW'), part['code'], coverage=parts)
        initial = assess(s, p, a, start, start + 1)
        for part in initial:
            need(part['code'] in ('OK', 'CLEARANCE_LOW'), part['code'], coverage=initial)
        baseline = fraction(initial[0]['margin'])
        for part in parts:
            need(part['code'] == 'OK' or fraction(part['margin']) >= baseline,
                 'CLEARANCE_WORSENS', coverage=parts)
    return parts


def conflict(s, d):
    p = s.require('navigation_passes', text(d['id']))
    need(p['status'] == 'inside', 'VESSEL_NOT_INSIDE')
    s.put('incidents', f'navigation:{s.seq}', object=p['id'], reason=text(d['reason']))
    s.put('navigation_passes', p['id'], position_unknown=True)
    s.put('road_control', channel_isolated=True, channel_conflict=True)


def inventory(s, d):
    r = s.require('road_control')
    need(r.get('channel_conflict') or r.get('channel_empty') is not True, 'NO_POSITION_CONFLICT')
    p = h.vessel(s)
    need(d['inside'] == (p['id'] if p else None), 'INVENTORY_MISMATCH')
    if p:
        s.put('navigation_passes', p['id'], position_unknown=False)
    s.put('road_control', channel_empty=True, channel_conflict=False, channel_isolated=bool(p and p.get('violation')))


REGISTER = {'configure': configure, 'vessel': register_vessel, 'water': water}
EXECUTE = {'apply': apply, 'window': window, 'enter': enter, 'clear': clear, 'cancel': cancel,
           'expire': expire, 'exceptional_enter': exceptional_enter, 'conflict': conflict, 'inventory': inventory}
FACTS = {'enter', 'clear', 'exceptional_enter', 'conflict', 'inventory', *REGISTER}
