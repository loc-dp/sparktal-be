"""Deleting demo and E2E applications, for the `seed_demo --reset` resetters.

Not in `seed.py`: importing a `seed.py` registers its seeders, and one first imported inside
`isolated_registry()` would lose them.
"""

from django.db.models import QuerySet

from apps.candidates.models import Application
from apps.hiring.models import Placement


def delete_applications_with_placements(applications: QuerySet[Application]) -> None:
    """A placement protects its application from deletion, so the placements go first."""
    Placement.objects.filter(application__in=applications).delete()
    applications.delete()
