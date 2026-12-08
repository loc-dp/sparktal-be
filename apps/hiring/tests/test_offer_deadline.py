from datetime import timedelta
from typing import Any

import pytest
from django.utils import timezone

from apps.candidates.models import Stage
from apps.hiring.tests.conftest import at_stage

pytestmark = pytest.mark.django_db


def offer_post(client: Any, application: Any, data: dict[str, Any] | None = None) -> Any:
    return client.post(f"/api/v1/applications/{application.pk}/offer", data or {}, format="json")


def in_days(days: int) -> str:
    return (timezone.localdate() + timedelta(days=days)).isoformat()


def test_offer_deadline_validated(ta_client: Any, application: Any) -> None:
    at_stage(application, Stage.INTERVIEW)
    past = offer_post(ta_client, application, {"expires_on": in_days(-1)})
    assert past.status_code == 400
    assert "expires_on" in past.json()
    too_far = offer_post(ta_client, application, {"expires_on": in_days(61)})
    assert too_far.status_code == 400
    assert "expires_on" in too_far.json()
    application.refresh_from_db()
    assert application.stage == Stage.INTERVIEW

    ok = offer_post(ta_client, application, {"expires_on": in_days(4)})
    assert ok.status_code == 200
    assert ok.json()["offer_expires_on"] == in_days(4)
    application.refresh_from_db()
    assert application.offer_expires_on == timezone.localdate() + timedelta(days=4)


def test_offer_deadline_bounds_are_inclusive(ta_client: Any, application: Any) -> None:
    at_stage(application, Stage.INTERVIEW)
    assert offer_post(ta_client, application, {"expires_on": in_days(60)}).status_code == 200


def test_offer_today_is_allowed(ta_client: Any, application: Any) -> None:
    at_stage(application, Stage.INTERVIEW)
    assert offer_post(ta_client, application, {"expires_on": in_days(0)}).status_code == 200


def test_offer_without_a_deadline_stores_null(ta_client: Any, application: Any) -> None:
    at_stage(application, Stage.INTERVIEW)
    response = offer_post(ta_client, application)
    assert response.status_code == 200
    assert response.json()["offer_expires_on"] is None
    assert response.json()["stage"] == "offer"


def test_offer_deadline_null_is_accepted(ta_client: Any, application: Any) -> None:
    at_stage(application, Stage.INTERVIEW)
    response = offer_post(ta_client, application, {"expires_on": None})
    assert response.status_code == 200
    assert response.json()["offer_expires_on"] is None
