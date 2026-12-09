"""Email backend for staging: real SMTP, but only to the people listed.

Staging holds a copy of production's accounts, so any email it sends (invites, password resets,
notifications) could reach a real customer. With EMAIL_BACKEND set to this class, every recipient
not in EMAIL_ALLOWED_RECIPIENTS is removed, and a message left with nobody is not sent at all.
"""

import copy
import logging
from collections.abc import Sequence

from django.conf import settings
from django.core.mail import EmailMessage
from django.core.mail.backends.smtp import EmailBackend

logger = logging.getLogger(__name__)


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
