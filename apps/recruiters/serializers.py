import re
from typing import Any

from django.db.models.functions import Lower
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.companies.models import Company, Office
from apps.companies.serializers import absolute_file_url
from apps.core.errors import coded
from apps.core.fields import PhoneField
from apps.jobs.bounty import CommissionReadFields
from apps.jobs.models import Job, JobFunction, RoleType, SearchDuration, WorkingHours
from apps.jobs.serializers import BRIEF_FIELDS
from apps.recruiters.models import RecruiterProfile

NICKNAME_RE = re.compile(r"^(?!.*_)[\w &.\-]{3,60}$", re.UNICODE)
NICKNAME_MESSAGE = coded(
    "Use 3 to 60 characters: letters, numbers, spaces, & . -", "nickname_invalid"
)
NICKNAME_TAKEN = coded("That nickname is taken.", "nickname_taken")
MAX_EXPERTISE = 5
TOO_MANY_EXPERTISE = coded(f"Pick at most {MAX_EXPERTISE} areas.", "too_many_expertise")
EXPERTISE_INVALID = coded("Pick areas from the list.", "expertise_invalid")
BIO_TOO_LONG = coded("Keep your bio under 600 characters.", "bio_too_long")


def nickname_is_free(value: str, *, exclude_pk: Any = None) -> bool:
    taken = RecruiterProfile.objects.annotate(lowered=Lower("nickname")).filter(
        lowered=value.strip().lower()
    )
    if exclude_pk is not None:
        taken = taken.exclude(pk=exclude_pk)
    return not taken.exists()


def clean_nickname(value: str) -> str:
    candidate = " ".join(value.split())
    if not NICKNAME_RE.fullmatch(candidate):
        raise serializers.ValidationError(NICKNAME_MESSAGE)
    return candidate


def clean_expertise(value: list[str]) -> list[str]:
    allowed = {choice.value for choice in JobFunction}
    if len(value) > MAX_EXPERTISE:
        raise serializers.ValidationError(TOO_MANY_EXPERTISE)
    if any(item not in allowed for item in value):
        raise serializers.ValidationError(EXPERTISE_INVALID)
    return value


class RecruiterProfileSerializer(serializers.ModelSerializer[RecruiterProfile]):
    email = serializers.EmailField(source="user.email", read_only=True)
    full_name = serializers.CharField(source="user.full_name", read_only=True)
    phone = PhoneField(max_length=128, required=False, allow_blank=True)

    class Meta:
        model = RecruiterProfile
        fields = (
            "id",
            "email",
            "full_name",
            "nickname",
            "status",
            "phone",
            "expertise",
            "years_experience",
            "linkedin",
            "bio",
            "review_note",
            "submitted_at",
            "reviewed_at",
        )
        read_only_fields = ("id", "status", "review_note", "submitted_at", "reviewed_at")

    def validate_nickname(self, value: str) -> str:
        candidate = clean_nickname(value)
        if not nickname_is_free(candidate, exclude_pk=self.instance.pk if self.instance else None):
            raise serializers.ValidationError(NICKNAME_TAKEN)
        return candidate

    def validate_expertise(self, value: list[str]) -> list[str]:
        return clean_expertise(value)

    def validate_bio(self, value: str) -> str:
        if len(value) > 600:
            raise serializers.ValidationError(BIO_TOO_LONG)
        return value


# The next two only describe, for the schema, the `company` dict of a headhunter's job.
class RecruiterJobCompanySerializer(serializers.Serializer[Any]):
    id = serializers.UUIDField()
    name = serializers.CharField()
    logo = serializers.CharField(allow_null=True)


class RecruiterJobDetailCompanySerializer(serializers.Serializer[Any]):
    id = serializers.UUIDField()
    name = serializers.CharField()
    industry = serializers.CharField()  # the display label, blank while none is picked
    logo = serializers.CharField(allow_null=True)


class RecruiterJobSerializer(CommissionReadFields, serializers.ModelSerializer[Job]):
    company = serializers.SerializerMethodField()
    location_label = serializers.CharField(read_only=True)
    submitted_count = serializers.IntegerField(read_only=True)
    active_count = serializers.IntegerField(read_only=True)
    hired_count = serializers.IntegerField(read_only=True)
    other_recruiters_count = serializers.IntegerField(read_only=True)
    # A job they were removed from has no held assignment: no joined_at, assigned False.
    assigned = serializers.BooleanField(read_only=True)
    joined_at = serializers.DateTimeField(read_only=True, allow_null=True)
    last_activity_at = serializers.DateTimeField(read_only=True, allow_null=True)

    class Meta:
        model = Job
        fields = (
            "id",
            "title",
            "function",
            "status",
            "company",
            "work_model",
            "location_label",
            "salary_min",
            "salary_max",
            "commission_estimate",
            "commission_is_exact",
            "assigned",
            "joined_at",
            "submitted_count",
            "active_count",
            "hired_count",
            "other_recruiters_count",
            "last_activity_at",
            "note_for_recruiters",
        )
        read_only_fields = fields

    @extend_schema_field(RecruiterJobCompanySerializer)
    def get_company(self, job: Job) -> dict[str, str | None]:
        return {
            "id": str(job.company_id),
            "name": job.company.name,
            "logo": absolute_file_url(job.company.logo, self.context.get("request")),
        }


class RecruiterJobDetailSerializer(CommissionReadFields, serializers.ModelSerializer[Job]):
    """A job as its headhunter reads it."""

    company = serializers.SerializerMethodField()
    location_label = serializers.CharField(read_only=True)
    assigned = serializers.BooleanField(read_only=True)
    joined_at = serializers.DateTimeField(read_only=True, allow_null=True)
    submitted_count = serializers.IntegerField(read_only=True)
    active_count = serializers.IntegerField(read_only=True)
    hired_count = serializers.IntegerField(read_only=True)
    other_recruiters_count = serializers.IntegerField(read_only=True)
    # Declared: DRF drops `allow_blank` from a read-only model field, and "" is stored.
    working_hours = serializers.ChoiceField(
        choices=WorkingHours.choices, allow_blank=True, read_only=True
    )
    role_type = serializers.ChoiceField(choices=RoleType.choices, allow_blank=True, read_only=True)
    search_duration = serializers.ChoiceField(
        choices=SearchDuration.choices, allow_blank=True, read_only=True
    )

    class Meta:
        model = Job
        fields = (
            "id",
            "title",
            "function",
            "status",
            "company",
            "work_model",
            "location_label",
            "salary_min",
            "salary_max",
            "pay_basis",
            "commission_estimate",
            "commission_is_exact",
            "guarantee_days",
            "skills",
            "why_we_need_you",
            "roles",
            "qualifications",
            "nice_to_have",
            "benefits",
            *BRIEF_FIELDS,
            "note_for_recruiters",
            "published_at",
            "closed_at",
            "assigned",
            "joined_at",
            "submitted_count",
            "active_count",
            "hired_count",
            "other_recruiters_count",
        )
        read_only_fields = fields

    @extend_schema_field(RecruiterJobDetailCompanySerializer)
    def get_company(self, job: Job) -> dict[str, str | None]:
        return {
            "id": str(job.company_id),
            "name": job.company.name,
            "industry": job.company.get_industry_display(),
            "logo": absolute_file_url(job.company.logo, self.context.get("request")),
        }


class RecruiterOfficeSerializer(serializers.ModelSerializer[Office]):
    label = serializers.CharField(read_only=True)  # type: ignore[assignment]  # shadows Field.label
    is_head_office = serializers.BooleanField(read_only=True)

    class Meta:
        model = Office
        fields = ("label", "address", "is_head_office")
        read_only_fields = fields


class RecruiterCompanySerializer(serializers.ModelSerializer[Company]):
    """A company as a headhunter who can open one of its jobs reads it: no bounty, no BD."""

    industry = serializers.CharField(source="get_industry_display", read_only=True)
    company_type = serializers.CharField(source="get_company_type_display", read_only=True)
    size_range = serializers.CharField(source="get_size_range_display", read_only=True)
    located = serializers.CharField(source="get_located_display", read_only=True)
    logo = serializers.SerializerMethodField()
    banner = serializers.SerializerMethodField()
    offices = RecruiterOfficeSerializer(many=True, read_only=True)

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
            "logo",
            "banner",
            "offices",
        )
        read_only_fields = fields

    def get_logo(self, company: Company) -> str | None:
        return absolute_file_url(company.logo, self.context.get("request"))

    def get_banner(self, company: Company) -> str | None:
        return absolute_file_url(company.banner, self.context.get("request"))


# A job the headhunter holds with no CV on it yet, read from the `Job` itself.
class WaitingJobSerializer(CommissionReadFields):
    id = serializers.UUIDField()
    title = serializers.CharField()
    company_name = serializers.CharField(source="company.name")
    location_label = serializers.CharField()
    work_model = serializers.CharField()
    salary_min = serializers.DecimalField(max_digits=15, decimal_places=0, allow_null=True)
    salary_max = serializers.DecimalField(max_digits=15, decimal_places=0, allow_null=True)
    published_at = serializers.DateTimeField(allow_null=True)


class RecruiterJobCountsSerializer(serializers.Serializer[dict[str, int]]):
    open = serializers.IntegerField()
    closed = serializers.IntegerField()


class RecruiterOverviewSerializer(serializers.Serializer[dict[str, Any]]):
    current_jobs = serializers.IntegerField()
    jobs_waiting_for_cv = serializers.IntegerField()
    cv_sent = serializers.IntegerField()
    cv_screened = serializers.IntegerField()
    cv_in_interviews = serializers.IntegerField()
    offer = serializers.IntegerField()
    waiting_jobs = WaitingJobSerializer(many=True)


class VaultStagesSerializer(serializers.Serializer[Any]):
    """One number for each stage of the vault's pipeline."""

    screen = serializers.IntegerField()
    interview = serializers.IntegerField()
    offer = serializers.IntegerField()


class RecruiterVaultSerializer(serializers.Serializer[Any]):
    """Potential commission in VND, estimated from each job: nothing here is paid."""

    by_stage = VaultStagesSerializer()
    cvs = VaultStagesSerializer()
    pipeline = serializers.IntegerField()
    onboarded = serializers.IntegerField()
