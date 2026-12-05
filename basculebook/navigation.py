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
    need(not active_convoy(s), 'CONVOY_ACTIVE')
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
    need(not p.get('convoy_id'), 'CONVOY_EXIT_BY_OBSERVATION')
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
    convoy = active_convoy(s)
    if convoy is not None:
        # Mechanics plan and actual segment report both re-enter here at their
        # own processing time; the stored plan never replaces this recheck.
        return convoy_protect(s, convoy, a, b, start, end)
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


def inventory(s, d):
    r = s.require('road_control')
    need(r.get('channel_conflict') or r.get('channel_empty') is not True, 'NO_POSITION_CONFLICT')
    p = h.vessel(s)
    need(d['inside'] == (p['id'] if p else None), 'INVENTORY_MISMATCH')
    if p:
        s.put('navigation_passes', p['id'], position_unknown=False)
    s.put('road_control', channel_empty=True, channel_conflict=False, channel_isolated=bool(p and p.get('violation')))


# ---------------------------------------------------------------------------
# Same-direction small convoys.
#
# A convoy groups several stable vessels, each with its own version-pinned
# window pass.  One named arrival receipt accepts the whole team: every member
# is re-adjudicated against the actual stationary bridge angle over the
# remainder of its window, under the same brake and road-closure gates as a
# single entry.
#
# Exit evidence is a set of anonymous (candidate-set) observations.  A receipt
# proves exactly one boat; the only admissible readings are injective
# assignments of observations to distinct member vessels inside their
# candidate sets.  The book never writes a hull number onto an anonymous
# receipt: attribution is a derived matching conclusion, and only a named
# supplement (itself a fact) may shrink a receipt's candidate range.
#
# The evidence standard selected for mechanical signing is ``attributed``:
# a lowering motion is signed only when the whole evidence set admits one
# unique assignment, so every exit is traceable to a member.  The weaker
# group conclusion (the receipts as a set rule out members) is still computed
# and exposed by queries, and the clearance floor always uses the conservative
# set of members the evidence cannot rule out.
# ---------------------------------------------------------------------------

EVIDENCE_POLICY = 'attributed'


def active_convoy(s):
    return next((c for c in s.all('convoys') if c.get('status') == 'active'), None)


def convoy_receipts(s, convoy_id):
    return [r for r in s.all('exit_observations')
            if r.get('convoy') == convoy_id and r.get('kind', 'receipt') == 'receipt']


def _matching_saturates(member_ids, observations, excluded=None):
    """Whether every observation can be assigned a distinct candidate member.

    When ``excluded`` is given that member is held unused, which tests whether
    a valid reading exists in which that boat is still under the bridge.
    """
    available = [m for m in member_ids if m != excluded]
    match = {}  # member id -> observation index

    def augment(oi, seen):
        for member in observations[oi]['candidates']:
            if member not in available or member in seen:
                continue
            seen.add(member)
            if member not in match or augment(match[member], seen):
                match[member] = oi
                return True
        return False

    return all(augment(oi, set()) for oi in range(len(observations)))


def enumerate_assignments(member_ids, observations, limit=2):
    """Return up to ``limit`` injective assignments as {observation_id: member}."""
    ordered = sorted(range(len(observations)),
                     key=lambda i: len(observations[i]['candidates']))
    found, assignment, used = [], {}, set()

    def backtrack(k):
        if len(found) >= limit:
            return
        if k == len(ordered):
            found.append(dict(assignment))
            return
        oi = ordered[k]
        obs = observations[oi]
        for member in obs['candidates']:
            if member not in member_ids or member in used:
                continue
            used.add(member)
            assignment[obs['id']] = member
            backtrack(k + 1)
            del assignment[obs['id']]
            used.discard(member)
            if len(found) >= limit:
                return

    backtrack(0)
    return found


def convoy_analysis(s, convoy):
    """Full evidence adjudication for one convoy (read-only)."""
    member_ids = [m['vessel'] for m in convoy.get('members', [])]
    observations = convoy_receipts(s, convoy['id'])
    feasible = _matching_saturates(member_ids, observations) if observations else True
    readings = enumerate_assignments(member_ids, observations, limit=2)
    unique = len(readings) == 1
    assignment = readings[0] if unique else {}
    # A member is proven out only when no saturating reading leaves it unused.
    proven_out = [m for m in member_ids
                  if not _matching_saturates(member_ids, observations, excluded=m)]
    possible_inside = [m for m in member_ids if m not in proven_out]
    return {
        'convoy': convoy['id'],
        'member_ids': member_ids,
        'observations': [
            {'id': o['id'], 'side': o['side'], 'candidates': list(o['candidates']),
             'candidate_history': [dict(h) for h in o.get('candidate_history', [])]}
            for o in observations],
        'feasible': feasible,
        'assignment_count': len(readings) if len(readings) < 2 else '2+',
        'unique_assignment': unique,
        'assignment': dict(assignment),
        'proven_out': proven_out,
        'possible_inside': possible_inside,
        'attribution_resolved': unique and len(assignment) == len(observations),
        'unresolved_observations': [] if unique else [o['id'] for o in observations],
        'policy': {
            'group': {
                'standard': 'whole-receipt-set exclusion',
                'authorizes': True,
                'references': [o['id'] for o in observations],
                'attribution_blank': True,
                'proven_out': proven_out,
                'possible_inside': possible_inside,
            },
            'attributed': {
                'standard': 'traceable single-vessel attribution',
                'authorizes': unique,
                'assignment': dict(assignment),
                'missing': [] if unique else [o['id'] for o in observations],
            },
        },
    }


def _candidate_list(value, member_ids, *, shrink_from=None):
    need(isinstance(value, list) and value, 'OBSERVATION_CANDIDATES_REQUIRED')
    candidates, seen = [], set()
    for raw in value:
        member = text(raw)
        need(member in member_ids, 'OBSERVATION_CANDIDATE_UNKNOWN', candidate=member)
        need(member not in seen, 'OBSERVATION_CANDIDATE_DUPLICATE', candidate=member)
        seen.add(member)
        candidates.append(member)
    if shrink_from is not None:
        need(set(candidates) <= set(shrink_from), 'NARROW_NOT_SUBSET')
        need(set(candidates) != set(shrink_from), 'NARROW_NOT_SHRINKED')
    return candidates


def convoy_enter(s, d):
    cid = text(d['id'])
    side = choice(d['side'], DIRECTIONS)
    need(not s.get('convoys', cid), 'CONVOY_EXISTS')
    active = active_convoy(s)
    need(active is None, 'CONVOY_ALREADY_ACTIVE', convoy=active['id'] if active else None)
    need(not h.vessel(s), 'CHANNEL_OCCUPIED')
    road = s.get('road_control')
    need(road.get('channel_empty') is True and not road.get('channel_isolated'), 'CHANNEL_UNKNOWN')
    motion = h.stationary(s)
    need(motion.get('held') is True, 'BRAKE_UNPROVEN')
    h.closed_road(s)
    raw_members = d['members']
    need(isinstance(raw_members, list) and len(raw_members) >= 1, 'CONVOY_MEMBERS_REQUIRED')
    pass_ids, seen_passes = [], set()
    for raw in raw_members:
        pid = text(raw)
        need(pid not in seen_passes, 'CONVOY_MEMBER_DUPLICATE', pass_id=pid)
        seen_passes.add(pid)
        pass_ids.append(pid)
    required_margin = fraction(s.require('clearance')['margin'])
    members, entries = [], {}
    for pid in pass_ids:
        p = s.require('navigation_passes', pid)
        need(p['status'] == 'window' and not p.get('convoy_id'),
             'CONVOY_MEMBER_NOT_WINDOW', pass_id=pid, status=p["status"])
        ship = s.require('vessels', p['vessel'])
        need(ship['version'] == p['vessel_version'], 'VESSEL_VERSION_CHANGED')
        need(p['direction'] == side and ship['direction'] == side, 'WRONG_SIDE', pass_id=pid)
        need(p['start'] <= s.at < p['end'], 'WINDOW_INACTIVE', pass_id=pid)
        # Same entry side, the actual witnessed bridge angle and the remainder
        # of this member's own approved window: the convoy acceptance is one
        # atomic re-adjudication, so any failure aborts the whole team.
        parts = clearance(s, ship, motion['angle'], s.at, p['end'])
        certify(parts)
        entries[pid] = parts
        members.append({
            'pass': pid,
            'vessel': ship['id'],
            'vessel_version': ship['version'],
            'window_angle': p['angle'],
            'start': p['start'],
            'end': p['end'],
            'height': ship['height'],
            'width': ship['width'],
            'margin_required': exact(required_margin),
            'state': 'inside',
            'entered_at': s.at,
        })
    convoy = s.put('convoys', cid, status='active', direction=side, entry_side=side,
                   members=members, observation_ids=[], adjudication=None, created_at=s.at)
    for member in members:
        s.put('navigation_passes', member['pass'], status='inside', convoy_id=cid,
              entry=entries[member['pass']], entered_at=s.at)
    return convoy


def convoy_observe(s, d):
    oid = text(d['id'])
    cid = text(d['convoy'])
    side = choice(d['side'], DIRECTIONS)
    convoy = s.require('convoys', cid)
    need(convoy.get('status') == 'active', 'CONVOY_NOT_ACTIVE', convoy=cid)
    need(not s.get('exit_observations', oid), 'OBSERVATION_EXISTS', observation=oid)
    need(side != convoy['entry_side'], 'OBSERVATION_WRONG_BANK', observation=oid)
    member_ids = [m['vessel'] for m in convoy['members']]
    candidates = _candidate_list(d['candidates'], member_ids)
    receipts = convoy_receipts(s, cid)
    prospective = [{'id': o['id'], 'candidates': o['candidates']} for o in receipts]
    prospective.append({'id': oid, 'candidates': candidates})
    need(_matching_saturates(member_ids, prospective), 'EXIT_EVIDENCE_UNMATCHABLE',
         convoy=cid, member_ids=member_ids,
         observations=[{'id': o['id'], 'candidates': o['candidates']} for o in prospective])
    row = s.put('exit_observations', oid, kind='receipt', convoy=cid, side=side,
                candidates=candidates, observed_at=s.at,
                candidate_history=[{'candidates': list(candidates), 'at': s.at,
                                     'kind': 'report'}])
    s.put('convoys', cid, observation_ids=convoy.get('observation_ids', []) + [oid])
    adjudicate_convoy(s, convoy)
    return row


def convoy_narrow(s, d):
    supplement_id = text(d['id'])
    target_id = text(d['observation'])
    need(not s.get('exit_observations', supplement_id), 'SUPPLEMENT_EXISTS', supplement=supplement_id)
    target = s.require('exit_observations', target_id)
    need(target.get('kind', 'receipt') == 'receipt', 'NARROW_TARGET_NOT_RECEIPT', observation=target_id)
    convoy = s.require('convoys', target['convoy'])
    need(convoy.get('status') == 'active', 'CONVOY_NOT_ACTIVE', convoy=convoy['id'])
    member_ids = [m['vessel'] for m in convoy['members']]
    new_candidates = _candidate_list(d['candidates'], member_ids, shrink_from=target['candidates'])
    receipts = convoy_receipts(s, convoy['id'])
    prospective = [{'id': o['id'],
                    'candidates': new_candidates if o['id'] == target_id else o['candidates']}
                   for o in receipts]
    need(_matching_saturates(member_ids, prospective), 'EXIT_EVIDENCE_UNMATCHABLE',
         convoy=convoy['id'], member_ids=member_ids,
         observations=[{'id': o['id'], 'candidates': o['candidates']} for o in prospective])
    history = target.get('candidate_history', []) + [
        {'candidates': list(new_candidates), 'at': s.at, 'kind': 'supplement',
         'supplement': supplement_id}]
    s.put('exit_observations', target_id, candidates=new_candidates, candidate_history=history,
          last_supplement=supplement_id)
    s.put('exit_observations', supplement_id, kind='supplement', convoy=convoy['id'],
          target=target_id, side=target.get('side'), candidates=list(new_candidates), at=s.at)
    adjudicate_convoy(s, convoy)
    return s.get('exit_observations', supplement_id)


def adjudicate_convoy(s, convoy):
    """Derive traceable exit attribution from a unique full reading.

    Only the uniquely determined assignment moves member passes to ``clear``;
    ambiguous evidence leaves every member physically occupied in the ledger.
    """
    analysis = convoy_analysis(s, convoy)
    if not analysis['unique_assignment']:
        return analysis
    assigned = analysis['assignment']  # observation id -> member vessel id
    by_vessel = {vessel: obs_id for obs_id, vessel in assigned.items()}
    updated = []
    for member in convoy['members']:
        member = dict(member)
        obs_id = by_vessel.get(member['vessel'])
        if obs_id and member.get('state') != 'out':
            member.update(state='out', proven_by=obs_id, adjudicated_at=s.at)
            s.put('navigation_passes', member['pass'], status='clear', cleared_at=s.at,
                  convoy_attribution=obs_id, restricted=False)
        updated.append(member)
    all_out = all(m['state'] == 'out' for m in updated)
    fields = {'members': updated, 'adjudication': dict(assigned)}
    if all_out:
        fields.update(status='closed', closed_at=s.at)
        control = s.get('road_control')
        if not control.get('channel_conflict'):
            s.put('road_control', channel_empty=True, channel_isolated=False)
    s.put('convoys', convoy['id'], **fields)
    return analysis


def _check_member_parts(parts, threshold):
    for part in parts:
        if part['code'] not in ('OK', 'CLEARANCE_LOW'):
            raise Denied(part['code'], coverage=parts)
        margin = fraction(part['margin'])
        need(margin >= threshold, 'CLEARANCE_LOW', coverage=parts,
             required=exact(threshold), margin=part['margin'])


def protect_convoy_member(s, member, a, b, start, end):
    ship = s.require('vessels', member['vessel'])
    need(ship['version'] == member['vessel_version'], 'VESSEL_VERSION_CHANGED',
         vessel=member['vessel'])
    threshold = fraction(member['margin_required'])
    current = assess(s, {'vessel': member['vessel']}, a, s.at, s.at + 1)
    parts = assess(s, {'vessel': member['vessel']}, min(a, b), start, end)
    if b < a:
        # Lowering: the lowest angle of the move is the binding one.
        _check_member_parts(current, threshold)
        _check_member_parts(parts, threshold)
    else:
        for part in current + parts:
            need(part['code'] in ('OK', 'CLEARANCE_LOW'), part['code'], coverage=parts)
        initial = assess(s, {'vessel': member['vessel']}, a, start, start + 1)
        for part in initial:
            need(part['code'] in ('OK', 'CLEARANCE_LOW'), part['code'], coverage=initial)
        baseline = fraction(initial[0]['margin'])
        for part in parts:
            need(part['code'] == 'OK' or fraction(part['margin']) >= baseline,
                 'CLEARANCE_WORSENS', coverage=parts)
        _check_member_parts(parts, threshold)
    return parts


def convoy_protect(s, convoy, a, b, start, end, policy=EVIDENCE_POLICY):
    """Clearance gate shared by mechanics ``plan`` and ``segment`` reporting."""
    analysis = convoy_analysis(s, convoy)
    need(analysis['feasible'], 'EXIT_EVIDENCE_UNMATCHABLE', convoy=convoy['id'],
         observations=analysis['observations'])
    members_by_vessel = {m['vessel']: m for m in convoy['members']}
    # Conservative physical floor: every boat the receipts cannot rule out is
    # treated as still under the leaf, checked against its own approved
    # threshold at the angles/range of this very motion.
    checked = [members_by_vessel[vid] for vid in analysis['possible_inside']
               if vid in members_by_vessel]
    parts = []
    for member in checked:
        parts.extend(protect_convoy_member(s, member, a, b, start, end))
    if policy == 'attributed':
        need(analysis['attribution_resolved'], 'CONVOY_ATTRIBUTION_REQUIRED',
             convoy=convoy['id'],
             unresolved=analysis['unresolved_observations'],
             observations=analysis['observations'],
             policy=analysis['policy']['attributed'])
    return parts


REGISTER = {'configure': configure, 'vessel': register_vessel, 'water': water}
EXECUTE = {'apply': apply, 'window': window, 'enter': enter, 'clear': clear, 'cancel': cancel,
           'expire': expire, 'exceptional_enter': exceptional_enter, 'conflict': conflict, 'inventory': inventory,
           'convoy_enter': convoy_enter, 'convoy': convoy_enter, 'convoy_arrival': convoy_enter,
           'convoy_observe': convoy_observe, 'convoy_exit': convoy_observe,
           'convoy_receipt': convoy_observe,
           'convoy_narrow': convoy_narrow, 'convoy_supplement': convoy_narrow,
           'convoy_attribute': convoy_narrow}
FACTS = {'enter', 'clear', 'exceptional_enter', 'conflict', 'inventory', *REGISTER,
         'convoy_enter', 'convoy', 'convoy_arrival',
         'convoy_observe', 'convoy_exit', 'convoy_receipt',
         'convoy_narrow', 'convoy_supplement', 'convoy_attribute'}
