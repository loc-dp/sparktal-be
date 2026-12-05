"""OpenAPI tweaks for the jobs API. Imported in JobsConfig.ready()."""

from typing import Any

from drf_spectacular.extensions import OpenApiSerializerExtension, OpenApiSerializerFieldExtension
from drf_spectacular.openapi import AutoSchema


# drf-spectacular's extension API is untyped.
class JobTeamsFieldSchema(OpenApiSerializerFieldExtension):  # type: ignore[no-untyped-call]
    """A job's teams are sent as their ids and read back as each team's id and name."""

    target_class = "apps.jobs.serializers.JobTeamsField"

    def map_serializer_field(self, auto_schema: AutoSchema, direction: Any) -> Any:
        if direction == "request":
            return auto_schema._map_serializer_field(self.target, direction, bypass_extensions=True)  # type: ignore[no-untyped-call]
        from apps.jobs.serializers import JobTeamRefSerializer

        team = auto_schema.resolve_serializer(JobTeamRefSerializer, direction)
        return {"type": "array", "items": team.ref}


class JobSchema(OpenApiSerializerExtension):  # type: ignore[no-untyped-call]
    """A job always comes back with its teams and viewers; either may be left out on the way in."""

    target_class = "apps.jobs.serializers.JobSerializer"

    def map_serializer(self, auto_schema: AutoSchema, direction: Any) -> Any:
        schema = auto_schema._map_serializer(self.target, direction, bypass_extensions=True)  # type: ignore[no-untyped-call]
        if direction == "response":
            schema["required"] = sorted({*schema.get("required", []), "teams", "viewers"})
        return schema
