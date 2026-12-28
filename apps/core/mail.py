"""Sending mail: the queue every notification email goes through, and the staging backend.

Staging holds a copy of production's accounts, so any email it sends (invites, password resets,
notifications) could reach a real customer. With EMAIL_BACKEND set to `AllowListEmailBackend`,
every recipient not in EMAIL_ALLOWED_RECIPIENTS is removed, and a message left with nobody is not
sent at all.
"""

import copy
import logging
from collections.abc import Sequence
from decimal import Decimal

from django.conf import settings
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.core.mail.backends.smtp import EmailBackend

from apps.core.tasks import send_email_task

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
    broker is unavailable, never raising inside an HTTP request.

    The publish is tried once, so the wait for a broker that does not answer is the socket timeouts
    of CELERY_BROKER_TRANSPORT_OPTIONS: a retried publish would wait longer and queue the email
    again. A publish that times out although Redis already took it may still send it twice, once
    from the queue and once from here; that is accepted over losing it."""
    html_body = next(
        (str(content) for content, mimetype in message.alternatives if mimetype == "text/html"),
        None,
    )
    try:
        send_email_task.apply_async(
            kwargs={
                "subject": str(message.subject),
                "body": str(message.body),
                "from_email": str(message.from_email or settings.DEFAULT_FROM_EMAIL),
                "to": list(message.to),
                "html_body": html_body,
            },
            retry=False,
        )
    except Exception:
        logger.exception(
            "Could not queue notification email to %d recipient(s); falling back to sync send",
            len(message.to),
        )
        send_safely(message)


def format_vnd(amount: Decimal) -> str:
    """`120.000.000`, as the marketplace writes VND."""
    return f"{int(amount):,}".replace(",", ".")


class AllowListEmailBackend(EmailBackend):
    def send_messages(self, email_messages: Sequence[EmailMessage]) -> int:
        allowed = {address.strip().lower() for address in settings.EMAIL_ALLOWED_RECIPIENTS}
        kept: list[EmailMessage] = []
        dropped = 0
        for message in email_messages:
            filtered = copy.copy(message)
            filtered.to = [a for a in message.to if a.strip().lower() in allowed]
            filtered.cc = [a for a in message.cc if a.strip().lower() in allowed]
            filtered.bcc = [a for a in message.bcc if a.strip().lower() in allowed]
            removed = (
                len(message.to)
                + len(message.cc)
                + len(message.bcc)
                - len(filtered.to)
                - len(filtered.cc)
                - len(filtered.bcc)
            )
            dropped += removed
            if filtered.to or filtered.cc or filtered.bcc:
                kept.append(filtered if removed else message)
        if dropped:
            logger.info("Allow-list email backend dropped %d recipient(s)", dropped)
        if not kept:
            return 0
        return super().send_messages(kept) or 0
