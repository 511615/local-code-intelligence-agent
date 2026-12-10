from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

import backend.snapshot as snapshot_module
from backend.snapshot import Limits, build_snapshot, read_evidence


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "仓库"
        self.root.mkdir()
        self.database = self.root.parent / "索引.sqlite"
        self.git("init", "--quiet")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                              capture_output=True)

    def write(self, path, source):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding="utf-8")

    def test_symbol_locations_and_fallback(self):
        self.write("a.py", "@decorator\nclass Worker:\n    async def run(self):\n        return 8\n")
        self.write("b.py", "def run():\n    return 1\n")
        self.write("invalid.py", "def broken(\n")
        self.write(".gitignore", "ignored.py\n")
        self.write("ignored.py", "ignored = True\n")
        self.write("vendor/code.py", "ignored = True\n")
        self.write(".venv311/private.py", "ignored = True\n")
        self.git("add", "a.py")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "--quiet", "--no-gpg-sign", "-m", "fixture")
        report = build_snapshot(self.root, self.database)
        self.assertTrue(report["git_head"])
        self.assertEqual(report["files"], 3)
        with closing(sqlite3.connect(self.database)) as db:
            paths = db.execute(
                "SELECT path FROM manifest WHERE version = ? ORDER BY path",
                (report["version"],),
            ).fetchall()
        self.assertEqual(paths, [("a.py",), ("b.py",), ("invalid.py",)])
        items = read_evidence(self.database)
        run = next(item for item in items if item["name"] == "Worker.run")
        worker = next(item for item in items if item["name"] == "Worker")
        self.assertEqual((run["kind"], run["start_line"], run["end_line"]), ("method", 3, 4))
        self.assertEqual(worker["start_line"], 1)
        self.assertEqual(read_evidence(self.database, run["id"])["source"],
                         "    async def run(self):\n        return 8")
        self.assertTrue(any(item["kind"] == "parse_fallback" for item in items))
        self.assertEqual(build_snapshot(self.root, self.database), report)
        self.assertEqual(read_evidence(self.database), items)

    def test_rebuild_failure_and_old_evidence(self):
        self.write("a.py", "def run():\n    return 3\n")
        self.write("b.py", "def run():\n    return 4\n")
        old = build_snapshot(self.root, self.database)
        items = read_evidence(self.database)
        symbols = [item for item in items if item["name"] == "run"]
        self.assertEqual(len({item["id"] for item in symbols}), 2)
        self.write("c.py", "value = 5\n")
        for limits in (Limits(max_files=2), Limits(max_chunks=2), Limits(max_file_bytes=10)):
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                build_snapshot(self.root, self.database, limits)
            self.assertEqual(read_evidence(self.database), items)
        (self.root / "a.py").unlink()
        new = build_snapshot(self.root, self.database)
        self.assertNotEqual(old["version"], new["version"])
        self.assertNotIn("a.py", {item["path"] for item in read_evidence(self.database)})
        self.assertEqual(read_evidence(self.database, version=old["version"]), items)
        self.assertIn("return 3", read_evidence(self.database, symbols[0]["id"])["source"])

    def test_file_cache_reuses_unchanged_files_and_repairs_corruption(self):
        self.write("a.py", "def first():\n    return 1\n")
        self.write("b.py", "def second():\n    return 2\n")
        first = build_snapshot(self.root, self.database)

        with patch.object(snapshot_module, "parse_symbols", wraps=snapshot_module.parse_symbols) as parse:
            repeated = build_snapshot(self.root, self.database)
        self.assertEqual(repeated, first)
        self.assertEqual(parse.call_count, 0)

        self.write("a.py", "def first():\n    return 3\n")
        with patch.object(snapshot_module, "parse_symbols", wraps=snapshot_module.parse_symbols) as parse:
            changed = build_snapshot(self.root, self.database)
        self.assertNotEqual(changed["version"], first["version"])
        self.assertEqual(parse.call_count, 1)

        for invalid in ("{}", b"{}"):
            with self.subTest(payload=invalid):
                with closing(sqlite3.connect(self.database)) as db, db:
                    db.execute("UPDATE file_index_cache_v1 SET payload = ? WHERE path = 'b.py'", (invalid,))
                with patch.object(snapshot_module, "parse_symbols", wraps=snapshot_module.parse_symbols) as parse:
                    self.assertEqual(build_snapshot(self.root, self.database), changed)
                self.assertEqual(parse.call_count, 1)

        (self.root / "b.py").unlink()
        build_snapshot(self.root, self.database)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute(
                "SELECT path FROM file_index_cache_v1 ORDER BY path"
            ).fetchall(), [("a.py",)])

    def test_file_cache_schema_conflict_falls_back_without_mutation(self):
        self.write("a.py", "def work():\n    return 1\n")
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE file_index_cache_v1 (path TEXT PRIMARY KEY, marker TEXT)")
            db.execute("INSERT INTO file_index_cache_v1 VALUES ('preserve', 'sentinel')")

        with patch.object(snapshot_module, "parse_symbols", wraps=snapshot_module.parse_symbols) as parse:
            build_snapshot(self.root, self.database)
        self.assertEqual(parse.call_count, 1)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("PRAGMA table_info(file_index_cache_v1)").fetchall()[1][1],
                             "marker")
            self.assertEqual(db.execute("SELECT * FROM file_index_cache_v1").fetchall(),
                             [("preserve", "sentinel")])

    def test_failed_publication_preserves_file_cache(self):
        self.write("a.py", "def work():\n    return 1\n")
        build_snapshot(self.root, self.database)
        with closing(sqlite3.connect(self.database)) as db:
            original = db.execute(
                "SELECT path, source_sha256, rules, payload_sha256, payload "
                "FROM file_index_cache_v1"
            ).fetchall()
        self.write("a.py", "def work():\n    return 2\n")
        with self.assertRaises(ValueError):
            build_snapshot(self.root, self.database, Limits(max_chunks=1))
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute(
                "SELECT path, source_sha256, rules, payload_sha256, payload "
                "FROM file_index_cache_v1"
            ).fetchall(), original)

    def test_concurrent_builds_publish_once_and_reuse_committed_cache(self):
        self.write("a.py", "def work(): pass\n")
        original = build_snapshot(self.root, self.database)
        self.write("a.py", "def work(): return 2\n")
        pending = Event()
        release = Event()
        publish = snapshot_module.call_graph.CallGraph.publish

        def delayed_publish(graph, db, version):
            publish(graph, db, version)
            pending.set()
            if not release.wait(4):
                raise RuntimeError("Timed out waiting to release snapshot publication")

        with ThreadPoolExecutor(max_workers=2) as workers, \
                patch.object(snapshot_module.call_graph.CallGraph, "publish", delayed_publish), \
                patch.object(snapshot_module, "parse_symbols", wraps=snapshot_module.parse_symbols) as parse:
            first = workers.submit(build_snapshot, self.root, self.database)
            try:
                self.assertTrue(pending.wait(3))
                second = workers.submit(build_snapshot, self.root, self.database)
                self.assertEqual(read_evidence(self.database)[0]["version"], original["version"])
            finally:
                release.set()
            result = first.result(timeout=8)
            self.assertEqual(second.result(timeout=8), result)
        self.assertEqual(parse.call_count, 1)
        self.assertNotEqual(result["version"], original["version"])
        self.assertEqual(read_evidence(self.database)[0]["version"], result["version"])

    def test_locked_snapshot_can_retry_without_changing_active_version(self):
        self.write("a.py", "def work(): pass\n")
        first = build_snapshot(self.root, self.database)
        self.write("a.py", "def work(): return 2\n")
        with closing(sqlite3.connect(self.database)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            cache = writer.execute("SELECT * FROM file_index_cache_v1").fetchall()
            with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                build_snapshot(self.root, self.database)
            with closing(sqlite3.connect(self.database)) as reader:
                self.assertEqual(reader.execute("SELECT version FROM active").fetchone(), (first["version"],))
                self.assertEqual(reader.execute("SELECT * FROM file_index_cache_v1").fetchall(), cache)
            writer.rollback()
        self.assertNotEqual(build_snapshot(self.root, self.database)["version"], first["version"])

    def test_incremental_cache_matches_clean_rebuild_after_scope_id_shift(self):
        self.write("pkg/__init__.py", "")
        self.write("pkg/helper.py", "def target():\n    return implementation()\n\ndef implementation():\n    return 1\n")
        self.write("pkg/main.py", "from .helper import target\ndef caller():\n    return target()\n")
        build_snapshot(self.root, self.database)

        self.write("pkg/aaa.py", "def early():\n    return 0\n")
        incremental = build_snapshot(self.root, self.database)
        cold_database = self.root.parent / "cold.sqlite"
        cold = build_snapshot(self.root, cold_database)
        self.assertEqual(incremental["version"], cold["version"])
        self.assertEqual(read_evidence(self.database), read_evidence(cold_database))
        for table in ("manifest", "evidence", "call_scopes", "call_sites"):
            with closing(sqlite3.connect(self.database)) as incremental_db, \
                    closing(sqlite3.connect(cold_database)) as cold_db:
                incremental_rows = incremental_db.execute(
                    f"SELECT * FROM {table} WHERE version = ? ORDER BY rowid",
                    (incremental["version"],),
                ).fetchall()
                cold_rows = cold_db.execute(
                    f"SELECT * FROM {table} WHERE version = ? ORDER BY rowid",
                    (cold["version"],),
                ).fetchall()
            self.assertEqual(incremental_rows, cold_rows, table)

    def test_cli_round_trip(self):
        self.write("worker.py", "def work():\n    return 1\n")

        def invoke(*args):
            run = subprocess.run([sys.executable, "-m", "backend", *map(str, args)],
                                 check=True, capture_output=True)
            return json.loads(run.stdout)

        self.assertEqual(invoke("index", self.root, self.database)["files"], 1)
        item = next(row for row in invoke("list", self.database) if row["name"] == "work")
        self.assertIn("return 1", invoke("evidence", self.database, item["id"])["source"])

    def test_link_escaping_root_is_excluded(self):
        outside = self.root.parent / "outside.py"
        outside.write_text("outside = True\n", encoding="utf-8")
        try:
            (self.root / "link.py").symlink_to(outside)
        except OSError:
            self.skipTest("Windows process lacks permission to create symbolic links")
        self.assertEqual(build_snapshot(self.root, self.database)["files"], 0)


if __name__ == "__main__":
    unittest.main()
