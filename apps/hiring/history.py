from datetime import datetime
from typing import TypedDict

from django.db import models

from apps.candidates.models import Application
from apps.chat.serializers import display_name

# simple_history's change reason on the row `actions.revert_action` writes.
REVERT_REASON = "revert"


class StageEntryKind(models.TextChoices):
    MOVE = "move", "Move"
    REVERT = "revert", "Revert"


class StageEntry(TypedDict):
    stage: str
    at: datetime
    by: str | None
    kind: str


def stage_history(application: Application) -> list[StageEntry]:
    """Each stage the application entered, oldest first, and who moved it there.

    Read from simple_history; saves that kept the stage (edits to notes, the CV) are skipped.
    An undo is its own entry (`kind="revert"`, ruling P4), never folded into the one before.
    """
    records = application.history.order_by("history_date", "history_id").select_related(
        "history_user", "history_user__recruiter"
    )
    entries: list[StageEntry] = []
    for record in records:
        reverted = record.history_change_reason == REVERT_REASON
        if entries and entries[-1]["stage"] == record.stage and not reverted:
            continue
        user = record.history_user
        entries.append(
            {
                "stage": record.stage,
                "at": record.stage_changed_at,
                "by": display_name(user) if user is not None else None,
                "kind": StageEntryKind.REVERT if reverted else StageEntryKind.MOVE,
            }
        )
    return entries
