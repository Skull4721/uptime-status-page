from __future__ import annotations

import asyncio
import random
from datetime import timedelta

import pytest
from prometheus_client import CollectorRegistry

from uptimer.config import NotificationConfig
from uptimer.domain import CheckResult, Outcome
from uptimer.metrics import RunMetrics
from uptimer.notify import Dispatcher
from uptimer.scheduler import Scheduler, initial_delay, next_delay


class Recorder:
    name = "rec"

    def __init__(self):
        self.sent = []

    async def send(self, n):
        self.sent.append(n)


class ScriptedRunner:
    """Returns pre-planned outcomes and tracks concurrency."""

    def __init__(self, clock, outcomes=None, delay=0.0):
        self.clock = clock
        self.outcomes = list(outcomes or [])
        self.delay = delay
        self.calls = []

    async def run(self, spec):
        self.calls.append(spec.id)
        if self.delay:
            await asyncio.sleep(self.delay)
        outcome = self.outcomes.pop(0) if self.outcomes else Outcome.UP
        self.clock.advance(seconds=30)
        return CheckResult(
            spec.id,
            self.clock.now(),
            outcome,
            "boom" if outcome is Outcome.DOWN else "ok",
            None if outcome is Outcome.DOWN else 42.0,
        )


def make_scheduler(store, clock, runner, **kw):
    rec = Recorder()
    dispatcher = Dispatcher(store, [rec], clock, "http://status.test/")
    sched = Scheduler(
        store,
        runner,
        dispatcher,
        clock,
        NotificationConfig(console=False),
        rng=random.Random(1),
        metrics=RunMetrics(CollectorRegistry()),
        **kw,
    )
    return sched, rec


def test_next_delay_stays_within_jitter():
    rng = random.Random(3)
    delays = [next_delay(60, 0.1, rng) for _ in range(500)]
    assert min(delays) >= 54
    assert max(delays) <= 66
    assert len({round(d, 3) for d in delays}) > 100  # actually jittered
    assert next_delay(60, 0, rng) == 60
    with pytest.raises(ValueError, match="jitter_ratio"):
        next_delay(60, 1.5, rng)
    assert 0 <= initial_delay(600, rng) <= 30


async def test_run_once_opens_and_resolves_with_one_notification_each(store, clock, make_spec):
    spec = make_spec()
    outcomes = [Outcome.DOWN] * 5 + [Outcome.UP] * 2
    sched, rec = make_scheduler(store, clock, ScriptedRunner(clock, outcomes))
    for _ in outcomes:
        await sched.run_once(spec)
    assert [n.kind for n in rec.sent] == ["incident_opened", "incident_resolved"]
    assert rec.sent[0].url == "http://status.test/"
    [inc] = store.incidents()
    assert not inc.is_open


async def test_concurrency_is_bounded(store, clock, make_spec):
    runner = ScriptedRunner(clock, delay=0.02)
    sched, _ = make_scheduler(store, clock, runner, max_concurrency=2)
    specs = [make_spec(id=f"c{i}") for i in range(6)]
    await asyncio.gather(*(sched.run_once(s) for s in specs))
    assert sched.peak_running == 2
    assert sorted(runner.calls) == [s.id for s in specs]
    with pytest.raises(ValueError, match="max_concurrency"):
        make_scheduler(store, clock, runner, max_concurrency=0)


async def test_start_reload_stop_manage_tasks(store, clock, make_spec, monkeypatch):
    monkeypatch.setattr("uptimer.scheduler.initial_delay", lambda *_a, **_k: 0)
    runner = ScriptedRunner(clock)
    sched, _ = make_scheduler(store, clock, runner, maintenance_interval_s=3600)
    a, b = make_spec(id="a", interval_s=3600), make_spec(id="b", interval_s=3600)
    await sched.start([a, b])
    await asyncio.sleep(0.05)
    assert sorted(runner.calls) == ["a", "b"]
    assert set(sched.specs) == {"a", "b"}

    # Changing a spec restarts only that loop; disabled / removed checks stop.
    await sched.reload(
        [
            make_spec(id="a", interval_s=3600, name="A2"),
            make_spec(id="b", interval_s=3600, enabled=False),
        ]
    )
    await asyncio.sleep(0.05)
    assert sorted(runner.calls) == ["a", "a", "b"]
    assert set(sched.specs) == {"a"}
    await sched.stop()
    assert sched._tasks == {}
    assert sched._maintenance is None


async def test_loop_survives_runner_crash(store, clock, make_spec, monkeypatch):
    monkeypatch.setattr("uptimer.scheduler.initial_delay", lambda *_a, **_k: 0)

    class Crashy(ScriptedRunner):
        async def run(self, spec):
            self.calls.append(spec.id)
            if len(self.calls) == 1:
                raise RuntimeError("bug")
            return await super().run(spec)

    runner = Crashy(clock)
    sched, _ = make_scheduler(store, clock, runner, jitter_ratio=0)
    await sched.reload([make_spec(interval_s=1, timeout_s=0.5)])
    await asyncio.sleep(1.2)
    await sched.stop()
    assert len(runner.calls) >= 2


async def test_maintenance_rolls_up_reconciles_and_alerts_on_burn(store, clock, make_spec):
    spec = make_spec(slo={"availability_target": 0.99})
    runner = ScriptedRunner(clock, [Outcome.DOWN] * 12)
    sched, rec = make_scheduler(store, clock, runner)
    sched._specs = {spec.id: spec}  # as if started, without background loops
    for _ in range(12):
        await sched.run_once(spec)
    rec.sent.clear()
    await sched.maintenance_once()
    kinds = sorted(n.kind for n in rec.sent)
    # Fast and medium burn fire (short and long windows all 100% bad); slow-burn too.
    assert kinds.count("burn_rate") == 3
    # Running again does not repeat burn alerts.
    rec.sent.clear()
    await sched.maintenance_once()
    assert [n for n in rec.sent if n.kind == "burn_rate"] == []

    # Recovery: an hour of good results clears the fast-burn short window.
    runner.outcomes = [Outcome.UP] * 20
    for _ in range(20):
        await sched.run_once(spec)
    rec.sent.clear()
    await sched.evaluate_burn_alerts()
    assert any(n.kind == "burn_rate_resolved" for n in rec.sent)

    clock.advance(timedelta(hours=2))
    await sched.maintenance_once()
    assert store.watermark(spec.id) is not None
