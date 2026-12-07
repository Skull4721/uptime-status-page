from __future__ import annotations

from datetime import timedelta

import pytest

from uptimer.clock import FakeClock
from uptimer.slo import (
    DEFAULT_BURN_RULES,
    BurnRule,
    Counts,
    LatencyStatus,
    budget_status,
    burn_rate,
    counts_in_window,
    evaluate_burn_rules,
    format_ratio,
)


def test_counts_validation_and_math():
    c = Counts(1000, 3) + Counts(1000, 1)
    assert c == Counts(2000, 4)
    assert c.good == 1996
    assert c.error_rate == pytest.approx(0.002)
    assert c.availability == pytest.approx(0.998)
    assert Counts().availability is None
    with pytest.raises(ValueError, match="invalid counts"):
        Counts(1, 2)
    with pytest.raises(ValueError, match="invalid counts"):
        Counts(-1, 0)


def test_burn_rate_is_error_rate_over_budget():
    # 0.1% errors against a 99.9% SLO burns exactly at the sustainable rate.
    assert burn_rate(Counts(1000, 1), 0.999) == pytest.approx(1.0)
    assert burn_rate(Counts(1000, 144), 0.99) == pytest.approx(14.4)
    assert burn_rate(Counts(), 0.999) == 0.0
    with pytest.raises(ValueError, match="between 0 and 1"):
        burn_rate(Counts(1, 0), 1.0)


def test_budget_status_remaining_and_overspent():
    ok = budget_status(Counts(100_000, 25), 0.999)
    assert ok.allowed_bad == pytest.approx(100)
    assert ok.consumed_ratio == pytest.approx(0.25)
    assert ok.remaining_ratio == pytest.approx(0.75)
    assert not ok.exhausted

    over = budget_status(Counts(10_000, 30), 0.999)
    assert over.remaining_ratio == pytest.approx(-2.0)
    assert over.exhausted

    empty = budget_status(Counts(), 0.999)
    assert empty.remaining_ratio == 1.0
    assert empty.availability is None


def test_default_rules_match_sre_workbook_table():
    period = timedelta(days=30)
    consumed = {r.name: round(r.budget_consumed(period), 4) for r in DEFAULT_BURN_RULES}
    # Table 5-8: 2%, 5% and 10% of a 30-day budget.
    assert consumed == {"fast-burn": 0.02, "medium-burn": 0.05, "slow-burn": 0.1}
    for rule in DEFAULT_BURN_RULES:
        assert rule.short_window * 12 == rule.long_window


def _samples(clock: FakeClock, minutes: int, bad_from_minute: int | None, step_s: int = 60):
    """One sample per step for `minutes`; failures from `bad_from_minute` onward."""
    out = []
    for i in range(minutes * 60 // step_s):
        ts = clock.now()
        bad = bad_from_minute is not None and i * step_s >= bad_from_minute * 60
        out.append((ts, not bad))
        clock.advance(seconds=step_s)
    return out


def _counts_for(samples, now):
    return lambda window: counts_in_window(samples, now, window)


def test_counts_in_window_is_half_open(clock):
    samples = _samples(clock, 10, None)
    now = clock.now()
    assert counts_in_window(samples, now, timedelta(minutes=5)).total == 5
    assert counts_in_window(samples, now - timedelta(minutes=1), timedelta(minutes=1)).total == 1


def test_healthy_service_fires_nothing(clock):
    samples = _samples(clock, 3 * 24 * 60, None)
    evals = evaluate_burn_rules(_counts_for(samples, clock.now()), 0.999)
    assert [e.firing for e in evals] == [False, False, False]


def test_full_outage_fires_fast_burn_after_about_five_minutes(clock):
    # 3 days healthy, then a hard outage. With a 99.9% SLO the 1h window needs
    # 1.44% errors (~52 s of outage per hour) and the 5m window needs the same rate.
    healthy = _samples(clock, 3 * 24 * 60, None)
    outage = _samples(clock, 2, bad_from_minute=0)
    samples = healthy + outage
    evals = {e.rule.name: e for e in evaluate_burn_rules(_counts_for(samples, clock.now()), 0.999)}
    assert evals["fast-burn"].firing
    assert evals["fast-burn"].short_rate == pytest.approx(400.0)  # 2/5 bad in 5 minutes
    assert not evals["slow-burn"].firing  # 2 bad of ~4320 over 3 days: 0.46x


def test_short_window_stops_alert_once_fixed(clock):
    samples = _samples(clock, 60, bad_from_minute=30)  # outage for the last 30 min
    samples += _samples(clock, 6, None)  # fixed: 6 healthy minutes
    evals = {e.rule.name: e for e in evaluate_burn_rules(_counts_for(samples, clock.now()), 0.999)}
    fast = evals["fast-burn"]
    assert fast.long_rate > 14.4  # the hour still looks terrible ...
    assert fast.short_rate == 0  # ... but the 5m window has recovered,
    assert not fast.firing  # so the page stops.


def test_slow_leak_fires_only_ticket():
    # A steady 0.15% error rate burns at 1.5x on every window: too slow to page,
    # but it would exhaust the 30-day budget in 20 days, so it opens a ticket.
    def counts_for(window):
        total = int(window.total_seconds() // 60) * 2000  # many events per minute
        return Counts(total, round(total * 0.0015))

    evals = {e.rule.name: e for e in evaluate_burn_rules(counts_for, 0.999)}
    assert not evals["fast-burn"].firing
    assert not evals["medium-burn"].firing
    assert evals["slow-burn"].firing


def test_evaluate_caches_shared_windows():
    calls = []

    def counts_for(window):
        calls.append(window)
        return Counts(100, 0)

    evaluate_burn_rules(counts_for, 0.999)
    # 6h appears as medium-burn's long window and slow-burn's short window.
    assert len(calls) == len(set(calls)) == 5


def test_custom_rule():
    rule = BurnRule("x", "page", timedelta(hours=1), timedelta(minutes=5), 2.0)
    [ev] = evaluate_burn_rules(lambda w: Counts(100, 1), 0.99, [rule])
    assert ev.long_rate == pytest.approx(1.0)
    assert not ev.firing


def test_latency_status_and_format():
    assert LatencyStatus(250, 200).met is True
    assert LatencyStatus(250, 300).met is False
    assert LatencyStatus(250, None).met is None
    assert format_ratio(0.99912) == "99.912%"
    assert format_ratio(None) == "n/a"
