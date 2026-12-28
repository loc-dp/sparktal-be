"""The bounty is Sparktal's to set (spec §8); no company screen or API shows or takes it.

A job has none until Sparktal enters one, so every reader asks `has_bounty` / `HAS_BOUNTY`
and every writer goes through `clean_bounty`.
"""

from decimal import ROUND_HALF_UP, Decimal
from typing import Any, cast

from django.db.models import Q
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from apps.core.errors import coded
from apps.jobs.models import BountyType, Job

BOUNTY_PCT_MIN = 5
BOUNTY_PCT_MAX = 30
# The sentences of the bounty rule. The FE forms (zod) say the same ones.
BOUNTY_TYPE_MESSAGE = coded("Pick a bounty type.", "bounty_type_required")
BOUNTY_PCT_MESSAGE = coded(
    f"Bounty must be between {BOUNTY_PCT_MIN} and {BOUNTY_PCT_MAX}%", "bounty_pct_range"
)
BOUNTY_AMOUNT_MESSAGE = coded("Enter the fixed bounty amount", "bounty_amount_required")

# A bounty is set when the value its type asks for is there.
HAS_BOUNTY = Q(bounty_type=BountyType.PCT, bounty_pct__isnull=False) | Q(
    bounty_type=BountyType.FIXED, bounty_amount__isnull=False
)


def has_bounty(job: Job) -> bool:
    """`HAS_BOUNTY`, for a job already in hand."""
    if job.bounty_type == BountyType.PCT:
        return job.bounty_pct is not None
    if job.bounty_type == BountyType.FIXED:
        return job.bounty_amount is not None
    return False


def clean_bounty(
    bounty_type: str | None,
    bounty_pct: int | float | Decimal | None,
    bounty_amount: Decimal | None,
) -> dict[str, Any]:
    """The three bounty fields as they are stored: the one the type does not use is None."""
    if bounty_type == BountyType.FIXED:
        if not bounty_amount or bounty_amount <= 0:
            raise ValidationError({"bounty_amount": [BOUNTY_AMOUNT_MESSAGE]})
        return {"bounty_type": bounty_type, "bounty_pct": None, "bounty_amount": bounty_amount}
    if bounty_type == BountyType.PCT:
        # A whole number only: 18.5 gets the same sentence as 40, and 18.0 is stored as 18.
        if (
            bounty_pct is None
            or bounty_pct != int(bounty_pct)
            or not BOUNTY_PCT_MIN <= bounty_pct <= BOUNTY_PCT_MAX
        ):
            raise ValidationError({"bounty_pct": [BOUNTY_PCT_MESSAGE]})
        return {"bounty_type": bounty_type, "bounty_pct": int(bounty_pct), "bounty_amount": None}
    raise ValidationError({"bounty_type": [BOUNTY_TYPE_MESSAGE]})


# --- The commission: the bounty as a headhunter reads it -----------------------------------------
# A headhunter never sees the bounty fields, only what they would earn. Sparktal's own portal
# and the Django admin keep the bounty fields.

MONTHS_A_YEAR = 12
# `CommissionEstimateField` holds 15 digits. A salary has 15 too and a percentage estimate is up
# to 3.6 times it, so an estimate can need 16: that one is not shown (see `commission_estimate`).
COMMISSION_LIMIT = Decimal(10**15)


def commission_estimate(job: Job) -> Decimal | None:
    """What the headhunter earns on this job, in whole VND, or None when it cannot be worked out.
    fixed -> bounty_amount.  pct -> midpoint(salary_min, salary_max) * 12 * bounty_pct / 100,
    rounded half up; with one bound that bound is the midpoint; with neither, None.
    No bounty set -> None. An estimate of `COMMISSION_LIMIT` or more is None as well: it does not
    fit the 15 digits of `CommissionEstimateField`, and the headhunter reads "based on the final
    salary" instead of the screen failing."""
    if job.bounty_type == BountyType.FIXED and job.bounty_amount is not None:
        return Decimal(job.bounty_amount)
    if job.bounty_type != BountyType.PCT or job.bounty_pct is None:
        return None  # no bounty set (`has_bounty`)
    bounds = [Decimal(bound) for bound in (job.salary_min, job.salary_max) if bound is not None]
    if not bounds:
        return None
    midpoint = sum(bounds, Decimal(0)) / len(bounds)
    yearly = midpoint * MONTHS_A_YEAR * job.bounty_pct / 100
    estimate = yearly.quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return estimate if estimate < COMMISSION_LIMIT else None


def commission_is_exact(job: Job) -> bool:
    """True only for a fixed bounty: a percentage depends on the salary the hire is offered."""
    return has_bounty(job) and job.bounty_type == BountyType.FIXED


# The two fields read the job at their `source`: the instance itself unless a serializer points
# them elsewhere (`source="application.job"` on a placement). These are comments, not
# docstrings, so drf-spectacular prints no description on every component built on them.
class CommissionEstimateField(serializers.DecimalField):
    def __init__(self, *, source: str = "*") -> None:
        super().__init__(
            max_digits=15, decimal_places=0, read_only=True, allow_null=True, source=source
        )

    def get_attribute(self, instance: Any) -> Decimal | None:
        return commission_estimate(cast(Job, super().get_attribute(instance)))


class CommissionIsExactField(serializers.BooleanField):
    def __init__(self, *, source: str = "*") -> None:
        super().__init__(read_only=True, source=source)

    def get_attribute(self, instance: Any) -> bool:
        return commission_is_exact(cast(Job, super().get_attribute(instance)))


class CommissionReadFields(serializers.Serializer[Any]):
    commission_estimate = CommissionEstimateField()
    commission_is_exact = CommissionIsExactField()
