from django.conf import settings
from django.db import migrations, models

INDEX = "notifications_notification_user_id_b5e8c0ff"


class Migration(migrations.Migration):
    """Drop the index Django made for `Notification.user`: `notifications_user_recent` and the
    unread-key constraint both start with the user.

    Only the index is touched. The SQL Django writes for this `AlterField` also drops the foreign
    key and adds it again, which checks every row while writes to users wait. The drop is
    CONCURRENTLY, so reads and writes go on; one that is interrupted just runs again.
    """

    # `DROP INDEX CONCURRENTLY` cannot run inside a transaction.
    atomic = False

    dependencies = [("notifications", "0001_initial")]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AlterField(
                    model_name="notification",
                    name="user",
                    field=models.ForeignKey(
                        db_index=False,
                        on_delete=models.CASCADE,
                        related_name="notifications",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            database_operations=[
                migrations.RunSQL(
                    sql=f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX};",
                    # A build that was interrupted leaves an invalid index of the same name.
                    reverse_sql=[
                        f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX};",
                        f"CREATE INDEX CONCURRENTLY {INDEX} "
                        "ON notifications_notification (user_id);",
                    ],
                ),
            ],
        ),
    ]
