from collections.abc import Iterable
from uuid import UUID

from django.db import IntegrityError, transaction
from django.db.models import QuerySet
from rest_framework.exceptions import ValidationError

from apps.companies.access import lock_company
from apps.companies.members import TEAM_FOREIGN, MemberRuleError
from apps.companies.models import Company, CompanyMembership, CompanyRole, Team
from apps.core.errors import coded
from apps.jobs.models import Job

TEAM_ROLES = frozenset({CompanyRole.HIRING_MANAGER, CompanyRole.TALENT_ACQUISITION})

NAME_TAKEN = coded("A team with this name already exists.", "team_name_taken")
NAME_LENGTH = coded("Give the team a name of 1 to 60 characters.", "team_name_length")
TEAM_HAS_JOBS = coded("This team still has jobs. Rename it instead.", "team_has_jobs")
TEAM_NOT_EMPTY = coded("Move everyone out of this team first.", "team_not_empty")
TEAM_CHOICE_CONFLICT = coded("Pick a team or name a new one, not both.", "team_choice_conflict")


def _clean_name(company: Company, name: str, *, exclude: Team | None = None) -> str:
    cleaned = name.strip()
    if not 1 <= len(cleaned) <= 60:
        raise ValidationError({"name": [NAME_LENGTH]})
    taken = Team.objects.filter(company=company, name__iexact=cleaned)
    if exclude is not None:
        taken = taken.exclude(pk=exclude.pk)
    if taken.exists():
        raise ValidationError({"name": [NAME_TAKEN]})
    return cleaned


def create_team(company: Company, name: str) -> Team:
    cleaned = _clean_name(company, name)
    try:
        with transaction.atomic():
            return Team.objects.create(company=company, name=cleaned)
    except IntegrityError as exc:  # lost a race against the unique constraint
        raise ValidationError({"name": [NAME_TAKEN]}) from exc


def rename_team(team: Team, name: str) -> Team:
    team.name = _clean_name(team.company, name, exclude=team)
    try:
        with transaction.atomic():
            team.save(update_fields=["name"])
    except IntegrityError as exc:
        raise ValidationError({"name": [NAME_TAKEN]}) from exc
    return team


@transaction.atomic
def delete_team(team: Team) -> None:
    """Delete a team nobody and no job is in. A team already gone is left at that.

    Company writes use the same company lock before reading team membership, so a writer either
    commits before these checks or sees the team is gone and returns a field error.
    """
    lock_company(team.company_id)
    locked = Team.objects.select_for_update().filter(pk=team.pk).first()
    if locked is None:
        return
    if CompanyMembership.objects.filter(team=locked).exists():
        raise MemberRuleError(TEAM_NOT_EMPTY)
    if jobs_listing([locked]).exists():
        raise MemberRuleError(TEAM_HAS_JOBS)
    locked.delete()


def jobs_listing(teams: Iterable[Team] | QuerySet[Team]) -> QuerySet[Job]:
    """Every job that lists one of `teams`, which keeps those teams from being deleted.

    Default manager on purpose: closed and soft-deleted jobs still list the team, and a job
    shared with it counts as much as one written in it."""
    return Job.objects.filter(teams__in=teams).distinct()


def resolve_team(
    company: Company, *, team_id: UUID | None, new_team_name: str | None
) -> Team | None:
    if team_id is not None and new_team_name is not None:
        raise ValidationError({"team": [TEAM_CHOICE_CONFLICT]})
    if new_team_name is not None:
        return create_team(company, new_team_name)
    if team_id is None:
        return None
    team = Team.objects.filter(company=company, pk=team_id).first()
    if team is None:
        raise ValidationError({"team": [TEAM_FOREIGN]})
    return team
