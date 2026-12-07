"""TLS certificate expiry check.

Days left <= warn_days (default 21) marks the check DEGRADED; <= critical_days
(default 7) or already expired marks it DOWN so an incident opens and someone
is notified while there is still time to renew.
"""

from __future__ import annotations

import asyncio
import contextlib
import ssl
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from cryptography import x509

from ..config import TlsOptions
from ..domain import Outcome, Probe

CertFetcher = Callable[[TlsOptions, float], Awaitable[bytes]]


def parse_certificate(der: bytes) -> x509.Certificate:
    try:
        return x509.load_der_x509_certificate(der)
    except ValueError as exc:
        raise ValueError(f"could not parse certificate: {exc}") from exc


def certificate_not_after(der: bytes) -> datetime:
    return parse_certificate(der).not_valid_after_utc


def days_left(not_after: datetime, now: datetime) -> float:
    return (not_after - now).total_seconds() / 86400


def evaluate_tls(
    not_after: datetime, now: datetime, opts: TlsOptions, latency_ms: float | None = None
) -> Probe:
    """Classify a certificate by its remaining lifetime (pure)."""
    left = days_left(not_after, now)
    detail = {"not_after": not_after.isoformat(), "days_left": round(left, 2)}
    if left <= 0:
        return Probe(Outcome.DOWN, f"certificate expired {not_after:%Y-%m-%d}", latency_ms, detail)
    whole = int(left)
    if left <= opts.critical_days:
        reason = f"certificate expires in {whole} days (critical <= {opts.critical_days})"
        return Probe(Outcome.DOWN, reason, latency_ms, detail)
    if left <= opts.warn_days:
        reason = f"certificate expires in {whole} days (warn <= {opts.warn_days})"
        return Probe(Outcome.DEGRADED, reason, latency_ms, detail)
    return Probe(Outcome.UP, f"certificate valid for {whole} days", latency_ms, detail)


def _ssl_context(verify: bool) -> ssl.SSLContext:
    if verify:
        return ssl.create_default_context()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # expiry is still checked; chain trust is not
    return ctx


async def fetch_peer_certificate(opts: TlsOptions, timeout_s: float) -> bytes:
    server_name = opts.server_name or opts.host
    async with asyncio.timeout(timeout_s):
        _reader, writer = await asyncio.open_connection(
            opts.host, opts.port, ssl=_ssl_context(opts.verify), server_hostname=server_name
        )
    try:
        ssl_object = writer.get_extra_info("ssl_object")
        der = ssl_object.getpeercert(binary_form=True) if ssl_object else None
    finally:
        writer.close()
        with contextlib.suppress(OSError, ssl.SSLError):
            await writer.wait_closed()
    if not der:
        raise ssl.SSLError("server sent no certificate")
    return der


async def check_tls(
    opts: TlsOptions,
    timeout_s: float,
    now: datetime | None = None,
    fetcher: CertFetcher = fetch_peer_certificate,
) -> Probe:
    start = time.perf_counter()
    try:
        der = await fetcher(opts, timeout_s)
    except TimeoutError:
        return Probe(Outcome.DOWN, f"timeout after {timeout_s:g}s")
    except ssl.SSLCertVerificationError as exc:
        return Probe(Outcome.DOWN, f"certificate verification failed: {exc.verify_message}")
    except (ssl.SSLError, OSError) as exc:
        return Probe(Outcome.DOWN, f"TLS handshake failed: {exc}"[:300])
    latency_ms = (time.perf_counter() - start) * 1000
    try:
        not_after = certificate_not_after(der)
    except ValueError as exc:
        return Probe(Outcome.DOWN, str(exc)[:300], latency_ms)
    return evaluate_tls(not_after, now or datetime.now(UTC), opts, latency_ms)
