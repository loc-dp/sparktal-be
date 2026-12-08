"""The job overview carries the strip, the notes, its own queue rows and the lanes (Task 7)."""

from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.candidates.models import Application, RejectReason, Stage
from apps.candidates.tests.factories import ApplicationFactory
from apps.companies.models import Company
from apps.hiring.tests.factories import InterviewFactory
from apps.jobs.models import Job, JobAssignment, JobStatus
from apps.jobs.tests.factories import JobCommentFactory, JobFactory
from apps.recruiters.models import RecruiterProfile
from apps.recruiters.tests.factories import RecruiterProfileFactory

pytestmark = pytest.mark.django_db

ClientFor = Callable[[User], APIClient]
SEVEN = {"shortlisted", "new", "screen", "interview", "offer", "onboarded", "rejected"}


def overview(client: APIClient, job: Job) -> dict[str, Any]:
    response = client.get(f"/api/v1/jobs/{job.pk}/overview")
    assert response.status_code == 200, response.content
    body: dict[str, Any] = response.json()
    return body


def test_overview_stage_counts_cover_seven_stages(
    client_for: ClientFor, company_admin: User, job: Job
) -> None:
    for stage in (Stage.NEW, Stage.NEW, Stage.SCREEN, Stage.OFFER):
        ApplicationFactory(job=job, stage=stage)
    ApplicationFactory(job=JobFactory(company=job.company), stage=Stage.NEW)  # another job

    body = overview(client_for(company_admin), job)

    assert set(body["stage_counts"]) == SEVEN
    assert body["stage_counts"] == {
        "shortlisted": 0,
        "new": 2,
        "screen": 1,
        "interview": 0,
        "offer": 1,
        "onboarded": 0,
        "rejected": 0,
    }


def test_overview_stage_notes_are_scoped_to_the_job(
    client_for: ClientFor, company_admin: User, job: Job
) -> None:
    mine = ApplicationFactory(job=job, stage=Stage.INTERVIEW)
    elsewhere = JobFactory(company=job.company)
    ApplicationFactory(job=elsewhere, stage=Stage.INTERVIEW)
    InterviewFactory(application=mine, starts_at=timezone.now() - timedelta(days=1))
    deadline = timezone.localdate() + timedelta(days=3)
    ApplicationFactory(job=job, stage=Stage.OFFER, offer_expires_on=deadline)
    ApplicationFactory(job=elsewhere, stage=Stage.OFFER, offer_expires_on=timezone.localdate())

    notes = overview(client_for(company_admin), job)["stage_notes"]

    assert set(notes) == {
        "shortlisted_recruiters",
        "screen_longest_days",
        "interview_unscheduled",
        "offer_nearest_expiry",
        "onboarded_in_guarantee",
    }
    assert notes["interview_unscheduled"] == 1  # the past round counts as none to come
    assert notes["offer_nearest_expiry"] == str(deadline)


def test_overview_needs_you_rows(
    client_for: ClientFor,
    company_admin: User,
    job: Job,
    recruiter_profile: RecruiterProfile,
) -> None:
    JobAssignment.objects.create(job=job, recruiter=recruiter_profile)
    other = JobFactory(company=job.company, title="Another job")
    new = ApplicationFactory(job=job, stage=Stage.NEW, recruiter=recruiter_profile)
    offer = ApplicationFactory(job=job, stage=Stage.OFFER, recruiter=recruiter_profile)
    ApplicationFactory(job=other, stage=Stage.NEW)
    JobCommentFactory(job=other, author=RecruiterProfileFactory().user)
    question = JobCommentFactory(job=job, author=recruiter_profile.user)

    body = overview(client_for(company_admin), job)

    rows = body["needs_you"]
    assert {(row["kind"], row["key"]) for row in rows} == {
        ("new_cv", f"new_cv:{new.pk}"),
        ("offer", f"offer:{offer.pk}"),
        ("question", f"question:{question.pk}"),
    }
    assert {row["job"]["id"] for row in rows} == {str(job.pk)}
    assert rows == sorted(rows, key=lambda row: row["due_on"])
    assert all("bounty" not in str(row) and "commission" not in str(row) for row in rows)


def test_overview_needs_you_is_not_crowded_out_by_other_jobs(
    client_for: ClientFor, company_admin: User, job: Job
) -> None:
    busy = JobFactory(company=job.company)
    old = timezone.now() - timedelta(days=30)
    for _ in range(55):
        ApplicationFactory(job=busy, stage=Stage.NEW, submitted_at=old)
    mine = ApplicationFactory(job=job, stage=Stage.NEW)

    rows = overview(client_for(company_admin), job)["needs_you"]

    assert [row["application_id"] for row in rows] == [str(mine.pk)]


def test_overview_recruiters_carry_lane_numbers(
    client_for: ClientFor, company_admin: User, job: Job
) -> None:
    ada = RecruiterProfileFactory(nickname="Ada")
    bob = RecruiterProfileFactory(nickname="Bob")
    first = ApplicationFactory(job=job, stage=Stage.NEW, recruiter=ada)
    second = ApplicationFactory(job=job, stage=Stage.INTERVIEW, recruiter=ada)
    ApplicationFactory(job=job, stage=Stage.REJECTED, recruiter=bob)
    newest = timezone.now() + timedelta(hours=1)
    Application.objects.filter(pk=second.pk).update(submitted_at=newest)
    Application.objects.filter(pk=first.pk).update(submitted_at=newest - timedelta(days=2))

    lanes = {row["nickname"]: row for row in overview(client_for(company_admin), job)["recruiters"]}

    assert set(lanes["Ada"]) == {"id", "nickname", "cv_count", "last_submitted_at", "stage_counts"}
    assert lanes["Ada"]["cv_count"] == 2
    assert parse_datetime(lanes["Ada"]["last_submitted_at"]) == newest
    assert set(lanes["Ada"]["stage_counts"]) == SEVEN
    assert lanes["Ada"]["stage_counts"]["new"] == 1
    assert lanes["Ada"]["stage_counts"]["interview"] == 1
    assert lanes["Bob"]["stage_counts"]["rejected"] == 1


def test_overview_rejection_log_has_the_reason_code(
    client_for: ClientFor, company_admin: User, job: Job, company: Company
) -> None:
    coded = ApplicationFactory(job=job, stage=Stage.NEW)
    coded.reject("", RejectReason.SALARY)
    legacy = ApplicationFactory(job=job, stage=Stage.NEW)
    legacy.reject("Not a fit")

    log = {row["id"]: row for row in overview(client_for(company_admin), job)["rejection_log"]}

    assert log[str(coded.pk)]["reason_code"] == "salary"
    assert log[str(legacy.pk)]["reason_code"] is None
    assert log[str(legacy.pk)]["reason"] == "Not a fit"


def test_overview_unanswered_questions_follow_the_queue_rule(
    client_for: ClientFor, company_admin: User, job: Job
) -> None:
    """A closed job takes no answer: its questions count nowhere, as in the jobs list and home."""
    asker = RecruiterProfileFactory()
    JobCommentFactory(job=job, author=asker.user)
    client = client_for(company_admin)
    assert overview(client, job)["unanswered_questions"] == 1

    Job.objects.filter(pk=job.pk).update(status=JobStatus.CLOSED)

    assert overview(client, job)["unanswered_questions"] == 0
