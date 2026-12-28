from django.urls import path

from apps.recruiters.api import (
    RecruiterCompanyView,
    RecruiterJobCountsView,
    RecruiterJobDetailView,
    RecruiterJobsListView,
    RecruiterMeView,
    RecruiterOverviewView,
    RecruiterVaultView,
)

urlpatterns = [
    path("recruiters/me/jobs", RecruiterJobsListView.as_view(), name="recruiter-jobs"),
    path(
        "recruiters/me/jobs/counts", RecruiterJobCountsView.as_view(), name="recruiter-job-counts"
    ),
    path(
        "recruiters/me/jobs/<uuid:pk>",
        RecruiterJobDetailView.as_view(),
        name="recruiter-job-detail",
    ),
    path(
        "recruiters/me/companies/<uuid:pk>",
        RecruiterCompanyView.as_view(),
        name="recruiter-company",
    ),
    path("recruiters/me/overview", RecruiterOverviewView.as_view(), name="recruiter-overview"),
    path("recruiters/me/vault", RecruiterVaultView.as_view(), name="recruiter-vault"),
    path("recruiters/me", RecruiterMeView.as_view(), name="recruiter-me"),
]
