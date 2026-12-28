from typing import cast

import pytest
from django.db.models import QuerySet
from django.http import Http404
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from apps.accounts.models import User
from apps.core.views import ScopedObjectView
from apps.jobs.access import jobs_visible_to
from apps.jobs.models import Job
from apps.jobs.tests.factories import JobFactory

pytestmark = pytest.mark.django_db


class VisibleJobView(ScopedObjectView[Job]):
    def scope(self, user: User) -> QuerySet[Job]:
        return jobs_visible_to(user)


class UnscopedView(ScopedObjectView[Job]):
    pass


def opened(view: ScopedObjectView[Job], user: User, job: Job) -> ScopedObjectView[Job]:
    """`view` as `dispatch` leaves it for a request by `user` on `job`."""
    request = Request(APIRequestFactory().get("/"))
    request.user = user
    view.setup(request, pk=job.pk)
    return view


def test_scoped_object_returns_a_row_in_scope(job: Job, company_ta: User) -> None:
    assert opened(VisibleJobView(), company_ta, job).scoped_object() == job


def test_scoped_object_outside_scope_is_404(company_ta: User) -> None:
    other_companys = cast(Job, JobFactory())
    with pytest.raises(Http404):
        opened(VisibleJobView(), company_ta, other_companys).scoped_object()


def test_view_without_scope_raises_not_implemented(job: Job, company_ta: User) -> None:
    with pytest.raises(NotImplementedError):
        opened(UnscopedView(), company_ta, job).scoped_object()
