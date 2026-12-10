import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import tomllib
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.server import create_app
from backend.snapshot import git, read_evidence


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
                self.assertIsNone(client.get("/api/status").json()["snapshot"])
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
                url = "/api/evidence/" + final["references"][0]["link"]
                self.assertFalse(client.get(url).json()["historical"])
                source.write_text("def count():\n    return 9\n", encoding="utf-8")
                self.assertEqual(client.post("/api/index", headers=headers).status_code, 200)
                citation = client.get(url).json()
                self.assertTrue(citation["historical"])
                self.assertIn("return 4", citation["source"])
