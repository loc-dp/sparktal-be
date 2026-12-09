import copy
import json
import logging
from collections.abc import Iterable
from typing import Any

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.renderers import JSONRenderer

from apps.accounts.models import User
from apps.chat.events import push_to_user
from apps.notifications.kinds import NotificationKind
from apps.notifications.models import Notification
from apps.notifications.serializers import NotificationSerializer
from apps.recruiters.models import RecruiterStatus

logger = logging.getLogger(__name__)

ATTEMPTS = 2


def push(user: User, event: dict[str, Any]) -> None:
    """Send `event` to the sockets of `user`. A dead channel layer never fails the caller: the
    row is saved, and the feed shows it at the next load."""
    try:
        push_to_user(user, event)
    except Exception:
        logger.exception("Could not push %s to user %s", event.get("type"), user.pk)


def serialized(notification: Notification) -> dict[str, Any]:
    """The row as the feed returns it, safe for the channel layer (UUIDs and dates as text)."""
    rendered: dict[str, Any] = json.loads(
        JSONRenderer().render(NotificationSerializer(notification).data)
    )
    return rendered


def notify(
    users: Iterable[User],
    kind: str,
    payload: dict[str, Any],
    *,
    dedupe_key: str = "",
    collapse: bool = False,
) -> None:
    """Tell `users` about `kind`, once the surrounding transaction commits.

    Inactive users and headhunters who are not approved are skipped. With a `dedupe_key`, a
    user who already has a row with that key is not told again; with `collapse` as well, an
    unread row with the key is refreshed instead (newest time, `payload["count"]` one higher),
    and only a read row makes a new one.
    """
    if kind not in NotificationKind.values:
        raise ValueError(f"kind must be one of {NotificationKind.values}, not {kind!r}")
    user_ids = list(dict.fromkeys(user.pk for user in users))
    if not user_ids:
        return
    # A copy, so the caller changing its dict after this call cannot change what is stored.
    body = copy.deepcopy(payload)
    transaction.on_commit(lambda: _deliver(user_ids, kind, body, dedupe_key, collapse), robust=True)


def retract(*, dedupe_key: str) -> int:
    """Delete the unread rows with `dedupe_key`, as if the event never happened, and tell their
    owners' sockets. A read row stays. Returns how many rows went."""
    if not dedupe_key:
        return 0
    unread = Notification.objects.filter(dedupe_key=dedupe_key, read_at__isnull=True)
    with transaction.atomic():
        # Lock the rows, so a mark-read cannot slip in between the read and the delete; the
        # delete keeps the unread filter as well.
        rows = list(unread.select_related("user").select_for_update(of=("self",)))
        if not rows:
            return 0
        unread.filter(pk__in=[row.pk for row in rows]).delete()
    event = {"type": "notification.retracted", "dedupe_key": dedupe_key}
    owners = {row.user_id: row.user for row in rows}
    transaction.on_commit(lambda: _push_all(owners.values(), event), robust=True)
    return len(rows)


def _push_all(users: Iterable[User], event: dict[str, Any]) -> None:
    for user in users:
        push(user, event)


def _deliver(
    user_ids: list[Any], kind: str, payload: dict[str, Any], dedupe_key: str, collapse: bool
) -> None:
    # A headhunter who is pending or was rejected gets nothing, as on every other recruiter
    # surface; company users have no profile and pass. Still one query.
    recipients = User.objects.filter(pk__in=user_ids, is_active=True).exclude(
        recruiter__status__in=[RecruiterStatus.PENDING, RecruiterStatus.REJECTED]
    )
    for user in recipients:
        try:
            row = _store(user, kind, payload, dedupe_key, collapse)
            if row is not None:
                push(user, {"type": "notification", "notification": serialized(row)})
        except Exception:
            # One user's failure must not starve the others.
            logger.exception("Could not notify user %s of %s", user.pk, kind)


def _store(
    user: User, kind: str, payload: dict[str, Any], dedupe_key: str, collapse: bool
) -> Notification | None:
    for _ in range(ATTEMPTS):
        try:
            with transaction.atomic():
                return _store_once(user, kind, payload, dedupe_key, collapse)
        except IntegrityError:
            # A concurrent notify took the key between our check and our insert; look again.
            continue
    logger.warning(
        "Gave up notifying user %s of %s (key %r) after %s integrity errors",
        user.pk,
        kind,
        dedupe_key,
        ATTEMPTS,
    )
    return None


def _store_once(
    user: User, kind: str, payload: dict[str, Any], dedupe_key: str, collapse: bool
) -> Notification | None:
    if dedupe_key:
        same_key = Notification.objects.select_for_update().filter(user=user, dedupe_key=dedupe_key)
        if collapse:
            unread = same_key.filter(read_at__isnull=True).first()
            if unread is not None:
                count = int(unread.payload.get("count", 1)) + 1
                unread.payload = {**payload, "count": count}
                unread.created_at = timezone.now()
                unread.save(update_fields=["payload", "created_at"])
                return unread
        elif same_key.exists():
            return None
    body = {**payload, "count": payload.get("count", 1)} if collapse else payload
    return Notification.objects.create(user=user, kind=kind, payload=body, dedupe_key=dedupe_key)
