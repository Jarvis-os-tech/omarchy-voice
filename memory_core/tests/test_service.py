import asyncio
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oma_memory.__main__ import call
from oma_memory.service import authorized, dispatch, socket_path


class ServiceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.socket = self.root / 'oma-memory/service.sock'
        self.env = dict(os.environ, XDG_RUNTIME_DIR=tmp.name)
        daemon = subprocess.Popen([sys.executable, '-m', 'oma_memory', 'serve', '--vault', tmp.name + '/vault'],
                                  env=self.env, stderr=subprocess.PIPE, text=True)
        def stop():
            daemon.terminate()
            _, error = daemon.communicate(timeout=5)
            self.assertEqual(daemon.returncode, 0, error)
            self.assertEqual(error, '')
        self.addCleanup(stop)
        deadline = time.monotonic() + 3
        while not self.socket.exists():
            if daemon.poll() is not None or time.monotonic() > deadline:
                self.fail('service failed to start')
            time.sleep(.01)

    def send(self, **kwargs):
        response = call(kwargs, self.socket)
        self.assertTrue(response['ok'], response)
        return response['result']

    def test_concurrent_duplicate_and_hostile_frames(self):
        self.assertEqual(self.socket.stat().st_mode & 0o777, 0o600)
        wrong_uid = SimpleNamespace(getsockopt=lambda *_: struct.pack('3i', 1, os.getuid() + 1, 1))
        self.assertFalse(authorized(wrong_uid))
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(str(self.socket))
            client.sendall(b'{invalid}\n')
            self.assertFalse(json.loads(client.recv(1024))['ok'])
        def record(i):
            return self.send(op='record', event={'text': 'I use Orchid', 'event_id': f'event{i % 4}'})
        with ThreadPoolExecutor(max_workers=8) as pool:
            rows = list(pool.map(record, range(16)))
        self.assertEqual(len({row['memory_id'] for row in rows}), 1)
        mid = rows[0]['memory_id']
        self.assertEqual(len(self.send(op='provenance', memory_id=mid)['source_refs']), 4)
        self.assertEqual(self.send(op='status')['active'], 1)
        self.assertFalse(call({'op': 'record', 'event': {'text': 'Bad', 'speaker_id': '../escape'}}, self.socket)['ok'])
        self.assertFalse(call({'op': 'update', 'memory_id': mid, 'version': 1, 'event': {'text': 'Edit'}}, self.socket)['ok'])
        self.assertTrue(self.send(op='status')['healthy'])

    def test_health_check_never_returns_vault_metadata(self):
        self.assertEqual(self.send(op='status', health_only=True), {'healthy': True})
        offline = SimpleNamespace(healthy=True, vault=SimpleNamespace(failed=True))
        self.assertEqual(dispatch(offline, {'op': 'status', 'health_only': True}), {'healthy': False})

    def test_real_voice_adapter(self):
        sibling = Path(__file__).resolve().parents[2] / 'voice_layer'
        if not (sibling / 'omarchy_voice/memory.py').exists():
            self.skipTest('sibling Voice Core not installed')
        with patch.dict(os.environ, self.env), patch.object(sys, 'path', [str(sibling), *sys.path]):
            from omarchy_voice.memory import Memory
            async def speak():
                bridge = Memory(SimpleNamespace(count=lambda key: self.fail(key)))
                self.assertTrue(await bridge.healthy())
                bridge.input(SimpleNamespace(text='I prefer Python for automation', speaker_label='one'))
                bridge.output('Understood.')
                bridge.complete(2, True)
                await bridge.writer
                bridge.start('call', 'Python', 3, 4)
                await bridge.reader
                ident, result = bridge.take(3, 4)
                self.assertEqual(ident, 'call')
                self.assertIn('Python', result['items'][0]['text'])
                bridge.start('stale', 'Python', 3, 4)
                bridge.reset()
                self.assertIsNone(bridge.take(4, 5))
                await bridge.close()
            asyncio.run(speak())
        self.assertFalse(self.send(op='recall', query='Python', conversation_id='other', turn_id='4')['items'])
        self.assertIn('Understood.', self.send(op='search', query='Python', level=2)['items'][0]['text'])

    def test_interact_inspect_searches_active_records_and_disconnect_is_clean(self):
        active = self.send(op='record', event={'text': 'I work on Sapphire'})['memory_id']
        trashed = self.send(op='record', event={'text': 'I work on Emerald'})['memory_id']
        self.send(op='forget', memory_id=trashed)
        inspected = self.send(op='interact', text='inspect Sapphire')
        self.assertEqual(inspected['memory_id'], active)
        missing = self.send(op='interact', text='inspect Emerald')
        self.assertEqual(missing, {'operation': 'REQUEST_CONFIRMATION', 'candidates': []})
        self.assertEqual(self.send(op='interact', text=f'inspect {trashed}')['memory_id'], trashed)
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(str(self.socket))
        self.assertTrue(self.send(op='status')['healthy'])


class ServiceUnitTests(unittest.TestCase):
    def test_upgrade_does_not_create_an_empty_second_vault(self):
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / 'JARVIS-Memory').mkdir()
            env = dict(os.environ, HOME=home)
            env.pop('OMA_MEMORY_VAULT', None)
            result = subprocess.run([sys.executable, '-m', 'oma_memory', 'recover'],
                                    env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn('Move the previous vault', result.stderr)
            self.assertFalse((Path(home) / 'OMA-Memory').exists())

    def test_socket_path_without_xdg_runtime_dir(self):
        env = {k: v for k, v in os.environ.items() if k != 'XDG_RUNTIME_DIR'}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(socket_path(), Path(f'/run/user/{os.getuid()}/oma-memory/service.sock'))
        with patch.dict(os.environ, {'XDG_RUNTIME_DIR': ''}, clear=True):
            self.assertEqual(socket_path(), Path(f'/run/user/{os.getuid()}/oma-memory/service.sock'))
        with patch.dict(os.environ, {'XDG_RUNTIME_DIR': '/tmp/runtime-test'}, clear=True):
            self.assertEqual(socket_path(), Path('/tmp/runtime-test/oma-memory/service.sock'))

    def test_search_rejects_non_bool_hybrid(self):
        core = SimpleNamespace(
            healthy=True,
            vault=SimpleNamespace(failed=False),
            index=SimpleNamespace(search=lambda *args, **kwargs: []),
        )
        for bad in ('false', 'true', 1, 0, None, []):
            with self.subTest(hybrid=bad), self.assertRaises(ValueError):
                dispatch(core, {'op': 'search', 'query': 'Python', 'hybrid': bad})
        self.assertEqual(dispatch(core, {'op': 'search', 'query': 'Python', 'hybrid': False}),
                         {'items': [], 'research_needed': True})

    def test_authorized_error_or_missing_socket_in_handle_does_not_escape(self):
        from oma_memory.service import serve
        with tempfile.TemporaryDirectory() as tmp:
            sock = Path(tmp) / 'oma-memory/service.sock'
            async def run_check():
                task = asyncio.create_task(serve(Path(tmp) / 'vault', sock))
                for _ in range(100):
                    if sock.exists():
                        break
                    await asyncio.sleep(0.01)
                with patch('oma_memory.service.authorized', side_effect=OSError('peer gone')):
                    reader, writer = await asyncio.open_unix_connection(str(sock))
                    self.assertEqual(await reader.read(), b'')
                    writer.close()
                    await writer.wait_closed()
                self.assertEqual(
                    await asyncio.to_thread(call, {'op': 'status', 'health_only': True}, sock),
                    {'ok': True, 'result': {'healthy': True}},
                )
                import signal
                os.kill(os.getpid(), signal.SIGTERM)
                await task
            asyncio.run(run_check())
