from collections import defaultdict
from collections.abc import Sequence
from typing import Any

from django import forms
from django.contrib import admin
from django.core.files.uploadedfile import UploadedFile
from django.db.models import QuerySet
from django.http import HttpRequest

from apps.companies.images import (
    IMAGE_LIMITS,
    ImageKind,
    delete_after_commit,
    shrink_to_webp,
)
from apps.companies.members import seat_changed
from apps.companies.models import Company, CompanyMembership, Office, Team
from apps.companies.teams import TEAM_HAS_JOBS, jobs_listing


def _stored_seats(pks: list[Any]) -> dict[Any, tuple[str, Any]]:
    """Role and team of these seats as the database holds them, before a save."""
    return {
        row["pk"]: (row["role"], row["team_id"])
        for row in CompanyMembership.objects.filter(pk__in=pks).values("pk", "role", "team_id")
    }


def _follow_seat_changes(before: dict[Any, tuple[str, Any]]) -> None:
    """Run `seat_changed` for each seat saved over `before` (staff edits in the Django admin
    get the same follow-up as a company admin's change). A seat deleted meanwhile is skipped:
    its viewer rows went with it."""
    for membership in CompanyMembership.objects.filter(pk__in=before).select_related(
        "user", "company", "team"
    ):
        old_role, old_team_id = before[membership.pk]
        seat_changed(membership, old_role=old_role, old_team_id=old_team_id)


class OfficeInline(admin.TabularInline):  # type: ignore[type-arg]
    model = Office
    extra = 0


class MembershipInline(admin.TabularInline):  # type: ignore[type-arg]
    model = CompanyMembership
    extra = 0
    autocomplete_fields = ("user", "team")


class CompanyAdminForm(forms.ModelForm):  # type: ignore[type-arg]
    """A logo or banner picked in the admin is stored small as WebP, like an API upload."""

    def _shrunk(self, kind: ImageKind) -> Any:
        value = self.cleaned_data.get(kind)
        if not isinstance(value, UploadedFile):  # unchanged, or the clear box
            return value
        try:
            return shrink_to_webp(value, kind)
        except ValueError as exc:
            raise forms.ValidationError(
                f"“{value.name}” isn't a supported image. Use PNG, JPG or WebP."
            ) from exc

    def clean_logo(self) -> Any:
        return self._shrunk("logo")

    def clean_banner(self) -> Any:
        return self._shrunk("banner")


@admin.register(Company)
class CompanyAdmin(admin.ModelAdmin):  # type: ignore[type-arg]
    list_display = ("name", "industry", "company_type", "located", "profile_completed_at")
    list_filter = ("industry", "company_type", "located")
    search_fields = ("name",)
    form = CompanyAdminForm
    inlines = (OfficeInline, MembershipInline)

    def has_delete_permission(self, request: HttpRequest, obj: Company | None = None) -> bool:
        return False

    def save_model(self, request: HttpRequest, obj: Company, form: Any, change: bool) -> None:
        super().save_model(request, obj, form, change)
        # `form` already converted a new upload (see CompanyAdminForm); the file it replaced, or
        # the one a cleared box dropped, goes once the whole admin save has committed.
        for kind in IMAGE_LIMITS:
            old = form.initial.get(kind)
            if kind in form.changed_data and old and old.name != getattr(obj, kind).name:
                delete_after_commit(old.storage, old.name)

    def save_formset(
        self,
        request: HttpRequest,
        form: Any,
        formset: Any,
        change: bool,
    ) -> None:
        if formset.model is not CompanyMembership:
            super().save_formset(request, form, formset, change)
            return
        before = _stored_seats([f.instance.pk for f in formset.initial_forms])
        super().save_formset(request, form, formset, change)
        _follow_seat_changes(before)


@admin.register(Office)
class OfficeAdmin(admin.ModelAdmin):  # type: ignore[type-arg]
    list_display = ("address", "company", "city", "place", "position")
    list_filter = ("city",)
    search_fields = ("address", "company__name")
    autocomplete_fields = ("company",)


@admin.register(CompanyMembership)
class CompanyMembershipAdmin(admin.ModelAdmin):  # type: ignore[type-arg]
    list_display = ("user", "company", "role", "team", "can_publish", "created_at")
    list_filter = ("role", "can_publish")
    search_fields = ("user__email", "user__full_name", "company__name")
    autocomplete_fields = ("user", "company", "team")

    def save_model(
        self, request: HttpRequest, obj: CompanyMembership, form: Any, change: bool
    ) -> None:
        before = _stored_seats([obj.pk]) if change else {}
        super().save_model(request, obj, form, change)
        _follow_seat_changes(before)


@admin.register(Team)
class TeamAdmin(admin.ModelAdmin):  # type: ignore[type-arg]
    list_display = ("name", "company")
    search_fields = ("name",)
    autocomplete_fields = ("company",)

    def get_deleted_objects(
        self, objs: Sequence[Team] | QuerySet[Team], request: HttpRequest
    ) -> tuple[list[Any], dict[str, int], set[str], list[Any]]:
        """A team any job lists, soft-deleted jobs included, is not deleted: as `delete_team`
        refuses it in the app. Its jobs are shown as protected objects, which stops both the
        delete page and the "delete selected" action, as the database's `PROTECT` once did."""
        deleted, counts, perms_needed, protected = super().get_deleted_objects(objs, request)
        refused: list[Any] = list(protected)  # an item, then a list: the item's sub-list
        teams = list(objs)
        titles: dict[Any, list[str]] = defaultdict(list)
        for team_id, title in jobs_listing(teams).values_list("teams", "title").order_by("title"):
            titles[team_id].append(title)
        for team in teams:
            if titles[team.pk]:
                refused.append(f"{team}: {TEAM_HAS_JOBS}")
                refused.append([f"Job: {title}" for title in titles[team.pk]])
        return deleted, counts, perms_needed, refused
