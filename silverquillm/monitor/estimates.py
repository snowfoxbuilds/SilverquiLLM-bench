"""Estimated % of a live run and each Login Profile's Estimated Weekly Usage (RUN-MONITORING.md)."""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from .history import WEEKLY, RunSummary, UsageReading
from .live import LiveRun

LIVE_CAP = 99.0
WEEK = timedelta(days=7)
RESET_JITTER = timedelta(minutes=1)
"""Codex's readings of one window give reset times a few seconds apart."""


def estimated_percent(run: LiveRun, history: Iterable[RunSummary], now: datetime) -> float | None:
    """Elapsed container time over the median duration of comparable completed runs.

    Comparable runs share the benchmark and are completed and not excluded: the same
    Candidate Hash's when there are any, else the same Candidate display's.
    """
    elapsed = run.elapsed_seconds(now)
    if elapsed is None or run.benchmark is None:
        return None
    completed = [
        summary
        for summary in history
        if summary.benchmark == run.benchmark
        and summary.status == "completed"
        and summary.excluded is None
        and summary.duration_seconds
    ]
    same = [s for s in completed if run.candidate_hash and s.candidate_hash == run.candidate_hash]
    same = same or [s for s in completed if s.candidate.key == run.candidate.key]
    if not same:
        return None
    median = statistics.median(s.duration_seconds for s in same)
    return min(LIVE_CAP, 100.0 * elapsed / median)


@dataclass(frozen=True)
class WeeklyUsage:
    profile: str
    """The Login Profile, ``<plugin-id>/<slot>``."""
    percent: float
    estimated: bool
    """Shown with ``≈``: some or all of the value is Estimated Cost converted at the rate."""
    reading: UsageReading | None
    """The reading the value starts from, while its window has not reset."""

    @property
    def resets_at(self) -> datetime | None:
        return self.reading.resets_at if self.reading else None

    def reading_age(self, now: datetime) -> timedelta | None:
        """The reading's age; at least this old when ``reading_age_exact`` is False."""
        moment = self.reading.effective_at if self.reading else None
        return now - moment if moment else None

    @property
    def reading_age_exact(self) -> bool:
        """False when the reading's time is unknown and its run's stop bounds it."""
        return self.reading is not None and self.reading.observed_at is not None


def _spent(costs: Iterable[tuple[int, Decimal]], since: datetime | None) -> Decimal:
    floor = since.timestamp() * 1000 if since else float("-inf")
    return sum((usd for stamp, usd in costs if stamp > floor), Decimal(0))


def newest_reading(
    provider: str, readings: Iterable[UsageReading], window: str = WEEKLY
) -> UsageReading | None:
    """The newest reading of one window that can anchor a value, whether or not its reset has
    passed.

    An untimed reading's run may have gone on long after it, so among readings of runs that
    overlap, the last to stop need not be the newest. Usage only rises within one window, so
    there the highest reading of that window is. A timed reading is taken at its word,
    since a lower one after an early reset is right."""
    usable = [
        r
        for r in readings
        if r.provider == provider and r.window == window and r.effective_at is not None
    ]
    observed = {(r.utilization_percent, r.resets_at) for r in usable if r.observed_at}
    # A record's untimed copy of a reading already seen live is that same observation.
    usable = [
        r for r in usable if r.observed_at or (r.utilization_percent, r.resets_at) not in observed
    ]
    newest = max(usable, key=lambda r: r.effective_at, default=None)
    if newest is None or newest.observed_at is not None:
        return newest
    same_window = [r for r in usable if abs(r.resets_at - newest.resets_at) < RESET_JITTER]
    return max(same_window, key=lambda r: (r.utilization_percent, r.effective_at))


def weekly_usage(
    profile: str,
    provider: str,
    rates: Mapping[str, Decimal],
    readings: Iterable[UsageReading],
    costs: Iterable[tuple[int, Decimal]],
    now: datetime,
    window: str = WEEKLY,
) -> WeeklyUsage | None:
    """The profile's value of one window per the spec's table; None without a rate for its
    provider.

    ``costs`` are ``(timestamp_ms, usd)`` of every request the window counts, from records
    and live runs alike; an Exclusion does not undo spend, so excluded runs count. The Fable
    limit is converted at the provider's weekly rate until its own is measured.
    """
    rate = rates.get(provider)
    if rate is None or rate <= 0:
        return None
    costs = list(costs)
    newest = newest_reading(provider, readings, window)
    if newest is not None and now < newest.resets_at:
        added = _spent(costs, newest.effective_at) / rate
        # An untimed reading counts spend only after its run's stop, so spend between the
        # reading and that stop is missing: the value is approximate either way.
        approximate = added > 0 or newest.observed_at is None
        return WeeklyUsage(profile, newest.utilization_percent + float(added), approximate, newest)
    # A reading speaks for one window past its reset at most; after that it is stale.
    if newest is not None and now < newest.resets_at + WEEK:
        since = newest.resets_at
    else:
        since = now - WEEK
    return WeeklyUsage(profile, float(_spent(costs, since) / rate), True, None)
