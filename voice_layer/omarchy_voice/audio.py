"""PipeWire monitor-mode WebRTC AEC. Never substitute a raw or moved mic."""
import asyncio
from contextlib import AsyncExitStack
import json
import math
import time
import uuid

import numpy as np

from .playback import PIN, PINNED, Playback, pipewire, stop_process


async def _changes(graph):
    # pw-dump -m frames each array with an unindented closing bracket.
    try:
        return json.loads(await graph.stdout.readuntil(b'\n]\n'))
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError) as error:
        raise RuntimeError('Lost the PipeWire graph monitor') from error


def _device(graph, kind, requested):
    name = requested
    if name is None:
        name = next((entry['value']['name'] for obj in graph
                     if obj.get('props', {}).get('metadata.name') == 'default'
                     for entry in obj['metadata'] if entry['key'] == f'default.audio.{kind}'), None)
    for obj in graph:
        if obj['type'] != 'PipeWire:Interface:Node':
            continue
        props = obj['info']['props']
        media = f'Audio/{kind.title()}'
        if props.get('media.class') not in (media, media + '/Virtual'):
            continue
        # Virtual loopback pairs are opt-in, never an implicit monitor capture.
        if requested is None and ('device.id' not in props or props.get('node.virtual')):
            continue
        serial = str(props['object.serial'])
        if name and name in (serial, props.get('node.name')) and not name.endswith('.monitor'):
            return obj['id'], serial
    raise RuntimeError(f'No usable PipeWire {kind}: {name or "default"}')


def _echo(name, mic, speaker):
    return json.dumps({
        'library.name': 'aec/libspa-aec-webrtc', 'monitor.mode': True,
        'audio.rate': 48000, 'audio.channels': 1, 'audio.position': ['MONO'],
        # WebRTC AGC can hurt delay estimation; limit peaks after cancellation.
        'aec.args': {'webrtc.noise_suppression': True, 'webrtc.high_pass_filter': True,
                     'webrtc.gain_control': False},
        'capture.props': {**PIN, 'target.object': mic, 'node.name': name + '_mic'},
        'sink.props': {**PIN, 'target.object': speaker, 'node.name': name + '_ref'},
        'source.props': {'node.name': name, 'node.description': 'OMA Voice microphone',
                         'priority.session': 0},
    })


def _check(obj, required):
    if obj['id'] in required and (not obj.get('info') or obj['info'].get('state') == 'error'):
        raise RuntimeError('PipeWire device or echo cancellation link disconnected')


async def _watch(graph, required):
    while True:
        for obj in await _changes(graph):
            _check(obj, required)


async def _watch_process(proc, name):
    code = await proc.wait()
    raise RuntimeError(f'PipeWire {name} exited ({code})')


class Audio:
    def __init__(self, source, sink, metrics):
        self.source = source
        self.sink = sink
        self.metrics = metrics

    async def __aenter__(self):
        async with AsyncExitStack() as stack:
            try:
                async with asyncio.timeout(4):
                    watchers = await self._start(stack)
            except TimeoutError as error:
                raise RuntimeError('PipeWire WebRTC echo cancellation did not become ready') from error
            tasks = await stack.enter_async_context(asyncio.TaskGroup())
            tasks.create_task(self.player.run())
            stack.push_async_callback(self.player.close)
            for watcher in watchers:
                stack.callback(tasks.create_task(watcher).cancel)
            await asyncio.sleep(0)
            self._stack = stack.pop_all()
        return self

    async def __aexit__(self, *exc):
        await self._stack.aclose()

    async def _start(self, stack):
        async def spawn(*args, **kwargs):
            proc = await pipewire(*args, **kwargs)
            stack.push_async_callback(stop_process, proc)
            return proc

        graph = await spawn('pw-dump', '-N', '-m', stdout=asyncio.subprocess.PIPE, limit=8 << 20)
        snapshot = await _changes(graph)
        mic_id, mic = _device(snapshot, 'source', self.source)
        sink_id, sink = _device(snapshot, 'sink', self.sink)
        self.player = Playback(sink, self.metrics)
        name = 'omarchy_voice_aec_' + uuid.uuid4().hex
        echo = await spawn('pw-cli', '-m', 'load-module', 'libpipewire-module-echo-cancel',
                           _echo(name, mic, sink), stdout=asyncio.subprocess.DEVNULL)

        # A virtual source appearing alone doesn't prove either AEC input linked.
        required = {mic_id, sink_id}
        nodes = {}
        links = {}
        recorder = None
        while True:
            for obj in await _changes(graph):
                _check(obj, required)
                oid, info = obj['id'], obj.get('info')
                if not info:
                    links.pop(oid, None)
                elif obj['type'] == 'PipeWire:Interface:Node':
                    props = info['props']
                    node = props.get('node.name')
                    if node in (name, name + '_mic', name + '_ref'):
                        nodes[node] = oid
                        required.add(oid)
                        if node == name and recorder is None:
                            # pw-record uses fwrite; don't wait for libc's 4 KiB buffer.
                            recorder = await spawn(
                                'stdbuf', '-o0', 'pw-record', '--raw', '--rate', '16000',
                                '--channels', '1', '--format', 'f32', '--latency', '20ms',
                                '--target', str(props['object.serial']), '--properties', PINNED, '-',
                                stdout=asyncio.subprocess.PIPE, limit=5120)
                            self._reader = recorder.stdout
                elif obj['type'] == 'PipeWire:Interface:Link':
                    pair = info['output-node-id'], info['input-node-id']
                    if info['state'] == 'active' and pair[0] in (mic_id, sink_id):
                        links[oid] = pair
                    else:
                        links.pop(oid, None)
            if len(nodes) == 3:
                expected = {(mic_id, nodes[name + '_mic']), (sink_id, nodes[name + '_ref'])}
                if expected.issubset(links.values()):
                    required.update(oid for oid, pair in links.items() if pair in expected)
                    return (_watch(graph, required), _watch_process(echo, 'AEC'),
                            _watch_process(recorder, 'recorder'))

    async def frames(self):
        gain = 1.0
        while True:
            start = time.monotonic()
            try:
                async with asyncio.timeout(2):
                    raw = await self._reader.readexactly(320 * 4)
            except (asyncio.IncompleteReadError, TimeoutError) as error:
                raise RuntimeError('PipeWire microphone disconnected or stalled') from error
            self.metrics.observe('capture_read_ms', (time.monotonic() - start) * 1000)
            samples = np.frombuffer(raw, dtype='<f4')
            peak = max(float(samples.max()), -float(samples.min()))
            if not math.isfinite(peak):
                raise RuntimeError('Invalid PipeWire audio sample')
            # Immediate attack, slow release, no amplification of room noise.
            gain = min(gain + .02, .95 / max(.95, peak))
            yield (samples * (32767 * gain)).astype('<i2').tobytes()
