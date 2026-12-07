from __future__ import annotations

import itertools
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import respx
from fastapi.testclient import TestClient

from uptimer import cli
from uptimer.config import load_config
from uptimer.demo.backfill import DEMO_PROFILES, apply_history, generate_history, plan_outages
from uptimer.demo.service import create_demo_app, in_scheduled_outage
from uptimer.domain import Status

from .conftest import T0, TEST_DATABASE_URL

DEMO = Path(__file__).resolve().parent.parent / "examples" / "demo.yaml"


@pytest.fixture
def demo_specs():
    return load_config(DEMO).checks


def test_history_is_deterministic(demo_specs):
    a = generate_history(demo_specs[:2], T0, days=5, raw_days=1, step_s=600, seed=1)
    b = generate_history(demo_specs[:2], T0, days=5, raw_days=1, step_s=600, seed=1)
    c = generate_history(demo_specs[:2], T0, days=5, raw_days=1, step_s=600, seed=2)
    assert [r.outcome for r in a.results] == [r.outcome for r in b.results]
    assert [o.start for o in a.outages] == [o.start for o in b.outages]
    assert [o.start for o in a.outages] != [o.start for o in c.outages]
    with pytest.raises(ValueError, match="raw_days"):
        generate_history(demo_specs, T0, days=2, raw_days=2)


def test_outages_do_not_overlap_and_end_before_now():
    profile = DEMO_PROFILES["payments"]
    outages = plan_outages("payments", profile, T0, 90, random.Random(5))
    assert len(outages) == profile.outages
    for prev, nxt in itertools.pairwise(outages):
        assert prev.end + timedelta(hours=6) <= nxt.start
    assert all(o.end < T0 for o in outages)
    open_ = plan_outages(
        "legacy-reports", DEMO_PROFILES["legacy-reports"], T0, 90, random.Random(5)
    )
    assert open_[-1].end is None


def test_apply_history_sets_state_and_marks_history_notified(store, demo_specs):
    now = T0
    history = generate_history(demo_specs, now, days=6, raw_days=1, step_s=300, seed=3)
    summary = apply_history(store, demo_specs, history, now)
    assert summary.open_incidents == 1
    states = store.states()
    assert states["legacy-reports"].status is Status.DOWN
    assert states["search"].status in (Status.DEGRADED, Status.UP)
    resolved = [i for i in store.incidents(limit=100) if not i.is_open]
    assert all(store.notification_sent(f"incident:{i.id}:resolved") for i in resolved)
    bars = store.day_bars("website", now, 6)
    assert sum(b.counts.total for b in bars) > 0
    # Re-running replaces instead of duplicating.
    apply_history(store, demo_specs, history, now)
    assert len(store.incidents(limit=100)) == summary.incidents


def test_demo_service_endpoints():
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    clock = {"now": datetime(2026, 1, 1, 10, 1, tzinfo=UTC)}  # minute 1 of a 20-min block
    app = create_demo_app(random.Random(0), now=lambda: clock["now"], sleep=fake_sleep)
    with TestClient(app) as c:
        assert c.get("/healthy").json() == {"status": "ok"}
        assert '"status":"ok"' in c.get("/api/orders").text
        assert c.get("/slow").status_code == 200
        assert c.get("/down").status_code == 503
        assert c.get("/flaky").status_code == 503
        clock["now"] = datetime(2026, 1, 1, 10, 10, tzinfo=UTC)
        codes = [c.get("/flaky").status_code for _ in range(60)]
    assert codes.count(200) > 45
    assert any(0.6 <= s <= 1.4 for s in sleeps)
    assert in_scheduled_outage(datetime(2026, 1, 1, 0, 2, tzinfo=UTC))
    assert not in_scheduled_outage(datetime(2026, 1, 1, 0, 3, tzinfo=UTC))


# ----------------------------------------------------------------------- CLI
@pytest.fixture
def db_url(tmp_path):
    if TEST_DATABASE_URL.startswith("sqlite"):
        return f"sqlite:///{tmp_path / 'cli.db'}"
    return TEST_DATABASE_URL


def test_cli_validate_and_errors(capsys, tmp_path):
    assert cli.main(["validate", "--config", str(DEMO)]) == 0
    assert "8 checks" in capsys.readouterr().out
    bad = tmp_path / "bad.yaml"
    bad.write_text("checks: [{id: x}]")
    assert cli.main(["validate", "--config", str(bad)]) == 2
    assert "config error" in capsys.readouterr().err


def test_cli_init_backfill_rollup(capsys, db_url, monkeypatch):
    from uptimer.db import Base, make_engine

    engine = make_engine(db_url)
    Base.metadata.drop_all(engine)
    engine.dispose()
    monkeypatch.setenv("RAW_RETENTION_DAYS", "7")
    args = ["--config", str(DEMO), "--database-url", db_url]
    assert cli.main(["init-db", *args]) == 0
    assert cli.main(["backfill", "--days", "4", *args]) == 0
    out = capsys.readouterr().out
    assert "backfilled" in out
    assert "1 still open" in out
    assert cli.main(["rollup", "--database-url", db_url]) == 0
    assert "rolled up" in capsys.readouterr().out
    engine = make_engine(db_url)
    Base.metadata.drop_all(engine)
    engine.dispose()


@respx.mock
def test_cli_check_runs_once(capsys, tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        "checks:\n"
        "  - {id: ok, name: OK, type: http, retries: 0, http: {url: 'https://ok.example.test/'}}\n"
        "  - {id: bad, name: Bad, type: http, retries: 0,"
        " http: {url: 'https://bad.example.test/'}}\n"
    )
    respx.get("https://ok.example.test/").respond(200)
    respx.get("https://bad.example.test/").respond(500)
    assert cli.main(["check", "ok", "--config", str(cfg)]) == 0
    assert cli.main(["check", "--config", str(cfg)]) == 1
    assert cli.main(["check", "missing", "--config", str(cfg)]) == 2
    out = capsys.readouterr().out
    assert "unexpected status 500" in out
