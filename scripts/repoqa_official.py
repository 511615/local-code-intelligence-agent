"""Load the official RepoQA context builder and scorer at a pinned revision."""

import importlib
import subprocess
import sys
from pathlib import Path


REPOQA_COMMIT = "ae876deb1365dbf5a15b0533723c8ed123eee586"
REPOQA_URL = "https://github.com/evalplus/repoqa.git"


def load_repoqa(source_dir):
    source_dir = Path(source_dir)
    if not source_dir.exists():
        source_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "clone", "--quiet", REPOQA_URL, str(source_dir)],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(source_dir), "checkout", "--quiet", REPOQA_COMMIT],
            check=True,
        )
    actual_commit = subprocess.run(
        ["git", "-C", str(source_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if actual_commit != REPOQA_COMMIT:
        raise ValueError(
            f"RepoQA source must be pinned to {REPOQA_COMMIT}, got {actual_commit}"
        )
    sys.path.insert(0, str(source_dir.resolve()))
    return (
        importlib.import_module("repoqa.search_needle_function"),
        importlib.import_module("repoqa.compute_score"),
        importlib.import_module("repoqa.utility"),
    )
