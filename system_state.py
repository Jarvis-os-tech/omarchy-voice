"""Bounded, read-only native observations for the local Linux session."""
import json
import math
import os
from pathlib import Path
import platform
import re

import linux


_PROC = Path('/proc')
_NET = Path('/sys/class/net')
_PACMAN = Path('/var/lib/pacman/local')
_DPKG = Path('/var/lib/dpkg/status')
_PROCESS_LIMIT = 256


def _read(path, size, directory=None):
    with os.fdopen(os.open(path, os.O_RDONLY, dir_fd=directory), 'rb', buffering=0) as stream:
        return stream.read(size)


def _packages():
    try:
        with os.scandir(_PACMAN) as entries:
            count = 0
            for i, entry in enumerate(entries):
                if i >= 65536:
                    return 'pacman', None
                if entry.is_dir(follow_symlinks=False) and entry.name.count('-') >= 2:
                    count += 1
            return 'pacman', count
    except FileNotFoundError:
        pass
    except OSError:
        return 'pacman', None
    try:
        with _DPKG.open('rb') as status:
            if os.fstat(status.fileno()).st_size > 16 * 1024 * 1024:
                return 'dpkg', None
            count = sum(line.startswith(b'Status: ') and line.rstrip().endswith(b' installed')
                        for line in status)
            return 'dpkg', count
    except OSError:
        return None, None


def system():
    try:
        distro = platform.freedesktop_os_release()
    except OSError:
        distro = {}
    try:
        uptime = float(_read(_PROC / 'uptime', 128).split()[0])
        if not math.isfinite(uptime) or uptime < 0:
            uptime = None
    except (OSError, ValueError, IndexError):
        uptime = None
    manager, count = _packages()
    return dict(kernel=os.uname().release, distribution=distro.get('ID'), version=distro.get('VERSION_ID'),
                uptimeSeconds=uptime, packageManager=manager, installedPackages=count)


def _process(entry, uid, page_size, ticks):
    # Pin the process directory: after exit a recycled PID must not supply the executable.
    directory = os.open(entry.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        owner = re.search(rb'^Uid:\s+(\d+)\s+(\d+)', _read('status', 4096, directory), re.M)
        if not owner or int(owner[1]) != uid or int(owner[2]) != uid:
            return None
        # comm can contain spaces, newlines and ')' and is not a trusted executable name.
        fields = _read('stat', 4096, directory).rsplit(b') ', 1)[1].split(None, 22)
        user, kernel, rss = int(fields[11]), int(fields[12]), int(fields[21])
        if min(user, kernel, rss) < 0 or max(user, kernel, rss) >= 2**64:
            return None
        try:
            name = os.path.basename(os.readlink('exe', dir_fd=directory))
        except OSError:
            name = None
        if name and not re.fullmatch(r'[A-Za-z0-9_+.-]{1,64}', name):
            name = None
        return dict(pid=int(entry.name), name=name, rssBytes=rss * page_size,
                    userSeconds=user / ticks, systemSeconds=kernel / ticks)
    finally:
        os.close(directory)


def processes(check):
    uid = os.getuid()
    page_size, ticks = os.sysconf('SC_PAGE_SIZE'), os.sysconf('SC_CLK_TCK')
    rows = []
    truncated = False
    try:
        with os.scandir(_PROC) as entries:
            for i, entry in enumerate(entries):
                if i % 32 == 0:
                    check()
                if i >= 4096:
                    truncated = True
                    break
                if not entry.name.isdecimal():
                    continue
                try:
                    row = _process(entry, uid, page_size, ticks)
                except (OSError, IndexError, ValueError):
                    continue  # Tasks may exit or become unreadable between any two reads.
                if row is not None:
                    if len(rows) == _PROCESS_LIMIT:
                        truncated = True
                        break
                    rows.append(row)
    except OSError:
        rows = truncated = None
    return dict(owner='currentUser', processes=rows, truncated=truncated)


def _query(run, tool, *args):
    try:
        return run(tool, *args)
    except linux.ActionError as exc:
        if exc.code not in ('missing_' + tool, tool + '_failed', 'output_too_large'):
            raise
        return None
    except OSError:
        return None


def _services(run, scope):
    output = _query(run, 'systemctl', '--' + scope, 'list-units', '--type=service', '--all',
                    '--no-pager', '--output=json')
    if output is None:
        return None
    try:
        units = json.loads(output)
    except (ValueError, RecursionError):
        return None
    if not isinstance(units, list):
        return None
    # Instance names and descriptions can contain users, addresses and paths.
    loaded = active = failed = 0
    for unit in units:
        if not isinstance(unit, dict) or not all(isinstance(unit.get(k), str) for k in ('load', 'active')):
            return None
        loaded += unit['load'] == 'loaded'
        active += unit['active'] == 'active'
        failed += unit['active'] == 'failed'
    return dict(loaded=loaded, active=active, failed=failed)


def services(run):
    return {scope: _services(run, scope) for scope in ('user', 'system')}


def session(run):
    identifier = os.environ.get('XDG_SESSION_ID', 'self')
    if not re.fullmatch(r'[A-Za-z0-9]{1,64}', identifier):
        identifier = 'self'
    reply = _query(run, 'loginctl', 'show-session', identifier, '--no-pager', '-p', 'User', '-p', 'Active',
                   '-p', 'LockedHint', '-p', 'State', '-p', 'Type', '-p', 'Remote', '-p', 'IdleHint')
    fields = dict(line.split('=', 1) for line in (reply or '').splitlines() if '=' in line)
    if fields.get('User') != str(os.getuid()):
        fields.clear()
    state, kind = fields.get('State'), fields.get('Type')
    flag = {'yes': True, 'no': False}.get
    return dict(active=flag(fields.get('Active')), locked=flag(fields.get('LockedHint')),
                idle=flag(fields.get('IdleHint')), remote=flag(fields.get('Remote')),
                state=state if state in ('online', 'active', 'closing', 'opening') else None,
                type=kind if kind in ('tty', 'x11', 'wayland', 'mir', 'web') else None)


def network():
    # Predictable network names can embed a MAC address. Use the kernel index.
    rows = []
    truncated = False
    try:
        with os.scandir(_NET) as entries:
            for i, entry in enumerate(entries):
                if i >= 128:
                    truncated = True
                    break
                path = Path(entry.path)
                try:
                    index = int(_read(path / 'ifindex', 32))
                except (OSError, ValueError):
                    continue
                try:
                    state = _read(path / 'operstate', 32).strip().decode('ascii')
                except (OSError, ValueError):
                    state = None
                if state not in ('up', 'down', 'lowerlayerdown', 'testing', 'dormant', 'notpresent'):
                    state = None
                rows.append(dict(index=index, operstate=state))
    except OSError:
        return dict(interfaces=None, truncated=None)
    rows.sort(key=lambda row: row['index'])
    return dict(interfaces=rows, truncated=truncated)
