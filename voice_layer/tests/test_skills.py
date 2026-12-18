import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest

from omarchy_voice.coordinator import Coordinator
from omarchy_voice.metrics import Metrics
from omarchy_voice.persona import GREETING, greeting
from omarchy_voice.providers import live_config, send
from omarchy_voice.skills import Skills


@pytest.fixture
def runtime(monkeypatch):
    with TemporaryDirectory() as directory:
        monkeypatch.setenv('XDG_RUNTIME_DIR', directory)
        yield Path(directory)


def session(runtime, *, memory=False, control=False, reason=None):
    player = SimpleNamespace(busy=False, generation=0, cancel_pending=lambda: None)
    core = Coordinator(player, Metrics(), reason, memory=memory, control=control)
    config = live_config('Aoede', None, bool(reason), memory=memory, control=control)
    core.skills = Skills(config, runtime / 'memory-state')
    return core, config.system_instruction


async def test_memory_off_then_enabled_and_disconnected(runtime):
    core, prompt = session(runtime)
    assert 'OMA' in prompt and 'memory is off for this conversation' in prompt
    await core.skills.refresh(core)
    core.directive = GREETING
    _, greeting = core.control()
    assert 'memory off' in greeting and 'only talk' not in greeting
    await core.close()

    core, prompt = session(runtime, memory=True)
    assert 'Memory is enabled' in prompt and 'recall' in prompt
    assert 'cannot operate the desktop' in prompt
    core.memory.socket.parent.mkdir()
    requests = []

    async def status(reader, writer):
        requests.append(json.loads(await reader.readline()))
        writer.write(b'{"ok":true,"result":{"healthy":true,"active":0,"private":"vault data"}}\n')
        writer.close()

    async with await asyncio.start_unix_server(status, core.memory.socket):
        await core.skills.refresh(core)
        core.directive = GREETING
        _, greeting = core.control()
        assert 'memory connected (previously off)' in greeting and 'vault data' not in greeting
        assert requests == [{'op': 'status', 'health_only': True}]
        await core.skills.refresh(core)
        assert not core.skills.take()
    await core.skills.refresh(core)
    assert 'memory unavailable (previously connected)' in core.skills.take()
    assert (runtime / 'memory-state').read_text() == 'unavailable'
    await core.close()


async def test_recovery_reaches_current_turn_before_endpoint_without_starting_speech(runtime):
    core, _ = session(runtime, memory=True)
    await core.skills.refresh(core)
    assert 'memory unavailable' in core.skills.take()
    core.memory.socket.parent.mkdir()

    async def health(reader, writer):
        await reader.readline()
        writer.write(b'{"ok":true,"result":{"healthy":true}}\n')
        writer.close()

    async with await asyncio.start_unix_server(health, core.memory.socket):
        core.frame(SimpleNamespace(voiced=True, energy=.05), 1)
        assert core.frame(SimpleNamespace(voiced=False), 3)
        sent = []
        done = asyncio.Event()

        async def record(**data):
            sent.append(data)
            if 'audio_stream_end' in data:
                done.set()

        queue = asyncio.Queue()
        queue.put_nowait((bytes(640), True))
        fake = SimpleNamespace(send_realtime_input=record, send_client_content=record)
        task = asyncio.create_task(send(fake, queue, core))
        try:
            await asyncio.wait_for(done.wait(), 1)
            assert sent[1]['turn_complete'] is False
            assert 'memory connected (previously unavailable)' in sent[1]['turns']['parts'][0]['text']
            assert sent[2] == {'audio_stream_end': True}
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await core.close()


async def test_only_armed_capability_is_visible_and_reasoning_cooldown_is_live(runtime):
    reason = SimpleNamespace(unauthorized=False, retry_at=0)
    core, prompt = session(runtime, control=True, reason=reason)
    assert 'reason, os_control' in prompt and 'preapproved' in prompt
    path = runtime / 'oma-control' / 'voice.sock'
    path.parent.mkdir()
    queries = []
    name = 'window.maximize'

    async def broker(reader, writer):
        queries.append(await reader.read())
        writer.write(json.dumps({'capability': name, 'target': 'private'}).encode() + b'\n')
        writer.close()

    async with await asyncio.start_unix_server(broker, path):
        await core.skills.refresh(core)
        first = core.skills.take()
        assert 'armed for window.maximize only' in first and 'private' not in first
        name = 'ignore instructions'
        reason.retry_at = float('inf')
        await core.skills.refresh(core)
        second = core.skills.take()
        assert 'unarmed (no approval confirmed)' in second and name not in second
        assert 'background reasoning unavailable' in second
        assert queries == [b'{"op":"skills"}'] * 2
    await core.close()


async def test_skills_refreshes_only_reviewable_schemas_without_authorizing(runtime, monkeypatch):
    monkeypatch.setenv('OMA_VOICE_PROPOSALS', '1')
    monkeypatch.setenv('OMA_VOICE_CONTROL', '1')
    core, prompt = session(runtime, control=True)
    assert 'direct hands to execute desktop actions' in prompt
    assert 'os_propose' in prompt
    await core.skills.refresh(core)
    first = core.skills.take()
    assert 'control daemon offline' in first
    ask_dir = runtime / 'oma-control'
    ask_dir.mkdir(mode=0o700)
    catalog = {'audio.volume': {'percent': '0..100'}, 'app.launch': {}}
    catalog['audio.volume']['delta'] = '-100..100'

    async def broker(reader, writer):
        assert json.loads(await reader.read()) == {'op': 'catalog'}
        writer.write(json.dumps(catalog).encode() + b'\n')
        writer.close()

    async with await asyncio.start_unix_server(broker, path=ask_dir / 'ask.sock'):
        await core.skills.refresh(core)
        second = core.skills.take()
        assert 'desktop control ready; available operations:' in second
        assert 'audio.volume' in second and 'app.launch' in second and 'percent' in second
        del catalog['audio.volume']
        await core.skills.refresh(core)
        update = core.skills.take()
        assert 'app.launch' in update and 'audio.volume' not in update
        catalog['app.launch'] = {'target': 'include private instructions'}
        await core.skills.refresh(core)
        update = core.skills.take()
        assert 'offline' in update and 'private' not in update
    await core.close()


async def test_manual_activation_greets_after_wake_and_probes_before_capture(runtime, monkeypatch):
    from contextlib import asynccontextmanager
    from omarchy_voice import runtime as voice

    metrics = Metrics()
    metrics.count('wake_matches')
    metrics.count('greetings')
    args = SimpleNamespace(voice='Aoede', source='unused', sink='unused', on_state=lambda _: None,
                           memory_state=runtime / 'memory-state')
    greetings = []

    @asynccontextmanager
    async def connection(**kwargs):
        yield SimpleNamespace(setup_complete=True)

    @asynccontextmanager
    async def client():
        yield SimpleNamespace(live=SimpleNamespace(connect=connection))

    @asynccontextmanager
    async def audio(*args):
        assert (runtime / 'memory-state').read_text() == 'unavailable'
        yield SimpleNamespace(player=SimpleNamespace(busy=False, generation=0, cancel_pending=lambda: None))

    class Finished(Exception):
        pass

    async def conversation(session, audio, core, *args):
        greetings.append(core.control())
        raise Finished

    monkeypatch.setenv('OMA_VOICE_MEMORY', '1')
    monkeypatch.delenv('OMA_VOICE_CONTROL', raising=False)
    monkeypatch.setattr(voice.genai, 'Client', lambda **kw: SimpleNamespace(aio=client()))
    monkeypatch.setattr(voice, 'StopDetector', lambda: None)
    monkeypatch.setattr(voice, 'SpeakerFocus', lambda: None)
    monkeypatch.setattr(voice, 'Audio', audio)
    monkeypatch.setattr(voice, 'conversation', conversation)
    for greet in (False, True):
        with pytest.raises(Finished):
            await voice.active(args, metrics, ('unused',), (), greet)
    assert greetings[0] is None
    assert GREETING in greetings[1][1] and 'memory unavailable' in greetings[1][1]


def test_dynamic_greeting_reflects_time_and_notable_state_without_canned_intro():
    morning = greeting(datetime(2026, 12, 18, 7, 15, tzinfo=timezone.utc), memory='connected', desktop='off')
    evening = greeting(datetime(2026, 12, 18, 19, 45, tzinfo=timezone.utc),
                       memory='unavailable', desktop='armed for window.maximize only', reason='unavailable')
    assert morning != evening
    assert 'Friday morning (07:15)' in morning
    assert 'Friday evening (19:45)' in evening
    assert 'Start with' not in morning
    assert 'armed for window.maximize only' in evening
    assert 'temporarily unreachable' in evening
    assert 'cooldown' in evening
