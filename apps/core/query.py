"""Read one query-string parameter. A value that cannot be used is a 400 that names it.

Absent and empty both mean the filter was not asked for.
"""

from collections.abc import Collection, Mapping
from uuid import UUID

from rest_framework.exceptions import ValidationError


def uuid_param(params: Mapping[str, str], name: str) -> UUID | None:
    value = params.get(name)
    if not value:
        return None
    try:
        return UUID(value)
    except ValueError as error:
        raise ValidationError(
            {name: [f"Not a valid {name} id."]}, code="invalid_request"
        ) from error


def choice_param(params: Mapping[str, str], name: str, choices: Collection[str]) -> str | None:
    value = params.get(name)
    if not value:
        return None
    if value not in choices:
        raise ValidationError({name: [f"Unknown {name} '{value}'."]}, code="invalid_request")
    return value
