"""Run a resumable, read-only explanation of a bounded Python call chain."""

import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from time import perf_counter

from .answer import InferenceError, TransientInferenceError, answer_candidates, inference_config, validate_question
from .call_graph import call_snapshot, trace_calls, validate_call_query
from .read_budget import ReadDeadline
from .retrieval import Retrieval, Settings
from .snapshot import digest, read_evidence


APP_ID = 0x4C434941
FORMAT_VERSION = 1
STEPS = ("trace", "collect", "generate")
MAX_ATTEMPTS = 2
READ_SECONDS = 15
SIDECARS = ("-journal", "-wal", "-shm")


def check_task_path(database, task):
    protected = (database, *(Path(f"{database}{suffix}") for suffix in SIDECARS))
    targets = (task, *(Path(f"{task}{suffix}") for suffix in SIDECARS))
    for target in targets:
        for source in protected:
            if target.resolve() == source.resolve():
                raise ValueError("Task file conflicts with the index or its SQLite sidecars")
            try:
                same_file = target.samefile(source)
            except FileNotFoundError:
                same_file = False
            if same_file:
                raise ValueError("Task file conflicts with the index or its SQLite sidecars")
        if target in targets[1:] and target.is_symlink():
            raise ValueError("Task SQLite sidecars must not be symbolic links")


def open_task(task):
    db = sqlite3.connect(task.as_uri() + "?mode=rw", uri=True, timeout=1, isolation_level=None)
    try:
        db.execute("PRAGMA trusted_schema = OFF")
    except BaseException:
        db.close()
        raise
    return db


def start_task(task, request):
    if any(Path(f"{task}{suffix}").exists() for suffix in SIDECARS):
        raise ValueError("Task path already has SQLite sidecar files. Use a new task path.")
    task.parent.mkdir(parents=True, exist_ok=True)
    try:
        with task.open("xb"):
            pass
    except FileExistsError as error:
        raise ValueError("Task file already exists. Use --resume or choose a new path.") from error
    with closing(open_task(task)) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(f"PRAGMA application_id = {APP_ID}")
        db.execute(f"PRAGMA user_version = {FORMAT_VERSION}")
        db.execute("""CREATE TABLE task (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            payload TEXT NOT NULL, checksum TEXT NOT NULL
        )""")
        state = {"workflow_version": FORMAT_VERSION, "request": request, "steps": {
            step: {"status": "pending", "attempts": 0, "failures": [], "output": None}
            for step in STEPS
        }}
        db.execute("INSERT INTO task VALUES (1, ?, ?)", (json.dumps(state), digest(state)))
        db.commit()


def request_parameters(database, config, path, symbol, question, definition_line, version, depth, limit):
    validate_question(question)
    validate_call_query(path, symbol, definition_line, limit)
    if not symbol or type(depth) is not int or not 0 <= depth <= 8:
        raise ValueError("Analysis requires a symbol and a depth between 0 and 8")
    inference = config["inference"]
    inference_config(inference)
    settings = Settings(**config["retrieval"])
    with call_snapshot(database, version, deadline=ReadDeadline(READ_SECONDS)) as (_, version, _):
        pass
    return {
        "database": str(database), "version": version, "path": path, "symbol": symbol,
        "question": question, "definition_line": definition_line, "depth": depth, "limit": limit,
        "top_k": settings.top_k, "inference": {key: inference[key] for key in (
            "base_url", "request_timeout_seconds", "max_input_tokens", "max_output_tokens",
            "context_tokens", "parallel",
            "engine",
        ) if key in inference},
    }


def load_task(db, database):
    app_id = db.execute("PRAGMA application_id").fetchone()[0]
    if app_id != APP_ID:
        raise ValueError("Not an initialized analysis task file. Choose a new path to start over.")
    if db.execute("PRAGMA user_version").fetchone()[0] != FORMAT_VERSION:
        raise ValueError("Unsupported analysis task version")
    try:
        payload, checksum = db.execute("SELECT payload, checksum FROM task WHERE singleton = 1").fetchone()
        state = json.loads(payload)
        if digest(state) != checksum:
            raise ValueError("Task payload checksum mismatch")
        if state["workflow_version"] != FORMAT_VERSION or tuple(state["steps"]) != STEPS:
            raise ValueError("Invalid workflow layout")
        request = state["request"]
        if Path(request["database"]) != database:
            raise ValueError("Task source index does not match the supplied index path")
        validate_question(request["question"])
        validate_call_query(request["path"], request["symbol"], request["definition_line"], request["limit"])
        inference_config(request["inference"])
        Settings(strategy="bm25", top_k=request["top_k"])
        if (not request["symbol"] or not isinstance(request["version"], str)
                or type(request["depth"]) is not int or not 0 <= request["depth"] <= 8):
            raise ValueError("Invalid task origin or snapshot")
        validate_steps(state["steps"], request["version"])
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError) as error:
        raise ValueError(f"Invalid analysis task record: {error}") from error
    return state


def validate_steps(steps, version):
    ready = True
    for name, step in steps.items():
        status, attempts, failures, output = (step[key] for key in ("status", "attempts", "failures", "output"))
        if (type(attempts) is not int or not 0 <= attempts <= (MAX_ATTEMPTS if name == "generate" else 1)
                or not isinstance(failures, list) or any(not isinstance(item, str) for item in failures)
                or attempts != len(failures) + (status == "completed")
                or status not in {"pending", "completed", "retryable", "failed"}
                or (status == "pending") != (attempts == 0)
                or (not ready and status != "pending")
                or (status == "retryable" and (name != "generate" or attempts >= MAX_ATTEMPTS))):
            raise ValueError("Invalid task step status")
        if status == "completed":
            required = {"trace": ("origin", "calls", "truncated"), "collect": ("candidates",),
                        "generate": ("status", "references", "prompt_evidence_ids", "input_tokens", "output_tokens")}
            if output["version"] != version or any(key not in output for key in required[name]):
                raise ValueError("Invalid task step output")
        elif output is not None:
            raise ValueError("Unfinished task step contains output")
        ready = status == "completed"


def next_step(steps):
    for name, step in steps.items():
        if step["status"] in {"pending", "retryable"}:
            return name
        if step["status"] == "failed":
            break
    return None


def task_result(state):
    request, steps = state["request"], state["steps"]
    failed = next((name for name, step in steps.items() if step["status"] == "failed"), None)
    traced = steps["trace"]["output"]
    return {
        "workflow_version": FORMAT_VERSION, "version": request["version"],
        "status": "failed" if failed else "completed", "failed_step": failed,
        "scope": {"kind": "statically_resolved_python_calls", "depth_limit": request["depth"],
                  "call_limit": request["limit"], "truncated": traced["truncated"] if traced else None},
        "steps": steps,
    }


def trace_step(database, request):
    trace = trace_calls(database, request["path"], request["symbol"], version=request["version"],
                        depth=request["depth"], limit=request["limit"],
                        definition_line=request["definition_line"], include_origin=True,
                        deadline=ReadDeadline(READ_SECONDS))
    if not trace["available"]:
        raise ValueError("Call index unavailable for the selected snapshot")
    return trace


def evidence_row(database, evidence_id, version, deadline):
    row = read_evidence(database, evidence_id=evidence_id, deadline=deadline)
    if row["version"] != version:
        raise ValueError("Evidence does not belong to the task snapshot")
    return row


def collect_step(database, request, trace):
    deadline = ReadDeadline(READ_SECONDS)
    version, limit = request["version"], request["top_k"]
    selected = {trace["origin"]["evidence_id"]: "origin"}
    for call in trace["calls"]:
        deadline.remaining()
        for field, source in (("site", "call_site"), ("callee", "target_definition")):
            evidence_id = call[field]["evidence_id"]
            if evidence_id and len(selected) < limit:
                selected.setdefault(evidence_id, source)
    if len(selected) < limit:
        settings = Settings(strategy="bm25", top_k=limit)
        try:
            with Retrieval(database, version, deadline=deadline) as retrieval:
                hits = retrieval.search(request["question"], settings)
        except sqlite3.OperationalError as error:
            if deadline.expired():
                raise TimeoutError("BM25 exceeded its time budget") from error
            raise
        for hit in hits:
            deadline.remaining()
            if len(selected) == limit:
                break
            selected.setdefault(hit["id"], "bm25")
    for evidence_id in selected:
        evidence_row(database, evidence_id, version, deadline)
    deadline.remaining()
    return {"version": version, "candidates": [{"id": key, "source": value} for key, value in selected.items()]}


def generate_step(database, request, collected):
    version = request["version"]
    deadline = ReadDeadline(READ_SECONDS)
    rows = [evidence_row(database, item["id"], version, deadline) for item in collected["candidates"]]
    question = (f"Explain the statically supported behavior of {request['symbol']} in {request['path']}. "
                f"Answer this user question in its language: {request['question']}")
    settings = request["inference"]
    return asyncio.run(answer_candidates(question, rows, version, inference_config(settings),
                                         engine=settings.get("engine", "llama.cpp")))


def execute_step(database, state, name):
    steps, request = state["steps"], state["request"]
    step = steps[name]
    start = perf_counter()
    step["attempts"] += 1
    try:
        if name == "trace":
            output = trace_step(database, request)
        elif name == "collect":
            output = collect_step(database, request, steps["trace"]["output"])
        else:
            output = generate_step(database, request, steps["collect"]["output"])
    except (ValueError, OSError, sqlite3.Error, InferenceError) as error:
        step["failures"].append(str(error))
        can_retry = isinstance(error, TransientInferenceError) and step["attempts"] < MAX_ATTEMPTS
        step["status"] = "retryable" if can_retry else "failed"
    else:
        step["status"] = "completed"
        step["output"] = output
    step["elapsed_ms"] = (perf_counter() - start) * 1000


def continue_task(database, task):
    try:
        with closing(open_task(task)) as db:
            db.execute("BEGIN")
            state = load_task(db, database)
            db.commit()
            with call_snapshot(database, state["request"]["version"], deadline=ReadDeadline(READ_SECONDS)):
                pass
            while next_step(state["steps"]) is not None:
                db.execute("BEGIN IMMEDIATE")
                state = load_task(db, database)
                name = next_step(state["steps"])
                if name is not None:
                    execute_step(database, state, name)
                    db.execute("UPDATE task SET payload = ?, checksum = ? WHERE singleton = 1",
                               (json.dumps(state), digest(state)))
                db.commit()
            return task_result(state)
    except sqlite3.OperationalError as error:
        if getattr(error, "sqlite_errorcode", 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise ValueError("Task file is busy. Retry with --resume.") from error
        raise


def analyze(database, task, *, config=None, path=None, symbol=None, question=None,
            definition_line=None, version=None, depth=2, limit=100, resume=False):
    """Start or resume one task. Only the task file is opened for writing."""
    database = Path(database).resolve(strict=True)
    task_path = Path(task)
    if not resume and task_path.is_symlink():
        raise ValueError("Task file already exists. Use --resume or choose a new path.")
    task = task_path.resolve()
    check_task_path(database, task)
    if resume:
        if not task.is_file():
            raise ValueError("Analysis task file does not exist")
    else:
        request = request_parameters(database, config, path, symbol, question, definition_line, version, depth, limit)
        start_task(task, request)
    return continue_task(database, task)
