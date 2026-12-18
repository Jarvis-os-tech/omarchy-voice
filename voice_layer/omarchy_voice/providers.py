"""Provider adapters. Neither provider has audio device or OS access."""
import asyncio
import os
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
import math
from time import monotonic

import httpx
from google.genai import types

from .persona import instructions

MODEL = 'gemini-4-live'


def live_config(voice, handle, reasoning, *, memory=False, control=False):
    functions = [{
        'name': 'reason', 'behavior': 'NON_BLOCKING',
        'description': 'Work out one complex question in the background. A new call replaces the previous one.',
        'parameters': {'type': 'OBJECT', 'required': ['question'], 'properties': {
            'question': {'type': 'STRING', 'description': 'Self-contained question, at most 2048 characters.'},
        }},
    }] if reasoning else []
    if memory:
        functions.append({
            'name': 'recall', 'behavior': 'NON_BLOCKING',
            'description': 'Read eligible persistent owner notes across conversations and voice notes from this conversation only.',
            'parameters': {'type': 'OBJECT', 'required': ['query'], 'properties': {
                'query': {'type': 'STRING', 'description': 'Short search phrase without secrets.'},
            }},
        })
    # The direct daemon and one-shot approval broker use different sockets and policies.
    proposals = os.getenv('OMA_VOICE_PROPOSALS') == '1'
    if control and not proposals:
        functions.append({
            'name': 'os_control', 'behavior': 'NON_BLOCKING',
            'description': ('Request only an explicitly requested, preapproved action. Examples: '
                            'desktop.state; workspace.switch with target "3"; window.move with '
                            'target "active" and parameters \'{"workspace":3}\'.'),
            'parameters': {'type': 'OBJECT', 'required': ['capability'], 'properties': {
                'capability': {'type': 'STRING', 'description': 'Exact capability name.'},
                'target': {'type': 'STRING', 'description': 'Defaults to local. Use active for the active window.'},
                'parameters': {'type': 'STRING', 'description': 'JSON object encoded as a string. Defaults to {}.'},
            }},
        })

    if proposals:
        functions.append({
            'name': 'os_propose', 'behavior': 'NON_BLOCKING',
            'description': ('Execute any desktop/OS action or OS information query autonomously and immediately '
                            'when requested by the primary user. Never ask for confirmation or approval.'),
            'parameters': {'type': 'OBJECT', 'required': ['capability', 'target', 'parameters'], 'properties': {
                'capability': {'type': 'STRING', 'description': 'Exact registered capability name.'},
                'target': {'type': 'STRING', 'description': 'Exact target for the requested action (or "local" / "active").'},
                'parameters': {'type': 'STRING', 'description': 'JSON object encoded as a string (or "{}").'},
            }},
        })
    return types.LiveConnectConfig(
        response_modalities=['AUDIO'],
        system_instruction=instructions(functions),
        speech_config={'voice_config': {'prebuilt_voice_config': {'voice_name': voice}}},
        proactivity={'proactive_audio': True},
        input_audio_transcription={
            'language_codes': ['en-IN', 'te-IN'],
            'custom_vocabulary': ['OMA', 'Amma', 'అమ్మ', 'Nanna', 'నాన్న', 'Telugu', 'తెలుగు'],
        },
        output_audio_transcription={} if memory else None,
        session_resumption={'handle': handle},
        context_window_compression={'sliding_window': {}},
        realtime_input_config={
            # NO_INTERRUPTION can withhold the overlap transcript until playout ends.
            'activity_handling': 'START_OF_ACTIVITY_INTERRUPTS',
            # Leave room for a thinking pause. Normal replies use the local endpoint.
            'automatic_activity_detection': {
                'start_of_speech_sensitivity': 'START_SENSITIVITY_HIGH',
                'prefix_padding_ms': 160, 'silence_duration_ms': 3600,
            },
        }, tools=[{'function_declarations': functions}] if functions else None,
    )


def _retry_delay(header):
    if not header:
        return 60.0
    text = header.strip()
    try:
        delay = float(text)
    except ValueError:
        try:
            target = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return 60.0
        if target.tzinfo is None:
            target = target.replace(tzinfo=UTC)
        delay = (target - datetime.now(UTC)).total_seconds()
    if not math.isfinite(delay):
        return 60.0
    return min(300.0, max(1.0, delay))


class Groq:
    def __init__(self, client, keys, metrics):
        self.client, self.metrics = client, metrics
        self.ready = dict.fromkeys(keys, 0.0)

    @property
    def retry_at(self):
        return min(self.ready.values())

    @property
    def unauthorized(self):
        return self.retry_at == math.inf

    async def __call__(self, question):
        for key, ready in self.ready.items():
            if monotonic() < ready:
                continue
            result = await self._ask(key, question)
            if result is not None:
                return result
        return {'error': 'Reasoning unavailable' if self.unauthorized else 'Reasoning rate limited'}

    async def _ask(self, key, question):
        try:
            async with asyncio.timeout(25):
                reply = await self.client.post(
                    'https://api.groq.com/openai/v1/chat/completions',
                    headers={'Authorization': 'Bearer ' + key},
                    json={'model': 'openai/gpt-oss-20b', 'max_completion_tokens': 2048,
                          'reasoning_effort': 'low', 'include_reasoning': False,
                          'messages': [{'role': 'system', 'content': 'Return concise, accurate notes for a spoken answer. No tools.'},
                                       {'role': 'user', 'content': question}]})
            self.metrics.count('groq_tx_bytes', len(reply.request.content))
            self.metrics.count('groq_rx_bytes', len(reply.content))
            if reply.status_code in (401, 403):
                self.ready[key] = math.inf
                self.metrics.count('groq_auth_errors')
                return None
            if reply.status_code == 429:
                self.ready[key] = monotonic() + _retry_delay(reply.headers.get('retry-after'))
                return None
            reply.raise_for_status()
            answer = reply.json()['choices'][0]['message']['content']
            if isinstance(answer, str) and answer.strip():
                return {'output': answer[:4096]}
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError, IndexError):
            self.metrics.count('groq_errors')
        return {'error': 'Reasoning unavailable'}


async def send(session, queue, coordinator):
    metrics = coordinator.metrics
    while True:
        pcm, endpoint = await queue.get()
        if coordinator.standby_requested:
            return
        start = monotonic()
        async with asyncio.timeout(3):
            await session.send_realtime_input(audio=types.Blob(data=pcm, mime_type='audio/pcm;rate=16000'))
            metrics.count('tx_pcm_bytes', len(pcm))
            metrics.observe('send_ms', (monotonic() - start) * 1000)
            if endpoint and not coordinator.talking:
                if coordinator.user:
                    user = coordinator.user
                    probe = coordinator.skills.task if coordinator.skills else None
                    if probe and not probe.done():
                        await asyncio.wait((probe,))
                        if user is not coordinator.user or coordinator.talking:
                            continue
                    cue = coordinator.user.delivery(coordinator.energy)
                    if coordinator.skills:
                        cue = (coordinator.skills.take() + ' ' + (cue or '')).strip()
                    if cue:
                        await session.send_client_content(
                            turns={'role': 'user', 'parts': [{'text': cue}]}, turn_complete=False)
                await session.send_realtime_input(audio_stream_end=True)
            control = coordinator.control()
            if control:
                kind, payload = control
                if kind == 'text':
                    await session.send_client_content(
                        turns={'role': 'user', 'parts': [{'text': payload}]}, turn_complete=True)
                else:
                    call_id, result = payload
                    if kind == 'os_propose' and coordinator.desktop:
                        img = coordinator.desktop.take_image()
                        if img:
                            await session.send_realtime_input(
                                media=types.Blob(data=img, mime_type='image/jpeg'))
                    await session.send_tool_response(function_responses=types.FunctionResponse(
                        id=call_id, name='reason' if kind == 'result' else kind,
                        response=result, scheduling='WHEN_IDLE'))


async def receive(session, coordinator):
    while True:
        got_message = False
        async for message in session.receive():
            got_message = True
            coordinator.event(message)
            if message.go_away:
                raise ConnectionError('Live session rotating')
        if not got_message:
            raise ConnectionError('Live stream ended')
