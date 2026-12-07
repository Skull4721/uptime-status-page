"""Fixed-bucket latency histograms.

Percentiles cannot be averaged across hours, but bucket counts can be summed.
Hourly rollups therefore store bucket counts, and p95 over any window is
estimated from the merged histogram with linear interpolation inside the
bucket (the same method as Prometheus ``histogram_quantile``).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

# Upper bounds in milliseconds. A final overflow bucket catches everything above.
BUCKETS_MS: tuple[float, ...] = (
    25,
    50,
    100,
    200,
    300,
    500,
    750,
    1000,
    1500,
    2000,
    3000,
    5000,
    10000,
)
NUM_BUCKETS = len(BUCKETS_MS) + 1


def empty() -> list[int]:
    return [0] * NUM_BUCKETS


def bucket_index(latency_ms: float) -> int:
    for i, bound in enumerate(BUCKETS_MS):
        if latency_ms <= bound:
            return i
    return len(BUCKETS_MS)


def from_samples(latencies: Iterable[float]) -> list[int]:
    hist = empty()
    for value in latencies:
        hist[bucket_index(value)] += 1
    return hist


def merge(histograms: Iterable[Sequence[int]]) -> list[int]:
    total = empty()
    for hist in histograms:
        if len(hist) != NUM_BUCKETS:
            raise ValueError(f"histogram must have {NUM_BUCKETS} buckets, got {len(hist)}")
        for i, count in enumerate(hist):
            total[i] += count
    return total


def quantile(hist: Sequence[int], q: float) -> float | None:
    """Estimate the q-quantile (0 < q <= 1). Returns None for an empty histogram.

    Values in the overflow bucket are reported as the last finite bound, which
    under-reports extreme outliers; callers compare against SLO thresholds well
    below that bound.
    """
    if not 0 < q <= 1:
        raise ValueError("q must be in (0, 1]")
    total = sum(hist)
    if total == 0:
        return None
    rank = q * total
    cumulative = 0
    for i, count in enumerate(hist):
        if count == 0:
            continue
        if cumulative + count >= rank:
            if i >= len(BUCKETS_MS):
                return float(BUCKETS_MS[-1])
            lower = 0.0 if i == 0 else float(BUCKETS_MS[i - 1])
            upper = float(BUCKETS_MS[i])
            fraction = (rank - cumulative) / count
            return lower + (upper - lower) * fraction
        cumulative += count
    return float(BUCKETS_MS[-1])  # pragma: no cover - loop always returns


def fraction_at_or_below(hist: Sequence[int], threshold_ms: float) -> float | None:
    """Share of samples in buckets whose upper bound is <= threshold (conservative)."""
    total = sum(hist)
    if total == 0:
        return None
    good = sum(c for c, bound in zip(hist, BUCKETS_MS, strict=False) if bound <= threshold_ms)
    return good / total
