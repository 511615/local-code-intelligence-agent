"""Fixed-sample function-location evaluation on the local vLLM service."""
import argparse
import gzip
import json
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from backend.embedding import BgeEncoder
from backend.locate import locate
from backend.retrieval import Retrieval, Settings
from scripts.evaluate_repoqa_generation import DEFAULT_REPOQA_SOURCE, score_output, sha256_file
from scripts.evaluate_retrieval import DATA_SHA256, PILOT_REPOSITORIES, evaluate_repository
from scripts.repoqa_official import load_repoqa


POSITIONS = (0, 4, 8)


def sample_prepared(source, output, positions):
    rows = []
    for line in source.read_text(encoding='utf8').splitlines():
        task = json.loads(line)
        if task['repo'] not in PILOT_REPOSITORIES and task['needle_index'] in positions:
            rows.append(line)
    if len(rows) != 8 * len(positions):
        raise ValueError('Expected the original prepared Python tasks')
    with output.open('x', encoding='utf8') as stream:
        for line in rows:
            print(line, file=stream)


def compare(rows, baseline):
    config = json.loads(baseline.with_suffix('.config.json').read_text(encoding='utf8'))
    if config['engine'] != 'vllm' or config['model'] != './coder7b-head4':
        raise ValueError('Expected the compact vLLM baseline')
    paired = [json.loads(line) for line in baseline.read_text(encoding='utf8').splitlines()]
    keys = {(row['repo'], row['commit_sha'], row['name']) for row in rows}
    for condition in ('direct', 'rag'):
        group = [row for row in paired if row['condition'] == condition and 'score' in row]
        if len(group) != len(keys) or {(r['repo'], r['commit_sha'], r['name']) for r in group} != keys:
            raise ValueError('Baseline and locator questions differ')
        print(condition, 'passed', sum(row['score']['passed'] for row in group),
              'median request seconds', median(row['request_seconds'] for row in group),
              'median input', median(row['usage']['prompt_tokens'] for row in group))


def benchmark(record, database, encoder, scorer, positions, pool, review):
    with Retrieval(database) as retrieval:
        retrieval.prepare_vectors(encoder, 16)
        for index in positions:
            needle = record['needles'][index]
            query = needle['description'].strip()
            started = perf_counter()
            result = locate(retrieval, query, encoder, 'http://127.0.0.1:18542', 120, 3072, pool, review=review)
            elapsed = perf_counter() - started
            output = '```python\n' + result['definition']['source'] + '\n```'
            score = score_output(output, record, needle, scorer, 'stop')
            rank = next((i for i, hit in enumerate(result['candidates'], 1)
                         if hit['path'] == needle['path'] and hit['name'].split('.')[-1] == needle['name']
                         and hit['start_line'] <= needle['end_line']
                         and hit['end_line'] > needle['start_line']), None)
            yield dict(repo=record['repo'], commit_sha=record['commit_sha'], name=needle['name'],
                       pool=pool, review=review, position=index + 1, first_rank=rank, score=score, elapsed=elapsed, **result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--sample-from', type=Path, help='Extract the paired baseline input and exit')
    parser.add_argument('--compare', type=Path, help='Paired direct/vector results JSONL')
    parser.add_argument('--cache', type=Path, default=Path('artifacts/phase2/final-index'))
    parser.add_argument('--dataset', type=Path, default=Path('artifacts/repoqa-range.gz'))
    parser.add_argument('--model-dir', type=Path, default=Path('data/bge'))
    parser.add_argument('--confirm', action='store_true', help='Use positions 3 and 7')
    parser.add_argument('--review', action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument('--pool', type=int, choices=(10, 24), default=10)
    args = parser.parse_args()
    positions = (2, 6) if args.confirm else POSITIONS
    if args.sample_from:
        sample_prepared(args.sample_from, args.output, positions)
        return
    if sha256_file(args.dataset) != DATA_SHA256:
        raise ValueError('Unexpected dataset')
    with gzip.open(args.dataset, 'rt', encoding='utf8') as stream:
        records = json.load(stream)['python']
    encoder = BgeEncoder(args.model_dir)
    _, scorer, _ = load_repoqa(DEFAULT_REPOQA_SOURCE)
    rows = []
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf8') as stream:
        for record in records:
            if record['repo'] in PILOT_REPOSITORIES:
                continue
            root = args.cache / record['repo']
            root.mkdir(parents=True, exist_ok=True)
            ready = root / 'ready'
            if not ready.exists():
                with TemporaryDirectory(dir=root) as folder:
                    staging = Path(folder)
                    report = evaluate_repository(dict(record, needles=[]), staging, encoder, Settings())
                    (staging / 'index.sqlite').replace(root / 'index.sqlite')
                    marker = staging / 'ready'
                    marker.write_text(report['snapshot']['version'])
                    marker.replace(ready)
            database = root / 'index.sqlite'
            with Retrieval(database) as retrieval:
                if retrieval.version != ready.read_text():
                    raise ValueError('Unexpected snapshot')
            for row in benchmark(record, database, encoder, scorer, positions, args.pool, args.review):
                rows.append(row)
                print(json.dumps(row), file=stream, flush=True)
            print(record['repo'], len(rows), flush=True)
    if len(rows) != 8 * len(positions):
        raise ValueError('Incomplete sample')
    print('Top ten', sum(0 < (row['first_rank'] or 0) <= 10 for row in rows))
    print('Retrieved', sum(row['first_rank'] is not None for row in rows))
    print('Passed', sum(row['score']['passed'] for row in rows))
    print('Median seconds', median(row['elapsed'] for row in rows))
    print('Median input', median(row['usage']['prompt_tokens'] for row in rows))
    if args.compare:
        compare(rows, args.compare)


if __name__ == '__main__':
    main()
