"""Control already-running MPRIS players without reading media metadata."""
import re
import time

from linux import ActionError, require


BUS = ('busctl', '--user', '--auto-start=no', '--allow-interactive-authorization=no', '--timeout=2')
DBUS = (*BUS, 'call', 'org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus')
PLAYER = ('/org/mpris/MediaPlayer2', 'org.mpris.MediaPlayer2.Player')
NAME = re.compile(r'org\.mpris\.MediaPlayer2\.[A-Za-z_-][A-Za-z0-9_-]*(?:\.[A-Za-z_-][A-Za-z0-9_-]*)*')
METHODS = {'Playing': 'Play', 'Paused': 'Pause', 'Stopped': 'Stop'}


def _player(name):
    return isinstance(name, str) and len(name) <= 255 and NAME.fullmatch(name)


def _owner(run, target):
    require(_player(target), 'invalid_target')
    reply = run(*DBUS, 'GetNameOwner', 's', target)
    match = re.fullmatch(r's "(:[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+)"', reply)
    require(match and len(match[1]) <= 255, 'invalid_player_owner')
    return match[1]


def _snapshot(run, target, owner):
    reply = run(*BUS, 'get-property', owner, *PLAYER, 'PlaybackStatus')
    match = re.fullmatch(r's "(Playing|Paused|Stopped)"', reply)
    require(match, 'invalid_playback_status')
    # A player can relinquish its name while still answering on its unique connection.
    require(_owner(run, target) == owner, 'player_replaced')
    return {'state': match[1], 'owner': owner}


def observe(run, target):
    if target == 'local':
        # ListNames excludes dormant activatable services. Bus names contain no whitespace.
        fields = run(*DBUS, 'ListNames').split()
        require(fields[:2] == ['as', str(len(fields) - 2)], 'invalid_bus_names')
        names = (word[1:-1] for word in fields if word.startswith('"') and word.endswith('"'))
        return {'players': sorted(name for name in names if _player(name))}
    return _snapshot(run, target, _owner(run, target))


def apply(run, check, target, params, before):
    require(type(params) is dict and params.keys() == {'state'}, 'invalid_parameters')
    state = params['state']
    require(isinstance(state, str) and state in METHODS, 'invalid_state')
    owner = _owner(run, target)
    require(owner == before.get('owner'), 'player_replaced')
    run(*BUS, 'call', owner, *PLAYER, METHODS[state], change=True)
    until = time.monotonic() + 5
    while True:
        check()
        after = _snapshot(run, target, owner)
        if after['state'] == state:
            return after
        if time.monotonic() >= until:
            raise ActionError('effect_not_observed', 'unknown')
        time.sleep(0.05)
