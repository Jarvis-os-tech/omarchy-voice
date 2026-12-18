import asyncio
import socket
import sys
from types import SimpleNamespace

from omarchy_voice import runtime
from omarchy_voice.__main__ import run


async def test_no_cloud_before_activation_and_mute_releases_session(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path))
    keys = tmp_path / 'keys'
    keys.write_text('GEMINI_API_KEY=unused\n')
    keys.chmod(0o600)
    entered, closed, local = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def active(*args):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    async def standby(*args):
        args[0].on_state('wake')
        local.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(runtime, 'active', active)
    monkeypatch.setattr(runtime, 'standby', standby)
    states = []
    task = asyncio.create_task(run(SimpleNamespace(mode='mute', env_file=keys, on_state=states.append)))
    await asyncio.sleep(0)
    address = tmp_path / 'omarchy-voice/control'
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
        client.sendto(b'wake', str(address))
        await asyncio.wait_for(local.wait(), 1)
        assert not entered.is_set()
        client.sendto(b'activate', str(address))
        await asyncio.wait_for(entered.wait(), 1)
        client.sendto(b'mute', str(address))
        await asyncio.wait_for(closed.wait(), 1)
        client.sendto(b'stop', str(address))
        await asyncio.wait_for(task, 1)
    assert states[0] == 'muted'
    assert 'wake' in states
    assert not address.exists()


def test_public_voice_commands_map_to_session_controls(tmp_path, monkeypatch):
    from omarchy_voice.__main__ import main

    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path))
    address = tmp_path / 'omarchy-voice' / 'control'
    address.parent.mkdir(mode=0o700)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
        server.bind(str(address))
        server.settimeout(1)
        for public, internal in (
            ('enable', b'activate'),
            ('start', b'activate'),
            ('disable', b'mute'),
            ('wake', b'wake'),
            ('standby', b'wake'),
            ('toggle', b'toggle'),
            ('stop', b'stop'),
            ('restart', b'restart'),
        ):
            monkeypatch.setattr(sys, 'argv', ['oma', public])
            assert main() == 0
            assert server.recv(64) == internal
        for arg, internal in (('start', b'activate'), ('stop', b'mute'), ('toggle', b'toggle')):
            monkeypatch.setattr(sys, 'argv', ['oma', 'listen', arg])
            assert main() == 0
            assert server.recv(64) == internal


def test_cold_commands_fail_referencing_system_units_and_logs_uses_system_journal(tmp_path, monkeypatch, capsys):
    import os
    import pytest
    from omarchy_voice.__main__ import main

    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path))
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=3 if command[0] == 'systemctl' else 0, stdout='inactive\n', stderr='')

    monkeypatch.setattr('omarchy_voice.__main__.subprocess.run', fake_run)
    uid = os.getuid()
    for command in ('enable', 'start', 'wake', 'standby', 'toggle', 'restart'):
        monkeypatch.setattr(sys, 'argv', ['oma', command])
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 2
        err = capsys.readouterr().err
        assert f'oma@{uid}.service' in err and f'oma-voice@{uid}.service' in err
    for command in ('stop', 'disable'):
        monkeypatch.setattr(sys, 'argv', ['oma', command])
        assert main() == 0
    monkeypatch.setattr(sys, 'argv', ['oma', 'logs', '-f'])
    assert main() == 0
    assert calls[-1] == ['journalctl', '-u', f'oma-voice@{uid}.service', '--follow']


def test_status_reads_live_state_and_checks_system_unit(tmp_path, monkeypatch, capsys):
    import os
    from omarchy_voice.__main__ import main

    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path))
    state = tmp_path / 'omarchy-voice' / 'state'
    state.parent.mkdir(mode=0o700)
    monkeypatch.setattr(sys, 'argv', ['oma', 'status'])
    state.write_text('live')
    systemctl_calls = []

    def inactive_run(command, **kwargs):
        systemctl_calls.append(command)
        return SimpleNamespace(returncode=3, stdout='inactive\n')

    monkeypatch.setattr('omarchy_voice.__main__.subprocess.run', inactive_run)
    assert main() == 0 and capsys.readouterr().out.strip() == 'stopped'
    assert systemctl_calls == [['systemctl', 'is-active', f'oma-voice@{os.getuid()}.service']]

    active = {'value': False}
    monkeypatch.setattr(
        'omarchy_voice.__main__.subprocess.run',
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0 if active['value'] else 3,
            stdout='active\n' if active['value'] else 'inactive\n',
        ),
    )
    active['value'] = True
    assert main() == 0 and capsys.readouterr().out.strip() == 'connecting'
    active['value'] = False

    server = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    server.bind(str(state.parent / 'control'))
    for value in ('stopped', 'muted', 'connecting', 'live', 'wake', 'error', 'invalid'):
        state.write_text(value)
        assert main() == 0
        expected = 'local wake' if value == 'wake' else value
        assert capsys.readouterr().out.strip() == (expected if value in
               ('muted', 'connecting', 'live', 'wake', 'error') else 'connecting')
    server.close()
    (state.parent / 'control').unlink()
    assert main() == 0 and capsys.readouterr().out.strip() == 'stopped'


async def test_restart_reconnects_and_disable_disconnects(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path))
    monkeypatch.setenv('GEMINI_API_KEY', 'unused')
    keys = tmp_path / 'keys'
    keys.write_text('GEMINI_API_KEY=unused\n')
    keys.chmod(0o600)
    connected, closed = asyncio.Queue(), asyncio.Queue()

    async def active(*args):
        await connected.put(None)
        try:
            await asyncio.Event().wait()
        finally:
            await closed.put(None)

    monkeypatch.setattr(runtime, 'active', active)
    task = asyncio.create_task(run(SimpleNamespace(mode='activate', env_file=keys)))
    await asyncio.wait_for(connected.get(), 1)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
        address = tmp_path / 'omarchy-voice/control'
        client.sendto(b'restart', str(address))
        await asyncio.wait_for(closed.get(), 1)
        await asyncio.wait_for(connected.get(), 1)
        client.sendto(b'disable', str(address))
        await asyncio.wait_for(closed.get(), 1)
        client.sendto(b'stop', str(address))
        await asyncio.wait_for(task, 1)


async def test_manual_retry_after_wake_credentials_failure_greets(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path))
    keys = iter([((), ()), (('unused',), ())])
    monkeypatch.setattr('omarchy_voice.__main__.credentials', lambda _: next(keys))
    error = asyncio.Event()
    activation = asyncio.Queue()

    async def active(args, metrics, key, groq, greet):
        activation.put_nowait(greet)

    monkeypatch.setattr(runtime, 'active', active)
    monkeypatch.setattr(runtime, 'standby', lambda *_: asyncio.sleep(0))
    args = SimpleNamespace(mode='wake', env_file=None, on_state=lambda s: error.set() if s == 'error' else None)
    task = asyncio.create_task(run(args))
    await asyncio.wait_for(error.wait(), 1)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
        address = str(tmp_path / 'omarchy-voice/control')
        client.sendto(b'restart', address)
        assert await asyncio.wait_for(activation.get(), 1)
        client.sendto(b'stop', address)
        await asyncio.wait_for(task, 1)

async def test_live_failure_falls_back_to_offline_wake(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path))
    monkeypatch.setattr('omarchy_voice.__main__.credentials', lambda _: (('unused',), ()))
    failed, waiting = [], asyncio.Event()

    async def active(*_):
        failed.append(True)
        raise RuntimeError('provider unavailable')

    async def standby(args, _):
        args.on_state('wake')
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(runtime, 'active', active)
    monkeypatch.setattr(runtime, 'standby', standby)
    states = []
    task = asyncio.create_task(run(SimpleNamespace(mode='activate', env_file=None, on_state=states.append)))
    await asyncio.wait_for(waiting.wait(), 1)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
        client.sendto(b'stop', str(tmp_path / 'omarchy-voice/control'))
        await asyncio.wait_for(task, 1)
    assert failed == [True]
    assert 'error' in states and states[-1] == 'wake'


def test_private_config_does_not_execute_or_accept_world_readable_keys(tmp_path, monkeypatch):
    import os
    import pytest
    from omarchy_voice.__main__ import credentials

    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('OMA_ROOT', raising=False)
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    monkeypatch.delenv('GROQ_API_KEY', raising=False)
    for key in list(os.environ):
        if key.startswith(('GEMINI_API_KEY_', 'GROQ_API_KEY_')):
            monkeypatch.delenv(key, raising=False)
    assert credentials(None) == ((), ())
    monkeypatch.setenv('GEMINI_API_KEY_2', 'env-fallback')
    monkeypatch.setenv('GROQ_API_KEY', 'env-groq')
    assert credentials(None) == (('env-fallback',), ('env-groq',))
    path = tmp_path / 'keys'
    path.write_text('GEMINI_API_KEY="$(false)"\nOTHER=ignored\n')
    path.chmod(0o644)
    with pytest.raises(PermissionError):
        credentials(path)
    path.chmod(0o600)
    assert credentials(path) == (('$(false)',), ('env-groq',))


def test_numbered_provider_keys_override_inherited_values(tmp_path, monkeypatch):
    from omarchy_voice.__main__ import credentials

    monkeypatch.setenv('GEMINI_API_KEY', 'stale')
    path = tmp_path / 'keys'
    path.write_text('GEMINI_API_KEY_1=live\nGROQ_API_KEY_1=\nGROQ_API_KEY_10=last\nGROQ_API_KEY_2=first\n')
    path.chmod(0o600)
    assert credentials(path) == (('live',), ('first', 'last'))


def test_check_allows_missing_wake_model(monkeypatch, capsys):
    from omarchy_voice.__main__ import main
    from omarchy_voice import local, providers, speech

    monkeypatch.setattr('omarchy_voice.__main__.shutil.which', lambda _: '/bin/true')
    monkeypatch.setattr(providers, 'live_config', lambda *args, **kwargs: None)
    monkeypatch.setattr(local, 'WakeDetector', lambda: (_ for _ in ()).throw(FileNotFoundError))
    monkeypatch.setattr(speech.Speech, 'process', lambda self, pcm: None)
    monkeypatch.setenv('GEMINI_API_KEY', 'unused')
    monkeypatch.setattr(sys, 'argv', ['oma', 'check'])
    assert main() == 0
    assert 'Wake model unavailable' in capsys.readouterr().out

def test_gemini_four_is_the_low_latency_default():
    from omarchy_voice.providers import MODEL
    assert MODEL == 'gemini-4-live'


def test_check_reports_missing_binary_via_shutil(monkeypatch, capsys):
    import pytest
    from omarchy_voice.__main__ import main

    monkeypatch.setattr('omarchy_voice.__main__.shutil.which',
                        lambda binary: None if binary == 'pw-record' else '/bin/true')
    monkeypatch.setattr(sys, 'argv', ['oma', 'check'])
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 2
    assert 'Missing pw-record' in capsys.readouterr().err


async def test_controls_removes_stdin_reader_on_eof(tmp_path, monkeypatch):
    import os
    from omarchy_voice.__main__ import controls

    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path))
    rfd, wfd = os.pipe()
    loop = asyncio.get_running_loop()
    removed = []
    orig_remove = loop.remove_reader

    def track_remove(fd):
        removed.append(fd)
        return orig_remove(fd)

    monkeypatch.setattr(loop, 'remove_reader', track_remove)
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(sys.stdin, 'fileno', lambda: rfd)
    monkeypatch.setattr('omarchy_voice.__main__.tty.setcbreak', lambda fd: [])
    monkeypatch.setattr('omarchy_voice.__main__.termios.tcsetattr', lambda *a: None)

    received = []
    try:
        with controls(received.append):
            os.write(wfd, b' ')
            await asyncio.sleep(0.02)
            os.close(wfd)
            wfd = None
            await asyncio.sleep(0.02)
            assert sys.stdin in removed
        assert received == ['toggle']
    finally:
        if wfd is not None:
            os.close(wfd)
        os.close(rfd)
def test_control_and_memory_commands_delegate_only_to_oma_jar(tmp_path, monkeypatch):
    from omarchy_voice.__main__ import _delegate

    calls = []
    monkeypatch.setattr('omarchy_voice.__main__.subprocess.run',
                        lambda command, **kwargs: calls.append((command, kwargs)) or SimpleNamespace(returncode=0))
    assert _delegate('control', ['list']) == 0
    assert _delegate('memory', ['status']) == 0
    root = __import__('pathlib').Path(__file__).resolve().parents[2]
    assert calls[0][0][1] == str(root / 'control_core' / 'control.py')
    assert calls[0][0][-1] == 'list'
    assert calls[1][0][1:3] == ['-m', 'oma_memory']
    assert str(root / 'memory_core') in calls[1][1]['env']['PYTHONPATH']
    monkeypatch.setattr(sys, 'argv', ['oma', 'control', '-h'])
    from omarchy_voice.__main__ import main
    assert main() == 0
    assert calls[-1][0][-1] == '-h'


def test_control_dir_handles_empty_xdg_runtime_dir(tmp_path, monkeypatch):
    import os
    from pathlib import Path
    from omarchy_voice.__main__ import control_dir

    monkeypatch.setenv('XDG_RUNTIME_DIR', '')
    monkeypatch.setattr(Path, 'mkdir', lambda *a, **kw: None)
    monkeypatch.setattr(Path, 'lstat', lambda self: SimpleNamespace(st_uid=os.getuid(), st_mode=0o700))
    assert control_dir() == Path(f'/run/user/{os.getuid()}/omarchy-voice')


async def test_local_standby_runs_after_speech_and_exits_active_cleanly(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from omarchy_voice.coordinator import Coordinator, StandbyRequested
    from omarchy_voice.playback import Playback
    from omarchy_voice.metrics import Metrics
    from omarchy_voice.speech import Frame

    queued = asyncio.Queue()
    standby_q = asyncio.Queue(maxsize=4)
    received_pcm = []
    switched = []

    class FakeAudio:
        def __init__(self, keep_open=False):
            self.keep_open = keep_open

        async def frames(self):
            yield b'raw' * 213 + b'x'
            if self.keep_open:
                await asyncio.Event().wait()

    speech = SimpleNamespace(process=lambda pcm: Frame(b'clean'.ljust(640, b'\0'), False, 0.0))
    metrics = Metrics()
    core = Coordinator(Playback('unused', metrics), metrics)
    try:
        await runtime.capture(FakeAudio(), speech, queued, core, standby=standby_q)
    except RuntimeError:
        pass
    assert standby_q.get_nowait().startswith(b'clean')
    assert queued.get_nowait()[0].startswith(b'clean')

    def detect(pcm):
        received_pcm.append(pcm)
        return True

    standby_q.put_nowait(b'clean'.ljust(640, b'\0'))
    import pytest
    with pytest.raises(StandbyRequested):
        await runtime.listen_for_standby(SimpleNamespace(process=detect), standby_q, core)
    assert core.standby_requested and core.quiet
    assert len(received_pcm) == 1

    @asynccontextmanager
    async def connection(**kwargs):
        yield SimpleNamespace(setup_complete=True)

    @asynccontextmanager
    async def client():
        yield SimpleNamespace(live=SimpleNamespace(connect=connection))

    @asynccontextmanager
    async def audio(*args):
        yield SimpleNamespace(
            player=SimpleNamespace(busy=False, generation=0, reference=None, cancel_pending=lambda: None),
            frames=FakeAudio(keep_open=True).frames,
        )

    async def recv_forever(session, coord):
        await asyncio.Event().wait()

    async def send_forever(session, q, coord):
        await asyncio.Event().wait()

    monkeypatch.delenv('OMA_VOICE_MEMORY', raising=False)
    monkeypatch.delenv('OMA_VOICE_CONTROL', raising=False)
    monkeypatch.setattr(runtime.genai, 'Client', lambda **kw: SimpleNamespace(aio=client()))
    monkeypatch.setattr(runtime, 'Speech', lambda ref: speech)
    monkeypatch.setattr(runtime, 'StopDetector', lambda: (_ for _ in ()).throw(FileNotFoundError))
    monkeypatch.setattr(runtime, 'SpeakerFocus', lambda: (_ for _ in ()).throw(FileNotFoundError))
    monkeypatch.setattr(runtime, 'StandbyDetector', lambda: SimpleNamespace(process=lambda pcm: True))
    monkeypatch.setattr(runtime, 'Audio', audio)
    monkeypatch.setattr(runtime, 'receive', recv_forever)
    monkeypatch.setattr(runtime, 'send', send_forever)
    args = SimpleNamespace(voice='Aoede', source=None, sink=None, on_state=switched.append,
                           memory_state=tmp_path / 'memory-state')
    result = await asyncio.wait_for(runtime.active(args, Metrics(), ('key',), (), greet=False), 1)
    assert result == 'wake' and switched[-1] == 'live'


async def test_spoken_standby_disconnects_until_local_wake(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from google.genai import types
    from omarchy_voice.metrics import Metrics
    from omarchy_voice.playback import Playback

    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path))
    for flag in ('OMA_VOICE_CONTROL', 'OMA_VOICE_MEMORY', 'OMA_VOICE_PROPOSALS'):
        monkeypatch.delenv(flag, raising=False)
    keys = tmp_path / 'keys'
    keys.write_text('GEMINI_API_KEY=unused\n')
    keys.chmod(0o600)
    states, sessions, heard = [], [], []
    waiting, wake, resumed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def receive():
        if len(sessions) > 1:
            resumed.set()
            await asyncio.Event().wait()
        for text in ('Omar, go to ', 'stand by mode.'):
            yield types.LiveServerMessage(server_content=types.LiveServerContent(
                input_transcription=types.Transcription(text=text),
                model_turn=types.Content(parts=[types.Part.from_text(text='reply')]) if text.endswith('.') else None))
        await asyncio.Event().wait()

    @asynccontextmanager
    async def connection(**kwargs):
        sessions.append('open')
        yield SimpleNamespace(setup_complete=True, receive=receive)
        sessions.append('closed')
        raise ConnectionError('connection closed while entering standby')

    @asynccontextmanager
    async def client():
        yield SimpleNamespace(live=SimpleNamespace(connect=connection))

    async def frames():
        if states[-1] == 'wake':
            for _ in range(5):
                yield b'echo'
            yield b'ordinary speech'
            waiting.set()
            await wake.wait()
            yield b'hey oma'
        await asyncio.Event().wait()

    @asynccontextmanager
    async def audio(*args):
        yield SimpleNamespace(player=Playback('unused', Metrics()), frames=frames)

    def detect(frame):
        heard.append(frame)
        return frame in (b'echo', b'hey oma')

    monkeypatch.setattr(runtime.genai, 'Client', lambda **kw: SimpleNamespace(aio=client()))
    monkeypatch.setattr(runtime, 'Audio', audio)
    monkeypatch.setattr(runtime, 'Speech', lambda _: None)
    for detector in ('StopDetector', 'SpeakerFocus', 'StandbyDetector'):
        monkeypatch.setattr(runtime, detector, lambda: None)
    monkeypatch.setattr(runtime, 'WakeDetector', lambda: SimpleNamespace(process=detect))
    args = SimpleNamespace(mode='activate', env_file=keys, voice='Aoede', source=None, sink=None,
                           on_state=states.append)
    task = asyncio.create_task(run(args))
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        assert sessions == ['open', 'closed'] and states[-1] == 'wake'
        assert heard == [b'ordinary speech'] and not resumed.is_set()
        wake.set()
        await asyncio.wait_for(resumed.wait(), 2)
        assert sessions == ['open', 'closed', 'open'] and states[-1] == 'live'
        assert heard[-1] == b'hey oma'
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_wake_prepares_speaker_during_connection_and_never_uploads_wake_pcm(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from omarchy_voice.metrics import Metrics
    from omarchy_voice.playback import Playback

    loop = asyncio.get_running_loop()
    enrolled = asyncio.Event()
    sample = b'local wake only'
    replies = []
    states = []
    metrics = Metrics()

    def enroll(pcm, force):
        assert pcm == sample and force
        loop.call_soon_threadsafe(enrolled.set)

    @asynccontextmanager
    async def connection(**kwargs):
        # A serial connection followed by enrollment cannot satisfy this barrier.
        await asyncio.wait_for(enrolled.wait(), 1)
        assert states == ['connecting']
        yield SimpleNamespace(setup_complete=True)

    @asynccontextmanager
    async def client():
        yield SimpleNamespace(live=SimpleNamespace(connect=connection))

    @asynccontextmanager
    async def audio(*args):
        yield SimpleNamespace(player=Playback('unused', metrics))

    async def conversation(session, audio, core, *args):
        replies.extend([core.control(), core.control()])
        return True

    for flag in ('OMA_VOICE_CONTROL', 'OMA_VOICE_MEMORY', 'OMA_VOICE_PROPOSALS'):
        monkeypatch.delenv(flag, raising=False)
    monkeypatch.setattr(runtime.genai, 'Client', lambda **kw: SimpleNamespace(aio=client()))
    monkeypatch.setattr(runtime, 'SpeakerFocus', lambda: SimpleNamespace(enroll=enroll))
    monkeypatch.setattr(runtime, 'StandbyDetector', lambda: None)
    monkeypatch.setattr(runtime, 'StopDetector', lambda: None)
    monkeypatch.setattr(runtime, 'Audio', audio)
    monkeypatch.setattr(runtime, 'conversation', conversation)
    args = SimpleNamespace(voice='Aoede', on_state=states.append, source=None, sink=None,
                           wake_pcm=sample, memory_state=tmp_path / 'memory-state')
    await runtime.active(args, metrics, ('unused',), (), greet=False)
    assert args.wake_pcm is None
    assert replies[0][0] == 'text' and 'wake phrase' in replies[0][1]
    assert sample.decode() not in replies[0][1] and replies[1] is None
