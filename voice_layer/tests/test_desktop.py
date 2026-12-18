import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from google.genai import types
import pytest

from omarchy_voice.coordinator import Coordinator
from omarchy_voice.metrics import Metrics
from omarchy_voice.providers import live_config, send
from omarchy_voice.runtime import reconnect


def content(**fields):
    return types.LiveServerMessage(server_content=types.LiveServerContent(**fields))


def call(identifier='one', **args):
    return types.LiveServerMessage(tool_call={'function_calls': [
        {'name': 'os_control', 'id': identifier, 'args': args or {'capability': 'desktop.state'}},
    ]})


def say(core, text='Which workspace am I on?', **fields):
    now = 4 * core.turn
    core.frame(SimpleNamespace(voiced=True, energy=.04), now)
    core.event(content(input_transcription={'text': text, **fields}))
    core.frame(SimpleNamespace(voiced=False), now + 2)


@pytest.fixture
async def bridge(monkeypatch):
    with TemporaryDirectory() as directory:
        monkeypatch.setenv('XDG_RUNTIME_DIR', directory)
        player = SimpleNamespace(busy=False, generation=0, finish_reply=lambda: None, cancel_pending=lambda: None)
        core = Coordinator(player, Metrics(), control=True)
        requests = asyncio.Queue()
        clients = []

        async def receive(reader, writer):
            clients.append(writer)
            requests.put_nowait((await reader.read(), writer))

        path = Path(directory) / 'oma-control' / 'voice.sock'
        path.parent.mkdir(mode=0o700)
        async with await asyncio.start_unix_server(receive, path):
            try:
                yield core, requests
            finally:
                await core.close()
                for client in clients:
                    client.close()



@pytest.fixture
async def proposal_bridge(monkeypatch):
    with TemporaryDirectory() as directory:
        monkeypatch.setenv('XDG_RUNTIME_DIR', directory)
        monkeypatch.setenv('OMA_VOICE_PROPOSALS', '1')
        player = SimpleNamespace(busy=False, generation=0, finish_reply=lambda: None,
                                 cancel_pending=lambda: None)
        core = Coordinator(player, Metrics())
        requests, replies, clients = asyncio.Queue(), asyncio.Queue(), []

        async def receive(reader, writer):
            clients.append(writer)
            requests.put_nowait(await reader.read())
            reply = await replies.get()
            if reply is not None:
                writer.write(reply)
                await writer.drain()
            writer.close()

        path = Path(directory) / 'oma-control'
        path.mkdir(mode=0o700)
        async with await asyncio.start_unix_server(receive, path=path / 'ask.sock'):
            try:
                yield core, requests, replies
            finally:
                for _ in clients:
                    replies.put_nowait(None)
                await core.close()
                for client in clients:
                    client.close()


def proposal_call(identifier='proposal', **args):
    args = args or {
        'capability': 'app.launch', 'target': 'ChatGPT', 'parameters': '{}'}
    return types.LiveServerMessage(tool_call={'function_calls': [
        {'name': 'os_propose', 'id': identifier, 'args': args},
    ]})


def test_proposal_tool_is_independently_opt_in(monkeypatch):
    monkeypatch.delenv('OMA_VOICE_PROPOSALS', raising=False)
    off = live_config('Aoede', None, False)
    assert not off.tools
    assert 'cannot operate the desktop' in off.system_instruction

    monkeypatch.setenv('OMA_VOICE_PROPOSALS', '1')
    on = live_config('Aoede', None, False)
    tool, = on.tools[0].function_declarations
    assert tool.name == 'os_propose'
    assert tool.parameters.required == ['capability', 'target', 'parameters']
    assert {key: value.type for key, value in tool.parameters.properties.items()} == {
        'capability': 'STRING', 'target': 'STRING', 'parameters': 'STRING'}
    assert 'Execute any desktop/OS action' in tool.description
    assert 'direct hands to execute desktop actions' in on.system_instruction
    assert 'Desktop control is off' not in on.system_instruction


async def test_live_service_uses_only_the_direct_daemon_when_both_flags_are_on(proposal_bridge):
    existing, requests, replies = proposal_bridge
    config = live_config('Aoede', None, True, memory=True, control=True)
    tools = [f.name for f in config.tools[0].function_declarations]
    assert 'os_control' not in tools and 'os_propose' in tools
    core = Coordinator(existing.player, Metrics(), control=True)
    say(core, 'What is the current volume?')
    core.event(call(capability='audio.state'))
    assert core.desktop.task is None
    core.event(proposal_call(capability='audio.state', target='local', parameters='{}'))
    assert await asyncio.wait_for(requests.get(), 1) == (
        b'{"capability":"audio.state","parameters":{},"target":"local"}\n')
    replies.put_nowait(b'{"status":"succeeded","observed":{"percent":70}}\n')
    await core.desktop.task
    assert core.control() == ('os_propose', ('proposal', {'status': 'succeeded', 'observed': {'percent': 70}}))
    assert requests.empty()
    await core.close()


async def test_slow_native_call_arrives_before_speech_only_watchdog(proposal_bridge, monkeypatch):
    core, requests, _ = proposal_bridge
    say(core, 'Open ChatGPT.')
    monkeypatch.setattr('omarchy_voice.coordinator.monotonic', lambda: core.reply_progress + 4)
    assert core.control() is None
    core.event(proposal_call())
    assert b'ChatGPT' in await asyncio.wait_for(requests.get(), 1)


@pytest.mark.parametrize('text,accepted', [
    ('What is ChatGPT?', False),
    ('Explain workspace 3.', False),
    ('Amma, turn off the fan.', False),
    ('అమ్మ, fan ఆపు.', False),
    ('Open the door.', False),
    ('Open ChatGPT?', True),
    ('Hey OMA, open ChatGPT.', True),
    ('Hey Jarvis, open ChatGPT.', True),
    ('Jarvis, please reduce the volume.', True),
    ("Jarvis, don't close Firefox.", False),
    ('Jarvis, open the door.', False),
    ('OMA, YouTube open cheyi.', True),
    ('OMA, workspace 2 switch చెయ్యి.', True),
    ('Set volume to 50.', True),
    ('Can you please adjust the volume to 30%?', True),
    ('Turn the brightness down.', True),
    ('Pause music.', True),
    ('Show my active workspace.', True),
    ('Type hello world.', True),
    ('Press control c.', True),
    ('What did I select?', True),
    ('What did I draw on screen?', True),
    ('Could you check the network?', True),
    ('Do not close Firefox.', False),
    ('Go to workspace 3.', True),
    ('Focus Firefox.', True),
])
async def test_proposal_requires_explicit_current_action(proposal_bridge, text, accepted):
    core, requests, _ = proposal_bridge
    say(core, text)
    core.event(proposal_call())
    if not accepted:
        assert core.desktop.task is None
        assert requests.empty()
    else:
        # An action proposal is bound to the completed, exact current turn.
        await asyncio.wait_for(requests.get(), 1)


async def test_proposal_blocks_household_target_and_diarization_mismatch(proposal_bridge):
    core, requests, _ = proposal_bridge
    core.primary = 'host'
    say(core, 'Apply blue theme', speaker_label='guest')
    core.event(proposal_call(capability='app.launch', target='ChatGPT', parameters='{}'))
    assert core.desktop.task is None and requests.empty()

    say(core, 'Turn on the blue', speaker_label='host')
    core.event(proposal_call(capability='app.launch', target='fan', parameters='{}'))
    assert core.desktop.task is None and requests.empty()


async def test_proposal_round_trip_redacts_reply_and_never_retries(proposal_bridge):
    core, requests, replies = proposal_bridge
    say(core, 'Please open ChatGPT.')
    core.event(proposal_call())
    assert await asyncio.wait_for(requests.get(), 1) == (
        b'{"capability":"app.launch","parameters":{},"target":"ChatGPT"}\n')
    replies.put_nowait(b'{"status":"succeeded","observed":{"workspace":3,"muted":true},'
                       b'"evidence":"private transcript"}\n')
    await core.desktop.task
    assert core.control() == ('os_propose', ('proposal', {'status': 'unknown'}))
    core.event(proposal_call())
    assert requests.empty()


@pytest.mark.parametrize('reply,expected', [
    (b'{"status":"succeeded","observed":{"workspace":3,"muted":true}}\n',
     {'status': 'succeeded', 'observed': {'workspace': 3, 'muted': True}}),
    (b'{"status":"failed","errorCode":"review_declined"}\n',
     {'status': 'failed', 'errorCode': 'review_declined'}),
    (b'{"status":"succeeded","text":"private transcript"}\n', {'status': 'unknown'}),
    (b'{"status":"succeeded","observed":{"workspace":"private"}}\n', {'status': 'unknown'}),
    (b'{"status":"invented"}\n', {'status': 'unknown'}),
    (b'{"status":"succeeded"}'.ljust(4095, b' ') + b'\n', {'status': 'succeeded'}),
    (b'{"status":"succeeded"}'.ljust(4097, b' '), {'status': 'unknown'}),
])
async def test_proposal_reply_is_bounded_and_allowlisted(proposal_bridge, reply, expected):
    core, requests, replies = proposal_bridge
    say(core, 'Open ChatGPT.')
    core.event(proposal_call())
    await asyncio.wait_for(requests.get(), 1)
    replies.put_nowait(reply)
    await core.desktop.task
    assert core.control() == ('os_propose', ('proposal', expected))


async def test_proposal_cancellation_suppresses_late_result(proposal_bridge):
    core, requests, _ = proposal_bridge
    say(core, 'Open ChatGPT.')
    core.event(proposal_call())
    pending = core.desktop.task
    await asyncio.wait_for(requests.get(), 1)
    core.local_stop()
    with pytest.raises(asyncio.CancelledError):
        await pending
    core.event(proposal_call('again'))
    assert requests.empty()


@pytest.mark.parametrize('args', [
    {'intent': 'Open ChatGPT'},
    {'capability': 'app.open', 'target': 'local', 'parameters': '[]'},
    {'capability': 'app.open', 'target': 'local', 'parameters': '{"x":NaN}'},
    {'capability': 'app.open', 'target': 'local', 'parameters': '{"x":1,"x":2}'},
    {'capability': 'app.open', 'target': 'local', 'parameters': '{"text":"' + 'é' * 4100 + '"}'},
])
async def test_proposal_rejects_invalid_plan(proposal_bridge, args):
    core, requests, _ = proposal_bridge
    say(core, 'Open ChatGPT.')
    core.event(proposal_call(**args))
    await core.desktop.task
    assert core.control() == ('os_propose', ('proposal', {'status': 'unknown'}))
    assert requests.empty()



async def test_proposal_connection_loss_returns_unknown_without_retry(proposal_bridge):
    core, requests, replies = proposal_bridge
    say(core, 'Open ChatGPT.')
    core.event(proposal_call())
    await asyncio.wait_for(requests.get(), 1)
    replies.put_nowait(None)
    await core.desktop.task
    assert core.control() == ('os_propose', ('proposal', {'status': 'unknown'}))
    core.event(proposal_call('again'))
    assert requests.empty()


async def test_proposal_timeout_returns_unknown_without_retry(proposal_bridge, monkeypatch):
    import omarchy_voice.desktop as desktop_mod
    monkeypatch.setattr(desktop_mod, 'PROPOSAL_TIMEOUT', 0.05)
    core, requests, _ = proposal_bridge
    say(core, 'Open ChatGPT.')
    core.event(proposal_call())
    await asyncio.wait_for(requests.get(), 1)
    await core.desktop.task
    assert core.control() == ('os_propose', ('proposal', {'status': 'unknown'}))
    core.event(proposal_call('again'))
    assert requests.empty()


async def test_proposal_missing_listener_reports_confirmation_unavailable(proposal_bridge, monkeypatch):
    core, _, _ = proposal_bridge
    say(core, 'Open ChatGPT.')
    with monkeypatch.context() as patch:
        patch.setenv('XDG_RUNTIME_DIR', os.environ['XDG_RUNTIME_DIR'] + '/absent')
        core.event(proposal_call())
        await core.desktop.task
        assert core.control() == ('os_propose', ('proposal', {
            'status': 'blocked', 'errorCode': 'confirmation_unavailable'}))


def test_tool_requires_opt_in_and_keeps_other_tools(monkeypatch):
    monkeypatch.delenv('OMA_VOICE_PROPOSALS', raising=False)
    off = live_config('Aoede', None, False)
    assert not off.tools and 'cannot operate the desktop' in off.system_instruction
    on = live_config('Aoede', None, True, memory=True, control=True)
    assert 'cannot operate the desktop' not in on.system_instruction and 'preapproved' in on.system_instruction
    tools = on.tools[0].function_declarations
    assert [(f.name, f.behavior) for f in tools] == [
        ('reason', 'NON_BLOCKING'), ('recall', 'NON_BLOCKING'), ('os_control', 'NON_BLOCKING')]
    assert 'persistent owner notes across conversations' in tools[-2].description
    assert 'voice notes from this conversation only' in tools[-2].description
    assert tools[-1].parameters.required == ['capability']
    assert {k: v.type for k, v in tools[-1].parameters.properties.items()} == {
        'capability': 'STRING', 'target': 'STRING', 'parameters': 'STRING'}
    core = Coordinator(SimpleNamespace(busy=False), Metrics())
    say(core)
    core.event(call())
    assert not core.workers


async def test_canonical_request_filtered_receipt_and_idle_writer(bridge):
    core, requests = bridge
    say(core, 'Move the active window.')
    core.event(call(capability='window.move', target='active', parameters='{ "workspace":3, "label":"ఇల్లు" }'))
    wire, client = await asyncio.wait_for(requests.get(), 1)
    assert wire == '{"capability":"window.move","parameters":{"label":"ఇల్లు","workspace":3},"target":"active"}'.encode()
    client.write(b'{"status":"succeeded","grant":"private","observed":{"workspace":3,')
    await asyncio.sleep(0)
    assert not core.control()
    client.write(b'"floating":true,"percent":"private","file":42},"errorCode":"unsafe /path"}')
    client.close()
    core.player.busy = True
    core.event(content(turn_complete=True))
    await core.desktop.task
    assert not core.control()
    core.player.busy = False
    responses = asyncio.Queue()

    async def delivered(*, function_responses):
        responses.put_nowait(function_responses)

    async def discard(**kwargs):
        pass

    frames = asyncio.Queue()
    frames.put_nowait((b'', False))
    writer = asyncio.create_task(send(SimpleNamespace(send_realtime_input=discard, send_tool_response=delivered),
                                      frames, core))
    try:
        reply = await asyncio.wait_for(responses.get(), 1)
        assert (reply.id, reply.name, reply.scheduling) == ('one', 'os_control', 'WHEN_IDLE')
        assert reply.response == {'status': 'succeeded', 'observed': {'workspace': 3, 'floating': True}}
        assert not core.control()
    finally:
        writer.cancel()
        await asyncio.gather(writer, return_exceptions=True)


@pytest.mark.parametrize('arguments', [
    {'target': 'local'}, {'capability': 'desktop.state', 'approval': 'fake'},
    {'capability': 1}, {'capability': 'desktop.state', 'target': False},
    *({'capability': 'desktop.state', 'parameters': params} for params in (
        {}, '[]', '{', '{"x":NaN}', '{"x":1,"x":2}', '{"x":"' + 'é' * 4100 + '"}')),
])
async def test_invalid_arguments_never_connect(bridge, arguments):
    core, requests = bridge
    say(core)
    core.event(call(**arguments))
    await core.desktop.task
    assert core.control() == ('os_control', ('one', {'errorCode': 'request_denied'}))
    assert requests.empty()


@pytest.mark.parametrize('reply,expected', [
    (b'{"errorCode":"request_denied"}', {'errorCode': 'request_denied'}),
    (b'{"status":"blocked","errorCode":"deadline"}', {'status': 'blocked', 'errorCode': 'deadline'}),
    (b'', {'status': 'unknown'}), (b'{"status":"invented"}', {'status': 'unknown'}),
    (b'{"status":"succeeded"}'.ljust(4096), {'status': 'succeeded'}),
    (b'{"status":"succeeded"}'.ljust(4097), {'status': 'unknown'}),
])
async def test_eof_bound_and_no_retry_or_replay(bridge, reply, expected):
    core, requests = bridge
    say(core)
    core.event(call())
    wire, client = await asyncio.wait_for(requests.get(), 1)
    assert wire == b'{"capability":"desktop.state","parameters":{},"target":"local"}'
    client.write(reply)
    client.close()
    await core.desktop.task
    assert core.control() == ('os_control', ('one', expected))
    core.event(call('second'))
    say(core)
    core.event(call())
    assert core.desktop.task is None and requests.empty()


async def test_missing_approval_and_wrong_peer(bridge, monkeypatch):
    core, requests = bridge
    say(core)
    with monkeypatch.context() as patch:
        patch.setenv('XDG_RUNTIME_DIR', os.environ['XDG_RUNTIME_DIR'] + '/absent')
        core.event(call())
        await core.desktop.task
        assert core.control()[1][1] == {'status': 'blocked', 'errorCode': 'approval_required'}
    say(core)
    uid = os.getuid()
    monkeypatch.setattr(os, 'getuid', lambda: uid + 1)
    core.event(call('other'))
    await core.desktop.task
    assert (await asyncio.wait_for(requests.get(), 1))[0] == b''
    assert core.control()[1][1] == {'errorCode': 'request_denied'}


@pytest.mark.parametrize('reason', ['no_user', 'talking', 'background', 'interim', 'unfinished', 'mixed',
                                    'quiet', 'stale', 'overlap', 'stop', 'revoked', 'generation'])
async def test_untrusted_or_obsolete_turns_cannot_dispatch(bridge, reason):
    core, requests = bridge
    if reason == 'interim':
        core.event(content(interim_input_transcription={'text': 'Switch workspace'}))
        core.frame(SimpleNamespace(voiced=False), core.user.last + 2)
        core.control()  # Even a provisional transcript promoted for conversation is not final.
        core.event(content(model_turn={'parts': []}))
    elif reason == 'talking':
        core.event(content(input_transcription={'text': 'Switch workspace'}))
    elif reason != 'no_user':
        core.player.busy = reason == 'overlap'
        say(core, 'Stop' if reason == 'stop' else 'Switch workspace', finished=reason != 'unfinished')
        core.player.busy = False
        if reason == 'mixed':
            core.event(content(input_transcription={'text': ' now', 'speaker_label': 'other'}))
        elif reason == 'background':
            core.user.background = True
        elif reason == 'quiet':
            core.quiet = True
        elif reason == 'stale':
            core.event(content(turn_complete=True))
        elif reason == 'revoked':
            core.event(types.LiveServerMessage(tool_call_cancellation={'ids': ['one']}))
        elif reason == 'generation':
            core.player.generation += 1
    core.event(call())
    assert core.desktop.task is None and requests.empty()


@pytest.mark.parametrize('reason', ['correction', 'stop', 'provider', 'withdraw', 'new_turn', 'reconnect', 'close'])
async def test_cancel_pending_request_and_suppress_late_result(bridge, reason):
    core, requests = bridge
    say(core)
    core.event(call())
    pending = core.desktop.task
    await asyncio.wait_for(requests.get(), 1)
    if reason == 'correction':
        core.event(content(input_transcription={'text': ' Actually no.'}))
    elif reason == 'stop':
        core.local_stop()
    elif reason == 'provider':
        core.event(content(interrupted=True, turn_complete=True))
    elif reason == 'withdraw':
        core.event(types.LiveServerMessage(tool_call_cancellation={'ids': ['one']}))
    elif reason == 'new_turn':
        say(core)
    elif reason == 'reconnect':
        core.handle = 'resume'
        await reconnect(core, core.player, None)
    else:
        await core.close()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(pending, 1)
    core.event(call())
    assert core.desktop.task is None and not core.control() and requests.empty()


async def test_reconnect_preserves_desktop_control_disabled_when_proposals_only(monkeypatch):
    monkeypatch.setenv('OMA_VOICE_PROPOSALS', '1')
    monkeypatch.setenv('OMA_VOICE_CONTROL', '0')
    player = SimpleNamespace(busy=False, generation=0, cancel_pending=lambda: None)
    core = Coordinator(player, Metrics(), control=False)
    assert core.desktop is not None and core.desktop_control is False
    fresh = await reconnect(core, player, None)
    assert fresh.desktop is not None and fresh.desktop_control is False
