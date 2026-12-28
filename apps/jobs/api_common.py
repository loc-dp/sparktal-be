"""Who is calling, for the job views."""

from rest_framework.views import APIView

from apps.accounts.models import User
from apps.recruiters.access import approved_recruiter
from apps.recruiters.models import RecruiterProfile


def _user(view: APIView) -> User | None:
    """`request.user` is `User | AnonymousUser`; the access helpers want `User | None`."""
    user = view.request.user
    return user if isinstance(user, User) else None


def _actor(view: APIView) -> User:
    user = _user(view)
    assert user is not None, "authentication runs before the view"
    return user


def _recruiter(view: APIView) -> RecruiterProfile:
    profile = approved_recruiter(view.request.user)
    assert profile is not None, "IsApprovedRecruiter must run before this view"
    return profile
