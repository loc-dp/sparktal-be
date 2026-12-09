from collections.abc import Callable
from typing import Any, cast
from unittest import mock

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.exceptions import ValidationError

from apps.accounts.managers import UserManager
from apps.accounts.models import User, UserKind
from apps.accounts.tests.factories import UserFactory
from apps.companies.members import (
    ACCOUNT_LOCKED,
    EMAIL_TAKEN,
    LAST_ADMIN,
    TEAM_REQUIRED,
    UNSET,
    MemberRuleError,
    invite_member,
    remove_member,
    set_locked,
    update_member,
)
from apps.companies.models import Company, CompanyMembership, CompanyRole, Team
from apps.companies.tests.factories import CompanyMembershipFactory, TeamFactory
from apps.jobs.access import can_view_job, jobs_visible_to
from apps.jobs.models import ChangeKind, ChangeStatus, Job, JobChangeRequest, JobStatus, JobViewer
from apps.jobs.tests.conftest import TeamWorld, team_world  # noqa: F401  (team_world: the fixture)
from apps.jobs.tests.factories import JobFactory, add_viewer

pytestmark = pytest.mark.django_db


def invite(company: Company, **kw: object) -> CompanyMembership:
    base: dict[str, object] = {
        "email": "new@velapay.vn",
        "full_name": "New",
        "role": "talent_acquisition",
    }
    return invite_member(company, **{**base, **kw})


def test_invite_ta_requires_team(company: Company) -> None:
    with pytest.raises(ValidationError) as exc:
        invite(company)
    assert exc.value.detail == {"team": [TEAM_REQUIRED]}
    assert not User.objects.filter(email="new@velapay.vn").exists()


def test_invite_ta_with_team_and_can_publish(company: Company) -> None:
    team = TeamFactory(company=company)
    m = invite(company, team=team, can_publish=True)
    assert m.team == team
    assert m.can_publish is True


def test_invite_admin_drops_team_and_can_publish(company: Company) -> None:
    m = invite(company, role="admin", team=TeamFactory(company=company), can_publish=True)
    assert m.team is None
    assert m.can_publish is False


def test_invite_hm_never_gets_can_publish(company: Company) -> None:
    m = invite(company, role="hiring_manager", team=TeamFactory(company=company), can_publish=True)
    assert m.can_publish is False


def removed_member(company: Company, *, locked: bool) -> User:
    seat = cast(
        CompanyMembership,
        CompanyMembershipFactory(company=company, role=CompanyRole.ADMIN, user__email="gone@x.vn"),
    )
    keeper = CompanyMembershipFactory(company=company, role=CompanyRole.ADMIN).user
    if locked:
        set_locked(seat, locked=True)
    remove_member(seat, actor=keeper)
    return User.objects.get(pk=seat.user_id)


def test_invite_of_a_removed_locked_user_says_what_the_caller_asks(company: Company) -> None:
    user = removed_member(company, locked=True)

    with pytest.raises(ValidationError) as default:
        invite(company, email=user.email, role="admin")
    with pytest.raises(ValidationError) as ops:
        invite(company, email=user.email, role="admin", locked_detail=ACCOUNT_LOCKED)

    # By default nobody learns of the lock; Sparktal's own portal asks to be told.
    assert default.value.detail == {"email": [EMAIL_TAKEN]}
    assert ops.value.detail == {"email": [ACCOUNT_LOCKED]}
    user.refresh_from_db()
    assert user.is_active is False
    assert user.locked_at is not None


def test_invite_locks_the_existing_user_row(company: Company) -> None:
    user = removed_member(company, locked=False)

    with CaptureQueriesContext(connection) as queries:
        invite(company, email=user.email, role="admin")

    table = User._meta.db_table
    reads = [q["sql"] for q in queries.captured_queries if q["sql"].startswith("SELECT")]
    assert any(f'FROM "{table}"' in sql and "FOR UPDATE" in sql for sql in reads)
    user.refresh_from_db()
    assert user.is_active is True


def test_update_member_to_admin_clears_team_and_can_publish(company: Company) -> None:
    m = CompanyMembershipFactory(
        company=company, role=CompanyRole.TALENT_ACQUISITION, can_publish=True
    )
    update_member(m, role=CompanyRole.ADMIN)
    m.refresh_from_db()
    assert m.team is None
    assert m.can_publish is False


def test_update_member_ta_to_hm_resets_can_publish(company: Company) -> None:
    m = CompanyMembershipFactory(
        company=company, role=CompanyRole.TALENT_ACQUISITION, can_publish=True
    )
    update_member(m, role=CompanyRole.HIRING_MANAGER)
    m.refresh_from_db()
    assert m.can_publish is False
    assert m.team is not None


def test_update_member_keeps_can_publish_when_role_stays_ta(company: Company) -> None:
    m = CompanyMembershipFactory(
        company=company, role=CompanyRole.TALENT_ACQUISITION, can_publish=True
    )
    update_member(m, role=CompanyRole.TALENT_ACQUISITION)
    m.refresh_from_db()
    assert m.can_publish is True


def test_update_member_sets_can_publish_explicitly(company: Company) -> None:
    m = CompanyMembershipFactory(company=company, role=CompanyRole.TALENT_ACQUISITION)
    update_member(m, can_publish=True)
    m.refresh_from_db()
    assert m.can_publish is True
    update_member(m, can_publish=False)
    m.refresh_from_db()
    assert m.can_publish is False


def test_update_member_can_publish_ignored_for_non_ta(company: Company) -> None:
    m = CompanyMembershipFactory(company=company, role=CompanyRole.HIRING_MANAGER)
    update_member(m, can_publish=True)
    m.refresh_from_db()
    assert m.can_publish is False


def test_admin_to_ta_requires_team(company: Company, company_admin: User) -> None:
    CompanyMembershipFactory(company=company, role=CompanyRole.ADMIN)  # second admin
    m = CompanyMembership.objects.get(user=company_admin)
    with pytest.raises(ValidationError) as exc:
        update_member(m, role=CompanyRole.TALENT_ACQUISITION)
    assert exc.value.detail == {"team": [TEAM_REQUIRED]}
    update_member(m, role=CompanyRole.TALENT_ACQUISITION, team=TeamFactory(company=company))
    m.refresh_from_db()
    assert m.role == CompanyRole.TALENT_ACQUISITION
    assert m.team is not None


def test_update_member_cannot_clear_team_of_hm(company: Company) -> None:
    m = CompanyMembershipFactory(company=company, role=CompanyRole.HIRING_MANAGER)
    with pytest.raises(ValidationError) as exc:
        update_member(m, team=None)
    assert exc.value.detail == {"team": [TEAM_REQUIRED]}


def test_update_member_keeps_last_admin_rule(company_admin: User) -> None:
    m = CompanyMembership.objects.get(user=company_admin)
    with pytest.raises(MemberRuleError) as exc:
        update_member(m, role=CompanyRole.HIRING_MANAGER, team=TeamFactory(company=m.company))
    assert exc.value.detail == LAST_ADMIN


def test_unset_leaves_team_alone(company: Company) -> None:
    m = CompanyMembershipFactory(company=company, role=CompanyRole.HIRING_MANAGER)
    team = m.team
    update_member(m, team=UNSET)
    m.refresh_from_db()
    assert m.team == team


def test_moving_member_takes_private_drafts_along(company: Company) -> None:
    old, new = TeamFactory(company=company), TeamFactory(company=company)
    m = CompanyMembershipFactory(company=company, role=CompanyRole.TALENT_ACQUISITION, team=old)
    other = CompanyMembershipFactory(company=company, role=CompanyRole.TALENT_ACQUISITION, team=old)
    draft = JobFactory(company=company, team=old, created_by=m.user, status=JobStatus.DRAFT)
    submitted = JobFactory(company=company, team=old, created_by=m.user, status=JobStatus.SUBMITTED)
    active = JobFactory(company=company, team=old, created_by=m.user, status=JobStatus.ACTIVE)
    others_draft = JobFactory(
        company=company, team=old, created_by=other.user, status=JobStatus.DRAFT
    )

    update_member(m, team=new)

    def teams_of(job: Job) -> list[Team]:
        return list(job.teams.all())

    assert teams_of(draft) == [new]
    assert teams_of(submitted) == [new]
    assert teams_of(active) == [old]
    assert teams_of(others_draft) == [old]


# --- Spec 2026-12-05 §5.3: a member sees a job only once someone lists them on it.


def _viewer_emails(job: Job) -> list[str]:
    return sorted(job.viewers.values_list("membership__user__email", flat=True))


def test_new_member_sees_no_existing_job(team_world: TeamWorld) -> None:  # noqa: F811
    w = team_world

    joined = invite_member(
        w.company,
        email="new.hm@orbit.vn",
        full_name="New HM",
        role=CompanyRole.HIRING_MANAGER,
        team=w.team_a,
    )

    newcomer = User.objects.get(pk=joined.user_id)
    assert not JobViewer.objects.filter(membership=joined).exists()
    assert list(jobs_visible_to(newcomer)) == []
    assert not can_view_job(newcomer, w.job_a)


def test_team_move_drops_every_viewer_row(team_world: TeamWorld) -> None:  # noqa: F811
    w = team_world
    # This job lists team B too, so the move lands the member in one of its teams.
    both = JobFactory(company=w.company, created_by=w.admin, team=w.team_a, title="Shared")
    add_viewer(both, w.hm_b)
    assert w.hm_a.membership.job_views.count() == 2  # job_a and `both`

    update_member(w.hm_a.membership, team=w.team_b)

    assert not JobViewer.objects.filter(membership__user=w.hm_a).exists()
    mover = User.objects.get(pk=w.hm_a.pk)
    assert list(jobs_visible_to(mover)) == []
    assert not can_view_job(mover, both)
    # Nobody else lost a row.
    assert _viewer_emails(both) == sorted([w.ta_publish.email, w.ta_draft.email, w.hm_b.email])


def test_becoming_admin_drops_viewer_rows_and_sees_everything(team_world: TeamWorld) -> None:  # noqa: F811
    w = team_world
    others_draft = JobFactory(
        company=w.company, created_by=w.ta_draft, status=JobStatus.DRAFT, title="Not yours"
    )

    update_member(w.hm_a.membership, role=CompanyRole.ADMIN)

    assert not JobViewer.objects.filter(membership__user=w.hm_a).exists()
    promoted = User.objects.get(pk=w.hm_a.pk)
    assert set(jobs_visible_to(promoted)) == {w.job_a, w.job_b}
    assert not can_view_job(promoted, others_draft)


def test_role_change_inside_the_team_keeps_viewer_rows(team_world: TeamWorld) -> None:  # noqa: F811
    w = team_world

    update_member(w.hm_a.membership, role=CompanyRole.TALENT_ACQUISITION)

    assert _viewer_emails(w.job_a) == sorted([w.ta_publish.email, w.ta_draft.email, w.hm_a.email])


def test_private_drafts_follow_their_author(team_world: TeamWorld) -> None:  # noqa: F811
    w = team_world
    draft = JobFactory(
        company=w.company, created_by=w.ta_draft, status=JobStatus.DRAFT, title="Draft"
    )
    submitted = JobFactory(
        company=w.company, created_by=w.ta_draft, status=JobStatus.SUBMITTED, title="Sent"
    )
    posted = JobFactory(
        company=w.company, created_by=w.ta_draft, status=JobStatus.ACTIVE, title="Posted"
    )

    update_member(w.ta_draft.membership, team=w.team_b)

    for job in (draft, submitted):
        assert list(job.teams.all()) == [w.team_b], job.title
        assert _viewer_emails(job) == [w.ta_draft.email], job.title
    # A posted job stays with the team it was posted in, and its other viewers keep it.
    assert list(posted.teams.all()) == [w.team_a]
    assert _viewer_emails(posted) == sorted([w.ta_publish.email, w.hm_a.email])
    author = User.objects.get(pk=w.ta_draft.pk)
    assert set(jobs_visible_to(author)) == {draft, submitted, posted}


def test_removing_member_withdraws_their_proposals(company: Company, job: Job) -> None:
    requester = cast(User, job.created_by)
    membership = CompanyMembership.objects.get(user=requester)
    admin = CompanyMembershipFactory(company=company, role=CompanyRole.ADMIN).user
    mine = JobChangeRequest.objects.create(
        job=job, requested_by=requester, kind=ChangeKind.EDIT, changes={"title": "x"}
    )
    decided = JobChangeRequest.objects.create(
        job=job,
        requested_by=requester,
        kind=ChangeKind.EDIT,
        changes={},
        status=ChangeStatus.APPROVED,
    )

    remove_member(membership, actor=admin)

    mine.refresh_from_db()
    decided.refresh_from_db()
    assert mine.status == ChangeStatus.WITHDRAWN
    assert decided.status == ChangeStatus.APPROVED


def test_remove_member_ends_sessions_and_closes_sockets(
    company: Company, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    admin = CompanyMembershipFactory(company=company, role=CompanyRole.ADMIN).user
    membership = CompanyMembershipFactory(company=company, role=CompanyRole.HIRING_MANAGER)
    removed = membership.user
    with (
        mock.patch("apps.companies.members.end_sessions") as end_sessions,
        mock.patch("apps.companies.members.close_sockets") as close_sockets,
        django_capture_on_commit_callbacks(execute=True),
    ):
        remove_member(membership, actor=admin)
    end_sessions.assert_called_once_with(removed)
    close_sockets.assert_called_once_with(removed)


@pytest.mark.parametrize("change", ["team", "role", "none"])
def test_updating_member_withdraws_proposals_only_on_team_or_role_change(
    company: Company, job: Job, change: str
) -> None:
    team = cast(User, job.created_by).membership.team
    other_team = TeamFactory(company=company)
    requester = cast(User, job.created_by)
    membership = CompanyMembership.objects.get(user=requester)
    request = JobChangeRequest.objects.create(
        job=job, requested_by=requester, kind=ChangeKind.CLOSE
    )
    if change == "team":
        update_member(membership, team=other_team)
    elif change == "role":
        update_member(membership, role=CompanyRole.HIRING_MANAGER)
    else:
        update_member(membership, team=team, can_publish=True)
    request.refresh_from_db()
    expected = ChangeStatus.PENDING if change == "none" else ChangeStatus.WITHDRAWN
    assert request.status == expected


# Two invites of one new address at once ------------------------------------------------------


def lose_the_race_for(email: str, monkeypatch: pytest.MonkeyPatch) -> User:
    """Another invite made the account for `email` after this one looked: the lookup misses it."""
    winner = cast(User, UserFactory(email=email, kind=UserKind.COMPANY, full_name="Winner"))
    monkeypatch.setattr(UserManager, "select_for_update", lambda self: self.none())
    return winner


@pytest.mark.parametrize("locked_detail", [EMAIL_TAKEN, ACCOUNT_LOCKED], ids=["company", "ops"])
def test_losing_the_race_for_a_new_address_is_email_taken(
    company: Company, monkeypatch: pytest.MonkeyPatch, locked_detail: str
) -> None:
    winner = lose_the_race_for("new@velapay.vn", monkeypatch)
    users, seats = User.objects.count(), CompanyMembership.objects.count()

    with pytest.raises(ValidationError) as exc:
        invite(company, role="admin", locked_detail=locked_detail)

    # The address went to a brand-new account, not a locked one, whoever asks.
    assert exc.value.detail == {"email": [EMAIL_TAKEN]}
    assert User.objects.count() == users
    assert CompanyMembership.objects.count() == seats
    winner.refresh_from_db()
    assert winner.full_name == "Winner"


# The last admin, when Sparktal locked one --------------------------------------------------


def admin_seat(company: Company, *, locked: bool = False) -> CompanyMembership:
    seat = cast(
        CompanyMembership, CompanyMembershipFactory(company=company, role=CompanyRole.ADMIN)
    )
    if locked:
        set_locked(seat, locked=True)
    return seat


def sparktal_staff() -> User:
    return cast(User, UserFactory(kind=UserKind.STAFF, is_staff=True))


def test_the_last_unlocked_admin_cannot_go_beside_a_locked_one(company: Company) -> None:
    admin = admin_seat(company)
    admin_seat(company, locked=True)

    with pytest.raises(MemberRuleError) as demoted:
        update_member(admin, role=CompanyRole.HIRING_MANAGER, team=TeamFactory(company=company))
    with pytest.raises(MemberRuleError) as removed:
        remove_member(admin, actor=sparktal_staff())

    assert demoted.value.detail == LAST_ADMIN
    assert removed.value.detail == LAST_ADMIN
    admin.refresh_from_db()
    assert admin.role == CompanyRole.ADMIN


@pytest.mark.parametrize("other_locked", [False, True], ids=["beside-unlocked", "beside-locked"])
@pytest.mark.parametrize("action", ["demote", "remove"])
def test_a_locked_admin_can_go_while_another_admin_seat_remains(
    company: Company, action: str, other_locked: bool
) -> None:
    admin_seat(company, locked=other_locked)
    locked = admin_seat(company, locked=True)

    if action == "demote":
        update_member(locked, role=CompanyRole.HIRING_MANAGER, team=TeamFactory(company=company))
        locked.refresh_from_db()
        assert locked.role == CompanyRole.HIRING_MANAGER
    else:
        remove_member(locked, actor=sparktal_staff())
        assert not CompanyMembership.objects.filter(pk=locked.pk).exists()


@pytest.mark.parametrize("locked", [False, True], ids=["unlocked", "locked"])
def test_the_only_admin_still_cannot_be_removed_or_demoted(company: Company, locked: bool) -> None:
    only = admin_seat(company, locked=locked)
    CompanyMembershipFactory(company=company, role=CompanyRole.HIRING_MANAGER)

    with pytest.raises(MemberRuleError) as removed:
        remove_member(only, actor=sparktal_staff())
    with pytest.raises(MemberRuleError) as demoted:
        update_member(only, role=CompanyRole.HIRING_MANAGER, team=TeamFactory(company=company))

    assert removed.value.detail == LAST_ADMIN
    assert demoted.value.detail == LAST_ADMIN
    assert CompanyMembership.objects.get(pk=only.pk).role == CompanyRole.ADMIN


@pytest.mark.parametrize("action", ["demote", "remove"])
def test_the_last_admin_guard_locks_the_admin_seats_first(company: Company, action: str) -> None:
    admin = admin_seat(company)
    admin_seat(company)

    with CaptureQueriesContext(connection) as queries:
        if action == "demote":
            update_member(admin, role=CompanyRole.HIRING_MANAGER, team=TeamFactory(company=company))
        else:
            remove_member(admin, actor=sparktal_staff())

    # Two admins stepping down at once wait their turn, in one order, instead of both passing.
    table = CompanyMembership._meta.db_table
    sql = [q["sql"] for q in queries.captured_queries]
    lock = next(i for i, q in enumerate(sql) if f'FROM "{table}"' in q and "FOR UPDATE" in q)
    assert "ORDER BY" in sql[lock]
    write = f'UPDATE "{table}"' if action == "demote" else f'DELETE FROM "{table}"'
    assert lock < next(i for i, q in enumerate(sql) if q.startswith(write))
