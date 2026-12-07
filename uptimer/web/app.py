"""FastAPI app: public status page, admin page, JSON API and Prometheus metrics."""

from __future__ import annotations

import logging
import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest

from ..checks import CheckRunner
from ..clock import Clock, SystemClock
from ..config import AppConfig, CheckSpec, ConfigError, Settings, load_config
from ..forms import spec_from_form
from ..metrics import RunMetrics, StoreCollector
from ..notify import Dispatcher, build_notifiers
from ..reports import build_status_page, slo_report
from ..scheduler import Scheduler
from ..slo import DEFAULT_BURN_RULES, format_ratio
from ..store import Store

log = logging.getLogger(__name__)
HERE = Path(__file__).parent


@dataclass
class AppContext:
    settings: Settings
    store: Store
    config: AppConfig
    clock: Clock = field(default_factory=SystemClock)
    run_scheduler: bool = False
    public_url: str | None = None
    registry: CollectorRegistry = field(default_factory=CollectorRegistry)
    scheduler: Scheduler | None = None
    run_metrics: RunMetrics | None = None

    def enabled_specs(self) -> list[CheckSpec]:
        return [c.spec for c in self.store.list_checks(enabled_only=True)]


def _fmt_duration(delta: timedelta) -> str:
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h"


security = HTTPBasic(auto_error=False)


def require_admin(
    request: Request,
    creds: Annotated[HTTPBasicCredentials | None, Depends(security)],
) -> str:
    settings: Settings = request.app.state.ctx.settings
    password = settings.admin_password
    if not password:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Admin is disabled. Set ADMIN_PASSWORD to enable it.",
        )
    user_ok = pass_ok = False
    if creds is not None:
        # Compare both fields every time so timing does not reveal which one was wrong.
        user_ok = secrets.compare_digest(creds.username.encode(), settings.admin_user.encode())
        pass_ok = secrets.compare_digest(creds.password.encode(), password.encode())
    if not (user_ok and pass_ok):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Authentication required",
            headers={"WWW-Authenticate": 'Basic realm="uptimer admin"'},
        )
    return settings.admin_user


def same_origin(request: Request) -> None:
    """Basic-auth forms are CSRF-prone, so POSTs must come from this origin."""
    source = request.headers.get("origin") or request.headers.get("referer")
    if not source or urlsplit(source).netloc != request.headers.get("host"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "cross-origin request rejected")


Admin = Annotated[str, Depends(require_admin)]


def create_app(ctx: AppContext) -> FastAPI:
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.globals.update(fmt_ratio=format_ratio, fmt_duration=_fmt_duration)
    ctx.run_metrics = RunMetrics(ctx.registry)
    ctx.registry.register(StoreCollector(ctx.store, ctx.enabled_specs, ctx.clock))

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if not ctx.run_scheduler:
            yield
            return
        async with CheckRunner(ctx.clock) as runner, httpx.AsyncClient() as client:
            notifiers = build_notifiers(ctx.config.notifications, client, dict(os.environ))
            dispatcher = Dispatcher(ctx.store, notifiers, ctx.clock, ctx.public_url)
            ctx.scheduler = Scheduler(
                ctx.store,
                runner,
                dispatcher,
                ctx.clock,
                ctx.config.notifications,
                max_concurrency=ctx.settings.max_concurrency,
                maintenance_interval_s=ctx.settings.maintenance_interval_s,
                raw_retention=timedelta(days=ctx.settings.raw_retention_days),
                metrics=ctx.run_metrics,
            )
            await ctx.scheduler.start(ctx.enabled_specs())
            try:
                yield
            finally:
                await ctx.scheduler.stop()
                ctx.scheduler = None

    app = FastAPI(title="uptimer", lifespan=lifespan, docs_url="/api/docs", redoc_url=None)
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    app.state.ctx = ctx

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "script-src 'none'",
        )
        return response

    # ------------------------------------------------------------- public
    @app.get("/", response_class=HTMLResponse)
    def status_page(request: Request) -> HTMLResponse:
        page = build_status_page(ctx.store, ctx.enabled_specs(), ctx.clock.now())
        return templates.TemplateResponse(
            request,
            "status.html",
            {
                "page": page,
                "title": ctx.config.title,
                "now": ctx.clock.now(),
            },
        )

    @app.get("/healthz", response_class=PlainTextResponse)
    def healthz() -> str:
        return "ok"

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(generate_latest(ctx.registry), media_type=CONTENT_TYPE_LATEST)

    @app.get("/api/v1/status")
    def api_status() -> dict[str, Any]:
        page = build_status_page(ctx.store, ctx.enabled_specs(), ctx.clock.now(), days=90)
        return {
            "status": page.overall,
            "description": page.overall_text,
            "generated_at": page.generated_at.isoformat(),
            "components": [
                {
                    "id": c.spec.id,
                    "name": c.spec.name,
                    "group": c.spec.group,
                    "type": c.spec.type,
                    "status": c.status.value,
                    "uptime_90d": c.uptime_90d,
                    "last_checked_at": c.state.last_checked_at.isoformat()
                    if c.state and c.state.last_checked_at
                    else None,
                    "last_latency_ms": c.state.last_latency_ms if c.state else None,
                    "last_reason": c.state.last_reason if c.state else None,
                }
                for _, comps in page.groups
                for c in comps
            ],
            "open_incidents": [_incident_json(i, ctx) for i, _ in page.open_incidents],
        }

    @app.get("/api/v1/components/{check_id}/uptime")
    def api_uptime(check_id: str, days: int = 90) -> dict[str, Any]:
        if not 1 <= days <= 365:
            raise HTTPException(422, "days must be between 1 and 365")
        if ctx.store.get_check(check_id) is None:
            raise HTTPException(404, "unknown component")
        bars = ctx.store.day_bars(check_id, ctx.clock.now(), days)
        return {
            "id": check_id,
            "days": [
                {
                    "date": b.day.isoformat(),
                    "total": b.counts.total,
                    "bad": b.counts.bad,
                    "availability": b.availability,
                    "incidents": b.incidents,
                    "downtime_minutes": b.downtime_minutes,
                }
                for b in bars
            ],
        }

    @app.get("/api/v1/incidents")
    def api_incidents(open_only: bool = False, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 500))
        return [
            _incident_json(i, ctx) for i in ctx.store.incidents(open_only=open_only, limit=limit)
        ]

    @app.get("/api/v1/slo")
    def api_slo() -> list[dict[str, Any]]:
        now = ctx.clock.now()
        out = []
        for spec in ctx.enabled_specs():
            r = slo_report(ctx.store, spec, now)
            out.append(
                {
                    "id": spec.id,
                    "target": spec.slo.availability_target,
                    "window_days": spec.slo.window_days,
                    "availability": r.budget.availability,
                    "events": r.budget.counts.total,
                    "bad_events": r.budget.counts.bad,
                    "error_budget_remaining": r.budget.remaining_ratio,
                    "burn_rates": [
                        {
                            "rule": b.rule.name,
                            "severity": b.rule.severity,
                            "long_window_s": b.rule.long_window.total_seconds(),
                            "short_window_s": b.rule.short_window.total_seconds(),
                            "factor": b.rule.factor,
                            "long_rate": b.long_rate,
                            "short_rate": b.short_rate,
                            "firing": b.firing,
                        }
                        for b in r.burn
                    ],
                    "latency": None
                    if r.latency is None
                    else {
                        "p95_target_ms": r.latency.threshold_ms,
                        "p95_ms": r.latency.p95_ms,
                        "met": r.latency.met,
                    },
                }
            )
        return out

    # -------------------------------------------------------------- admin
    @app.get("/admin", response_class=HTMLResponse)
    def admin(
        request: Request, _user: Admin, msg: str | None = None, err: str | None = None
    ) -> HTMLResponse:
        now = ctx.clock.now()
        checks = ctx.store.list_checks()
        states = ctx.store.states()
        rows = []
        for stored in checks:
            spec = stored.spec
            rows.append(
                {
                    "stored": stored,
                    "spec": spec,
                    "state": states.get(spec.id),
                    "report": slo_report(ctx.store, spec, now) if spec.enabled else None,
                }
            )
        return templates.TemplateResponse(
            request,
            "admin.html",
            {
                "title": ctx.config.title,
                "rows": rows,
                "rules": DEFAULT_BURN_RULES,
                "period": timedelta(days=30),
                "notifications": ctx.store.recent_notifications(15),
                "config_path": ctx.settings.config_path,
                "config_name": Path(ctx.settings.config_path).name,
                "scheduler": ctx.scheduler,
                "msg": msg,
                "err": err,
                "now": now,
            },
        )

    def _redirect(msg: str | None = None, err: str | None = None) -> RedirectResponse:
        query = urlencode({k: v for k, v in (("msg", msg), ("err", err)) if v})
        return RedirectResponse(f"/admin?{query}" if query else "/admin", status_code=303)

    async def _apply() -> None:
        if ctx.scheduler is not None:
            await ctx.scheduler.reload(ctx.enabled_specs())

    @app.post("/admin/reload", dependencies=[Depends(same_origin)])
    async def admin_reload(_user: Admin) -> RedirectResponse:
        try:
            config = load_config(ctx.settings.config_path)
        except ConfigError as exc:
            return _redirect(err=f"Reload failed, nothing changed: {exc}")
        report = ctx.store.sync_checks(config.checks, ctx.clock.now())
        ctx.config = config
        await _apply()
        return _redirect(
            msg=f"Reloaded {Path(ctx.settings.config_path).name}: {len(report.added)} added, "
            f"{len(report.updated)} updated, {len(report.removed)} removed"
        )

    @app.post("/admin/checks", dependencies=[Depends(same_origin)])
    async def admin_add(request: Request, _user: Admin) -> RedirectResponse:
        form = await request.form()
        try:
            spec = spec_from_form({k: str(v) for k, v in form.items()})
        except ConfigError as exc:
            return _redirect(err=f"Check not saved: {exc}")
        created = ctx.store.upsert_check(spec, "form", ctx.clock.now())
        await _apply()
        return _redirect(msg=f"{'Added' if created else 'Updated'} check {spec.id}")

    @app.post("/admin/checks/{check_id}/toggle", dependencies=[Depends(same_origin)])
    async def admin_toggle(check_id: str, _user: Admin) -> RedirectResponse:
        stored = ctx.store.get_check(check_id)
        if stored is None:
            raise HTTPException(404, "unknown check")
        spec = stored.spec.model_copy(update={"enabled": not stored.spec.enabled})
        ctx.store.upsert_check(spec, stored.source, ctx.clock.now())
        await _apply()
        return _redirect(msg=f"{'Enabled' if spec.enabled else 'Paused'} {check_id}")

    @app.post("/admin/checks/{check_id}/delete", dependencies=[Depends(same_origin)])
    async def admin_delete(check_id: str, _user: Admin) -> RedirectResponse:
        if not ctx.store.delete_check(check_id):
            raise HTTPException(404, "unknown check")
        await _apply()
        return _redirect(msg=f"Deleted {check_id} (history kept)")

    return app


def _incident_json(incident: Any, ctx: AppContext) -> dict[str, Any]:
    now = ctx.clock.now()
    return {
        "id": incident.id,
        "check_id": incident.check_id,
        "started_at": incident.started_at.isoformat(),
        "resolved_at": incident.resolved_at.isoformat() if incident.resolved_at else None,
        "duration_s": incident.duration(now).total_seconds(),
        "reason": incident.reason,
        "last_reason": incident.last_reason,
        "open": incident.is_open,
    }
