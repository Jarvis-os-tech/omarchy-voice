import asyncio
import json
import os
import unittest
from unittest.mock import patch

import numpy as np

from omarchy_voice.audio import Audio
from omarchy_voice.metrics import Metrics
from omarchy_voice.playback import Playback


class Process:
    def __init__(self, *, reader=False):
        self.stdout = asyncio.StreamReader() if reader else None
        self.stdin = None if reader else self
        self.returncode = None
        self.exited = asyncio.Event()
        self.wrote = asyncio.Event()
        self.audio = []
        self.blocked = False

    def feed(self, events):
        self.stdout.feed_data((json.dumps(events, indent=2) + '\n').encode())

    def write(self, data):
        self.audio.append(data)
        self.wrote.set()

    async def drain(self):
        if self.blocked:
            await self.wait()
            raise BrokenPipeError

    def close(self):
        if self.returncode is None:
            self.returncode = 0
            self.exited.set()

    def kill(self):
        self.returncode = -9
        self.exited.set()
        if self.stdout is not None:
            self.stdout.feed_eof()

    async def wait(self):
        await self.exited.wait()
        return self.returncode


class PlaybackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.metrics = Metrics()
        self.player = Playback('23', self.metrics)

    async def test_cancel_during_spawn_cannot_resurrect_old_reply(self):
        old, new = Process(), Process()
        spawning, release = asyncio.Event(), asyncio.Event()

        async def spawn(*args, **kwargs):
            if spawning.is_set():
                return new
            spawning.set()
            await release.wait()
            return old

        with patch('omarchy_voice.playback.pipewire', spawn):
            async with asyncio.timeout(1), asyncio.TaskGroup() as group:
                group.create_task(self.player.run())
                self.player.enqueue(b'ab' * 1500)
                self.player.finish_reply()
                await spawning.wait()
                self.player.cancel_pending()
                self.assertFalse(self.player.busy)
                self.player.enqueue(b'cd')
                self.player.finish_reply()
                release.set()
                await new.wait()
                await self.player.close()
        self.assertEqual(old.audio, [])
        self.assertEqual(old.returncode, -9)
        self.assertEqual(new.audio, [b'cd'])
        self.assertEqual(new.returncode, 0)

    async def test_cancel_during_drain_stops_writer_before_next_chunk(self):
        old, new = Process(), Process()
        old.blocked = True
        with patch('omarchy_voice.playback.pipewire', side_effect=[old, new]):
            async with asyncio.timeout(1), asyncio.TaskGroup() as group:
                group.create_task(self.player.run())
                self.player.enqueue(b'ab' * 2400)
                await old.wrote.wait()
                self.assertTrue(self.player.busy)
                self.player.cancel_pending()
                self.assertEqual(old.returncode, -9)
                self.assertFalse(self.player.busy)
                self.player.enqueue(b'cd' * 480)
                self.player.finish_reply()
                await new.wait()
                await self.player.close()
        self.assertEqual(old.audio, [b'ab' * 480])
        self.assertEqual(new.audio, [b'cd' * 480])
        self.assertEqual(len(self.metrics.samples['stop_ms']), 1)

    async def test_malformed_or_excess_pcm_rejected_atomically(self):
        with self.assertRaises(ValueError):
            self.player.enqueue(b'x')
        with self.assertRaises(BufferError):
            self.player.enqueue(bytes(48000 * 120))
        self.assertFalse(self.player.busy)


def node(oid, name, media):
    return {'id': oid, 'type': 'PipeWire:Interface:Node', 'info': {'props': {
        'node.name': name, 'media.class': media, 'device.id': 7, 'object.serial': oid + 100}}}


def link(oid, source, target):
    return {'id': oid, 'type': 'PipeWire:Interface:Link', 'info': {
        'state': 'active', 'output-node-id': source, 'input-node-id': target}}


class AudioTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.graph, self.recorder = Process(reader=True), Process(reader=True)
        self.echo, self.speaker = Process(), Process()
        self.graph.feed([node(1, 'mic', 'Audio/Source'), node(2, 'out', 'Audio/Sink')])
        self.audio = Audio('mic', 'out', Metrics())
        self.enterContext(patch.dict(os.environ, GEMINI_API_KEY='test', GROQ_API_KEY='test'))
        self.enterContext(patch('asyncio.create_subprocess_exec', self.spawn))

    async def spawn(self, *args, env, **kwargs):
        self.assertFalse({'GEMINI_API_KEY', 'GROQ_API_KEY'} & env.keys())
        if 'pw-dump' in args:
            return self.graph
        if 'pw-cli' in args:
            props = json.loads(args[-1])
            self.assertEqual(props['capture.props']['target.object'], '101')
            self.assertEqual(props['sink.props']['target.object'], '102')
            self.graph.feed([
                node(3, props['source.props']['node.name'], 'Audio/Source'),
                node(4, props['capture.props']['node.name'], 'Stream/Input/Audio'),
                node(5, props['sink.props']['node.name'], 'Stream/Input/Audio'),
                link(6, 1, 4), link(7, 2, 5)])
            return self.echo
        target = args[args.index('--target') + 1]
        if 'pw-record' in args:
            self.assertEqual(target, '103')
            return self.recorder
        self.assertEqual(target, '102')
        return self.speaker

    async def test_duplex_frames_and_cleanup(self):
        async with asyncio.timeout(1), self.audio as audio:
            audio.player.enqueue(bytes(960))
            await self.speaker.wrote.wait()
            raw = np.tile(np.array([1.25, -1.25], dtype='<f4'), 160).tobytes()
            self.recorder.stdout.feed_data(raw[:250])
            self.recorder.stdout.feed_data(raw[250:] + bytes(1280))
            frames = audio.frames()
            samples = np.frombuffer(await anext(frames), dtype='<i2')
            self.assertEqual(samples.size, 320)
            self.assertTrue(30000 < samples[0] < 32767)
            self.assertEqual(samples[0], -samples[1])
            self.assertEqual(await anext(frames), bytes(640))
        for process in (self.graph, self.echo, self.recorder, self.speaker):
            self.assertIsNotNone(process.returncode)

    async def test_loss_of_reference_link_fails_closed_even_when_idle(self):
        with self.assertRaises(ExceptionGroup) as raised:
            async with asyncio.timeout(1), self.audio:
                self.graph.feed([{'id': 7, 'info': None}])
                await asyncio.Event().wait()
        self.assertIn('disconnected', str(raised.exception.exceptions[0]))
        self.assertIsNotNone(self.recorder.returncode)
        self.assertIsNotNone(self.echo.returncode)

    async def test_output_failure_interrupts_capture(self):
        with self.assertRaises(ExceptionGroup) as raised:
            async with asyncio.timeout(1), self.audio as audio:
                audio.player.enqueue(bytes(960))
                await self.speaker.wrote.wait()
                self.speaker.kill()
                await anext(audio.frames())
        self.assertIn('playback exited', str(raised.exception.exceptions[0]))
        self.assertIsNotNone(self.recorder.returncode)

    async def test_missing_aec_does_not_start_raw_capture(self):
        self.graph.feed([{'id': 1, 'info': None}])
        with self.assertRaisesRegex(RuntimeError, 'disconnected'):
            async with self.audio:
                self.fail('session started without an echo reference')
        self.assertIsNone(self.recorder.returncode)
        self.assertIsNotNone(self.echo.returncode)
        self.assertIsNotNone(self.graph.returncode)
