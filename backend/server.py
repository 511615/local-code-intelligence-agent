"""Serve the single-repository local browser interface."""

import argparse
import asyncio
from collections import OrderedDict
from contextlib import closing, suppress
import json
import logging
from pathlib import Path
import secrets
import sqlite3
import subprocess
import tomllib

from anyio import CancelScope, to_thread
from fastapi import FastAPI, HTTPException, Path as PathParam, Query, Request, Response
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from .answer import InferenceError, ask, inference_config, summarize_history
from .history import History
from .read_budget import read_connection
from .snapshot import Limits, build_snapshot, git, read_evidence


PAGE = Path(__file__).parent / "ui"


class Question(BaseModel):
    model_config = ConfigDict(extra='forbid')
    question: str = Field(min_length=1, max_length=8192)
    history_id: int | None = Field(default=None, strict=True, ge=1, le=2**63 - 1)


class TaskStream(StreamingResponse):
    def __init__(self, events, lock):
        super().__init__(events, media_type="application/x-ndjson")
        self.lock = lock

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                try:
                    await self.body_iterator.aclose()
                finally:
                    if self.lock.locked():
                        self.lock.release()


def create_app(repository, database, config, *, history_db=None):
    repository = Path(repository).resolve(strict=True)
    database = Path(database).resolve()
    inference_config(config["inference"])
    if config["server"]["host"] != "127.0.0.1":
        raise ValueError("Browser server requires 127.0.0.1")
    if git(repository, "rev-parse", "--show-prefix").stdout.strip():
        raise ValueError("Pass the Git worktree root")
    if database.is_relative_to(repository):
        raise ValueError("Place the index database outside the indexed repository")

    limits = Limits(**{name: config["index"][name] for name in Limits.__dataclass_fields__})
    host = f'127.0.0.1:{config["server"]["port"]}'
    session = secrets.token_urlsafe()
    task_lock = asyncio.Lock()
    citations = OrderedDict()
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.mount("/assets", StaticFiles(directory=PAGE), name="assets")

    def snapshot():
        if not database.is_file():
            return None
        with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as db:
            db.row_factory = sqlite3.Row
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'active' AND type = 'table'"
            ).fetchone():
                return None
            row = db.execute(
                "SELECT snapshots.* FROM snapshots JOIN active USING (version) WHERE singleton=1"
            ).fetchone()
            if row is None:
                return None
            result = dict(row)
            if Path(result.pop("root")) != repository:
                raise ValueError("Index belongs to a different repository")
            return result

    # Reject preexisting databases from other repositories before exposing endpoints.
    snapshot()
    history = History(history_db, repository, database) if history_db is not None else None

    @app.middleware("http")
    async def local_requests(request: Request, call_next):
        origin = request.headers.get("origin")
        allowed = request.headers.get("host") == host and origin in (None, f"http://{host}")
        if request.method != "GET":
            allowed = allowed and origin == f"http://{host}"
        path = request.url.path
        history_request = history is not None and (path == "/api/history" or path.startswith("/api/history/"))
        if request.method != "GET" or history_request:
            allowed = allowed and secrets.compare_digest(
                request.headers.get("x-local-session", "").encode(), session.encode(),
            )
        if not allowed:
            return HTMLResponse("Forbidden", status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
        )
        return response

    @app.get("/")
    async def home():
        return HTMLResponse((PAGE / "index.html").read_text(encoding="utf-8").replace(
            "__LOCAL_SESSION__", session,
        ))

    @app.get("/api/status")
    async def status():
        result = {"repository": repository.name, "snapshot": snapshot(), "busy": task_lock.locked()}
        if history is not None:
            result["history_enabled"] = True
        return result

    @app.post("/api/index")
    async def index():
        if task_lock.locked():
            raise HTTPException(409, "Another task is running")
        async with task_lock:
            try:
                return await to_thread.run_sync(build_snapshot, repository, database, limits)
            except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
                raise HTTPException(400, str(error)) from error

    @app.post("/api/ask")
    async def question(body: Question):
        if task_lock.locked():
            raise HTTPException(409, "Another task is running")
        await task_lock.acquire()
        try:
            current = snapshot()
            if current is None:
                raise HTTPException(409, "Import the repository first")
            version = current["version"]
            history_context = None
            if body.history_id is not None:
                if history is None:
                    raise HTTPException(400, "问答历史未启用，请取消追问来源后重新提交。")
                try:
                    entry = await to_thread.run_sync(history.detail, body.history_id)
                    if entry is None:
                        raise HTTPException(404, "所选历史记录已删除，请重新选择或取消追问来源。")
                    if entry["version"] != version:
                        raise HTTPException(409, "所选问答来自旧快照，请选择当前快照的记录或取消追问来源。")
                    history_context = await to_thread.run_sync(summarize_history, database, version, entry)
                except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
                    raise HTTPException(503, "暂时无法读取历史记录，请重试。") from error

        except BaseException:
            task_lock.release()
            raise

        async def stream():
            queue = asyncio.Queue(maxsize=1)

            async def on_delta(text):
                await queue.put({"type": "delta", "text": text})

            async def run():
                try:
                    ask_options = {"on_delta": on_delta}
                    if history_context is not None:
                        ask_options["history"] = history_context
                    result = await ask(database, body.question, config, version, **ask_options)
                    if history is not None:
                        try:
                            result["history_id"] = await to_thread.run_sync(history.save, body.question, result)
                        except (OSError, sqlite3.Error):
                            logging.getLogger(__name__).warning("Could not persist answer history")
                            result["history_id"] = None
                    for item in result["references"]:
                        key = secrets.token_urlsafe()
                        citations[key] = item["id"], item["version"]
                        item["link"] = key
                        if len(citations) > 1024:
                            citations.popitem(last=False)
                    await queue.put({"type": "result", **result})
                except (InferenceError, OSError, ValueError, ImportError, sqlite3.Error) as error:
                    await queue.put({"type": "error", "message": str(error)})
                except Exception:
                    logging.getLogger(__name__).exception("Question failed")
                    await queue.put({"type": "error", "message": "Question processing failed"})

            task = asyncio.create_task(run())
            try:
                while True:
                    event = await queue.get()
                    yield json.dumps(event, ensure_ascii=False) + "\n"
                    if event["type"] != "delta":
                        return
            finally:
                task.cancel()
                with CancelScope(shield=True), suppress(asyncio.CancelledError):
                    await task

        return TaskStream(stream(), task_lock)

    @app.get("/api/evidence/{key}")
    async def evidence(key: str):
        if key not in citations:
            raise HTTPException(404, "Unknown or expired citation")
        evidence_id, version = citations[key]
        row = read_evidence(database, evidence_id=evidence_id)
        if row["version"] != version:
            raise HTTPException(404, "Citation version mismatch")
        current = snapshot()
        return {**row, "historical": current is None or current["version"] != version}

    if history is not None:
        def history_entry(entry_id):
            result = history.detail(entry_id)
            if result is None:
                raise HTTPException(404, "找不到这条历史记录")
            return result

        @app.get("/api/history")
        def list_history(before: int | None = Query(None, ge=1, le=2**63 - 1)):
            return history.page(before)

        @app.get("/api/history/{entry_id}")
        def read_history(entry_id: int = PathParam(ge=1, le=2**63 - 1)):
            return history_entry(entry_id)

        @app.get("/api/history/{entry_id}/evidence/{evidence_id}")
        def history_evidence(evidence_id: str, entry_id: int = PathParam(ge=1, le=2**63 - 1)):
            entry = history_entry(entry_id)
            version = entry["version"]
            try:
                if not any(ref["id"] == evidence_id and ref["version"] == version
                           for ref in entry["references"]):
                    raise ValueError("Unknown history citation")
                with read_connection(database) as db:
                    db.row_factory = sqlite3.Row
                    row = db.execute("""
                        SELECT e.*, NOT EXISTS (
                            SELECT 1 FROM active WHERE singleton = 1 AND version = e.version
                        ) AS historical
                        FROM evidence AS e JOIN snapshots AS s ON s.version = e.version
                        WHERE e.id = ? AND e.version = ? AND s.root = ?
                        """, (evidence_id, version, str(repository))).fetchone()
                if row is None:
                    raise ValueError("History citation version unavailable")
            except (OSError, ValueError, sqlite3.Error) as error:
                raise HTTPException(404, "这条引用对应的源码快照已不可用") from error
            return {**row, "historical": bool(row["historical"])}

        @app.delete("/api/history/{entry_id}", status_code=204)
        def delete_history(entry_id: int = PathParam(ge=1, le=2**63 - 1)):
            if not history.delete(entry_id):
                raise HTTPException(404, "找不到这条历史记录")
            return Response(status_code=204)

    return app


def main():
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", type=Path)
    parser.add_argument("database", type=Path)
    parser.add_argument("--history-db", type=Path)
    parser.add_argument("--config", type=Path, default=Path("configs/mvp.example.toml"))
    args = parser.parse_args()
    with args.config.open("rb") as stream:
        config = tomllib.load(stream)
    app = create_app(args.repository, args.database, config, history_db=args.history_db)
    uvicorn.run(app, host=config["server"]["host"], port=config["server"]["port"])


if __name__ == "__main__":
    main()
