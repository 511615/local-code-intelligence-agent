from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile


APP_ID = 0x4C434948
FORMAT_VERSION = 1
PAGE_SIZE = 20
SIDECARS = ('-journal', '-wal', '-shm')
RESULT_FIELDS = (
    'status', 'answer', 'version', 'prompt_version', 'input_tokens', 'output_tokens',
    'skipped_evidence', 'first_token_ms', 'elapsed_ms',
)
REFERENCE_FIELDS = ('id', 'label', 'version', 'path', 'name', 'kind', 'start_line', 'end_line')

SCHEMA = {
    'identity': 'CREATE TABLE identity (repository TEXT NOT NULL, index_path TEXT NOT NULL)',
    'history': '''CREATE TABLE history (
        id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
        question TEXT NOT NULL, payload TEXT NOT NULL
    )''',
}


def history_path(path, repository, database):
    path = Path(path).absolute()
    protected = {database, *(Path(f'{database}{suffix}').resolve() for suffix in SIDECARS)}
    for item in (path, *(Path(f'{path}{suffix}') for suffix in SIDECARS)):
        resolved = item.resolve()
        if item.is_symlink() or resolved.is_relative_to(repository) or resolved in protected:
            raise ValueError('History database conflicts with the repository or index')
        if item.exists() and (not item.is_file() or item.stat().st_nlink > 1):
            raise ValueError('History database and sidecars must be regular files without aliases')
    return path.resolve()


class History:
    def __init__(self, path, repository, database):
        self.path = history_path(path, repository, database)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        identity = (str(repository), str(database))
        if not self.path.exists():
            self.initialize(identity)
        with self.connect() as db:
            db.execute('BEGIN')
            app_id, = db.execute('PRAGMA application_id').fetchone()
            version, = db.execute('PRAGMA user_version').fetchone()
            objects = dict(db.execute("SELECT name, sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"))
            if (app_id != APP_ID or version != FORMAT_VERSION or objects.keys() != SCHEMA.keys()
                    or any(''.join(objects[name].split()) != ''.join(sql.split()) for name, sql in SCHEMA.items())):
                raise ValueError('Unsupported history database type or format')
            if db.execute('SELECT repository, index_path FROM identity').fetchall() != [identity]:
                raise ValueError('History database belongs to a different repository or index')

    def initialize(self, identity):
        with NamedTemporaryFile(dir=self.path.parent, prefix='.history-', delete=False) as temporary:
            staging = Path(temporary.name)
        try:
            with self.connect(write=True, path=staging) as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute(f'PRAGMA application_id = {APP_ID}')
                db.execute(f'PRAGMA user_version = {FORMAT_VERSION}')
                for sql in SCHEMA.values():
                    db.execute(sql)
                db.execute('INSERT INTO identity VALUES (?, ?)', identity)
            # Publish a complete database without overwriting another initializer's file.
            try:
                os.link(staging, self.path)
            except FileExistsError:
                pass
        finally:
            staging.unlink()

    @contextmanager
    def connect(self, write=False, *, path=None):
        mode = 'rw' if write else 'ro'
        uri = (self.path if path is None else path).as_uri()
        with closing(sqlite3.connect(uri + f'?mode={mode}', uri=True, timeout=1)) as db, db:
            db.execute('PRAGMA trusted_schema = OFF')
            yield db

    def save(self, question, result):
        payload = {key: result[key] for key in RESULT_FIELDS}
        payload['references'] = [
            {key: item[key] for key in REFERENCE_FIELDS} for item in result['references']
        ]
        created_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
        with self.connect(write=True) as db:
            return db.execute('INSERT INTO history (created_at, question, payload) VALUES (?, ?, ?)',
                              (created_at, question, json.dumps(payload))).lastrowid

    def page(self, before):
        paging = '' if before is None else 'WHERE id < ?'
        params = () if before is None else (before,)
        with self.connect() as db:
            rows = db.execute(f'''SELECT id, created_at, substr(question, 1, 120)
                FROM history {paging} ORDER BY id DESC LIMIT ?''', (*params, PAGE_SIZE + 1)).fetchall()
        items = [{'id': id_, 'created_at': date, 'preview': preview} for id_, date, preview in rows[:PAGE_SIZE]]
        return {'items': items, 'next_before': items[-1]['id'] if len(rows) > PAGE_SIZE else None}

    def detail(self, entry_id):
        with self.connect() as db:
            row = db.execute('SELECT created_at, question, payload FROM history WHERE id = ?', (entry_id,)).fetchone()
        if row is None:
            return None
        date, question, payload = row
        return {**json.loads(payload), 'id': entry_id, 'created_at': date, 'question': question}

    def delete(self, entry_id):
        with self.connect(write=True) as db:
            return bool(db.execute('DELETE FROM history WHERE id = ?', (entry_id,)).rowcount)
