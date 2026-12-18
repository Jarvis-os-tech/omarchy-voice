"""All mutations run synchronously on the session event loop, never in a worker."""
import asyncio
import os
from time import monotonic

from .desktop import Desktop
from .memory import Memory
from .turns import Utterance, claims_focus, standby_request


class StandbyRequested(Exception):
    """End the live task group before opening the offline wake listener."""


class Coordinator:
    def __init__(self, player, metrics, reason=None, *, memory=False, control=False):
        self.player = player
        self.metrics = metrics
        self.reason = reason
        self.memory = Memory(metrics) if memory else None
        proposals = os.getenv('OMA_VOICE_PROPOSALS') == '1'
        self.desktop = Desktop(proposals=proposals) if control or proposals else None
        self.desktop_control = control and not proposals
        self.skills = None
        self.turn = self.response = 0
        self.user = None
        self.generating = self.fenced = False
        self.quiet = False
        self.standby_requested = False
        self.topic = self.suspended = ''
        self.resume_after = None
        self.directive = None
        self.workers = set()
        self.job = self.call_id = None
        self.rejected = []
        self.handle = None
        self.energy, self.pause = .05, .30
        self.ended_at = None
        self.reply_progress = None
        self.reply_timed_out = False
        self.primary = None
        self.interruption = None
        self.guests = False
        self.continue_ack = False
        self.continuing = False
        self.provisional_handled = False
        self.last_target_at = None
        self.reply_expected = False

    def _turn_blocked(self, *, for_tool=False):
        if self.fenced or self.quiet or (for_tool and self.user and self.user.prompted):
            return True
        if not for_tool and (self.reply_expected or (
                self.generating and self.user and self.user.overlap and not self.user.stopped)):
            return False
        return bool(self.user and (self.user.background or self.user.acoustic_background or self.user.other_addressee))

    def in_active_exchange(self, now):
        return self.last_target_at is not None and 0 <= now - self.last_target_at <= 15.0

    def mark_background(self, user=None):
        target = self.user if user is None else user
        if target is None:
            return
        target.background = True
        target.acoustic_background = True
        if target is self.user:
            if self.memory:
                self.memory.cancel()
            if self.desktop:
                self.desktop.cancel()
            if not target.overlap and not self.reply_expected and (self.generating or self.player.busy or target.ended):
                self.fenced = self.generating or self.fenced
                self.player.cancel_pending()
                self.cancel_job()

    @property
    def talking(self):
        return self.user is not None and not self.user.ended

    def frame(self, frame, now):
        """Return an endpoint hint, never suppress microphone audio during playback."""
        if self.standby_requested:
            return False
        if frame.voiced:
            if not self.talking:
                # Speech can resume after our endpoint but before the first reply.
                # Keep the correction with the original turn, not a new interruption.
                if (self.ended_at is not None and 0 <= now - self.ended_at < .65
                        and not self.user.handled and not self.user.overlap
                        and not self.user.background and not self.player.busy):
                    if self.memory:
                        self.memory.cancel()
                    if self.desktop:
                        self.desktop.cancel()
                    self.user.ended = False
                    self.ended_at = None
                    self.continuing = True
                    # A continuation is stronger timing evidence than a short breath.
                    self.pause = min(.85, now - self.user.last + .18)
                else:
                    self._begin(now)
            gap = now - self.user.last
            if .12 < gap < 1.5:
                self.pause = .8 * self.pause + .2 * min(.85, gap)
            elif self.user.voiced == 0 and self.pause > .30:
                self.pause = max(.30, self.pause * .94)
            self.user.extend(now, frame.energy)
            if self.user.overlap and self.user.should_barge(self.energy):
                self.cancel_audio()
                self.user.stopped = True
                self.continue_ack = False
        elif self.talking and self.user.barge_frames and now - self.user.last < .08:
            self.user.barge_frames -= 1
        elif self.talking and now - self.user.last >= self.user.delay(self.pause):
            self.user.ended = True
            if self.user.background or (self.user.voiced < 3 and self.user.peak < .015 and not self.user.words):
                return False
            self.ended_at = now
            if not self.user.answered:
                self.reply_progress = monotonic()
            if self.user.peak:
                self.energy = .85 * self.energy + .15 * self.user.peak
            self.metrics.observe('endpoint_ms', (now - self.user.last) * 1000)
            self._decide()
            if self.continuing and self.fenced and not self.directive and not self.quiet:
                self.directive = 'Use the full question, including the continuation, and answer only once.'
            self.continuing = False
            return True
        return False

    def _begin(self, now):
        if self.memory:
            if self.user and self.user.ended and not (self.user.interim or self.user.background):
                self.memory.finish(self.turn, include_reply=False)
            self.memory.reset(overlap=self.generating)
        self.turn += 1
        self.user = Utterance(now, now, self.generating or self.player.busy)
        self.ended_at = None
        self.reply_progress = None
        if self.desktop:
            self.desktop.begin(self)
        if self.skills:
            self.skills.start(self)
        self.directive = None
        self.interruption = None
        self.quiet = False
        self.continue_ack = False
        self.continuing = False
        self.provisional_handled = False
        self.reply_expected = False

    def transcript(self, segment, *, interim=False):
        label = getattr(segment, 'speaker_label', None)
        lang = getattr(segment, 'language_code', None)
        text = segment.text or ''
        if self.user is None:
            self._begin(monotonic())
        if label:
            self.user.speaker_labels.add(label)
        if lang:
            self.user.language_codes.add(lang)
        if not interim and claims_focus(text):
            from .turns import _OTHER_ADDRESSEE, _ADDRESSED, normalize
            norm = normalize(text)
            if not _OTHER_ADDRESSEE.search(norm) or _ADDRESSED.search(norm):
                if label:
                    self.primary = label
                self.user.re_enroll = True
        if label:
            if self.primary is None:
                self.primary = label
            elif label != self.primary and not self.guests:
                self.mark_background(self.user)
                return
        if self.desktop:
            self.desktop.input(segment, interim, self.user.background)
        if self.user.background:
            if (not self.user.acoustic_background and label == self.primary and self.primary is not None
                    and self.user.speaker_labels.issubset({self.primary})):
                self.user.background = False
            else:
                return
        self.user.standby = False
        if interim:
            self.user.interim = text[-2048:]
            if self.memory:
                self.memory.cancel()
        else:
            self.user.interim = ''
            if self.provisional_handled:
                self.user.handled = False
                self.provisional_handled = False
            self.user.text = (self.user.text + text)[-2048:]
            if self.user.other_addressee:
                if self.desktop:
                    self.desktop.cancel()
                if not self.user.overlap and (self.generating or self.player.busy):
                    self.fenced = self.generating or self.fenced
                    self.player.cancel_pending()
                return
            # Unmarked transcript chunks may still grow into a different sentence.
            if segment.finished is not False and standby_request(self.user.text):
                self.user.standby = True
                if segment.finished:
                    self.request_standby()
            if self.user.words:
                self.last_target_at = monotonic()
            if self.memory:
                self.memory.input(segment)
        self._decide()

    def _finalize_interim(self):
        if self.user and self.user.ended and self.user.interim:
            if self.user.overlap and self.user.intent(self.energy) == 'pending':
                self.user.interim = ''
                return
            if not self.user.text:
                self.user.text = self.user.interim
            self.user.interim = ''
            self.provisional_handled = False
            if self.desktop and self.desktop.accepting and self.user.text.strip():
                self.desktop.final = True
            self._decide()

    def _decide(self):
        u = self.user
        if u.background or u.acoustic_background or u.other_addressee:
            return
        if u.standby and u.ended:
            self.request_standby()
        if u.handled:
            return
        intent = u.intent(self.energy)
        # Ambiguity isn't evidence until the speaker finishes.
        if (intent in ('urgent', 'pause', 'replace', 'aside')
                and not u.stopped and (u.overlap or self.job or self.suspended)):
            self.cancel_audio()
            u.stopped = True
            self.continue_ack = False
            self.interruption = intent
        if not u.ended:
            return
        if intent == 'pending':
            return
        text = u.text or u.interim
        self.guests = u.guest_mode(self.guests)
        if intent == 'ack':
            self.interruption = intent
            if u.stopped and not self.quiet and (self.fenced or not self.generating):
                self.continue_ack = True
            return
        if intent == 'conversation':
            if self.suspended and u.words in ('resume', 'go on', 'continue', 'go back', 'return to it', 'కొనసాగించు', 'చెప్పు'):
                self.resume_after = self.response
                return
            if self.suspended and u.words:
                self.suspended = ''
                self.resume_after = None
            if u.words:
                self.topic = text[-512:]
            return
        if not u.overlap and self.job is None and not self.suspended and not u.stopped:
            if intent == 'pause' or u.stop_only:
                self.quiet = u.handled = True
                self.interruption = intent
            if intent == 'replace' and text:
                self.topic = text[-512:]
            return
        u.handled = True
        self.provisional_handled = bool(u.interim)
        self.interruption = intent
        if not u.stopped:
            self.cancel_audio()
            u.stopped = True
            self.continue_ack = False
        if intent == 'pause':
            self.suspended = self.suspended or self.topic or 'the interrupted explanation'
            self.resume_after = None
            self.quiet = True
        elif intent == 'aside':
            self.suspended = self.suspended or self.topic or 'the interrupted explanation'
            self.resume_after = self.response + 1
            self.directive = 'Answer only the brief aside now. Wait for a cue to continue.'
        elif intent == 'clarify':
            self.suspended = self.suspended or self.topic or 'the interrupted explanation'
            self.resume_after = None
            self.directive = 'Ask briefly whether to return to the previous topic or switch. Do not guess.'
        else:
            self.cancel_job()
            self.suspended = ''
            self.resume_after = None
            self.topic = text[-512:]
            self.quiet = u.stop_only
            if not self.quiet:
                self.directive = 'Drop the old request. Respond directly to the latest request.'

    def cancel_audio(self):
        start = monotonic()
        if self.memory:
            self.memory.cancel()
        if self.desktop:
            self.desktop.cancel()
        self.fenced = self.generating or self.fenced
        self.player.cancel_pending()
        self.metrics.observe('cancel_dispatch_ms', (monotonic() - start) * 1000)

    def request_standby(self):
        self.standby_requested = True
        self.local_stop()
        self.metrics.count('standby_matches')
        raise StandbyRequested

    def local_stop(self):
        """Fence playback synchronously; the transcript may arrive later."""
        self.cancel_audio()
        self.cancel_job()
        self.rejected.clear()
        self.directive = self.resume_after = None
        self.suspended = ''
        self.quiet = True
        if self.user and self.user.overlap:
            self.user.stopped = True
        self.continue_ack = False

    def cancel_job(self):
        if self.job is not None:
            self.job.cancel()
            self.job = self.call_id = None

    def event(self, message):
        if self.standby_requested or self.reply_timed_out:
            return
        update = message.session_resumption_update
        if update:
            self.handle = update.new_handle if update.resumable else None
        canceled = message.tool_call_cancellation
        if canceled and self.rejected:
            ids = set(canceled.ids or ())
            self.rejected = [(cid, res) for cid, res in self.rejected if cid not in ids]
        if canceled and self.call_id in (canceled.ids or ()):
            self.cancel_job()
        if canceled and self.memory and self.memory.call_id in (canceled.ids or ()):
            self.memory.cancel()
        if canceled and self.desktop:
            self.desktop.withdraw(canceled.ids or ())
        content = message.server_content
        if content:
            if content.interrupted:
                if self.desktop:
                    self.desktop.cancel()
                if self.memory:
                    self.memory.cancel()
                # Live cuts generation on speech onset, before it knows whether
                # "okay" is a backchannel. Keep committed audio until we know.
                if self.user and self.user.overlap and not self.user.stopped:
                    self.continue_ack = self.generating
                    self.player.finish_reply()
                elif not self.fenced:
                    self.cancel_audio()
                self.fenced = True
            if content.interim_input_transcription:
                self.transcript(content.interim_input_transcription, interim=True)
            if content.input_transcription:
                self.transcript(content.input_transcription)
            if content.model_turn:
                if self.user and self.user.standby and not self.user.background:
                    self.request_standby()
                self._finalize_interim()
                if self.continuing:
                    self.fenced = True
                for part in content.model_turn.parts or ():
                    blob = part.inline_data
                    if blob and blob.data and not part.thought:
                        self.metrics.count('rx_pcm_bytes', len(blob.data))
                        if not self._turn_blocked():
                            self.audio(blob.data)
            if self.memory and content.output_transcription and not self._turn_blocked():
                self.memory.output(content.output_transcription.text or '')
            if content.turn_complete:
                self._finalize_interim()
                if self.desktop:
                    self.desktop.accepting = False
                if self.memory:
                    blocked = self._turn_blocked() or self.talking or (
                        self.user and self.user.interim)
                    self.memory.complete(self.turn, not blocked)
                if not self.fenced:
                    self.player.finish_reply()
                    if self.generating:
                        self.reply_progress = None
                self.generating = self.fenced = False
                self.reply_expected = False
        if message.tool_call and (self.reason or self.memory or self.desktop):
            for call in message.tool_call.function_calls or ():
                if self._turn_blocked(for_tool=True):
                    self.metrics.count('rejected_tool_calls')
                    continue
                if call.name == 'os_control' and self.desktop and self.desktop_control:
                    self.desktop.start(call, self)
                    continue
                if call.name == 'os_propose' and self.desktop and proposals:
                    continue
                if call.name == 'recall':
                    if (self.memory and self.user and self.user.ended
                            and self.user.text.strip() and not self.user.interim):
                        self.memory.start(call.id, (call.args or {}).get('query'), self.turn, self.player.generation)
                    else:
                        self.metrics.count('rejected_tool_calls')
                    continue
                if call.name == 'reason' and self.reason and call.id and call.id != self.call_id:
                    question = (call.args or {}).get('question')
                    if isinstance(question, str) and 0 < len(question.strip()) <= 2048:
                        self.cancel_job()
                        self.call_id = call.id
                        self.job = asyncio.create_task(self.reason(question))
                        self.workers.add(self.job)
                        self.job.add_done_callback(self.workers.discard)
                    else:
                        self.metrics.count('rejected_tool_calls')
                        self.rejected.append((call.id, {'error': 'Reasoning unavailable'}))
                    continue
                self.metrics.count('rejected_tool_calls')

    def audio(self, data):
        now = monotonic()
        self.reply_progress = now
        if self.user and (not self.user.overlap or self.user.stopped):
            self.user.answered = True
        if not self.generating:
            self.continue_ack = False
            self.response += 1
            self.generating = True
            if self.ended_at is not None:
                self.metrics.observe('first_audio_ms', (now - self.ended_at) * 1000)
                self.metrics.observe('reply_ms', (now - self.user.last) * 1000)
                self.ended_at = None
        try:
            self.player.enqueue(data)
        except BufferError:
            # A runaway generation must not tear down capture or the session.
            self.metrics.count('playback_overruns')
            self.player.finish_reply()
            self.fenced = True

    def _watch_reply(self):
        """The transport writer checks this on each frame, including silence."""
        u = self.user
        if self.reply_progress is None or not u or self.interruption in ('ack', 'pause'):
            return None
        now = monotonic()
        if self.job or (self.desktop and self.desktop.task) or (self.memory and self.memory.reader):
            self.reply_progress = now
            return None
        elapsed = now - self.reply_progress
        if elapsed < 2.5:
            return None
        if not u.expects_reply(self.energy):
            # A late transcript can still identify a question on a later frame.
            self.reply_progress = now
            return None
        # Playback can have 30 seconds queued. Never restart a healthy long answer.
        if self.generating and not self.fenced:
            if elapsed < 35:
                return None
        elif self.fenced:
            if elapsed < 5:
                return None
        elif not u.prompted:
            if self.player.busy:
                return None
            # Live's own endpoint may take 3.6 s. Don't fence its first desktop call early.
            if self.desktop and self.desktop.accepting and elapsed < 6 and u.desktop_eligible():
                return None
            u.prompted = True
            self.reply_progress = now
            self.metrics.count('missed_followups')
            print('No spoken reply · requesting speech once, without tools.', flush=True)
            return ('text', 'Give a brief spoken answer using only the existing question and results. '
                    'Do not call tools, repeat actions or claim unverified success. '
                    'If you missed the question, ask the user to repeat it.')
        elif elapsed < 12:
            return None
        self.reply_timed_out = True
        self.handle = None
        self.metrics.count('reply_timeouts')
        print('Voice reply stalled · opening a fresh session.', flush=True)
        raise ConnectionError('Voice reply timed out')

    def control(self):
        """Called only by the single transport writer immediately before send."""
        if self.talking or self.quiet:
            return None
        if self.user and self.user.ended and self.user.interim and self.ended_at is not None and monotonic() - self.ended_at >= .5:
            self._finalize_interim()
        background = bool(self.user and self.user.background)

        def deliver(item):
            if self.user and not background:
                self.reply_progress = monotonic()
            if background:
                self.user.prompted = True
                self.reply_expected = True
            return item

        if self.directive:
            text, self.directive = self.directive, None
            if self.skills:
                text = (self.skills.take() + ' ' + text).strip()
            return deliver(('text', text))
        recovery = self._watch_reply()
        if recovery:
            return recovery
        if self.generating or self.player.busy or self.fenced:
            return None
        # A local endpoint can precede the transcript that cancels an old job.
        if self.user and not background and not self.user.text.strip() and (self.job or self.suspended):
            return None
        if self.user and not background and self.user.interim:
            return None
        if self.continue_ack and self.interruption == 'ack':
            self.continue_ack = False
            return deliver(('text', 'That was encouragement. Continue from the last spoken thought without starting over.'))
        if self.resume_after is not None and self.response >= self.resume_after:
            self.resume_after = None
            topic, self.suspended = self.suspended, ''
            return deliver(('text', 'Continue where you paused without repeating the aside. Previous topic: ' + topic))
        if self.desktop and not self.suspended:
            result = self.desktop.take(self)
            if result:
                return deliver(result)
        if self.memory and not self.suspended:
            result = self.memory.take(self.turn, self.player.generation)
            if result:
                return deliver(('recall', result))
        if self.rejected and not self.suspended:
            return deliver(('result', self.rejected.pop(0)))
        if self.job and self.job.done() and not self.suspended:
            job, call_id = self.job, self.call_id
            self.job = self.call_id = None
            if job.cancelled():
                return None
            if job.exception() is not None:
                return deliver(('result', (call_id, {'error': 'Reasoning unavailable'})))
            return deliver(('result', (call_id, job.result())))
        return None

    async def close(self):
        if self.player is not None:
            self.player.cancel_pending()
        self.cancel_job()
        if self.skills:
            self.skills.cancel()
        if self.desktop:
            self.desktop.cancel()
        if self.memory:
            await self.memory.close()
        if self.workers:
            await asyncio.gather(*self.workers, return_exceptions=True)
