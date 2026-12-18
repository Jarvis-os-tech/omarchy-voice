"""Resolve one English request to a proposal, without authorizing or running it."""
import re

from linux import ActionError, CAPABILITIES, require, valid


_SMALL = 'zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen'.split()
_NUMBERS = {word: n for n, word in enumerate(_SMALL)}
for _n, _ten in enumerate('twenty thirty forty fifty sixty seventy eighty ninety'.split(), 2):
    _NUMBERS[_ten] = 10 * _n
    for _i, _one in enumerate(_SMALL[1:10], 1):
        _NUMBERS[_ten + ' ' + _one] = 10 * _n + _i
_NUMBERS['one hundred'] = 100
# Prefer one word so a trailing "percent" stays with the unit.
_NUMBER = r'([0-9]{1,3}|[a-z]+(?:[ -][a-z]+)??)'
_NAME = r'([\w][\w. +\-]*?)'


def _number(value, minimum, maximum):
    n = int(value) if value.isdecimal() else _NUMBERS.get(value.replace('-', ' '), -1)
    require(minimum <= n <= maximum, 'number_out_of_range')
    return n


def _normalize(text):
    return ' '.join(text.casefold().split())


def _application(name, platform):
    explicit_id = name.endswith('.desktop')
    match = None
    for entry in platform.observe('app.list', 'local', {})['applications']:
        if explicit_id and entry.casefold() != name:
            continue
        try:
            app = platform.observe('app.inspect', entry, {})
        except ActionError as error:
            if error.code == 'invalid_desktop_entry' and not explicit_id:
                continue
            raise
        stem = entry.removesuffix('.desktop')
        names = (stem.casefold(), _normalize(app['name']))
        if not explicit_id and (app.get('noDisplay') or
                               all(name.replace(' ', '') != n.replace(' ', '') for n in names)):
            continue
        if not app['launchable']:
            continue
        require(match is None, 'ambiguous_application')
        match = entry, stem, app['class']
    require(match is not None, 'application_not_found')
    entry, stem, wm_class = match
    # Without StartupWMClass, assume a conventional desktop ID doubles as the app ID.
    if not wm_class and re.fullmatch(r'[A-Za-z][\w-]*(?:\.[A-Za-z][\w-]*)*', stem):
        wm_class = stem
    require(valid(wm_class, CAPABILITIES['app.launch'].params['class']) and wm_class.strip(),
            'unknown_window_class')
    return entry, wm_class


def _window(name, platform):
    if name == 'this window':
        return 'active'
    if name.endswith(' window'):
        name = name.removeprefix('the ').removesuffix(' window')
    _, wm_class = _application(name, platform)
    expected = wm_class.casefold()
    matches = [w for w in platform.windows() if w['class'].casefold() == expected]
    require(matches, 'window_not_found')
    require(len(matches) == 1, 'ambiguous_app_window')
    # Keep identity with the address so planning cannot pin a recycled address.
    return matches[0]


def _adjust(platform, capability, delta):
    require(type(delta) is int and 1 <= abs(delta) <= 100, 'number_out_of_range')
    volume = capability == 'audio.volume'
    state = platform.observe('audio.state' if volume else capability, 'local', {})
    current = state.get('percent')
    minimum = 0 if volume else 5
    require(type(current) is int and minimum <= current <= 100, 'invalid_current_level')
    return capability, 'local', {'percent': max(minimum, min(100, current + delta))}


def resolve(data, platform):
    """Resolve user-facing aliases locally; the resulting plan still needs schema validation and review."""
    require(type(data) is dict and data.keys() == {'capability', 'target', 'parameters'} and
            type(data['capability']) is str and type(data['target']) is str and type(data['parameters']) is dict,
            'invalid_request_fields')
    cap, target, params = data['capability'], data['target'], data['parameters']
    require(cap in CAPABILITIES, 'unknown_capability')
    require('text' not in CAPABILITIES[cap].params, 'local_input_required')
    if cap in ('app.launch', 'app.launch_on_workspace', 'app.inspect'):
        target, wm_class = _application(_normalize(target), platform)
        if cap != 'app.inspect':
            require('class' not in params or (type(params['class']) is str and
                    params['class'].casefold() == wm_class.casefold()), 'window_class_mismatch')
            params = {**params, 'class': wm_class}
    elif cap.startswith('window.') and target != 'active' and not valid(target, CAPABILITIES[cap].target):
        target = _window(_normalize(target), platform)
    elif cap in ('media.state', 'media.set') and target == 'local':
        players = platform.observe('media.list', 'local', {})['players']
        require(players, 'no_media_player')
        require(len(players) == 1, 'ambiguous_media_player')
        target = players[0]
    elif cap in ('audio.volume', 'display.brightness') and target == 'local' and params.keys() == {'delta'}:
        return _adjust(platform, cap, params['delta'])
    return cap, target, params


def parse(text, platform):
    """Return (capability, target, parameters); named window targets are snapshots."""
    require(type(text) is str and 0 < len(text) <= 512 and text.isprintable(), 'invalid_intent')
    command = _normalize(text)
    command = re.sub(r'^(?:hey )?(?:oma,? )?(?:(?:can|could|would) you )?(?:please )?', '', command)
    command = re.sub(r'[.!?]$', '', command)

    if m := re.fullmatch(r'(?:switch (?:to )?|go to )workspace ' + _NUMBER, command):
        return 'workspace.switch', str(_number(m[1], 1, 99)), {}
    if m := re.fullmatch(r'move ' + _NAME + r' to workspace ' + _NUMBER, command):
        workspace = _number(m[2], 1, 99)
        return 'window.move', _window(m[1], platform), {'workspace': workspace}
    if m := re.fullmatch(r'(focus|close) ' + _NAME, command):
        return 'window.' + m[1], _window(m[2], platform), {}
    if m := re.fullmatch(r'(maximize|unmaximize|fullscreen|exit fullscreen|float|tile) ' + _NAME, command):
        action = {'tile': 'float', 'unmaximize': 'maximize', 'exit fullscreen': 'fullscreen'}.get(m[1])
        return 'window.' + (action or m[1]), _window(m[2], platform), {'state': 'off' if action else 'on'}
    if m := re.fullmatch(r'(increase|raise|turn up|lower|decrease|turn down) (?:the )?(volume|brightness)'
                         r'(?: by ' + _NUMBER + r'(?: ?%| percent)?)?', command):
        delta = _number(m[3], 1, 100) if m[3] else 5
        cap = 'audio.volume' if m[2] == 'volume' else 'display.brightness'
        return _adjust(platform, cap, delta if m[1] in ('increase', 'raise', 'turn up') else -delta)
    if m := re.fullmatch(r'(volume|brightness) (up|down)', command):
        return _adjust(platform, 'audio.volume' if m[1] == 'volume' else 'display.brightness',
                       5 if m[2] == 'up' else -5)
    if m := re.fullmatch(r'turn(?: the)? (volume|brightness) (up|down)', command):
        return _adjust(platform, 'audio.volume' if m[1] == 'volume' else 'display.brightness',
                       5 if m[2] == 'up' else -5)
    if m := re.fullmatch(r'make (volume|brightness) (louder|quieter)', command):
        return _adjust(platform, 'audio.volume' if m[1] == 'volume' else 'display.brightness',
                       5 if m[2] == 'louder' else -5)
    if m := re.fullmatch(r'(play|pause|stop) (?:media|music|playback)', command):
        state = {'play': 'Playing', 'pause': 'Paused', 'stop': 'Stopped'}[m[1]]
        return resolve({'capability': 'media.set', 'target': 'local', 'parameters': {'state': state}}, platform)
    if m := re.fullmatch(r'turn (on|off) wi-?fi', command):
        return 'network.wifi', 'local', {'state': m[1]}
    if m := re.fullmatch(r'(?:open|launch|start) ' + _NAME +
                         r'(?:(?: on|,? (?:and )?move its new window to) workspace ' + _NUMBER +
                         r'(?:,? and tell me when done)?)?', command):
        workspace = _number(m[2], 1, 99) if m[2] else None
        entry, wm_class = _application(m[1], platform)
        if workspace is not None:
            return 'app.launch_on_workspace', entry, {'class': wm_class, 'workspace': workspace}
        return 'app.launch', entry, {'class': wm_class}
    if m := re.fullmatch(r'([0-9]{1,3})(?: ?%| percent) (volume|brightness)', command):
        minimum = 5 if m[2] == 'brightness' else 0
        percent = _number(m[1], minimum, 100)
        cap = 'display.brightness' if m[2] == 'brightness' else 'audio.volume'
        return cap, 'local', {'percent': percent}

    if m := re.fullmatch(r'(?:(?:adjust|change|set)(?: the)? |turn(?: the)? )?'
                         r'(brightness|volume) (?:to )?' + _NUMBER + r'(?: ?%| percent)?', command):
        brightness = m[1] == 'brightness'
        percent = _number(m[2], 5 if brightness else 0, 100)
        return ('display.brightness' if brightness else 'audio.volume'), 'local', {'percent': percent}
    if m := re.fullmatch(r'(mute|unmute)(?: (?:the )?(?:output|audio|sound))?', command):
        return 'audio.mute', 'local', {'state': 'on' if m[1] == 'mute' else 'off'}
    raise ActionError('unsupported_intent')
