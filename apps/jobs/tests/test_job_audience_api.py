"""Spec 2026-12-05 §5.3: who in the company may see a job is its teams and an explicit list of
members, written through the job form (`apps.jobs.viewers.set_job_audience`)."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from typing import Any, cast

import pytest
from django.db import connection, connections, transaction
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from apps.accounts.models import User, UserKind
from apps.accounts.tests.factories import UserFactory
from apps.companies.access import lock_company
from apps.companies.members import remove_member, set_locked
from apps.companies.models import Company, CompanyMembership, CompanyRole, Team
from apps.companies.tests.factories import CompanyFactory, CompanyMembershipFactory, TeamFactory
from apps.core.testing.errors import plain_errors
from apps.jobs.access import NOT_YOURS, can_view_job
from apps.jobs.models import (
    ChangeKind,
    ChangeStatus,
    Job,
    JobChangeRequest,
    JobStatus,
    JobViewer,
)
from apps.jobs.proposals import NOTHING_TO_CHANGE, editable_fields
from apps.jobs.serializers import JobSerializer
from apps.jobs.tests.conftest import TeamWorld
from apps.jobs.tests.factories import JobFactory, add_viewer, remove_viewer
from apps.jobs.viewers import (
    AUTHOR_OWN_TEAM,
    EMPTY_TEAM,
    NOT_IN_TEAMS,
    PICK_TEAM,
    PRIVATE_JOB_TEAM_MESSAGE,
)

pytestmark = pytest.mark.django_db

URL = "/api/v1/jobs"

ClientFor = Callable[[User], APIClient]


def _seat(user: User) -> str:
    return str(user.membership.pk)


def _seats(*users: User) -> set[str]:
    return {_seat(user) for user in users}


def _viewers(job: Job) -> set[str]:
    """Every viewer row of `job`, as membership ids; a duplicate row would fail the count."""
    memberships = JobViewer.objects.filter(job=job).values_list("membership_id", flat=True)
    rows = [str(pk) for pk in memberships]
    assert len(rows) == len(set(rows))
    return set(rows)


def _teams(job: Job) -> set[str]:
    return {str(pk) for pk in job.teams.values_list("pk", flat=True)}


def _ids(*teams: Team) -> list[str]:
    return [str(team.pk) for team in teams]


def _detail(job: Job) -> str:
    return f"{URL}/{job.pk}"


def _empty_team(name: str) -> str:
    return EMPTY_TEAM.format(team=name)


# Admin


def test_admin_creates_a_job_for_two_teams_with_chosen_people(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world

    response = client_for(w.admin).post(
        URL,
        {
            "title": "Platform Lead",
            "teams": _ids(w.team_a, w.team_b),
            "viewers": sorted(_seats(w.hm_a, w.hm_b)),
        },
        format="json",
    )

    assert response.status_code == 201, response.data
    job = Job.objects.get(pk=response.data["id"])
    assert _teams(job) == set(_ids(w.team_a, w.team_b))
    assert _viewers(job) == _seats(w.hm_a, w.hm_b)
    # Sorted by name: Growth before Payments.
    assert response.data["teams"] == [
        {"id": str(w.team_b.pk), "name": "Growth"},
        {"id": str(w.team_a.pk), "name": "Payments"},
    ]
    assert set(map(str, response.data["viewers"])) == _seats(w.hm_a, w.hm_b)
    assert "team" not in response.data


def test_admin_create_without_viewers_lists_every_member_of_the_teams(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world

    response = client_for(w.admin).post(
        URL, {"title": "Platform Lead", "teams": _ids(w.team_a, w.team_b)}, format="json"
    )

    assert response.status_code == 201, response.data
    job = Job.objects.get(pk=response.data["id"])
    # The admin is never listed: an admin sees every job by role.
    assert _viewers(job) == _seats(w.ta_publish, w.ta_draft, w.hm_a, w.hm_b)


def test_admin_adds_a_team_on_update_and_its_members_are_listed(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world
    remove_viewer(w.job_a, w.hm_a)

    response = client_for(w.admin).patch(
        _detail(w.job_a), {"teams": _ids(w.team_a, w.team_b)}, format="json"
    )

    assert response.status_code == 200, response.data
    assert _teams(w.job_a) == set(_ids(w.team_a, w.team_b))
    # Team A keeps the ticks it had (hm_a stays off); the new team B comes with everyone.
    assert _viewers(w.job_a) == _seats(w.ta_publish, w.ta_draft, w.hm_b)


def test_admin_removes_a_team_and_its_rows_go(team_world: TeamWorld, client_for: ClientFor) -> None:
    w = team_world
    add_viewer(w.job_b, w.hm_a)
    assert _teams(w.job_b) == set(_ids(w.team_a, w.team_b))

    response = client_for(w.admin).patch(_detail(w.job_b), {"teams": _ids(w.team_b)}, format="json")

    assert response.status_code == 200, response.data
    assert _teams(w.job_b) == {str(w.team_b.pk)}
    assert _viewers(w.job_b) == _seats(w.hm_b)
    assert not can_view_job(w.hm_a, w.job_b)


def test_viewer_outside_the_jobs_teams_is_refused(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world
    before = _viewers(w.job_a)

    response = client_for(w.admin).patch(
        _detail(w.job_a), {"viewers": sorted(_seats(w.hm_a, w.hm_b))}, format="json"
    )

    assert response.status_code == 400
    assert plain_errors(response.data) == {"viewers": [NOT_IN_TEAMS]}
    assert _viewers(w.job_a) == before
    assert _teams(w.job_a) == {str(w.team_a.pk)}


def test_admin_membership_as_viewer_is_refused(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world
    before = _viewers(w.job_a)

    response = client_for(w.admin).patch(
        _detail(w.job_a), {"viewers": sorted(_seats(w.hm_a, w.admin))}, format="json"
    )

    assert response.status_code == 400
    assert plain_errors(response.data) == {"viewers": [NOT_IN_TEAMS]}
    assert _viewers(w.job_a) == before


def test_team_left_with_nobody_is_refused(team_world: TeamWorld, client_for: ClientFor) -> None:
    w = team_world
    before = _viewers(w.job_b)

    response = client_for(w.admin).patch(
        _detail(w.job_b),
        {"teams": _ids(w.team_a, w.team_b), "viewers": [_seat(w.hm_b)]},
        format="json",
    )

    assert response.status_code == 400
    assert plain_errors(response.data) == {"viewers": [_empty_team("Payments")]}
    assert _teams(w.job_b) == {str(w.team_b.pk)}
    assert _viewers(w.job_b) == before


# Controller ruling (final review, F1): a chosen team needs a ticked viewer only when it has a
# non-admin member who could be ticked. A team with nobody to tick is accepted with no viewer;
# admins and the creator still see the job.


def test_creating_for_a_team_with_no_member_is_accepted(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    """Legal has nobody to tick, so it needs no viewer; Growth's member is listed as usual."""
    w = team_world
    empty = cast(Team, TeamFactory(company=w.company, name="Legal"))

    response = client_for(w.admin).post(
        URL, {"title": "Counsel", "teams": _ids(w.team_b, empty)}, format="json"
    )

    assert response.status_code == 201, response.data
    job = Job.objects.get(pk=response.data["id"])
    assert _teams(job) == set(_ids(w.team_b, empty))
    assert _viewers(job) == _seats(w.hm_b)


def _company_with_one_empty_team() -> tuple[User, Team]:
    """A company whose admin sits in no team and whose only team has no member."""
    company = cast(Company, CompanyFactory())
    team = cast(Team, TeamFactory(company=company, name="Legal"))
    admin = cast(
        CompanyMembership, CompanyMembershipFactory(company=company, role="admin", team=None)
    ).user
    return admin, team


def test_admin_creates_a_job_for_a_company_whose_only_team_has_no_member(
    client_for: ClientFor,
) -> None:
    admin, team = _company_with_one_empty_team()
    client = client_for(admin)

    left_out = client.post(URL, {"title": "Counsel", "teams": _ids(team)}, format="json")
    empty = client.post(
        URL, {"title": "Counsel", "teams": _ids(team), "viewers": []}, format="json"
    )

    for response in (left_out, empty):
        assert response.status_code == 201, response.data
        job = Job.objects.get(pk=response.data["id"])
        assert (_teams(job), _viewers(job)) == ({str(team.pk)}, set())
        assert can_view_job(admin, job)


def test_admin_saves_a_job_whose_team_lost_its_only_member(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    """hm_b was team B's only member; once they leave, job_b's team has nobody to tick."""
    w = team_world
    remove_member(w.hm_b.membership, actor=w.admin)
    assert _viewers(w.job_b) == set()

    response = client_for(w.admin).patch(
        _detail(w.job_b), {"teams": _ids(w.team_b), "viewers": []}, format="json"
    )

    assert response.status_code == 200, response.data
    assert (_teams(w.job_b), _viewers(w.job_b)) == ({str(w.team_b.pk)}, set())


def test_only_a_team_with_someone_to_tick_is_named_when_left_empty(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world
    empty = cast(Team, TeamFactory(company=w.company, name="Legal"))
    before = Job.objects.count()

    response = client_for(w.admin).post(
        URL, {"title": "Counsel", "teams": _ids(w.team_a, empty), "viewers": []}, format="json"
    )

    assert response.status_code == 400
    assert plain_errors(response.data) == {"viewers": [_empty_team("Payments")]}
    assert Job.objects.count() == before


def test_creator_cannot_be_unticked(team_world: TeamWorld, client_for: ClientFor) -> None:
    w = team_world  # job_a was created by ta_publish

    response = client_for(w.admin).patch(
        _detail(w.job_a), {"viewers": [_seat(w.hm_a)]}, format="json"
    )

    assert response.status_code == 200, response.data
    assert _viewers(w.job_a) == _seats(w.ta_publish, w.hm_a)
    assert set(map(str, response.data["viewers"])) == _seats(w.ta_publish, w.hm_a)
    assert response.data["creator_membership_id"] == _seat(w.ta_publish)


def test_company_without_teams_needs_none(client_for: ClientFor) -> None:
    company = cast(Company, CompanyFactory())
    admin = cast(
        CompanyMembership, CompanyMembershipFactory(company=company, role="admin", team=None)
    ).user
    client = client_for(admin)

    left_out = client.post(URL, {"title": "Idea"}, format="json")
    empty = client.post(URL, {"title": "Idea", "teams": []}, format="json")

    assert (left_out.status_code, empty.status_code) == (201, 201)
    for response in (left_out, empty):
        assert response.data["teams"] == []
        assert response.data["viewers"] == []
        assert response.data["creator_membership_id"] == str(admin.membership.pk)


def test_company_with_teams_needs_one(team_world: TeamWorld, client_for: ClientFor) -> None:
    w = team_world
    client = client_for(w.admin)
    before = Job.objects.count()

    left_out = client.post(URL, {"title": "Idea"}, format="json")
    empty = client.post(URL, {"title": "Idea", "teams": []}, format="json")
    emptied = client.patch(_detail(w.job_b), {"teams": []}, format="json")

    for response in (left_out, empty, emptied):
        assert response.status_code == 400
        assert plain_errors(response.data) == {"teams": [PICK_TEAM]}
    assert Job.objects.count() == before
    assert _teams(w.job_b) == {str(w.team_b.pk)}


def test_admin_cannot_move_a_members_draft_to_another_team(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world
    sent = cast(
        Job,
        JobFactory(
            company=w.company, created_by=w.ta_draft, status=JobStatus.SUBMITTED, published_at=None
        ),
    )
    client = client_for(w.admin)

    moved = client.patch(_detail(sent), {"teams": _ids(w.team_b)}, format="json")
    widened = client.patch(_detail(sent), {"teams": _ids(w.team_a, w.team_b)}, format="json")
    ticked = client.patch(
        _detail(sent),
        {"teams": _ids(w.team_a), "viewers": sorted(_seats(w.ta_draft, w.hm_a))},
        format="json",
    )

    for response in (moved, widened):
        assert response.status_code == 400
        assert plain_errors(response.data) == {"teams": [PRIVATE_JOB_TEAM_MESSAGE]}
    # The same team is no move: who is ticked in it can still change.
    assert ticked.status_code == 200, ticked.data
    assert _teams(sent) == {str(w.team_a.pk)}
    assert _viewers(sent) == _seats(w.ta_draft, w.hm_a)


def test_stale_viewer_is_refused_whole(team_world: TeamWorld, client_for: ClientFor) -> None:
    """The form was filled in, then a listed member left the company before it was saved."""
    w = team_world
    remove_viewer(w.job_a, w.hm_a)
    gone = _seat(w.ta_draft)
    remove_member(w.ta_draft.membership, actor=w.admin)
    before = _viewers(w.job_a)

    response = client_for(w.admin).patch(
        _detail(w.job_a), {"viewers": [_seat(w.hm_a), gone]}, format="json"
    )

    assert response.status_code == 400
    assert plain_errors(response.data) == {"viewers": [NOT_IN_TEAMS]}
    # Nothing written: hm_a, who was valid, was not added either.
    assert _viewers(w.job_a) == before
    assert _seat(w.hm_a) not in before


# The ruling after Task 1: a team with no viewer is legal stored data.


def _legacy_empty_team(w: TeamWorld) -> Job:
    """job_b lists team A as well, with nobody of team A ticked (as migration 0014 can leave)."""
    w.job_b.teams.add(w.team_a)
    return w.job_b


def test_an_ordinary_edit_keeps_a_team_with_no_viewer(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world
    job = _legacy_empty_team(w)
    before = _viewers(job)

    response = client_for(w.admin).patch(
        _detail(job), {"note_for_recruiters": "Prefer fintech"}, format="json"
    )

    assert response.status_code == 200, response.data
    assert _teams(job) == set(_ids(w.team_a, w.team_b))
    assert _viewers(job) == before


def test_writing_the_audience_must_fill_a_team_with_no_viewer(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world
    job = _legacy_empty_team(w)
    client = client_for(w.admin)

    by_viewers = client.patch(_detail(job), {"viewers": [_seat(w.hm_b)]}, format="json")
    by_teams = client.patch(_detail(job), {"teams": _ids(w.team_a, w.team_b)}, format="json")

    for response in (by_viewers, by_teams):
        assert response.status_code == 400
        assert plain_errors(response.data) == {"viewers": [_empty_team("Payments")]}
    assert _viewers(job) == _seats(w.hm_b)

    ticked = client.patch(_detail(job), {"viewers": sorted(_seats(w.hm_a, w.hm_b))}, format="json")
    assert ticked.status_code == 200, ticked.data
    assert _viewers(job) == _seats(w.hm_a, w.hm_b)


# The author (a Talent Acquisition member)


def test_author_create_is_own_team_with_chosen_teammates(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world

    picked = client_for(w.ta_publish).post(
        URL, {"title": "Payments Analyst", "viewers": [_seat(w.hm_a)]}, format="json"
    )
    everyone = client_for(w.ta_publish).post(URL, {"title": "Payments Analyst"}, format="json")

    assert (picked.status_code, everyone.status_code) == (201, 201)
    job = Job.objects.get(pk=picked.data["id"])
    assert _teams(job) == {str(w.team_a.pk)}
    # The author is listed whatever was sent.
    assert _viewers(job) == _seats(w.ta_publish, w.hm_a)
    assert picked.data["creator_membership_id"] == _seat(w.ta_publish)
    assert _viewers(Job.objects.get(pk=everyone.data["id"])) == _seats(
        w.ta_publish, w.ta_draft, w.hm_a
    )


def test_author_teams_input_is_ignored(team_world: TeamWorld, client_for: ClientFor) -> None:
    w = team_world
    client = client_for(w.ta_publish)

    created = client.post(URL, {"title": "Idea", "teams": _ids(w.team_b)}, format="json")
    patched = client.patch(_detail(w.job_a), {"teams": _ids(w.team_b)}, format="json")

    assert (created.status_code, patched.status_code) == (201, 200)
    job = Job.objects.get(pk=created.data["id"])
    assert _teams(job) == {str(w.team_a.pk)}
    assert _viewers(job) == _seats(w.ta_publish, w.ta_draft, w.hm_a)
    assert _teams(w.job_a) == {str(w.team_a.pk)}
    assert _viewers(w.job_a) == _seats(w.ta_publish, w.ta_draft, w.hm_a)


def test_author_cannot_name_other_team_member(team_world: TeamWorld, client_for: ClientFor) -> None:
    w = team_world
    client = client_for(w.ta_publish)
    before_jobs = Job.objects.count()
    before = _viewers(w.job_a)

    created = client.post(URL, {"title": "Idea", "viewers": [_seat(w.hm_b)]}, format="json")
    patched = client.patch(
        _detail(w.job_a), {"viewers": sorted(_seats(w.hm_a, w.hm_b))}, format="json"
    )

    for response in (created, patched):
        assert response.status_code == 400
        assert plain_errors(response.data) == {"viewers": [AUTHOR_OWN_TEAM]}
    assert Job.objects.count() == before_jobs
    assert _viewers(w.job_a) == before


def test_author_changes_only_own_team_rows(team_world: TeamWorld, client_for: ClientFor) -> None:
    w = team_world
    add_viewer(w.job_a, w.hm_b)  # the admin shared job_a with team B too

    response = client_for(w.ta_publish).patch(
        _detail(w.job_a), {"viewers": [_seat(w.hm_a)]}, format="json"
    )

    assert response.status_code == 200, response.data
    assert _teams(w.job_a) == set(_ids(w.team_a, w.team_b))
    # Team A is now the author and hm_a; team B's row is the admin's and stays.
    assert _viewers(w.job_a) == _seats(w.ta_publish, w.hm_a, w.hm_b)


def test_an_authors_ordinary_edit_leaves_a_legacy_job_without_teams_as_it_is(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    """A posted job from before the company had teams has no team and no viewer; its author
    was put in a team since. Editing its text shares it with nobody."""
    w = team_world
    legacy = cast(Job, JobFactory(company=w.company, created_by=w.ta_publish, team__share=False))
    assert (_teams(legacy), _viewers(legacy)) == (set(), set())

    response = client_for(w.ta_publish).patch(
        _detail(legacy), {"note_for_recruiters": "Prefer fintech"}, format="json"
    )

    assert response.status_code == 200, response.data
    assert (_teams(legacy), _viewers(legacy)) == (set(), set())


def test_an_authors_viewers_on_a_legacy_job_without_teams_are_ignored(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    """The legacy job above, with `viewers` sent: it has no team, so none is the author's own
    and they have no rows to replace (only an admin puts a team on a job). What they send is
    left aside, the save goes through, and the job stays shared with nobody."""
    w = team_world
    legacy = cast(Job, JobFactory(company=w.company, created_by=w.ta_publish, team__share=False))
    assert (_teams(legacy), _viewers(legacy)) == (set(), set())

    response = client_for(w.ta_publish).patch(
        _detail(legacy), {"viewers": sorted(_seats(w.ta_publish, w.hm_a))}, format="json"
    )

    assert response.status_code == 200, response.data
    assert (_teams(legacy), _viewers(legacy)) == (set(), set())
    assert response.data["teams"] == []
    assert response.data["viewers"] == []


def test_author_viewers_on_a_job_outside_their_team_are_ignored(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    """Only an admin puts a team on a job: an author whose team is not one of the job's has no
    rows there to replace, so what they send is left aside and the save goes through."""
    w = team_world
    job = cast(Job, JobFactory(company=w.company, created_by=w.ta_publish, team=w.team_b))
    before = _viewers(job)

    response = client_for(w.ta_publish).patch(
        _detail(job), {"viewers": sorted(_seats(w.ta_draft, w.hm_a))}, format="json"
    )

    assert response.status_code == 200, response.data
    assert _teams(job) == {str(w.team_b.pk)}
    assert _viewers(job) == before
    assert not before & _seats(w.ta_publish, w.ta_draft, w.hm_a)


def test_an_author_is_not_held_to_another_teams_empty_list(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    """Team B is on job_a with nobody of it listed. The author can only fix their own team, so
    only that one is checked for them; an admin writing the list must fill both."""
    w = team_world
    w.job_a.teams.add(w.team_b)
    payload = {"viewers": [_seat(w.hm_a)]}

    by_author = client_for(w.ta_publish).patch(_detail(w.job_a), payload, format="json")

    assert by_author.status_code == 200, by_author.data
    assert _teams(w.job_a) == set(_ids(w.team_a, w.team_b))
    assert _viewers(w.job_a) == _seats(w.ta_publish, w.hm_a)

    by_admin = client_for(w.admin).patch(_detail(w.job_a), payload, format="json")

    assert by_admin.status_code == 400
    assert plain_errors(by_admin.data) == {"viewers": [_empty_team("Growth")]}
    assert _viewers(w.job_a) == _seats(w.ta_publish, w.hm_a)


def test_a_viewer_from_another_company_is_refused(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world
    foreign = cast(
        CompanyMembership,
        CompanyMembershipFactory(company=CompanyFactory(), role=CompanyRole.HIRING_MANAGER),
    )
    before = _viewers(w.job_a)

    response = client_for(w.admin).patch(
        _detail(w.job_a), {"viewers": [_seat(w.hm_a), str(foreign.pk)]}, format="json"
    )

    assert response.status_code == 400
    assert plain_errors(response.data) == {"viewers": [NOT_IN_TEAMS]}
    assert _viewers(w.job_a) == before
    assert _teams(w.job_a) == {str(w.team_a.pk)}


def test_author_reads_only_own_team_viewers(team_world: TeamWorld, client_for: ClientFor) -> None:
    w = team_world
    add_viewer(w.job_a, w.hm_b)

    as_author = client_for(w.ta_publish).get(_detail(w.job_a)).data
    as_admin = client_for(w.admin).get(_detail(w.job_a)).data

    assert set(map(str, as_author["viewers"])) == _seats(w.ta_publish, w.ta_draft, w.hm_a)
    assert set(map(str, as_admin["viewers"])) == _seats(w.ta_publish, w.ta_draft, w.hm_a, w.hm_b)
    # Both see which teams the job is in.
    assert (
        as_author["teams"]
        == as_admin["teams"]
        == [
            {"id": str(w.team_b.pk), "name": "Growth"},
            {"id": str(w.team_a.pk), "name": "Payments"},
        ]
    )


def test_author_without_posting_rights_cannot_change_viewers_once_posted(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world
    posted = cast(Job, JobFactory(company=w.company, created_by=w.ta_draft))
    before = _viewers(posted)

    response = client_for(w.ta_draft).patch(
        _detail(posted), {"viewers": [_seat(w.ta_draft)]}, format="json"
    )

    assert response.status_code == 403
    assert response.data["detail"] == NOT_YOURS
    assert _viewers(posted) == before


def test_hiring_manager_cannot_write_the_audience(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world
    client = client_for(w.hm_a)
    before = _viewers(w.job_a)

    patched = client.patch(_detail(w.job_a), {"viewers": [_seat(w.hm_a)]}, format="json")
    created = client.post(URL, {"title": "Idea", "viewers": [_seat(w.hm_a)]}, format="json")

    assert (patched.status_code, created.status_code) == (403, 403)
    assert _viewers(w.job_a) == before


# Proposals


def test_proposals_of_people_who_lost_the_job_are_withdrawn(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world
    lost = JobChangeRequest.objects.create(job=w.job_a, requested_by=w.hm_a, kind=ChangeKind.CLOSE)
    kept = JobChangeRequest.objects.create(
        job=w.job_a, requested_by=w.ta_draft, kind=ChangeKind.CLOSE
    )

    response = client_for(w.admin).patch(
        _detail(w.job_a), {"viewers": [_seat(w.ta_draft)]}, format="json"
    )

    assert response.status_code == 200, response.data
    lost.refresh_from_db()
    kept.refresh_from_db()
    assert (lost.status, kept.status) == (ChangeStatus.WITHDRAWN, ChangeStatus.PENDING)


def test_a_locked_authors_proposal_survives_an_audience_change(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    """Sparktal locked job_a's author. A lock changes nothing about who sees a job (the creator
    still does), so their pending proposal is not withdrawn when the admin changes the list."""
    w = team_world
    proposal = JobChangeRequest.objects.create(
        job=w.job_a, requested_by=w.ta_publish, kind=ChangeKind.CLOSE
    )
    set_locked(w.ta_publish.membership, locked=True)
    w.ta_publish.refresh_from_db()
    assert can_view_job(w.ta_publish, w.job_a)

    response = client_for(w.admin).patch(
        _detail(w.job_a), {"viewers": [_seat(w.hm_a)]}, format="json"
    )

    assert response.status_code == 200, response.data
    proposal.refresh_from_db()
    assert proposal.status == ChangeStatus.PENDING


def test_withdrawing_lost_proposals_does_not_query_per_requester(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world
    client = client_for(w.admin)
    keep = {"viewers": sorted(_seats(w.ta_draft, w.hm_a))}

    def patch_queries() -> int:
        with CaptureQueriesContext(connection) as queries:
            assert client.patch(_detail(w.job_a), keep, format="json").status_code == 200
        return len(queries.captured_queries)

    JobChangeRequest.objects.create(job=w.job_a, requested_by=w.hm_a, kind=ChangeKind.CLOSE)
    one = patch_queries()
    JobChangeRequest.objects.create(job=w.job_a, requested_by=w.ta_draft, kind=ChangeKind.CLOSE)
    two = patch_queries()

    assert two == one
    assert set(JobChangeRequest.objects.filter(job=w.job_a).values_list("status", flat=True)) == {
        ChangeStatus.PENDING
    }


def test_proposal_cannot_carry_teams_or_viewers(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world
    posted = cast(Job, JobFactory(company=w.company, created_by=w.ta_draft))
    url = f"{_detail(posted)}/change-requests"
    client = client_for(w.ta_draft)
    audience = {"teams": _ids(w.team_b), "viewers": [_seat(w.hm_b)]}

    only_audience = client.post(url, {"kind": "edit", "changes": audience}, format="json")
    with_title = client.post(
        url, {"kind": "edit", "changes": {**audience, "title": "Staff Engineer"}}, format="json"
    )

    assert {"teams", "viewers", "team"}.isdisjoint(editable_fields())
    assert only_audience.status_code == 400
    assert plain_errors(only_audience.data) == {"changes": [NOTHING_TO_CHANGE]}
    assert with_title.status_code == 201
    assert JobChangeRequest.objects.get(pk=with_title.data["id"]).changes == {
        "title": "Staff Engineer"
    }


# What is read back


def test_job_list_and_ops_payloads_have_team_names(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world
    add_viewer(w.job_a, w.hm_b)
    staff = cast(User, UserFactory(email="ops@sparktal.com", kind=UserKind.STAFF, is_staff=True))
    ops = client_for(staff)

    rows = client_for(w.admin).get(URL).json()["results"]
    listed = next(row for row in rows if row["id"] == str(w.job_a.pk))
    queue = ops.get("/api/v1/ops/jobs", {"status": "active"}).json()["results"]
    queued = next(row for row in queue if row["id"] == str(w.job_a.pk))
    detail = ops.get(f"/api/v1/ops/jobs/{w.job_a.pk}").json()

    for payload in (listed, queued, detail):
        assert payload["team_names"] == ["Growth", "Payments"]
        assert "team_name" not in payload
        assert "teams" not in payload
        assert "viewers" not in payload


# Session, user, membership, the job (with its creator's seat), its teams and its viewers.
DETAIL_QUERIES = 6


def test_job_detail_query_count_does_not_grow_with_viewers(
    django_assert_max_num_queries: Any, team_world: TeamWorld, client_for: ClientFor
) -> None:
    w = team_world
    client = client_for(w.admin)
    client.get(_detail(w.job_a))  # the session, once

    with django_assert_max_num_queries(DETAIL_QUERIES):
        client.get(_detail(w.job_a))
    for index in range(8):
        member = CompanyMembershipFactory(
            company=w.company,
            role=CompanyRole.HIRING_MANAGER,
            team=w.team_b if index % 2 else w.team_a,
        )
        add_viewer(w.job_a, member.user)
    with django_assert_max_num_queries(DETAIL_QUERIES):
        body = client.get(_detail(w.job_a)).json()

    assert len(body["viewers"]) == 3 + 8
    assert len(body["teams"]) == 2


def test_job_detail_query_count_for_a_viewer_does_not_grow_with_viewers(
    django_assert_max_num_queries: Any, team_world: TeamWorld, client_for: ClientFor
) -> None:
    """The same budget for hm_a, a listed non-admin, who reads only their own team's rows."""
    w = team_world
    client = client_for(w.hm_a)
    client.get(_detail(w.job_a))  # the session, once

    with django_assert_max_num_queries(DETAIL_QUERIES):
        client.get(_detail(w.job_a))
    for index in range(8):
        member = CompanyMembershipFactory(
            company=w.company,
            role=CompanyRole.HIRING_MANAGER,
            team=w.team_b if index % 2 else w.team_a,
        )
        add_viewer(w.job_a, member.user)
    with django_assert_max_num_queries(DETAIL_QUERIES):
        response = client.get(_detail(w.job_a))

    assert response.status_code == 200
    body = response.json()
    assert len(body["viewers"]) == 3 + 4  # team A's rows only
    assert len(body["teams"]) == 2


@pytest.mark.django_db(transaction=True)
def test_concurrent_saves_leave_one_list() -> None:
    """Two admins save the same job's list at once. The company lock queues the second behind
    the first, so it reads the list the first left and replaces it whole: no duplicate row, no
    IntegrityError, and the second list is what stays."""
    company = cast(Company, CompanyFactory())
    team = cast(Team, TeamFactory(company=company, name="Payments"))

    def member(role: str, team: Team | None = None) -> User:
        return cast(
            CompanyMembership, CompanyMembershipFactory(company=company, role=role, team=team)
        ).user

    first, second = member(CompanyRole.ADMIN), member(CompanyRole.ADMIN)
    author = member(CompanyRole.TALENT_ACQUISITION, team)
    hm_one, hm_two = (member(CompanyRole.HIRING_MANAGER, team) for _ in range(2))
    job = cast(Job, JobFactory(company=company, created_by=author))
    attempting = Event()

    def save(actor: User, viewers: list[User]) -> None:
        serializer = JobSerializer(
            Job.objects.get(pk=job.pk),
            data={"viewers": [_seat(user) for user in viewers]},
            partial=True,
            context={"request": SimpleNamespace(user=actor)},
        )
        assert serializer.is_valid(), serializer.errors
        serializer.save()

    def second_save() -> None:
        # A separate database connection, as for a concurrent HTTP request.
        def observe(
            execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
        ) -> Any:
            if 'FROM "companies_company"' in sql and "FOR UPDATE" in sql:
                attempting.set()
            return execute(sql, params, many, context)

        try:
            actor = User.objects.select_related("membership").get(pk=second.pk)
            with connection.execute_wrapper(observe):
                save(actor, [hm_two])
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with transaction.atomic():
            lock_company(company.pk)
            future = executor.submit(second_save)
            assert attempting.wait(5), "The second save never reached the company lock"
            assert not future.done(), "The second save did not wait for the first"
            save(User.objects.select_related("membership").get(pk=first.pk), [hm_one, hm_two])
        future.result(timeout=5)

    assert _viewers(job) == _seats(author, hm_two)
