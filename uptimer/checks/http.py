"""HTTP(S) check: status code, latency threshold, keyword present/absent."""

from __future__ import annotations

import time

import httpx

from ..config import HttpOptions
from ..domain import Outcome, Probe

MAX_BODY_BYTES = 1_000_000


def evaluate_http(
    status_code: int,
    body: str,
    latency_ms: float,
    opts: HttpOptions,
    latency_threshold_ms: float | None,
) -> Probe:
    """Decide the outcome of an HTTP response (pure)."""
    detail = {"status_code": status_code}
    if status_code not in opts.expected_status:
        return Probe(Outcome.DOWN, f"unexpected status {status_code}", latency_ms, detail)
    if opts.keyword:
        found = opts.keyword in body
        if opts.keyword_absent and found:
            return Probe(Outcome.DOWN, f"keyword '{opts.keyword}' present", latency_ms, detail)
        if not opts.keyword_absent and not found:
            return Probe(Outcome.DOWN, f"keyword '{opts.keyword}' missing", latency_ms, detail)
    if latency_threshold_ms is not None and latency_ms > latency_threshold_ms:
        return Probe(
            Outcome.DEGRADED,
            f"slow response {latency_ms:.0f} ms > {latency_threshold_ms:.0f} ms",
            latency_ms,
            detail,
        )
    return Probe(Outcome.UP, f"HTTP {status_code}", latency_ms, detail)


async def check_http(
    opts: HttpOptions,
    client: httpx.AsyncClient,
    timeout_s: float,
    latency_threshold_ms: float | None,
) -> Probe:
    start = time.perf_counter()
    try:
        response = await client.request(
            opts.method,
            opts.url,
            headers=opts.headers,
            follow_redirects=opts.follow_redirects,
            timeout=timeout_s,
        )
    except httpx.TimeoutException:
        return Probe(Outcome.DOWN, f"timeout after {timeout_s:g}s")
    except httpx.TooManyRedirects:
        return Probe(Outcome.DOWN, "too many redirects")
    except httpx.HTTPError as exc:
        return Probe(Outcome.DOWN, f"{type(exc).__name__}: {exc}"[:300])
    latency_ms = (time.perf_counter() - start) * 1000
    body = ""
    if opts.keyword:
        body = response.content[:MAX_BODY_BYTES].decode(response.encoding or "utf-8", "replace")
    return evaluate_http(response.status_code, body, latency_ms, opts, latency_threshold_ms)
