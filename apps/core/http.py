"""HTTP helpers shared by file-streaming endpoints."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import quote

from asgiref.sync import sync_to_async
from django.core.files import File
from django.core.handlers.asgi import ASGIRequest
from django.db.models.fields.files import FieldFile
from django.http import FileResponse, Http404, HttpRequest, StreamingHttpResponse
from django.http.response import HttpResponseBase
from rest_framework.request import Request

CHUNK_BYTES = 64 * 1024

_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def _safe_filename(filename: str) -> str:
    cleaned = _UNSAFE.sub("", filename).replace("..", "").strip()
    return cleaned or "download"


def ascii_fallback(filename: str) -> str:
    """Return a plain-ASCII name for clients that ignore RFC 5987."""
    safe = _safe_filename(filename)
    folded = unicodedata.normalize("NFKD", safe).encode("ascii", "ignore").decode("ascii")
    return folded or "download"


def content_disposition(filename: str, *, inline: bool = False) -> str:
    """Build a safe RFC 6266/RFC 5987 Content-Disposition value."""
    disposition = "inline" if inline else "attachment"
    safe = _safe_filename(filename)
    fallback = ascii_fallback(safe)
    encoded = quote(safe, safe="")
    return f"{disposition}; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"


def open_or_404(stored: FieldFile) -> File[Any]:
    """Open a stored file for reading; `Http404` when there is none or its blob is gone."""
    if not stored:
        raise Http404
    try:
        return stored.open("rb")
    except OSError as error:
        raise Http404 from error


async def _chunks(handle: File[Any]) -> AsyncIterator[bytes]:
    try:
        while chunk := await sync_to_async(handle.read, thread_sensitive=False)(CHUNK_BYTES):
            yield chunk
    finally:
        await sync_to_async(handle.close, thread_sensitive=False)()


def file_response(
    request: HttpRequest | Request,
    handle: File[Any],
    *,
    filename: str,
    content_type: str,
    inline: bool = False,
) -> HttpResponseBase:
    """Send an open file without holding it in memory, and close it at the end.

    Under ASGI, Django reads a `FileResponse` into one list before it sends the first byte, so
    there the file goes out through an async iterator instead.
    """
    response: StreamingHttpResponse
    if isinstance(getattr(request, "_request", request), ASGIRequest):
        response = StreamingHttpResponse(_chunks(handle), content_type=content_type)
        response["Content-Length"] = str(handle.size)
        # `_chunks` closes the file only if it was started and Python finalised it. A client that
        # hangs up may prevent both, so the response closes the file too, as FileResponse does.
        response._resource_closers.append(handle.close)  # type: ignore[attr-defined]
    else:
        response = FileResponse(handle, content_type=content_type)
    response["Content-Disposition"] = content_disposition(filename, inline=inline)
    response["X-Content-Type-Options"] = "nosniff"
    return response
