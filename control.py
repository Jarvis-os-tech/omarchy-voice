"""Local JARVIS control. Only the operator CLI can authorize a request."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import sys
import time
import uuid

from linux import CAPABILITIES, ActionError, Linux, require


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
                    isinstance(c['field'], str) and IDENTIFIER.fullmatch(c['field']), 'invalid_condition')
    if r['capabilityId'].startswith('window.'):
        require({'pid', 'stableId'} <= {c['field'] for c in r['preconditions']}, 'window_identity_required')
    return spec


def matches(state, conditions):
    return all(c['field'] in state and type(state[c['field']]) is type(c['equals'])
               and state[c['field']] == c['equals'] for c in conditions)


class Control:
    def __init__(self, home):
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

    def execute(self, data, approval=None, *, observe_only=False):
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
                result = self._one(r, spec, epoch)
                results.append(result)
                if result['status'] != 'succeeded':
                    break
            return results if type(data) is list else results[0]

    def _one(self, r, spec, epoch):
        started = time.monotonic()
        end = started + (r['deadlineMs'] - now()) / 1000
        key = r['idempotencyKey']
        cap = r['capabilityId']
        result = dict(actionId=r['actionId'], status='blocked', evidence=[],
                      observedPostconditions=[], retryable=False)

        def check():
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
            if spec.risk:
                platform.require_session()
            before = platform.observe(cap, target, params)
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
        except (ActionError, OSError, ValueError, KeyError, KeyboardInterrupt) as exc:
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


def main():
    parser = argparse.ArgumentParser(description='JARVIS • Local Linux control. No command changes your desktop by default.',
        epilog='Try these without applying changes:\n'
               '  python3 control.py list\n'
               '  python3 control.py get desktop.state\n'
               '  python3 control.py plan workspace.switch 2\n'
               'Changes need approval: plan → review → run --approve DIGEST. See README.md.',
        formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command')
    commands.add_parser('list', help='show capability contracts and available tools')
    for cmd, help_text in [('get', 'observe without making changes'), ('plan', 'print a request without executing it')]:
        sub = commands.add_parser(cmd, help=help_text)
        sub.add_argument('capability')
        sub.add_argument('target', nargs='?', default='local')
        sub.add_argument('--params', default='{}', help='JSON object')
    commands.add_parser('review', help='inspect exact request(s) on stdin and compute approval digest')
    run = commands.add_parser('run', help='execute approved request(s) on stdin')
    run.add_argument('--approve', required=True, metavar='DIGEST')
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
    require(os.geteuid() != 0, 'run_as_desktop_user')
    home = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / 'jarvis-control'
    if cmd in ('plan', 'get'):
        data = request(a.capability, a.target, json.loads(a.params))
        if cmd == 'plan' and a.capability.startswith('window.'):
            end = time.monotonic() + 3
            platform = Linux(home, lambda: require(time.monotonic() < end, 'deadline'))
            if a.target == 'active':
                data['target']['id'] = platform.hypr('activewindow').get('address')
            target = data['target']['id']
            window = next((w for w in platform.windows() if w['address'] == target), None)
            require(window is not None, 'window_not_found')
            data['preconditions'] = [{'field': k, 'equals': window[k]} for k in ('pid', 'stableId', 'class')]
            if a.target == 'active':
                data['preconditions'].append({'field': 'focused', 'equals': True})
        validate(data)
        if cmd == 'plan':
            wire = json.dumps(data, ensure_ascii=sys.stdout.isatty(), separators=(',', ':')).encode() + b'\n'
            require(len(wire) <= 262144, 'input_too_large')
            sys.stdout.buffer.write(wire)
            return 0
    core = Control(home)
    if cmd in ('stop', 'resume'):
        core.stop(cmd == 'stop')
        show({'stopped': bool(core.policy()[0]), 'previousApprovalsRevoked': True})
    elif cmd == 'cancel':
        core.cancel(a.ref)
        show({'cancellationRequested': a.ref})
    elif cmd == 'history':
        core.db.row_factory = sqlite3.Row
        show([dict(row) for row in core.db.execute('SELECT action,capability,started,status,error FROM journal ORDER BY rowid DESC LIMIT 20')])
    elif cmd == 'review':
        data = read_input()
        batch, specs = core.workflow(data)
        risks = [f'R{spec.risk}' for spec in specs]
        print(json.dumps({'requests': data, 'risks': risks, 'approval': core.approval(data)}, indent=2, allow_nan=False))
    else:
        if cmd == 'run':
            data = read_input()
            try:
                result = core.execute(data, a.approve)
            except ActionError as exc:
                first = data[0] if type(data) is list and data else data
                action = first.get('actionId') if type(first) is dict else None
                show(dict(actionId=action if isinstance(action, str) else '', status='blocked',
                          errorCode=exc.code, durationMs=0, retryable=exc.code == 'busy',
                          evidence=[], observedPostconditions=[]))
                return 2
        else:
            if cmd is None:
                data = request('desktop.state', 'local', {})
            result = core.execute(data, observe_only=True)
        last = result[-1] if isinstance(result, list) else result
        if cmd is None and last['status'] == 'succeeded':
            state = last['evidence'][0]['state']
            print('JARVIS  /  Linux control                         READ ONLY')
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
        show(dict(actionId='', status='blocked', errorCode=code, durationMs=0, retryable=False,
                  evidence=[], observedPostconditions=[]))
        sys.exit(2)
