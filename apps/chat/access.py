from datetime import UTC, datetime

from django.db.models import (
    Count,
    DateTimeField,
    Exists,
    IntegerField,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
)
from django.db.models.functions import Coalesce

from apps.accounts.models import User, UserKind
from apps.chat.models import Channel, ChannelRead, Message, MessageKind
from apps.jobs.access import can_view_job, jobs_visible_to

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

# Chat is candidate threads only. A general thread (no application) of a job and headhunter is
# retired: its old rows stay in the database and in the Django admin, but no rule below lets
# anyone list, open, write in or be told about one.


def channels_visible_to(user: User | None) -> QuerySet[Channel]:
    """Candidate channels only. A headhunter: their own (one exists only because they submitted
    that CV, so it stays theirs after they leave the job). Anyone else: those of the jobs they
    can see."""
    if user is None or not user.is_authenticated:
        return Channel.objects.none()
    candidate_threads = Channel.objects.filter(application__isnull=False)
    if user.kind == UserKind.RECRUITER:
        return candidate_threads.filter(recruiter__user=user)
    return candidate_threads.filter(job__in=jobs_visible_to(user))


def channels_listed_for(user: User | None) -> QuerySet[Channel]:
    """`channels_visible_to(user)` that have at least one message of kind USER: a thread only
    shows in the chat list once a person has written in it. System lines (the "submitted" line,
    interview summaries) never list one. Every visible thread still opens by id."""
    written_in = Message.objects.filter(channel=OuterRef("pk"), kind=MessageKind.USER)
    return channels_visible_to(user).filter(Exists(written_in))


def can_access_channel(user: User | None, channel: Channel) -> bool:
    """`channels_visible_to` for one row: False for any general channel."""
    if user is None or not user.is_authenticated or channel.application_id is None:
        return False
    if user.kind == UserKind.RECRUITER:
        return channel.recruiter.user_id == user.pk
    return can_view_job(user, channel.job)


def can_post_to_channel(user: User | None, channel: Channel) -> bool:
    """Who may open a channel may write in it, whatever the job's status or the candidate's
    stage."""
    return can_access_channel(user, channel)


def channel_audience(channel: Channel) -> list[User]:
    """Who gets a socket event for a message in `channel`: everyone who may open it, so nobody
    for a general channel."""
    if channel.application_id is None:
        return []
    members = User.objects.filter(membership__company_id=channel.job.company_id).select_related(
        "membership"
    )
    audience = [member for member in members if can_view_job(member, channel.job)]
    recruiter_user = channel.recruiter.user
    if recruiter_user.is_active and can_access_channel(recruiter_user, channel):
        audience.append(recruiter_user)
    return audience


def with_unread_count(queryset: QuerySet[Channel], user: User) -> QuerySet[Channel]:
    last_read = Coalesce(
        Subquery(
            ChannelRead.objects.filter(channel=OuterRef(OuterRef("pk")), user_id=user.pk).values(
                "last_read_at"
            )[:1]
        ),
        Value(EPOCH, output_field=DateTimeField()),
    )
    # A system line (the "submitted" line, an interview summary) only counts once a person has
    # written in the thread: those from before the first user message are the thread's backstory,
    # not news. With no user message there is no such moment, so none of them counts.
    first_written = (
        Message.objects.filter(channel=OuterRef(OuterRef("pk")), kind=MessageKind.USER)
        .order_by("created_at", "id")
        .values("created_at")[:1]
    )
    unread = (
        Message.objects.filter(channel=OuterRef("pk"), created_at__gt=last_read)
        .filter(Q(author__isnull=True) | ~Q(author_id=user.pk))
        .filter(
            Q(kind=MessageKind.USER) | Q(created_at__gt=Subquery(first_written)),
        )
        .order_by()
        .values("channel")
        .annotate(total=Count("pk"))
        .values("total")
    )
    return queryset.annotate(
        unread_count=Coalesce(Subquery(unread, output_field=IntegerField()), Value(0))
    )
