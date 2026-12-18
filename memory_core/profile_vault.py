"""Measure only synthetic data in a fresh private temporary vault."""
import argparse
import json
import statistics
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from oma_memory.core import Core
from oma_memory.service import peak_rss_kib


def profile(count):
    stamp = datetime(2025, 2, 1, 10, tzinfo=UTC)
    cpu = time.process_time()
    samples = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / 'test'
        core = Core(root, clock=lambda: stamp)
        try:
            for i in range(count):
                stamp += timedelta(milliseconds=100)
                start = time.perf_counter()
                core.record({'event_id': f'event_{i}', 'text': f'Memory Core uses component {i}',
                             'reply': 'The service runs independently. ' * 8, 'conversation_id': 'bench'})
                samples.append(1000 * (time.perf_counter() - start))
            raw_bytes = sum(f.stat().st_size for f in root.rglob('*.md'))
            stamp += timedelta(days=1)
            core.maintain()
            consolidate = core.timings['consolidation_ms']
        finally:
            core.close()
        core = Core(root, clock=lambda: stamp)
        try:
            assert core.status()['active'] == count
            result = core.index.working('bench')
            assert result and len(result) <= 10
            return {'events': count, 'p95_write_ms': statistics.quantiles(samples, n=100)[94],
                    'rebuild_ms': core.timings['rebuild_ms'], 'consolidation_ms': consolidate,
                    'raw_vault_bytes': raw_bytes, 'vault_bytes': sum(f.stat().st_size for f in root.rglob('*.md')),
                    'cpu_s': time.process_time() - cpu, 'peak_rss_kib': peak_rss_kib(),
                    'working_tokens_estimate': sum(r['tokens'] for r in result), 'api_calls': 0}
        finally:
            core.close()


if __name__ == '__main__':
    cli = argparse.ArgumentParser()
    cli.add_argument('--events', type=int, default=100)
    args = cli.parse_args()
    if args.events < 2:
        cli.error('expected at least two events')
    print(json.dumps(profile(args.events), indent=2))
