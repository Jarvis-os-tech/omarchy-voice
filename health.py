"""Operator-only setup checks. None of these observations authorizes dispatch."""
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import shlex
import socket
import stat
import time

import broker
import experience
from linux import ActionError, CAPABILITIES, Linux, require
import system_state


def _broker(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return {'state': 'unarmed'}
    except OSError:
        return {'state': 'unknown'}
    try:
        with broker.connection(path, .25) as peer:
            peer.sendall(b'{"op":"skills"}')
            peer.shutdown(socket.SHUT_WR)
            wire = broker._receive(peer, 4096, .25)
        reply = json.loads(wire)
        if (type(reply) is dict and reply.keys() == {'capability'} and
                type(reply['capability']) is str and reply['capability'] in CAPABILITIES and
                wire == broker._request(reply) + b'\n'):
            return {'state': 'armed', 'capability': reply['capability']}
    except (ActionError, OSError, ValueError, RecursionError):
        pass
    return {'state': 'unknown'}


def _reviews(path):
    try:
        with broker.connection(path, .25) as peer:
            peer.sendall(b'{"op":"catalog"}\n')
            peer.shutdown(socket.SHUT_WR)
            catalog = json.loads(broker._receive(peer, 4096, .25))
        if type(catalog) is dict and catalog == broker._catalog():
            return len(catalog)
    except (ActionError, OSError, ValueError, RecursionError):
        pass
    return None


def _voice_mode(directory):
    # A state file can survive a crash. Require a live controller, without sending a command.
    try:
        with broker._endpoint(directory / 'control') as path, socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as peer:
            info = path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                return None
            peer.connect(str(path))
            fd = os.open(path.with_name('state'), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as state:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    return None
                value = state.read(32).strip()
                if value in (b'muted', b'connecting', b'live', b'wake', b'error'):
                    return value.decode()
    except (ActionError, OSError):
        return None


def _voice_service(run):
    result = dict(service=None, unitControlEnabled=None, processControlEnabled=None,
                  unitProposalsEnabled=None, processProposalsEnabled=None)
    try:
        output = run('systemctl', '--system', 'show', f'oma-voice@{os.getuid()}.service', '--no-pager',
                     '-p', 'LoadState', '-p', 'ActiveState', '-p', 'Environment', '-p', 'MainPID')
        fields = dict(line.split('=', 1) for line in output.splitlines() if '=' in line)
        if fields.get('LoadState') != 'loaded':
            return result
        result['service'] = fields.get('ActiveState')
        if 'Environment' in fields:
            flags = shlex.split(fields['Environment'])
            result['unitControlEnabled'] = 'OMA_VOICE_CONTROL=1' in flags
            result['unitProposalsEnabled'] = 'OMA_VOICE_PROPOSALS=1' in flags
        pid = fields.get('MainPID', '')
        if pid.isdecimal() and pid != '0':
            # Limit the probe to the service owner and retain only the opt-in bit.
            with open(f'/proc/{pid}/environ', 'rb') as stream:
                if os.fstat(stream.fileno()).st_uid == os.getuid():
                    data = stream.read(131073)
                    if len(data) <= 131072 and data.endswith(b'\0'):
                        result['processControlEnabled'] = b'\0OMA_VOICE_CONTROL=1\0' in b'\0' + data
                        result['processProposalsEnabled'] = b'\0OMA_VOICE_PROPOSALS=1\0' in b'\0' + data
    except (ActionError, OSError, ValueError):
        pass
    return result


def snapshot(core, memory_enabled):
    runtime = Path(os.getenv('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}')
    try:
        info = runtime.lstat()
        private = (runtime.is_absolute() and stat.S_ISDIR(info.st_mode) and
                   info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700)
    except OSError:
        private = False

    def check():
        require(time.monotonic() < deadline, 'deadline')

    platform = Linux(core.home, check)
    deadline = time.monotonic() + 1
    skills = platform.observe('skills.state', 'local', {})
    missing = sorted({tool for name in skills['unavailable'] for tool in CAPABILITIES[name].tools
                      if not os.access('/usr/bin/' + tool, os.X_OK)})
    voice = _voice_service(platform.run)
    voice['mode'] = _voice_mode(runtime / 'omarchy-voice') if private else None
    voice['broker'] = _broker(runtime / 'oma-control/voice.sock') if private else {'state': 'unknown'}
    voice['reviewableCount'] = _reviews(runtime / 'oma-control/ask.sock') if private else None
    memory = dict(reportingEnabled=memory_enabled, healthy=None)
    if memory_enabled and private:
        try:
            reply = experience._call({'op': 'status', 'health_only': True})
            if type(reply) is dict and type(reply.get('healthy')) is bool:
                memory['healthy'] = reply['healthy']
        except ActionError:
            pass
    deadline = time.monotonic() + 1
    try:
        state = system_state.session(platform.run)
    except ActionError:
        state = {'active': None, 'locked': None}
    fresh = state['active'] is not None and state['locked'] is not None
    session = dict(active=state['active'], locked=state['locked'], source='logind',
                   freshness='fresh' if fresh else 'unknown', observedAt=datetime.now(UTC).isoformat())
    return dict(version=1, stopped=bool(core.policy()[0]), session=session, runtimePrivate=private,
                dependencies=dict(availableCount=len(skills['available']), unavailable=skills['unavailable'],
                                  missingTools=missing), voice=voice, memory=memory)
