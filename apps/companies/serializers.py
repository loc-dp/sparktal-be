from typing import Any
from urllib.parse import urlparse
from uuid import UUID

from django.db import transaction
from django.db.models.fields.files import FieldFile
from django.utils import timezone
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import ErrorDetail

from apps.candidates.models import Stage
from apps.companies.models import (
    Company,
    CompanyMembership,
    CompanyRole,
    Location,
    Office,
    Team,
)
from apps.core.errors import coded, with_params
from apps.jobs.models import ChangeKind

ABOUT_MIN = 100
ABOUT_MAX = 2000
MAX_OFFICES = 10

ADDRESS_INCOMPLETE = coded("Enter this address or remove the row.", "address_incomplete")
OFFICE_PLACE_REQUIRED = coded("Enter the city and country of this office.", "office_place_required")
COMPANY_NAME_REQUIRED = coded("Enter your company name.", "company_name_required")
WEBSITE_INVALID = coded("Enter a full link, e.g. https://velapay.vn", "website_invalid")
LINKEDIN_URL_INVALID = coded(
    "Enter a LinkedIn page link, e.g. https://www.linkedin.com/company/velapay",
    "linkedin_url_invalid",
)
FACEBOOK_URL_INVALID = coded(
    "Enter a Facebook page link, e.g. https://www.facebook.com/velapay.vn",
    "facebook_url_invalid",
)
TEXT_TOO_LONG = coded(f"Keep this under {ABOUT_MAX} characters.", "text_too_long")
COMPANY_LOCATION_REQUIRED = coded(
    "Select where your company is located in Vietnam.", "company_location_required"
)
TOO_MANY_OFFICES = coded(f"Up to {MAX_OFFICES} offices.", "too_many_offices")
ABOUT_REQUIRED = coded("Tell recruiters about your company.", "about_required")


def _is_http_url(url: str, suffixes: tuple[str, ...] | None = None) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    if suffixes is None:
        return True
    host = parsed.hostname.lower()
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in suffixes)


def absolute_file_url(file_field: FieldFile, request: Any) -> str | None:
    """The public URL of an uploaded file, absolute when there is a request to say the host."""
    if not file_field:
        return None
    url: str = file_field.url
    return request.build_absolute_uri(url) if request else url


class OfficeSerializer(serializers.ModelSerializer[Office]):
    # Sent back for an office that stays, so the jobs posted at it keep their location.
    id = serializers.UUIDField(required=False)
    address = serializers.CharField(max_length=255, allow_blank=True)
    place = serializers.CharField(max_length=120, allow_blank=True, required=False, default="")

    class Meta:
        model = Office
        fields = ("id", "address", "city", "place", "position")
        read_only_fields = ("position",)

    def validate_address(self, value: str) -> str:
        if not value.strip():
            raise serializers.ValidationError(ADDRESS_INCOMPLETE)
        return value.strip()

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        # Only an office abroad has a place; the form keeps one typed before a province was
        # picked, so it is dropped here rather than rejected.
        if attrs.get("city", Location.HCM) != Location.ABROAD:
            attrs["place"] = ""
        elif not attrs.get("place", "").strip():
            raise serializers.ValidationError({"place": OFFICE_PLACE_REQUIRED})
        else:
            attrs["place"] = attrs["place"].strip()
        return attrs


class CompanySerializer(serializers.ModelSerializer[Company]):
    offices = OfficeSerializer(many=True, required=False)
    website = serializers.CharField(required=False, allow_blank=True, max_length=200)
    linkedin = serializers.CharField(required=False, allow_blank=True, max_length=200)
    facebook = serializers.CharField(required=False, allow_blank=True, max_length=200)
    logo_url = serializers.SerializerMethodField()
    banner_url = serializers.SerializerMethodField()
    profile_completed = serializers.BooleanField(read_only=True)
    can_edit = serializers.SerializerMethodField()

    class Meta:
        model = Company
        fields = (
            "id",
            "name",
            "industry",
            "company_type",
            "year_incorporated",
            "size_range",
            "located",
            "about",
            "website",
            "linkedin",
            "facebook",
            "logo_url",
            "banner_url",
            "profile_completed",
            "offices",
            "can_edit",
        )
        read_only_fields = ("id", "logo_url", "banner_url", "profile_completed", "can_edit")

    def get_logo_url(self, company: Company) -> str | None:
        return absolute_file_url(company.logo, self.context.get("request"))

    def get_banner_url(self, company: Company) -> str | None:
        return absolute_file_url(company.banner, self.context.get("request"))

    def get_can_edit(self, company: Company) -> bool:
        request = self.context.get("request")
        return bool(request and request.user.has_perm("companies.change_company", company))

    def validate_name(self, value: str) -> str:
        if not value.strip():
            raise serializers.ValidationError(COMPANY_NAME_REQUIRED)
        return value.strip()

    def validate_year_incorporated(self, value: int | None) -> int | None:
        if value is None:
            return value
        current_year = timezone.localdate().year
        if value < 1900 or value > current_year:
            raise serializers.ValidationError(
                f"Enter a year between 1900 and {current_year}.",
                code=with_params("year_out_of_range", max=current_year),
            )
        return value

    def validate_website(self, value: str) -> str:
        if value and not _is_http_url(value):
            raise serializers.ValidationError(WEBSITE_INVALID)
        return value

    def validate_linkedin(self, value: str) -> str:
        if value and not _is_http_url(value, ("linkedin.com",)):
            raise serializers.ValidationError(LINKEDIN_URL_INVALID)
        return value

    def validate_facebook(self, value: str) -> str:
        if value and not _is_http_url(value, ("facebook.com", "fb.com")):
            raise serializers.ValidationError(FACEBOOK_URL_INVALID)
        return value

    def validate_about(self, value: str) -> str:
        if len(value) > ABOUT_MAX:
            raise serializers.ValidationError(TEXT_TOO_LONG)
        return value

    def validate_located(self, value: str) -> str:
        # The profile describes the company in Vietnam; offices abroad are listed as offices.
        if value == Location.ABROAD:
            raise serializers.ValidationError(COMPANY_LOCATION_REQUIRED)
        return value

    def validate_offices(self, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if len(value) > MAX_OFFICES:
            raise serializers.ValidationError(TOO_MANY_OFFICES)
        return value

    def update(self, instance: Company, validated_data: dict[str, Any]) -> Company:
        offices = validated_data.pop("offices", None)
        with transaction.atomic():
            company = super().update(instance, validated_data)
            if offices is not None:
                self._save_offices(company, offices)
        return company

    def _save_offices(self, company: Company, offices: list[dict[str, Any]]) -> None:
        # Matched by id within this company, so a job keeps its office unless that row is
        # removed; an unknown id is a new office.
        existing: dict[UUID | None, Office] = {
            office.pk: office for office in company.offices.all()
        }
        kept: list[UUID] = []
        for index, data in enumerate(offices):
            office = existing.pop(data.get("id"), None) or Office(company=company)
            office.address = data["address"]
            office.city = data.get("city", Location.HCM)
            office.place = data.get("place", "")
            office.position = index
            office.save()
            kept.append(office.pk)
        company.offices.exclude(pk__in=kept).delete()


class CompanyCompleteSerializer(serializers.Serializer[Company]):
    """Validates that everything marked * in the UI is filled before publishing."""

    REQUIRED_MESSAGES = {  # noqa: RUF012
        "industry": coded("Select an industry.", "industry_required"),
        "name": COMPANY_NAME_REQUIRED,
        "company_type": coded("Choose FDI or Vietnamese company.", "company_type_required"),
        "year_incorporated": coded(
            "Enter the year your company was incorporated.", "year_required"
        ),
        "size_range": coded("Select your company size in Vietnam.", "size_range_required"),
        "located": COMPANY_LOCATION_REQUIRED,
    }

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        company: Company = self.context["company"]
        errors: dict[str, list[str]] = {}
        for field, message in self.REQUIRED_MESSAGES.items():
            value = getattr(company, field)
            if value in (None, ""):
                errors[field] = [message]

        about = company.about.strip()
        if not about:
            errors["about"] = [ABOUT_REQUIRED]
        elif (remaining := ABOUT_MIN - len(about)) > 0:
            errors["about"] = [
                ErrorDetail(
                    f"Write at least {ABOUT_MIN} characters so recruiters can pitch your company "
                    f"({remaining} to go).",
                    with_params("about_too_short", remaining=remaining),
                )
            ]

        if errors:
            raise serializers.ValidationError(errors)
        return attrs


class ImageUploadSerializer(serializers.Serializer[Any]):
    file = serializers.FileField()


class HomePipelineSerializer(serializers.Serializer[dict[str, int]]):
    shortlisted = serializers.IntegerField()
    new = serializers.IntegerField()
    screen = serializers.IntegerField()
    interview = serializers.IntegerField()
    offer = serializers.IntegerField()
    onboarded = serializers.IntegerField()
    rejected = serializers.IntegerField()


class JobGuaranteeSerializer(serializers.Serializer[dict[str, Any]]):
    """The placement on a job that is in its cam kết and ends soonest."""

    candidate_name = serializers.CharField()
    days_left = serializers.IntegerField(
        help_text="Whole Asia/Ho_Chi_Minh days from today to the end of the cam kết."
    )
    ends_on = serializers.DateField(help_text="The first day after the cam kết.")


class HomeJobRowSerializer(serializers.Serializer[dict[str, Any]]):
    id = serializers.UUIDField()
    title = serializers.CharField()
    current_stage = serializers.ChoiceField(choices=Stage.choices, allow_null=True)
    days_open = serializers.IntegerField()
    cv_count = serializers.IntegerField()
    new_count = serializers.IntegerField()
    unanswered_questions = serializers.IntegerField()
    stage_counts = HomePipelineSerializer()
    recruiter_count = serializers.IntegerField()
    needs_you = serializers.BooleanField()
    guarantee = JobGuaranteeSerializer(allow_null=True)


# What `home.actions` asks of the company.
HOME_ACTION_KINDS = ("job_submitted", "change_request", "job_pending", "new_applicants")


class HomeActionSerializer(serializers.Serializer[dict[str, Any]]):
    proposal_kind = serializers.ChoiceField(choices=ChangeKind.choices, required=False)
    proposed_by = serializers.CharField(required=False)
    kind = serializers.ChoiceField(choices=HOME_ACTION_KINDS)
    title = serializers.CharField()
    detail = serializers.CharField()
    href = serializers.CharField()


class HomeJobCountsSerializer(serializers.Serializer[dict[str, int]]):
    draft = serializers.IntegerField()
    submitted = serializers.IntegerField()
    pending = serializers.IntegerField()
    active = serializers.IntegerField()
    closed = serializers.IntegerField()


class HomeStageNotesSerializer(serializers.Serializer[dict[str, Any]]):
    shortlisted_recruiters = serializers.IntegerField()
    screen_longest_days = serializers.IntegerField(allow_null=True)
    interview_unscheduled = serializers.IntegerField()
    offer_nearest_expiry = serializers.DateField(allow_null=True)
    onboarded_in_guarantee = serializers.IntegerField()


class HomeRecruiterSerializer(serializers.Serializer[dict[str, Any]]):
    id = serializers.UUIDField()
    nickname = serializers.CharField()
    job_count = serializers.IntegerField()
    cv_count = serializers.IntegerField()
    interviewing = serializers.IntegerField()
    offers = serializers.IntegerField()


class GuaranteeFocusSerializer(serializers.Serializer[dict[str, Any]]):
    candidate_name = serializers.CharField()
    job_title = serializers.CharField()
    start_date = serializers.DateField()
    guarantee_days = serializers.IntegerField()
    guarantee_ends_on = serializers.DateField()
    days_elapsed = serializers.IntegerField()


class CompanyHomeSerializer(serializers.Serializer[dict[str, Any]]):
    jobs = HomeJobCountsSerializer()
    pipeline = HomePipelineSerializer()
    stage_notes = HomeStageNotesSerializer()
    recruiters = HomeRecruiterSerializer(many=True)
    guarantee_focus = GuaranteeFocusSerializer(allow_null=True)
    active_jobs = HomeJobRowSerializer(many=True)
    actions = HomeActionSerializer(many=True)


class TeamRefSerializer(serializers.ModelSerializer[Team]):
    class Meta:
        model = Team
        fields = ("id", "name")
        read_only_fields = fields


class TeamSerializer(serializers.ModelSerializer[Team]):
    member_count = serializers.IntegerField(read_only=True)
    job_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Team
        fields = ("id", "name", "member_count", "job_count")
        read_only_fields = fields


class TeamWriteSerializer(serializers.Serializer[dict[str, str]]):
    name = serializers.CharField(max_length=200)


class MemberSerializer(serializers.ModelSerializer[CompanyMembership]):
    full_name = serializers.CharField(source="user.full_name", read_only=True)
    email = serializers.EmailField(source="user.email", read_only=True)
    status = serializers.SerializerMethodField()
    is_me = serializers.SerializerMethodField()
    team = TeamRefSerializer(read_only=True, allow_null=True)

    class Meta:
        model = CompanyMembership
        fields = (
            "id",
            "full_name",
            "email",
            "role",
            "team",
            "can_publish",
            "status",
            "is_me",
            "created_at",
        )
        read_only_fields = fields

    @extend_schema_field(serializers.ChoiceField(choices=["active", "invited", "locked"]))
    def get_status(self, obj: CompanyMembership) -> str:
        # Sparktal locked the account (`set_locked`): that wins over whether a password is set.
        if obj.user.locked_at is not None:
            return "locked"
        return "active" if obj.user.has_usable_password() else "invited"

    def get_is_me(self, obj: CompanyMembership) -> bool:
        request = self.context.get("request")
        return bool(request and obj.user_id == request.user.pk)


class MemberInviteSerializer(serializers.Serializer[dict[str, Any]]):
    email = serializers.EmailField(max_length=254)
    full_name = serializers.CharField(max_length=120)
    role = serializers.ChoiceField(choices=CompanyRole.choices)
    team = serializers.UUIDField(required=False, allow_null=True)
    new_team_name = serializers.CharField(required=False, max_length=200)
    can_publish = serializers.BooleanField(required=False, default=False)


class MemberUpdateSerializer(serializers.Serializer[dict[str, Any]]):
    role = serializers.ChoiceField(choices=CompanyRole.choices, required=False)
    team = serializers.UUIDField(required=False, allow_null=True)
    new_team_name = serializers.CharField(required=False, max_length=200)
    can_publish = serializers.BooleanField(required=False)
