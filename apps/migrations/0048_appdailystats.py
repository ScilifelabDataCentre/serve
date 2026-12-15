from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("apps", "0047_app_environment_variables"),
        ("django_celery_beat", "__first__"),
    ]

    operations = [
        migrations.CreateModel(
            name="AppDailyStats",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("subdomain", models.CharField(max_length=53)),
                ("date", models.DateField()),
                ("visits", models.PositiveIntegerField()),
                ("unique_visitors", models.PositiveIntegerField(blank=True, null=True)),
                ("avg_visit_seconds", models.PositiveIntegerField(blank=True, null=True)),
                (
                    "bounce_rate",
                    models.PositiveSmallIntegerField(blank=True, help_text="Percentage of one-page visits", null=True),
                ),
                ("countries", models.JSONField(blank=True, default=dict, help_text="Visits per country, top 10")),
            ],
            options={
                "verbose_name": "App daily stats",
                "verbose_name_plural": "App daily stats",
                "constraints": [models.UniqueConstraint(fields=("subdomain", "date"), name="unique_app_daily_stats")],
            },
        ),
        # The monthly Loki task is removed from the code and the fixtures; also remove its schedule from the database.
        migrations.RunSQL(
            "DELETE FROM django_celery_beat_periodictask WHERE name = 'update_monthly_app_ip_counts';",
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
