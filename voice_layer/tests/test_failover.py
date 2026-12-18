import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from google.genai.errors import APIError
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from omarchy_voice import runtime
from omarchy_voice.__main__ import credentials
from omarchy_voice.metrics import Metrics
from omarchy_voice.providers import Groq


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('OMA_ROOT', str(tmp_path))
    old = tmp_path / '.config/omarchy-voice/keys'
    old.parent.mkdir(parents=True)
    old.write_text('GEMINI_API_KEY=stale\n')
    old.chmod(0o600)
    path = tmp_path / '.env'
    path.write_text('GEMINI_API_KEY_10=backup\nGEMINI_API_KEY_2=primary\nGEMINI_API_KEY_1=""\n'
                    'GEMINI_API_KEY_3=primary\nGROQ_API_KEY=reason\nNVIDIA_NIM_API_KEY_1=agent\n')
    path.chmod(0o600)
    return path


def test_private_project_pool_order_and_separation(project):
    assert credentials() == (('primary', 'backup'), ('reason',))
    project.chmod(0o644)
    with pytest.raises(PermissionError):
        credentials()


@pytest.mark.parametrize('failure, switches', [
    (APIError(429, 'quota'), True),
    (ConnectionClosedError(Close(1008, 'API key not valid.'), None), True),
    (APIError(1008, 'Resource exhausted'), True),
    (APIError(1007, 'diarization is not supported in BidiGenerateContent.'), False),
    (ConnectionClosedError(Close(1008, 'policy violation'), None), False),
])
async def test_setup_switches_without_backoff_then_stops(project, monkeypatch, failure, switches, capsys):
    attempts = []

    @asynccontextmanager
    async def client(api_key):
        def connect(model, config):
            assert 'diarization' not in config.input_audio_transcription.model_dump(exclude_none=True)
            attempts.append(api_key)
            raise failure if len(attempts) == 1 else APIError(429, 'backup rejected')
        yield SimpleNamespace(live=SimpleNamespace(connect=connect))

    monkeypatch.setattr(runtime.genai, 'Client', lambda api_key, **kw: SimpleNamespace(aio=client(api_key)))
    args = SimpleNamespace(voice='Aoede', on_state=lambda _: None)
    with pytest.raises((APIError, ConnectionClosedError)):
        await asyncio.wait_for(runtime.active(args, Metrics(), *credentials()), 0.9)
    assert attempts == (['primary', 'backup'] if switches else ['primary'])
    out, err = capsys.readouterr()
    assert not any(k in out + err for k in ('primary', 'backup', 'stale', 'agent'))


async def test_mid_turn_quota_drops_old_session_and_does_not_greet_twice(project, tmp_path, monkeypatch):
    attempts = []
    greetings = []

    @asynccontextmanager
    async def client(api_key):
        @asynccontextmanager
        async def connect(model, config):
            attempts.append((api_key, config.session_resumption.handle))
            yield SimpleNamespace(setup_complete=True)
        yield SimpleNamespace(live=SimpleNamespace(connect=connect))

    @asynccontextmanager
    async def audio(*args):
        yield SimpleNamespace(player=None)

    async def conversation(session, audio, core, *args):
        greetings.append(bool(core.directive))
        if len(attempts) == 1:
            core.handle = 'private-handle'
            raise ExceptionGroup('receive', [APIError(429, 'quota')])
        return True

    for flag in ('OMA_VOICE_CONTROL', 'OMA_VOICE_MEMORY', 'OMA_VOICE_PROPOSALS'):
        monkeypatch.delenv(flag, raising=False)
    monkeypatch.setattr(runtime.genai, 'Client', lambda api_key, **kw: SimpleNamespace(aio=client(api_key)))
    for detector in ('StopDetector', 'SpeakerFocus', 'StandbyDetector'):
        monkeypatch.setattr(runtime, detector, lambda: None)
    monkeypatch.setattr(runtime, 'Audio', audio)
    monkeypatch.setattr(runtime, 'conversation', conversation)
    args = SimpleNamespace(voice='Aoede', on_state=lambda _: None, source=None, sink=None,
                           memory_state=tmp_path / 'memory-state')
    await asyncio.wait_for(runtime.active(args, Metrics(), *credentials()), 0.9)
    assert attempts == [('primary', None), ('backup', None)]
    assert greetings == [True, False]


async def test_groq_skips_rejected_and_cooling_keys():
    sent = []

    def handle(request):
        token = request.headers['Authorization']
        sent.append(token)
        if token == 'Bearer banned':
            return httpx.Response(401)
        if token == 'Bearer limited':
            return httpx.Response(429, headers={'Retry-After': '30'})
        return httpx.Response(200, json={'choices': [{'message': {'content': 'Notes'}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        ask = Groq(client, ('banned', 'limited', 'ok'), Metrics())
        for _ in range(2):
            assert await ask('Compare tides.') == {'output': 'Notes'}
    assert sent == ['Bearer banned', 'Bearer limited', 'Bearer ok', 'Bearer ok']
