"""Rebuild projections from accepted requests and compare with stored rows."""
import json

from .ledger import apply, decision, load, ready
from .model import TABLES, Denied, dumps


def replay(db, seq):
    rows = {}
    for number, system, verb, raw in db.execute(
            'SELECT seq,system,verb,request FROM events WHERE accepted=1 AND seq<=? ORDER BY seq', (seq,)):
        rows = apply(rows, number, system, verb, json.loads(raw)).rows
    return rows


def audit(db):
    ready(db)
    db.execute('BEGIN')
    try:
        seq, rejected = db.execute('SELECT coalesce(max(seq),0),coalesce(sum(1-accepted),0) FROM events').fetchone()
        try:
            expected = replay(db, seq)
            actual = load(db)
            differences = [f'{k[0]}/{k[1]}' for k in sorted(expected.keys() | actual.keys())
                           if dumps(expected.get(k)) != dumps(actual.get(k))]
            for table in TABLES:
                for key, version, number in db.execute(f'SELECT id,version,seq FROM {table}'):
                    row = actual[table, key]
                    if (version, number) != (row['version'], row['seq']):
                        differences.append(f'{table}/{key}:metadata')
        except (Denied, KeyError, TypeError, ValueError) as error:
            differences = [getattr(error, 'code', str(error))]
        return decision('AUDIT_DIFFERENCE' if differences else 'OK', seq,
                        differences=differences, rejected=rejected)
    finally:
        db.rollback()
