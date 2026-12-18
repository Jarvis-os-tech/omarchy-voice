import json
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from omarchy_voice.local import StandbyDetector, StopDetector, WakeDetector


@pytest.mark.parametrize(('phrase', 'confidence', 'expected'), [
    ('hey oma', 1, True), ('hey oh ma', 1, True), ('hey oh mah', 1, True),
    ('hello oma', 1, True), ('wake up oma', 1, True), ('wakeup oma', 1, True),
    ('hey', 1, False), ('hey oh', 1, False), ('oma', 1, False),
    ('hey there', 1, False), ('hey oma', .4, False),
    ('hey emma', 1, False), ('hey mom', 1, False), ('hello everyone', 1, False),
])
def test_wake_requires_complete_confident_name(phrase, confidence, expected):
    detector = WakeDetector()
    words = [{'word': word, 'conf': confidence} for word in phrase.split()]
    events = iter([False, True])
    detector._recognizer = SimpleNamespace(
        AcceptWaveform=lambda _: next(events),
        Result=lambda: json.dumps({'text': phrase, 'result': words}),
    )
    assert not detector.process(bytes(640))
    assert detector.process(bytes(640)) is expected


@pytest.mark.parametrize(('phrase', 'confidence', 'expected'), [
    ('oma standby', 1, True), ('hey oma standby', 1, True),
    ('go to standby', 1, True), ('standby', 1, True), ('stand by', 1, True),
    ('omar stand by mode', 1, True), ('oma standby mode', 1, True),
    ('go to stand by mode', 1, True), ('stand by me', 1, False),
    ('what is standby mode', 1, False), ('do not stand by', 1, False),
    ('oma please go to stand by mode', 1, True), ('i am on stand by mode', 1, False),
    ('oma standby', .4, False),
])
def test_standby_requires_an_explicit_confident_command(phrase, confidence, expected):
    detector = StandbyDetector()
    words = [{'word': word, 'conf': confidence} for word in phrase.split()]
    events = iter([False, True])
    detector._recognizer = SimpleNamespace(
        AcceptWaveform=lambda _: next(events),
        Result=lambda: json.dumps({'text': phrase, 'result': words}),
    )
    assert not detector.process(bytes(640))
    assert detector.process(bytes(640)) is expected


def test_local_stop_allows_partial_wake_name_before_stop():
    detector = StopDetector()
    partials = iter(['hey', 'hey oh', 'hey oh ma', 'hey oh ma stop'])
    detector._recognizer = SimpleNamespace(
        AcceptWaveform=lambda _: False,
        PartialResult=lambda: json.dumps({'partial': next(partials)}),
    )
    assert [detector.process(bytes(640)) for _ in range(4)] == [False, False, False, True]


def test_stop_detector_rejects_silence_and_noise():
    detector = StopDetector()
    rng = np.random.default_rng(704)
    frames = [bytes(640)] * 20 + [
        rng.integers(-300, 300, 320, dtype='<i2').tobytes() for _ in range(80)
    ]
    assert not any(detector.process(frame) for frame in frames)


def test_stop_detector_requires_exact_capture_frames():
    detector = StopDetector()
    with pytest.raises(ValueError, match='20 ms capture frame'):
        detector.process(bytes(639))


def test_revised_partial_must_not_turn_a_sentence_into_a_stop():
    detector = StopDetector()
    events = iter([False, False, True, False])
    partials = iter(['{"partial":"the bus"}', '{"partial":"stop"}', '{"partial":"stop"}'])
    detector._recognizer = SimpleNamespace(
        AcceptWaveform=lambda _: next(events),
        PartialResult=lambda: next(partials),
        Result=lambda: '{"text":"stop","result":[{"word":"stop","conf":1}]}',
    )
    assert [detector.process(bytes(640)) for _ in range(4)] == [False, False, False, True]


def test_speaker_focus_acoustic_features_and_short_veto():
    from omarchy_voice.local import SpeakerFocus
    from omarchy_voice.speech import acoustic_features

    def synth(freq, amp=12000):
        t = np.arange(16000) / 16000.0
        sig = amp * (0.7 * np.sin(2 * np.pi * freq * t) + 0.3 * np.sin(2 * np.pi * 2.0 * freq * t))
        return sig.astype('<i2').tobytes()

    focus = SpeakerFocus()
    low_voice = synth(115.0)
    high_voice = synth(245.0)
    vec_low, p_low = acoustic_features(low_voice)
    vec_high, p_high = acoustic_features(high_voice)
    assert vec_low is not None and vec_high is not None
    assert 105.0 <= p_low <= 125.0 and 230.0 <= p_high <= 260.0

    assert focus.enroll(low_voice, force=True)
    assert focus.mfcc_ref is not None and focus.pitch_ref is not None
    assert not focus.veto_short(low_voice[:640 * 20], 0.3, 0.3, mode='stop')
    assert focus.veto_short(high_voice[:640 * 20], 0.3, 0.3, mode='stop')
    assert not focus.veto_short(bytes(640 * 20), 0.01, 0.3, mode='stop')


@pytest.fixture
def speaker(monkeypatch, tmp_path):
    from omarchy_voice import local

    (tmp_path / 'vosk-model-spk-0.4').mkdir()
    monkeypatch.setattr(local, '_model_path', lambda: tmp_path / 'asr')
    monkeypatch.setattr(local, '_model', Mock())
    monkeypatch.setattr(local, 'SpkModel', Mock())
    monkeypatch.setattr(local, 'KaldiRecognizer', lambda *_: Mock())
    features = Mock(return_value=(np.array([1., 0.]), 120.))
    monkeypatch.setattr(local, 'acoustic_features', features)
    focus = local.SpeakerFocus()
    focus.decoder.PartialResult.return_value = '{"partial":"wait"}'
    focus.decoder.FinalResult.return_value = '{"text":"wait please","spk_frames":125,"spk":[4,3]}'
    focus._spk_decoder.FinalResult.return_value = '{"spk_frames":110,"spk":[1,0]}'
    return focus, features


def test_batched_focus_uses_one_snapshot_then_streaming_final_for_enrollment(speaker):
    focus, features = speaker
    focus.reference = np.array([1., 0.])
    assert focus.process(bytes(34 * 640), True, False) == ('wait', None)
    assert focus.process(bytes(27 * 640), False, False) == ('wait', 1.)
    assert focus.process(bytes(61 * 640), False, False) == ('wait', None)
    assert focus.process(b'', False, True) == ('wait please', 0.8)
    assert focus.enroll(focus._voiced_pcm)
    assert focus.reference[1] > 0
    assert focus._spk_decoder.AcceptWaveform.call_count == 1
    assert features.call_count == 2


def test_focus_never_learns_from_an_unvetted_turn(speaker):
    focus, features = speaker
    pcm = bytearray(75 * 640)
    assert focus.process(pcm, True, True) == ('wait please', None)
    assert focus.reference is None and focus.mfcc_ref is None
    assert focus.enroll(bytes(pcm))
    np.testing.assert_allclose(focus.reference, [0.8, 0.6])
    assert features.call_count == 1
    focus._spk_decoder.AcceptWaveform.assert_not_called()


def test_short_embedding_needs_corroboration_but_long_mismatch_still_rejects(speaker):
    focus, features = speaker
    focus.reference = focus.mfcc_ref = np.array([1., 0.])
    focus.pitch_ref = 120.
    pcm = bytes(40 * 640)
    focus.decoder.FinalResult.return_value = '{"spk_frames":70,"spk":[0,1]}'
    assert focus.process(pcm, True, True) == ('wait', None)
    assert focus.last_detail['sim_xvec'] == 0.
    assert not focus.enroll(pcm, force=True)
    features.return_value = (np.array([0., 1.]), 240.)
    assert focus.process(pcm, True, True) == ('wait', 0.)
    focus.decoder.FinalResult.return_value = '{}'
    assert focus.process(bytes(12 * 640), True, True) == ('wait', None)
    features.return_value = (np.array([1., 0.]), 120.)
    focus.decoder.FinalResult.return_value = '{"spk_frames":125,"spk":[0,1]}'
    assert focus.process(bytes(75 * 640), True, True) == ('wait', 0.)
    assert not focus.enroll(focus._voiced_pcm)
    np.testing.assert_array_equal(focus.reference, [1., 0.])


def test_conflicting_acoustics_cannot_drift_an_established_reference(speaker):
    focus, features = speaker
    focus.reference = focus.mfcc_ref = np.array([1., 0.])
    focus.pitch_ref = 120.
    features.return_value = (np.array([0., 1.]), 240.)
    assert focus.process(bytes(75 * 640), True, True) == ('wait please', 0.8)
    assert not focus.enroll(focus._voiced_pcm)
    np.testing.assert_array_equal(focus.reference, [1., 0.])
    assert focus.pitch_ref == 120.
