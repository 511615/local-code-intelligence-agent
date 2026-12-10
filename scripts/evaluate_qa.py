"""Record local answers and verify their citation positions for manual review."""

import argparse
import asyncio
import csv
import json
from pathlib import Path
import platform
import sqlite3
import tomllib
from contextlib import closing

from backend.answer import InferenceError, ask
from backend.snapshot import digest, read_evidence

QUESTIONS = Path("docs/phase-3-questions.tsv")
COMMIT = "b8149cec77d16357d11b08f86de3b13e6fe02fa0"
ARCHIVE_SHA256 = "2cfa7537c1554ebdab8ca55c56478d54983da098fe5b175c48e0528221ba56e7"


MANIFEST_SHA256 = "e21182583d75b8696b8aa1b90f428471f31afbc7cdca0edac8ea484760d4c3a2"
MODEL_SHA256 = "509287f78cb4d4cf6b3843734733b914b2c158e43e22a7f4bf5e963800894d3c"


async def evaluate(database, config):
    with QUESTIONS.open(encoding="utf-8-sig", newline="") as stream:
        questions = list(csv.DictReader(stream, delimiter="\t"))
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        version, = db.execute("SELECT version FROM active").fetchone()
        manifest = db.execute(
            "SELECT path, sha256 FROM manifest WHERE version=? ORDER BY path", (version,),
        ).fetchall()
    manifest_sha256 = digest(manifest)
    if manifest_sha256 != MANIFEST_SHA256:
        raise ValueError("Snapshot does not match the fixed Marshmallow source archive")
    rows = []
    for question in questions:
        try:
            fragments = []

            async def capture(text):
                fragments.append(text)

            answer = await ask(database, question["question"], config, version, on_delta=capture)
            answer["raw_output"] = "".join(fragments)
        except InferenceError as error:
            answer = {"status": "error", "answer": "", "references": [], "error": str(error)}
        verified = []
        for ref in answer["references"]:
            source = read_evidence(database, evidence_id=ref["id"])
            fields = ("version", "path", "start_line", "end_line")
            if (source["version"] != version or any(source[key] != ref[key] for key in fields)
                    or len(source["source"].split("\n")) != ref["end_line"] - ref["start_line"] + 1):
                raise ValueError(f"Invalid citation in question {question['id']}")
            verified.append(source)
        rows.append({**question, **answer, "verified_sources": verified})
        print(f"{question['id']}: {answer['status']}", flush=True)
    return {
        "repository": "marshmallow-code/marshmallow", "archive_commit": COMMIT,
        "archive_sha256": ARCHIVE_SHA256, "snapshot": version, "manifest_sha256": manifest_sha256,
        "questions_sha256": digest(questions), "model": "Qwen2.5-Coder-7B-Instruct Q4_K_M",
        "expected_model_sha256": MODEL_SHA256, "runtime": "llama.cpp b12644 CUDA0", "python": platform.python_version(),
        "system": platform.platform(), "processor": platform.processor(),
        "settings": {key: config[key] for key in ("retrieval", "inference")}, "questions": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("--config", type=Path, default=Path("configs/mvp.example.toml"))
    args = parser.parse_args()
    with args.config.open("rb") as stream:
        config = tomllib.load(stream)
    result = asyncio.run(evaluate(args.database, config))
    with args.report.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
