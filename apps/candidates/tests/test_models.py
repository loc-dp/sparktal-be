import pytest
from django.db import IntegrityError

from apps.candidates.models import Application, Stage
from apps.candidates.stages import InvalidTransition
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory
from apps.companies.models import Company
from apps.jobs.tests.factories import JobFactory

pytestmark = pytest.mark.django_db


def test_application_carries_a_cv_file(company: Company) -> None:
    application = ApplicationFactory(job=JobFactory(company=company))

    assert application.cv_filename
    with application.cv_file.open("rb") as handle:
        assert handle.read(5) == b"%PDF-"


def test_a_candidate_applies_to_a_job_once(company: Company) -> None:
    job = JobFactory(company=company)
    candidate = CandidateFactory()
    ApplicationFactory(job=job, candidate=candidate)

    with pytest.raises(IntegrityError):
        ApplicationFactory(job=job, candidate=candidate)


def test_changing_the_stage_stamps_stage_changed_at(company: Company) -> None:
    application = ApplicationFactory(job=JobFactory(company=company), stage=Stage.NEW)
    before = application.stage_changed_at

    application.move_to(Stage.SCREEN)

    application.refresh_from_db()
    assert application.stage == Stage.SCREEN
    assert application.stage_changed_at > before
    assert application.history.count() == 2


def test_rejecting_stores_the_reason(company: Company) -> None:
    application = ApplicationFactory(job=JobFactory(company=company))

    application.reject("Not enough Go experience")

    application.refresh_from_db()
    assert application.stage == Stage.REJECTED
    assert application.rejected_reason == "Not enough Go experience"


def test_move_to_refuses_an_impossible_move(company: Company) -> None:
    application = ApplicationFactory(job=JobFactory(company=company), stage=Stage.NEW)
    before = Application.objects.filter(pk=application.pk).values().get()

    with pytest.raises(InvalidTransition):
        application.move_to(Stage.OFFER)

    assert application.stage == Stage.NEW
    assert Application.objects.filter(pk=application.pk).values().get() == before
    assert application.history.count() == 1


def test_reject_refuses_a_hired_candidate(company: Company) -> None:
    application = ApplicationFactory(job=JobFactory(company=company), stage=Stage.ONBOARDED)
    before = Application.objects.filter(pk=application.pk).values().get()

    with pytest.raises(InvalidTransition):
        application.reject("Too late")

    assert (application.stage, application.rejected_reason) == (Stage.ONBOARDED, "")
    assert Application.objects.filter(pk=application.pk).values().get() == before
    assert application.history.count() == 1


def test_restore_stage_undoes_a_reject(company: Company) -> None:
    application = ApplicationFactory(job=JobFactory(company=company), stage=Stage.SCREEN)
    application.reject("Not a fit")
    rejected_at = application.stage_changed_at

    application.restore_stage("screen", rejected_reason="")

    application.refresh_from_db()
    assert (application.stage, application.rejected_reason) == (Stage.SCREEN, "")
    assert application.stage_changed_at > rejected_at
