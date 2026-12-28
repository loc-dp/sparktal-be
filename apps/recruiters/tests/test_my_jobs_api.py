from collections.abc import Callable
from datetime import timedelta
from typing import Any, cast

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.candidates.models import Application, Stage
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory
from apps.core.testing.errors import plain_errors
from apps.jobs.models import BountyType, Job, JobAssignment, JobStatus
from apps.jobs.tests.factories import JobAssignmentFactory, JobFactory
from apps.recruiters.models import RecruiterProfile

pytestmark = pytest.mark.django_db


def submit(job: Job, recruiter: RecruiterProfile, stage: str = Stage.NEW) -> Application:
    return cast(
        Application,
        ApplicationFactory(
            job=job, candidate=CandidateFactory(owner=recruiter), recruiter=recruiter, stage=stage
        ),
    )


def test_my_jobs_only_lists_active_assignments_and_keeps_closed_jobs(
    client_for: Callable[[User], APIClient],
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    mine = JobFactory(title="Senior Backend Engineer")
    JobAssignmentFactory(job=mine, recruiter=recruiter_profile)
    closed = JobFactory(title="QA Engineer", status=JobStatus.CLOSED)
    JobAssignmentFactory(job=closed, recruiter=recruiter_profile)
    JobAssignmentFactory(job=JobFactory(title="Other Recruiter Job"))
    left = JobAssignmentFactory(job=JobFactory(title="Left Job"), recruiter=recruiter_profile)
    left.left_at = timezone.now()
    left.save(update_fields=["left_at"])
    rows = client_for(recruiter_user).get("/api/v1/recruiters/me/jobs").json()["results"]
    assert {row["title"] for row in rows} == {"Senior Backend Engineer", "QA Engineer"}
    assert next(row for row in rows if row["title"] == "QA Engineer")["status"] == "closed"


def test_list_includes_removed_job_with_cv_flagged(
    client_for: Callable[[User], APIClient],
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    held = JobFactory(title="Held Job")
    JobAssignmentFactory(job=held, recruiter=recruiter_profile)
    removed = JobFactory(title="Removed With CV")
    removal = JobAssignmentFactory(job=removed, recruiter=recruiter_profile)
    submit(removed, recruiter_profile, Stage.INTERVIEW)
    removal.left_at = timezone.now()
    removal.save(update_fields=["left_at"])
    gone = JobFactory(title="Removed Without CV")
    gone_removal = JobAssignmentFactory(job=gone, recruiter=recruiter_profile)
    gone_removal.left_at = timezone.now()
    gone_removal.save(update_fields=["left_at"])

    rows = client_for(recruiter_user).get("/api/v1/recruiters/me/jobs").json()["results"]

    assert [(row["title"], row["assigned"]) for row in rows] == [
        ("Held Job", True),
        ("Removed With CV", False),
    ]
    assert rows[1]["joined_at"] is None
    assert rows[1]["submitted_count"] == 1


def test_list_counts_cvs_in_play_apart_from_hired_ones(
    client_for: Callable[[User], APIClient],
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory(title="Held Job")
    JobAssignmentFactory(job=job, recruiter=recruiter_profile)
    for stage in (Stage.SCREEN, Stage.OFFER, Stage.REJECTED, Stage.ONBOARDED, Stage.ONBOARDED):
        submit(job, recruiter_profile, stage)

    row = client_for(recruiter_user).get("/api/v1/recruiters/me/jobs").json()["results"][0]

    assert (row["submitted_count"], row["active_count"], row["hired_count"]) == (5, 2, 2)


def test_list_puts_held_jobs_first_then_by_last_activity(
    client_for: Callable[[User], APIClient],
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    quiet = JobFactory(title="Held, no CV")
    JobAssignmentFactory(job=quiet, recruiter=recruiter_profile)
    busy = JobFactory(title="Held, CV in play")
    JobAssignmentFactory(job=busy, recruiter=recruiter_profile)
    application = submit(busy, recruiter_profile, Stage.SCREEN)
    removed = JobFactory(title="Removed")
    removal = JobAssignmentFactory(job=removed, recruiter=recruiter_profile)
    recent = submit(removed, recruiter_profile, Stage.OFFER)
    removal.left_at = timezone.now()
    removal.save(update_fields=["left_at"])
    # The removed job moved most recently, yet it still sorts after the held ones.
    Application.objects.filter(pk=application.pk).update(
        stage_changed_at=timezone.now() - timedelta(days=3)
    )
    Application.objects.filter(pk=recent.pk).update(stage_changed_at=timezone.now())

    rows = client_for(recruiter_user).get("/api/v1/recruiters/me/jobs").json()["results"]

    assert [row["title"] for row in rows] == ["Held, no CV", "Held, CV in play", "Removed"]


def test_my_jobs_carries_the_note_for_recruiters(
    client_for: Callable[[User], APIClient],
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory(note_for_recruiters="No candidates from MoMo, please.")
    JobAssignmentFactory(job=job, recruiter=recruiter_profile)
    rows = client_for(recruiter_user).get("/api/v1/recruiters/me/jobs").json()["results"]
    assert rows[0]["note_for_recruiters"] == "No candidates from MoMo, please."


def test_my_jobs_carry_the_commission_not_the_bounty(
    client_for: Callable[[User], APIClient],
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    pct = JobFactory(title="Pct", bounty_pct=18, salary_min=20_000_000, salary_max=30_000_000)
    fixed = JobFactory(
        title="Fixed", bounty_type=BountyType.FIXED, bounty_pct=None, bounty_amount=90_000_000
    )
    for job in (pct, fixed):
        JobAssignmentFactory(job=job, recruiter=recruiter_profile)

    rows = client_for(recruiter_user).get("/api/v1/recruiters/me/jobs").json()["results"]

    by_title = {row["title"]: row for row in rows}
    assert (by_title["Pct"]["commission_estimate"], by_title["Pct"]["commission_is_exact"]) == (
        "54000000",
        False,
    )
    assert (
        by_title["Fixed"]["commission_estimate"],
        by_title["Fixed"]["commission_is_exact"],
    ) == ("90000000", True)
    for row in rows:
        assert not {"bounty_type", "bounty_pct", "bounty_amount"} & set(row)


def test_overview_counts_recruiter_stages_and_waiting_jobs(
    client_for: Callable[[User], APIClient],
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    joined = JobFactory(title="Senior Backend Engineer")
    waiting = JobFactory(title="Compliance Manager")
    JobAssignmentFactory(job=joined, recruiter=recruiter_profile)
    JobAssignmentFactory(job=waiting, recruiter=recruiter_profile)
    submit(joined, recruiter_profile, Stage.NEW)
    submit(joined, recruiter_profile, Stage.SCREEN)
    submit(joined, recruiter_profile, Stage.INTERVIEW)
    submit(joined, recruiter_profile, Stage.OFFER)
    submit(joined, recruiter_profile, Stage.ONBOARDED)
    payload = client_for(recruiter_user).get("/api/v1/recruiters/me/overview").json()
    assert payload["current_jobs"] == 2
    assert payload["jobs_waiting_for_cv"] == 1
    assert payload["cv_sent"] == 5
    assert payload["cv_screened"] == 4
    assert payload["cv_in_interviews"] == 1
    assert payload["offer"] == 1
    assert [row["title"] for row in payload["waiting_jobs"]] == ["Compliance Manager"]
    (row,) = payload["waiting_jobs"]
    assert (row["commission_estimate"], row["commission_is_exact"]) == ("113400000", False)
    assert not {"bounty_type", "bounty_pct", "bounty_amount"} & set(row)


def test_overview_has_no_marketplace_or_invite_counts(
    client_for: Callable[[User], APIClient], recruiter_user: User
) -> None:
    payload = client_for(recruiter_user).get("/api/v1/recruiters/me/overview").json()

    assert "marketplace_open_count" not in payload
    assert "pending_invites" not in payload


def test_removed_job_with_cv_is_not_a_current_job_in_the_overview(
    client_for: Callable[[User], APIClient],
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    removed = JobFactory()
    removal = JobAssignmentFactory(job=removed, recruiter=recruiter_profile)
    submit(removed, recruiter_profile)
    removal.left_at = timezone.now()
    removal.save(update_fields=["left_at"])

    payload = client_for(recruiter_user).get("/api/v1/recruiters/me/overview").json()

    assert (payload["current_jobs"], payload["jobs_waiting_for_cv"]) == (0, 0)
    assert payload["cv_sent"] == 1


def test_pending_recruiter_cannot_read_overview(
    client_for: Callable[[User], APIClient], pending_recruiter_user: User
) -> None:
    response = client_for(pending_recruiter_user).get("/api/v1/recruiters/me/overview")

    assert response.status_code == 403


JOBS_URL = "/api/v1/recruiters/me/jobs"
COUNTS_URL = "/api/v1/recruiters/me/jobs/counts"


def hold(job: Job, *, removed: int = 0, extra: int = 0) -> list[RecruiterProfile]:
    """`extra` more headhunters on `job`, and `removed` who left it; returns the ones still on."""
    others = [JobAssignmentFactory(job=job).recruiter for _ in range(extra)]
    for _ in range(removed):
        left = JobAssignmentFactory(job=job)
        left.left_at = timezone.now()
        left.save(update_fields=["left_at"])
    return cast("list[RecruiterProfile]", others)


def test_other_recruiters_count_excludes_me_and_the_removed(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile
) -> None:
    job = cast(Job, JobFactory())
    JobAssignmentFactory(job=job, recruiter=recruiter_profile)
    hold(job, extra=2, removed=1)

    (row,) = recruiter_client.get(JOBS_URL).json()["results"]

    assert row["other_recruiters_count"] == 2


def test_removed_recruiter_counts_all_assigned(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile
) -> None:
    job = cast(Job, JobFactory())
    mine = JobAssignmentFactory(job=job, recruiter=recruiter_profile)
    mine.left_at = timezone.now()
    mine.save(update_fields=["left_at"])
    submit(job, recruiter_profile)
    hold(job, extra=2)

    (row,) = recruiter_client.get(JOBS_URL).json()["results"]

    assert (row["assigned"], row["other_recruiters_count"]) == (False, 2)


def test_alone_on_a_job_counts_zero(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile
) -> None:
    JobAssignmentFactory(job=JobFactory(), recruiter=recruiter_profile)

    (row,) = recruiter_client.get(JOBS_URL).json()["results"]

    assert row["other_recruiters_count"] == 0


def test_the_count_is_not_multiplied_by_applications_and_assignments(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile
) -> None:
    """Applications and assignments are both joined: three CVs of mine, two of the others'
    and three other headhunters must still read 3, with the other counts unchanged."""
    job = cast(Job, JobFactory())
    JobAssignmentFactory(job=job, recruiter=recruiter_profile)
    others = hold(job, extra=3, removed=2)
    for _ in range(3):
        submit(job, recruiter_profile)
    for other in others[:2]:
        submit(job, other)

    (row,) = recruiter_client.get(JOBS_URL).json()["results"]

    assert row["other_recruiters_count"] == 3
    assert (row["submitted_count"], row["active_count"]) == (3, 3)


def test_payload_names_no_other_recruiter(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile
) -> None:
    job = cast(Job, JobFactory())
    JobAssignmentFactory(job=job, recruiter=recruiter_profile)
    others = hold(job, extra=2, removed=1)
    removed = JobAssignment.objects.filter(job=job, left_at__isnull=False).get().recruiter
    detail = recruiter_client.get(f"{JOBS_URL}/{job.pk}").content.decode()
    listing = recruiter_client.get(JOBS_URL).content.decode()

    for body in (listing, detail):
        for other in (*others, removed):
            assert other.nickname not in body
            assert str(other.pk) not in body
            assert str(other.user_id) not in body


def make_state_jobs(recruiter: RecruiterProfile) -> dict[str, Job]:
    jobs = {
        "active": cast(Job, JobFactory(title="Active Job")),
        "pending": cast(Job, JobFactory(title="Pending Job", status=JobStatus.PENDING)),
        "closed": cast(Job, JobFactory(title="Closed Job", status=JobStatus.CLOSED)),
        "deleted": cast(
            Job, JobFactory(title="Deleted Job", status=JobStatus.ACTIVE, deleted_at=timezone.now())
        ),
    }
    for name in ("active", "pending", "closed"):
        JobAssignmentFactory(job=jobs[name], recruiter=recruiter)
    submit(jobs["deleted"], recruiter)
    return jobs


def titles(client: APIClient, query: str = "") -> set[str]:
    response = client.get(f"{JOBS_URL}{query}")
    assert response.status_code == 200
    return {row["title"] for row in response.json()["results"]}


def test_state_filter_and_counts(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile
) -> None:
    make_state_jobs(recruiter_profile)

    assert titles(recruiter_client, "?state=open") == {"Active Job", "Pending Job"}
    assert titles(recruiter_client, "?state=closed") == {"Closed Job", "Deleted Job"}
    assert titles(recruiter_client) == {"Active Job", "Pending Job", "Closed Job", "Deleted Job"}
    assert recruiter_client.get(COUNTS_URL).json() == {"open": 2, "closed": 2}


def test_state_filter_applies_before_pagination(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile
) -> None:
    for _ in range(26):
        JobAssignmentFactory(job=JobFactory(status=JobStatus.CLOSED), recruiter=recruiter_profile)
    JobAssignmentFactory(job=JobFactory(), recruiter=recruiter_profile)

    open_page = recruiter_client.get(f"{JOBS_URL}?state=open").json()
    closed_page = recruiter_client.get(f"{JOBS_URL}?state=closed").json()

    assert (open_page["count"], len(open_page["results"])) == (1, 1)
    assert (closed_page["count"], len(closed_page["results"])) == (26, 25)
    assert recruiter_client.get(COUNTS_URL).json() == {"open": 1, "closed": 26}


def test_counts_leave_out_other_recruiters_jobs(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile
) -> None:
    JobAssignmentFactory(job=JobFactory(status=JobStatus.CLOSED))
    JobAssignmentFactory(job=JobFactory())

    assert recruiter_client.get(COUNTS_URL).json() == {"open": 0, "closed": 0}


@pytest.mark.parametrize("query", ["?state=all", "?state=", "?state=OPEN"])
def test_unknown_state_is_400(recruiter_client: APIClient, query: str) -> None:
    response = recruiter_client.get(f"{JOBS_URL}{query}")

    assert response.status_code == 400
    assert plain_errors(response.json()) == {"state": ["Pick open or closed."]}


def test_counts_need_an_approved_recruiter(
    client_for: Callable[[User], APIClient],
    pending_recruiter_user: User,
    company_admin: User,
    api_client: APIClient,
) -> None:
    assert client_for(pending_recruiter_user).get(COUNTS_URL).status_code == 403
    assert client_for(company_admin).get(COUNTS_URL).status_code == 403
    assert api_client.get(COUNTS_URL).status_code in (401, 403)


def test_my_jobs_query_count_does_not_grow_with_recruiters(
    django_assert_max_num_queries: Any,
    recruiter_client: APIClient,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = cast(Job, JobFactory())
    JobAssignmentFactory(job=job, recruiter=recruiter_profile)

    def count() -> int:
        with CaptureQueriesContext(connection) as queries:
            assert recruiter_client.get(JOBS_URL).status_code == 200
        return len(queries)

    count()  # warm the session and content-type caches
    before = count()
    hold(job, extra=4, removed=1)
    for _ in range(3):
        submit(job, recruiter_profile)

    with django_assert_max_num_queries(before):
        assert recruiter_client.get(JOBS_URL).status_code == 200


def test_job_with_an_estimate_too_big_for_the_field_answers_200_with_no_estimate(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile
) -> None:
    # 30% of a year of this salary is 10**15 VND: one digit more than the commission field holds.
    job = JobFactory(bounty_pct=30, salary_min=None, salary_max=277_777_777_777_778)
    JobAssignmentFactory(job=job, recruiter=recruiter_profile)

    response = recruiter_client.get(JOBS_URL)

    assert response.status_code == 200
    (row,) = response.json()["results"]
    assert row["commission_estimate"] is None
    assert row["commission_is_exact"] is False
