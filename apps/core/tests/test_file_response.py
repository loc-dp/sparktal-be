"""`file_response`: what the client gets, and that no request leaves the file open."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from io import BytesIO
from typing import Any

import pytest
from django.core.files import File
from django.core.handlers.asgi import ASGIHandler
from django.http import FileResponse, HttpRequest
from django.http.response import HttpResponseBase
from django.test import AsyncRequestFactory, RequestFactory
from django.urls import path
from rest_framework.request import Request

from apps.core.http import file_response

CHUNK = 64 * 1024
BODY = b"x" * (3 * CHUNK + 1)

# The file the view below serves; each ASGI test puts its own here.
served: dict[str, File[bytes]] = {}


def serve_file(request: HttpRequest) -> HttpResponseBase:
    return file_response(request, served["file"], filename="a.pdf", content_type="application/pdf")


urlpatterns = [path("file", serve_file)]


def pdf(body: bytes = BODY) -> File[bytes]:
    return File(BytesIO(body), name="a.pdf")


async def request_over_asgi(
    send: Callable[[dict[str, Any]], Any], disconnected: asyncio.Event
) -> None:
    """GET the file through Django's own ASGI handler; setting `disconnected` hangs up."""
    messages = [{"type": "http.request", "body": b"", "more_body": False}]

    async def receive() -> dict[str, Any]:
        if messages:
            return messages.pop()
        await disconnected.wait()
        return {"type": "http.disconnect"}

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": "/file",
        "query_string": b"",
        "headers": [(b"host", b"testserver")],
    }
    await asyncio.wait_for(ASGIHandler()(scope, receive, send), timeout=10)


@pytest.mark.asyncio
@pytest.mark.parametrize("wrap", [lambda request: request, Request], ids=["django", "drf"])
async def test_an_asgi_request_reads_the_file_in_chunks_and_closes_it(wrap: Any) -> None:
    handle = pdf()

    response: Any = file_response(
        wrap(AsyncRequestFactory().get("/")),
        handle,
        filename="Nguyễn Hằng.pdf",
        content_type="application/pdf",
    )

    assert response.is_async
    assert response["Content-Length"] == str(len(BODY))
    assert response["Content-Type"] == "application/pdf"
    assert response["Content-Disposition"].startswith('attachment; filename="Nguyen Hang.pdf"')
    assert response["X-Content-Type-Options"] == "nosniff"
    sizes = [len(chunk) async for chunk in response.streaming_content]
    assert sizes == [CHUNK, CHUNK, CHUNK, 1]
    assert handle.closed


@pytest.mark.parametrize("wrap", [lambda request: request, Request], ids=["django", "drf"])
def test_a_wsgi_request_gets_a_file_response(wrap: Any) -> None:
    response: Any = file_response(
        wrap(RequestFactory().get("/")),
        pdf(),
        filename="a.pdf",
        content_type="application/pdf",
        inline=True,
    )

    assert isinstance(response, FileResponse)
    assert response["Content-Length"] == str(len(BODY))
    assert response["Content-Type"] == "application/pdf"
    assert response["Content-Disposition"].startswith("inline;")
    assert response["X-Content-Type-Options"] == "nosniff"
    assert b"".join(response.streaming_content) == BODY


@pytest.mark.asyncio
@pytest.mark.urls(__name__)
async def test_the_asgi_handler_sends_the_whole_file_in_small_messages() -> None:
    served["file"] = pdf()
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await request_over_asgi(send, asyncio.Event())

    assert sent[0]["status"] == 200
    bodies = [message.get("body", b"") for message in sent[1:]]
    assert b"".join(bodies) == BODY
    assert max(map(len, bodies)) == CHUNK
    assert served["file"].closed


@pytest.mark.asyncio
@pytest.mark.urls(__name__)
@pytest.mark.parametrize("stop_at", ["http.response.start", "http.response.body"])
async def test_a_client_that_hangs_up_while_we_send_leaves_no_open_file(stop_at: str) -> None:
    """Also before the first chunk, when the generator that closes the file never started."""
    served["file"] = pdf()
    disconnected = asyncio.Event()
    received = 0

    async def send(message: dict[str, Any]) -> None:
        nonlocal received
        received += len(message.get("body", b""))
        if message["type"] == stop_at:
            disconnected.set()
            await asyncio.Event().wait()  # a client that reads no more

    await request_over_asgi(send, disconnected)

    assert served["file"].closed
    assert received < len(BODY)


@pytest.mark.asyncio
@pytest.mark.urls(__name__)
async def test_a_client_that_hangs_up_during_a_slow_read_leaves_no_open_file() -> None:
    """The first read of an S3 file downloads it, so this is where a slow bucket is waited for."""
    reading, release = threading.Event(), threading.Event()

    class SlowBytes(BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            reading.set()
            release.wait(10)
            return b""

    served["file"] = File(SlowBytes(BODY), name="a.pdf")
    disconnected = asyncio.Event()

    async def send(message: dict[str, Any]) -> None:
        pass

    async def hang_up_once_reading() -> None:
        await asyncio.to_thread(reading.wait, 10)
        disconnected.set()

    try:
        await asyncio.gather(request_over_asgi(send, disconnected), hang_up_once_reading())
        assert reading.is_set()
        assert served["file"].closed
    finally:
        release.set()
