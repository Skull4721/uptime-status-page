"""TCP port check: can we complete a TCP handshake?"""

from __future__ import annotations

import asyncio
import contextlib
import time

from ..config import TcpOptions
from ..domain import Outcome, Probe


async def check_tcp(
    opts: TcpOptions, timeout_s: float, latency_threshold_ms: float | None
) -> Probe:
    start = time.perf_counter()
    try:
        async with asyncio.timeout(timeout_s):
            _reader, writer = await asyncio.open_connection(opts.host, opts.port)
    except TimeoutError:
        return Probe(Outcome.DOWN, f"timeout after {timeout_s:g}s")
    except OSError as exc:
        return Probe(Outcome.DOWN, f"connection failed: {exc.strerror or exc}")
    latency_ms = (time.perf_counter() - start) * 1000
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    if latency_threshold_ms is not None and latency_ms > latency_threshold_ms:
        return Probe(Outcome.DEGRADED, f"slow connect {latency_ms:.0f} ms", latency_ms)
    return Probe(Outcome.UP, f"port {opts.port} open", latency_ms)
