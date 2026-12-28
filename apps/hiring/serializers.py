"""Payloads for the candidate detail screen."""

from collections.abc import Mapping
from datetime import date, timedelta
from typing import Any, cast
from uuid import UUID

from django.utils import timezone
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.accounts.models import User
from apps.candidates.models import Application, Candidate, RejectReason, Stage
from apps.candidates.serializers import (
    ApplicationRecruiterSerializer,
    DuplicateOwnerSerializer,
    RecruiterSubmissionDetailSerializer,
    duplicate_owner_of,
)
from apps.chat.models import BODY_MAX_LENGTH
from apps.chat.serializers import mentions_field, sanitise_body
from apps.companies.models import CompanyRole, Location
from apps.core.errors import coded
from apps.hiring.cv import CvKind, cv_kind
from apps.hiring.duplicates import owned_until
from apps.hiring.history import StageEntryKind, stage_history
from apps.hiring.models import (
    LOCATION_MAX_LENGTH,
    NOTE_MAX_LENGTH,
    REASON_MAX_LENGTH,
    ApprovalRequest,
    CandidateNote,
    Feedback,
    Interview,
    InterviewFormat,
    LeaveReason,
    Placement,
    PlacementOutcome,
    Verdict,
)
from apps.hiring.placements import (
    OUTCOME_NOTE_MAX_LENGTH,
    PayoutStatus,
    PlacementState,
    PlacementStatus,
    placement_state,
)
from apps.hiring.queues import QUEUE_GROUPS, QUEUE_KINDS, requester_name
from apps.hiring.workflow import Action, available_actions, last_decline, pending_approval
from apps.jobs.access import can_view_job
from apps.jobs.bounty import CommissionEstimateField, CommissionIsExactField
from apps.jobs.models import JobStatus


class DetailJobSerializer(serializers.Serializer[object]):
    id = serializers.UUIDField(read_only=True)
    title = serializers.CharField(read_only=True)


class CandidateFactsSerializer(serializers.ModelSerializer[Candidate]):
    """What the CV says about the person; never how to reach them."""

    # Declared: DRF drops `allow_blank` from a read-only model field, and "" is stored.
    location = serializers.ChoiceField(choices=Location.choices, allow_blank=True, read_only=True)

    class Meta:
        model = Candidate
        fields: tuple[str, ...] = (
            "full_name",
            "current_title",
            "location",
            "languages",
            "skills",
            "years_experience",
            "current_salary",
            "expected_salary",
        )
        read_only_fields: tuple[str, ...] = fields


class InterviewSerializer(serializers.ModelSerializer[Interview]):
    class Meta:
        model = Interview
        fields = ("id", "round", "starts_at", "ends_at", "format", "location")
        read_only_fields = fields


class PersonSerializer(serializers.Serializer[User]):
    id = serializers.UUIDField(read_only=True)
    full_name = serializers.CharField(read_only=True)


class PendingApprovalSerializer(serializers.ModelSerializer[ApprovalRequest]):
    approver = PersonSerializer(read_only=True)
    requested_by_name = serializers.SerializerMethodField()
    can_decide = serializers.SerializerMethodField()

    class Meta:
        model = ApprovalRequest
        fields = (
            "id",
            "approver",
            "requested_by_name",
            "stage",
            "note",
            "created_at",
            "can_decide",
        )
        read_only_fields = fields

    def get_requested_by_name(self, approval: ApprovalRequest) -> str:
        return requester_name(approval)

    def get_can_decide(self, approval: ApprovalRequest) -> bool:
        return bool(approval.approver_id == self.context["request"].user.pk)


class DeclineSerializer(serializers.ModelSerializer[ApprovalRequest]):
    approver_name = serializers.CharField(source="approver.full_name", read_only=True)
    reason = serializers.CharField(source="decision_note", read_only=True)

    class Meta:
        model = ApprovalRequest
        fields = ("id", "approver_name", "reason", "decided_at")
        read_only_fields = fields


class StageEntrySerializer(serializers.Serializer[object]):
    stage = serializers.ChoiceField(choices=Stage.choices, read_only=True)
    at = serializers.DateTimeField(read_only=True)
    by = serializers.CharField(read_only=True, allow_null=True)
    kind = serializers.ChoiceField(choices=StageEntryKind.choices, read_only=True)


def cv_kind_of(application: Application) -> str:
    return str(cv_kind(application.cv_filename))


def history_of(application: Application) -> Any:
    return StageEntrySerializer(stage_history(application), many=True).data


class PlacementJobSerializer(serializers.Serializer[object]):
    id = serializers.UUIDField(read_only=True)
    title = serializers.CharField(read_only=True)
    status = serializers.ChoiceField(choices=JobStatus.choices, read_only=True)


class CompanyPlacementSerializer(serializers.ModelSerializer[Placement]):
    """A hire as the company reads it: the dates and the outcome, never what the recruiter earns."""

    application_id = serializers.UUIDField(read_only=True)
    candidate_name = serializers.CharField(source="application.candidate.full_name", read_only=True)
    job = PlacementJobSerializer(source="application.job", read_only=True)
    recruiter_nickname = serializers.CharField(
        source="application.recruiter.nickname", read_only=True
    )
    guarantee_ends_on = serializers.SerializerMethodField()
    days_left = serializers.SerializerMethodField()
    status = serializers.SerializerMethodField()
    outcome = serializers.ChoiceField(
        choices=PlacementOutcome.choices, allow_blank=True, read_only=True
    )
    leave_reason = serializers.ChoiceField(
        choices=LeaveReason.choices, allow_blank=True, read_only=True
    )
    can_change_start_date = serializers.SerializerMethodField()
    can_report_no_show = serializers.SerializerMethodField()
    can_report_left = serializers.SerializerMethodField()

    class Meta:
        model = Placement
        fields: tuple[str, ...] = (
            "id",
            "application_id",
            "candidate_name",
            "job",
            "recruiter_nickname",
            "start_date",
            "guarantee_days",
            "guarantee_ends_on",
            "days_left",
            "status",
            "outcome",
            "leave_reason",
            "ended_on",
            "outcome_note",
            "can_change_start_date",
            "can_report_no_show",
            "can_report_left",
        )
        read_only_fields: tuple[str, ...] = fields

    def today(self) -> date:
        return cast(date, self.context.get("today") or timezone.localdate())

    def state(self, placement: Placement) -> PlacementState:
        # One serializer reads a whole list, so each row's clock is worked out once.
        cache: dict[Any, PlacementState] = self.__dict__.setdefault("_states", {})
        if placement.pk not in cache:
            cache[placement.pk] = placement_state(placement, self.today())
        return cache[placement.pk]

    def get_guarantee_ends_on(self, placement: Placement) -> date:
        return self.state(placement).guarantee_ends_on

    def get_days_left(self, placement: Placement) -> int:
        return self.state(placement).days_left

    @extend_schema_field(serializers.ChoiceField(choices=PlacementStatus.choices))
    def get_status(self, placement: Placement) -> str:
        return str(self.state(placement).status)

    def get_can_change_start_date(self, placement: Placement) -> bool:
        return self.state(placement).status == PlacementStatus.STARTING

    def get_can_report_no_show(self, placement: Placement) -> bool:
        return not placement.outcome and self.today() <= placement.start_date

    def get_can_report_left(self, placement: Placement) -> bool:
        return self.state(placement).status == PlacementStatus.IN_GUARANTEE


class RecruiterPlacementSerializer(CompanyPlacementSerializer):
    """The same hire as the recruiter who made it reads it: with the commission and the payout."""

    company_name = serializers.CharField(source="application.job.company.name", read_only=True)
    commission_estimate = CommissionEstimateField(source="application.job")
    commission_is_exact = CommissionIsExactField(source="application.job")
    payout_status = serializers.SerializerMethodField()
    paid_amount = serializers.DecimalField(
        max_digits=15, decimal_places=0, read_only=True, allow_null=True
    )

    class Meta(CompanyPlacementSerializer.Meta):
        fields = (
            *CompanyPlacementSerializer.Meta.fields,
            "company_name",
            "commission_estimate",
            "commission_is_exact",
            "payout_status",
            "paid_amount",
            "paid_at",
        )
        read_only_fields = fields

    @extend_schema_field(serializers.ChoiceField(choices=PayoutStatus.choices))
    def get_payout_status(self, placement: Placement) -> str:
        return str(self.state(placement).payout_status)


def placement_block(
    serializer: type[CompanyPlacementSerializer],
    application: Application,
    context: Mapping[str, Any],
) -> Any:
    """`application`'s placement through `serializer`, or None for a hire not made yet."""
    placement = getattr(application, "placement", None)
    if placement is None:
        return None
    # The application is already in hand: no query to find it again.
    placement.application = application
    return serializer(placement, context=context).data


class PlacementStartDateSerializer(serializers.Serializer[object]):
    start_date = serializers.DateField()


NEEDS_LEFT_DATE = coded("Say the last day they worked.", "left_date_required")
NEEDS_LEFT_REASON = coded("Say why they left.", "left_reason_required")
NEEDS_LEFT_NOTE = coded("Say what happened.", "left_note_required")


class PlacementReportSerializer(serializers.Serializer[object]):
    outcome = serializers.ChoiceField(choices=PlacementOutcome.choices)
    leave_reason = serializers.ChoiceField(choices=LeaveReason.choices, required=False)
    ended_on = serializers.DateField(required=False, allow_null=True, default=None)
    note = serializers.CharField(
        max_length=OUTCOME_NOTE_MAX_LENGTH, allow_blank=True, required=False, default=""
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs["outcome"] == PlacementOutcome.LEFT:
            errors: dict[str, list[str]] = {}
            if attrs["ended_on"] is None:
                errors["ended_on"] = [NEEDS_LEFT_DATE]
            reason = attrs.get("leave_reason")
            if reason is None:
                errors["leave_reason"] = [NEEDS_LEFT_REASON]
            elif reason == LeaveReason.OTHER and not attrs["note"].strip():
                errors["note"] = [NEEDS_LEFT_NOTE]
            if errors:
                raise serializers.ValidationError(errors)
        return attrs


class RecruiterPlacementSummarySerializer(serializers.Serializer[object]):
    paid_total = serializers.IntegerField(read_only=True)
    due_count = serializers.IntegerField(read_only=True)
    in_guarantee_count = serializers.IntegerField(read_only=True)
    starting_count = serializers.IntegerField(read_only=True)


class RecruiterPlacementListSerializer(serializers.Serializer[object]):
    summary = RecruiterPlacementSummarySerializer(read_only=True)
    results = RecruiterPlacementSerializer(many=True, read_only=True)


class ApplicationDetailSerializer(serializers.ModelSerializer[Application]):
    job = DetailJobSerializer(read_only=True)
    candidate = CandidateFactsSerializer(read_only=True)
    recruiter = ApplicationRecruiterSerializer(read_only=True)
    first_submitted_at = serializers.SerializerMethodField()
    duplicate_owner = serializers.SerializerMethodField()
    owned_until = serializers.SerializerMethodField()
    cv_kind = serializers.SerializerMethodField()
    interviews = InterviewSerializer(many=True, read_only=True)
    pending_approval = serializers.SerializerMethodField()
    last_decline = serializers.SerializerMethodField()
    history = serializers.SerializerMethodField()
    actions = serializers.SerializerMethodField()
    placement = serializers.SerializerMethodField()
    action_id = serializers.SerializerMethodField()

    class Meta:
        model = Application
        fields = (
            "id",
            "job",
            "candidate",
            "recruiter",
            "stage",
            "submitted_at",
            "stage_changed_at",
            "rejected_reason",
            "rejected_reason_code",
            "offer_expires_on",
            "is_duplicate",
            "first_submitted_at",
            "duplicate_owner",
            "owned_until",
            "duplicate_review_requested_at",
            "cv_filename",
            "cv_kind",
            "reason_for_leaving",
            "motivation",
            "other_notes",
            "consultant_note",
            "interviews",
            "pending_approval",
            "last_decline",
            "history",
            "actions",
            "placement",
            "action_id",
        )
        read_only_fields = fields

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_first_submitted_at(self, application: Application) -> str | None:
        """The date of the first submission, for the job's own team. Spec decision 17 still holds
        here: a first submission on a job the viewer can't see gives null. It no longer hides the
        owner: `duplicate_owner` names the agency and carries `owned_until` and
        `first_submitted_at` to every company viewer (ruling R3: P16 overrides decision 17 for
        the company), with only the owner's `stage` held back."""
        first = application.duplicate_of
        viewer = self.context["request"].user
        if first is None or not can_view_job(viewer, first.job):
            return None
        stamp: str = serializers.DateTimeField().to_representation(first.submitted_at)
        return stamp

    @extend_schema_field(DuplicateOwnerSerializer(allow_null=True))
    def get_duplicate_owner(self, application: Application) -> Any:
        """The company side sees the owning agency and its dates, wherever the first submission
        sits (ruling R3: P16 overrides spec decision 17). Recruiter payloads never carry it."""
        return duplicate_owner_of(application, self.context)

    @extend_schema_field(serializers.DateField(allow_null=True))
    def get_owned_until(self, application: Application) -> str | None:
        """When this agency's hold on the candidate ends (null for a duplicate). Company side
        only: the recruiter's submission detail is another serializer and never has it."""
        ends = owned_until(application)
        return None if ends is None else ends.isoformat()

    @extend_schema_field(serializers.ChoiceField(choices=CvKind.choices))
    def get_cv_kind(self, application: Application) -> str:
        return cv_kind_of(application)

    def _pending_approval(self, application: Application) -> ApprovalRequest | None:
        cache: dict[UUID, ApprovalRequest | None] = self.__dict__.setdefault(
            "_pending_approval_cache", {}
        )
        if application.pk not in cache:
            cache[application.pk] = pending_approval(application)
        return cache[application.pk]

    @extend_schema_field(PendingApprovalSerializer(allow_null=True))
    def get_pending_approval(self, application: Application) -> Any:
        approval = self._pending_approval(application)
        if approval is None:
            return None
        return PendingApprovalSerializer(approval, context=self.context).data

    @extend_schema_field(DeclineSerializer(allow_null=True))
    def get_last_decline(self, application: Application) -> Any:
        decline = last_decline(application, pending=self._pending_approval(application))
        return None if decline is None else DeclineSerializer(decline).data

    @extend_schema_field(StageEntrySerializer(many=True))
    def get_history(self, application: Application) -> Any:
        return history_of(application)

    @extend_schema_field(
        serializers.ListField(child=serializers.ChoiceField(choices=Action.choices))
    )
    def get_actions(self, application: Application) -> list[str]:
        return [
            str(action)
            for action in available_actions(
                application, pending=self._pending_approval(application)
            )
        ]

    @extend_schema_field(CompanyPlacementSerializer(allow_null=True))
    def get_placement(self, application: Application) -> Any:
        return placement_block(CompanyPlacementSerializer, application, self.context)

    @extend_schema_field(serializers.UUIDField(allow_null=True))
    def get_action_id(self, application: Application) -> str | None:
        """The command this response answers, when it can be undone; null everywhere else."""
        action_id = self.context.get("action_id")
        return None if action_id is None else str(action_id)


class RevertSerializer(serializers.Serializer[object]):
    action_id = serializers.UUIDField()


ARCHIVE_NEEDS_REASON = coded("Say why you are archiving this candidate.", "archive_reason_required")
ENDS_BEFORE_START = coded("The interview must end after it starts.", "interview_time_order")


class ArchiveSerializer(serializers.Serializer[object]):
    reason_code = serializers.ChoiceField(choices=RejectReason.choices)
    reason = serializers.CharField(max_length=REASON_MAX_LENGTH, required=False, allow_blank=True)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        attrs["reason"] = attrs.get("reason", "").strip()
        if attrs["reason_code"] == RejectReason.OTHER and not attrs["reason"]:
            raise serializers.ValidationError({"reason": [ARCHIVE_NEEDS_REASON]})
        return attrs


OFFER_DEADLINE_MAX_DAYS = 60
OFFER_DEADLINE_PAST = coded("The offer deadline cannot be in the past.", "offer_deadline_past")
OFFER_DEADLINE_FAR = coded("The offer deadline must be within 60 days.", "offer_deadline_too_far")


class OfferSerializer(serializers.Serializer[object]):
    expires_on = serializers.DateField(required=False, allow_null=True)

    def validate_expires_on(self, value: date | None) -> date | None:
        if value is None:
            return None
        today = timezone.localdate()
        if value < today:
            raise serializers.ValidationError(OFFER_DEADLINE_PAST)
        if value > today + timedelta(days=OFFER_DEADLINE_MAX_DAYS):
            raise serializers.ValidationError(OFFER_DEADLINE_FAR)
        return value


class HireSerializer(serializers.Serializer[object]):
    start_date = serializers.DateField()


class InterviewCreateSerializer(serializers.Serializer[object]):
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField()
    format = serializers.ChoiceField(choices=InterviewFormat.choices)
    location = serializers.CharField(
        max_length=LOCATION_MAX_LENGTH, allow_blank=True, required=False, default=""
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs["ends_at"] <= attrs["starts_at"]:
            raise serializers.ValidationError({"ends_at": [ENDS_BEFORE_START]})
        return attrs


PICK_A_TEAMMATE = coded("Pick a teammate who can see this job.", "pick_teammate")
DECLINE_NEEDS_REASON = coded("Say why you are declining.", "decline_reason_required")
ONLY_APPROVER = "Only {name} can decide on this request."


class TeammateSerializer(serializers.Serializer[object]):
    id = serializers.UUIDField(read_only=True)
    full_name = serializers.CharField(read_only=True)
    role = serializers.ChoiceField(
        source="membership.role", choices=CompanyRole.choices, read_only=True
    )


class ApprovalCreateSerializer(serializers.Serializer[object]):
    approver_id = serializers.UUIDField()
    note = serializers.CharField(
        max_length=REASON_MAX_LENGTH, allow_blank=True, required=False, default=""
    )


class ApprovalDecisionSerializer(serializers.Serializer[object]):
    approve = serializers.BooleanField()
    note = serializers.CharField(
        max_length=REASON_MAX_LENGTH, allow_blank=True, required=False, default=""
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if not attrs["approve"] and not attrs["note"]:
            raise serializers.ValidationError({"note": [DECLINE_NEEDS_REASON]})
        return attrs


class WaitingApplicationSerializer(serializers.ModelSerializer[Application]):
    job = DetailJobSerializer(read_only=True)
    candidate_name = serializers.CharField(source="candidate.full_name", read_only=True)

    class Meta:
        model = Application
        fields = ("id", "job", "candidate_name", "stage")
        read_only_fields = fields


class WaitingApprovalSerializer(serializers.ModelSerializer[ApprovalRequest]):
    application = WaitingApplicationSerializer(read_only=True)
    requested_by_name = serializers.SerializerMethodField()

    class Meta:
        model = ApprovalRequest
        fields = ("id", "application", "requested_by_name", "note", "created_at")
        read_only_fields = fields

    def get_requested_by_name(self, approval: ApprovalRequest) -> str:
        return requester_name(approval)


EMPTY_NOTE = coded("Write something before you save the note.", "note_empty")
NOT_YOUR_NOTE = coded("You can only delete your own notes.", "not_your_note")


class CandidateNoteSerializer(serializers.ModelSerializer[CandidateNote]):
    author_name = serializers.SerializerMethodField()
    is_mine = serializers.SerializerMethodField()

    class Meta:
        model = CandidateNote
        fields = ("id", "body", "author_name", "is_mine", "created_at")
        read_only_fields = fields

    def get_author_name(self, note: CandidateNote) -> str:
        return note.author.full_name if note.author else "A former teammate"

    def get_is_mine(self, note: CandidateNote) -> bool:
        return bool(note.author_id == self.context["request"].user.pk)


class NoteCreateSerializer(serializers.Serializer[object]):
    body = serializers.CharField(
        max_length=NOTE_MAX_LENGTH,
        error_messages={"blank": EMPTY_NOTE, "required": EMPTY_NOTE},
    )


class FeedbackSerializer(serializers.ModelSerializer[Feedback]):
    interview_id = serializers.UUIDField(source="interview.id", read_only=True)
    round = serializers.IntegerField(source="interview.round", read_only=True)
    author_name = serializers.CharField(source="author.full_name", read_only=True)
    is_mine = serializers.SerializerMethodField()

    class Meta:
        model = Feedback
        fields = (
            "id",
            "interview_id",
            "round",
            "verdict",
            "body",
            "author_name",
            "is_mine",
            "updated_at",
        )
        read_only_fields = fields

    def get_is_mine(self, feedback: Feedback) -> bool:
        return bool(feedback.author_id == self.context["request"].user.pk)


class FeedbackWriteSerializer(serializers.Serializer[object]):
    verdict = serializers.ChoiceField(choices=Verdict.choices)
    body = serializers.CharField(
        max_length=NOTE_MAX_LENGTH, allow_blank=True, required=False, default=""
    )


EMPTY_DISCUSSION = coded("Type a message.", "discussion_empty")


class DiscussionMessageCreateSerializer(serializers.Serializer[object]):
    body = serializers.CharField(
        max_length=BODY_MAX_LENGTH,
        error_messages={"blank": EMPTY_DISCUSSION, "required": EMPTY_DISCUSSION},
    )
    mentions = mentions_field()
    client_id = serializers.CharField(
        max_length=64, required=False, write_only=True, allow_blank=True
    )

    def validate_body(self, value: str) -> str:
        cleaned = sanitise_body(value)
        if not cleaned:
            raise serializers.ValidationError(EMPTY_DISCUSSION)
        return cleaned


class CvTextSerializer(serializers.Serializer[object]):
    text = serializers.CharField(read_only=True, allow_blank=True)


class SubmissionCandidateFactsSerializer(CandidateFactsSerializer):
    class Meta(CandidateFactsSerializer.Meta):
        fields = ("id", *CandidateFactsSerializer.Meta.fields)
        read_only_fields = fields


class SubmissionDetailSerializer(RecruiterSubmissionDetailSerializer):
    """The recruiter's own submission: progress and the archive reason, never company notes,
    feedback or approvals."""

    # Widens the parent's id/name/title candidate to the full CV facts.
    candidate = SubmissionCandidateFactsSerializer(read_only=True)  # type: ignore[assignment]
    cv_kind = serializers.SerializerMethodField()
    interviews = InterviewSerializer(many=True, read_only=True)
    history = serializers.SerializerMethodField()
    placement = serializers.SerializerMethodField()

    class Meta(RecruiterSubmissionDetailSerializer.Meta):
        fields = (
            *RecruiterSubmissionDetailSerializer.Meta.fields,
            "rejected_reason",
            "rejected_reason_code",
            "cv_kind",
            "interviews",
            "history",
            "placement",
        )
        read_only_fields = fields

    @extend_schema_field(serializers.ChoiceField(choices=CvKind.choices))
    def get_cv_kind(self, application: Application) -> str:
        return cv_kind_of(application)

    @extend_schema_field(StageEntrySerializer(many=True))
    def get_history(self, application: Application) -> Any:
        return history_of(application)

    @extend_schema_field(RecruiterPlacementSerializer(allow_null=True))
    def get_placement(self, application: Application) -> Any:
        return placement_block(RecruiterPlacementSerializer, application, self.context)


class ReviewCandidateSerializer(serializers.Serializer[object]):
    full_name = serializers.CharField()
    current_title = serializers.CharField()
    location = serializers.CharField()
    years_experience = serializers.IntegerField(allow_null=True)
    expected_salary = serializers.DecimalField(max_digits=15, decimal_places=0, allow_null=True)


class ReviewRecruiterSerializer(serializers.Serializer[object]):
    """Only the nickname, and the day this headhunter first took one of the company's jobs."""

    id = serializers.UUIDField()
    nickname = serializers.CharField()
    since = serializers.DateField(allow_null=True)


class RecruiterStatsSerializer(serializers.Serializer[object]):
    job_cv_count = serializers.IntegerField()
    interviewing = serializers.IntegerField()
    hired_at_company = serializers.IntegerField()


class ReviewItemSerializer(serializers.Serializer[object]):
    id = serializers.UUIDField()
    job = DetailJobSerializer()
    candidate = ReviewCandidateSerializer()
    recruiter = ReviewRecruiterSerializer()
    submitted_at = serializers.DateTimeField()
    is_duplicate = serializers.BooleanField()
    duplicate_owner = DuplicateOwnerSerializer(allow_null=True)
    cv_filename = serializers.CharField()
    cv_kind = serializers.ChoiceField(choices=CvKind.choices)
    recruiter_stats = RecruiterStatsSerializer()


class ReviewCountSerializer(serializers.Serializer[object]):
    count = serializers.IntegerField()


class QueueQuestionSerializer(serializers.Serializer[object]):
    id = serializers.UUIDField()
    body = serializers.CharField()
    asker_nickname = serializers.CharField(allow_null=True)
    partner_count = serializers.IntegerField()


class QueueApprovalSerializer(serializers.Serializer[object]):
    id = serializers.UUIDField()
    requested_by_name = serializers.CharField(help_text="The teammate who asked for the approval.")


class QueueDetailSerializer(serializers.Serializer[object]):
    """Only the key that fits the row's kind is set; the others are null."""

    duplicate_owner = DuplicateOwnerSerializer(allow_null=True)
    offer_expires_on = serializers.DateField(allow_null=True)
    question = QueueQuestionSerializer(allow_null=True)
    approval = QueueApprovalSerializer(allow_null=True)


class QueueRowSerializer(serializers.Serializer[object]):
    kind = serializers.ChoiceField(choices=QUEUE_KINDS)
    key = serializers.CharField()
    job = DetailJobSerializer()
    application_id = serializers.UUIDField(allow_null=True)
    candidate_name = serializers.CharField(allow_null=True)
    recruiter_nickname = serializers.CharField(allow_null=True)
    since = serializers.DateTimeField()
    due_on = serializers.DateField()
    group = serializers.ChoiceField(choices=QUEUE_GROUPS)
    detail = QueueDetailSerializer()


class CompanyQueueSerializer(serializers.Serializer[object]):
    rows = QueueRowSerializer(many=True)


class PipelineCandidateSerializer(serializers.Serializer[object]):
    full_name = serializers.CharField()


class PipelineApplicationSerializer(serializers.Serializer[object]):
    id = serializers.UUIDField()
    candidate = PipelineCandidateSerializer()
    recruiter = ApplicationRecruiterSerializer()
    stage = serializers.ChoiceField(choices=Stage.choices)
    stage_changed_at = serializers.DateTimeField()
    submitted_at = serializers.DateTimeField()
    is_duplicate = serializers.BooleanField()
    duplicate_owner = DuplicateOwnerSerializer(allow_null=True)
    # Other applications point at this one as the first submission of the same candidate.
    is_first_submitter = serializers.BooleanField()
    # Set while a duplicate waits for Sparktal's check: the card is not waiting on the company.
    duplicate_review_requested_at = serializers.DateTimeField(allow_null=True)
    rejected_reason_code = serializers.ChoiceField(choices=RejectReason.choices, allow_null=True)
    rejected_reason = serializers.CharField(allow_blank=True)
    # Set only on an application in Offer.
    offer_expires_on = serializers.DateField(allow_null=True)
    has_upcoming_interview = serializers.BooleanField()
    actions = serializers.ListField(child=serializers.ChoiceField(choices=Action.choices))


class PipelineLaneSerializer(ApplicationRecruiterSerializer):
    """A column of the board: false in `current` for a headhunter who left the job but whose
    CVs are still on it."""

    current = serializers.BooleanField(read_only=True)


class PipelineSerializer(serializers.Serializer[object]):
    recruiters = PipelineLaneSerializer(many=True)
    applications = PipelineApplicationSerializer(many=True)
