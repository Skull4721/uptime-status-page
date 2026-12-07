"""Asyncio scheduler: one loop per check, with jitter and bounded concurrency.

Each check sleeps ``interval * (1 +/- jitter)`` between runs and starts at a
random offset inside its first interval, so checks configured with the same
interval do not all fire in the same second. A semaphore caps how many checks
run at once. A separate maintenance loop re-sends missing notifications, sends
reminders, evaluates burn-rate alerts, rolls up raw results and applies
retention.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from datetime import timedelta

from .checks import CheckRunner
from .clock import Clock, floor_hour
from .config import CheckSpec, NotificationConfig
from .domain import CheckResult
from .metrics import RunMetrics
from .notify.dispatcher import BurnAlertTracker, Dispatcher, burn_notification
from .reports import slo_report
from .store import Store

log = logging.getLogger(__name__)


def next_delay(interval_s: float, jitter_ratio: float, rng: random.Random) -> float:
    """Sleep before the next run: interval +/- jitter, never negative (pure given rng)."""
    if not 0 <= jitter_ratio < 1:
        raise ValueError("jitter_ratio must be in [0, 1)")
    spread = interval_s * jitter_ratio
    return max(0.0, interval_s + rng.uniform(-spread, spread))


def initial_delay(interval_s: float, rng: random.Random, cap_s: float = 30.0) -> float:
    """Random start offset that spreads checks across their first interval."""
    return rng.uniform(0, min(interval_s, cap_s))


class Scheduler:
    def __init__(
        self,
        store: Store,
        runner: CheckRunner,
        dispatcher: Dispatcher,
        clock: Clock,
        notifications: NotificationConfig,
        *,
        max_concurrency: int = 10,
        jitter_ratio: float = 0.1,
        maintenance_interval_s: float = 60.0,
        raw_retention: timedelta = timedelta(days=7),
        metrics: RunMetrics | None = None,
        rng: random.Random | None = None,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        self.store = store
        self.runner = runner
        self.dispatcher = dispatcher
        self.clock = clock
        self.notifications = notifications
        self.jitter_ratio = jitter_ratio
        self.maintenance_interval_s = maintenance_interval_s
        self.raw_retention = raw_retention
        self.metrics = metrics
        self.rng = rng or random.Random()
        self.burn_tracker = BurnAlertTracker()
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._specs: dict[str, CheckSpec] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._maintenance: asyncio.Task[None] | None = None
        self._last_rollup_hour = None
        self.running = 0
        self.peak_running = 0

    @property
    def specs(self) -> dict[str, CheckSpec]:
        return dict(self._specs)

    async def start(self, specs: list[CheckSpec]) -> None:
        await self.reload(specs)
        if self._maintenance is None:
            self._maintenance = asyncio.create_task(self._maintenance_loop(), name="maintenance")

    async def reload(self, specs: list[CheckSpec]) -> None:
        """Start, restart or stop per-check loops so they match ``specs``."""
        wanted = {s.id: s for s in specs if s.enabled}
        for check_id in list(self._tasks):
            if check_id not in wanted or wanted[check_id] != self._specs.get(check_id):
                await self._cancel(check_id)
                self.burn_tracker.forget(check_id)
        for check_id, spec in wanted.items():
            self._specs[check_id] = spec
            if check_id not in self._tasks:
                self._tasks[check_id] = asyncio.create_task(
                    self._loop(spec), name=f"check:{check_id}"
                )
        for check_id in [c for c in self._specs if c not in wanted]:
            del self._specs[check_id]
        log.info("scheduler running %d checks", len(self._tasks))

    async def _cancel(self, check_id: str) -> None:
        task = self._tasks.pop(check_id, None)
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def stop(self) -> None:
        for check_id in list(self._tasks):
            await self._cancel(check_id)
        if self._maintenance:
            self._maintenance.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._maintenance
            self._maintenance = None

    async def _loop(self, spec: CheckSpec) -> None:
        await asyncio.sleep(initial_delay(spec.interval_s, self.rng))
        while True:
            try:
                await self.run_once(spec)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("check %s crashed; will retry next interval", spec.id)
            await asyncio.sleep(next_delay(spec.interval_s, self.jitter_ratio, self.rng))

    async def run_once(self, spec: CheckSpec) -> CheckResult:
        async with self._semaphore:
            self.running += 1
            self.peak_running = max(self.peak_running, self.running)
            try:
                result = await self.runner.run(spec)
            finally:
                self.running -= 1
        recorded = await asyncio.to_thread(self.store.record_result, result, spec)
        if self.metrics:
            self.metrics.observe(result)
        if recorded.incident is not None:
            log.info(
                "incident %s for %s: %s",
                "opened" if recorded.incident.is_open else "resolved",
                spec.id,
                result.reason,
            )
            sent = await self.dispatcher.incident_changed(recorded.incident, spec)
            if sent and self.metrics:
                kind = "incident_opened" if recorded.incident.is_open else "incident_resolved"
                self.metrics.notifications.labels(kind).inc()
        return result

    async def _maintenance_loop(self) -> None:
        while True:
            await asyncio.sleep(self.maintenance_interval_s)
            try:
                await self.maintenance_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("maintenance pass failed")

    async def maintenance_once(self) -> None:
        now = self.clock.now()
        interval = timedelta(minutes=self.notifications.reminder_interval_minutes)
        await self.dispatcher.reconcile(self.specs, interval)
        if self.notifications.burn_rate_alerts:
            await self.evaluate_burn_alerts()
        hour = floor_hour(now)
        if hour != self._last_rollup_hour:
            rolled = await asyncio.to_thread(self.store.rollup, now)
            pruned = await asyncio.to_thread(self.store.prune, now, self.raw_retention)
            self._last_rollup_hour = hour
            log.info("rolled up %d hours, pruned %d raw rows", rolled, pruned[0])

    async def evaluate_burn_alerts(self) -> int:
        now = self.clock.now()
        sent = 0
        for spec in self.specs.values():
            report = await asyncio.to_thread(slo_report, self.store, spec, now)
            for change in self.burn_tracker.update(spec.id, report.burn, now):
                n = burn_notification(
                    spec,
                    change.evaluation,
                    change.since,
                    now,
                    resolved=change.resolved,
                    url=self.dispatcher.status_url,
                )
                if await self.dispatcher.dispatch(n):
                    sent += 1
        return sent
