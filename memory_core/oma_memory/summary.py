"""Local boundary for background summaries. No model output becomes an authoritative fact."""
import re

from . import policy

MODEL = 'nvidia/nemotron-3.5-lightning-30b-a3b'
KINDS = ('Topic', 'Request', 'Decision', 'Preference', 'Follow-up', 'Lesson')
_EXCLUDE = re.compile(
    r'\b(?:my name|call me|i live|i am from|my family|my friend|my address|location|contact|'
    r'address|account|keys?|tokens?|email|phone|login|codeword|confidential|secret|private)\b|'
    r'\d{5}|[\w-]{32}|://|@|/home/|[\x00-\x08\x0b-\x1f]', re.I)
_WORD = re.compile(r'[\wఀ-౿]{3,}')
_SKIP = set('the and you your was were for from with this that have has had how about what would could '
            'should please user asked request wants want can are into make not'.split())
_DECISION = re.compile(r'\b(?:decided|decision|chose|chosen|agreed|settled on|go with)\b')
_OUTCOME = re.compile(r'\b(?:completed|finished|resolved|fixed|successfully|done|decided)\b')
_DIRECTIONS = (('mute', 'unmute'), ('enable', 'disable'), ('start', 'stop'), ('open', 'close'))


def eligible(record):
    if (record['status'] != 'active' or record['sensitivity'] != 'ordinary'
            or record['source_type'] != 'user' or record['subject_id'] != 'owner'
            or record['speaker_id'] != 'owner' or record['key'] in ('name', 'education')
            or record.get('change_kind') == 'historical'):
        return False
    text = record['text']
    if len(text) > 1200 or _EXCLUDE.search(text):
        return False
    return policy.screen({'source_type': 'user', 'speaker_id': 'owner', 'text': text}) == 'ordinary'


def candidates(sources, lookup):
    rows = []
    size = 0
    for mid in dict.fromkeys(sources.values()):
        if not mid:
            continue
        record = lookup(mid)
        if eligible(record):
            size += len(record['text'].encode())
            if size > 16000:
                break
            rows.append(record)
            if len(rows) == 48:
                break
    return rows


def validate(result, rows):
    """Translate prompt-local citation numbers to live IDs; reject ungrounded/unsafe output."""
    if not isinstance(result, dict) or set(result) != {'highlights'}:
        raise ValueError('invalid summary')
    highlights = result['highlights']
    if not isinstance(highlights, list) or not 1 <= len(highlights) <= 6:
        raise ValueError('invalid highlight count')
    checked = []
    for item in highlights:
        if not isinstance(item, dict) or set(item) != {'kind', 'summary', 'sources'}:
            raise ValueError('invalid highlight')
        refs = item['sources']
        if (not isinstance(refs, list) or not 1 <= len(refs) <= 8
                or not all(type(i) is int and 1 <= i <= len(rows) for i in refs)):
            raise ValueError('invalid citation')
        evidence = [rows[i - 1] for i in dict.fromkeys(refs)]
        text = item['summary']
        if (item['kind'] not in KINDS or not isinstance(text, str) or not 1 <= len(text) <= 360
                or not text.isprintable() or _EXCLUDE.search(text) or re.search(r'[<>\[\]`]', text)
                or policy.screen({'source_type': 'assistant', 'text': text}) != 'ordinary'):
            raise ValueError('unsafe summary')
        # Inline citation numbers are prompt-local, not facts or permanent references.
        suffix = re.search(r', citing sources? \d+(?:(?:, | and )\d+)*\.?$', text, re.I)
        if suffix:
            if set(map(int, re.findall(r'\d+', suffix[0]))) != set(refs):
                raise ValueError('inconsistent citation')
            text = text[:suffix.start()] + '.'
        original = ' '.join(r['text'] for r in evidence).casefold()
        words = set(_WORD.findall(text.casefold())) - _SKIP
        original_words = set(_WORD.findall(original))
        if (not words.intersection(original_words)
                or not set(re.findall(r'\d+', text)) <= set(re.findall(r'\d+', original))
                or not set(_OUTCOME.findall(text.casefold())) <= set(_OUTCOME.findall(original))):
            continue
        if any(words.intersection(pair) and words.intersection(pair) != original_words.intersection(pair)
               for pair in _DIRECTIONS):
            continue
        kind = item['kind']
        if kind == 'Decision' and not _DECISION.search(original):
            kind = 'Topic'
        checked.append({'kind': kind, 'summary': text, 'sources': [r['memory_id'] for r in evidence]})
    if not checked:
        raise ValueError('no supported highlights')
    return {'model': MODEL, 'highlights': checked, 'omitted': len(highlights) - len(checked)}
