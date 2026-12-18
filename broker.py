"""One local, operator-approved dispatch. Same-UID processes are not isolated."""
from contextlib import contextmanager, suppress
import hmac
import json
import os
from pathlib import Path
import select
import socket
import sqlite3
import stat
import struct
import time

from linux import CAPABILITIES, ActionError, Linux, require


_REQUEST_LIMIT = 262144
_RESULT_LIMIT = 32 << 20


def _request(data):
    # Compare the complete wire form, never parse or execute peer-supplied data.
    try:
        wire = json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                          allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError):
        raise ActionError('invalid_json') from None
    require(len(wire) <= _REQUEST_LIMIT, 'input_too_large')
    return wire


@contextmanager
def _endpoint(path):
    # Pin the checked directory across bind/connect and cleanup, even if renamed.
    try:
        directory = os.open(path.parent, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
    except (OSError, ValueError):
        raise ActionError('unsafe_socket_directory') from None
    try:
        info = os.fstat(directory)
        require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700,
                'unsafe_socket_directory')
        yield Path('/proc/self/fd') / str(directory) / path.name
    except (OSError, ValueError):
        raise ActionError('broker_unavailable') from None
    finally:
        os.close(directory)


def _same_user(peer):
    credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('iII'))
    return struct.unpack('iII', credentials)[1] == os.getuid()


def _receive(peer, limit, seconds):
    end = time.monotonic() + seconds
    data = bytearray()
    while len(data) <= limit:
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        peer.settimeout(remaining)
        chunk = peer.recv(min(65536, limit + 1 - len(data)))
        if not chunk:
            return data
        data.extend(chunk)
    raise ActionError('message_too_large')


def _voice_request(data):
    require(type(data) is dict, 'single_action_required')
    cap = data['capabilityId']
    target = data['target']['id']
    if cap.startswith('window.') and {'field': 'focused', 'equals': True} in data['preconditions']:
        target = 'active'
    wire = _request({'capability': cap, 'target': target, 'parameters': data['parameters']})
    require(len(wire) <= 8192, 'input_too_large')
    return wire


def _skill_available(core, data, remaining):
    try:
        Linux(core.home, remaining).require_session()
        used = core.db.execute('SELECT 1 FROM journal WHERE key=? OR action=?',
                               (data['idempotencyKey'], data['actionId'])).fetchone()
        remaining()  # The grant may have expired or been revoked during the probe.
    except (ActionError, OSError, sqlite3.Error):
        return False
    return used is None


def _voice_receipt(result):
    # Never forward raw evidence, action IDs, filenames, process names or transcripts.
    if result['status'] != 'succeeded':
        return {'status': result['status'], 'errorCode': result['errorCode']}
    state = result['evidence'][0]['state']
    allowed = ('workspace', 'percent', 'exists', 'focused', 'floating', 'installed', 'active', 'locked',
               'cpuCount', 'memoryAvailableBytes', 'memoryTotalBytes', 'batteryPercent')
    fields = {k: state[k] for k in allowed if type(state.get(k)) in (bool, int)}
    if 'percent' in state and state.get('state') in ('on', 'off'):
        fields['muted'] = state['state'] == 'on'
    return {'status': 'succeeded', 'observed': fields}


def serve(core, data, approval, socket_path, *, voice=False):
    """Wait for one exact submission, then return the engine result to the operator."""
    batch, _ = core.workflow(data)
    expected = _voice_request(data) if voice else _request(data)
    epoch = core.policy()[1]
    require(approval == core.approval(data), 'approval_required')
    deadline = min(r['deadlineMs'] for r in batch)
    end = time.monotonic() + (deadline - time.time_ns() // 1_000_000) / 1000
    refs = tuple(r['cancellationRef'] for r in batch)
    cancelled = 'SELECT 1 FROM cancelled WHERE ref IN (' + ','.join('?' for _ in refs) + ')'

    def remaining():
        stopped, current = core.policy()
        require(not stopped, 'emergency_stop')
        require(epoch == current, 'approval_required')
        require(not core.db.execute(cancelled, refs).fetchone(), 'cancelled')
        seconds = min(end - time.monotonic(), (deadline - time.time_ns() // 1_000_000) / 1000)
        require(seconds > 0, 'deadline')
        return seconds

    remaining()
    with _endpoint(socket_path) as path, socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))  # bind never replaces an existing node
        bound = path.lstat()
        try:
            path.chmod(0o600, follow_symlinks=False)
            listener.listen(1)
            while True:
                listener.settimeout(min(0.1, remaining()))
                try:
                    peer, _ = listener.accept()
                except TimeoutError:
                    continue
                with peer:
                    seconds = remaining()
                    try:
                        if not _same_user(peer):
                            continue
                        received = _receive(peer, 8192 if voice else _REQUEST_LIMIT, min(1, seconds))
                    except (TimeoutError, ActionError):
                        received = None
                    except OSError:
                        continue
                    if (voice and received in (b'{"op":"skills"}', b'{"op":"skills"}\n')
                            and _skill_available(core, data, remaining)):
                        with suppress(OSError):
                            peer.sendall(_request({'capability': data['capabilityId']}) + b'\n')
                        continue
                    if received is None or not hmac.compare_digest(received, expected):
                        with suppress(OSError):
                            peer.sendall(b'{"errorCode":"request_denied"}')
                        continue
                    listener.close()
                    peer.settimeout(2)
                    try:
                        remaining()
                        if voice:
                            # A write half-close frames the request; a full close cancels it.
                            hangup = select.poll()
                            hangup.register(peer, select.POLLHUP | select.POLLERR)
                            result = core.execute(data, approval, disconnected=lambda: bool(hangup.poll(0)))
                        else:
                            result = core.execute(data, approval)
                    except ActionError as exc:
                        with suppress(OSError):
                            error = {'errorCode': exc.code}
                            if voice:
                                error['status'] = exc.status
                            peer.sendall(json.dumps(error).encode())
                        raise
                    # A disconnected client cannot undo dispatch or hide its outcome.
                    with suppress(OSError):
                        reply = _voice_receipt(result) if voice else result
                        peer.sendall(json.dumps(reply, allow_nan=False).encode())
                    return result
        finally:
            with suppress(FileNotFoundError):
                if os.path.samestat(path.lstat(), bound):
                    path.unlink()


def _receive_line(peer, limit, seconds):
    end = time.monotonic() + seconds
    data = bytearray()
    while len(data) <= limit:
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        peer.settimeout(remaining)
        chunk = peer.recv(min(4096, limit + 1 - len(data)))
        if not chunk:
            return data
        nl = chunk.find(b'\n')
        if nl != -1:
            if nl + 1 != len(chunk):
                raise ActionError('invalid_intent')
            data.extend(chunk[:nl])
            return data
        data.extend(chunk)
    raise ActionError('message_too_large')


def _catalog():
    # Only code-owned identifiers and input shapes. Never send devices, app lists or targets.
    rows = {}
    for name, spec in CAPABILITIES.items():
        if spec.available() and 'text' not in spec.params:
            params = {}
            for key, schema in spec.params.items():
                if name.startswith('app.') and key == 'class':
                    continue  # Resolved locally from the approved launcher.
                if schema['type'] == 'integer':
                    params[key] = f'{schema["minimum"]}..{schema["maximum"]}'
                elif key == 'state':
                    params[key] = schema['pattern'][1:-1]
                else:
                    params[key] = 'string'
            if name in ('audio.volume', 'display.brightness'):
                params['delta'] = '-100..100'
            rows[name] = params
    return rows


def review_once(core, socket_path, review, *, listen=False):
    """Receive one bounded voice proposal; only the local callback can approve it."""
    end = time.monotonic() + 300
    with _endpoint(socket_path) as path, socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        bound = path.lstat()
        try:
            path.chmod(0o600, follow_symlinks=False)
            listener.listen(1)
            while True:
                remaining = None if listen else end - time.monotonic()
                require(remaining is None or remaining > 0, 'deadline')
                listener.settimeout(remaining)
                try:
                    peer, _ = listener.accept()
                except TimeoutError:
                    raise ActionError('deadline') from None
                with peer:
                    if not _same_user(peer):
                        continue
                    try:
                        wire = _receive_line(peer, 8192, 2 if listen else min(2, end - time.monotonic()))
                    except (TimeoutError, OSError, ActionError):
                        with suppress(OSError):
                            peer.sendall(b'{"status":"blocked","errorCode":"request_denied"}\n')
                        continue
                    try:
                        data = json.loads(wire, object_pairs_hook=_unique_pairs)
                        if data == {'op': 'catalog'}:
                            with suppress(OSError):
                                catalog = {} if core.policy()[0] else _catalog()
                                peer.sendall(_request(catalog) + b'\n')
                            continue
                        require(not core.policy()[0], 'emergency_stop')
                        require(type(data) is dict, 'invalid_intent')
                        if data.keys() == {'intent'}:
                            data = data['intent']
                            require(type(data) is str and 0 < len(data) <= 512 and data.isprintable(), 'invalid_intent')
                        else:
                            require(data.keys() == {'capability', 'parameters', 'target'} and
                                    type(data['capability']) is str and type(data['target']) is str and
                                    type(data['parameters']) is dict, 'invalid_request_fields')
                        disconnected = select.poll()
                        disconnected.register(peer, select.POLLHUP | select.POLLERR)
                        result = review(data, lambda: bool(disconnected.poll(0)))
                        reply = _voice_receipt(result)
                        if 'observed' in reply:
                            reply['observed'] = {k: v for k, v in reply['observed'].items()
                                                 if k in ('workspace', 'percent', 'muted', 'exists', 'focused', 'floating')}
                    except (ActionError, ValueError, RecursionError, UnicodeError) as error:
                        code = error.code if isinstance(error, ActionError) else 'invalid_intent'
                        status = error.status if isinstance(error, ActionError) else 'blocked'
                        reply = {'status': status, 'errorCode': code}
                        with suppress(OSError):
                            peer.sendall(json.dumps(reply, allow_nan=False).encode() + b'\n')
                        if listen and code != 'palette_unavailable':
                            continue
                        if isinstance(error, ActionError):
                            raise
                        raise ActionError('invalid_intent') from None
                    with suppress(OSError):
                        peer.sendall(json.dumps(reply, allow_nan=False).encode() + b'\n')
                    if not listen:
                        return result
        finally:
            with suppress(FileNotFoundError):
                if os.path.samestat(path.lstat(), bound):
                    path.unlink()


def _unique_pairs(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate_json_key')
    return result


def _valid_receipt(data, result):
    if type(result) is not type(data):
        return False
    actions = data if type(data) is list else [data]
    rows = result if type(result) is list else [result]
    if not 1 <= len(rows) <= len(actions):
        return False
    for index, (action, row) in enumerate(zip(actions, rows)):
        if not (type(action) is dict and type(row) is dict and
                type(action.get('actionId')) is str and row.get('actionId') == action['actionId'] and
                type(row.get('evidence')) is list and type(row.get('observedPostconditions')) is list and
                type(row.get('durationMs')) is int and type(row.get('retryable')) is bool):
            return False
        # The engine stops at its first non-success; a successful prefix isn't a receipt.
        if row.get('status') != 'succeeded':
            return index == len(rows) - 1 and row.get('status') in (
                'blocked', 'cancelled', 'failed', 'partial', 'unknown')
    return len(rows) == len(actions)


@contextmanager
def connection(socket_path, timeout):
    with _endpoint(socket_path) as path, socket.socket(socket.AF_UNIX) as peer:
        info = path.lstat()
        require(stat.S_ISSOCK(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
                and info.st_uid == os.getuid(), 'unsafe_socket')
        peer.settimeout(timeout)
        peer.connect(str(path))
        require(_same_user(peer), 'wrong_peer')
        yield peer


def submit(data, socket_path):
    """Submit only a workflow; the operator retains the grant and state directory."""
    wire = _request(data)
    with connection(socket_path, 2) as peer:
        try:
            peer.sendall(wire)
            peer.shutdown(socket.SHUT_WR)
            response = _receive(peer, _RESULT_LIMIT, 305)  # v1 allows up to five minutes
            result = json.loads(response)
        except (OSError, ActionError, ValueError, RecursionError, KeyboardInterrupt):
            # Losing a receipt is not evidence that the action was refused.
            raise ActionError('broker_result_unknown', 'unknown') from None
    if type(result) is dict and result.keys() == {'errorCode'} and result['errorCode'] in (
            'request_denied', 'busy', 'emergency_stop', 'approval_required', 'cancelled', 'deadline'):
        raise ActionError(result['errorCode'])
    if not _valid_receipt(data, result):
        raise ActionError('broker_result_unknown', 'unknown')
    return result
