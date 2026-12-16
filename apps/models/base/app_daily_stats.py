from django.db import models


class AppDailyStats(models.Model):
    """Visit statistics of one app subdomain for one day, fetched from Matomo. Days without visits have no row."""

    subdomain = models.CharField(max_length=53)
    date = models.DateField()
    visits = models.PositiveIntegerField()
    unique_visitors = models.PositiveIntegerField(null=True, blank=True)
    bounce_rate = models.PositiveSmallIntegerField(null=True, blank=True, help_text="Percentage of one-page visits")
    countries = models.JSONField(default=dict, blank=True, help_text="Visits per country")
    paths = models.JSONField(default=dict, blank=True, help_text="Page views per page path of the app")

    def __str__(self):
        return f"{self.subdomain} {self.date}: {self.visits} visits"

    class Meta:
        verbose_name = "App daily stats"
        verbose_name_plural = "App daily stats"
        constraints = [models.UniqueConstraint(fields=["subdomain", "date"], name="unique_app_daily_stats")]
