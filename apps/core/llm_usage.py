"""One LlmUsage row per Claude call, with what the call is estimated to have cost, and their
totals."""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any
from uuid import UUID

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db import transaction
from django.db.models import Count, Q, QuerySet, Sum
from django.db.models.functions import Coalesce

from apps.core.documents import ClaudeRead, LlmOutcome
from apps.core.models import LlmFeature, LlmTenantKind, LlmUsage

logger = logging.getLogger(__name__)

TOKENS_PER_PRICE = 1_000_000
SIX_PLACES = Decimal("0.000001")
TOP_TENANTS = 10


def estimate_cost_usd(
    model: str,
    *,
    input_tokens: int,
    output_tokens: int,
    cache_creation_input_tokens: int = 0,
    cache_read_input_tokens: int = 0,
) -> Decimal | None:
    """The call at `LLM_PRICES_USD_PER_MTOK`, by the longest model id that starts `model`.

    A prompt longer than the model's `long_prompt` threshold pays those prices for the whole
    call; cached tokens count towards its length. None, never zero, for a model with no price
    there.
    """
    prices: dict[str, dict[str, Any]] = settings.LLM_PRICES_USD_PER_MTOK
    priced = max((name for name in prices if model.startswith(name)), key=len, default=None)
    if priced is None:
        logger.warning("No price for model %s: its usage has no cost", model)
        return None
    price = prices[priced]
    prompt_tokens = input_tokens + cache_creation_input_tokens + cache_read_input_tokens
    long_prompt = price.get("long_prompt")
    if long_prompt is not None and prompt_tokens > long_prompt["over_tokens"]:
        price = long_prompt
    total = (
        input_tokens * Decimal(price["input"])
        + output_tokens * Decimal(price["output"])
        + cache_creation_input_tokens * Decimal(price["cache_write"])
        + cache_read_input_tokens * Decimal(price["cache_read"])
    )
    return (total / TOKENS_PER_PRICE).quantize(SIX_PLACES)


def _cost_of(reply: ClaudeRead) -> Decimal | None:
    if reply.has_usage:
        return estimate_cost_usd(
            reply.model,
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            cache_creation_input_tokens=reply.cache_creation_input_tokens,
            cache_read_input_tokens=reply.cache_read_input_tokens,
        )
    # An error status is not billed. Without one (a timeout, a dropped connection, an unusable
    # 200) the call may have been, so its cost is unknown, not zero.
    return None if reply.status_code is None else Decimal(0)


def record_call(
    reply: ClaudeRead,
    *,
    feature: LlmFeature,
    tenant_kind: LlmTenantKind,
    tenant_id: UUID,
    parse_id: UUID,
    attempt: int,
) -> None:
    """Store one call, whatever came of it. Accounting never fails a parse."""
    try:
        _add_row(
            feature=feature,
            tenant_kind=tenant_kind,
            tenant_id=tenant_id,
            parse_id=parse_id,
            attempt=attempt,
            model=reply.model,
            outcome=reply.outcome,
            stop_reason=reply.stop_reason,
            status_code=reply.status_code,
            error_type=reply.error_type,
            request_id=reply.request_id,
            latency_ms=reply.latency_ms,
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            cache_creation_input_tokens=reply.cache_creation_input_tokens,
            cache_read_input_tokens=reply.cache_read_input_tokens,
            cost_usd=_cost_of(reply),
        )
    except SoftTimeLimitExceeded:
        raise  # The worker is out of time: not a failed write.
    except Exception:
        logger.exception("Could not record LLM usage for %s parse %s", feature, parse_id)


def record_fallback(
    *,
    feature: LlmFeature,
    tenant_kind: LlmTenantKind,
    tenant_id: UUID,
    parse_id: UUID,
    attempt: int,
    model: str,
) -> None:
    """Note that the rules read a document `model` was meant to read. Nothing was billed."""
    try:
        _add_row(
            feature=feature,
            tenant_kind=tenant_kind,
            tenant_id=tenant_id,
            parse_id=parse_id,
            attempt=attempt,
            model=model,
            outcome=LlmOutcome.FALLBACK,
            cost_usd=Decimal(0),
        )
    except SoftTimeLimitExceeded:
        raise  # The worker is out of time: not a failed write.
    except Exception:
        logger.exception("Could not record LLM usage for %s parse %s", feature, parse_id)


def summarise(queryset: QuerySet[LlmUsage]) -> dict[str, Any]:
    """Totals of these rows, and of the `TOP_TENANTS` tenants among them that cost the most.

    A fallback row is no call: `calls` and `failed` (any outcome but ok) leave it out. `cost_usd`
    adds up only what is known, so it is short by the `unknown_cost` rows, whose cost is null.
    """
    rows = queryset.order_by()  # an ordering would become part of the grouping below
    fallback = Q(outcome=LlmOutcome.FALLBACK)
    cost = Coalesce(Sum("cost_usd"), Decimal(0))
    totals = rows.aggregate(
        calls=Count("pk", filter=~fallback),
        failed=Count("pk", filter=~fallback & ~Q(outcome=LlmOutcome.OK)),
        fallbacks=Count("pk", filter=fallback),
        cost=cost,
        unknown=Count("pk", filter=Q(cost_usd__isnull=True)),
    )
    tenants = (
        rows.exclude(fallback)
        .values("tenant_kind", "tenant_id")
        .annotate(calls=Count("pk"), cost=cost)
        .order_by("-cost", "-calls", "tenant_id")[:TOP_TENANTS]
    )
    return {
        "calls": totals["calls"],
        "failed": totals["failed"],
        "fallbacks": totals["fallbacks"],
        "cost_usd": totals["cost"],
        "unknown_cost": totals["unknown"],
        "tenants": [
            {
                "kind": row["tenant_kind"],
                "id": row["tenant_id"],
                "calls": row["calls"],
                "cost": row["cost"],
            }
            for row in tenants
        ],
    }


def _add_row(**values: Any) -> None:
    # A savepoint: a row the database refuses must not break a transaction the caller holds.
    with transaction.atomic():
        LlmUsage.objects.create(**values)
