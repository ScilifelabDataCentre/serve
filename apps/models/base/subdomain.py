import re

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

# Lowercase FQDN: labels of 1-63 chars (a-z, 0-9, hyphen, not starting/ending with hyphen), alphabetic TLD.
CUSTOM_DOMAIN_REGEX = re.compile(r"^(?!-)(?:[a-z0-9-]{1,63}(?<!-)\.)+[a-z]{2,63}$")
# Leave room for the "www." prefix that is added automatically (max hostname length is 253).
CUSTOM_DOMAIN_MAX_LENGTH = 249


def validate_custom_domain(value):
    if not CUSTOM_DOMAIN_REGEX.match(value):
        raise ValidationError("Enter a lowercase domain name without scheme or path, e.g. my-app.org.")
    if value.startswith("www."):
        raise ValidationError("Enter the apex domain without 'www.'; www.<domain> is added automatically.")
    serve_domain = settings.DOMAIN.lower()
    if value == serve_domain or value.endswith(f".{serve_domain}"):
        raise ValidationError(f"Custom domain cannot be {serve_domain} or one of its subdomains.")


class Subdomain(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    subdomain = models.CharField(max_length=53, unique=True)
    project = models.ForeignKey(settings.PROJECTS_MODEL, on_delete=models.CASCADE, null=True, blank=True)
    is_created_by_user = models.BooleanField(default=False)
    custom_domain = models.CharField(
        max_length=CUSTOM_DOMAIN_MAX_LENGTH,
        unique=True,
        null=True,
        blank=True,
        validators=[validate_custom_domain],
        help_text=(
            "Optional custom domain routed to this app, e.g. my-app.org (www.my-app.org is added automatically). "
            "DNS for both must point to the Serve gateway. Saving redeploys the app."
        ),
    )

    def __str__(self):
        project_name = self.project.name if self.project else "no project"
        return str(self.subdomain) + f" ({project_name})"

    def to_dict(self):
        return {
            "subdomain": self.subdomain,
        }

    class Meta:
        verbose_name = "Subdomain"
        verbose_name_plural = "Subdomains"
