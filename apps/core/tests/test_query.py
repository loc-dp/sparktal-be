from collections.abc import Callable
from typing import Any
from uuid import UUID

import pytest
from django.http import QueryDict
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.core.query import choice_param, uuid_param
from apps.jobs.models import Job

ID = "1c9a6f0e-4b7d-4c1a-9a7e-2f5b8d3c6e10"


def test_uuid_param_reads_an_id() -> None:
    assert uuid_param({"job": ID}, "job") == UUID(ID)


@pytest.mark.parametrize("params", [{}, {"job": ""}, QueryDict("job=")])
def test_uuid_param_is_none_when_absent_or_empty(params: Any) -> None:
    assert uuid_param(params, "job") is None


def test_uuid_param_refuses_what_is_not_an_id() -> None:
    with pytest.raises(ValidationError) as refused:
        uuid_param({"candidate": "nope"}, "candidate")

    assert refused.value.detail == {"candidate": ["Not a valid candidate id."]}
    assert refused.value.get_codes() == {"candidate": ["invalid_request"]}


def test_choice_param_reads_a_choice() -> None:
    assert choice_param({"stage": "new"}, "stage", ["new", "offer"]) == "new"


@pytest.mark.parametrize("params", [{}, {"stage": ""}, QueryDict("stage=")])
def test_choice_param_is_none_when_absent_or_empty(params: Any) -> None:
    assert choice_param(params, "stage", ["new"]) is None


def test_choice_param_refuses_an_unknown_value() -> None:
    with pytest.raises(ValidationError) as refused:
        choice_param({"stage": "nope"}, "stage", ["new"])

    assert refused.value.detail == {"stage": ["Unknown stage 'nope'."]}
    assert refused.value.get_codes() == {"stage": ["invalid_request"]}


# What each list says about a bad value: the words and the code a client already reads.

SUBMISSIONS = "/api/v1/recruiters/me/submissions"
POOL = "/api/v1/company/talent-pool"
PLACEMENTS = "/api/v1/company/placements"
REVIEW = "/api/v1/applications/review-queue"


@pytest.mark.parametrize(
    ("who", "url", "name", "message"),
    [
        ("recruiter_user", f"{SUBMISSIONS}?job=nope", "job", "Not a valid job id."),
        ("recruiter_user", f"{SUBMISSIONS}?candidate=no", "candidate", "Not a valid candidate id."),
        ("recruiter_user", f"{SUBMISSIONS}?stage=nope", "stage", "Unknown stage 'nope'."),
        (
            "company_ta",
            "/api/v1/jobs/{job}/applications?stage=nope",
            "stage",
            "Unknown stage 'nope'.",
        ),
        ("company_ta", f"{POOL}?stage=nope", "stage", "Unknown stage 'nope'."),
        ("company_ta", f"{POOL}?job=nope", "job", "Not a valid job id."),
        ("company_ta", f"{PLACEMENTS}?status=nope", "status", "Unknown status 'nope'."),
        ("company_ta", f"{PLACEMENTS}?job=nope", "job", "Not a valid job id."),
        ("company_ta", f"{REVIEW}?job=nope", "job", "Not a valid job id."),
        ("company_ta", f"{REVIEW}?ordering=name", "ordering", "Unknown ordering 'name'."),
        ("company_ta", f"{REVIEW}?ordering=", "ordering", "Unknown ordering ''."),
    ],
)
def test_a_bad_query_value_names_its_parameter(
    request: pytest.FixtureRequest,
    client_for: Callable[[User], APIClient],
    job: Job,
    who: str,
    url: str,
    name: str,
    message: str,
) -> None:
    client = client_for(request.getfixturevalue(who))

    response = client.get(url.format(job=job.pk))

    assert response.status_code == 400, response.content
    entry = {"detail": message, "code": "invalid_request"}
    assert response.json() == {name: [message], **entry, "fields": {name: [entry]}}
