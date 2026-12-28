"""Base classes for API views. This module imports no other app: core is the bottom layer."""

from typing import TYPE_CHECKING, ClassVar, cast

from django.db.models import Model, QuerySet
from django.shortcuts import get_object_or_404
from rest_framework.views import APIView

if TYPE_CHECKING:
    from apps.accounts.models import User


# Base for new object endpoints: the row comes only from `scope(user)`; outside it is a 404.
# The user is a signed-in one, so do not use it with `AllowAny`.
# A comment, not a docstring: drf-spectacular copies a base docstring into operation descriptions.
class ScopedObjectView[M: Model](APIView):
    scope_kwarg: ClassVar[str] = "pk"

    def scope(self, user: "User") -> QuerySet[M]:
        raise NotImplementedError(f"{type(self).__name__} must define scope()")

    def scoped_object(self) -> M:
        user = cast("User", self.request.user)
        return get_object_or_404(self.scope(user), pk=self.kwargs[self.scope_kwarg])
