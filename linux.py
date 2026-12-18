"""Trusted catalog and bounded operations for a Linux desktop session."""
from dataclasses import dataclass, field
import configparser
import ctypes
import hashlib
import json
from operator import itemgetter
import os
from pathlib import Path
import re
import selectors
import signal
import socket
import stat
import subprocess
import shlex
import tempfile
import time

import file_actions

class ActionError(Exception):
    def __init__(self, code, status='blocked'):
        self.code, self.status = code, status
        super().__init__(code)


def require(condition, code):
    if not condition:
        raise ActionError(code)


def text(pattern, limit=128):
    return {'type': 'string', 'pattern': '^' + pattern + '$', 'maxLength': limit}


def number(low, high):
    return {'type': 'integer', 'minimum': low, 'maximum': high}


def valid(value, schema):
    if schema['type'] == 'integer':
        return type(value) is int and schema['minimum'] <= value <= schema['maximum']
    return (type(value) is str and len(value) <= schema['maxLength'] and '\0' not in value
            and re.fullmatch(schema['pattern'], value) and not any(0xD800 <= ord(c) <= 0xDFFF for c in value))


@dataclass(frozen=True)
class Capability:
    description: str
    risk: int
    source: str
    target: dict = field(default_factory=lambda: text('local'))
    params: dict = field(default_factory=dict)
    tools: tuple = ()

    def validate(self, target, params):
        require(valid(target, self.target), 'invalid_target')
        require(type(params) is dict and params.keys() == self.params.keys(), 'invalid_parameters')
        for name, schema in self.params.items():
            require(valid(params[name], schema), 'invalid_' + name)

    def available(self):
        return all(os.access('/usr/bin/' + tool, os.X_OK) for tool in self.tools)

    def manifest(self, name):
        return dict(id=name, version='1.0.0', description=self.description,
                    inputSchema={'target': {'id': self.target}, 'parameters': self.params},
                    outputSchema={'type': 'object', 'required': ['actionId', 'status', 'evidence',
                                  'observedPostconditions', 'durationMs', 'retryable']},
                    supportedPlatforms=['linux'], dependencies=list(self.tools),
                    requiredPermissions=['operator'] if self.risk else ['observe'],
                    sideEffects=[self.description] if self.risk else [], riskClassification=f'R{self.risk}',
                    preconditions=['active unlocked session'] if self.risk else [],
                    verificationStrategy=self.source, recoveryStrategy='inspect',
                    implementationRef='linux:' + name, provenance='local builtin',
                    lifecycle='active' if self.available() else 'disabled')


LOCAL = text('local')
WINDOW = text(r'0x[0-9a-f]{1,16}')
WINDOW_ID = itemgetter('address', 'pid', 'stableId')
WINDOW_MODES = ('normal', 'maximized', 'fullscreen')
FILE = text(r'[A-Za-z0-9][A-Za-z0-9_.-]*')
CONTENT = text(r'[\s\S]*', 65536)
UNIT = text(r'[A-Za-z0-9][A-Za-z0-9_.@-]*\.service')
APP = text(r'[A-Za-z0-9][A-Za-z0-9_. -]*\.desktop')
HYPR = ('hyprctl',)
SYSTEMD = ('systemctl',)
AUDIO = ('wpctl',)
NETWORK = ('nmcli',)
FLATPAK = text(r'[a-zA-Z][\w-]*(?:\.[a-zA-Z][\w-]*){2,}')
URL = text(r'https://[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?/[^\s\\]*', 2048)
WEB = ('python3', 'chromedriver', 'chromium')
PLAYER = text(r'org\.mpris\.MediaPlayer2\.[A-Za-z_-][A-Za-z0-9_-]*(?:\.[A-Za-z_-][A-Za-z0-9_-]*)*', 255)
CONTROL = text(r'[0-9]{1,3}(?:\.[0-9]{1,3}){1,12}:[0-9a-f]{16}', 68)
CAPABILITIES = {
    'skills.state': Capability('List control capabilities by dependency availability', 0, 'local registry'),
    'device.state': Capability('Inspect USB, input classes and Bluetooth links', 0, 'passive sysfs metadata'),
    'hardware.state': Capability('Read hardware and resource telemetry', 0, 'procfs, sysfs and statvfs'),
    'system.state': Capability('Inspect Linux release, uptime and packages', 0, 'kernel, os-release and package database'),
    'process.list': Capability('Inspect own process resource use', 0, 'procfs'),
    'service.list': Capability('Summarize loaded system and user services', 0, 'systemd units', tools=SYSTEMD),
    'session.state': Capability('Inspect login and lock state', 0, 'logind', tools=('loginctl',)),
    'network.interfaces': Capability('Inspect interface link state without addresses', 0, 'sysfs network'),
    'desktop.state': Capability('Inspect workspace and windows', 0, 'Hyprland clients', tools=HYPR),
    'desktop.displays': Capability('Inspect active displays', 0, 'Hyprland monitors', tools=HYPR),
    'desktop.workspaces': Capability('Inspect workspaces without window titles', 0, 'Hyprland workspaces', tools=HYPR),
    'workspace.switch': Capability('Switch to workspace 1–99', 1, 'active workspace', text('[1-9][0-9]?'), {}, HYPR),
    'window.focus': Capability('Focus one window', 1, 'active window', WINDOW, {}, HYPR),
    'window.close': Capability('Request graceful close', 3, 'window disappearance', WINDOW, {}, HYPR),
    'window.move': Capability('Move to another workspace', 1, 'window workspace', WINDOW, {'workspace': number(1, 99)}, HYPR),
    'window.float': Capability('Set floating or tiled mode', 1, 'window floating state', WINDOW, {'state': text('on|off')}, HYPR),
    'window.fullscreen': Capability('Set full screen mode', 1, 'Hyprland window mode', WINDOW, {'state': text('on|off')}, HYPR),
    'window.maximize': Capability('Set maximized mode', 1, 'Hyprland window mode', WINDOW, {'state': text('on|off')}, HYPR),
    'window.position': Capability('Position a floating window', 1, 'window coordinates', WINDOW,
                                  {'x': number(-32768, 32767), 'y': number(-32768, 32767)}, HYPR),
    'window.resize': Capability('Resize a floating window', 1, 'window size', WINDOW, {'width': number(100, 8192), 'height': number(100, 8192)}, HYPR),
    'window.controls': Capability('Inspect focusable controls in the focused app', 3, 'AT-SPI roles', WINDOW, {}, HYPR + ('python3',)),
    'window.control_focus': Capability('Focus one non-editable control', 3, 'AT-SPI focus', WINDOW, {'index': CONTROL}, HYPR + ('python3',)),
    'app.list': Capability('Discover user and system desktop entries', 0, 'desktop files'),
    'app.inspect': Capability('Inspect a desktop entry without launching it', 0, 'desktop metadata', APP),
    'browser.open': Capability('Load an HTTPS page in isolated Chromium', 3, 'WebDriver URL and title', URL, {}, WEB),
    'browser.click': Capability('Click one matching element', 3, 'changed URL', URL,
                                {'selector': text(r'[^\s][\s\S]*', 512), 'destination': URL}, WEB),
    'browser.point': Capability('Click a page coordinate at 1280×800', 3, 'changed URL', URL,
                                {'x': number(0, 1279), 'y': number(0, 799), 'destination': URL}, WEB),
    'app.launch': Capability('Open a system or user desktop entry', 2, 'new window of expected class', APP,
                             {'class': text(r'[A-Za-z0-9_. @-]+')}, ('gio', 'hyprctl')),
    'app.launch_on_workspace': Capability('Open an application and move its new window to a workspace',
                                          3, 'window identity and workspace readback', APP,
                                          {'class': text(r'[A-Za-z0-9_. @-]+'), 'workspace': number(1, 99)},
                                          ('gio', 'hyprctl')),
    'file.search': Capability('Find workspace filenames', 0, 'directory entries', LOCAL, {'query': text(r'[\w.-]*')}),
    'file.read': Capability('Read workspace text', 0, 'file contents and SHA-256', FILE),
    'file.create': Capability('Create a new workspace file', 2, 'SHA-256 readback', FILE, {'text': CONTENT}),
    'file.edit': Capability('Replace a matching file revision', 2, 'SHA-256 readback', FILE,
                            {'text': CONTENT, 'sha256': text('[a-f0-9]{64}')}),
    'file.move': Capability('Move without overwriting', 2, 'both paths and SHA-256', FILE, {'to': FILE}),
    'terminal.run': Capability('Run uname, uptime or df', 0, 'command output', text('uname|uptime|df'), {}, ('uname', 'uptime', 'df')),
    'development.run': Capability('Run isolated make build, test or debug', 3, 'make transcript', text('build|test|debug'), {}, ('bwrap', 'make')),
    'service.state': Capability('Inspect a user service', 0, 'systemd ActiveState', UNIT, {}, SYSTEMD),
    'service.set': Capability('Start or stop a user service', 3, 'systemd ActiveState', UNIT, {'state': text('active|inactive')}, SYSTEMD),
    'package.state': Capability('Inspect an installed Arch package', 0, 'pacman query', text(r'[a-z0-9][a-z0-9+_.-]*'), {}, ('pacman',)),
    'package.install': Capability('Install a user Flatpak from Flathub', 4, 'Flatpak application ID', FLATPAK, {}, ('flatpak',)),
    'network.state': Capability('Inspect connectivity and Wi-Fi radio', 0, 'NetworkManager', tools=NETWORK),
    'network.wifi': Capability('Switch the Wi-Fi radio', 3, 'NetworkManager radio', LOCAL, {'state': text('on|off')}, NETWORK),
    'media.list': Capability('List running media players', 0, 'D-Bus names', tools=('busctl',)),
    'media.state': Capability('Inspect playback without metadata', 0, 'MPRIS PlaybackStatus', PLAYER, {}, ('busctl',)),
    'media.set': Capability('Play, pause or stop a running player', 2, 'MPRIS PlaybackStatus', PLAYER,
                            {'state': text('Playing|Paused|Stopped')}, ('busctl',)),
    'audio.state': Capability('Inspect default output', 0, 'PipeWire volume', tools=AUDIO),
    'audio.volume': Capability('Set volume from 0 to 100', 1, 'PipeWire volume', LOCAL, {'percent': number(0, 100)}, AUDIO),
    'audio.mute': Capability('Mute or unmute output', 1, 'PipeWire mute', LOCAL, {'state': text('on|off')}, AUDIO),
    'display.brightness': Capability('Set backlight from 5 to 100', 1, 'backlight readback', LOCAL, {'percent': number(5, 100)}, ('brightnessctl',)),
}
FILE_ACTIONS = file_actions.capabilities()
CAPABILITIES.update(FILE_ACTIONS)


def _app_dirs():
    data_home = os.environ.get('XDG_DATA_HOME')
    user_apps = (Path(data_home) if data_home and os.path.isabs(data_home)
                 else Path.home() / '.local/share') / 'applications'
    return (user_apps, Path('/usr/share/applications'))


def _app_entry(target):
    for directory in _app_dirs():
        entry = directory / target
        if entry.is_symlink():
            raise ActionError('application_not_found')
        if entry.is_file():
            return entry
    raise ActionError('application_not_found')


def ordinary_app(target):
    """Only system-installed applications and fixed Omarchy launchers skip confirmation."""
    try:
        entry = _app_entry(target)
        info = entry.stat()
        if info.st_mode & 0o022 or entry.parent.is_symlink():
            return False
        parser = configparser.ConfigParser(interpolation=None)
        parser.read(entry, encoding='utf-8')
        app = parser['Desktop Entry']
        if app['Type'] != 'Application' or any(app.getboolean(key, False) for key in
                                              ('Hidden', 'NoDisplay', 'Terminal')):
            return False
        command = app['Exec']
        if entry.parent == Path('/usr/share/applications') and info.st_uid == 0:
            argv = shlex.split(command)
            executable = Path(argv[0]).name.casefold() if argv else ''
            return bool(argv) and executable not in {
                'sh', 'bash', 'dash', 'zsh', 'fish', 'csh', 'ksh', 'python', 'perl', 'ruby',
                'node', 'php', 'lua', 'gjs', 'env', 'busybox', 'xargs', 'pkexec', 'sudo',
                'doas', 'su', 'systemctl', 'pacman', 'flatpak'
            }
        return (info.st_uid == os.getuid() and not app.getboolean('DBusActivatable', False) and
                bool(re.fullmatch(r'omarchy-launch-(?:browser|editor|terminal|webapp https://[^\s%]+)', command)))
    except (configparser.Error, KeyError, OSError, ValueError):
        return False


class Linux:
    def __init__(self, home, check):
        self.workspace = home / 'files'
        self.check = check
        self.dispatched = False

    def begin(self):
        self.check()
        self.dispatched = True

    def run(self, tool, *args, change=False):
        self.check()
        path = '/usr/bin/' + tool
        require(os.access(path, os.X_OK), 'missing_' + tool)
        if change:
            self.begin()
        # An application can outlive gio and inherit its stdout indefinitely.
        output_fd = subprocess.DEVNULL if tool == 'gio' else subprocess.PIPE
        with subprocess.Popen([path, *args], stdin=subprocess.DEVNULL, stdout=output_fd,
                              stderr=subprocess.DEVNULL, start_new_session=True,
                              env={**os.environ, 'LC_ALL': 'C', 'PATH': '/usr/bin'}) as child:
            output = bytearray()
            try:
                with selectors.DefaultSelector() as poll:
                    if child.stdout is not None:
                        poll.register(child.stdout, selectors.EVENT_READ)
                    while child.stdout is not None:
                        self.check()
                        if not poll.select(0.05):
                            continue
                        chunk = os.read(child.stdout.fileno(), 65536)
                        if not chunk:
                            break
                        output.extend(chunk)
                        require(len(output) <= 2**21, 'output_too_large')
                    while child.poll() is None:
                        self.check()
                        time.sleep(0.01)
            finally:
                if child.poll() is None:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            if child.returncode:
                raise ActionError(tool + '_failed', 'failed')
            return output.decode(errors='replace').strip()

    def require_session(self):
        import system_state
        state = system_state.session(self.run)
        require(state['active'] is True and state['locked'] is False, 'session_inactive_or_locked')

    def hypr(self, query):
        # A read can safely fall back to hyprctl. Never repeat a dispatcher.
        runtime = os.environ.get('XDG_RUNTIME_DIR')
        instance = os.environ.get('HYPRLAND_INSTANCE_SIGNATURE')
        if runtime and instance and re.fullmatch(r'[A-Za-z0-9_.-]+', instance):
            path = Path(runtime) / 'hypr' / instance / '.socket.sock'
            try:
                with socket.socket(socket.AF_UNIX) as connection:
                    connection.settimeout(0.25)
                    connection.connect(str(path))
                    connection.sendall(f'j/{query}'.encode())
                    data = bytearray()
                    while True:
                        self.check()
                        chunk = connection.recv(65536)
                        if not chunk:
                            return json.loads(data)
                        data.extend(chunk)
                        require(len(data) <= 2**21, 'output_too_large')
            except (OSError, ValueError):
                pass
        return json.loads(self.run('hyprctl', '-j', query))

    def windows(self):
        windows = []
        for w in self.hypr('clients'):
            if not w['mapped']:
                continue
            mode = w.get('fullscreen')
            if type(mode) is not int or not 0 <= mode < len(WINDOW_MODES):
                mode = None
            windows.append(dict(address=w['address'], pid=w['pid'], stableId=w.get('stableId'),
                                workspace=w['workspace']['id'], monitor=w.get('monitor'), at=w.get('at'),
                                size=w['size'], floating=w['floating'], fullscreen=mode,
                                mode=WINDOW_MODES[mode] if mode is not None else None, **{'class': w['class']}))
        return windows

    def _read_file_state(self, path):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return {'exists': False}
        with os.fdopen(fd, 'rb') as f:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid(), 'unsafe_file')
            data = f.read(262145)
            require(len(data) <= 262144, 'file_too_large')
            return dict(exists=True, sha256=hashlib.sha256(data).hexdigest(), text=data.decode())

    def file_state(self, name):
        if isinstance(name, Path) and name.is_absolute():
            return self._read_file_state(name)
        with file_actions._directory(self.workspace) as workspace:
            if workspace is None:
                return {'exists': False}
            return self._read_file_state(file_actions._path(workspace, str(name)))

    def observe(self, cap, target, p):
        self.check()
        if cap == 'skills.state':
            skills = {'available': [], 'unavailable': []}
            for name, spec in CAPABILITIES.items():
                skills['available' if spec.available() else 'unavailable'].append(name)
            return skills
        if cap == 'device.state':
            import devices
            return devices.observe()
        if cap == 'hardware.state':
            import hardware
            return hardware.observe()
        if cap in ('system.state', 'process.list', 'service.list', 'session.state', 'network.interfaces'):
            import system_state
            if cap == 'system.state':
                return system_state.system()
            if cap == 'process.list':
                return system_state.processes(self.check)
            if cap == 'service.list':
                return system_state.services(self.run)
            if cap == 'session.state':
                return system_state.session(self.run)
            return system_state.network()
        if cap.startswith('media.'):
            import media
            return media.observe(self.run, target)
        if cap.startswith('browser.'):
            require(p.get('destination') != target, 'unchanged_destination')
            return {'session': 'new'}
        if cap == 'desktop.state':
            return dict(workspace=self.hypr('activeworkspace')['id'], active=self.hypr('activewindow').get('address'), windows=self.windows())
        if cap == 'desktop.workspaces':
            return {'workspaces': [{k: w[k] for k in ('id', 'monitor', 'windows')} for w in self.hypr('workspaces')]}
        if cap == 'desktop.displays':
            return {'displays': [{k: m[k] for k in ('name', 'width', 'height', 'scale', 'focused')} for m in self.hypr('monitors')]}
        if cap == 'workspace.switch':
            return {'workspace': self.hypr('activeworkspace')['id']}
        if cap.startswith('window.'):
            windows = self.windows()
            w = next((w for w in windows if w['address'] == target), None)
            if w is None:
                return {'exists': False}
            if cap in ('window.controls', 'window.control_focus'):
                require(sum(other['pid'] == w['pid'] for other in windows) == 1, 'ambiguous_app_window')
            return dict(w, exists=True, focused=self.hypr('activewindow').get('address') == target)
        if cap == 'app.list':
            names = {}
            for directory in _app_dirs():
                if not directory.is_dir() or directory.is_symlink():
                    continue
                for f in directory.glob('*.desktop'):
                    if valid(f.name, APP) and f.name not in names:
                        names[f.name] = not f.is_symlink() and f.is_file()
            return {'applications': sorted(name for name, ok in names.items() if ok)}
        if cap == 'app.inspect':
            entry = _app_entry(target)
            parser = configparser.ConfigParser(interpolation=None, strict=False)
            try:
                parser.read(entry, encoding='utf-8')
                section = parser['Desktop Entry']
                return {'name': section['Name'], 'class': section.get('StartupWMClass'),
                        'dbus': section.get('DBusActivatable') == 'true',
                        'actions': list(filter(None, section.get('Actions', '').split(';'))),
                        'noDisplay': section.get('NoDisplay') == 'true',
                        'launchable': (section.get('Type') == 'Application' and 'Exec' in section
                                       and section.get('Hidden') != 'true')}
            except (configparser.Error, KeyError, UnicodeError):
                raise ActionError('invalid_desktop_entry') from None
        if cap in ('app.launch', 'app.launch_on_workspace'):
            if cap == 'app.launch_on_workspace':
                require(self.hypr('status').get('configProvider') == 'lua', 'requires_hyprland_lua')
            return {'identities': {WINDOW_ID(w) for w in self.windows()}}
        if cap in FILE_ACTIONS:
            return file_actions.observe(self, cap, target, p)
        if cap.startswith('file.') or cap == 'development.run':
            with file_actions._directory(self.workspace) as workspace:
                if cap == 'file.search':
                    if workspace is None:
                        return {'matches': []}
                    with os.scandir(workspace) as entries:
                        return {'matches': sorted(entry.name for entry in entries
                                                  if valid(entry.name, FILE) and p['query'] in entry.name
                                                  and entry.is_file(follow_symlinks=False))}
                if cap == 'development.run':
                    makefile = (workspace / 'Makefile') if workspace else None
                    return {'makefile': bool(makefile and makefile.is_file() and not makefile.is_symlink())}
                state = self._read_file_state(file_actions._path(workspace, target)) if workspace else {'exists': False}
                if cap == 'file.read' and not state['exists']:
                    raise ActionError('missing_file', 'failed')
                return state
        if cap == 'terminal.run':
            args = {'uname': ['-sr'], 'uptime': ['-p'], 'df': ['-h', '/']}
            output = self.run(target, *args[target])
            require(output, 'empty_output')
            return {'stdout': output}
        if cap.startswith('service.'):
            out = self.run('systemctl', '--user', 'show', '-p', 'LoadState', '-p', 'ActiveState', target)
            info = dict(line.split('=', 1) for line in out.splitlines())
            return {'load': info['LoadState'], 'state': info['ActiveState']}
        if cap == 'package.state':
            name, version = self.run('pacman', '-Q', '--', target).split()
            require(name == target, 'package_mismatch')
            return {'package': name, 'version': version}
        if cap == 'package.install':
            ids = self.run('flatpak', 'list', '--user', '--app', '--columns=application').splitlines()
            return {'installed': target in ids}
        if cap.startswith('network.'):
            wifi = self.run('nmcli', '-t', 'radio', 'wifi')
            require(wifi in ('enabled', 'disabled'), 'unknown_radio')
            return {'state': 'on' if wifi == 'enabled' else 'off', 'connectivity': self.run('nmcli', '-t', 'networking', 'connectivity')}
        if cap.startswith('audio.'):
            out = self.run('wpctl', 'get-volume', '@DEFAULT_AUDIO_SINK@')
            require(out.startswith('Volume: '), 'unknown_volume')
            return {'percent': round(float(out.split()[1]) * 100), 'state': 'on' if '[MUTED]' in out else 'off'}
        if cap == 'display.brightness':
            maximum = int(self.run('brightnessctl', '-c', 'backlight', 'max'))
            require(maximum > 0, 'invalid_backlight')
            current = int(self.run('brightnessctl', '-c', 'backlight', 'get'))
            return {'percent': round(current * 100 / maximum)}
        raise ActionError('unsupported_capability')

    @staticmethod
    def publish(source, dest):
        AT_FDCWD, RENAME_NOREPLACE = -100, 1
        renameat2 = getattr(ctypes.CDLL(None, use_errno=True), 'renameat2', None)
        require(renameat2 is not None, 'renameat2_unavailable')
        renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        if renameat2(AT_FDCWD, os.fsencode(source), AT_FDCWD, os.fsencode(dest), RENAME_NOREPLACE):
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), dest)

    def change_file(self, cap, target, p, before):
        with file_actions._directory(self.workspace, create=cap == 'file.create') as workspace:
            require(workspace is not None, 'missing_file' if cap == 'file.move' else 'stale_revision')
            path = file_actions._path(workspace, target)
            if cap == 'file.move':
                require(before['exists'], 'missing_file')
                dest = file_actions._path(workspace, p['to'])
                require(not os.path.lexists(dest), 'destination_exists')
                self.begin()
                self.publish(path, dest)
                require(not os.path.lexists(path), 'source_remains')
                expected = before['sha256']
            else:
                dest = path
                if cap == 'file.edit':
                    require(before.get('sha256') == p['sha256'], 'stale_revision')
                else:
                    require(not before['exists'], 'file_exists')
                data = p['text'].encode()
                expected = hashlib.sha256(data).hexdigest()
                with tempfile.NamedTemporaryFile(dir=workspace, prefix='.stage-', delete=False) as tmp:
                    try:
                        tmp.write(data)
                        tmp.flush()
                        os.fsync(tmp.fileno())
                        require(self._read_file_state(path) == before, 'stale_revision')
                        self.begin()
                        if cap == 'file.edit':
                            os.replace(tmp.name, path)
                        else:
                            self.publish(tmp.name, path)
                    finally:
                        Path(tmp.name).unlink(missing_ok=True)
            after = self._read_file_state(dest)
            require(after.get('sha256') == expected, 'file_verification_failed')
            return {'name': dest.name, 'sha256': expected, 'exists': True}

    def _move_new_window(self, window, before, workspace):
        address, pid, stable = WINDOW_ID(window)
        require(valid(address, WINDOW) and type(pid) is int and pid > 0 and
                isinstance(stable, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,64}', stable),
                'window_identity_required')
        self.require_session()
        self.check()
        # Recheck all candidates, not just the first address, before moving anything.
        matches = [w for w in self.windows() if w['class'].casefold() == window['class'].casefold()
                   and WINDOW_ID(w) not in before['identities']]
        if len(matches) != 1 or WINDOW_ID(matches[0]) != WINDOW_ID(window):
            raise ActionError('new_window_changed', 'partial')
        if matches[0]['workspace'] != workspace:
            expr = (f'local w = hl.get_window("address:{address}"); '
                    f'if w and w.mapped and w.pid == {pid} and w.stable_id == "{stable}" '
                    f'then hl.dispatch(hl.dsp.window.move({{ window = w, workspace = "{workspace}", '
                    f'follow = false }})) end')
            self.run('hyprctl', 'eval', expr, change=True)
        until = time.monotonic() + 5
        while True:
            after = self.observe('window.move', address, {'workspace': workspace})
            if (after.get('pid'), after.get('stableId'), after.get('class')) != (pid, stable, window['class']):
                raise ActionError('window_replaced', 'unknown')
            if after['workspace'] == workspace:
                return {k: after[k] for k in ('address', 'class', 'pid', 'workspace')}
            if time.monotonic() >= until:
                raise ActionError('move_not_confirmed', 'partial')
            time.sleep(0.05)

    def apply(self, cap, target, p, before):
        if cap == 'media.set':
            import media
            return media.apply(self.run, self.check, target, p, before)
        if cap.startswith('browser.'):
            worker = str(Path(__file__).with_name('browser.py'))
            result = json.loads(self.run('python3', '-I', worker, target, json.dumps(p), change=True))
            require(result['url'] == p.get('destination', target), 'unexpected_destination')
            return result
        if cap in FILE_ACTIONS:
            return file_actions.apply(self, cap, target, p, before)
        if cap.startswith('file.'):
            return self.change_file(cap, target, p, before)
        if cap == 'development.run':
            require(before['makefile'], 'missing_makefile')
            with file_actions._directory(self.workspace) as workspace:
                makefile = (workspace / 'Makefile') if workspace else None
                require(bool(makefile and makefile.is_file() and not makefile.is_symlink()), 'missing_makefile')
            output = self.run('bwrap', '--unshare-all', '--die-with-parent', '--new-session', '--clearenv',
                              '--setenv', 'PATH', '/usr/bin', '--ro-bind', '/usr', '/usr', '--symlink', 'usr/bin', '/bin',
                              '--symlink', 'usr/lib', '/lib', '--symlink', 'usr/lib', '/lib64', '--dev', '/dev', '--proc', '/proc',
                              '--tmpfs', '/tmp', '--overlay-src', str(self.workspace), '--tmp-overlay', '/src', '--chdir', '/src',
                              '/usr/bin/make', '--trace', target, change=True)
            require(output, 'empty_build_transcript')
            return {'target': target, 'stdout': output[-4096:]}
        if cap.startswith('window.') or cap == 'workspace.switch':
            if cap.startswith('window.'):
                current = self.observe(cap, target, p)
                require(current == before, 'window_changed')
                if cap in ('window.controls', 'window.control_focus'):
                    require(current.get('focused'), 'window_not_focused')
                    pid = current['pid']
                    ticks = Path(f'/proc/{pid}/stat').read_bytes().rsplit(b')', 1)[1].split()[19]
                    worker = str(Path(__file__).with_name('accessibility.py'))
                    focus = cap == 'window.control_focus'
                    args = ('focus', p['index']) if focus else ('list',)
                    result = json.loads(self.run('python3', '-I', worker, str(pid), ticks, *args, change=focus))
                    require(self.observe(cap, target, p) == current, 'window_changed')
                    if focus:
                        require(result['index'] == p['index'] and result['focused'] is True, 'focus_unconfirmed')
                    return result
            command = 'dispatch'
            if cap == 'workspace.switch':
                expr = f'focus({{ workspace = "{target}" }})'
                desired = {'workspace': int(target)}
            else:
                require(before['exists'], 'window_not_found')
                selector = f'window = "address:{target}"'
                if cap == 'window.focus':
                    expr, desired = f'focus({{ {selector} }})', {'focused': True}
                elif cap == 'window.close':
                    expr, desired = f'window.close({{ {selector} }})', {'exists': False}
                elif cap == 'window.move':
                    expr = f'window.move({{ {selector}, workspace = "{p["workspace"]}", follow = false }})'
                    desired = p
                elif cap == 'window.float':
                    expr = f'window.float({{ {selector}, action = "{p["state"]}" }})'
                    desired = {'floating': p['state'] == 'on'}
                elif cap in ('window.fullscreen', 'window.maximize'):
                    pid, stable = before['pid'], before['stableId']
                    require(type(pid) is int and pid > 0 and isinstance(stable, str)
                            and re.fullmatch(r'[A-Za-z0-9_-]{1,64}', stable), 'window_identity_required')
                    require(before['fullscreen'] is not None, 'unknown_window_mode')
                    mode = 2 if cap == 'window.fullscreen' else 1
                    enable = p['state'] == 'on'
                    # Unsetting one mode must not clear the other.
                    if (before['fullscreen'] == mode) == enable:
                        return current
                    action = 'set' if enable else 'unset'
                    desired = {'fullscreen': mode if enable else 0}
                    # Check identity inside the compositor too: addresses can be reused between IPC calls.
                    command = 'eval'
                    expr = (f'local w = hl.get_window("address:{target}"); '
                            f'if w and w.mapped and w.pid == {pid} and w.stable_id == "{stable}" '
                            f'and w.active == {str(before["focused"]).lower()} and (w.fullscreen or 0) == {before["fullscreen"]} '
                            f'then hl.dispatch(hl.dsp.window.fullscreen({{ window = w, mode = "{WINDOW_MODES[mode]}", '
                            f'action = "{action}" }})) end')
                elif cap == 'window.position':
                    require(before['floating'], 'window_not_floating')
                    expr = f'window.move({{ {selector}, x = {p["x"]}, y = {p["y"]}, relative = false }})'
                    desired = {'at': [p['x'], p['y']], 'floating': True}
                elif cap == 'window.resize':
                    require(before['floating'], 'window_not_floating')
                    expr = f'window.resize({{ {selector}, x = {p["width"]}, y = {p["height"]}, relative = false }})'
                    desired = {'size': [p['width'], p['height']]}
                else:
                    raise ActionError('unsupported_capability')
            require(self.hypr('status').get('configProvider') == 'lua', 'requires_hyprland_lua')
            self.run('hyprctl', command, f'hl.dsp.{expr}' if command == 'dispatch' else expr, change=True)
        elif cap in ('app.launch', 'app.launch_on_workspace'):
            entry = _app_entry(target)
            expected_class = p['class'].casefold()
            self.run('gio', 'launch', str(entry), change=True)
        elif cap == 'service.set':
            require(before['load'] == 'loaded', 'service_not_loaded')
            self.run('systemctl', '--user', '--no-ask-password', 'start' if p['state'] == 'active' else 'stop', target, change=True)
            desired = p
        elif cap == 'package.install':
            require(not before['installed'], 'already_installed')
            self.run('flatpak', 'install', '--user', '--noninteractive', '--app', 'flathub', target, change=True)
            desired = {'installed': True}
        elif cap == 'network.wifi':
            self.run('nmcli', 'radio', 'wifi', p['state'], change=True)
            desired = p
        elif cap == 'audio.volume':
            self.run('wpctl', 'set-volume', '@DEFAULT_AUDIO_SINK@', f'{p["percent"]}%', change=True)
            desired = p
        elif cap == 'audio.mute':
            self.run('wpctl', 'set-mute', '@DEFAULT_AUDIO_SINK@', '1' if p['state'] == 'on' else '0', change=True)
            desired = p
        elif cap == 'display.brightness':
            self.run('brightnessctl', '-c', 'backlight', 'set', f'{p["percent"]}%', change=True)
            desired = p
        else:
            raise ActionError('unsupported_capability')
        until = time.monotonic() + 5
        while True:
            if cap in ('app.launch', 'app.launch_on_workspace'):
                self.check()
                matches = [w for w in self.windows() if w['class'].isascii()
                           and w['class'].casefold() == expected_class and WINDOW_ID(w) not in before['identities']]
                if matches:
                    if cap == 'app.launch_on_workspace':
                        if len(matches) != 1:
                            raise ActionError('ambiguous_new_window', 'partial')
                        return self._move_new_window(matches[0], before, p['workspace'])
                    return {k: matches[0][k] for k in ('address', 'class', 'pid')}
            else:
                after = self.observe(cap, target, p)
                if cap.startswith('window.') and after['exists']:
                    require((after['pid'], after['stableId']) == (before['pid'], before['stableId']), 'window_replaced')
                if all(after.get(k) == v for k, v in desired.items()):
                    return after
            if time.monotonic() >= until:
                raise ActionError('effect_not_observed', 'unknown')
            time.sleep(0.05)
