"""The My vị trí table and the job detail carry what the canvas rows need (Task 7)."""

from collections.abc import Callable
from datetime import timedelta
from typing import Any, cast

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.candidates.models import Stage
from apps.candidates.tests.factories import ApplicationFactory
from apps.companies.models import Company
from apps.hiring.models import Placement
from apps.hiring.tests.factories import PlacementFactory
from apps.jobs.models import Job, JobAssignment, JobStatus
from apps.jobs.tests.factories import JobCommentFactory, JobFactory
from apps.recruiters.models import RecruiterProfile
from apps.recruiters.tests.factories import RecruiterProfileFactory

pytestmark = pytest.mark.django_db

URL = "/api/v1/jobs"
ClientFor = Callable[[User], APIClient]
SEVEN = {"shortlisted", "new", "screen", "interview", "offer", "onboarded", "rejected"}


def rows_by_title(response: Any) -> dict[str, dict[str, Any]]:
    assert response.status_code == 200, response.content
    return {row["title"]: row for row in response.json()["results"]}


@pytest.fixture
def world(company: Company, company_admin: User) -> dict[str, Any]:
    quiet = JobFactory(company=company, created_by=company_admin, title="Quiet Job")
    busy = JobFactory(company=company, created_by=company_admin, title="Busy Job")
    closed = JobFactory(
        company=company, created_by=company_admin, title="Closed Job", status=JobStatus.CLOSED
    )
    asker = RecruiterProfileFactory(nickname="Asker")
    quiet_partner = RecruiterProfileFactory(nickname="Zed Partners")
    gone = RecruiterProfileFactory(nickname="Gone Away")
    JobAssignment.objects.create(job=busy, recruiter=asker)
    JobAssignment.objects.create(job=busy, recruiter=quiet_partner)
    JobAssignment.objects.create(job=busy, recruiter=gone)
    JobAssignment.objects.filter(job=busy, recruiter=gone).update(left_at=timezone.now())

    ApplicationFactory(job=quiet, stage=Stage.NEW)
    for stage in (Stage.NEW, Stage.NEW, Stage.SCREEN, Stage.REJECTED):
        ApplicationFactory(job=busy, stage=stage, recruiter=asker)
    # Two unanswered questions on the busy job, one answered, one on a closed job.
    JobCommentFactory(job=busy, author=asker.user)
    JobCommentFactory(job=busy, author=asker.user)
    answered = JobCommentFactory(job=busy, author=asker.user)
    JobCommentFactory(job=busy, author=company_admin, parent=answered)
    JobCommentFactory(job=closed, author=asker.user)
    return {"quiet": quiet, "busy": busy, "closed": closed}


def test_jobs_list_attention_ordering_and_counts(
    client_for: ClientFor, company_admin: User, world: dict[str, Any]
) -> None:
    client = client_for(company_admin)

    ordered = client.get(URL, {"ordering": "-attention"}).json()["results"]
    ascending = client.get(URL, {"ordering": "attention"}).json()["results"]
    rows = {row["title"]: row for row in ordered}

    # busy: 2 new CVs + 2 unanswered = 4; quiet: 1 new; a closed job takes no answer.
    assert [row["title"] for row in ordered][:2] == ["Busy Job", "Quiet Job"]
    assert [row["title"] for row in ascending][-2:] == ["Quiet Job", "Busy Job"]
    assert (rows["Busy Job"]["unanswered_questions"], rows["Busy Job"]["attention"]) == (2, 4)
    assert (rows["Quiet Job"]["unanswered_questions"], rows["Quiet Job"]["attention"]) == (0, 1)
    assert (rows["Closed Job"]["unanswered_questions"], rows["Closed Job"]["attention"]) == (0, 0)

    counts = rows["Busy Job"]["stage_counts"]
    assert set(counts) == SEVEN
    assert counts == {
        "shortlisted": 0,
        "new": 2,
        "screen": 1,
        "interview": 0,
        "offer": 0,
        "onboarded": 0,
        "rejected": 1,
    }
    assert rows["Busy Job"]["cv_count"] == 4
    assert rows["Closed Job"]["stage_counts"] == dict.fromkeys(SEVEN, 0)


def test_jobs_list_names_the_assigned_recruiters_only(
    client_for: ClientFor, company_admin: User, world: dict[str, Any]
) -> None:
    rows = rows_by_title(client_for(company_admin).get(URL))

    assert [row["nickname"] for row in rows["Busy Job"]["recruiters"]] == ["Asker", "Zed Partners"]
    assert set(rows["Busy Job"]["recruiters"][0]) == {"id", "nickname"}
    assert rows["Quiet Job"]["recruiters"] == []


def test_jobs_list_query_count_does_not_grow_with_jobs(
    client_for: ClientFor,
    company_admin: User,
    company: Company,
    django_assert_max_num_queries: Any,
) -> None:
    for _ in range(3):
        job = JobFactory(company=company, created_by=company_admin)
        JobAssignment.objects.create(job=job, recruiter=RecruiterProfileFactory())
        ApplicationFactory(job=job)
    client = client_for(company_admin)
    client.get(URL)  # warm the session and caches

    with django_assert_max_num_queries(14):
        assert client.get(URL).status_code == 200


def test_needs_you_matches_home_not_just_attention(
    client_for: ClientFor, company_admin: User, company: Company
) -> None:
    # Only an offer waits: attention (new CVs + questions) is 0, yet the home page lists the job.
    offer_only = JobFactory(company=company, created_by=company_admin, title="Offer Only")
    ApplicationFactory(job=offer_only, stage=Stage.OFFER)
    quiet = JobFactory(company=company, created_by=company_admin, title="Calm Job")
    ApplicationFactory(job=quiet, stage=Stage.SCREEN)
    rows = rows_by_title(client_for(company_admin).get(URL))

    assert (rows["Offer Only"]["attention"], rows["Offer Only"]["needs_you"]) == (0, True)
    assert (rows["Calm Job"]["attention"], rows["Calm Job"]["needs_you"]) == (0, False)


def test_needs_you_adds_no_query_per_row(
    client_for: ClientFor,
    company_admin: User,
    company: Company,
    django_assert_max_num_queries: Any,
) -> None:
    for _ in range(6):
        job = JobFactory(company=company, created_by=company_admin)
        ApplicationFactory(job=job, stage=Stage.OFFER)
    client = client_for(company_admin)
    client.get(URL)  # warm the session and caches

    # Six jobs that all need the user: a per-row lookup would push this far past the cap.
    with django_assert_max_num_queries(20):
        response = client.get(URL)
    assert [row["needs_you"] for row in response.json()["results"]] == [True] * 6


def test_job_detail_has_recruiter_count(
    client_for: ClientFor, company_admin: User, world: dict[str, Any]
) -> None:
    client = client_for(company_admin)

    assert client.get(f"{URL}/{world['busy'].pk}").json()["recruiter_count"] == 2
    assert client.get(f"{URL}/{world['quiet'].pk}").json()["recruiter_count"] == 0


def test_recruiter_count_ignores_a_recruiter_who_left(
    client_for: ClientFor,
    company_admin: User,
    job: Job,
    recruiter_profile: RecruiterProfile,
) -> None:
    JobAssignment.objects.create(job=job, recruiter=recruiter_profile, left_at=timezone.now())

    assert client_for(company_admin).get(f"{URL}/{job.pk}").json()["recruiter_count"] == 0


def _placed(job: Job, name: str, *, start_ago: int, days: int, **fields: Any) -> Placement:
    application = ApplicationFactory(
        job=job,
        stage=Stage.ONBOARDED,
        candidate__full_name=name,
        recruiter=RecruiterProfileFactory(),
    )
    return cast(
        Placement,
        PlacementFactory(
            application=application,
            start_date=timezone.localdate() - timedelta(days=start_ago),
            guarantee_days=days,
            **fields,
        ),
    )


def test_a_job_row_shows_the_placement_ending_soonest(
    client_for: ClientFor, company_admin: User, company: Company
) -> None:
    today = timezone.localdate()
    busy = JobFactory(company=company, created_by=company_admin, title="Busy")
    JobFactory(company=company, created_by=company_admin, title="Calm")
    other = JobFactory(company=company, created_by=company_admin, title="Other")
    _placed(busy, "Ends Later", start_ago=10, days=60)
    _placed(busy, "Ends Soonest", start_ago=47, days=60)
    # Not in guarantee: passed, not started yet, left, no-show.
    _placed(busy, "Passed", start_ago=90, days=30)
    # Each of these would sort first (ends sooner than "Ends Soonest") if its filter went missing.
    _placed(busy, "Not Yet", start_ago=-1, days=5)
    _placed(
        busy, "Left", start_ago=47, days=59, outcome="left", leave_reason="other", ended_on=today
    )
    _placed(busy, "No Show", start_ago=0, days=5, outcome="no_show", ended_on=today)
    _placed(other, "Other Job Hire", start_ago=5, days=30)

    rows = rows_by_title(client_for(company_admin).get(URL))

    assert rows["Busy"]["guarantee"] == {
        "candidate_name": "Ends Soonest",
        "days_left": 13,
        "ends_on": (today + timedelta(days=13)).isoformat(),
    }
    assert rows["Other"]["guarantee"]["candidate_name"] == "Other Job Hire"
    assert rows["Other"]["guarantee"]["days_left"] == 25
    assert rows["Calm"]["guarantee"] is None


def test_guarantee_adds_no_query_per_row(
    client_for: ClientFor, company_admin: User, company: Company
) -> None:
    def queries_for(jobs: int) -> int:
        for index in range(jobs):
            job = JobFactory(company=company, created_by=company_admin, title=f"Job {index}")
            _placed(job, f"Hire {index}", start_ago=5, days=30)
        client = client_for(company_admin)
        client.get(URL)  # warm the session and caches
        with CaptureQueriesContext(connection) as captured:
            body = client.get(URL).json()
        assert all(row["guarantee"] is not None for row in body["results"])
        return len(captured)

    one = queries_for(1)
    assert queries_for(5) == one  # six jobs now, one more query than none would be a per-row cost


def test_guarantee_of_refuses_a_job_without_the_annotations() -> None:
    from apps.jobs.queries import annotate_guarantee, guarantee_of

    job = JobFactory()
    today = timezone.localdate()
    with pytest.raises(ValueError, match="annotate_guarantee"):
        guarantee_of(Job.objects.get(pk=job.pk), today)
    assert (
        guarantee_of(annotate_guarantee(Job.objects.filter(pk=job.pk), today).get(), today) is None
    )
