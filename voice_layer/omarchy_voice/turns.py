"""Provisional speech evidence, independent of speaker and transport state."""
from dataclasses import dataclass, field
import re

_ACK = re.compile(r'(?:h+m+|mm+|m+h+m+|mm hmm|uh huh|okay|ok|yeah|yes|yep|correct|right|i see|i understand|got it|అవును|సరే|అలాగే|ఓకే|హ్మ్|go on)')
_NAME = r'(?:oma|omah|oh ma|oh mah|o ma|ఓమా)'
_ADDRESSED = re.compile(rf'(?:^| ){_NAME}(?: |$)')
_OTHER_ADDRESSEE = re.compile(
    r'^(?:(?:hey|hi|oye|అరే)\s+)?(?:amma|అమ్మ|nanna|నాన్న|anna|అన్న|akka|అక్క|mom|dad|mama|babu|papa)\b'
    r'|\b(?:amma|అమ్మ|nanna|నాన్న|anna|అన్న|akka|అక్క)$'
)
_NON_DESKTOP_TARGET = re.compile(
    r'\b(?:fan|fans|fanu|bulb|light|lights|lamp|door|fridge|stove|kitchen|gas|geyser|curtain|curtains|'
    r'ac|tv|television|water|tea|coffee)\b|ఫ్యాన్|లైట్|తలుపు'
)
_OS_INFO_NOUN = re.compile(
    r'\b(?:workspace|workspaces|window|windows|volume|brightness|screen|screenshot|'
    r'selection|selected|highlighted|drawing|drawn|clipboard|system|os|cpu|ram|memory|'
    r'disk|storage|battery|power|temperature|thermal|gpu|hardware|uptime|kernel|'
    r'process|processes|service|services|network|wifi|wi-fi|bluetooth|device|devices|'
    r'camera|usb|display|monitor|displays|mic|microphone|media|music|player|'
    r'night light|nightlight|do not disturb|dnd|bar|touchpad|theme)\b'
)
_DESKTOP_NOUN = re.compile(
    r'\b(?:app|apps|application|browser|workspace|workspaces|window|windows|volume|brightness|'
    r'screen|screenshot|selection|selected|highlighted|drawing|drawn|clipboard|file|files|'
    r'system|os|cpu|ram|memory|disk|storage|battery|power|temperature|thermal|gpu|hardware|'
    r'uptime|kernel|process|processes|service|services|network|wifi|wi-fi|bluetooth|device|devices|'
    r'camera|usb|display|monitor|displays|mic|microphone|media|music|player|night light|nightlight|'
    r'do not disturb|dnd|bar|touchpad|vault|chatgpt|youtube|discord|'
    r'firefox|chrome|chromium|terminal|theme)\b'
)
_PROPOSAL_PREFIX = (
    rf'^(?:(?:hey|hi|hello|okay|ok|now|actually)\s+)?(?:(?:{_NAME}|jarvis)\s+)?'
    r'(?:(?:i want you to|go ahead and|let s|please)\s+)?'
    r'(?:(?:could|can|would|will) you\s+)?(?:please\s+)?'
)
_PROPOSAL_ENG = re.compile(
    _PROPOSAL_PREFIX +
    r'(?:open|launch|start|close|quit|switch|go to|move|put|send|resize|position|tile|float|'
    r'maximize|unmaximize|fullscreen|exit fullscreen|focus|pin|unpin|center|swap|split|minimize|restore|'
    r'set|adjust|change|raise|lower|increase|decrease|reduce|'
    r'mute|unmute|turn|enable|disable|toggle|volume|brightness|workspace|play|pause|resume|next|previous|skip|'
    r'show|check|inspect|list|find|search|read|copy|paste|trash|install|build|test|debug|click|'
    r'type|write|enter|press|hit|shortcut|hotkey|scroll|capture|screenshot|take a screenshot|'
    r'scan|connect|disconnect|pair|forget|kill|restart|lock|describe|look|see|get|give me|tell me|'
    r'how (?:much|many)|which|what (?:is|s|are|did))\b'
)
_PROPOSAL_BILINGUAL = re.compile(
    r'\b(?:open|launch|start|close|quit|switch|mute|unmute|focus|lock|play|pause|resume|'
    r'increase|decrease|పెంచు|తగ్గించు|తెరువు|మూయి|మార్చు|ఆపు)\b.*\b(?:chey|cheyi|cheyyi|cheyandi|'
    r'చెయ్యి|చేయి|చేయండి|పెట్టు|pettu)\b'
    r'|(?:\b(?:పెంచు|తగ్గించు|తెరువు|మూయి|మార్చు)\b)'
)
_NEGATED_ACTION = re.compile(
    _PROPOSAL_PREFIX + r'(?:do not|don t|never|stop (?:opening|closing|launching|moving|typing|clicking|turning|setting))\b|వద్దు'
)
_PREFIX = rf'(?:hey |please |{_NAME} )*'
_SUFFIX = rf'(?: {_NAME})?(?: |$)'
_STOP = re.compile(_PREFIX + r'(?:stop|ఆపు|ఆపండి)' + _SUFFIX)
_PAUSE = re.compile(_PREFIX + r'(?:wait|hold on|pause|ఆగు|ఆగండి)' + _SUFFIX)
_STANDBY = re.compile(
    rf'(?:(?:(?:hey|hello|okay|ok) )?(?:{_NAME}|omar) )?'
    r'(?:(?:can|could|would|will) you )?(?:please )?'
    r'(?:(?:(?:enter|activate|go to|go into|switch to) (?:the )?)?stand ?by(?: (?:mode|mood))?'
    r'|go to sleep|sleep mode|sleep now|stop listening|mute yourself'
    r'|(?:don t|do not) (?:speak|talk|respond)(?: again)? until i (?:call|wake|recall) you)'
    rf'(?: (?:please|now|{_NAME}|omar))?'
)
_REPLACE = re.compile(r"(?:\b(?:instead|forget (?:it|that)|cancel|never mind|new topic|start over|i meant|actually no|scratch that|that s (?:wrong|incorrect)|let me explain|i have another question)\b|వద్దు|కాదు|మార్చు)")
_ASIDE = re.compile(r'\b(?:quick (?:question|aside)|before you (?:continue|go on)|what does .+ mean|clarify|go back to that|then continue|for a second)\b|చిన్న ప్రశ్న|అంటే ఏమిటి|అంటే ఏంటి')
_THINKING = re.compile(r'(?:^| )(?:let me think|i m thinking|give me a moment|one moment|umm*|uh+|erm+|ఆలోచిస్తున్నాను|ఒక్క నిమిషం)$')
_UNFINISHED = re.compile(r'(?:^| )(?:hmm+|actually|actually no|i mean|i was|if|because|when|with|and|but|or|the|a|to|what if|అంటే|మరి|కానీ|ఎందుకంటే)$')
_FRAGMENT = re.compile(
    r'(?:^| )(?:i|i m|i meant|i was wondering|can you|could you|would you|will you|tell me|about|for|of|my|your|'
    r'మీరు|నాకు|(?:what|where|when|why|how|who) (?:is|are|do|does|did))$'
)
_AMBIGUOUS = re.compile(r'(?:what (?:about|of)|how about|and) (?:that|this|it|them|those|these)$')
_REQUEST = re.compile(
    '^' + _PREFIX + r'(?:who|what|when|where|why|which|how|is|are|do|does|did|can|could|would|will|should|'
    r'tell me|explain|describe|show me|open|play) .+'
    r'|ఎవరు|ఏంటి|ఏమిటి|ఎప్పుడు|ఎక్కడ|ఎలా|ఎందుకు|ఎంత|చెప్పు'
)
_INVITE = re.compile(r'\b(?:listen to|let|include) (?:my |our )?(?:friend|guest|everyone|them|her|him)\b|అందరితో మాట్లాడు')
_PRIVATE = re.compile(r'\b(?:only listen to me|just me now|just us now|stop listening to (?:them|others))\b|నాతో మాత్రమే')
_CLAIM = re.compile(rf'(?:{_NAME}|only) listen to me|just me now|నాతో మాత్రమే')


def normalize(text):
    # Keep combining marks in Telugu words intact.
    return ' '.join(re.sub(r"[.,!?;:…'’\-—]", ' ', text.casefold()).split())


def standby_request(text):
    """Match the whole command, not quoted speech or a mention of standby."""
    return (len(text) <= 512 and not re.search(r"(?:^|\s)['‘]|['’](?:\s|$)", text)
            and _STANDBY.fullmatch(normalize(text)) is not None)


def claims_focus(text):
    return _CLAIM.fullmatch(normalize(text)) is not None


@dataclass
class Utterance:
    start: float
    last: float
    overlap: bool
    text: str = ''
    interim: str = ''
    peak: float = 0.0
    voiced: int = 0
    ended: bool = False
    handled: bool = False
    stopped: bool = False
    standby: bool = False
    background: bool = False
    hint: str = ''
    prompted: bool = False
    answered: bool = False
    language_codes: set[str] = field(default_factory=set)
    speaker_labels: set[str] = field(default_factory=set)
    acoustic_background: bool = False
    re_enroll: bool = False
    local_oma: bool = False
    verified: bool = False
    focus_pending: bool = False
    barge_frames: int = 0

    def extend(self, now, energy):
        if self.overlap and not self.stopped:
            # Count strong 20 ms speech frames, not VAD hangover or separate bursts.
            if now - self.last > .08:
                self.barge_frames = 0
            if energy >= (.012 if self.verified else .018):
                self.barge_frames += 1
            else:
                self.barge_frames = max(0, self.barge_frames - 1)
        self.last = now
        self.peak = max(self.peak, energy)
        self.voiced += 1

    def should_barge(self, normal_energy):
        if (self.barge_frames < 12 or self.stopped or self.background or self.acoustic_background
                or (self.focus_pending and not self.verified)):
            return False
        if self.text or self.interim:
            return not self.other_addressee and self.intent(normal_energy) not in ('ack', 'pending')
        # A local partial can protect a backchannel, never supply a request.
        if not self.hint:
            return True
        hint = normalize(self.hint)
        return not (_ACK.fullmatch(hint) or _THINKING.search(hint) or _OTHER_ADDRESSEE.search(hint))

    @property
    def words(self):
        return normalize(self.text + ' ' + self.interim)

    @property
    def addressed(self):
        return bool(_ADDRESSED.search(self.words))

    @property
    def other_addressee(self):
        return not self.addressed and bool(_OTHER_ADDRESSEE.search(self.words))

    @property
    def non_desktop(self):
        words = self.words
        return bool(_NON_DESKTOP_TARGET.search(words)) and not bool(_DESKTOP_NOUN.search(words))

    def desktop_eligible(self):
        words = self.words
        if not words or self.background or self.acoustic_background or self.other_addressee or self.non_desktop:
            return False
        if _NEGATED_ACTION.search(words):
            return False
        if _PROPOSAL_ENG.match(words):
            if words.startswith(('what is ', 'what s ', 'which ')) and not (
                _OS_INFO_NOUN.search(words) or re.search(r'\b(?:this|that|i (?:select|selected|highlight|highlighted|draw|drew))\b', words)
            ):
                return False
            return True
        return bool(_PROPOSAL_BILINGUAL.search(words))

    @property
    def stop_only(self):
        match = _STOP.match(self.words)
        return bool(match and self.words[match.end():] in ('', 'now', 'right now', 'please', 'talking', 'it'))

    def guest_mode(self, current):
        if _PRIVATE.search(self.words):
            return False
        return current or bool(_INVITE.search(self.words))

    def expects_reply(self, normal_energy):
        if (self.background or self.acoustic_background or self.other_addressee or self.interim
                or self.focus_pending or self.standby or (self.overlap and not self.stopped)):
            return False
        words = self.words
        if not words:
            # A missing transcript needs stronger local evidence than an ordinary question.
            if self.overlap or self.voiced < 45 or self.peak < normal_energy or len(self.hint.split()) < 2:
                return False
            words = normalize(self.hint)
            if _STOP.match(words) or _PAUSE.match(words) or _OTHER_ADDRESSEE.search(words):
                return False
        elif not (self.handled or self.addressed or self.text.rstrip().endswith('?')
                  or _REQUEST.search(words) or _PROPOSAL_ENG.match(words) or _PROPOSAL_BILINGUAL.search(words)
                  or words.startswith(('give me ', 'help me ', 'summarize ', 'compare ', 'find ', 'list '))):
            return False
        return not (_ACK.fullmatch(words) or _THINKING.search(words) or _UNFINISHED.search(words)
                    or _FRAGMENT.search(words) or standby_request(words)
                    or words in ('thanks', 'thank you', 'never mind', 'bye', 'goodbye'))

    def delivery(self, normal_energy):
        """Transient delivery cues, not conclusions about a person's emotions."""
        if self.overlap or self.background or self.voiced < 20:
            return None
        duration = self.last - self.start
        if self.peak > max(.12, 2 * normal_energy) and self.voiced > duration * 39:
            return 'For this reply, lead with the answer. Use short, calm, direct phrases.'
        if self.peak < normal_energy * .35:
            return 'For this reply, use a softer voice and a measured, clear pace.'
        if duration > 10 and not self.text.rstrip().endswith('?'):
            return 'If this is a story still in progress, just acknowledge it briefly in the same language and listen.'
        return None

    def delay(self, typical_pause):
        words = self.words or self.hint
        if self.overlap and (_ACK.fullmatch(words) or self.stop_only):
            return .20
        if _THINKING.search(words):
            return 3.2
        if (_UNFINISHED.search(words) or (self.overlap and _FRAGMENT.search(words))
                or self.text.rstrip().endswith(('…', '...'))):
            return max(1.55, typical_pause * 3)
        if self.text.rstrip().endswith(('?', '!', '.')) and not self.interim:
            return .22
        # A clear voiced question can finish faster than an uncertain short sound.
        if self.voiced >= 20 and typical_pause <= .30:
            return .24
        return min(.95, max(.26, typical_pause * 1.05))

    def intent(self, normal_energy):
        words = self.words
        forceful = self.peak > max(.20, normal_energy * 2)
        if _STOP.match(words):
            return 'urgent'
        pause = _PAUSE.match(words)
        if pause and words[pause.end():] in ('', 'please', 'a second', 'a minute', 'a moment', 'one second'):
            return 'pause'
        if self.overlap:
            if _ACK.fullmatch(words):
                return 'clarify' if forceful else 'ack'
            if (not words or _THINKING.search(words) or _UNFINISHED.search(words)
                    or _FRAGMENT.search(words) or _ADDRESSED.fullmatch(words)):
                return 'pending'
        if _REPLACE.search(words):
            return 'replace'
        if pause and _ASIDE.search(words):
            return 'aside'
        if not self.overlap:
            return 'conversation'
        if _ASIDE.search(words):
            return 'aside'
        question = (self.interim or self.text).rstrip().endswith('?')
        if not _AMBIGUOUS.search(words) and (question or _REQUEST.search(words)):
            return 'replace'
        if self.interim and not question:
            return 'pending'
        return 'clarify'
