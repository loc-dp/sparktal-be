from rest_framework import serializers

from apps.notifications.models import Notification


class NotificationSerializer(serializers.ModelSerializer[Notification]):
    class Meta:
        model = Notification
        fields = ("id", "kind", "payload", "dedupe_key", "created_at", "read_at")
        read_only_fields = fields


class UnreadCountSerializer(serializers.Serializer[dict[str, int]]):
    count = serializers.IntegerField(help_text="Unread notifications.")


class MarkReadSerializer(serializers.Serializer[dict[str, object]]):
    ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, allow_empty=True, max_length=200
    )
    all = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs: dict[str, object]) -> dict[str, object]:
        if not attrs.get("all") and "ids" not in attrs:
            raise serializers.ValidationError("Send ids or all.", code="invalid_request")
        return attrs
