import uuid
from collections import defaultdict

import django.db.models.deletion
from django.db import migrations, models


def share_with_their_team(apps, schema_editor):
    """Spec 2026-12-05 §5.3: every job keeps the audience it had. A job with a team lists that
    team, and every member seated in the team becomes one of its viewers, so nobody sees more
    or less than before. A job with no team gets nothing (only admins saw it, by role).

    Closed and deleted jobs are copied too: a job can be reopened or restored. Admins are
    skipped even if a seat of theirs had a team: they see every job by role, and a viewer is
    never an admin. Locked members are copied like the rest; they keep their seat and team.
    """
    Job = apps.get_model("jobs", "Job")
    JobViewer = apps.get_model("jobs", "JobViewer")
    CompanyMembership = apps.get_model("companies", "CompanyMembership")
    JobTeam = Job.teams.through

    members_by_team = defaultdict(list)
    seats = (
        CompanyMembership.objects.filter(team_id__isnull=False)
        .exclude(role="admin")
        .values_list("team_id", "pk")
    )
    for team_id, membership_id in seats.iterator():
        members_by_team[team_id].append(membership_id)

    links, viewers = [], []
    for job_id, team_id in Job.objects.filter(team_id__isnull=False).values_list("pk", "team_id"):
        links.append(JobTeam(job_id=job_id, team_id=team_id))
        viewers.extend(
            JobViewer(job_id=job_id, membership_id=membership_id)
            for membership_id in members_by_team[team_id]
        )
    JobTeam.objects.bulk_create(links, batch_size=1000)
    JobViewer.objects.bulk_create(viewers, batch_size=1000)


def forget_viewers(apps, schema_editor):
    """Back to one team per job: `Job.team` was never changed, so the copies just go."""
    Job = apps.get_model("jobs", "Job")
    apps.get_model("jobs", "JobViewer").objects.all().delete()
    Job.teams.through.objects.all().delete()


class Migration(migrations.Migration):
    dependencies = [
        ("companies", "0005_membership_team_constraint"),
        ("jobs", "0013_questions_become_comments"),
    ]

    operations = [
        migrations.CreateModel(
            name="JobViewer",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("added_at", models.DateTimeField(auto_now_add=True)),
                (
                    "job",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="viewers",
                        to="jobs.job",
                    ),
                ),
                (
                    "membership",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="job_views",
                        to="companies.companymembership",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("job", "membership"), name="job_viewer_unique")
                ],
            },
        ),
        migrations.AddField(
            model_name="job",
            name="teams",
            field=models.ManyToManyField(
                blank=True, related_name="shared_jobs", to="companies.team"
            ),
        ),
        migrations.RunPython(share_with_their_team, forget_viewers),
    ]
