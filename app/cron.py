"""Five-field cron expression parsing and next-occurrence computation.

Supported syntax (Vixie-cron compatible subset):

- ``*`` wildcard, ``a-b`` ranges, ``a,b,c`` lists, ``*/n`` / ``a-b/n`` steps
- Month names ``JAN``..``DEC`` and weekday names ``SUN``..``SAT``
- Weekday ``0`` and ``7`` both mean Sunday
- Aliases: ``@hourly``, ``@daily``, ``@midnight``, ``@weekly``,
  ``@monthly``, ``@yearly``, ``@annually``

Day matching follows the classic cron rule: when *both* day-of-month and
day-of-week are restricted (not ``*``), a day matches if *either* field
matches. When only one is restricted, that one must match.

All datetimes are naive UTC; the caller is responsible for timezone
conversion. Seconds are not supported: occurrences are minute-aligned.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

ALIASES = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
}

MONTH_NAMES = {
    name: i + 1
    for i, name in enumerate(
        ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
         "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
    )
}
WEEKDAY_NAMES = {
    name: i
    for i, name in enumerate(["SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"])
}

# (min, max, names) per field: minute, hour, day-of-month, month, day-of-week
_FIELDS = [
    (0, 59, {}),
    (0, 23, {}),
    (1, 31, {}),
    (1, 12, MONTH_NAMES),
    (0, 7, WEEKDAY_NAMES),
]
_FIELD_LABELS = ["minute", "hour", "day-of-month", "month", "day-of-week"]


class CronError(ValueError):
    """Raised for an invalid or impossible cron expression."""


@dataclass(frozen=True)
class CronExpr:
    minutes: frozenset[int]
    hours: frozenset[int]
    days_of_month: frozenset[int]
    months: frozenset[int]
    days_of_week: frozenset[int]  # 0=Sunday .. 6=Saturday
    dom_restricted: bool
    dow_restricted: bool
    source: str

    def _day_matches(self, day: datetime) -> bool:
        if day.month not in self.months:
            return False
        dom_ok = day.day in self.days_of_month
        # Python: Monday=0..Sunday=6. Cron: Sunday=0..Saturday=6.
        cron_dow = (day.weekday() + 1) % 7
        dow_ok = cron_dow in self.days_of_week
        if self.dom_restricted and self.dow_restricted:
            return dom_ok or dow_ok
        if self.dom_restricted:
            return dom_ok
        if self.dow_restricted:
            return dow_ok
        return True

    def matches(self, moment: datetime) -> bool:
        return (
            moment.minute in self.minutes
            and moment.hour in self.hours
            and self._day_matches(moment)
        )

    def next_after(self, moment: datetime) -> datetime:
        """First occurrence strictly after ``moment`` (minute-aligned).

        Searches day by day (not minute by minute), so yearly and
        leap-day schedules resolve in a few thousand iterations.
        Raises :class:`CronError` if nothing matches within 8 years,
        which covers the full leap-year cycle and catches impossible
        expressions such as ``0 0 31 4 *`` (April 31st).
        """
        start = moment.replace(second=0, microsecond=0) + timedelta(minutes=1)
        hours = sorted(self.hours)
        minutes = sorted(self.minutes)
        day = start.replace(hour=0, minute=0)
        for _ in range(8 * 366 + 2):
            if self._day_matches(day):
                for hour in hours:
                    for minute in minutes:
                        candidate = day.replace(hour=hour, minute=minute)
                        if candidate >= start:
                            return candidate
            day += timedelta(days=1)
        raise CronError(
            f"cron expression {self.source!r} has no occurrence within 8 years"
        )

    def next_n(self, moment: datetime, count: int) -> list[datetime]:
        result: list[datetime] = []
        cursor = moment
        for _ in range(count):
            cursor = self.next_after(cursor)
            result.append(cursor)
        return result


def _parse_atom(token: str, names: dict[str, int], label: str) -> int:
    upper = token.upper()
    if upper in names:
        return names[upper]
    try:
        return int(token)
    except ValueError:
        raise CronError(f"invalid {label} value: {token!r}") from None


def _parse_field(
    text: str, lo: int, hi: int, names: dict[str, int], label: str
) -> frozenset[int]:
    values: set[int] = set()
    for part in text.split(","):
        if not part:
            raise CronError(f"empty item in {label} field: {text!r}")
        base, slash, step_text = part.partition("/")
        step = 1
        if slash:
            try:
                step = int(step_text)
            except ValueError:
                raise CronError(f"invalid step in {label} field: {part!r}") from None
            if step <= 0:
                raise CronError(f"step must be positive in {label} field: {part!r}")
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            lo_text, _, hi_text = base.partition("-")
            start = _parse_atom(lo_text, names, label)
            end = _parse_atom(hi_text, names, label)
            if start > end:
                raise CronError(f"reversed range in {label} field: {part!r}")
        else:
            start = _parse_atom(base, names, label)
            # "5/15" means "5-max/15" in Vixie cron.
            end = hi if slash else start
        if start < lo or end > hi:
            raise CronError(
                f"{label} value out of range {lo}-{hi}: {part!r}"
            )
        values.update(range(start, end + 1, step))
    return frozenset(values)


def parse_cron(expression: str) -> CronExpr:
    """Parse and validate a cron expression, raising :class:`CronError`."""
    if not isinstance(expression, str) or not expression.strip():
        raise CronError("cron expression must be a non-empty string")
    text = expression.strip()
    text = ALIASES.get(text.lower(), text)
    parts = text.split()
    if len(parts) != 5:
        raise CronError(
            f"cron expression must have 5 fields, got {len(parts)}: {expression!r}"
        )
    parsed = [
        _parse_field(part, lo, hi, names, label)
        for part, (lo, hi, names), label in zip(
            parts, _FIELDS, _FIELD_LABELS, strict=True
        )
    ]
    minutes, hours, dom, months, dow = parsed
    # Normalise Sunday: 7 -> 0.
    dow = frozenset(0 if d == 7 else d for d in dow)
    expr = CronExpr(
        minutes=minutes,
        hours=hours,
        days_of_month=dom,
        months=months,
        days_of_week=dow,
        dom_restricted=parts[2] != "*",
        dow_restricted=parts[4] != "*",
        source=expression.strip(),
    )
    # Reject impossible expressions (e.g. April 31) at parse time so a
    # schedule can never be stored with no future occurrence.
    expr.next_after(datetime(2024, 1, 1))
    return expr
