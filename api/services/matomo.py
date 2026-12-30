"""
Fetch per-app visit statistics from the Matomo reporting API.
"""

from collections import Counter
from datetime import date
from typing import Any
from urllib.parse import urlsplit

import requests
from django.conf import settings

from apps.constants import APP_STATS_STORED_PATHS_COUNT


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
        {"visits", "unique_visitors", "bounce_rate", "countries", "paths"}
        where bounce_rate is a percentage, countries maps every country to its visits
        and paths maps the APP_STATS_STORED_PATHS_COUNT most viewed page paths of the app to their page views.
    """
    host = f"{subdomain}.{settings.DOMAIN}"
    segment = f"pageUrl=^https://{host}"
    summary = _call_api("VisitsSummary.get", segment, day)
    # Matomo returns an empty list for a day without visits
    if not summary or not _to_int(summary["nb_visits"]):
        return None

    countries = _call_api("UserCountry.getCountry", segment, day, filter_limit=-1)
    # Matomo's page report groups paths of all apps together, as they share one site, so count them from the visits
    # log, which has full URLs. Query strings are left out, as they can contain tokens or personal data.
    visits_log = _call_api("Live.getLastVisitsDetails", segment, day, filter_limit=-1)
    paths = Counter(
        urlsplit(action["url"]).path or "/"
        for visit in visits_log
        for action in visit["actionDetails"]
        if action.get("type") == "action" and urlsplit(action.get("url") or "").netloc == host
    )
    return {
        "visits": _to_int(summary["nb_visits"]),
        "unique_visitors": _to_int(summary.get("nb_uniq_visitors")),
        "bounce_rate": _to_int(summary.get("bounce_rate")),
        "countries": {row["label"]: int(row["nb_visits"]) for row in countries},
        # Limit the paths counted to this constant of 100
        "paths": dict(paths.most_common(APP_STATS_STORED_PATHS_COUNT)),
    }
