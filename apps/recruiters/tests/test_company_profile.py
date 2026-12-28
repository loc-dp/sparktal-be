"""`GET /api/v1/recruiters/me/companies/<id>`: the company a headhunter may read."""

from collections.abc import Callable
from typing import Any, cast
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory
from apps.companies.models import Company, Location
from apps.companies.tests.factories import CompanyFactory, OfficeFactory
from apps.jobs.models import Job, JobAssignment, JobStatus
from apps.jobs.tests.factories import JobAssignmentFactory, JobFactory
from apps.recruiters.models import RecruiterProfile
from apps.recruiters.serializers import (
    RecruiterJobCompanySerializer,
    RecruiterJobDetailCompanySerializer,
)

pytestmark = pytest.mark.django_db


def url(company: Company | str) -> str:
    return f"/api/v1/recruiters/me/companies/{getattr(company, 'pk', company)}"


@pytest.fixture
def profiled_company() -> Company:
    built = cast(
        Company,
        CompanyFactory(
            name="Vela Pay",
            year_incorporated=2019,
            about="Payments for everyone.\nSecond line.",
            website="https://velapay.vn",
            linkedin="https://www.linkedin.com/company/velapay",
            facebook="https://www.facebook.com/velapay.vn",
            logo="companies/logos/vela.webp",
            banner="companies/banners/vela.webp",
        ),
    )
    # Created out of order, so the response must sort by position.
    OfficeFactory(company=built, address="2 Branch St", city=Location.HANOI, position=1)
    OfficeFactory(company=built, address="1 Head St", city=Location.HCM, position=0)
    OfficeFactory(
        company=built, address="3 Marina Bay", city=Location.ABROAD, place="Singapore", position=2
    )
    return built


@pytest.fixture
def assigned_job(profiled_company: Company, recruiter_profile: RecruiterProfile) -> Job:
    job = cast(Job, JobFactory(company=profiled_company))
    JobAssignmentFactory(job=job, recruiter=recruiter_profile)
    return job


def test_assigned_headhunter_reads_profile(
    recruiter_client: APIClient, profiled_company: Company, assigned_job: Job
) -> None:
    response = recruiter_client.get(url(profiled_company))

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {
        "id",
        "name",
        "industry",
        "company_type",
        "year_incorporated",
        "size_range",
        "located",
        "about",
        "website",
        "linkedin",
        "facebook",
        "logo",
        "banner",
        "offices",
    }
    assert body["id"] == str(profiled_company.pk)
    assert body["name"] == "Vela Pay"
    assert body["industry"] == "Fintech"
    assert body["company_type"] == "FDI"
    assert body["year_incorporated"] == 2019
    assert body["size_range"] == profiled_company.get_size_range_display()
    assert body["located"] == "Ho Chi Minh City"
    assert body["about"] == "Payments for everyone.\nSecond line."
    assert body["website"] == "https://velapay.vn"
    assert body["linkedin"] == "https://www.linkedin.com/company/velapay"
    assert body["facebook"] == "https://www.facebook.com/velapay.vn"
    assert body["logo"].startswith("http://testserver/")
    assert body["logo"].endswith("companies/logos/vela.webp")
    assert body["banner"].endswith("companies/banners/vela.webp")
    assert body["offices"] == [
        {"label": "Ho Chi Minh City", "address": "1 Head St", "is_head_office": True},
        {"label": "Ha Noi", "address": "2 Branch St", "is_head_office": False},
        {"label": "Singapore", "address": "3 Marina Bay", "is_head_office": False},
    ]


def test_profile_gives_empty_strings_and_null_images_when_blank(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile
) -> None:
    bare = cast(
        Company,
        CompanyFactory(
            industry="",
            company_type="",
            size_range="",
            located="",
            year_incorporated=None,
            about="",
        ),
    )
    JobAssignmentFactory(job=JobFactory(company=bare), recruiter=recruiter_profile)

    body = recruiter_client.get(url(bare)).json()

    assert (body["industry"], body["company_type"], body["size_range"], body["located"]) == (
        "",
        "",
        "",
        "",
    )
    assert body["year_incorporated"] is None
    assert body["logo"] is None
    assert body["banner"] is None


def test_removed_headhunter_with_cv_reads_profile(
    recruiter_client: APIClient,
    profiled_company: Company,
    assigned_job: Job,
    recruiter_profile: RecruiterProfile,
) -> None:
    ApplicationFactory(
        job=assigned_job,
        candidate=CandidateFactory(owner=recruiter_profile),
        recruiter=recruiter_profile,
    )
    JobAssignment.objects.filter(job=assigned_job).update(left_at=timezone.now())

    assert recruiter_client.get(url(profiled_company)).status_code == 200


def test_closed_job_still_opens_the_company(
    recruiter_client: APIClient, profiled_company: Company, assigned_job: Job
) -> None:
    Job.objects.filter(pk=assigned_job.pk).update(status=JobStatus.CLOSED, closed_at=timezone.now())

    assert recruiter_client.get(url(profiled_company)).status_code == 200


def test_company_profile_is_404_without_an_openable_job(
    recruiter_client: APIClient, profiled_company: Company, recruiter_profile: RecruiterProfile
) -> None:
    # A job of the company the headhunter was removed from, with no CV on it.
    removed = cast(Job, JobFactory(company=profiled_company))
    JobAssignmentFactory(job=removed, recruiter=recruiter_profile, left_at=timezone.now())
    JobAssignmentFactory(job=cast(Job, JobFactory(company=profiled_company)))

    response = recruiter_client.get(url(profiled_company))

    assert response.status_code == 404


def test_company_profile_is_404_for_unknown_id(recruiter_client: APIClient) -> None:
    response = recruiter_client.get(url(str(uuid4())))

    assert response.status_code == 404


def test_unknown_and_refused_company_look_identical(
    recruiter_client: APIClient, profiled_company: Company
) -> None:
    refused = recruiter_client.get(url(profiled_company))
    unknown = recruiter_client.get(url(str(uuid4())))

    assert (refused.status_code, refused.json()) == (unknown.status_code, unknown.json())


def test_profile_needs_an_approved_recruiter(
    client_for: Callable[[User], APIClient],
    pending_recruiter_user: User,
    company_admin: User,
    company: Company,
    api_client: APIClient,
) -> None:
    # The same gate as every other recruiters/me view: 403 for the wrong kind of account.
    assert client_for(pending_recruiter_user).get(url(company)).status_code == 403
    assert client_for(company_admin).get(url(company)).status_code == 403
    assert api_client.get(url(company)).status_code in (401, 403)


def test_profile_has_no_bounty_or_bd_keys(
    recruiter_client: APIClient, profiled_company: Company, assigned_job: Job
) -> None:
    text = recruiter_client.get(url(profiled_company)).content.decode()

    for forbidden in ("bounty", "commission", "bd_headcount", "bd_"):
        assert forbidden not in text


def test_profile_query_count(
    django_assert_max_num_queries: Any,
    recruiter_client: APIClient,
    profiled_company: Company,
    assigned_job: Job,
) -> None:
    # Three offices already; the count must not depend on how many there are.
    with django_assert_max_num_queries(6):
        assert recruiter_client.get(url(profiled_company)).status_code == 200


def test_job_payload_company_has_logo(
    recruiter_client: APIClient, profiled_company: Company, assigned_job: Job
) -> None:
    listed = recruiter_client.get("/api/v1/recruiters/me/jobs").json()["results"]
    detail = recruiter_client.get(f"/api/v1/recruiters/me/jobs/{assigned_job.pk}").json()

    assert listed[0]["company"]["logo"].endswith("companies/logos/vela.webp")
    assert listed[0]["company"]["logo"].startswith("http://testserver/")
    assert detail["company"]["logo"] == listed[0]["company"]["logo"]
    assert set(listed[0]["company"]) == set(RecruiterJobCompanySerializer().fields)
    assert set(detail["company"]) == set(RecruiterJobDetailCompanySerializer().fields)


def test_job_payload_company_logo_is_null_without_one(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile
) -> None:
    job = cast(Job, JobFactory())
    JobAssignmentFactory(job=job, recruiter=recruiter_profile)

    listed = recruiter_client.get("/api/v1/recruiters/me/jobs").json()["results"]
    detail = recruiter_client.get(f"/api/v1/recruiters/me/jobs/{job.pk}").json()

    assert listed[0]["company"]["logo"] is None
    assert detail["company"]["logo"] is None


def test_job_list_query_count_does_not_grow_with_logos(
    django_assert_max_num_queries: Any,
    recruiter_client: APIClient,
    recruiter_profile: RecruiterProfile,
) -> None:
    for _ in range(5):
        job = cast(Job, JobFactory(company=CompanyFactory(logo="companies/logos/x.webp")))
        JobAssignmentFactory(job=job, recruiter=recruiter_profile)

    with django_assert_max_num_queries(8):
        assert recruiter_client.get("/api/v1/recruiters/me/jobs").status_code == 200
