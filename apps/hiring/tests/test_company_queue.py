import json
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import pytest
from django.utils import timezone

from apps.accounts.models import User
from apps.candidates.models import Application, Stage
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory
from apps.hiring.models import ApprovalRequest, ApprovalStatus
from apps.hiring.queues import company_queue
from apps.hiring.tests.conftest import at_stage
from apps.hiring.tests.factories import ApprovalRequestFactory, InterviewFactory
from apps.jobs.models import Job, JobAssignment, JobComment
from apps.jobs.tests.factories import JobCommentFactory, JobFactory
from apps.recruiters.models import RecruiterProfile
from apps.recruiters.tests.factories import RecruiterProfileFactory

pytestmark = pytest.mark.django_db

TODAY = date(2026, 12, 7)
QUEUE = "/api/v1/company/queue"


def at(day: int, month: int = 12) -> datetime:
    return datetime(2026, month, day, 3, 0, tzinfo=UTC)


def make(
    job: Job, recruiter: RecruiterProfile, name: str, stage: str, **fields: Any
) -> Application:
    application = cast(
        Application,
        ApplicationFactory(
            job=job,
            candidate=CandidateFactory(owner=recruiter, full_name=name),
            recruiter=recruiter,
            stage=stage,
            **fields,
        ),
    )
    return application


def stamp(application: Application, **fields: Any) -> Application:
    Application.objects.filter(pk=application.pk).update(**fields)
    application.refresh_from_db()
    return application


@pytest.fixture
def world(
    job: Job,
    company_admin: User,
    company_ta: User,
    recruiter_profile: RecruiterProfile,
    application: Application,
) -> dict[str, Any]:
    """One row of each kind, each due on a different side of 2026-12-07."""
    Application.objects.filter(pk=application.pk).delete()
    partner = RecruiterProfileFactory(nickname="Bluefin Search")
    JobAssignment.objects.create(job=job, recruiter=partner)
    rows: dict[str, Any] = {}
    rows["new_cv"] = stamp(
        make(job, recruiter_profile, "Today Candidate", Stage.NEW), submitted_at=at(4)
    )
    first = make(job, recruiter_profile, "First Owner", Stage.SCREEN)
    rows["duplicate"] = stamp(
        make(
            job,
            partner,
            "Late Duplicate",
            Stage.NEW,
            is_duplicate=True,
            duplicate_of=first,
        ),
        submitted_at=at(30, 11),
    )
    rows["interview"] = stamp(
        make(job, recruiter_profile, "Needs Booking", Stage.INTERVIEW), stage_changed_at=at(6)
    )
    rows["booked"] = stamp(
        make(job, recruiter_profile, "Already Booked", Stage.INTERVIEW), stage_changed_at=at(1)
    )
    InterviewFactory(application=rows["booked"], starts_at=timezone.now() + timedelta(days=1))
    rows["offer_dated"] = stamp(
        make(job, recruiter_profile, "Dated Offer", Stage.OFFER),
        stage_changed_at=at(1),
        offer_expires_on=date(2026, 12, 30),
    )
    rows["offer_open"] = stamp(
        make(job, recruiter_profile, "Open Offer", Stage.OFFER), stage_changed_at=at(5)
    )
    question = JobCommentFactory(job=job, author=recruiter_profile.user, body="Remote on Fridays?")
    JobComment.objects.filter(pk=question.pk).update(created_at=at(6))
    rows["question"] = question
    answered = JobCommentFactory(job=job, author=recruiter_profile.user, body="Done already?")
    JobCommentFactory(job=job, author=company_ta, parent=answered, body="Yes")
    review = stamp(
        make(
            job, recruiter_profile, "Under Review", Stage.NEW, is_duplicate=True, duplicate_of=first
        ),
        duplicate_review_requested_at=at(1),
    )
    rows["under_review"] = review
    approval = ApprovalRequestFactory(
        application=rows["interview"],
        requested_by=company_ta,
        approver=company_admin,
        stage=Stage.INTERVIEW,
    )
    ApprovalRequest.objects.filter(pk=approval.pk).update(created_at=at(3))
    rows["approval"] = approval
    return rows


def by_kind(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row["kind"], []).append(row)
    return grouped


def test_company_queue_groups_and_due(company_admin: User, world: dict[str, Any]) -> None:
    rows = company_queue(company_admin, TODAY)
    kinds = by_kind(rows)

    new_cv = kinds["new_cv"][0]
    assert (new_cv["due_on"], new_cv["group"]) == (date(2026, 12, 7), "today")
    assert new_cv["key"] == f"new_cv:{world['new_cv'].pk}"
    assert new_cv["candidate_name"] == "Today Candidate"

    duplicate = kinds["duplicate"][0]
    assert (duplicate["due_on"], duplicate["group"]) == (date(2026, 12, 3), "late")
    assert duplicate["detail"]["duplicate_owner"]["recruiter_nickname"] == (
        world["new_cv"].recruiter.nickname
    )

    interview = kinds["interview_unscheduled"]
    assert [row["candidate_name"] for row in interview] == ["Needs Booking"]
    assert (interview[0]["due_on"], interview[0]["group"]) == (date(2026, 12, 9), "week")

    offers = {row["candidate_name"]: row for row in kinds["offer"]}
    assert (offers["Dated Offer"]["due_on"], offers["Dated Offer"]["group"]) == (
        date(2026, 12, 30),
        "later",
    )
    assert offers["Dated Offer"]["detail"]["offer_expires_on"] == date(2026, 12, 30)
    assert (offers["Open Offer"]["due_on"], offers["Open Offer"]["group"]) == (
        date(2026, 12, 12),
        "week",
    )
    assert offers["Open Offer"]["detail"]["offer_expires_on"] is None

    question = kinds["question"]
    assert len(question) == 1
    assert (question[0]["due_on"], question[0]["group"]) == (date(2026, 12, 8), "week")
    assert question[0]["application_id"] is None
    assert question[0]["detail"]["question"] == {
        "id": world["question"].pk,
        "body": "Remote on Fridays?",
        "asker_nickname": world["new_cv"].recruiter.nickname,
        "partner_count": 2,
    }

    approval = kinds["approval"][0]
    assert (approval["due_on"], approval["group"]) == (date(2026, 12, 5), "late")
    assert approval["detail"]["approval"] == {
        "id": world["approval"].pk,
        "requested_by_name": world["approval"].requested_by.full_name,
    }
    assert approval["application_id"] == world["interview"].pk

    # Sorted by due date; a duplicate under review and a booked interview are not rows.
    assert [row["due_on"] for row in rows] == sorted(row["due_on"] for row in rows)
    assert rows[0]["kind"] == "duplicate"
    assert len(rows) == 7
    assert "Under Review" not in {row["candidate_name"] for row in rows}
    assert "Already Booked" not in {row["candidate_name"] for row in rows}


def test_company_queue_sorts_by_since_on_the_same_day(
    company_admin: User, job: Job, recruiter_profile: RecruiterProfile
) -> None:
    later = stamp(make(job, recruiter_profile, "Later", Stage.NEW), submitted_at=at(4))
    earlier = stamp(
        make(job, recruiter_profile, "Earlier", Stage.NEW),
        submitted_at=at(4).replace(hour=1),
    )

    rows = company_queue(company_admin, TODAY)

    assert [row["application_id"] for row in rows] == [earlier.pk, later.pk]


def test_company_queue_is_capped_and_scoped(
    company_admin: User,
    other_company_admin: User,
    job: Job,
    recruiter_profile: RecruiterProfile,
) -> None:
    for index in range(55):
        stamp(
            make(job, recruiter_profile, f"Candidate {index}", Stage.NEW),
            submitted_at=at(1) + timedelta(minutes=index),
        )
    assert len(company_queue(company_admin, TODAY)) == 50
    assert company_queue(other_company_admin, TODAY) == []


def test_company_queue_hides_approvals_for_someone_else(
    company_ta: User, world: dict[str, Any]
) -> None:
    rows = company_queue(company_ta, TODAY)
    assert "approval" not in by_kind(rows)


def test_company_queue_skips_a_decided_approval(company_admin: User, world: dict[str, Any]) -> None:
    ApprovalRequest.objects.filter(pk=world["approval"].pk).update(status=ApprovalStatus.APPROVED)
    assert "approval" not in by_kind(company_queue(company_admin, TODAY))


def test_company_queue_endpoint_shape(admin_client: Any, world: dict[str, Any]) -> None:
    response = admin_client.get(QUEUE)

    assert response.status_code == 200
    rows = response.json()["rows"]
    assert {row["kind"] for row in rows} == {
        "duplicate",
        "new_cv",
        "interview_unscheduled",
        "offer",
        "question",
        "approval",
    }
    assert set(rows[0]) == {
        "kind",
        "key",
        "job",
        "application_id",
        "candidate_name",
        "recruiter_nickname",
        "since",
        "due_on",
        "group",
        "detail",
    }
    assert set(rows[0]["detail"]) == {"duplicate_owner", "offer_expires_on", "question", "approval"}


def test_company_queue_payloads_have_no_bounty(admin_client: Any, world: dict[str, Any]) -> None:
    banned = ("bounty", "commission", "pct")

    def keys(node: Any) -> list[str]:
        if isinstance(node, dict):
            return [*node, *(key for value in node.values() for key in keys(value))]
        if isinstance(node, list):
            return [key for value in node for key in keys(value)]
        return []

    for url in (QUEUE, "/api/v1/applications/review-queue", "/api/v1/company/home"):
        body = admin_client.get(url).json()
        found = [key for key in keys(body) if any(word in key.lower() for word in banned)]
        assert found == [], f"{url} leaks {found}"
        assert not any(word in json.dumps(body).lower() for word in ("bounty", "commission"))


def test_company_queue_does_not_query_per_row(
    admin_client: Any, world: dict[str, Any], django_assert_max_num_queries: Any
) -> None:
    for index in range(5):
        partner = RecruiterProfileFactory()
        make(world["new_cv"].job, partner, f"Extra {index}", Stage.NEW)
        at_stage(make(world["new_cv"].job, partner, f"Booking {index}", Stage.NEW), Stage.INTERVIEW)

    with django_assert_max_num_queries(12):
        response = admin_client.get(QUEUE)

    assert response.status_code == 200


def test_company_queue_is_company_side_only(
    client_for: Any, recruiter_user: User, world: dict[str, Any]
) -> None:
    assert client_for(recruiter_user).get(QUEUE).status_code == 404


def test_company_queue_counts_days_in_ho_chi_minh_time(
    company_admin: User, job: Job, recruiter_profile: RecruiterProfile
) -> None:
    # 18:00 UTC on the 3rd is already 01:00 on the 4th in Asia/Ho_Chi_Minh, so it is due on the 7th.
    stamp(
        make(job, recruiter_profile, "Night Owl", Stage.NEW),
        submitted_at=datetime(2026, 12, 3, 18, 0, tzinfo=UTC),
    )

    row = company_queue(company_admin, TODAY)[0]

    assert (row["due_on"], row["group"]) == (date(2026, 12, 7), "today")


def test_company_side_lists_hide_a_job_the_member_is_not_a_viewer_of(
    ta_client: Any,
    company_admin: User,
    job: Job,
    application: Application,
    recruiter_profile: RecruiterProfile,
) -> None:
    """Same company, but an admin's job with no viewer row for the TA."""
    hidden = JobFactory(company=job.company, created_by=company_admin, title="Admin Only")
    stranger = RecruiterProfileFactory(nickname="Hidden Search")
    JobAssignment.objects.create(job=hidden, recruiter=stranger)
    make(hidden, stranger, "Hidden New", Stage.NEW)
    make(hidden, stranger, "Hidden Interview", Stage.INTERVIEW)
    make(hidden, stranger, "Hidden Offer", Stage.OFFER)
    JobCommentFactory(job=hidden, author=stranger.user, body="Secret question?")

    assert [item["id"] for item in ta_client.get("/api/v1/applications/review-queue").json()] == [
        str(application.pk)
    ]
    assert ta_client.get("/api/v1/applications/review-queue/count").json() == {"count": 1}
    rows = ta_client.get(QUEUE).json()["rows"]
    assert {row["job"]["id"] for row in rows} == {str(job.pk)}
    assert all(row["kind"] == "new_cv" for row in rows)
    home = ta_client.get("/api/v1/company/home").json()
    assert home["stage_notes"]["interview_unscheduled"] == 0
    assert home["stage_notes"]["offer_nearest_expiry"] is None
    assert [row["nickname"] for row in home["recruiters"]] == [recruiter_profile.nickname]
    assert [row["id"] for row in home["active_jobs"]] == [str(job.pk)]
    assert "Hidden" not in json.dumps([rows, home])


def test_an_approval_row_names_who_asked(company_admin: User, world: dict[str, Any]) -> None:
    approval = by_kind(company_queue(company_admin, TODAY))["approval"][0]
    asker = world["approval"].requested_by
    assert asker.full_name
    assert approval["detail"]["approval"]["requested_by_name"] == asker.full_name
    # The requester is a teammate, so the headhunter's nickname stays beside it, not instead.
    assert approval["recruiter_nickname"] == world["interview"].recruiter.nickname


def test_an_approval_whose_requester_left_still_has_a_name(
    company_admin: User, world: dict[str, Any]
) -> None:
    ApprovalRequest.objects.filter(pk=world["approval"].pk).update(requested_by=None)
    approval = by_kind(company_queue(company_admin, TODAY))["approval"][0]
    assert approval["detail"]["approval"]["requested_by_name"] == "A former teammate"


def test_every_row_with_a_headhunter_names_them(company_admin: User, world: dict[str, Any]) -> None:
    rows = company_queue(company_admin, TODAY)
    assert {row["kind"] for row in rows} >= {"duplicate", "new_cv", "offer", "question", "approval"}
    assert all(row["recruiter_nickname"] for row in rows)
