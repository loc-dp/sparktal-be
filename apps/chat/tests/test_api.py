# mypy: disable-error-code="no-untyped-def,type-arg"

from datetime import timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from django.core.files.base import ContentFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory
from apps.chat.models import Channel, ChannelRead, Message, MessageKind
from apps.chat.serializers import (
    ChannelCompanySerializer,
    ChannelJobSerializer,
    ChannelLastMessageSerializer,
    ChannelRecruiterSerializer,
)
from apps.chat.tests.factories import ChannelFactory, GeneralChannelFactory, MessageFactory
from apps.companies.models import Company
from apps.core.testing.pdf import make_pdf
from apps.jobs.models import JobAssignment
from apps.jobs.tests.factories import JobAssignmentFactory, JobFactory
from apps.recruiters.models import RecruiterProfile, RecruiterStatus
from apps.recruiters.tests.factories import RecruiterProfileFactory

pytestmark = pytest.mark.django_db
CHANNELS = "/api/v1/chat/channels"
UNREAD = "/api/v1/chat/unread-count"


def pdf_upload(name: str = "CV_Mai_Gia_Bao.pdf") -> ContentFile:
    return ContentFile(make_pdf("CV"), name=name)


def test_channel_list_shows_nickname_preview_and_unread(
    client_for,
    company: Company,
    company_ta: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    channel = ChannelFactory(
        job=JobFactory(company=company, created_by=company_ta, title="Senior Backend Engineer"),
        recruiter=recruiter_profile,
    )
    MessageFactory(
        channel=channel,
        author=recruiter_profile.user,
        body="Sharing a new profile",
    )
    body = client_for(company_ta).get(CHANNELS).json()
    assert body[0]["recruiter"]["nickname"] == recruiter_profile.nickname
    assert body[0]["unread_count"] == 1
    assert body[0]["last_message"]["body"] == "Sharing a new profile"
    assert recruiter_profile.user.email not in str(body)
    # The schema describes these dicts with serializers that never run: the keys must agree.
    assert set(body[0]["job"]) == set(ChannelJobSerializer().fields)
    assert set(body[0]["company"]) == set(ChannelCompanySerializer().fields)
    assert set(body[0]["recruiter"]) == set(ChannelRecruiterSerializer().fields)
    assert set(body[0]["last_message"]) == set(ChannelLastMessageSerializer().fields)


def test_hiring_manager_sees_only_their_teams_job_channels(
    client_for, company: Company, company_hm: User
) -> None:
    ours = ChannelFactory(job=JobFactory(company=company, team=company_hm.membership.team))
    other = ChannelFactory(job=JobFactory(company=company))
    MessageFactory(channel=ours)
    MessageFactory(channel=other)
    body = client_for(company_hm).get(CHANNELS).json()
    assert [row["id"] for row in body] == [str(ours.id)]


def test_recruiter_sees_only_their_channels(
    client_for,
    company: Company,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    mine = ChannelFactory(job=JobFactory(company=company), recruiter=recruiter_profile)
    other = ChannelFactory(job=JobFactory(company=company))
    MessageFactory(channel=mine)
    MessageFactory(channel=other)
    body = client_for(recruiter_user).get(CHANNELS).json()
    assert [row["id"] for row in body] == [str(mine.id)]
    assert body[0]["company"]["name"] == company.name


def test_messages_page_backwards_oldest_first(
    client_for, company_ta: User, company: Company
) -> None:
    channel = ChannelFactory(job=JobFactory(company=company, created_by=company_ta))
    made = [MessageFactory(channel=channel, body=f"m{i}") for i in range(8)]
    page = client_for(company_ta).get(f"{CHANNELS}/{channel.id}/messages?limit=3").json()
    assert [row["body"] for row in page["results"]] == ["m5", "m6", "m7"]
    older = (
        client_for(company_ta)
        .get(
            f"{CHANNELS}/{channel.id}/messages",
            {"limit": 3, "before": made[5].created_at.isoformat()},
        )
        .json()
    )
    assert [row["body"] for row in older["results"]] == ["m2", "m3", "m4"]


def test_message_limit_is_capped(client_for, company_ta: User, company: Company) -> None:
    channel = ChannelFactory(job=JobFactory(company=company, created_by=company_ta))
    response = client_for(company_ta).get(f"{CHANNELS}/{channel.id}/messages?limit=500")
    assert response.status_code == 400


def test_foreign_channel_is_hidden(client_for, other_company_admin: User, company: Company) -> None:
    channel = ChannelFactory(job=JobFactory(company=company))
    assert (
        client_for(other_company_admin).get(f"{CHANNELS}/{channel.id}/messages").status_code == 404
    )


def test_posting_text_sanitises_html_and_sets_author(
    client_for, company_ta: User, company: Company
) -> None:
    channel = ChannelFactory(job=JobFactory(company=company, created_by=company_ta))
    response = client_for(company_ta).post(
        f"{CHANNELS}/{channel.id}/messages",
        {"body": "<script>alert(1)</script>Call me <b>today</b>"},
        format="multipart",
    )
    assert response.status_code == 201
    assert response.json()["body"] == "Call me today"
    assert response.json()["author_name"] == company_ta.full_name


def test_message_needs_body_or_attachment(client_for, company_ta: User, company: Company) -> None:
    channel = ChannelFactory(job=JobFactory(company=company, created_by=company_ta))
    response = client_for(company_ta).post(
        f"{CHANNELS}/{channel.id}/messages", {"body": "   "}, format="multipart"
    )
    assert response.status_code == 400


def test_attachment_and_quote_are_serialized(
    client_for, company_ta: User, company: Company
) -> None:
    channel = ChannelFactory(job=JobFactory(company=company, created_by=company_ta))
    response = client_for(company_ta).post(
        f"{CHANNELS}/{channel.id}/messages",
        {
            "body": "See CV",
            "attachment": pdf_upload(),
            "quote_source": "Candidate note",
            "quote_text": "Strong Kafka experience",
        },
        format="multipart",
    )
    assert response.status_code == 201
    assert response.json()["attachment_name"] == "CV_Mai_Gia_Bao.pdf"
    assert response.json()["quote_source"] == "Candidate note"


def test_recruiter_author_is_nickname_only(
    client_for,
    company: Company,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    channel = ChannelFactory(job=JobFactory(company=company), recruiter=recruiter_profile)
    response = client_for(recruiter_user).post(
        f"{CHANNELS}/{channel.id}/messages", {"body": "On it."}, format="multipart"
    )
    assert response.json()["author_name"] == recruiter_profile.nickname
    assert recruiter_user.email not in response.content.decode()


def test_marking_read_clears_unread_and_never_moves_backwards(
    client_for, company: Company, company_ta: User, recruiter_profile: RecruiterProfile
) -> None:
    channel = ChannelFactory(
        job=JobFactory(company=company, created_by=company_ta), recruiter=recruiter_profile
    )
    MessageFactory(channel=channel, author=recruiter_profile.user)
    client = client_for(company_ta)
    response = client.post(f"{CHANNELS}/{channel.id}/read", {}, format="json")
    assert response.json()["unread_count"] == 0
    marker = ChannelRead.objects.get(channel=channel, user=company_ta)
    stale = (marker.last_read_at - timedelta(hours=1)).isoformat()
    client.post(
        f"{CHANNELS}/{channel.id}/read",
        {"last_read_at": stale},
        format="json",
    )
    marker.refresh_from_db()
    assert marker.last_read_at > timezone.now() - timedelta(minutes=1)


def test_attachment_download_is_authorized_and_streamed(
    client_for, company_ta: User, other_company_admin: User, company: Company
) -> None:
    message = MessageFactory(
        channel=ChannelFactory(job=JobFactory(company=company, created_by=company_ta)),
        body="",
        attachment=pdf_upload(),
        attachment_name="CV_Mai_Gia_Bao.pdf",
        attachment_size=120,
    )
    url = f"/api/v1/chat/messages/{message.id}/attachment"
    response = client_for(company_ta).get(url)
    assert response.status_code == 200
    assert response["Content-Disposition"].startswith("attachment;")
    assert b"".join(response.streaming_content).startswith(b"%PDF-")
    assert client_for(other_company_admin).get(url).status_code == 404


def test_an_attachment_whose_blob_is_gone_is_404(
    client_for, company_ta: User, company: Company
) -> None:
    message = MessageFactory(
        channel=ChannelFactory(job=JobFactory(company=company, created_by=company_ta)),
        body="",
        attachment=pdf_upload(),
        attachment_name="CV.pdf",
        attachment_size=120,
    )
    url = f"/api/v1/chat/messages/{message.id}/attachment"
    assert client_for(company_ta).get(url).status_code == 200
    message.attachment.storage.delete(message.attachment.name)
    assert client_for(company_ta).get(url).status_code == 404


def test_system_message_has_no_author(client_for, company_ta: User, company: Company) -> None:
    channel = ChannelFactory(job=JobFactory(company=company, created_by=company_ta))
    MessageFactory(channel=channel, author=None, kind=MessageKind.SYSTEM, body="submitted")
    row = client_for(company_ta).get(f"{CHANNELS}/{channel.id}/messages").json()["results"][0]
    assert row["author_id"] is None
    assert row["author_name"] == "System"


def test_foreign_post_creates_nothing(
    client_for, other_company_admin: User, company: Company
) -> None:
    channel = ChannelFactory(job=JobFactory(company=company))
    response = client_for(other_company_admin).post(
        f"{CHANNELS}/{channel.id}/messages", {"body": "hi"}, format="multipart"
    )
    assert response.status_code == 404
    assert Message.objects.count() == 0


# --- The general thread of (job, headhunter) is retired: old rows stay, nobody reaches them.


def test_general_channel_is_404_everywhere(
    client_for,
    company: Company,
    company_admin: User,
    company_hm: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    """The company admin, a member of the job's team and the headhunter who holds the job."""
    job = JobFactory(company=company, team=company_hm.membership.team)
    general = GeneralChannelFactory(job=job, recruiter=recruiter_profile)
    attachment = MessageFactory(
        channel=general,
        author=recruiter_user,
        body="",
        attachment=pdf_upload(),
        attachment_name="CV.pdf",
        attachment_size=120,
    )
    thread = ChannelFactory(job=job, recruiter=recruiter_profile)
    MessageFactory(channel=thread)
    written = Message.objects.count()
    for user in (company_admin, company_hm, recruiter_user):
        client = client_for(user)
        listed = client.get(CHANNELS)
        assert [row["id"] for row in listed.json()] == [str(thread.id)], user
        assert str(general.id) not in listed.content.decode(), user
        assert client.get(f"{CHANNELS}/{general.id}").status_code == 404
        assert client.get(f"{CHANNELS}/{general.id}/messages").status_code == 404
        posted = client.post(
            f"{CHANNELS}/{general.id}/messages", {"body": "hi"}, format="multipart"
        )
        assert posted.status_code == 404, user
        assert client.post(f"{CHANNELS}/{general.id}/read", {}, format="json").status_code == 404
        assert client.get(f"/api/v1/chat/messages/{attachment.id}/attachment").status_code == 404
    assert Message.objects.count() == written
    assert not ChannelRead.objects.filter(channel=general).exists()


def test_channel_payload_has_no_kind_or_can_post(
    client_for,
    company: Company,
    company_ta: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    application, thread = _candidate_thread(job, recruiter_profile)
    MessageFactory(channel=thread)
    for user in (company_ta, recruiter_user):
        rows = client_for(user).get(CHANNELS).json()
        assert [row["id"] for row in rows] == [str(thread.id)]
        assert set(rows[0]) == {
            "id",
            "application",
            "job",
            "company",
            "recruiter",
            "unread_count",
            "counterpart_read_at",
            "last_message_at",
            "last_message",
        }
        assert rows[0]["application"] == {
            "id": str(application.id),
            "candidate_name": "Lê Thu Trang",
        }


# --- One thread per submitted candidate.


def _candidate_thread(job: Any, recruiter: RecruiterProfile, name: str = "Lê Thu Trang") -> Any:
    """The thread the submission signal opens: `(application, channel)`."""
    application = ApplicationFactory(
        job=job, candidate=CandidateFactory(owner=recruiter, full_name=name)
    )
    return application, Channel.objects.get(application=application)


def test_other_recruiters_candidate_thread_is_404(
    client_for, company: Company, recruiter_user: User, recruiter_profile: RecruiterProfile
) -> None:
    job = JobFactory(company=company)
    JobAssignmentFactory(job=job, recruiter=recruiter_profile)
    _, mine = _candidate_thread(job, recruiter_profile, "Phạm Minh Quân")
    rival = JobAssignmentFactory(job=job).recruiter
    _, theirs = _candidate_thread(job, rival)
    MessageFactory(channel=mine)
    message = MessageFactory(
        channel=theirs,
        body="",
        attachment=pdf_upload(),
        attachment_name="CV.pdf",
        attachment_size=120,
    )
    client = client_for(recruiter_user)
    assert [row["id"] for row in client.get(CHANNELS).json()] == [str(mine.id)]
    assert client.get(f"{CHANNELS}/{theirs.id}").status_code == 404
    assert client.get(f"{CHANNELS}/{theirs.id}/messages").status_code == 404
    posted = client.post(f"{CHANNELS}/{theirs.id}/messages", {"body": "hi"}, format="multipart")
    assert posted.status_code == 404
    assert client.post(f"{CHANNELS}/{theirs.id}/read").status_code == 404
    assert client.get(f"/api/v1/chat/messages/{message.id}/attachment").status_code == 404
    assert not Message.objects.filter(channel=theirs, author=recruiter_user).exists()


def test_candidate_thread_of_a_removed_recruiter_still_accepts_messages(
    client_for, company: Company, recruiter_user: User, recruiter_profile: RecruiterProfile
) -> None:
    job = JobFactory(company=company)
    JobAssignmentFactory(job=job, recruiter=recruiter_profile)
    _, thread = _candidate_thread(job, recruiter_profile)
    MessageFactory(channel=thread)
    JobAssignment.objects.filter(job=job, recruiter=recruiter_profile).update(
        left_at=timezone.now()
    )
    client = client_for(recruiter_user)
    assert [row["id"] for row in client.get(CHANNELS).json()] == [str(thread.id)]
    posted = client.post(f"{CHANNELS}/{thread.id}/messages", {"body": "hi"}, format="multipart")
    assert posted.status_code == 201
    assert Message.objects.filter(channel=thread, author=recruiter_user, body="hi").exists()
    assert client.post(f"{CHANNELS}/{thread.id}/read", {}, format="json").status_code == 200


def test_message_in_candidate_thread_is_tagged(
    client_for, company: Company, company_ta: User, recruiter_profile: RecruiterProfile
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    application, thread = _candidate_thread(job, recruiter_profile)
    response = client_for(company_ta).post(
        f"{CHANNELS}/{thread.id}/messages", {"body": "Can he start in May?"}, format="multipart"
    )
    assert response.status_code == 201
    assert response.json()["application"]["id"] == str(application.id)
    assert Message.objects.get(pk=response.json()["id"]).application == application


def test_unread_counts_are_per_thread(
    client_for, company: Company, company_ta: User, recruiter_profile: RecruiterProfile
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    _, first = _candidate_thread(job, recruiter_profile, "Lê Thu Trang")
    _, second = _candidate_thread(job, recruiter_profile, "Phạm Minh Quân")
    for thread in (first, second):
        MessageFactory(channel=thread, author=recruiter_profile.user)
    client = client_for(company_ta)
    unread = {row["id"]: row["unread_count"] for row in client.get(CHANNELS).json()}
    assert unread[str(first.id)] == unread[str(second.id)] == 1  # the text, not the submission line
    client.post(f"{CHANNELS}/{first.id}/read", {}, format="json")
    unread = {row["id"]: row["unread_count"] for row in client.get(CHANNELS).json()}
    assert unread[str(first.id)] == 0
    assert unread[str(second.id)] == 1


def test_discussion_is_the_candidate_thread(
    client_for,
    company: Company,
    company_ta: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    JobAssignmentFactory(job=job, recruiter=recruiter_profile)
    application, thread = _candidate_thread(job, recruiter_profile)
    discussion = f"/api/v1/applications/{application.id}/messages"
    company_side, recruiter_side = client_for(company_ta), client_for(recruiter_user)

    assert (
        company_side.post(discussion, {"body": "From discussion"}, format="json").status_code == 201
    )
    chat = company_side.get(f"{CHANNELS}/{thread.id}/messages").json()["results"]
    assert "From discussion" in [row["body"] for row in chat]

    posted = recruiter_side.post(
        f"{CHANNELS}/{thread.id}/messages", {"body": "From chat"}, format="multipart"
    )
    assert posted.status_code == 201
    page = company_side.get(discussion).json()
    assert page["channel_id"] == str(thread.id)
    assert page["has_more"] is False
    assert [row["body"] for row in page["results"]][-2:] == ["From discussion", "From chat"]


def test_discussion_makes_the_thread_on_first_use(
    client_for, company: Company, company_ta: User, recruiter_profile: RecruiterProfile
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    application, thread = _candidate_thread(job, recruiter_profile)
    thread.delete()
    page = client_for(company_ta).get(f"/api/v1/applications/{application.id}/messages").json()
    assert page["channel_id"] == str(Channel.objects.get(application=application).id)
    assert page["results"] == []


def test_channel_list_costs_the_same_however_many_threads(
    client_for,
    company: Company,
    company_ta: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    """The newest message comes in bulk, so a longer list is not a slower one."""

    def thread_on_a_new_job(title: str) -> None:
        job = JobFactory(company=company, created_by=company_ta, title=title)
        JobAssignmentFactory(job=job, recruiter=recruiter_profile)
        _, thread = _candidate_thread(job, recruiter_profile)
        MessageFactory(channel=thread, author=recruiter_user)

    thread_on_a_new_job("Job 1")
    clients = {"headhunter": client_for(recruiter_user), "company": client_for(company_ta)}

    def cost(client: Any) -> int:
        with CaptureQueriesContext(connection) as captured:
            assert client.get(CHANNELS).status_code == 200
        return len(captured)

    before = {name: cost(client) for name, client in clients.items()}
    for number in range(2, 5):
        thread_on_a_new_job(f"Job {number}")
    for name, client in clients.items():
        assert len(client.get(CHANNELS).json()) == 4
        assert cost(client) == before[name], name


# --- The list holds only threads someone wrote in; any reachable thread opens by id.


def _system_line(thread: Channel, body: str = "Interview summary") -> Message:
    return cast(
        Message,
        MessageFactory(channel=thread, author=None, kind=MessageKind.SYSTEM, body=body),
    )


def test_thread_with_only_system_lines_is_not_listed(
    client_for,
    company: Company,
    company_ta: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    _, thread = _candidate_thread(job, recruiter_profile)  # the "submitted" line
    _system_line(thread)  # an interview summary
    assert thread.messages.filter(kind=MessageKind.SYSTEM).count() == 2
    for user in (company_ta, recruiter_user):
        assert client_for(user).get(CHANNELS).json() == [], user


def test_first_user_message_lists_the_thread_for_both_sides(
    client_for,
    company: Company,
    company_ta: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    _, thread = _candidate_thread(job, recruiter_profile)
    company_side, recruiter_side = client_for(company_ta), client_for(recruiter_user)
    assert company_side.get(CHANNELS).json() == []

    posted = company_side.post(
        f"{CHANNELS}/{thread.id}/messages", {"body": "Hello"}, format="multipart"
    )
    assert posted.status_code == 201

    company_rows = company_side.get(CHANNELS).json()
    recruiter_rows = recruiter_side.get(CHANNELS).json()
    assert [row["id"] for row in company_rows] == [str(thread.id)]
    assert [row["id"] for row in recruiter_rows] == [str(thread.id)]
    assert recruiter_rows[0]["unread_count"] == 1  # the text, not the "submitted" line
    assert recruiter_rows[0]["last_message"]["body"] == "Hello"
    assert company_rows[0]["unread_count"] == 0  # their own text, and the "submitted" line, no


def test_system_line_after_a_user_message_keeps_it_listed_and_counts_unread(
    client_for,
    company: Company,
    company_ta: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    _, thread = _candidate_thread(job, recruiter_profile)
    MessageFactory(channel=thread, author=recruiter_user, body="Hi")
    company_side = client_for(company_ta)
    company_side.post(f"{CHANNELS}/{thread.id}/read", {}, format="json")
    assert company_side.get(CHANNELS).json()[0]["unread_count"] == 0

    _system_line(thread, "Interview scheduled")
    rows = company_side.get(CHANNELS).json()
    assert [row["id"] for row in rows] == [str(thread.id)]
    assert rows[0]["unread_count"] == 1
    assert rows[0]["last_message"]["body"] == "Interview scheduled"


def test_unread_total_ignores_unlisted_threads(
    client_for,
    company: Company,
    company_ta: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    """The app's unread total is the sum of `unread_count` over the list."""
    job = JobFactory(company=company, created_by=company_ta)
    _, talked = _candidate_thread(job, recruiter_profile, "Lê Thu Trang")
    _, quiet = _candidate_thread(job, recruiter_profile, "Phạm Minh Quân")
    MessageFactory(channel=talked, author=recruiter_profile.user)
    _system_line(quiet)
    client = client_for(company_ta)
    # Only system lines: not listed, and with no human line none of them is unread.
    assert quiet.messages.count() == 2
    rows = client.get(CHANNELS).json()
    assert [row["id"] for row in rows] == [str(talked.id)]
    assert sum(row["unread_count"] for row in rows) == 1  # the text; quiet's lines are not listed


def test_retrieve_returns_an_unlisted_thread(
    client_for,
    company: Company,
    company_ta: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    application, thread = _candidate_thread(job, recruiter_profile)
    for user in (company_ta, recruiter_user):
        client = client_for(user)
        assert client.get(CHANNELS).json() == []
        response = client.get(f"{CHANNELS}/{thread.id}")
        assert response.status_code == 200, user
        body = response.json()
        assert body["id"] == str(thread.id)
        assert body["application"] == {"id": str(application.id), "candidate_name": "Lê Thu Trang"}
        assert body["unread_count"] == 0  # only the "submitted" line: nobody has written yet
        assert body["last_message"]["kind"] == "system"
        assert set(body) == {
            "id",
            "application",
            "job",
            "company",
            "recruiter",
            "unread_count",
            "counterpart_read_at",
            "last_message_at",
            "last_message",
        }


def test_retrieve_unread_count_follows_the_read_marker(
    client_for,
    company: Company,
    company_ta: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    _, thread = _candidate_thread(job, recruiter_profile)
    client = client_for(company_ta)
    assert client.get(f"{CHANNELS}/{thread.id}").json()["unread_count"] == 0

    MessageFactory(channel=thread, author=recruiter_user, body="Hi")
    assert client.get(f"{CHANNELS}/{thread.id}").json()["unread_count"] == 1

    assert client.post(f"{CHANNELS}/{thread.id}/read", {}, format="json").status_code == 200
    assert client.get(f"{CHANNELS}/{thread.id}").json()["unread_count"] == 0


def test_retrieve_matches_the_list_row_of_a_listed_thread(
    client_for,
    company: Company,
    company_ta: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    _, thread = _candidate_thread(job, recruiter_profile)
    MessageFactory(channel=thread, author=recruiter_user, body="Hi")
    client = client_for(company_ta)
    [row] = client.get(CHANNELS).json()
    assert client.get(f"{CHANNELS}/{thread.id}").json() == row


def test_retrieve_is_404_for_a_stranger_and_for_a_general_channel(
    client_for,
    company: Company,
    company_ta: User,
    company_hm: User,
    other_company_admin: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    _, thread = _candidate_thread(job, recruiter_profile)
    other_headhunter = RecruiterProfileFactory()
    general = GeneralChannelFactory(job=job, recruiter=recruiter_profile)
    for user in (other_company_admin, company_hm, other_headhunter.user):
        assert client_for(user).get(f"{CHANNELS}/{thread.id}").status_code == 404, user
    for user in (company_ta, recruiter_user):
        assert client_for(user).get(f"{CHANNELS}/{general.id}").status_code == 404, user
    assert client_for(company_ta).get(f"{CHANNELS}/{uuid4()}").status_code == 404
    assert APIClient().get(f"{CHANNELS}/{thread.id}").status_code == 403


def test_unlisted_thread_can_still_be_read_and_written(
    client_for,
    company: Company,
    company_ta: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    _, thread = _candidate_thread(job, recruiter_profile)
    client = client_for(recruiter_user)
    page = client.get(f"{CHANNELS}/{thread.id}/messages").json()
    assert [row["kind"] for row in page["results"]] == ["system"]
    assert client.post(f"{CHANNELS}/{thread.id}/read", {}, format="json").status_code == 200
    posted = client.post(f"{CHANNELS}/{thread.id}/messages", {"body": "Hi"}, format="multipart")
    assert posted.status_code == 201
    assert [row["id"] for row in client.get(CHANNELS).json()] == [str(thread.id)]


def test_list_query_count_does_not_grow_with_threads(
    django_assert_max_num_queries,
    client_for,
    company: Company,
    company_ta: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    """Session, user, company membership (company side), the channels with their unread count,
    and the newest message of each in one query: 5 for the company, 4 for the headhunter."""
    job = JobFactory(company=company, created_by=company_ta)

    def threads(count: int, written: bool) -> None:
        for index in range(count):
            _, thread = _candidate_thread(job, recruiter_profile, f"Candidate {written}{index}")
            if written:
                MessageFactory(channel=thread, author=recruiter_user)
                MessageFactory(channel=thread, author=company_ta)

    threads(3, written=False)  # not listed, and not paid for
    threads(2, written=True)
    clients = {"company": client_for(company_ta), "headhunter": client_for(recruiter_user)}
    for name, client in clients.items():
        assert len(client.get(CHANNELS).json()) == 2, name
        with django_assert_max_num_queries(5):
            client.get(CHANNELS)
    threads(4, written=True)
    for name, client in clients.items():
        assert len(client.get(CHANNELS).json()) == 6, name
        with django_assert_max_num_queries(5):
            client.get(CHANNELS)


def test_system_lines_before_the_first_human_message_are_not_unread(
    client_for,
    company: Company,
    company_ta: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    """The "submitted" line and an interview summary are backstory once a person writes."""
    job = JobFactory(company=company, created_by=company_ta)
    _, thread = _candidate_thread(job, recruiter_profile)
    _system_line(thread, "Interview summary")
    company_side, recruiter_side = client_for(company_ta), client_for(recruiter_user)
    assert company_side.get(f"{CHANNELS}/{thread.id}").json()["unread_count"] == 0
    assert recruiter_side.get(f"{CHANNELS}/{thread.id}").json()["unread_count"] == 0

    MessageFactory(channel=thread, author=recruiter_user, body="Hi")
    for client, expected in ((company_side, 1), (recruiter_side, 0)):
        [row] = client.get(CHANNELS).json()
        assert row["unread_count"] == expected
        assert client.get(f"{CHANNELS}/{thread.id}").json()["unread_count"] == expected


def test_only_the_system_line_after_the_first_human_message_counts(
    client_for,
    company: Company,
    company_ta: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    _, thread = _candidate_thread(job, recruiter_profile)
    _system_line(thread, "Interview scheduled")  # before the first human message
    MessageFactory(channel=thread, author=recruiter_user, body="Hi")
    _system_line(thread, "Interview summary")  # after it
    company_side, recruiter_side = client_for(company_ta), client_for(recruiter_user)
    # The company: the headhunter's text and the later line. The headhunter: only the later line.
    assert company_side.get(CHANNELS).json()[0]["unread_count"] == 2
    assert recruiter_side.get(CHANNELS).json()[0]["unread_count"] == 1
    assert company_side.get(f"{CHANNELS}/{thread.id}").json()["unread_count"] == 2
    company_side.post(f"{CHANNELS}/{thread.id}/read", {}, format="json")
    assert company_side.get(CHANNELS).json()[0]["unread_count"] == 0


@pytest.mark.parametrize("status", [RecruiterStatus.REJECTED, RecruiterStatus.PENDING])
def test_unapproved_recruiter_is_locked_out_of_their_own_thread(
    client_for,
    company: Company,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
    status: str,
) -> None:
    job = JobFactory(company=company)
    JobAssignmentFactory(job=job, recruiter=recruiter_profile)
    _, mine = _candidate_thread(job, recruiter_profile)
    MessageFactory(channel=mine)
    message = MessageFactory(
        channel=mine,
        body="",
        attachment=pdf_upload(),
        attachment_name="CV.pdf",
        attachment_size=120,
    )
    RecruiterProfile.objects.filter(pk=recruiter_profile.pk).update(status=status)
    recruiter_user = User.objects.get(pk=recruiter_user.pk)
    client = client_for(recruiter_user)
    assert client.get(CHANNELS).json() == []
    assert client.get(f"{CHANNELS}/{mine.id}").status_code == 404
    assert client.get(f"{CHANNELS}/{mine.id}/messages").status_code == 404
    posted = client.post(f"{CHANNELS}/{mine.id}/messages", {"body": "hi"}, format="multipart")
    assert posted.status_code == 404
    assert client.get(f"/api/v1/chat/messages/{message.id}/attachment").status_code == 404
    assert not Message.objects.filter(channel=mine, author=recruiter_user).exists()


# --- The list and the unread count narrowed by job, text and application.


def _written_thread(job: Any, recruiter: RecruiterProfile, name: str = "Lê Thu Trang") -> Any:
    """A listed thread, the headhunter having written in it: `(application, channel)`."""
    application, thread = _candidate_thread(job, recruiter, name)
    MessageFactory(channel=thread, author=recruiter.user)
    return application, thread


def _listed_ids(client: APIClient, **params: Any) -> set[str]:
    response = client.get(CHANNELS, params)
    assert response.status_code == 200, response.content
    return {row["id"] for row in response.json()}


def test_list_filters_by_job(
    client_for,
    company: Company,
    company_ta: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    _, wanted = _written_thread(job, recruiter_profile)
    other = JobFactory(company=company, created_by=company_ta)
    _written_thread(other, recruiter_profile, "Phạm Minh Quân")
    for user in (company_ta, recruiter_user):
        assert _listed_ids(client_for(user), job=job.id) == {str(wanted.id)}


def test_list_filters_by_application_and_ands_the_filters(
    client_for, company: Company, company_ta: User, recruiter_profile: RecruiterProfile
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    other = JobFactory(company=company, created_by=company_ta)
    first, one = _written_thread(job, recruiter_profile, "Đỗ Hải Yến")
    _written_thread(job, recruiter_profile, "Phạm Minh Quân")
    third, three = _written_thread(other, recruiter_profile, "Ngô Tuấn Kiệt")
    client = client_for(company_ta)
    both = f"{first.id},{third.id}"
    assert _listed_ids(client, applications=both) == {str(one.id), str(three.id)}
    assert _listed_ids(client, applications=both, job=job.id) == {str(one.id)}
    assert _listed_ids(client, applications=both, job=job.id, q="kiet") == set()


def test_list_q_ignores_accents(
    client_for,
    company: Company,
    company_ta: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    accounting = JobFactory(company=company, created_by=company_ta, title="Kế toán trưởng")
    backend = JobFactory(company=company, created_by=company_ta, title="Backend Engineer")
    _, yen = _written_thread(accounting, recruiter_profile, "Đỗ Hải Yến")
    _, kiet = _written_thread(backend, recruiter_profile, "Ngô Tuấn Kiệt")
    for user in (company_ta, recruiter_user):
        client = client_for(user)
        assert _listed_ids(client, q="do hai") == {str(yen.id)}
        assert _listed_ids(client, q="KE TOAN") == {str(yen.id)}
        assert _listed_ids(client, q="zzz") == set()
        # A search box holding only spaces searches nothing.
        assert _listed_ids(client, q="   ") == {str(yen.id), str(kiet.id)}


def test_list_q_by_nickname_is_company_side_only(
    client_for,
    company: Company,
    company_ta: User,
    staff_user: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    _, thread = _written_thread(job, recruiter_profile)
    assert _listed_ids(client_for(company_ta), q="northstar") == {str(thread.id)}
    assert _listed_ids(client_for(staff_user), q="northstar") == {str(thread.id)}
    assert _listed_ids(client_for(recruiter_user), q="northstar") == set()


def test_filters_never_widen_access(
    client_for,
    company: Company,
    company_ta: User,
    company_hm: User,
    other_company_admin: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory(company=company, created_by=company_ta)  # the TA's team, not the HM's
    application, _ = _written_thread(job, recruiter_profile, "Đỗ Hải Yến")
    rival = cast(RecruiterProfile, RecruiterProfileFactory())
    filters = ({"job": job.id}, {"applications": application.id}, {"q": "do hai"})
    for user in (company_hm, other_company_admin, rival.user):
        client = client_for(user)
        for params in filters:
            assert _listed_ids(client, **params) == set(), (user.email, params)
            assert client.get(CHANNELS, {**params, "page_size": 10}).json()["results"] == []
            assert client.get(UNREAD, params).json() == {"unread": 0}
    # The zeros above are the access rule: the same filters count the message for the job's owner.
    owner = client_for(company_ta)
    for params in filters:
        assert owner.get(UNREAD, params).json() == {"unread": 1}, params

    # A caller who sees one thread, asking for it beside one they do not see, gets theirs alone.
    team_job = JobFactory(company=company, team=company_hm.membership.team)
    own_application, own = _written_thread(team_job, recruiter_profile, "Phạm Minh Quân")
    both = {"applications": f"{own_application.id},{application.id}"}
    hiring_manager = client_for(company_hm)
    assert _listed_ids(hiring_manager, **both) == {str(own.id)}
    assert hiring_manager.get(UNREAD, both).json() == {"unread": 1}


def test_filtered_pages_keep_the_filters(
    client_for, company: Company, company_ta: User, recruiter_profile: RecruiterProfile
) -> None:
    job = JobFactory(company=company, created_by=company_ta, title="Kế toán trưởng")
    wanted = {str(_written_thread(job, recruiter_profile, f"Ứng viên {n}")[1].id) for n in range(3)}
    other = JobFactory(company=company, created_by=company_ta)
    _written_thread(other, recruiter_profile, "Phạm Minh Quân")
    client = client_for(company_ta)
    first = client.get(CHANNELS, {"job": job.id, "q": "ke toan", "page_size": 2}).json()
    assert f"job={job.id}" in first["next"]
    assert "q=ke+toan" in first["next"]
    rest = client.get(first["next"]).json()
    assert rest["next"] is None
    assert {row["id"] for row in first["results"] + rest["results"]} == wanted


@pytest.mark.parametrize(
    ("params", "field", "code"),
    [
        ({"job": "nope"}, "job", "invalid"),
        ({"applications": "nope"}, "applications", "invalid_request"),
        ({"applications": f"{UUID(int=1)},"}, "applications", "invalid_request"),
        (
            {"applications": ",".join(str(UUID(int=n)) for n in range(101))},
            "applications",
            "invalid_request",
        ),
        ({"q": "a" * 101}, "q", "max_length"),
    ],
    ids=["job", "application", "trailing-comma", "101-ids", "long-q"],
)
def test_bad_ids_are_400(
    client_for, company_ta: User, params: dict[str, str], field: str, code: str
) -> None:
    client = client_for(company_ta)
    for url in (CHANNELS, UNREAD):
        response = client.get(url, params)
        assert response.status_code == 400, url
        assert [error["code"] for error in response.json()["fields"][field]] == [code], url


def test_a_null_character_in_the_search_is_left_out(
    client_for, company: Company, company_ta: User, recruiter_profile: RecruiterProfile
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    _, wanted = _written_thread(job, recruiter_profile, "Phạm Minh Quân")
    _written_thread(job, recruiter_profile, "Lê Mai")
    client = client_for(company_ta)
    assert _listed_ids(client, q="mi\x00nh\x00") == {str(wanted.id)}
    assert client.get(UNREAD, {"q": "mi\x00nh\x00"}).json() == {"unread": 1}


def test_a_hundred_application_ids_are_accepted(client_for, company_ta: User) -> None:
    ids = ",".join(str(UUID(int=n)) for n in range(100))
    assert _listed_ids(client_for(company_ta), applications=ids) == set()


@pytest.mark.parametrize("value", ["", "  "], ids=["empty", "spaces"])
def test_an_empty_application_list_means_none_of_them(
    client_for,
    company: Company,
    company_ta: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
    value: str,
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    _written_thread(job, recruiter_profile)
    client = client_for(company_ta)
    assert client.get(UNREAD).json() == {"unread": 1}  # there is something to leave out
    assert _listed_ids(client, applications=value) == set()
    page = client.get(CHANNELS, {"applications": value, "page_size": 10}).json()
    assert (page["results"], page["next"]) == ([], None)
    assert client.get(UNREAD, {"applications": value}).json() == {"unread": 0}


def test_an_empty_job_means_any_job(
    client_for, company: Company, company_ta: User, recruiter_profile: RecruiterProfile
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    other = JobFactory(company=company, created_by=company_ta)
    _, one = _written_thread(job, recruiter_profile)
    _, two = _written_thread(other, recruiter_profile, "Phạm Minh Quân")
    client = client_for(company_ta)
    assert _listed_ids(client, job="") == {str(one.id), str(two.id)}
    assert client.get(UNREAD, {"job": ""}).json() == {"unread": 2}


def test_unread_count_by_job(
    client_for,
    company: Company,
    company_ta: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    other = JobFactory(company=company, created_by=company_ta)
    _, one = _written_thread(job, recruiter_profile)
    MessageFactory(channel=one, author=recruiter_user)
    _written_thread(other, recruiter_profile, "Phạm Minh Quân")
    client = client_for(company_ta)
    assert client.get(UNREAD, {"job": job.id}).json() == {"unread": 2}
    assert client.get(UNREAD).json() == {"unread": 3}


def test_filters_cost_no_extra_query(
    django_assert_num_queries,
    client_for,
    company: Company,
    company_ta: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    applications = [_written_thread(job, recruiter_profile, f"Ứng viên {n}")[0] for n in range(3)]
    query = {
        "job": job.id,
        "q": "ung vien",
        "applications": ",".join(str(application.id) for application in applications),
    }
    # What the same calls cost with no filter: session, user, the caller's membership or
    # recruiter profile, then the threads and their newest messages; a page counts its unread in
    # one query more. The unread count is one query over the messages.
    for user, unread in ((company_ta, 3), (recruiter_user, 0)):
        client = client_for(user)
        with django_assert_num_queries(5):
            assert len(client.get(CHANNELS, query).json()) == 3
        with django_assert_num_queries(6):
            assert len(client.get(CHANNELS, {**query, "page_size": 10}).json()["results"]) == 3
        with django_assert_num_queries(4):
            assert client.get(UNREAD, query).json() == {"unread": unread}
