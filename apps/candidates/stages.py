"""Pipeline stage order shared by the API, the admin and the metrics annotations."""

from collections.abc import Iterable

from django.db.models import Case, IntegerField, Q, Value, When

STAGE_ORDER: list[str] = ["shortlisted", "new", "screen", "interview", "offer", "onboarded"]

# Where an application may go from each stage. `apps.hiring.workflow` decides what a person may
# do and answers a wrong stage with a conflict; this is the net under it, for code that forgets.
TRANSITIONS: dict[str, frozenset[str]] = {
    "shortlisted": frozenset({"screen", "rejected"}),
    "new": frozenset({"screen", "rejected"}),
    "screen": frozenset({"interview", "rejected"}),
    "interview": frozenset({"offer", "rejected"}),
    "offer": frozenset({"onboarded", "rejected"}),
    "onboarded": frozenset(),
    "rejected": frozenset(),
}


class InvalidTransition(ValueError):
    """A stage move that is not in `TRANSITIONS`: a bug in the caller, never a user's mistake."""


def check_transition(current: str, target: str) -> None:
    """Raise InvalidTransition unless an application may go from `current` to `target`."""
    if target not in TRANSITIONS.get(current, frozenset()):
        raise InvalidTransition(f"An application cannot go from {current} to {target}.")


def waiting_new(prefix: str = "") -> Q:
    """A new CV the company still has to decide (ruling R24): a duplicate sent to Sparktal for
    review is Sparktal's, so every "new / waiting on you" number leaves it out. `prefix` reaches
    the application through a relation, e.g. "applications__"."""
    return Q(**{f"{prefix}stage": "new", f"{prefix}duplicate_review_requested_at__isnull": True})


def current_stage(stages: Iterable[str]) -> str | None:
    """The most advanced stage in `stages`; `rejected` never counts."""
    ranked = [STAGE_ORDER.index(stage) for stage in stages if stage in STAGE_ORDER]
    return STAGE_ORDER[max(ranked)] if ranked else None


def stage_rank_case(field: str = "applications__stage") -> Case:
    """SQL counterpart of `current_stage`: ranks a stage column, -1 for rejected."""
    return Case(
        *[When(**{field: stage}, then=Value(index)) for index, stage in enumerate(STAGE_ORDER)],
        default=Value(-1),
        output_field=IntegerField(),
    )
