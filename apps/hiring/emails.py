"""What recruiters hear about a hire after the offer (it fell through, or Sparktal paid them),
and what Sparktal hears when a company doubts a duplicate.

Same pattern as `apps.jobs.notifications`: a failure is logged and never reaches the request.
"""

import logging

from django.conf import settings

from apps.candidates.models import Application
from apps.core.emails import build_email
from apps.core.mail import format_vnd, send_email_async
from apps.hiring.models import LeaveReason, Placement, PlacementOutcome
from apps.jobs.notifications import ops_job_url

logger = logging.getLogger(__name__)


def _earnings_url() -> str:
    return f"{settings.FRONTEND_URL}/r/earnings"


def notify_recruiter_outcome(placement: Placement) -> None:
    """Tell the recruiter their hire never started or left during the guarantee."""
    try:
        application = placement.application
        recruiter = application.recruiter.user
        if not recruiter.is_active:
            return
        context = {
            "candidate_name": application.candidate.full_name,
            "job_title": application.job.title,
            "company_name": application.job.company.name,
            "no_show": placement.outcome == PlacementOutcome.NO_SHOW,
            "ended_on": placement.ended_on,
            # The note is optional unless the reason is "other", so the reason itself is told.
            "reason": (
                LeaveReason(placement.leave_reason).label
                if placement.outcome == PlacementOutcome.LEFT and placement.leave_reason
                else ""
            ),
            "note": placement.outcome_note,
            "earnings_url": _earnings_url(),
        }
        message = build_email("email/placement_ended", recruiter.email, context)
    except Exception:
        logger.exception("Could not prepare the placement ended email for %s", placement.pk)
        return
    send_email_async(message)


def notify_recruiter_paid(placement: Placement) -> None:
    """Tell the recruiter Sparktal paid them for a hire, with the amount and the date."""
    try:
        application = placement.application
        recruiter = application.recruiter.user
        if not recruiter.is_active or placement.paid_amount is None:
            return
        context = {
            "candidate_name": application.candidate.full_name,
            "job_title": application.job.title,
            "company_name": application.job.company.name,
            "amount": format_vnd(placement.paid_amount),
            "paid_at": placement.paid_at,
            "note": placement.payout_note,
            "earnings_url": _earnings_url(),
        }
        message = build_email("email/placement_paid", recruiter.email, context)
    except Exception:
        logger.exception("Could not prepare the placement paid email for %s", placement.pk)
        return
    send_email_async(message)


def notify_ops_duplicate_review(application: Application) -> None:
    """Tell Sparktal a company doubts a duplicate and wants it checked again."""
    if not settings.SPARKTAL_OPS_EMAIL:
        return
    try:
        first = application.duplicate_of
        requester = application.duplicate_review_requested_by
        context = {
            "candidate_name": application.candidate.full_name,
            "job_title": application.job.title,
            "company_name": application.job.company.name,
            "sent_by": application.recruiter.nickname,
            "first_sent_by": first.recruiter.nickname if first is not None else "",
            "requested_by": (requester.full_name or requester.email) if requester else "",
            "job_url": ops_job_url(application.job),
        }
        message = build_email("email/duplicate_review", settings.SPARKTAL_OPS_EMAIL, context)
    except Exception:
        logger.exception("Could not prepare the duplicate review email for %s", application.pk)
        return
    send_email_async(message)
