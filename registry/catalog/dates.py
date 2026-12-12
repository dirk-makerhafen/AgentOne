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
_MIN_PLAUSIBLE_EPOCH = 315532800  # 1980-01-01
_MAX_PLAUSIBLE_EPOCH = 4102444800  # 2100-01-01


def parse_timestamp(value: Any) -> date | None:
    """Parse an epoch timestamp in seconds or milliseconds (OpenAI ``created``)."""
    if value in (None, "", [], {}) or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    if number > 10_000_000_000:  # milliseconds
        number /= 1000
    if not _MIN_PLAUSIBLE_EPOCH <= number <= _MAX_PLAUSIBLE_EPOCH:
        return None
    try:
        return datetime.fromtimestamp(number, timezone.utc).date()
    except (OverflowError, OSError, ValueError):
        return None


def is_constant_model_list_field(items: list[Mapping[str, Any]], field: str) -> bool:
    """True when every entry repeats one ``created``/``updated`` value.

    Provider model lists frequently echo a placeholder timestamp (or the fetch
    time) on every row.  Treat such a value as absent rather than as a release
    date, so it neither drops unrelated models nor churns timestamps.
    """
    values = {
        str(item.get(field)).strip()
        for item in items
        if item.get(field) not in (None, "", 0)
    }
    return len(items) > 1 and len(values) == 1


def model_list_dates(
    item: Mapping[str, Any],
    *,
    use_created: bool = True,
) -> dict[str, str]:
    """Derive canonical catalog dates from one provider ``/models`` entry.

    Explicit ``release_date``/``last_updated``/``knowledge`` fields win.
    Otherwise the OpenAI-style ``created`` epoch timestamp is used as the
    release date (when not detected as a repeated placeholder).  A generic
    ``updated`` timestamp is deliberately ignored: on model-list endpoints it
    usually means "provider refreshed this row", not "the model was updated",
    and treating it as ``last_updated`` would defeat the age cutoff.
    """
    release = item.get("release_date") or item.get("date") or item.get("publish_time")
    if not release and use_created:
        created = parse_timestamp(item.get("created"))
        release = created.isoformat() if created else None

    last_updated = item.get("last_updated")
    knowledge = (
        item.get("knowledge_cutoff")
        or item.get("knowledge")
        or item.get("cutoff_date")
    )

    dates = {
        "release_date": release,
        "last_updated": last_updated,
        "knowledge_cutoff": knowledge,
    }
    return {key: str(value) for key, value in dates.items() if value not in (None, "")}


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
