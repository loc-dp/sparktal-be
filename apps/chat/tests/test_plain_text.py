"""Chat text is stored as it was typed, less the markup, and every reader escapes it for its own
format: a stored text may hold `<`."""

from importlib import import_module
from types import SimpleNamespace
from typing import Any

import pytest
from django.apps import apps as django_apps
from django.db import connection
from django.test import Client

from apps.accounts.models import User
from apps.chat.models import BODY_MAX_LENGTH, Channel, Message, MessageKind
from apps.chat.serializers import sanitise_body
from apps.chat.tests.factories import ChannelFactory, MessageFactory
from apps.companies.models import Company
from apps.jobs.models import Job
from apps.jobs.tests.factories import JobFactory
from apps.notifications.models import Notification
from apps.recruiters.models import RecruiterProfile

CHANNELS = "/api/v1/chat/channels"
HOSTILE = "<img src=x onerror=alert(1)> R&D"


@pytest.mark.parametrize(
    ("typed", "stored"),
    [
        ("R&D", "R&D"),
        ("a < b", "a < b"),
        ("5 > 3", "5 > 3"),
        ("I <3 \"quotes\" & 'more'", "I <3 \"quotes\" & 'more'"),
        ("<b>x</b>", "x"),
        ("<script>alert(1)</script>Hi", "Hi"),
        ("<!-- hidden -->Hi", "Hi"),
        # Entities a person typed are text too, and what they stand for is not parsed as markup.
        ("&lt;b&gt;", "&lt;b&gt;"),
        ("&lt;script&gt;alert(1)&lt;/script&gt;", "&lt;script&gt;alert(1)&lt;/script&gt;"),
        ("&amp;lt;", "&amp;lt;"),
        ("https://x.vn/?a=1&copy=2&lt=3", "https://x.vn/?a=1&copy=2&lt=3"),
        ("a\u00a0b", "a\u00a0b"),
        ("one\ntwo", "one\ntwo"),
        ("  Hi  ", "Hi"),
        ("<b> </b>", ""),
        ("", ""),
    ],
)
def test_the_text_is_kept_as_typed(typed: str, stored: str) -> None:
    assert sanitise_body(typed) == stored


@pytest.fixture
def channel(company: Company, company_ta: User) -> Channel:
    thread: Channel = ChannelFactory(job=JobFactory(company=company, created_by=company_ta))
    return thread


@pytest.mark.django_db
def test_a_message_comes_back_as_typed(client_for: Any, company_ta: User, channel: Channel) -> None:
    client = client_for(company_ta)
    typed = {"body": "R&D <3", "quote_source": "Notes & more", "quote_text": "a < b"}

    sent = client.post(f"{CHANNELS}/{channel.pk}/messages", typed, format="multipart")

    assert sent.status_code == 201
    [read] = client.get(f"{CHANNELS}/{channel.pk}/messages").json()["results"]
    [row] = client.get(CHANNELS).json()
    for message in (sent.json(), read):
        assert {key: message[key] for key in typed} == typed
    assert row["last_message"]["body"] == "R&D <3"


@pytest.mark.django_db
def test_a_message_from_the_candidate_page_comes_back_as_typed(
    client_for: Any, company_ta: User, channel: Channel
) -> None:
    url = f"/api/v1/applications/{channel.application_id}/messages"

    response = client_for(company_ta).post(url, {"body": "R&D <3"}, format="json")

    assert response.status_code == 201
    assert response.json()["body"] == "R&D <3"


@pytest.mark.django_db
def test_the_length_is_that_of_the_typed_text(
    client_for: Any, company_ta: User, channel: Channel
) -> None:
    """Entities took five characters for one, more than the quote's column holds."""
    client = client_for(company_ta)
    full = {"body": "&" * BODY_MAX_LENGTH, "quote_text": "&" * 1000}

    sent = client.post(f"{CHANNELS}/{channel.pk}/messages", full, format="multipart")

    assert sent.status_code == 201
    assert {key: sent.json()[key] for key in full} == full
    over = {"body": "&" * (BODY_MAX_LENGTH + 1)}
    refused = client.post(f"{CHANNELS}/{channel.pk}/messages", over, format="multipart")
    assert refused.status_code == 400


# The readers.


@pytest.mark.django_db
def test_the_notification_holds_the_plain_text(
    client_for: Any,
    company_ta: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
    joined_job: Job,
    django_capture_on_commit_callbacks: Any,
) -> None:
    thread = ChannelFactory(job=joined_job, recruiter=recruiter_profile)

    with django_capture_on_commit_callbacks(execute=True):
        client_for(company_ta).post(
            f"{CHANNELS}/{thread.pk}/messages", {"body": "R&D <3"}, format="multipart"
        )

    told = Notification.objects.get(user=recruiter_user, kind="new_message")
    assert told.payload["excerpt"] == "R&D <3"


@pytest.mark.django_db
def test_the_admin_escapes_it() -> None:
    message = MessageFactory(body=HOSTILE)
    User.objects.create_superuser(email="admin@sparktal.vn", password="pass-1234-word")
    client = Client()
    client.login(email="admin@sparktal.vn", password="pass-1234-word")

    page = client.get(f"/admin/chat/channel/{message.channel_id}/change/").content.decode()

    assert "&lt;img src=x onerror=alert(1)&gt; R&amp;D" in page
    assert "<img src=x" not in page


@pytest.mark.django_db
def test_the_browsable_api_escapes_it(client_for: Any, company_ta: User, channel: Channel) -> None:
    MessageFactory(channel=channel, body=HOSTILE)

    response = client_for(company_ta).get(
        f"{CHANNELS}/{channel.pk}/messages", headers={"accept": "text/html"}
    )

    assert response.headers["content-type"].startswith("text/html")
    assert "&lt;img src=x onerror=alert(1)&gt;" in response.content.decode()
    assert "<img src=x" not in response.content.decode()


# The rows from before.


MIGRATION = "apps.chat.migrations.0007_plain_text_messages"


def _migrate() -> None:
    step = import_module(MIGRATION).entities_to_text
    step(django_apps, SimpleNamespace(connection=connection))


def _stored(message: Message) -> tuple[str, str, str]:
    message.refresh_from_db()
    return message.body, message.quote_source, message.quote_text


@pytest.mark.django_db
def test_the_migration_turns_the_entities_of_old_rows_back(channel: Channel) -> None:
    old = MessageFactory(
        channel=channel,
        body="R&amp;D &lt;3 a&nbsp;b",
        quote_source="Notes &amp; more",
        quote_text="5 &gt; 3",
    )
    # What the person typed was `&lt;`: one step back, not two.
    twice = MessageFactory(channel=channel, body="&amp;lt; &amp;amp; &amp;copy;")
    quote_only = MessageFactory(channel=channel, body="Hi", quote_text="Q&amp;A")
    plain = MessageFactory(channel=channel, body="Hi")
    # Never went through the clean-up: these are the words of the server, or of the demo data.
    system = MessageFactory(channel=channel, author=None, kind=MessageKind.SYSTEM, body="&amp;")
    seeded = MessageFactory(channel=channel, body="R&D &copy; x")
    before = Channel.objects.values_list("last_message_at", flat=True).get(pk=channel.pk)

    _migrate()

    assert _stored(old) == ("R&D <3 a\u00a0b", "Notes & more", "5 > 3")
    assert _stored(twice) == ("&lt; &amp; &copy;", "", "")
    assert _stored(quote_only) == ("Hi", "", "Q&A")
    assert _stored(plain) == ("Hi", "", "")
    assert _stored(system) == ("&amp;", "", "")
    assert _stored(seeded) == ("R&D &copy; x", "", "")
    channel.refresh_from_db()
    assert channel.last_message_at == before


@pytest.mark.django_db
def test_the_migration_goes_through_every_batch(
    channel: Channel, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(import_module(MIGRATION), "BATCH", 2)
    for number in range(5):
        MessageFactory(channel=channel, body=f"{number} &amp;")
    MessageFactory.create_batch(3, channel=channel)

    _migrate()

    bodies = Message.objects.filter(channel=channel).values_list("body", flat=True)
    assert {body for body in bodies if "&" in body} == {f"{number} &" for number in range(5)}
