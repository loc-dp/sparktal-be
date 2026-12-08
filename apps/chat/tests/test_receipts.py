# mypy: disable-error-code="no-untyped-def,type-arg"

from datetime import timedelta

import pytest
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.accounts.models import User
from apps.chat.models import Channel, ChannelRead
from apps.chat.tests.factories import MessageFactory

pytestmark = pytest.mark.django_db
CHANNELS = "/api/v1/chat/channels"


def iso(moment):
    """Compare moments, not spellings: the API renders in the project's time zone."""
    return approx_moment(moment)


class approx_moment:
    def __init__(self, moment) -> None:
        self.moment = moment

    def __eq__(self, other: object) -> bool:
        return isinstance(other, str) and parse_datetime(other) == self.moment

    def __repr__(self) -> str:
        return f"<same moment as {self.moment.isoformat()}>"


def test_counterpart_read_at_company_and_recruiter_views(
    client_for, company_ta: User, company_admin: User, recruiter_user: User, thread: Channel
) -> None:
    MessageFactory(channel=thread, author=company_ta, body="Hello")
    now = timezone.now()
    ta_client, recruiter_client = client_for(company_ta), client_for(recruiter_user)

    # Nobody has read yet.
    assert ta_client.get(f"{CHANNELS}/{thread.pk}").json()["counterpart_read_at"] is None
    assert ta_client.get(f"{CHANNELS}/{thread.pk}/messages").json()["counterpart_read_at"] is None

    recruiter_read = now - timedelta(minutes=5)
    ChannelRead.objects.create(channel=thread, user=recruiter_user, last_read_at=recruiter_read)
    # The company viewer sees the recruiter's own read.
    for payload in (
        ta_client.get(f"{CHANNELS}/{thread.pk}").json(),
        ta_client.get(f"{CHANNELS}/{thread.pk}/messages").json(),
        ta_client.get(CHANNELS).json()[0],
    ):
        assert payload["counterpart_read_at"] == iso(recruiter_read)
    # The recruiter sees no company read yet (their own read does not count).
    assert recruiter_client.get(f"{CHANNELS}/{thread.pk}").json()["counterpart_read_at"] is None

    # Two company members read; the recruiter sees the later one.
    ChannelRead.objects.create(
        channel=thread, user=company_ta, last_read_at=now - timedelta(minutes=3)
    )
    latest = now - timedelta(minutes=1)
    ChannelRead.objects.create(channel=thread, user=company_admin, last_read_at=latest)
    for payload in (
        recruiter_client.get(f"{CHANNELS}/{thread.pk}").json(),
        recruiter_client.get(f"{CHANNELS}/{thread.pk}/messages").json(),
        recruiter_client.get(CHANNELS).json()[0],
    ):
        assert payload["counterpart_read_at"] == iso(latest)


def test_counterpart_read_at_is_null_for_staff(
    client_for, staff_user: User, recruiter_user: User, company_ta: User, thread: Channel
) -> None:
    MessageFactory(channel=thread, author=company_ta, body="Hello")
    ChannelRead.objects.create(channel=thread, user=recruiter_user, last_read_at=timezone.now())
    client = client_for(staff_user)
    assert client.get(f"{CHANNELS}/{thread.pk}").json()["counterpart_read_at"] is None
    assert client.get(f"{CHANNELS}/{thread.pk}/messages").json()["counterpart_read_at"] is None
    assert client.get(CHANNELS).json()[0]["counterpart_read_at"] is None


def test_staff_and_other_recruiters_reads_are_not_the_counterpart(
    client_for, staff_user: User, company_ta: User, recruiter_user: User, thread: Channel
) -> None:
    ChannelRead.objects.create(channel=thread, user=staff_user, last_read_at=timezone.now())
    assert (
        client_for(recruiter_user).get(f"{CHANNELS}/{thread.pk}").json()["counterpart_read_at"]
        is None
    )


def test_candidate_discussion_page_carries_the_receipt(
    client_for, company_ta: User, recruiter_user: User, thread: Channel
) -> None:
    read = timezone.now() - timedelta(minutes=2)
    ChannelRead.objects.create(channel=thread, user=recruiter_user, last_read_at=read)
    page = client_for(company_ta).get(f"/api/v1/applications/{thread.application_id}/messages")
    assert page.json()["counterpart_read_at"] == iso(read)
