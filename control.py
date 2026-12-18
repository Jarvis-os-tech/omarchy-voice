"""Local OMA control. Only the operator CLI can authorize a request."""
import argparse
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import sqlite3
import sys
import time
import uuid

import broker
import awareness
from linux import CAPABILITIES, ActionError, Linux, ordinary_app, require

CONTROL_DIR = 'oma-control'


def now():
    return time.time_ns() // 1_000_000


def digest(value):
    data = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def request(capability, target, params, seconds=120):
    key = uuid.uuid4().hex
    return dict(version=1, actionId=key, objectiveId=key, taskId=key, agentId='local',
                capabilityId=capability, target={'id': target}, parameters=params,
                preconditions=[], expectedPostconditions=[], authorizationRef='operator',
                idempotencyKey=key, deadlineMs=now() + seconds * 1000,
                cancellationRef=key, recoveryPolicy='inspect')


FIELDS = set(request('', '', {}))
IDENTIFIER = re.compile(r'[a-zA-Z0-9_.:-]{1,128}')


def _valid_condition_value(value):
    if value is None or type(value) is bool or type(value) is int:
        return True
    if type(value) is float:
        return math.isfinite(value)
    if type(value) is str:
        return len(value) <= 65536 and '\0' not in value and not any(0xD800 <= ord(c) <= 0xDFFF for c in value)
    if type(value) is list and len(value) <= 64:
        return all(item is None or type(item) is bool or type(item) is int or
                   (type(item) is float and math.isfinite(item)) or
                   (type(item) is str and len(item) <= 65536 and '\0' not in item and
                    not any(0xD800 <= ord(c) <= 0xDFFF for c in item))
                   for item in value)
    return False


def validate(r):
    require(type(r) is dict and r.keys() == FIELDS, 'invalid_request_fields')
    require(type(r['version']) is int and r['version'] == 1, 'unsupported_version')
    for field in ('actionId', 'objectiveId', 'taskId', 'agentId', 'idempotencyKey', 'cancellationRef'):
        require(isinstance(r[field], str) and IDENTIFIER.fullmatch(r[field]), 'invalid_' + field)
    require(r['authorizationRef'] == 'operator' and r['recoveryPolicy'] == 'inspect', 'unsupported_policy')
    require(type(r['deadlineMs']) is int and 0 <= r['deadlineMs'] <= now() + 300_000, 'invalid_deadline')
    require(isinstance(r['capabilityId'], str) and r['capabilityId'] in CAPABILITIES, 'unknown_capability')
    require(type(r['target']) is dict and r['target'].keys() == {'id'}, 'invalid_target')
    spec = CAPABILITIES[r['capabilityId']]
    spec.validate(r['target']['id'], r['parameters'])
    for name in ('preconditions', 'expectedPostconditions'):
        require(type(r[name]) is list and len(r[name]) <= 16, 'invalid_conditions')
        for c in r[name]:
            require(type(c) is dict and c.keys() == {'field', 'equals'} and
                    isinstance(c['field'], str) and IDENTIFIER.fullmatch(c['field']) and
                    _valid_condition_value(c['equals']), 'invalid_condition')
    if r['capabilityId'].startswith('window.'):
        require({'pid', 'stableId'} <= {c['field'] for c in r['preconditions']}, 'window_identity_required')
    return spec


def matches(state, conditions):
    return all(c['field'] in state and type(state[c['field']]) is type(c['equals'])
               and state[c['field']] == c['equals'] for c in conditions)


def memory_enabled():
    return os.getenv('OMA_CONTROL_MEMORY', os.getenv('JARVIS_CONTROL_MEMORY')) == '1'


class Control:
    def __init__(self, home):
        if home.name == CONTROL_DIR:
            # A fresh journal would forget stops, cancellations and prior dispatches.
            try:
                home.with_name('jarvis-control').lstat()
            except FileNotFoundError:
                pass
            else:
                raise ActionError('state_migration_required')
        self.home = home
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        require(not home.is_symlink() and home.stat().st_uid == os.getuid() and
                not home.stat().st_mode & 0o077, 'unsafe_state_directory')
        self.db = sqlite3.connect(home / 'journal.db', timeout=1, isolation_level=None)
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS policy (id INTEGER PRIMARY KEY, stopped INTEGER, epoch INTEGER);
            INSERT OR IGNORE INTO policy VALUES (1,0,0);
            CREATE TABLE IF NOT EXISTS cancelled (ref TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS journal (key TEXT PRIMARY KEY, action TEXT UNIQUE, capability TEXT,
                fingerprint TEXT, started INTEGER, status TEXT, error TEXT, evidence TEXT);
        ''')

    def stop(self, stopped):
        self.db.execute('UPDATE policy SET stopped=?, epoch=epoch+1 WHERE id=1', (stopped,))

    def cancel(self, ref):
        require(IDENTIFIER.fullmatch(ref), 'invalid_cancellationRef')
        self.db.execute('INSERT OR IGNORE INTO cancelled VALUES (?)', (ref,))

    def policy(self):
        return self.db.execute('SELECT stopped,epoch FROM policy WHERE id=1').fetchone()

    def approval(self, data):
        return digest([str(self.home.resolve()), self.policy()[1], data])

    @staticmethod
    def workflow(data):
        batch = data if type(data) is list else [data]
        require(1 <= len(batch) <= 32, 'invalid_workflow_size')
        specs = [validate(r) for r in batch]
        for field in ('idempotencyKey', 'actionId'):
            require(len({r[field] for r in batch}) == len(batch), 'duplicate_' + field)
        return batch, specs

    def execute(self, data, approval=None, *, observe_only=False, disconnected=None):
        batch, specs = self.workflow(data)
        with (self.home / 'dispatch.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ActionError('busy') from None
            stopped, epoch = self.policy()
            require(not stopped, 'emergency_stop')
            if observe_only:
                require(all(s.risk == 0 for s in specs), 'approval_required')
            else:
                require(approval == digest([str(self.home.resolve()), epoch, data]), 'approval_required')
            results = []
            for r, spec in zip(batch, specs):
                result = self._one(r, spec, epoch, disconnected)
                results.append(result)
                if result['status'] != 'succeeded':
                    break
        if memory_enabled():
            import experience
            for r, result in zip(batch, results):
                result['memory'] = experience.record(r, result)
        return results if type(data) is list else results[0]

    def _one(self, r, spec, epoch, disconnected):
        started = time.monotonic()
        end = started + (r['deadlineMs'] - now()) / 1000
        key = r['idempotencyKey']
        cap = r['capabilityId']
        result = dict(actionId=r['actionId'], status='blocked', evidence=[],
                      observedPostconditions=[], retryable=False)

        def check():
            if disconnected and disconnected():
                raise ActionError('cancelled', 'cancelled')
            if time.monotonic() >= end:
                raise ActionError('deadline', 'failed')
            if self.policy() != (0, epoch) or self.db.execute(
                    'SELECT 1 FROM cancelled WHERE ref=?', (r['cancellationRef'],)).fetchone():
                raise ActionError('cancelled', 'cancelled')

        platform = Linux(self.home, check)
        reserved = False
        try:
            check()
            previous = self.db.execute('SELECT status FROM journal WHERE key=? OR action=?',
                                       (key, r['actionId'])).fetchone()
            if previous:
                result['previousStatus'] = previous[0]
                raise ActionError('already_dispatched')
            target, params = r['target']['id'], r['parameters']
            if spec.risk or disconnected or cap in awareness.PRIVATE:
                platform.require_session()
            before = platform.observe(cap, target, params)
            if cap in awareness.PRIVATE:
                platform.require_session()
            require(matches(before, r['preconditions']), 'precondition_failed')
            check()
            self.db.execute('INSERT INTO journal VALUES (?,?,?,?,?,?,NULL,NULL)',
                            (key, r['actionId'], cap, digest(r), now(), 'unknown'))
            reserved = True
            state = platform.apply(cap, target, params, before) if spec.risk else before
            result['evidence'] = [{'source': spec.source, 'state': state}]
            result['observedPostconditions'] = [{'field': k, 'equals': v} for k, v in state.items()]
            check()
            if not matches(state, r['expectedPostconditions']):
                raise ActionError('postcondition_failed', 'partial' if spec.risk else 'failed')
            result['status'] = 'succeeded'
        except sqlite3.Error:
            result.update(status='unknown' if reserved else 'blocked', errorCode='journal_error')
        except (ActionError, OSError, ValueError, KeyError, TypeError, IndexError, KeyboardInterrupt) as exc:
            code = 'cancelled' if isinstance(exc, KeyboardInterrupt) else 'adapter_error'
            status = 'cancelled' if code == 'cancelled' else 'failed'
            if isinstance(exc, ActionError):
                code, status = exc.code, exc.status
            if platform.dispatched and status != 'partial':
                status = 'unknown'
            result.update(status=status, errorCode=code, retryable=not reserved and status == 'failed')
        result['durationMs'] = round((time.monotonic() - started) * 1000)
        if reserved:
            try:
                self.db.execute('UPDATE journal SET status=?,error=?,evidence=? WHERE key=?',
                                (result['status'], result.get('errorCode'), digest(result['evidence']), key))
            except sqlite3.Error:
                result.update(status='unknown', errorCode='journal_error', retryable=False)
        return result


def read_input():
    raw = sys.stdin.buffer.read(262145)
    require(len(raw) <= 262144, 'input_too_large')
    return json.loads(raw)


def show(value):
    print(json.dumps(value, indent=2 if sys.stdout.isatty() else None, allow_nan=False))


def _planning_platform(home):
    end = time.monotonic() + 3
    platform = Linux(home, lambda: require(time.monotonic() < end, 'deadline'))
    platform.require_session()
    return platform


def _window(platform, target):
    if target == 'active':
        target = platform.hypr('activewindow').get('address')
    return next((w for w in platform.windows() if w['address'] == target), None)


def _plan(platform, capability, target, params, *, active=None):
    window = None
    active_target = target == 'active'
    if capability.startswith('window.'):
        window = target if type(target) is dict else _window(platform, target)
        require(window is not None, 'window_not_found')
        if active_target and active is not None:
            require(all(active.get(k) == window[k] for k in ('address', 'pid', 'stableId', 'class')), 'window_changed')
        target = window['address']
    data = request(capability, target, params)
    if window:
        data['preconditions'] = [{'field': k, 'equals': window[k]} for k in ('pid', 'stableId', 'class')]
        if active_target:
            data['preconditions'].append({'field': 'focused', 'equals': True})
    validate(data)
    return data


def _proposal(home, text, *, active=None):
    import intents
    platform = _planning_platform(home)
    proposal = (intents.resolve(text, platform) if isinstance(text, dict)
                else intents.parse(text, platform))
    platform.check()
    return _plan(platform, *proposal, active=active)


def _control_socket(name):
    runtime = Path(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}')
    directory = runtime / CONTROL_DIR
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory / name


def _direct_open(data):
    return (type(data) is dict and data['capabilityId'] == 'app.launch'
            and ordinary_app(data['target']['id']))


def _review(core, data, disconnected=None):
    import palette
    spec = validate(data)
    require(spec.available(), 'missing_dependency')
    require(not core.policy()[0], 'emergency_stop')
    if disconnected and disconnected():
        raise ActionError('cancelled', 'cancelled')
    # Bind the displayed request and policy epoch *before* the operator decides.
    approval = core.approval(data)
    if not _direct_open(data) and not palette.confirm(data, spec, disconnected=disconnected):
        raise ActionError('cancelled' if disconnected and disconnected() else 'review_declined', 'cancelled')
    return core.execute(data, approval, disconnected=disconnected)


def _ask(core, home, *, voice=False, listen=False):
    require(voice or not listen, 'invalid_parameters')
    if not voice:
        import palette
        try:
            active = _window(_planning_platform(home), 'active')
            text = palette.prompt()
            if not text:
                return 0
            plan = _proposal(home, text, active=active or {})
            result = _review(core, plan)
        except ActionError as exc:
            if exc.code not in ('review_declined', 'palette_unavailable'):
                palette.report(exc.code.replace('_', ' ').capitalize() + '. No action taken.')
            raise
        if plan['capabilityId'] != 'app.launch' or result['status'] != 'succeeded':
            palette.report(f"{result['status']}: {result.get('errorCode') or 'confirmed'}")
        show(result)
        return int(result['status'] != 'succeeded')
    review = lambda intent, disconnected: _review(core, _proposal(home, intent), disconnected)
    try:
        result = broker.review_once(core, _control_socket('ask.sock'), review, listen=listen)
    except KeyboardInterrupt:
        return 130
    show(result)
    return int(result['status'] != 'succeeded')


def _call(core, data, *, fast_volume=False):
    _, specs = core.workflow(data)
    spec = specs[0]
    if fast_volume:
        try:
            require(data['capabilityId'] == 'audio.volume' and data['target']['id'] == 'local' and
                    data['parameters'].keys() == {'percent'}, 'fast_volume_only')
            require(sys.stdin.isatty() and sys.stdout.isatty(), 'interactive_terminal_required')
            require(spec.available(), 'missing_dependency')
            result = core.execute(data, core.approval(data))
        except ActionError as exc:
            print(f'Failure: {exc.code}')
            return 2 if exc.status == 'blocked' else 1
        if result['status'] == 'succeeded':
            print(f"Success: volume set to {data['parameters']['percent']}%")
        else:
            print(f"Failure: {result.get('errorCode') or result['status']}")
        return int(result['status'] != 'succeeded')
    require(spec.available(), 'missing_dependency')
    require(not core.policy()[0], 'emergency_stop')
    if not spec.risk:
        result = core.execute(data, observe_only=True)
    elif _direct_open(data):
        result = core.execute(data, core.approval(data))
    else:
        require(sys.stdin.isatty() and sys.stdout.isatty(), 'interactive_confirmation_required')
        approval = core.approval(data)
        show({'requests': data, 'risks': [f'R{spec.risk}'], 'approval': approval})
        try:
            confirmed = input('Apply this exact action? [y/N] ').strip().casefold() == 'y'
        except EOFError:
            confirmed = False
        require(confirmed, 'review_declined')
        result = core.execute(data, approval)
    show(result)
    return int(result['status'] != 'succeeded')

def _space_list():
    sections = (
        ('Voice', (
            ('Check setup', 'oma check'),
            ('Show voice status', 'oma status'),
            ('Start / mute / stop', 'oma start  |  oma disable  |  oma stop'),
            ('Wake / toggle', 'oma wake  |  oma toggle'),
            ('Listen controls', 'oma listen start  |  oma listen stop'),
            ('Follow logs', 'oma logs -f'),
        )),
        ('Desktop control', (
            ('List all capabilities', 'oma control list'),
            ('Show desktop state', 'oma control map'),
            ('Read volume', 'oma control call audio.state'),
            ('Set volume', 'oma 35% volume'),
            ('Set brightness', "oma control call display.brightness local --params '{\"percent\":40}'"),
            ('Switch workspace', 'oma "switch to workspace 2"'),
            ('Open an app', 'oma "open Firefox"'),
            ('Move an app window', 'oma "move Firefox to workspace 3"'),
            ('Focus / close a window', 'oma "focus Firefox"  |  oma "close Firefox"'),
            ('Mute / unmute output', 'oma "mute output"  |  oma "unmute output"'),
            ('Turn Wi-Fi off', 'oma "turn off Wi-Fi"'),
            ('Pause music', 'oma "pause music"'),
            ('Inspect live state', 'oma control sense desktop.state'),
            ('Watch state changes', 'oma control sense desktop.state --watch'),
            ('Get one observation', 'oma control get desktop.state'),
            ('Preview a capability', 'oma control plan workspace.switch 2'),
            ('Preview a typed request', 'oma control propose "open Firefox"'),
            ('Recall past outcomes', 'oma control experience audio.volume'),
            ('Ask for confirmation', 'oma control ask'),
            ('Confirm voice proposals', 'oma control ask --voice --listen'),
            ('Show action history', 'oma control history'),
            ('Emergency stop / resume', 'oma control stop  |  oma control resume'),
            ('Cancel a request', 'oma control cancel REQUEST_ID'),
            ('Run an approved plan', 'oma control run --approve DIGEST < PLAN.json'),
            ('Send a plan to operator', 'oma control submit --socket SOCKET < PLAN.json'),
            ('List all capabilities', 'oma control list'),
        )),
        ('Memory', (
            ('Show memory status', 'oma memory status'),
            ('Start memory service', 'oma memory serve'),
            ('Recover memory service', 'oma memory recover'),
            ('List memory commands', 'oma memory --help'),
        )),
    )
    print('OMA commands — command and example')
    for group, rows in sections:
        print(f'\n{group}')
        for label, example in rows:
            print(f'  {label:<26} {example}')
    print('\nFor every capability ID and description: oma control list')


def main():
    parser = argparse.ArgumentParser(description='OMA • Local Linux control. Plain installed app opens run without a prompt.',
        epilog='Try these without applying changes:\n'
               '  python3 control.py list\n'
               '  python3 control.py status\n'
               '  python3 control.py get desktop.state\n'
               '  python3 control.py plan workspace.switch 2\n'
               'Changes need approval: plan → review → run --approve DIGEST. See README.md.',
        formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command')
    space = commands.add_parser('space', help='show command examples')
    space_commands = space.add_subparsers(dest='space_command', required=True)
    space_commands.add_parser('list', help='list OMA commands and examples')
    commands.add_parser('list', help='show capability contracts and available tools')
    commands.add_parser('status', help='check policy, dependencies, session and optional bridges without dispatch')
    map_command = commands.add_parser('map', help='read session, desktop, displays and available capabilities')
    map_command.add_argument('sensors', nargs='*', metavar='SENSOR', help=', '.join(awareness.SENSORS))
    map_command.add_argument('--watch', action='store_true', help='stream changed observations until stopped')
    call = commands.add_parser('call', help='call one capability or supported request with local approval')
    call.add_argument('request', nargs='+', metavar='REQUEST')
    call.add_argument('--params', default=None, help='JSON object for capability calls')
    call.add_argument('--fast-volume', action='store_true', help=argparse.SUPPRESS)
    ask = commands.add_parser('ask', help='request and confirm one desktop action via local dialog')
    ask.add_argument('--voice', action='store_true', help='accept voice intent proposals on ask.sock')
    ask.add_argument('--listen', action='store_true', help='keep listening for voice proposals on ask.sock')
    commands.add_parser('propose', help='translate a supported request to a plan without executing it').add_argument('text')
    sense = commands.add_parser('sense', help='read live system observations, optionally stream changes')
    sense.add_argument('sensors', nargs='*', metavar='SENSOR', help=', '.join(awareness.SENSORS))
    sense.add_argument('--watch', action='store_true', help='stream changed observations until stopped')
    commands.add_parser('experience', help='recall past outcomes, never execute them').add_argument('capability')
    commands.add_parser('arm', help='allow one matching voice tool request without starting voice').add_argument(
        '--approve', required=True, metavar='DIGEST')
    for cmd, help_text in [('get', 'observe without making changes'), ('plan', 'print a request without executing it')]:
        sub = commands.add_parser(cmd, help=help_text)
        sub.add_argument('capability')
        sub.add_argument('target', nargs='?', default='local')
        sub.add_argument('--params', default='{}', help='JSON object')
    commands.add_parser('review', help='inspect exact request(s) on stdin and compute approval digest')
    for cmd, help_text in [('run', 'execute approved request(s) on stdin'),
                           ('serve', 'wait for one exact approved workflow on a private socket'),
                           ('submit', 'send a workflow to the operator socket without approval credentials')]:
        sub = commands.add_parser(cmd, help=help_text)
        if cmd != 'submit':
            sub.add_argument('--approve', required=True, metavar='DIGEST')
        if cmd != 'run':
            sub.add_argument('--socket', type=Path, required=True, metavar='PATH')
    commands.add_parser('stop', help='revoke approvals and halt dispatch')
    commands.add_parser('resume', help='allow fresh approvals')
    commands.add_parser('cancel', help='cancel a request by cancellationRef').add_argument('ref')
    commands.add_parser('history', help='last 20 dispatches, no arguments or file contents')
    a = parser.parse_args()
    cmd = a.command
    if cmd == 'list':
        if sys.stdout.isatty():
            for name, spec in CAPABILITIES.items():
                print(f'{name:22} R{spec.risk}  {spec.description}' + ('' if spec.available() else ' [unavailable]'))
        else:
            show([spec.manifest(name) for name, spec in CAPABILITIES.items()])
        return 0
    if cmd == 'space':
        _space_list()
        return 0
    require(os.geteuid() != 0, 'run_as_desktop_user')
    if cmd == 'ask' and sys.prefix != sys.base_prefix:
        os.execv('/usr/bin/python3', ['/usr/bin/python3', '-EsB', __file__, *sys.argv[1:]])
    home = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / CONTROL_DIR
    if cmd == 'experience':
        import experience
        require(a.capability in CAPABILITIES, 'unknown_capability')
        show(experience.recall(a.capability))
        return 0
    if cmd in ('plan', 'propose', 'call'):
        if cmd == 'call' and a.fast_volume:
            require(a.params is None and a.request[0] not in CAPABILITIES, 'fast_volume_requires_text')
        if cmd == 'propose' or cmd == 'call' and a.request[0] not in CAPABILITIES:
            if cmd == 'call':
                require(a.params is None, 'parameters_require_capability')
            text = a.text if cmd == 'propose' else ' '.join(a.request)
            try:
                data = _proposal(home, text)
            except ActionError as exc:
                if cmd == 'call' and a.fast_volume:
                    print(f'Failure: {exc.code}')
                    return 2 if exc.status == 'blocked' else 1
                raise
        else:
            capability = a.capability if cmd == 'plan' else a.request[0]
            target = a.target if cmd == 'plan' else a.request[1] if len(a.request) > 1 else 'local'
            params = a.params if cmd == 'plan' else a.params if a.params is not None else '{}'
            require(cmd == 'plan' or len(a.request) <= 2, 'invalid_target')
            platform = _planning_platform(home) if capability.startswith('window.') else None
            data = _plan(platform, capability, target, json.loads(params))
        if cmd == 'call':
            return _call(Control(home), data, fast_volume=a.fast_volume)
        wire = json.dumps(data, ensure_ascii=sys.stdout.isatty(), separators=(',', ':')).encode() + b'\n'
        require(len(wire) <= 262144, 'input_too_large')
        sys.stdout.buffer.write(wire)
        return 0
    if cmd == 'get':
        data = request(a.capability, a.target, json.loads(a.params))
        validate(data)
    if cmd != 'submit':
        core = Control(home)
    if cmd == 'status':
        import health
        show(health.snapshot(core, memory_enabled()))
        return 0
    if cmd in ('sense', 'map'):
        try:
            sensors = a.sensors or (('session.state', 'desktop.state', 'desktop.workspaces',
                                     'desktop.displays', 'skills.state') if cmd == 'map' else ())
            for changes in awareness.sense(core, sensors, a.watch):
                print(json.dumps(changes, allow_nan=False), flush=True)
        except KeyboardInterrupt:
            return 130
        return 0
    if cmd in ('stop', 'resume'):
        core.stop(cmd == 'stop')
        show({'stopped': bool(core.policy()[0]), 'previousApprovalsRevoked': True})
    elif cmd == 'cancel':
        core.cancel(a.ref)
        show({'cancellationRequested': a.ref})
    elif cmd == 'history':
        core.db.row_factory = sqlite3.Row
        show([dict(row) for row in core.db.execute('SELECT action,capability,started,status,error FROM journal ORDER BY rowid DESC LIMIT 20')])
    elif cmd == 'ask':
        try:
            return _ask(core, home, voice=a.voice, listen=a.listen)
        except ActionError as exc:
            show(dict(actionId='', status=exc.status, errorCode=exc.code, durationMs=0,
                      retryable=exc.code == 'busy', evidence=[], observedPostconditions=[]))
            return 2 if exc.status == 'blocked' else 1
    elif cmd == 'review':
        data = read_input()
        batch, specs = core.workflow(data)
        risks = [f'R{spec.risk}' for spec in specs]
        print(json.dumps({'requests': data, 'risks': risks, 'approval': core.approval(data)}, indent=2, allow_nan=False))
    else:
        if cmd in ('run', 'serve', 'submit', 'arm'):
            data = read_input()
            try:
                if cmd == 'submit':
                    result = broker.submit(data, a.socket)
                elif cmd == 'serve':
                    result = broker.serve(core, data, a.approve, a.socket)
                elif cmd == 'arm':
                    result = broker.serve(core, data, a.approve, _control_socket('voice.sock'), voice=True)
                else:
                    result = core.execute(data, a.approve)
            except ActionError as exc:
                first = data[0] if type(data) is list and data else data
                action = first.get('actionId') if type(first) is dict else None
                show(dict(actionId=action if isinstance(action, str) else '', status=exc.status,
                          errorCode=exc.code, durationMs=0, retryable=exc.code == 'busy',
                          evidence=[], observedPostconditions=[]))
                return 2 if exc.status == 'blocked' else 1
        else:
            if cmd is None:
                data = request('desktop.state', 'local', {})
            result = core.execute(data, observe_only=True)
        last = result[-1] if isinstance(result, list) else result
        if cmd is None and last['status'] == 'succeeded':
            state = last['evidence'][0]['state']
            print('OMA  /  Linux control                         READ ONLY')
            print(f"Workspace {state['workspace']}   ·   {len(state['windows'])} windows   ·   {last['durationMs']} ms")
            print('WS    WINDOW               APPLICATION')
            for w in state['windows']:
                marker = '>' if w['address'] == state['active'] else ' '
                print(f"{marker} {w['workspace']:<4}{w['address']:<21}{ascii(w['class'])[1:-1]}")
            print('\nCommands: python3 control.py list   |   --help   |   stop')
        else:
            show(result)
        return int(last['status'] != 'succeeded')
    return 0


if __name__ == '__main__':
    os.umask(0o077)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        sys.exit(main())
    except (ActionError, OSError, sqlite3.Error, ValueError, RecursionError) as exc:
        code = exc.code if isinstance(exc, ActionError) else 'invalid_json' if isinstance(exc, (ValueError, RecursionError)) else 'state_unavailable'
        if code in ('invalid_target', 'invalid_parameters', 'unknown_capability'):
            print('Use python3 control.py list for supported inputs. Terminal targets: uname, uptime, df.', file=sys.stderr)
        elif code == 'approval_required':
            print('Review the plan first: python3 control.py review < PLAN', file=sys.stderr)
        elif code == 'state_migration_required':
            print('Stop all control processes and migrate the entire jarvis-control directory to oma-control '
                  'under XDG_STATE_HOME (default ~/.local/state). If both exist, reconcile them without '
                  'overwriting either journal. See README.md.', file=sys.stderr)
        show(dict(actionId='', status='blocked', errorCode=code, durationMs=0, retryable=False,
                  evidence=[], observedPostconditions=[]))
        sys.exit(2)
