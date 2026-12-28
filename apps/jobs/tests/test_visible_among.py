"""`visible_among`: the view rule asked only about the jobs in hand, and the `duplicate_owner`
mask of every list that relies on it."""

from collections.abc import Callable
from datetime import timedelta
from typing import Any, cast
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.request import Request
from rest_framework.test import APIClient, APIRequestFactory

from apps.accounts.models import User
from apps.candidates.api import JobApplicationListView
from apps.candidates.models import Application, Stage
from apps.candidates.tests.factories import ApplicationFactory
from apps.companies.models import CompanyRole
from apps.companies.tests.factories import CompanyMembershipFactory
from apps.jobs.access import visible_among
from apps.jobs.models import Job, JobStatus
from apps.jobs.tests.conftest import TeamWorld
from apps.jobs.tests.factories import JobFactory

pytestmark = pytest.mark.django_db

ClientFor = Callable[[User], APIClient]
# `duplicate_owner` of each row a list renders, by application id.
Owners = dict[str, dict[str, Any] | None]


def test_each_user_gets_the_visible_part_of_what_they_ask_about(team_world: TeamWorld) -> None:
    world = team_world
    draft = JobFactory(
        company=world.company,
        team=world.team_a,
        created_by=world.ta_draft,
        status=JobStatus.DRAFT,
    )
    deleted = JobFactory(company=world.company, created_by=world.admin, deleted_at=timezone.now())
    foreign = JobFactory()
    outsider = CompanyMembershipFactory(company=foreign.company, role=CompanyRole.ADMIN).user
    asked = [world.job_a.pk, world.job_b.pk, draft.pk, deleted.pk, foreign.pk, uuid4()]

    # Another person's draft and a deleted job are hidden from the admin too.
    assert visible_among(world.admin, asked) == {world.job_a.pk, world.job_b.pk}
    # The creator sees their draft; as a listed viewer, their team's posted job.
    assert visible_among(world.ta_draft, asked) == {world.job_a.pk, draft.pk}
    assert visible_among(world.hm_a, asked) == {world.job_a.pk}
    assert visible_among(world.hm_b, asked) == {world.job_b.pk}
    assert visible_among(outsider, asked) == {foreign.pk}
    assert visible_among(None, asked) == set()


def test_only_the_ids_asked_about_come_back(team_world: TeamWorld) -> None:
    world = team_world
    once_and_again = (pk for pk in [world.job_a.pk, world.job_a.pk])

    assert visible_among(world.admin, once_and_again) == {world.job_a.pk}


def test_no_ids_means_no_query(team_world: TeamWorld, django_assert_num_queries: Any) -> None:
    admin = User.objects.get(pk=team_world.admin.pk)  # membership not loaded yet

    with django_assert_num_queries(0):
        assert visible_among(admin, []) == set()


def _copy(first: Application, job: Job) -> Application:
    """The same person, sent again later to `job`."""
    return cast(
        Application,
        ApplicationFactory(
            job=job,
            candidate__full_name=first.candidate.full_name,
            is_duplicate=True,
            duplicate_of=first,
            submitted_at=first.submitted_at + timedelta(days=3),
        ),
    )


def _review_queue(client: APIClient, job: Job) -> Owners:
    rows = client.get("/api/v1/applications/review-queue").json()
    return {row["id"]: row["duplicate_owner"] for row in rows}


def _company_queue(client: APIClient, job: Job) -> Owners:
    rows = client.get("/api/v1/company/queue").json()["rows"]
    return {
        row["application_id"]: row["detail"]["duplicate_owner"]
        for row in rows
        if row["kind"] == "duplicate"
    }


def _pipeline(client: APIClient, job: Job) -> Owners:
    rows = client.get(f"/api/v1/jobs/{job.pk}/pipeline").json()["applications"]
    return {row["id"]: row["duplicate_owner"] for row in rows}


def _job_applications(client: APIClient, job: Job) -> Owners:
    rows = client.get(f"/api/v1/jobs/{job.pk}/applications").json()["results"]
    return {row["id"]: row["duplicate_owner"] for row in rows}


@pytest.mark.parametrize("read", [_review_queue, _company_queue, _pipeline, _job_applications])
def test_the_owners_stage_is_shown_only_to_who_sees_the_first_job(
    read: Callable[[APIClient, Job], Owners], team_world: TeamWorld, client_for: ClientFor
) -> None:
    world = team_world
    # The row is on job_b; the first submission is on job_a, which team B's manager cannot see.
    copy = str(_copy(world.application_a, world.job_b).pk)

    by_manager = read(client_for(world.hm_b), world.job_b)[copy]
    by_admin = read(client_for(world.admin), world.job_b)[copy]

    assert by_manager is not None
    assert by_admin is not None
    assert (by_manager["recruiter_nickname"], by_manager["stage"]) == (
        world.recruiter.nickname,
        None,
    )
    assert by_admin["stage"] == Stage.NEW


def test_each_page_of_the_applications_list_asks_about_its_own_rows(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    world = team_world
    other_job = JobFactory(company=world.company, created_by=world.admin)
    other_first = cast(Application, ApplicationFactory(job=other_job, stage=Stage.SCREEN))
    expected = {
        str(_copy(first, world.job_b).pk): str(first.stage)
        for first in (world.application_a, other_first)
    }
    client = client_for(world.admin)
    url = f"/api/v1/jobs/{world.job_b.pk}/applications"

    seen: dict[str, str] = {}
    for page in (1, 2):
        [row] = client.get(url, {"page_size": 1, "page": page}).json()["results"]
        seen[row["id"]] = row["duplicate_owner"]["stage"]

    assert seen == expected


def test_the_applications_list_asks_once_however_many_duplicates_it_shows(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    world = team_world
    client = client_for(world.hm_b)  # not an admin: the view rule needs their team and listings
    first_on_b = cast(Application, ApplicationFactory(job=world.job_b))

    def queries(expected_rows: int) -> int:
        with CaptureQueriesContext(connection) as captured:
            owners = _job_applications(client, world.job_b)
        assert len([owner for owner in owners.values() if owner]) == expected_rows
        return len(captured)

    _copy(world.application_a, world.job_b)
    queries(1)  # what is loaded once per process or user is loaded now
    with_one = queries(1)
    _copy(first_on_b, world.job_b)

    assert queries(2) == with_one


def test_the_applications_view_computes_the_visible_jobs_only_for_a_list(
    team_world: TeamWorld, django_assert_num_queries: Any
) -> None:
    world = team_world
    row = _copy(world.application_a, world.job_b)
    request = Request(APIRequestFactory().get("/"))
    request.user = world.hm_b
    view = JobApplicationListView(request=request, format_kwarg=None, kwargs={})

    with django_assert_num_queries(0):
        one = view.get_serializer(row, context={"request": request, "mark": 1})
        given = view.get_serializer([row], many=True, context={"visible_job_ids": {row.pk}})
    listed = view.get_serializer([row], many=True, context={"mark": 1})

    assert one.context == {"request": request, "mark": 1}
    assert given.context == {"visible_job_ids": {row.pk}}
    assert listed.context == {"mark": 1, "visible_job_ids": set()}
