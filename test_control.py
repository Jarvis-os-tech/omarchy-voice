import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from control import Control, request, validate
from linux import ActionError, Linux


class ControlTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.core = Control(self.home)
        self.addCleanup(self.core.db.close)
        self.create = request('file.create', 'note', {'text': 'hello'})
        self.note = self.home / 'files/note'
        session = patch.object(Linux, 'require_session')
        self.session = session.start()
        self.addCleanup(session.stop)

    def execute(self, data):
        return self.core.execute(data, self.core.approval(data))

    def test_browser_ambiguous(self):
        from browser import browse
        url = 'https://example.org/'
        element = {'element-6066-11e4-a52e-4f735466cecf': 'one'}
        with patch('browser.http.client.HTTPConnection') as http:
            reply = http.return_value.getresponse.return_value
            reply.status = 200
            reply.read.side_effect = [json.dumps({'value': v}) for v in
                                      ({'sessionId': 'a'}, None, url, [element, element], None)]
            with self.assertRaisesRegex(ValueError, 'ambiguous_element'):
                browse(1234, url, {'selector': 'a', 'destination': url + 'next'})
            self.assertFalse(any('/click' in call.args[1] for call in http.return_value.request.call_args_list))

    def test_scope(self):
        for approval in (None, 'operator', 'yes'):
            with self.assertRaisesRegex(ActionError, 'approval_required'):
                self.core.execute(self.create, approval)
        with self.assertRaisesRegex(ActionError, 'approval_required'):
            self.core.execute(self.create, observe_only=True)
        token = self.core.approval(self.create)
        self.create['parameters']['text'] = 'something else'
        with self.assertRaisesRegex(ActionError, 'approval_required'):
            self.core.execute(self.create, token)
        self.assertFalse(self.note.exists())

    def test_boundaries(self):
        for value in (0, 100):
            validate(request('audio.volume', 'local', {'percent': value}))
        for value in (-1, 101, 0.5, True, '50'):
            with self.assertRaises(ActionError):
                validate(request('audio.volume', 'local', {'percent': value}))
        for op, target in [('terminal.run', 'sudo'), ('shell.exec', 'sh'), ('window.close', '0xab;exec'),
                           ('package.install', '--system'), ('file.read', '../journal.db'),
                           ('browser.open', 'file:///etc/hosts'), ('app.launch', '../mine.desktop')]:
            with self.assertRaises(ActionError):
                self.execute([self.create, request(op, target, {})])
        self.assertFalse(self.note.exists())

    def test_state(self):
        result = self.execute(self.create)
        self.assertEqual(result['status'], 'succeeded')
        state = result['evidence'][0]['state']
        self.assertEqual(state, {'name': 'note', 'sha256': hashlib.sha256(b'hello').hexdigest(), 'exists': True})
        self.assertEqual(self.note.read_text(), 'hello')
        self.assertFalse(result['retryable'])
        self.assertNotIn(b'hello', (self.home / 'journal.db').read_bytes())

    def test_journal_update_failure_after_create(self):
        self.core.db.execute("""
            CREATE TRIGGER fail_create BEFORE UPDATE ON journal
            WHEN OLD.capability = 'file.create'
            BEGIN SELECT RAISE(ABORT, 'cannot finalize'); END
        """)
        search = request('file.search', 'local', {'query': 'note'})
        later = request('file.create', 'other', {'text': 'no'})
        prior, result = self.execute([search, self.create, later])
        self.assertEqual((prior['actionId'], prior['status']), (search['actionId'], 'succeeded'))
        self.assertEqual(result['actionId'], self.create['actionId'])
        self.assertEqual((result['status'], result['errorCode']), ('unknown', 'journal_error'))
        self.assertEqual(result['evidence'][0]['state']['sha256'], hashlib.sha256(b'hello').hexdigest())
        self.assertEqual(self.note.read_text(), 'hello')
        self.assertFalse(self.note.with_name('other').exists())
        replay = self.execute(self.create)
        self.assertEqual((replay['errorCode'], replay['previousStatus']), ('already_dispatched', 'unknown'))

    def test_reservation(self):
        def interrupt(*args):
            status, = self.core.db.execute('SELECT status FROM journal').fetchone()
            self.assertEqual(status, 'unknown')
            raise KeyboardInterrupt
        with patch.object(Linux, 'apply', side_effect=interrupt):
            self.assertEqual(self.execute(self.create)['status'], 'cancelled')
        self.assertFalse(self.note.exists())

    def test_restart(self):
        self.execute(self.create)
        self.note.unlink()
        other = Control(self.home)
        try:
            result = other.execute(self.create, other.approval(self.create))
            self.assertEqual(result['errorCode'], 'already_dispatched')
            self.assertEqual(result['previousStatus'], 'succeeded')
            self.assertFalse(self.note.exists())
        finally:
            other.db.close()

    def test_file_workflow(self):
        edit = request('file.edit', 'note', {'text': 'second', 'sha256': hashlib.sha256(b'hello').hexdigest()})
        move = request('file.move', 'note', {'to': 'renamed'})
        read = request('file.read', 'renamed', {})
        read['expectedPostconditions'] = [{'field': 'text', 'equals': 'second'}]
        result = self.execute([self.create, edit, move, read])
        self.assertEqual([r['status'] for r in result], ['succeeded'] * 4)
        self.assertEqual(self.note.with_name('renamed').read_text(), 'second')
        self.assertFalse(self.note.exists())

    def test_interrupted_publication_is_readable(self):
        publish = Linux.publish

        def interrupt(source, dest):
            publish(source, dest)
            raise KeyboardInterrupt

        move = request('file.move', 'note', {'to': 'renamed'})
        for action, name in [(self.create, 'note'), (move, 'renamed')]:
            with patch.object(Linux, 'publish', side_effect=interrupt):
                result = self.execute(action)
            self.assertEqual((result['status'], result['errorCode']), ('unknown', 'cancelled'))
            read = self.execute(request('file.read', name, {}))
            self.assertEqual(read['status'], 'succeeded')
            self.assertEqual(read['evidence'][0]['state']['text'], 'hello')
        self.assertFalse(self.note.exists())

    def test_missing_read_stops_workflow(self):
        result, = self.execute([request('file.read', 'missing', {}), self.create])
        self.assertEqual((result['status'], result['errorCode']), ('failed', 'missing_file'))
        self.assertFalse(self.note.exists())

    def test_no_clobber(self):
        self.execute(self.create)
        self.assertEqual(self.execute(request('file.edit', 'note', {'text': 'x', 'sha256': '0'*64}))['errorCode'], 'stale_revision')
        self.note.with_name('other').write_text('kept')
        self.assertEqual(self.execute(request('file.move', 'note', {'to': 'other'}))['errorCode'], 'destination_exists')
        self.assertEqual(self.note.read_text(), 'hello')
        self.assertEqual(self.note.with_name('other').read_text(), 'kept')
        self.note.with_name('alias').symlink_to(self.note)
        self.assertNotEqual(self.execute(request('file.read', 'alias', {}))['status'], 'succeeded')

    def test_conditions(self):
        self.create['preconditions'] = [{'field': 'exists', 'equals': 0}]
        self.assertEqual(self.execute(self.create)['status'], 'blocked')
        self.assertFalse(self.note.exists())
        self.create['preconditions'] = [{'field': 'exists', 'equals': False}]
        self.create['expectedPostconditions'] = [{'field': 'name', 'equals': 'wrong'}]
        result = self.execute([self.create, request('file.create', 'other', {'text': 'no'})])
        self.assertEqual(result[0]['status'], 'partial')
        self.assertEqual(result[0]['errorCode'], 'postcondition_failed')
        self.assertTrue(self.note.exists())
        self.assertFalse(self.note.with_name('other').exists())

    def test_stop(self):
        token = self.core.approval(self.create)
        self.core.stop(True)
        with self.assertRaisesRegex(ActionError, 'emergency_stop'):
            self.execute(self.create)
        self.core.stop(False)
        with self.assertRaisesRegex(ActionError, 'approval_required'):
            self.core.execute(self.create, token)
        self.core.cancel(self.create['cancellationRef'])
        self.assertEqual(self.execute(self.create)['status'], 'cancelled')
        self.assertFalse(self.note.exists())

    def test_deadline(self):
        self.create['deadlineMs'] = 0
        self.assertEqual(self.execute(self.create)['errorCode'], 'deadline')
        self.assertFalse(self.note.exists())

    def test_invalid_later_deadline_prevents_first_write(self):
        read = request('file.read', 'note', {})
        read['deadlineMs'] = -(10**400)
        with self.assertRaisesRegex(ActionError, 'invalid_deadline'):
            self.execute([self.create, read])
        self.assertFalse(self.note.exists())

    def test_utf8_plan_round_trip(self):
        cli = [sys.executable, Path(__file__).with_name('control.py')]
        env = dict(os.environ, XDG_STATE_HOME=str(self.home))
        params = {'text': 'é' * 50_000}
        plan = subprocess.check_output(cli + ['plan', 'file.create', 'note', '--params',
                                              json.dumps(params, ensure_ascii=False)], env=env)
        self.assertLessEqual(len(plan), 262144)
        review = subprocess.check_output(cli + ['review'], input=plan, env=env)
        self.assertEqual(json.loads(review)['requests']['parameters'], params)

    def test_launch_needs_new_window(self):
        def launch(before, after):
            action = request('app.launch', 'sample.desktop', {'class': 'Example'})
            with patch.object(Path, 'is_file', return_value=True), patch.object(Path, 'is_symlink', return_value=False), \
                    patch.object(Linux, 'windows', side_effect=[before, after]), \
                    patch.object(Linux, 'run', return_value='ok'), patch('linux.time') as clock:
                clock.monotonic.side_effect = [0, 6]
                return self.execute(action)

        old = {'address': '0xa', 'pid': 100, 'stableId': '4', 'class': 'Example'}
        for previous_class in ('Loading', 'Example'):
            with self.subTest(previous_class=previous_class):
                result = launch([{**old, 'class': previous_class}], [old])
                self.assertEqual(result['errorCode'], 'effect_not_observed')
        new = {**old, 'address': '0xb', 'stableId': '5'}
        result = launch([old], [old, new])
        self.assertEqual(result['status'], 'succeeded')
        self.assertEqual(result['evidence'][0]['state']['address'], '0xb')

    def test_window_close(self):
        r = request('window.close', '0xabc', {})
        w = {'pid': 321, 'stableId': '42', 'address': '0xabc'}
        r['preconditions'] = [{'field': k, 'equals': w[k]} for k in ('pid', 'stableId')]
        with patch.object(Linux, 'windows', side_effect=[[w], [w], []]), \
                patch.object(Linux, 'hypr', return_value={'configProvider': 'lua'}), patch.object(Linux, 'run', return_value='ok') as run:
            result = self.execute(r)
            self.assertIn('address:0xabc', run.call_args.args[-1])
        self.assertEqual(result['status'], 'succeeded')
        self.assertEqual(result['evidence'][0]['state'], {'exists': False})

    def test_browser_destination(self):
        r = request('browser.click', 'https://example.org/', {'selector': '#link', 'destination': 'https://example.org/page'})
        with patch.object(Linux, 'run', return_value='{"url":"https://example.org/"}'):
            self.assertEqual(self.execute(r)['errorCode'], 'unexpected_destination')

    def test_interrupted_dispatch(self):
        def dispatch(platform, *args, **kwargs):
            platform.begin()
            self.core.stop(True)
            return 'ok'
        with patch.object(Linux, 'run', dispatch), patch.object(Linux, 'hypr', return_value={'configProvider': 'lua', 'id': 1}):
            result = self.execute(request('workspace.switch', '2', {}))
        self.assertEqual((result['status'], result['errorCode']), ('unknown', 'cancelled'))
