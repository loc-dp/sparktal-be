from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import date, timedelta
from typing import Any, ClassVar

from django.conf import settings
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers, status
from rest_framework.exceptions import APIException

from apps.candidates.cv_fields import MAX_AGE, MIN_AGE, is_working_age
from apps.candidates.cv_files import validate_cv
from apps.candidates.models import (
    Application,
    Candidate,
    CvParse,
    CvParseReader,
    CvParseStatus,
    Stage,
)
from apps.candidates.parsing import MAX_YEARS
from apps.companies.models import Location
from apps.core.errors import EMAIL_INVALID, PHONE_INVALID, coded
from apps.core.fields import PhoneField
from apps.core.files import staged_file
from apps.core.llm_retry import CEILING_PER_QUOTA
from apps.hiring.duplicates import duplicate_owner
from apps.recruiters.models import RecruiterProfile


class CandidateSearchSerializer(serializers.Serializer[object]):
    """The talent pool's plain text search, beside the Boolean one (`q`)."""

    search = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=100,
        help_text="Part of a name or current title, accents and case ignored.",
    )


class ApplicationCandidateSerializer(serializers.Serializer[object]):
    full_name = serializers.CharField(read_only=True)
    current_title = serializers.CharField(read_only=True)


class ApplicationRecruiterSerializer(serializers.Serializer[object]):
    """Company users only see the recruiter's marketplace nickname."""

    id = serializers.UUIDField(read_only=True)
    nickname = serializers.CharField(read_only=True)


class DuplicateOwnerSerializer(serializers.Serializer[object]):
    """Who submitted the candidate first. Company users only: recruiters never get this."""

    recruiter_nickname = serializers.CharField(read_only=True)
    owned_until = serializers.DateField(read_only=True)
    first_submitted_at = serializers.DateTimeField(read_only=True)
    stage = serializers.ChoiceField(choices=Stage.choices, read_only=True, allow_null=True)


def duplicate_owner_of(application: Application, context: Mapping[str, Any]) -> Any:
    """The `duplicate_owner` field of a company serializer, for the requesting user."""
    owner = duplicate_owner(
        application,
        context["request"].user,
        visible_job_ids=context.get("visible_job_ids"),
    )
    return None if owner is None else DuplicateOwnerSerializer(owner).data


class ApplicationListSerializer(serializers.ModelSerializer[Application]):
    candidate = ApplicationCandidateSerializer(read_only=True)
    recruiter = ApplicationRecruiterSerializer(read_only=True)
    duplicate_owner = serializers.SerializerMethodField()

    class Meta:
        model = Application
        fields = (
            "id",
            "candidate",
            "recruiter",
            "stage",
            "submitted_at",
            "stage_changed_at",
            "is_duplicate",
            "cv_filename",
            "rejected_reason_code",
            "offer_expires_on",
            "duplicate_owner",
            "duplicate_review_requested_at",
        )
        read_only_fields = fields

    @extend_schema_field(DuplicateOwnerSerializer(allow_null=True))
    def get_duplicate_owner(self, application: Application) -> Any:
        return duplicate_owner_of(application, self.context)


class PoolJobSerializer(serializers.Serializer[object]):
    id = serializers.UUIDField(read_only=True)
    title = serializers.CharField(read_only=True)


class CompanyPoolApplicationSerializer(serializers.ModelSerializer[Application]):
    job = PoolJobSerializer(read_only=True)
    recruiter = ApplicationRecruiterSerializer(read_only=True)

    class Meta:
        model = Application
        fields = (
            "id",
            "job",
            "recruiter",
            "stage",
            "submitted_at",
            "stage_changed_at",
            "cv_filename",
            "is_duplicate",
        )
        read_only_fields = fields


class CompanyPoolEntrySerializer(serializers.Serializer[object]):
    """One person as the company knows them: what their CV says, never how to reach them."""

    id = serializers.UUIDField(read_only=True)
    full_name = serializers.CharField(read_only=True)
    current_title = serializers.CharField(read_only=True)
    location = serializers.CharField(read_only=True)
    years_experience = serializers.IntegerField(read_only=True, allow_null=True)
    skills = serializers.ListField(child=serializers.CharField(), read_only=True)
    last_submitted_at = serializers.DateTimeField(read_only=True)
    applications = CompanyPoolApplicationSerializer(many=True, read_only=True)


class CvParseSerializer(serializers.ModelSerializer[CvParse]):
    # Declared, as `CandidateSerializer.location` is: "" until the parse is done.
    reader = serializers.ChoiceField(
        choices=CvParseReader.choices, allow_blank=True, read_only=True
    )

    class Meta:
        model = CvParse
        fields = (
            "id",
            "status",
            "fields",
            "reader",
            "error",
            "filename",
            "created_at",
            "finished_at",
        )
        read_only_fields = fields


# The quota and the reuse both look back one day; the purge keeps parses exactly that long.
CV_PARSE_WINDOW = timedelta(hours=24)


class CvParseQuotaExceeded(APIException):
    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    default_detail = coded(
        "You've hit today's CV reading limit. Fill the form in yourself, or try again later.",
        "cv_parse_quota",
    )
    default_code = "cv_parse_quota"


def sha256_of(upload: UploadedFile[Any]) -> str:
    digest = hashlib.sha256()
    for chunk in upload.chunks():
        digest.update(chunk)
    upload.seek(0)
    return digest.hexdigest()


def earlier_read(owner: RecruiterProfile, file_sha256: str) -> CvParse | None:
    """This recruiter's last good Claude read of the same file within the window.

    A rules-only read is not reused: it usually means Claude was down, so a new upload
    deserves a fresh try.
    """
    return (
        CvParse.objects.filter(
            owner=owner,
            file_sha256=file_sha256,
            status=CvParseStatus.DONE,
            reader=CvParseReader.CLAUDE,
            created_at__gte=timezone.now() - CV_PARSE_WINDOW,
        )
        .order_by("-created_at")
        .first()
    )


def _parses_in_window(owner: RecruiterProfile) -> QuerySet[CvParse]:
    """Parses that ran a reader; reused ones cost nothing and never count."""
    return CvParse.objects.filter(
        owner=owner, reused=False, created_at__gte=timezone.now() - CV_PARSE_WINDOW
    )


def parses_started(owner: RecruiterProfile) -> int:
    """Parses charged to the quota: all in the window but the free failures."""
    return _parses_in_window(owner).filter(infra_failure=False).count()


def quota_reached(owner: RecruiterProfile) -> bool:
    limit: int = settings.CV_PARSE_DAILY_LIMIT
    return (
        parses_started(owner) >= limit
        or _parses_in_window(owner).count() >= limit * CEILING_PER_QUOTA
    )


class CvParseCreateSerializer(serializers.Serializer[CvParse]):
    file = serializers.FileField(write_only=True)

    def validate_file(self, upload: UploadedFile[Any]) -> UploadedFile[Any]:
        validate_cv(upload)  # DRF reports Django's ValidationError on the field, code and all
        return upload

    def create(self, validated_data: dict[str, Any]) -> CvParse:
        """A queued parse, or a finished copy when this file was read before."""
        upload = validated_data["file"]
        owner = self.context["recruiter"]
        filename = upload.name or "cv.pdf"
        attempt = CvParse(owner=owner, filename=filename, file_sha256=sha256_of(upload))
        # These two checks only save a useless upload; `_save_locked` checks again and decides.
        if earlier_read(owner, attempt.file_sha256) is not None:
            with transaction.atomic():
                self._save_locked(attempt, upload)
            return attempt
        if quota_reached(owner):
            raise CvParseQuotaExceeded
        with staged_file(attempt, "file", filename, upload) as staged:

            def keep_if_used() -> None:
                if attempt.file:  # a copy of an earlier read has none
                    staged.keep()

            with transaction.atomic():
                transaction.on_commit(keep_if_used)
                self._save_locked(attempt, staged.name)
            keep_if_used()
        return attempt

    def _save_locked(self, attempt: CvParse, file: UploadedFile[Any] | str) -> None:
        """Save `attempt` as a copy of an earlier read, or as a new one that needs `file`.

        A `file` that is still an upload is stored here, under the lock: that takes an earlier
        read which vanished since the check before the lock.
        """
        owner = attempt.owner
        # Lock the recruiter so concurrent uploads share dedup and cannot slip under the limit.
        RecruiterProfile.objects.select_for_update().get(pk=owner.pk)
        earlier = earlier_read(owner, attempt.file_sha256)
        if earlier is not None:
            attempt.reused = True
            attempt.status = CvParseStatus.DONE
            attempt.fields = earlier.fields
            attempt.reader = earlier.reader
            attempt.started_at = attempt.finished_at = timezone.now()
        elif quota_reached(owner):
            raise CvParseQuotaExceeded
        else:
            attempt.file = file
        attempt.save(force_insert=True)


MAX_POOL_SKILLS = 20
MAX_LANGUAGES = 10
SALARY_NOT_NEGATIVE = coded("Salary can't be negative.", "salary_negative")
FULL_NAME_REQUIRED = coded("Enter the full name", "full_name_required")
YEARS_OUT_OF_RANGE = coded(f"Up to {MAX_YEARS} years.", "years_out_of_range")
AGE_OUT_OF_RANGE = coded(
    f"Enter a date of birth for someone aged {MIN_AGE} to {MAX_AGE}.", "age_out_of_range"
)
TOO_MANY_SKILLS = coded(f"Up to {MAX_POOL_SKILLS} skills.", "too_many_skills")
TOO_MANY_LANGUAGES = coded(f"Up to {MAX_LANGUAGES} languages.", "too_many_languages")


class CandidateSerializer(serializers.ModelSerializer[Candidate]):
    # Declared: DRF drops `allow_blank` from a read-only model field, and "" is stored.
    location = serializers.ChoiceField(choices=Location.choices, allow_blank=True, read_only=True)
    has_cv = serializers.SerializerMethodField()
    submitted_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Candidate
        fields = (
            "id",
            "full_name",
            "current_title",
            "email",
            "phone",
            "dob",
            "location",
            "is_expat",
            "languages",
            "skills",
            "years_experience",
            "current_salary",
            "expected_salary",
            "cv_filename",
            "has_cv",
            "notes",
            "client_note",
            "submitted_count",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields

    def get_has_cv(self, candidate: Candidate) -> bool:
        return bool(candidate.cv_file)


class CandidateWriteSerializer(serializers.ModelSerializer[Candidate]):
    phone = PhoneField(max_length=128, required=False, allow_blank=True)

    class Meta:
        model = Candidate
        fields = (
            "full_name",
            "current_title",
            "email",
            "phone",
            "dob",
            "location",
            "is_expat",
            "languages",
            "skills",
            "years_experience",
            "current_salary",
            "expected_salary",
            "notes",
            "client_note",
        )
        extra_kwargs: ClassVar[dict[str, Any]] = {
            "client_note": {"max_length": 4000},
            "full_name": {
                "error_messages": {
                    "blank": FULL_NAME_REQUIRED,
                    "required": FULL_NAME_REQUIRED,
                }
            },
            "years_experience": {
                "max_value": MAX_YEARS,
                "error_messages": {"max_value": YEARS_OUT_OF_RANGE},
            },
            "current_salary": {
                "min_value": 0,
                "error_messages": {"min_value": SALARY_NOT_NEGATIVE},
            },
            "expected_salary": {
                "min_value": 0,
                "error_messages": {"min_value": SALARY_NOT_NEGATIVE},
            },
        }

    def validate_dob(self, value: date | None) -> date | None:
        if value is not None and not is_working_age(value):
            raise serializers.ValidationError(AGE_OUT_OF_RANGE)
        return value

    def validate_skills(self, value: list[str]) -> list[str]:
        if len(value) > MAX_POOL_SKILLS:
            raise serializers.ValidationError(TOO_MANY_SKILLS)
        return [skill.strip() for skill in value if skill.strip()]

    def validate_languages(self, value: list[str]) -> list[str]:
        if len(value) > MAX_LANGUAGES:
            raise serializers.ValidationError(TOO_MANY_LANGUAGES)
        return [language.strip() for language in value if language.strip()]

    def create(self, validated_data: dict[str, Any]) -> Candidate:
        return Candidate.objects.create(owner=self.context["recruiter"], **validated_data)


class CandidateCvSerializer(serializers.Serializer[Candidate]):
    file = serializers.FileField(write_only=True)

    def validate_file(self, upload: UploadedFile[Any]) -> UploadedFile[Any]:
        validate_cv(upload)  # DRF reports Django's ValidationError on the field, code and all
        return upload


class CandidateMatchSerializer(serializers.Serializer[Any]):
    """Who a new profile would be: any one of these can tie it to someone already in the pool."""

    # Any text will do: a half-typed value matches nobody. Only a value that is not text is refused.
    email = serializers.CharField(
        max_length=254,
        required=False,
        allow_blank=True,
        default="",
        error_messages={"invalid": EMAIL_INVALID},
    )
    phone = serializers.CharField(
        max_length=32,
        required=False,
        allow_blank=True,
        default="",
        error_messages={"invalid": PHONE_INVALID},
    )
    full_name = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    dob = serializers.DateField(required=False, allow_null=True, default=None)


class DuplicateCheckSerializer(serializers.Serializer[Any]):
    candidate_id = serializers.UUIDField()


class DuplicateCheckResultSerializer(serializers.Serializer[Any]):
    duplicate = serializers.BooleanField()
    first_submitted_at = serializers.DateTimeField(allow_null=True)
    window_months = serializers.IntegerField()


class SubmissionCreateSerializer(serializers.Serializer[Any]):
    candidate_id = serializers.UUIDField()
    reason_for_leaving = serializers.CharField(max_length=4000, trim_whitespace=True)
    motivation = serializers.CharField(max_length=4000, trim_whitespace=True)
    other_notes = serializers.CharField(
        max_length=4000, required=False, allow_blank=True, default=""
    )
    consultant_note = serializers.CharField(
        max_length=4000, required=False, allow_blank=True, default=""
    )
    cv_file = serializers.FileField(required=False)

    def validate_cv_file(self, upload: UploadedFile[Any]) -> UploadedFile[Any]:
        validate_cv(upload)  # DRF reports Django's ValidationError on the field, code and all
        return upload


class SubmissionNotesSerializer(serializers.Serializer[Any]):
    """The four notes of a sent CV, with the rules of the form that sent them; any subset."""

    reason_for_leaving = serializers.CharField(max_length=4000, trim_whitespace=True)
    motivation = serializers.CharField(max_length=4000, trim_whitespace=True)
    other_notes = serializers.CharField(max_length=4000, required=False, allow_blank=True)
    consultant_note = serializers.CharField(max_length=4000, required=False, allow_blank=True)


class SubmissionResultSerializer(serializers.Serializer[Any]):
    application_id = serializers.UUIDField()
    is_duplicate = serializers.BooleanField()


class SubmissionJobSerializer(serializers.Serializer[Any]):
    id = serializers.UUIDField(read_only=True)
    title = serializers.CharField(read_only=True)
    status = serializers.CharField(read_only=True)
    company_name = serializers.CharField(source="company.name", read_only=True)


class SubmissionCandidateSerializer(serializers.Serializer[Any]):
    id = serializers.UUIDField(read_only=True)
    full_name = serializers.CharField(read_only=True)
    current_title = serializers.CharField(read_only=True)


class RecruiterSubmissionSerializer(serializers.ModelSerializer[Application]):
    job = SubmissionJobSerializer(read_only=True)
    candidate = SubmissionCandidateSerializer(read_only=True)
    first_submitted_at = serializers.SerializerMethodField()

    class Meta:
        model = Application
        fields: tuple[str, ...] = (
            "id",
            "job",
            "candidate",
            "stage",
            "submitted_at",
            "stage_changed_at",
            "is_duplicate",
            "first_submitted_at",
            "cv_filename",
        )
        read_only_fields: tuple[str, ...] = fields

    def get_first_submitted_at(self, application: Application) -> str | None:
        earlier = application.duplicate_of
        return earlier.submitted_at.isoformat() if earlier is not None else None


class RecruiterSubmissionDetailSerializer(RecruiterSubmissionSerializer):
    """One submission with the notes the recruiter sent alongside the CV."""

    class Meta(RecruiterSubmissionSerializer.Meta):
        fields = (
            *RecruiterSubmissionSerializer.Meta.fields,
            "reason_for_leaving",
            "motivation",
            "other_notes",
            "consultant_note",
        )
        read_only_fields = fields
