"""One opt-in, operator-preapproved desktop request per accepted turn."""
import asyncio
from contextlib import asynccontextmanager
import json
import math
import os
from pathlib import Path
import re
import socket
import stat
import struct

from .turns import _NON_DESKTOP_TARGET, normalize

_OBSERVED = {'workspace', 'percent', 'exists', 'focused', 'floating', 'muted', 'installed', 'active',
             'locked', 'cpuCount', 'memoryAvailableBytes', 'memoryTotalBytes', 'batteryPercent'}
_PROPOSAL_STATUSES = {'succeeded', 'blocked', 'failed', 'partial', 'unknown', 'cancelled'}
PROPOSAL_TIMEOUT = 305


def _proposal_wire(args):
    if not isinstance(args, dict) or args.keys() != {'capability', 'target', 'parameters'}:
        raise ValueError('Invalid proposal')
    if isinstance(args.get('parameters'), dict):
        args = {**args, 'parameters': json.dumps(args['parameters'], separators=(',', ':'), allow_nan=False)}
    wire = _wire(args) + b'\n'
    if len(wire) > 8192:
        raise ValueError('Proposal too large')
    return wire


_PROPOSAL_INT_KEYS = {
    'workspace', 'percent', 'cpuCount', 'memoryAvailableBytes', 'memoryTotalBytes',
    'batteryPercent', 'temperature', 'x', 'y', 'width', 'height', 'pid',
    'installedPackages', 'bluetoothAdapters', 'bluetoothLinks', 'eventGen',
}
_PROPOSAL_BOOL_KEYS = {
    'muted', 'exists', 'focused', 'floating', 'active', 'locked', 'powered',
    'connected', 'installed', 'minimized', 'fullscreen', 'maximized',
    'externalPowerOnline', 'truncated', 'launchable', 'noDisplay', 'dbus',
}
_PROPOSAL_STR_KEYS = {
    'text', 'ssid', 'state', 'current', 'theme', 'package', 'version',
    'device', 'sha256', 'address', 'class', 'name', 'kernel', 'distribution',
    'hostname', 'packageManager', 'connectivity', 'interface', 'profile',
}
_PROPOSAL_OBJ_KEYS = {
    'windows', 'workspaces', 'displays', 'devices', 'processes', 'services',
    'players', 'applications', 'themes', 'matches', 'events', 'interfaces',
    'usbDevices', 'inputClasses', 'batteries', 'temperatures', 'gpus',
    'networks', 'network', 'bluetooth', 'kernel', 'sources', 'actions',
    'ipAddresses', 'wifi', 'available', 'unavailable',
}


def _valid_observed_value(key, value):
    if key in _PROPOSAL_INT_KEYS:
        return type(value) is int or (type(value) is float and math.isfinite(value))
    if key in _PROPOSAL_BOOL_KEYS:
        return type(value) is bool
    if key in _PROPOSAL_STR_KEYS:
        return isinstance(value, str) and len(value) <= 2048
    if key in _PROPOSAL_OBJ_KEYS:
        return isinstance(value, (list, dict, str, int, float, bool)) or value is None
    return False


def _proposal_receipt(data):
    try:
        if len(data) > 4096 or not data.endswith(b'\n') or data.count(b'\n') != 1:
            return {'status': 'unknown'}
        result = json.loads(data[:-1].decode(), object_pairs_hook=_object)
        if (not isinstance(result, dict) or result.keys() - {'status', 'errorCode', 'observed'}
                or result.get('status') not in _PROPOSAL_STATUSES):
            return {'status': 'unknown'}
        reply = {'status': result['status']}
        if 'errorCode' in result:
            code = result['errorCode']
            if not isinstance(code, str) or not re.fullmatch('[a-z][a-z0-9_]{0,63}', code):
                return {'status': 'unknown'}
            reply['errorCode'] = code
        if 'observed' in result:
            observed = result['observed']
            if not isinstance(observed, dict):
                return {'status': 'unknown'}
            safe = {key: value for key, value in observed.items() if _valid_observed_value(key, value)}
            if len(safe) != len(observed):
                return {'status': 'unknown'}
            if safe:
                reply['observed'] = safe
        return reply
    except (UnicodeError, ValueError, RecursionError, TypeError):
        return {'status': 'unknown'}


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('Ambiguous JSON object')
    return obj


def _wire(args):
    if not isinstance(args, dict) or args.keys() - {'capability', 'target', 'parameters'}:
        raise ValueError('Invalid arguments')
    capability = args.get('capability')
    target = args.get('target', 'local')
    parameters = args.get('parameters', '{}')
    if not all(isinstance(s, str) and s.strip() for s in (capability, target, parameters)):
        raise ValueError('Expected strings')
    params = json.loads(parameters, object_pairs_hook=_object)
    if not isinstance(params, dict):
        raise ValueError('Expected parameter object')
    wire = json.dumps({'capability': capability, 'target': target, 'parameters': params},
                      sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()
    if len(wire) > 8192:
        raise ValueError('Request too large')
    return wire


def _receipt(data):
    result = json.loads(data.decode(), object_pairs_hook=_object)
    if result == {'errorCode': 'request_denied'}:
        return result
    if not isinstance(result, dict) or result.get('status') not in (
            'succeeded', 'blocked', 'failed', 'partial', 'unknown', 'cancelled'):
        return {'status': 'unknown'}
    reply = {'status': result['status']}
    code = result.get('errorCode')
    if isinstance(code, str) and re.fullmatch('[a-z][a-z0-9_]{0,63}', code):
        reply['errorCode'] = code
    state = result.get('observed')
    if isinstance(state, dict):
        safe = {k: v for k, v in state.items() if k in _OBSERVED and (
            type(v) in (bool, int) or (type(v) is float and math.isfinite(v)))}
        if safe:
            reply['observed'] = safe
    return reply


@asynccontextmanager
async def _connection():
    runtime = os.getenv('XDG_RUNTIME_DIR')
    if not runtime or not os.path.isabs(runtime):
        raise FileNotFoundError('Missing runtime directory')
    path = Path(runtime) / 'oma-control' / 'voice.sock'
    reader, writer = await asyncio.open_unix_connection(path, limit=4096)
    try:
        peer = writer.get_extra_info('socket').getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        if struct.unpack('iII', peer)[1] != os.getuid():
            raise PermissionError('Unexpected control service owner')
        yield reader, writer
    finally:
        writer.close()


@asynccontextmanager
async def _proposal_connection():
    runtime = os.getenv('XDG_RUNTIME_DIR')
    if not runtime or not os.path.isabs(runtime):
        raise FileNotFoundError('Missing runtime directory')
    directory = Path(runtime) / 'oma-control'
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077):
        raise PermissionError('Unsafe control directory')
    path = directory / 'ask.sock'
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        raise PermissionError('Unexpected control socket owner')
    reader, writer = await asyncio.open_unix_connection(path, limit=4097)
    try:
        peer = writer.get_extra_info('socket').getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        if struct.unpack('iII', peer)[1] != os.getuid():
            raise PermissionError('Unexpected control service owner')
        yield reader, writer
    finally:
        writer.close()


class Desktop:
    def __init__(self, proposals=False):
        self.seen = set()
        self.task = self.call_id = self.kind = None
        self.accepting = False
        self.proposals = proposals
        self.pending_image = None

    def take_image(self):
        img, self.pending_image = self.pending_image, None
        return img

    def begin(self, core):
        self.cancel()
        self.origin = core.turn, core.player.generation
        self.accepting = not core.user.overlap
        self.final = False
        self.label = None

    def input(self, segment, interim, background):
        # The conversational path can promote interim text on timeout. Never use it here.
        label = segment.speaker_label or ''
        if background or (self.label is not None and self.label != label):
            self.cancel()
        if not self.accepting:
            return
        self.final = not interim and segment.finished is not False and bool((segment.text or '').strip())
        if not interim:
            self.label = label

    def cancel(self):
        self.accepting = False
        if self.task:
            self.task.cancel()
            self.task = self.call_id = self.kind = None

    def withdraw(self, ids):
        self.seen.update(ids)
        if self.call_id in ids:
            self.cancel()

    def _current(self, core):
        user = core.user
        if not (user and user.ended and not user.interim and not user.background
                and not user.acoustic_background and not user.other_addressee and not user.stopped
                and not core.quiet and not core.fenced and not core.suspended
                and self.origin == (core.turn, core.player.generation)):
            return False
        if core.primary is not None and not core.guests:
            if user.speaker_labels and not user.speaker_labels.issubset({core.primary}):
                return False
        return True

    def start(self, call, core):
        if not call.id or call.id in self.seen:
            return
        self.seen.add(call.id)
        if not (self.accepting and self.final and self._current(core) and core.user.words
                and core.user.intent(core.energy) == 'conversation'
                and not core.user.non_desktop):
            core.metrics.count('rejected_tool_calls')
            return
        self.accepting = False
        self.kind = 'os_control'
        self.call_id = call.id
        self.task = asyncio.create_task(self._request(call.args, core))
        core.workers.add(self.task)
        self.task.add_done_callback(core.workers.discard)

    def start_proposal(self, call, core):
        if not call.id or call.id in self.seen:
            return
        self.seen.add(call.id)
        if not (self.proposals and self.accepting and self.final and self._current(core)
                and core.user.desktop_eligible()):
            core.metrics.count('rejected_tool_calls')
            return
        args = call.args or {}
        if isinstance(args, dict):
            cap = str(args.get('capability', ''))
            target = str(args.get('target', ''))
            params = str(args.get('parameters', ''))
            check_text = target if cap in ('input.type', 'clipboard.write', 'file.create', 'file.edit') or cap.startswith('nightlight.') else (target + ' ' + params)
            if _NON_DESKTOP_TARGET.search(normalize(check_text)):
                core.metrics.count('rejected_tool_calls')
                return
        self.accepting = False
        self.kind = 'os_propose'
        self.call_id = call.id
        self.task = asyncio.create_task(self._propose(call.args, core))
        core.workers.add(self.task)
        self.task.add_done_callback(core.workers.discard)

    async def catalog(self):
        """Read only bounded schema tokens from the live reviewer, never its targets or descriptions."""
        try:
            async with asyncio.timeout(.6), _proposal_connection() as (reader, writer):
                writer.write(b'{"op":"catalog"}\n')
                writer.write_eof()
                rows = json.loads(await reader.readuntil(b'\n'), object_pairs_hook=_object)
            if not isinstance(rows, dict):
                return None
            names = []
            for name, params in rows.items():
                if not re.fullmatch(r'[a-z]{1,24}\.[a-z_]{1,32}', name) or not isinstance(params, dict):
                    return None
                fields = []
                for key, shape in params.items():
                    if not (re.fullmatch('[a-z][a-z0-9_]{0,31}', key) and isinstance(shape, str)
                            and re.fullmatch(r'string|-?\d{1,6}\.\.-?\d{1,6}|[A-Za-z]+(?:\|[A-Za-z]+)+', shape)):
                        return None
                    fields.append(key + ':' + shape)
                names.append(name + ('(' + ','.join(fields) + ')' if fields else ''))
            return ', '.join(names)
        except (OSError, ValueError, RecursionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            return None

    async def _propose(self, args, core):
        try:
            wire = _proposal_wire(args)
        except (ValueError, RecursionError):
            return {'status': 'unknown'}
        sent = False
        try:
            async with asyncio.timeout(PROPOSAL_TIMEOUT), _proposal_connection() as (reader, writer):
                if not self._current(core):
                    return {'status': 'unknown'}
                writer.write(wire)
                sent = True
                await writer.drain()
                writer.write_eof()
                try:
                    await reader.readexactly(4097)
                except asyncio.IncompleteReadError as eof:
                    receipt = _proposal_receipt(eof.partial)
                    if receipt.get('status') == 'succeeded' and isinstance(args, dict) and args.get('capability') == 'screen.inspect':
                        self._load_vision_image()
                    return receipt
                return {'status': 'unknown'}
        except (OSError, ValueError, RecursionError, TimeoutError) as error:
            if sent:
                return {'status': 'unknown'}
            if isinstance(error, PermissionError):
                return {'status': 'blocked', 'errorCode': 'request_denied'}
            return {'status': 'blocked', 'errorCode': 'confirmation_unavailable'}

    async def approval(self):
        try:
            async with asyncio.timeout(.15), _connection() as (reader, writer):
                writer.write(b'{"op":"skills"}')
                writer.write_eof()
                reply = json.loads(await reader.readuntil(b'\n'), object_pairs_hook=_object)
                name = reply.get('capability') if isinstance(reply, dict) else None
                if isinstance(name, str) and re.fullmatch(r'[a-z]{1,24}\.[a-z_]{1,32}', name):
                    return name
        except (OSError, ValueError, RecursionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            return None

    async def _request(self, args, core):
        try:
            wire = _wire(args)
        except (ValueError, RecursionError):
            return {'errorCode': 'request_denied'}
        sent = False
        try:
            async with asyncio.timeout(305), _connection() as (reader, writer):
                if not self._current(core):
                    return {'errorCode': 'request_denied'}
                writer.write(wire)
                sent = True
                await writer.drain()
                writer.write_eof()
                try:
                    await reader.readexactly(4097)
                except asyncio.IncompleteReadError as eof:
                    return _receipt(eof.partial)
                return {'status': 'unknown'}
        except (OSError, ValueError, RecursionError) as error:
            if sent:
                return {'status': 'unknown'}
            if isinstance(error, PermissionError):
                return {'errorCode': 'request_denied'}
            return {'status': 'blocked', 'errorCode': 'approval_required'}

    def _load_vision_image(self):
        runtime = os.getenv('XDG_RUNTIME_DIR')
        if not runtime or not os.path.isabs(runtime):
            return
        img_path = Path(runtime) / 'oma-vision' / 'latest.jpg'
        try:
            dinfo = img_path.parent.lstat()
            finfo = img_path.lstat()
            if (stat.S_ISDIR(dinfo.st_mode) and dinfo.st_uid == os.getuid() and not (dinfo.st_mode & 0o077)
                    and stat.S_ISREG(finfo.st_mode) and finfo.st_uid == os.getuid()
                    and 0 < finfo.st_size <= 4_000_000):
                self.pending_image = img_path.read_bytes()
        except OSError:
            pass

    def take(self, core):
        if not self.task:
            return None
        if not self._current(core) or self.task.cancelled():
            self.cancel()
            return None
        if not self.task.done():
            return None
        task, call_id, kind = self.task, self.call_id, self.kind
        self.task = self.call_id = self.kind = None
        return kind or 'os_control', (call_id, task.result())
