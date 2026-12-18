import argparse
import asyncio
import json
import os
import socket
import sys
from pathlib import Path

from .core import Core
from .service import MAX_LINE, authorized, notify, serve, socket_path
from .vault import IntegrityError, encode


def call(request, path):
    data = encode(request).encode() + b'\n'
    if len(data) > MAX_LINE:
        raise ValueError('request too large')
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(7)
        client.connect(str(path))
        if not authorized(client):
            raise PermissionError('wrong service owner')
        client.sendall(data)
        with client.makefile('rb') as reader:
            return json.loads(reader.readline(MAX_LINE))


def main():
    parser = argparse.ArgumentParser(description='OMA local memory service')
    parser.add_argument('command', choices=('serve', 'recover', 'status', 'request', 'interact'))
    parser.add_argument('--vault', type=Path, default=os.environ.get('OMA_MEMORY_VAULT'))
    args = parser.parse_args()
    os.umask(0o077)
    if args.command in ('serve', 'recover'):
        if args.vault is None:
            if os.path.lexists(Path.home() / 'JARVIS-Memory'):
                parser.error('Move the previous vault to ~/OMA-Memory or set OMA_MEMORY_VAULT explicitly.')
            args.vault = Path.home() / 'OMA-Memory'
        try:
            if args.command == 'serve':
                asyncio.run(serve(args.vault, socket_path()))
            else:
                core = Core(args.vault, recover=True)
                try:
                    print(encode(core.status()))
                finally:
                    core.close()
        except BlockingIOError:
            parser.exit(1, 'Vault already in use.\n')
        except (OSError, IntegrityError, ValueError, KeyError, TypeError) as exc:
            notify(f'Startup failed ({type(exc).__name__})')
            parser.exit(1)
        return
    try:
        if args.command == 'request':
            request = json.loads(sys.stdin.buffer.read(MAX_LINE + 1))
        elif args.command == 'interact':
            request = {'op': 'interact', 'text': input()}
        else:
            request = {'op': 'status'}
        response = call(request, socket_path())
        print(json.dumps(response, ensure_ascii=False, indent=2))
        if not response['ok']:
            parser.exit(1)
    except (OSError, EOFError, KeyError, ValueError) as exc:
        parser.exit(1, f'Cannot complete request ({type(exc).__name__}). Check input and service status.\n')


if __name__ == '__main__':
    main()
