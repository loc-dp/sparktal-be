"""The commission vault: what the headhunter's own CVs could earn, per stage."""

import re
from collections.abc import Callable
from typing import Any, cast

import pytest
from django.utils import timezone
from pytest_django import DjangoAssertNumQueries
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.candidates.models import Stage
from apps.candidates.tests.factories import ApplicationFactory
from apps.jobs.models import BountyType, Job, JobStatus
from apps.jobs.tests.factories import JobFactory
from apps.recruiters.models import RecruiterProfile
from apps.recruiters.tests.factories import RecruiterProfileFactory

pytestmark = pytest.mark.django_db

VAULT = "/api/v1/recruiters/me/vault"

ClientFor = Callable[[User], APIClient]


def fixed_job(**fields: Any) -> Job:
    """A fixed bounty: each CV is worth 30,000,000."""
    return cast(
        Job,
        JobFactory(
            bounty_type=BountyType.FIXED, bounty_amount=30_000_000, bounty_pct=None, **fields
        ),
    )


def pct_job(**fields: Any) -> Job:
    """15% of a year on the salary midpoint: each CV is worth 54,000,000."""
    defaults = {"bounty_pct": 15, "salary_min": 20_000_000, "salary_max": 40_000_000}
    return cast(Job, JobFactory(**{**defaults, **fields}))


def submit(job: Job, recruiter: RecruiterProfile, *stages: str) -> None:
    """One CV of `recruiter` on `job` at each of `stages`."""
    for stage in stages:
        ApplicationFactory(job=job, candidate__owner=recruiter, stage=stage)


def vault(client: APIClient) -> dict[str, Any]:
    response = client.get(VAULT)
    assert response.status_code == 200, response.content
    return cast(dict[str, Any], response.json())


def stages(screen: int = 0, interview: int = 0, offer: int = 0) -> dict[str, int]:
    return {"screen": screen, "interview": interview, "offer": offer}


def test_money_and_cvs_per_stage_with_onboarded_apart(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile
) -> None:
    submit(fixed_job(), recruiter_profile, Stage.SCREEN, Stage.OFFER, Stage.SHORTLISTED, Stage.NEW)
    submit(pct_job(), recruiter_profile, Stage.INTERVIEW, Stage.ONBOARDED, Stage.REJECTED)

    assert vault(recruiter_client) == {
        "by_stage": stages(30_000_000, 54_000_000, 30_000_000),
        "cvs": stages(1, 1, 1),
        "pipeline": 114_000_000,
        "onboarded": 54_000_000,
    }


def test_nothing_submitted_is_all_zeros(recruiter_client: APIClient) -> None:
    assert vault(recruiter_client) == {
        "by_stage": stages(),
        "cvs": stages(),
        "pipeline": 0,
        "onboarded": 0,
    }


@pytest.mark.parametrize(
    "unknown",
    [{"salary_min": None, "salary_max": None}, {"bounty_type": None, "bounty_pct": None}],
    ids=["no-salary", "no-bounty"],
)
def test_a_job_with_no_estimate_counts_the_cv_with_0(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile, unknown: dict[str, None]
) -> None:
    submit(pct_job(**unknown), recruiter_profile, Stage.OFFER, Stage.ONBOARDED)

    body = vault(recruiter_client)

    assert (body["cvs"], body["pipeline"], body["onboarded"]) == (stages(offer=1), 0, 0)


def test_each_cv_is_worth_the_rounded_estimate_of_its_job(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile
) -> None:
    # 5% of 12 x 10,000,002.5 is 6,000,001.5: rounded half up per job, then added up.
    job = pct_job(bounty_pct=5, salary_min=10_000_002, salary_max=10_000_003)
    submit(job, recruiter_profile, Stage.SCREEN, Stage.SCREEN)

    assert vault(recruiter_client)["pipeline"] == 12_000_004


def test_only_the_callers_cvs(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile
) -> None:
    job = fixed_job()
    submit(job, recruiter_profile, Stage.SCREEN)
    submit(job, RecruiterProfileFactory(), Stage.SCREEN, Stage.OFFER, Stage.ONBOARDED)

    body = vault(recruiter_client)

    assert (body["cvs"], body["pipeline"], body["onboarded"]) == (stages(1), 30_000_000, 0)


def test_101_cvs_are_all_counted(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile
) -> None:
    submit(fixed_job(), recruiter_profile, *[Stage.SCREEN] * 101)

    body = vault(recruiter_client)

    assert (body["cvs"], body["pipeline"]) == (stages(101), 101 * 30_000_000)


def test_closed_and_deleted_jobs_still_count(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile
) -> None:
    submit(fixed_job(status=JobStatus.CLOSED), recruiter_profile, Stage.OFFER)
    submit(fixed_job(deleted_at=timezone.now()), recruiter_profile, Stage.ONBOARDED)

    body = vault(recruiter_client)

    assert (body["pipeline"], body["onboarded"]) == (30_000_000, 30_000_000)


def test_the_cost_does_not_grow_with_jobs_or_cvs(
    django_assert_max_num_queries: DjangoAssertNumQueries,
    recruiter_client: APIClient,
    recruiter_profile: RecruiterProfile,
) -> None:
    for _ in range(6):
        submit(fixed_job(), recruiter_profile, Stage.SCREEN, Stage.INTERVIEW, Stage.ONBOARDED)

    with django_assert_max_num_queries(8):
        assert vault(recruiter_client)["pipeline"] == 12 * 30_000_000


def test_only_the_estimates_job_fields_are_read(
    django_assert_num_queries: DjangoAssertNumQueries,
    recruiter_client: APIClient,
    recruiter_profile: RecruiterProfile,
) -> None:
    submit(fixed_job(), recruiter_profile, Stage.SCREEN)
    submit(pct_job(), recruiter_profile, Stage.OFFER)

    # A field read but not loaded would cost one more query for each job.
    with django_assert_num_queries(5) as captured:
        assert vault(recruiter_client)["pipeline"] == 84_000_000

    [jobs_sql] = [
        query["sql"] for query in captured.captured_queries if 'FROM "jobs_job"' in query["sql"]
    ]
    assert set(re.findall(r'"jobs_job"\."(\w+)"', jobs_sql.split(" FROM ")[0])) == {
        "id",
        "bounty_type",
        "bounty_pct",
        "bounty_amount",
        "salary_min",
        "salary_max",
    }


def test_a_pending_recruiter_is_refused(
    client_for: ClientFor, pending_recruiter_user: User
) -> None:
    response = client_for(pending_recruiter_user).get(VAULT)

    assert response.status_code == 403
    assert response.json()["code"] == "recruiter_pending_review"


def test_a_company_user_is_refused(client_for: ClientFor, company_ta: User) -> None:
    response = client_for(company_ta).get(VAULT)

    assert response.status_code == 403
    assert response.json()["code"] == "recruiter_account_required"


def test_anonymous_is_refused(api_client: APIClient) -> None:
    assert api_client.get(VAULT).status_code == 403
