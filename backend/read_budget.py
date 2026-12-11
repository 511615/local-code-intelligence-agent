"""Cooperative deadlines for local SQLite reads and their Python loops."""

from contextlib import contextmanager
from pathlib import Path
import sqlite3
from time import monotonic


class ReadDeadline:
    def __init__(self, seconds):
        self.end = monotonic() + seconds

    def remaining(self):
        remaining = self.end - monotonic()
        if remaining <= 0:
            raise TimeoutError("Index query exceeded its time budget")
        return remaining

    def expired(self):
        return monotonic() >= self.end


@contextmanager
def read_connection(database, deadline=None):
    location = Path(database).resolve().as_uri() + "?mode=ro"
    db = sqlite3.connect(location, uri=True,
                         timeout=5 if deadline is None else deadline.remaining())
    try:
        if deadline is not None:
            db.set_progress_handler(deadline.expired, 1000)
        yield db
    except sqlite3.OperationalError as error:
        if deadline is not None and deadline.expired():
            raise TimeoutError("Index query exceeded its time budget") from error
        raise
    finally:
        db.close()
