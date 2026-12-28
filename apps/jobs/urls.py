from django.urls import path

from apps.jobs.api import (
    JobCloseView,
    JobCountsView,
    JobDetailView,
    JobListCreateView,
    JobOverviewView,
    JobPostView,
    JobReopenView,
    JobSubmitView,
    JobWithdrawView,
    PublicJobView,
)
from apps.jobs.change_api import (
    ChangeRequestApproveView,
    ChangeRequestRejectView,
    ChangeRequestWithdrawView,
    CompanyChangeRequestListView,
    JobChangeRequestListCreateView,
)
from apps.jobs.comment_api import JobCommentDetailView, JobCommentHideView, JobCommentListCreateView
from apps.jobs.jd_api import JdParseAvailabilityView, JdParseCreateView, JdParseDetailView
from apps.jobs.marketplace_api import (
    MarketplaceJobDetailView,
    MarketplaceJobListView,
    MarketplaceJoinView,
    MarketplaceLeaveView,
)

urlpatterns = [
    path("jobs", JobListCreateView.as_view(), name="jobs"),
    path("jobs/counts", JobCountsView.as_view(), name="job-counts"),
    path("jd-parses", JdParseCreateView.as_view(), name="jd-parses"),
    path(
        "jd-parses/availability",
        JdParseAvailabilityView.as_view(),
        name="jd-parse-availability",
    ),
    path("jd-parses/<uuid:pk>", JdParseDetailView.as_view(), name="jd-parse-detail"),
    path("jobs/<uuid:pk>", JobDetailView.as_view(), name="job-detail"),
    path("jobs/<uuid:pk>/submit", JobSubmitView.as_view(), name="job-submit"),
    path("jobs/<uuid:pk>/withdraw", JobWithdrawView.as_view(), name="job-withdraw"),
    path("jobs/<uuid:pk>/post", JobPostView.as_view(), name="job-post"),
    path("jobs/<uuid:pk>/close", JobCloseView.as_view(), name="job-close"),
    path("jobs/<uuid:pk>/reopen", JobReopenView.as_view(), name="job-reopen"),
    path(
        "jobs/<uuid:pk>/change-requests",
        JobChangeRequestListCreateView.as_view(),
        name="job-change-requests",
    ),
    path(
        "company/change-requests",
        CompanyChangeRequestListView.as_view(),
        name="company-change-requests",
    ),
    path(
        "change-requests/<uuid:pk>/approve",
        ChangeRequestApproveView.as_view(),
        name="change-request-approve",
    ),
    path(
        "change-requests/<uuid:pk>/reject",
        ChangeRequestRejectView.as_view(),
        name="change-request-reject",
    ),
    path(
        "change-requests/<uuid:pk>/withdraw",
        ChangeRequestWithdrawView.as_view(),
        name="change-request-withdraw",
    ),
    path("jobs/<uuid:pk>/comments", JobCommentListCreateView.as_view(), name="job-comments"),
    path("job-comments/<uuid:pk>", JobCommentDetailView.as_view(), name="job-comment-detail"),
    path("job-comments/<uuid:pk>/hide", JobCommentHideView.as_view(), name="job-comment-hide"),
    path("jobs/<uuid:pk>/overview", JobOverviewView.as_view(), name="job-overview"),
    path("public/jobs/<str:share_token>", PublicJobView.as_view(), name="public-job"),
    path("marketplace/jobs", MarketplaceJobListView.as_view(), name="marketplace-jobs"),
    path(
        "marketplace/jobs/<uuid:pk>",
        MarketplaceJobDetailView.as_view(),
        name="marketplace-job-detail",
    ),
    path(
        "marketplace/jobs/<uuid:pk>/join",
        MarketplaceJoinView.as_view(),
        name="marketplace-job-join",
    ),
    path(
        "marketplace/jobs/<uuid:pk>/leave",
        MarketplaceLeaveView.as_view(),
        name="marketplace-job-leave",
    ),
]
