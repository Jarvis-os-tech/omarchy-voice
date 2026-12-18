"""A conversation owns its context; each connection owns fresh audio and queues."""
import asyncio
from collections import deque
from contextlib import AsyncExitStack
import os
from time import monotonic

from google import genai
from google.genai.errors import APIError
import httpx
from websockets.exceptions import WebSocketException

from .audio import Audio
from .coordinator import Coordinator, StandbyRequested
from .persona import greeting
from .skills import Skills
from .local import SpeakerFocus, StandbyDetector, StopDetector, WakeDetector
from .providers import Groq, MODEL, live_config, receive, send
from .speech import Speech

_SILENCE = bytes(640)


async def capture(audio, speech, queue, coordinator, monitor=None, comparisons=None, standby=None,
                  focus=None):
    sampled = None
    sample = bytearray()
    voiced_frames = 0
    focus_done = False
    total_frames = 0
    onset_pad = deque(maxlen=2)
    preroll = []
    preroll_endpoint = False

    def _flush_preroll():
        nonlocal preroll_endpoint
        if not preroll:
            return
        if queue.full():
            coordinator.metrics.count('capture_overruns')
            raise ConnectionError('Audio transport stalled')
        queue.put_nowait((b''.join(preroll), preroll_endpoint))
        preroll.clear()
        preroll_endpoint = False

    async for pcm in audio.frames():
        now = monotonic()
        frame = speech.process(pcm)
        coordinator.metrics.observe('preprocess_ms', (monotonic() - now) * 1000)
        endpoint = coordinator.frame(frame, now)
        user = coordinator.user
        if user is not sampled:
            if sampled is not None and preroll and not sampled.background:
                _flush_preroll()
            else:
                preroll.clear()
                preroll_endpoint = False
            sampled = user
            voiced_frames = 0
            focus_done = False
            total_frames = 0
            sample.clear()
        if comparisons is not None and user and not focus_done and not user.background and not coordinator.guests:
            if frame.voiced:
                if not voiced_frames:
                    voiced_frames = len(onset_pad)
                    for pad_pcm in onset_pad:
                        sample.extend(pad_pcm)
                    onset_pad.clear()
                voiced_frames += 1
                sample.extend(frame.pcm)
            elif voiced_frames == 0:
                onset_pad.append(frame.pcm)
            finish = endpoint or voiced_frames == 150
            if (frame.voiced and voiced_frames % 5 == 0) or (endpoint and voiced_frames):
                # Catch up in one decode without dropping the beginning or mixing speakers.
                if comparisons.full():
                    chunks = []
                    while not comparisons.empty():
                        owner, block, _ = comparisons.get_nowait()
                        if owner is user:
                            chunks.append(block)
                    chunks.append(sample)
                    block = b''.join(chunks)
                    coordinator.metrics.count('focus_coalesced')
                else:
                    block = bytes(sample)
                comparisons.put_nowait((user, block, finish))
                focus_done = finish
                sample.clear()
        if queue.full():
            # Don't replay a backlog after a network stall, or lose an endpoint.
            coordinator.metrics.count('capture_overruns')
            raise ConnectionError('Audio transport stalled')
        background = bool(user and (user.background or user.other_addressee))
        gate_active = (user is not None and focus is not None
                       and getattr(focus, 'reference', None) is not None and not coordinator.guests)
        if user:
            user.focus_pending = gate_active and not user.verified and not background
        if background:
            preroll.clear()
            preroll_endpoint = False
            payload = _SILENCE
            queue.put_nowait((_SILENCE, False))
        elif gate_active and not user.verified:
            total_frames += 1
            preroll.append(frame.pcm)
            preroll_endpoint = preroll_endpoint or endpoint
            payload = frame.pcm
            if voiced_frames >= 38 or total_frames >= 55:
                user.verified = True
                user.focus_pending = False
                _flush_preroll()
        else:
            if preroll:
                _flush_preroll()
            payload = frame.pcm
            queue.put_nowait((frame.pcm, endpoint))
        if standby is not None:
            if standby.full():
                while not standby.empty():
                    standby.get_nowait()
                coordinator.metrics.count('standby_overruns')
            standby.put_nowait(payload)
        if background:
            continue
        if monitor is not None and coordinator.player.busy:
            if monitor.full():
                # Keyword spotting must never delay or disconnect the main uplink.
                while not monitor.empty():
                    monitor.get_nowait()
                coordinator.metrics.count('detector_overruns')
            monitor.put_nowait((coordinator.response, now, frame.pcm))
    raise RuntimeError('Microphone disconnected')


async def focus_speaker(detector, comparisons, core):
    previous = None
    while True:
        user, pcm, finish = await comparisons.get()
        if user is not core.user or user.background or core.guests:
            continue
        hint, similarity = await asyncio.to_thread(detector.process, pcm, user is not previous, finish)
        previous = user
        if user is core.user and hint:
            user.hint = hint
        if user is not core.user or user.background or core.guests:
            continue
        if (finish and user.voiced >= 40 and not user.overlap and not user.other_addressee
                and len(user.speaker_labels) <= 1 and (user.re_enroll or detector.reference is None
                                                      or (similarity is not None and similarity >= .65))):
            enrolled = await asyncio.to_thread(detector.enroll, detector._voiced_pcm, force=user.re_enroll)
            if enrolled and user.re_enroll:
                user.verified = True
                continue
        if similarity is None:
            continue
        strong_mismatch = similarity < .42
        borderline_mismatch = not strong_mismatch and similarity < 0.58
        if ((strong_mismatch and not user.local_oma)
                or (borderline_mismatch and user.peak < core.energy * .80 and not user.addressed)):
            core.mark_background(user)
            core.metrics.count('side_speech')
        else:
            user.verified = True


async def listen_for_stop(detector, monitor, coordinator, focus=None):
    previous = None
    last = 0
    burst = deque(maxlen=25)
    while True:
        response, when, pcm = await monitor.get()
        if response != coordinator.response or not coordinator.player.busy:
            continue
        if previous != response or when - last > .10:
            await asyncio.to_thread(detector.reset)
            burst.clear()
        previous, last = response, when
        burst.append(pcm)
        if await asyncio.to_thread(detector.process, pcm):
            if (focus is not None and getattr(focus, 'reference', None) is not None
                    and not coordinator.guests and hasattr(focus, 'veto_short')):
                peak = coordinator.user.peak if coordinator.user else coordinator.energy
                if await asyncio.to_thread(focus.veto_short, b''.join(burst), peak, coordinator.energy, mode='stop'):
                    coordinator.metrics.count('stop_vetoes')
                    previous = None
                    burst.clear()
                    continue
            # A result from a canceled answer must not silence the next one.
            if response == coordinator.response and coordinator.player.busy:
                coordinator.local_stop()
                coordinator.metrics.count('local_stops')
                coordinator.metrics.observe('detector_frame_ms', (monotonic() - when) * 1000)
            previous = None
            burst.clear()


async def listen_for_standby(detector, queue, coordinator, focus=None):
    burst = deque(maxlen=60)
    while True:
        pcm = await queue.get()
        burst.append(pcm)
        if await asyncio.to_thread(detector.process, pcm):
            if (focus is not None and getattr(focus, 'reference', None) is not None
                    and not coordinator.guests and hasattr(focus, 'veto_short')):
                peak = coordinator.user.peak if coordinator.user else coordinator.energy
                if await asyncio.to_thread(focus.veto_short, b''.join(burst), peak, coordinator.energy, mode='standby'):
                    coordinator.metrics.count('standby_vetoes')
                    burst.clear()
                    continue
            coordinator.request_standby()


async def standby(args, metrics):
    detector = await asyncio.to_thread(WakeDetector)
    ring = deque(maxlen=125)
    async with Audio(args.source, args.sink, metrics) as audio:
        args.on_state('wake')
        print('MIC LOCAL · Say “hello OMA”, “hey OMA”, or “wake up OMA”. No upload.', flush=True)
        # Discard 100 ms of playback tail before arming the wake recognizer.
        arming_frames = 5
        async for pcm in audio.frames():
            if arming_frames:
                arming_frames -= 1
                continue
            ring.append(pcm)
            if await asyncio.to_thread(detector.process, pcm):
                args.wake_pcm = b''.join(ring)
                metrics.count('wake_matches')
                return
    raise RuntimeError('Wake microphone disconnected')


async def conversation(session, audio, coordinator, args, detector, focus, standby_detector=None):
    queue = asyncio.Queue(maxsize=15)
    speech = await asyncio.to_thread(Speech, audio.player.reference)
    args.on_state('live')
    print('MIC LIVE · Gemini is listening. Disable to disconnect.', flush=True)
    standby_triggered = False
    try:
        async with asyncio.TaskGroup() as group:
            comparisons = None
            if focus is not None:
                comparisons = asyncio.Queue(maxsize=6)
                group.create_task(focus_speaker(focus, comparisons, coordinator))
            monitor = None
            if detector is not None:
                monitor = asyncio.Queue(maxsize=10)
                group.create_task(listen_for_stop(detector, monitor, coordinator, focus))
            standby_queue = None
            if standby_detector is not None:
                standby_queue = asyncio.Queue(maxsize=10)
                group.create_task(listen_for_standby(standby_detector, standby_queue, coordinator, focus))
            group.create_task(capture(
                audio, speech, queue, coordinator, monitor, comparisons, standby_queue, focus,
            ))
            group.create_task(send(session, queue, coordinator))
            group.create_task(receive(session, coordinator))
    except* StandbyRequested:
        standby_triggered = True
    return standby_triggered


def failures(error):
    if isinstance(error, BaseExceptionGroup):
        for child in error.exceptions:
            yield from failures(child)
    else:
        yield error


def _key_rejected(error):
    if isinstance(error, APIError):
        code, reason = error.code, str(error.details)
    elif isinstance(error, WebSocketException):
        close = getattr(error, 'rcvd', None)
        code = close.code if close else getattr(getattr(error, 'response', None), 'status_code', None)
        reason = close.reason if close else ''
    else:
        return False
    if code in (401, 429):
        return True
    reason = reason.casefold()
    return any(marker in reason for marker in (
        'api key not valid', 'invalid api key', 'api_key_invalid', 'api key expired',
        'api key was reported as leaked', 'quota exceeded', 'exceeded your current quota',
        'rate limit', 'resource_exhausted', 'resource exhausted', 'too many requests'))


def retryable(error):
    if isinstance(error, APIError):
        return error.code in (500, 502, 503, 504, 1000, 1001, 1006, 1011, 1012, 1013)
    if isinstance(error, WebSocketException):
        if getattr(error, 'rcvd', None) and error.rcvd.code in (1007, 1008):
            return False
        return getattr(getattr(error, 'response', None), 'status_code', 500) >= 500
    return isinstance(error, (ConnectionError, TimeoutError))


async def reconnect(core, player, session):
    # Never carry half a phrase or a queue of audio across a socket boundary.
    if not core.handle:
        await core.close()
        fresh = Coordinator(player, core.metrics, core.reason, memory=bool(core.memory), control=core.desktop_control)
        if core.desktop and fresh.desktop:
            fresh.desktop.seen = core.desktop.seen
        if core.reply_timed_out:
            fresh.directive = ('Briefly say the connection stalled and ask the user to repeat. '
                               'Do not call tools, repeat an action or claim a result.')
        elif core.topic and not core.quiet and not core.talking:
            fresh.topic = core.topic
            await session.send_client_content(turns={'role': 'user', 'parts': [{'text':
                'Previous conversation topic only. Do not answer or resume until asked: ' + core.topic}]},
                turn_complete=False)
        return fresh
    if core.desktop:
        core.desktop.cancel()
    if core.talking or (core.user and core.user.interim):
        # A correction may have been cut off. Do not deliver an obsolete result.
        core.cancel_job()
        core.directive = None
    core.rejected.clear()
    if core.memory:
        core.memory.reset()
    core.player = player
    core.generating = core.fenced = False
    core.continuing = core.continue_ack = False
    core.user = core.ended_at = core.interruption = None
    core.reply_progress = None
    return core


def _prepare_listeners(wake_pcm):
    # Load the shared Vosk model once, off the event loop, during the Live handshake.
    try:
        detector = StopDetector()
    except FileNotFoundError:
        detector = None
        print('Local stop model missing · using Gemini transcription.', flush=True)
    try:
        focus = SpeakerFocus()
    except FileNotFoundError:
        focus = None
        print('Speaker model missing · using provider cues only.', flush=True)
    if focus is not None and wake_pcm:
        focus.enroll(wake_pcm, force=True)
    try:
        standby_detector = StandbyDetector()
    except FileNotFoundError:
        standby_detector = None
        print('Local standby model missing · using Gemini transcription.', flush=True)
    return detector, focus, standby_detector


async def active(args, metrics, gemini_keys, groq_keys, greet=True):
    args.on_state('connecting')
    wake_pcm = getattr(args, 'wake_pcm', None) if not greet else None
    args.wake_pcm = None
    core = None
    retries = 0
    memory = os.getenv('OMA_VOICE_MEMORY') == '1'
    control = os.getenv('OMA_VOICE_CONTROL') == '1'
    key_index = 0
    async with httpx.AsyncClient(timeout=20, trust_env=False) as http, AsyncExitStack() as lifetime:
        reason = Groq(http, groq_keys, metrics) if groq_keys else None
        while True:
            start = monotonic()
            print('Connecting · mic off', flush=True)
            handle = core.handle if core else None
            connected = False
            try:
                async with AsyncExitStack() as stack:
                    async with asyncio.timeout(12):
                        client = await stack.enter_async_context(genai.Client(
                            api_key=gemini_keys[key_index], http_options={'api_version': 'v1beta'}).aio)
                        config = live_config(args.voice, handle, bool(reason), memory=memory, control=control)
                        connection = client.live.connect(model=MODEL, config=config)
                        async with asyncio.TaskGroup() as setup:
                            listeners = setup.create_task(asyncio.to_thread(_prepare_listeners, wake_pcm))
                            session = await stack.enter_async_context(connection)
                            if not session.setup_complete:
                                raise RuntimeError('Live setup failed')
                            connected = True
                            metrics.observe('connect_ms', (monotonic() - start) * 1000)
                    detector, focus, standby_detector = listeners.result()
                    if core is None:
                        core = Coordinator(None, metrics, reason, memory=memory, control=control)
                        if memory:
                            print('Memory enabled · transcripts to local service, non-sensitive recall to Gemini.', flush=True)
                        lifetime.push_async_callback(lambda: core.close())
                    else:
                        async with asyncio.timeout(3):
                            core = await reconnect(core, None, session)
                    core.skills = Skills(config, args.memory_state)
                    await core.skills.refresh(core)
                    if greet:
                        greet = False
                        mem_state, desk_state, reason_state = core.skills.current or (None, None, None)
                        core.directive = greeting(memory=mem_state, desktop=desk_state, reason=reason_state)
                        metrics.count('greetings')
                    elif wake_pcm:
                        core.directive = ('Acknowledge the wake phrase in a few words. No introductions, '
                                          'questions or tools. If the user is already speaking, listen instead.')
                        wake_pcm = None
                    print('Opening microphone · ' + ('Groq configured' if reason else 'Gemini only'), flush=True)
                    audio = await stack.enter_async_context(Audio(args.source, args.sink, metrics))
                    core.player = audio.player
                    try:
                        if await conversation(
                            session, audio, core, args, detector, focus, standby_detector
                        ):
                            return 'wake'
                    finally:
                        core.skills.cancel()
                        if core.desktop:
                            core.desktop.cancel()
            except Exception as error:
                if core and core.standby_requested:
                    # Never reconnect or switch keys after a concurrent standby request.
                    if all(retryable(e) or _key_rejected(e) for e in failures(error)):
                        return 'wake'
                    raise
                if all(_key_rejected(e) for e in failures(error)):
                    key_index += 1
                    if key_index == len(gemini_keys):
                        print('Gemini credentials rejected or quota exhausted; no more keys.', flush=True)
                        raise
                    if core:
                        core.handle = None  # Never send a resumption token to another project.
                    retries = 0
                    args.on_state('connecting')
                    metrics.count('gemini_key_switches')
                    print('Gemini credential or quota rejected · switching key, mic off.', flush=True)
                    continue
                if monotonic() - start > 60:
                    retries = 0
                if retries >= 3:
                    raise
                if handle and not connected and all(
                        isinstance(e, APIError) and e.code in (400, 1007) for e in failures(error)):
                    # Retry a rejected resumption token once without replaying old audio.
                    core.handle = None
                elif not all(retryable(e) for e in failures(error)):
                    raise
                args.on_state('connecting')
                metrics.count('reconnects')
                reason_name = type(next(failures(error))).__name__
                print(f'Disconnected ({reason_name}) · mic off. Reconnecting' +
                      (' with context.' if core and core.handle else ' without full context.'), flush=True)
                if retries or not (core and core.reply_timed_out):
                    await asyncio.sleep(2 ** retries)
                retries += 1
