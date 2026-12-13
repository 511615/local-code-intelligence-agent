"""Rank evidence from a single immutable snapshot."""

from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
import math
from pathlib import Path
import re
import sqlite3

from .read_budget import read_connection
from .snapshot import read_evidence


STRATEGIES = ("bm25", "vector", "hybrid", "function")
VECTOR_ENTRIES_SCHEMA = """
CREATE TABLE IF NOT EXISTS retrieval_vector_entries_v1 (
    encoder TEXT NOT NULL,
    input_sha256 TEXT NOT NULL,
    dimension INTEGER NOT NULL,
    vector BLOB NOT NULL,
    PRIMARY KEY (encoder, input_sha256)
)
"""
CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS retrieval_vectors (
    version TEXT NOT NULL REFERENCES snapshots(version),
    encoder TEXT NOT NULL,
    evidence_order TEXT NOT NULL,
    vectors BLOB NOT NULL,
    PRIMARY KEY (version, encoder, evidence_order)
)
"""


def vector_entries_state(db):
    row = db.execute(
        "SELECT type FROM sqlite_master WHERE name = 'retrieval_vector_entries_v1'"
    ).fetchone()
    if row is None:
        return "missing"
    if row[0] != "table":
        return "conflict"
    columns = db.execute("PRAGMA table_info(retrieval_vector_entries_v1)").fetchall()
    layout = [(item[1], item[2].upper(), item[3], item[5]) for item in columns]
    expected = [
        ("encoder", "TEXT", 1, 1),
        ("input_sha256", "TEXT", 1, 2),
        ("dimension", "INTEGER", 1, 0),
        ("vector", "BLOB", 1, 0),
    ]
    return "compatible" if layout == expected else "conflict"


def validated_vector(blob, stored_dimension, expected_dimension, np):
    if (type(stored_dimension) is not int or stored_dimension != expected_dimension
            or not isinstance(blob, bytes) or len(blob) != expected_dimension * 4):
        return None
    vector = np.frombuffer(blob, dtype="<f4")
    if not np.isfinite(vector).all():
        return None
    norm = float(np.linalg.norm(vector))
    if not np.isfinite(norm) or not np.isclose(norm, 1.0, rtol=1e-4, atol=1e-4):
        return None
    return vector.copy()


@dataclass(frozen=True)
class Settings:
    strategy: str = "vector"
    top_k: int = 10
    rrf_k: int = 60
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    embedding_device: str = "cpu"
    embedding_batch_size: int = 16

    def __post_init__(self):
        if self.strategy not in STRATEGIES:
            raise ValueError("Unknown retrieval strategy")
        for value in (self.top_k, self.rrf_k, self.embedding_batch_size):
            if type(value) is not int or value < 1:
                raise ValueError("Retrieval limits must be positive integers")
        if self.embedding_device != "cpu" or self.embedding_model != "BAAI/bge-small-en-v1.5":
            raise ValueError("Phase 2 supports BAAI/bge-small-en-v1.5 on CPU")


def terms(text):
    """Keep complete identifiers and add their component words."""
    for word in re.findall(r"\w+", text):
        if not word.strip("_"):
            continue
        separated = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", word)
        separated = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", separated)
        yield from dict.fromkeys([word.lower(), *separated.replace("_", " ").lower().split()])


def function_terms(text):
    return {
        re.sub(r"(ing|ed|es|s)$", "", word) if len(word) > 4 else word
        for word in terms(text) if len(word) > 2
    }


class Retrieval:
    def __init__(self, database, version=None, *, deadline=None):
        self.database = Path(database).resolve()
        self.deadline = deadline
        # Resolve active exactly once, even if this snapshot contains zero evidence rows.
        if version is None:
            with read_connection(self.database, deadline) as db:
                active = db.execute("SELECT version FROM active WHERE singleton = 1").fetchone()
                if active is None:
                    raise ValueError("No published snapshot")
                version = active[0]
        self.version = version
        metadata = read_evidence(self.database, version=version, deadline=deadline)
        spans = {}
        for row in metadata:
            if deadline is not None:
                deadline.remaining()
            key = row["path"], row["start_line"], row["end_line"]
            if key not in spans or (spans[key]["name"] is None and row["name"] is not None):
                spans[key] = row
        self.rows = list(spans.values())
        self.lexical = None
        self.vectors = None
        self.function_features = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.lexical is not None:
            self.lexical.close()

    def corpus(self):
        with read_connection(self.database, self.deadline) as db:
            for row in self.rows:
                if self.deadline is not None:
                    self.deadline.remaining()
                source, = db.execute("SELECT source FROM evidence WHERE id = ?", (row["id"],)).fetchone()
                yield row["path"], row["name"] or "", source

    def prepare_bm25(self):
        if self.lexical is not None:
            return
        db = sqlite3.connect(":memory:")
        try:
            if self.deadline is not None:
                self.deadline.remaining()
                db.set_progress_handler(self.deadline.expired, 1000)
            db.execute("""CREATE VIRTUAL TABLE search USING fts5(
                path, name, source, tokenize="unicode61 tokenchars '_'"
            )""")
            db.executemany(
                "INSERT INTO search (rowid, path, name, source) VALUES (?, ?, ?, ?)",
                ((i, *(" ".join(terms(field)) for field in fields))
                 for i, fields in enumerate(self.corpus())),
            )
        except BaseException:
            db.close()
            raise
        self.lexical = db

    def prepare_vectors(self, encoder, batch_size):
        import numpy as np
        from .snapshot import digest

        if type(encoder.dimension) is not int or encoder.dimension < 1:
            raise ValueError("Embedding dimension must be a positive integer")
        order = digest([row["id"] for row in self.rows])
        key = self.version, encoder.identity, order
        if self.vectors is not None and self.vectors[0] == key:
            return
        uri = self.database.as_uri()
        with closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as db:
            exists = db.execute(
                "SELECT type FROM sqlite_master WHERE name = 'retrieval_vectors'"
            ).fetchone()
            cached = db.execute(
                "SELECT vectors FROM retrieval_vectors WHERE version = ? AND encoder = ? AND evidence_order = ?",
                key,
            ).fetchone() if exists and exists[0] == "table" else None
            vector_cache_state = vector_entries_state(db)
            shape = len(self.rows), encoder.dimension
            if cached is not None:
                try:
                    expected_bytes = shape[0] * shape[1] * 4
                    if not isinstance(cached[0], bytes) or len(cached[0]) != expected_bytes:
                        raise ValueError("Cached vector matrix has an invalid size")
                    matrix = np.frombuffer(cached[0], dtype="<f4").reshape(shape)
                    norms = np.linalg.norm(matrix, axis=1)
                    if (not np.isfinite(matrix).all() or not np.isfinite(norms).all()
                            or not np.isclose(norms, 1.0, rtol=1e-4, atol=1e-4).all()):
                        raise ValueError("Cached vector matrix contains invalid vectors")
                    matrix = matrix.copy()
                except (TypeError, ValueError):
                    cached = None
        if cached is not None:
            self.vectors = key, matrix
            return

        texts = ["\n".join(fields) for fields in self.corpus()]
        if len(texts) != len(self.rows):
            raise ValueError("Embedding input count does not match snapshot evidence")
        input_hashes = []
        unique_texts = {}
        for text in texts:
            input_hash = sha256(text.encode("utf-8")).hexdigest()
            prior = unique_texts.setdefault(input_hash, text)
            if prior != text:
                raise ValueError("Embedding input SHA-256 collision")
            input_hashes.append(input_hash)

        vectors = {}
        if vector_cache_state == "compatible":
            with closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as db:
                for input_hash in unique_texts:
                    cached_vector = db.execute(
                        """SELECT dimension, vector FROM retrieval_vector_entries_v1
                           WHERE encoder = ? AND input_sha256 = ?""",
                        (encoder.identity, input_hash),
                    ).fetchone()
                    if cached_vector is None:
                        continue
                    vector = validated_vector(cached_vector[1], cached_vector[0],
                                              encoder.dimension, np)
                    if vector is not None:
                        vectors[input_hash] = vector

        missing = [(input_hash, text) for input_hash, text in unique_texts.items()
                   if input_hash not in vectors]
        new_vectors = []
        for start in range(0, len(missing), batch_size):
            batch = missing[start:start + batch_size]
            encoded = np.asarray(encoder.encode([text for _, text in batch]), dtype="<f4")
            if encoded.shape != (len(batch), encoder.dimension):
                raise ValueError("Embedding model returned an unexpected vector shape")
            for (input_hash, _), vector in zip(batch, encoded):
                if validated_vector(vector.tobytes(), encoder.dimension,
                                    encoder.dimension, np) is None:
                    raise ValueError("Embedding model returned an invalid vector")
                vectors[input_hash] = vector.copy()
                new_vectors.append((encoder.identity, input_hash, encoder.dimension,
                                    vector.astype("<f4", copy=False).tobytes()))

        matrix = np.empty(shape, dtype="<f4")
        for index, input_hash in enumerate(input_hashes):
            matrix[index] = vectors[input_hash]

        with closing(sqlite3.connect(uri + "?mode=rw", uri=True)) as db:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE")
            db.execute(CACHE_SCHEMA)
            if vector_cache_state == "missing":
                db.execute(VECTOR_ENTRIES_SCHEMA)
            if vector_entries_state(db) == "compatible":
                db.executemany(
                    """INSERT INTO retrieval_vector_entries_v1
                       (encoder, input_sha256, dimension, vector) VALUES (?, ?, ?, ?)
                       ON CONFLICT(encoder, input_sha256) DO UPDATE SET
                           dimension=excluded.dimension, vector=excluded.vector""",
                    new_vectors,
                )
            db.execute(
                """INSERT INTO retrieval_vectors VALUES (?, ?, ?, ?)
                   ON CONFLICT(version, encoder, evidence_order) DO UPDATE SET
                       vectors=excluded.vectors""",
                (*key, matrix.tobytes()),
            )
            db.commit()
        self.vectors = key, matrix

    def rank_bm25(self, query):
        tokens = tuple(dict.fromkeys(terms(query)))
        if not tokens:
            return []
        self.prepare_bm25()
        match = " OR ".join(f'"{token}"' for token in tokens)
        ranked = []
        for i, score in self.lexical.execute(
            """SELECT rowid, bm25(search, 2.0, 4.0, 1.0) AS score FROM search
               WHERE search MATCH ? ORDER BY score, rowid""", (match,)
        ):
            if self.deadline is not None:
                self.deadline.remaining()
            ranked.append((i, -score))
        return ranked

    def rank_vector(self, query, encoder, batch_size):
        import numpy as np

        self.prepare_vectors(encoder, batch_size)
        vector = encoder.encode([query], query=True)[0]
        scores = self.vectors[1] @ vector
        return [(int(i), float(scores[i])) for i in np.argsort(-scores, kind="stable")]

    def rank_functions(self, query, semantic):
        """Rank distinct definitions, retaining the best matching chunk's evidence ID."""
        if self.function_features is None:
            features = {}
            frequency = Counter()
            groups = {}
            previous = {}
            for index, (_, name, source) in enumerate(self.corpus()):
                row = self.rows[index]
                if row["kind"] not in ("function", "method"):
                    continue
                key = row["path"], name
                prior = previous.get(key)
                if prior and prior[-1]["end_line"] + 1 == row["start_line"] and (
                    prior[-1]["end_line"] - prior[-1]["start_line"] == 79
                    and not re.match(r"\s*(?:@|(?:async\s+)?def\s+)", source)
                ):
                    prior.append(row)
                else:
                    previous[key] = [row]
                groups[index] = previous[key]
                body = function_terms(name + " " + source)
                features[index] = function_terms(name.split(".")[-1]), body
                frequency.update(body)
            self.function_features = features, frequency, groups
        features, frequency, groups = self.function_features
        if not features:
            return []
        weights = {word: math.log((len(features) + 1) / (frequency[word] + 1))
                   for word in function_terms(query)}
        ranked = []
        for index, similarity in semantic:
            if index not in features:
                continue
            name, body = features[index]
            overlap = math.fsum(weights[word] * (2 if word in name else 1)
                                for word in body.intersection(weights))
            # Calibrated on the development repositories only.
            score = similarity + 0.012 * overlap / (len(body) + 20) ** 0.45
            ranked.append((index, score))
        ranked.sort(key=lambda pair: (-pair[1], pair[0]))
        unique = {}
        for index, score in ranked:
            parts = groups[index]
            unique.setdefault(parts[0]["id"], (index, score))
        return list(unique.values())

    def search(self, query, settings, encoder=None):
        if not query.strip() or not self.rows:
            return []
        if settings.strategy != "bm25" and encoder is None:
            raise ValueError("Vector retrieval requires a local embedding model")
        lexical = self.rank_bm25(query) if settings.strategy in ("bm25", "hybrid") else []
        semantic = (self.rank_vector(query, encoder, settings.embedding_batch_size)
                    if settings.strategy != "bm25" else [])
        if settings.strategy == "function":
            ranking = self.rank_functions(query, semantic)
        elif settings.strategy == "hybrid":
            fused = {}
            for ranking in (lexical, semantic):
                for rank, (i, _) in enumerate(ranking, start=1):
                    fused[i] = fused.get(i, 0.0) + 1 / (settings.rrf_k + rank)
            ranking = sorted(fused.items(), key=lambda item: (-item[1], item[0]))
        else:
            ranking = lexical if settings.strategy == "bm25" else semantic
        hits = []
        for index, score in ranking[:settings.top_k]:
            hit = dict(self.rows[index], score=score)
            if settings.strategy == "function":
                parts = self.function_features[2].get(index, [])
                if len(parts) > 1:
                    hit["parts"] = parts
            hits.append(hit)
        return hits
