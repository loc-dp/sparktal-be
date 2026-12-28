from uuid import UUID

from apps.accounts.models import User
from apps.companies.models import Company, CompanyMembership
from apps.core.errors import coded

NO_COMPANY = coded("You are not a member of a company.", "no_company")


def membership_of(user: User | None) -> CompanyMembership | None:
    """The user's company membership, or None for recruiters, staff and anonymous users."""
    if user is None or not user.is_authenticated:
        return None
    membership: CompanyMembership | None = getattr(user, "membership", None)
    return membership


def company_of(user: User | None) -> Company | None:
    membership = membership_of(user)
    return membership.company if membership else None


def lock_company(company_id: UUID) -> None:
    """Serialize membership, account-lock and team/job writes within an atomic block."""
    Company.objects.select_for_update().get(pk=company_id)
