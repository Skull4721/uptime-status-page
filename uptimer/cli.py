"""Command line entry point: ``uptimer <command>``."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import logging
import os
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path

import uvicorn

from .checks import CheckRunner
from .clock import SystemClock
from .config import AppConfig, ConfigError, Settings, load_config
from .db import make_engine
from .store import Store

log = logging.getLogger("uptimer")


def _settings(args: argparse.Namespace) -> Settings:
    settings = Settings.from_env()
    overrides = {}
    if getattr(args, "config", None):
        overrides["config_path"] = args.config
    if getattr(args, "database_url", None):
        overrides["database_url"] = args.database_url
    return dataclasses.replace(settings, **overrides)


def _open(settings: Settings) -> tuple[Store, AppConfig]:
    config = load_config(settings.config_path)
    store = Store(make_engine(settings.database_url))
    store.create_schema()
    report = store.sync_checks(config.checks, SystemClock().now())
    if report.added or report.updated or report.removed:
        log.info(
            "synced checks from %s: +%d ~%d -%d",
            settings.config_path,
            len(report.added),
            len(report.updated),
            len(report.removed),
        )
    return store, config


def _web_app(
    settings: Settings, store: Store, config: AppConfig, *, scheduler: bool, public_url: str | None
):
    from .web.app import AppContext, create_app

    ctx = AppContext(
        settings=settings,
        store=store,
        config=config,
        run_scheduler=scheduler,
        public_url=public_url,
    )
    return create_app(ctx)


def cmd_validate(args: argparse.Namespace) -> int:
    settings = _settings(args)
    config = load_config(settings.config_path)
    print(f"{settings.config_path}: OK, {len(config.checks)} checks")
    for spec in config.checks:
        print(f"  {spec.id:<20} {spec.type:<5} every {spec.interval_s:g}s  {spec.target}")
    return 0


def cmd_init_db(args: argparse.Namespace) -> int:
    store, _ = _open(_settings(args))
    store.engine.dispose()
    print("database ready")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    settings = _settings(args)
    store, config = _open(settings)
    app = _web_app(
        settings, store, config, scheduler=not args.no_scheduler, public_url=args.public_url
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    settings = _settings(args)
    config = load_config(settings.config_path)
    specs = [s for s in config.checks if args.check_id in (None, s.id)]
    if not specs:
        print(f"no check with id {args.check_id}", file=sys.stderr)
        return 2

    async def run() -> int:
        failed = 0
        async with CheckRunner() as runner:
            results = await asyncio.gather(*(runner.run(s) for s in specs))
        for r in results:
            latency = f"{r.latency_ms:.0f} ms" if r.latency_ms is not None else "-"
            print(f"{r.check_id:<20} {r.outcome.value:<9} {latency:>8}  {r.reason}")
            failed += not r.ok
        return 1 if failed else 0

    return asyncio.run(run())


def cmd_backfill(args: argparse.Namespace) -> int:
    from .demo.backfill import apply_history, generate_history

    settings = _settings(args)
    store, config = _open(settings)
    now = SystemClock().now()
    history = generate_history(config.checks, now, days=args.days, seed=args.seed)
    summary = apply_history(store, config.checks, history, now)
    store.engine.dispose()
    print(
        f"backfilled {summary.rollups} hourly rollups, {summary.results} raw results, "
        f"{summary.incidents} incidents ({summary.open_incidents} still open)"
    )
    return 0


def cmd_rollup(args: argparse.Namespace) -> int:
    settings = _settings(args)
    store = Store(make_engine(settings.database_url))
    store.create_schema()
    now = SystemClock().now()
    rolled = store.rollup(now)
    raw, old = store.prune(now, timedelta(days=settings.raw_retention_days))
    store.engine.dispose()
    print(f"rolled up {rolled} hours; deleted {raw} raw results and {old} old rollups")
    return 0


def _demo_service_server(host: str, port: int, cert_dir: Path) -> uvicorn.Server:
    from .demo.certs import generate_self_signed
    from .demo.service import create_demo_app

    cert = generate_self_signed("localhost", valid_days=15)
    cert_file, key_file = cert_dir / "demo-cert.pem", cert_dir / "demo-key.pem"
    cert_file.write_bytes(cert.cert_pem)
    key_file.write_bytes(cert.key_pem)
    os.chmod(key_file, 0o600)
    config = uvicorn.Config(
        create_demo_app(),
        host=host,
        port=port,
        log_level="warning",
        ssl_certfile=str(cert_file),
        ssl_keyfile=str(key_file),
    )
    return uvicorn.Server(config)


def cmd_demo_service(args: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="uptimer-demo-") as tmp:
        server = _demo_service_server(args.host, args.port, Path(tmp))
        print(f"flaky demo service on https://{args.host}:{args.port} (self-signed certificate)")
        asyncio.run(server.serve())
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    """Demo service + backfilled history + status page with the scheduler, in one process."""
    from .demo.backfill import apply_history, generate_history

    demo_password = not os.environ.get("ADMIN_PASSWORD")
    if demo_password:
        os.environ["ADMIN_PASSWORD"] = "demo"  # noqa: S105 - local demo only
        log.warning("ADMIN_PASSWORD not set; using 'demo' for this local demo (user: admin)")
    if not os.environ.get("UPTIMER_CONFIG") and not args.config:
        args.config = str(Path(__file__).resolve().parent.parent / "examples" / "demo.yaml")
    settings = _settings(args)
    store, config = _open(settings)
    if not args.no_backfill:
        now = SystemClock().now()
        summary = apply_history(
            store, config.checks, generate_history(config.checks, now, seed=args.seed), now
        )
        log.info(
            "backfilled %d incidents and %d hourly rollups", summary.incidents, summary.rollups
        )

    async def run() -> None:
        with tempfile.TemporaryDirectory(prefix="uptimer-demo-") as tmp:
            service = _demo_service_server(args.host, args.service_port, Path(tmp))
            app = _web_app(
                settings,
                store,
                config,
                scheduler=True,
                public_url=f"http://{args.host}:{args.port}/",
            )
            web = uvicorn.Server(
                uvicorn.Config(app, host=args.host, port=args.port, log_level="info")
            )
            print(
                f"\n  Status page: http://{args.host}:{args.port}/"
                f"\n  Admin:       http://{args.host}:{args.port}/admin  (admin / "
                f"{'demo' if demo_password else '<ADMIN_PASSWORD>'})"
                f"\n  Metrics:     http://{args.host}:{args.port}/metrics\n"
            )
            await asyncio.gather(service.serve(), web.serve())

    asyncio.run(run())
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="uptimer", description=__doc__)
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, func, help_text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--config", help="checks YAML (default: $UPTIMER_CONFIG)")
        p.add_argument("--database-url", help="SQLAlchemy URL (default: $DATABASE_URL)")
        p.set_defaults(func=func)
        return p

    add("validate", cmd_validate, "validate the YAML config")
    add("init-db", cmd_init_db, "create tables and sync checks from YAML")

    p = add("serve", cmd_serve, "run the status page (and the scheduler)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8119)
    p.add_argument("--no-scheduler", action="store_true", help="web only, no checks")
    p.add_argument("--public-url", help="status page URL used in notifications")

    p = add("check", cmd_check, "run checks once and print the results")
    p.add_argument("check_id", nargs="?")

    p = add("backfill", cmd_backfill, "write synthetic history for the configured checks")
    p.add_argument("--days", type=int, default=90)
    p.add_argument("--seed", type=int, default=42)

    add("rollup", cmd_rollup, "roll up raw results and apply retention")

    p = add("demo-service", cmd_demo_service, "run only the flaky demo service")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8120)

    p = add("demo", cmd_demo, "demo service + backfill + status page in one command")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8119)
    p.add_argument("--service-port", type=int, default=8120)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--no-backfill", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)sZ %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        return args.func(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:  # pragma: no cover
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
