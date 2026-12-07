"""Synthetic history so the status page shows realistic bars and incidents immediately.

Older days are written straight into hourly rollups (as if retention had already
downsampled them); the most recent days are written as raw results and then
rolled up by the normal rollup job, which exercises the same code paths as a
long-running install. Output is deterministic for a given seed and ``now``.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ..clock import floor_hour
from ..config import CheckSpec
from ..domain import CheckResult, Outcome, Status
from ..notify.dispatcher import opened_key, resolved_key
from ..rollup import HourRollup
from ..store import NotificationEntry, Store


@dataclass(frozen=True, slots=True)
class Profile:
    error_rate: float = 0.0002
    latency_ms: float = 80
    latency_sigma: float = 0.35
    outages: int = 1
    outage_minutes: tuple[int, int] = (5, 25)
    reasons: tuple[str, ...] = ("unexpected status 503", "timeout after 5s")
    open_outage_minutes: int | None = None  # ongoing outage at "now"


DEMO_PROFILES: dict[str, Profile] = {
    "website": Profile(0.0001, 60, outages=1, outage_minutes=(8, 20)),
    "orders-api": Profile(
        0.0003,
        110,
        outages=2,
        outage_minutes=(10, 35),
        reasons=('keyword \'"status":"ok"\' missing', "unexpected status 502"),
    ),
    "search": Profile(
        0.0005,
        650,
        latency_sigma=0.45,
        outages=2,
        outage_minutes=(15, 45),
        reasons=("timeout after 5s",),
    ),
    "payments": Profile(
        0.0008,
        140,
        outages=7,
        outage_minutes=(6, 50),
        reasons=("unexpected status 503", "unexpected status 500"),
    ),
    "legacy-reports": Profile(
        0.001,
        220,
        outages=4,
        outage_minutes=(30, 180),
        reasons=("unexpected status 503",),
        open_outage_minutes=95,
    ),
    "service-port": Profile(0.0, 2, latency_sigma=0.2, outages=0),
    "internal-dns": Profile(0.0, 1, latency_sigma=0.2, outages=0),
    "api-certificate": Profile(0.0, 6, latency_sigma=0.2, outages=0),
}


@dataclass(frozen=True, slots=True)
class Outage:
    check_id: str
    start: datetime
    end: datetime | None
    reason: str

    def covers(self, ts: datetime, now: datetime) -> bool:
        return self.start <= ts < (self.end or now)


@dataclass
class History:
    rollups: list[HourRollup] = field(default_factory=list)
    results: list[CheckResult] = field(default_factory=list)
    outages: list[Outage] = field(default_factory=list)


def plan_outages(
    check_id: str, profile: Profile, now: datetime, days: int, rng: random.Random
) -> list[Outage]:
    outages: list[Outage] = []
    earliest = now - timedelta(days=days)
    attempts = 0
    while len(outages) < profile.outages and attempts < 200:
        attempts += 1
        start = earliest + timedelta(seconds=rng.uniform(0, (days * 86400) - 7200))
        start = start.replace(second=0, microsecond=0)
        end = start + timedelta(minutes=rng.randint(*profile.outage_minutes))
        if end >= now - timedelta(hours=2):
            continue
        if any(
            start < o.end + timedelta(hours=6) and o.start < end + timedelta(hours=6)
            for o in outages
            if o.end
        ):
            continue
        outages.append(Outage(check_id, start, end, rng.choice(profile.reasons)))
    if profile.open_outage_minutes:
        start = (now - timedelta(minutes=profile.open_outage_minutes)).replace(microsecond=0)
        outages.append(Outage(check_id, start, None, profile.reasons[0]))
    return sorted(outages, key=lambda o: o.start)


def _latency(profile: Profile, rng: random.Random) -> float:
    return profile.latency_ms * math.exp(rng.gauss(0, profile.latency_sigma))


def _sample(
    spec: CheckSpec,
    profile: Profile,
    ts: datetime,
    now: datetime,
    outages: list[Outage],
    rng: random.Random,
) -> tuple[Outcome, float | None, str]:
    for o in outages:
        if o.covers(ts, now):
            return Outcome.DOWN, None, o.reason
    if rng.random() < profile.error_rate:
        return Outcome.DOWN, None, rng.choice(profile.reasons)
    latency = _latency(profile, rng)
    if spec.latency_threshold_ms and latency > spec.latency_threshold_ms:
        return Outcome.DEGRADED, latency, f"slow response {latency:.0f} ms"
    return Outcome.UP, latency, "ok"


def generate_history(
    specs: list[CheckSpec],
    now: datetime,
    *,
    days: int = 90,
    raw_days: int = 2,
    step_s: int = 60,
    seed: int = 42,
) -> History:
    if raw_days >= days:
        raise ValueError("raw_days must be smaller than days")
    rng = random.Random(seed)
    history = History()
    raw_start = floor_hour(now - timedelta(days=raw_days))
    for spec in specs:
        profile = DEMO_PROFILES.get(spec.id, Profile())
        outages = plan_outages(spec.id, profile, now, days, rng)
        history.outages.extend(outages)

        hour = floor_hour(now - timedelta(days=days))
        while hour < raw_start:
            rollup = HourRollup(spec.id, hour)
            for i in range(3600 // step_s):
                ts = hour + timedelta(seconds=i * step_s)
                outcome, latency, _ = _sample(spec, profile, ts, now, outages, rng)
                rollup.add(outcome, latency)
            history.rollups.append(rollup)
            hour += timedelta(hours=1)

        ts = raw_start
        while ts < now:
            outcome, latency, reason = _sample(spec, profile, ts, now, outages, rng)
            history.results.append(CheckResult(spec.id, ts, outcome, reason, latency))
            ts += timedelta(seconds=step_s)
    return history


@dataclass(frozen=True, slots=True)
class BackfillSummary:
    rollups: int
    results: int
    incidents: int
    open_incidents: int


def apply_history(
    store: Store, specs: list[CheckSpec], history: History, now: datetime
) -> BackfillSummary:
    """Write the history, roll up the raw part, and set each check's live state."""
    store.reset_history([s.id for s in specs])
    store.insert_rollups(history.rollups)
    store.bulk_insert_results(history.results)
    store.rollup(now)

    open_by_check: dict[str, int] = {}
    for outage in history.outages:
        inc = store.insert_incident(outage.check_id, outage.start, outage.end, outage.reason)
        if outage.end is None:
            open_by_check[outage.check_id] = inc.id
            continue
        # Historic incidents count as already notified, so a demo start does not
        # replay months of alerts.
        for key, kind, ts in (
            (opened_key(inc.id), "incident_opened", outage.start),
            (resolved_key(inc.id), "incident_resolved", outage.end),
        ):
            store.record_notification(
                NotificationEntry(key, kind, outage.check_id, ts, True, "backfilled history")
            )

    last_by_check = {r.check_id: r for r in history.results}
    for spec in specs:
        last = last_by_check.get(spec.id)
        incident_id = open_by_check.get(spec.id)
        if incident_id is not None:
            status = Status.DOWN
        elif last is None:
            status = Status.UNKNOWN
        else:
            status = Status.DEGRADED if last.outcome is Outcome.DEGRADED else Status.UP
        store.set_state(
            spec.id,
            status,
            open_incident_id=incident_id,
            last=last,
            failures=spec.failure_threshold if incident_id else 0,
            successes=0 if incident_id else spec.recovery_threshold,
        )
    return BackfillSummary(
        rollups=len(history.rollups),
        results=len(history.results),
        incidents=len(history.outages),
        open_incidents=len(open_by_check),
    )
