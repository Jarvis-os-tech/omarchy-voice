import unittest
from unittest.mock import patch

import numpy as np

from omarchy_voice.local import WakeDetector
from omarchy_voice.speech import PlaybackReference, Speech


def tone(rate, frequency, amplitude):
    t = np.arange(rate // 50) / rate
    return (amplitude * np.sin(2 * np.pi * frequency * t)).astype('<i2')


class SpeechTests(unittest.TestCase):
    def setUp(self):
        self.reference = PlaybackReference()
        self.speech = Speech(self.reference)

    def test_delayed_attenuated_echo_is_silent_and_expires(self):
        output = tone(24000, 410, 10000) + tone(24000, 940, 5000)
        echo = (100 - tone(16000, 410, 2000) - tone(16000, 940, 1000)).tobytes()
        with patch('omarchy_voice.speech.time.monotonic', return_value=10) as clock:
            data = output.tobytes()
            self.reference.add(data[:4])
            self.reference.add(data[4:])
            self.reference.add(bytes(960 * 3))
            frame = self.speech.process(echo)
            self.assertEqual(frame.pcm, bytes(640))
            self.assertEqual(frame.energy, 0.0)
            self.assertFalse(frame.voiced)
            clock.return_value += 1
            self.assertEqual(self.speech.process(echo).pcm, echo)

    def test_double_talk_survives_even_with_louder_echo(self):
        self.reference.add(tone(24000, 300, 10000).tobytes())
        mixed = tone(16000, 300, 3000) + tone(16000, 820, 1000)
        frame = self.speech.process(mixed.tobytes())
        self.assertEqual(frame.pcm, mixed.tobytes())
        self.assertAlmostEqual(frame.energy, np.linalg.norm(mixed) / (320**0.5 * 32768))

    def test_quiet_frames_are_not_gated_or_merged(self):
        quiet = tone(16000, 150, 20).tobytes()
        for pcm in (bytes(640), quiet, quiet, bytes(640)):
            self.assertEqual(self.speech.process(pcm).pcm, pcm)

    def test_silero_detects_synthetic_voiced_syllables(self):
        # A changing pitch with two moving vowel formants; no recording needed.
        t = np.arange(16000) / 16000
        pitch = 105 + 25 * np.sin(8 * t)
        phase = pitch.cumsum() * 2 * np.pi / 16000
        first = 610 + 200 * np.cos(12 * t)
        second = 1250 + 500 * np.sin(8 * t)
        signal = np.zeros_like(t)
        for h in range(1, 26):
            gain = np.exp(-((h * pitch - first) / 110) ** 2)
            gain += np.exp(-((h * pitch - second) / 130) ** 2)
            signal += gain * np.sin(h * phase) / h
        samples = (signal * np.sin(3 * np.pi * t) ** 2 * 20000).astype('<i2')
        frames = [self.speech.process(chunk.tobytes()) for chunk in samples.reshape(-1, 320)]
        self.assertTrue(any(frame.voiced for frame in frames))
        self.assertEqual(b''.join(frame.pcm for frame in frames), samples.tobytes())

    def test_local_models_reject_silence_and_seeded_noise_without_muting(self):
        wake = WakeDetector()
        rng = np.random.default_rng(92)
        for index in range(80):
            pcm = bytes(640) if index < 20 else rng.integers(-300, 300, 320, dtype='<i2').tobytes()
            frame = self.speech.process(pcm)
            self.assertEqual(frame.pcm, pcm)
            self.assertFalse(frame.voiced)
            self.assertFalse(wake.process(pcm))

