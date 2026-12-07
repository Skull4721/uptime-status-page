from __future__ import annotations

import pytest
import yaml
from fastapi.testclient import TestClient

from uptimer.config import AppConfig, Settings, parse_config
from uptimer.demo.backfill import apply_history, generate_history
from uptimer.domain import Outcome, Status
from uptimer.reports import overall_status, uptime_from_bars
from uptimer.web.app import AppContext, create_app

AUTH = ("admin", "s3cret")
SAME_ORIGIN = {"Origin": "http://testserver"}


@pytest.fixture
def config_file(tmp_path):
    path = tmp_path / "checks.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "title": "Test Status",
                "checks": [
                    {
                        "id": "website",
                        "name": "Website",
                        "type": "http",
                        "group": "Public",
                        "http": {"url": "https://www.example.test/"},
                    },
                    {
                        "id": "payments",
                        "name": "Payments",
                        "type": "http",
                        "group": "Back office",
                        "latency_threshold_ms": 300,
                        "slo": {"availability_target": 0.995, "latency_p95_ms": 250},
                        "http": {"url": "https://pay.example.test/"},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def ctx(store, clock, config_file):
    from uptimer.config import load_config

    config = load_config(config_file)
    store.sync_checks(config.checks, clock.now())
    settings = Settings(config_path=str(config_file), admin_password="s3cret")
    return AppContext(settings=settings, store=store, config=config, clock=clock)


@pytest.fixture
def client(ctx):
    with TestClient(create_app(ctx)) as c:
        yield c


def seed(ctx):
    history = generate_history(
        ctx.config.checks, ctx.clock.now(), days=10, raw_days=1, step_s=300, seed=7
    )
    apply_history(ctx.store, ctx.config.checks, history, ctx.clock.now())


def test_status_page_renders_bars_and_groups(client, ctx):
    seed(ctx)
    html = client.get("/").text
    assert "Test Status" in html
    assert html.index("Public") < html.index("Back office")  # YAML order
    assert html.count('class="bars"') == 2
    assert "90 days ago" in html
    resp = client.get("/")
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert "script-src 'none'" in resp.headers["Content-Security-Policy"]


def test_status_page_shows_open_incident(client, ctx, make_spec):
    spec = ctx.config.checks[0]
    from uptimer.domain import CheckResult

    for _ in range(3):
        ctx.store.record_result(
            CheckResult(spec.id, ctx.clock.now(), Outcome.DOWN, "unexpected status 502"), spec
        )
        ctx.clock.advance(seconds=30)
    html = client.get("/").text
    assert "Current incidents" in html
    assert "unexpected status 502" in html
    data = client.get("/api/v1/status").json()
    assert data["status"] == "major_outage"  # the only component with data is down
    assert data["open_incidents"][0]["check_id"] == "website"
    assert client.get("/api/v1/incidents?open_only=true").json()[0]["open"] is True


def test_json_api(client, ctx):
    seed(ctx)
    status = client.get("/api/v1/status").json()
    assert {c["id"] for c in status["components"]} == {"website", "payments"}
    uptime = client.get("/api/v1/components/website/uptime?days=10").json()
    assert len(uptime["days"]) == 10
    assert client.get("/api/v1/components/nope/uptime").status_code == 404
    assert client.get("/api/v1/components/website/uptime?days=0").status_code == 422
    slo = {s["id"]: s for s in client.get("/api/v1/slo").json()}
    assert slo["payments"]["target"] == 0.995
    assert [b["rule"] for b in slo["payments"]["burn_rates"]] == [
        "fast-burn",
        "medium-burn",
        "slow-burn",
    ]
    assert slo["payments"]["latency"]["p95_target_ms"] == 250
    assert slo["website"]["latency"] is None
    assert client.get("/healthz").text == "ok"


def test_metrics_endpoint(client, ctx):
    seed(ctx)
    text = client.get("/metrics").text
    assert 'uptimer_slo_target_ratio{check="payments"} 0.995' in text
    assert 'uptimer_slo_burn_rate{check="website",window="5m"}' in text
    assert 'uptimer_slo_burn_alert_firing{check="website",rule="fast-burn",severity="page"}' in text
    assert 'uptimer_check_status{check="website",status="up"}' in text
    assert "uptimer_latency_p95_seconds" in text


def test_admin_requires_auth(client, ctx):
    assert client.get("/admin").status_code == 401
    assert client.get("/admin", auth=("admin", "wrong")).status_code == 401
    assert client.get("/admin", auth=("root", "s3cret")).status_code == 401
    seed(ctx)
    page = client.get("/admin", auth=AUTH)
    assert page.status_code == 200
    assert "SLOs and error budgets" in page.text
    assert "fast-burn" in page.text
    assert "Table 5-8" in page.text


def test_admin_disabled_without_password(store, clock, config_file):
    config = AppConfig()
    ctx = AppContext(
        settings=Settings(config_path=str(config_file)), store=store, config=config, clock=clock
    )
    with TestClient(create_app(ctx)) as c:
        assert c.get("/admin", auth=AUTH).status_code == 503


def test_admin_post_requires_same_origin(client):
    assert client.post("/admin/reload", auth=AUTH).status_code == 403
    evil = {"Origin": "https://evil.example"}
    assert client.post("/admin/reload", auth=AUTH, headers=evil).status_code == 403
    ok = client.post("/admin/reload", auth=AUTH, headers=SAME_ORIGIN, follow_redirects=False)
    assert ok.status_code == 303


def test_admin_add_toggle_delete_check(client, ctx):
    form = {
        "id": "dns-check",
        "name": "DNS",
        "type": "dns",
        "target": "example.test",
        "record_type": "A",
        "expected": "93.184.215.14",
        "interval_s": "60",
        "timeout_s": "5",
    }
    r = client.post("/admin/checks", data=form, auth=AUTH, headers=SAME_ORIGIN)
    assert "Added check dns-check" in r.text
    assert ctx.store.get_check("dns-check").source == "form"

    r = client.post("/admin/checks/dns-check/toggle", auth=AUTH, headers=SAME_ORIGIN)
    assert "Paused dns-check" in r.text
    assert not ctx.store.get_check("dns-check").spec.enabled

    r = client.post("/admin/checks/dns-check/delete", auth=AUTH, headers=SAME_ORIGIN)
    assert "Deleted dns-check" in r.text
    assert (
        client.post("/admin/checks/dns-check/delete", auth=AUTH, headers=SAME_ORIGIN).status_code
        == 404
    )
    assert (
        client.post("/admin/checks/dns-check/toggle", auth=AUTH, headers=SAME_ORIGIN).status_code
        == 404
    )

    bad = client.post("/admin/checks", data={**form, "target": ""}, auth=AUTH, headers=SAME_ORIGIN)
    assert "Check not saved" in bad.text


def test_admin_reload_reports_changes_and_errors(client, ctx, config_file):
    data = yaml.safe_load(config_file.read_text())
    data["checks"].pop()
    config_file.write_text(yaml.safe_dump(data))
    r = client.post("/admin/reload", auth=AUTH, headers=SAME_ORIGIN)
    assert "0 added, 0 updated, 1 removed" in r.text
    config_file.write_text("checks: [")
    r = client.post("/admin/reload", auth=AUTH, headers=SAME_ORIGIN)
    assert "Reload failed" in r.text
    assert [c.spec.id for c in ctx.store.list_checks()] == ["website"]


def test_app_with_scheduler_lifespan(store, clock, config_file):
    config = parse_config({"checks": [], "notifications": {"console": False}})
    ctx = AppContext(
        settings=Settings(config_path=str(config_file), admin_password="s3cret"),
        store=store,
        config=config,
        clock=clock,
        run_scheduler=True,
    )
    with TestClient(create_app(ctx)) as c:
        assert ctx.scheduler is not None
        assert "Scheduler: running" in c.get("/admin", auth=AUTH).text
    assert ctx.scheduler is None


def test_overall_status_rules():
    U, D, G, X = Status.UP, Status.DOWN, Status.DEGRADED, Status.UNKNOWN
    assert overall_status([]) == "unknown"
    assert overall_status([X, X]) == "unknown"
    assert overall_status([U, U, X]) == "operational"
    assert overall_status([U, G]) == "degraded"
    assert overall_status([U, D, G]) == "partial_outage"
    assert overall_status([D, D, X]) == "major_outage"
    assert uptime_from_bars([]) is None
