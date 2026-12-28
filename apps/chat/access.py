from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from django.db.models import (
    Count,
    DateTimeField,
    Exists,
    F,
    FilteredRelation,
    IntegerField,
    Max,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
)
from django.db.models.functions import Coalesce

from apps.accounts.models import User, UserKind
from apps.accounts.staff import is_sparktal_staff, staff_users
from apps.chat.models import Channel, ChannelRead, Message, MessageKind
from apps.jobs.access import can_view_job, jobs_visible_to, members_who_can_view
from apps.recruiters.access import approved_recruiter

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

# Chat is candidate threads only. A general thread (no application) of a job and headhunter is
# retired: its old rows stay in the database and in the Django admin, but no rule below lets
# anyone list, open, write in or be told about one.


def channels_visible_to(user: User | None) -> QuerySet[Channel]:
    """Candidate channels only. A headhunter: their own (one exists only because they submitted
    that CV, so it stays theirs after they leave the job), and only while Sparktal has approved
    them: a pending or rejected one reaches none. Ops: every one. Anyone else: those of the jobs
    they can see."""
    if user is None or not user.is_authenticated:
        return Channel.objects.none()
    candidate_threads = Channel.objects.filter(application__isnull=False)
    if is_sparktal_staff(user):
        return candidate_threads
    if user.kind == UserKind.RECRUITER:
        if approved_recruiter(user) is None:
            return Channel.objects.none()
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
    if is_sparktal_staff(user):
        return True
    if user.kind == UserKind.RECRUITER:
        return approved_recruiter(user) is not None and channel.recruiter.user_id == user.pk
    return can_view_job(user, channel.job)


def can_post_to_channel(user: User | None, channel: Channel) -> bool:
    """Who may open a channel may write in it, whatever the job's status or the candidate's
    stage."""
    return can_access_channel(user, channel)


def channel_audience(channel: Channel) -> list[User]:
    """Who gets a socket event for a message in `channel`: everyone who may open it, so nobody
    for a general channel. The company side is `members_who_can_view` (one query, active people
    only); the headhunter side is the thread's own headhunter; ops is whoever has written in the
    thread (an ops account that has not joined it gets no events)."""
    if channel.application_id is None:
        return []
    audience = members_who_can_view(channel.job)
    audience.extend(
        staff_users()
        .filter(
            pk__in=Message.objects.filter(channel=channel, kind=MessageKind.USER).values(
                "author_id"
            )
        )
        .order_by("full_name", "pk")
    )
    recruiter_user = channel.recruiter.user
    if recruiter_user.is_active and can_access_channel(recruiter_user, channel):
        audience.append(recruiter_user)
    return audience


def _unread(messages: QuerySet[Message], user: User, last_read: Coalesce | F) -> QuerySet[Message]:
    """Those of `messages` that are news to `user`, who last read their thread at `last_read`:
    the one statement of the rules, for both ways of counting below."""
    # A system line (the "submitted" line, an interview summary) only counts once a person has
    # written in the thread: those from before the first user message are the thread's backstory,
    # not news. With no user message there is no such moment, so none of them counts.
    first_written = (
        Message.objects.filter(channel=OuterRef("channel"), kind=MessageKind.USER)
        .order_by("created_at", "id")
        .values("created_at")[:1]
    )
    return (
        messages.filter(created_at__gt=last_read)
        .filter(Q(author__isnull=True) | ~Q(author_id=user.pk))
        .filter(Q(kind=MessageKind.USER) | Q(created_at__gt=Subquery(first_written)))
        .order_by()
    )


def with_unread_count(queryset: QuerySet[Channel], user: User) -> QuerySet[Channel]:
    """Annotate `unread_count`, row by row. For a whole list at once, `unread_messages`."""
    last_read = Coalesce(
        Subquery(
            ChannelRead.objects.filter(channel=OuterRef(OuterRef("pk")), user_id=user.pk).values(
                "last_read_at"
            )[:1]
        ),
        Value(EPOCH, output_field=DateTimeField()),
    )
    unread = (
        _unread(Message.objects.filter(channel=OuterRef("pk")), user, last_read)
        .values("channel")
        .annotate(total=Count("pk"))
        .values("total")
    )
    return queryset.annotate(
        unread_count=Coalesce(Subquery(unread, output_field=IntegerField()), Value(0))
    )


def unread_messages(channels: QuerySet[Any, Any] | list[UUID], user: User) -> QuerySet[Message]:
    """The unread messages of `channels` for `user`, as one query: count it, or group it by
    `channel_id`. It does not check that `user` may see `channels`."""
    messages = (
        Message.objects.filter(channel__in=channels)
        # At most one row: a user has one read marker per thread.
        .annotate(
            marker=FilteredRelation("channel__reads", condition=Q(channel__reads__user=user.pk))
        )
        # Named before it is filtered on: an `F()` into `marker` written inside `filter()` makes
        # the join an inner one, which drops every thread the user never opened.
        .alias(
            last_read=Coalesce(
                F("marker__last_read_at"), Value(EPOCH, output_field=DateTimeField())
            )
        )
    )
    return _unread(messages, user, F("last_read"))


def with_counterpart_read(queryset: QuerySet[Channel], user: User) -> QuerySet[Channel]:
    """Annotate `counterpart_read_at`: when the other side last opened the thread.

    A company viewer gets the headhunter's own `last_read_at`; a headhunter gets the latest of
    the company people's. Ops has no counterpart, so null. A message is "seen" when its
    `created_at` is at or before this moment.
    """
    field = DateTimeField(null=True)
    read: Subquery | Value
    if user.kind == UserKind.COMPANY:
        read = Subquery(
            ChannelRead.objects.filter(
                channel=OuterRef("pk"), user_id=OuterRef("recruiter__user_id")
            ).values("last_read_at")[:1],
            output_field=field,
        )
    elif user.kind == UserKind.RECRUITER:
        read = Subquery(
            ChannelRead.objects.filter(channel=OuterRef("pk"), user__kind=UserKind.COMPANY)
            .order_by()
            .values("channel")
            .annotate(latest=Max("last_read_at"))
            .values("latest"),
            output_field=field,
        )
    else:
        read = Value(None, output_field=field)
    return queryset.annotate(counterpart_read_at=read)
