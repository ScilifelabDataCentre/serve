"""
Fetch per-app visit statistics from the Matomo reporting API.
"""

from datetime import date
from typing import Any

import requests
from django.conf import settings


def _call_api(method: str, segment: str, day: date, **params):
    """Call a Matomo API method for one day and return its report."""
    data = {
        "module": "API",
        "format": "JSON",
        "method": method,
        "idSite": settings.MATOMO_SITE_ID,
        "period": "day",
        "date": day.isoformat(),
        "segment": segment,
        "token_auth": settings.MATOMO_TOKEN,
        **params,
    }
    response = requests.post(f"{settings.MATOMO_URL.rstrip('/')}/index.php", data=data, timeout=60)
    response.raise_for_status()
    result = response.json()
    if isinstance(result, dict) and result.get("result") == "error":
        raise RuntimeError(f"Matomo {method} failed: {result.get('message')}")
    return result


def _to_int(value) -> int | None:
    """Matomo numbers can be strings, and bounce_rate is a percentage like "45%"."""
    return None if value in (None, "") else int(str(value).rstrip("%"))


def fetch_daily_app_stats(subdomain: str, day: date) -> dict[str, Any] | None:
    """
    Fetch the visit stats of one app subdomain for one day.

    Returns None if the app had no visits that day. Raises an exception if Matomo fails or returns data that is not
    valid.

    Returns:
        {"visits", "unique_visitors", "avg_visit_seconds", "bounce_rate", "countries"}
        where bounce_rate is a percentage and countries maps country name to visits (top 10).
    """
    segment = f"pageUrl=^https://{subdomain}.{settings.MATOMO_APP_DOMAIN}"
    summary = _call_api("VisitsSummary.get", segment, day)
    # Matomo returns an empty list for a day without visits
    if not summary or not _to_int(summary["nb_visits"]):
        return None

    countries = _call_api("UserCountry.getCountry", segment, day, filter_limit=10)
    return {
        "visits": _to_int(summary["nb_visits"]),
        "unique_visitors": _to_int(summary.get("nb_uniq_visitors")),
        "avg_visit_seconds": _to_int(summary.get("avg_time_on_site")),
        "bounce_rate": _to_int(summary.get("bounce_rate")),
        "countries": {row["label"]: int(row["nb_visits"]) for row in countries},
    }
