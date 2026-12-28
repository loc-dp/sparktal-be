import uuid
from typing import ClassVar

from django.db import models
from django.db.models import Q

from apps.accounts.models import User
from apps.notifications.kinds import NotificationKind


class Notification(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # No index of its own: `notifications_user_recent` starts with the user.
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="notifications", db_index=False
    )
    kind = models.CharField(max_length=32, choices=NotificationKind.choices)
    payload = models.JSONField(default=dict, blank=True)
    # Names the event, so it is told once (or counted once, when collapsed). Empty: always new.
    dedupe_key = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-id")
        constraints: ClassVar[list[models.BaseConstraint]] = [
            # Unread only: a read row keeps its key (so a told event is never told again), yet a
            # collapsed event may open a new row once the earlier one has been read.
            models.UniqueConstraint(
                fields=("user", "dedupe_key"),
                condition=~Q(dedupe_key="") & Q(read_at__isnull=True),
                name="notifications_unread_dedupe_key",
            )
        ]
        indexes: ClassVar[list[models.Index]] = [
            # The feed and the unread count: one user's rows, newest first.
            models.Index(fields=("user", "-created_at"), name="notifications_user_recent"),
            # `retract()` finds an event's rows by its key alone, across users.
            models.Index(fields=("dedupe_key",), name="notifications_dedupe_key"),
        ]

    def __str__(self) -> str:
        return f"{self.kind} → {self.user_id}"
