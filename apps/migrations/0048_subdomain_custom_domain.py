from django.db import migrations, models

from apps.models.base.subdomain import validate_custom_domain


class Migration(migrations.Migration):
    dependencies = [
        ("apps", "0047_app_environment_variables"),
    ]

    operations = [
        migrations.AddField(
            model_name="subdomain",
            name="custom_domain",
            field=models.CharField(
                blank=True,
                help_text=(
                    "Optional custom domain routed to this app, e.g. my-app.org (www.my-app.org is added "
                    "automatically). DNS for both must point to the Serve gateway. Saving redeploys the app."
                ),
                max_length=249,
                null=True,
                unique=True,
                validators=[validate_custom_domain],
            ),
        ),
    ]
