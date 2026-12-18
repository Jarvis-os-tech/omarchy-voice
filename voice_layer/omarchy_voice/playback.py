"""One PipeWire writer; generation changes fence both spawn and drain races."""
import asyncio
from collections import deque
from contextlib import suppress
import json
import os
import time

from .speech import PlaybackReference

_BYTES_PER_SECOND = 24000 * 2
_CHUNK = _BYTES_PER_SECOND // 50
_MAX_BYTES = 30 * _BYTES_PER_SECOND
PIN = {'node.dont-reconnect': True, 'node.dont-fallback': True, 'node.dont-move': True}
PINNED = json.dumps(PIN)


async def pipewire(*args, **kwargs):
    # Never pass provider credentials, routing overrides or forced graph clocks.
    env = {key: os.environ[key] for key in (
        'PATH', 'HOME', 'USER', 'LANG', 'XDG_RUNTIME_DIR', 'XDG_CONFIG_HOME',
        'PIPEWIRE_RUNTIME_DIR', 'PIPEWIRE_REMOTE',
    ) if key in os.environ}
    return await asyncio.create_subprocess_exec(
        'setpriv', '--pdeathsig', 'KILL', *args, env=env, **kwargs)


def _kill(process):
    if process.returncode is None:
        # pw-play can be blocked inside fread; EOF would *play* buffered audio.
        with suppress(ProcessLookupError):
            process.kill()


async def stop_process(process):
    _kill(process)
    if process.stdin is not None:
        process.stdin.close()
    if process.stdout is not None:
        # A paused StreamReader otherwise holds Process.wait() open on exit.
        while await process.stdout.read(65536):
            pass
    await process.wait()


class Playback:
    def __init__(self, sink, metrics):
        self.sink = sink
        self.metrics = metrics
        self.generation = 0
        self.reference = PlaybackReference()
        self._pending = deque()
        self._queued = 0
        self._open = False
        self._ready = asyncio.Event()
        self._closed = False
        self._running = None
        self._process = None
        self._stop_at = None
        self._until = 0.0

    @property
    def busy(self):
        # pw-play still drains its last device quantum after the estimated end.
        return self._queued > 0 or (self._process is not None and self._stop_at is None
                                    and self._process.returncode is None)

    def enqueue(self, data: bytes):
        if self._closed:
            raise RuntimeError('Playback is closed')
        if len(data) % 2:
            raise ValueError('Incomplete PCM16 sample')
        if not data:
            return
        if self._queued + len(data) > _MAX_BYTES or len(self._pending) >= 3000:
            raise BufferError('Audio response exceeded playback backlog')
        self._pending.append((time.monotonic(), data))
        self._queued += len(data)
        self._open = True
        self._ready.set()

    def finish_reply(self):
        if self._open:
            # EOF lets pw-play drain even a partial final device quantum.
            self._pending.append(None)
            self._open = False
            self._ready.set()

    def cancel_pending(self):
        self.generation += 1
        self._pending.clear()
        self._queued = 0
        self._open = False
        self._until = 0.0
        if (self._process is not None and self._process.returncode is None
                and self._stop_at is None):
            self._stop_at = time.monotonic()
            _kill(self._process)
        self._ready.set()

    async def close(self):
        self._closed = True
        self.cancel_pending()
        if self._running is not None:
            await self._running.wait()

    async def run(self):
        self._running = asyncio.Event()
        try:
            while not self._closed:
                if self._pending:
                    await self._reply(self.generation)
                else:
                    self._ready.clear()
                    await self._ready.wait()
        finally:
            self._running.set()

    async def _wait_for_exit(self, proc):
        code = await proc.wait()
        if self._stop_at is not None:
            self.metrics.observe('stop_ms', (time.monotonic() - self._stop_at) * 1000)
            self._stop_at = None
        self._ready.set()
        return code

    async def _reply(self, generation):
        proc = await pipewire(
            'pw-play', '--raw', '--rate', '24000', '--channels', '1', '--format', 's16',
            '--latency', '20ms', '--target', self.sink, '--properties', PINNED, '-',
            stdin=asyncio.subprocess.PIPE)
        self._process = proc
        exited = asyncio.create_task(self._wait_for_exit(proc))
        first = True
        try:
            while generation == self.generation:
                if proc.returncode is not None:
                    raise RuntimeError(f'PipeWire playback exited ({proc.returncode})')
                if not self._pending:
                    self._ready.clear()
                    await self._ready.wait()
                    continue
                item = self._pending.popleft()
                if item is None:
                    proc.stdin.close()
                    async with asyncio.timeout(2):
                        code = await asyncio.shield(exited)
                    if code and generation == self.generation:
                        raise RuntimeError(f'PipeWire playback failed ({code})')
                    return
                arrival, data = item
                for offset in range(0, len(data), _CHUNK):
                    pcm = data[offset:offset + _CHUNK]
                    proc.stdin.write(pcm)
                    self.reference.add(pcm)
                    async with asyncio.timeout(1):
                        await proc.stdin.drain()
                    if generation != self.generation:
                        return
                    self._queued -= len(pcm)
                    now = time.monotonic()
                    if first:
                        self.metrics.observe('playback_ms', (now - arrival) * 1000)
                        first = False
                    elif now > self._until + .005:
                        self.metrics.count('underruns')
                    self._until = max(self._until, now) + len(pcm) / _BYTES_PER_SECOND
                    # Keep at most 40 ms ahead of the device, not a pipeful.
                    if (delay := self._until - now - .040) > 0:
                        await asyncio.sleep(delay)
                        if generation != self.generation:
                            return
        except (ConnectionError, TimeoutError) as error:
            if generation == self.generation:
                raise RuntimeError('PipeWire stopped accepting playback') from error
        finally:
            _kill(proc)
            proc.stdin.close()
            try:
                await exited
            except BaseException:
                exited.cancel()
                raise
            finally:
                self._process = None
                self._until = 0.0
