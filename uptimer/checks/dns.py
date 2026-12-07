"""DNS check: the name resolves and (optionally) returns the expected records.

A and AAAA lookups go through the system resolver (``getaddrinfo``), so they see
the same answers as the services being monitored, /etc/hosts included. Other
record types use dnspython, optionally against a specific nameserver.
"""

from __future__ import annotations

import asyncio
import socket
import time
from collections.abc import Awaitable, Callable

import dns.asyncresolver
import dns.exception
import dns.resolver

from ..config import DnsOptions
from ..domain import Outcome, Probe

Resolver = Callable[[DnsOptions, float], Awaitable[list[str]]]


class DnsLookupError(Exception):
    pass


def normalize_record(value: str) -> str:
    return value.strip().strip('"').rstrip(".").lower()


def evaluate_dns(answers: list[str], opts: DnsOptions, latency_ms: float) -> Probe:
    """All expected values must be present; extra answers are fine (pure)."""
    got = sorted({normalize_record(a) for a in answers})
    detail = {"answers": got}
    if not got:
        return Probe(Outcome.DOWN, f"no {opts.record_type} records", latency_ms, detail)
    missing = sorted({normalize_record(e) for e in opts.expected} - set(got))
    if missing:
        return Probe(
            Outcome.DOWN, f"expected {', '.join(missing)}; got {', '.join(got)}", latency_ms, detail
        )
    return Probe(Outcome.UP, f"{opts.record_type} {', '.join(got)}", latency_ms, detail)


async def system_resolver(opts: DnsOptions, timeout_s: float) -> list[str]:
    if opts.record_type in ("A", "AAAA") and opts.nameserver is None:
        family = socket.AF_INET if opts.record_type == "A" else socket.AF_INET6
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(opts.name, None, family=family, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise DnsLookupError(f"resolution failed: {exc.strerror or exc}") from exc
        return [str(info[4][0]) for info in infos]

    resolver = dns.asyncresolver.Resolver()
    if opts.nameserver:
        resolver.nameservers = [opts.nameserver]
    try:
        answer = await resolver.resolve(opts.name, opts.record_type, lifetime=timeout_s)
    except dns.resolver.NXDOMAIN as exc:
        raise DnsLookupError("NXDOMAIN") from exc
    except dns.resolver.NoAnswer as exc:
        raise DnsLookupError(f"no {opts.record_type} answer") from exc
    except dns.exception.DNSException as exc:
        raise DnsLookupError(f"{type(exc).__name__}: {exc}") from exc
    records = []
    for rdata in answer:
        if opts.record_type == "MX":
            records.append(str(rdata.exchange))
        else:
            records.append(rdata.to_text())
    return records


async def check_dns(
    opts: DnsOptions, timeout_s: float, resolver: Resolver = system_resolver
) -> Probe:
    start = time.perf_counter()
    try:
        async with asyncio.timeout(timeout_s):
            answers = await resolver(opts, timeout_s)
    except TimeoutError:
        return Probe(Outcome.DOWN, f"timeout after {timeout_s:g}s")
    except DnsLookupError as exc:
        return Probe(Outcome.DOWN, str(exc))
    latency_ms = (time.perf_counter() - start) * 1000
    return evaluate_dns(answers, opts, latency_ms)
