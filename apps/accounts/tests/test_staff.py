"""One rule for "is ops": the ops API and chat access both ask `is_sparktal_staff`."""

from typing import Any, cast

import pytest
from django.contrib.auth.models import AnonymousUser
from rest_framework.test import APIRequestFactory

from apps.accounts.models import User, UserKind
from apps.accounts.staff import is_sparktal_staff, staff_users
from apps.accounts.tests.factories import UserFactory
from apps.chat.access import can_access_channel
from apps.chat.models import Channel
from apps.chat.tests.factories import ChannelFactory
from apps.ops.permissions import IsSparktalStaff

pytestmark = pytest.mark.django_db


def ops_api_allows(user: Any) -> bool:
    request = APIRequestFactory().get("/")
    request.user = user
    return IsSparktalStaff().has_permission(cast(Any, request), None)


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"kind": UserKind.STAFF, "is_staff": True}, True),
        ({"kind": UserKind.STAFF, "is_staff": False}, False),
        ({"kind": UserKind.STAFF, "is_staff": True, "is_active": False}, False),
        ({"kind": UserKind.COMPANY, "is_staff": True}, False),
        ({"kind": UserKind.RECRUITER, "is_staff": True}, False),
    ],
)
def test_the_same_answer_for_the_ops_api_and_chat(fields: dict[str, Any], expected: bool) -> None:
    user = cast(User, UserFactory(**fields))
    channel = cast(Channel, ChannelFactory())
    assert is_sparktal_staff(user) is expected
    assert ops_api_allows(user) is expected
    # Chat: a company or headhunter account with the staff flag still needs its own rights, so
    # only the staff-kind cases can open a thread they have no part in.
    assert can_access_channel(user, channel) is expected


def test_anonymous_is_not_ops() -> None:
    assert not is_sparktal_staff(AnonymousUser())
    assert not is_sparktal_staff(None)
    assert not ops_api_allows(AnonymousUser())


@pytest.mark.parametrize(
    "fields",
    [
        {"kind": UserKind.STAFF, "is_staff": True},
        {"kind": UserKind.STAFF, "is_staff": False},
        {"kind": UserKind.STAFF, "is_staff": True, "is_active": False},
        {"kind": UserKind.COMPANY, "is_staff": True},
        {"kind": UserKind.RECRUITER, "is_staff": True},
    ],
)
def test_staff_users_is_the_queryset_form_of_the_same_rule(fields: dict[str, Any]) -> None:
    user = cast(User, UserFactory(**fields))
    assert staff_users().filter(pk=user.pk).exists() is is_sparktal_staff(user)
