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
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from .answer import InferenceError, ask, inference_config
from .snapshot import Limits, build_snapshot, git, read_evidence


PAGE = Path(__file__).parent / "ui"


class Question(BaseModel):
    model_config = ConfigDict(extra='forbid')
    question: str = Field(min_length=1, max_length=8192)


def create_app(repository, database, config):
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

    @app.middleware("http")
    async def local_requests(request: Request, call_next):
        origin = request.headers.get("origin")
        allowed = request.headers.get("host") == host and origin in (None, f"http://{host}")
        if request.method != "GET":
            allowed = (allowed and origin == f"http://{host}" and secrets.compare_digest(
                request.headers.get("x-local-session", "").encode(), session.encode(),
            ))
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
        return {"repository": repository.name, "snapshot": snapshot(), "busy": task_lock.locked()}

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
        current = snapshot()
        if current is None:
            raise HTTPException(409, "Import the repository first")

        async def stream():
            queue = asyncio.Queue(maxsize=1)

            async def on_delta(text):
                await queue.put({"type": "delta", "text": text})

            async def run():
                if task_lock.locked():
                    await queue.put({"type": "error", "message": "Another task is running"})
                    return
                async with task_lock:
                    try:
                        result = await ask(database, body.question, config, current["version"],
                                           on_delta=on_delta)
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

        return StreamingResponse(stream(), media_type="application/x-ndjson")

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

    return app


def main():
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", type=Path)
    parser.add_argument("database", type=Path)
    parser.add_argument("--config", type=Path, default=Path("configs/mvp.example.toml"))
    args = parser.parse_args()
    with args.config.open("rb") as stream:
        config = tomllib.load(stream)
    app = create_app(args.repository, args.database, config)
    uvicorn.run(app, host=config["server"]["host"], port=config["server"]["port"])


if __name__ == "__main__":
    main()
