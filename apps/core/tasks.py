import logging
import smtplib
from collections.abc import Sequence

from celery import shared_task
from django.core.mail import EmailMultiAlternatives
from django.core.management import call_command

logger = logging.getLogger(__name__)


@shared_task(ignore_result=False)
def ping() -> str:
    """Smoke task used to prove the Celery wiring (eager in tests)."""
    return "pong"


@shared_task(name="core.clear_expired_sessions")
def clear_expired_sessions() -> None:
    """Purge expired rows from `django_session` so the table does not grow unbounded."""
    call_command("clearsessions")


@shared_task(
    name="core.send_email",
    autoretry_for=(smtplib.SMTPException, OSError),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def send_email_task(
    *,
    subject: str,
    body: str,
    from_email: str,
    to: Sequence[str],
    html_body: str | None = None,
) -> None:
    """Send a non-blocking notification email on a worker with retry on transient SMTP errors."""
    message = EmailMultiAlternatives(subject=subject, body=body, from_email=from_email, to=list(to))
    if html_body:
        message.attach_alternative(html_body, "text/html")
    message.send()
