"""Every emitter keeps `kinds.AUDIENCE`: each row it writes goes to a user of an allowed side."""

from collections.abc import Callable
from typing import Any, cast

import pytest
from rest_framework.test import APIClient

from apps.accounts.models import User, UserKind
from apps.accounts.tests.factories import UserFactory
from apps.candidates.models import Application, Stage
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory
from apps.chat.tests.factories import ChannelFactory
from apps.jobs.comments import add_comment
from apps.jobs.models import Job
from apps.notifications import emitters
from apps.notifications.kinds import AUDIENCE, NotificationKind, Side
from apps.notifications.models import Notification
from apps.notifications.tasks import scan_guarantee_ending, scan_offer_expiring
from apps.notifications.tests.test_scans import ending_in, in_days, offer
from apps.recruiters.models import RecruiterProfile

pytestmark = pytest.mark.django_db

SIDE_OF_KIND: dict[str, Side] = {
    UserKind.COMPANY: "company",
    UserKind.RECRUITER: "recruiter",
    UserKind.STAFF: "staff",
}

# What the emitters of Plan 02 write; the others come with Plans 03 and 04.
EMITTED = {
    NotificationKind.NEW_CV,
    NotificationKind.DUPLICATE,
    NotificationKind.DUPLICATE_REVIEW,
    NotificationKind.QUESTION,
    NotificationKind.ANSWER,
    NotificationKind.NEW_MESSAGE,
    NotificationKind.MENTION,
    NotificationKind.STAGE_CHANGED,
    NotificationKind.OFFER_EXPIRING,
    NotificationKind.GUARANTEE_ENDING,
}


def test_every_emitted_row_goes_to_an_allowed_side(
    joined_job: Job,
    recruiter_profile: RecruiterProfile,
    company_ta: User,
    company_admin: User,
    client_for: Callable[[User], APIClient],
    django_capture_on_commit_callbacks: Any,
) -> None:
    UserFactory(kind=UserKind.STAFF, is_staff=True)
    application = cast(
        Application,
        ApplicationFactory(
            job=joined_job,
            candidate=CandidateFactory(owner=recruiter_profile),
            recruiter=recruiter_profile,
            stage=Stage.NEW,
        ),
    )
    thread = ChannelFactory(job=joined_job, recruiter=recruiter_profile, application=application)
    ta_client = client_for(company_ta)

    with django_capture_on_commit_callbacks(execute=True):
        emitters.emit_new_cv(application)
        emitters.emit_duplicate(application)
        emitters.emit_duplicate_review(application)
        question = add_comment(joined_job, recruiter_profile.user, "Is remote allowed?")
        add_comment(joined_job, company_ta, "Two days a week.", parent=question)
        assert (
            ta_client.post(f"/api/v1/applications/{application.pk}/move-forward").status_code == 200
        )
        ta_client.post(
            f"/api/v1/chat/channels/{thread.pk}/messages",
            {"body": "Hello @admin", "mentions": [str(company_admin.pk)]},
            format="multipart",
        )
        client_for(recruiter_profile.user).post(
            f"/api/v1/chat/channels/{thread.pk}/messages", {"body": "Reply"}, format="multipart"
        )
        client_for(UserFactory(kind=UserKind.STAFF, is_staff=True)).post(
            f"/api/v1/chat/channels/{thread.pk}/messages", {"body": "Ops"}, format="multipart"
        )
        offer(joined_job, recruiter_profile, in_days(1))
        ending_in(5, recruiter_profile, joined_job)
        scan_offer_expiring()
        scan_guarantee_ending()

    rows = list(Notification.objects.select_related("user"))
    assert {row.kind for row in rows} == EMITTED
    for row in rows:
        side = SIDE_OF_KIND[row.user.kind]
        assert side in AUDIENCE[row.kind], f"{row.kind} was sent to a {side} user"
