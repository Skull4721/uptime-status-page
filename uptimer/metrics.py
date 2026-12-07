"""Prometheus metrics.

Run-time metrics (counters, latency histogram) are updated by the scheduler.
State and SLO gauges are computed from the database at scrape time, so they are
correct even when the web process does not run the scheduler.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

from prometheus_client import CollectorRegistry, Counter, Histogram
from prometheus_client.core import GaugeMetricFamily, Metric
from prometheus_client.registry import Collector

from . import histogram
from .clock import Clock
from .config import CheckSpec
from .domain import CheckResult, Status
from .reports import slo_report
from .store import Store


class RunMetrics:
    def __init__(self, registry: CollectorRegistry) -> None:
        self.runs = Counter(
            "uptimer_check_runs", "Check runs by outcome", ["check", "outcome"], registry=registry
        )
        self.latency = Histogram(
            "uptimer_check_latency_seconds",
            "Check latency for answered runs",
            ["check"],
            buckets=[b / 1000 for b in histogram.BUCKETS_MS],
            registry=registry,
        )
        self.notifications = Counter(
            "uptimer_notifications_sent", "Notifications delivered", ["kind"], registry=registry
        )

    def observe(self, result: CheckResult) -> None:
        self.runs.labels(result.check_id, result.outcome.value).inc()
        if result.ok and result.latency_ms is not None:
            self.latency.labels(result.check_id).observe(result.latency_ms / 1000)


class StoreCollector(Collector):
    def __init__(self, store: Store, specs: Callable[[], list[CheckSpec]], clock: Clock) -> None:
        self.store = store
        self.specs = specs
        self.clock = clock

    def collect(self) -> Iterator[Metric]:
        now = self.clock.now()
        up = GaugeMetricFamily(
            "uptimer_check_up", "1 if the component is up or degraded, 0 if down", labels=["check"]
        )
        status = GaugeMetricFamily(
            "uptimer_check_status", "Current component status (one-hot)", labels=["check", "status"]
        )
        incident = GaugeMetricFamily(
            "uptimer_incident_open", "1 if an incident is open", labels=["check"]
        )
        target = GaugeMetricFamily(
            "uptimer_slo_target_ratio", "Availability SLO target", labels=["check"]
        )
        avail = GaugeMetricFamily(
            "uptimer_slo_availability_ratio", "Availability over the SLO window", labels=["check"]
        )
        budget = GaugeMetricFamily(
            "uptimer_slo_error_budget_remaining_ratio",
            "Share of error budget left (negative = overspent)",
            labels=["check"],
        )
        burn = GaugeMetricFamily(
            "uptimer_slo_burn_rate", "Error budget burn rate per window", labels=["check", "window"]
        )
        firing = GaugeMetricFamily(
            "uptimer_slo_burn_alert_firing",
            "1 if the multiwindow burn-rate rule fires",
            labels=["check", "rule", "severity"],
        )
        p95 = GaugeMetricFamily(
            "uptimer_latency_p95_seconds",
            "Estimated p95 latency over the SLO window",
            labels=["check"],
        )

        states = self.store.states()
        for spec in self.specs():
            state = states.get(spec.id)
            current = state.status if state else Status.UNKNOWN
            if current is not Status.UNKNOWN:
                up.add_metric([spec.id], 0 if current is Status.DOWN else 1)
            for s in Status:
                status.add_metric([spec.id, s.value], 1 if s is current else 0)
            incident.add_metric([spec.id], 1 if state and state.open_incident_id else 0)

            report = slo_report(self.store, spec, now)
            target.add_metric([spec.id], spec.slo.availability_target)
            if report.budget.availability is not None:
                avail.add_metric([spec.id], report.budget.availability)
                budget.add_metric([spec.id], report.budget.remaining_ratio)
            seen: set[str] = set()
            for ev in report.burn:
                for window, rate in (
                    (ev.rule.long_window, ev.long_rate),
                    (ev.rule.short_window, ev.short_rate),
                ):
                    label = _window_label(window.total_seconds())
                    if label not in seen:
                        seen.add(label)
                        burn.add_metric([spec.id, label], rate)
                firing.add_metric([spec.id, ev.rule.name, ev.rule.severity], int(ev.firing))
            if report.latency and report.latency.p95_ms is not None:
                p95.add_metric([spec.id], report.latency.p95_ms / 1000)
        yield from (up, status, incident, target, avail, budget, burn, firing, p95)


def _window_label(seconds: float) -> str:
    if seconds % 86400 == 0:
        return f"{int(seconds // 86400)}d"
    if seconds % 3600 == 0:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 60)}m"
