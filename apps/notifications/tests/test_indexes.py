"""The feed reads one user's newest rows; retract() finds rows by dedupe_key alone."""

import pytest
from django.db import connection

from apps.notifications.models import Notification

pytestmark = pytest.mark.django_db


def _indexes() -> dict[str, dict[str, object]]:
    with connection.cursor() as cursor:
        found = connection.introspection.get_constraints(cursor, Notification._meta.db_table)
    return {name: info for name, info in found.items() if info["index"]}


def test_feed_index_is_user_then_newest_first() -> None:
    index = _indexes()["notifications_user_recent"]
    assert index["columns"] == ["user_id", "created_at"]
    assert index["orders"] == ["ASC", "DESC"]


def test_dedupe_key_has_its_own_index() -> None:
    assert _indexes()["notifications_dedupe_key"]["columns"] == ["dedupe_key"]


def test_user_has_no_index_of_its_own() -> None:
    # `(user, -created_at)` and the unread-key constraint both start with the user.
    assert [info for info in _indexes().values() if info["columns"] == ["user_id"]] == []
