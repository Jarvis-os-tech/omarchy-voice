import hashlib
from pathlib import Path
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

    def test_launch_needs_new_window(self):
        action = request('app.launch', 'sample.desktop', {'class': 'Example'})
        with patch.object(Path, 'is_file', return_value=True), patch.object(Linux, 'windows', return_value=[{'address': '0x1', 'class': 'Example'}]), \
                patch.object(Linux, 'run', return_value='ok'), patch('linux.time.sleep', side_effect=lambda _: self.core.cancel(action['cancellationRef'])):
            result = self.execute(action)
        self.assertNotEqual(result['status'], 'succeeded')
        self.assertEqual(result['errorCode'], 'cancelled')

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
