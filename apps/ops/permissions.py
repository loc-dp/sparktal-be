from typing import Any

from rest_framework.permissions import BasePermission
from rest_framework.request import Request

from apps.accounts.staff import is_sparktal_staff
from apps.core.errors import coded


class IsSparktalStaff(BasePermission):
    """Every `/api/v1/ops/*` endpoint: an active staff account, not only the Django flag.

    `permission_classes` replaces the default `IsAuthenticated`, so this runs for an anonymous
    request too, and `is_sparktal_staff` (the one rule, shared with chat access) refuses it. DRF
    turns that into a 403, not a 401: the API uses session auth, which sends no
    `WWW-Authenticate` challenge.
    """

    message = coded("Sparktal staff only.", "staff_only")

    def has_permission(self, request: Request, view: Any) -> bool:
        return is_sparktal_staff(request.user)
