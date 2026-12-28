"""Saving a job: `create_job` and `update_job` own their transaction and their locks."""

from datetime import timedelta
from typing import Any
from unittest.mock import Mock

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.exceptions import PermissionDenied

from apps.accounts.models import User
from apps.jobs import saving
from apps.jobs.access import NOT_YOURS
from apps.jobs.models import Job, JobStatus, JobViewer
from apps.jobs.saving import JobIntent, create_job, update_job
from apps.jobs.tests.conftest import TeamWorld

pytestmark = pytest.mark.django_db


def update(job: Job, actor: User, data: dict[str, Any], **fields: Any) -> Job:
    return update_job(
        job.pk,
        **{
            "company_id": job.company_id,
            "actor": actor,
            "data": data,
            "seen_updated_at": job.updated_at,
            "revalidate": Mock(side_effect=AssertionError("the row did not move")),
            **fields,
        },
    )


def test_create_job_with_save_intent_is_a_draft_with_its_audience(team_world: TeamWorld) -> None:
    author, teammate = team_world.ta_draft, team_world.hm_a

    job = create_job(
        membership=author.membership,
        actor=author,
        data={
            "title": "Payroll Accountant",
            "intent": JobIntent.SAVE,
            "viewers": [teammate.membership.pk],
        },
    )

    stored = Job.objects.get(pk=job.pk)
    assert (stored.status, stored.created_by) == (JobStatus.DRAFT, author)
    assert stored.company_id == team_world.company.pk
    assert list(stored.teams.all()) == [team_world.team_a]
    assert set(JobViewer.objects.filter(job=stored).values_list("membership_id", flat=True)) == {
        author.membership.pk,
        teammate.membership.pk,
    }


def test_update_job_revalidates_only_when_the_row_moved(team_world: TeamWorld) -> None:
    job, actor = team_world.job_a, team_world.admin

    # Not moved: `update` fails the test if it revalidates.
    updated = update(job, actor, {"title": "As sent"})
    assert updated.title == "As sent"

    revalidate = Mock(return_value={"title": "As checked again"})
    updated = update(
        updated,
        actor,
        {"title": "As sent"},
        seen_updated_at=updated.updated_at - timedelta(seconds=1),
        revalidate=revalidate,
    )

    revalidate.assert_called_once()
    [locked] = revalidate.call_args.args
    assert (locked.pk, locked.title) == (job.pk, "As checked again")  # the row saved below
    job.refresh_from_db()
    assert job.title == "As checked again"


def test_update_job_locks_the_company_and_then_the_job(team_world: TeamWorld) -> None:
    with CaptureQueriesContext(connection) as queries:
        update(team_world.job_a, team_world.admin, {"title": "Mine"})

    locks = [query["sql"] for query in queries if "FOR UPDATE" in query["sql"]]
    assert 'FROM "companies_company"' in locks[0]
    assert 'FROM "jobs_job"' in locks[1]


def test_update_job_by_a_non_editor_raises_permission_denied(team_world: TeamWorld) -> None:
    job = team_world.job_a

    with pytest.raises(PermissionDenied) as refused:
        update(job, team_world.hm_a, {"title": "Mine"})

    assert refused.value.detail == NOT_YOURS
    job.refresh_from_db()
    assert job.title == "Payments Backend Engineer"


def test_update_job_rolls_back_when_the_audience_fails(
    team_world: TeamWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = team_world.job_a
    monkeypatch.setattr(saving, "set_job_audience", Mock(side_effect=RuntimeError("boom")))

    with pytest.raises(RuntimeError, match="boom"):
        update(job, team_world.admin, {"title": "Mine"})

    job.refresh_from_db()
    assert job.title == "Payments Backend Engineer"
