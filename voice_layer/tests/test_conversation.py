import asyncio
from time import monotonic

import pytest
from google.genai import types

from omarchy_voice.coordinator import Coordinator, StandbyRequested
from omarchy_voice.metrics import Metrics
from omarchy_voice.playback import Playback
from omarchy_voice.speech import Frame


VOICE = Frame(bytes(640), True, .035)
SILENCE = Frame(bytes(640), False, 0)


def model(*pcm, **fields):
    if pcm:
        fields['model_turn'] = types.Content(parts=[types.Part.from_bytes(data=data, mime_type='audio/pcm;rate=24000') for data in pcm])
    return types.LiveServerMessage(server_content=types.LiveServerContent(**fields))


def say(c, text, *, done=True, frame=VOICE):
    now = monotonic()
    c.frame(frame, now)
    c.transcript(types.Transcription(text=text))
    if done:
        assert c.frame(SILENCE, now + 2)


def speaking():
    metrics = Metrics()
    c = Coordinator(Playback('unused', metrics), metrics)
    say(c, 'Tell me about the moon')
    c.event(model(b'ab', b'cd'))
    assert c.player.busy
    return c


@pytest.mark.parametrize('ack', ['Hmm', 'Okay', 'Yeah', 'Correct', 'Right', 'I understand', 'సరే', 'Mm-hmm', 'Yes'])
def test_acknowledge_while_listening(ack):
    c = speaking()
    say(c, ack, done=False)
    assert c.talking and c.player.busy
    c.frame(SILENCE, monotonic() + 2)
    assert c.interruption == 'ack' and c.player.busy and not c.control()


@pytest.mark.parametrize('phrase', ['Wait', 'Stop', 'ఓమా ఆపండి'])
def test_idle_hold_or_stop_stays_quiet_until_next_turn(phrase):
    c = Coordinator(Playback('unused', Metrics()), Metrics())
    c.frame(VOICE, 1)
    c.transcript(types.Transcription(text=phrase))
    assert c.frame(SILENCE, 2)
    c.event(model(b'late', turn_complete=True))
    assert c.quiet and not c.player.busy and not c.control()
    c.frame(VOICE, 2.1)
    assert not c.quiet and c.turn == 2


def test_local_stop_fences_output_before_transcript_arrives():
    c = speaking()
    c.local_stop()
    c.event(model(b'late'))
    assert not c.player.busy


@pytest.mark.parametrize('command', [
    'OMA, go to standby mode.', 'Hey Oh-mah, stand by.', 'Standby', 'Stand by mode',
    'Omar, please switch to stand-by mode!', 'Go to sleep', 'Stop listening',
    "Don't respond until I call you", 'Could you please enter standby?',
])
def test_standby_silences_playback_and_discards_late_replies(command):
    c = speaking()
    c.frame(VOICE, monotonic())
    with pytest.raises(StandbyRequested):
        c.event(model(b'no', input_transcription=types.Transcription(text=command, finished=True)))
    c.frame(VOICE, monotonic())
    c.event(model(b'late', input_transcription=types.Transcription(text='Hello?')))
    assert c.standby_requested and c.quiet and not c.player.busy
    assert c.user.text == command and c.control() is None


def test_standby_waits_for_whole_utterance_without_provider_endpoint():
    c = speaking()
    with pytest.raises(StandbyRequested):
        say(c, 'Go into stand by mode')
    assert not c.player.busy


@pytest.mark.parametrize('text', [
    'What is standby mode?', 'Do not go to standby.', 'Stand by me', 'Stop talking',
    'OMA, "stand by"', "OMA, 'stand by'", 'Mom, go to sleep', 'Mute the speakers',
])
def test_standby_ignores_mentions_and_unrelated_requests(text):
    c = speaking()
    say(c, text)
    assert not c.standby_requested


def test_standby_ignores_interim_corrections_and_other_speakers():
    c = speaking()
    c.primary = 'owner'
    c.frame(VOICE, monotonic())
    c.transcript(types.Transcription(text='Stand by'), interim=True)
    c.transcript(types.Transcription(text='Stand by', finished=False))
    c.transcript(types.Transcription(text=' me.', finished=True))
    c.frame(SILENCE, monotonic() + 2)
    c.frame(VOICE, monotonic() + 3)
    c.transcript(types.Transcription(text='Go to standby', finished=True, speaker_label='other'))
    assert c.user.background and not c.standby_requested


@pytest.mark.parametrize('phrase', ['Wait', 'Pause', 'Hold on', 'ఆగు', 'OMA, wait', 'Hey Oh-mah, please pause',
                                    'Hold on, OMA', 'ఓమా ఆగండి'])
def test_pause_interrupts_temporarily_instead_of_canceling_topic(phrase):
    c = speaking()
    say(c, phrase)
    assert c.interruption == 'pause' and c.suspended
    assert c.quiet and not c.control()
    c.event(model(b'nope', turn_complete=True))
    assert not c.player.busy
    say(c, 'Go on')
    assert 'moon' in c.control()[1] and not c.control()


@pytest.mark.parametrize('phrase', ['Stop', 'OMA, stop!', 'Hey Oh-mah, stop it', 'Stop, OMA', 'ఓమా ఆపండి'])
def test_stop_immediately_fences_late_audio_then_accepts_new_response(phrase):
    c = speaking()
    say(c, phrase, done=False)
    assert c.talking and not c.player.busy
    c.event(model(b'old!'))
    assert not c.player.busy
    c.event(model(turn_complete=True))
    c.frame(SILENCE, monotonic() + 2)
    assert not c.control()
    c.event(model(b'late', turn_complete=True))
    assert not c.player.busy
    say(c, 'Tell me about Mars')
    c.event(model(b'new!'))
    assert c.player.busy and c.response == 2


def test_server_onset_before_ack_transcript_preserves_committed_audio():
    c = speaking()
    c.frame(Frame(bytes(640), True, .14), monotonic())
    c.event(model(interrupted=True))
    c.event(model(turn_complete=True))
    c.frame(SILENCE, monotonic() + 1)
    c.transcript(types.Transcription(text='Okay.'))
    assert c.interruption == 'ack' and c.player.busy
    assert c.player.generation == 0
    c.player.cancel_pending()
    assert 'Continue' in c.control()[1] and not c.control()


def test_excessive_answer_is_fenced_without_losing_next_question():
    c = speaking()
    c.event(model(bytes(48000 * 31)))
    assert c.fenced and c.metrics.counts['playback_overruns'] == 1
    c.event(model(turn_complete=True))
    c.player.cancel_pending()
    c.event(model(b'next'))
    assert c.player.busy


def test_server_cancellation_drops_same_event_and_later_chunks():
    c = speaking()
    c.event(model(b'old!', interrupted=True))
    c.event(model(b'old!', turn_complete=True))
    assert not c.player.busy


def test_replace_without_resume_even_after_new_answer():
    c = speaking()
    say(c, "That's incorrect, let me explain")
    assert c.interruption == 'replace' and not c.suspended and not c.player.busy
    assert 'Drop' in c.control()[1]
    c.event(model(turn_complete=True))
    c.event(model(b'next', turn_complete=True))
    c.player.cancel_pending()  # simulate playback draining
    assert c.control() is None


@pytest.mark.parametrize('question', [
    'What time is it?', 'How far away is Mars', 'OMA, can you explain gravity?',
    'Wait, what happened yesterday?', 'ఇప్పుడు టైమ్ ఎంత', 'ఓమా, Mars ఎంత దూరం?',
])
def test_clear_question_replaces_answer_without_topic_prompt(question):
    c = speaking()
    say(c, question)
    assert c.topic == question and c.interruption == 'replace' and not c.suspended
    assert 'Drop' in c.control()[1] and c.control() is None
    c.event(model(b'late', turn_complete=True))
    assert not c.player.busy
    c.event(model(b'answer', turn_complete=True))
    assert c.player.busy and c.response == 2
    c.player.cancel_pending()
    assert not c.control()


@pytest.mark.parametrize('fragment', ['I', 'Could you', 'what is', 'actually no', 'um', 'నాకు'])
def test_interim_fragment_does_not_cut_or_commit_at_endpoint(fragment):
    c = speaking()
    c.frame(VOICE, 1)
    c.transcript(types.Transcription(text=fragment), interim=True)
    assert c.player.busy and not c.user.stopped
    assert c.frame(SILENCE, 5)
    c.event(model(turn_complete=True))
    assert c.player.busy and not c.control() and not c.interruption
    c.transcript(types.Transcription(text='What is the time?', finished=True))
    assert not c.player.busy and c.topic == 'What is the time?' and not c.suspended


def test_aside_resumes_after_answer_and_playout_once():
    c = speaking()
    say(c, 'Wait, quick question, what does orbit mean?')
    assert c.interruption == 'aside' and 'moon' in c.suspended
    assert 'aside' in c.control()[1]
    c.event(model(b'late', turn_complete=True))
    assert not c.player.busy and not c.control()
    c.event(model(b'new!', turn_complete=True))
    assert not c.control()
    c.player.cancel_pending()
    assert 'moon' in c.control()[1]
    assert not c.control()


def test_ambiguity_and_forceful_backchannel_require_clarification():
    for words in ('What about that?', 'Right!'):
        c = speaking()
        say(c, words, frame=Frame(bytes(640), True, .32))
        assert 'Ask' in c.control()[1]
        c.event(model(turn_complete=True))
        assert not c.control()
        say(c, 'Go on')
        assert 'moon' in c.control()[1]


def test_fast_turn_keeps_longer_pause_for_hesitation():
    metrics = Metrics()
    c = Coordinator(Playback('unused', metrics), metrics)
    c.frame(VOICE, 1)
    assert not c.frame(SILENCE, 1.25)
    assert c.frame(SILENCE, 1.42)
    c.frame(VOICE, 2)
    c.transcript(types.Transcription(text='Let me think...'))
    assert not c.frame(SILENCE, 3.3)
    c.frame(VOICE, 3.35)
    assert not c.frame(SILENCE, 3.75)
    c.transcript(types.Transcription(text='Let me think'))
    assert not c.frame(SILENCE, 6.2)
    assert c.frame(SILENCE, 6.65)


def test_provisional_correction_and_hesitation_do_not_commit():
    c = Coordinator(Playback('unused', Metrics()), Metrics())
    start = monotonic()
    c.frame(VOICE, start)
    c.transcript(types.Transcription(text='Firefox, actually no'), interim=True)
    assert not c.frame(SILENCE, start + 1.3) and not c.topic
    c.frame(VOICE, start + 1.4)
    c.transcript(types.Transcription(text='Chrome.'))
    assert c.frame(SILENCE, start + 2.0)
    assert c.topic == 'Chrome.' and c.turn == 1
    say(c, 'నేను అనుకుంటున్నాను అంటే', done=False)
    assert not c.frame(SILENCE, monotonic() + 1.2)
    assert c.talking and not c.control()



def test_other_speaker_label_does_not_cancel():
    c = speaking()
    c.primary = 'a'
    c.frame(VOICE, monotonic())
    c.transcript(types.Transcription(speaker_label='b', text='Stop'))
    c.frame(SILENCE, monotonic() + 2)
    assert c.player.busy


@pytest.mark.parametrize('text', ['Only listen to me.', 'Oh-mah, listen to me', 'ఓమా listen to me'])
def test_explicit_speaker_change_recovers_from_guest_speaking_first(text):
    c = Coordinator(Playback('unused', Metrics()), Metrics())
    c.primary = 'guest'
    c.frame(VOICE, 1)
    c.transcript(types.Transcription(speaker_label='host', text=text))
    assert c.frame(SILENCE, 2) and c.primary == 'host'
    c.event(model(b'yes!', turn_complete=True))
    assert c.player.busy


def test_native_continuation_does_not_prompt_a_second_answer():
    c = speaking()
    say(c, 'Okay')
    c.event(model(interrupted=True, turn_complete=True))
    c.event(model(b'continued!', turn_complete=True))
    c.player.cancel_pending()
    assert c.control() is None

def call(identifier):
    return types.LiveServerMessage(tool_call={'function_calls': [
        {'name': 'reason', 'id': identifier, 'args': {'question': 'Compare two approaches'}}]})


async def test_background_result_waits_for_user_and_speaker():
    c = speaking()
    c.reason = lambda q: asyncio.sleep(0, result={'output': 'second'})
    c.event(call('a'))
    await c.job
    assert not c.control()
    c.event(model(turn_complete=True))
    c.player.cancel_pending()
    say(c, 'What time is it?', done=False)
    assert not c.control()
    c.frame(SILENCE, monotonic() + 1)
    assert c.control() == ('result', ('a', {'output': 'second'}))
    assert not c.control()


async def test_delayed_correction_beats_completed_background_answer():
    metrics = Metrics()
    c = Coordinator(Playback('unused', metrics), metrics,
                    lambda q: asyncio.sleep(0, result={'output': 'obsolete'}))
    c.event(call('a'))
    await c.job
    now = monotonic()
    c.frame(VOICE, now)
    assert c.frame(SILENCE, now + 1)
    assert c.control() is None
    c.transcript(types.Transcription(text='Actually no, compare these instead'))
    assert c.job is None and c.control()[0] == 'text' and not c.control()


async def test_obsolete_job_cannot_deliver_even_if_cancellation_is_late():
    async def reason(question):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return {'output': 'stale'}

    c = speaking()
    c.reason = reason
    c.event(call('a'))
    await asyncio.sleep(0)
    old = c.job
    say(c, 'Forget that')
    await old
    assert c.job is None
    c.control()
    c.event(model(turn_complete=True))
    assert not c.control()
    c.event(call('b'))
    c.event(types.LiveServerMessage(tool_call_cancellation={'ids': ['b']}))
    await c.close()
    assert not c.control() and not c.player.busy


def test_guest_permission_is_revocable_and_background_cannot_answer():
    c = Coordinator(Playback('unused', Metrics()), Metrics())
    c.primary = 'host'
    say(c, 'Include my friend')
    c.frame(VOICE, monotonic())
    c.transcript(types.Transcription(speaker_label='guest', text='Tell me about stars.'))
    assert c.frame(SILENCE, monotonic() + 1) and 'stars' in c.topic
    say(c, 'Only listen to me')
    c.frame(VOICE, monotonic())
    c.transcript(types.Transcription(speaker_label='guest', text='Keep talking'))
    assert not c.frame(SILENCE, monotonic() + 1)
    c.event(model(b'no', turn_complete=True))
    assert not c.player.busy


def test_thinking_pause_is_not_applied_to_a_completed_sentence():
    c = Coordinator(Playback('unused', Metrics()), Metrics())
    c.frame(VOICE, 1)
    c.user.hint = 'let me think'
    assert not c.frame(SILENCE, 4)
    c.frame(VOICE, 4.1)
    c.transcript(types.Transcription(text='Let me think, how far away is the moon?'))
    assert c.frame(SILENCE, 4.35)
    assert c.topic.endswith('moon?')


def test_quiet_breath_cannot_force_a_turn_or_interrupt_speech():
    c = speaking()
    c.frame(Frame(bytes(640), True, .009), 1)
    assert not c.frame(SILENCE, 2) and c.player.busy


def test_local_stop_cannot_resume_a_suspended_topic():
    c = speaking()
    c.suspended = 'earlier topic'
    c.resume_after = c.response
    c.local_stop()
    c.event(model(turn_complete=True))
    assert not c.control() and not c.suspended


@pytest.mark.parametrize(('text', 'intent'), [('OMA ఆపు', 'urgent'), ('ఓకే', 'ack'),
                                            ('చిన్న ప్రశ్న అంటే ఏంటి', 'aside')])
def test_code_switched_overlap(text, intent):
    c = speaking()
    say(c, text)
    assert c.interruption == intent


def test_continuation_before_first_audio_supersedes_provisional_reply():
    c = Coordinator(Playback('unused', Metrics()), Metrics())
    c.frame(VOICE, 1)
    assert c.frame(SILENCE, 1.4)
    c.frame(VOICE, 1.55)
    c.transcript(types.Transcription(text='Firefox, actually no, Chrome.'))
    c.event(model(b'old!'))
    assert not c.player.busy and c.turn == 1
    assert c.frame(SILENCE, 2) and c.topic.endswith('Chrome.')
    c.event(model(turn_complete=True))
    c.event(model(b'new!'))
    assert c.player.busy


@pytest.mark.parametrize(('hint', 'should_prompt'), [
    ('what about that', True), ('let me think', False), ('stop now', False),
    ('hey oh ma stop', False), ('oma pause', False),
    ('what if', False), ('', False), ('i understand', False),
])
def test_missed_followup_recovers_once_only_after_real_speech(hint, should_prompt, monkeypatch):
    c = speaking()
    c.event(model(turn_complete=True))
    c.player.cancel_pending()
    start = monotonic()
    for i in range(60):
        c.frame(Frame(bytes(640), True, .12), start + i * .02)
    c.user.hint = hint
    c.frame(SILENCE, start + 5)
    assert not c.control()
    monkeypatch.setattr('omarchy_voice.coordinator.monotonic', lambda: start + 8)
    assert bool(c.control()) == should_prompt
    assert c.control() is None


def test_ended_turn_commits_even_if_interim_never_clears():
    c = Coordinator(Playback('unused', Metrics()), Metrics())
    now = monotonic()
    c.frame(VOICE, now)
    c.transcript(types.Transcription(text='Explain Mars'), interim=True)
    assert c.frame(SILENCE, now + 2)
    assert c.topic == 'Explain Mars'

    c = speaking()
    now = monotonic()
    c.frame(VOICE, now)
    c.transcript(types.Transcription(text='Wait'), interim=True)
    assert c.frame(SILENCE, now + 2)
    assert c.suspended and c.quiet is True
    c.event(model(turn_complete=True))
    assert c.user.interim == ''

    c = speaking()
    now = monotonic()
    c.frame(VOICE, now)
    c.transcript(types.Transcription(text='Actually no, explain Jupiter'), interim=True)
    assert c.frame(SILENCE, now + 2)
    assert c.topic == 'Actually no, explain Jupiter'
    assert c.directive and c.control()[0] == 'text'


async def test_background_speaker_does_not_block_pending_control_delivery():
    c = speaking()
    c.primary = 'host'
    c.reason = lambda q: asyncio.sleep(0, result={'output': 'answer'})
    c.event(call('a'))
    await c.job
    c.event(model(turn_complete=True))
    c.player.cancel_pending()

    now = monotonic()
    c.frame(VOICE, now)
    c.transcript(types.Transcription(speaker_label='guest', text='hello'))
    assert not c.frame(SILENCE, now + 2)
    assert c.control() == ('result', ('a', {'output': 'answer'}))
    c.event(model(b'ok', turn_complete=True))
    assert c.player.busy


async def test_cancelled_or_failed_job_in_control_does_not_raise():
    c = speaking()
    c.event(model(turn_complete=True))
    c.player.cancel_pending()

    c.call_id = 'a'
    c.job = asyncio.create_task(asyncio.Event().wait())
    c.job.cancel()
    await asyncio.gather(c.job, return_exceptions=True)
    assert c.control() is None and c.job is None

    async def fail():
        raise RuntimeError('boom')

    c.call_id = 'b'
    c.job = asyncio.create_task(fail())
    await asyncio.gather(c.job, return_exceptions=True)
    assert c.control() == ('result', ('b', {'error': 'Reasoning unavailable'})) and c.job is None


def test_rejected_invalid_reason_call_returns_safe_error():
    c = speaking()
    c.reason = lambda q: None
    c.event(model(turn_complete=True))
    c.player.cancel_pending()
    c.event(types.LiveServerMessage(tool_call={'function_calls': [
        {'name': 'reason', 'id': 'bad', 'args': {'question': '   '}}]}))
    assert c.metrics.counts['rejected_tool_calls'] == 1
    assert c.control() == ('result', ('bad', {'error': 'Reasoning unavailable'}))
    assert c.control() is None


def test_other_addressee_and_late_background_fence_audio_without_dropping_suspended():
    c = speaking()
    c.suspended = 'quantum orbits'
    say(c, 'Amma, turn off the blue fan')
    c.event(model(b'more', turn_complete=True))
    assert c.player.busy and c.player.generation == 0
    c.player.cancel_pending()
    c.event(model(b'false-reply', turn_complete=True))
    assert not c.player.busy and not c.control()
    assert c.suspended == 'quantum orbits'

    c2 = Coordinator(Playback('unused', Metrics()), Metrics())
    now = monotonic()
    c2.frame(VOICE, now)
    c2.transcript(types.Transcription(text='Open the browser'))
    assert c2.frame(SILENCE, now + 2)
    c2.event(model(b'reply1'))
    assert c2.player.busy
    c2.mark_background(c2.user)
    assert not c2.player.busy and c2.fenced
    c2.event(model(b'late', turn_complete=True))
    assert not c2.player.busy


def test_diarization_change_mid_turn_marks_background_even_after_words():
    c = Coordinator(Playback('unused', Metrics()), Metrics())
    c.primary = 'host'
    now = monotonic()
    c.frame(VOICE, now)
    c.transcript(types.Transcription(speaker_label='host', text='Hello '))
    c.transcript(types.Transcription(speaker_label='guest', text='turn on the light'))
    assert c.user.background
    assert not c.frame(SILENCE, now + 2)


def test_sustained_barge_in_cancels_playback_immediately():
    c = speaking()
    start = monotonic()
    for i in range(12):
        c.frame(VOICE, start + i * .02)
    assert not c.player.busy and c.user.stopped and not c.continue_ack
    c.event(model(b'late', interrupted=True, turn_complete=True))
    assert not c.player.busy and c.player.generation == 1
    c.transcript(types.Transcription(text='How far is Mars?'))
    assert c.frame(SILENCE, start + 1)
    assert c.interruption == 'replace' and not c.continue_ack

    c = speaking()
    c.frame(VOICE, start)
    c.event(model(interrupted=True))
    assert c.player.busy
    c.transcript(types.Transcription(text='Open Firefox'), interim=True)
    assert not c.player.busy and c.user.stopped and not c.continue_ack


def test_short_bursts_and_quiet_vad_tail_do_not_add_up_to_a_barge_in():
    c = speaking()
    weak = Frame(bytes(640), True, .009)
    for burst in range(4):
        for i in range(10):
            c.frame(VOICE if i < 5 else SILENCE, 1 + burst * .2 + i * .02)
    for i in range(30):
        c.frame(weak, 2 + i * .02)
    c.frame(SILENCE, 3)
    c.event(model(interrupted=True, turn_complete=True))
    assert c.player.busy and not c.user.stopped and not c.control()


@pytest.mark.parametrize('source', ['hint', 'interim', 'background', 'speaker', 'held'])
def test_overlap_waits_for_foreground_evidence(source):
    c = speaking()
    c.primary = 'owner'
    c.frame(VOICE, 1)
    if source == 'hint':
        c.user.hint = 'i understand'
    elif source == 'interim':
        c.transcript(types.Transcription(text='Okay'), interim=True)
    elif source == 'background':
        c.mark_background()
    elif source == 'speaker':
        c.transcript(types.Transcription(text='Stop', speaker_label='other'))
    else:
        c.user.focus_pending = True
    for i in range(1, 30):
        c.frame(VOICE, 1 + i * .02)
    assert c.player.busy and not c.user.stopped
    if source == 'held':
        c.user.verified = True
        c.frame(VOICE, 1.6)
        assert c.user.stopped and not c.player.busy
    else:
        c.frame(SILENCE, 2)
        c.event(model(interrupted=True, turn_complete=True))
        assert c.player.busy and not c.control()


def test_ack_arriving_after_acoustic_cut_resumes_once():
    c = speaking()
    for i in range(15):
        c.frame(VOICE, 1 + i * .02)
    assert not c.player.busy
    c.event(model(interrupted=True, turn_complete=True))
    c.transcript(types.Transcription(text='Okay'))
    assert c.frame(SILENCE, 2)
    assert 'Continue' in c.control()[1] and not c.control()
