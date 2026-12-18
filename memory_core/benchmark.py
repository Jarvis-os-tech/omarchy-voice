"""Measure the in-process RAM index only, not the filesystem, IPC or a provider."""
import argparse
import json
import math
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from time import perf_counter_ns, process_time

from oma_memory.retrieval import Index, _Query, _assemble
from oma_memory.service import peak_rss_kib


def records(size):
    start = datetime(2024, 1, 1, tzinfo=UTC)
    for group in range(size // 10):
        project, engine = f'Atlas{group}', f'Engine{group}'
        examples = (
            (f'I work on {project}', 'personal', ('owner', 'WORKS_ON', project)),
            (f'{project} requires {engine}', 'semantic', (project, 'DEPENDS_ON', engine)),
            (f'{engine} uses SQLite', 'semantic', (engine, 'USES', 'SQLite')),
            (f'{project} setup failed with exit code 12', 'reflective', None),
            (f'{project} installed after updating the package list', 'procedural', None),
            (f'Remind me to review {project} tomorrow', 'prospective', None),
            (f'వెలుగు{group} preferred language is Telugu', 'personal', None),
            (f'వెలుగు{group} ప్రాజెక్టు గురించి మాట్లాడాము', 'episodic', None),
            (f'{project} release notes describe a rollback procedure', 'semantic', None),
            (f'Discussed the next build of {engine}', 'episodic', None),
        )
        for offset, (text, category, edge) in enumerate(examples):
            i = group * 10 + offset
            stamp = (start + timedelta(seconds=i)).isoformat()
            tool = offset in (3, 4)
            actor = 'tool' if tool else 'owner'
            record = {
                'memory_id': f'mem_{i:032x}', 'version': 1, 'text': text, 'title': text[:96],
                'subject_id': actor, 'speaker_id': actor, 'conversation_id': 'long_session',
                'status': 'active', 'source_type': 'tool' if tool else 'user', 'source_refs': [f'event_{i}'],
                'verification_status': 'observed' if tool else 'user_provided', 'confidence': 0.8 if tool else 0.9,
                'created_at': stamp, 'observed_at': stamp, 'valid_from': stamp, 'updated_at': stamp,
                'valid_until': None, 'sensitivity': 'ordinary', 'memory_types': [category], 'tags': [], 'key': '',
                'edges': [list(edge)] if edge else [], 'entities': {k: k for k in edge[::2]} if edge else {},
            }
            if tool:
                record.update(tool='installer', outcome='failure' if offset == 3 else 'success')
            if offset == 9:
                record['reply'] = f'The {engine} build needs review.'
            yield record


def percentiles(samples):
    ordered = sorted(samples)
    return {f'p{p}': round(ordered[math.ceil(len(ordered) * p / 100) - 1] / 1e6, 4) for p in (50, 95, 99)}


def run(size, iterations):
    latency = defaultdict(list)
    corpus = list(records(size))
    initial_rss = peak_rss_kib()
    wall, cpu = perf_counter_ns(), process_time()
    index = Index()
    for record in corpus:
        start = perf_counter_ns()
        index.add(record)
        latency['index_add'].append(perf_counter_ns() - start)
    rebuild_ms = (perf_counter_ns() - wall) / 1e6
    cpu_build = process_time() - cpu
    hits = defaultdict(int)
    tokens = 0

    def measure(name, func, *args, **kwargs):
        start = perf_counter_ns()
        result = func(*args, **kwargs)
        if iteration >= 0:
            latency[name].append(perf_counter_ns() - start)
        return result

    for iteration in range(-1, iterations):  # Warm all stages before sampling.
        group = (iteration * 7919) % (size // 10)
        project = f'Atlas{group}'
        measure('working', index.working, 'long_session', 'build')
        measure('keyword', index.search, f'{project} rollback', hybrid=False)
        # Only English failure terms occur in the records; this probes concept expansion alone.
        measure('semantic_candidates', index._matches, _Query('విఫలమైంది', True), '', False)
        measure('graph', index.graph, project)
        q = _Query(f'{project} విఫలమైంది', True)
        scores = index._matches(q, '', False)
        ranked = list(measure('rerank', index._rank, scores, q, '', 8))
        measure('context_assembly', _assemble, ranked, 1, 512, 8, False, q.terms)
        checks = (
            ('english', f'{project} dependency', 1),
            ('telugu', f'వెలుగు{group} భాష', 6),
            ('mixed', f'{project} విఫలమైంది', 3),
        )
        for language, query, expected in checks:
            rows = measure('hybrid', index.search, query)
            if iteration >= 0:
                hits[language] += int(bool(rows) and rows[0]['memory_id'] == corpus[group * 10 + expected]['memory_id'])
                tokens += sum(row['tokens'] for row in rows)
    elapsed, cpu_seconds = (perf_counter_ns() - wall) / 1e9, process_time() - cpu
    return {
        'records': size, 'iterations': iterations, 'index_rebuild_ms': round(rebuild_ms, 3),
        'latency_ms': {k: percentiles(v) for k, v in latency.items()},
        'language_hit_at_1': {k: v / iterations for k, v in hits.items()},
        'mean_hybrid_text_tokens_estimated': round(tokens / len(latency['hybrid']), 2),
        'wall_seconds': round(elapsed, 4), 'cpu_seconds': round(cpu_seconds, 4),
        'index_cpu_seconds': round(cpu_build, 4), 'cpu_percent_one_core': round(100 * cpu_seconds / elapsed, 1),
        'corpus_peak_rss_kib': initial_rss, 'peak_rss_kib': peak_rss_kib(),
        'external_api_calls': 0,
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--size', type=int, choices=(1000, 10000, 100000), default=1000)
    parser.add_argument('--iterations', type=int, default=100)
    args = parser.parse_args()
    if not 1 <= args.iterations <= 10000:
        parser.error('--iterations must be between 1 and 10000')
    print(json.dumps(run(args.size, args.iterations), indent=2))
