"""Compare explicit follow-up modes on the fixed Marshmallow snapshot."""

import argparse
import asyncio
from contextlib import closing
import csv
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
import sqlite3
from time import perf_counter
import tomllib

from backend.answer import (
    InferenceError, answer_candidates, ask, collect_evidence, inference_config, summarize_history,
)
from backend.retrieval import Settings
from backend.snapshot import digest, read_evidence
from scripts.evaluate_qa import ARCHIVE_SHA256, COMMIT, MANIFEST_SHA256, MODEL_SHA256


QUESTIONS = Path("docs/phase-4.7-questions.tsv")
QUESTIONS_SHA256 = "e62f7bb51146563d4cdd9d389d3bad436788cf3f9cbb69849161df3fe9fce491"
MODES = ("A0", "A1", "A2", "full")


def raw_history(seed):
    answer = re.sub(r"\[E\d+\]", "", seed["answer"]).strip()
    raw = {"question": seed["question"], "status": seed["status"], "answer": answer}
    fallbacks = []
    for limit in (480, 240, 120, 0):
        if len(answer) > limit:
            fallbacks.append({**raw, "answer": answer[:limit]})
    if len(raw["question"]) > 120:
        fallbacks.append({**raw, "question": raw["question"][:120], "answer": ""})
    return raw, fallbacks


def checked_sources(database, version, result):
    sources = []
    for ref in result["references"]:
        row = read_evidence(database, evidence_id=ref["id"])
        if (row["version"] != version or
                any(row[key] != ref[key] for key in ("version", "path", "start_line", "end_line")) or
                len(row["source"].split("\n")) != ref["end_line"] - ref["start_line"] + 1):
            raise ValueError(f"Invalid citation {ref['id']}")
        sources.append(row)
    return sources


async def evaluate(database, config, report, model_sha256):
    with QUESTIONS.open(encoding="utf-8-sig", newline="") as stream:
        questions = list(csv.DictReader(stream, delimiter="\t"))
    # Normalize line endings so the same fixture works across Git checkout settings.
    with QUESTIONS.open(encoding="utf-8-sig") as stream:
        canonical = stream.read().encode("utf-8")
    if sha256(canonical).hexdigest() != QUESTIONS_SHA256:
        raise ValueError("The questions and labels differ from the frozen fixture")
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        version, = db.execute("SELECT version FROM active").fetchone()
        manifest = db.execute("SELECT path, sha256 FROM manifest WHERE version=? ORDER BY path", (version,)).fetchall()
    if digest(manifest) != MANIFEST_SHA256:
        raise ValueError("Snapshot does not match the fixed Marshmallow source archive")
    limits = inference_config(config["inference"])
    header = {"archive_commit": COMMIT, "archive_sha256": ARCHIVE_SHA256, "snapshot": version,
              "manifest_sha256": MANIFEST_SHA256, "model_sha256": model_sha256,
              "questions_sha256": QUESTIONS_SHA256, "labels_sha256": digest([
                  (q["id"], q["expected"], q["source"]) for q in questions
              ]), "runtime": "llama.cpp b12644 CUDA0",
              "settings": {key: config[key] for key in ("retrieval", "inference")}}
    report.write(json.dumps(header) + "\n")
    report.flush()
    await ask(database, "What does the Range validator check?", config, version)
    for index, case in enumerate(questions):
        question = case["followup"]
        seed = {"question": case["seed"], **await ask(database, case["seed"], config, version)}
        summary = summarize_history(database, version, seed)
        raw, fallbacks = raw_history(seed)
        started = perf_counter()
        _, baseline = collect_evidence(database, question, Settings(**config["retrieval"]),
                                       Path(config["project"]["data_dir"]) / "bge", version)
        candidates = [read_evidence(database, evidence_id=key) for key in baseline]
        baseline_retrieval_ms = (perf_counter() - started) * 1000
        modes = MODES[index % len(MODES):] + MODES[:index % len(MODES)]
        results = {}
        for mode in modes:
            frames = []

            async def capture(text):
                frames.append(text)

            trace = {}
            try:
                if mode == "full":
                    result = await ask(database, question, config, version, on_delta=capture,
                                       trace=trace, history=summary)
                else:
                    result = await answer_candidates(
                        question, candidates, version, limits, on_delta=capture,
                        history={"A1": raw, "A2": summary}.get(mode),
                        history_fallbacks=fallbacks if mode == "A1" else None,
                    )
                    trace["prompt_evidence_ids"] = result.pop("prompt_evidence_ids")
                    trace["end_to_end_estimate_ms"] = result["elapsed_ms"] + baseline_retrieval_ms
                result["verified_sources"] = checked_sources(database, version, result)
            except InferenceError as error:
                result = {"status": "error", "error": str(error), "references": []}
            results[mode] = {**result, **trace, "raw_output": "".join(frames)}
            print(f"{case['id']} {mode}: {result['status']}", flush=True)
        if "error" not in {results[m]["status"] for m in MODES[:3]}:
            if any(results[m]["prompt_evidence_ids"] != results["A0"]["prompt_evidence_ids"]
                   for m in MODES[1:3]):
                raise ValueError("Prompt comparison changed the evidence or its order")
            if any(results[m]["input_tokens"] - results["A0"]["input_tokens"] > 256 for m in MODES[1:3]):
                raise ValueError("History exceeded the 256-token increment")
        report.write(json.dumps({**case, "seed_result": seed, "summary": summary,
                                 "baseline_candidates": list(baseline), "modes": results}) + "\n")
        report.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=Path("configs/mvp.example.toml"))
    args = parser.parse_args()
    with args.model.open("rb") as stream:
        model_sha256 = file_digest(stream, "sha256").hexdigest()
    if model_sha256 != MODEL_SHA256:
        raise ValueError("Unexpected model weights")
    with args.config.open("rb") as stream:
        config = tomllib.load(stream)
    with args.report.open("x", encoding="utf-8") as report:
        asyncio.run(evaluate(args.database, config, report, model_sha256))


if __name__ == "__main__":
    main()
