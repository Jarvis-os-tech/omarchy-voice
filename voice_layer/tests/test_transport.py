import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from google.genai import types
from google.genai.errors import APIError

from omarchy_voice.coordinator import Coordinator
from omarchy_voice.metrics import Metrics
from omarchy_voice.playback import Playback
from omarchy_voice.providers import Groq, live_config, receive, send
from omarchy_voice.runtime import capture, retryable
from omarchy_voice.speech import Frame


def test_live_config_selects_native_audio_and_allows_overlapping_speech():
    cfg = live_config('Aoede', 'resume', True)
    assert cfg.session_resumption.handle == 'resume'
    assert cfg.realtime_input_config.activity_handling == 'START_OF_ACTIVITY_INTERRUPTS'
    assert cfg.realtime_input_config.automatic_activity_detection.disabled is not True
    assert cfg.response_modalities == ['AUDIO']
    assert cfg.speech_config.language_code is None
    assert cfg.proactivity.proactive_audio is True
    assert 'diarization' not in cfg.input_audio_transcription.model_dump(exclude_none=True)
    assert 'Amma' in cfg.input_audio_transcription.custom_vocabulary
    assert cfg.tools[0].function_declarations[0].behavior == 'NON_BLOCKING'
    assert not live_config('Aoede', None, False).tools



async def test_groq_returns_only_answer_notes_for_current_question():
    def handle(request):
        assert request.headers['Authorization'] == 'Bearer test-token'
        messages = json.loads(request.content)['messages']
        assert [m['content'] for m in messages if m['role'] == 'user'] == ['Compare tides.']
        return httpx.Response(200, json={'choices': [{'message': {
            'content': 'Spring tides have a larger range.', 'reasoning': 'not spoken',
        }}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        ask = Groq(client, ('test-token',), Metrics())
        assert await ask('Compare tides.') == {'output': 'Spring tides have a larger range.'}

@pytest.mark.parametrize('status', [401, 403, 429, 503])
async def test_groq_error_and_cooldown(status):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(status, headers={'retry-after': '5'}, text='sensitive error')

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        ask = Groq(client, ('private',), Metrics())
        for _ in range(2):
            result = await ask('Question')
            assert 'error' in result and 'sensitive' not in str(result)
    assert len(requests) == (1 if status in (401, 403, 429) else 2)
    assert not retryable(APIError(429, 'quota'))
    assert retryable(APIError(503, 'unavailable'))


def test_groq_retry_delay_parses_and_caps():
    from omarchy_voice.providers import _retry_delay

    assert _retry_delay('2.5') == 2.5
    assert _retry_delay('0') == 1.0
    assert _retry_delay('99999') == 300.0
    assert _retry_delay('not-a-date') == 60.0


async def test_disconnect_and_microphone_overrun_end_the_scope():
    async def empty():
        for message in ():
            yield message

    async def frames():
        yield bytes(640)
        yield bytes(640)

    metrics = Metrics()
    c = Coordinator(Playback('unused', metrics), metrics)
    with pytest.raises(ConnectionError):
        await receive(SimpleNamespace(receive=empty), c)
    speech = SimpleNamespace(process=lambda pcm: Frame(pcm, False, 0))
    with pytest.raises(RuntimeError, match='Microphone'):
        await capture(SimpleNamespace(frames=empty), speech, asyncio.Queue(1), c)
    with pytest.raises(ConnectionError):
        await capture(SimpleNamespace(frames=frames), speech, asyncio.Queue(1), c)
    assert metrics.counts['capture_overruns'] == 1


async def test_send_streams_mic_even_during_playback_and_stops_on_cancel():
    received = []
    sent = asyncio.Event()

    async def record(**kwargs):
        received.append(kwargs)
        if 'audio_stream_end' in kwargs:
            sent.set()

    metrics = Metrics()
    c = Coordinator(Playback('unused', metrics), metrics)
    c.audio(b'aa')
    queue = asyncio.Queue(2)
    queue.put_nowait((bytes(640), True))
    task = asyncio.create_task(send(SimpleNamespace(send_realtime_input=record), queue, c))
    await asyncio.wait_for(sent.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await c.close()
    queue.put_nowait((bytes(640), False))
    assert received == [{'audio': types.Blob(data=bytes(640), mime_type='audio/pcm;rate=16000')}, {'audio_stream_end': True}]
    assert not c.player.busy


async def test_standby_drops_queued_microphone_audio():
    from omarchy_voice.coordinator import StandbyRequested

    metrics = Metrics()
    core = Coordinator(Playback('unused', metrics), metrics)
    queue = asyncio.Queue()
    queue.put_nowait((bytes(640), True))
    with pytest.raises(StandbyRequested):
        core.request_standby()
    await asyncio.wait_for(send(SimpleNamespace(), queue, core), 1)
    assert not metrics.counts.get('tx_pcm_bytes')


async def test_resume_uses_new_player_and_keeps_only_valid_pending_work():
    from omarchy_voice.runtime import reconnect

    metrics = Metrics()
    core = Coordinator(Playback('old', metrics), metrics)
    core.topic = 'eclipses'
    core.handle = 'valid'
    core.job = asyncio.create_task(asyncio.sleep(0, result={'output': 'answer'}))
    core.call_id = 'valid-call'
    core.audio(b'ab')
    await core.job
    player = Playback('new', metrics)
    resumed = await reconnect(core, player, None)
    assert resumed.topic == 'eclipses' and not resumed.player.busy
    assert resumed.control() == ('result', ('valid-call', {'output': 'answer'}))
    assert resumed.control() is None
    resumed.frame(Frame(bytes(640), True, .1), 3)
    resumed.job = asyncio.create_task(asyncio.sleep(0, result={'output': 'wrong'}))
    job = resumed.job
    resumed = await reconnect(resumed, Playback('next', metrics), None)
    await asyncio.gather(job, return_exceptions=True)
    assert job.cancelled() and resumed.control() is None


async def test_fresh_connection_discards_old_call_without_replaying_audio():
    from omarchy_voice.runtime import reconnect

    metrics = Metrics()
    core = Coordinator(Playback('old', metrics), metrics)
    core.topic = 'eclipses'
    core.job = asyncio.create_task(asyncio.sleep(0, result={'output': 'stale'}))
    core.call_id = 'old'
    await core.job
    history = []

    async def seed(**kwargs):
        history.append(kwargs)

    new = await reconnect(core, Playback('new', metrics), SimpleNamespace(send_client_content=seed))
    assert not new.player.busy and new.control() is None
    assert len(history) == 1 and not history[0]['turn_complete']
    assert 'eclipses' in history[0]['turns']['parts'][0]['text']


async def test_delayed_local_stop_does_not_cut_the_following_answer():
    from omarchy_voice.runtime import listen_for_stop
    from time import monotonic

    metrics = Metrics()
    core = Coordinator(Playback('test', metrics), metrics)
    core.audio(b'aa')
    queue = asyncio.Queue()
    queue.put_nowait((core.response, monotonic(), bytes(640)))
    started = asyncio.Event()
    from threading import Event
    release = Event()
    finished = asyncio.Event()
    loop = asyncio.get_running_loop()

    def detect(pcm):
        loop.call_soon_threadsafe(started.set)
        release.wait(1)
        loop.call_soon_threadsafe(finished.set)
        return True

    monitor = asyncio.create_task(listen_for_stop(SimpleNamespace(reset=lambda: None, process=detect), queue, core))
    try:
        await asyncio.wait_for(started.wait(), 1)
        core.player.cancel_pending()
        core.generating = False
        core.audio(b'bb')
        release.set()
        await asyncio.wait_for(finished.wait(), 1)
        await asyncio.sleep(0)
        assert core.player.busy and not core.quiet
    finally:
        release.set()
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)


@pytest.mark.parametrize(('similarity', 'energy', 'guests', 'text', 'reject'), [
    (.15, .01, False, '', True),
    (.15, .09, False, '', True),
    (.15, .01, True, '', False),
    (.15, .01, False, 'Oh-mah, listen', True),
    (.15, .01, False, 'ఓమా', True),
    (.15, .01, False, 'aroma', True),
    (.48, .01, False, '', True),
    (.48, .09, False, '', False),
    (.48, .01, False, 'Oh-mah, listen', False),
    (.48, .01, False, 'ఓమా', False),
    (.48, .01, False, 'aroma', True),
])
async def test_speaker_isolation_filters_strong_and_borderline_dissimilar_speech(similarity, energy, guests, text, reject):
    from omarchy_voice.runtime import focus_speaker

    metrics = Metrics()
    core = Coordinator(Playback('unused', metrics), metrics)
    core.guests = guests
    core.frame(Frame(bytes(640), True, energy), 1)
    core.user.text = text
    comparisons = asyncio.Queue()
    comparisons.put_nowait((core.user, b'pcm', True))
    compared = asyncio.Event()

    async def next_window():
        if comparisons.empty():
            compared.set()
        return await comparisons.get()

    detector = SimpleNamespace(process=lambda *_: ('let me think', similarity))
    worker = asyncio.create_task(focus_speaker(detector, SimpleNamespace(get=next_window), core))
    try:
        await asyncio.wait_for(compared.wait(), 1)
        assert core.user.background is reject
        assert core.frame(Frame(bytes(640), False, 0), 3) == (bool(text) and not reject)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


async def test_preroll_gate_drops_short_background_turn_and_flushes_primary():
    metrics = Metrics()
    core = Coordinator(Playback('unused', metrics), metrics)
    queue = asyncio.Queue(15)
    comparisons = asyncio.Queue(8)
    focus = SimpleNamespace(reference=object())
    speech = SimpleNamespace(process=lambda pcm: Frame(pcm, True, 0.05, 0.9))
    frames_sent = [b'\x01\x00' * 320 for _ in range(10)]

    class FakeAudio:
        async def frames(self):
            for idx, chunk in enumerate(frames_sent):
                yield chunk
                if idx == 4:
                    await asyncio.sleep(0)
            raise RuntimeError('done')

    # Case 1: unverified turn rejected by focus_speaker before release drops all pre-roll audio.
    async def run_reject():
        task = asyncio.create_task(capture(FakeAudio(), speech, queue, core, comparisons=comparisons, focus=focus))
        user, pcm, _ = await asyncio.wait_for(comparisons.get(), 1)
        core.mark_background(user)
        with pytest.raises(RuntimeError, match='done'):
            await task

    await run_reject()
    while not queue.empty():
        pcm, ep = queue.get_nowait()
        assert pcm == bytes(640) and ep is False

    # Case 2: verified primary turn flushes held pre-roll frames cleanly.
    core2 = Coordinator(Playback('unused', metrics), metrics)
    queue2 = asyncio.Queue(15)
    comparisons2 = asyncio.Queue(8)

    task2 = asyncio.create_task(capture(FakeAudio(), speech, queue2, core2, comparisons=comparisons2, focus=focus))
    user2, _, _ = await asyncio.wait_for(comparisons2.get(), 1)
    user2.verified = True
    with pytest.raises(RuntimeError, match='done'):
        await task2
    flushed = []
    while not queue2.empty():
        flushed.append(queue2.get_nowait()[0])
    assert b''.join(flushed) == b''.join(frames_sent)


async def test_slow_speaker_worker_gets_one_complete_sample_not_repeated_finalizations():
    metrics = Metrics()
    core = Coordinator(Playback('unused', metrics), metrics)
    comparisons = asyncio.Queue(3)
    audio = asyncio.Queue()
    chunks = [bytes([i]) * 640 for i in range(220)]

    async def frames():
        for chunk in chunks:
            yield chunk
        yield bytes(640)

    speech = SimpleNamespace(process=lambda pcm: Frame(pcm, True, .08))
    with pytest.raises(RuntimeError, match='Microphone disconnected'):
        await capture(SimpleNamespace(frames=frames), speech, audio, core, comparisons=comparisons)
    work = [comparisons.get_nowait() for _ in range(comparisons.qsize())]
    assert b''.join(data for _, data, _ in work) == b''.join(chunks[:150])
    assert [done for _, _, done in work].count(True) == 1 and work[-1][2]
    assert b''.join(audio.get_nowait()[0] for _ in range(audio.qsize())) == b''.join(chunks) + bytes(640)


@pytest.mark.parametrize('overlap,labels,expected', [
    (False, {'owner'}, True), (True, {'owner'}, False), (False, {'owner', 'other'}, False),
])
async def test_focus_only_enrolls_clean_complete_turns(overlap, labels, expected):
    from omarchy_voice.runtime import focus_speaker

    metrics = Metrics()
    core = Coordinator(Playback('unused', metrics), metrics)
    if overlap:
        core.audio(b'aa')
    for i in range(55):
        core.frame(Frame(bytes(640), True, .05), 1 + i * .02)
    core.user.speaker_labels = labels
    pcm = b'ab' * 17600
    calls = []
    detector = SimpleNamespace(reference=None, process=lambda *_: ('', None), _voiced_pcm=pcm,
                               enroll=lambda data, force: calls.append((data, force)))
    comparisons = asyncio.Queue()
    comparisons.put_nowait((core.user, pcm, False))
    comparisons.put_nowait((core.user, b'', True))

    async def window():
        if comparisons.empty():
            raise EOFError
        return comparisons.get_nowait()

    with pytest.raises(EOFError):
        await focus_speaker(detector, SimpleNamespace(get=window), core)
    assert calls == ([(pcm, False)] if expected else [])


async def test_quiet_speech_gets_a_silent_pacing_cue_before_endpoint():
    metrics = Metrics()
    core = Coordinator(Playback('unused', metrics), metrics)
    for i in range(30):
        core.frame(Frame(bytes(640), True, .009), 1 + i * .02)
    assert core.frame(Frame(bytes(640), False, 0), 2)
    queue = asyncio.Queue()
    queue.put_nowait((bytes(640), True))
    messages = []
    done = asyncio.Event()

    async def record(**kwargs):
        messages.append(kwargs)
        if 'audio_stream_end' in kwargs:
            done.set()

    session = SimpleNamespace(send_client_content=record, send_realtime_input=record)
    task = asyncio.create_task(send(session, queue, core))
    try:
        await asyncio.wait_for(done.wait(), 1)
        assert len(messages) == 3 and messages[1]['turn_complete'] is False
        assert 'softer' in messages[1]['turns']['parts'][0]['text']
        assert messages[-1] == {'audio_stream_end': True}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _question(monkeypatch, text='Why is the sky blue?', **options):
    clock = [10.0]
    monkeypatch.setattr('omarchy_voice.coordinator.monotonic', lambda: clock[0])
    metrics = Metrics()
    core = Coordinator(Playback('unused', metrics), metrics, **options)
    core.frame(Frame(bytes(640), True, .08), 9)
    core.transcript(types.Transcription(text=text, finished=True))
    core.frame(Frame(bytes(640), False, 0), 10)
    return core, clock


async def test_watchdog_prompts_once_then_reconnects_without_repeating_action(monkeypatch):
    from omarchy_voice.runtime import reconnect

    core, clock = _question(monkeypatch, 'Open ChatGPT', control=True)
    core.handle = 'silent-session'
    assert core.control() is None
    clock[0] += 6
    kind, cue = core.control()
    assert kind == 'text' and 'Do not call tools' in cue
    core.event(types.LiveServerMessage(tool_call={'function_calls': [
        {'id': 'late', 'name': 'os_control', 'args': {'capability': 'app.launch', 'target': 'ChatGPT'}},
    ]}))
    assert core.desktop.task is None and core.control() is None
    clock[0] += 15
    with pytest.raises(ConnectionError, match='reply'):
        core.control()
    assert core.handle is None
    fresh = await reconnect(core, Playback('unused', core.metrics), SimpleNamespace())
    cue = fresh.control()
    assert cue[0] == 'text' and 'repeat' in cue[1] and 'ChatGPT' not in cue[1]
    assert fresh.control() is None and fresh.user is None


def test_watchdog_ends_after_audio_and_does_not_recover_twice(monkeypatch):
    core, clock = _question(monkeypatch)
    core.event(types.LiveServerMessage(server_content={'turn_complete': True}))
    clock[0] += 4
    assert core.control()[0] == 'text'
    core.audio(b'aa')
    core.event(types.LiveServerMessage(server_content={'turn_complete': True}))
    core.player.cancel_pending()
    clock[0] += 60
    assert core.control() is None


@pytest.mark.parametrize('text', ['Wait', 'Stop', 'Okay', 'Let me think', 'Mom, are you there?',
                                  'What if', '', 'I was talking to my friend.'])
def test_watchdog_respects_intentional_silence(monkeypatch, text):
    core, clock = _question(monkeypatch, text)
    clock[0] += 60
    assert core.control() is None


async def test_watchdog_waits_for_tools_and_cancels_on_background(monkeypatch):
    core, clock = _question(monkeypatch)
    core.job = asyncio.create_task(asyncio.sleep(0, result={'output': 'scattering'}))
    core.call_id = 'job'
    clock[0] += 60
    assert core.control() is None
    await core.job
    assert core.control()[0] == 'result'
    assert core.control() is None
    clock[0] += 4
    assert core.control()[0] == 'text'
    core.mark_background()
    clock[0] += 60
    assert core.control() is None


def test_watchdog_does_not_cut_playing_audio_but_detects_stalled_stream(monkeypatch):
    core, clock = _question(monkeypatch)
    core.audio(b'aa')
    for _ in range(5):
        clock[0] += 10
        core.audio(b'ab')
        assert core.control() is None
    clock[0] += 36
    with pytest.raises(ConnectionError, match='reply'):
        core.control()


def test_watchdog_stuck_interruption_expires_without_playing_old_audio(monkeypatch):
    core, clock = _question(monkeypatch)
    core.audio(b'aa')
    core.frame(Frame(bytes(640), True, .1), 11)
    core.transcript(types.Transcription(text='What time is it?'))
    core.frame(Frame(bytes(640), False, 0), 12)
    assert core.control()[0] == 'text' and core.fenced and not core.player.busy
    clock[0] += 6
    with pytest.raises(ConnectionError, match='reply'):
        core.control()


async def test_watchdog_real_writer_recovers_silent_first_turn_then_stops_on_answer(monkeypatch):
    core, clock = _question(monkeypatch)
    cues = []

    async def frames():
        clock[0] += 3
        yield bytes(640), False
        clock[0] += 4
        yield bytes(640), False
        core.event(types.LiveServerMessage(server_content={
            'model_turn': {'parts': [{'inline_data': {'mime_type': 'audio/pcm', 'data': b'ab'}}]},
            'turn_complete': True,
        }))
        clock[0] += 40
        yield bytes(640), False

    async def discard(**kw):
        pass

    async def reply(**kw):
        cues.append(kw)

    session = SimpleNamespace(send_realtime_input=discard, send_client_content=reply)
    with pytest.raises(StopAsyncIteration):
        await send(session, SimpleNamespace(get=frames().__anext__), core)
    assert core.player.busy and len(cues) == 1 and cues[0]['turn_complete']
