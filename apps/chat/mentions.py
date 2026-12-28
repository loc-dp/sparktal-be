"""@mentions: who a message may name, and the notifications a posted message sends.

A mention names a company person who can see the job, so only they can be picked (never ops,
never a headhunter). A headhunter's mentions are dropped without an error. The same two rules
serve the chat endpoint and the candidate discussion endpoint.
"""

from collections.abc import Iterable
from uuid import UUID

from rest_framework import serializers

from apps.accounts.models import User, UserKind
from apps.chat.models import Channel, Message
from apps.core.errors import coded
from apps.jobs.access import members_who_can_view
from apps.jobs.models import Job
from apps.notifications.emitters import emit_mention, emit_new_message

MENTION_NOT_ALLOWED = coded(
    "You can only mention people who can see this job.", "mention_not_allowed"
)


def mentionable(job: Job, *, excluding: User) -> list[User]:
    """The company people who can see `job`, but `excluding` (the person typing)."""
    return [member for member in members_who_can_view(job) if member.pk != excluding.pk]


def resolve_mentions(author: User, job: Job, ids: Iterable[UUID]) -> list[User]:
    """The users `author` names, checked against who can see `job`.

    A headhunter gets an empty list whatever they sent. Anyone else raises a 400 on `mentions`
    when one id is not a company person who can see the job.
    """
    if author.kind == UserKind.RECRUITER:
        return []
    wanted = list(dict.fromkeys(ids))
    if not wanted:
        return []
    viewers = {member.pk: member for member in members_who_can_view(job)}
    if any(pk not in viewers for pk in wanted):
        raise serializers.ValidationError({"mentions": [MENTION_NOT_ALLOWED]})
    return [viewers[pk] for pk in wanted]


def announce(message: Message, channel: Channel) -> None:
    """Tell the other side of a new user message, and anyone it mentions. Call it in the
    request that stored the message; both emitters deliver after the commit."""
    emit_new_message(message, channel)
    emit_mention(message, channel)
