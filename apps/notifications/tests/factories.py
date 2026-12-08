from typing import cast

import factory
from factory.django import DjangoModelFactory

from apps.accounts.models import User
from apps.accounts.tests.factories import UserFactory
from apps.notifications.kinds import NotificationKind
from apps.notifications.models import Notification


class NotificationFactory(DjangoModelFactory[Notification]):
    class Meta:
        model = Notification

    user = factory.SubFactory(UserFactory)
    kind = NotificationKind.NEW_CV
    payload = factory.LazyFunction(dict)


def make_user(**fields: object) -> User:
    return cast(User, UserFactory(**fields))
