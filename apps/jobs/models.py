import secrets
import uuid
from datetime import time
from typing import Any

from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex, OpClass
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q
from django.utils import timezone
from simple_history.models import HistoricalRecords

from apps.accounts.models import User
from apps.companies.models import Company, Office, Team
from apps.core.errors import coded
from apps.core.search import Fold


class JobStatus(models.TextChoices):
    DRAFT = "draft", "Draft"
    SUBMITTED = "submitted", "Waiting for company admin"
    PENDING = "pending", "Waiting for Sparktal"
    ACTIVE = "active", "Active"
    CLOSED = "closed", "Closed"


# Jobs only their creator (and company admins) can see; recruiters never do.
PRIVATE_STATUSES = (JobStatus.DRAFT, JobStatus.SUBMITTED)


class JobFunction(models.TextChoices):
    FINANCE = "finance", "Finance"
    ENGINEERING = "engineering", "Engineering"
    DATA = "data", "Data"
    DESIGN = "design", "Design"
    LEGAL = "legal", "Legal"
    MARKETING = "marketing", "Marketing"
    SALES = "sales", "Sales"
    OPERATIONS = "operations", "Operations"
    OTHER = "other", "Other"


class PayBasis(models.TextChoices):
    GROSS = "gross", "Gross"
    NET = "net", "Net"


class WorkModel(models.TextChoices):
    ONSITE = "onsite", "On-site"
    HYBRID = "hybrid", "Hybrid"
    REMOTE = "remote", "Remote"


class WorkingHours(models.TextChoices):
    MON_FRI = "40h_mon_fri", "40h (Mon - Fri)"
    MON_SAT_HALF = "44h_mon_sat_half", "44h (Mon - Fri + half Sat)"
    MON_SAT = "48h_mon_sat", "48h (Mon - Sat)"
    OTHER = "other", "Other"


WORK_TIMES_BOTH_MESSAGE = coded("Enter both a start and an end time.", "work_times_incomplete")
WORK_TIMES_ORDER_MESSAGE = coded(
    "The end time must be later than the start time.", "work_times_order"
)
WORK_HOURS_NOTE_MESSAGE = coded("Describe the working hours.", "work_hours_describe")
WORKING_HOURS_NOTE_MAX_LENGTH = 120


def normalise_working_hours(
    work_type: str, start: time | None, end: time | None, note: str
) -> tuple[time | None, time | None, str]:
    """The start, end and note with what does not apply to `work_type` cleared (spec
    2026-12-06 §3): a fixed type keeps no note, Other keeps no times, a blank type keeps none."""
    if work_type == WorkingHours.OTHER:
        return None, None, note.strip()
    if work_type:
        return start, end, ""
    return None, None, ""


def check_working_hours(
    work_type: str, start: time | None, end: time | None, note: str
) -> dict[str, str]:
    """What disagrees in normalised working hours, by field. Never asks for a value a fixed type
    may still lack (its times): that is the lifecycle's, when the job is sent or posted."""
    if work_type == WorkingHours.OTHER:
        return {} if note.strip() else {"working_hours_note": WORK_HOURS_NOTE_MESSAGE}
    if start is None and end is None:
        return {}
    if start is None:
        return {"work_start": WORK_TIMES_BOTH_MESSAGE}
    if end is None:
        return {"work_end": WORK_TIMES_BOTH_MESSAGE}
    if end <= start:
        return {"work_end": WORK_TIMES_ORDER_MESSAGE}
    return {}


class RoleType(models.TextChoices):
    NEW_POSITION = "new_position", "New position"
    REPLACEMENT = "replacement", "Replacement"


class SearchDuration(models.TextChoices):
    JUST_CREATED = "just_created", "Just created"
    UNDER_2_WEEKS = "under_2_weeks", "Less than two weeks"
    UNDER_1_MONTH = "2_weeks_to_1_month", "Two weeks to a month"
    OVER_1_MONTH = "over_1_month", "More than a month"
    OVER_3_MONTHS = "over_3_months", "More than three months"


class Language(models.TextChoices):
    VIETNAMESE = "vi", "Vietnamese"
    ENGLISH = "en", "English"
    MANDARIN = "zh", "Mandarin"
    JAPANESE = "ja", "Japanese"
    OTHER = "other", "Other"


INTERVIEW_ROUNDS_MIN = 1
INTERVIEW_ROUNDS_MAX = 10


class BountyType(models.TextChoices):
    PCT = "pct", "% of annual salary"
    FIXED = "fixed", "Fixed amount"


GUARANTEE_DAYS_DEFAULT = 60
GUARANTEE_DAYS_MAX = 365


def new_share_token() -> str:
    return secrets.token_urlsafe(16)


class Job(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name="jobs")
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="+")

    title = models.CharField(max_length=120)
    function = models.CharField(
        max_length=16, choices=JobFunction.choices, default=JobFunction.OTHER
    )
    # Blank allowed: a draft may be partial; submitting validates the full body.
    why_we_need_you = models.TextField(blank=True)
    roles = models.TextField(blank=True, help_text="One responsibility per line.")
    qualifications = models.TextField(blank=True, help_text="One must-have per line.")
    nice_to_have = models.TextField(blank=True)
    benefits = models.TextField(blank=True)

    # The rest of the SPARKTAL JOB BRIEF. Jobs posted before it leave these blank.
    languages = ArrayField(
        models.CharField(max_length=8, choices=Language.choices), default=list, blank=True
    )
    core_competencies = models.TextField(blank=True, help_text="One per line.")
    probation_expectations = models.TextField(blank=True)
    reporting_line = models.TextField(blank=True)
    role_type = models.CharField(max_length=16, choices=RoleType.choices, blank=True)
    has_internal_candidate = models.BooleanField(null=True, blank=True)
    search_duration = models.CharField(max_length=24, choices=SearchDuration.choices, blank=True)
    target_start_date = models.DateField(null=True, blank=True)
    interview_rounds_count = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[
            MinValueValidator(INTERVIEW_ROUNDS_MIN),
            MaxValueValidator(INTERVIEW_ROUNDS_MAX),
        ],
    )
    interview_process_details = models.TextField(blank=True)

    salary_min = models.DecimalField(max_digits=15, decimal_places=0, null=True, blank=True)
    salary_max = models.DecimalField(max_digits=15, decimal_places=0, null=True, blank=True)
    pay_basis = models.CharField(max_length=8, choices=PayBasis.choices, default=PayBasis.GROSS)
    salary_negotiable = models.BooleanField(null=True, blank=True)
    allowances = models.TextField(blank=True, help_text="One allowance or reward per line.")
    work_model = models.CharField(max_length=8, choices=WorkModel.choices, default=WorkModel.ONSITE)
    office = models.ForeignKey(
        Office, on_delete=models.SET_NULL, null=True, blank=True, related_name="jobs"
    )
    working_hours = models.CharField(max_length=24, choices=WorkingHours.choices, blank=True)
    # A fixed type's daily hours (jobs posted before them have none); Other's own words.
    work_start = models.TimeField(null=True, blank=True)
    work_end = models.TimeField(null=True, blank=True)
    # db_default too: code from before this field still INSERTs jobs during a deploy.
    working_hours_note = models.CharField(
        max_length=WORKING_HOURS_NOTE_MAX_LENGTH, blank=True, default="", db_default=""
    )

    # Sparktal's to set (spec §8): empty until it does, and `apps.jobs.bounty` is the one validator.
    bounty_type = models.CharField(  # noqa: DJ001 - None is "no bounty yet", "" is not a type
        max_length=8, choices=BountyType.choices, null=True, blank=True
    )
    bounty_pct = models.PositiveSmallIntegerField(null=True, blank=True)
    bounty_amount = models.DecimalField(max_digits=15, decimal_places=0, null=True, blank=True)
    # Sparktal's to set (ops): how long a hire must last before the recruiter is paid.
    guarantee_days = models.PositiveSmallIntegerField(
        default=GUARANTEE_DAYS_DEFAULT,
        validators=[MinValueValidator(1), MaxValueValidator(GUARANTEE_DAYS_MAX)],
    )

    skills = ArrayField(models.CharField(max_length=40), default=list, blank=True)
    status = models.CharField(max_length=16, choices=JobStatus.choices, default=JobStatus.DRAFT)
    # Spec 2026-12-05 §5.3: the teams the job is shared with; who in them may see it is
    # `viewers`. Written through `apps.jobs.viewers.set_job_audience`.
    teams = models.ManyToManyField(Team, blank=True, related_name="shared_jobs")
    deleted_at = models.DateTimeField(null=True, blank=True)
    note_for_recruiters = models.TextField(blank=True)
    share_token = models.CharField(
        max_length=32, unique=True, default=new_share_token, editable=False
    )

    # Sparktal's channel (spec §9), used only with `settings.MARKETPLACE_ENABLED`; the
    # headhunters Sparktal assigned are `JobAssignment` rows.
    on_marketplace = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # When the company posted it, so it entered the Sparktal queue.
    posted_at = models.DateTimeField(null=True, blank=True)
    # When Sparktal distributed it, so it went live.
    published_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    history = HistoricalRecords(excluded_fields=["updated_at"])

    class Meta:
        ordering = ("-created_at",)
        indexes = (
            models.Index(fields=("company", "status"), name="job_company_status_idx"),
            models.Index(
                fields=("status", "posted_at"),
                condition=Q(deleted_at__isnull=True),
                name="job_live_posted_idx",
            ),
            models.Index(
                fields=("status", "published_at"),
                condition=Q(deleted_at__isnull=True),
                name="job_live_published_idx",
            ),
            GinIndex(OpClass(Fold(F("title")), name="gin_trgm_ops"), name="job_title_fold_trgm"),
        )

    def __str__(self) -> str:
        return f"{self.title} @ {self.company.name}"

    def clean(self) -> None:
        """The working-hours rules the API applies too, so the Django Admin obeys them. Clears
        what does not apply to the type; never requires a value."""
        self.work_start, self.work_end, self.working_hours_note = normalise_working_hours(
            self.working_hours, self.work_start, self.work_end, self.working_hours_note
        )
        errors = check_working_hours(
            self.working_hours, self.work_start, self.work_end, self.working_hours_note
        )
        if errors:
            raise ValidationError(errors)

    @property
    def location_label(self) -> str:
        if self.work_model == WorkModel.REMOTE:
            return "Remote (Vietnam)"
        return self.office.label if self.office else "—"


class JobViewer(models.Model):
    """One company member who may see one job (spec 2026-12-05 §5.3)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name="viewers")
    membership = models.ForeignKey(
        "companies.CompanyMembership", on_delete=models.CASCADE, related_name="job_views"
    )
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(fields=("job", "membership"), name="job_viewer_unique"),
        )

    def __str__(self) -> str:
        return f"{self.membership.user.email} · {self.job.title}"


class ChangeKind(models.TextChoices):
    EDIT = "edit", "Edit"
    CLOSE = "close", "Close"
    REOPEN = "reopen", "Reopen"
    DELETE = "delete", "Delete"


class ChangeStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    APPROVED = "approved", "Approved"
    REJECTED = "rejected", "Rejected"
    WITHDRAWN = "withdrawn", "Withdrawn"


class JobChangeRequest(models.Model):
    """A member's proposal to change a job they may not change themselves."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name="change_requests")
    requested_by = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="job_change_requests"
    )
    kind = models.CharField(max_length=8, choices=ChangeKind.choices)
    changes = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=16, choices=ChangeStatus.choices, default=ChangeStatus.PENDING
    )
    review_note = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = (
            models.UniqueConstraint(
                fields=("job", "requested_by"),
                condition=Q(status="pending"),
                name="one_pending_change_per_requester",
            ),
        )

    def __str__(self) -> str:
        return f"{self.kind} · {self.job.title} · {self.status}"


class JobComment(models.Model):
    """One comment in a job's Q&A thread; `parent` set makes it a reply (one level only)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name="comments")
    author = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    # Which side wrote it, kept on the row so it outlives the author's account.
    from_recruiter = models.BooleanField()
    parent = models.ForeignKey(
        "self", on_delete=models.CASCADE, null=True, blank=True, related_name="replies"
    )
    body = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    hidden_at = models.DateTimeField(null=True, blank=True)
    hidden_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-id")
        indexes = (models.Index(fields=("job", "parent", "-created_at")),)

    def __str__(self) -> str:
        return f"{self.job.title} · {self.body[:40]}"


class JobAssignment(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name="assignments")
    recruiter = models.ForeignKey(
        "recruiters.RecruiterProfile", on_delete=models.CASCADE, related_name="assignments"
    )
    joined_at = models.DateTimeField(auto_now_add=True)
    left_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-joined_at", "-id")
        indexes = (
            models.Index(
                fields=("recruiter",),
                condition=Q(left_at__isnull=True),
                name="job_assign_active_recruiter",
            ),
            models.Index(
                fields=("job",),
                condition=Q(left_at__isnull=True),
                name="job_assign_active_job",
            ),
        )
        constraints = (
            models.UniqueConstraint(fields=("job", "recruiter"), name="job_assignment_unique"),
        )

    def __str__(self) -> str:
        return f"{self.recruiter.nickname} · {self.job.title}"

    @property
    def is_active(self) -> bool:
        return self.left_at is None


class JdParseStatus(models.TextChoices):
    QUEUED = "queued", "Queued"
    RUNNING = "running", "Running"
    DONE = "done", "Done"
    FAILED = "failed", "Failed"


JD_CALL_FIELDS = ("llm_model", "input_tokens", "output_tokens", "infra_failure")


class JdParse(models.Model):
    """One job description read by Claude to prefill Create new job; purged after a day."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name="jd_parses")
    uploaded_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name="jd_parses")
    file = models.FileField(upload_to="jd-parses/%Y/%m/")
    filename = models.CharField(max_length=255)
    status = models.CharField(
        max_length=8, choices=JdParseStatus.choices, default=JdParseStatus.QUEUED
    )
    fields = models.JSONField(default=dict)
    error = models.TextField(blank=True)
    # Claude's cost is kept even when its reply was unusable.
    llm_model = models.CharField(max_length=64, blank=True)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    # Not charged to the quota: Claude could not be reached or answered with an error the document
    # did not cause (`llm_retry.is_free_failure`), or the reaper failed the row. Every other end
    # counts, a soft time limit or a storage error before the call included.
    # db_default, here and below: code from before these fields still inserts rows.
    infra_failure = models.BooleanField(default=False, db_default=False)
    # Attempts already used. A message may claim the row only for the attempt it was sent for.
    attempts = models.PositiveSmallIntegerField(default=0, db_default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)
        verbose_name = "JD parse"
        indexes = (
            models.Index(fields=("company", "created_at"), name="jd_parse_company_created_idx"),
            models.Index(fields=("created_at",), name="jd_parse_created_at_idx"),
        )

    def __str__(self) -> str:
        return f"JD parse {self.pk} · {self.filename} · {self.status}"

    def mark_running(self) -> None:
        self.status = JdParseStatus.RUNNING
        self.started_at = timezone.now()
        self.save(update_fields=["status", "started_at"])

    def record_llm_usage(self, model: str, input_tokens: int, output_tokens: int) -> None:
        """Set Claude's cost; the next mark_done or mark_failed saves it."""
        self.llm_model = model
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens

    def mark_done(self, fields: dict[str, Any]) -> bool:
        return self._finish(status=JdParseStatus.DONE, fields=fields, error="")

    def mark_failed(self, error: str) -> bool:
        return self._finish(status=JdParseStatus.FAILED, error=error)

    def _finish(self, **outcome: Any) -> bool:
        """Write `outcome` with what the call cost, unless the row is no longer RUNNING, and say
        whether it was written. The first to finish wins: a worker that ends after the reaper gave
        the row up, or after it was deleted, changes nothing."""
        outcome["finished_at"] = timezone.now()
        outcome.update({name: getattr(self, name) for name in JD_CALL_FIELDS})
        written = bool(
            JdParse.objects.filter(pk=self.pk, status=JdParseStatus.RUNNING).update(**outcome)
        )
        if written:
            for name, value in outcome.items():
                setattr(self, name, value)
        return written
