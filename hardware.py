"""One bounded Linux hardware snapshot. None means unknown, [] means none found."""
from itertools import islice
import os
from pathlib import Path
import re
import shutil


_SYS = Path('/sys/class')
_MEMINFO = Path('/proc/meminfo')


def _read(path, limit=128):
    try:
        with path.open('rb') as source:
            data = source.read(limit + 1)
        if len(data) <= limit:
            return data.decode('ascii').strip()
    except (OSError, UnicodeError):
        return None


def _devices(group, pattern='.*'):
    try:
        with os.scandir(_SYS / group) as entries:
            names = [entry.name for entry in islice(entries, 129)]
    except OSError:
        return None
    # Never report a partial inventory as complete (especially a single battery).
    if len(names) <= 128:
        paths = [_SYS / group / name for name in sorted(names) if re.fullmatch(pattern, name)]
        if len(paths) <= 32:
            return paths


def _memory():
    text = _read(_MEMINFO, 8192) or ''
    fields = {key: int(value) * 1024 for key, value in re.findall(
        r'^Mem(Total|Available):[ \t]+([0-9]{1,16})[ \t]+kB$', text, re.MULTILINE)}
    total = fields.get('Total') or None
    available = fields.get('Available')
    if total is not None and available is not None and available > total:
        available = None
    return total, available


def _runtime(device):
    return _read(device / 'power/runtime_status')


def _gpus():
    cards = _devices('drm', r'card[0-9]+')
    if cards is None:
        return None
    gpus = []
    for card in cards:
        # PCI IDs and runtime PM metadata are cached; querying utilization can wake a GPU.
        device = card / 'device'
        ids = {}
        for field in ('vendor', 'device'):
            value = _read(device / field) or ''
            ids[field + 'Id'] = value if re.fullmatch(r'0x[0-9a-fA-F]{4}', value) else None
        state = _runtime(device)
        ids['runtimeStatus'] = state if state in ('active', 'suspended', 'suspending', 'resuming') else None
        gpus.append(ids)
    return gpus


def _asleep(sensor):
    return _runtime(sensor / 'device') in ('suspended', 'suspending', 'resuming')


def _power():
    supplies = _devices('power_supply')
    if supplies is None:
        return None, None
    batteries, online = [], []
    batteries_known = True
    for supply in supplies:
        if _read(supply / 'scope') == 'Device':
            continue
        kind = _read(supply / 'type')
        if not kind:
            batteries_known = False
            online.append(None)
            continue
        if _asleep(supply):
            if kind == 'Battery':
                batteries_known = False
            else:
                online.append(None)
            continue
        if kind == 'Battery':
            if _read(supply / 'present') == '0':
                continue
            capacity = _read(supply / 'capacity') or ''
            status = _read(supply / 'status')
            percent = int(capacity) if capacity.isdecimal() else None
            batteries.append(dict(
                capacityPercent=percent if percent is not None and percent <= 100 else None,
                status=status if status in ('Charging', 'Discharging', 'Not charging', 'Full') else None))
        elif kind in ('Mains', 'USB', 'USB_C', 'USB_PD', 'USB_PD_DRP', 'USB_DCP', 'USB_CDP',
                      'USB_ACA', 'Apple_Brick_ID', 'Wireless'):
            online.append({'1': True, '0': False}.get(_read(supply / 'online')))
    external = any(online)
    if not external and (not online or None in online):
        external = None
    return batteries if batteries_known else None, external


def _temperatures():
    zones = _devices('thermal', r'thermal_zone[0-9]+')
    monitors = _devices('hwmon', r'hwmon[0-9]+')
    if zones is None and monitors is None:
        return None
    readings = []
    # Only CPU and platform sensors: a disk or discrete GPU temperature read can spin it up.
    for devices, name, value, supported in (
        (zones, 'type', 'temp', ('x86_pkg_temp', 'acpitz', 'cpu-thermal', 'soc-thermal')),
        (monitors, 'name', 'temp1_input', ('coretemp', 'k10temp', 'zenpower', 'cpu_thermal')),
    ):
        for device in devices or []:
            source = _read(device / name)
            if source not in supported:
                continue
            temp = None
            if not _asleep(device):
                raw = _read(device / value) or ''
                if re.fullmatch(r'-?[0-9]{1,6}', raw):
                    millidegrees = int(raw)
                    if -273150 <= millidegrees < 200000:
                        temp = millidegrees / 1000
            readings.append(dict(source=source, temperatureCelsius=temp))
    return readings


def observe():
    try:
        one, five, fifteen = os.getloadavg()
    except OSError:
        one = five = fifteen = None
    total, available = _memory()
    try:
        disk = shutil.disk_usage('/')
    except OSError:
        disk = None
    batteries, external = _power()
    return dict(cpuCount=os.cpu_count(), loadAverage1m=one, loadAverage5m=five, loadAverage15m=fifteen,
                memoryTotalBytes=total, memoryAvailableBytes=available,
                rootTotalBytes=disk.total if disk else None, rootAvailableBytes=disk.free if disk else None,
                gpus=_gpus(), batteries=batteries, externalPowerOnline=external,
                batteryPercent=batteries[0]['capacityPercent'] if batteries and len(batteries) == 1 else None,
                temperatures=_temperatures())
