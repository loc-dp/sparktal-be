"""Django admin for the core tables: LLM usage, to read only, with the totals of the list."""

from typing import Any
from uuid import UUID

from django.apps import apps
from django.contrib import admin
from django.http import HttpRequest, HttpResponse

from apps.core.llm_usage import summarise
from apps.core.models import LlmTenantKind, LlmUsage

# Where each kind of tenant keeps its name. By label, as core imports no domain app.
TENANT_NAMES = {
    LlmTenantKind.RECRUITER: ("recruiters.RecruiterProfile", "nickname"),
    LlmTenantKind.COMPANY: ("companies.Company", "name"),
}


def tenant_names(tenants: set[tuple[str, UUID]]) -> dict[tuple[str, UUID], str]:
    """The names of these (kind, id) tenants, with one query per kind. A deleted one has none."""
    names: dict[tuple[str, UUID], str] = {}
    for kind, (label, field) in TENANT_NAMES.items():
        ids = [tenant_id for tenant_kind, tenant_id in tenants if tenant_kind == kind]
        if not ids:
            continue
        found = apps.get_model(label)._default_manager.filter(pk__in=ids)
        for tenant_id, name in found.values_list("pk", field):
            names[kind, tenant_id] = name
    return names


@admin.register(LlmUsage)
class LlmUsageAdmin(admin.ModelAdmin):  # type: ignore[type-arg]
    """Rows are only ever added, by the parse tasks: staff read them."""

    list_display = (
        "created_at",
        "feature",
        "tenant",
        "outcome",
        "stop_reason",
        "model",
        "attempt",
        "input_tokens",
        "output_tokens",
        "cost_usd",
        "latency_ms",
    )
    list_filter = ("feature", "outcome", "tenant_kind", "model")
    search_fields = ("tenant_id", "request_id", "parse_id")
    date_hierarchy = "created_at"
    readonly_fields = ("created_at",)  # not editable, so left off the detail page otherwise

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: LlmUsage | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: LlmUsage | None = None) -> bool:
        return False

    @admin.display(description="Tenant")
    def tenant(self, row: LlmUsage) -> str:
        # `changelist_view` puts the name on the rows of a list page.
        return getattr(row, "tenant_name", "") or str(row.tenant_id)

    def changelist_view(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> HttpResponse:
        """The list, under the totals of every row its filters and search leave."""
        response = super().changelist_view(request, extra_context)
        context = getattr(response, "context_data", None)
        if context is None or "cl" not in context:
            return response  # a redirect, such as for a filter that does not exist
        changes = context["cl"]
        summary = summarise(changes.queryset)
        rows = list(changes.result_list)  # the template renders these same objects
        names = tenant_names(
            {(row.tenant_kind, row.tenant_id) for row in rows}
            | {(tenant["kind"], tenant["id"]) for tenant in summary["tenants"]}
        )
        for row in rows:
            row.tenant_name = names.get((row.tenant_kind, row.tenant_id), "")
        for tenant in summary["tenants"]:
            tenant["name"] = names.get((tenant["kind"], tenant["id"]), "")
        context["usage_summary"] = summary
        return response
