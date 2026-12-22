"""What a company does with one application: interview rounds, feedback, notes, approvals."""

import uuid

from django.db import models
from django.db.models import F, Q

from apps.accounts.models import User
from apps.candidates.models import Application, RejectReason, Stage

LOCATION_MAX_LENGTH = 500
NOTE_MAX_LENGTH = 4000
REASON_MAX_LENGTH = 1000


class InterviewFormat(models.TextChoices):
    IN_PERSON = "in_person", "In person"
    ONLINE = "online", "Online"


class Verdict(models.TextChoices):
    STRONG_YES = "strong_yes", "Strong yes"
    YES = "yes", "Yes"
    NO = "no", "No"
    STRONG_NO = "strong_no", "Strong no"


class ApprovalStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    APPROVED = "approved", "Approved"
    DECLINED = "declined", "Declined"
    CANCELLED = "cancelled", "Cancelled"


class Interview(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.ForeignKey(
        Application, on_delete=models.CASCADE, related_name="interviews"
    )
    round = models.PositiveSmallIntegerField()
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    format = models.CharField(max_length=16, choices=InterviewFormat.choices)
    # A street address for in-person rounds, a meeting link for online ones.
    location = models.CharField(max_length=LOCATION_MAX_LENGTH, blank=True)
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("round",)
        indexes = (models.Index(fields=("application", "starts_at"), name="hiring_iv_app_starts"),)
        constraints = (
            models.UniqueConstraint(fields=("application", "round"), name="hiring_interview_round"),
            models.CheckConstraint(
                condition=Q(ends_at__gt=F("starts_at")), name="hiring_interview_ends_after_start"
            ),
            models.CheckConstraint(condition=Q(round__gte=1), name="hiring_interview_round_from_1"),
        )

    def __str__(self) -> str:
        return f"Round {self.round} · {self.application_id}"


class Feedback(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    interview = models.ForeignKey(Interview, on_delete=models.CASCADE, related_name="feedback")
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name="+")
    verdict = models.CharField(max_length=16, choices=Verdict.choices)
    body = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("created_at",)
        constraints = (
            models.UniqueConstraint(
                fields=("interview", "author"), name="hiring_feedback_one_per_author"
            ),
        )

    def __str__(self) -> str:
        return f"{self.verdict} · round {self.interview.round}"


class CandidateNote(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.ForeignKey(
        Application, on_delete=models.CASCADE, related_name="company_notes"
    )
    author = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    body = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-id")

    def __str__(self) -> str:
        return self.body[:40]


class ApprovalRequest(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.ForeignKey(
        Application, on_delete=models.CASCADE, related_name="approval_requests"
    )
    requested_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    approver = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="approval_requests_to_decide"
    )
    # The stage the application was in when someone asked; approving moves it one step on.
    stage = models.CharField(max_length=16, choices=Stage.choices)
    status = models.CharField(
        max_length=16, choices=ApprovalStatus.choices, default=ApprovalStatus.PENDING
    )
    note = models.TextField(blank=True)
    decision_note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = (
            models.Index(
                fields=("approver", "created_at"),
                condition=Q(status="pending"),
                name="hiring_appr_pending_approver",
            ),
        )
        constraints = (
            models.UniqueConstraint(
                fields=("application",),
                condition=Q(status="pending"),
                name="hiring_one_pending_approval",
            ),
        )

    def __str__(self) -> str:
        return f"{self.status} · {self.application_id}"


class PlacementOutcome(models.TextChoices):
    NO_SHOW = "no_show", "No-show"
    LEFT = "left", "Left during guarantee"


class LeaveReason(models.TextChoices):
    """Why a hire left during the guarantee (ruling P17)."""

    RESIGNED = "resigned", "Resigned"
    LET_GO = "let_go", "Let go by the company"
    PERFORMANCE = "performance", "Did not meet the job requirements"
    OTHER = "other", "Other"


class Placement(models.Model):
    """What happens after a hire: the start date, the guarantee clock and the payout."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.OneToOneField(
        Application, on_delete=models.CASCADE, related_name="placement"
    )
    start_date = models.DateField()
    # Copied from the job at hire time, so later edits to the job never move a running clock.
    guarantee_days = models.PositiveSmallIntegerField()

    outcome = models.CharField(max_length=8, choices=PlacementOutcome.choices, blank=True)
    ended_on = models.DateField(null=True, blank=True)
    outcome_note = models.TextField(blank=True)
    # Set only when the outcome is a leave.
    leave_reason = models.CharField(max_length=16, choices=LeaveReason.choices, blank=True)
    reported_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    reported_at = models.DateTimeField(null=True, blank=True)

    paid_amount = models.DecimalField(max_digits=15, decimal_places=0, null=True, blank=True)
    paid_at = models.DateField(null=True, blank=True)
    payout_note = models.TextField(blank=True)
    paid_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = (
            models.Index(fields=("outcome", "start_date"), name="hiring_place_outcome_start"),
            models.Index(
                fields=("paid_at",),
                condition=Q(outcome=""),
                name="hiring_place_active_paid",
            ),
        )

    def __str__(self) -> str:
        return f"{self.start_date} · {self.application_id}"


class StageActionKind(models.TextChoices):
    """The workflow commands (`workflow.Action`) plus the approver's decision."""

    MOVE_FORWARD = "move_forward", "Move forward"
    SET_INTERVIEW = "set_interview", "Set interview"
    NEXT_INTERVIEW = "next_interview", "Next interview"
    REQUEST_APPROVAL = "request_approval", "Request approval"
    OFFER = "offer", "Offer"
    HIRE = "hire", "Mark hired"
    ARCHIVE = "archive", "Archive"
    DECIDE_APPROVAL = "decide_approval", "Decide approval"


class StageAction(models.Model):
    """One stage command as it ran: who, what the application looked like before, and where it
    went. The `from_*` fields are what a revert writes back (ruling P3)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.ForeignKey(Application, on_delete=models.CASCADE, related_name="actions")
    actor = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    kind = models.CharField(max_length=24, choices=StageActionKind.choices)
    from_stage = models.CharField(max_length=16, choices=Stage.choices)
    to_stage = models.CharField(max_length=16, choices=Stage.choices)
    from_rejected_reason = models.TextField(blank=True)
    from_rejected_reason_code = models.CharField(  # noqa: DJ001  (null = no code, as on Application)
        max_length=16, choices=RejectReason.choices, null=True, blank=True
    )
    from_offer_expires_on = models.DateField(null=True, blank=True)
    # The application's `stage_changed_at` right after the command: a revert needs it unchanged.
    to_stage_changed_at = models.DateTimeField()
    revertible = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    reverted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("created_at",)

    def __str__(self) -> str:
        return f"{self.kind} · {self.from_stage} → {self.to_stage} · {self.application_id}"
