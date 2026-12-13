"""Run the local code intelligence CLI."""

import argparse
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tomllib

from .call_graph import read_calls, trace_calls
from .retrieval import Retrieval, Settings, STRATEGIES
from .snapshot import Limits, build_snapshot, read_evidence


DEFAULT_CONFIG = Path("configs/mvp.example.toml")


def main():
    parser = argparse.ArgumentParser(prog="python -m backend")
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("index", help="Publish a Python worktree snapshot")
    build.add_argument("repository", type=Path)
    build.add_argument("database", type=Path)
    build.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    listing = commands.add_parser("list", help="List evidence in a snapshot")
    listing.add_argument("database", type=Path)
    listing.add_argument("--version")
    evidence = commands.add_parser("evidence", help="Read source by evidence ID")
    evidence.add_argument("database", type=Path)
    evidence.add_argument("id")
    calls = commands.add_parser("calls", help="Read static call relationships in a snapshot")
    calls.add_argument("database", type=Path)
    calls.add_argument("--path", required=True)
    calls.add_argument("--symbol")
    calls.add_argument("--definition-line", type=int)
    calls.add_argument("--direction", choices=("incoming", "outgoing"), default="outgoing")
    calls.add_argument("--version")
    calls.add_argument("--limit", type=int, default=100)
    trace = commands.add_parser("trace", help="Trace bounded resolved call chains")
    trace.add_argument("database", type=Path)
    trace.add_argument("--path", required=True)
    trace.add_argument("--symbol", required=True)
    trace.add_argument("--definition-line", type=int)
    trace.add_argument("--version")
    trace.add_argument("--depth", type=int, default=2)
    trace.add_argument("--limit", type=int, default=100)
    search = commands.add_parser("search", help="Rank evidence in a published snapshot")
    search.add_argument("database", type=Path)
    search.add_argument("query")
    search.add_argument("--version")
    search.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    search.add_argument("--strategy", choices=STRATEGIES)
    search.add_argument("--top-k", type=int)
    search.add_argument("--model-dir", type=Path)
    search.add_argument("--locate", action="store_true", help="Select and return one Python definition via vLLM")
    ask = commands.add_parser("ask", help="Answer a question with snapshot citations")
    ask.add_argument("database", type=Path)
    ask.add_argument("query")
    ask.add_argument("--version")
    ask.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    analyze = commands.add_parser("analyze", help="Start or resume a read-only call chain explanation")
    analyze.add_argument("database", type=Path)
    analyze.add_argument("task", type=Path)
    analyze.add_argument("--resume", action="store_true")
    analyze.add_argument("--path")
    analyze.add_argument("--symbol")
    analyze.add_argument("--question")
    analyze.add_argument("--definition-line", type=int)
    analyze.add_argument("--version")
    analyze.add_argument("--depth", type=int)
    analyze.add_argument("--limit", type=int)
    analyze.add_argument("--config", type=Path)
    edit_preview = commands.add_parser("edit-preview", help="Preview an exact edit against Git HEAD")
    edit_preview.add_argument("repository", type=Path)
    edit_preview.add_argument("path")
    edit_preview.add_argument("--old", required=True)
    edit_preview.add_argument("--new", required=True)
    test_run = commands.add_parser("test-run", help="Run the fixed test command in the isolated sandbox")
    test_run.add_argument("repository", type=Path)
    test_run.add_argument("path")
    test_run.add_argument("--old", required=True)
    test_run.add_argument("--new", required=True)
    args = parser.parse_args()
    if args.command == "analyze":
        start_options = (args.path, args.symbol, args.question, args.definition_line,
                         args.version, args.depth, args.limit, args.config)
        if args.resume and any(value is not None for value in start_options):
            analyze.error("--resume does not accept task start options")
        if not args.resume and any(value is None for value in start_options[:3]):
            analyze.error("starting a task requires --path, --symbol and --question")

    try:
        if args.command == "index":
            with args.config.open("rb") as stream:
                settings = tomllib.load(stream)["index"]
            limits = Limits(**{name: settings[name] for name in Limits.__dataclass_fields__})
            result = build_snapshot(args.repository, args.database, limits)
        elif args.command == "list":
            result = read_evidence(args.database, version=args.version)
        elif args.command == "calls":
            result = read_calls(args.database, args.path, args.symbol, direction=args.direction,
                                definition_line=args.definition_line, version=args.version,
                                limit=args.limit)
        elif args.command == "trace":
            result = trace_calls(args.database, args.path, args.symbol,
                                 definition_line=args.definition_line, version=args.version,
                                 depth=args.depth, limit=args.limit)
        elif args.command == "search":
            result = search_snapshot(args)
        elif args.command == "ask":
            from .answer import ask as ask_snapshot

            with args.config.open("rb") as stream:
                config = tomllib.load(stream)
            result = asyncio.run(ask_snapshot(args.database, args.query, config, args.version))
        elif args.command == "analyze":
            result = analyze_snapshot(args)
        elif args.command == "edit-preview":
            from .editing import preview_edit

            result = preview_edit(args.repository, args.path, args.old, args.new)
        elif args.command == "test-run":
            from .sandbox import FIXED_TEST_COMMAND, SandboxLimits, prepare_test_request, run_isolated_tests

            request = prepare_test_request(args.repository, args.path, args.old, args.new)
            limits = SandboxLimits()
            print(json.dumps({
                "status": "approval_required",
                "base_revision": request.base_revision,
                "path": request.path,
                "diff": request.diff,
                "command": list(FIXED_TEST_COMMAND),
                "limits": {
                    "timeout_seconds": limits.timeout_seconds,
                    "output_bytes": limits.output_bytes,
                    "memory": limits.memory,
                    "cpus": limits.cpus,
                    "pids": limits.pids,
                    "temporary_disk": limits.tmpfs,
                    "shared_memory": limits.shm_size,
                    "maximum_files": limits.max_files,
                    "maximum_snapshot_bytes": limits.max_snapshot_bytes,
                    "maximum_file_bytes": limits.max_file_bytes,
                },
            }, ensure_ascii=True, indent=2))
            if not sys.stdin.isatty():
                print("Interactive confirmation is required. No test was started.", file=sys.stderr)
                return
            try:
                confirmed = input("Run this fixed test command in the isolated container? Type y to continue: ")
            except EOFError:
                confirmed = ""
            if confirmed.strip().lower() != "y":
                print("Test run cancelled before the container started.", file=sys.stderr)
                return
            result = run_isolated_tests(request, approved=True, limits=limits)
        else:
            result = read_evidence(args.database, evidence_id=args.id)
    except (OSError, ValueError, KeyError, ImportError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, ensure_ascii=True, indent=2))
    if args.command == "analyze" and result["status"] == "failed":
        parser.exit(1)
    if args.command == "test-run" and result["status"] in ("failed", "timeout", "cancelled", "output_limit", "execution_error"):
        parser.exit(1)


def analyze_snapshot(args):
    from .workflow import analyze

    if args.resume:
        return analyze(args.database, args.task, resume=True)
    with (args.config or DEFAULT_CONFIG).open("rb") as stream:
        config = tomllib.load(stream)
    return analyze(args.database, args.task, config=config, path=args.path, symbol=args.symbol,
                   question=args.question, definition_line=args.definition_line, version=args.version,
                   depth=2 if args.depth is None else args.depth,
                   limit=100 if args.limit is None else args.limit)


def search_snapshot(args):
    with args.config.open("rb") as stream:
        config = tomllib.load(stream)
    settings = Settings(**config["retrieval"])
    settings = replace(settings, strategy=args.strategy or settings.strategy,
                       top_k=settings.top_k if args.top_k is None else args.top_k)
    with Retrieval(args.database, args.version) as retrieval:
        if args.locate:
            from .answer import inference_config
            from .embedding import BgeEncoder
            from .locate import locate

            if config["inference"].get("engine") != "vllm":
                raise ValueError("--locate requires vLLM")
            if args.top_k is not None or args.strategy not in (None, "function"):
                raise ValueError("--locate uses the top 10 function candidates")
            url, timeout, budget, _ = inference_config(config["inference"])
            encoder = BgeEncoder(args.model_dir or Path(config["project"]["data_dir"]) / "bge")
            return locate(retrieval, args.query, encoder, url, timeout, budget)
        encoder = None
        if settings.strategy != "bm25" and args.query.strip() and retrieval.rows:
            from .embedding import BgeEncoder

            encoder = BgeEncoder(args.model_dir or Path(config["project"]["data_dir"]) / "bge")
        return retrieval.search(args.query, settings, encoder)


if __name__ == "__main__":
    main()
