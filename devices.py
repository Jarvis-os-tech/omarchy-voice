"""Bounded, passive sysfs inventory. Never open input events or query a radio."""
from pathlib import Path
import re
import struct

from hardware import _devices, _read


_SYS = Path('/sys')
_WORD_BITS = struct.calcsize('L') * 8


def _hex(path, width):
    value = _read(path, width + 1) or ''
    if re.fullmatch(rf'[0-9a-fA-F]{{{width}}}', value):
        return value.lower()


def _interfaces(device):
    paths = _devices(device, re.escape(device.name) + r':[0-9]+\.[0-9]+')
    if paths is None:
        return None
    classes = {_hex(path / 'bInterfaceClass', 2) for path in paths}
    return sorted(classes) if None not in classes else None


def _usb():
    # Only physical port entries, not root hubs (usbN) or their interface aliases.
    paths = _devices(_SYS / 'bus/usb/devices', r'[0-9]+-[1-9][0-9]*(?:\.[0-9]+)*')
    if paths is None:
        return None
    return [dict(vendorId=_hex(path / 'idVendor', 4), productId=_hex(path / 'idProduct', 4),
                 classId=_hex(path / 'bDeviceClass', 2), interfaceClasses=_interfaces(path))
            for path in paths]


def _bluetooth():
    nodes = _devices(_SYS / 'class/bluetooth', r'hci[0-9]+(?::[0-9]+)?')
    if nodes is None:
        return None, None
    adapters = [path for path in nodes if ':' not in path.name]
    links = {path.name for path in nodes if ':' in path.name}
    for adapter in adapters:
        children = _devices(adapter, adapter.name + r':[0-9]+')
        if children is None:
            return len(adapters), None
        # A link may appear both under its controller and as a class symlink.
        links.update(child.name for child in children)
    if links and not {link.split(':')[0] for link in links} <= {path.name for path in adapters}:
        return None, None
    return len(adapters), len(links)


def _bitmap(path):
    # Linux exports unpadded unsigned long words, most significant first.
    raw = _read(path, 256) or ''
    if not re.fullmatch(r'[0-9a-fA-F]+(?: [0-9a-fA-F]+)*', raw):
        return None
    bits = 0
    for word in raw.split():
        if len(word) > _WORD_BITS // 4:
            return None
        bits = (bits << _WORD_BITS) | int(word, 16)
    return bits


def _has(bits, *codes):
    return all(bits & (1 << code) for code in codes)


def _inputs():
    paths = _devices(_SYS / 'class/input', r'input[0-9]+')
    if paths is None:
        return None
    classes = []
    for path in paths:
        try:
            if path.resolve(strict=True).is_relative_to(_SYS / 'devices/virtual/input'):
                continue
        except (OSError, RuntimeError):
            return None
        caps = path / 'capabilities'
        keys = _bitmap(caps / 'key')
        if keys is None:
            return None
        if _has(keys, 16, 28, 30, 44, 57):  # Q, Enter, A, Z, Space; not just media keys.
            classes.append('keyboard')
        if _has(keys, 0x145) or (_has(keys, 0x14a) and not _has(keys, 0x140)):  # Finger or non-pen touch.
            axes = _bitmap(caps / 'abs')
            if axes is None:
                return None
            if _has(axes, 0, 1) or _has(axes, 0x35, 0x36):  # ABS_X/Y or ABS_MT_POSITION_X/Y.
                classes.append('touch')
                continue
        if _has(keys, 0x110):  # BTN_LEFT alone can also be a remote or a clickpad.
            axes = _bitmap(caps / 'rel')
            if axes is None:
                return None
            if _has(axes, 0, 1):
                classes.append('mouse')
    return sorted(classes)


def observe():
    adapters, links = _bluetooth()
    # One peer can have several simultaneous links. Do not count them as distinct peers.
    peers = links if links in (0, 1) else None
    return dict(usbDevices=_usb(), inputClasses=_inputs(), bluetoothAdapters=adapters,
                bluetoothLinks=links, bluetoothConnectedPeers=peers)
