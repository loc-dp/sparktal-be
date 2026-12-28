"""The bucket every upload goes to in production."""

import posixpath
import re
import secrets

from django.core.exceptions import SuspiciousFileOperation
from storages.backends.s3 import S3Storage
from storages.utils import clean_name

RANDOM_BYTES = 8


def random_part(name: str) -> str | None:
    """What `RandomNameS3Storage` added to this key, or None for a name without it. For logs: it
    finds the object in the bucket, and unlike the rest of the name says nothing about a person."""
    stem, _ = posixpath.splitext(posixpath.basename(name))
    found = re.search(rf"_([0-9a-f]{{{2 * RANDOM_BYTES}}})$", stem)
    return found[1] if found else None


class RandomNameS3Storage(S3Storage):  # type: ignore[misc]
    """S3 storage that never gives two uploads the same key.

    S3 cannot reserve a name. The parent asks whether the key exists and writes later, so two
    uploads of one name at the same moment got one key: the second replaced the first's bytes, and
    deleting either file deleted both. A random part in every name rules that out.
    (`FileSystemStorage` creates files exclusively and has no such gap.)
    """

    def get_available_name(self, name: str, max_length: int | None = None) -> str:
        cleaned: str = clean_name(name)
        folder, filename = posixpath.split(cleaned)
        stem, extension = posixpath.splitext(filename)
        ending = f"_{secrets.token_hex(RANDOM_BYTES)}{extension}"
        if max_length is not None:
            room = max_length - len(posixpath.join(folder, ending))
            if room < 0:
                raise SuspiciousFileOperation(
                    f"A random file name does not fit in {max_length} characters."
                )
            stem = stem[:room]
        return posixpath.join(folder, stem + ending)
