"""Low-latency local phrase recognition using a constrained Vosk grammar."""

import json
import math
import os
from functools import lru_cache
from pathlib import Path

import numpy as np
from vosk import KaldiRecognizer, Model, SetLogLevel, SpkModel

from .speech import acoustic_features
from .turns import standby_request

_RATE = 16000
_FRAME_BYTES = 640
_NAMES = ('oma', 'oh ma', 'oh mah', 'o ma')
_WAKE = (
    *(f'hey {name}' for name in _NAMES),
    *(f'hello {name}' for name in _NAMES),
    *(f'wake up {name}' for name in _NAMES),
    *(f'wakeup {name}' for name in _NAMES),
)


def _model_path():
    return Path(os.environ.get(
        'OMARCHY_VOICE_MODEL',
        '~/.local/share/omarchy-voice/vosk-model-small-en-us-0.15',
    )).expanduser()


@lru_cache(maxsize=1)
def _model(path):
    if not path.is_dir():
        raise FileNotFoundError(f'Install the offline voice model at {path} or set OMARCHY_VOICE_MODEL')
    SetLogLevel(-1)
    return Model(str(path))


class SpeakerFocus:
    """An ephemeral similarity hint, never an identity or authentication check."""

    def __init__(self):
        path = _model_path().parent / 'vosk-model-spk-0.4'
        if not path.is_dir():
            raise FileNotFoundError(f'Install the speaker model at {path}')
        self._asr_model = _model(_model_path())
        self._spk_model = SpkModel(str(path))
        self.decoder = KaldiRecognizer(self._asr_model, _RATE)
        self.decoder.SetSpkModel(self._spk_model)
        self._spk_decoder = KaldiRecognizer(self._asr_model, _RATE)
        self._spk_decoder.SetSpkModel(self._spk_model)
        self.reset_reference()
        self._voiced_pcm = bytearray()
        self._features = None
        self.last_detail = None

    def reset_reference(self):
        self.reference = None
        self.mfcc_ref = None
        self.pitch_ref = None

    def _extract_xvec(self, pcm):
        self._spk_decoder.Reset()
        self._spk_decoder.AcceptWaveform(pcm)
        return self._xvec(json.loads(self._spk_decoder.FinalResult()))

    @staticmethod
    def _xvec(result):
        frames = result.get('spk_frames', 0)
        if frames < 60 or 'spk' not in result:
            return frames, None
        vector = np.asarray(result['spk'], dtype=np.float64)
        norm = float(np.linalg.norm(vector))
        if not norm or not math.isfinite(norm):
            return frames, None
        return frames, vector / norm

    def _update_acoustic(self, mfcc, pitch):
        if mfcc is not None:
            if self.mfcc_ref is None:
                self.mfcc_ref = mfcc
            else:
                blended = 0.85 * self.mfcc_ref + 0.15 * mfcc
                norm = float(np.linalg.norm(blended))
                if norm and math.isfinite(norm):
                    self.mfcc_ref = blended / norm
        if pitch is not None:
            if self.pitch_ref is None:
                self.pitch_ref = pitch
            else:
                self.pitch_ref = 0.85 * self.pitch_ref + 0.15 * pitch

    def enroll(self, pcm: bytes | bytearray, *, force: bool = False) -> bool:
        # Vosk reports 10 ms speaker frames, not 20 ms capture frames.
        if not pcm or len(pcm) < 35 * _FRAME_BYTES:
            return False
        if self._features is not None and pcm == self._voiced_pcm:
            frames, vector, mfcc, pitch = self._features
        else:
            frames, vector = self._extract_xvec(bytes(pcm))
            mfcc, pitch = acoustic_features(pcm)
        if frames < 100:
            vector = None
        if vector is None:
            # A short wake phrase may supply acoustic cues, never replace a good reference.
            if not force or self.reference is not None or mfcc is None:
                return False
        elif not force:
            if self.reference is not None and float(self.reference @ vector) < 0.65:
                return False
            sim_mfcc, dpitch = self._acoustic_delta(mfcc, pitch)
            if sim_mfcc is not None and sim_mfcc < 0.65 and dpitch is not None and dpitch > 4.0:
                return False
        if force:
            self.reset_reference()
        if vector is not None:
            if self.reference is None:
                self.reference = vector
            else:
                blended = 0.85 * self.reference + 0.15 * vector
                self.reference = blended / np.linalg.norm(blended)
        self._update_acoustic(mfcc, pitch)
        return True

    def _acoustic_delta(self, mfcc, pitch):
        sim_mfcc = float(self.mfcc_ref @ mfcc) if (self.mfcc_ref is not None and mfcc is not None) else None
        dpitch = abs(12.0 * math.log2(pitch / self.pitch_ref)) if (self.pitch_ref and pitch) else None
        return sim_mfcc, dpitch

    def veto_short(self, pcm: bytes, peak: float, normal_energy: float, *, mode: str = 'stop') -> bool:
        if self.mfcc_ref is None or len(pcm) < 10 * _FRAME_BYTES:
            return False
        sim_mfcc, dpitch = self._acoustic_delta(*acoustic_features(pcm))
        if sim_mfcc is not None and dpitch is not None and sim_mfcc < 0.62 and dpitch > 4.5:
            return True
        if mode == 'standby' and sim_mfcc is not None and sim_mfcc < 0.55 and normal_energy > 0 and peak < normal_energy * 0.5:
            return True
        if normal_energy > 0 and peak < normal_energy * 0.35 and sim_mfcc is not None and sim_mfcc < 0.72:
            return True
        return False

    def process(self, pcm, first, finish):
        # Only use local partials for pause timing, never for conversation content.
        if first:
            self._voiced_pcm.clear()
            self.decoder.Reset()
            self.last_detail = None
            self._features = None
        before = len(self._voiced_pcm)
        if pcm and before < 150 * _FRAME_BYTES:
            chunk = bytes(pcm[:150 * _FRAME_BYTES - before])
            self._voiced_pcm.extend(chunk)
            self.decoder.AcceptWaveform(chunk)
            self._features = None
        hint = json.loads(self.decoder.PartialResult()).get('partial', '')
        size = len(self._voiced_pcm)
        if finish:
            final_res = json.loads(self.decoder.FinalResult())
            if final_res.get('text'):
                hint = final_res['text']
            if not size:
                return hint, None
            frames, vector = self._xvec(final_res)
        else:
            # Only take snapshots until there is enough speaker evidence. A batch
            # crossing several checkpoints needs just the newest comparison.
            if (self.reference is None
                    or (self.last_detail and self.last_detail['spk_frames'] >= 100
                        and self.last_detail['sim_xvec'] is not None)
                    or not any(before < n * _FRAME_BYTES <= size for n in (35, 55, 80, 120))):
                return hint, None
            frames, vector = self._extract_xvec(bytes(self._voiced_pcm))
        if self._features is None:
            mfcc, pitch = acoustic_features(self._voiced_pcm)
        else:
            _, _, mfcc, pitch = self._features
        self._features = frames, vector, mfcc, pitch
        sim_mfcc, dpitch = self._acoustic_delta(mfcc, pitch)
        sim_xvec = float(self.reference @ vector) if self.reference is not None and vector is not None else None
        self.last_detail = {
            'spk_frames': frames, 'sim_xvec': sim_xvec,
            'sim_mfcc': sim_mfcc, 'dpitch': dpitch,
        }
        # A short embedding alone is too noisy to reject a brief owner turn.
        mismatch = (size >= 35 * _FRAME_BYTES and sim_mfcc is not None and sim_mfcc < 0.65
                    and dpitch is not None and dpitch > 4.0)
        if sim_xvec is not None:
            if frames < 100 and sim_xvec < 0.58 and not mismatch:
                return hint, None
            if sim_xvec < 0.52 and ((sim_mfcc is not None and sim_mfcc < 0.72) or (dpitch is not None and dpitch > 3.5)):
                return hint, min(sim_xvec, 0.35)
            return hint, sim_xvec
        if finish and self.mfcc_ref is not None and sim_mfcc is not None and dpitch is not None:
            if mismatch:
                return hint, 0.35
            if sim_mfcc >= 0.78 and dpitch <= 2.5:
                return hint, 0.70
        return hint, None


class _PhraseDetector:
    phrases = ()

    def __init__(self):
        self._model = _model(_model_path())
        self.grammar = json.dumps([*self.phrases, *self.alternatives, '[unk]'])
        self.reset()

    def reset(self):
        # Kaldi Reset can leak a partial word from the preceding playback.
        self._recognizer = KaldiRecognizer(self._model, _RATE, self.grammar)
        self._recognizer.SetWords(True)

    def matches(self, phrase):
        return phrase in self.phrases

    def process(self, pcm):
        if len(pcm) != _FRAME_BYTES:
            raise ValueError('Expected a 20 ms capture frame')
        final = self._recognizer.AcceptWaveform(pcm)
        if self.require_scores and not final:
            return False
        result = json.loads(
            self._recognizer.Result() if final else self._recognizer.PartialResult()
        )
        key = 'text' if final else 'partial'
        phrase = ' '.join(result.get(key, '').casefold().split())
        if not self.require_scores:
            # A decoder revision can drop earlier words and leave just "stop".
            if phrase and phrase not in self.phrases and phrase not in self.prefixes:
                self.other_words = True
            if self.other_words:
                self.other_words = not final
                return False
        if not final:
            if phrase not in self.phrases and phrase != 'stop right':
                return False
            self.reset()
            return True
        if not self.matches(phrase):
            return False
        words = result.get('result') or []
        if [word.get('word') for word in words] != phrase.split():
            return False
        scores = [word.get('conf') for word in words]
        if not scores or any(not isinstance(s, (float, int)) or not 0 <= s <= 1 for s in scores):
            return False
        # Alternate phonetic spellings split confidence on the middle syllables.
        if min(scores[0], scores[-1], sum(scores) / len(scores)) < self.minimum_confidence:
            return False
        self.reset()
        return True


class WakeDetector(_PhraseDetector):
    """Require a complete, scored OMA wake phrase."""

    # Competing spellings of the same sounds split Vosk's word confidence.
    phrases = ('hey oma', 'hello oma', 'wake up oma')
    alternatives = ('hey', 'hello', 'wake', 'wake up', 'oma', 'hey emma', 'hey mom',
                    'hey man', 'hello everyone', 'hello mama')
    require_scores = True
    minimum_confidence = 0.72

    def matches(self, phrase):
        return phrase in _WAKE


class StandbyDetector(_PhraseDetector):
    """Require a scored, explicit command to enter local-only standby."""

    phrases = tuple(
        f'{prefix}{verb}stand by{suffix}'
        for prefix in ('', 'oma ', 'hey oma ', 'hello oma ')
        for verb in ('', 'go to ', 'go into ', 'enter ', 'switch to ')
        for suffix in ('', ' mode')
    ) + ('go to sleep', 'stop listening')
    alternatives = ('hey', 'hello', 'go', 'to', 'into', 'enter', 'oma', 'do not stand by',
                    "don't go to stand by", 'what is stand by mode', 'stand by me', 'stand by for',
                    'i am on stand by mode', 'never go to stand by', 'please', 'do not go to sleep')
    matches = staticmethod(standby_request)
    require_scores = True
    minimum_confidence = 0.78


class StopDetector(_PhraseDetector):
    """Detect a locally recognized, standalone stop during playback."""
    phrases = ('stop', 'please stop', 'stop now', 'stop right now', 'stop talking', 'stop please', 'stop it',
               *(f'{name} stop' for name in (*_NAMES, *_WAKE)))
    prefixes = {phrase[:i] for phrase in phrases for i, char in enumerate(phrase) if char == ' '}
    alternatives = ('okay', 'right', 'go on', 'pause', 'wait', 'hold on', 'a stop sign', 'do not stop', "don't stop",
                    'bus stop', 'the bus stop', 'why did you stop', 'top', 'start')
    require_scores = False
    minimum_confidence = 0.72

    def reset(self):
        super().reset()
        self.other_words = False
        # Kaldi can discard the first word of immediate speech (“bus stop”).
        self._recognizer.AcceptWaveform(bytes(8 * _FRAME_BYTES))
