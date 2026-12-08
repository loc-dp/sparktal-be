"""Ruling R24: a duplicate sent to Sparktal for review is not "new, waiting on you" anywhere.

The queues already skip it; the numbers that paint orange (jobs list, overview, home) must too.
The pipeline still returns the card, flagged with `duplicate_review_requested_at`.
"""

from collections.abc import Callable
from typing import Any

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.candidates.models import Stage
from apps.candidates.tests.factories import ApplicationFactory
from apps.jobs.models import Job

pytestmark = pytest.mark.django_db

ClientFor = Callable[[User], APIClient]


@pytest.fixture
def held(job: Job) -> Any:
    """One plain new CV and one duplicate under Sparktal review, on the same live job."""
    ApplicationFactory(job=job, stage=Stage.NEW)
    first = ApplicationFactory(job=job, stage=Stage.SCREEN)
    return ApplicationFactory(
        job=job,
        stage=Stage.NEW,
        is_duplicate=True,
        duplicate_of=first,
        duplicate_review_requested_at=timezone.now(),
    )


def test_jobs_list_new_numbers_skip_review_requested(
    client_for: ClientFor, company_admin: User, job: Job, held: Any
) -> None:
    rows = client_for(company_admin).get("/api/v1/jobs").json()["results"]
    row = next(row for row in rows if row["id"] == str(job.pk))

    assert row["new_count"] == 1
    assert row["attention"] == 1
    assert row["stage_counts"]["new"] == 1
    assert row["cv_count"] == 3  # every CV still counts as a CV


def test_overview_stage_counts_skip_review_requested(
    client_for: ClientFor, company_admin: User, job: Job, held: Any
) -> None:
    body = client_for(company_admin).get(f"/api/v1/jobs/{job.pk}/overview").json()

    assert body["stage_counts"]["new"] == 1
    assert body["stage_counts"]["screen"] == 1


def test_home_new_numbers_skip_review_requested(
    client_for: ClientFor, company_admin: User, job: Job, held: Any
) -> None:
    body = client_for(company_admin).get("/api/v1/company/home").json()
    active = next(row for row in body["active_jobs"] if row["id"] == str(job.pk))
    review_action = next(row for row in body["actions"] if row["kind"] == "new_applicants")

    assert body["pipeline"]["new"] == 1
    assert active["new_count"] == 1
    assert active["stage_counts"]["new"] == 1
    assert review_action["detail"] == "1 new CV to review"


def test_home_drops_the_review_action_when_only_held_cvs_are_new(
    client_for: ClientFor, company_admin: User, job: Job
) -> None:
    first = ApplicationFactory(job=job, stage=Stage.SCREEN)
    ApplicationFactory(
        job=job,
        stage=Stage.NEW,
        is_duplicate=True,
        duplicate_of=first,
        duplicate_review_requested_at=timezone.now(),
    )

    body = client_for(company_admin).get("/api/v1/company/home").json()

    assert [row for row in body["actions"] if row["kind"] == "new_applicants"] == []


def test_pipeline_flags_review_requested_cards(
    client_for: ClientFor, company_admin: User, job: Job, held: Any
) -> None:
    body = client_for(company_admin).get(f"/api/v1/jobs/{job.pk}/pipeline").json()
    rows = {row["id"]: row for row in body["applications"]}

    # The raw card stays on the board, in the New column, with the flag.
    assert rows[str(held.pk)]["stage"] == "new"
    assert rows[str(held.pk)]["duplicate_review_requested_at"] is not None
    others = [row for key, row in rows.items() if key != str(held.pk)]
    assert all(row["duplicate_review_requested_at"] is None for row in others)
