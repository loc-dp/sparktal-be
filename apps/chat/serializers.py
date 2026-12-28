import html
from typing import Any, ClassVar
from uuid import UUID

import nh3
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.accounts.models import User, UserKind
from apps.chat.attachments import validate_attachment
from apps.chat.mentions import resolve_mentions
from apps.chat.models import BODY_MAX_LENGTH, Channel, Message, MessageKind
from apps.companies.models import CompanyRole
from apps.core.errors import coded
from apps.jobs.models import JobStatus

MAX_MENTIONS = 50
MAX_FILTER_APPLICATIONS = 100

EMPTY_MESSAGE = coded("Type a message or attach a file.", "message_empty")
MESSAGE_TOO_LONG = coded(
    f"A message can be at most {BODY_MAX_LENGTH} characters.", "message_too_long"
)
# The attribute the channel list prefetches the newest message of each channel into.
LATEST_MESSAGE = "latest_message"


OPS_NAME = "Sparktal Ops"


def display_name(user: User | None) -> str:
    """How a person is named in chat. A headhunter is their nickname, and ops is "Sparktal Ops"
    to everyone, so no staff member's own name leaves the building."""
    if user is None:
        return "System"
    if user.kind == UserKind.STAFF:
        return OPS_NAME
    if user.kind == UserKind.RECRUITER:
        profile = getattr(user, "recruiter", None)
        return profile.nickname if profile is not None else "Recruiter"
    return user.full_name


def sanitise_body(value: str) -> str:
    """Plain text: `value` as it was typed, less its markup.

    `nh3` answers with HTML, so `&`, `<` and `>` come out as entities. Escaping every `&` first
    keeps an entity that was typed as it is, and makes the ones to turn back `nh3`'s own. The
    result can hold `<`: whoever shows it escapes it for their own format."""
    html_text = nh3.clean(
        (value or "").replace("&", "&amp;"), tags=set(), attributes={}, strip_comments=True
    )
    return html.unescape(html_text).strip()


class ChannelListQuerySerializer(serializers.Serializer[Any]):
    """What the thread list and the unread count can be narrowed by (`filtered_channels`)."""

    job = serializers.UUIDField(
        required=False, help_text="Only the threads of this job. An empty value means any job."
    )
    q = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=100,
        help_text=(
            "Only threads whose candidate name or job title contains this, accents and case "
            "ignored; for company users and ops, the headhunter's nickname too."
        ),
    )
    applications = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=(
            "Only the threads of these applications: "
            f"up to {MAX_FILTER_APPLICATIONS} ids, separated by commas. "
            "An empty value means none of them: no thread, nothing unread."
        ),
    )

    def validate_applications(self, value: str) -> list[UUID]:
        if not value:
            return []
        parts = value.split(",")
        try:
            if len(parts) <= MAX_FILTER_APPLICATIONS:
                return [UUID(part) for part in parts]
        except ValueError:
            pass
        raise serializers.ValidationError(
            f"Send up to {MAX_FILTER_APPLICATIONS} application ids, separated by commas.",
            code="invalid_request",
        )


class ChannelApplicationSerializer(serializers.Serializer[Any]):
    """The candidate a thread is about."""

    id = serializers.UUIDField()
    candidate_name = serializers.CharField()


class MessageApplicationSerializer(serializers.Serializer[Any]):
    """The candidate a message is about, so Chat can link to candidate detail."""

    id = serializers.UUIDField()
    job_id = serializers.UUIDField()
    candidate_name = serializers.CharField()


# The next four only describe, for the schema, the dicts `ChannelSerializer` returns.
class ChannelJobSerializer(serializers.Serializer[Any]):
    id = serializers.UUIDField()
    title = serializers.CharField()
    status = serializers.ChoiceField(choices=JobStatus.choices)


class ChannelCompanySerializer(serializers.Serializer[Any]):
    id = serializers.UUIDField()
    name = serializers.CharField()


class ChannelRecruiterSerializer(serializers.Serializer[Any]):
    id = serializers.UUIDField()
    nickname = serializers.CharField()


class ChannelLastMessageSerializer(serializers.Serializer[Any]):
    id = serializers.UUIDField()
    kind = serializers.ChoiceField(choices=MessageKind.choices)
    body = serializers.CharField()
    author_id = serializers.UUIDField(allow_null=True)
    author_name = serializers.CharField()
    attachment_name = serializers.CharField()
    created_at = serializers.DateTimeField()


class MessageSerializer(serializers.ModelSerializer[Message]):
    application = serializers.SerializerMethodField()
    author_id = serializers.UUIDField(source="author.id", read_only=True, allow_null=True)
    author_name = serializers.SerializerMethodField()
    attachment_url = serializers.SerializerMethodField()

    class Meta:
        model = Message
        fields = (
            "id",
            "channel",
            "application",
            "kind",
            "author_id",
            "author_name",
            "body",
            "attachment_name",
            "attachment_size",
            "attachment_url",
            "quote_source",
            "quote_text",
            "created_at",
        )
        read_only_fields = fields

    @extend_schema_field(MessageApplicationSerializer(allow_null=True))
    def get_application(self, message: Message) -> dict[str, str] | None:
        application = message.application
        if application is None:
            return None
        return {
            "id": str(application.pk),
            "job_id": str(application.job_id),
            "candidate_name": application.candidate.full_name,
        }

    def get_author_name(self, message: Message) -> str:
        return display_name(message.author)

    def get_attachment_url(self, message: Message) -> str | None:
        if not message.attachment:
            return None
        return f"/api/v1/chat/messages/{message.pk}/attachment"


def mentions_field() -> serializers.ListField:
    """User ids to @-mention; repeated in multipart. Checked by `resolve_mentions`."""
    return serializers.ListField(
        child=serializers.UUIDField(), required=False, write_only=True, max_length=MAX_MENTIONS
    )


class MessageCreateSerializer(serializers.ModelSerializer[Message]):
    mentions = mentions_field()
    client_id = serializers.CharField(
        max_length=64, required=False, write_only=True, allow_blank=True
    )

    class Meta:
        model = Message
        fields = ("body", "attachment", "quote_source", "quote_text", "mentions", "client_id")
        extra_kwargs: ClassVar[dict[str, dict[str, bool]]] = {
            "body": {"required": False, "allow_blank": True}
        }

    def validate_body(self, value: str) -> str:
        if len(value) > BODY_MAX_LENGTH:
            raise serializers.ValidationError(MESSAGE_TOO_LONG)
        return sanitise_body(value)

    def validate_quote_source(self, value: str) -> str:
        return sanitise_body(value)

    def validate_quote_text(self, value: str) -> str:
        return sanitise_body(value)

    def validate_attachment(self, upload: Any) -> Any:
        if upload is None:
            return upload
        # DRF reports Django's ValidationError on the field, code and all.
        validate_attachment(upload)
        return upload

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if not attrs.get("body") and not attrs.get("attachment"):
            raise serializers.ValidationError({"body": [EMPTY_MESSAGE]})
        channel: Channel = self.context["channel"]
        attrs["mentions"] = resolve_mentions(
            self.context["request"].user, channel.job, attrs.get("mentions", [])
        )
        return attrs

    def create(self, validated_data: dict[str, Any]) -> Message:
        upload = validated_data.get("attachment")
        mentions = validated_data.pop("mentions", [])
        validated_data.pop("client_id", None)
        message = Message.objects.create(
            channel=self.context["channel"],
            application=self.context["channel"].application,
            author=self.context["request"].user,
            kind=MessageKind.USER,
            attachment_name=getattr(upload, "name", "") or "",
            attachment_size=getattr(upload, "size", 0) or 0,
            **validated_data,
        )
        if mentions:
            message.mentions.set(mentions)
        return message


class ChannelSerializer(serializers.ModelSerializer[Channel]):
    """The chat thread about one submitted candidate."""

    # Only candidate threads reach here (`channels_visible_to`). The list view prefetches the
    # newest message into `latest_message`, so a page of rows costs a fixed number of queries.
    application = serializers.SerializerMethodField()
    job = serializers.SerializerMethodField()
    company = serializers.SerializerMethodField()
    recruiter = serializers.SerializerMethodField()
    last_message = serializers.SerializerMethodField()
    unread_count = serializers.IntegerField(read_only=True)
    counterpart_read_at = serializers.DateTimeField(read_only=True, allow_null=True)

    class Meta:
        model = Channel
        fields = (
            "id",
            "application",
            "job",
            "company",
            "recruiter",
            "unread_count",
            "counterpart_read_at",
            "last_message_at",
            "last_message",
        )
        read_only_fields = fields

    @extend_schema_field(ChannelApplicationSerializer)
    def get_application(self, channel: Channel) -> dict[str, str]:
        application = channel.application
        assert application is not None, "only candidate threads are listed"
        return {"id": str(application.pk), "candidate_name": application.candidate.full_name}

    @extend_schema_field(ChannelJobSerializer)
    def get_job(self, channel: Channel) -> dict[str, Any]:
        return {
            "id": str(channel.job_id),
            "title": channel.job.title,
            "status": channel.job.status,
        }

    @extend_schema_field(ChannelCompanySerializer)
    def get_company(self, channel: Channel) -> dict[str, Any]:
        return {
            "id": str(channel.job.company_id),
            "name": channel.job.company.name,
        }

    @extend_schema_field(ChannelRecruiterSerializer)
    def get_recruiter(self, channel: Channel) -> dict[str, Any]:
        return {
            "id": str(channel.recruiter_id),
            "nickname": channel.recruiter.nickname,
        }

    @extend_schema_field(ChannelLastMessageSerializer(allow_null=True))
    def get_last_message(self, channel: Channel) -> dict[str, Any] | None:
        latest: list[Message] = getattr(channel, LATEST_MESSAGE, [])
        if not latest:
            return None
        message = latest[0]
        return {
            "id": str(message.pk),
            "kind": message.kind,
            "body": message.body,
            "author_id": str(message.author_id) if message.author_id else None,
            "author_name": display_name(message.author),
            "attachment_name": message.attachment_name,
            "created_at": message.created_at,
        }


class ChatUnreadCountSerializer(serializers.Serializer[Any]):
    """Unread messages over the threads the caller's chat list holds, or over those of them the
    filters leave."""

    unread = serializers.IntegerField()


class MessagePageSerializer(serializers.Serializer[Any]):
    results = MessageSerializer(many=True)
    has_more = serializers.BooleanField()
    # When the other side last opened the thread; null for ops, or when they never have.
    counterpart_read_at = serializers.DateTimeField(allow_null=True)


class DiscussionPageSerializer(MessagePageSerializer):
    """The messages of a candidate's thread, and the thread's id, so the Discussion panel can
    mark it read and the chat page can link to it."""

    channel_id = serializers.UUIDField()


class MentionableSerializer(serializers.Serializer[Any]):
    """A company person a message may @-mention."""

    id = serializers.UUIDField(read_only=True)
    full_name = serializers.CharField(read_only=True)
    role = serializers.ChoiceField(
        source="membership.role", choices=CompanyRole.choices, read_only=True
    )


class ReadSerializer(serializers.Serializer[Any]):
    last_read_at = serializers.DateTimeField(required=False)


class ReadResultSerializer(serializers.Serializer[Any]):
    last_read_at = serializers.DateTimeField()
    unread_count = serializers.IntegerField()
