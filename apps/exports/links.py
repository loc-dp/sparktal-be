"""Short-lived links that let a browser fetch an export from object storage, not through us."""

from django.utils import timezone
from storages.backends.s3 import S3Storage

from apps.core.http import content_disposition
from apps.exports.models import CvExport

DOWNLOAD_URL_SECONDS = 120


def presigned_download_url(export: CvExport, filename: str) -> str | None:
    """A signed link to the ZIP, or None when the storage cannot sign one (local files).

    Whoever holds the link can download until it expires: never log it or store it.
    """
    storage = export.file.storage
    if not isinstance(storage, S3Storage):
        return None
    seconds = DOWNLOAD_URL_SECONDS
    if export.expires_at is not None:
        seconds = min(seconds, int((export.expires_at - timezone.now()).total_seconds()))
    url: str = storage.url(
        export.file.name,
        parameters={
            "ResponseContentDisposition": content_disposition(filename),
            "ResponseContentType": "application/zip",
        },
        expire=max(1, seconds),
    )
    return url
