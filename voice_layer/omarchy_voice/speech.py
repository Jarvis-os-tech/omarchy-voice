"""Local detection on 16 kHz mono PCM16 after PipeWire's WebRTC processing."""

import math
import time
from dataclasses import dataclass

import numpy as np
import onnxruntime as ort
from openwakeword.vad import VAD

_FRAME_BYTES = 640  # 20 ms
_SILENCE = bytes(_FRAME_BYTES)


@dataclass(frozen=True, slots=True)
class Frame:
    pcm: bytes
    voiced: bool
    energy: float
    vad_score: float = 0.0


def _mel_filterbank(n_fft=512, rate=16000, n_mels=13, fmin=250.0, fmax=4200.0):
    def hz_to_mel(hz):
        return 2595.0 * math.log10(1.0 + hz / 700.0)

    def mel_to_hz(mel):
        return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)

    mels = np.linspace(hz_to_mel(fmin), hz_to_mel(fmax), n_mels + 2)
    freqs = np.array([mel_to_hz(m) for m in mels])
    bins = np.floor((n_fft + 1) * freqs / rate).astype(int)
    fb = np.zeros((n_mels, n_fft // 2 + 1), dtype=np.float32)
    for m in range(1, n_mels + 1):
        left, center, right = bins[m - 1], bins[m], bins[m + 1]
        if center > left:
            fb[m - 1, left:center] = np.linspace(0.0, 1.0, center - left, endpoint=False)
        if right > center:
            fb[m - 1, center:right] = np.linspace(1.0, 0.0, right - center, endpoint=False)
    return fb


_MEL_FB = _mel_filterbank()
_WINDOW = np.hanning(512).astype(np.float32)


def acoustic_features(pcm: bytes):
    """Return unit-normalized 13-band log-mel vector and median F0 (Hz) for 16 kHz PCM16."""
    if len(pcm) < 640:
        return None, None
    samples = np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768.0
    n = len(samples)
    if n < 512:
        samples = np.pad(samples, (0, 512 - n))
        n = 512
    step = 256
    frames = []
    pitches = []
    min_lag, max_lag = 44, 213  # ~75 Hz to ~363 Hz at 16 kHz
    for offset in range(0, n - 511, step):
        seg = samples[offset:offset + 512]
        energy = float(seg @ seg)
        if energy < 1e-4:
            continue
        spec = np.abs(np.fft.rfft(seg * _WINDOW)) ** 2
        mel = np.log1p(_MEL_FB @ spec)
        frames.append(mel - mel.mean())
        centered = seg - seg.mean()
        denom = float(centered @ centered)
        if denom > 1e-4:
            ac = np.correlate(centered, centered, mode='full')[511:]
            peak_lag = int(np.argmax(ac[min_lag:max_lag + 1])) + min_lag
            if ac[peak_lag] / denom >= 0.35:
                pitches.append(16000.0 / peak_lag)
    if not frames:
        return None, None
    vec = np.mean(frames, axis=0)
    norm = float(np.linalg.norm(vec))
    if not norm or not math.isfinite(norm):
        return None, None
    vec = vec / norm
    pitch = float(np.median(pitches)) if pitches else None
    return vec, pitch


class PlaybackReference:
    """Match residual echo across up to half a second of playback delay."""

    def __init__(self):
        self._history = (0.0, np.empty(0))
        self._partial = b''

    def add(self, pcm: bytes) -> None:
        """Record 24 kHz mono PCM16 sent to the speaker, downsampled to 8 kHz."""
        if not pcm:
            return
        now = time.monotonic()
        updated, history = self._history
        if now - updated > 0.5:
            history = history[:0]
            self._partial = b''
        data = self._partial + pcm
        size = len(data) // 6 * 6
        self._partial = data[size:]
        if size:
            start = max(0, size - 4000 * 6)
            values = np.frombuffer(data, dtype='<i2', offset=start, count=(size - start) // 2)
            recent = values.reshape(-1, 3).mean(axis=1)
            history = np.concatenate((history, recent))[-4000:] if history.size else recent
        # Publish a snapshot: capture can correlate while playback adds data.
        self._history = (now, history)

    def correlation(self, samples: np.ndarray) -> float:
        updated, reference = self._history
        if len(reference) < len(samples) // 2 or time.monotonic() - updated > 0.5:
            return 0.0
        signal = samples.reshape(-1, 2).mean(axis=1)
        signal -= signal.mean()
        power = signal @ signal
        if power == 0:
            return 0.0

        # Normalize each candidate lag separately, ignoring DC and polarity.
        n = len(signal)
        sums = np.concatenate(([0.0], reference.cumsum()))
        squares = np.concatenate(([0.0], (reference * reference).cumsum()))
        variance = squares[n:] - squares[:-n] - (sums[n:] - sums[:-n]) ** 2 / n
        products = np.correlate(reference, signal, mode='valid')
        scores = np.abs(products) / np.sqrt(np.maximum(variance, 1) * power)
        return min(1.0, float(scores.max()))


class Speech:
    def __init__(self, reference: PlaybackReference):
        ort.disable_telemetry_events()
        self._vad = VAD()
        self._reference = reference
        self._pending = b''
        self._voiced = False
        self._score = 0.0

    def process(self, pcm: bytes) -> Frame:
        if len(pcm) != _FRAME_BYTES:
            raise ValueError('Expected a 20 ms capture frame')
        samples = np.frombuffer(pcm, dtype='<i2')
        energy = math.sqrt(np.square(samples, dtype=np.float32).mean()) / 32768
        # WebRTC does the cancellation. Mute only near-copies, not double talk.
        if energy and self._reference.correlation(samples) >= 0.97:
            pcm, energy = _SILENCE, 0.0

        # Silero recommends continuous 30 ms windows. Don't buffer the uplink.
        self._pending += pcm
        if len(self._pending) >= 960:
            window = np.frombuffer(self._pending, dtype='<i2', count=480)
            self._pending = self._pending[960:]
            score = float(self._vad.predict(window, frame_size=480))
            if not math.isfinite(score):
                raise RuntimeError('Invalid Silero VAD score')
            self._score = score
            # Require stronger evidence at onset than for quiet trailing speech.
            self._voiced = score >= (0.35 if self._voiced else 0.60)
        return Frame(pcm, energy > 0 and self._voiced, energy, self._score if energy > 0 else 0.0)
