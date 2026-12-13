import json
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import tomllib
import unittest
from unittest.mock import patch

import httpx

from backend.answer import InferenceError, TransientInferenceError
from backend.retrieval import Retrieval
from backend.snapshot import build_snapshot, git, read_evidence
from backend.workflow import analyze, load_task


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "--quiet")
        (self.repo / "main.py").write_text("from helpers import helper\ndef main():\n    return helper()\n")
        (self.repo / "helpers.py").write_text("def helper():\n    return 'old'\n")
        self.database = self.root / "index.sqlite"
        self.task = self.root / "task.sqlite"
        self.version = build_snapshot(self.repo, self.database)["version"]
        self.config = tomllib.loads(Path("configs/mvp.example.toml").read_text())

    def run_task(self, **kwargs):
        return analyze(self.database, self.task, config=self.config, path="main.py",
                       symbol="main", question="What does helper return?", **kwargs)

    def checkpoint(self):
        with closing(sqlite3.connect(self.task)) as db:
            return load_task(db, self.database)

    def test_cli_interrupt_concurrent_resume_and_historical_evidence(self):
        inference_started, release = Event(), Event()
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/apply-template":
                    body = json.dumps({"prompt": payload["messages"][-1]["content"]}).encode()
                    mime = "application/json"
                elif self.path == "/tokenize":
                    body = b'{"tokens":[1,2]}'
                    mime = "application/json"
                else:
                    calls.append(payload)
                    if len(calls) == 1:
                        inference_started.set()
                        release.wait(15)
                    fragments = [{"content": "It returns old. [E1] [E2]"}, {
                        "stop": True, "tokens_evaluated": 2, "tokens_predicted": 4,
                    }]
                    body = "".join(f"data: {json.dumps(frame)}\n\n" for frame in fragments).encode()
                    mime = "text/event-stream"
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)
        config_path = self.root / "config.toml"
        text = Path("configs/mvp.example.toml").read_text().replace(
            "127.0.0.1:18542", f"127.0.0.1:{server.server_port}",
        ).replace('engine = "vllm"', 'engine = "llama.cpp"')
        config_path.write_text(text)
        cmd = [sys.executable, "-m", "backend", "analyze", str(self.database), str(self.task)]
        start = [*cmd, "--path", "main.py", "--symbol", "main", "--question", "What does helper return?",
                 "--config", str(config_path)]
        with subprocess.Popen(start, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as process:
            try:
                self.assertTrue(inference_started.wait(10))
                before = self.checkpoint()
                self.assertEqual([row["status"] for row in before["steps"].values()],
                                 ["completed", "completed", "pending"])
                busy = subprocess.run([*cmd, "--resume"], capture_output=True, timeout=5)
                self.assertEqual(busy.returncode, 1)
                self.assertIn(b"Task file is busy", busy.stderr)
            finally:
                process.kill()
                process.communicate(timeout=5)
        release.set()
        (self.repo / "helpers.py").write_text("def helper():\n    return 'new'\n")
        self.assertNotEqual(build_snapshot(self.repo, self.database)["version"], self.version)
        config_path.unlink()
        resumed = subprocess.run([*cmd, "--resume"], capture_output=True, check=True, timeout=10)
        result = json.loads(resumed.stdout)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["version"], self.version)
        self.assertEqual(result["steps"]["trace"], before["steps"]["trace"])
        self.assertEqual(result["steps"]["collect"], before["steps"]["collect"])
        candidates = result["steps"]["collect"]["output"]["candidates"]
        self.assertEqual([item["source"] for item in candidates[:2]], ["origin", "target_definition"])
        generated = result["steps"]["generate"]
        self.assertEqual(generated["attempts"], 1)
        self.assertEqual(generated["output"]["output_tokens"], 4)
        references = generated["output"]["references"]
        self.assertEqual({ref["path"] for ref in references}, {"main.py", "helpers.py"})
        for ref in references:
            self.assertEqual(read_evidence(self.database, evidence_id=ref["id"])["version"], self.version)
        again = subprocess.run([*cmd, "--resume"], capture_output=True, check=True, timeout=5)
        self.assertEqual(json.loads(again.stdout), result)
        self.assertEqual(len(calls), 2)
        invalid = subprocess.run([*cmd, "--resume", "--depth", "2"], capture_output=True, timeout=5)
        self.assertEqual(invalid.returncode, 2)

    def test_retry_retry_exhaustion_and_terminal_model_error(self):
        for errors, attempts, status in (
            ([TransientInferenceError("timeout"), {"status": "insufficient_evidence"}], 2, "completed"),
            ([TransientInferenceError("timeout"), TransientInferenceError("timeout")], 2, "failed"),
            ([InferenceError("invalid model response")], 1, "failed"),
        ):
            with self.subTest(status=status, attempts=attempts):
                self.task = self.root / f"task-{status}-{attempts}.sqlite"
                with patch("backend.workflow.answer_candidates", side_effect=errors) as model:
                    result = self.run_task(depth=0)
                self.assertEqual(result["status"], status)
                self.assertEqual(model.await_count, attempts)
                self.assertFalse(result["steps"]["trace"]["output"]["calls"])
                self.assertEqual(result["steps"]["trace"]["output"]["origin"]["name"], "main")
                self.assertEqual(result["steps"]["generate"]["attempts"], attempts)
                if status == "failed":
                    self.assertEqual(analyze(self.database, self.task, resume=True), result)

    def test_budget_excludes_oversized_evidence_and_rejects_unknown_citation(self):
        self.config["inference"]["engine"] = "llama.cpp"
        self.config["inference"]["max_input_tokens"] = 3
        self.config["retrieval"]["top_k"] = 2
        evidence_seen = []

        def respond(request):
            payload = json.loads(request.content)
            if request.url.path == "/apply-template":
                return httpx.Response(200, json={"prompt": payload["messages"][-1]["content"]})
            if request.url.path == "/tokenize":
                prompt, _ = json.JSONDecoder().raw_decode(payload["content"])
                paths = [row["path"] for row in prompt["evidence"]]
                evidence_seen.append(paths)
                count = 4 if "main.py" in paths else 2 + len(paths)
                return httpx.Response(200, json={"tokens": [1] * count})
            self.assertEqual(len(payload["prompt"]), 3)
            return httpx.Response(200, text=(
                'data: {"content":"Invalid citation. [E2]"}\n\n'
                'data: {"stop":true,"tokens_evaluated":3,"tokens_predicted":2}\n\n'
            ))

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://127.0.0.1:8080")
        with patch("backend.answer.httpx.AsyncClient", return_value=client):
            result = self.run_task()
        self.assertEqual(evidence_seen, [[], ["main.py"], ["helpers.py"]])
        generated = result["steps"]["generate"]["output"]
        collected = result["steps"]["collect"]["output"]["candidates"]
        self.assertEqual(generated["prompt_evidence_ids"], [collected[1]["id"]])
        self.assertEqual(generated["status"], "insufficient_evidence")
        self.assertEqual(generated["references"], [])
        self.assertEqual(analyze(self.database, self.task, resume=True), result)

    def test_resume_uses_persisted_retry_budget(self):
        with patch("backend.workflow.answer_candidates", side_effect=[
            TransientInferenceError("model timed out"), KeyboardInterrupt(),
        ]):
            with self.assertRaises(KeyboardInterrupt):
                self.run_task()
        before = self.checkpoint()["steps"]["generate"]
        self.assertEqual(before["status"], "retryable")
        self.assertEqual(before["attempts"], 1)
        with patch("backend.workflow.answer_candidates", side_effect=TransientInferenceError("timeout")) as model:
            result = analyze(self.database, self.task, resume=True)
        model.assert_awaited_once()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["steps"]["generate"]["attempts"], 2)

    def test_rejects_existing_corrupt_and_incompatible_task_files(self):
        with self.assertRaisesRegex(ValueError, "does not exist"):
            analyze(self.database, self.task, resume=True)
        self.task.touch()
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.run_task()
        with self.assertRaisesRegex(ValueError, "Not an initialized"):
            analyze(self.database, self.task, resume=True)
        self.task.unlink()
        with patch("backend.workflow.answer_candidates", side_effect=InferenceError("terminal")):
            self.run_task()
        with closing(sqlite3.connect(self.task)) as db:
            db.execute("PRAGMA user_version = 2")
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            analyze(self.database, self.task, resume=True)
        with closing(sqlite3.connect(self.task)) as db, db:
            db.execute("PRAGMA user_version = 1")
            db.execute("UPDATE task SET payload = '{}' ")
        with self.assertRaisesRegex(ValueError, "checksum"):
            analyze(self.database, self.task, resume=True)

    def test_rejects_index_and_sidecar_aliases_before_opening_task(self):
        initial = self.database.read_bytes()
        alias = self.root / "hardlink.sqlite"
        os.link(self.database, alias)
        for path in (self.database, Path(f"{self.database}-wal"), alias):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "conflicts"):
                analyze(self.database, path, resume=True)
        self.assertEqual(self.database.read_bytes(), initial)

    def test_checks_pinned_snapshot_on_resume(self):
        with patch("backend.workflow.answer_candidates", side_effect=InferenceError("terminal")):
            self.run_task()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DELETE FROM snapshots WHERE version = ?", (self.version,))
        with self.assertRaisesRegex(ValueError, "Unknown snapshot"):
            analyze(self.database, self.task, resume=True)

    def test_deadline_stops_during_bm25_corpus_build(self):
        corpus = Retrieval.corpus

        def expire(retrieval):
            for fields in corpus(retrieval):
                retrieval.deadline.end = 0
                yield fields

        with patch.object(Retrieval, "corpus", expire):
            result = self.run_task(depth=0)
        self.assertEqual(result["failed_step"], "collect")
        self.assertIn("time budget", result["steps"]["collect"]["failures"][0])
