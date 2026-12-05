"""Sparktal staff deleting a team in the Django admin: refused while any job lists it, soft-
deleted jobs included, as `delete_team` refuses it in the app."""

from typing import cast

import pytest
from django.test import Client
from django.utils import timezone

from apps.accounts.models import User
from apps.companies.models import Company, Team
from apps.companies.teams import TEAM_HAS_JOBS
from apps.companies.tests.factories import TeamFactory
from apps.jobs.tests.factories import JobFactory

pytestmark = pytest.mark.django_db

LIST_URL = "/admin/companies/team/"


@pytest.fixture
def staff_client(db: None) -> Client:
    User.objects.create_superuser(
        email="staff@sparktal.vn", password="pass-1234-word", full_name="Sparktal Staff"
    )
    client = Client()
    client.login(email="staff@sparktal.vn", password="pass-1234-word")
    return client


def _team(company: Company, name: str) -> Team:
    return cast(Team, TeamFactory(company=company, name=name))


def _delete_one(client: Client, team: Team) -> str:
    """Confirm the delete page of `team`; returns the page shown after it."""
    response = client.post(f"{LIST_URL}{team.pk}/delete/", {"post": "yes"}, follow=True)
    assert response.status_code == 200
    return response.content.decode()


def _delete_selected(client: Client, *teams: Team) -> str:
    """Confirm the "delete selected" action on `teams`; returns the page shown after it."""
    response = client.post(
        LIST_URL,
        {
            "action": "delete_selected",
            "_selected_action": [str(team.pk) for team in teams],
            "post": "yes",
        },
        follow=True,
    )
    assert response.status_code == 200
    return response.content.decode()


@pytest.mark.parametrize("deleted_job", [False, True], ids=["live_job", "soft_deleted_job"])
@pytest.mark.parametrize("path", ["delete_view", "delete_selected"])
def test_staff_cannot_delete_a_team_a_job_lists(
    staff_client: Client, company: Company, path: str, deleted_job: bool
) -> None:
    team = _team(company, "Payments")
    job = JobFactory(
        company=company,
        team=team,
        title="Payments Lead",
        deleted_at=timezone.now() if deleted_job else None,
    )
    assert list(job.teams.all()) == [team]

    page = (_delete_one if path == "delete_view" else _delete_selected)(staff_client, team)

    assert Team.objects.filter(pk=team.pk).exists()
    assert TEAM_HAS_JOBS in page
    assert "Payments Lead" in page


def test_delete_selected_refuses_the_whole_selection_when_one_team_has_jobs(
    staff_client: Client, company: Company
) -> None:
    listed = _team(company, "Payments")
    unlisted = _team(company, "Legal")
    JobFactory(company=company, team=listed)

    _delete_selected(staff_client, listed, unlisted)

    assert set(Team.objects.filter(company=company)) == {listed, unlisted}


@pytest.mark.parametrize("path", ["delete_view", "delete_selected"])
def test_staff_delete_a_team_no_job_lists(
    staff_client: Client, company: Company, path: str
) -> None:
    team = _team(company, "Legal")
    JobFactory(company=company, team=_team(company, "Payments"))

    (_delete_one if path == "delete_view" else _delete_selected)(staff_client, team)

    assert not Team.objects.filter(pk=team.pk).exists()
