from django.urls import path

from apps.hiring.api import (
    ApplicationDetailView,
    ApprovalDecisionView,
    ApprovalRequestCreateView,
    ApproversView,
    ArchiveView,
    DuplicateReviewView,
    HireView,
    InterviewCreateView,
    MoveForwardView,
    OfferView,
    RevertView,
)
from apps.hiring.cv_api import CvInlineView, CvTextView
from apps.hiring.discussion_api import DiscussionView
from apps.hiring.notes_api import FeedbackListView, InterviewFeedbackView, NoteDetailView, NotesView
from apps.hiring.placement_api import (
    CompanyPlacementListView,
    PlacementDetailView,
    PlacementReportView,
    RecruiterPlacementListView,
)
from apps.hiring.queue_api import (
    CompanyQueueView,
    JobPipelineView,
    ReviewQueueCountView,
    ReviewQueueView,
    WaitingApprovalsView,
)

urlpatterns = [
    path("applications/review-queue", ReviewQueueView.as_view(), name="application-review-queue"),
    path(
        "applications/review-queue/count",
        ReviewQueueCountView.as_view(),
        name="application-review-queue-count",
    ),
    path("company/queue", CompanyQueueView.as_view(), name="company-queue"),
    path("applications/<uuid:pk>", ApplicationDetailView.as_view(), name="application-detail"),
    path(
        "applications/<uuid:pk>/move-forward",
        MoveForwardView.as_view(),
        name="application-move-forward",
    ),
    path(
        "applications/<uuid:pk>/interviews",
        InterviewCreateView.as_view(),
        name="application-interviews",
    ),
    path("applications/<uuid:pk>/offer", OfferView.as_view(), name="application-offer"),
    path("applications/<uuid:pk>/hire", HireView.as_view(), name="application-hire"),
    path("applications/<uuid:pk>/archive", ArchiveView.as_view(), name="application-archive"),
    path(
        "applications/<uuid:pk>/duplicate-review",
        DuplicateReviewView.as_view(),
        name="application-duplicate-review",
    ),
    path("applications/<uuid:pk>/revert", RevertView.as_view(), name="application-revert"),
    path("applications/<uuid:pk>/approvers", ApproversView.as_view(), name="application-approvers"),
    path(
        "applications/<uuid:pk>/approval-requests",
        ApprovalRequestCreateView.as_view(),
        name="application-approval-requests",
    ),
    path(
        "approval-requests/waiting",
        WaitingApprovalsView.as_view(),
        name="approval-requests-waiting",
    ),
    path(
        "approval-requests/<uuid:pk>/decision",
        ApprovalDecisionView.as_view(),
        name="approval-request-decision",
    ),
    path("applications/<uuid:pk>/notes", NotesView.as_view(), name="application-notes"),
    path("notes/<uuid:pk>", NoteDetailView.as_view(), name="note-detail"),
    path(
        "applications/<uuid:pk>/feedback", FeedbackListView.as_view(), name="application-feedback"
    ),
    path(
        "interviews/<uuid:pk>/feedback", InterviewFeedbackView.as_view(), name="interview-feedback"
    ),
    path("applications/<uuid:pk>/messages", DiscussionView.as_view(), name="application-messages"),
    path("applications/<uuid:pk>/cv/inline", CvInlineView.as_view(), name="application-cv-inline"),
    path("applications/<uuid:pk>/cv/text", CvTextView.as_view(), name="application-cv-text"),
    path("jobs/<uuid:pk>/pipeline", JobPipelineView.as_view(), name="job-pipeline"),
    path("company/placements", CompanyPlacementListView.as_view(), name="company-placements"),
    path("placements/<uuid:pk>", PlacementDetailView.as_view(), name="placement-detail"),
    path("placements/<uuid:pk>/report", PlacementReportView.as_view(), name="placement-report"),
    path(
        "recruiters/me/placements",
        RecruiterPlacementListView.as_view(),
        name="recruiter-placements",
    ),
]
