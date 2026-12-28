"""Applications, placements and payout records survive the delete of anything above them: the
delete is refused rather than cascaded, and Django admin offers none for jobs or companies."""

from typing import cast

import pytest
from django.db.models import ProtectedError
from django.test import Client
from django.urls import reverse

from apps.accounts.models import User
from apps.candidates.models import Application
from apps.companies.models import Company
from apps.hiring.models import Placement
from apps.hiring.tests.factories import PlacementFactory
from apps.jobs.models import Job
from apps.jobs.tests.factories import JobFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def staff_client() -> Client:
    staff = User.objects.create_superuser(
        email="staff@sparktal.vn", password="pass-1234-word", full_name="Sparktal Staff"
    )
    client = Client()
    client.force_login(staff)
    return client


def test_a_job_with_applications_cannot_be_deleted() -> None:
    placement = PlacementFactory()

    with pytest.raises(ProtectedError) as error:
        placement.application.job.delete()

    assert {type(obj) for obj in error.value.protected_objects} == {Application}


def test_a_hired_application_cannot_be_deleted() -> None:
    placement = PlacementFactory()

    with pytest.raises(ProtectedError) as error:
        placement.application.delete()

    assert {type(obj) for obj in error.value.protected_objects} == {Placement}


def test_a_company_delete_stops_at_its_applications() -> None:
    placement = PlacementFactory()

    with pytest.raises(ProtectedError) as error:
        placement.application.job.company.delete()

    assert {type(obj) for obj in error.value.protected_objects} == {Application}


@pytest.mark.parametrize("model", [Job, Company])
def test_admin_cannot_delete_jobs_or_companies(
    staff_client: Client, model: type[Job] | type[Company]
) -> None:
    job = cast(Job, JobFactory())  # no applications: the admin itself refuses, not the database
    row = job if model is Job else job.company
    admin_path = f"admin:{model._meta.app_label}_{model._meta.model_name}"

    delete_page = staff_client.get(reverse(f"{admin_path}_delete", args=[row.pk]))
    staff_client.post(
        reverse(f"{admin_path}_changelist"),
        {"action": "delete_selected", "_selected_action": [str(row.pk)], "post": "yes"},
    )

    assert model._default_manager.filter(pk=row.pk).exists()
    assert delete_page.status_code == 403
