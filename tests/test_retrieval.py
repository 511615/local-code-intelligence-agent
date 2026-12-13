from contextlib import closing
from itertools import repeat
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

import numpy as np
import httpx
from backend.locate import definitions, select_function
from backend.retrieval import CACHE_SCHEMA, Retrieval, Settings
from backend.snapshot import build_snapshot, git, read_evidence
from scripts.evaluate_retrieval import summarize


class FakeEncoder:
    dimension = 2

    def __init__(self, identity="fake-v1"):
        self.identity = identity
        self.batches = []

    def encode(self, texts, *, query=False):
        import numpy as np

        if not query:
            self.batches.append(len(texts))
        return np.asarray(list(repeat([1, 0], len(texts))), dtype="<f4")


class RetrievalEvaluationTests(unittest.TestCase):
    def test_invalid_selection_does_not_return_unrelated_source(self):
        def respond(request):
            if request.url.path == "/tokenize":
                return httpx.Response(200, json={"count": 10})
            return httpx.Response(200, json={"choices": [{"message": {"content": "Z"}}], "usage": {}})

        with httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(respond)) as client:
            with self.assertRaises(ValueError):
                select_function(client, "find f", [{"source": "def f(): pass", "name": "f"}])

    def test_summarize_empty_question_subset(self):
        self.assertEqual(summarize([]), {})


class RetrievalTests(unittest.TestCase):
    def test_function_ranking_reassembles_snapshot_and_excludes_file_duplicates(self):
        source = "def process_event():\n" + "    event = 1\n" * 90 + "    return event"
        self.write("events.py", source + "\n\ndef other(): pass\n")
        version = build_snapshot(self.repo, self.db)["version"]
        self.write("events.py", "def changed(): pass\n")
        with Retrieval(self.db, version) as search:
            hits = search.search("process event", Settings(strategy="function"), FakeEncoder())
            self.assertEqual([hit["name"] for hit in hits], ["process_event", "other"])
            selected = definitions(search, hits)[0]
            self.assertEqual(selected["source"], source)
            self.assertEqual(len(selected["ids"]), 2)

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.db = root / "index.sqlite"
        git(self.repo, "init", "--quiet")

    def write(self, name, text):
        target = self.repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def test_bm25_deduplicates_and_preserves_source_and_snapshot(self):
        self.write("demo.py", "def parseHTTPResponse():\n    return 1\n")
        old = build_snapshot(self.repo, self.db)["version"]
        bm25 = Settings(strategy="bm25")
        with Retrieval(self.db) as search:
            hits = search.search('HTTP "response" *', bm25)
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["kind"], "function")
            self.assertEqual(hits[0]["name"], "parseHTTPResponse")
            self.assertEqual(search.search("NEAR(*)", bm25), [])
            self.assertEqual(search.search("  ", bm25), [])
            self.write("demo.py", "pass\n")
            build_snapshot(self.repo, self.db)
            self.assertEqual(search.search("parseHTTPResponse", bm25)[0]["version"], old)
        with Retrieval(self.db) as search:
            self.assertEqual(search.search("parseHTTPResponse", bm25), [])
        with Retrieval(self.db, old) as search:
            hit = search.search("parseHTTPResponse", bm25)[0]
            self.assertIn("return 1", read_evidence(self.db, evidence_id=hit["id"])["source"])

    def test_vector_cache_keys_and_rrf_ranking(self):
        self.write("a.py", "def other():\n    pass\n")
        self.write("b.py", "def refresh_token():\n    pass\n")
        build_snapshot(self.repo, self.db)
        encoder = FakeEncoder()
        settings = Settings(strategy="vector", embedding_batch_size=1)
        with Retrieval(self.db) as search:
            hits = search.search("refresh token", settings, encoder)
            self.assertEqual([hit["path"] for hit in hits], ["a.py", "b.py"])
            fused = search.search("refresh token", Settings(strategy="hybrid"), encoder)
            self.assertEqual(fused[0]["path"], "b.py")
            self.assertAlmostEqual(fused[0]["score"], 1 / 61 + 1 / 62)
            self.assertEqual(encoder.batches, [1, 1])
        cached = FakeEncoder()
        with Retrieval(self.db) as search:
            self.assertEqual(search.search("refresh token", settings, cached), hits)
            self.assertEqual(cached.batches, [])
            updated = FakeEncoder("fake-v2")
            search.search("refresh token", settings, updated)
            self.assertEqual(updated.batches, [1, 1])
        self.write("b.py", "def rotate_token():\n    pass\n")
        build_snapshot(self.repo, self.db)
        with Retrieval(self.db) as search:
            self.assertEqual(search.search("rotate", settings, cached)[1]["name"], "rotate_token")
        self.assertEqual(cached.batches, [1])
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM retrieval_vectors").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT count(*) FROM retrieval_vector_entries_v1").fetchone()[0], 5)

    def test_incremental_vectors_match_clean_snapshot_matrix(self):
        self.write("pkg/helper.py", "def target(): return 1\n")
        self.write("pkg/main.py", "from .helper import target\ndef caller(): return target()\n")
        build_snapshot(self.repo, self.db)
        encoder = FakeEncoder()
        with Retrieval(self.db) as search:
            search.prepare_vectors(encoder, 8)
        self.write("pkg/helper.py", "def target(): return 2\n")
        incremental = build_snapshot(self.repo, self.db)
        with Retrieval(self.db) as search:
            search.prepare_vectors(encoder, 8)
            incremental_matrix = search.vectors[1].copy()
        self.assertEqual(encoder.batches[-1], 1)

        cold_database = self.db.parent / "cold.sqlite"
        cold = build_snapshot(self.repo, cold_database)
        self.assertEqual(incremental["version"], cold["version"])
        cold_encoder = FakeEncoder()
        with Retrieval(cold_database) as search:
            search.prepare_vectors(cold_encoder, 8)
            cold_matrix = search.vectors[1]
        self.assertTrue(np.array_equal(incremental_matrix, cold_matrix))
        self.assertEqual(cold_encoder.batches, [3])

    def test_duplicate_inputs_are_encoded_once(self):
        self.write("demo.py", "def first(): pass\n")
        version = build_snapshot(self.repo, self.db)["version"]
        encoder = FakeEncoder()
        with Retrieval(self.db, version) as search:
            search.rows = [{"id": "first"}, {"id": "second"}]
            search.corpus = lambda: iter([
                ("same.py", "same", "identical input"),
                ("same.py", "same", "identical input"),
            ])
            search.prepare_vectors(encoder, 8)
            self.assertEqual(encoder.batches, [1])
            self.assertTrue(np.array_equal(search.vectors[1][0], search.vectors[1][1]))
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute(
                "SELECT count(*) FROM retrieval_vector_entries_v1"
            ).fetchone()[0], 1)

    def test_corrupt_vector_entries_are_recomputed(self):
        self.write("a.py", "def one(): pass\ndef two(): pass\n")
        build_snapshot(self.repo, self.db)
        encoder = FakeEncoder()
        with Retrieval(self.db) as search:
            search.prepare_vectors(encoder, 1)
        with closing(sqlite3.connect(self.db)) as db, db:
            keys = db.execute(
                "SELECT input_sha256 FROM retrieval_vector_entries_v1 ORDER BY input_sha256"
            ).fetchall()
            self.assertGreaterEqual(len(keys), 2)
            db.execute(
                "UPDATE retrieval_vector_entries_v1 SET dimension = 99 WHERE input_sha256 = ?",
                (keys[0][0],),
            )
            db.execute(
                "UPDATE retrieval_vector_entries_v1 SET vector = ? WHERE input_sha256 = ?",
                (np.asarray([2.0, 0.0], dtype="<f4").tobytes(), keys[1][0]),
            )
            db.execute("DELETE FROM retrieval_vectors")

        reencoder = FakeEncoder()
        with Retrieval(self.db) as search:
            search.prepare_vectors(reencoder, 8)
        self.assertEqual(reencoder.batches[0], 2)
        with closing(sqlite3.connect(self.db)) as db:
            rows = db.execute(
                "SELECT dimension, vector FROM retrieval_vector_entries_v1"
            ).fetchall()
        self.assertTrue(all(dimension == 2 for dimension, _ in rows))
        self.assertTrue(all(np.isclose(np.linalg.norm(np.frombuffer(vector, dtype="<f4")), 1)
                            for _, vector in rows))

    def test_corrupt_vector_matrix_is_rebuilt_from_valid_entries(self):
        self.write("demo.py", "def work(): pass\n")
        build_snapshot(self.repo, self.db)
        encoder = FakeEncoder()
        with Retrieval(self.db) as search:
            search.prepare_vectors(encoder, 8)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE retrieval_vectors SET vectors = ?", (
                np.asarray([[2.0, 0.0]], dtype="<f4").tobytes(),
            ))
        cached_encoder = FakeEncoder()
        with Retrieval(self.db) as search:
            search.prepare_vectors(cached_encoder, 8)
        self.assertEqual(cached_encoder.batches, [])
        self.assertTrue(np.allclose(np.linalg.norm(search.vectors[1], axis=1), 1.0))
        with closing(sqlite3.connect(self.db)) as db:
            repaired, = db.execute("SELECT vectors FROM retrieval_vectors").fetchone()
        repaired_matrix = np.frombuffer(repaired, dtype="<f4").reshape(1, 2)
        self.assertTrue(np.allclose(np.linalg.norm(repaired_matrix, axis=1), 1.0))

    def test_vector_cache_schema_conflict_is_preserved(self):
        self.write("demo.py", "def work(): pass\n")
        build_snapshot(self.repo, self.db)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("""CREATE TABLE retrieval_vector_entries_v1 (
                encoder TEXT, input_sha256 TEXT, marker TEXT)""")
            db.execute("INSERT INTO retrieval_vector_entries_v1 VALUES ('keep', 'row', 'sentinel')")

        encoder = FakeEncoder()
        with Retrieval(self.db) as search:
            search.prepare_vectors(encoder, 8)
        self.assertEqual(encoder.batches, [1])
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute(
                "SELECT * FROM retrieval_vector_entries_v1"
            ).fetchall(), [("keep", "row", "sentinel")])
            self.assertEqual(db.execute(
                "SELECT count(*) FROM retrieval_vectors"
            ).fetchone()[0], 1)

    def test_vector_items_and_matrix_share_one_transaction(self):
        self.write("demo.py", "def work(): pass\n")
        build_snapshot(self.repo, self.db)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(CACHE_SCHEMA)
            db.execute("""CREATE TRIGGER reject_matrix BEFORE INSERT ON retrieval_vectors
                          BEGIN SELECT RAISE(ABORT, 'injected matrix failure'); END""")

        encoder = FakeEncoder()
        with Retrieval(self.db) as search:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "injected matrix failure"):
                search.prepare_vectors(encoder, 8)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute(
                "SELECT count(*) FROM retrieval_vectors"
            ).fetchone()[0], 0)
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'retrieval_vector_entries_v1'"
            ).fetchone())

        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DROP TRIGGER reject_matrix")
        with Retrieval(self.db) as search:
            search.prepare_vectors(FakeEncoder(), 8)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute(
                "SELECT count(*) FROM retrieval_vector_entries_v1"
            ).fetchone()[0], 1)
            self.assertEqual(db.execute(
                "SELECT count(*) FROM retrieval_vectors"
            ).fetchone()[0], 1)

    def test_empty_snapshot_does_not_require_model(self):
        build_snapshot(self.repo, self.db)
        with Retrieval(self.db) as search:
            self.assertEqual(search.search("query", Settings()), [])
