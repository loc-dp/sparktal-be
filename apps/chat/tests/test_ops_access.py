# mypy: disable-error-code="no-untyped-def,type-arg"

from typing import Any

import pytest

from apps.accounts.models import User, UserKind
from apps.accounts.tests.factories import UserFactory
from apps.chat.access import (
    can_access_channel,
    can_post_to_channel,
    channel_audience,
    channels_listed_for,
)
from apps.chat.models import Channel, MessageKind
from apps.chat.tests.factories import ChannelFactory, GeneralChannelFactory, MessageFactory
from apps.jobs.tests.factories import JobFactory

pytestmark = pytest.mark.django_db
CHANNELS = "/api/v1/chat/channels"
JOINED = "Sparktal Ops joined"


def test_staff_lists_and_reads_all_channels(
    client_for, staff_user: User, thread: Channel, company_ta: User, other_company_admin: User
) -> None:
    quiet = ChannelFactory(job=JobFactory(company=other_company_admin.membership.company))
    MessageFactory(channel=thread, author=company_ta, body="Hello there")
    foreign = ChannelFactory(job=JobFactory(company=other_company_admin.membership.company))
    MessageFactory(channel=foreign, author=other_company_admin, body="Other company")
    client = client_for(staff_user)

    listed = client.get(CHANNELS).json()
    # Only threads somebody wrote in, across every company.
    assert {row["id"] for row in listed} == {str(thread.pk), str(foreign.pk)}
    assert str(quiet.pk) not in {row["id"] for row in listed}

    assert client.get(f"{CHANNELS}/{thread.pk}").status_code == 200
    # A quiet thread still opens by id.
    assert client.get(f"{CHANNELS}/{quiet.pk}").status_code == 200
    page = client.get(f"{CHANNELS}/{thread.pk}/messages").json()
    assert [m["body"] for m in page["results"]] == ["Hello there"]
    assert client.post(f"{CHANNELS}/{thread.pk}/read", {}, format="json").status_code == 200


def test_staff_access_rules_and_retired_threads(staff_user: User, thread: Channel) -> None:
    assert can_access_channel(staff_user, thread)
    assert can_post_to_channel(staff_user, thread)
    general = GeneralChannelFactory()
    assert not can_access_channel(staff_user, general)
    assert list(channels_listed_for(staff_user)) == []  # no user message yet
    # A staff-kind account without the staff flag gets nothing.
    pretender = UserFactory(kind=UserKind.STAFF, is_staff=False)
    assert not can_access_channel(pretender, thread)


def test_first_staff_post_adds_join_line_once(
    client_for, staff_user: User, thread: Channel
) -> None:
    client = client_for(staff_user)
    first = client.post(f"{CHANNELS}/{thread.pk}/messages", {"body": "Hi both"}, format="multipart")
    assert first.status_code == 201
    second = client.post(
        f"{CHANNELS}/{thread.pk}/messages", {"body": "Me again"}, format="multipart"
    )
    assert second.status_code == 201

    rows = list(thread.messages.order_by("created_at", "id"))
    assert [(m.kind, m.body) for m in rows] == [
        (MessageKind.SYSTEM, JOINED),
        (MessageKind.USER, "Hi both"),
        (MessageKind.USER, "Me again"),
    ]
    assert rows[0].author is None

    # A second ops account joins too: it is its own arrival only if nobody from ops wrote yet.
    other = UserFactory(kind=UserKind.STAFF, is_staff=True)
    client_for(other).post(
        f"{CHANNELS}/{thread.pk}/messages", {"body": "Hello"}, format="multipart"
    )
    assert thread.messages.filter(body=JOINED).count() == 1


def test_a_failed_first_staff_post_takes_the_join_line_back(
    client_for, staff_user: User, thread: Channel, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = thread.last_message_at
    lines: list[int] = []

    def fail(channel: Channel, **kwargs: Any) -> None:
        lines.append(channel.messages.filter(body=JOINED).count())
        raise RuntimeError("boom")

    client = client_for(staff_user)
    url = f"{CHANNELS}/{thread.pk}/messages"
    with monkeypatch.context() as patch:
        patch.setattr("apps.chat.serializers.post_message", fail)
        with pytest.raises(RuntimeError, match="boom"):
            client.post(url, {"body": "Hi both"}, format="multipart")

    assert lines == [1]  # it was written, and went with the message
    assert not thread.messages.exists()
    thread.refresh_from_db()
    assert thread.last_message_at == before

    # Ops has still not arrived, so the next post says so.
    assert client.post(url, {"body": "Hi both"}, format="multipart").status_code == 201
    assert thread.messages.filter(body=JOINED).count() == 1


def test_company_and_recruiter_messages_never_add_join_line(
    client_for, company_ta: User, recruiter_user: User, thread: Channel
) -> None:
    for user in (company_ta, recruiter_user):
        client_for(user).post(
            f"{CHANNELS}/{thread.pk}/messages", {"body": "Hi"}, format="multipart"
        )
    assert not thread.messages.filter(kind=MessageKind.SYSTEM, body=JOINED).exists()


def test_staff_author_shown_as_sparktal_ops(
    client_for, staff_user: User, company_ta: User, recruiter_user: User, thread: Channel
) -> None:
    post = client_for(staff_user).post(
        f"{CHANNELS}/{thread.pk}/messages", {"body": "Ops here"}, format="multipart"
    )
    assert post.json()["author_name"] == "Sparktal Ops"
    for viewer in (recruiter_user, company_ta):
        client = client_for(viewer)
        page = client.get(f"{CHANNELS}/{thread.pk}/messages").json()
        ops = next(m for m in page["results"] if m["body"] == "Ops here")
        assert ops["author_name"] == "Sparktal Ops"
        assert "Hoang" not in str(page)
        row = client.get(CHANNELS).json()[0]
        assert row["last_message"]["author_name"] == "Sparktal Ops"
        assert "Hoang" not in str(row)


def test_audience_includes_staff_who_have_posted(
    staff_user: User, company_ta: User, recruiter_user: User, thread: Channel
) -> None:
    before = {user.pk for user in channel_audience(thread)}
    assert staff_user.pk not in before
    assert recruiter_user.pk in before
    MessageFactory(channel=thread, author=staff_user, body="Joined")
    after = {user.pk for user in channel_audience(thread)}
    assert staff_user.pk in after

    quiet_staff = UserFactory(kind=UserKind.STAFF, is_staff=True)
    assert quiet_staff.pk not in after


def test_staff_post_reaches_company_and_recruiter_sockets(
    client_for,
    staff_user: User,
    thread: Channel,
    django_capture_on_commit_callbacks: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, str]] = []
    import apps.chat.events as events

    monkeypatch.setattr(
        events, "push_to_user", lambda user, payload: sent.append((user.email, payload["type"]))
    )
    with django_capture_on_commit_callbacks(execute=True):
        client_for(staff_user).post(
            f"{CHANNELS}/{thread.pk}/messages", {"body": "Hi"}, format="multipart"
        )
    emails = {email for email, _ in sent}
    assert staff_user.email in emails
    assert thread.recruiter.user.email in emails
