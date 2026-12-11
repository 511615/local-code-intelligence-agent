import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import tomllib
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.answer import InferenceError
from backend.history import History
from backend.sandbox import SandboxError
from backend.server import create_app
from backend.snapshot import build_snapshot, git, read_evidence


class ServerTests(unittest.TestCase):
    def test_local_import_and_citation_lifecycle(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            repo.mkdir()
            git(repo, "init", "--quiet")
            source = repo / "demo.py"
            source.write_text("def count():\n    return 4\n", encoding="utf-8")
            db = root / "index.sqlite"
            with Path("configs/mvp.example.toml").open("rb") as stream:
                config = tomllib.load(stream)
            origin = "http://127.0.0.1:8000"
            with TestClient(create_app(repo, db, config), base_url=origin) as client:
                status = client.get("/api/status").json()
                self.assertIsNone(status["snapshot"])
                self.assertNotIn("history_enabled", status)
                self.assertEqual(client.get("/api/history").status_code, 404)
                self.assertEqual(client.get("/api/status", headers={"Host": "invalid"}).status_code, 403)
                self.assertEqual(client.post("/api/index").status_code, 403)
                session = re.search(r'name="local-session" content="([^"]+)"', client.get("/").text)[1]
                headers = {"Origin": origin, "X-Local-Session": session}
                self.assertEqual(client.post("/api/index", headers={
                    **headers, "Origin": "http://127.0.0.1:8001",
                }).status_code, 403)
                index = client.post("/api/index", headers=headers).json()
                row = next(row for row in read_evidence(db) if row["name"] == "count")
                self.assertEqual(client.get("/api/evidence/" + row["id"]).status_code, 404)

                async def answer(database, question, settings, version, *, on_delta):
                    self.assertEqual(version, index["version"])
                    await on_delta("Four [E1]")
                    return {"answer": "Four [E1]", "references": [{**row, "label": "E1"}],
                            "version": version}

                with patch("backend.server.ask", side_effect=answer):
                    response = client.post("/api/ask", headers=headers, json={"question": "count?"})
                delta, final = map(json.loads, response.text.splitlines())
                self.assertEqual(delta, {"type": "delta", "text": "Four [E1]"})
                self.assertEqual(final["type"], "result")
                self.assertNotIn("history_id", final)
                url = "/api/evidence/" + final["references"][0]["link"]
                self.assertFalse(client.get(url).json()["historical"])
                source.write_text("def count():\n    return 9\n", encoding="utf-8")
                self.assertEqual(client.post("/api/index", headers=headers).status_code, 200)
                citation = client.get(url).json()
                self.assertTrue(citation["historical"])
                self.assertIn("return 4", citation["source"])

    def test_browser_test_preview_requires_flag_and_consumes_approval(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            repo.mkdir()
            git(repo, "init", "--quiet")
            source = repo / "demo.py"
            source.write_bytes(b"VALUE = 1\n")
            git(repo, "add", "demo.py")
            git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "commit", "--quiet", "--no-verify", "-m", "fixture")
            db = root / "index.sqlite"
            with Path("configs/mvp.example.toml").open("rb") as stream:
                config = tomllib.load(stream)
            origin = "http://127.0.0.1:8000"
            edit = {"path": "demo.py", "old_text": "VALUE = 1", "new_text": "VALUE = 2"}

            def headers(client):
                token = re.search(r'name="local-session" content="([^"]+)"', client.get("/").text)[1]
                return {"Origin": origin, "X-Local-Session": token}

            with TestClient(create_app(repo, db, config), base_url=origin) as client:
                self.assertEqual(client.post("/api/test-preview", headers=headers(client),
                                             json=edit).status_code, 404)
            config["features"]["allow_test_execution"] = True
            with TestClient(create_app(repo, db, config), base_url=origin) as client, \
                    patch("backend.server.run_isolated_tests", side_effect=[
                        {"status": "failed", "exit_code": 1}, SandboxError("missing test image"),
                    ]) as run:
                auth = headers(client)
                preview = client.post("/api/test-preview", headers=auth, json=edit).json()
                self.assertIn("+VALUE = 2", preview["diff"])
                approval = {"approval": preview["approval"]}
                self.assertEqual(client.post("/api/test-run", json=approval).status_code, 403)
                self.assertEqual(client.post("/api/test-run", headers=auth, json={
                    **approval, "command": "unexpected",
                }).status_code, 422)
                run.assert_not_called()
                source.write_bytes(b"VALUE = 3\n")
                git(repo, "add", "demo.py")
                git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "--quiet", "--no-verify", "-m", "another revision")
                response = client.post("/api/test-run", headers=auth, json=approval)
                self.assertEqual(response.json()["status"], "failed")
                candidate = run.call_args.args[0]
                self.assertEqual(candidate.base_revision, preview["base_revision"])
                self.assertEqual(candidate.edited_bytes, b"VALUE = 2\n")
                self.assertTrue(run.call_args.kwargs["approved"])
                self.assertEqual(client.post("/api/test-run", headers=auth, json=approval).status_code, 409)
                newer = client.post("/api/test-preview", headers=auth,
                                    json={**edit, "old_text": "VALUE = 3"}).json()
                response = client.post("/api/test-run", headers=auth, json={"approval": newer["approval"]})
                self.assertEqual(response.json()["status"], "execution_error")
                self.assertEqual(run.call_count, 2)
                self.assertEqual(source.read_bytes(), b"VALUE = 3\n")


    def test_writeback_requires_passed_test_and_consumes_approval(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            repo.mkdir()
            git(repo, "init", "--quiet")
            source = repo / "demo.py"
            source.write_bytes(b"VALUE = 1\n")
            git(repo, "add", "demo.py")
            git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "commit", "--quiet", "-m", "fixture")
            config = tomllib.loads(Path("configs/mvp.example.toml").read_text(encoding="utf-8"))
            config["features"]["allow_test_execution"] = True
            origin = "http://127.0.0.1:8000"
            def headers(client):
                token = re.search(r'name="local-session" content="([^"]+)"', client.get("/").text)[1]
                return {"Origin": origin, "X-Local-Session": token}

            with TestClient(create_app(repo, root / "index.sqlite", config), base_url=origin) as client:
                self.assertEqual(client.post("/api/test-writeback", headers=headers(client),
                                             json={"approval": "unused"}).status_code, 404)
            config["features"]["allow_edit"] = True
            with TestClient(create_app(repo, root / "index.sqlite", config), base_url=origin) as client, \
                    patch("backend.server.run_isolated_tests", side_effect=[
                        {"status": "failed", "exit_code": 1}, {"status": "passed", "exit_code": 0},
                    ]):
                auth = headers(client)
                edit = {"path": "demo.py", "old_text": "VALUE = 1", "new_text": "VALUE = 2"}
                for passed in (False, True):
                    plan = client.post("/api/test-preview", headers=auth, json=edit).json()
                    approval = {"approval": plan["approval"]}
                    self.assertEqual(client.post("/api/test-writeback", headers=auth, json=approval).status_code, 409)
                    test = client.post("/api/test-run", headers=auth, json=approval).json()
                    self.assertEqual(test.get("can_writeback", False), passed)
                    self.assertEqual(source.read_bytes(), b"VALUE = 1\n")
                    response = client.post("/api/test-writeback", headers=auth, json=approval)
                    self.assertEqual(response.status_code, 200 if passed else 409)
                self.assertEqual(source.read_bytes(), b"VALUE = 2\n")
                self.assertEqual(client.post("/api/test-writeback", headers=auth, json=approval).status_code, 409)


class HistoryTests(unittest.TestCase):
    origin = "http://127.0.0.1:8000"

    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.root = Path(directory)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "--quiet")
        self.source = self.repo / "demo.py"
        self.source.write_text("def count():\n    return 4\n", encoding="utf-8")
        self.index = self.root / "index.sqlite"
        self.history = self.root / "history.sqlite"
        with Path("configs/mvp.example.toml").open("rb") as stream:
            self.config = tomllib.load(stream)
        self.version = build_snapshot(self.repo, self.index)["version"]
        self.row = next(row for row in read_evidence(self.index) if row["name"] == "count")

    def app(self):
        return create_app(self.repo, self.index, self.config, history_db=self.history)

    def headers(self, client):
        token = re.search(r'name="local-session" content="([^"]+)"', client.get("/").text)[1]
        return {"Origin": self.origin, "X-Local-Session": token}

    def result(self, status="answered"):
        return {"status": status, "answer": "Four [E1]" if status == "answered" else "",
                "references": [{**self.row, "label": "E1"}] if status == "answered" else [],
                "version": self.version, "prompt_version": "test", "input_tokens": 20,
                "output_tokens": 4, "skipped_evidence": 0, "first_token_ms": 1, "elapsed_ms": 2}

    def test_restart_reindex_authorization_and_delete(self):
        with TestClient(self.app(), base_url=self.origin) as client:
            headers = self.headers(client)
            for status in ("answered", "insufficient_evidence"):
                with patch("backend.server.ask", return_value=self.result(status)):
                    final = json.loads(client.post("/api/ask", headers=headers,
                                                   json={"question": status}).text)
                self.assertEqual(final["history_id"], 1 if status == "answered" else 2)
        self.source.write_text("def count():\n    return 9\n", encoding="utf-8")
        build_snapshot(self.repo, self.index)
        with TestClient(self.app(), base_url=self.origin) as client:
            stale = headers
            headers = self.headers(client)
            evidence_url = f"/api/history/1/evidence/{self.row['id']}"
            for url in ("/api/history", "/api/history/1", evidence_url):
                for invalid in ({}, stale, {**headers, "Origin": "http://127.0.0.1:8001"}):
                    self.assertEqual(client.get(url, headers=invalid).status_code, 403)
            self.assertTrue(client.get("/api/status").json()["history_enabled"])
            self.assertEqual(client.get("/api/history/2", headers=headers).json()["status"], "insufficient_evidence")
            detail = client.get("/api/history/1", headers=headers).json()
            self.assertEqual((detail["question"], detail["answer"], detail["version"]),
                             ("answered", "Four [E1]", self.version))
            self.assertNotIn("source", detail["references"][0])
            evidence = client.get(evidence_url, headers=headers).json()
            self.assertIn("return 4", evidence["source"])
            self.assertTrue(evidence["historical"])
            self.assertEqual(client.get("/api/history/1/evidence/unlisted", headers=headers).status_code, 404)
            with closing(sqlite3.connect(self.index)) as db, db:
                db.execute("DELETE FROM snapshots WHERE version = ?", (self.version,))
            self.assertEqual(client.get(evidence_url, headers=headers).status_code, 404)
            self.index.rename(self.root / "offline.sqlite")
            self.assertEqual(client.get(evidence_url, headers=headers).status_code, 404)
            self.assertEqual(client.get("/api/history/1", headers=headers).status_code, 200)
            self.assertEqual(client.delete("/api/history/1", headers=stale).status_code, 403)
            self.assertEqual(client.delete("/api/history/1", headers=headers).status_code, 204)
            self.assertEqual(client.get("/api/history/1", headers=headers).status_code, 404)
            self.assertEqual(client.get(evidence_url, headers=headers).status_code, 404)

    def test_explicit_history_id_is_passed_to_model(self):
        history = History(self.history, self.repo, self.index)
        history.save("old question", self.result())
        with TestClient(self.app(), base_url=self.origin) as client:
            headers = self.headers(client)
            captured = {}

            async def answer(database, question, settings, version, *, on_delta, history=None):
                captured["history"] = history
                return self.result()

            with patch("backend.server.ask", side_effect=answer):
                final = json.loads(client.post("/api/ask", headers=headers,
                                               json={"question": "follow up", "history_id": 1}).text)
            self.assertEqual(final["type"], "result")
            self.assertEqual(captured["history"]["question"], "old question")
            self.assertEqual(captured["history"]["status"], "answered")
            self.assertEqual(captured["history"]["references"], [
                {key: self.row[key] for key in ("path", "name", "start_line", "end_line")},
            ])
            self.assertNotIn("answer", captured["history"])

    def test_history_id_requires_enabled_and_existing_record(self):
        with TestClient(create_app(self.repo, self.index, self.config), base_url=self.origin) as client:
            headers = self.headers(client)
            response = client.post("/api/ask", headers=headers,
                                  json={"question": "follow up", "history_id": 1})
            self.assertEqual(response.status_code, 400)
        with TestClient(self.app(), base_url=self.origin) as client:
            headers = self.headers(client)
            response = client.post("/api/ask", headers=headers,
                                  json={"question": "follow up", "history_id": 99})
            self.assertEqual(response.status_code, 404)

    def test_followup_validation_errors_release_task_lock(self):
        history = History(self.history, self.repo, self.index)
        entry_id = history.save("old question", self.result())
        self.source.write_text("def count():\n    return 9\n", encoding="utf-8")
        build_snapshot(self.repo, self.index)
        with TestClient(self.app(), base_url=self.origin) as client:
            headers = self.headers(client)
            body = {"question": "follow up", "history_id": entry_id}
            with patch("backend.server.ask") as model:
                for invalid in (True, "1", 0):
                    response = client.post("/api/ask", headers=headers, json={**body, "history_id": invalid})
                    self.assertEqual(response.status_code, 422)
                self.assertEqual(client.post("/api/ask", headers=headers, json=body).status_code, 409)
                with patch.object(History, "detail", side_effect=sqlite3.OperationalError("busy")):
                    self.assertEqual(client.post("/api/ask", headers=headers, json=body).status_code, 503)
                history.delete(entry_id)
                self.assertEqual(client.post("/api/ask", headers=headers, json=body).status_code, 404)
                model.assert_not_called()
            self.assertFalse(client.get("/api/status").json()["busy"])

    def test_followup_can_finish_after_selected_record_is_deleted(self):
        history = History(self.history, self.repo, self.index)
        entry_id = history.save("old question", self.result())
        with TestClient(self.app(), base_url=self.origin) as client:
            headers = self.headers(client)

            async def answer(database, question, settings, version, *, on_delta, history):
                self.assertTrue(store.delete(entry_id))
                self.assertEqual(history["question"], "old question")
                self.assertEqual(version, self.version)
                return {**self.result(), "history_context": "used"}

            store = history
            with patch("backend.server.ask", side_effect=answer):
                response = client.post("/api/ask", headers=headers,
                                       json={"question": "follow up", "history_id": entry_id})
            final = json.loads(response.text)
            self.assertEqual(final["history_context"], "used")
            self.assertIsNone(history.detail(entry_id))
            self.assertEqual(history.detail(final["history_id"])["question"], "follow up")

    def test_pagination_and_ids_are_not_reused(self):
        history = History(self.history, self.repo, self.index)
        for _ in range(21):
            history.save("question", self.result())
        with TestClient(self.app(), base_url=self.origin) as client:
            headers = self.headers(client)
            first = client.get("/api/history", headers=headers).json()
            self.assertEqual([item["id"] for item in first["items"]], list(range(21, 1, -1)))
            second = client.get("/api/history", params={"before": first["next_before"]}, headers=headers).json()
            self.assertEqual([item["id"] for item in second["items"]], [1])
            self.assertIsNone(second["next_before"])
            self.assertEqual(client.get("/api/history?before=0", headers=headers).status_code, 422)
            self.assertEqual(client.delete("/api/history/21", headers=headers).status_code, 204)
        self.assertEqual(history.save("another", self.result()), 22)

    def test_rejects_foreign_or_aliased_databases(self):
        alias = self.root / "alias.sqlite"
        os.link(self.index, alias)
        for path in (self.index, Path(f"{self.index}-wal"), alias, self.repo / "history.sqlite"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                create_app(self.repo, self.index, self.config, history_db=path)
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute("CREATE TABLE unrelated (value TEXT)")
        with self.assertRaisesRegex(ValueError, "type or format"):
            self.app()
        self.history.unlink()
        self.app()
        with self.assertRaisesRegex(ValueError, "different repository or index"):
            create_app(self.repo, self.root / "different.sqlite", self.config, history_db=self.history)
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute("PRAGMA user_version = 2")
        with self.assertRaisesRegex(ValueError, "type or format"):
            self.app()

    def test_rejects_wrong_schema_with_valid_markers(self):
        self.app()
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute("DROP TABLE history")
            db.execute("""CREATE TABLE history (
                id INTEGER PRIMARY KEY, created_at TEXT NOT NULL,
                question TEXT NOT NULL, payload TEXT NOT NULL
            )""")
        with self.assertRaisesRegex(ValueError, "type or format"):
            self.app()

    def test_initialization_failure_can_be_retried(self):
        with patch("backend.history.sqlite3.connect", side_effect=sqlite3.OperationalError("test failure")):
            with self.assertRaisesRegex(sqlite3.OperationalError, "test failure"):
                History(self.history, self.repo, self.index)
        self.assertFalse(self.history.exists())
        self.assertEqual(History(self.history, self.repo, self.index).page(None)["items"], [])

    def test_model_failure_and_save_failure(self):
        with TestClient(self.app(), base_url=self.origin) as client:
            headers = self.headers(client)
            with patch("backend.server.ask", side_effect=InferenceError("model failed")):
                final = json.loads(client.post("/api/ask", headers=headers, json={"question": "failed"}).text)
            self.assertEqual(final["type"], "error")
            with closing(sqlite3.connect(self.history)) as db, db:
                db.execute("""CREATE TRIGGER fail_write AFTER INSERT ON history
                              BEGIN SELECT raise(ABORT, 'test rollback'); END""")
            with patch("backend.server.ask", return_value=self.result()):
                final = json.loads(client.post("/api/ask", headers=headers, json={"question": "answer"}).text)
            self.assertEqual(final["answer"], "Four [E1]")
            self.assertIsNone(final["history_id"])
            url = "/api/evidence/" + final["references"][0]["link"]
            self.assertEqual(client.get(url).status_code, 200)
            self.assertEqual(client.get("/api/history", headers=headers).json()["items"], [])

    def test_disconnect_before_generation_and_after_commit(self):
        app = self.app()
        with TestClient(app, base_url=self.origin) as client:
            headers = self.headers(client)

        async def exchange(after_commit):
            disconnected = asyncio.Event()
            payload = json.dumps({"question": "persisted" if after_commit else "cancelled"}).encode()
            read_request = False

            async def receive():
                nonlocal read_request
                if not read_request:
                    read_request = True
                    return {"type": "http.request", "body": payload}
                await disconnected.wait()
                return {"type": "http.disconnect"}

            async def send(message):
                if message["type"] == "http.response.body" and message.get("body"):
                    disconnected.set()
                    if after_commit:
                        raise BrokenPipeError("client gone before reading the committed result")

            async def model(*args, on_delta):
                if not after_commit:
                    await on_delta("partial")
                    await asyncio.Future()
                return self.result()

            scope = {"type": "http", "asgi": {"spec_version": "2.3"}, "method": "POST",
                     "path": "/api/ask", "query_string": b"", "scheme": "http",
                     "headers": [(key.lower().encode(), value.encode()) for key, value in
                                 {"Host": "127.0.0.1:8000", "Content-Type": "application/json", **headers}.items()]}
            with patch("backend.server.ask", side_effect=model):
                try:
                    await asyncio.wait_for(app(scope, receive, send), 5)
                except BrokenPipeError:
                    if not after_commit:
                        raise

        asyncio.run(exchange(False))
        self.assertEqual(History(self.history, self.repo, self.index).page(None)["items"], [])
        asyncio.run(exchange(True))
        with TestClient(self.app(), base_url=self.origin) as client:
            self.assertEqual(client.get("/api/history/1", headers=self.headers(client)).json()["question"], "persisted")
