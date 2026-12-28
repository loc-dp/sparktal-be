"""Tables that belong to no single domain app."""

from django.db import models

from apps.core.documents import LlmOutcome


class LlmFeature(models.TextChoices):
    CV_PARSE = "cv_parse"
    JD_PARSE = "jd_parse"


class LlmTenantKind(models.TextChoices):
    RECRUITER = "recruiter"
    COMPANY = "company"


class LlmUsage(models.Model):
    """One Claude call, or one fall back to the rules parser. Rows are only ever added.

    A row holds no document content, and no foreign key: it outlives the parse (purged after a
    day) and its tenant, the RecruiterProfile of a CV or the Company of a JD.
    """

    created_at = models.DateTimeField(auto_now_add=True)
    feature = models.CharField(max_length=16, choices=LlmFeature.choices)
    tenant_kind = models.CharField(max_length=16, choices=LlmTenantKind.choices)
    tenant_id = models.UUIDField()
    parse_id = models.UUIDField()
    attempt = models.PositiveSmallIntegerField(default=1)
    model = models.CharField(max_length=64)
    outcome = models.CharField(max_length=16, choices=LlmOutcome.choices)
    stop_reason = models.CharField(max_length=40, blank=True)
    status_code = models.PositiveSmallIntegerField(null=True, blank=True)
    # An exception class name only: a message can quote the request.
    error_type = models.CharField(max_length=64, blank=True)
    request_id = models.CharField(max_length=80, blank=True)
    latency_ms = models.PositiveIntegerField(default=0)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    cache_creation_input_tokens = models.PositiveIntegerField(default=0)
    cache_read_input_tokens = models.PositiveIntegerField(default=0)
    # An estimate from LLM_PRICES_USD_PER_MTOK. Null means unknown: the model has no price there, or
    # no token counts came back from a call that may have been billed (a timeout, a dropped
    # connection, an unusable 200). Zero means not billed: an error status, or a fallback row.
    cost_usd = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = (
            models.Index(fields=("created_at",), name="llm_usage_created_idx"),
            models.Index(
                fields=("tenant_kind", "tenant_id", "created_at"), name="llm_usage_tenant_idx"
            ),
            models.Index(fields=("feature", "outcome", "created_at"), name="llm_usage_outcome_idx"),
        )

    def __str__(self) -> str:
        return f"{self.feature} {self.outcome} for parse {self.parse_id}"
