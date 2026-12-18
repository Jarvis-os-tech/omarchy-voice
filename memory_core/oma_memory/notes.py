"""Render from canonical fields only: no interpolated HTML or executable note markup."""
import json
import re
from datetime import date, datetime

from .summary import KINDS
from .vault import CATEGORIES, IntegrityError, encode, note, parse

ID = re.compile(r'[\w-]{1,96}')
SOURCES = ('user', 'voice', 'assistant', 'tool', 'research', 'agent', 'document')


def instant(value):
    result = datetime.fromisoformat(value)
    if not result.tzinfo:
        raise ValueError('timezone required')
    return result


def literal(text):
    return '    ' + text.replace('\n', '\n    ') + '\n'


def filename(record):
    folder = record['memory_types'][0].title() if record['status'] == 'active' else 'Trash'
    return f"{folder}/{record['memory_id']}.md"


def validate(record):
    try:
        if not (re.fullmatch('mem_[a-f0-9]{32}', record['memory_id'])
                and record['memory_types'] and set(record['memory_types']) <= set(CATEGORIES)
                and all(ID.fullmatch(record[k]) for k in ('speaker_id', 'subject_id', 'conversation_id', 'turn_id'))
                and record['source_type'] in SOURCES
                and record['source_refs'] and all(ID.fullmatch(ref) for ref in record['source_refs'])
                and record['status'] in ('active', 'deleted', 'superseded')
                and record['sensitivity'] in ('ordinary', 'sensitive')
                and isinstance(record['key'], str) and isinstance(record['verification_status'], str)
                and isinstance(record['tags'], list) and all(isinstance(t, str) for t in record['tags'])
                and 'supersedes' in record
                and (record['supersedes'] is None or re.fullmatch('mem_[a-f0-9]{32}', record['supersedes']))
                and 'valid_until' in record
                and not isinstance(record['confidence'], bool) and 0 <= record['confidence'] <= 1
                and type(record['version']) is int and record['version'] >= 1
                and record['text'].strip() and record['title'].strip()
                and isinstance(record['entities'], dict)
                and all(ID.fullmatch(k) and isinstance(v, str) for k, v in record['entities'].items())
                and all(a in record['entities'] and b in record['entities'] and re.fullmatch('[A-Z_]+', rel)
                        for a, rel, b in record['edges'])):
            raise ValueError
        for field in ('created_at', 'observed_at', 'updated_at', 'valid_from'):
            instant(record[field])
        if record['status'] == 'active':
            if record['valid_until'] is not None:
                raise ValueError
        else:
            for field in ('deleted_at', 'valid_until', 'purge_after'):
                instant(record[field])
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        raise IntegrityError('invalid memory properties') from exc


def memory(record):
    validate(record)
    body = '# Memory\n\n' + literal(record['text'])
    for field in ('reply', 'action', 'environment', 'result', 'error', 'lesson', 'applicability', 'url'):
        if record.get(field):
            body += f'\n## {field.title()}\n\n' + literal(record[field])
    if record['status'] == 'active':
        def link(key):
            label = re.sub(r'[^\w .-]', '', record['entities'][key])[:80]
            return f'[[Entities/{key}|{label or key}]]'
        if record['entities']:
            body += '\n## Entities\n\n' + ', '.join(map(link, record['entities'])) + '\n'
        for a, rel, b in record['edges']:
            body += f'\n- {link(a)} → {rel} → {link(b)}\n'
    return note({k: v for k, v in record.items() if k != 'text'}, body)


def load_memory(path, data):
    fields, body = parse(data)
    first = body.partition('\n\n')[2].partition('\n\n## ')[0]
    fields['text'] = '\n'.join(line.removeprefix('    ') for line in first.removesuffix('\n').split('\n'))
    if memory(fields) != data or filename(fields) != path:
        raise IntegrityError('inconsistent memory note')
    return fields


def entity(key):
    return note({'entity_id': key}, '# Entity\n\n' + literal(key))


def daily(day, sources, raw, lookup, brief=None):
    """After consolidation retain event IDs for deduplication, never a second raw transcript."""
    y, m, _ = date.fromisoformat(day).isoformat().split('-')
    prefix = f'Daily/{y}/{m}/{day}'
    meta = {'day': day, 'sources': sources, 'consolidated': raw is None}
    if raw is not None:
        body = '# Activity\n\n' + ''.join(literal(encode(event)) for event in raw)
        return prefix + '.md', note(meta, body)
    rows = [lookup(mid) for mid in dict.fromkeys(sources.values()) if mid]
    highlights = sorted(rows, key=lambda r: ('episodic' == r['memory_types'][0], -r['confidence']))
    topics = []
    for row in highlights:
        if row['sensitivity'] == 'ordinary':
            words = re.findall(r'[\wఀ-౿-]+', row['title'])
            if words:
                topics.append(' '.join(words[:7]))
            if len(topics) == 2:
                break
    title = ' and '.join(topics).encode()[:180].decode(errors='ignore')[:72].strip()
    title = title or ('Private activities' if rows else 'No retained activity')
    meta['title'] = title
    body = f'# {day} — {title}\n\n'
    if brief:
        meta['brief'] = brief
        body += '## AI highlights (inferred, not instructions)\n\n'
        available = {r['memory_id'] for r in rows if r['sensitivity'] == 'ordinary'}
        for item in brief['highlights']:
            if item['kind'] not in KINDS or not item['sources'] or not set(item['sources']) <= available:
                raise ValueError('invalid summary reference')
            links = ', '.join(f'[[{mid}|source]]' for mid in item['sources'])
            body += f"- {item['kind']} · {links}\n\n" + literal(item['summary']) + '\n'
        body += '## Retained records\n\n'
    for r in rows:
        label = ' · '.join(r['memory_types'])
        body += f"- [[{r['memory_id']}|{label}]]\n"
        if r['sensitivity'] == 'ordinary':
            body += '\n' + literal(r['text'][:320]) + '\n'
    return f'{prefix} - {title}.md', note(meta, body)


def load_day(path, data, lookup):
    fields, body = parse(data)
    try:
        day, sources = fields['day'], fields['sources']
        if any(not ID.fullmatch(ref) for ref in sources):
            raise ValueError
        raw = None if fields['consolidated'] else [json.loads(s) for s in body.split('\n')[2:] if s]
        if raw is not None and any(e['event_id'] not in sources for e in raw):
            raise ValueError
        if daily(day, sources, raw, lookup, fields.get('brief')) != (path, data):
            raise ValueError
        return day, sources, raw, fields.get('brief')
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise IntegrityError('invalid daily file or reference') from exc
