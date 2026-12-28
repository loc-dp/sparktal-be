"""A stage or placement change refused by the rules answers 409, with the reason."""

from collections.abc import Iterator
from contextlib import contextmanager

from rest_framework import status
from rest_framework.exceptions import APIException

from apps.hiring.placements import PlacementConflict
from apps.hiring.workflow import STAGE_MOVED, StageConflict


class Conflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = STAGE_MOVED
    default_code = "stage_conflict"


@contextmanager
def conflicts_as_409() -> Iterator[None]:
    try:
        yield
    except (StageConflict, PlacementConflict) as error:
        raise Conflict(str(error)) from error
