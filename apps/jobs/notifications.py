import logging
from collections.abc import Sequence
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import FieldDoesNotExist
from django.core.mail import EmailMultiAlternatives
from django.utils.text import capfirst

from apps.accounts.models import User, UserKind
from apps.companies.models import CompanyRole
from apps.core.emails import build_email
from apps.core.tasks import send_email_task
from apps.jobs.access import can_change_job, members_who_can_view
from apps.jobs.bounty import commission_estimate, commission_is_exact
from apps.jobs.models import (
    ChangeKind,
    ChangeStatus,
    Job,
    JobAssignment,
    JobChangeRequest,
    JobComment,
)

logger = logging.getLogger(__name__)


def send_safely(message: EmailMultiAlternatives) -> None:
    """Send `message`; a failure is logged and never raised, so it cannot break a request."""
    try:
        message.send()
    except Exception:
        logger.exception(
            "Could not send email %r to %d recipient(s)", message.subject, len(message.to)
        )


def send_email_async(message: EmailMultiAlternatives) -> None:
    """Queue a non-blocking notification email on Celery; fall back to `send_safely` if the
    broker is unavailable, never raising inside an HTTP request."""
    html_body = next(
        (str(content) for content, mimetype in message.alternatives if mimetype == "text/html"),
        None,
    )
    try:
        send_email_task.delay(
            subject=str(message.subject),
            body=str(message.body),
            from_email=str(message.from_email or settings.DEFAULT_FROM_EMAIL),
            to=list(message.to),
            html_body=html_body,
        )
    except Exception:
        logger.exception(
            "Could not queue notification email to %d recipient(s); falling back to sync send",
            len(message.to),
        )
        send_safely(message)


def _admins_who_can_view(job: Job) -> list[User]:
    """The company's active admins who see `job`: every one of them unless it is someone else's
    draft or deleted. One query (`members_who_can_view`)."""
    return [user for user in members_who_can_view(job) if user.membership.role == CompanyRole.ADMIN]


def notify_admins_job_submitted(job: Job) -> None:
    """Tell every active admin of the company that `job` waits for them to post."""
    try:
        requester = job.created_by
        admins = _admins_who_can_view(job)
        context = {
            "job_title": job.title,
            "requester_name": (
                (requester.full_name or requester.email) if requester else "A teammate"
            ),
            "job_url": f"{settings.FRONTEND_URL}/jobs/{job.pk}/edit",
        }
    except Exception:
        logger.exception("Could not prepare the job submitted email for job %s", job.pk)
        return
    for admin in admins:
        try:
            message = build_email("email/job_submitted", admin.email, context)
        except Exception:
            logger.exception("Could not build the job submitted email for %s", admin.pk)
            continue
        send_email_async(message)


def _person(user: User) -> str:
    return str(user.full_name or user.email)


def notify_admins_change_requested(change: JobChangeRequest) -> None:
    """Tell every active admin of the company that a member proposed a change."""
    try:
        job = change.job
        context = {
            "job_title": job.title,
            "requester_name": _person(change.requested_by),
            "kind_label": change.get_kind_display().lower(),
            "job_url": f"{settings.FRONTEND_URL}/jobs/{job.pk}",
        }
        admins = _admins_who_can_view(job)
    except Exception:
        logger.exception("Could not prepare the change requested email for %s", change.pk)
        return
    for admin in admins:
        try:
            message = build_email("email/change_requested", admin.email, context)
        except Exception:
            logger.exception("Could not build the change requested email for %s", admin.pk)
            continue
        send_email_async(message)


def notify_requester_change_decided(change: JobChangeRequest) -> None:
    """Tell the requester their proposal was approved or rejected, with the admin's note."""
    try:
        requester = change.requested_by
        if not requester.is_active:
            return
        context = {
            "job_title": change.job.title,
            "kind_label": change.get_kind_display().lower(),
            "decision": change.get_status_display().lower(),
            "note": change.review_note,
            # A deleted job has no page to go to.
            "job_url": f"{settings.FRONTEND_URL}/jobs"
            if change.kind == ChangeKind.DELETE and change.status == ChangeStatus.APPROVED
            else f"{settings.FRONTEND_URL}/jobs/{change.job_id}",
        }
        message = build_email("email/change_decided", requester.email, context)
    except Exception:
        logger.exception("Could not prepare the change decided email for %s", change.pk)
        return
    send_email_async(message)


def ops_job_url(job: Job) -> str:
    """Where Sparktal ops handle `job`: its page in the ops portal."""
    return f"{settings.FRONTEND_URL}/a/jobs/{job.pk}"


def _field_label(name: str) -> str:
    """`salary_max` reads "Salary max", the model field's own name where there is one."""
    try:
        field = Job._meta.get_field(name)
    except FieldDoesNotExist:
        field = None
    return str(capfirst(getattr(field, "verbose_name", None) or name.replace("_", " ")))


def _notify_ops(template_prefix: str, job: Job, **context: object) -> None:
    """Email SPARKTAL_OPS_EMAIL about `job`; any failure is logged, never raised."""
    if not settings.SPARKTAL_OPS_EMAIL:
        return
    try:
        message = build_email(
            template_prefix,
            settings.SPARKTAL_OPS_EMAIL,
            {
                "job_title": job.title,
                "company_name": job.company.name,
                "job_url": ops_job_url(job),
                **context,
            },
        )
    except Exception:
        logger.exception("Could not build the %s email for job %s", template_prefix, job.pk)
        return
    send_email_async(message)


def notify_ops_job_queued(job: Job) -> None:
    """Tell Sparktal a job waits for its bounty and channels (spec §10)."""
    _notify_ops("email/ops_job_queued", job)


def notify_ops_job_edited(job: Job, fields: Sequence[str]) -> None:
    """Tell Sparktal the company changed a live job, naming the fields it changed."""
    _notify_ops("email/ops_job_edited", job, fields=[_field_label(name) for name in fields])


def _vnd(amount: Decimal) -> str:
    """`120.000.000`, as the marketplace writes VND."""
    return f"{int(amount):,}".replace(",", ".")


def _commission(job: Job) -> str:
    """The commission as a headhunter reads it: an amount, never the bounty percentage."""
    estimate = commission_estimate(job)
    if estimate is None:
        return "based on the final salary"
    if commission_is_exact(job):
        return f"{_vnd(estimate)} ₫"
    return f"~{_vnd(estimate)} ₫ (estimate)"


def notify_recruiter_assigned(assignment: JobAssignment) -> None:
    """Tell a recruiter Sparktal assigned them a job, with its commission as they will see it."""
    try:
        job = assignment.job
        recruiter = assignment.recruiter
        context = {
            "job_title": job.title,
            "company_name": job.company.name,
            "nickname": recruiter.nickname,
            "commission": _commission(job),
            "job_url": f"{settings.FRONTEND_URL}/r/jobs/{job.pk}",
        }
        message = build_email("email/recruiter_assigned", recruiter.user.email, context)
    except Exception:
        logger.exception("Could not prepare the assigned email for %s", assignment.pk)
        return
    send_email_async(message)


ANOTHER_HEADHUNTER = "Another headhunter"


def _comment_recipients(comment: JobComment) -> list[User]:
    """Who a comment concerns (spec §5.3), before the read check and the de-duplication."""
    job = comment.job
    if comment.parent is not None:
        # A reply tells the one it answers.
        return [comment.parent.author] if comment.parent.author is not None else []
    if comment.from_recruiter:
        # The people `can_change_job` lets answer: every admin, and the creator when they may edit.
        recipients = _admins_who_can_view(job)
        creator = job.created_by
        if creator is not None and can_change_job(creator, job):
            recipients.append(creator)
        return recipients
    return [
        assignment.recruiter.user
        for assignment in JobAssignment.objects.filter(
            job=job, left_at__isnull=True
        ).select_related("recruiter__user")
    ]


def _comment_label(comment: JobComment, viewer: User, company_name: str) -> str:
    """The author as `viewer` may be told; never another headhunter's nickname or email."""
    # `comments` imports this module to queue the mail, so it is imported when needed.
    from apps.jobs.comments import author_name

    name = author_name(comment, viewer, company_name)
    if name is not None:
        return name
    return (
        ANOTHER_HEADHUNTER if comment.from_recruiter and comment.author is not None else "Someone"
    )


def notify_comment_posted(comment: JobComment) -> None:
    """Tell the people a new comment concerns (spec §5.3); runs after the comment's commit.

    A headhunter's top-level comment goes to the company's admins and the job's editing
    creator; a company comment to the headhunters holding the job; a reply to the author of
    the comment it answers. Nobody is told of their own comment, nobody twice, and nobody who
    cannot read the thread now. Never raises.
    """
    try:
        from apps.jobs.comments import can_read_comments

        fresh = (
            JobComment.objects.select_related(
                "job__company", "job__created_by", "author__recruiter", "parent__author"
            )
            .filter(pk=comment.pk, hidden_at__isnull=True, deleted_at__isnull=True)
            .first()
        )
        if fresh is None:
            return
        parent = fresh.parent
        if parent is not None and (parent.hidden_at is not None or parent.deleted_at is not None):
            return
        job = fresh.job
        template = (
            "email/comment_replied"
            if parent is not None
            else "email/comment_posted"
            if fresh.from_recruiter
            else "email/comment_from_company"
        )
        recipients = _comment_recipients(fresh)
        # Company readers in one query; a headhunter is checked on their own rule below.
        company_readers = {user.pk for user in members_who_can_view(job)}
    except Exception:
        logger.exception("Could not prepare the comment email for %s", comment.pk)
        return
    told: set[str] = set()
    for user in recipients:
        try:
            address = (user.email or "").strip().lower()
            if (
                not address
                or not user.is_active
                or user.pk == fresh.author_id
                or address in told
                or not (
                    can_read_comments(user, job)
                    if user.kind == UserKind.RECRUITER
                    else user.pk in company_readers
                )
            ):
                continue
            company_name = str(job.company.name)
            for_headhunter = user.kind == UserKind.RECRUITER
            message = build_email(
                template,
                user.email,
                {
                    "job_title": job.title,
                    "company_name": company_name,
                    "author_label": _comment_label(fresh, user, company_name),
                    "body": fresh.body,
                    "parent_body": parent.body if parent is not None else "",
                    "job_url": f"{settings.FRONTEND_URL}/r/jobs/{job.pk}#questions"
                    if for_headhunter
                    else f"{settings.FRONTEND_URL}/jobs/{job.pk}#questions",
                },
            )
        except Exception:
            logger.exception("Could not build the comment email for %s", user.pk)
            continue
        told.add(address)
        send_email_async(message)
