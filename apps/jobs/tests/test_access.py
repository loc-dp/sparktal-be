from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

import pytest
from django.utils import timezone

from apps.accounts.models import User
from apps.companies.members import update_member
from apps.companies.models import Company, CompanyMembership, CompanyRole
from apps.companies.tests.factories import CompanyMembershipFactory
from apps.jobs.access import can_change_job, can_view_job, jobs_visible_to, members_who_can_view
from apps.jobs.models import PRIVATE_STATUSES, Job, JobStatus
from apps.jobs.tests.conftest import TeamWorld
from apps.jobs.tests.factories import JobFactory, add_viewer, remove_viewer

pytestmark = pytest.mark.django_db


def test_admin_sees_every_teams_jobs_and_a_member_only_their_own(team_world: TeamWorld) -> None:
    world = team_world

    assert set(jobs_visible_to(world.admin)) == {world.job_a, world.job_b}
    for member in (world.ta_publish, world.ta_draft, world.hm_a):
        assert list(jobs_visible_to(member)) == [world.job_a]
        assert can_view_job(member, world.job_a)
        assert not can_view_job(member, world.job_b)
    assert list(jobs_visible_to(world.hm_b)) == [world.job_b]
    assert not can_view_job(world.hm_b, world.job_a)


def test_a_hiring_manager_sees_their_teams_jobs_but_changes_none(team_world: TeamWorld) -> None:
    assert can_view_job(team_world.hm_a, team_world.job_a)
    assert not can_change_job(team_world.hm_a, team_world.job_a)
    assert can_change_job(team_world.admin, team_world.job_a)
    assert can_change_job(team_world.ta_publish, team_world.job_a)


def test_a_job_with_no_team_is_for_admins_only(team_world: TeamWorld) -> None:
    world = team_world
    teamless = cast(Job, JobFactory(company=world.company, team=None, created_by=world.admin))

    assert can_view_job(world.admin, teamless)
    for member in (world.ta_publish, world.ta_draft, world.hm_a, world.hm_b):
        assert not can_view_job(member, teamless)
        assert teamless not in jobs_visible_to(member)


def test_a_deleted_job_is_hidden_from_everyone(team_world: TeamWorld) -> None:
    world = team_world
    Job.objects.filter(pk=world.job_a.pk).update(deleted_at=timezone.now())
    world.job_a.refresh_from_db()

    for member in (world.admin, world.ta_publish, world.hm_a):
        assert not can_view_job(member, world.job_a)
        assert world.job_a not in jobs_visible_to(member)


def test_other_companies_and_recruiters_see_nothing(
    company: Company, other_company_admin: User, recruiter_user: User
) -> None:
    job = JobFactory(company=company)

    assert list(jobs_visible_to(other_company_admin)) == []
    assert list(jobs_visible_to(recruiter_user)) == []
    assert list(jobs_visible_to(None)) == []
    assert not can_view_job(other_company_admin, job)
    assert not can_view_job(recruiter_user, job)
    assert not can_view_job(None, job)


# --- Spec 2026-12-05 §5.3: who sees a job is the creator, the role, and the job's viewer list.


def _job(world: TeamWorld, creator: User, status: str, **kwargs: object) -> Job:
    return cast(
        Job,
        JobFactory(
            company=world.company,
            created_by=creator,
            status=status,
            title=f"{status} by {creator.email}",
            **kwargs,
        ),
    )


def test_listed_member_sees_a_posted_job(team_world: TeamWorld) -> None:
    world = team_world
    for status in (JobStatus.PENDING, JobStatus.ACTIVE, JobStatus.CLOSED):
        job = _job(world, world.admin, status, team=world.team_b)
        add_viewer(job, world.hm_a)

        assert can_view_job(world.hm_a, job), status
        assert job in jobs_visible_to(world.hm_a), status


def test_unlisted_teammate_does_not(team_world: TeamWorld) -> None:
    world = team_world
    remove_viewer(world.job_a, world.hm_a)

    # Still in the job's team, and the job still lists it, but nobody ticked them.
    assert world.hm_a.membership.team == world.team_a
    assert list(world.job_a.teams.all()) == [world.team_a]
    assert not can_view_job(world.hm_a, world.job_a)
    assert world.job_a not in jobs_visible_to(world.hm_a)
    assert can_view_job(world.ta_draft, world.job_a)


def test_can_view_job_is_one_query_for_a_listed_member(
    team_world: TeamWorld, django_assert_max_num_queries: Callable[..., Any]
) -> None:
    """The docstring's contract: with `membership` loaded, the viewer lookup is the only query."""
    hm = User.objects.select_related("membership").get(pk=team_world.hm_a.pk)
    job = Job.objects.get(pk=team_world.job_a.pk)

    with django_assert_max_num_queries(1):
        assert can_view_job(hm, job)


def test_listed_member_does_not_see_a_draft_or_a_submitted_job(team_world: TeamWorld) -> None:
    world = team_world
    for status in PRIVATE_STATUSES:
        job = _job(world, world.ta_draft, status)
        assert job.viewers.filter(membership=world.hm_a.membership).exists()

        assert not can_view_job(world.hm_a, job), status
        assert job not in jobs_visible_to(world.hm_a), status


def test_creator_sees_own_job_in_every_status(team_world: TeamWorld) -> None:
    world = team_world
    for status in JobStatus.values:
        job = _job(world, world.ta_draft, status)
        remove_viewer(job, world.ta_draft)

        assert can_view_job(world.ta_draft, job), status
        assert job in jobs_visible_to(world.ta_draft), status


def test_creator_keeps_own_job_after_team_move(team_world: TeamWorld) -> None:
    world = team_world
    posted = world.job_a  # created by ta_publish, in team A

    update_member(world.ta_publish.membership, team=world.team_b)
    mover = User.objects.get(pk=world.ta_publish.pk)

    assert not posted.viewers.filter(membership__user=mover).exists()
    assert can_view_job(mover, posted)
    assert posted in jobs_visible_to(mover)


def test_admin_sees_all_but_others_drafts(team_world: TeamWorld) -> None:
    world = team_world
    others = {status: _job(world, world.ta_draft, status) for status in JobStatus.values}
    own_draft = _job(world, world.admin, JobStatus.DRAFT, team=world.team_b)
    teamless = _job(world, world.admin, JobStatus.ACTIVE, team=None)

    visible = set(jobs_visible_to(world.admin))
    for status, job in others.items():
        expected = status != JobStatus.DRAFT
        assert can_view_job(world.admin, job) is expected, status
        assert (job in visible) is expected, status
    for job in (own_draft, teamless, world.job_a, world.job_b):
        assert can_view_job(world.admin, job)
        assert job in visible


def test_nobody_sees_a_deleted_job(team_world: TeamWorld) -> None:
    world = team_world
    deleted = _job(world, world.ta_draft, JobStatus.ACTIVE, deleted_at=timezone.now())

    for user in (world.admin, world.ta_draft, world.ta_publish, world.hm_a):
        assert not can_view_job(user, deleted), user.email
        assert deleted not in jobs_visible_to(user), user.email
    assert members_who_can_view(deleted) == []


@dataclass(frozen=True)
class RuleWorld:
    users: list[User | None]
    jobs: list[Job]
    team_world: TeamWorld


@pytest.fixture
def rule_world(team_world: TeamWorld, recruiter_user: User) -> RuleWorld:
    """Every case of the rule at once: each status by a member and by the admin, a listed member
    of a second team, an unticked teammate, a member who joined after the jobs, a moved creator,
    a team-less job, a deleted job, another company, a headhunter and nobody."""
    w = team_world
    jobs = [w.job_a, w.job_b]
    for status in JobStatus.values:
        jobs.append(_job(w, w.ta_draft, status))
        jobs.append(_job(w, w.admin, status, team=w.team_b))
    jobs.append(_job(w, w.admin, JobStatus.ACTIVE, team=None))
    jobs.append(_job(w, w.ta_draft, JobStatus.CLOSED, deleted_at=timezone.now()))
    other_admin = cast(CompanyMembership, CompanyMembershipFactory(role=CompanyRole.ADMIN)).user
    jobs.append(
        cast(Job, JobFactory(company=other_admin.membership.company, created_by=other_admin))
    )
    remove_viewer(w.job_a, w.hm_a)
    add_viewer(w.job_b, w.ta_publish)
    add_viewer(jobs[-2], w.hm_a)  # listed, but the job is deleted
    newcomer = cast(
        CompanyMembership,
        CompanyMembershipFactory(company=w.company, role=CompanyRole.HIRING_MANAGER, team=w.team_a),
    ).user
    locked = cast(
        CompanyMembership,
        CompanyMembershipFactory(
            company=w.company,
            role=CompanyRole.HIRING_MANAGER,
            team=w.team_a,
            user__is_active=False,
        ),
    ).user
    add_viewer(w.job_a, locked)  # listed, but switched off: never in `members_who_can_view`
    update_member(w.ta_draft.membership, team=w.team_b)
    fresh = [
        User.objects.select_related("membership").get(pk=user.pk)
        for user in (
            w.admin,
            w.ta_publish,
            w.ta_draft,
            w.hm_a,
            w.hm_b,
            newcomer,
            locked,
            other_admin,
        )
    ]
    jobs = [Job.objects.get(pk=job.pk) for job in jobs]
    return RuleWorld(users=[*fresh, recruiter_user, None], jobs=jobs, team_world=w)


def test_can_view_job_matches_jobs_visible_to(rule_world: RuleWorld) -> None:
    seen_somewhere = set()
    for user in rule_world.users:
        visible = set(jobs_visible_to(user))
        for job in rule_world.jobs:
            assert can_view_job(user, job) is (job in visible), (user, job.title)
        seen_somewhere |= visible
    # The world is not trivially empty: some jobs are seen, some by nobody.
    assert seen_somewhere
    assert set(rule_world.jobs) - seen_somewhere


def test_members_who_can_view_matches_can_view_job(rule_world: RuleWorld) -> None:
    company_users = [
        user for user in User.objects.filter(membership__isnull=False).select_related("membership")
    ]
    for job in rule_world.jobs:
        expected = [user for user in company_users if user.is_active and can_view_job(user, job)]
        got = members_who_can_view(job)
        assert [user.pk for user in got] == [
            user.pk for user in sorted(expected, key=lambda user: (user.full_name, user.pk))
        ], job.title
        assert all("membership" in user._state.fields_cache for user in got)


def test_members_who_can_view_query_count_is_constant(
    team_world: TeamWorld, django_assert_max_num_queries: Callable[..., Any]
) -> None:
    world = team_world
    job = world.job_a
    with django_assert_max_num_queries(1):
        few = members_who_can_view(job)

    for _ in range(6):
        member = cast(
            CompanyMembership,
            CompanyMembershipFactory(
                company=world.company, role=CompanyRole.HIRING_MANAGER, team=world.team_a
            ),
        ).user
        add_viewer(job, member)
    with django_assert_max_num_queries(1):
        many = members_who_can_view(job)
    assert len(many) == len(few) + 6
