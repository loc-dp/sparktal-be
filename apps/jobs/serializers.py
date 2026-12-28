from dataclasses import asdict
from datetime import time
from decimal import Decimal
from typing import Any

from django.utils import timezone
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.candidates.models import RejectReason, Stage
from apps.candidates.stages import STAGE_ORDER
from apps.companies.access import company_of, membership_of
from apps.companies.models import Office
from apps.companies.serializers import (
    HomePipelineSerializer,
    HomeStageNotesSerializer,
    JobGuaranteeSerializer,
)
from apps.core.errors import coded
from apps.hiring.queues import partner_counts
from apps.hiring.serializers import QueueRowSerializer
from apps.jobs.access import JobPermissions, job_permissions
from apps.jobs.lifecycle import (
    BRIEF_REQUIRED_MESSAGES,
    REQUIRED_MESSAGES,
    missing_fields,
    missing_work_times,
)
from apps.jobs.models import (
    PRIVATE_STATUSES,
    Job,
    JobFunction,
    JobStatus,
    WorkModel,
    check_working_hours,
    normalise_working_hours,
)
from apps.jobs.queries import guarantee_of, stage_count_name
from apps.jobs.saving import JobIntent, create_job, update_job
from apps.jobs.viewers import creator_membership_id, team_names, visible_viewer_ids

MAX_SKILLS = 20
TOO_MANY_SKILLS = coded(f"Up to {MAX_SKILLS} skills.", "too_many_skills")
SKILL_TOO_LONG = coded("Each skill can be at most 40 characters.", "skill_too_long")
OFFICE_FOREIGN = coded("Select an office that belongs to your company.", "office_foreign")
SALARY_RANGE = coded("Max salary must be at least the min", "salary_range")

LINE_FIELDS = (
    "roles",
    "qualifications",
    "nice_to_have",
    "benefits",
    "allowances",
    "core_competencies",
)
# What a save sends to change the working hours (spec 2026-12-06 §3).
WORKING_HOURS_FIELDS = ("working_hours", "work_start", "work_end", "working_hours_note")
# The SPARKTAL JOB BRIEF answers beyond the posting itself, in the brief's order.
BRIEF_FIELDS = (
    *WORKING_HOURS_FIELDS,
    "reporting_line",
    "role_type",
    "has_internal_candidate",
    "search_duration",
    "target_start_date",
    "interview_rounds_count",
    "interview_process_details",
    "languages",
    "core_competencies",
    "probation_expectations",
    "salary_negotiable",
    "allowances",
)
# What candidates may see of the brief: nothing about the company's search or rivals.
PUBLIC_BRIEF_FIELDS = (
    *WORKING_HOURS_FIELDS,
    "languages",
    "core_competencies",
    "interview_rounds_count",
    "interview_process_details",
    "salary_negotiable",
    "allowances",
)


def clean_lines(value: str) -> str:
    """Store one item per line without bullets (prototype `toList`)."""
    lines = [line.strip().lstrip("•-* ").strip() for line in (value or "").splitlines()]
    return "\n".join(line for line in lines if line)


def _blank_message(field: str) -> dict[str, str]:
    message = REQUIRED_MESSAGES[field]
    return {"blank": message, "required": message, "null": message}


class JobPermissionsSerializer(serializers.Serializer[Any]):
    """What the signed-in member may do to this job (spec §4)."""

    edit = serializers.BooleanField()
    submit = serializers.BooleanField()
    withdraw = serializers.BooleanField()
    post = serializers.BooleanField()
    close = serializers.BooleanField()
    reopen = serializers.BooleanField()
    delete = serializers.BooleanField()
    propose = serializers.BooleanField()
    review_proposals = serializers.BooleanField()


class JobTeamRefSerializer(serializers.Serializer[Any]):
    id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(read_only=True)


class JobTeamsField(serializers.ListField):
    """The teams a job is shared with. Sent as their ids; read back as each team's id and name,
    sorted by name (`JobTeamsFieldSchema` describes both)."""

    child = serializers.UUIDField()

    def get_attribute(self, instance: Job) -> Any:
        return instance.teams.all()

    def to_representation(self, data: Any) -> list[dict[str, str]]:
        teams = sorted(data, key=lambda team: (team.name, str(team.pk)))
        return [{"id": str(team.pk), "name": team.name} for team in teams]


class JobTeamNamesField(serializers.ListField):
    """The names of a job's teams, sorted; read the job with its `teams` prefetched."""

    child = serializers.CharField()

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(read_only=True, **kwargs)

    def get_attribute(self, instance: Job) -> list[str]:
        return team_names(instance)


class JobViewersField(serializers.ListField):
    """The members (membership ids) listed on a job, as far as the reader may see them:
    `visible_viewer_ids`."""

    child = serializers.UUIDField()

    def get_attribute(self, instance: Job) -> Any:
        request = self.context.get("request")
        return visible_viewer_ids(instance, getattr(request, "user", None))


class JobSerializer(serializers.ModelSerializer[Job]):
    location_label = serializers.CharField(read_only=True)
    # Left out, the server picks it from the title and skills.
    function = serializers.ChoiceField(choices=JobFunction.choices, required=False)
    can_edit = serializers.SerializerMethodField()
    permissions = serializers.SerializerMethodField()
    # Only `create` / `update` act on it, so validating a payload has no side effects.
    intent = serializers.ChoiceField(
        choices=JobIntent.choices, default=JobIntent.SAVE, write_only=True
    )
    # Both are written only by `create` / `update`, through `set_job_audience`.
    teams = JobTeamsField(required=False)
    viewers = JobViewersField(required=False)
    # So the form can lock the creator's row: they are always listed.
    creator_membership_id = serializers.SerializerMethodField()
    # The headhunters on the job now, for the header chip.
    recruiter_count = serializers.SerializerMethodField()

    class Meta:
        model = Job
        fields = (
            "id",
            "teams",
            "viewers",
            "creator_membership_id",
            "intent",
            "title",
            "function",
            "why_we_need_you",
            "roles",
            "qualifications",
            "nice_to_have",
            "benefits",
            "salary_min",
            "salary_max",
            "pay_basis",
            "work_model",
            "office",
            "location_label",
            "skills",
            *BRIEF_FIELDS,
            "status",
            "note_for_recruiters",
            "share_token",
            "created_at",
            "published_at",
            "closed_at",
            "guarantee_days",
            "can_edit",
            "permissions",
            "recruiter_count",
        )
        read_only_fields = (
            "id",
            "status",
            "share_token",
            "created_at",
            "published_at",
            "closed_at",
            "guarantee_days",
            "location_label",
            "can_edit",
            "permissions",
            "creator_membership_id",
            "recruiter_count",
        )
        extra_kwargs = {  # noqa: RUF012
            field: {"error_messages": _blank_message(field)} for field in REQUIRED_MESSAGES
        }

    def validate_languages(self, languages: list[str]) -> list[str]:
        return list(dict.fromkeys(languages))

    def validate_work_start(self, value: time | None) -> time | None:
        return None if value is None else value.replace(second=0, microsecond=0)

    def validate_work_end(self, value: time | None) -> time | None:
        return None if value is None else value.replace(second=0, microsecond=0)

    def _permissions(self, job: Job) -> JobPermissions:
        request = self.context.get("request")
        if request is None:
            return JobPermissions.NONE
        cache: dict[tuple[Any, str], JobPermissions] = self.__dict__.setdefault("_cache", {})
        key = (job.pk, job.status)
        if key not in cache:
            cache[key] = job_permissions(request.user, job)
        return cache[key]

    def get_can_edit(self, job: Job) -> bool:
        return self._permissions(job).edit

    @extend_schema_field(JobPermissionsSerializer)
    def get_permissions(self, job: Job) -> dict[str, bool]:
        return asdict(self._permissions(job))

    def get_recruiter_count(self, job: Job) -> int:
        # The detail view counts them in its query; a response after a transition does not.
        counted: int | None = getattr(job, "recruiter_count", None)
        return counted if counted is not None else partner_counts([job.pk]).get(job.pk, 0)

    @extend_schema_field(serializers.UUIDField(allow_null=True))
    def get_creator_membership_id(self, job: Job) -> str | None:
        # The detail view works it out in its query (`with_creator_membership_id`).
        seat = (
            job.creator_seat_id if hasattr(job, "creator_seat_id") else creator_membership_id(job)
        )
        return None if seat is None else str(seat)

    def validate_office(self, office: Office | None) -> Office | None:
        if office is None:
            return office
        request = self.context["request"]
        company = company_of(request.user)
        if company is None or office.company_id != company.pk:
            raise serializers.ValidationError(OFFICE_FOREIGN)
        return office

    def validate_skills(self, skills: list[str]) -> list[str]:
        seen: dict[str, str] = {}
        for skill in skills:
            cleaned = skill.strip()
            if not cleaned:
                continue
            if len(cleaned) > 40:
                raise serializers.ValidationError(SKILL_TOO_LONG)
            seen.setdefault(cleaned.lower(), cleaned)
        if len(seen) > MAX_SKILLS:
            raise serializers.ValidationError(TOO_MANY_SKILLS)
        return list(seen.values())

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        instance = self.instance

        def current(field: str, default: Any = None) -> Any:
            return attrs.get(field, getattr(instance, field, default))

        for field in LINE_FIELDS:
            if field in attrs:
                attrs[field] = clean_lines(attrs[field])
        if "title" in attrs and not str(attrs["title"]).strip():
            raise serializers.ValidationError({"title": [REQUIRED_MESSAGES["title"]]})
        hours_sent = any(field in attrs for field in WORKING_HOURS_FIELDS)
        if hours_sent:
            # What does not apply to the chosen type is cleared before it is checked, so a
            # switch of type is not refused for what was left in the hidden inputs.
            work_type = current("working_hours") or ""
            start, end, note = normalise_working_hours(
                work_type,
                current("work_start"),
                current("work_end"),
                current("working_hours_note") or "",
            )
            attrs.update(work_start=start, work_end=end, working_hours_note=note)
            hours_errors = check_working_hours(work_type, start, end, note)
            if hours_errors:
                raise serializers.ValidationError(
                    {field: [message] for field, message in hours_errors.items()}
                )
        intent = attrs.get("intent", JobIntent.SAVE)
        errors: dict[str, list[str]] = {}
        # A draft only needs a title; sending, posting and any job already past that need it all.
        if intent != JobIntent.SAVE or (
            instance is not None and instance.status not in PRIVATE_STATUSES
        ):
            every_answer = instance is None or instance.status in PRIVATE_STATUSES
            values = {
                field: current(field) for field in (*REQUIRED_MESSAGES, *BRIEF_REQUIRED_MESSAGES)
            }
            errors = missing_fields(
                {
                    **values,
                    "work_model": current("work_model", WorkModel.ONSITE),
                    "office": current("office"),
                },
                brief=every_answer,
            )
            if not every_answer:
                # A job posted before the brief may lack its answers until they are edited.
                for field, message in BRIEF_REQUIRED_MESSAGES.items():
                    if field in attrs and not attrs[field]:
                        errors[field] = [message]
        # A fixed type's times: to send or post the job, and on a save past the draft that
        # changes the working hours. Jobs posted before the times keep saving without them.
        if intent != JobIntent.SAVE or (
            hours_sent and instance is not None and instance.status != JobStatus.DRAFT
        ):
            errors.update(
                missing_work_times(
                    current("working_hours") or "", current("work_start"), current("work_end")
                )
            )
        if errors:
            raise serializers.ValidationError(errors)

        salary_min: Decimal | None = current("salary_min")
        salary_max: Decimal | None = current("salary_max")
        if salary_min is not None and salary_max is not None and salary_max < salary_min:
            raise serializers.ValidationError({"salary_max": [SALARY_RANGE]})

        if current("work_model", WorkModel.ONSITE) == WorkModel.REMOTE:
            attrs["office"] = None

        return attrs

    def create(self, validated_data: dict[str, Any]) -> Job:
        user = self.context["request"].user
        membership = membership_of(user)
        assert membership is not None, "CanAddJob already rejected non-members"
        return create_job(membership=membership, actor=user, data=validated_data)

    def update(self, instance: Job, validated_data: dict[str, Any]) -> Job:
        def revalidate(job: Job) -> dict[str, Any]:
            fresh = type(self)(
                job, data=self.initial_data, partial=self.partial, context=self.context
            )
            fresh.is_valid(raise_exception=True)
            return dict(fresh.validated_data)

        return update_job(
            instance.pk,
            company_id=instance.company_id,
            actor=self.context["request"].user,
            data=validated_data,
            seen_updated_at=instance.updated_at,
            revalidate=revalidate,
        )


# Only describes, for the schema, the `company` dict of a shared job.
class PublicCompanySerializer(serializers.Serializer[Any]):
    name = serializers.CharField()
    about = serializers.CharField()
    logo_url = serializers.CharField(allow_null=True)


class PublicJobSerializer(serializers.ModelSerializer[Job]):
    """What anyone with the share link may see: no bounty, no internal notes."""

    company = serializers.SerializerMethodField()
    location_label = serializers.CharField(read_only=True)

    class Meta:
        model = Job
        fields = (
            "id",
            "title",
            "function",
            "why_we_need_you",
            "roles",
            "qualifications",
            "nice_to_have",
            "benefits",
            "salary_min",
            "salary_max",
            "pay_basis",
            "work_model",
            "location_label",
            "skills",
            *PUBLIC_BRIEF_FIELDS,
            "published_at",
            "company",
        )

    @extend_schema_field(PublicCompanySerializer)
    def get_company(self, job: Job) -> dict[str, Any]:
        request = self.context.get("request")
        logo = job.company.logo
        return {
            "name": job.company.name,
            "about": job.company.about,
            "logo_url": request.build_absolute_uri(logo.url) if (logo and request) else None,
        }


class RecruiterRefSerializer(serializers.Serializer[dict[str, object]]):
    id = serializers.UUIDField()
    nickname = serializers.CharField()


class JobListItemSerializer(serializers.ModelSerializer[Job]):
    """The My jobs row: every number comes from `annotate_job_metrics`."""

    cv_count = serializers.IntegerField(read_only=True)
    new_count = serializers.IntegerField(read_only=True)
    days_open = serializers.IntegerField(read_only=True)
    days_to_onboard = serializers.IntegerField(read_only=True, allow_null=True)
    current_stage = serializers.SerializerMethodField()
    location_label = serializers.CharField(read_only=True)
    team_names = JobTeamNamesField()
    # Proposals the viewer may see on this job: an admin all, a requester their own, others 0.
    pending_changes = serializers.IntegerField(read_only=True)
    # Questions the headhunters asked on a live job that nobody on the company side answered.
    unanswered_questions = serializers.IntegerField(read_only=True)
    # What the row asks of the company: new CVs plus those questions.
    attention = serializers.IntegerField(read_only=True)
    # The home page's signal: also interviews to book, offers and approvals waiting on the viewer.
    needs_you = serializers.SerializerMethodField()
    stage_counts = serializers.SerializerMethodField()
    recruiters = serializers.SerializerMethodField()
    guarantee = serializers.SerializerMethodField()

    class Meta:
        model = Job
        fields = (
            "id",
            "title",
            "function",
            "status",
            "team_names",
            "work_model",
            "location_label",
            "created_at",
            "published_at",
            "share_token",
            "cv_count",
            "new_count",
            "current_stage",
            "days_open",
            "days_to_onboard",
            "pending_changes",
            "unanswered_questions",
            "attention",
            "needs_you",
            "stage_counts",
            "recruiters",
            "guarantee",
        )

    @extend_schema_field(JobGuaranteeSerializer(allow_null=True))
    def get_guarantee(self, job: Job) -> dict[str, Any] | None:
        """The placement in its cam kết that ends soonest, from the list query's annotations."""
        return guarantee_of(job, self.context.get("today") or timezone.localdate())

    @extend_schema_field(serializers.BooleanField())
    def get_needs_you(self, job: Job) -> bool:
        return job.pk in self.context.get("needing_you", ())

    @extend_schema_field(HomePipelineSerializer)
    def get_stage_counts(self, job: Job) -> dict[str, int]:
        return {stage: getattr(job, stage_count_name(stage)) for stage in Stage.values}

    @extend_schema_field(RecruiterRefSerializer(many=True))
    def get_recruiters(self, job: Job) -> list[dict[str, Any]]:
        # `JobListCreateView` prefetches the current assignments, nickname first.
        return [
            {"id": assignment.recruiter_id, "nickname": assignment.recruiter.nickname}
            for assignment in job.current_assignments  # type: ignore[attr-defined]
        ]

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_current_stage(self, job: Job) -> str | None:
        rank = getattr(job, "stage_rank", None)
        if rank is None or rank < 0:
            return None
        stage: str = STAGE_ORDER[rank]
        return stage


class JobCountsSerializer(serializers.Serializer[dict[str, int]]):
    draft = serializers.IntegerField()
    submitted = serializers.IntegerField()
    pending = serializers.IntegerField()
    active = serializers.IntegerField()
    closed = serializers.IntegerField()


class JobKpisSerializer(serializers.Serializer[dict[str, int]]):
    days_open = serializers.IntegerField()
    applicants = serializers.IntegerField()
    screen = serializers.IntegerField()
    interviewing = serializers.IntegerField()
    offer = serializers.IntegerField()


class NewApplicantSerializer(serializers.Serializer[dict[str, object]]):
    id = serializers.UUIDField()
    candidate_name = serializers.CharField()
    current_title = serializers.CharField()
    recruiter_nickname = serializers.CharField()
    submitted_at = serializers.DateTimeField()
    is_duplicate = serializers.BooleanField()


class RejectionSerializer(serializers.Serializer[dict[str, object]]):
    id = serializers.UUIDField()
    candidate_name = serializers.CharField()
    reason = serializers.CharField(allow_blank=True)
    reason_code = serializers.ChoiceField(choices=RejectReason.choices, allow_null=True)
    rejected_at = serializers.DateTimeField()


class RecruiterOnJobSerializer(RecruiterRefSerializer):
    cv_count = serializers.IntegerField()
    last_submitted_at = serializers.DateTimeField(allow_null=True)
    stage_counts = HomePipelineSerializer()


class JobOverviewSerializer(serializers.Serializer[dict[str, object]]):
    kpis = JobKpisSerializer()
    new_applicants = NewApplicantSerializer(many=True)
    rejection_log = RejectionSerializer(many=True)
    recruiters = RecruiterOnJobSerializer(many=True)
    note_for_recruiters = serializers.CharField(allow_blank=True)
    unanswered_questions = serializers.IntegerField()
    stage_counts = HomePipelineSerializer()
    stage_notes = HomeStageNotesSerializer()
    needs_you = QueueRowSerializer(many=True)
