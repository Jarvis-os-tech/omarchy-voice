"""One request per private Unix connection. No filesystem work on the audio event loop."""
import fcntl
import asyncio
import json
import os
import re
import signal
import socket
import struct
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timezone
from itertools import islice
from pathlib import Path

from .core import Core, check_id
from .notes import instant
from .vault import IntegrityError, encode, private_dir

MAX_LINE = 65536


def socket_path():
    # The service is local to the logged-in user, not a system-wide daemon.
    return Path(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}') / 'oma-memory/service.sock'


def peak_rss_kib():
    # ru_maxrss may include the launcher's high-water mark across exec on Linux.
    with open('/proc/self/status') as status:
        return next(int(line.split()[1]) for line in status if line.startswith('VmHWM:'))


def query_text(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 4096:
        raise ValueError('invalid query')
    return value.strip()


def number(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError('invalid bound')
    return value


def when(request):
    date = request.get('as_of')
    if date is not None:
        return instant(date).astimezone(timezone.utc).isoformat()


def interact(core, request):
    """Local owner's explicit text interaction. Never interpret provider/tool data here."""
    text = query_text(request['text'])
    if text.casefold() in ('show trash', 'show deleted memories', 'what did you delete?'):
        return dispatch(core, {'op': 'trash'})
    if text.casefold() in ('show status', 'memory status', 'show pending requests'):
        return core.status()
    if match := re.fullmatch(r'(?:summarize|summary for) (\d{4}-\d{2}-\d{2})', text, re.I):
        return dispatch(core, {'op': 'daily', 'day': match[1]})
    if match := re.fullmatch(r'(?:sources? for|what changed about) (mem_\w+)', text, re.I):
        return dispatch(core, {'op': 'provenance', 'memory_id': match[1]})
    if match := re.fullmatch(r'edit (mem_\w+) to (.+)', text, re.I):
        r = core.require(match[1])
        if r['status'] != 'active':
            return core.lifecycle('edit_trash', match[1], text=match[2])
        return core.record({'text': match[2]}, replace=match[1], version=r['version'])
    action = re.fullmatch(r'(forget|restore|delete permanently|inspect|approve|deny)\s+(.+)', text, re.I)
    if action:
        verb, target = action[1].casefold(), action[2].strip()
        if verb in ('approve', 'deny'):
            return core.consent(target, verb == 'approve')
        if verb == 'inspect' and target in core.pending:
            return dispatch(core, {'op': 'pending', 'event_id': target})
        if target not in core.records:
            options = [r for r in core.records.values() if (r['status'] == 'active') == (verb in ('forget', 'inspect'))
                       and target.casefold() in r['text'].casefold()]
            if len(options) != 1 or verb == 'delete permanently':
                return {'operation': 'REQUEST_CONFIRMATION', 'candidates': [r['memory_id'] for r in options[:10]]}
            target = options[0]['memory_id']
        if verb == 'inspect':
            return core.require(target)
        return core.lifecycle('purge' if verb == 'delete permanently' else verb, target)
    if re.match(r'^(?:what|when|who|why|how|where|recall|show|find|which)\b', text, re.I) or text.endswith('?'):
        return dispatch(core, {'op': 'search', 'query': text, 'conversation_id': 'local'})
    return core.record({'text': text})


def dispatch(core, request):
    op = request['op']
    if op == 'status':
        if request.get('health_only') is True:
            return {'healthy': core.healthy and not core.vault.failed}
        return {**core.status(), 'peak_rss_kib': peak_rss_kib()}
    if not core.healthy or core.vault.failed:
        raise IntegrityError('offline: owner recovery required')
    if op == 'interact':
        return interact(core, request)
    if op == 'record':
        return core.record(request['event'])
    if op == 'update':
        return core.record(request['event'], replace=check_id(request['memory_id']),
                           version=number(request['version'], 1, 2**63 - 1))
    if op == 'link':
        a, rel, b = (check_id(request[k]) for k in ('from_id', 'relation', 'to_id'))
        return core.record({'text': f'{a} {rel} {b}', 'event_id': check_id(request['event_id'])}, link=(a, rel, b))
    if op == 'pending':
        expires, event, *_ = core.pending[check_id(request['event_id'])]
        if core.clock() >= expires:
            raise ValueError('consent expired')
        return {'event': event, 'expires': expires.isoformat()}
    if op == 'consent':
        return core.consent(request['event_id'], request['allow'])
    if op in ('forget', 'restore', 'purge', 'edit_trash'):
        return core.lifecycle(op, request['memory_id'], request.get('version'), request.get('text'))
    if op in ('details', 'provenance'):
        r = core.require(request['memory_id'])
        if op == 'details':
            return r
        return {k: r[k] for k in ('source_refs', 'source_type', 'url', 'observed_at', 'speaker_id',
                'confidence', 'verification_status', 'valid_from', 'valid_until', 'supersedes', 'evidence') if k in r}
    if op in ('trash', 'list'):
        records = (r for r in core.records.values() if (r['status'] != 'active') == (op == 'trash'))
        start = number(request.get('offset', 0), 0, 10**9)
        return [{k: r[k] for k in ('memory_id', 'title', 'status', 'version', 'updated_at', 'purge_after') if k in r}
                for r in islice(records, start, start + 50)]
    if op == 'experience':
        tool = query_text(request['tool'])
        environment = query_text(request['environment'])
        attempts = (r for r in core.records.values() if r['status'] == 'active' and r.get('tool') == tool
                    and r.get('environment') == environment and r.get('outcome'))
        return methods(attempts)
    if op == 'working':
        return core.index.working(check_id(request['conversation_id']), request.get('query', ''),
                                  budget=number(request.get('budget', 512), 1, 8192))
    if op in ('recall', 'search'):
        query = query_text(request['query'])
        share = op == 'recall'
        if share:
            check_id(request['turn_id'])
            check_id(request['conversation_id'])
            options = {}
        else:
            hybrid = request.get('hybrid', True)
            if not isinstance(hybrid, bool):
                raise ValueError('invalid hybrid')
            options = {'level': number(request.get('level', 1), 0, 2),
                       'budget': number(request.get('budget', 512), 1, 8192),
                       'limit': number(request.get('limit', 8), 1, 100), 'as_of': when(request),
                       'hybrid': hybrid}
        items = core.index.search(query, conversation_id=request.get('conversation_id', ''), share=share, **options)
        fresh = bool(re.search(r'\b(latest|current news|live price|weather|today.s news)\b|తాజా', query, re.I))
        return {'items': items, 'research_needed': not items or fresh}
    if op == 'graph':
        return core.index.graph(query_text(request['entity']), depth=number(request.get('depth', 2), 1, 4),
                                limit=number(request.get('limit', 30), 1, 100), as_of=when(request))
    if op == 'entity':
        return core.index.entity(query_text(request['entity']))
    if op == 'summary_job':
        return core.summary_job()
    if op == 'summary_result':
        return core.publish_summary(request['day'], request['revision'], request['result'])
    if op == 'daily':
        path = core.days[request['day']]
        text = core.vault.read(path).decode().split('\n---\n', 1)[1]
        start = number(request.get('offset', 0), 0, len(text))
        return {'path': path, 'content': text[start:start + 8192], 'more': len(text) > start + 8192}
    if op == 'consolidate':
        return core.consolidate(request['day'])
    if op == 'maintain':
        return core.maintain()
    raise ValueError('unknown operation')


def methods(attempts):
    """Compare only observed attempts under matching conditions. Never return execution authority."""
    by_action = {}
    for record in attempts:
        action = record.get('action', record['text'])
        row = by_action.setdefault(action, {'method': action, 'success': 0, 'failure': 0, 'evidence': []})
        row[record['outcome']] += len(record['source_refs'])
        row['evidence'].append(record['memory_id'])
    for row in by_action.values():
        row['confidence'] = (row['success'] + 1) / (row['success'] + row['failure'] + 2)
        row['evidence'] = row['evidence'][-10:]
    return sorted(by_action.values(), key=lambda r: r['confidence'], reverse=True)[:8]


def notify(reason, *, failure=True):
    # Only fixed diagnostic strings reach the journal or desktop, never the exception payload.
    import subprocess
    message = reason + ('. Memory paused. Stop the service and inspect the vault before recovery.' if failure else '')
    print(message, file=sys.stderr, flush=True)
    try:
        subprocess.run(['notify-send', '-u', 'critical' if failure else 'normal', 'OMA Memory', message],
                       timeout=2, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


def execute(core, request, deadline):
    if time.monotonic() > deadline:
        return {'ok': False, 'error': 'expired'}
    start = time.perf_counter()
    try:
        op = request['op']
        result = dispatch(core, request)
        if (op == 'record' and request['event'].get('source_type') in ('voice', 'assistant')
                and result.get('reason') == 'sensitive'):
            notify('Sensitive transcript withheld. Review pending requests locally within five minutes.', failure=False)
        core.timings[op] = (time.perf_counter() - start) * 1000
        return {'ok': True, 'result': result}
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError) as exc:
        if core.healthy and not core.vault.failed:
            core.failures += 1
            core.last_error = type(exc).__name__
            return {'ok': False, 'error': 'missing record or field' if isinstance(exc, KeyError) else 'invalid input or conflict'}
    except (OSError, IntegrityError) as exc:
        core.last_error = type(exc).__name__
    if core.healthy:
        core.healthy = False
        core.failures += 1
        notify(f'Storage or integrity failure during {op if op in ("maintain", "consolidate") else "request"}')
    return {'ok': False, 'error': 'offline: owner recovery required'}


def authorized(sock):
    peer = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
    return struct.unpack('3i', peer)[1] == os.getuid()


async def serve(root, path):
    private_dir(path.parent)
    # A second service using a different vault must not unlink a live endpoint.
    socket_lock = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(socket_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        await _serve(root, path)
    finally:
        os.close(socket_lock)


async def _serve(root, path):
    core = Core(root)
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    clients = set()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='vault')
    jobs = set()

    async def run(request):
        if len(jobs) >= 32:
            return {'ok': False, 'error': 'busy'}
        timeout = .25 if request['op'] == 'recall' else 5
        future = loop.run_in_executor(pool, execute, core, request, time.monotonic() + timeout)
        jobs.add(future)
        future.add_done_callback(jobs.discard)
        async with asyncio.timeout(timeout):
            return await asyncio.shield(future)

    async def handle(reader, writer):
        task = asyncio.current_task()
        try:
            sock = writer.get_extra_info('socket')
            if len(clients) >= 48 or sock is None or not authorized(sock):
                return
            clients.add(task)
            try:
                async with asyncio.timeout(1):
                    raw = await reader.readuntil(b'\n')
                request = json.loads(raw)
                if not isinstance(request, dict) or not isinstance(request.get('op'), str):
                    raise ValueError
                # Reject escaped lone surrogates before they reach Markdown encoding.
                encode(request).encode()
                response = await run(request)
                payload = encode(response).encode()
                if len(payload) >= MAX_LINE:
                    payload = b'{"ok":false,"error":"response too large; narrow the request"}'
            except TimeoutError:
                payload = b'{"ok":false,"error":"deadline; write may have committed"}'
            except (ValueError, RecursionError, asyncio.LimitOverrunError, asyncio.IncompleteReadError):
                payload = b'{"ok":false,"error":"invalid request"}'
            writer.write(payload + b'\n')
            async with asyncio.timeout(1):
                await writer.drain()
        except (ConnectionError, OSError, TimeoutError):
            pass
        finally:
            clients.discard(task)
            writer.close()

    try:
        if path.is_socket():
            path.unlink()
        elif path.exists() or path.is_symlink():
            raise IntegrityError('invalid socket path')
        server = await asyncio.start_unix_server(handle, path=path, limit=MAX_LINE, backlog=32)
        path.chmod(0o600)
        async with server:
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), 15)
                except TimeoutError:
                    if core.healthy:
                        try:
                            await run({'op': 'maintain'})
                        except TimeoutError:
                            pass  # The serialized transaction continues, even if its caller times out.
        if clients:
            await asyncio.gather(*clients, return_exceptions=True)
    finally:
        pool.shutdown(wait=True)
        core.close()
