"""Spec 2026-12-05 §5.3: a job's teams and viewers, as `apps.jobs.viewers` writes and reads them.
The API rules of `set_job_audience` are in `test_job_audience_api.py`."""

from collections.abc import Callable

import pytest
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.companies.models import Team
from apps.jobs.models import Job
from apps.jobs.tests.conftest import TeamWorld
from apps.jobs.tests.factories import add_viewer
from apps.jobs.viewers import (
    EMPTY_TEAM,
    creator_membership_id,
    set_job_audience,
    visible_viewer_ids,
)

pytestmark = pytest.mark.django_db

URL = "/api/v1/jobs"

ClientFor = Callable[[User], APIClient]


def _viewer_emails(job: Job) -> list[str]:
    """Every viewer row of `job`, duplicates kept, so a second row would show."""
    return sorted(job.viewers.values_list("membership__user__email", flat=True))


def _teams(job: Job) -> list[Team]:
    return list(job.teams.all())


def _emails(*users: User) -> list[str]:
    return sorted(user.email for user in users)


def test_new_job_through_the_api_gets_its_authors_team_and_teammates(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world
    by_member = client_for(w.ta_publish).post(
        URL, {"title": "Payments Data Analyst", "intent": "save"}, format="json"
    )
    by_admin = client_for(w.admin).post(
        URL,
        {"title": "Growth Analyst", "teams": [str(w.team_b.pk)], "intent": "save"},
        format="json",
    )

    assert (by_member.status_code, by_admin.status_code) == (201, 201)
    member_job = Job.objects.get(pk=by_member.json()["id"])
    assert _teams(member_job) == [w.team_a]
    assert _viewer_emails(member_job) == _emails(w.ta_publish, w.ta_draft, w.hm_a)
    admin_job = Job.objects.get(pk=by_admin.json()["id"])
    assert _teams(admin_job) == [w.team_b]
    assert _viewer_emails(admin_job) == _emails(w.hm_b)


def test_admin_moving_a_job_to_another_team_swaps_the_viewers(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world
    job = w.job_a

    response = client_for(w.admin).patch(
        f"{URL}/{job.pk}", {"teams": [str(w.team_b.pk)]}, format="json"
    )

    assert response.status_code == 200
    assert _teams(job) == [w.team_b]
    # The creator's team left the job, so the creator is no longer a viewer either: they see
    # their own job as its creator.
    assert _viewer_emails(job) == _emails(w.hm_b)


def test_a_call_that_changes_neither_teams_nor_viewers_writes_nothing(
    team_world: TeamWorld,
) -> None:
    """Even on a job whose team has nobody ticked: an ordinary edit is never refused."""
    w = team_world
    job = w.job_b
    job.teams.add(w.team_a)

    set_job_audience(job, actor=w.admin, team_ids=None, viewer_ids=None, created=False)

    assert set(_teams(job)) == {w.team_a, w.team_b}
    assert _viewer_emails(job) == _emails(w.hm_b)


def test_a_refused_call_writes_nothing(team_world: TeamWorld) -> None:
    w = team_world
    job = w.job_b

    with pytest.raises(ValidationError) as refused:
        set_job_audience(
            job,
            actor=w.admin,
            team_ids=[w.team_a.pk, w.team_b.pk],
            viewer_ids=[w.hm_b.membership.pk],
            created=False,
        )

    assert refused.value.detail == {"viewers": [EMPTY_TEAM.format(team="Payments")]}
    assert _teams(job) == [w.team_b]
    assert _viewer_emails(job) == _emails(w.hm_b)


def test_visible_viewer_ids_are_all_for_an_admin_and_own_teams_for_anyone_else(
    team_world: TeamWorld,
) -> None:
    w = team_world
    add_viewer(w.job_a, w.hm_b)
    team_a = {u.membership.pk for u in (w.ta_publish, w.ta_draft, w.hm_a)}

    assert set(visible_viewer_ids(w.job_a, w.admin)) == {*team_a, w.hm_b.membership.pk}
    assert set(visible_viewer_ids(w.job_a, w.ta_publish)) == team_a
    assert visible_viewer_ids(w.job_a, w.hm_b) == [w.hm_b.membership.pk]


def test_creator_membership_id_is_the_creators_seat_in_the_jobs_company(
    team_world: TeamWorld,
) -> None:
    w = team_world

    assert creator_membership_id(w.job_a) == w.ta_publish.membership.pk
    assert creator_membership_id(w.job_b) == w.admin.membership.pk
    w.job_a.created_by = None
    assert creator_membership_id(w.job_a) is None


def test_add_viewer_refuses_an_admin(team_world: TeamWorld) -> None:
    with pytest.raises(AssertionError, match="is an admin"):
        add_viewer(team_world.job_a, team_world.admin)
    assert not team_world.job_a.viewers.filter(membership__user=team_world.admin).exists()
