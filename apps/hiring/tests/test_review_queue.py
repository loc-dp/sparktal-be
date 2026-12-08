from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from django.utils import timezone

from apps.accounts.models import User
from apps.candidates.models import Application, Stage
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory
from apps.hiring.tests.conftest import at_stage
from apps.jobs.models import Job, JobAssignment
from apps.jobs.tests.factories import JobFactory
from apps.recruiters.models import RecruiterProfile
from apps.recruiters.tests.factories import RecruiterProfileFactory

pytestmark = pytest.mark.django_db

QUEUE = "/api/v1/applications/review-queue"
COUNT = "/api/v1/applications/review-queue/count"
BASE = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)


def submit(
    job: Job, recruiter: RecruiterProfile, days: int, name: str, **fields: Any
) -> Application:
    application = cast(
        Application,
        ApplicationFactory(
            job=job,
            candidate=CandidateFactory(owner=recruiter, full_name=name),
            recruiter=recruiter,
            stage=Stage.NEW,
            **fields,
        ),
    )
    Application.objects.filter(pk=application.pk).update(submitted_at=BASE + timedelta(days=days))
    application.refresh_from_db()
    return application


def names(response: Any) -> list[str]:
    return [item["candidate"]["full_name"] for item in response.json()]


def test_review_queue_scoped_and_ordered(
    ta_client: Any,
    company_ta: User,
    job: Job,
    other_company_admin: User,
    recruiter_profile: RecruiterProfile,
    application: Application,
) -> None:
    Application.objects.filter(pk=application.pk).update(submitted_at=BASE + timedelta(days=1))
    second = JobFactory(company=job.company, created_by=company_ta, title="Data Analyst")
    JobAssignment.objects.create(job=second, recruiter=recruiter_profile)
    submit(second, recruiter_profile, 0, "Oldest Candidate")
    submit(second, recruiter_profile, 2, "Newest Candidate")
    # Out of scope: another company's job, and a duplicate already sent to Sparktal.
    foreign = JobFactory(company=other_company_admin.membership.company)
    submit(foreign, recruiter_profile, 0, "Foreign Candidate")
    under_review = submit(second, recruiter_profile, 0, "Under Review", is_duplicate=True)
    Application.objects.filter(pk=under_review.pk).update(
        duplicate_review_requested_at=timezone.now()
    )
    # Not new any more.
    at_stage(submit(second, recruiter_profile, 0, "Already Moved"), Stage.SCREEN)

    assert names(ta_client.get(QUEUE)) == [
        "Oldest Candidate",
        "Phạm Minh Quân",
        "Newest Candidate",
    ]
    assert names(ta_client.get(QUEUE, {"ordering": "-submitted_at"})) == [
        "Newest Candidate",
        "Phạm Minh Quân",
        "Oldest Candidate",
    ]
    assert names(ta_client.get(QUEUE, {"job": str(job.pk)})) == ["Phạm Minh Quân"]
    assert ta_client.get(QUEUE, {"job": str(foreign.pk)}).status_code == 404
    assert ta_client.get(QUEUE, {"ordering": "name"}).status_code == 400
    assert ta_client.get(QUEUE, {"job": "nope"}).status_code == 400


def test_review_queue_item_shape(
    ta_client: Any, application: Application, job: Job, recruiter_profile: RecruiterProfile
) -> None:
    other = RecruiterProfileFactory(nickname="Bluefin Search")
    JobAssignment.objects.create(job=job, recruiter=other)
    done = submit(job, recruiter_profile, 0, "Hired Before")
    at_stage(done, Stage.ONBOARDED)
    at_stage(submit(job, recruiter_profile, 0, "In Interview"), Stage.INTERVIEW)

    item = next(item for item in ta_client.get(QUEUE).json() if item["id"] == str(application.pk))

    assert item["job"] == {"id": str(job.pk), "title": job.title}
    assert item["candidate"] == {
        "full_name": "Phạm Minh Quân",
        "current_title": "Backend Engineer · Tiki",
        "location": "hcm",
        "years_experience": 6,
        "expected_salary": "50000000",
    }
    assert item["recruiter"]["nickname"] == recruiter_profile.nickname
    assert item["recruiter"]["since"] == str(
        timezone.localtime(
            JobAssignment.objects.get(job=job, recruiter=recruiter_profile).joined_at
        ).date()
    )
    assert item["cv_kind"] == "pdf"
    assert item["is_duplicate"] is False
    assert item["duplicate_owner"] is None
    assert item["recruiter_stats"] == {"job_cv_count": 3, "interviewing": 1, "hired_at_company": 1}
    assert "bounty" not in str(item)


def test_review_queue_names_the_owner_of_a_duplicate(
    ta_client: Any, application: Application, job: Job
) -> None:
    other = RecruiterProfileFactory(nickname="Bluefin Search")
    duplicate = ApplicationFactory(
        job=job,
        candidate=CandidateFactory(owner=other, full_name=application.candidate.full_name),
        recruiter=other,
        is_duplicate=True,
        duplicate_of=application,
    )

    items = ta_client.get(QUEUE).json()
    row = next(item for item in items if item["id"] == str(duplicate.pk))

    assert row["is_duplicate"] is True
    assert row["duplicate_owner"]["recruiter_nickname"] == application.recruiter.nickname
    assert row["duplicate_owner"]["stage"] == "new"


def test_review_queue_count_matches(
    ta_client: Any,
    job: Job,
    recruiter_profile: RecruiterProfile,
    application: Application,
    other_company_admin: User,
) -> None:
    submit(job, recruiter_profile, 1, "Second")
    submit(JobFactory(company=other_company_admin.membership.company), recruiter_profile, 1, "X")
    held = submit(job, recruiter_profile, 1, "Held", is_duplicate=True)
    Application.objects.filter(pk=held.pk).update(duplicate_review_requested_at=timezone.now())

    assert ta_client.get(COUNT).json() == {"count": 2}
    assert len(ta_client.get(QUEUE).json()) == 2


def test_review_queue_is_company_side_only(
    client_for: Any, recruiter_user: User, application: Application
) -> None:
    assert client_for(recruiter_user).get(QUEUE).status_code == 404
    assert client_for(recruiter_user).get(COUNT).status_code == 404


def test_review_queue_does_not_query_per_row(
    ta_client: Any,
    job: Job,
    recruiter_profile: RecruiterProfile,
    application: Application,
    django_assert_max_num_queries: Any,
) -> None:
    first = submit(job, recruiter_profile, 0, "First")
    for index in range(6):
        other = RecruiterProfileFactory()
        JobAssignment.objects.create(job=job, recruiter=other)
        submit(
            job,
            other,
            index,
            f"Dup {index}",
            is_duplicate=True,
            duplicate_of=first,
        )

    with django_assert_max_num_queries(12):
        response = ta_client.get(QUEUE)

    assert len(response.json()) == 8
