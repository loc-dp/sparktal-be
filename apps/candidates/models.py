import uuid
from typing import Any, ClassVar

from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex, OpClass
from django.contrib.postgres.search import SearchVector, SearchVectorField
from django.db import models
from django.db.models import F, Index, Q, Value
from django.utils import timezone
from phonenumber_field.modelfields import PhoneNumberField
from simple_history.models import HistoricalRecords

from apps.accounts.models import User
from apps.candidates.duplicates import identity_hashes, normalise_name
from apps.candidates.parsing import MAX_YEARS
from apps.candidates.stages import check_transition
from apps.companies.models import Location
from apps.core.search import Fold
from apps.jobs.models import Job
from apps.recruiters.models import RecruiterProfile


class Stage(models.TextChoices):
    SHORTLISTED = "shortlisted", "Shortlisted"
    NEW = "new", "New applicant"
    SCREEN = "screen", "Screen"
    INTERVIEW = "interview", "Interview"
    OFFER = "offer", "Offer"
    ONBOARDED = "onboarded", "Onboarded"
    REJECTED = "rejected", "Rejected"


class RejectReason(models.TextChoices):
    EXPERIENCE = "experience", "Lacks the main experience"
    SALARY = "salary", "Salary outside the band"
    LOCATION = "location", "Wrong location"
    BETTER_FIT = "better_fit", "A better-fit candidate is already in"
    OTHER = "other", "Other reason"
    DUPLICATE = "duplicate", "Duplicate submission"


SEARCH_CONFIG = "simple"


HASH_SOURCE_FIELDS = frozenset({"email", "phone", "full_name", "dob"})
SEARCH_SOURCE_FIELDS = frozenset({"full_name", "current_title", "skills", "notes", "client_note"})


class Candidate(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(RecruiterProfile, on_delete=models.CASCADE, related_name="candidates")
    full_name = models.CharField(max_length=120)
    current_title = models.CharField(max_length=160, blank=True)
    email = models.EmailField(blank=True)
    phone = PhoneNumberField(blank=True)
    dob = models.DateField(null=True, blank=True)
    location = models.CharField(max_length=8, choices=Location.choices, blank=True)
    is_expat = models.BooleanField(default=False)
    languages = ArrayField(models.CharField(max_length=24), default=list, blank=True)
    skills = ArrayField(models.CharField(max_length=40), default=list, blank=True)
    years_experience = models.PositiveSmallIntegerField(null=True, blank=True)
    current_salary = models.DecimalField(max_digits=15, decimal_places=0, null=True, blank=True)
    expected_salary = models.DecimalField(max_digits=15, decimal_places=0, null=True, blank=True)
    cv_file = models.FileField(upload_to="pool-cvs/%Y/%m/", null=True, blank=True)
    cv_filename = models.CharField(max_length=255, blank=True)
    notes = models.TextField(blank=True)
    # What the recruiter would tell a client about this person. Kept in their pool only: a sent
    # CV carries its own consultant_note, so editing this never changes a submission.
    client_note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    search_vector = SearchVectorField(null=True)
    email_hash = models.CharField(max_length=64, blank=True, db_index=True)
    phone_hash = models.CharField(max_length=64, blank=True, db_index=True)
    name_dob_hash = models.CharField(max_length=64, blank=True, db_index=True)

    class Meta:
        ordering = ("full_name",)
        indexes: ClassVar[list[Index] | tuple[Index, ...]] = [
            GinIndex(fields=["search_vector"], name="candidate_search_gin"),
            GinIndex(
                OpClass(Fold(F("full_name")), name="gin_trgm_ops"), name="cand_name_fold_trgm"
            ),
            GinIndex(
                OpClass(Fold(F("current_title")), name="gin_trgm_ops"), name="cand_title_fold_trgm"
            ),
            GinIndex(fields=["skills"], name="candidate_skills_gin"),
        ]
        # The serializer says why; these stop admin, shell and imports from storing nonsense.
        constraints = (
            models.CheckConstraint(
                condition=Q(years_experience__lte=MAX_YEARS), name="candidate_years_in_range"
            ),
            models.CheckConstraint(
                condition=Q(current_salary__gte=0), name="candidate_current_salary_not_negative"
            ),
            models.CheckConstraint(
                condition=Q(expected_salary__gte=0), name="candidate_expected_salary_not_negative"
            ),
        )

    def __str__(self) -> str:
        return self.full_name

    def save(self, *args: Any, **kwargs: Any) -> None:
        update_fields = kwargs.get("update_fields")
        recompute_hashes = update_fields is None or bool(
            HASH_SOURCE_FIELDS.intersection(update_fields)
        )
        recompute_search = update_fields is None or bool(
            SEARCH_SOURCE_FIELDS.intersection(update_fields)
        )
        if recompute_hashes:
            for column, digest in identity_hashes(self).items():
                setattr(self, column, digest)
            if update_fields is not None:
                kwargs["update_fields"] = {
                    *update_fields,
                    "email_hash",
                    "phone_hash",
                    "name_dob_hash",
                }
        super().save(*args, **kwargs)
        if recompute_search:
            Candidate.objects.filter(pk=self.pk).update(
                search_vector=SearchVector(Value(self.searchable_text()), config=SEARCH_CONFIG)
            )

    def searchable_text(self) -> str:
        raw = " ".join(
            part
            for part in (
                self.full_name,
                self.current_title,
                " ".join(self.skills),
                self.notes,
                self.client_note,
            )
            if part
        )
        return normalise_name(raw)


class Application(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(Job, on_delete=models.PROTECT, related_name="applications")
    candidate = models.ForeignKey(Candidate, on_delete=models.PROTECT, related_name="applications")
    recruiter = models.ForeignKey(
        RecruiterProfile, on_delete=models.PROTECT, related_name="applications"
    )
    stage = models.CharField(max_length=16, choices=Stage.choices, default=Stage.NEW)
    cv_file = models.FileField(upload_to="cvs/%Y/%m/")
    cv_filename = models.CharField(max_length=255)
    submitted_at = models.DateTimeField(default=timezone.now)
    stage_changed_at = models.DateTimeField(default=timezone.now)
    rejected_reason = models.TextField(blank=True)
    # Null, not "", means nobody gave a code: rows rejected before codes existed, and recruiters
    # rejecting by hand.
    rejected_reason_code = models.CharField(  # noqa: DJ001
        max_length=16, choices=RejectReason.choices, null=True, blank=True
    )
    offer_expires_on = models.DateField(null=True, blank=True)
    is_duplicate = models.BooleanField(default=False)
    duplicate_of = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="duplicates"
    )
    reason_for_leaving = models.TextField(blank=True)
    motivation = models.TextField(blank=True)
    other_notes = models.TextField(blank=True)
    consultant_note = models.TextField(blank=True)
    duplicate_review_requested_at = models.DateTimeField(null=True, blank=True)
    duplicate_review_requested_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    history = HistoricalRecords()

    class Meta:
        ordering = ("-submitted_at",)
        indexes = (
            models.Index(fields=("job", "stage"), name="app_job_stage_idx"),
            models.Index(fields=("job", "-submitted_at"), name="app_job_submitted_idx"),
            models.Index(fields=("recruiter", "-submitted_at"), name="app_recruiter_submitted_idx"),
            models.Index(fields=("submitted_at",), name="app_submitted_at_idx"),
            models.Index(
                fields=("offer_expires_on",),
                condition=Q(stage="offer"),
                name="app_offer_expires_idx",
            ),
        )
        constraints = (
            models.UniqueConstraint(fields=("job", "candidate"), name="unique_application"),
        )

    def __str__(self) -> str:
        return f"{self.candidate.full_name} → {self.job.title}"

    def move_to(self, stage: str, **fields: Any) -> None:
        """Change the stage in one save, together with any `fields` that belong to the move.
        Raises InvalidTransition, with nothing changed, for a move `TRANSITIONS` does not have."""
        check_transition(self.stage, stage)
        self._save_stage(stage, fields)

    def restore_stage(self, stage: str, **fields: Any) -> None:
        """`move_to` without the transition check: only for an undo, which goes backwards."""
        self._save_stage(stage, fields)

    def _save_stage(self, stage: str, fields: dict[str, Any]) -> None:
        self.stage = stage
        self.stage_changed_at = timezone.now()
        for name, value in fields.items():
            setattr(self, name, value)
        self.save(update_fields=["stage", "stage_changed_at", *fields])

    def reject(self, reason: str, code: str | None = None) -> None:
        check_transition(self.stage, Stage.REJECTED)
        self.stage = Stage.REJECTED
        self.rejected_reason = reason
        self.rejected_reason_code = code
        self.stage_changed_at = timezone.now()
        self.save(
            update_fields=["stage", "rejected_reason", "rejected_reason_code", "stage_changed_at"]
        )


class CvParseStatus(models.TextChoices):
    QUEUED = "queued", "Queued"
    RUNNING = "running", "Running"
    DONE = "done", "Done"
    FAILED = "failed", "Failed"


class CvParseReader(models.TextChoices):
    CLAUDE = "claude", "Claude"
    RULES = "rules", "Rules"


CALL_FIELDS = ("llm_model", "input_tokens", "output_tokens", "infra_failure")


class CvParse(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(RecruiterProfile, on_delete=models.CASCADE, related_name="cv_parses")
    file = models.FileField(upload_to="cv-parses/%Y/%m/")
    filename = models.CharField(max_length=255)
    status = models.CharField(
        max_length=8, choices=CvParseStatus.choices, default=CvParseStatus.QUEUED
    )
    fields = models.JSONField(default=dict)
    error = models.TextField(blank=True)
    # Which reader produced `fields`; blank while running or when nothing could read the file.
    reader = models.CharField(max_length=8, choices=CvParseReader.choices, blank=True)
    # Claude's cost is kept even when its reply was unusable and the rules took over.
    llm_model = models.CharField(max_length=64, blank=True)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    # sha256 of the upload, so the same recruiter re-uploading the same file reuses its read.
    file_sha256 = models.CharField(max_length=64, blank=True)
    # Copied from an earlier parse of the same file: no file stored, no Claude call made.
    reused = models.BooleanField(default=False)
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
        indexes = (
            models.Index(
                fields=("owner", "file_sha256", "-created_at"), name="cv_parse_owner_sha_idx"
            ),
            models.Index(fields=("created_at",), name="cv_parse_created_at_idx"),
        )

    def __str__(self) -> str:
        return f"CV parse {self.pk} · {self.filename} · {self.status}"

    def mark_running(self) -> None:
        self.status = CvParseStatus.RUNNING
        self.started_at = timezone.now()
        self.save(update_fields=["status", "started_at"])

    def record_llm_usage(self, model: str, input_tokens: int, output_tokens: int) -> None:
        """Set Claude's cost; the next mark_done or mark_failed saves it."""
        self.llm_model = model
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens

    def mark_done(self, fields: dict[str, Any], reader: str) -> bool:
        return self._finish(status=CvParseStatus.DONE, fields=fields, reader=reader, error="")

    def mark_failed(self, error: str) -> bool:
        return self._finish(status=CvParseStatus.FAILED, error=error)

    def _finish(self, **outcome: Any) -> bool:
        """Write `outcome` with what the call cost, unless the row is no longer RUNNING, and say
        whether it was written. The first to finish wins: a worker that ends after the reaper gave
        the row up, or after it was deleted, changes nothing."""
        outcome["finished_at"] = timezone.now()
        outcome.update({name: getattr(self, name) for name in CALL_FIELDS})
        written = bool(
            CvParse.objects.filter(pk=self.pk, status=CvParseStatus.RUNNING).update(**outcome)
        )
        if written:
            for name, value in outcome.items():
                setattr(self, name, value)
        return written
