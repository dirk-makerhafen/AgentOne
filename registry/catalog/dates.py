"""Calendar-month date cutoffs for generated catalog records.

Both builders drop a model when either its age or its knowledge date is older
than the configured number of months.  A missing date is kept: absence of data
is not evidence that a model is old.  Dates may be ``YYYY``, ``YYYY-MM`` or
``YYYY-MM-DD``; the first of the stated period is used for comparison.
"""

from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timezone
from typing import Any, Mapping

DEFAULT_AGE_CUTOFF_MONTHS = 18
DEFAULT_KNOWLEDGE_CUTOFF_MONTHS = 24

AGE_DATE_FIELDS = ("release_date", "last_updated")
KNOWLEDGE_DATE_FIELDS = ("knowledge_cutoff", "knowledge")

_YEAR = re.compile(r"^(\d{4})$")
_YEAR_MONTH = re.compile(r"^(\d{4})-(\d{1,2})$")
_YEAR_MONTH_DAY = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")


def parse_date(value: Any) -> date | None:
    """Parse a catalog date into a ``date``; return ``None`` when absent/invalid."""
    if value in (None, "", [], {}):
        return None
    text = str(value).strip()
    if "T" in text:  # tolerate full ISO timestamps
        text = text.split("T", 1)[0]
    match = _YEAR_MONTH_DAY.match(text)
    if match:
        year, month, day = (int(part) for part in match.groups())
    else:
        match = _YEAR_MONTH.match(text)
        if match:
            year, month = (int(part) for part in match.groups())
            day = 1
        else:
            match = _YEAR.match(text)
            if not match:
                return None
            year, month, day = int(match.group(1)), 1, 1
    try:
        return date(year, month, day)
    except ValueError:
        return None


def subtract_months(day: date, months: int) -> date:
    """Return *day* minus calendar months, clamping to the target month's end."""
    index = day.year * 12 + day.month - 1 - months
    year, month_index = divmod(index, 12)
    month = month_index + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def cutoff_date(months: int | None, today: date | None = None) -> date | None:
    """Cutoff boundary for *months*; ``None`` or <= 0 disables the check."""
    if months is None or months <= 0:
        return None
    reference = today or datetime.now(timezone.utc).date()
    return subtract_months(reference, months)


def _newest(record: Mapping[str, Any], fields: tuple[str, ...]) -> date | None:
    dates = [parsed for field in fields if (parsed := parse_date(record.get(field)))]
    return max(dates) if dates else None


def too_old(
    record: Mapping[str, Any],
    *,
    age_cutoff: int | None = DEFAULT_AGE_CUTOFF_MONTHS,
    knowledge_cutoff: int | None = DEFAULT_KNOWLEDGE_CUTOFF_MONTHS,
    today: date | None = None,
) -> bool:
    """True when either the newest age date or the knowledge date is too old."""
    age_boundary = cutoff_date(age_cutoff, today)
    if age_boundary is not None:
        age = _newest(record, AGE_DATE_FIELDS)
        if age is not None and age < age_boundary:
            return True

    knowledge_boundary = cutoff_date(knowledge_cutoff, today)
    if knowledge_boundary is not None:
        knowledge = _newest(record, KNOWLEDGE_DATE_FIELDS)
        if knowledge is not None and knowledge < knowledge_boundary:
            return True
    return False
