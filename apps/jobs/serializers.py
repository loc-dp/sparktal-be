from dataclasses import asdict
from datetime import time, timedelta
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.files.uploadedfile import UploadedFile
from django.db import models, transaction
from django.db.models import QuerySet
from django.utils import timezone
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers, status
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.relations import PKOnlyObject

from apps.candidates.models import RejectReason, Stage
from apps.candidates.stages import STAGE_ORDER
from apps.companies.access import company_of, lock_company, membership_of
from apps.companies.models import Company, CompanyRole, Office
from apps.companies.serializers import (
    HomePipelineSerializer,
    HomeStageNotesSerializer,
    JobGuaranteeSerializer,
)
from apps.core.documents import validate_document
from apps.core.errors import coded
from apps.core.files import staged_file
from apps.core.llm_retry import CEILING_PER_QUOTA
from apps.hiring.queues import partner_counts
from apps.hiring.serializers import QueueRowSerializer
from apps.jobs.access import NOT_YOURS, JobPermissions, job_permissions
from apps.jobs.bounty import CommissionReadFields
from apps.jobs.comments import COMMENT_MAX_LENGTH, author_name
from apps.jobs.functions import guess_function
from apps.jobs.lifecycle import (
    BRIEF_REQUIRED_MESSAGES,
    REQUIRED_MESSAGES,
    missing_fields,
    missing_work_times,
    post_job,
    submit_job,
)
from apps.jobs.models import (
    PRIVATE_STATUSES,
    ChangeKind,
    JdParse,
    Job,
    JobChangeRequest,
    JobComment,
    JobFunction,
    JobStatus,
    WorkModel,
    check_working_hours,
    normalise_working_hours,
)
from apps.jobs.notifications import notify_ops_job_edited
from apps.jobs.queries import guarantee_of, stage_count_name
from apps.jobs.viewers import (
    creator_membership_id,
    set_job_audience,
    team_names,
    visible_viewer_ids,
)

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


def _set_changed(job: Job, values: dict[str, Any]) -> list[str]:
    """Set `values` on `job`; the names of the fields whose value actually changes."""
    changed: list[str] = []
    for name, value in values.items():
        new = value.pk if isinstance(value, models.Model) else value
        if job.serializable_value(name) != new:
            setattr(job, name, value)
            changed.append(name)
    return changed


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


class JobIntent(models.TextChoices):
    SAVE = "save", "Save"
    SUBMIT = "submit", "Submit"
    POST = "post", "Post"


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
        request = self.context["request"]
        membership = membership_of(request.user)
        assert membership is not None, "CanAddJob already rejected non-members"
        intent = validated_data.pop("intent", JobIntent.SAVE)
        team_ids = validated_data.pop("teams", None)
        viewer_ids = validated_data.pop("viewers", None)
        if membership.role == CompanyRole.ADMIN and team_ids is None:
            team_ids = []  # an admin's job is in the teams they pick: none picked is none
        validated_data.setdefault(
            "function", guess_function(validated_data["title"], validated_data.get("skills", []))
        )
        with transaction.atomic():
            lock_company(membership.company_id)
            job = Job.objects.create(
                company_id=membership.company_id,
                created_by=request.user,
                status=JobStatus.DRAFT,
                **validated_data,
            )
            set_job_audience(
                job, actor=request.user, team_ids=team_ids, viewer_ids=viewer_ids, created=True
            )
            return self._apply_intent(job, intent)

    def update(self, instance: Job, validated_data: dict[str, Any]) -> Job:
        actor = self.context["request"].user
        with transaction.atomic():
            lock_company(instance.company_id)
            # `instance` was read without a lock: a delete, close or post may have landed since.
            job = Job.objects.select_for_update().filter(pk=instance.pk).first()
            if job is None or not job_permissions(actor, job).edit:
                raise PermissionDenied(NOT_YOURS)
            if job.updated_at != instance.updated_at:
                # The payload was checked against the job as it was; check it as it is now.
                fresh = type(self)(
                    job, data=self.initial_data, partial=self.partial, context=self.context
                )
                fresh.is_valid(raise_exception=True)
                validated_data = dict(fresh.validated_data)
            intent = validated_data.pop("intent", JobIntent.SAVE)
            team_ids = validated_data.pop("teams", None)
            viewer_ids = validated_data.pop("viewers", None)
            # A function the company picked stays when the title changes; a guessed one follows.
            guessed = job.function == guess_function(job.title, job.skills)
            changed = _set_changed(job, validated_data)
            retitled = "title" in validated_data or "skills" in validated_data
            if "function" not in validated_data and retitled and guessed:
                changed += _set_changed(job, {"function": guess_function(job.title, job.skills)})
            job.save(update_fields=[*changed, "updated_at"])
            # Proposals of whoever this leaves unable to see the job are withdrawn there.
            set_job_audience(
                job, actor=actor, team_ids=team_ids, viewer_ids=viewer_ids, created=False
            )
            if changed and job.status == JobStatus.ACTIVE:
                # Spec §5: a live edit takes effect at once, and Sparktal hears what changed.
                edited = list(changed)
                transaction.on_commit(lambda: notify_ops_job_edited(job, edited), robust=True)
            return self._apply_intent(job, intent)

    def _apply_intent(self, job: Job, intent: str) -> Job:
        actor = self.context["request"].user
        if intent == JobIntent.SUBMIT:
            return submit_job(job, actor=actor)
        if intent == JobIntent.POST:
            return post_job(job, actor=actor)
        return job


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


# Only describes, for the schema, the `company` dict of a marketplace job.
class MarketplaceCompanySerializer(serializers.Serializer[Any]):
    id = serializers.UUIDField()
    name = serializers.CharField()
    industry = serializers.CharField()  # the display label, blank while none is picked


class MarketplaceJobListItemSerializer(CommissionReadFields, serializers.ModelSerializer[Job]):
    company = serializers.SerializerMethodField()
    location_label = serializers.CharField(read_only=True)
    joined = serializers.BooleanField(read_only=True)
    submitted_count = serializers.IntegerField(read_only=True)
    recruiters_working = serializers.IntegerField(read_only=True)

    class Meta:
        model = Job
        fields = (
            "id",
            "title",
            "function",
            "company",
            "work_model",
            "location_label",
            "salary_min",
            "salary_max",
            "pay_basis",
            "commission_estimate",
            "commission_is_exact",
            "skills",
            "why_we_need_you",
            "published_at",
            "created_at",
            "joined",
            "submitted_count",
            "recruiters_working",
        )

    @extend_schema_field(MarketplaceCompanySerializer)
    def get_company(self, job: Job) -> dict[str, str]:
        return {
            "id": str(job.company_id),
            "name": job.company.name,
            "industry": job.company.get_industry_display(),
        }


class MarketplaceJobSerializer(MarketplaceJobListItemSerializer):
    class Meta:
        model = Job
        fields = (
            *MarketplaceJobListItemSerializer.Meta.fields,
            "roles",
            "qualifications",
            "nice_to_have",
            "benefits",
            *BRIEF_FIELDS,
            "note_for_recruiters",
            "guarantee_days",
        )
        read_only_fields = ("guarantee_days",)


class JoinResultSerializer(serializers.Serializer[dict[str, Any]]):
    assignment_id = serializers.UUIDField()
    joined = serializers.BooleanField()


class LeaveResultSerializer(serializers.Serializer[dict[str, Any]]):
    assignment_id = serializers.UUIDField()
    joined = serializers.BooleanField()
    left_at = serializers.DateTimeField()


JD_TYPE_MESSAGE = coded(
    "Only PDF, DOCX or DOC files can be uploaded as a job description.", "jd_file_type"
)
JD_SIZE_MESSAGE = coded("Job description files must be 10 MB or smaller.", "jd_file_size")


# The purge keeps parses one day, the same window the quota looks back over.
JD_PARSE_WINDOW = timedelta(hours=24)


class JdParseQuotaExceeded(APIException):
    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    default_detail = coded(
        "Your company has hit today's job description reading limit. "
        "Fill the form in yourself, or try again later.",
        "jd_parse_quota",
    )
    default_code = "jd_parse_quota"


def _jd_parses_in_window(company: Company) -> QuerySet[JdParse]:
    """Parses anyone at the company started."""
    return JdParse.objects.filter(company=company, created_at__gte=timezone.now() - JD_PARSE_WINDOW)


def jd_parses_started(company: Company) -> int:
    """Parses charged to the company's quota: all in the window but the free failures."""
    return _jd_parses_in_window(company).filter(infra_failure=False).count()


def jd_quota_reached(company: Company) -> bool:
    limit: int = settings.JD_PARSE_DAILY_LIMIT
    return (
        jd_parses_started(company) >= limit
        or _jd_parses_in_window(company).count() >= limit * CEILING_PER_QUOTA
    )


class JdParseSerializer(serializers.ModelSerializer[JdParse]):
    class Meta:
        model = JdParse
        fields = ("id", "status", "fields", "error", "filename", "created_at", "finished_at")
        read_only_fields = fields


class JdParseCreateSerializer(serializers.Serializer[JdParse]):
    file = serializers.FileField(write_only=True)

    def validate_file(self, upload: "UploadedFile[Any]") -> "UploadedFile[Any]":
        # DRF reports Django's ValidationError on the field, code and all.
        validate_document(upload, JD_TYPE_MESSAGE, JD_SIZE_MESSAGE)
        return upload

    def create(self, validated_data: dict[str, Any]) -> JdParse:
        upload = validated_data["file"]
        company = self.context["company"]
        # Only saves a useless upload; the same check under the lock decides.
        if jd_quota_reached(company):
            raise JdParseQuotaExceeded
        filename = upload.name or "jd.pdf"
        attempt = JdParse(company=company, uploaded_by=self.context["user"], filename=filename)
        with staged_file(attempt, "file", filename, upload) as staged:
            with transaction.atomic():
                transaction.on_commit(staged.keep)
                # Lock the company so two uploads at once cannot both slip under the limit.
                lock_company(company.pk)
                if jd_quota_reached(company):
                    raise JdParseQuotaExceeded
                attempt.file = staged.name
                attempt.save(force_insert=True)
            staged.keep()
        return attempt


class JdParseAvailabilitySerializer(serializers.Serializer[dict[str, bool]]):
    enabled = serializers.BooleanField()


class ChangeRequestPersonSerializer(serializers.Serializer[Any]):
    id = serializers.UUIDField()
    full_name = serializers.CharField()


class ChangeRequestJobSerializer(serializers.Serializer[Any]):
    id = serializers.UUIDField()
    title = serializers.CharField()


class ChangeRequestSerializer(serializers.ModelSerializer[JobChangeRequest]):
    """A proposal, with the job's current values beside the proposed ones."""

    job = ChangeRequestJobSerializer(read_only=True)
    changes = serializers.DictField(read_only=True)
    current = serializers.SerializerMethodField()
    requested_by = ChangeRequestPersonSerializer(read_only=True)
    reviewed_by = ChangeRequestPersonSerializer(read_only=True, allow_null=True)

    class Meta:
        model = JobChangeRequest
        fields = (
            "id",
            "job",
            "kind",
            "changes",
            "current",
            "status",
            "review_note",
            "requested_by",
            "reviewed_by",
            "created_at",
            "reviewed_at",
        )
        read_only_fields = fields

    @extend_schema_field(serializers.DictField())
    def get_current(self, change: JobChangeRequest) -> dict[str, Any]:
        # `many=True` reuses one child for every row, so this is built once per list.
        if "_job_fields" not in self.__dict__:
            self.__dict__["_job_fields"] = JobSerializer().fields
        fields = self.__dict__["_job_fields"]
        current: dict[str, Any] = {}
        for key in change.changes:
            if key not in fields:
                continue
            attribute = fields[key].get_attribute(change.job)
            # DRF's own rule: a missing value is null, not whatever `to_representation` makes.
            empty = attribute is None or (
                isinstance(attribute, PKOnlyObject) and attribute.pk is None
            )
            current[key] = None if empty else fields[key].to_representation(attribute)
        return current


class ChangeRequestCreateSerializer(serializers.Serializer[Any]):
    kind = serializers.ChoiceField(choices=ChangeKind.choices)
    changes = serializers.DictField(required=False)


class ChangeRequestDecisionSerializer(serializers.Serializer[Any]):
    # Required by `reject_change`, which answers with the sentence the form shows.
    note = serializers.CharField(required=False, allow_blank=True, default="")


class JobCommentCreateSerializer(serializers.Serializer[Any]):
    body = serializers.CharField(max_length=COMMENT_MAX_LENGTH)  # trimmed; blank is refused
    # DRF's own `Field.parent` is the same name; the API field is `parent` all the same.
    parent = serializers.UUIDField(required=False, allow_null=True, default=None)  # type: ignore[assignment]


class JobCommentSerializer(serializers.ModelSerializer[JobComment]):
    """One comment as its viewer may see it; `replies` is always a list.

    There is no author id of any kind: a headhunter must not be able to tell two other
    headhunters apart, or find who one of them is. `author_name` is the viewer's view of the
    author (spec §5.3): a headhunter's nickname only to the company side and to the headhunter
    themselves; on the company side the name, else the email for a colleague and the company's
    name for a headhunter; `null` once the account is gone.

    The context carries `viewer`, `company_name` and `may_delete` (the viewer may take their own
    comments down on this job right now), so no row costs a query.
    """

    author_kind = serializers.SerializerMethodField()
    author_name = serializers.SerializerMethodField()
    mine = serializers.SerializerMethodField()
    can_delete = serializers.SerializerMethodField()
    replies = serializers.SerializerMethodField()

    class Meta:
        model = JobComment
        fields: tuple[str, ...] = (
            "id",
            "body",
            "created_at",
            "author_kind",
            "author_name",
            "mine",
            "can_delete",
            "replies",
        )
        read_only_fields = fields

    @extend_schema_field(serializers.ChoiceField(choices=("company", "recruiter")))
    def get_author_kind(self, obj: JobComment) -> str:
        return "recruiter" if obj.from_recruiter else "company"

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_author_name(self, obj: JobComment) -> str | None:
        return author_name(obj, self.context["viewer"], str(self.context["company_name"]))

    def get_mine(self, obj: JobComment) -> bool:
        return obj.author_id is not None and obj.author_id == self.context["viewer"].pk

    def get_can_delete(self, obj: JobComment) -> bool:
        return bool(self.context["may_delete"]) and self.get_mine(obj)

    @extend_schema_field({"type": "array", "items": {"$ref": "#/components/schemas/JobComment"}})
    def get_replies(self, obj: JobComment) -> list[Any]:
        """The replies still shown, on a top-level comment; a reply has none (an empty list,
        and its `replies` relation is never touched)."""
        if obj.parent_id is not None:
            return []
        replies = getattr(obj, "visible_replies", [])
        return list(JobCommentSerializer(replies, many=True, context=self.context).data)


class JobCommentThreadSerializer(serializers.Serializer[Any]):
    can_write = serializers.BooleanField(read_only=True)
    can_hide = serializers.BooleanField(read_only=True)
    comments = JobCommentSerializer(many=True, read_only=True)
