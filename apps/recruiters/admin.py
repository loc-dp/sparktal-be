from typing import Any

from django import forms
from django.contrib import admin, messages
from django.db import transaction
from django.db.models import QuerySet
from django.http import HttpRequest
from rest_framework.exceptions import ValidationError as ApiValidationError

from apps.accounts.invites import InviteError, send_password_invite
from apps.accounts.models import User
from apps.companies.provisioning import SPARKTAL_INVITER
from apps.recruiters.models import RecruiterProfile
from apps.recruiters.provisioning import provision_recruiter
from apps.recruiters.review import ReviewError, approve_recruiter, reject_recruiter

ADD_FIELDS = ("email", "full_name", "nickname", "phone")
INVITE_FAILED = "The invite email could not be sent. Nothing was created."


class RecruiterAddForm(forms.ModelForm):  # type: ignore[type-arg]
    """Opens the account while the form is validated, so an unsendable invite is a form error.

    The admin's add view runs in one transaction, but it only learns the outcome of `save`. The
    account, the profile and the invite therefore happen in `clean`, in a savepoint that a mail
    failure rolls back, and `save` hands back the profile that was made.
    """

    email = forms.EmailField(max_length=254)  # what `User.email` holds
    full_name = forms.CharField(max_length=120)
    # Not a model field of this form, so the model's own nickname checks stay out of it:
    # `provision_recruiter` owns them and gives them their messages.
    nickname = forms.CharField(max_length=60)
    field_order = ADD_FIELDS
    by: User  # set by `RecruiterProfileAdmin.get_form`
    profile: RecruiterProfile

    class Meta:
        model = RecruiterProfile
        fields = ("phone",)

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        if self.errors:
            return cleaned
        try:
            with transaction.atomic():
                self.profile = provision_recruiter(
                    email=cleaned["email"],
                    full_name=cleaned["full_name"],
                    nickname=cleaned["nickname"],
                    phone=str(cleaned["phone"] or ""),
                    by=self.by,
                )
                send_password_invite(
                    cleaned["email"], role_label="Headhunter", invited_by=SPARKTAL_INVITER
                )
        except ApiValidationError as exc:
            for field, problems in dict(exc.detail).items():  # type: ignore[arg-type]
                self.add_error(field, [str(problem) for problem in problems])
        except InviteError:
            self.add_error(None, INVITE_FAILED)
        return cleaned

    def save(self, commit: bool = True) -> RecruiterProfile:
        return self.profile  # already saved by `clean`

    def save_m2m(self) -> None:
        """The admin calls this after `save`; the profile has no many-to-many fields to save."""


@admin.register(RecruiterProfile)
class RecruiterProfileAdmin(admin.ModelAdmin):  # type: ignore[type-arg]
    list_display = ("nickname", "user", "status", "submitted_at", "reviewed_at")
    list_filter = ("status",)
    search_fields = ("nickname", "user__email")
    autocomplete_fields = ("user",)
    readonly_fields = (
        "submitted_at",
        "reviewed_at",
        "reviewed_by",
        "agreed_terms_at",
        "created_at",
    )
    actions = ("approve_profiles", "reject_profiles")

    def get_form(
        self, request: HttpRequest, obj: Any = None, change: bool = False, **kwargs: Any
    ) -> Any:
        if obj is not None:
            return super().get_form(request, obj, change=change, **kwargs)
        assert isinstance(request.user, User)
        return type("RecruiterAddForm", (RecruiterAddForm,), {"by": request.user})

    def get_fieldsets(self, request: HttpRequest, obj: Any = None) -> Any:
        if obj is None:
            return [(None, {"fields": ADD_FIELDS})]
        return super().get_fieldsets(request, obj)

    def get_readonly_fields(self, request: HttpRequest, obj: Any = None) -> Any:
        if obj is None:
            return ()
        return super().get_readonly_fields(request, obj)

    def save_model(
        self, request: HttpRequest, obj: RecruiterProfile, form: Any, change: bool
    ) -> None:
        if not change:
            return  # `RecruiterAddForm.clean` has already saved the account and sent the invite
        super().save_model(request, obj, form, change)

    @admin.action(description="Approve selected recruiters", permissions=["change"])
    def approve_profiles(self, request: HttpRequest, queryset: QuerySet[RecruiterProfile]) -> None:
        assert isinstance(request.user, User)
        approved = 0
        for profile in queryset:
            try:
                approve_recruiter(profile, by=request.user)
            except ReviewError:
                continue  # Already approved: nothing to change, and nobody to tell.
            approved += 1
        self.message_user(request, f"Approved {approved} recruiter(s).", messages.SUCCESS)

    @admin.action(
        description="Reject selected recruiters (fill in the review note first)",
        permissions=["change"],
    )
    def reject_profiles(self, request: HttpRequest, queryset: QuerySet[RecruiterProfile]) -> None:
        assert isinstance(request.user, User)
        profiles = list(queryset)
        missing = [profile for profile in profiles if not profile.review_note.strip()]
        if missing:
            self.message_user(
                request,
                "Write a review note on each profile before rejecting it: "
                + ", ".join(profile.nickname for profile in missing),
                messages.ERROR,
            )
            return
        rejected = 0
        for profile in profiles:
            try:
                reject_recruiter(profile, by=request.user, note=profile.review_note)
            except ReviewError:
                continue  # Already rejected: nothing to change, and nobody to tell.
            rejected += 1
        self.message_user(request, f"Rejected {rejected} recruiter(s).", messages.WARNING)
