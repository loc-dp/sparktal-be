"""A job's Q&A thread."""

from typing import Any

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.jobs.comments import COMMENT_MAX_LENGTH, author_name
from apps.jobs.models import JobComment


class JobCommentCreateSerializer(serializers.Serializer[Any]):
    body = serializers.CharField(max_length=COMMENT_MAX_LENGTH)  # trimmed; blank is refused
    # DRF's own `Field.parent` is the same name; the API field is `parent` all the same.
    parent = serializers.UUIDField(required=False, allow_null=True, default=None)  # type: ignore[assignment]


class JobCommentSerializer(serializers.ModelSerializer[JobComment]):
    """One comment as its viewer may see it; `replies` is always a list.

    There is no author id of any kind: a headhunter must not be able to tell two other
    headhunters apart, or find who one of them is. `author_name` is the viewer's view of the
    author (spec §5.3): a headhunter's nickname only to the company side and to the headhunter
    themselves; on the company side the name, else the email for a colleague and the company's
    name for a headhunter; `null` once the account is gone.

    The context carries `viewer`, `company_name` and `may_delete` (the viewer may take their own
    comments down on this job right now), so no row costs a query.
    """

    author_kind = serializers.SerializerMethodField()
    author_name = serializers.SerializerMethodField()
    mine = serializers.SerializerMethodField()
    can_delete = serializers.SerializerMethodField()
    replies = serializers.SerializerMethodField()

    class Meta:
        model = JobComment
        fields: tuple[str, ...] = (
            "id",
            "body",
            "created_at",
            "author_kind",
            "author_name",
            "mine",
            "can_delete",
            "replies",
        )
        read_only_fields = fields

    @extend_schema_field(serializers.ChoiceField(choices=("company", "recruiter")))
    def get_author_kind(self, obj: JobComment) -> str:
        return "recruiter" if obj.from_recruiter else "company"

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_author_name(self, obj: JobComment) -> str | None:
        return author_name(obj, self.context["viewer"], str(self.context["company_name"]))

    def get_mine(self, obj: JobComment) -> bool:
        return obj.author_id is not None and obj.author_id == self.context["viewer"].pk

    def get_can_delete(self, obj: JobComment) -> bool:
        return bool(self.context["may_delete"]) and self.get_mine(obj)

    @extend_schema_field({"type": "array", "items": {"$ref": "#/components/schemas/JobComment"}})
    def get_replies(self, obj: JobComment) -> list[Any]:
        """The replies still shown, on a top-level comment; a reply has none (an empty list,
        and its `replies` relation is never touched)."""
        if obj.parent_id is not None:
            return []
        replies = getattr(obj, "visible_replies", [])
        return list(JobCommentSerializer(replies, many=True, context=self.context).data)


class JobCommentThreadSerializer(serializers.Serializer[Any]):
    can_write = serializers.BooleanField(read_only=True)
    can_hide = serializers.BooleanField(read_only=True)
    comments = JobCommentSerializer(many=True, read_only=True)
