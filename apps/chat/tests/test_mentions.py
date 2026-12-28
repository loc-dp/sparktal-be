# mypy: disable-error-code="no-untyped-def,type-arg"

from typing import Any, cast

import pytest

from apps.accounts.models import User
from apps.candidates.models import Application
from apps.chat.models import Channel, Message
from apps.core.testing.errors import plain_errors
from apps.notifications.models import Notification

pytestmark = pytest.mark.django_db
CHANNELS = "/api/v1/chat/channels"


def post(client, channel: Channel, body: str = "Hi", mentions: list[User] | None = None):
    data: dict[str, Any] = {"body": body}
    if mentions is not None:
        data["mentions"] = [str(user.pk) for user in mentions]
    return client.post(f"{CHANNELS}/{channel.pk}/messages", data, format="multipart")


def kinds(user: User) -> list[str]:
    return sorted(Notification.objects.filter(user=user).values_list("kind", flat=True))


def test_mention_validation(
    client_for,
    company_ta: User,
    company_admin: User,
    company_hm: User,
    thread: Channel,
    other_company_admin: User,
) -> None:
    client = client_for(company_ta)

    # company_hm is a company member but has no viewer row on the job; other_company_admin is
    # from another company.
    for stranger in (company_hm, other_company_admin):
        response = post(client, thread, "@x", mentions=[stranger])
        assert response.status_code == 400
        assert plain_errors(response.json()) == {
            "mentions": ["You can only mention people who can see this job."]
        }
    # One bad id in the list fails the whole message; nothing is stored.
    assert post(client, thread, "@x", mentions=[company_admin, company_hm]).status_code == 400
    assert Message.objects.filter(channel=thread).count() == 0
    # A malformed id is a 400 too.
    bad = client.post(
        f"{CHANNELS}/{thread.pk}/messages",
        {"body": "x", "mentions": ["not-a-uuid"]},
        format="multipart",
    )
    assert bad.status_code == 400

    ok = post(client, thread, "@admin", mentions=[company_admin])
    assert ok.status_code == 201
    stored = Message.objects.get(pk=ok.json()["id"])
    assert list(stored.mentions.all()) == [company_admin]


def test_mentionable_excludes_self_and_staff(
    client_for,
    company_ta: User,
    company_admin: User,
    company_hm: User,
    staff_user: User,
    recruiter_user: User,
    thread: Channel,
) -> None:
    # Ops has posted here, and still never shows up as a mention target.
    post(client_for(staff_user), thread, "Ops here")
    url = f"{CHANNELS}/{thread.pk}/mentionable"

    rows = client_for(company_ta).get(url).json()
    assert [row["id"] for row in rows] == [str(company_admin.pk)]
    assert set(rows[0]) == {"id", "full_name", "role"}
    assert rows[0]["role"] == company_admin.membership.role

    # The admin sees the creator, not themselves.
    rows = client_for(company_admin).get(url).json()
    assert [row["id"] for row in rows] == [str(company_ta.pk)]
    # Staff get the company list.
    assert {row["id"] for row in client_for(staff_user).get(url).json()} == {
        str(company_ta.pk),
        str(company_admin.pk),
    }
    # A recruiter and a stranger get 404.
    assert client_for(recruiter_user).get(url).status_code == 404
    assert client_for(company_hm).get(url).status_code == 404


def test_recruiter_mentions_ignored(
    client_for,
    company_ta: User,
    recruiter_user: User,
    other_company_admin: User,
    thread: Channel,
    django_capture_on_commit_callbacks: Any,
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        response = post(client_for(recruiter_user), thread, "hey", mentions=[company_ta])
    assert response.status_code == 201
    assert Message.objects.get(pk=response.json()["id"]).mentions.count() == 0
    assert kinds(company_ta) == ["new_message"]  # told of the message, not mentioned
    # Even an id nobody could mention is no error for a recruiter.
    again = post(client_for(recruiter_user), thread, "hey", mentions=[other_company_admin])
    assert again.status_code == 201


def test_new_message_collapses_and_mention_notifies(
    client_for,
    company_ta: User,
    company_admin: User,
    recruiter_user: User,
    thread: Channel,
    django_capture_on_commit_callbacks: Any,
) -> None:
    recruiter_client, ta_client = client_for(recruiter_user), client_for(company_ta)

    with django_capture_on_commit_callbacks(execute=True):
        post(recruiter_client, thread, "First")
        post(recruiter_client, thread, "Second")
    # One collapsed row per company reader, counting both messages, and none for the author.
    for member in (company_ta, company_admin):
        row = Notification.objects.get(user=member, kind="new_message")
        assert row.dedupe_key == f"message:{thread.pk}"
        assert row.payload["count"] == 2
        assert row.payload["excerpt"] == "Second"
        assert row.payload["channel_id"] == str(thread.pk)
        assert row.payload["application_id"] == str(thread.application_id)
        assert row.payload["job"]["id"] == str(thread.job_id)
        assert (
            row.payload["candidate_name"]
            == cast(Application, thread.application).candidate.full_name
        )
    assert kinds(recruiter_user) == []

    # A reply from the company goes to the recruiter only; a mention goes to the colleague.
    with django_capture_on_commit_callbacks(execute=True):
        sent = post(ta_client, thread, "Please look, @admin", mentions=[company_admin])
    message_id = sent.json()["id"]
    assert kinds(recruiter_user) == ["new_message"]
    assert "recruiter_nickname" not in Notification.objects.get(user=recruiter_user).payload
    mention = Notification.objects.get(user=company_admin, kind="mention")
    assert mention.dedupe_key == f"mention:{message_id}:{company_admin.pk}"
    assert mention.payload["excerpt"] == "Please look, @admin"
    assert mention.payload["channel_id"] == str(thread.pk)
    assert kinds(company_ta) == ["new_message"]  # the earlier recruiter messages only

    # Mentioning yourself tells nobody.
    with django_capture_on_commit_callbacks(execute=True):
        post(ta_client, thread, "note to self", mentions=[company_ta])
    assert not Notification.objects.filter(user=company_ta, kind="mention").exists()


def test_a_read_new_message_row_starts_a_fresh_one(
    client_for,
    company_ta: User,
    recruiter_user: User,
    thread: Channel,
    django_capture_on_commit_callbacks: Any,
) -> None:
    client = client_for(recruiter_user)
    with django_capture_on_commit_callbacks(execute=True):
        post(client, thread, "One")
    Notification.objects.filter(user=company_ta).update(read_at="2026-12-08T00:00:00Z")
    with django_capture_on_commit_callbacks(execute=True):
        post(client, thread, "Two")
    assert Notification.objects.filter(user=company_ta, kind="new_message").count() == 2


def test_staff_post_notifies_both_sides_never_staff(
    client_for,
    staff_user: User,
    company_ta: User,
    recruiter_user: User,
    thread: Channel,
    django_capture_on_commit_callbacks: Any,
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        post(client_for(staff_user), thread, "From ops")
    assert kinds(company_ta) == ["new_message"]
    assert kinds(recruiter_user) == ["new_message"]
    assert kinds(staff_user) == []


def test_system_lines_notify_nobody(
    company_ta: User,
    recruiter_user: User,
    thread: Channel,
    django_capture_on_commit_callbacks: Any,
) -> None:
    from apps.hiring.discussion import post_system_message

    with django_capture_on_commit_callbacks(execute=True):
        post_system_message(thread.application, "Interview booked")
    assert Notification.objects.count() == 0


def test_mentions_on_the_candidate_discussion_endpoint(
    client_for,
    company_ta: User,
    company_admin: User,
    company_hm: User,
    recruiter_user: User,
    thread: Channel,
    django_capture_on_commit_callbacks: Any,
) -> None:
    url = f"/api/v1/applications/{thread.application_id}/messages"
    client = client_for(company_ta)

    refused = client.post(url, {"body": "x", "mentions": [str(company_hm.pk)]}, format="json")
    assert refused.status_code == 400
    assert plain_errors(refused.json()) == {
        "mentions": ["You can only mention people who can see this job."]
    }

    with django_capture_on_commit_callbacks(execute=True):
        ok = client.post(url, {"body": "ping", "mentions": [str(company_admin.pk)]}, format="json")
    assert ok.status_code == 201
    assert kinds(company_admin) == ["mention"]
    assert kinds(recruiter_user) == ["new_message"]

    # A recruiter's mentions are ignored here too.
    with django_capture_on_commit_callbacks(execute=True):
        again = client_for(recruiter_user).post(
            url, {"body": "psst", "mentions": [str(company_admin.pk)]}, format="json"
        )
    assert again.status_code == 201
    assert Message.objects.get(pk=again.json()["id"]).mentions.count() == 0
    assert kinds(company_admin) == ["mention", "new_message"]


def test_a_socket_outage_still_saves_and_notifies(
    client_for,
    company_ta: User,
    recruiter_user: User,
    thread: Channel,
    django_capture_on_commit_callbacks: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The broadcast runs after commit; a dead channel layer must not 500 the saved message nor
    skip the notification callbacks queued after it."""
    from apps.chat import api as chat_api

    def down(message: Message) -> None:
        raise ConnectionError("channel layer down")

    monkeypatch.setattr(chat_api, "broadcast_message", down)
    with django_capture_on_commit_callbacks(execute=True):
        response = post(client_for(recruiter_user), thread, "Still here")
    assert response.status_code == 201
    assert kinds(company_ta) == ["new_message"]


def test_a_socket_outage_in_the_candidate_thread_still_notifies(
    company_ta: User,
    recruiter_user: User,
    thread: Channel,
    django_capture_on_commit_callbacks: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.hiring import discussion

    def down(message: Message) -> None:
        raise ConnectionError("channel layer down")

    monkeypatch.setattr(discussion, "broadcast_message", down)
    application = cast(Application, thread.application)
    with django_capture_on_commit_callbacks(execute=True):
        discussion.post_message(application, author=recruiter_user, body="Ping")
    assert kinds(company_ta) == ["new_message"]
