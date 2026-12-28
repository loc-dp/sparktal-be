"""Keep the blobs in storage in step with the rows that point to them."""

from __future__ import annotations

import logging
import posixpath
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from typing import Any

from django.core.files import File
from django.db import Error, OperationalError, connection, models, transaction
from django.db.models.signals import post_delete

from apps.core.storage import random_part

logger = logging.getLogger(__name__)


def delete_files_with_rows(model: type[models.Model], *fields: str) -> None:
    """Delete these files' blobs once a row's delete commits, cascades included.

    Django itself leaves a FileField's blob in storage when its row is deleted.
    The blob goes only after commit, so a rolled-back delete never loses a file its row
    still points to.
    """

    def remove_blobs(sender: type[models.Model], instance: models.Model, **kwargs: Any) -> None:
        for field in fields:
            file = getattr(instance, field)
            if file:
                transaction.on_commit(
                    partial(file.storage.delete, file.name), using=kwargs["using"]
                )

    post_delete.connect(
        remove_blobs,
        sender=model,
        weak=False,
        dispatch_uid=f"core.delete_files_with_rows.{model._meta.label}",
    )


@dataclass
class StagedFile:
    """A blob already in storage that no committed row points to yet."""

    name: str
    kept: bool = False

    def keep(self) -> None:
        self.kept = True


@contextmanager
def staged_file(
    instance: models.Model, field_name: str, filename: str, content: File[Any]
) -> Iterator[StagedFile]:
    """Store `content` as `instance.<field_name>` would, before the transaction that needs it.

    An upload can take seconds, so it must not run while the request holds a lock. A blob that
    was not kept is deleted on the way out, once the database confirms that no row uses it. Only a
    lost connection leaves it there, for then nobody knows whether the row was committed:

        with staged_file(row, "file", filename, upload) as staged:
            with transaction.atomic():
                transaction.on_commit(staged.keep)
                ...  # lock, check again, set row.file = staged.name, save
            staged.keep()

    Both calls are needed. The hook, registered first, keeps the blob of a committed row when a
    later commit hook raises: hooks run inside the `atomic()` exit, so the last line is skipped.
    The last line keeps it when an outer transaction puts the hooks off until after this block.
    """
    field: Any = instance._meta.get_field(field_name)
    name = field.storage.save(
        field.generate_filename(instance, filename), content, max_length=field.max_length
    )
    staged = StagedFile(name)
    lost: Error | None = None
    try:
        yield staged
    except Error as error:
        if _connection_lost(error):
            lost = error
        raise
    finally:
        if lost is not None and not staged.kept:
            # A query now could miss a row whose COMMIT Postgres is still working on.
            logger.error(
                "Kept the upload of %s: the connection was lost, so its row may be committed (%s)",
                _describe(instance, name),
                type(lost).__name__,
            )
        elif not staged.kept:
            _delete_unless_used(instance, field, name)


def _connection_lost(error: Error) -> bool:
    """Whether the connection itself broke, so that a COMMIT may have gone through unanswered.

    A deadlock, a lock timeout and a cancelled query are `OperationalError` too, but there
    Postgres answered: nothing was committed, and the connection still works.
    """
    # `atomic()` drops a connection it cannot roll back.
    if connection.connection is None or connection.connection.closed:
        return True
    if not isinstance(error, OperationalError):
        return False
    state: str | None = getattr(error.__cause__, "sqlstate", None)
    return state is None or state.startswith("08")  # class 08: connection exception


def _describe(instance: models.Model, name: str) -> str:
    """The upload, for a log: its row, its folder and the random part of its key, which finds the
    object. Not the file name: a CV's is usually the person's."""
    folder = posixpath.dirname(name)
    return f"{instance._meta.label} {instance.pk} in {folder} (key part {random_part(name)})"


def _delete_unless_used(instance: models.Model, field: Any, name: str) -> None:
    """Delete a blob that no row points to; when in doubt keep it, for an orphan costs less. Inside
    an outer transaction that is broken or marked for rollback no query can run: the blob stays.

    Errors are logged by class only: storage errors quote the object's URL.
    """
    try:
        used = type(instance)._base_manager.filter(**{field.name: name}).exists()
    except Exception as error:
        logger.error(
            "Kept the upload of %s: could not check that no row uses it (%s)",
            _describe(instance, name),
            type(error).__name__,
        )
        return
    if used:
        return
    try:
        field.storage.delete(name)
    except Exception as error:
        logger.error(
            "Could not delete the unused upload of %s (%s)",
            _describe(instance, name),
            type(error).__name__,
        )
