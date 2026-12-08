from typing import Any, cast

import pytest

from apps.candidates.models import Application
from apps.candidates.tests.factories import ApplicationFactory
from apps.notifications.kinds import stage_changed_payload

pytestmark = pytest.mark.django_db

COMPANY_ONLY = {"recruiter_nickname"}
MONEY = ("bounty", "commission", "fee", "pct", "percent", "salary")


def walk(value: Any) -> list[str]:
    """Every key anywhere in a payload."""
    if isinstance(value, dict):
        return [*value, *(key for item in value.values() for key in walk(item))]
    if isinstance(value, list):
        return [key for item in value for key in walk(item)]
    return []


@pytest.fixture
def application() -> Application:
    return cast(Application, ApplicationFactory(stage="interviews"))


def test_notification_payloads_respect_side(application: Application) -> None:
    recruiter = stage_changed_payload(application, side="recruiter")
    company = stage_changed_payload(application, side="company")

    assert COMPANY_ONLY.isdisjoint(walk(recruiter))
    assert application.recruiter.nickname not in str(recruiter)
    assert company["recruiter_nickname"] == application.recruiter.nickname
    assert recruiter == {k: v for k, v in company.items() if k not in COMPANY_ONLY}
    for payload in (recruiter, company):
        assert not any(word in key for key in walk(payload) for word in MONEY)
    assert recruiter == {
        "job": {"id": str(application.job_id), "title": application.job.title},
        "application_id": str(application.pk),
        "candidate_name": application.candidate.full_name,
        "stage": "interviews",
    }
