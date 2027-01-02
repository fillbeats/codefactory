"""A branch that hires gear out."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone


@dataclass(frozen=True)
class Depot:
    id: str
    name: str
    utc_offset_minutes: int
    tax_bp: int
    delivery_cents: int
    turnaround_days: int = 1
    closed_weekdays: tuple[int, ...] = ()  # Monday is 0
    holidays: tuple[date, ...] = ()

    @property
    def tz(self) -> timezone:
        return timezone(timedelta(minutes=self.utc_offset_minutes))

    def local_date(self, instant: datetime) -> date:
        return instant.astimezone(self.tz).date()

    def is_open(self, day: date) -> bool:
        return day.weekday() not in self.closed_weekdays and day not in self.holidays
