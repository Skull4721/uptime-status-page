"""SLO, error-budget and burn-rate math (pure functions).

Availability is event based: every check run is one event, and a run is "bad"
when its outcome is DOWN. Burn-rate alerting follows the multiwindow,
multi-burn-rate approach from chapter 5 ("Alerting on SLOs") of the Google SRE
Workbook, https://sre.google/workbook/alerting-on-slos/ (Table 5-8):

    severity  long window  short window  burn rate  budget consumed (30d)
    page      1 hour       5 minutes     14.4       2%
    page      6 hours      30 minutes    6          5%
    ticket    3 days       6 hours       1          10%

An alert fires only when BOTH windows burn faster than the factor. The long
window gives significance; the short window (1/12 of the long one) makes the
alert stop quickly once the problem is fixed.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

Severity = Literal["page", "ticket"]


@dataclass(frozen=True, slots=True)
class Counts:
    total: int = 0
    bad: int = 0

    def __post_init__(self) -> None:
        if self.total < 0 or self.bad < 0 or self.bad > self.total:
            raise ValueError(f"invalid counts: total={self.total} bad={self.bad}")

    def __add__(self, other: Counts) -> Counts:
        return Counts(self.total + other.total, self.bad + other.bad)

    @property
    def good(self) -> int:
        return self.total - self.bad

    @property
    def error_rate(self) -> float | None:
        return None if self.total == 0 else self.bad / self.total

    @property
    def availability(self) -> float | None:
        rate = self.error_rate
        return None if rate is None else 1.0 - rate


def _check_target(target: float) -> None:
    if not 0 < target < 1:
        raise ValueError("SLO target must be between 0 and 1 (exclusive)")


def burn_rate(counts: Counts, target: float) -> float:
    """How fast the error budget is being spent relative to the sustainable rate.

    1.0 means the budget runs out exactly at the end of the SLO period.
    An empty window burns nothing.
    """
    _check_target(target)
    rate = counts.error_rate
    return 0.0 if rate is None else rate / (1.0 - target)


@dataclass(frozen=True, slots=True)
class BudgetStatus:
    target: float
    counts: Counts
    availability: float | None
    allowed_bad: float
    consumed_ratio: float
    remaining_ratio: float

    @property
    def exhausted(self) -> bool:
        return self.remaining_ratio <= 0


def budget_status(counts: Counts, target: float) -> BudgetStatus:
    """Error budget for the SLO window. remaining_ratio can be negative (overspent)."""
    _check_target(target)
    consumed = burn_rate(counts, target)
    return BudgetStatus(
        target=target,
        counts=counts,
        availability=counts.availability,
        allowed_bad=counts.total * (1.0 - target),
        consumed_ratio=consumed,
        remaining_ratio=1.0 - consumed,
    )


@dataclass(frozen=True, slots=True)
class BurnRule:
    name: str
    severity: Severity
    long_window: timedelta
    short_window: timedelta
    factor: float

    def budget_consumed(self, period: timedelta) -> float:
        """Share of the period's budget spent when this rule first fires (workbook formula)."""
        return self.factor * (self.long_window / period)


DEFAULT_BURN_RULES: tuple[BurnRule, ...] = (
    BurnRule("fast-burn", "page", timedelta(hours=1), timedelta(minutes=5), 14.4),
    BurnRule("medium-burn", "page", timedelta(hours=6), timedelta(minutes=30), 6.0),
    BurnRule("slow-burn", "ticket", timedelta(days=3), timedelta(hours=6), 1.0),
)


@dataclass(frozen=True, slots=True)
class BurnEvaluation:
    rule: BurnRule
    long_rate: float
    short_rate: float

    @property
    def firing(self) -> bool:
        return self.long_rate >= self.rule.factor and self.short_rate >= self.rule.factor


def evaluate_burn_rules(
    counts_for: Callable[[timedelta], Counts],
    target: float,
    rules: Iterable[BurnRule] = DEFAULT_BURN_RULES,
) -> list[BurnEvaluation]:
    """Evaluate every rule. ``counts_for(window)`` returns counts for [now - window, now)."""
    cache: dict[timedelta, Counts] = {}

    def get(window: timedelta) -> Counts:
        if window not in cache:
            cache[window] = counts_for(window)
        return cache[window]

    return [
        BurnEvaluation(
            rule=rule,
            long_rate=burn_rate(get(rule.long_window), target),
            short_rate=burn_rate(get(rule.short_window), target),
        )
        for rule in rules
    ]


def counts_in_window(
    samples: Iterable[tuple[datetime, bool]], now: datetime, window: timedelta
) -> Counts:
    """Count (timestamp, ok) samples in [now - window, now)."""
    start = now - window
    total = bad = 0
    for ts, ok in samples:
        if start <= ts < now:
            total += 1
            if not ok:
                bad += 1
    return Counts(total, bad)


@dataclass(frozen=True, slots=True)
class LatencyStatus:
    threshold_ms: float
    p95_ms: float | None

    @property
    def met(self) -> bool | None:
        return None if self.p95_ms is None else self.p95_ms <= self.threshold_ms


def format_ratio(value: float | None, digits: int = 3) -> str:
    return "n/a" if value is None else f"{value * 100:.{digits}f}%"
