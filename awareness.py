"""On-demand local observations. Only a foreground subscriber keeps a change cache."""
from datetime import UTC, datetime
import os
from pathlib import Path
import re
import select
import socket
import time

from linux import ActionError, CAPABILITIES, Linux, require


DESKTOP = ('desktop.state', 'desktop.workspaces', 'desktop.displays')
SENSORS = ('hardware.state', 'system.state', 'session.state', *DESKTOP, 'process.list',
           'service.list', 'network.interfaces', 'network.state', 'app.list', 'media.list',
           'device.state', 'skills.state')
PRIVATE = frozenset((*SENSORS, 'file.trash_list')) - {'hardware.state', 'system.state', 'session.state'}


def _events():
    runtime = os.getenv('XDG_RUNTIME_DIR')
    instance = os.getenv('HYPRLAND_INSTANCE_SIGNATURE', '')
    if not runtime or not re.fullmatch(r'[A-Za-z0-9_.-]+', instance):
        return None
    stream = socket.socket(socket.AF_UNIX)
    try:
        stream.settimeout(.25)
        stream.connect(str(Path(runtime) / 'hypr' / instance / '.socket2.sock'))
        return stream
    except OSError:
        stream.close()
        return None


def _updates(sensors, check):
    desktop = tuple(key for key in sensors if key in DESKTOP)
    stream = None
    refresh = 0
    try:
        while True:
            check()
            remaining = refresh - time.monotonic()
            if remaining <= 0:
                if desktop and stream is None:
                    stream = _events()
                yield sensors
                refresh = time.monotonic() + 10
            elif select.select([stream] if stream else [], [], [], min(1, remaining))[0]:
                # Event payloads may include private titles. Discard them and requery native state.
                time.sleep(.25)
                try:
                    if stream.recv(65536):
                        yield desktop
                        continue
                except OSError:
                    pass
                stream.close()
                stream = None
                yield desktop
    finally:
        if stream is not None:
            stream.close()


def _snapshot(platform, sensors):
    private = PRIVATE.intersection(sensors)
    values = {}
    for key in sensors:
        if key in private:
            continue
        values[key] = _read(platform, key)
    if private:
        try:
            platform.require_session()
            for key in private:
                values[key] = _read(platform, key)
            platform.require_session()
        except (ActionError, OSError):
            values.update(dict.fromkeys(private))
    return values


def _read(platform, key):
    try:
        value = platform.observe(key, 'local', {})
        return value if any(field is not None for field in value.values()) else None
    except (ActionError, OSError, ValueError, KeyError):
        return None


def sense(core, sensors, watch):
    sensors = tuple(dict.fromkeys(sensors)) or SENSORS
    require(all(key in SENSORS for key in sensors), 'unknown_sensor')
    stopped, epoch = core.policy()
    require(not stopped, 'emergency_stop')

    def policy():
        require(core.policy() == (0, epoch), 'emergency_stop')

    def check():
        policy()
        require(time.monotonic() < deadline, 'deadline')

    platform = Linux(core.home, check)
    cache = {}
    for keys in _updates(sensors, policy) if watch else (sensors,):
        deadline = time.monotonic() + 5
        values = _snapshot(platform, keys)
        policy()
        changes = []
        for key in keys:
            value = values[key]
            if key in cache and cache[key][0] == value:
                continue
            version = cache[key][1] + 1 if key in cache else 1
            cache[key] = value, version
            changes.append(dict(entityId=key, domain=key.split('.')[0], value=value,
                                source=CAPABILITIES[key].source, observedAt=datetime.now(UTC).isoformat(),
                                version=version, confidence=0 if value is None else 1,
                                freshness='unknown' if value is None else 'fresh',
                                authorityScope='local:observe', sensitivity='restricted' if key in PRIVATE else 'private'))
        if changes:
            yield changes
