from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.notifications.models import Notification
from apps.notifications.tests.factories import NotificationFactory, make_user

pytestmark = pytest.mark.django_db

LIST = "/api/v1/notifications"
UNREAD = "/api/v1/notifications/unread-count"
READ = "/api/v1/notifications/read"


def test_list_and_unread_count_scoped_to_user(auth_client: APIClient, user: User) -> None:
    stranger = make_user()
    NotificationFactory(user=stranger)
    older = NotificationFactory(user=user, payload={"candidate_name": "Quân"})
    Notification.objects.filter(pk=older.pk).update(created_at=timezone.now() - timedelta(days=1))
    newer = NotificationFactory(user=user, read_at=timezone.now())

    body = auth_client.get(LIST).json()
    assert body["count"] == 2
    assert body["next"] is None
    assert body["previous"] is None
    assert [row["id"] for row in body["results"]] == [str(newer.pk), str(older.pk)]
    assert set(body["results"][0]) == {
        "id",
        "kind",
        "payload",
        "dedupe_key",
        "created_at",
        "read_at",
    }
    assert body["results"][1]["payload"] == {"candidate_name": "Quân"}

    unread = auth_client.get(LIST, {"unread": "true"}).json()
    assert [row["id"] for row in unread["results"]] == [str(older.pk)]
    assert auth_client.get(UNREAD).json() == {"count": 1}


def test_list_pages_of_25(auth_client: APIClient, user: User) -> None:
    for _ in range(30):
        NotificationFactory(user=user)
    first = auth_client.get(LIST).json()
    assert (first["count"], len(first["results"])) == (30, 25)
    second = auth_client.get(first["next"]).json()
    assert len(second["results"]) == 5


def test_mark_read_ids_and_all(auth_client: APIClient, user: User) -> None:
    rows = [NotificationFactory(user=user) for _ in range(3)]
    stranger_row = NotificationFactory(user=make_user())

    response = auth_client.post(
        READ, {"ids": [str(rows[0].pk), str(stranger_row.pk)]}, format="json"
    )
    assert response.status_code == 200
    assert response.json() == {"count": 2}
    stranger_row.refresh_from_db()
    assert stranger_row.read_at is None
    rows[0].refresh_from_db()
    assert rows[0].read_at is not None

    assert auth_client.post(READ, {"all": True}, format="json").json() == {"count": 0}
    assert Notification.objects.filter(user=user, read_at__isnull=True).count() == 0
    stranger_row.refresh_from_db()
    assert stranger_row.read_at is None


def test_mark_read_keeps_the_first_read_time(auth_client: APIClient, user: User) -> None:
    row = NotificationFactory(user=user)
    auth_client.post(READ, {"ids": [str(row.pk)]}, format="json")
    row.refresh_from_db()
    first = row.read_at
    auth_client.post(READ, {"all": True}, format="json")
    row.refresh_from_db()
    assert row.read_at == first


@pytest.mark.parametrize("body", [{}, {"all": False}, {"ids": ["nope"]}])
def test_mark_read_needs_ids_or_all(auth_client: APIClient, body: dict[str, object]) -> None:
    assert auth_client.post(READ, body, format="json").status_code == 400


def test_the_feed_needs_a_login(api_client: APIClient) -> None:
    assert api_client.get(LIST).status_code in (401, 403)
    assert api_client.get(UNREAD).status_code in (401, 403)
    assert api_client.post(READ, {"all": True}, format="json").status_code in (401, 403)


def test_list_rows_carry_their_dedupe_key(auth_client: APIClient, user: User) -> None:
    keyed = NotificationFactory(user=user, dedupe_key="stage:abc")
    plain = NotificationFactory(user=user)
    Notification.objects.filter(pk=plain.pk).update(created_at=timezone.now() - timedelta(days=1))

    rows = {row["id"]: row for row in auth_client.get(LIST).json()["results"]}
    assert rows[str(keyed.pk)]["dedupe_key"] == "stage:abc"
    assert rows[str(plain.pk)]["dedupe_key"] == ""
