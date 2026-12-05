"""Command-line interface for the offline operating book."""
import argparse
import sqlite3
from contextlib import closing

from .audit import audit
from .demo import run
from .ledger import SCHEMA_VERSION, SYSTEMS, connect, decision, initialize, query, read_request, submit
from .model import dumps


def parser():
    root = argparse.ArgumentParser(description='单叶合成可动桥离线交接簿')
    root.add_argument('--db', help='SQLite 数据库路径')
    top = root.add_subparsers(dest='system', required=True)
    top.add_parser('init', help='建立版本化空库')
    top.add_parser('demo', help='运行三次合成交接')
    top.add_parser('audit', help='重放事实并核对投影')
    for system, module in SYSTEMS.items():
        verbs = top.add_parser(system).add_subparsers(dest='verb', required=True)
        for verb, ops in [('register', ('opening', *module.REGISTER)), ('execute', (*module.EXECUTE, 'dispute'))]:
            child = verbs.add_parser(verb, description='操作：' + ', '.join(ops))
            child.add_argument('file', help='JSON 请求文件')
        child = verbs.add_parser('query')
        child.add_argument('--entity', help='表或表/实体 ID')
        child.add_argument('--seq', type=int, help='截至提交序号')
        child.add_argument('--at', type=int, help='查询时点')
    return root


def main(argv=None):
    root = parser()
    args = root.parse_args(argv)
    if not args.db and args.system != 'demo':
        root.error('--db is required')
    try:
        if args.system == 'demo':
            result = run(args.db)
        else:
            with closing(connect(args.db)) as db:
                if args.system == 'init':
                    initialize(db)
                    result = decision('OK', schema_version=SCHEMA_VERSION)
                elif args.system == 'audit':
                    result = audit(db)
                elif args.verb == 'query':
                    result = query(db, args.entity, args.seq, args.at)
                else:
                    result = submit(db, args.system, args.verb, read_request(args.file))
        code = 0 if result['code'] == 'OK' else 1
    except (ValueError, TypeError, KeyError, OSError) as error:
        result, code = decision('INVALID_ARGUMENT', message=str(error)), 2
    except sqlite3.Error as error:
        result, code = decision('STORAGE_RETRY', message=str(error)), 3
    print(dumps(result))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
