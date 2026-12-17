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
import tempfile
import time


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
FILE = text(r'[A-Za-z0-9][A-Za-z0-9_.-]*')
CONTENT = text(r'[\s\S]*', 65536)
UNIT = text(r'[A-Za-z0-9][A-Za-z0-9_.@-]*\.service')
APP = text(r'[A-Za-z0-9][A-Za-z0-9_.-]*\.desktop')
HYPR = ('hyprctl',)
SYSTEMD = ('systemctl',)
AUDIO = ('wpctl',)
NETWORK = ('nmcli',)
FLATPAK = text(r'[a-zA-Z][\w-]*(?:\.[a-zA-Z][\w-]*){2,}')
URL = text(r'https://[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?/[^\s\\]*', 2048)
WEB = ('python3', 'chromedriver', 'chromium')
CAPABILITIES = {
    'desktop.state': Capability('Inspect workspace and windows', 0, 'Hyprland clients', tools=HYPR),
    'desktop.displays': Capability('Inspect active displays', 0, 'Hyprland monitors', tools=HYPR),
    'workspace.switch': Capability('Switch to workspace 1–99', 1, 'active workspace', text('[1-9][0-9]?'), {}, HYPR),
    'window.focus': Capability('Focus one window', 1, 'active window', WINDOW, {}, HYPR),
    'window.close': Capability('Request graceful close', 3, 'window disappearance', WINDOW, {}, HYPR),
    'window.move': Capability('Move to another workspace', 1, 'window workspace', WINDOW, {'workspace': number(1, 99)}, HYPR),
    'window.resize': Capability('Resize a floating window', 1, 'window size', WINDOW, {'width': number(100, 8192), 'height': number(100, 8192)}, HYPR),
    'app.list': Capability('Discover system desktop entries', 0, 'desktop files'),
    'app.inspect': Capability('Inspect a desktop entry without launching it', 0, 'desktop metadata', APP),
    'browser.open': Capability('Load an HTTPS page in isolated Chromium', 3, 'WebDriver URL and title', URL, {}, WEB),
    'browser.click': Capability('Click one matching element', 3, 'changed URL', URL,
                                {'selector': text(r'[^\s][\s\S]*', 512), 'destination': URL}, WEB),
    'browser.point': Capability('Click a page coordinate at 1280×800', 3, 'changed URL', URL,
                                {'x': number(0, 1279), 'y': number(0, 799), 'destination': URL}, WEB),
    'app.launch': Capability('Open a system desktop entry', 2, 'new window of expected class', APP,
                             {'class': text(r'[A-Za-z0-9_. -]+')}, ('gio', 'hyprctl')),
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
    'audio.state': Capability('Inspect default output', 0, 'PipeWire volume', tools=AUDIO),
    'audio.volume': Capability('Set volume from 0 to 100', 1, 'PipeWire volume', LOCAL, {'percent': number(0, 100)}, AUDIO),
    'audio.mute': Capability('Mute or unmute output', 1, 'PipeWire mute', LOCAL, {'state': text('on|off')}, AUDIO),
    'display.brightness': Capability('Set backlight from 5 to 100', 1, 'backlight readback', LOCAL, {'percent': number(5, 100)}, ('brightnessctl',)),
}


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
        session = os.environ.get('XDG_SESSION_ID', 'self')
        info = self.run('loginctl', 'show-session', session, '-p', 'Active', '-p', 'LockedHint', '-p', 'User')
        require({'Active=yes', 'LockedHint=no', f'User={os.getuid()}'} <= set(info.splitlines()), 'session_inactive_or_locked')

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
        return [dict(address=w['address'], pid=w['pid'], stableId=w.get('stableId'),
                     workspace=w['workspace']['id'], size=w['size'], floating=w['floating'],
                     **{'class': w['class']}) for w in self.hypr('clients') if w['mapped']]

    def file_state(self, name):
        path = self.workspace / name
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

    def observe(self, cap, target, p):
        self.check()
        if cap.startswith('browser.'):
            require(p.get('destination') != target, 'unchanged_destination')
            return {'session': 'new'}
        if cap == 'desktop.state':
            return dict(workspace=self.hypr('activeworkspace')['id'], active=self.hypr('activewindow').get('address'), windows=self.windows())
        if cap == 'desktop.displays':
            return {'displays': [{k: m[k] for k in ('name', 'width', 'height', 'scale', 'focused')} for m in self.hypr('monitors')]}
        if cap == 'workspace.switch':
            return {'workspace': self.hypr('activeworkspace')['id']}
        if cap.startswith('window.'):
            w = next((w for w in self.windows() if w['address'] == target), None)
            if w is None:
                return {'exists': False}
            return dict(w, exists=True, focused=self.hypr('activewindow').get('address') == target)
        if cap == 'app.list':
            return {'applications': sorted(f.name for f in Path('/usr/share/applications').glob('*.desktop') if valid(f.name, APP))}
        if cap == 'app.inspect':
            entry = Path('/usr/share/applications') / target
            require(entry.is_file() and not entry.is_symlink(), 'application_not_found')
            parser = configparser.ConfigParser(interpolation=None, strict=False)
            try:
                parser.read(entry, encoding='utf-8')
                section = parser['Desktop Entry']
                return {'name': section['Name'], 'class': section.get('StartupWMClass'),
                        'dbus': section.get('DBusActivatable') == 'true',
                        'actions': list(filter(None, section.get('Actions', '').split(';'))),
                        'launchable': section.get('Type') == 'Application' and 'Exec' in section}
            except configparser.Error:
                raise ActionError('invalid_desktop_entry') from None
        if cap == 'app.launch':
            return {'identities': {WINDOW_ID(w) for w in self.windows()}}
        if cap.startswith('file.') or cap == 'development.run':
            require(not self.workspace.is_symlink(), 'unsafe_workspace')
            if cap == 'file.search':
                names = self.workspace.iterdir() if self.workspace.exists() else ()
                return {'matches': sorted(f.name for f in names if valid(f.name, FILE) and p['query'] in f.name and not f.is_symlink() and f.is_file())}
            if cap == 'development.run':
                return {'makefile': (self.workspace / 'Makefile').is_file()}
            state = self.file_state(target)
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
        self.workspace.mkdir(mode=0o700, exist_ok=True)
        path = self.workspace / target
        if cap == 'file.move':
            require(before['exists'], 'missing_file')
            dest = self.workspace / p['to']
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
            with tempfile.NamedTemporaryFile(dir=self.workspace, prefix='.stage-', delete=False) as tmp:
                try:
                    tmp.write(data)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    require(self.file_state(target) == before, 'stale_revision')
                    self.begin()
                    if cap == 'file.edit':
                        os.replace(tmp.name, path)
                    else:
                        self.publish(tmp.name, path)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
        after = self.file_state(dest.name)
        require(after.get('sha256') == expected, 'file_verification_failed')
        return {'name': dest.name, 'sha256': expected, 'exists': True}

    def apply(self, cap, target, p, before):
        if cap.startswith('browser.'):
            worker = str(Path(__file__).with_name('browser.py'))
            result = json.loads(self.run('python3', '-I', worker, target, json.dumps(p), change=True))
            require(result['url'] == p.get('destination', target), 'unexpected_destination')
            return result
        if cap.startswith('file.'):
            return self.change_file(cap, target, p, before)
        if cap == 'development.run':
            require(before['makefile'], 'missing_makefile')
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
                else:
                    require(before['floating'], 'window_not_floating')
                    expr = f'window.resize({{ {selector}, x = {p["width"]}, y = {p["height"]}, relative = false }})'
                    desired = {'size': [p['width'], p['height']]}
            require(self.hypr('status').get('configProvider') == 'lua', 'requires_hyprland_lua')
            self.run('hyprctl', 'dispatch', f'hl.dsp.{expr}', change=True)
        elif cap == 'app.launch':
            entry = Path('/usr/share/applications') / target
            require(entry.is_file() and not entry.is_symlink(), 'application_not_found')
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
            if cap == 'app.launch':
                self.check()
                for w in self.windows():
                    if w['class'].casefold() == expected_class and WINDOW_ID(w) not in before['identities']:
                        return {k: w[k] for k in ('address', 'class', 'pid')}
            else:
                after = self.observe(cap, target, p)
                if cap.startswith('window.') and after['exists']:
                    require((after['pid'], after['stableId']) == (before['pid'], before['stableId']), 'window_replaced')
                if all(after.get(k) == v for k, v in desired.items()):
                    return after
            if time.monotonic() >= until:
                raise ActionError('effect_not_observed', 'unknown')
            time.sleep(0.05)
