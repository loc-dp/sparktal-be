"""Reading an uploaded job description: the upload, its quota and the result."""

from datetime import timedelta
from typing import Any

from django.conf import settings
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.exceptions import APIException

from apps.companies.access import lock_company
from apps.companies.models import Company
from apps.core.documents import validate_document
from apps.core.errors import coded
from apps.core.files import staged_file
from apps.core.llm_retry import CEILING_PER_QUOTA
from apps.jobs.models import JdParse

JD_TYPE_MESSAGE = coded(
    "Only PDF, DOCX or DOC files can be uploaded as a job description.", "jd_file_type"
)
JD_SIZE_MESSAGE = coded("Job description files must be 10 MB or smaller.", "jd_file_size")


# The purge keeps parses one day, the same window the quota looks back over.
JD_PARSE_WINDOW = timedelta(hours=24)


class JdParseQuotaExceeded(APIException):
    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    default_detail = coded(
        "Your company has hit today's job description reading limit. "
        "Fill the form in yourself, or try again later.",
        "jd_parse_quota",
    )
    default_code = "jd_parse_quota"


def _jd_parses_in_window(company: Company) -> QuerySet[JdParse]:
    """Parses anyone at the company started."""
    return JdParse.objects.filter(company=company, created_at__gte=timezone.now() - JD_PARSE_WINDOW)


def jd_parses_started(company: Company) -> int:
    """Parses charged to the company's quota: all in the window but the free failures."""
    return _jd_parses_in_window(company).filter(infra_failure=False).count()


def jd_quota_reached(company: Company) -> bool:
    limit: int = settings.JD_PARSE_DAILY_LIMIT
    return (
        jd_parses_started(company) >= limit
        or _jd_parses_in_window(company).count() >= limit * CEILING_PER_QUOTA
    )


class JdParseSerializer(serializers.ModelSerializer[JdParse]):
    class Meta:
        model = JdParse
        fields = ("id", "status", "fields", "error", "filename", "created_at", "finished_at")
        read_only_fields = fields


class JdParseCreateSerializer(serializers.Serializer[JdParse]):
    file = serializers.FileField(write_only=True)

    def validate_file(self, upload: "UploadedFile[Any]") -> "UploadedFile[Any]":
        # DRF reports Django's ValidationError on the field, code and all.
        validate_document(upload, JD_TYPE_MESSAGE, JD_SIZE_MESSAGE)
        return upload

    def create(self, validated_data: dict[str, Any]) -> JdParse:
        upload = validated_data["file"]
        company = self.context["company"]
        # Only saves a useless upload; the same check under the lock decides.
        if jd_quota_reached(company):
            raise JdParseQuotaExceeded
        filename = upload.name or "jd.pdf"
        attempt = JdParse(company=company, uploaded_by=self.context["user"], filename=filename)
        with staged_file(attempt, "file", filename, upload) as staged:
            with transaction.atomic():
                transaction.on_commit(staged.keep)
                # Lock the company so two uploads at once cannot both slip under the limit.
                lock_company(company.pk)
                if jd_quota_reached(company):
                    raise JdParseQuotaExceeded
                attempt.file = staged.name
                attempt.save(force_insert=True)
            staged.keep()
        return attempt


class JdParseAvailabilitySerializer(serializers.Serializer[dict[str, bool]]):
    enabled = serializers.BooleanField()
