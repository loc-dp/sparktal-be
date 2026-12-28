"""Saving a job as the company writes it: the row, who it is shared with, and what the save is
for (`JobIntent`). `JobSerializer` checks the payload; these act on what it let through."""

from collections.abc import Callable
from datetime import datetime
from typing import Any
from uuid import UUID

from django.db import models, transaction
from rest_framework.exceptions import PermissionDenied

from apps.accounts.models import User
from apps.companies.access import lock_company
from apps.companies.models import CompanyMembership, CompanyRole
from apps.jobs.access import NOT_YOURS, job_permissions
from apps.jobs.functions import guess_function
from apps.jobs.lifecycle import post_job, submit_job
from apps.jobs.models import Job, JobStatus
from apps.jobs.notifications import notify_ops_job_edited
from apps.jobs.viewers import set_job_audience


class JobIntent(models.TextChoices):
    SAVE = "save", "Save"
    SUBMIT = "submit", "Submit"
    POST = "post", "Post"


def create_job(*, membership: CompanyMembership, actor: User, data: dict[str, Any]) -> Job:
    """A new job of the member's company. `data` is the serializer's `validated_data`, with
    `intent`, `teams` and `viewers` still in it."""
    intent = data.pop("intent", JobIntent.SAVE)
    team_ids = data.pop("teams", None)
    viewer_ids = data.pop("viewers", None)
    if membership.role == CompanyRole.ADMIN and team_ids is None:
        team_ids = []  # an admin's job is in the teams they pick: none picked is none
    data.setdefault("function", guess_function(data["title"], data.get("skills", [])))
    with transaction.atomic():
        lock_company(membership.company_id)
        job = Job.objects.create(
            company_id=membership.company_id,
            created_by=actor,
            status=JobStatus.DRAFT,
            **data,
        )
        set_job_audience(job, actor=actor, team_ids=team_ids, viewer_ids=viewer_ids, created=True)
        return _apply_intent(job, intent, actor)


def update_job(
    job_id: UUID,
    *,
    company_id: UUID,
    actor: User,
    data: dict[str, Any],
    seen_updated_at: datetime,
    revalidate: Callable[[Job], dict[str, Any]],
) -> Job:
    """Save `data` (as in `create_job`) on the job, for an actor who may edit it.

    `data` was checked against the job as it was at `seen_updated_at`. When the row has moved
    since, `revalidate` checks the payload again on the locked job and its answer is saved.
    """
    with transaction.atomic():
        lock_company(company_id)
        # The caller read the job without a lock: a delete, close or post may have landed since.
        job = Job.objects.select_for_update().filter(pk=job_id).first()
        if job is None or not job_permissions(actor, job).edit:
            raise PermissionDenied(NOT_YOURS)
        if job.updated_at != seen_updated_at:
            # The payload was checked against the job as it was; check it as it is now.
            data = revalidate(job)
        intent = data.pop("intent", JobIntent.SAVE)
        team_ids = data.pop("teams", None)
        viewer_ids = data.pop("viewers", None)
        # A function the company picked stays when the title changes; a guessed one follows.
        guessed = job.function == guess_function(job.title, job.skills)
        changed = _set_changed(job, data)
        retitled = "title" in data or "skills" in data
        if "function" not in data and retitled and guessed:
            changed += _set_changed(job, {"function": guess_function(job.title, job.skills)})
        job.save(update_fields=[*changed, "updated_at"])
        # Proposals of whoever this leaves unable to see the job are withdrawn there.
        set_job_audience(job, actor=actor, team_ids=team_ids, viewer_ids=viewer_ids, created=False)
        if changed and job.status == JobStatus.ACTIVE:
            # Spec §5: a live edit takes effect at once, and Sparktal hears what changed.
            edited = list(changed)
            transaction.on_commit(lambda: notify_ops_job_edited(job, edited), robust=True)
        return _apply_intent(job, intent, actor)


def _set_changed(job: Job, values: dict[str, Any]) -> list[str]:
    """Set `values` on `job`; the names of the fields whose value actually changes."""
    changed: list[str] = []
    for name, value in values.items():
        new = value.pk if isinstance(value, models.Model) else value
        if job.serializable_value(name) != new:
            setattr(job, name, value)
            changed.append(name)
    return changed


def _apply_intent(job: Job, intent: str, actor: User) -> Job:
    if intent == JobIntent.SUBMIT:
        return submit_job(job, actor=actor)
    if intent == JobIntent.POST:
        return post_job(job, actor=actor)
    return job
