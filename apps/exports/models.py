import uuid
from typing import Any

from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.utils import timezone

from apps.accounts.models import User
from apps.exports.constants import EXPORT_TTL
from apps.jobs.models import Job


class CvExportStatus(models.TextChoices):
    QUEUED = "queued", "Queued"
    RUNNING = "running", "Running"
    DONE = "done", "Done"
    FAILED = "failed", "Failed"


class CvExport(models.Model):
    """One asynchronous request to package CV files for a job."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name="cv_exports")
    requested_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name="cv_exports")
    application_ids = ArrayField(
        models.UUIDField(),
        default=list,
        blank=True,
        help_text="Empty means every application of the job that is not rejected.",
    )
    status = models.CharField(
        max_length=8, choices=CvExportStatus.choices, default=CvExportStatus.QUEUED
    )
    file = models.FileField(upload_to="cv-exports/%Y/%m/", null=True, blank=True)
    file_count = models.PositiveIntegerField(default=0)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # When a worker claimed it. Empty: still queued, or claimed by code from before this field.
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    downloaded_at = models.DateTimeField(null=True, blank=True)
    downloaded_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    class Meta:
        ordering = ("-created_at",)
        indexes = (models.Index(fields=["status", "expires_at"]),)

    def __str__(self) -> str:
        return f"CV export {self.pk} · {self.job.title} · {self.status}"

    @property
    def is_expired(self) -> bool:
        return self.expires_at is not None and timezone.now() >= self.expires_at

    def mark_running(self) -> None:
        self.status = CvExportStatus.RUNNING
        self.started_at = timezone.now()
        self.save(update_fields=["status", "started_at"])

    def mark_done(self, *, file_count: int) -> bool:
        now = timezone.now()
        return self._finish(
            status=CvExportStatus.DONE,
            file=self.file.name,
            file_count=file_count,
            finished_at=now,
            expires_at=now + EXPORT_TTL,
        )

    def mark_failed(self, error: str) -> bool:
        now = timezone.now()
        return self._finish(
            status=CvExportStatus.FAILED,
            error=error,
            finished_at=now,
            expires_at=now + EXPORT_TTL,  # so the purge finds the row
        )

    def _finish(self, **outcome: Any) -> bool:
        """Write `outcome` unless the row already has one, or is gone, and say whether it was
        written. The first to finish wins: a build that ends after the reaper gave it up changes
        nothing."""
        written = bool(
            CvExport.objects.filter(
                pk=self.pk, status__in=[CvExportStatus.QUEUED, CvExportStatus.RUNNING]
            ).update(**outcome)
        )
        if written:
            for name, value in outcome.items():
                setattr(self, name, value)
        return written
