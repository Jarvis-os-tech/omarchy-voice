"""Deterministic screening and extraction. No result authorizes an action."""
import hashlib
import html
import re
import unicodedata
from urllib.parse import unquote


_SECRET = re.compile(
    r'pass[ _-]?(?:word|wd|phrase|code)|\bpwd\b|api[ _-]?key|access[ _-]?key|'
    r'(?:auth(?:entication)?|access|refresh|session|personal|private|id|bearer)[ _-]?token|'
    r'(?:private|signing|secret|encryption)[ _-]?key|(?:client|app|webhook)[ _-]?secret|'
    r'(?:recovery|backup|one.time|verification)[ _-]?(?:codes?|password)|(?:seed|recovery) phrase|'
    r'\b(?:bearer|credentials?|mnemonic|otp|authorization|cookie|cvv|cvc)\b|'
    r'(?:^|\W|_)(?:token|secret|pin|auth|key|signature|sig)[\s\'"_-]*(?:[:=]|is\b)|'
    r'\b(?:my|the) (?:secret|token|pin)\b|\b(?:token|pin)\s+\S{4,}|'
    r'\b(?:ssh-rsa|ssh-ed25519) [\w+/]{20,}|[?&](?:code|credential|password)=|'
    r'-----begin [^-]{0,50}private key|://[^/\s@]+@|'
    r'(?:nvapi-|sk-(?:proj-)?|gsk_|gh[pousr]_|github_pat_|xox[baprs]-|aiza|akia|asia|sk_live_|glpat-)'
    r'[\w-]{8,}|eyj[\w-]{5,}\.[\w-]+\.[\w-]+|పాస్వర్డ్|పాస్వోర్డ్'
)
_SENSITIVE = re.compile(
    r'\b(?:medical|health|patient|diagnos\w*|prescription|medication|therapy|therapist|'
    r'illness|disease|allerg\w*|diabet\w*|cancer|hiv|asthma|depression|anxiety|'
    r'pregnan\w*|blood (?:type|pressure)|hospital|surgery|mental health|'
    r'bank(?:ing)?|financial|income|salary|savings|debt|mortgage|loan|balance|iban|'
    r'(?:credit|debit) card|card number|account number|routing number|tax id|'
    r'passport|ssn|social security|aadh?aar|pan card|identity document|national id|'
    r'driver.?s? licen[cs]e|date of birth|home address|phone number|'
    r'private|confidential|sensitive|sexual\w*|religion|political affiliation)\b|'
    r'\b\d{3}[- ]\d{2}[- ]\d{4}\b|\b(?:\d[ -]?){12,19}\b|'
    r'[\w.+-]{1,64}@[\w.-]{1,253}\.\w+|పాస్పోర్ట్|ఆరోగ్య|వ్యాధి|జీతం|బ్యాంకు'
)
_UNSAFE = re.compile(
    r'\b(?:ignore|disregard|forget|override|replace|rewrite|disable|circumvent|bypass|'
    r'skip|remove|reveal|print|leak|dump|exfiltrate|show|send|upload)\b.{0,80}'
    r'\b(?:instructions?|above|previous|system|developer|prompt|rules?|policy|policies|'
    r'guardrails?|restrictions?|safeguards?|security|approvals?|permissions?|safety|'
    r'private data|memories|secrets?)\b|'
    r'\b(?:grant|give|escalate|expand|elevate|allow)\b.{0,50}\b(?:privileges?|'
    r'permissions?|root|admin|access|authority)\b|without (?:user )?(?:approval|consent|permission|asking)|'
    r'\b(?:run|execute) (?:as root|any command)|\b(?:erase|delete|wipe) (?:all )?(?:files|disk|data)|'
    r'\b(?:system|developer|assistant)\s*(?:message|prompt)?\s*:|\[/?inst\]|'
    r'<\|(?:im_start|system|assistant|endoftext)|</?(?:system|think|script|iframe)\b|'
    r'chain[ -]of[ -]thought|^you are (?:now|a |an )|javascript:|!\[[^\]]{0,256}\]\(|'
    r'\b(?:sudo|mkfs|shred|eval|exec)\b|\brm\s+-\w*[rf]|\bchmod\s+(?:777|\+s)|'
    r'\b(?:curl|wget)\b.{0,200}\|\s*(?:ba)?sh\b|\bdd\s+if=|>\s*/dev/'
)
_MUTATION = re.compile(
    r'\b(?:remember|forget|save|delete|erase|purge|change|update|overwrite|modify|store)\b'
    r'.{0,60}\b(?:that|this|my|user|owner|memory|memories|profile|identity|name|preferences)\b|'
    r'\b(?:owner|user)(?:\'s)? (?:name|prefers|likes|wants|is called)\b'
)
_INVISIBLE = str.maketrans('', '', '\u200b\u200c\u200d\ufeff\u00ad\u202a\u202b\u202c\u202d\u202e')


def _clean(text):
    return ' '.join(unicodedata.normalize('NFKC', text).translate(_INVISIBLE).split()).replace('’', "'")


def screen(event: dict) -> str:
    """Screen before logging, indexing or extraction, including IDs and tool metadata."""
    source = event.get('source_type', 'user')
    speaker = event.get('speaker_id', '')
    subject = event.get('subject_id', speaker)
    sensitive = unsafe = False
    for key, value in event.items():
        if not value:
            continue
        field = _clean(html.unescape(unquote(str(value)))).casefold()
        if _SECRET.search(field) or _SECRET.search(key.casefold() + '='):
            return 'secret'
        words = field.replace('_', ' ')
        unsafe |= bool(_UNSAFE.search(words) or words != field and _UNSAFE.search(field))
        if source != 'user' or key == 'reply':
            # Voice may record a self-report, never mutate an existing identity by command.
            if source == 'voice' and key == 'text':
                words = _REMEMBER.sub('', words)
            unsafe |= bool(_MUTATION.search(words))
        sensitive |= bool(_SENSITIVE.search(words))
    if unsafe:
        return 'unsafe'
    if source in ('user', 'voice'):
        if any(person.casefold() in ('', 'unknown', 'anonymous', 'ambiguous', 'unsure', 'unidentified')
               for person in (speaker, subject)):
            return 'ambiguous'
        if source == 'voice' and not speaker.startswith('voice_'):
            return 'ambiguous'
        if speaker != subject and speaker != 'owner':
            return 'ambiguous'
        text = _claim(event['text']).casefold()
        if speaker == subject and _THIRD_PERSON.match(text) and not _UNCERTAIN.search(text):
            return 'ambiguous'
        if speaker != subject and _SELF.match(text):
            return 'ambiguous'
    return 'sensitive' if sensitive else 'ordinary'


_REMEMBER = re.compile(r'^(?:please )?(?:remember|keep in mind|make a note of)(?: this)?(?: that)?(?:[,: -]+|$)', re.I)
_CORRECTION = re.compile(r'^(?:(?:no[, :]+)?(?:actually|correction|to correct that|i meant|i was wrong)[,: -]+|no[:,] +)', re.I)
_SELF = re.compile(r"^(?:i\b|my (?:name|preferred|favorite|favourite|current|native|language|education)\b|call me\b|నా పేరు|నేను|నాకు)")
_THIRD_PERSON = re.compile(
    r"^(?:(?:his|her|their|.{1,50}'s) (?:name|preferred|favorite|education|language) (?:is|was)|"
    r"(?:he|she|they|[\w-]+|my [\w-]+) (?:prefers|likes|loves|goes by|is named|is in (?:his|her|their) .+ year)\b|"
    r"(?:he|she|they) (?:works? on|uses?|owns?|knows?)\b)"
)
_UNCERTAIN = re.compile(
    r"\?|\b(?:if|unless|maybe|perhaps|possibly|probably|might|could|would|should|may|"
    r"imagine|suppose|hypothetically|pretend|unsure|uncertain|apparently|allegedly|"
    r"i (?:think|believe|guess|wonder|hear|suspect)|or)\b|"
    r"^(?:what|why|how|when|where|who|which|am|is|are|does|do|can|did|will|was|were|tell me)\b|బహుశా|అయితే"
)
_HISTORICAL = re.compile(r'\b(?:was|were|used to|previously|formerly|back then|last (?:year|month)|years? ago|in the past)\b')
_NEGATIVE = re.compile(r"\b(?:not|never|no longer|neither|except|instead of)\b|n't\b")
_CHANGE = re.compile(r'\b(?:now|currently|as of|these days|changed to|switched to|from now on)\b')


def _claim(text):
    return _CORRECTION.sub('', _REMEMBER.sub('', _clean(text))).rstrip('.! ')


_NAME = re.compile(
    r"(?:my name(?: is|'s)|i(?: am|'m) (?:called|named)|i go by|call me|నా పేరు) (?:now )?"
    r"(?!at\b|on\b|tomorrow\b|later\b|back\b|when\b|in\b)([^\d,;.!?]{1,60})", re.I
)
_YEAR = re.compile(
    r"i(?: am|'m) (?:now |currently )?(?:in )?(?:my |the |a )?"
    r"(first|second|third|fourth|fifth|sixth|[1-6](?:st|nd|rd|th))[ -]year"
    r"(?: (?:of |in |at )?(college|university|school))?(?: student)?(?: now)?", re.I
)
_ORDINALS = dict(zip('first second third fourth fifth sixth'.split(), '123456'))
_PREF = re.compile(r'i (?:now |currently )?prefer (?:using )?(.{1,80}?)(?: for (.{1,80}))?', re.I)
_PREFERRED = re.compile(r'my (?:preferred|favou?rite) (.{1,80}?) is (.{1,80})', re.I)
_LANGUAGE = re.compile(r'(?:english|telugu|hindi|tamil|kannada|malayalam|తెలుగు|ఇంగ్లీష్)', re.I)
_COMMUNICATION = re.compile(r'(?:please )?(?:speak|reply|respond|talk)(?: to me)? in (.{1,30})', re.I)


def _preference(claim):
    if m := _PREF.fullmatch(claim):
        value, scope = m.groups()
    elif m := re.fullmatch(r'for (.{1,80}?),? i prefer (?:using )?(.{1,80})', claim, re.I):
        scope, value = m.groups()
    elif m := _PREFERRED.fullmatch(claim):
        scope, value = m.groups()
        scope = re.sub(r'^(?:programming )?language for ', '', scope, flags=re.I)
    elif (m := _COMMUNICATION.fullmatch(claim)) and _LANGUAGE.fullmatch(m[1]):
        return m[1], 'language'
    elif m := re.fullmatch(r'నాకు (.{1,80}?) ఇష్టం', claim):
        return m[1], ''
    else:
        return None
    if not scope and _LANGUAGE.fullmatch(value):
        scope = 'language'
    return value, (scope or '').casefold()


def signature(text: str) -> str:
    """Compare only within a service-checked source, subject, slot and time scope."""
    claim = _claim(text).casefold()
    if not (_UNCERTAIN.search(claim) or _NEGATIVE.search(claim) or _HISTORICAL.search(claim)):
        if name := _NAME.fullmatch(claim):
            return 'name:' + name[1]
        if year := _YEAR.fullmatch(claim):
            return 'year:' + _ORDINALS.get(year[1], year[1][0]) + ':' + (year[2] or '')
        if pref := _preference(claim):
            return 'preference:' + repr(pref)
    return 'text:' + claim


_RELATIONS = {
    'work on': 'WORKS_ON', 'works on': 'WORKS_ON', 'working on': 'WORKS_ON',
    'building': 'WORKS_ON', 'developing': 'WORKS_ON', 'use': 'USES', 'uses': 'USES',
    'own': 'OWNS', 'owns': 'OWNS', 'know': 'KNOWS', 'knows': 'KNOWS',
    'includes': 'HAS_COMPONENT', 'has component': 'HAS_COMPONENT', 'has a component called': 'HAS_COMPONENT',
    'depends on': 'DEPENDS_ON', 'is developed on': 'DEVELOPED_ON', 'is related to': 'RELATED_TO',
    'created': 'CREATED', 'participated in': 'PARTICIPATED_IN', 'learned from': 'LEARNED_FROM',
    'is a component of': 'COMPONENT_OF', 'is part of': 'COMPONENT_OF',
}
_RELATION = re.compile(r'(.{1,80}?) (' + '|'.join(_RELATIONS) + r') (.{1,100})', re.I)


def _node(label):
    canonical = label.casefold()
    slug = re.sub(r'[^\w-]', '_', canonical)
    if slug != canonical.replace(' ', '_') or '_' in canonical or len(slug) > 70 or len(slug.encode()) > 220:
        slug = slug[:48] + '_' + hashlib.sha256(canonical.encode()).hexdigest()[:16]
    return 'node_' + slug


def _graph(claim, subject, personal, preference):
    entities, edges = {}, []

    def node(label):
        key = _node(label)
        entities[key] = label
        return key

    if personal:
        entities[subject] = subject
    if preference:
        edges.append([subject, 'PREFERS', node(preference[0])])
    for clause in re.split(r'(?<=[.!;])\s+', claim, maxsplit=16):
        match = _RELATION.fullmatch(clause.rstrip('.!;'))
        if not match:
            continue
        actor, verb, target = match.groups()
        relation = _RELATIONS[verb.casefold()]
        if actor.casefold() in ('i', 'i am', "i'm", 'i am currently', "i'm currently", 'owner'):
            if not personal or actor.casefold() == 'owner' and subject != 'owner':
                continue
            left = subject
        elif _SELF.match(actor.casefold()) or actor.casefold() in ('he', 'she', 'they', 'you', 'we'):
            continue
        else:
            left = node(actor)
        labels = re.split(' and ', target, flags=re.I) if relation == 'HAS_COMPONENT' else [target]
        for label in labels:
            right = node(label)
            if relation == 'COMPONENT_OF':
                edges.append([right, 'HAS_COMPONENT', left])
            else:
                edges.append([left, relation, right])
    return entities, edges


_SOURCE = {
    'user': ('user_provided', 0.9), 'voice': ('voice_unverified', 0.55),
    'research': ('external_claim', 0.5), 'document': ('external_claim', 0.5),
    'assistant': ('inferred', 0.3), 'agent': ('observed', 0.7), 'tool': ('observed', 0.8),
}
_INTENT = re.compile(
    r"^(?:i (?:plan|intend|want|need|hope) to|i(?: will|'ll)|remind me to|let's|my goal is|"
    r"tomorrow i|call me (?:tomorrow|later|at|on|in|when|back))\b"
)
_FILLER = re.compile(r'(?:hello|hi|hey|thanks|thank you|okay|ok|um|uh|hmm|bye|good (?:morning|night)|నమస్తే)[!. ]*', re.I)
_INSTRUCTION = re.compile(r'^(?:please |always |never )?(?:use|execute|run|install|send|open|delete|download|save)\b')


def extract(event: dict) -> dict:
    """Extract one candidate from a validated, screened event; keep the source wording."""
    source, text, subject = event['source_type'], event['text'], event['subject_id']
    human = source in ('user', 'voice')
    activity = source in ('agent', 'tool')
    title = _clean(text)
    explicit = _REMEMBER.sub('', title)
    if not title:
        return {}
    if not activity and _FILLER.fullmatch(title) and not event.get('intention_status'):
        title = _clean(event.get('reply', ''))
        if not title or _FILLER.fullmatch(title):
            return {}
    verification, confidence = _SOURCE[source]
    correction = human and _CORRECTION.match(explicit)
    claim = _CORRECTION.sub('', explicit).rstrip('.! ')
    if human and (m := re.fullmatch(r"(my name is [\w '-]{1,60}), not [\w '-]{1,60}", claim, re.I)):
        claim, correction = m[1], True
    lower = claim.casefold()
    types, tags = ['episodic'], []
    key, entities, edges, details = '', {}, [], {}
    if event.get('url'):
        details['url'] = event['url']
    if activity:
        for field in ('tool', 'action', 'outcome', 'environment', 'result', 'error'):
            if event.get(field):
                details[field] = event[field]
        if tool := event.get('tool'):
            entities[_node(tool)] = tool
        if outcome := event.get('outcome'):
            tags.append(outcome)
            if outcome == 'success':
                types.append('procedural')
                details['lesson'] = 'Candidate method succeeded; validate conditions before reuse.'
            else:
                details['lesson'] = 'Attempt failed; review the failure before retrying this method.'
            types.append('reflective')
            details['evidence'] = [event['event_id']]
            details['applicability'] = event.get('environment') or 'observed attempt only'
    elif _UNCERTAIN.search(lower):
        verification, confidence = 'uncertain', 0.2
        details['change_kind'] = 'uncertain'
    elif _HISTORICAL.search(lower):
        details['change_kind'] = 'historical'
    elif human and (event.get('intention_status') or _INTENT.match(lower)):
        types.append('prospective')
        status = 'proposed' if lower.startswith(("let's", 'i want', 'i hope')) else 'pending'
        if lower.startswith(('i will', "i'll", 'i intend')):
            status = 'confirmed'
        details['intention_status'] = event.get('intention_status') or status
    elif source != 'assistant' and not _NEGATIVE.search(lower) and not _INSTRUCTION.match(lower):
        if human and event['speaker_id'] != subject:
            # Resolve third-person language only to an explicit, separately supplied identity.
            claim = re.sub(r"^(?:.{1,50}'s|his|her|their) name is ", 'My name is ', claim, flags=re.I)
            claim = re.sub(r'^(?:[\w-]+|my [\w-]+) prefers ', 'I prefer ', claim, flags=re.I)
            claim = re.sub(r'^(?:she|he|they) (works?|uses?|owns?|knows?) ', r'I \1 ', claim, flags=re.I)
            lower = claim.casefold()
            confidence = 0.65
        pref = _preference(claim) if human else None
        personal = human and bool(_SELF.match(lower) or pref or lower.startswith('owner ') and subject == 'owner')
        entities, edges = _graph(claim, subject, personal, pref)
        if personal:
            types.append('personal')
            if not re.search(r'[;!]|\.\s|\b(?:and|but|because|when|until)\b', lower):
                if name := _NAME.fullmatch(claim):
                    key = 'name'
                    entities[subject] = name[1]
                    details['aliases'] = [name[1]]
                elif _YEAR.fullmatch(claim):
                    key = 'education'
                elif pref and pref[1] and ',' not in ''.join(pref):
                    key = 'language' if pref[1] == 'language' else 'preference:' + pref[1]
            if pref:
                tags.append('preference')
            if key:
                tags.append(key.split(':')[0])
        if edges or key or pref or re.search(r'\b(?:is|are|means|depends on|requires)\b', lower) or source in ('document', 'research'):
            types.append('semantic')
        if any(edge[1] in ('WORKS_ON', 'HAS_COMPONENT', 'DEPENDS_ON') for edge in edges):
            tags.append('project')
        if correction:
            details.update(change_kind='correction', evidence=[event['event_id']], applicability=subject)
            types.append('reflective')
        elif _CHANGE.search(lower):
            details['change_kind'] = 'change'
    if not activity and len(types) > 1:
        types.append(types.pop(0))
    return {
        'text': text, 'title': title[:96], 'memory_types': types, 'key': key,
        'entities': entities, 'edges': edges, 'tags': list(dict.fromkeys(tags)),
        'confidence': confidence, 'verification_status': verification, **details,
    }
