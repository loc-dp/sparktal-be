"""Who in a company a job is shared with (spec 2026-12-05 §5.3): its teams and its viewers.

This module writes and reads the two lists. Whether someone may see a job is decided only by
`apps.jobs.access` (`jobs_visible_to`, `can_view_job`), which reads the viewer rows.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from django.db import transaction
from django.db.models import OuterRef, Q, QuerySet, Subquery
from rest_framework.exceptions import ErrorDetail, ValidationError

from apps.accounts.models import User
from apps.companies.access import membership_of
from apps.companies.models import CompanyMembership, CompanyRole, Team
from apps.core.errors import coded, with_params
from apps.jobs.access import members_who_can_view
from apps.jobs.models import PRIVATE_STATUSES, ChangeStatus, Job, JobChangeRequest, JobViewer

PICK_TEAM = coded("Pick at least one team for this job.", "team_pick_required")
FOREIGN_TEAM = coded("Pick teams from your company.", "teams_foreign")
NOT_IN_TEAMS = coded("Pick people from the teams of this job.", "viewer_not_in_teams")
EMPTY_TEAM = "Pick at least one person in {team}, or remove that team."
AUTHOR_OWN_TEAM = coded("You can only pick people from your own team.", "viewer_own_team")
PRIVATE_JOB_TEAM_MESSAGE = coded(
    "A draft stays with its author's team until it is posted.", "private_job_team"
)
STRAY_VIEWERS_REMOVED = (
    "{count} viewer row(s) removed: a viewer must be a member, not an admin, of one of this "
    "job's teams."
)
FOREIGN_TEAMS_REMOVED = "Taken off this job, as teams of another company: {names}."


@dataclass(frozen=True)
class _Seat:
    pk: UUID
    team_id: UUID | None
    role: str


def _creator_seat(job: Job) -> _Seat | None:
    """The job creator's membership in the job's company, if they still have one."""
    if job.created_by_id is None:
        return None
    row = (
        CompanyMembership.objects.filter(user_id=job.created_by_id, company_id=job.company_id)
        .values_list("pk", "team_id", "role")
        .first()
    )
    return _Seat(*row) if row else None


def creator_membership_id(job: Job) -> UUID | None:
    """The id of the job creator's membership in the job's company; None when they have none."""
    seat = _creator_seat(job)
    return seat.pk if seat else None


def with_creator_membership_id(jobs: QuerySet[Job]) -> QuerySet[Job]:
    """`jobs` with `creator_membership_id(job)` worked out in the same query, as
    `creator_seat_id`."""
    seat = CompanyMembership.objects.filter(
        user_id=OuterRef("created_by_id"), company_id=OuterRef("company_id")
    ).values("pk")[:1]
    return jobs.annotate(creator_seat_id=Subquery(seat))


def team_names(job: Job) -> list[str]:
    """The names of the job's teams, sorted; from the prefetched `teams` when there are."""
    return sorted(team.name for team in job.teams.all())


def visible_viewer_ids(job: Job, viewer: User | None) -> list[UUID]:
    """Membership ids of the job's viewers that `viewer` may read: all for an admin, own team's
    for anyone else."""
    membership = membership_of(viewer)
    if membership is None:
        return []
    rows = JobViewer.objects.filter(job_id=job.pk)
    if membership.role != CompanyRole.ADMIN:
        if membership.team_id is None:
            return []
        rows = rows.filter(membership__team_id=membership.team_id)
    return list(rows.order_by("membership_id").values_list("membership_id", flat=True))


def _refuse(field: str, *messages: str) -> ValidationError:
    return ValidationError({field: list(messages)})


def _uuids(values: Iterable[Any]) -> set[UUID]:
    return {value if isinstance(value, UUID) else UUID(str(value)) for value in values}


def _private_to_a_member(job: Job, creator: _Seat | None) -> bool:
    """A draft or sent job whose author is not an admin (or no longer in the company)."""
    if job.status not in PRIVATE_STATUSES:
        return False
    return creator is None or creator.role != CompanyRole.ADMIN


def _admins_teams(
    job: Job, team_ids: Sequence[UUID] | None, current: set[UUID], creator: _Seat | None
) -> set[UUID]:
    if team_ids is None:
        return current
    wanted = _uuids(team_ids)
    known = set(
        Team.objects.filter(company_id=job.company_id, pk__in=wanted).values_list("pk", flat=True)
    )
    if wanted - known:
        raise _refuse("teams", FOREIGN_TEAM)
    if not wanted and Team.objects.filter(company_id=job.company_id).exists():
        raise _refuse("teams", PICK_TEAM)
    if wanted != current and _private_to_a_member(job, creator):
        # R22: until it is posted, a member's job stays in the team its author wrote it in; the
        # admin shares it with other teams once it is posted. Its author sees it either way.
        raise _refuse("teams", PRIVATE_JOB_TEAM_MESSAGE)
    return wanted


@transaction.atomic
def set_job_audience(
    job: Job,
    *,
    actor: User,
    team_ids: Sequence[UUID] | None,  # None: leave the teams as they are
    viewer_ids: Sequence[UUID] | None,  # membership ids; None: see the rules below
    created: bool,  # the caller has just created `job`
) -> None:
    """Validate and store the job's teams and viewers. Call inside the caller's transaction, after
    `lock_company`. Raises rest_framework ValidationError keyed by "teams" or "viewers".

    An admin's `team_ids` replace the job's teams: each must be the company's, a company that
    has teams needs at least one, and a member's draft or sent job keeps its teams. Their
    `viewer_ids` replace the list: each a non-admin seat in one of the job's teams. With
    `viewer_ids` None, a team new to the job comes with every current member of it, the teams
    it kept keep their rows, and the rows of a team taken off go. Every team of the job that
    has a non-admin member (someone who could be listed) must end with someone listed; a team
    with nobody to list is taken with no viewer.

    Anyone else is the job's author (the caller has checked they may edit it). `team_ids` is
    ignored: a new job's one team is the author's own, and an existing job keeps its teams.
    Their `viewer_ids` must all sit in their own team and replace only that team's rows; with
    None, a new job lists their whole team. On an existing job whose teams do not include
    theirs, `viewer_ids` is ignored: they have no rows there, and only an admin puts a team on
    a job. Only their own team must end with someone listed: they cannot fix another.

    The creator, when their team is one of the job's, always stays listed. On an existing job a
    call with both inputs None changes nothing, whatever is stored. A refused call writes
    nothing. After a change, a pending proposal whose requester can no longer see the job is
    withdrawn.
    """
    membership = membership_of(actor)
    # The caller lets only the job's company members write its audience.
    assert membership is not None
    assert membership.company_id == job.company_id
    is_admin = membership.role == CompanyRole.ADMIN
    if not is_admin:
        team_ids = None  # an author's teams are never theirs to pick
    if not created and team_ids is None and viewer_ids is None:
        return
    current = set(job.teams.values_list("pk", flat=True))
    rows: dict[UUID, UUID | None] = dict(
        JobViewer.objects.filter(job_id=job.pk).values_list("membership_id", "membership__team_id")
    )
    creator = _creator_seat(job)

    if is_admin:
        teams = _admins_teams(job, team_ids, current, creator)
        seats = _seats_in(job, teams)
        if viewer_ids is None:
            added = teams - current
            wanted = {pk for pk, team in rows.items() if team in teams - added and pk in seats}
            wanted |= {pk for pk, team in seats.items() if team in added}
        else:
            wanted = _uuids(viewer_ids)
            if wanted - set(seats):
                raise _refuse("viewers", NOT_IN_TEAMS)
        # Only a team with someone who could be ticked must have someone ticked.
        to_fill = teams & set(seats.values())
    else:
        own = membership.team_id
        own_team: set[UUID] = {own} if own is not None else set()
        if created:
            teams = own_team
        else:
            teams = current
            if not own_team & teams:
                return  # no rows of theirs to replace; the teams are an admin's to change
        seats = _seats_in(job, own_team)
        if viewer_ids is None:
            own_rows = set(seats)  # only on create: the author's whole team
        else:
            own_rows = _uuids(viewer_ids)
            if own_rows - set(seats):
                raise _refuse("viewers", AUTHOR_OWN_TEAM)
        wanted = {pk for pk, team in rows.items() if team != own} | own_rows
        to_fill = own_team

    if creator is not None and creator.role != CompanyRole.ADMIN and creator.team_id in teams:
        wanted.add(creator.pk)
    team_of = {**rows, **seats}
    empty = to_fill - {team_of.get(pk) for pk in wanted}
    if empty:
        names = Team.objects.filter(pk__in=empty).order_by("name").values_list("name", flat=True)
        raise _refuse(
            "viewers",
            *(
                ErrorDetail(
                    EMPTY_TEAM.format(team=name), with_params("team_without_viewer", team=name)
                )
                for name in names
            ),
        )

    if teams != current:
        job.teams.set(teams)  # type: ignore[arg-type]  # the stubs take only ints for pks
    JobViewer.objects.filter(job_id=job.pk).exclude(membership_id__in=wanted).delete()
    JobViewer.objects.bulk_create(
        [JobViewer(job=job, membership_id=pk) for pk in wanted - set(rows)],
        ignore_conflicts=True,
    )
    _withdraw_proposals_of_those_who_lost(job)


def _seats_in(job: Job, teams: set[UUID]) -> dict[UUID, UUID | None]:
    """The non-admin seats of the job's company in `teams`, with their team."""
    seats = CompanyMembership.objects.filter(company_id=job.company_id, team_id__in=teams).exclude(
        role=CompanyRole.ADMIN
    )
    return dict(seats.values_list("pk", "team_id"))


def _withdraw_proposals_of_those_who_lost(job: Job) -> None:
    """A requester who can no longer see the job no longer stands behind what they proposed.
    Who still sees it is asked once (`members_who_can_view`), never per requester.

    `members_who_can_view` keeps active accounts only, but a lock changes nothing about who
    sees a job, so a locked requester is left alone (a removed member's proposals went with
    `remove_member`)."""
    still = [user.pk for user in members_who_can_view(job)]
    JobChangeRequest.objects.filter(job_id=job.pk, status=ChangeStatus.PENDING).exclude(
        requested_by_id__in=still
    ).exclude(requested_by__is_active=False).update(status=ChangeStatus.WITHDRAWN)


@dataclass(frozen=True)
class StrayAudience:
    """What `prune_stray_audience` took off a job."""

    foreign_teams: list[str]  # each as "Team (Company)", sorted
    viewer_rows: int


def prune_stray_audience(job: Job) -> StrayAudience:
    """Take off `job` what breaks the rules its teams and viewer rows keep, for the Django
    admin, which saves both as staff enter them (its team list offers every company's teams).

    First the teams of another company; then the viewer rows whose member is not a non-admin
    of the job's company in one of the job's teams, so a row that only fitted through a team
    just taken off goes too. Decides nothing about who may see the job."""
    foreign = list(
        job.teams.exclude(company_id=job.company_id).select_related("company").order_by("name")
    )
    if foreign:
        job.teams.remove(*foreign)
    return StrayAudience(
        foreign_teams=[str(team) for team in foreign], viewer_rows=_prune_stray_viewers(job)
    )


def _prune_stray_viewers(job: Job) -> int:
    """Delete the viewer rows of `job` that break the rule every row keeps: its member is a
    non-admin of the job's company whose team is one of the job's teams. Returns how many
    rows went."""
    team_ids = list(job.teams.values_list("pk", flat=True))
    fine = (
        Q(membership__company_id=job.company_id)
        & Q(membership__team_id__in=team_ids)
        & ~Q(membership__role=CompanyRole.ADMIN)
    )
    _, deleted = JobViewer.objects.filter(job_id=job.pk).exclude(fine).delete()
    return deleted.get(JobViewer._meta.label, 0)


@transaction.atomic
def move_private_draft(job: Job, team: Team, author: CompanyMembership) -> None:
    """A draft or sent job follows its author into `team`, shared with nobody else yet: its
    only team is `team` and its only viewer the author (spec 2026-12-05 §5.3)."""
    job.teams.set([team])
    job.viewers.exclude(membership=author).delete()
    JobViewer.objects.get_or_create(job=job, membership=author)
