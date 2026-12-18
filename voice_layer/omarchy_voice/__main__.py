"""Foreground voice service and local keyboard controls."""
import argparse
import asyncio
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import stat
import subprocess
import sys
import termios
import tty

from .metrics import Metrics

COMMANDS = ('activate', 'toggle', 'wake', 'mute', 'stop', 'restart')
CLI_COMMANDS = ('enable', 'disable', 'restart', 'start', 'stop', 'wake', 'standby',
                'toggle', 'status', 'listen', 'logs', 'control', 'memory')
KEYS = {b' ': 'toggle', b'w': 'wake', b'm': 'mute', b'q': 'stop'}

VALID_STATES = {'muted', 'connecting', 'live', 'wake', 'error'}


def _voice_unit():
    return f'oma-voice@{os.getuid()}.service'


def _supervisor_unit():
    return f'oma@{os.getuid()}.service'


def control_dir():
    runtime = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    if not os.path.isabs(runtime):
        raise PermissionError('Unsafe runtime directory')
    directory = Path(runtime) / 'omarchy-voice'
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError('Unsafe voice control directory')
    return directory


def state_path():
    return control_dir() / 'state'


def _systemctl(action):
    return subprocess.run(
        ['systemctl', action, _voice_unit()],
        capture_output=True, text=True,
    )


def _socket_running():
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
            client.connect(str(control_dir() / 'control'))
        return True
    except (FileNotFoundError, ConnectionRefusedError, OSError):
        return False


def _service_active():
    result = _systemctl('is-active')
    return result.returncode == 0 and result.stdout.strip() == 'active'


def send_command(action):
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.settimeout(1)
        sock.sendto(action.encode(), str(control_dir() / 'control'))


def _send(action):
    try:
        send_command(action)
    except (FileNotFoundError, ConnectionRefusedError) as error:
        unit = _voice_unit()
        raise RuntimeError(
            f'Voice controller not running ({unit}). '
            f'Check: systemctl status {_supervisor_unit()} {unit}'
        ) from error

@contextmanager
def controls(command):
    loop = asyncio.get_running_loop()
    directory = control_dir()
    address = directory / 'control'
    with (directory / 'lock').open('a') as lock, socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        address.unlink(missing_ok=True)
        sock.bind(str(address))
        sock.setblocking(False)
        def read_command():
            try:
                data = sock.recv(64)
            except (BlockingIOError, OSError):
                return
            command(data.decode('ascii', 'ignore'))

        loop.add_reader(sock, read_command)
        keyboard = sys.stdin.isatty()
        if keyboard:
            old = tty.setcbreak(sys.stdin.fileno())

            def read_key():
                try:
                    data = os.read(sys.stdin.fileno(), 1)
                except (OSError, ValueError):
                    data = b''
                if not data:
                    loop.remove_reader(sys.stdin)
                    return
                command(KEYS.get(data))

            loop.add_reader(sys.stdin, read_key)
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            loop.add_signal_handler(sig, command, 'stop')
        try:
            yield
        finally:
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                loop.remove_signal_handler(sig)
            if keyboard:
                loop.remove_reader(sys.stdin)
                try:
                    termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old)
                except (OSError, termios.error):
                    pass
            loop.remove_reader(sock)
            address.unlink(missing_ok=True)
            (directory / 'state').unlink(missing_ok=True)


def default_key_file():
    return Path.home() / '.config/omarchy-voice/keys'


def _key_pool(mapping, name):
    slots = sorted((k for k in mapping if k.startswith(name + '_') and k[len(name) + 1:].isdecimal()),
                   key=lambda k: int(k[len(name) + 1:]))
    return tuple(dict.fromkeys(mapping[k].strip() for k in (name, *slots) if mapping.get(k, '').strip()))


def credentials(path=None):
    names = ('GEMINI_API_KEY', 'GROQ_API_KEY')
    paths = [Path(path)] if path is not None else [default_key_file()]
    root = os.getenv('OMA_ROOT')
    if path is None and root and os.path.isabs(root):
        paths.insert(0, Path(root) / '.env')
    pools = {}
    for source in paths:
        try:
            fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            if path is not None:
                raise
            continue
        keys = {}
        with os.fdopen(fd, encoding='utf-8') as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise PermissionError('Use a private, owner-only voice key file (chmod 600)')
            for line in stream:
                name, _, value = line.strip().removeprefix('export ').partition('=')
                name = name.strip()
                base, _, slot = name.rpartition('_')
                if name in names or (base in names and slot.isdecimal()):
                    keys[name] = value.strip().strip('"').strip("'")
        for name in names:
            if name not in pools and (pool := _key_pool(keys, name)):
                pools[name] = pool
        if len(pools) == len(names):
            break
    return tuple(pools.get(name) or _key_pool(os.environ, name) for name in names)


async def run(args):
    metrics = Metrics()
    status = 'stopped'
    mode = args.mode
    greet = True
    changed = asyncio.Event()
    state_file = state_path()
    args.memory_state = state_file.with_name('memory-state')
    state_callback = getattr(args, 'on_state', None)

    def set_state(value):
        nonlocal status
        status = value
        if state_callback is not None:
            state_callback(value)
        pending = state_file.with_suffix('.new')
        pending.write_text(value + '\n')
        pending.replace(state_file)
    args.on_state = set_state

    def command(action):
        nonlocal mode
        if action == 'enable':
            action = 'activate'
        elif action == 'disable':
            action = 'mute'
        if mode == 'stop' or action not in COMMANDS:
            return
        if action == 'toggle':
            action = 'mute' if mode == 'activate' else 'activate'
        if action == 'restart':
            mode = 'activate'
            changed.set()
        elif action != mode:
            mode = action
            changed.set()

    with controls(command):
        print('Space: talk/mute · W: local wake · M: mute · Q: quit', flush=True)
        while mode != 'stop':
            changed.clear()
            if mode == 'mute':
                greet = True
                if status != 'error':
                    set_state('muted')
                await changed.wait()
                continue
            try:
                gemini, groq = credentials(args.env_file) if mode != 'wake' else ((), ())
            except (OSError, UnicodeError) as error:
                print('Voice key file unavailable:', type(error).__name__, file=sys.stderr)
                mode = 'wake'
                set_state('error')
                continue
            if mode != 'wake' and not gemini:
                print('Missing GEMINI_API_KEY. Restart with a key to talk.', file=sys.stderr)
                mode = 'wake'
                set_state('error')
                continue
            set_state('connecting')
            from .runtime import active, failures, standby
            worker_mode = mode
            worker = asyncio.create_task(standby(args, metrics) if mode == 'wake' else active(args, metrics, gemini, groq, greet))
            greet = True
            switch = asyncio.create_task(changed.wait())
            try:
                await asyncio.wait((worker, switch), return_when=asyncio.FIRST_COMPLETED)
            finally:
                worker.cancel()
                switch.cancel()
                result, _ = await asyncio.gather(worker, switch, return_exceptions=True)
            if isinstance(result, Exception):
                for error in failures(result):
                    code = getattr(error, 'code', None)
                    print('Voice stopped:', type(error).__name__, code if isinstance(code, int) else '', file=sys.stderr)
                    if code in (400, 401, 403, 1007, 1008):
                        print('Check Gemini credentials, model access and Live settings.', file=sys.stderr)
                if mode != 'stop':
                    set_state('error')
                    if mode == worker_mode:
                        mode = 'wake' if worker_mode != 'wake' else 'mute'
            elif not changed.is_set():
                greet = mode != 'wake'
                if mode == 'wake':
                    mode = 'activate'
                else:
                    mode = 'wake' if result == 'wake' else 'mute'
    print('MIC OFF · stopped', json.dumps(metrics.report()), flush=True)


def _status():
    if not _socket_running():
        return 'connecting' if _service_active() else 'stopped'
    try:
        value = state_path().read_text().strip()
    except (FileNotFoundError, OSError):
        return 'connecting'
    if value not in VALID_STATES:
        return 'connecting'
    return 'local wake' if value == 'wake' else value


def _oma_root():
    if env_root := os.environ.get('OMA_ROOT'):
        return Path(env_root)
    candidates = [Path(__file__).resolve().parents[2]]
    launcher = Path('/usr/local/bin/oma')
    if launcher.exists():
        candidates.append(launcher.resolve().parents[1])
    candidates.append(Path.home() / 'OMA-JAR')
    for candidate in candidates:
        if (candidate / 'control_core' / 'control.py').is_file() or (candidate / 'memory_core').is_dir():
            return candidate
    raise FileNotFoundError('Set OMA_ROOT to the OMA-JAR checkout')


def _delegate(command, extra):
    root = _oma_root()
    env = os.environ.copy()
    memory = str(root / 'memory_core')
    env['PYTHONPATH'] = os.pathsep.join(
        [str(root / 'voice_layer'), memory, env.get('PYTHONPATH', '')]).rstrip(os.pathsep)
    if command == 'control':
        target = root / 'control_core' / 'control.py'
        python = '/usr/bin/python3' if os.access('/usr/bin/python3', os.X_OK) else sys.executable
        args = [python, str(target), *extra]
    else:
        args = [sys.executable, '-m', 'oma_memory', *extra]
    return subprocess.run(args, env=env).returncode


def _logs(extra):
    return subprocess.run(['journalctl', '-u', _voice_unit(), *extra]).returncode


def main():
    raw = sys.argv[1:]
    if raw and raw[0] in ('control', 'memory'):
        return _delegate(raw[0], raw[1:] or (['status'] if raw[0] == 'memory' else []))
    if raw and raw[0] == 'logs':
        return _logs(['--follow' if item == '-f' else item for item in raw[1:]])
    parser = argparse.ArgumentParser(prog='oma', description='OMA (Oh-mah) · operating system voice')
    parser.add_argument('command', nargs='?', default='run', choices=('run', 'check', *CLI_COMMANDS))
    parser.add_argument('extra', nargs='*', help=argparse.SUPPRESS)
    parser.add_argument('--env-file', type=Path,
                        help='Private key file; values override the default key file')
    parser.add_argument('--source', help='PipeWire microphone node name or serial')
    parser.add_argument('--sink', help='PipeWire speaker node name or serial')
    parser.add_argument('--voice', default='Aoede', help='Gemini prebuilt voice')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--active', dest='mode', action='store_const', const='activate',
                      help='Connect and stream microphone immediately')
    mode.add_argument('--wake', dest='mode', action='store_const', const='wake',
                      help='Listen locally for “Hey OMA”')
    parser.set_defaults(mode='mute')
    args = parser.parse_args()
    extra = args.extra
    if extra and args.command != 'listen':
        parser.error('unrecognized arguments: ' + ' '.join(extra))
    try:
        if args.command in CLI_COMMANDS:
            if args.command == 'status':
                print(_status())
            elif args.command in ('enable', 'start'):
                _send('activate')
            elif args.command == 'disable':
                if _socket_running() or _service_active():
                    _send('mute')
            elif args.command == 'stop':
                if _socket_running() or _service_active():
                    _send('stop')
            elif args.command == 'restart':
                _send('restart')
            elif args.command in ('wake', 'standby'):
                _send('wake')
            elif args.command == 'toggle':
                _send('toggle')
            elif args.command == 'listen':
                action = {'start': 'activate', 'stop': 'mute',
                          'toggle': 'toggle'}.get(extra[0] if extra else 'toggle')
                if action is None or len(extra) > 1:
                    parser.error('listen accepts start, stop, or toggle')
                if action == 'mute' and not (_socket_running() or _service_active()):
                    return 0
                _send(action)
        elif args.command == 'check':
            from .providers import live_config
            from .local import WakeDetector
            from .speech import PlaybackReference, Speech
            for binary in ('pw-record', 'pw-play', 'pw-cli', 'pw-dump', 'stdbuf', 'setpriv'):
                if not shutil.which(binary):
                    parser.error('Missing ' + binary)
            live_config(args.voice, None, True)
            Speech(PlaybackReference()).process(bytes(640))
            try:
                wake = WakeDetector()
            except FileNotFoundError:
                print('Wake model unavailable; local wake disabled.')
            else:
                for _ in range(4):
                    wake.process(bytes(640))
            print('Offline preflight passed. No microphone or network opened.')
            for name, key in zip(('GEMINI_API_KEY', 'GROQ_API_KEY'), credentials(args.env_file)):
                print(name, 'set' if key else 'unset')
        else:
            asyncio.run(run(args))
    except BlockingIOError:
        parser.error('Voice is already running')
    except (FileNotFoundError, ConnectionRefusedError):
        parser.error('Voice not running or runtime directory unavailable')
    except (ImportError, OSError, RuntimeError) as error:
        parser.error(str(error))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())