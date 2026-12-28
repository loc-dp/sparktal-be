from django.contrib import admin
from simple_history.admin import SimpleHistoryAdmin

from apps.candidates.models import Application, Candidate, CvParse


@admin.register(Candidate)
class CandidateAdmin(admin.ModelAdmin):  # type: ignore[type-arg]
    list_display = ("full_name", "current_title", "owner", "is_expat", "updated_at")
    list_filter = ("is_expat", "location", "owner")
    search_fields = ("full_name", "email", "current_title")
    autocomplete_fields = ("owner",)
    readonly_fields = ("email_hash", "phone_hash", "name_dob_hash", "search_vector")


@admin.register(Application)
class ApplicationAdmin(SimpleHistoryAdmin):  # type: ignore[misc]
    """Read-only stage in admin: stage moves must go through `apps.hiring.workflow`."""

    list_display = ("candidate", "job", "recruiter", "stage", "submitted_at", "is_duplicate")
    list_filter = ("stage", "is_duplicate", "job__company")
    search_fields = ("candidate__full_name", "job__title")
    autocomplete_fields = ("job", "candidate", "recruiter")
    readonly_fields = ("stage", "submitted_at", "stage_changed_at")


@admin.register(CvParse)
class CvParseAdmin(admin.ModelAdmin):  # type: ignore[type-arg]
    list_display = (
        "filename",
        "owner",
        "status",
        "reader",
        "llm_model",
        "input_tokens",
        "output_tokens",
        "reused",
        "created_at",
        "finished_at",
    )
    list_filter = ("status", "reader", "llm_model", "reused")
    readonly_fields = (
        "fields",
        "error",
        "reader",
        "llm_model",
        "input_tokens",
        "output_tokens",
        "infra_failure",
        "attempts",
        "created_at",
        "started_at",
        "finished_at",
    )
