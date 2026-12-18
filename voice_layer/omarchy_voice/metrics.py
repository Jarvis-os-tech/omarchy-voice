"""Session-only counters. Never store speech, model text or credentials."""
from collections import Counter, defaultdict, deque
from math import ceil
import resource
import time


class Metrics:
    def __init__(self):
        self.start = time.monotonic()
        self.cpu = time.process_time()
        self.counts = Counter()
        self.samples = defaultdict(lambda: deque(maxlen=2048))

    def count(self, name, n=1):
        self.counts[name] += n

    def observe(self, name, value):
        self.samples[name].append(value)

    def report(self):
        report = dict(self.counts)
        report['wall_s'] = round(time.monotonic() - self.start, 3)
        report['cpu_s'] = round(time.process_time() - self.cpu, 3)
        report['peak_rss_kib'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        for name, samples in self.samples.items():
            values = sorted(samples)
            n = len(values)
            report[name] = {'n': n, **{
                f'p{p}': round(values[ceil(n * p / 100) - 1], 3)
                for p in (50, 95, 99) if n >= {50: 1, 95: 20, 99: 100}[p]
            }}
        return report
