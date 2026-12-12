"""Evaluate the fixed Python RepoQA subset with local artifacts."""

import argparse
from dataclasses import replace
import gzip
from hashlib import file_digest
import json
from pathlib import Path
import platform
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from backend.embedding import BgeEncoder
from backend.retrieval import Retrieval, Settings, STRATEGIES, terms
from backend.snapshot import Limits, build_snapshot, digest, git


DATA_SHA256 = "c050a2ad90a7df89d9dc1f1c3b3b20683edd20a56293b35fcaae43dec115d681"
REPOQA_LIMITS = Limits(max_file_bytes=600_000)
PILOT_REPOSITORIES = {
    "psf/black": "f03ee113c9f3dfeb477f2d4247bfb7de2e5f465c",
    "marshmallow-code/marshmallow": "b8149cec77d16357d11b08f86de3b13e6fe02fa0",
}


RERANK_CANDIDATES = 50


def rerank_candidates(retrieval, query, encoder, settings):
    """Compare two lexical signals on the same bounded semantic candidate set."""
    start = perf_counter()
    candidates = retrieval.search(query, replace(settings, strategy="vector", top_k=RERANK_CANDIDATES), encoder)
    vector_ms = (perf_counter() - start) * 1000
    start = perf_counter()
    lexical_ranks = {retrieval.rows[index]["id"]: rank for rank, (index, _) in
                     enumerate(retrieval.rank_bm25(query), start=1)}
    def keyword_score(item):
        rank, row = item
        lexical_rank = lexical_ranks.get(row["id"])
        score = 1 / (10 + rank)
        if lexical_rank is not None:
            score += 0.5 / (10 + lexical_rank)
        return score

    keyword = sorted(enumerate(candidates, start=1), key=keyword_score, reverse=True)
    keyword_ms = vector_ms + (perf_counter() - start) * 1000
    start = perf_counter()
    query_terms = set(terms(query))

    def symbol_score(item):
        rank, row = item
        symbol = (row["name"] or "").rsplit(".", 1)[-1]
        symbol_terms = set(terms(symbol))
        overlap = len(symbol_terms & query_terms) / max(1, len(symbol_terms))
        return 1 / (10 + rank) + 0.05 * overlap

    symbol = sorted(enumerate(candidates, start=1), key=symbol_score, reverse=True)
    symbol_ms = vector_ms + (perf_counter() - start) * 1000
    return {
        "vector_keyword_rerank": ([row for _, row in keyword[:settings.top_k]], keyword_ms),
        "vector_symbol_rerank": ([row for _, row in symbol[:settings.top_k]], symbol_ms),
    }


def evaluate_repository(record, root, encoder, settings, rerank=False):
    repository = root / "worktree"
    repository.mkdir()
    git(repository, "init", "--quiet")
    for name, source in record["content"].items():
        relative = Path(name)
        if (relative.anchor or ".." in relative.parts or ":" in name or "\\" in name
                or relative.suffix != ".py"):
            raise ValueError(f"Unexpected dataset path: {name}")
        target = repository / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.encode("utf-8"))
    # Track exactly the files supplied by the release, regardless of global Git ignores.
    git(repository, "add", "--force", "--", ".")
    database = root / "index.sqlite"
    snapshot = build_snapshot(repository, database, limits=REPOQA_LIMITS)
    questions = []
    with Retrieval(database, snapshot["version"]) as retrieval:
        retrieval.prepare_bm25()
        retrieval.prepare_vectors(encoder, settings.embedding_batch_size)
        encoder.encode(["warm up"], query=True)
        for number, needle in enumerate(record["needles"], start=1):
            first, last = needle["start_line"] + 1, needle["end_line"]
            relevant = {
                row["id"] for row in retrieval.rows
                if row["path"] == needle["path"] and row["kind"] in ("function", "method")
                and row["name"].rsplit(".", 1)[-1] == needle["name"]
                and row["start_line"] <= last and row["end_line"] >= first
            }
            if not relevant:
                raise ValueError(f"Unmapped RepoQA target: {record['repo']} question {number}")
            query = needle["description"].strip()
            runs = {}
            for strategy in STRATEGIES:
                start = perf_counter()
                hits = retrieval.search(query, replace(settings, strategy=strategy),
                                        encoder if strategy != "bm25" else None)
                elapsed = (perf_counter() - start) * 1000
                ranks = [i for i, hit in enumerate(hits, start=1) if hit["id"] in relevant]
                runs[strategy] = {"first_rank": min(ranks, default=None), "latency_ms": elapsed,
                                  "hits": hits}
            if rerank:
                for strategy, (hits, elapsed) in rerank_candidates(retrieval, query, encoder, settings).items():
                    rank = next((i for i, hit in enumerate(hits, start=1) if hit["id"] in relevant), None)
                    runs[strategy] = {"first_rank": rank, "latency_ms": elapsed, "hits": hits}
            questions.append({"number": number, "query": query, "path": needle["path"],
                              "name": needle["name"], "start_line": first, "end_line": last,
                              "relevant_ids": sorted(relevant), "runs": runs})
        candidates = len(retrieval.rows)
    return {"repo": record["repo"], "commit": record["commit_sha"], "snapshot": snapshot,
            "corpus_sha256": digest(sorted(record["content"].items())),
            "candidates": candidates, "questions": questions}


def summarize(repositories):
    questions = [q for repo in repositories for q in repo["questions"]]
    metrics = {}
    for strategy in questions[0]["runs"]:
        runs = [q["runs"][strategy] for q in questions]
        ranks = [run["first_rank"] for run in runs]
        metrics[strategy] = {
            "questions": len(questions),
            # One target function per question, potentially represented by multiple chunks.
            "recall_at_1": sum(rank == 1 for rank in ranks) / len(ranks),
            "recall_at_5": sum(rank is not None and rank <= 5 for rank in ranks) / len(ranks),
            "recall_at_10": sum(rank is not None and rank <= 10 for rank in ranks) / len(ranks),
            "mrr_at_10": sum(1 / rank for rank in ranks if rank is not None and rank <= 10) / len(ranks),
            "median_latency_ms": median(run["latency_ms"] for run in runs),
        }
    return metrics


def main():
    run_started = perf_counter()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--model-dir", type=Path, default=Path("data/bge"))
    parser.add_argument("--rerank", action="store_true", help="Compare two rerankers over 50 vector candidates")
    parser.add_argument("--scope", choices=("pilot", "python-full"), default="pilot",
                        help="Evaluate the two-repository pilot or all Python RepoQA repositories")
    args = parser.parse_args()

    with args.dataset.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != DATA_SHA256:
            raise ValueError("RepoQA dataset checksum mismatch")
    with gzip.open(args.dataset, "rt", encoding="utf-8") as stream:
        release = json.load(stream)
    records = {record["repo"]: record for record in release["python"]}
    if len(records) != len(release["python"]):
        raise ValueError("Duplicate repository in RepoQA Python release")
    if args.scope == "pilot":
        selected = []
        for repo, commit in PILOT_REPOSITORIES.items():
            record = records.get(repo)
            if record is None or record["commit_sha"] != commit or len(record["needles"]) != 10:
                raise ValueError(f"Unexpected RepoQA pilot record for {repo}")
            selected.append(record)
    else:
        selected = release["python"]
        if len(selected) != 10 or any(len(record["needles"]) != 10 for record in selected):
            raise ValueError("Expected all 10 repositories and 100 questions in RepoQA Python release")
    settings = Settings(top_k=10)
    encoder = BgeEncoder(args.model_dir)
    results = []
    for record in selected:
        with TemporaryDirectory(prefix="repoqa-") as directory:
            results.append(evaluate_repository(record, Path(directory), encoder, settings, rerank=args.rerank))
    metrics = summarize(results)
    development_repositories = set(PILOT_REPOSITORIES)
    development_results = [repository for repository in results
                           if repository["repo"] in development_repositories]
    heldout_results = [repository for repository in results
                       if repository["repo"] not in development_repositories]
    subset_metrics = {
        "development_pilot": summarize(development_results),
        "heldout_repositories": summarize(heldout_results),
    }
    repository_metrics = {repository["repo"]: summarize([repository]) for repository in results}
    settings_record = vars(settings).copy()
    if args.rerank:
        settings_record["rerank_candidates"] = RERANK_CANDIDATES
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # Preserve an earlier run if the requested output path already exists.
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump({"dataset_sha256": DATA_SHA256, "scope": args.scope,
                   "index_limits": {"max_files": REPOQA_LIMITS.max_files,
                                    "max_chunks": REPOQA_LIMITS.max_chunks,
                                    "max_file_bytes": REPOQA_LIMITS.max_file_bytes},
                   "encoder": encoder.identity, "settings": settings_record,
                   "machine": platform.platform(), "processor": platform.processor(),
                   "elapsed_seconds": round(perf_counter() - run_started, 3),
                   "python": platform.python_version(), "repositories": results,
                   "metrics": metrics, "subset_metrics": subset_metrics,
                   "repository_metrics": repository_metrics}, stream, ensure_ascii=False, indent=2)
    print(json.dumps({"scope": args.scope, "metrics": metrics,
                      "subset_metrics": subset_metrics,
                      "repository_metrics": repository_metrics}, indent=2))


if __name__ == "__main__":
    main()
