import pytest

from apps.candidates.models import Stage
from apps.candidates.stages import (
    STAGE_ORDER,
    TRANSITIONS,
    InvalidTransition,
    check_transition,
    current_stage,
)


def test_stage_order_follows_the_pipeline() -> None:
    assert STAGE_ORDER == ["shortlisted", "new", "screen", "interview", "offer", "onboarded"]


def test_current_stage_is_the_most_advanced_non_rejected_stage() -> None:
    assert current_stage(["new", "interview", "screen"]) == "interview"
    assert current_stage(["shortlisted"]) == "shortlisted"
    assert current_stage(["offer", "onboarded"]) == "onboarded"


def test_rejected_never_counts_and_empty_is_none() -> None:
    assert current_stage(["rejected"]) is None
    assert current_stage([]) is None
    assert current_stage(["rejected", "screen"]) == "screen"


def test_every_stage_has_a_rule() -> None:
    assert set(TRANSITIONS) == set(Stage.values)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("new", "screen"),
        ("shortlisted", "screen"),
        ("screen", "interview"),
        ("interview", "offer"),
        ("offer", "onboarded"),
        ("new", "rejected"),
        ("offer", "rejected"),
    ],
)
def test_allowed_transitions_pass(current: str, target: str) -> None:
    check_transition(current, target)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("new", "offer"),
        ("new", "onboarded"),
        ("screen", "new"),
        ("screen", "screen"),
        ("onboarded", "rejected"),
        ("rejected", "screen"),
    ],
)
def test_impossible_transitions_are_refused(current: str, target: str) -> None:
    with pytest.raises(InvalidTransition):
        check_transition(current, target)
