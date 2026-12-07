"""Builds SLO reports and the status-page view model from the store."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from . import histogram
from .config import CheckSpec
from .domain import Status
from .rollup import DayBar
from .slo import (
    DEFAULT_BURN_RULES,
    BudgetStatus,
    BurnEvaluation,
    BurnRule,
    LatencyStatus,
    budget_status,
    evaluate_burn_rules,
)
from .store import Incident, StateView, Store


@dataclass(frozen=True, slots=True)
class SloReport:
    check_id: str
    window_days: int
    budget: BudgetStatus
    burn: list[BurnEvaluation]
    latency: LatencyStatus | None

    @property
    def firing(self) -> list[BurnEvaluation]:
        return [b for b in self.burn if b.firing]


def slo_report(
    store: Store, spec: CheckSpec, now: datetime, rules: tuple[BurnRule, ...] = DEFAULT_BURN_RULES
) -> SloReport:
    window = timedelta(days=spec.slo.window_days)
    counts = store.window_counts(spec.id, now - window, now)
    burn = evaluate_burn_rules(
        lambda w: store.raw_counts(spec.id, now - w, now), spec.slo.availability_target, rules
    )
    latency = None
    if spec.slo.latency_p95_ms is not None:
        hist = store.window_latency_hist(spec.id, now - window, now)
        latency = LatencyStatus(spec.slo.latency_p95_ms, histogram.quantile(hist, 0.95))
    return SloReport(
        spec.id,
        spec.slo.window_days,
        budget_status(counts, spec.slo.availability_target),
        burn,
        latency,
    )


OVERALL_TEXT = {
    "operational": "All systems operational",
    "degraded": "Degraded performance",
    "partial_outage": "Partial outage",
    "major_outage": "Major outage",
    "unknown": "Status unknown",
}


def overall_status(statuses: list[Status]) -> str:
    """Roll component statuses up into one page-level status (pure)."""
    known = [s for s in statuses if s is not Status.UNKNOWN]
    if not known:
        return "unknown"
    down = sum(1 for s in known if s is Status.DOWN)
    if down and down == len(known):
        return "major_outage"
    if down:
        return "partial_outage"
    if any(s is Status.DEGRADED for s in known):
        return "degraded"
    return "operational"


@dataclass(frozen=True, slots=True)
class ComponentView:
    spec: CheckSpec
    state: StateView | None
    bars: list[DayBar]
    uptime_90d: float | None

    @property
    def status(self) -> Status:
        return self.state.status if self.state else Status.UNKNOWN


@dataclass(frozen=True, slots=True)
class StatusPage:
    overall: str
    groups: list[tuple[str, list[ComponentView]]]
    open_incidents: list[tuple[Incident, CheckSpec | None]]
    history: list[tuple[Incident, CheckSpec | None]]
    generated_at: datetime

    @property
    def overall_text(self) -> str:
        return OVERALL_TEXT[self.overall]


def uptime_from_bars(bars: list[DayBar]) -> float | None:
    total = sum(b.counts.total for b in bars)
    bad = sum(b.counts.bad for b in bars)
    return None if total == 0 else 1 - bad / total


def build_status_page(
    store: Store, specs: list[CheckSpec], now: datetime, days: int = 90
) -> StatusPage:
    states = store.states()
    by_id = {s.id: s for s in specs}
    components = []
    for spec in specs:
        bars = store.day_bars(spec.id, now, days)
        components.append(ComponentView(spec, states.get(spec.id), bars, uptime_from_bars(bars)))
    groups: dict[str, list[ComponentView]] = {}
    for comp in components:
        groups.setdefault(comp.spec.group, []).append(comp)
    open_incidents = [
        (i, by_id.get(i.check_id)) for i in store.incidents(open_only=True) if i.check_id in by_id
    ]
    history = [
        (i, by_id.get(i.check_id))
        for i in store.incidents(since=now - timedelta(days=14), limit=200)
        if not i.is_open and i.check_id in by_id
    ][:25]
    return StatusPage(
        overall=overall_status([c.status for c in components]),
        groups=list(groups.items()),
        open_incidents=open_incidents,
        history=history,
        generated_at=now,
    )
