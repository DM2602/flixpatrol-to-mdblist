"""
Lightweight cron-expression scheduler.

Supports standard 5-field cron:  minute hour day-of-month month day-of-week
Also supports common shortcuts like @daily, @hourly, @weekly.

Examples:
    "0 6 * * *"        → every day at 06:00
    "0 6,18 * * *"     → every day at 06:00 and 18:00
    "0 */6 * * *"      → every 6 hours
    "30 2 * * 1"       → every Monday at 02:30
    "@daily"           → 00:00 every day
    "@hourly"          → every hour at :00
"""

from datetime import datetime, timedelta
from typing import Optional


SHORTCUTS = {
    "@yearly":   "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly":  "0 0 1 * *",
    "@weekly":   "0 0 * * 0",
    "@daily":    "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly":   "0 * * * *",
}


class CronField:
    """Parses and validates one cron field into a set of valid integer values."""

    def __init__(self, expr: str, lo: int, hi: int,
                 normalize: Optional[dict[int, int]] = None):
        self.expr = expr.strip()
        self.is_wildcard = self.expr == "*"
        self.values: set[int] = set()
        normalize = normalize or {}

        if not self.expr:
            raise ValueError("Cron field cannot be empty")

        for raw_part in self.expr.split(","):
            part = raw_part.strip()
            if not part:
                raise ValueError(f"Empty item in cron field: {expr!r}")

            if "/" in part:
                base, step_str = part.split("/", 1)
                step = self._parse_int(step_str, expr)
                if step <= 0:
                    raise ValueError(f"Cron step must be positive: {expr!r}")
            else:
                base = part
                step = 1

            if base == "*":
                start, end = lo, hi
            elif "-" in base:
                a_str, b_str = base.split("-", 1)
                start = self._parse_int(a_str, expr)
                end = self._parse_int(b_str, expr)
                if start < lo or end > hi or start > end:
                    raise ValueError(
                        f"Cron range {start}-{end} out of bounds [{lo}, {hi}] "
                        f"in {expr!r}"
                    )
            else:
                val = self._parse_int(base, expr)
                if val < lo or val > hi:
                    raise ValueError(
                        f"Cron value {val} out of bounds [{lo}, {hi}] in {expr!r}"
                    )
                if "/" in part:
                    start, end = val, hi
                else:
                    self.values.add(normalize.get(val, val))
                    continue

            for v in range(start, end + 1, step):
                self.values.add(normalize.get(v, v))

        if not self.values:
            raise ValueError(f"Cron field matched no values: {expr!r}")

    @staticmethod
    def _parse_int(token: str, expr: str) -> int:
        try:
            return int(token)
        except ValueError as exc:
            raise ValueError(f"Invalid integer {token!r} in cron field {expr!r}") from exc

    def matches(self, value: int) -> bool:
        return value in self.values


class CronExpression:
    """Parsed 5-field cron expression."""

    def __init__(self, expr: str):
        expanded = SHORTCUTS.get(expr.strip().lower(), expr).strip()
        parts = expanded.split()
        if len(parts) != 5:
            raise ValueError(
                f"Cron expression must have 5 fields (got {len(parts)}): {expr}"
            )
        self.minute = CronField(parts[0], 0, 59)
        self.hour = CronField(parts[1], 0, 23)
        self.dom = CronField(parts[2], 1, 31)
        self.month = CronField(parts[3], 1, 12)
        # Standard cron allows both 0 and 7 for Sunday.
        self.dow = CronField(parts[4], 0, 7, normalize={7: 0})

    def matches_day(self, dt: datetime) -> bool:
        # Python weekday: Mon=0..Sun=6  →  cron: Sun=0..Sat=6
        cron_dow = (dt.weekday() + 1) % 7
        dom_match = self.dom.matches(dt.day)
        dow_match = self.dow.matches(cron_dow)
        # Standard Vixie cron: if both DOM and DOW are restricted, either matches.
        if not self.dom.is_wildcard and not self.dow.is_wildcard:
            return dom_match or dow_match
        return dom_match and dow_match

    def matches(self, dt: datetime) -> bool:
        return (
            self.month.matches(dt.month)
            and self.matches_day(dt)
            and self.hour.matches(dt.hour)
            and self.minute.matches(dt.minute)
        )


class Scheduler:
    """
    Computes when to run next based on a cron expression.

    Usage:
        s = Scheduler("0 6,18 * * *")
        s.seconds_until_next()   # seconds to sleep
        s.next_run_str()         # human-readable next run
        s.advance()              # call after a run completes
    """

    def __init__(self, cron_expr: str):
        self.cron_expr = cron_expr
        self.cron = CronExpression(cron_expr)
        self._next: Optional[datetime] = None
        self._compute_next()

    def _compute_next(self, now: Optional[datetime] = None):
        base = now or datetime.now()
        candidate = base.replace(second=0, microsecond=0) + timedelta(minutes=1)
        max_year = base.year + 8  # covers leap-year schedules (e.g. Feb 29)

        while candidate.year <= max_year:
            if not self.cron.month.matches(candidate.month):
                if candidate.month == 12:
                    candidate = candidate.replace(
                        year=candidate.year + 1, month=1, day=1, hour=0, minute=0
                    )
                else:
                    candidate = candidate.replace(
                        month=candidate.month + 1, day=1, hour=0, minute=0
                    )
                continue

            if not self.cron.matches_day(candidate):
                candidate = (candidate + timedelta(days=1)).replace(hour=0, minute=0)
                continue

            if not self.cron.hour.matches(candidate.hour):
                candidate = (candidate + timedelta(hours=1)).replace(minute=0)
                continue

            if not self.cron.minute.matches(candidate.minute):
                candidate += timedelta(minutes=1)
                continue

            self._next = candidate
            return

        raise ValueError(
            f"Cron expression has no upcoming run within 8 years: {self.cron_expr!r}"
        )

    def next_run(self) -> datetime:
        if self._next is None:
            self._compute_next()
        return self._next

    def next_run_str(self) -> str:
        return self.next_run().strftime("%Y-%m-%d %H:%M")

    def seconds_until_next(self) -> float:
        delta = (self.next_run() - datetime.now()).total_seconds()
        return max(delta, 0)

    def advance(self, now: Optional[datetime] = None):
        """Re-compute next run time after a run has finished."""
        self._next = None
        self._compute_next(now=now)
