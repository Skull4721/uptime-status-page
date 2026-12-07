"""A tiny flaky service to monitor in demo mode.

Endpoints:
  /healthy      fast 200
  /api/orders   200 JSON with {"status": "ok"} (keyword check)
  /slow         200 after 0.6-1.4 s (latency threshold and latency SLO)
  /flaky        503 for the first 3 minutes of every 20-minute block, plus 5% random 500s
  /down         always 503
It is served over HTTPS with a short-lived self-signed certificate so the TLS
expiry check has something to warn about.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Callable
from datetime import UTC, datetime

from fastapi import FastAPI
from fastapi.responses import JSONResponse

OUTAGE_BLOCK_MINUTES = 20
OUTAGE_MINUTES = 3


def in_scheduled_outage(now: datetime) -> bool:
    minute_of_day = now.hour * 60 + now.minute
    return minute_of_day % OUTAGE_BLOCK_MINUTES < OUTAGE_MINUTES


def create_demo_app(
    rng: random.Random | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], object] = asyncio.sleep,
) -> FastAPI:
    rng = rng or random.Random()
    app = FastAPI(title="uptimer flaky demo service", docs_url=None, redoc_url=None)

    @app.get("/healthy")
    async def healthy() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/orders")
    async def orders() -> dict[str, object]:
        await sleep(rng.uniform(0.02, 0.12))  # type: ignore[misc]
        return {"status": "ok", "orders_last_hour": rng.randint(40, 90)}

    @app.get("/slow")
    async def slow() -> dict[str, str]:
        await sleep(rng.uniform(0.6, 1.4))  # type: ignore[misc]
        return {"status": "ok"}

    @app.get("/flaky")
    async def flaky() -> JSONResponse:
        if in_scheduled_outage(now()):
            return JSONResponse({"status": "unavailable"}, status_code=503)
        if rng.random() < 0.05:
            return JSONResponse({"status": "error"}, status_code=500)
        return JSONResponse({"status": "ok"})

    @app.get("/down")
    async def down() -> JSONResponse:
        return JSONResponse({"status": "maintenance"}, status_code=503)

    return app
