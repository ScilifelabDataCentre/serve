"""Visit statistics of an app, summed from its AppDailyStats rows, for the app analytics card on the details page."""

from datetime import date
from typing import Any

from pydantic import BaseModel, NonNegativeInt


class TopItem(BaseModel):
    """A country or page path with its count: visits for a country, page views for a path."""

    name: str
    count: NonNegativeInt
    percent: NonNegativeInt


class AppStatsSummary(BaseModel):
    """The visit statistics of an app over one day or a period."""

    unique_visitors: NonNegativeInt | None
    top_countries: list[TopItem]
    top_paths: list[TopItem] | None = None


class DailyAppStats(AppStatsSummary):
    """The visit statistics of an app on one day."""

    date: date


class AppStats(BaseModel):
    """The visit statistics of an app over a period of days, and on each of those days."""

    period_days: int
    start_date: date
    end_date: date
    period: AppStatsSummary
    daily: list[DailyAppStats]

    @property
    def max_daily_unique_visitors(self) -> int:
        """The unique visitors of the busiest day, to which the card scales the height of each day's bar."""
        return max((day.unique_visitors or 0 for day in self.daily), default=0)

    def client_data(self) -> dict[str, Any]:
        """The statistics of the period and of each day, as JSON-compatible data for the card's script."""
        return self.model_dump(mode="json", include={"period", "daily"})
