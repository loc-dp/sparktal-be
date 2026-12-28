"""A job as a headhunter sees it in the marketplace, and joining or leaving it."""

from typing import Any

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.jobs.bounty import CommissionReadFields
from apps.jobs.models import Job
from apps.jobs.serializers import BRIEF_FIELDS


# Only describes, for the schema, the `company` dict of a marketplace job.
class MarketplaceCompanySerializer(serializers.Serializer[Any]):
    id = serializers.UUIDField()
    name = serializers.CharField()
    industry = serializers.CharField()  # the display label, blank while none is picked


class MarketplaceJobListItemSerializer(CommissionReadFields, serializers.ModelSerializer[Job]):
    company = serializers.SerializerMethodField()
    location_label = serializers.CharField(read_only=True)
    joined = serializers.BooleanField(read_only=True)
    submitted_count = serializers.IntegerField(read_only=True)
    recruiters_working = serializers.IntegerField(read_only=True)

    class Meta:
        model = Job
        fields = (
            "id",
            "title",
            "function",
            "company",
            "work_model",
            "location_label",
            "salary_min",
            "salary_max",
            "pay_basis",
            "commission_estimate",
            "commission_is_exact",
            "skills",
            "why_we_need_you",
            "published_at",
            "created_at",
            "joined",
            "submitted_count",
            "recruiters_working",
        )

    @extend_schema_field(MarketplaceCompanySerializer)
    def get_company(self, job: Job) -> dict[str, str]:
        return {
            "id": str(job.company_id),
            "name": job.company.name,
            "industry": job.company.get_industry_display(),
        }


class MarketplaceJobSerializer(MarketplaceJobListItemSerializer):
    class Meta:
        model = Job
        fields = (
            *MarketplaceJobListItemSerializer.Meta.fields,
            "roles",
            "qualifications",
            "nice_to_have",
            "benefits",
            *BRIEF_FIELDS,
            "note_for_recruiters",
            "guarantee_days",
        )
        read_only_fields = ("guarantee_days",)


class JoinResultSerializer(serializers.Serializer[dict[str, Any]]):
    assignment_id = serializers.UUIDField()
    joined = serializers.BooleanField()


class LeaveResultSerializer(serializers.Serializer[dict[str, Any]]):
    assignment_id = serializers.UUIDField()
    joined = serializers.BooleanField()
    left_at = serializers.DateTimeField()
