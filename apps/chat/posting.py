"""The only way to write a chat message: the chat page, the Discussion panel on candidate detail
and system lines all come here. Only two others write rows of their own, and neither tells anyone:
the demo seeder, back-dated, and `MessageInline` in the Django admin."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from django.core.files.uploadedfile import UploadedFile
from django.db import transaction

from apps.accounts.models import User
from apps.candidates.models import Application
from apps.chat.events import queue_broadcast
from apps.chat.mentions import announce
from apps.chat.models import Channel, Message, MessageKind


def ensure_candidate_channel(application: Application) -> tuple[Channel, bool]:
    """The thread about this one submitted candidate, made if missing.

    Race safe: a second caller's insert hits the one-to-one `Channel.application`, which
    `get_or_create` takes inside its own savepoint and answers by reading the row the first caller
    made, so the caller's transaction goes on.
    """
    return Channel.objects.get_or_create(
        application=application,
        defaults={"job": application.job, "recruiter": application.recruiter},
    )


def write_message(
    channel: Channel,
    *,
    author: User | None,
    body: str,
    kind: str,
    attachment: UploadedFile[Any] | None = None,
    quote_source: str = "",
    quote_text: str = "",
) -> Message:
    """The row only: nobody is told. Everything but the silent "submitted" line wants
    `post_message`."""
    return Message.objects.create(
        channel=channel,
        application=channel.application,
        author=author,
        kind=kind,
        body=body,
        attachment=attachment,
        attachment_name=getattr(attachment, "name", "") or "",
        attachment_size=getattr(attachment, "size", 0) or 0,
        quote_source=quote_source,
        quote_text=quote_text,
    )


def post_message(
    channel: Channel,
    *,
    author: User | None,
    body: str = "",
    kind: str = MessageKind.USER,
    attachment: UploadedFile[Any] | None = None,
    quote_source: str = "",
    quote_text: str = "",
    mentions: Sequence[User] = (),
    client_id: str | None = None,
) -> Message:
    """Write into the thread and push it to every open socket after the commit. A person's
    message also tells the other side, and anyone in `mentions`. The caller has already cleaned
    the text and checked the file and the mentions."""
    with transaction.atomic():
        message = write_message(
            channel,
            author=author,
            body=body,
            kind=kind,
            attachment=attachment,
            quote_source=quote_source,
            quote_text=quote_text,
        )
        if client_id:
            message._client_id = client_id  # type: ignore[attr-defined]
        if mentions:
            message.mentions.set(mentions)
        transaction.on_commit(lambda: queue_broadcast(message), robust=True)
        if kind == MessageKind.USER and author is not None:
            announce(message, channel)
    return message


def post_system_message(application: Application, body: str) -> Message:
    channel, _ = ensure_candidate_channel(application)
    channel.application = application  # the caller's row, so writing does not read it again
    return post_message(channel, author=None, body=body, kind=MessageKind.SYSTEM)
