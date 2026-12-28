"""Who may see a job and what they may do to it (spec §4; who sees it: spec 2026-12-05 §5.3).

`jobs_visible_to` / `can_view_job` are the one scoping rule for a job and everything that
hangs off it: applications, candidate detail, pipeline, talent pool, chat, exports,
approvals, the company home and the counts. `members_who_can_view` is the same rule over the
company's people. No other code decides visibility from a job's teams, a member's team or the
viewer rows.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar
from uuid import UUID

from django.conf import settings
from django.db.models import Exists, OuterRef, Q, QuerySet

from apps.accounts.models import User
from apps.candidates.models import Application, Stage
from apps.companies.access import membership_of
from apps.companies.models import CompanyRole
from apps.core.errors import coded
from apps.jobs.bounty import HAS_BOUNTY, has_bounty
from apps.jobs.models import (
    PRIVATE_STATUSES,
    Job,
    JobAssignment,
    JobStatus,
    JobViewer,
)

if TYPE_CHECKING:
    from apps.recruiters.models import RecruiterProfile

# Shown when a member can see the job but this action is not theirs to take.
NOT_YOURS = coded("You can't do that on this job.", "not_yours")

# Candidates still in play: a job with any of these may not be deleted.
LIVE_STAGES = tuple(stage for stage in Stage if stage not in (Stage.ONBOARDED, Stage.REJECTED))

# A Talent Acquisition member without posting rights proposes changes to these.
PROPOSABLE_STATUSES = (JobStatus.PENDING, JobStatus.ACTIVE, JobStatus.CLOSED)


def has_live_applications(job: Job) -> bool:
    return job.applications.filter(stage__in=LIVE_STAGES).exists()


def jobs_visible_to(user: User | None) -> QuerySet[Job]:
    """The view rule (spec 2026-12-05 §5.3), for every job at once.

    Nobody sees a deleted job. A company admin sees every job of the company except another
    person's draft. The creator sees their own job in every status, whatever team they are in
    now. Any other member sees a job only when it lists them as a viewer and it has left the
    author's hands (not a draft, not waiting for the admin). Teams decide nothing here.
    """
    membership = membership_of(user)
    if user is None or membership is None:
        return Job.objects.none()
    jobs = Job.objects.filter(company_id=membership.company_id, deleted_at__isnull=True)
    own = Q(created_by_id=user.pk)
    if membership.role == CompanyRole.ADMIN:
        return jobs.filter(own | ~Q(status=JobStatus.DRAFT))
    listed = Exists(JobViewer.objects.filter(job=OuterRef("pk"), membership_id=membership.pk))
    return jobs.filter(own | (listed & ~Q(status__in=PRIVATE_STATUSES)))


def visible_among(user: User | None, job_ids: Iterable[UUID]) -> set[UUID]:
    """The ids in `job_ids` that pass `jobs_visible_to`, without reading every job `user` sees.

    For a list that masks by job: pass the job of every row it will render, since an id left
    out reads as hidden. No ids, no query.
    """
    ids = set(job_ids)
    if not ids:
        return set()
    return set(jobs_visible_to(user).filter(pk__in=ids).values_list("pk", flat=True))


def can_view_job(user: User | None, job: Job) -> bool:
    """`jobs_visible_to` for one row: at most one query (the viewer row), none for an admin or
    the creator."""
    membership = membership_of(user)
    if user is None or membership is None:
        return False
    if membership.company_id != job.company_id or job.deleted_at is not None:
        return False
    if job.created_by_id == user.pk:
        return True
    if membership.role == CompanyRole.ADMIN:
        return job.status != JobStatus.DRAFT
    if job.status in PRIVATE_STATUSES:
        return False
    return JobViewer.objects.filter(job_id=job.pk, membership_id=membership.pk).exists()


def members_who_can_view(job: Job) -> list[User]:
    """Every active company user who passes `can_view_job(user, job)`, in a constant number of
    queries, each with `membership` loaded. Ordered by full name.

    For "who can see this job" over many people (chat audience, approvers, email recipients):
    one query, never `can_view_job` per member.
    """
    if job.deleted_at is not None:
        return []
    who = Q(pk=job.created_by_id) if job.created_by_id is not None else Q(pk__in=[])
    if job.status != JobStatus.DRAFT:
        who |= Q(membership__role=CompanyRole.ADMIN)
    if job.status not in PRIVATE_STATUSES:
        who |= Q(Exists(JobViewer.objects.filter(job_id=job.pk, membership=OuterRef("membership"))))
    return list(
        User.objects.filter(who, membership__company_id=job.company_id, is_active=True)
        .select_related("membership")
        .order_by("full_name", "pk")
    )


def can_create_jobs(user: User | None) -> bool:
    membership = membership_of(user)
    return membership is not None and membership.role in (
        CompanyRole.ADMIN,
        CompanyRole.TALENT_ACQUISITION,
    )


@dataclass(frozen=True)
class JobPermissions:
    edit: bool
    submit: bool
    withdraw: bool
    post: bool
    close: bool
    reopen: bool
    delete: bool
    propose: bool
    review_proposals: bool

    NONE: ClassVar["JobPermissions"]


JobPermissions.NONE = JobPermissions(*[False] * 9)


def job_permissions(user: User | None, job: Job) -> JobPermissions:
    """Spec §4. "Own" means the user created the job."""
    membership = membership_of(user)
    if user is None or membership is None:
        return JobPermissions.NONE
    own = job.created_by_id == user.pk
    if membership.role != CompanyRole.ADMIN and not own:
        # Only an admin or the author may act; anyone else gets nothing, seen or not, so their
        # viewer row is never looked up (a job list asks this of every row).
        return JobPermissions.NONE
    if not can_view_job(user, job):
        return JobPermissions.NONE
    status = job.status

    def deletable_once_closed() -> bool:
        return status == JobStatus.CLOSED and not has_live_applications(job)

    if membership.role == CompanyRole.ADMIN:
        return JobPermissions(
            edit=True,
            submit=False,
            withdraw=False,
            post=status in PRIVATE_STATUSES,
            close=status == JobStatus.ACTIVE,
            reopen=status == JobStatus.CLOSED,
            delete=(status == JobStatus.DRAFT and own) or deletable_once_closed(),
            propose=False,
            review_proposals=True,
        )
    if membership.role != CompanyRole.TALENT_ACQUISITION or not own:
        return JobPermissions.NONE
    if membership.can_publish:
        # Ruling R7: a job sent for approval before posting rights came can be posted now.
        return JobPermissions(
            edit=True,
            submit=False,
            withdraw=False,
            post=status in PRIVATE_STATUSES,
            close=status == JobStatus.ACTIVE,
            reopen=status == JobStatus.CLOSED,
            delete=status == JobStatus.DRAFT or deletable_once_closed(),
            propose=False,
            review_proposals=False,
        )
    return JobPermissions(
        edit=status in PRIVATE_STATUSES,
        submit=status == JobStatus.DRAFT,
        withdraw=status == JobStatus.SUBMITTED,
        post=False,
        close=False,
        reopen=False,
        delete=status == JobStatus.DRAFT,
        propose=status in PROPOSABLE_STATUSES,
        review_proposals=False,
    )


def can_change_job(user: User | None, job: Job) -> bool:
    return job_permissions(user, job).edit


def live_jobs() -> QuerySet[Job]:
    """What a headhunter can ever see: active, not deleted, and with a bounty set (spec §9)."""
    return Job.objects.filter(HAS_BOUNTY, status=JobStatus.ACTIVE, deleted_at__isnull=True)


def _working(recruiter: "RecruiterProfile") -> Exists:
    """An assignment `recruiter` still holds on the outer job."""
    return Exists(
        JobAssignment.objects.filter(job=OuterRef("pk"), recruiter=recruiter, left_at__isnull=True)
    )


def jobs_offered_to(recruiter: "RecruiterProfile | None") -> QuerySet[Job]:
    """The live jobs `recruiter` may open and submit to: assigned to them, or, with the
    marketplace on, listed there.

    A subquery rather than a join, so a job reachable twice is still one row.
    """
    if recruiter is None:
        return Job.objects.none()
    working = _working(recruiter)
    if settings.MARKETPLACE_ENABLED:
        return live_jobs().filter(working | Q(on_marketplace=True))
    return live_jobs().filter(working)


def jobs_open_to(recruiter: "RecruiterProfile | None") -> QuerySet[Job]:
    """Every job `recruiter` may open, whatever its status, deleted too: one they are still
    assigned to, or one they have a CV on (a removed headhunter keeps their own CVs' job).

    `Exists` subqueries, so a job reachable twice is still one row.
    """
    if recruiter is None:
        return Job.objects.none()
    submitted = Exists(Application.objects.filter(job=OuterRef("pk"), recruiter=recruiter))
    return Job.objects.filter(_working(recruiter) | submitted)


def is_assigned(recruiter: "RecruiterProfile | None", job: Job) -> bool:
    """`recruiter` holds an assignment on `job` (not left)."""
    if recruiter is None:
        return False
    return JobAssignment.objects.filter(job=job, recruiter=recruiter, left_at__isnull=True).exists()


def jobs_joined_by(recruiter: "RecruiterProfile | None") -> QuerySet[Job]:
    """Every job `recruiter` is on, closed and deleted too, so their CVs and commission stay."""
    if recruiter is None:
        return Job.objects.none()
    return Job.objects.filter(
        assignments__recruiter=recruiter, assignments__left_at__isnull=True
    ).distinct()


def can_submit_to_job(recruiter: "RecruiterProfile | None", job: Job) -> bool:
    """A live job the recruiter is on; the marketplace being off does not matter."""
    if (
        recruiter is None
        or job.status != JobStatus.ACTIVE
        or job.deleted_at is not None
        or not has_bounty(job)
    ):
        return False
    return JobAssignment.objects.filter(job=job, recruiter=recruiter, left_at__isnull=True).exists()
