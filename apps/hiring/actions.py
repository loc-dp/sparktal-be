"""The stage action log, and undoing the newest action within 10 minutes (rulings P2, P3, P11).

Every workflow command records a `StageAction` inside its own transaction. Only a plain stage
flip can be undone: `move_forward`, `offer` and `archive`. The others leave things behind that
a revert cannot take back (interview rows, a chat line, a placement, a decided approval).
"""

from datetime import date, timedelta
from typing import TypedDict
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.candidates.models import Application
from apps.core.errors import coded
from apps.hiring.history import REVERT_REASON
from apps.hiring.models import StageAction, StageActionKind
from apps.notifications.services import retract

REVERT_WINDOW = timedelta(minutes=10)
REVERTIBLE = frozenset(
    {StageActionKind.MOVE_FORWARD, StageActionKind.OFFER, StageActionKind.ARCHIVE}
)
CANNOT_REVERT = coded(
    "This change can no longer be undone. Refresh to see where the candidate is now.",
    "cannot_revert",
)


class Snapshot(TypedDict):
    stage: str
    rejected_reason: str
    rejected_reason_code: str | None
    offer_expires_on: date | None


def snapshot(application: Application) -> Snapshot:
    """What a revert would write back; take it before the command changes anything."""
    return {
        "stage": application.stage,
        "rejected_reason": application.rejected_reason,
        "rejected_reason_code": application.rejected_reason_code,
        "offer_expires_on": application.offer_expires_on,
    }


def record_action(
    application: Application, actor: User | None, kind: str, before: Snapshot
) -> StageAction:
    """Log a command that just ran on `application`; call it inside the command's transaction."""
    return StageAction.objects.create(
        application=application,
        actor=actor,
        kind=kind,
        from_stage=before["stage"],
        to_stage=application.stage,
        from_rejected_reason=before["rejected_reason"],
        from_rejected_reason_code=before["rejected_reason_code"],
        from_offer_expires_on=before["offer_expires_on"],
        to_stage_changed_at=application.stage_changed_at,
        revertible=kind in REVERTIBLE,
    )


def _can_revert(action: StageAction, application: Application, user: User) -> bool:
    if not action.revertible or action.reverted_at is not None:
        return False
    if action.actor_id is None or action.actor_id != user.pk:
        return False
    if timezone.now() - action.created_at > REVERT_WINDOW:
        return False
    # The newest action of the application; a tie counts as newer, to stay on the safe side.
    newer = (
        StageAction.objects.filter(application=application, created_at__gte=action.created_at)
        .exclude(pk=action.pk)
        .exists()
    )
    if newer:
        return False
    # A move that skipped the log (a script, an admin edit) also changes these.
    return (
        application.stage == action.to_stage
        and application.stage_changed_at == action.to_stage_changed_at
    )


def revert_action(action_id: UUID, user: User) -> Application:
    """Undo `user`'s own newest action on its application, within 10 minutes, if the stage is
    still what the action left. Otherwise raise StageConflict.

    Restores the stage, the reject reason and code, and the offer deadline; `stage_changed_at`
    becomes now. Approval requests the action cancelled stay cancelled: the revert puts the
    stage back, not a request that someone may already have been told is gone.
    """
    # The workflow records actions through this module, so it is imported here.
    from apps.hiring.workflow import StageConflict, _locked

    with transaction.atomic():
        application_id = StageAction.objects.values_list("application_id", flat=True).get(
            pk=action_id
        )
        application = _locked(application_id)
        action = StageAction.objects.select_for_update().get(pk=action_id)
        if not _can_revert(action, application, user):
            raise StageConflict(CANNOT_REVERT)
        application._change_reason = REVERT_REASON  # type: ignore[attr-defined]
        application.restore_stage(
            action.from_stage,
            rejected_reason=action.from_rejected_reason,
            rejected_reason_code=action.from_rejected_reason_code,
            offer_expires_on=action.from_offer_expires_on,
        )
        action.reverted_at = timezone.now()
        action.save(update_fields=["reverted_at"])
        transaction.on_commit(lambda: retract(dedupe_key=f"stage:{action.pk}"), robust=True)
    return application
