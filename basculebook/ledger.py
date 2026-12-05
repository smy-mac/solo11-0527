"""Versioned SQLite storage and the public transactional write/query interface."""
import json
import sqlite3
from pathlib import Path

from . import handover, mechanics, navigation, road
from .model import TABLES, Denied, State, dispute, dumps, integer, need, open_book, text

SYSTEMS = {'mechanical': mechanics, 'navigation': navigation, 'road': road}
SCHEMA_VERSION = 1


def connect(path):
    db = sqlite3.connect(path, isolation_level=None, timeout=0.2)
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('PRAGMA busy_timeout=200')
    return db


def initialize(db):
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if version == SCHEMA_VERSION:
        return
    if version != 0:
        raise ValueError(f'unsupported schema version {version}')
    db.execute('BEGIN IMMEDIATE')
    try:
        db.execute('CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY, at INTEGER NOT NULL, '
                   'system TEXT NOT NULL, verb TEXT NOT NULL, request TEXT NOT NULL, result TEXT NOT NULL, '
                   'accepted INTEGER NOT NULL CHECK(accepted IN (0,1)))')
        db.execute('CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, body TEXT NOT NULL, '
                   'seq INTEGER NOT NULL REFERENCES events(seq))')
        db.execute('CREATE TABLE IF NOT EXISTS facts (identity TEXT PRIMARY KEY, source TEXT NOT NULL, '
                   'receipt TEXT NOT NULL, body TEXT NOT NULL, seq INTEGER NOT NULL UNIQUE REFERENCES events(seq), '
                   'UNIQUE(source,receipt))')
        for table in TABLES:
            db.execute(f'CREATE TABLE IF NOT EXISTS {table} (id TEXT PRIMARY KEY, version INTEGER NOT NULL, '
                       'seq INTEGER NOT NULL REFERENCES events(seq), payload TEXT NOT NULL)')
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS single_vessel_inside ON navigation_passes("
                   "json_extract(payload,'$.status')) WHERE json_extract(payload,'$.status')='inside' "
                   "AND json_extract(payload,'$.convoy_id') IS NULL")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS single_vehicle_per_section ON vehicle_occupancies("
                   "json_extract(payload,'$.section')) WHERE json_extract(payload,'$.status')='section'")
        db.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
        db.commit()
    except BaseException:
        db.rollback()
        raise


def ready(db):
    if db.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION:
        raise ValueError('run init or demo first')


def load(db):
    return {(table, key): json.loads(payload) for table in TABLES
            for key, payload in db.execute(f'SELECT id,payload FROM {table} ORDER BY id')}


def operation(system, verb, op):
    if system not in SYSTEMS or verb not in ('register', 'execute'):
        raise ValueError('invalid system or verb')
    module = SYSTEMS[system]
    if verb == 'register' and op == 'opening':
        return open_book, True
    if verb == 'execute' and op == 'dispute':
        return dispute, True
    choices = module.REGISTER if verb == 'register' else module.EXECUTE
    if op not in choices:
        raise ValueError(f'unknown operation {op}')
    return choices[op], op in module.FACTS


def validate(system, verb, request):
    if not isinstance(request, dict):
        raise ValueError('request must be an object')
    text(request['request_id'])
    op = text(request['op'])
    integer(request['at'])
    expected, data = request['expected_versions'], request['data']
    if not isinstance(expected, dict) or not isinstance(data, dict):
        raise ValueError('expected_versions and data must be objects')
    for target, version in expected.items():
        table, _, key = target.partition('/')
        if table not in TABLES or not key:
            raise ValueError(f'invalid version target {target}')
        integer(version)
    _, fact = operation(system, verb, op)
    if fact:
        text(request['source_id'])
        text(request['receipt_id'])
    # Facts with recurring measurements use explicit ordinals independent of request keys.
    def numeric_strings(value):
        if type(value) is float:
            raise ValueError('JSON floats are unsupported')
        if isinstance(value, dict):
            for item in value.values():
                numeric_strings(item)
        elif isinstance(value, list):
            for item in value:
                numeric_strings(item)
    numeric_strings(request)
    return fact


def identity(system, request):
    op, d = request['op'], request['data']
    if op == 'opening':
        return dumps(['bridge', 'opening'])
    convoy_kinds = {'convoy_enter': 'convoy_enter', 'convoy': 'convoy_enter',
                    'convoy_arrival': 'convoy_enter',
                    'convoy_observe': 'convoy_observe', 'convoy_exit': 'convoy_observe',
                    'convoy_receipt': 'convoy_observe',
                    'convoy_narrow': 'convoy_narrow', 'convoy_supplement': 'convoy_narrow',
                    'convoy_attribute': 'convoy_narrow'}
    if op in convoy_kinds:
        return dumps(['bridge', system, convoy_kinds[op], d['id']])
    number = integer(d.get('action_no', 1), 1)
    kind = {'interrupt': 'segment', 'exceptional_enter': 'enter', 'exceptional_vehicle': 'vehicle',
            'exceptional_barrier': 'barrier'}.get(op, op)
    if kind == 'segment':
        return dumps(['bridge', system, kind, d['id'], d['segment']])
    if kind in ('enter', 'clear', 'water'):
        return dumps(['bridge', system, kind, d['id']])
    return dumps(['bridge', system, kind, d.get('id'), d.get('side'), d.get('position'),
                  d.get('generation'), d.get('cycle'), d.get('trip'), d.get('visit'),
                  d.get('section'), d.get('action'), number])


def apply(rows, seq, system, verb, request):
    fn, fact = operation(system, verb, request['op'])
    context = request if fact else {key: value for key, value in request.items()
                                    if key not in ('source_id', 'receipt_id')}
    state = State(dict(rows), context, seq)
    if request['op'] not in ('opening', 'configure', 'vessel', 'water', 'apply', 'window', 'cancel', 'expire'):
        state.require('opening')
    fn(state, request['data'])
    navigation.refresh(state)
    handover.refresh(state)
    return state


def result_at(db, seq):
    return json.loads(db.execute('SELECT result FROM events WHERE seq=?', (seq,)).fetchone()[0])


def decision(code, seq=None, **fields):
    return dict(code=code, seq=seq, objects={}, affected=[], evidence=[], missing=[], **fields)


def submit(db, system, verb, request):
    ready(db)
    fact = validate(system, verb, request)
    body = dumps([None if request['op'] == 'opening' else system, verb, request])
    db.execute('BEGIN IMMEDIATE')
    try:
        result = transact(db, system, verb, request, body, fact)
        db.commit()
        return result
    except BaseException:
        db.rollback()
        raise


def transact(db, system, verb, request, body, fact):
    rid = request['request_id']
    previous = db.execute('SELECT body,seq FROM requests WHERE id=?', (rid,)).fetchone()
    if previous:
        return (result_at(db, previous[1]) if previous[0] == body else
                decision('REQUEST_CONFLICT', previous[1]))
    seq = db.execute('SELECT coalesce(max(seq),0)+1 FROM events').fetchone()[0]
    clock = db.execute('SELECT coalesce(max(at),0) FROM events WHERE accepted=1').fetchone()[0]
    rows = load(db)
    changed = {}
    key = evidence = None
    target = request['data'].get('id', 'bridge')
    try:
        if fact:
            key = identity(system, request)
            evidence = dumps({k: request[k] for k in ('op', 'at', 'source_id', 'receipt_id', 'data')})
            old = db.execute('SELECT body,seq FROM facts WHERE identity=?', (key,)).fetchone()
            if old and old[0] == evidence:
                db.execute('INSERT INTO requests VALUES (?,?,?)', (rid, body, old[1]))
                return result_at(db, old[1])
            need(not old, 'OPENING_EXISTS' if request['op'] == 'opening' else 'FACT_CONFLICT')
            reused = db.execute('SELECT seq FROM facts WHERE source=? AND receipt=?',
                                (request['source_id'], request['receipt_id'])).fetchone()
            need(not reused, 'RECEIPT_REUSED')
        need(request['at'] >= clock, 'TIME_REGRESSION', clock=clock)
        for name, expected in request['expected_versions'].items():
            table, entity = name.split('/', 1)
            actual = rows.get((table, entity), {}).get('version', 0)
            need(actual == expected, 'VERSION_CONFLICT', entity=name, expected=expected, actual=actual)
        changed = apply(rows, seq, system, verb, request).changed
        result = decision('OK', seq, target=target)
        result['affected'] = [f'{table}/{entity}' for table, entity in changed]
        result['objects'] = {f'{table}/{entity}': row['version'] for (table, entity), row in changed.items()}
        for (table, _), row in changed.items():
            if table == 'brake_receipts' and not row['accepted_hold']:
                result['missing'].append('BRAKE_CAPACITY')
                result['details'] = row['check']
    except Denied as error:
        changed = {}
        result = decision(error.code, seq, target=target, details=error.details)
        result['missing'] = [error.code]
    evidence_rows = dict(rows)
    evidence_rows.update(changed)
    result['evidence'] = [{'object': f'{table}/{entity}', 'version': row['version'],
                           'source_id': row['source_id'], 'receipt_id': row['receipt_id']}
                          for (table, entity), row in evidence_rows.items() if 'source_id' in row]
    accepted = result['code'] == 'OK'
    db.execute('INSERT INTO events VALUES (?,?,?,?,?,?,?)',
               (seq, request['at'], system, verb, dumps(request), dumps(result), accepted))
    for (table, entity), row in changed.items():
        db.execute(f'INSERT INTO {table} VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET '
                   'version=excluded.version,seq=excluded.seq,payload=excluded.payload',
                   (entity, row['version'], seq, dumps(row)))
    if accepted and fact:
        db.execute('INSERT INTO facts VALUES (?,?,?,?,?)',
                   (key, request['source_id'], request['receipt_id'], evidence, seq))
    db.execute('INSERT INTO requests VALUES (?,?,?)', (rid, body, seq))
    return result_at(db, seq)


def query(db, entity=None, seq=None, at=None):
    from .audit import replay
    ready(db)
    db.execute('BEGIN')
    try:
        latest = db.execute('SELECT coalesce(max(seq),0) FROM events').fetchone()[0]
        seq = latest if seq is None else integer(seq, 0, latest)
        clock = db.execute('SELECT coalesce(max(at),0) FROM events WHERE accepted=1 AND seq<=?', (seq,)).fetchone()[0]
        at = clock if at is None else integer(at)
        rows = load(db) if seq == latest else replay(db, seq)
        s = State(rows, {'at': at})
        applications = sorted(s.all('applications'), key=lambda a: (-a['priority'], a['seq'], a['id']))
        objects = {}
        for (table, key), row in rows.items():
            label = f'{table}/{key}'
            if entity is not None and entity not in (label, table):
                continue
            if table == 'navigation_passes' and row['status'] == 'window' and row['end'] <= at:
                row = dict(row, effective_status='expired')
            elif table == 'navigation_passes' and row['status'] == 'inside' and at == clock:
                # Persisted point assessment is authoritative at the selected snapshot clock.
                row = dict(row, window_expired='end' in row and row['end'] <= at)
            elif table == 'navigation_passes' and row['status'] == 'inside':
                position = s.get('mechanical_evidence').get('angle')
                current = (navigation.assess(s, row, position, at, at + 1) if position is not None
                           else [{'code': 'ANGLE_UNKNOWN'}])
                row = dict(row, query_assessment=current,
                           query_restricted=bool(row.get('violation') or row.get('position_unknown') or any(p['code'] != 'OK' for p in current)),
                           window_expired='end' in row and row['end'] <= at)
            elif table == 'convoys':
                row = dict(row, analysis=navigation.convoy_analysis(s, row))
            objects[label] = row
        result = decision('OK', seq, at=at, clock=clock, queue=[a['id'] for a in applications if a['status'] == 'pending'])
        result['objects'] = objects
        if entity is not None and not objects:
            result.update(code='MISSING_ENTITY', missing=[entity])
        if entity is None:
            result['history'] = [json.loads(row[0]) for row in db.execute(
                'SELECT result FROM events WHERE seq<=? AND accepted=0 ORDER BY seq', (seq,))]
        return result
    finally:
        db.rollback()


def read_request(path):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError('duplicate JSON key')
        return result

    def invalid_number(value):
        raise ValueError(f'invalid JSON number {value}')

    return json.loads(Path(path).read_text(encoding='utf-8'), object_pairs_hook=unique,
                      parse_float=invalid_number, parse_constant=invalid_number)
