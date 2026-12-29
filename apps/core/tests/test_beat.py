"""The beat schedule file survives the file descriptors that beat inherits from its worker."""

import contextlib
import os
import socket
from collections.abc import Iterator
from pathlib import Path

import pytest
from celery.utils.imports import symbol_by_name

from config.celery import app


@pytest.fixture
def stale_sockets() -> Iterator[list[socket.socket]]:
    """Objects whose descriptor was closed behind their back, as in the process `-B` forks."""
    sockets = [socket.socket() for _ in range(8)]
    for sock in sockets:
        os.close(sock.fileno())
    yield sockets
    for sock in sockets:
        sock.detach()


def test_schedule_survives_stale_descriptors_being_closed(
    tmp_path: Path, stale_sockets: list[socket.socket]
) -> None:
    scheduler_class = symbol_by_name(app.conf.beat_scheduler)
    scheduler = scheduler_class(app=app, schedule_filename=str(tmp_path / "schedule"))
    try:
        # What the garbage collector does to them at a moment nobody chooses.
        for sock in stale_sockets:
            with contextlib.suppress(OSError):  # its number belongs to nobody now
                sock.close()

        assert scheduler.schedule  # as every tick does; without a read, sync writes nothing
        scheduler.sync()  # "locking protocol" when one of them took the store's lock file along
    finally:
        with contextlib.suppress(OSError):
            scheduler.close()
