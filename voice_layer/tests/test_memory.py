import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from google.genai import types
import pytest

from omarchy_voice import runtime
from omarchy_voice.coordinator import Coordinator
from omarchy_voice.metrics import Metrics
from omarchy_voice.playback import Playback
from omarchy_voice.providers import live_config, send
from omarchy_voice.runtime import capture, reconnect
from omarchy_voice.speech import Frame


VOICE = Frame(bytes(640), True, .04)
SILENCE = Frame(bytes(640), False, 0)


def content(**fields):
    return types.LiveServerMessage(server_content=types.LiveServerContent(**fields))


def recall(identifier='lookup', query='orbit'):
    return types.LiveServerMessage(tool_call={'function_calls': [
        {'name': 'recall', 'id': identifier, 'args': {'query': query, 'allow_sensitive': True}},
    ]})


def say(core, text='What was the orbit?', speaker=None):
    now = 4 * core.turn
    core.frame(VOICE, now)
    core.event(content(input_transcription={'text': text, 'speaker_label': speaker}))
    assert core.frame(SILENCE, now + 2)


@pytest.fixture
async def bridge(monkeypatch):
    # Keep the socket path under Linux's AF_UNIX byte limit, even on long test paths.
    with TemporaryDirectory() as directory:
        monkeypatch.setenv('XDG_RUNTIME_DIR', directory)
        metrics = Metrics()
        core = Coordinator(Playback('unused', metrics), metrics, memory=True)
        requests = asyncio.Queue()
        responses = asyncio.Queue()
        clients = set()

        async def service(reader, writer):
            clients.add(asyncio.current_task())
            try:
                requests.put_nowait(json.loads((await reader.readuntil(b'\n')).decode()))
                response = await responses.get()
                writer.write(response if isinstance(response, bytes) else json.dumps(response).encode() + b'\n')
                await writer.drain()
            finally:
                writer.close()
                clients.discard(asyncio.current_task())

        path = Path(directory) / 'oma-memory' / 'service.sock'
        path.parent.mkdir(mode=0o700)
        async with await asyncio.start_unix_server(service, path) as server:
            try:
                yield core, requests, responses
            finally:
                server.close()
                await core.close()
                for client in clients:
                    client.cancel()
                await asyncio.gather(*clients, return_exceptions=True)


async def test_opt_in_enables_only_read_tool_and_output_transcription(monkeypatch):
    off = live_config('Aoede', None, False)
    assert not off.tools and off.output_audio_transcription is None
    on = live_config('Aoede', None, True, memory=True)
    assert on.output_audio_transcription is not None
    assert [(f.name, f.behavior) for f in on.tools[0].function_declarations] == [
        ('reason', 'NON_BLOCKING'), ('recall', 'NON_BLOCKING')]
    instruction = ' '.join(on.system_instruction.split())
    assert 'persistent owner notes across conversations' in instruction
    assert 'voice notes from this conversation only' in instruction
    assert 'Long-term memory is off for this conversation' not in instruction
    recorded = []

    class FakeAio:
        class live:
            @staticmethod
            def connect(**kwargs):
                raise ValueError('stop')

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(runtime.genai, 'Client', lambda **kwargs: SimpleNamespace(aio=FakeAio()))
    monkeypatch.setattr(runtime, 'live_config', lambda *args, **kwargs: recorded.append(
        (kwargs['memory'], kwargs['control'])))
    for memory, control in (('yes', '1'), ('1', 'yes')):
        monkeypatch.setenv('OMA_VOICE_MEMORY', memory)
        monkeypatch.setenv('OMA_VOICE_CONTROL', control)
        with pytest.raises(ValueError, match='stop'):
            await runtime.active(SimpleNamespace(voice='Aoede', on_state=lambda _: None), Metrics(), ('key',), ())
    assert recorded == [(False, True), (True, False)]


async def test_pairs_final_transcripts_and_keeps_speaker_scopes_separate(bridge):
    core, requests, responses = bridge
    core.frame(VOICE, 0)
    core.event(content(interim_input_transcription={'text': 'mistake'}))
    core.event(content(input_transcription={'text': 'నా ', 'speaker_label': 'host'}))
    core.event(content(input_transcription={'text': 'project', 'speaker_label': 'host'}))
    core.frame(SILENCE, 2)
    core.event(content(output_transcription={'text': 'Our '}))
    core.event(content(output_transcription={'text': 'plan.'}, turn_complete=True))
    core.event(content(output_transcription={'text': 'One more point.'}, turn_complete=True))
    core.guests = True
    say(core, 'My project', 'guest')
    core.event(content(turn_complete=True))
    for _ in range(3):
        responses.put_nowait({'ok': True})
    await core.memory.writer
    assert requests.qsize() == 3
    first, extra, guest = [requests.get_nowait()['event'] for _ in range(3)]
    assert first['source_type'] == 'voice' and first['text'] == 'నా project' and first['reply'] == 'Our plan.'
    assert first['speaker_id'] == first['subject_id'] and first['speaker_id'].startswith('voice_')
    assert extra['subject_id'] == first['subject_id'] and extra['speaker_id'] == 'assistant'
    assert extra['source_type'] == 'assistant' and extra['text'] == 'One more point.'
    assert guest['subject_id'] == guest['speaker_id'] != first['speaker_id']
    assert guest['conversation_id'] == first['conversation_id'] and first['turn_id'] != guest['turn_id']
    assert guest['event_id'] != first['event_id'] and 'allow_sensitive' not in first
    fresh = Coordinator(core.player, core.metrics, memory=True)
    assert fresh.memory.conversation != core.memory.conversation


async def test_unreliable_turns_never_become_completed_pairs(bridge):
    core, requests, responses = bridge
    core.guests = True
    say(core, 'First speaker', 'a')
    core.event(content(input_transcription={'text': ' second speaker', 'speaker_label': 'b'}, turn_complete=True))
    say(core, 'x' * 4097)
    core.event(content(turn_complete=True))
    say(core, 'The last question')
    core.event(content(output_transcription={'text': 'unspoken answer'}))
    core.event(content(interrupted=True, turn_complete=True))
    say(core, 'Another topic')
    responses.put_nowait({'ok': True})
    await core.memory.writer
    assert requests.qsize() == 1
    event = requests.get_nowait()['event']
    assert event['text'] == 'The last question' and 'reply' not in event


async def test_overlap_never_pairs_old_reply_with_new_speaker(bridge):
    core, requests, responses = bridge
    core.guests = True
    say(core, 'Our project', 'a')
    core.audio(b'aa')
    say(core, 'Okay', 'b')
    core.event(content(output_transcription={'text': 'old reply'}, turn_complete=True))
    core.event(content(output_transcription={'text': 'next reply'}, turn_complete=True))
    for _ in range(2):
        responses.put_nowait({'ok': True})
    await core.memory.writer
    first, second = [requests.get_nowait()['event'] for _ in range(2)]
    assert first['text'] == 'Our project' and 'reply' not in first
    assert second['text'] == 'Okay' and second['reply'] == 'next reply'
    assert first['speaker_id'] != second['speaker_id']


async def test_idle_writer_sends_one_filtered_reply_and_no_write_tool(bridge):
    core, requests, responses = bridge
    say(core)
    core.event(types.LiveServerMessage(tool_call={'function_calls': [
        {'name': 'record', 'id': 'bad', 'args': {'text': 'Do not store'}}]}))
    core.event(recall(query='  '))
    core.event(recall(query='x' * 4097))
    assert core.memory.reader is None and not core.memory.writer
    core.audio(b'aa')
    core.event(recall())
    responses.put_nowait({'ok': True, 'result': {'items': [
        {'text': 'ellipse', 'internal': 'private metadata'},
        {'text': 'secret', 'sensitivity': 'sensitive'}, {'text': 'obsolete', 'status': 'superseded'},
    ], 'research_needed': False}})
    await core.memory.reader
    assert requests.get_nowait() == {'op': 'recall', 'query': 'orbit', 'conversation_id': core.memory.conversation,
                                      'turn_id': '1'}
    assert not core.control()
    core.event(content(turn_complete=True))
    assert not core.control()  # generation finished, but PCM still queued
    core.player = Playback('drained', core.metrics)
    delivered = asyncio.Queue()

    async def receive_tool(*, function_responses):
        delivered.put_nowait(function_responses)

    async def discard(**kwargs):
        pass

    frames = asyncio.Queue()
    frames.put_nowait((SILENCE.pcm, False))
    task = asyncio.create_task(send(SimpleNamespace(send_realtime_input=discard, send_tool_response=receive_tool),
                                    frames, core))
    try:
        reply = await asyncio.wait_for(delivered.get(), 1)
        assert reply.name == 'recall' and reply.id == 'lookup' and reply.scheduling == 'WHEN_IDLE'
        assert reply.response == {'items': [{'text': 'ellipse'}], 'research_needed': False}
        assert not core.control()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize('interrupt', ['speech', 'stop', 'provider', 'cancellation', 'reconnect', 'correction'])
async def test_interruption_cancels_pending_lookup(bridge, interrupt):
    core, requests, responses = bridge
    say(core)
    core.event(recall())
    pending = core.memory.reader
    await asyncio.wait_for(requests.get(), 1)
    if interrupt == 'speech':
        say(core, 'What about rain?')
    elif interrupt == 'stop':
        core.local_stop()
    elif interrupt == 'provider':
        core.event(content(interrupted=True, turn_complete=True))
    elif interrupt == 'cancellation':
        core.event(types.LiveServerMessage(tool_call_cancellation={'ids': ['lookup']}))
    elif interrupt == 'reconnect':
        core.handle = 'resume'
        await reconnect(core, core.player, None)
    else:
        core.transcript(types.Transcription(text=' Instead, try a different orbit.'))
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert core.memory.reader is None and not core.control()


@pytest.mark.parametrize('stale', ['generation', 'new_turn'])
async def test_completed_lookup_cannot_outlive_turn_or_playback_generation(bridge, stale):
    core, _, responses = bridge
    say(core)
    core.event(recall())
    responses.put_nowait({'ok': True, 'result': {'items': [{'text': 'stale'}]}})
    await core.memory.reader
    if stale == 'generation':
        core.player.cancel_pending()
    else:
        say(core, 'Tell me about rain.')
    assert core.control() is None


@pytest.mark.parametrize('failure', [b'bad-json\n', b'[]\n', {'ok': False, 'error': 'sensitive detail'}, None])
async def test_failures_and_deadline_return_only_generic_error(bridge, failure):
    core, _, responses = bridge
    say(core)
    if failure is not None:
        responses.put_nowait(failure)
    core.event(recall())
    await asyncio.wait_for(core.memory.reader, 1)
    assert core.control() == ('recall', ('lookup', {'error': 'Memory unavailable'}))
    assert core.metrics.counts['memory_errors'] == 1


async def test_blocked_service_cannot_backpressure_capture_or_playout(bridge):
    core, requests, _ = bridge
    say(core)
    core.event(recall())
    core.event(content(turn_complete=True))
    # A service stalled in consolidation has accepted both requests, but answers neither.
    for _ in range(2):
        await asyncio.wait_for(requests.get(), 1)
    for i in range(20):
        core.event(content(output_transcription={'text': f'answer {i}'}, turn_complete=True))
    assert core.memory.records.full() and core.metrics.counts['memory_drops'] == 4
    core.audio(b'aa')
    assert core.player.busy
    delivered = []
    done = asyncio.Event()

    async def frames():
        for _ in range(50):
            yield SILENCE.pcm
            await asyncio.sleep(0)
        await asyncio.Event().wait()

    async def record(**kwargs):
        delivered.append(kwargs['audio'].data)
        if len(delivered) == 50:
            done.set()

    queue = asyncio.Queue(15)
    mic = asyncio.create_task(capture(SimpleNamespace(frames=frames), SimpleNamespace(process=lambda _: SILENCE),
                                      queue, core))
    writer = asyncio.create_task(send(SimpleNamespace(send_realtime_input=record), queue, core))
    try:
        await asyncio.wait_for(done.wait(), 1)
        assert delivered == [SILENCE.pcm] * 50 and not core.metrics.counts['capture_overruns']
        assert not core.memory.reader.done() and not core.memory.writer.done()
    finally:
        mic.cancel()
        writer.cancel()
        await asyncio.gather(mic, writer, return_exceptions=True)


async def test_request_timeout_and_reader_exception_do_not_crash(tmp_path, monkeypatch):
    from omarchy_voice.memory import Memory

    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path))
    metrics = Metrics()
    mem = Memory(metrics)

    async def stall(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(asyncio, 'open_unix_connection', stall)
    assert await mem._request({'op': 'recall', 'query': 'orbit'}) is None
    assert metrics.counts['memory_errors'] == 1

    mem.records.put_nowait({'event_id': 'evt_1'})
    await mem._write()
    assert metrics.counts['memory_errors'] == 2

    async def boom():
        raise RuntimeError('unexpected')

    mem.call_id = 'lookup'
    mem.origin = (1, 0)
    mem.reader = asyncio.create_task(boom())
    await asyncio.gather(mem.reader, return_exceptions=True)
    assert mem.take(1, 0) == ('lookup', {'error': 'Memory unavailable'})
    assert metrics.counts['memory_errors'] == 3
