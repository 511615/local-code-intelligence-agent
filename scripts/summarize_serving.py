"""Audit three or more independent bench_serving.py --eight runs."""
import argparse
import json
from pathlib import Path
from statistics import median


CASES = {'single': (1, 493), 'pair': (2, 493), 'four': (4, 493),
         'long': (1, 1693), 'shared': (1, 1689), 'eight': (8, 493)}


def summarize(report):
    metrics = {}
    for name, (width, tokens) in CASES.items():
        groups = report['runs'].get(name, [])
        if len(groups) != 3 or any(len(group['rows']) != width for group in groups):
            raise ValueError(f'{name} incomplete')
        rows = [row for group in groups for row in group['rows']]
        if any(row['usage']['prompt_tokens'] != tokens or row['usage']['completion_tokens'] != 64
               for row in rows):
            raise ValueError(f'{name} token mismatch')
        metrics[name + '_tps'] = 64 * len(rows) / sum(group['seconds'] for group in groups)
        metrics[name + '_ttft_ms'] = 1000 * median(row['ttft'] for row in rows)
        if name == 'single':
            metrics['decode_tps'] = median(row['decode'] for row in rows)
    return metrics


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('reports', nargs='+', type=Path)
    paths = parser.parse_args().reports
    if len(paths) < 3:
        parser.error('Supply at least three independent reports')
    results = []
    seen = set()
    for path in paths:
        try:
            report = json.loads(path.read_bytes())
            fingerprint = json.dumps(report['runs'], sort_keys=True)
            if fingerprint in seen:
                raise ValueError('duplicate run')
            seen.add(fingerprint)
            results.append(summarize(report))
        except (OSError, ValueError, KeyError, TypeError, ZeroDivisionError) as error:
            parser.error(f'{path}: {error}')
    print('Complete timed requests:', len(results) * 3 * sum(width for width, _ in CASES.values()))
    print('Median of independent run metrics:')
    for key in results[0]:
        print(key, round(median(result[key] for result in results), 2))
