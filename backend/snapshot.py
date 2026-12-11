"""Build and read versioned Python source snapshots."""

import ast
from contextlib import closing
from dataclasses import dataclass
import hashlib
import io
from itertools import chain
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tokenize

from . import call_graph
from .read_budget import read_connection

EXCLUDED = {
    ".git", ".venv", ".venv311", "venv", "__pycache__", "node_modules",
    "build", "dist", "vendor", "artifacts",
}
EXCLUDED_FILES = {"secrets.py", "credentials.py"}
CHUNK_CACHE_RULE = "python-chunk-layout-v1"
FILE_CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS file_index_cache_v1 (
    path TEXT NOT NULL PRIMARY KEY,
    source_sha256 TEXT NOT NULL,
    rules TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    payload TEXT NOT NULL
)
"""
SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    version TEXT PRIMARY KEY, root TEXT NOT NULL, git_head TEXT,
    files INTEGER NOT NULL, chunks INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS active (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    version TEXT NOT NULL REFERENCES snapshots(version)
);
CREATE TABLE IF NOT EXISTS manifest (
    version TEXT NOT NULL REFERENCES snapshots(version),
    path TEXT NOT NULL, sha256 TEXT NOT NULL,
    PRIMARY KEY (version, path)
);
CREATE TABLE IF NOT EXISTS evidence (
    id TEXT PRIMARY KEY, version TEXT NOT NULL REFERENCES snapshots(version),
    path TEXT NOT NULL, name TEXT, kind TEXT NOT NULL,
    start_line INTEGER NOT NULL, end_line INTEGER NOT NULL, source TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS evidence_version ON evidence(version, path, start_line);
"""


@dataclass(frozen=True)
class Limits:
    max_files: int = 2000
    max_chunks: int = 20000
    max_file_bytes: int = 262144

    def __post_init__(self):
        for value in (self.max_files, self.max_chunks, self.max_file_bytes):
            if type(value) is not int or value < 1:
                raise ValueError("Index limits must be positive integers")


def git(root, *args, check=True, local_only=False):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    if local_only:
        env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    return subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), *args],
        capture_output=True, check=check, timeout=30, env=env,
    )


def read_source(root, name, max_bytes):
    relative = Path(name)
    if (not relative.parts or relative.is_absolute() or relative.drive or relative.root
            or ".." in relative.parts or ":" in name):
        return None
    current = root
    for part in relative.parts:
        current /= part
        try:
            info = current.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return None
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            return None
    if not current.resolve().is_relative_to(root) or not stat.S_ISREG(info.st_mode):
        return None
    with current.open("rb") as stream:
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f"File exceeds byte limit: {name}")
    if b"\0" in raw:
        return None
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
        return raw, raw.decode(encoding)
    except (SyntaxError, UnicodeError):
        return raw, raw.decode("utf-8", errors="replace")


def python_files(root):
    output = git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    for name in sorted({os.fsdecode(item) for item in output.stdout.split(b"\0") if item}):
        path = Path(name)
        if (path.suffix == ".py" and not EXCLUDED.intersection(p.lower() for p in path.parts)
                and not any(p.startswith(".") for p in path.parts)
                and path.name.lower() not in EXCLUDED_FILES):
            yield name


def symbols(node, parents=(), in_class=False):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            qualified = (*parents, child.name)
            is_class = isinstance(child, ast.ClassDef)
            kind = "class" if is_class else "method" if in_class else "function"
            start = min([child.lineno, *(d.lineno for d in child.decorator_list)])
            yield ".".join(qualified), kind, start, child.end_lineno
            yield from symbols(child, qualified, is_class)
        else:
            yield from symbols(child, parents, in_class)


def parse_symbols(source):
    try:
        tree = ast.parse(source)
        return tree, list(symbols(tree))
    except (SyntaxError, RecursionError, ValueError):
        return None, []


def chunk_layout(source, parsed=None):
    tree, entries = parse_symbols(source) if parsed is None else parsed
    lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines[-1] == "":
        lines.pop()
    kind = "text" if tree is not None else "parse_fallback"

    # Preserve module-level context and split larger symbol ranges into bounded spans.
    module_entries = ((None, kind, start, min(start + 79, len(lines)))
                      for start in range(1, len(lines) + 1, 80))
    for name, entry_kind, first, last in chain(entries, module_entries):
        for start in range(first, last + 1, 80):
            end = min(start + 79, last)
            if "\n".join(lines[start - 1:end]).strip():
                yield name, entry_kind, start, end


def chunks_from_layout(source, layout):
    lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines[-1] == "":
        lines.pop()
    for name, kind, start, end in layout:
        body = "\n".join(lines[start - 1:end])
        if body.strip():
            yield name, kind, start, end, body


def chunks(source, parsed=None):
    yield from chunks_from_layout(source, chunk_layout(source, parsed))


def file_cache_layout_matches(db):
    row = db.execute("SELECT type FROM sqlite_master WHERE name = 'file_index_cache_v1'").fetchone()
    if row is None:
        try:
            db.execute(FILE_CACHE_SCHEMA)
        except sqlite3.Error:
            return False
        row = db.execute("SELECT type FROM sqlite_master WHERE name = 'file_index_cache_v1'").fetchone()
    if row is None or row[0] != "table":
        return False
    columns = db.execute("PRAGMA table_info(file_index_cache_v1)").fetchall()
    layout = [(item[1], item[2].upper(), item[3], item[5]) for item in columns]
    return layout == [
        ("path", "TEXT", 1, 1),
        ("source_sha256", "TEXT", 1, 0),
        ("rules", "TEXT", 1, 0),
        ("payload_sha256", "TEXT", 1, 0),
        ("payload", "TEXT", 1, 0),
    ]


def validated_chunk_layout(source, cached):
    if not isinstance(cached, list):
        raise ValueError("Invalid cached chunk layout")
    lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines[-1] == "":
        lines.pop()
    layout = []
    for row in cached:
        if (not isinstance(row, list) or len(row) != 4
                or (row[0] is not None and not isinstance(row[0], str))
                or not isinstance(row[1], str)
                or type(row[2]) is not int or type(row[3]) is not int
                or row[2] < 1 or row[3] < row[2] or row[3] > len(lines)):
            raise ValueError("Invalid cached chunk row")
        body = "\n".join(lines[row[2] - 1:row[3]])
        if not body.strip():
            raise ValueError("Cached chunk is empty")
        layout.append(tuple(row))
    return layout


def digest(value):
    data = json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def build_snapshot(repository, database, limits=Limits()):
    root = Path(repository).resolve(strict=True)
    if git(root, "rev-parse", "--show-prefix").stdout.strip():
        raise ValueError("Pass the Git worktree root")
    root_name = str(root)
    head = git(root, "rev-parse", "--verify", "HEAD", check=False)
    head_hash = head.stdout.decode("ascii").strip() if head.returncode == 0 else None
    database = Path(database).resolve()
    if database.is_relative_to(root):
        raise ValueError("Place the index database outside the indexed repository")
    database.parent.mkdir(parents=True, exist_ok=True)

    with closing(sqlite3.connect(database)) as db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript(SCHEMA + call_graph.SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE")
            old_root = db.execute("SELECT root FROM snapshots LIMIT 1").fetchone()
            if old_root and old_root[0] != root_name:
                raise ValueError("This database belongs to another repository")
            cache_enabled = file_cache_layout_matches(db)
            return capture(db, root, root_name, head_hash, limits, cache_enabled)


def capture(db, root, root_name, head, limits, cache_enabled=False):
    # Stage records on disk in the same transaction as publication.
    db.execute("CREATE TEMP TABLE staged (path, name, kind, start_line, end_line, source)")
    manifest = []
    graph = call_graph.CallGraph()
    count = 0
    cache_rules = digest([
        "file-index-cache-v1", sys.version_info[:3], CHUNK_CACHE_RULE,
        call_graph.RULE_VERSION, call_graph.MAX_CALLS,
        limits.max_files, limits.max_chunks, limits.max_file_bytes,
    ])
    cache_updates = []
    for name in python_files(root):
        file = read_source(root, name, limits.max_file_bytes)
        if file is None:
            continue
        raw, source = file
        source_sha256 = hashlib.sha256(raw).hexdigest()
        manifest.append((name, source_sha256))
        if len(manifest) > limits.max_files:
            raise ValueError("Repository exceeds file limit")

        layout = None
        cached_graph = None
        if cache_enabled:
            cached = db.execute(
                "SELECT payload_sha256, payload FROM file_index_cache_v1 "
                "WHERE path = ? AND source_sha256 = ? AND rules = ?",
                (name, source_sha256, cache_rules),
            ).fetchone()
            if cached is not None:
                try:
                    if not isinstance(cached[1], str):
                        raise ValueError("Cached file facts must contain JSON text")
                    payload_bytes = cached[1].encode("utf-8")
                    if hashlib.sha256(payload_bytes).hexdigest() != cached[0]:
                        raise ValueError("Cached file facts failed checksum validation")
                    payload = json.loads(cached[1])
                    expected = {"format", "source_sha256", "rules", "chunks", "call_graph"}
                    if (not isinstance(payload, dict) or set(payload) != expected
                            or type(payload["format"]) is not int or payload["format"] != 1
                            or payload["source_sha256"] != source_sha256
                            or payload["rules"] != cache_rules):
                        raise ValueError("Cached file facts have an incompatible identity")
                    layout = validated_chunk_layout(source, payload["chunks"])
                    cached_graph = payload["call_graph"]
                    cached_chunks = list(chunks_from_layout(source, layout))
                    graph.restore_file(name, cached_graph)
                except (ValueError, TypeError, KeyError, IndexError, RecursionError,
                        OverflowError):
                    layout = None
                    cached_graph = None

        if layout is None:
            parsed = parse_symbols(source)
            graph.collect(name, parsed[0])
            cached_chunks = list(chunks(source, parsed))
            layout = [list(row[:4]) for row in cached_chunks]
        for item in cached_chunks:
            count += 1
            if count > limits.max_chunks:
                raise ValueError("Repository exceeds chunk limit")
            db.execute("INSERT INTO staged VALUES (?, ?, ?, ?, ?, ?)", (name, *item))

        if cache_enabled and cached_graph is None:
            cached_graph = graph.file_cache(name)
            payload_text = json.dumps({
                "format": 1,
                "source_sha256": source_sha256,
                "rules": cache_rules,
                "chunks": layout,
                "call_graph": cached_graph,
            }, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
            cache_updates.append((name, source_sha256, cache_rules,
                                 hashlib.sha256(payload_text.encode("utf-8")).hexdigest(),
                                 payload_text))

    version = digest(["snapshot-v2", sys.version_info[:3], root_name, head, manifest,
                      call_graph.RULE_VERSION, call_graph.MAX_CALLS,
                      limits.max_files, limits.max_chunks, limits.max_file_bytes])
    inserted = db.execute(
        "INSERT OR IGNORE INTO snapshots VALUES (?, ?, ?, ?, ?)",
        (version, root_name, head, len(manifest), count),
    ).rowcount
    db.executemany(
        "INSERT OR IGNORE INTO manifest VALUES (?, ?, ?)",
        ((version, path, checksum) for path, checksum in manifest),
    )
    if inserted:
        rows = (
            (digest([version, *row[:-1], ordinal]), version, *row)
            for ordinal, row in enumerate(db.execute("SELECT * FROM staged ORDER BY rowid"))
        )
        db.executemany("INSERT INTO evidence VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
        graph.publish(db, version)

    if cache_enabled:
        db.executemany(
            """INSERT INTO file_index_cache_v1
               (path, source_sha256, rules, payload_sha256, payload)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(path) DO UPDATE SET
                   source_sha256=excluded.source_sha256, rules=excluded.rules,
                   payload_sha256=excluded.payload_sha256, payload=excluded.payload""",
            cache_updates,
        )
        current_paths = {path for path, _ in manifest}
        for (cached_path,) in db.execute("SELECT path FROM file_index_cache_v1").fetchall():
            if cached_path not in current_paths:
                db.execute("DELETE FROM file_index_cache_v1 WHERE path = ?", (cached_path,))

    db.execute("INSERT OR REPLACE INTO active VALUES (1, ?)", (version,))
    return {"version": version, "git_head": head, "files": len(manifest), "chunks": count}


def read_evidence(database, evidence_id=None, version=None, *, deadline=None):
    with read_connection(database, deadline) as db:
        db.row_factory = sqlite3.Row
        if evidence_id is not None:
            result = db.execute("SELECT * FROM evidence WHERE id = ?", (evidence_id,)).fetchone()
            if result is None:
                raise ValueError("Evidence ID not found")
            return dict(result)
        if version is None:
            active = db.execute("SELECT version FROM active WHERE singleton = 1").fetchone()
            if active is None:
                raise ValueError("No published snapshot")
            version = active[0]
        if not db.execute("SELECT 1 FROM snapshots WHERE version = ?", (version,)).fetchone():
            raise ValueError("Unknown snapshot version")
        rows = []
        for row in db.execute(
            """SELECT id, version, path, name, kind, start_line, end_line FROM evidence
               WHERE version = ? ORDER BY path, start_line, end_line, kind, id""",
            (version,),
        ):
            if deadline is not None:
                deadline.remaining()
            rows.append(dict(row))
        return rows
