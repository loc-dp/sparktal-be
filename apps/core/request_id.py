"""One id per request, carried into the log lines, Sentry and the tasks the request sends.

Ids only: no name, email, file name or token becomes a log field, a tag or a task header.
Websockets are not covered.
"""

import re
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any
from uuid import uuid4

import sentry_sdk
from celery import Task, signals
from django.conf import settings
from django.http import HttpRequest, HttpResponse

HEADER = "X-Request-ID"
# An incoming id is kept only in this shape, so a client cannot write what it likes into the logs.
WELL_FORMED = re.compile(r"[A-Za-z0-9-]{8,64}")

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")
user_id_var: ContextVar[str] = ContextVar("user_id", default="-")


class RequestContextMiddleware:
    """Goes after `AuthenticationMiddleware`. What an earlier middleware answers itself (a CORS
    preflight, a redirect, a refused host) has no id."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        incoming = request.headers.get(HEADER, "")
        request_id = incoming if WELL_FORMED.fullmatch(incoming) else uuid4().hex
        # Django logs a 4xx once the variables are reset, with the request beside the line.
        request.request_id = request_id  # type: ignore[attr-defined]
        sentry_sdk.set_tag("request_id", request_id)
        request_token = request_id_var.set(request_id)
        user_token = user_id_var.set("-")
        try:
            # Without a session cookie nobody is signed in, and asking would still mark the
            # session as read: the answer would get `Vary: Cookie`.
            if settings.SESSION_COOKIE_NAME in request.COOKIES and request.user.is_authenticated:
                user_id = str(request.user.pk)
                user_id_var.set(user_id)
                sentry_sdk.set_user({"id": user_id})
            response = self.get_response(request)
        finally:
            user_id_var.reset(user_token)
            request_id_var.reset(request_token)
        response[HEADER] = request_id
        return response


def _send_request_id(headers: dict[str, Any], **kwargs: Any) -> None:
    request_id = request_id_var.get()
    if request_id != "-":
        headers["request_id"] = request_id


def _take_request_id(task: "Task[Any, Any]", **kwargs: Any) -> None:
    # A task run eagerly has no header of its own and keeps the id of the request it runs in.
    request_id = getattr(task.request, "request_id", None)
    if request_id:
        task.request.request_id_token = request_id_var.set(request_id)  # type: ignore[attr-defined]
        sentry_sdk.set_tag("request_id", request_id)


def _drop_request_id(task: "Task[Any, Any]", **kwargs: Any) -> None:
    token = getattr(task.request, "request_id_token", None)
    if token is not None:
        request_id_var.reset(token)


def connect_celery_signals() -> None:
    signals.before_task_publish.connect(_send_request_id, dispatch_uid="core.request_id.publish")
    signals.task_prerun.connect(_take_request_id, dispatch_uid="core.request_id.prerun")
    signals.task_postrun.connect(_drop_request_id, dispatch_uid="core.request_id.postrun")
