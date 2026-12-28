"""One id per request: on the response, in the log lines, on Sentry and on the tasks it sends."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator
from io import BytesIO
from typing import Any

import pytest
import sentry_sdk
from asgiref.sync import async_to_sync
from celery import Celery
from celery.app.trace import build_tracer
from celery.signals import before_task_publish
from django.conf import settings
from django.core.files import File
from django.core.handlers.asgi import ASGIHandler
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.http.response import HttpResponseBase
from django.test import Client, RequestFactory
from django.urls import path
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.test import APIClient
from rest_framework.throttling import BaseThrottle
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.core.http import file_response
from apps.core.logs import ContextFilter, JsonFormatter
from apps.core.request_id import HEADER, RequestContextMiddleware, request_id_var, user_id_var

HEX_32 = re.compile(r"[0-9a-f]{32}")
HEALTH = "/api/v1/health"
NOBODY = {"request_id": "-", "user_id": "-"}
BODY = b"x" * 200_000

logger = logging.getLogger(__name__)


def ids() -> dict[str, str]:
    return {"request_id": request_id_var.get(), "user_id": user_id_var.get()}


# The views of this module, for the tests marked `urls(__name__)`.

served: dict[str, File[bytes]] = {}
meeting: dict[str, asyncio.Barrier] = {}


def sync_view(request: HttpRequest) -> HttpResponse:
    return JsonResponse(ids())


async def async_view(request: HttpRequest) -> HttpResponse:
    return JsonResponse(ids())


async def meet_view(request: HttpRequest) -> HttpResponse:
    await meeting["barrier"].wait()  # answers only while the other request is in flight too
    return JsonResponse(ids())


def boom_view(request: HttpRequest) -> HttpResponse:
    raise RuntimeError("boom")


class Closed(BaseThrottle):
    def allow_request(self, request: Request, view: APIView) -> bool:
        return False


class ThrottledView(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = (Closed,)

    def get(self, request: Request) -> Response:
        return Response()


def file_view(request: HttpRequest) -> HttpResponseBase:
    return file_response(request, served["file"], filename="a.pdf", content_type="application/pdf")


urlpatterns = [
    path("sync", sync_view),
    path("async", async_view),
    path("meet", meet_view),
    path("boom", boom_view),
    path("throttled", ThrottledView.as_view()),
    path("file", file_view),
]


@pytest.fixture
def records() -> Iterator[list[logging.LogRecord]]:
    """What a handler set up as ours is given."""
    seen: list[logging.LogRecord] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record)

    handler = Keep()
    handler.addFilter(ContextFilter())
    logging.getLogger().addHandler(handler)
    yield seen
    logging.getLogger().removeHandler(handler)


@pytest.fixture
def json_log() -> Iterator[Callable[[], list[dict[str, Any]]]]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(ContextFilter())
    handler.setFormatter(JsonFormatter())
    logging.getLogger().addHandler(handler)
    yield lambda: [json.loads(line) for line in stream.getvalue().splitlines()]
    logging.getLogger().removeHandler(handler)


# The request


def test_response_carries_a_request_id() -> None:
    response = APIClient().get(HEALTH)

    assert HEX_32.fullmatch(response[HEADER])


@pytest.mark.parametrize(
    ("sent", "kept"),
    [
        ("abc-12345", True),
        ("A" * 64, True),
        ("bad id!", False),
        ("a" * 100, False),
        ("a" * 65, False),
        ("short", False),
    ],
)
def test_a_well_formed_incoming_id_is_kept_and_others_replaced(sent: str, kept: bool) -> None:
    got = APIClient().get(HEALTH, HTTP_X_REQUEST_ID=sent)[HEADER]

    if kept:
        assert got == sent
    else:
        assert HEX_32.fullmatch(got)


def test_json_log_line_has_ids_and_no_email(
    company_ta: User, json_log: Callable[[], list[dict[str, Any]]]
) -> None:
    def view(request: HttpRequest) -> HttpResponse:
        logger.info("Listed the jobs")
        return HttpResponse()

    request = RequestFactory().get("/")
    request.COOKIES[settings.SESSION_COOKIE_NAME] = "a-session"
    request.user = company_ta

    response = RequestContextMiddleware(view)(request)

    [line] = [line for line in json_log() if line["logger"] == __name__]
    assert set(line) == {
        "time",
        "level",
        "logger",
        "message",
        "request_id",
        "user_id",
        "exc_info",
    }
    assert (line["level"], line["message"], line["exc_info"]) == ("INFO", "Listed the jobs", None)
    assert line["user_id"] == str(company_ta.pk)
    assert line["request_id"] == response[HEADER]
    assert company_ta.email not in json.dumps(line)
    assert ids() == NOBODY


def test_a_json_line_keeps_the_traceback_on_its_one_line(
    json_log: Callable[[], list[dict[str, Any]]],
) -> None:
    try:
        raise ValueError("broken")
    except ValueError:
        logger.exception("Failed")

    [line] = [line for line in json_log() if line["logger"] == __name__]
    assert "Traceback" in line["exc_info"]
    assert "ValueError: broken" in line["exc_info"]


@pytest.mark.urls(__name__)
def test_a_signed_in_user_is_named_by_id_in_the_view(
    client_for: Callable[[User], APIClient], company_ta: User
) -> None:
    response = client_for(company_ta).get("/sync")

    assert response.json() == {"request_id": response[HEADER], "user_id": str(company_ta.pk)}
    assert ids() == NOBODY


def test_a_request_without_a_session_cookie_leaves_the_session_alone() -> None:
    # No database mark: reading the user of such a request must not query either.
    response = APIClient().get(HEALTH)

    assert "Cookie" not in response.get("Vary", "")


def test_sentry_gets_ids_only(
    client_for: Callable[[User], APIClient], company_ta: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    tags: list[tuple[str, str]] = []
    users: list[dict[str, str]] = []
    monkeypatch.setattr(sentry_sdk, "set_tag", lambda *tag: tags.append(tag))
    monkeypatch.setattr(sentry_sdk, "set_user", users.append)

    response = client_for(company_ta).get(HEALTH)

    assert tags == [("request_id", response[HEADER])]
    assert users == [{"id": str(company_ta.pk)}]


# Answers that are not a 200


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("url", "status"),
    [
        ("/api/v1/company/talent-pool", 403),
        ("/_allauth/browser/v1/auth/session", 401),
        ("/api/v1/nothing-here", 404),
    ],
)
def test_a_refusal_has_the_id_in_its_header_and_in_djangos_log_line(
    url: str, status: int, records: list[logging.LogRecord]
) -> None:
    response = APIClient().get(url)

    assert response.status_code == status
    # Django writes this line once the middleware has returned.
    [record] = [record for record in records if record.name == "django.request"]
    assert record.__dict__["request_id"] == response[HEADER]


@pytest.mark.urls(__name__)
@pytest.mark.parametrize(("url", "status"), [("/boom", 500), ("/throttled", 429)])
def test_a_failed_or_throttled_request_has_the_id_too(
    url: str, status: int, records: list[logging.LogRecord]
) -> None:
    client = APIClient()
    client.raise_request_exception = False

    response = client.get(url)

    assert response.status_code == status
    assert HEX_32.fullmatch(response[HEADER])
    logged = [record for record in records if record.name == "django.request"]
    assert [record.__dict__["request_id"] for record in logged] == [response[HEADER]]


# Under ASGI, through Django's own handler


async def asgi_get(
    handler: ASGIHandler, url: str, headers: tuple[tuple[bytes, bytes], ...] = ()
) -> tuple[int, dict[str, str], bytes]:
    messages = [{"type": "http.request", "body": b"", "more_body": False}]
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        if not messages:
            await asyncio.Event().wait()  # the client stays
        return messages.pop()

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": url,
        "query_string": b"",
        "headers": [(b"host", b"testserver"), *headers],
    }
    await asyncio.wait_for(handler(scope, receive, send), timeout=10)
    start, *body = sent
    answered = {name.decode().lower(): value.decode() for name, value in start["headers"]}
    return start["status"], answered, b"".join(message.get("body", b"") for message in body)


@pytest.mark.django_db(transaction=True)
@pytest.mark.urls(__name__)
@pytest.mark.parametrize("url", ["/sync", "/async"])
def test_under_asgi_a_view_sees_its_ids_and_the_next_request_none_of_them(
    company_ta: User, url: str
) -> None:
    browser = Client()
    browser.force_login(company_ta)
    session = browser.cookies[settings.SESSION_COOKIE_NAME].value
    cookie = f"{settings.SESSION_COOKIE_NAME}={session}".encode()

    async def one_after_the_other() -> Any:
        handler = ASGIHandler()
        sent = ((b"cookie", cookie), (b"x-request-id", b"first-request"))
        signed_in = await asgi_get(handler, url, sent)
        between = ids()
        return signed_in, between, await asgi_get(handler, url)

    signed_in, between, anonymous = async_to_sync(one_after_the_other)()

    assert json.loads(signed_in[2]) == {
        "request_id": "first-request",
        "user_id": str(company_ta.pk),
    }
    assert signed_in[1]["x-request-id"] == "first-request"
    assert between == NOBODY
    fresh = anonymous[1]["x-request-id"]
    assert HEX_32.fullmatch(fresh)
    assert json.loads(anonymous[2]) == {"request_id": fresh, "user_id": "-"}


@pytest.mark.asyncio
@pytest.mark.urls(__name__)
async def test_two_requests_in_flight_do_not_share_ids() -> None:
    meeting["barrier"] = asyncio.Barrier(2)
    handler = ASGIHandler()

    answers = await asyncio.gather(
        asgi_get(handler, "/meet", ((b"x-request-id", b"first-request"),)),
        asgi_get(handler, "/meet", ((b"x-request-id", b"second-request"),)),
    )

    assert [json.loads(body)["request_id"] for _, _, body in answers] == [
        "first-request",
        "second-request",
    ]


@pytest.mark.asyncio
@pytest.mark.urls(__name__)
async def test_a_streamed_file_still_arrives_whole_under_asgi() -> None:
    served["file"] = File(BytesIO(BODY), name="a.pdf")

    status, headers, body = await asgi_get(ASGIHandler(), "/file")

    assert (status, body) == (200, BODY)
    assert HEX_32.fullmatch(headers["x-request-id"])
    assert served["file"].closed


# Celery. An app of its own on a memory broker: the signals are the same for every app.

probe = Celery("request-id-probe", broker="memory://", set_as_current=False)
probe.conf.task_default_queue = "request-id-probe"
in_task: list[str] = []


@probe.task(name="tests.request_id_probe", ignore_result=True)
def probe_task(fail: bool = False) -> None:
    in_task.append(request_id_var.get())
    if fail:
        raise RuntimeError("probe")


@pytest.fixture(autouse=True)
def _forget_probe_runs() -> None:
    in_task.clear()


def publish(**kwargs: Any) -> Any:
    """The message the broker would give a worker."""
    with probe.connection() as connection:
        assert connection.transport.driver_type == "memory"
        queue = probe.amqp.queues["request-id-probe"](connection.default_channel)
        queue.declare()
        queue.purge()
        probe_task.apply_async(kwargs=kwargs)
        return queue.get(no_ack=True)


def run_in_worker(message: Any, **kwargs: Any) -> None:
    """What a worker runs for a message; `apply()` would not read the headers as it does."""
    request = {**message.headers, "args": [], "kwargs": kwargs, "delivery_info": {}}
    tracer = build_tracer(probe_task.name, probe_task, app=probe, eager=False, propagate=False)
    tracer(request["id"], [], kwargs, request)


def published_during_a_request(**kwargs: Any) -> Any:
    token = request_id_var.set("abc-12345")
    try:
        return publish(**kwargs)
    finally:
        request_id_var.reset(token)


def test_task_headers_carry_the_request_id() -> None:
    headers: dict[str, Any] = {}
    token = request_id_var.set("abc-12345")
    try:
        before_task_publish.send(sender="any.task", headers=headers, body=None)
    finally:
        request_id_var.reset(token)

    assert headers == {"request_id": "abc-12345"}


def test_a_task_takes_the_request_id_into_the_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    tags: list[tuple[str, str]] = []
    monkeypatch.setattr(sentry_sdk, "set_tag", lambda *tag: tags.append(tag))
    message = published_during_a_request()

    run_in_worker(message)

    assert message.headers["request_id"] == "abc-12345"
    assert in_task == ["abc-12345"]
    assert tags == [("request_id", "abc-12345")]
    assert request_id_var.get() == "-"


def test_a_task_sent_outside_a_request_carries_no_id() -> None:
    message = publish()

    run_in_worker(message)

    assert "request_id" not in message.headers
    assert in_task == ["-"]


def test_a_task_that_fails_still_lets_go_of_the_id() -> None:
    message = published_during_a_request(fail=True)

    run_in_worker(message, fail=True)

    assert in_task == ["abc-12345"]
    assert request_id_var.get() == "-"


def test_a_task_run_inside_a_request_leaves_the_requests_id_in_place() -> None:
    token = request_id_var.set("abc-12345")
    try:
        probe_task.apply()

        assert in_task == ["abc-12345"]
        assert request_id_var.get() == "abc-12345"
    finally:
        request_id_var.reset(token)


# A worker's own start-up, in a new process: Celery would otherwise write its own format.

WORKER = """
import logging

from config.celery import app

app.Worker(pool="solo", loglevel="INFO", quiet=True)  # nothing connects before start()
from apps.core.request_id import request_id_var

request_id_var.set("abc-12345")
logging.getLogger("apps.probe").info("from a task")
"""


def worker_line(log_format: str) -> str:
    result = subprocess.run(
        [sys.executable, "-c", WORKER],
        cwd=settings.BASE_DIR,
        env={
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "config.settings.test",
            "LOG_FORMAT": log_format,
        },
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    [line] = [line for line in result.stderr.splitlines() if "from a task" in line]
    return line


def test_a_workers_log_line_carries_the_id() -> None:
    assert worker_line("").endswith("INFO apps.probe [abc-12345 -] from a task")


def test_log_format_json_writes_an_object_a_line() -> None:
    line = json.loads(worker_line("json"))

    assert (line["request_id"], line["message"]) == ("abc-12345", "from a task")
