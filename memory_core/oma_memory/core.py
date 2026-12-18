"""Single-owner state machine. The daemon serializes all calls, including maintenance."""
import os
import time
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from . import notes, policy, summary
from .retrieval import Index
from .vault import CATEGORIES, IntegrityError, Vault, digest

SOURCES = set(notes.SOURCES)
FIELDS = {'text', 'reply', 'source_type', 'event_id', 'speaker_id', 'subject_id', 'turn_id',
          'conversation_id', 'tool', 'outcome', 'result', 'error', 'url', 'environment',
          'intention_status', 'action', 'sensitivity', 'observed_at'}
RELATIONS = {'OWNS', 'USES', 'PREFERS', 'KNOWS', 'WORKS_ON', 'DEPENDS_ON', 'RELATED_TO',
             'CREATED', 'PARTICIPATED_IN', 'LEARNED_FROM', 'HAS_COMPONENT', 'DEVELOPED_ON'}


def uid(prefix):
    return prefix + '_' + uuid.uuid4().hex


def now():
    return datetime.now(timezone.utc)


def slot(r):
    return r['subject_id'], r['source_type'], r['speaker_id'], r['key']


def fingerprint(r):
    return (*slot(r), r['sensitivity'], r.get('change_kind') in ('uncertain', 'historical'),
            policy.signature(r['text']), *(r.get(k) for k in ('tool', 'action', 'environment',
            'outcome', 'result', 'error', 'url', 'intention_status', 'reply')))


def check_id(value):
    if not isinstance(value, str) or not notes.ID.fullmatch(value) or len(value.encode()) > 220:
        raise ValueError('invalid identifier')
    return value


class Core:
    def __init__(self, root, *, clock=now, recover=False):
        self.clock = clock
        self.vault = Vault(root, recover=recover)
        self.index = Index(clock=clock)
        self.records = {}
        self.days = {}
        self.summary_queue = set()
        self.receipts = {}
        self.duplicates = {}
        self.current = {}
        self.entities = Counter()
        self.pending = {}
        self.trash = set()
        self.failures = 0
        self.timings = {}
        self.last_error = None
        self.healthy = True
        try:
            start = time.perf_counter()
            self._load()
            self.timings['rebuild_ms'] = (time.perf_counter() - start) * 1000
            self.maintain()
        except BaseException:
            self.close()
            raise

    def close(self):
        self.pending.clear()
        self.vault.close()

    def _load(self):
        records = []
        for folder in [c.title() for c in CATEGORIES] + ['Trash']:
            for path in self.vault.notes(folder):
                records.append(notes.load_memory(path, self.vault.read(path)))
        for r in sorted(records, key=lambda item: item['observed_at']):
            if r['memory_id'] in self.records or (r['status'] == 'active' and r['key'] and slot(r) in self.current):
                raise IntegrityError('duplicate memory or conflicting current facts')
            self._index(r)
        expected = {f'Entities/{key}.md' for key in self.entities}
        if expected != set(self.vault.notes('Entities')) or any(
                self.vault.read(f'Entities/{k}.md') != notes.entity(k) for k in self.entities):
            raise IntegrityError('inconsistent entity references')
        for path in self.vault.notes('Daily'):
            day, sources, raw, brief = notes.load_day(path, self.vault.read(path), self.records.__getitem__)
            if raw is None and not brief:
                self.summary_queue.add(day)
            if day in self.days:
                raise IntegrityError('duplicate daily file')
            self.days[day] = path
            for ref, mid in sources.items():
                if ref in self.receipts or (mid and (mid not in self.records or self.records[mid]['status'] != 'active')):
                    raise IntegrityError('invalid event ledger')
                self.receipts[ref] = (day, mid)
        for mid, r in self.records.items():
            expected = mid if r['status'] == 'active' else None
            for ref in r['source_refs']:
                if ref not in self.receipts or self.receipts[ref][1] != expected:
                    raise IntegrityError('missing source or invalid deletion marker')

    def _index(self, r):
        mid = r['memory_id']
        self.records[mid] = r
        if r['status'] == 'active':
            self.entities.update(r['entities'].keys())
            self.duplicates[fingerprint(r)] = mid
            if r['key']:
                self.current[slot(r)] = mid
        else:
            self.trash.add(mid)
        if r['status'] != 'deleted':
            self.index.add(r)

    def _unindex(self, r):
        mid = r['memory_id']
        self.index.remove(mid)
        del self.records[mid]
        if r['status'] == 'active':
            self.entities.subtract(r['entities'].keys())
            for k in r['entities']:
                if not self.entities[k]:
                    del self.entities[k]
            self.duplicates.pop(fingerprint(r), None)
            if r['key']:
                self.current.pop(slot(r), None)
        self.trash.discard(mid)

    def _day(self, day):
        if day not in self.days:
            return {}, []
        path = self.days[day]
        return notes.load_day(path, self.vault.read(path), self.records.__getitem__)[1:3]

    def _commit(self, updates, *, event=None, day=None, consolidate=False):
        changes, paths, ledger = {}, {}, {}
        affected = defaultdict(dict)
        counts = Counter()
        if day:
            affected[day] = {}
        if event:
            affected[day][event['event_id']] = None
        for mid, new in updates.items():
            old = self.records.get(mid)
            if old:
                if self.vault.read(notes.filename(old)) != notes.memory(old):
                    raise IntegrityError('unexpected external modification')
                changes[notes.filename(old)] = None
                if old['status'] == 'active':
                    counts.subtract(old['entities'].keys())
            if new:
                payload = notes.memory(new)
                path = notes.filename(new)
                if notes.load_memory(path, payload) != new:
                    raise IntegrityError('invalid staged memory')
                changes[path] = payload
                if new['status'] == 'active':
                    counts.update(new['entities'].keys())
            if (old and old['status'] == 'active') or (new and new['status'] == 'active'):
                for ref in (new or old)['source_refs']:
                    source_day = self.receipts[ref][0] if ref in self.receipts else day
                    affected[source_day][ref] = mid if new and new['status'] == 'active' else None
        for key, delta in counts.items():
            count = self.entities[key] + delta
            if not count or not self.entities[key]:
                changes[f'Entities/{key}.md'] = notes.entity(key) if count else None

        def lookup(mid):
            return updates[mid] if mid in updates else self.records[mid]

        for date, refs in affected.items():
            sources, raw = self._day(date)
            sources.update(refs)
            if consolidate:
                for item in raw or ():
                    ref = item['event_id']
                    mid = sources[ref]
                    if mid and ref not in lookup(mid)['source_refs']:
                        raise IntegrityError('consolidation reference mismatch')
                    if not mid and policy.extract(item):
                        raise IntegrityError('unclassified event; review before retiring')
                raw = None
            elif raw is not None:
                raw = [e for e in raw if e['event_id'] not in refs or refs[e['event_id']]]
                if event and day == date:
                    raw.append(event)
                    if len(raw) > 1 and raw[-2]['observed_at'] > event['observed_at']:
                        raw.sort(key=lambda e: e['observed_at'])
            path, payload = notes.daily(date, sources, raw, lookup)
            notes.load_day(path, payload, lookup)
            if date in self.days and path != self.days[date]:
                changes[self.days[date]] = None
            changes[path] = payload
            paths[date] = path
            ledger.update({ref: (date, mid) for ref, mid in refs.items()})
        self.vault.commit(changes)
        # No reads can observe the interval between disk commit and index publication.
        self.healthy = False
        for mid in updates:
            if mid in self.records:
                self._unindex(self.records[mid])
        for new in updates.values():
            if new:
                self._index(new)
        self.days.update(paths)
        # Every source mutation renders without the old AI brief, including forget and restore.
        self.summary_queue.update(d for d, path in paths.items() if not path.endswith('/' + d + '.md'))
        self.receipts.update(ledger)
        self.healthy = True

    def _snapshot(self, day):
        path = self.days[day]
        data = self.vault.read(path)
        _, sources, raw, brief = notes.load_day(path, data, self.records.__getitem__)
        if raw is not None or brief:
            raise ValueError('not awaiting summary')
        rows = summary.candidates(sources, self.records.__getitem__)
        return digest(data), sources, rows

    def summary_job(self):
        while self.summary_queue:
            day = max(self.summary_queue)
            revision, _, rows = self._snapshot(day)
            if rows:
                return {'day': day, 'revision': revision, 'items': [r['text'] for r in rows]}
            self.summary_queue.remove(day)
        return None

    def publish_summary(self, day, revision, result):
        if day not in self.summary_queue:
            raise ValueError('summary no longer needed')
        current, sources, rows = self._snapshot(day)
        if current != revision:
            raise ValueError('stale snapshot')
        brief = summary.validate(result, rows)
        path, payload = notes.daily(day, sources, None, self.records.__getitem__, brief)
        notes.load_day(path, payload, self.records.__getitem__)
        self.vault.commit({path: payload})
        self.summary_queue.remove(day)
        return {'highlights': len(brief['highlights']), 'omitted': brief['omitted'], 'records_considered': len(rows)}

    def maintain(self):
        current = self.clock()
        self.pending = {k: v for k, v in self.pending.items() if v[0] > current}
        expired = {mid: None for mid in self.trash if notes.instant(self.records[mid]['purge_after']) <= current}
        if expired:
            self._commit(expired)
        day = current.astimezone().date().isoformat()
        if day not in self.days:
            self._commit({}, day=day)
        for d, path in sorted(self.days.items()):
            if d < day and path.endswith('/' + d + '.md'):
                self.consolidate(d)
        return {'purged': len(expired), 'day': day}

    def consolidate(self, day):
        if day not in self.days or day >= self.clock().astimezone().date().isoformat():
            raise ValueError('expected a past day')
        start = time.perf_counter()
        if self.days[day].endswith('/' + day + '.md'):
            self._commit({}, day=day, consolidate=True)
            self.timings['consolidation_ms'] = (time.perf_counter() - start) * 1000
        return self.days[day]

    def _prepare(self, event):
        if not isinstance(event, dict) or event.keys() - FIELDS:
            raise ValueError('invalid event fields')
        if any(not isinstance(v, str) or not 0 < len(v) <= 4096 or '\0' in v for v in event.values()):
            raise ValueError('invalid event value')
        if not event.get('text', '').strip():
            raise ValueError('empty event')
        e = dict(event)
        source = e.setdefault('source_type', 'user')
        if source not in SOURCES:
            raise ValueError('invalid source')
        for key, choices in (
            ('outcome', {'success', 'failure'}),
            ('intention_status', {'proposed', 'confirmed', 'pending', 'completed', 'canceled', 'expired'}),
            ('sensitivity', {'ordinary', 'sensitive'}),
        ):
            if key in e and e[key] not in choices:
                raise ValueError('invalid classification')
        if 'outcome' in e and source not in ('tool', 'agent'):
            raise ValueError('not an activity')
        if source == 'voice' and not e.get('speaker_id', '').startswith('voice_'):
            raise ValueError('unverified voice identity required')
        e.setdefault('speaker_id', 'owner' if source == 'user' else source)
        e.setdefault('subject_id', e['speaker_id'])
        e.setdefault('conversation_id', 'local')
        e.setdefault('turn_id', 'local')
        if 'event_id' not in e:
            e['event_id'] = uid('evt')
        for key in ('speaker_id', 'subject_id', 'conversation_id', 'turn_id', 'event_id'):
            check_id(e[key])
        if any(e[key].startswith('node_') for key in ('speaker_id', 'subject_id')):
            raise ValueError('reserved entity namespace')
        if source != 'user' and (e['speaker_id'] == 'owner' or e['subject_id'] == 'owner'):
            raise ValueError('untrusted owner claim')
        if source == 'voice' and e['speaker_id'] != e['subject_id']:
            raise ValueError('ambiguous voice identity')
        observed = notes.instant(e['observed_at']) if 'observed_at' in e else self.clock()
        if observed > self.clock():
            raise ValueError('future observation')
        e['observed_at'] = observed.astimezone(timezone.utc).isoformat()
        return e

    def record(self, event, *, replace=None, version=None, link=None, approved=False):
        e = self._prepare(event)
        ref = e['event_id']
        if ref in self.receipts:
            return {'operation': 'NO_CHANGE', 'memory_id': self.receipts[ref][1]}
        verdict = policy.screen(e)
        if ref in self.pending and self.pending[ref][0] > self.clock():
            return {'operation': 'REQUEST_CONFIRMATION', 'event_id': ref, 'reason': 'sensitive'}
        if verdict in ('secret', 'unsafe'):
            return {'operation': 'REJECTED', 'reason': verdict}
        if verdict == 'ambiguous' or (e['subject_id'] == 'owner' and e['speaker_id'] != 'owner'):
            return {'operation': 'REQUEST_CONFIRMATION', 'reason': 'clarify identity'}
        sensitive = verdict == 'sensitive' or e.get('sensitivity') == 'sensitive'
        if replace and self.require(replace, version, active=True)['sensitivity'] == 'sensitive':
            sensitive = True
        if sensitive and not approved:
            current = self.clock().astimezone(timezone.utc)
            self.pending = {k: v for k, v in self.pending.items() if v[0] > current}
            if len(self.pending) >= 32:
                raise ValueError('consent queue full')
            self.pending[ref] = (current + timedelta(minutes=5), e, replace, version, link)
            return {'operation': 'REQUEST_CONFIRMATION', 'event_id': ref, 'reason': 'sensitive'}
        data = policy.extract(e)
        day = notes.instant(e['observed_at']).astimezone().date().isoformat()
        if data and not data['title'].strip():
            raise ValueError('empty normalized text')
        if not data:
            if replace or link:
                raise ValueError('no replacement content')
            self._commit({}, event=e, day=day)
            return {'operation': 'NO_CHANGE', 'event_id': ref}
        if link:
            a, rel, b = link
            if rel not in RELATIONS or a not in self.entities or b not in self.entities:
                raise ValueError('unknown relation or entity')
            data.update(entities={k: self.index.entity(k)['label'] for k in (a, b)},
                        edges=[[a, rel, b]], key='', memory_types=['semantic'])
        stamp = self.clock().astimezone(timezone.utc).isoformat()
        r = {**data, **{k: e[k] for k in ('speaker_id', 'subject_id', 'conversation_id', 'turn_id',
             'source_type', 'observed_at')}, 'memory_id': uid('mem'), 'created_at': stamp,
             'updated_at': stamp, 'valid_from': e['observed_at'], 'valid_until': None,
             'sensitivity': 'sensitive' if sensitive else 'ordinary', 'status': 'active',
             'version': 1, 'source_refs': [ref], 'supersedes': None}
        if 'reply' in e:
            r['reply'] = e['reply']
        if r.get('outcome'):
            r['method_confidence'] = 'observed once'
        if r.get('change_kind') in ('historical', 'uncertain') or e['source_type'] not in ('voice', 'user'):
            r['key'] = ''
        duplicate = self.duplicates.get(fingerprint(r))
        prior = self.current.get(slot(r)) if r['key'] else None
        updates = {}
        operation = 'LINK' if link else 'ADD'
        if replace:
            old = self.require(replace, version, active=True)
            if slot(old)[:3] != slot(r)[:3] or (prior and prior != replace):
                raise ValueError('conflicting replacement')
            if duplicate and duplicate != replace:
                raise ValueError('duplicate replacement')
            prior = replace
        if duplicate:
            old = self.records[duplicate]
            r = dict(old, source_refs=old['source_refs'] + [ref], version=old['version'] + 1,
                     updated_at=stamp, last_observed_at=max(e['observed_at'], old.get('last_observed_at', old['observed_at'])))
            if 'evidence' in old:
                r['evidence'] = r['source_refs']
            if old.get('outcome'):
                r['method_confidence'] = 'repeated ' + old['outcome']
            operation = 'MERGE'
        elif prior:
            old = self.records[prior]
            if e['observed_at'] < old.get('last_observed_at', old['observed_at']):
                return {'operation': 'REQUEST_CONFIRMATION', 'reason': 'older observation'}
            updates[prior] = self._retire(old, 'superseded', e['observed_at'])
            r.update(supersedes=prior, version=old['version'] + 1)
            operation = 'UPDATE' if replace else 'SUPERSEDE'
        updates[r['memory_id']] = r
        self._commit(updates, event=e, day=day)
        return {'operation': operation, 'memory_id': r['memory_id'], 'version': r['version'], 'event_id': ref}

    def consent(self, event_id, allow):
        if type(allow) is not bool:
            raise ValueError('explicit decision required')
        expires, event, replace, version, link = self.pending.pop(event_id)
        if not allow or self.clock() >= expires:
            return {'operation': 'DISCARDED'}
        return self.record(event, replace=replace, version=version, link=link, approved=True)

    def require(self, mid, version=None, *, active=None):
        record = self.records[check_id(mid)]
        if version is not None and (type(version) is not int or version != record['version']):
            raise ValueError('version conflict')
        if active is not None and active != (mid not in self.trash):
            raise ValueError('unexpected lifecycle state')
        if mid in self.trash and notes.instant(record['purge_after']) <= self.clock():
            raise ValueError('recovery period ended')
        return record

    def _retire(self, r, status, until):
        current = self.clock().astimezone(timezone.utc)
        return dict(r, status=status, valid_until=until, version=r['version'] + 1,
                    deleted_at=current.isoformat(), updated_at=current.isoformat(),
                    purge_after=(current + timedelta(days=7)).isoformat())

    def lifecycle(self, op, mid, version=None, text=None):
        old = self.require(mid, version)
        stamp = self.clock().astimezone(timezone.utc).isoformat()
        if op == 'forget':
            if old['status'] == 'deleted':
                return {'operation': 'NO_CHANGE', 'purge_after': old['purge_after']}
            r = self._retire(old, 'deleted', old['valid_until'] or stamp)
            if mid in self.trash:
                r['purge_after'] = old['purge_after']
            self._commit({mid: r})
            return {'operation': 'SOFT_DELETE', 'purge_after': r['purge_after'],
                    'message': 'Removed from active memory; recoverable for seven days from removal.'}
        if mid not in self.trash:
            raise ValueError('not in recovery')
        if op == 'purge':
            self._commit({mid: None})
            return {'operation': 'PURGED'}
        e = {k: v for k, v in old.items() if k in FIELDS}
        if op == 'edit_trash':
            e['text'] = text
            for field in ('reply', 'tool', 'action', 'outcome', 'error', 'result', 'url', 'environment', 'intention_status'):
                e.pop(field, None)
        e = self._prepare(e)
        verdict = policy.screen(e)
        if verdict not in ('ordinary', 'sensitive') or (verdict == 'sensitive' and old['sensitivity'] != 'sensitive'):
            raise ValueError('identity or privacy review required')
        if op == 'edit_trash':
            data = policy.extract(e)
            if not data:
                raise ValueError('empty replacement')
            keep = ('memory_id', 'speaker_id', 'subject_id', 'conversation_id', 'turn_id', 'source_type',
                    'observed_at', 'created_at', 'valid_from', 'valid_until', 'source_refs', 'sensitivity',
                    'status', 'deleted_at', 'purge_after', 'supersedes')
            r = {**data, **{k: old[k] for k in keep}, 'edited_at': stamp}
            if 'evidence' in r:
                r['evidence'] = list(old['source_refs'])
        elif op == 'restore':
            if (old['key'] and slot(old) in self.current or fingerprint(old) in self.duplicates
                    or any(v.get('supersedes') == mid and v['status'] == 'active' for v in self.records.values())):
                raise ValueError('conflicting current memory')
            r = dict(old, status='active', valid_from=stamp, valid_until=None, restored_at=stamp,
                     deleted_at=None, purge_after=None)
        else:
            raise ValueError('invalid lifecycle operation')
        r.update(version=old['version'] + 1, updated_at=stamp)
        self._commit({mid: r})
        return {'operation': op.upper(), 'memory_id': mid, 'version': r['version']}

    def status(self):
        active = [r for r in self.records.values() if r['status'] == 'active']
        return {'healthy': self.healthy and not self.vault.failed, 'active': len(active),
                'categories': Counter(c for r in active for c in r['memory_types']),
                'entities': len(self.entities), 'relationships': sum(len(r['edges']) for r in active),
                'days': len(self.days), 'consolidated': sum(' - ' in p for p in self.days.values()),
                'days_pending_review': len(self.summary_queue),
                'trash': len(self.trash), 'next_purge': min((self.records[m]['purge_after'] for m in self.trash), default=None),
                'pending_consent': list(self.pending), 'failures': self.failures,
                'last_error': self.last_error, 'timings_ms': self.timings, 'pid': os.getpid()}
