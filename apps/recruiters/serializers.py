import re
from typing import Any

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models.functions import Lower
from django.utils import timezone
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.accounts.models import User, UserKind
from apps.companies.models import Company, Office
from apps.companies.serializers import absolute_file_url
from apps.jobs.bounty import CommissionReadFields
from apps.jobs.models import Job, JobFunction
from apps.jobs.serializers import BRIEF_FIELDS
from apps.recruiters.models import RecruiterProfile

NICKNAME_RE = re.compile(r"^(?!.*_)[\w &.\-]{3,60}$", re.UNICODE)
NICKNAME_MESSAGE = "Use 3 to 60 characters: letters, numbers, spaces, & . -"
NICKNAME_TAKEN = "That nickname is taken."
EMAIL_TAKEN = "An account with this email already exists."
TERMS_MESSAGE = "Accept the marketplace rules to continue."
MAX_EXPERTISE = 5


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
        raise serializers.ValidationError(f"Pick at most {MAX_EXPERTISE} areas.")
    if any(item not in allowed for item in value):
        raise serializers.ValidationError("Pick areas from the list.")
    return value


class SignupSerializer(serializers.Serializer[RecruiterProfile]):
    email = serializers.EmailField()
    full_name = serializers.CharField(max_length=120)
    nickname = serializers.CharField(max_length=60)
    password = serializers.CharField(write_only=True)
    agreed_terms = serializers.BooleanField()

    def validate_email(self, value: str) -> str:
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError(EMAIL_TAKEN)
        return value.lower()

    def validate_nickname(self, value: str) -> str:
        candidate = clean_nickname(value)
        if not nickname_is_free(candidate):
            raise serializers.ValidationError(NICKNAME_TAKEN)
        return candidate

    def validate_password(self, value: str) -> str:
        try:
            validate_password(value)
        except DjangoValidationError as error:
            raise serializers.ValidationError(list(error.messages)) from error
        return value

    def validate_agreed_terms(self, value: bool) -> bool:
        if not value:
            raise serializers.ValidationError(TERMS_MESSAGE)
        return value

    @transaction.atomic
    def create(self, validated_data: dict[str, Any]) -> RecruiterProfile:
        now = timezone.now()
        try:
            # A savepoint: losing the race below must leave this transaction usable.
            with transaction.atomic():
                user = User.objects.create_user(
                    email=validated_data["email"],
                    password=validated_data["password"],
                    full_name=validated_data["full_name"],
                    kind=UserKind.RECRUITER,
                )
        except IntegrityError as exc:  # another signup took the address after `validate_email`
            raise serializers.ValidationError({"email": [EMAIL_TAKEN]}) from exc
        try:
            # The same for the nickname; the account above goes with this transaction.
            with transaction.atomic():
                return RecruiterProfile.objects.create(
                    user=user,
                    nickname=validated_data["nickname"],
                    agreed_terms_at=now,
                    submitted_at=now,
                )
        except IntegrityError as exc:  # another signup took it after `validate_nickname`
            raise serializers.ValidationError({"nickname": [NICKNAME_TAKEN]}) from exc


class RecruiterProfileSerializer(serializers.ModelSerializer[RecruiterProfile]):
    email = serializers.EmailField(source="user.email", read_only=True)
    full_name = serializers.CharField(source="user.full_name", read_only=True)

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
            raise serializers.ValidationError("Keep your bio under 600 characters.")
        return value


class SignupResultSerializer(serializers.Serializer[Any]):
    id = serializers.UUIDField()
    nickname = serializers.CharField()
    status = serializers.CharField()


class NicknameCheckSerializer(serializers.Serializer[Any]):
    available = serializers.BooleanField()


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

    @extend_schema_field(serializers.DictField(child=serializers.CharField(allow_null=True)))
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

    @extend_schema_field(serializers.DictField(child=serializers.CharField(allow_null=True)))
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
