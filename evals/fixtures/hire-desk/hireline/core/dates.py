"""Calendar helpers."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta

from hireline.core.errors import ValidationError


def parse_date(text: object, field: str = "date") -> date:
    if isinstance(text, str) and len(text) == 10:
        try:
            return date.fromisoformat(text)
        except ValueError:
            pass
    raise ValidationError(f"{field} must be a date as YYYY-MM-DD")


def parse_month(text: object) -> tuple[int, int]:
    first = parse_date(f"{text}-01", "month")
    return first.year, first.month


@dataclass(frozen=True)
class Period:
    """A half-open range of days: `start` is in it, `end` is not."""

    start: date
    end: date

    @property
    def days(self) -> int:
        return (self.end - self.start).days

    def __iter__(self) -> Iterator[date]:
        day = self.start
        while day < self.end:
            yield day
            day += timedelta(days=1)

    def __contains__(self, day: date) -> bool:
        return self.start <= day < self.end

    def padded(self, extra_days: int) -> Period:
        return Period(self.start, self.end + timedelta(days=extra_days))
