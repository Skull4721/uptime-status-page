"""Downsampling of raw check results into hourly rollups, and daily uptime bars (pure)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from . import histogram
from .clock import floor_day, floor_hour
from .domain import Outcome
from .slo import Counts


@dataclass(slots=True)
class HourRollup:
    check_id: str
    hour_start: datetime
    total: int = 0
    bad: int = 0
    degraded: int = 0
    latency_count: int = 0
    latency_sum_ms: float = 0.0
    latency_max_ms: float | None = None
    latency_hist: list[int] = field(default_factory=histogram.empty)

    def add(self, outcome: Outcome, latency_ms: float | None) -> None:
        self.total += 1
        if outcome is Outcome.DOWN:
            self.bad += 1
        elif outcome is Outcome.DEGRADED:
            self.degraded += 1
        if latency_ms is not None:
            self.latency_count += 1
            self.latency_sum_ms += latency_ms
            self.latency_max_ms = max(self.latency_max_ms or 0.0, latency_ms)
            self.latency_hist[histogram.bucket_index(latency_ms)] += 1

    @property
    def counts(self) -> Counts:
        return Counts(self.total, self.bad)


@dataclass(frozen=True, slots=True)
class RawSample:
    check_id: str
    ts: datetime
    outcome: Outcome
    latency_ms: float | None


def rollup_samples(samples: Iterable[RawSample]) -> list[HourRollup]:
    """Group raw samples into one rollup per (check, hour), sorted by check then hour.

    Latency is only recorded for runs that got an answer (UP or DEGRADED), so
    timeouts do not drag the latency SLO towards the timeout value; they already
    count against availability.
    """
    buckets: dict[tuple[str, datetime], HourRollup] = {}
    for s in samples:
        key = (s.check_id, floor_hour(s.ts))
        if key not in buckets:
            buckets[key] = HourRollup(s.check_id, key[1])
        latency = s.latency_ms if s.outcome is not Outcome.DOWN else None
        buckets[key].add(s.outcome, latency)
    return [buckets[k] for k in sorted(buckets)]


@dataclass(frozen=True, slots=True)
class IncidentSpan:
    started_at: datetime
    resolved_at: datetime | None


@dataclass(frozen=True, slots=True)
class DayBar:
    day: date
    counts: Counts
    incidents: int
    downtime_minutes: float

    @property
    def availability(self) -> float | None:
        return self.counts.availability

    @property
    def level(self) -> str:
        """Colour bucket for the status page."""
        a = self.availability
        if a is None:
            return "nodata"
        if a >= 0.999 and self.incidents == 0:
            return "ok"
        if a >= 0.99:
            return "minor"
        if a >= 0.95:
            return "major"
        return "critical"


def day_range(now: datetime, days: int) -> list[datetime]:
    if days < 1:
        raise ValueError("days must be >= 1")
    today = floor_day(now)
    return [today - timedelta(days=offset) for offset in range(days - 1, -1, -1)]


def build_day_bars(
    hourly: Iterable[tuple[datetime, Counts]],
    incidents: Iterable[IncidentSpan],
    now: datetime,
    days: int,
) -> list[DayBar]:
    """Combine per-hour counts and incident spans into one bar per calendar day (UTC)."""
    starts = day_range(now, days)
    counts: dict[date, Counts] = defaultdict(Counts)
    for ts, c in hourly:
        counts[ts.date()] = counts[ts.date()] + c

    incident_count: dict[date, int] = defaultdict(int)
    downtime: dict[date, float] = defaultdict(float)
    for inc in incidents:
        end = inc.resolved_at or now
        for day_start in starts:
            day_end = day_start + timedelta(days=1)
            overlap_start = max(inc.started_at, day_start)
            overlap_end = min(end, day_end)
            if overlap_end > overlap_start or day_start <= inc.started_at < day_end:
                incident_count[day_start.date()] += 1
                if overlap_end > overlap_start:
                    seconds = (overlap_end - overlap_start).total_seconds()
                    downtime[day_start.date()] += seconds / 60

    return [
        DayBar(
            day=d.date(),
            counts=counts.get(d.date(), Counts()),
            incidents=incident_count.get(d.date(), 0),
            downtime_minutes=round(downtime.get(d.date(), 0.0), 1),
        )
        for d in starts
    ]
