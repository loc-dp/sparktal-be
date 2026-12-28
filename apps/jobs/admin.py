from typing import Any

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.db.models import QuerySet
from django.http import HttpRequest
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from simple_history.admin import SimpleHistoryAdmin

from apps.accounts.models import User
from apps.jobs.bounty import clean_bounty
from apps.jobs.lifecycle import restore_job
from apps.jobs.models import (
    PRIVATE_STATUSES,
    JdParse,
    Job,
    JobAssignment,
    JobChangeRequest,
    JobComment,
    JobViewer,
)
from apps.jobs.viewers import (
    FOREIGN_TEAMS_REMOVED,
    STRAY_VIEWERS_REMOVED,
    prune_stray_audience,
    team_names,
)

BOUNTY_FIELDS = ("bounty_type", "bounty_pct", "bounty_amount")
# All Django Admin edits on an existing job (spec decision 15: the bounty, as a fallback; ops
# sees the JD read-only), and the guarantee days, which ops sets too. Everything else the company
# wrote stays as the company left it, except who sees the job: its teams (a many-to-many, so
# never one of the content fields made read-only below) and its viewer rows (the inline).
EDITABLE_ON_CHANGE = (*BOUNTY_FIELDS, "on_marketplace", "guarantee_days")


class JobAdminForm(forms.ModelForm):  # type: ignore[type-arg]
    """Sparktal sets the bounty here (spec §8, decision 15); `clean_bounty` holds the rules.

    A job still with the company (draft, waiting for its admin) is not asked for a bounty:
    Sparktal prices it once it is posted. But whatever bounty is entered, on any status, is
    checked and saved as `clean_bounty` normalises it, so a value out of range cannot wait on a
    draft and go live later (nothing downstream re-checks the range).
    """

    def clean(self) -> dict[str, Any]:
        cleaned: dict[str, Any] = super().clean() or {}
        entered = any(cleaned.get(field) not in (None, "") for field in BOUNTY_FIELDS)
        if self.instance.status in PRIVATE_STATUSES and not entered:
            return cleaned
        if any(field in self.errors for field in BOUNTY_FIELDS):
            return cleaned  # a field already failed its own check; one message is enough
        try:
            cleaned.update(
                clean_bounty(
                    bounty_type=cleaned.get("bounty_type"),
                    bounty_pct=cleaned.get("bounty_pct"),
                    bounty_amount=cleaned.get("bounty_amount"),
                )
            )
        except ValidationError as error:
            detail = error.detail
            if not isinstance(detail, dict):  # `clean_bounty` always names the field
                raise
            for field, problems in detail.items():
                self.add_error(field, [str(problem) for problem in problems])
        return cleaned


class JobViewerInline(admin.TabularInline):  # type: ignore[type-arg]
    """Who in the company sees the job (spec 2026-12-05 §5.3), edited row by row.

    Staff are trusted here more than the company's job form (`set_job_audience`): nothing makes
    each team keep someone listed. A team of another company, and a row that breaks the rule
    every row keeps (its member is a non-admin in one of the job's teams), are removed on save,
    with a warning: see `JobAdmin.save_related`.
    """

    model = JobViewer
    extra = 0
    autocomplete_fields = ("membership",)
    readonly_fields = ("added_at",)


@admin.register(Job)
class JobAdmin(SimpleHistoryAdmin):  # type: ignore[misc]
    form = JobAdminForm
    inlines = (JobViewerInline,)
    list_display = (
        "title",
        "company",
        "team_list",
        "function",
        "status",
        "on_marketplace",
        "created_at",
        "published_at",
        "deleted_at",
    )
    list_filter = ("status", "on_marketplace", "function", "company", "teams", "deleted_at")
    search_fields = ("title", "company__name")
    autocomplete_fields = ("company", "created_by", "office")
    filter_horizontal = ("teams",)
    # Status and deletion change only through the actions below (spec §5).
    readonly_fields = (
        "share_token",
        "status",
        "deleted_at",
        "created_at",
        "updated_at",
        "posted_at",
        "published_at",
        "closed_at",
    )
    # Distributing needs headhunters picked, so it is the ops portal's, not an action here.
    actions = ("restore_jobs",)

    def get_readonly_fields(self, request: HttpRequest, obj: Job | None = None) -> tuple[str, ...]:
        """On an existing job, only the bounty and the guarantee can be edited (and, with the
        marketplace on, the channel).

        The form saves the whole row, so a content field left editable lets a stale form revert
        what the company changed in between (the title, the brief). The add view keeps them all:
        a job made here has no company edit to protect and needs them to exist at all.
        """
        readonly = tuple(super().get_readonly_fields(request, obj))
        if not settings.MARKETPLACE_ENABLED:
            # Inert while the marketplace is off: it would only be stored for the day it is on.
            readonly = (*readonly, "on_marketplace")
        if obj is None:
            return readonly
        content = (
            field.name
            for field in self.model._meta.fields
            if field.editable and field.name not in (*EDITABLE_ON_CHANGE, *readonly)
        )
        return (*readonly, *content)

    def has_delete_permission(self, request: HttpRequest, obj: Job | None = None) -> bool:
        return False

    def save_related(self, request: HttpRequest, form: Any, formsets: Any, change: bool) -> None:
        # The teams and the rows are saved by now, in the view's transaction.
        super().save_related(request, form, formsets, change)
        stray = prune_stray_audience(form.instance)
        if stray.foreign_teams:
            names = ", ".join(stray.foreign_teams)
            self.message_user(
                request, FOREIGN_TEAMS_REMOVED.format(names=names), level=messages.WARNING
            )
        if stray.viewer_rows:
            self.message_user(
                request,
                STRAY_VIEWERS_REMOVED.format(count=stray.viewer_rows),
                level=messages.WARNING,
            )

    def get_queryset(self, request: HttpRequest) -> QuerySet[Job]:
        jobs: QuerySet[Job] = super().get_queryset(request)
        return jobs.prefetch_related("teams")

    @admin.display(description="Teams")
    def team_list(self, job: Job) -> str:
        return ", ".join(team_names(job))

    @admin.action(description="Restore deleted jobs", permissions=["change"])
    def restore_jobs(self, request: HttpRequest, queryset: QuerySet[Job]) -> None:
        deleted = list(queryset.filter(deleted_at__isnull=False))
        for job in deleted:
            restore_job(job)
        self.message_user(request, f"Restored {len(deleted)} job(s).", messages.SUCCESS)


@admin.register(JobAssignment)
class JobAssignmentAdmin(admin.ModelAdmin):  # type: ignore[type-arg]
    """The fallback for putting a headhunter on a job, or taking them off (set `left_at`).

    It skips `distribution.py`'s checks (approved, live, the last one kept) and sends no email.
    """

    list_display = ("job", "recruiter", "joined_at", "left_at")
    list_filter = ("job__company",)
    search_fields = ("job__title", "recruiter__nickname")
    autocomplete_fields = ("job", "recruiter")


@admin.register(JobComment)
class JobCommentAdmin(admin.ModelAdmin):  # type: ignore[type-arg]
    """Read-only, except that staff may hide a comment or put a hidden one back."""

    list_display = ("job", "author", "from_recruiter", "created_at", "hidden_at", "deleted_at")
    list_filter = ("job__company", "from_recruiter")
    search_fields = ("job__title", "author__email", "body")
    list_select_related = ("job", "author")
    actions = ("hide_comments", "restore_comments")

    def get_readonly_fields(self, request: HttpRequest, obj: JobComment | None = None) -> list[str]:
        return [field.name for field in self.model._meta.fields]

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    @admin.action(description="Hide selected comments", permissions=["change"])
    def hide_comments(self, request: HttpRequest, queryset: QuerySet[JobComment]) -> None:
        assert isinstance(request.user, User)
        hidden = queryset.filter(hidden_at__isnull=True).update(
            hidden_at=timezone.now(), hidden_by=request.user
        )
        self.message_user(request, f"Hid {hidden} comment(s).", messages.SUCCESS)

    @admin.action(description="Restore hidden comments", permissions=["change"])
    def restore_comments(self, request: HttpRequest, queryset: QuerySet[JobComment]) -> None:
        # A comment its author deleted stays deleted: that was their call, not a moderation.
        restored = queryset.filter(hidden_at__isnull=False).update(hidden_at=None, hidden_by=None)
        self.message_user(request, f"Restored {restored} comment(s).", messages.SUCCESS)


@admin.register(JdParse)
class JdParseAdmin(admin.ModelAdmin):  # type: ignore[type-arg]
    list_display = (
        "filename",
        "company",
        "uploaded_by",
        "status",
        "llm_model",
        "input_tokens",
        "output_tokens",
        "created_at",
        "finished_at",
    )
    list_filter = ("status", "llm_model", "company")
    readonly_fields = (
        "fields",
        "error",
        "llm_model",
        "input_tokens",
        "output_tokens",
        "infra_failure",
        "attempts",
        "created_at",
        "started_at",
        "finished_at",
    )


@admin.register(JobChangeRequest)
class JobChangeRequestAdmin(admin.ModelAdmin):  # type: ignore[type-arg]
    list_display = ("job", "kind", "status", "requested_by", "created_at")
    list_filter = ("kind", "status")
    search_fields = ("job__title", "requested_by__email")

    def get_readonly_fields(
        self, request: HttpRequest, obj: JobChangeRequest | None = None
    ) -> list[str]:
        return [field.name for field in self.model._meta.fields]

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False
