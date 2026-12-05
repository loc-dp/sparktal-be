from django.db import migrations
from django.db.models import OuterRef, Subquery


def give_each_job_its_first_team(apps, schema_editor):
    """Back to one team per job: the first of its teams by name, none if it has none.

    The column comes back empty first (the reverse of `RemoveField`). Who was ticked is not
    lost on the way back: `JobViewer` and `Job.teams` stay until 0014 is reversed too.
    """
    Job = apps.get_model("jobs", "Job")
    first = (
        Job.teams.through.objects.filter(job_id=OuterRef("pk"))
        .order_by("team__name", "team_id")
        .values("team_id")[:1]
    )
    Job.objects.update(team_id=Subquery(first))


class Migration(migrations.Migration):
    """Spec 2026-12-05 §5.3: a job's teams are `Job.teams`; the one-team column goes."""

    dependencies = [
        ("jobs", "0014_job_viewers"),
    ]

    operations = [
        # Nothing to do on the way forward: 0014 already copied every job's team to `teams`.
        migrations.RunPython(migrations.RunPython.noop, give_each_job_its_first_team),
        migrations.RemoveField(
            model_name="historicaljob",
            name="team",
        ),
        migrations.RemoveField(
            model_name="job",
            name="team",
        ),
    ]
