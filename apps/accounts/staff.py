"""Who counts as Sparktal staff (ops). The one rule behind every staff-only door: the ops API
(`IsSparktalStaff`) and ops access to chat. Tighten it here and both follow."""

from typing import Any

from django.db.models import QuerySet

from apps.accounts.models import User, UserKind


def is_sparktal_staff(user: Any) -> bool:
    """An active, signed-in staff account: kind staff and the Django staff flag, not only one."""
    return bool(
        user
        and user.is_authenticated
        and user.is_active
        and user.is_staff
        and getattr(user, "kind", None) == UserKind.STAFF
    )


def staff_users() -> QuerySet[User]:
    """The accounts `is_sparktal_staff` accepts, as a queryset: one rule for every place that
    picks ops people from the database (chat audience, ops notifications)."""
    return User.objects.filter(kind=UserKind.STAFF, is_staff=True, is_active=True)
