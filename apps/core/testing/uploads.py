"""See which database locks a request had already asked for when it stored a file."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from django.core.files.storage import FileSystemStorage
from django.db import connection
from django.test.utils import CaptureQueriesContext

LOCKS = ("FOR UPDATE", "pg_advisory")


@contextmanager
def watch_uploads(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, list[str]]]]:
    """Yield a list that gets `(saved name, locking SQL run before it)` for each file stored."""
    seen: list[tuple[str, list[str]]] = []
    save = FileSystemStorage._save  # type: ignore[attr-defined]

    with CaptureQueriesContext(connection) as queries, monkeypatch.context() as patch:

        def watched_save(storage: FileSystemStorage, name: str, content: Any) -> str:
            earlier = [query["sql"] for query in queries.captured_queries]
            saved: str = save(storage, name, content)
            seen.append((saved, [sql for sql in earlier if any(lock in sql for lock in LOCKS)]))
            return saved

        patch.setattr(FileSystemStorage, "_save", watched_save)
        yield seen
