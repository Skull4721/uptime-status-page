"""Runs one check with timeout and retries and turns the probe into a CheckResult."""

from __future__ import annotations

import asyncio
from types import TracebackType

import httpx

from ..clock import Clock, SystemClock
from ..config import CheckSpec
from ..domain import CheckResult, Outcome, Probe
from .dns import Resolver, check_dns, system_resolver
from .http import check_http
from .tcp import check_tcp
from .tls import CertFetcher, check_tls, fetch_peer_certificate

USER_AGENT = "uptimer/0.1 (+https://github.com/Skull4721/uptime-status-page)"


class CheckRunner:
    """Owns the shared HTTP clients. Use as an async context manager."""

    def __init__(
        self,
        clock: Clock | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: Resolver = system_resolver,
        cert_fetcher: CertFetcher = fetch_peer_certificate,
        sleep=asyncio.sleep,
    ) -> None:
        self.clock = clock or SystemClock()
        self._resolver = resolver
        self._cert_fetcher = cert_fetcher
        self._sleep = sleep
        headers = {"User-Agent": USER_AGENT}
        limits = httpx.Limits(max_connections=50, max_keepalive_connections=10)
        self._clients = {
            verify: httpx.AsyncClient(
                verify=verify, transport=transport, headers=headers, limits=limits
            )
            for verify in (True, False)
        }

    async def __aenter__(self) -> CheckRunner:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        for client in self._clients.values():
            await client.aclose()

    async def probe(self, spec: CheckSpec) -> Probe:
        """One attempt, bounded by the check timeout (plus a small grace period)."""
        try:
            async with asyncio.timeout(spec.timeout_s + 1):
                return await self._dispatch(spec)
        except TimeoutError:
            return Probe(Outcome.DOWN, f"timeout after {spec.timeout_s:g}s")

    async def _dispatch(self, spec: CheckSpec) -> Probe:
        if spec.http is not None:
            client = self._clients[spec.http.verify_tls]
            return await check_http(spec.http, client, spec.timeout_s, spec.latency_threshold_ms)
        if spec.tcp is not None:
            return await check_tcp(spec.tcp, spec.timeout_s, spec.latency_threshold_ms)
        if spec.dns is not None:
            return await check_dns(spec.dns, spec.timeout_s, self._resolver)
        if spec.tls is not None:
            return await check_tls(spec.tls, spec.timeout_s, self.clock.now(), self._cert_fetcher)
        raise ValueError(f"check {spec.id} has no options")  # pragma: no cover

    async def run(self, spec: CheckSpec) -> CheckResult:
        """Run with retries: a failure is only reported after every attempt failed."""
        attempts = 0
        probe = Probe(Outcome.DOWN, "not run")
        for attempt in range(spec.retries + 1):
            attempts = attempt + 1
            probe = await self.probe(spec)
            if probe.outcome is not Outcome.DOWN:
                break
            if attempt < spec.retries and spec.retry_delay_s > 0:
                await self._sleep(spec.retry_delay_s)
        return CheckResult(
            check_id=spec.id,
            ts=self.clock.now(),
            outcome=probe.outcome,
            reason=probe.reason,
            latency_ms=probe.latency_ms,
            attempts=attempts,
            detail=probe.detail,
        )
