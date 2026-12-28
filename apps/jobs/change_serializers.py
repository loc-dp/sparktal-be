"""Proposals to change a job, sent to the company admins."""

from typing import Any

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.relations import PKOnlyObject

from apps.jobs.models import ChangeKind, JobChangeRequest
from apps.jobs.serializers import JobSerializer


class ChangeRequestPersonSerializer(serializers.Serializer[Any]):
    id = serializers.UUIDField()
    full_name = serializers.CharField()


class ChangeRequestJobSerializer(serializers.Serializer[Any]):
    id = serializers.UUIDField()
    title = serializers.CharField()


class ChangeRequestSerializer(serializers.ModelSerializer[JobChangeRequest]):
    """A proposal, with the job's current values beside the proposed ones."""

    job = ChangeRequestJobSerializer(read_only=True)
    changes = serializers.DictField(read_only=True)
    current = serializers.SerializerMethodField()
    requested_by = ChangeRequestPersonSerializer(read_only=True)
    reviewed_by = ChangeRequestPersonSerializer(read_only=True, allow_null=True)

    class Meta:
        model = JobChangeRequest
        fields = (
            "id",
            "job",
            "kind",
            "changes",
            "current",
            "status",
            "review_note",
            "requested_by",
            "reviewed_by",
            "created_at",
            "reviewed_at",
        )
        read_only_fields = fields

    @extend_schema_field(serializers.DictField())
    def get_current(self, change: JobChangeRequest) -> dict[str, Any]:
        # `many=True` reuses one child for every row, so this is built once per list.
        if "_job_fields" not in self.__dict__:
            self.__dict__["_job_fields"] = JobSerializer().fields
        fields = self.__dict__["_job_fields"]
        current: dict[str, Any] = {}
        for key in change.changes:
            if key not in fields:
                continue
            attribute = fields[key].get_attribute(change.job)
            # DRF's own rule: a missing value is null, not whatever `to_representation` makes.
            empty = attribute is None or (
                isinstance(attribute, PKOnlyObject) and attribute.pk is None
            )
            current[key] = None if empty else fields[key].to_representation(attribute)
        return current


class ChangeRequestCreateSerializer(serializers.Serializer[Any]):
    kind = serializers.ChoiceField(choices=ChangeKind.choices)
    changes = serializers.DictField(required=False)


class ChangeRequestDecisionSerializer(serializers.Serializer[Any]):
    # Required by `reject_change`, which answers with the sentence the form shows.
    note = serializers.CharField(required=False, allow_blank=True, default="")
