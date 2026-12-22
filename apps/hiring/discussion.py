"""Messages about one candidate, posted into that candidate's chat thread."""

from collections.abc import Sequence

from django.db import transaction

from apps.accounts.models import User
from apps.candidates.models import Application
from apps.chat.events import broadcast_message
from apps.chat.mentions import announce
from apps.chat.models import Message, MessageKind
from apps.chat.signals import ensure_candidate_channel


def post_message(
    application: Application,
    *,
    author: User | None,
    body: str,
    kind: str = MessageKind.USER,
    mentions: Sequence[User] = (),
    client_id: str | None = None,
) -> Message:
    """Write into the candidate's thread. A person's message also tells the other side, and
    anyone in `mentions` (already checked by the caller)."""
    channel, _ = ensure_candidate_channel(application)
    with transaction.atomic():
        message = Message.objects.create(
            channel=channel, application=application, author=author, kind=kind, body=body
        )
        if client_id:
            message._client_id = client_id  # type: ignore[attr-defined]
        if mentions:
            message.mentions.set(mentions)
        transaction.on_commit(lambda: broadcast_message(message), robust=True)
        if kind == MessageKind.USER and author is not None:
            announce(message, channel)
    return message


def post_system_message(application: Application, body: str) -> Message:
    return post_message(application, author=None, body=body, kind=MessageKind.SYSTEM)
