import argparse
import json
import sqlite3
from pathlib import Path

from .demo import demo
from .model import Reject, pack, require
from .store import READS, WRITES, busy, connect, init, read, write


def parser():
    root = argparse.ArgumentParser(prog='python -m drydock')
    root.add_argument('--db', default=argparse.SUPPRESS)
    commands = root.add_subparsers(dest='group', required=True)

    def database(command):
        command.add_argument('--db', default=argparse.SUPPRESS)

    def query(command):
        command.add_argument('--scene', required=True)
        command.add_argument('--seq', type=int)
        command.add_argument('--request', type=Path)

    for name in ('init', 'demo', 'audit'):
        command = commands.add_parser(name)
        database(command)
        if name == 'audit':
            query(command)
    for subsystem in ('gate', 'basin', 'hull', 'plate'):
        group = commands.add_parser(subsystem)
        database(group)
        operations = group.add_subparsers(dest='operation', required=True)
        for action in sorted(WRITES.keys() | READS.keys()):
            name, operation = action.split()
            if name != subsystem:
                continue
            command = operations.add_parser(operation)
            database(command)
            if action in WRITES:
                command.add_argument('--request', required=True, type=Path)
            else:
                query(command)
    return root


def main():
    cli = parser()
    args = cli.parse_args()
    if not hasattr(args, 'db'):
        cli.error('--db is required')
    try:
        with connect(args.db) as db:
            if args.group == 'init':
                init(db)
                result = {'status': 'ok', 'schema_version': 1}
            elif args.group == 'demo':
                result = {'status': 'ok', 'scenarios': demo(db)}
            elif args.group == 'audit':
                result = read(db, args.scene, seq=args.seq)
            else:
                action = f'{args.group} {args.operation}'
                if action in WRITES:
                    request = json.loads(args.request.read_text(encoding='utf-8'))
                    require(request['action'] == action, 'ACTION_MISMATCH')
                    result = write(db, request)
                else:
                    payload = (json.loads(args.request.read_text(encoding='utf-8'))
                               if getattr(args, 'request', None) is not None else None)
                    result = read(db, args.scene, action, args.seq, payload=payload)
    except (Reject, KeyError, TypeError, OSError, json.JSONDecodeError, sqlite3.Error) as error:
        retry = isinstance(error, sqlite3.Error) and busy(error)
        result = {'status': 'retry' if retry else 'rejected',
                  'reason': 'DATABASE_BUSY' if retry else str(error)}
    print(pack(result))
    return {'rejected': 2, 'paused': 3, 'retry': 75}.get(result['status'], 0)


if __name__ == '__main__':
    raise SystemExit(main())
