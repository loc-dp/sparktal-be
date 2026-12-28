# mypy: disable-error-code="no-untyped-def"
"""The socket fan-out runs on the `io` worker: a request only queues it."""

from collections.abc import Callable
from typing import Any
from unittest import mock
from uuid import uuid4

import pytest
from channels_redis.core import RedisChannelLayer
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from apps.accounts.models import User
from apps.chat import events
from apps.chat.access import channel_audience
from apps.chat.models import Channel
from apps.chat.tasks import broadcast_message_task
from apps.chat.tests.factories import MessageFactory
from config.settings import base

pytestmark = pytest.mark.django_db

CHANNELS = "/api/v1/chat/channels"
OnCommit = Callable[..., Any]


@pytest.fixture
def pushed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, dict[str, Any]]]:
    """Every chat event that reaches a socket, as (user id, payload)."""
    sent: list[tuple[Any, dict[str, Any]]] = []
    monkeypatch.setattr(
        events, "push_to_user", lambda user, payload: sent.append((user.pk, payload))
    )
    return sent


def post(client, channel: Channel):
    data = {"body": "Hi", "client_id": "c-1"}
    return client.post(f"{CHANNELS}/{channel.pk}/messages", data, format="multipart")


def audience_of(channel: Channel, *expected: User) -> set[Any]:
    audience = {user.pk for user in channel_audience(channel)}
    assert {user.pk for user in expected} <= audience
    return audience


def test_posting_queues_the_fan_out(
    client_for,
    company_ta: User,
    thread: Channel,
    pushed: list[tuple[Any, dict[str, Any]]],
    django_capture_on_commit_callbacks: OnCommit,
) -> None:
    with (
        mock.patch.object(broadcast_message_task, "apply_async") as apply_async,
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = post(client_for(company_ta), thread)

    assert response.status_code == 201
    apply_async.assert_called_once_with(
        args=(response.json()["id"], "c-1"), expires=300, retry=False
    )
    assert pushed == []


def test_a_message_is_readable_when_no_worker_runs(
    client_for,
    company_ta: User,
    thread: Channel,
    django_capture_on_commit_callbacks: OnCommit,
) -> None:
    client = client_for(company_ta)
    with (
        mock.patch.object(broadcast_message_task, "apply_async"),
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = post(client, thread)

    assert response.status_code == 201
    page = client.get(f"{CHANNELS}/{thread.pk}/messages")
    assert [row["id"] for row in page.json()["results"]] == [response.json()["id"]]


def test_a_down_broker_pushes_inline(
    client_for,
    company_ta: User,
    recruiter_user: User,
    thread: Channel,
    pushed: list[tuple[Any, dict[str, Any]]],
    django_capture_on_commit_callbacks: OnCommit,
) -> None:
    with (
        mock.patch.object(broadcast_message_task, "apply_async", side_effect=OSError("down")),
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = post(client_for(company_ta), thread)

    assert response.status_code == 201
    assert {user_id for user_id, _ in pushed} == audience_of(thread, company_ta, recruiter_user)
    assert {(event["type"], event["client_id"]) for _, event in pushed} == {("chat.message", "c-1")}


@pytest.mark.parametrize("error", [RedisTimeoutError, RedisConnectionError, OSError])
def test_the_inline_fan_out_stops_when_redis_does_not_answer(
    client_for,
    company_ta: User,
    recruiter_user: User,
    thread: Channel,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    django_capture_on_commit_callbacks: OnCommit,
    error: type[Exception],
) -> None:
    layer = mock.Mock(side_effect=error("gone"))
    monkeypatch.setattr(events, "push_to_user", layer)
    assert len(audience_of(thread, company_ta, recruiter_user)) > 1
    with (
        mock.patch.object(broadcast_message_task, "apply_async", side_effect=OSError("down")),
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = post(client_for(company_ta), thread)

    assert response.status_code == 201
    assert layer.call_count == 1
    assert caplog.text.count("Redis does not answer") == 1


def test_the_fan_out_goes_on_after_the_error_of_one_recipient(
    company_ta: User,
    recruiter_user: User,
    thread: Channel,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    audience = audience_of(thread, company_ta, recruiter_user)
    message = MessageFactory(channel=thread, author=company_ta)
    layer = mock.Mock(side_effect=[RuntimeError("boom")] + [None] * (len(audience) - 1))
    monkeypatch.setattr(events, "push_to_user", layer)

    events.broadcast_message(message)

    assert layer.call_count == len(audience)
    assert f"Could not push message {message.pk}" in caplog.text


def test_the_task_pushes_the_message_it_loads(
    company_ta: User,
    recruiter_user: User,
    thread: Channel,
    pushed: list[tuple[Any, dict[str, Any]]],
) -> None:
    message = MessageFactory(channel=thread, author=company_ta, body="Hello")

    assert broadcast_message_task(str(message.pk), "c-1") is True

    assert {user_id for user_id, _ in pushed} == audience_of(thread, company_ta, recruiter_user)
    _, event = pushed[0]
    assert (event["message"]["id"], event["message"]["body"]) == (str(message.pk), "Hello")
    assert event["client_id"] == "c-1"


def test_the_task_ignores_a_deleted_message(pushed: list[tuple[Any, dict[str, Any]]]) -> None:
    assert broadcast_message_task(str(uuid4())) is False
    assert pushed == []


def test_the_channel_layer_cannot_wait_for_ever() -> None:
    # The threads pool of worker-io has no time limits, and requests push inline when the broker
    # is down: the socket timeouts are what end a call to a Redis that does not answer.
    layer = RedisChannelLayer(**base.CHANNEL_LAYERS["default"]["CONFIG"])
    connection = layer.create_pool(0).connection_kwargs

    assert 0 < connection["socket_connect_timeout"] <= 5
    # A websocket consumer waits in BZPOPMIN for `brpop_timeout` seconds: a shorter read timeout
    # would break every idle socket.
    assert layer.brpop_timeout < connection["socket_timeout"] <= 15
