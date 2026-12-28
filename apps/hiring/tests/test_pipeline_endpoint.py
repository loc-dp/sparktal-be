"""GET jobs/<id>/pipeline: every application of a job in one payload, not paginated (P5, P6)."""

from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.candidates.models import Application, RejectReason, Stage
from apps.candidates.tests.factories import ApplicationFactory
from apps.companies.models import Company
from apps.hiring.tests.factories import ApprovalRequestFactory, InterviewFactory
from apps.jobs.models import Job, JobAssignment
from apps.jobs.tests.factories import JobFactory
from apps.recruiters.models import RecruiterProfile
from apps.recruiters.tests.factories import RecruiterProfileFactory

pytestmark = pytest.mark.django_db

ClientFor = Callable[[User], APIClient]


def pipeline(client: APIClient, job: Job) -> dict[str, Any]:
    response = client.get(f"/api/v1/jobs/{job.pk}/pipeline")
    assert response.status_code == 200, response.content
    body: dict[str, Any] = response.json()
    return body


def by_id(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["id"]: row for row in body["applications"]}


def test_pipeline_returns_more_than_100(
    client_for: ClientFor,
    company_admin: User,
    job: Job,
    recruiter_profile: RecruiterProfile,
    django_assert_max_num_queries: Any,
) -> None:
    ApplicationFactory.create_batch(120, job=job, stage=Stage.NEW, recruiter=recruiter_profile)
    client = client_for(company_admin)
    pipeline(client, job)  # warm up

    with django_assert_max_num_queries(25):
        body = pipeline(client, job)

    assert len(body["applications"]) == 120
    assert set(body) == {"recruiters", "applications"}


def test_pipeline_lists_empty_recruiter_lanes(
    client_for: ClientFor, company_admin: User, job: Job
) -> None:
    busy = RecruiterProfileFactory(nickname="Busy Bee")
    idle = RecruiterProfileFactory(nickname="Idle Owl")
    left = RecruiterProfileFactory(nickname="Left Early")
    for profile in (busy, idle, left):
        JobAssignment.objects.create(job=job, recruiter=profile)
    JobAssignment.objects.filter(recruiter=left).update(left_at=timezone.now())
    ApplicationFactory(job=job, stage=Stage.NEW, recruiter=busy)

    body = pipeline(client_for(company_admin), job)

    # The one who left has no CV here, so no lane.
    assert [(row["nickname"], row["current"]) for row in body["recruiters"]] == [
        ("Busy Bee", True),
        ("Idle Owl", True),
    ]
    assert set(body["recruiters"][0]) == {"id", "nickname", "current"}
    assert body["applications"][0]["recruiter"] == {"id": str(busy.pk), "nickname": "Busy Bee"}


def test_pipeline_lane_for_a_recruiter_who_left_or_was_never_assigned(
    client_for: ClientFor, company_admin: User, job: Job
) -> None:
    current = RecruiterProfileFactory(nickname="Zulu Current")
    departed = RecruiterProfileFactory(nickname="Alpha Departed")
    unassigned = RecruiterProfileFactory(nickname="Beta Unassigned")
    JobAssignment.objects.create(job=job, recruiter=current)
    JobAssignment.objects.create(job=job, recruiter=departed, left_at=timezone.now())
    ApplicationFactory(job=job, stage=Stage.NEW, recruiter=current)
    for _ in range(2):
        ApplicationFactory(job=job, stage=Stage.SCREEN, recruiter=departed)
    ApplicationFactory(job=job, stage=Stage.NEW, recruiter=unassigned)

    body = pipeline(client_for(company_admin), job)

    # Current lanes first, then the former ones, each by nickname; one lane per recruiter.
    assert [(lane["nickname"], lane["current"]) for lane in body["recruiters"]] == [
        ("Zulu Current", True),
        ("Alpha Departed", False),
        ("Beta Unassigned", False),
    ]
    lane_ids = {lane["id"] for lane in body["recruiters"]}
    assert {row["recruiter"]["id"] for row in body["applications"]} <= lane_ids
    departed_lane = next(
        lane for lane in body["recruiters"] if lane["nickname"] == "Alpha Departed"
    )
    assert departed_lane["id"] == str(departed.pk)


def test_pipeline_row_shape(
    client_for: ClientFor, company_admin: User, job: Job, recruiter_profile: RecruiterProfile
) -> None:
    application = ApplicationFactory(
        job=job, stage=Stage.NEW, recruiter=recruiter_profile, candidate__full_name="Lê Thu"
    )

    row = pipeline(client_for(company_admin), job)["applications"][0]

    assert set(row) == {
        "id",
        "candidate",
        "recruiter",
        "stage",
        "stage_changed_at",
        "submitted_at",
        "is_duplicate",
        "duplicate_owner",
        "is_first_submitter",
        "duplicate_review_requested_at",
        "rejected_reason_code",
        "rejected_reason",
        "offer_expires_on",
        "has_upcoming_interview",
        "actions",
    }
    assert row["id"] == str(application.pk)
    assert row["candidate"] == {"full_name": "Lê Thu"}
    assert row["stage"] == "new"
    assert row["duplicate_owner"] is None
    assert row["is_first_submitter"] is False
    assert row["has_upcoming_interview"] is False
    assert "bounty" not in str(row)
    assert "commission" not in str(row)


def test_pipeline_actions_exclude_archive(
    client_for: ClientFor, company_admin: User, job: Job
) -> None:
    new = ApplicationFactory(job=job, stage=Stage.NEW)
    screen = ApplicationFactory(job=job, stage=Stage.SCREEN)
    interview = ApplicationFactory(job=job, stage=Stage.INTERVIEW)
    booked = ApplicationFactory(job=job, stage=Stage.INTERVIEW)
    offer = ApplicationFactory(job=job, stage=Stage.OFFER)
    rejected = ApplicationFactory(job=job, stage=Stage.REJECTED)
    pending = ApplicationFactory(job=job, stage=Stage.SCREEN)
    InterviewFactory(application=booked)
    ApprovalRequestFactory(application=pending, requested_by=company_admin, approver=company_admin)

    rows = by_id(pipeline(client_for(company_admin), job))

    assert rows[str(new.pk)]["actions"] == ["move_forward"]
    assert rows[str(screen.pk)]["actions"] == ["set_interview"]
    assert rows[str(interview.pk)]["actions"] == ["set_interview", "offer"]
    assert rows[str(booked.pk)]["actions"] == ["next_interview", "offer"]
    assert rows[str(offer.pk)]["actions"] == ["hire"]
    assert rows[str(rejected.pk)]["actions"] == []
    assert rows[str(pending.pk)]["actions"] == ["set_interview"]
    for row in rows.values():
        assert not {"archive", "request_approval"} & set(row["actions"])


def test_pipeline_has_upcoming_interview_and_offer_deadline(
    client_for: ClientFor, company_admin: User, job: Job
) -> None:
    upcoming = ApplicationFactory(job=job, stage=Stage.INTERVIEW)
    past = ApplicationFactory(job=job, stage=Stage.INTERVIEW)
    InterviewFactory(application=upcoming, starts_at=timezone.now() + timedelta(days=1))
    InterviewFactory(application=past, starts_at=timezone.now() - timedelta(days=1))
    deadline = timezone.localdate() + timedelta(days=2)
    offer = ApplicationFactory(job=job, stage=Stage.OFFER, offer_expires_on=deadline)

    rows = by_id(pipeline(client_for(company_admin), job))

    assert rows[str(upcoming.pk)]["has_upcoming_interview"] is True
    assert rows[str(past.pk)]["has_upcoming_interview"] is False
    assert rows[str(offer.pk)]["offer_expires_on"] == str(deadline)
    assert rows[str(upcoming.pk)]["offer_expires_on"] is None


def test_pipeline_rejected_reason_and_code(
    client_for: ClientFor, company_admin: User, job: Job
) -> None:
    coded = ApplicationFactory(job=job, stage=Stage.NEW)
    coded.reject("", RejectReason.LOCATION)
    legacy = ApplicationFactory(job=job, stage=Stage.NEW)
    legacy.reject("Not a fit")

    rows = by_id(pipeline(client_for(company_admin), job))

    assert rows[str(coded.pk)]["rejected_reason_code"] == "location"
    assert rows[str(legacy.pk)]["rejected_reason_code"] is None
    assert rows[str(legacy.pk)]["rejected_reason"] == "Not a fit"


def test_pipeline_duplicate_flags(
    client_for: ClientFor, company_admin: User, job: Job, company: Company
) -> None:
    owner = RecruiterProfileFactory(nickname="First Agency")
    first = ApplicationFactory(job=job, stage=Stage.SCREEN, recruiter=owner)
    copy = ApplicationFactory(job=job, stage=Stage.NEW, is_duplicate=True, duplicate_of=first)
    # A job the admin sees: the owner's stage is shown. One they do not see hides it.
    hidden_job = JobFactory(company=JobFactory().company)
    hidden_first = ApplicationFactory(job=hidden_job, stage=Stage.OFFER)
    hidden_copy = ApplicationFactory(
        job=job, stage=Stage.NEW, is_duplicate=True, duplicate_of=hidden_first
    )

    rows = by_id(pipeline(client_for(company_admin), job))

    assert rows[str(first.pk)]["is_first_submitter"] is True
    assert rows[str(copy.pk)]["is_first_submitter"] is False
    assert rows[str(copy.pk)]["is_duplicate"] is True
    assert rows[str(copy.pk)]["duplicate_owner"]["recruiter_nickname"] == "First Agency"
    assert rows[str(copy.pk)]["duplicate_owner"]["stage"] == "screen"
    assert rows[str(hidden_copy.pk)]["duplicate_owner"]["stage"] is None


def test_pipeline_invisible_job_404(
    client_for: ClientFor, other_company_admin: User, job: Job
) -> None:
    client = client_for(other_company_admin)

    assert client.get(f"/api/v1/jobs/{job.pk}/pipeline").status_code == 404
    assert (
        client.get("/api/v1/jobs/00000000-0000-0000-0000-000000000000/pipeline").status_code == 404
    )


def test_pipeline_is_for_company_users(
    recruiter_client: APIClient, job: Job, assignment: JobAssignment
) -> None:
    assert recruiter_client.get(f"/api/v1/jobs/{job.pk}/pipeline").status_code == 404


def test_pipeline_is_capped_at_1000(
    client_for: ClientFor, company_admin: User, job: Job, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("apps.hiring.pipeline.PIPELINE_CAP", 5)
    ApplicationFactory.create_batch(8, job=job, stage=Stage.NEW)

    body = pipeline(client_for(company_admin), job)

    assert len(body["applications"]) == 5
    assert Application.objects.filter(job=job).count() == 8


def test_first_submitter_counts_only_duplicates_on_jobs_the_caller_sees(
    client_for: ClientFor, team_world: Any
) -> None:
    world = team_world
    # The only copy of this candidate sits on team B's job, which team A's manager cannot see.
    ApplicationFactory(
        job=world.job_b,
        stage=Stage.NEW,
        is_duplicate=True,
        duplicate_of=world.application_a,
        candidate__full_name=world.application_a.candidate.full_name,
    )

    admin_rows = by_id(pipeline(client_for(world.admin), world.job_a))
    member_rows = by_id(pipeline(client_for(world.hm_a), world.job_a))

    assert admin_rows[str(world.application_a.pk)]["is_first_submitter"] is True
    assert member_rows[str(world.application_a.pk)]["is_first_submitter"] is False
