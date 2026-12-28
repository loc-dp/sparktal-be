"""Socket fan-out, run by the `io` worker.

That worker's threads pool has no task time limits: the socket timeouts in CHANNEL_LAYERS are
what end a send to a Redis that does not answer.
"""

from celery import shared_task

from apps.chat.events import broadcast_message
from apps.chat.models import Message


@shared_task(name="chat.broadcast_message")
def broadcast_message_task(message_id: str, client_id: str | None = None) -> bool:
    """Push the message to everyone in its thread; False if it is gone."""
    message = (
        Message.objects.select_related(
            "channel__job",
            "channel__recruiter__user",
            "author__recruiter",
            "application__candidate",
        )
        .filter(pk=message_id)
        .first()
    )
    if message is None:
        return False
    broadcast_message(message, client_id=client_id)
    return True
