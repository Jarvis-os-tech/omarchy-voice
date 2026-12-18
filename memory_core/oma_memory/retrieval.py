"""Disposable RAM indexes. The service serializes updates and owns the immutable records."""
import re
import unicodedata
from collections import Counter, defaultdict, deque
from datetime import UTC, datetime, timedelta
from heapq import nlargest
from itertools import chain

from .notes import instant
from .policy import screen

# Python's \w drops Telugu vowel signs. Keep them, as well as command and version punctuation.
_WORD = re.compile(r'[\wఀ-౿]+(?:[./:-][\wఀ-౿]+)*(?:\+\+|#)?')
_STOP = set('a an the and for my me i we our is are did do does was were to in of at about on '
            'what when how where which who tell please can you that this it then more again '
            'నా నేను నాకు ఏ ఏది ఏమిటి ఏంటి గురించి చెప్పు ఎక్కడ ఎలా ఏమి అది na naku enti'.split())
# Local concept expansion, not a general translation model. Keep exact matches separate.
_GROUPS = (
    'name named called పేరు పేరే peru', 'language languages భాష భాషలు bhasha',
    'prefer prefers preferred preference preferences like likes love favorite favourite ఇష్టం ఇష్టమైన ishtam',
    'education study studying college university school చదువు కాలేజీ కళాశాల chaduvu',
    'year years సంవత్సరం ఏడాది', 'project projects ప్రాజెక్ట్ ప్రాజెక్టు ప్రాజెక్టులు',
    'work works working works_on పని పనిచేస్తున్నాను', 'use uses using వాడే వాడుతున్నాను ఉపయోగిస్తుంది',
    'owns own owned device devices పరికరం', 'depends depends_on dependency dependencies requires',
    'component components has_component contains includes భాగం భాగాలు',
    'related related_to connection connected relationship relationships సంబంధం',
    'remind reminder reminders task tasks pending todo plan plans planned గుర్తు పనులు చేయాలి',
    'install installation installed installing setup ఇన్స్టాల్', 'command commands procedure steps workflow ఆదేశం',
    'fail failed failure error errors broke broken విఫలమైంది లోపం',
    'success successful succeeded worked విజయవంతమైంది', 'lesson lessons learned learnt నేర్చుకున్నాను',
    'talk conversation discussed discussion మాట్లాడాము', 'voice speech వాయిస్ స్వరం',
    'memory memories జ్ఞాపకం జ్ఞాపకాలు మెమరీ', 'python పైథాన్', 'telugu తెలుగు', 'english ఇంగ్లీష్',
)
_CONCEPT = {word: group.split()[0] for group in _GROUPS for word in group.split()}
_RELATIONS = {'work': 'WORKS_ON', 'use': 'USES', 'prefer': 'PREFERS', 'owns': 'OWNS',
              'depends': 'DEPENDS_ON', 'component': 'HAS_COMPONENT', 'related': 'RELATED_TO'}
_INTENTS = {'personal': {'name', 'education', 'prefer', 'language'}, 'prospective': {'remind'},
            'procedural': {'command', 'install', 'success'}, 'episodic': {'talk', 'fail'},
            'reflective': {'lesson'}, 'semantic': {'project', 'component', 'depends'}}
_FIELDS = ('reply', 'action', 'tool', 'environment', 'outcome', 'result', 'error', 'lesson',
           'applicability', 'intention_status', 'url')


def _normalize(text):
    return unicodedata.normalize('NFC', text.casefold()).strip()


def _terms(words, hybrid=True):
    terms = set(words) - _STOP
    if hybrid:
        terms |= {'~' + _CONCEPT[t] for t in terms if t in _CONCEPT}
    return terms


def _keys(record):
    fields = [record['text'], record['title'], record['key'], record['observed_at'][:10],
              *record['tags'], *record['entities'].values(), *record.get('aliases', ())]
    fields.extend(record[k] for k in _FIELDS if record.get(k))
    fields.extend(rel for _, rel, _ in record['edges'])
    terms = _terms(_WORD.findall(_normalize(' '.join(fields))))
    if 'prospective' in record['memory_types']:
        terms.add('~remind')
    if 'procedural' in record['memory_types']:
        terms.add('~command')
    if 'reflective' in record['memory_types']:
        terms.add('~lesson')
    return terms


def _visible(record, at, historical):
    end = record['valid_until']
    return ((record['status'] == 'active' or historical) and record['valid_from'] <= at
            and (not end or at < end))


def _shareable(record, conversation):
    if record.get('change_kind') in ('historical', 'uncertain'):
        return False
    if record['sensitivity'] != 'ordinary' or record['speaker_id'] != record['subject_id']:
        return False
    if record['source_type'] == 'user':
        return record['speaker_id'] == 'owner' and record['verification_status'] == 'user_provided'
    return (record['source_type'] == 'voice' and record['verification_status'] == 'voice_unverified'
            and record['speaker_id'].startswith('voice_') and conversation == record['conversation_id'])


def _bounds(value, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f'expected integer from 1 to {maximum}')


def _provenance(record):
    return {k: record[k] for k in ('memory_id', 'observed_at', 'source_type', 'valid_from',
                                   'valid_until', 'status', 'confidence', 'verification_status')} | {
        'source_refs': record['source_refs'].copy()}


def _render(record, level, share, words):
    text = record['text']
    if level == 0:
        return (text if share else record['title'])[:96]
    if not share:
        for k in _FIELDS:
            if record.get(k) and (level == 2 or k in ('reply', 'outcome', 'result', 'error', 'intention_status')):
                text += f'\n{k}: {record[k]}'
    if level == 2 or len(text) <= 384:
        return text
    # Prefer an extract near the match over a long unrelated preamble.
    offset = next((m.start() for m in _WORD.finditer(text) if _normalize(m[0]) in words), 0)
    start = max(0, min(offset - 96, len(text) - 384))
    return ('…' if start else '') + text[start:start + 384] + ('…' if start + 384 < len(text) else '')


def _assemble(records, level, budget, limit, share, words):
    rows, seen = [], set()
    for record in records:
        if share:
            # A private alias, assistant reply or graph edge must not cause a public hit.
            if words and not (words & _terms(_WORD.findall(_normalize(record['text'])))):
                continue
            event = {k: record[k] for k in ('text', 'source_type', 'speaker_id', 'subject_id')}
            if screen(event) != 'ordinary':
                continue
        for actual in range(level, -1, -1):
            text = _render(record, actual, share, words)
            # Provider-independent text estimate; count UTF-8 bytes, not just code points.
            tokens = (len(text.encode()) + 2) // 3
            if tokens <= budget:
                break
        else:
            continue
        key = (record['subject_id'], _normalize(text))
        if key in seen:
            continue
        seen.add(key)
        row = {'memory_id': record['memory_id'], 'text': text}
        if not share:
            row.update(_provenance(record), level=actual, tokens=tokens,
                       subject_id=record['subject_id'], memory_types=record['memory_types'].copy())
            if actual == 2 and record.get('url'):
                row['url'] = record['url']
        rows.append(row)
        budget -= tokens
        if len(rows) == limit or not budget:
            break
    return rows


class _Query:
    def __init__(self, query, hybrid, as_of=None, clock=None, conversation=''):
        self.historical = as_of is not None
        now = instant(as_of).astimezone(UTC) if self.historical else (
            clock().astimezone(UTC) if clock else datetime.now(UTC))
        self.at = now.isoformat()
        self.words = _WORD.findall(_normalize(query))[:32]
        self.terms = _terms(self.words, hybrid)
        concepts = {t[1:] for t in self.terms if t.startswith('~')}
        self.relations = {_RELATIONS[c] for c in concepts if c in _RELATIONS}
        self.types = {name for name, cues in _INTENTS.items() if concepts & cues}
        self.personal = bool({'my', 'నా', 'నాకు', 'naku'} & set(self.words))
        self.conversation = conversation
        self.date = None
        self.date_terms = set()
        if hybrid:
            for term, days in (('today', 0), ('ఈరోజు', 0), ('yesterday', 1), ('నిన్న', 1)):
                if term in self.terms:
                    self.terms.remove(term)
                    self.date = now.astimezone().date() - timedelta(days=days)
                    if not self.terms:
                        # A local calendar day may span multiple UTC posting lists.
                        start_utc = datetime.combine(self.date, datetime.min.time()).astimezone(UTC).date()
                        end_utc = datetime.combine(self.date, datetime.max.time()).astimezone(UTC).date()
                        self.date_terms = {(start_utc + timedelta(days=i)).isoformat()
                                           for i in range((end_utc - start_utc).days + 1)}
                    break

    def accepts(self, record, turns=False):
        if self.personal and 'personal' in record['memory_types'] and record['subject_id'] != 'owner':
            if record['source_type'] != 'voice' or record['conversation_id'] != self.conversation:
                return False
        if not turns and not self.historical and record.get('change_kind') in ('historical', 'uncertain'):
            return False
        return (_visible(record, self.at, self.historical)
                and (not self.date or instant(record['observed_at']).astimezone().date() == self.date))


class Index:
    def __init__(self, *, clock=None):
        self._clock = clock
        self._records = {}
        self._postings = defaultdict(dict)
        self._nodes = defaultdict(dict)
        self._names = defaultdict(Counter)
        self._recent = {}
        self._focus = {}

    @staticmethod
    def _labels(record):
        for node, label in record['entities'].items():
            yield node, _normalize(label)
        for alias in record.get('aliases', ()):
            yield record['subject_id'], _normalize(alias)

    def add(self, record):
        mid = record['memory_id']
        self.remove(mid)
        if record['status'] not in ('active', 'superseded'):
            return
        self._records[mid] = record
        for term in _keys(record):
            self._postings[term][mid] = None
        for node in record['entities']:
            self._nodes[node][mid] = None
        for node, label in self._labels(record):
            self._names[label][node] += 1
        if record['status'] != 'active':
            return
        conversation = record['conversation_id']
        self._focus.pop(conversation, None)
        window = self._recent.setdefault(conversation, [])
        window.append(mid)
        window.sort(key=lambda k: self._records[k]['observed_at'])
        if len(window) > 10:
            # Keep one unresolved commitment even when short follow-ups push it out.
            older = self._records[window[0]]
            pinned = ('prospective' in older['memory_types'] and
                      older.get('intention_status', 'pending') in ('pending', 'confirmed'))
            window.pop(1 if pinned else 0)
        if len(self._recent) > 128:
            oldest = min(self._recent, key=lambda c: self._records[self._recent[c][-1]]['observed_at'])
            del self._recent[oldest]
            self._focus.pop(oldest, None)

    def remove(self, memory_id):
        record = self._records.pop(memory_id, None)
        if not record:
            return
        for index, keys in ((self._postings, _keys(record)), (self._nodes, record['entities'])):
            for key in keys:
                del index[key][memory_id]
                if not index[key]:
                    del index[key]
        for node, label in self._labels(record):
            counts = self._names[label]
            counts[node] -= 1
            if not counts[node]:
                del counts[node]
            if not counts:
                del self._names[label]
        conversation = record['conversation_id']
        if self._focus.get(conversation) == memory_id:
            del self._focus[conversation]
        window = self._recent.get(conversation)
        if window and memory_id in window:
            window.remove(memory_id)
            if not window:
                del self._recent[conversation]
                self._focus.pop(conversation, None)

    def _resolve(self, name, query):
        if name in self._nodes:
            return name
        label = _normalize(name)
        found = None
        for node in self._names.get(label, ()):
            for mid in reversed(self._nodes.get(node, {})):
                record = self._records[mid]
                if query.accepts(record) and (node, label) in self._labels(record):
                    if found:
                        raise ValueError('ambiguous entity; use its ID')
                    found = node
                    break
        return found

    def entity(self, entity):
        q = _Query('', False, clock=self._clock)
        node = self._resolve(entity, q)
        aliases, newest = set(), None
        for mid in self._nodes.get(node, ()):
            record = self._records[mid]
            if not q.accepts(record):
                continue
            if record['subject_id'] == node:
                aliases.update(record.get('aliases', ()))
            if not newest or record['observed_at'] > newest['observed_at']:
                newest = record
        if newest:
            return {'entity_id': node, 'label': newest['entities'][node], 'aliases': sorted(aliases)}
        return None

    def _walk(self, node, q, depth, limit):
        pending = deque([(node, 1)])
        visited, emitted = {node}, set()
        while pending:
            node, hop = pending.popleft()
            for mid in reversed(self._nodes.get(node, {})):
                record = self._records[mid]
                if not q.accepts(record):
                    continue
                for a, rel, b in record['edges']:
                    edge = (mid, a, rel, b)
                    if node not in (a, b) or edge in emitted:
                        continue
                    emitted.add(edge)
                    yield record, a, rel, b, hop
                    if len(emitted) == limit:
                        return
                    neighbor = b if a == node else a
                    if hop < depth and neighbor not in visited:
                        visited.add(neighbor)
                        pending.append((neighbor, hop + 1))

    def graph(self, entity, *, depth=2, limit=30, as_of=None):
        _bounds(depth, 4)
        _bounds(limit, 100)
        q = _Query('', False, as_of, self._clock)
        node = self._resolve(entity, q)
        return [dict(_provenance(r), from_id=a, relation=rel, to_id=b, depth=hop)
                for r, a, rel, b, hop in self._walk(node, q, depth, limit)]

    def _related(self, q):
        scores = {}
        if not q.relations:
            return scores
        # Match longest named spans first; an ambiguous name must not link two profiles.
        roots = set()
        for size in range(min(6, len(q.words)), 0, -1):
            for i in range(len(q.words) - size + 1):
                name = ' '.join(q.words[i:i + size])
                if name in self._nodes or len(self._names.get(name, ())) == 1:
                    node = self._resolve(name, q)
                    if node:
                        roots.add(node)
            if roots:
                break
        for node in sorted(roots)[:4]:
            for r, _, relation, _, hop in self._walk(node, q, 2, 48):
                mid = r['memory_id']
                bonus = 4 if relation in q.relations else 0
                scores[mid] = max(scores.get(mid, 0), bonus + 3 / hop)
        return scores

    def _matches(self, q, conversation, share):
        scores = {} if share else self._related(q)
        weights = []
        for term in (q.terms or q.date_terms):
            hits = self._postings.get(term)
            if not hits:
                continue
            weight = 2 if term.startswith('~') else 3
            weights.append((hits, weight + (len(hits) * 50 < len(self._records))))
            # Bound reranking for common words; rare terms keep their own candidate pool.
            accepted = 0
            for mid in reversed(hits):
                record = self._records[mid]
                if not q.accepts(record) or (share and not _shareable(record, conversation)):
                    continue
                scores.setdefault(mid, 0)
                accepted += 1
                if accepted == 2048:
                    break
        # Score the full query even for old hits rescued by a rare name or command.
        for mid in scores:
            for hits, weight in weights:
                if mid in hits:
                    scores[mid] += weight
        return scores

    def _rank(self, scores, q, conversation, limit):
        def rank(mid):
            record = self._records[mid]
            score = scores[mid] + record['confidence']
            score += bool(q.types.intersection(record['memory_types']))
            score += 0.5 * (conversation == record['conversation_id'])
            score += 0.75 * (record['verification_status'] in ('user_provided', 'observed'))
            score -= 1.5 * (record['verification_status'] in ('inferred', 'uncertain'))
            return score, record['observed_at'], mid

        return (self._records[mid] for mid in nlargest(limit * 4, scores, key=rank))

    def _recent_matches(self, conversation, q, share, turns=False):
        tail = reversed(self._recent.get(conversation, ()))
        if not q.terms and not q.date and conversation in self._focus:
            focus = self._focus[conversation]
            recent = chain((focus,), (mid for mid in tail if mid != focus))
        else:
            recent = tail
        for mid in recent:
            record = self._records[mid]
            if not q.accepts(record, turns) or (share and not _shareable(record, conversation)):
                continue
            # A recent inference alone should not hide better evidence in long-term memory.
            if not turns and q.terms and record['verification_status'] in ('inferred', 'external_claim'):
                continue
            enough = any if turns else all
            if not q.terms or enough(mid in self._postings.get(term, ()) for term in q.terms):
                yield record

    def working(self, conversation_id, query='', budget=512):
        _bounds(budget, 8192)
        q = _Query(query, True, clock=self._clock, conversation=conversation_id)
        recent = self._recent_matches(conversation_id, q, False, turns=True)
        return _assemble(recent, 1, budget, 10, False, q.terms)

    def search(self, query, *, conversation_id='', level=1, budget=512, limit=8,
               share=False, as_of=None, hybrid=True):
        _bounds(limit, 100)
        _bounds(budget, 8192)
        if type(level) is not int or level not in (0, 1, 2):
            raise ValueError('level must be 0, 1 or 2')
        q = _Query(query, hybrid, as_of, self._clock, conversation_id)
        if not q.historical and q.terms:
            self._focus.pop(conversation_id, None)
        if conversation_id and not q.historical and not q.relations:
            recent = self._recent_matches(conversation_id, q, share)
            rows = _assemble(recent, level, budget, limit, share, q.terms)
            if rows:
                return rows
        scores = self._matches(q, conversation_id, share)
        ranked = self._rank(scores, q, conversation_id, limit)
        rows = _assemble(ranked, level, budget, limit, share, q.terms)
        if rows and conversation_id in self._recent and not q.historical:
            mid = rows[0]['memory_id']
            if self._records[mid]['conversation_id'] == conversation_id:
                self._focus[conversation_id] = mid
        return rows
