# uptime-status-page

[![CI](https://github.com/Skull4721/uptime-status-page/actions/workflows/ci.yml/badge.svg)](https://github.com/Skull4721/uptime-status-page/actions/workflows/ci.yml)

A self-hosted uptime monitor and public status page with SRE-style SLOs. It does a small version of what Pingdom, Statuspage and Uptime Kuma do: it checks your services, opens and resolves incidents, alerts the right channel once, tracks error budgets, and shows a public status page with 90-day uptime bars.

![Public status page](docs/status-page.png)

## The problem

Small teams often find out a site is down from a customer. When they do add monitoring, it tends to page on every network blip, send the same alert twenty times, or say nothing about whether the service is meeting its reliability target. This project covers the whole loop:

- detect failures (HTTP, TCP, DNS, TLS expiry) without paging on single blips,
- notify once per incident, with reminders while it stays open,
- measure each component against an SLO and alert when the error budget burns too fast,
- tell customers what is going on through a public status page.

## Features

**Checks** (async, `httpx` + `asyncio`)
- **HTTP(S):** expected status codes, latency threshold (slow answers mark the check *degraded*), keyword present or absent, follow redirects on/off, TLS verification on/off, timeout.
- **TCP:** port accepts a connection.
- **DNS:** A/AAAA through the system resolver; CNAME/MX/TXT/NS through dnspython, optionally against a specific nameserver; checks for the expected records.
- **TLS certificate expiry:** degraded at 21 days left, down at 7 days left or expired (both thresholds configurable).
- Each check has its own interval, timeout, retries and retry delay. The scheduler runs one loop per check with ±10% jitter and a random start offset, behind a semaphore that caps concurrency.

**Incidents with flap protection**
- An incident opens after N consecutive failed runs and resolves after M consecutive successful runs (defaults 3 and 2, per check).
- The incident's start time is the first failure of the streak and its end time is the first success of the recovery streak, so durations reflect the real outage, not the confirmation delay.
- Each incident stores the first failure reason and the latest one.

**SLOs and error budgets**
- Per-component availability target over a rolling window (for example 99.9% over 30 days), error budget remaining (can go negative), and an optional latency SLO (p95 under X ms).
- Burn-rate alerts use the multiwindow, multi-burn-rate rules from the Google SRE Workbook, chapter 5 "Alerting on SLOs", Table 5-8 ([sre.google/workbook/alerting-on-slos](https://sre.google/workbook/alerting-on-slos/)):

  | Severity | Long window | Short window | Burn rate | Budget spent when it fires (30d) |
  |---|---|---|---|---|
  | page | 1 hour | 5 minutes | 14.4 | 2% |
  | page | 6 hours | 30 minutes | 6 | 5% |
  | ticket | 3 days | 6 hours | 1 | 10% |

  A rule fires only when both windows burn faster than the factor. The workbook recommends a short window of 1/12 of the long window so an alert clears soon after the problem is fixed; a test checks this property. Burn rate = observed error rate / (1 − SLO target).

**Notifications**
- Channels behind one `Notifier` interface: webhook (Slack, Discord, Microsoft Teams or generic JSON), SMTP email (STARTTLS + login), console.
- Deduplicated by a key stored in the database: one "opened" and one "resolved" message per incident, even across restarts. Reminders while an incident stays open use one key per reminder interval. Burn-rate alerts send once per episode plus a "back to normal" message.
- If every channel fails, the key is not recorded, so the next maintenance pass retries.

**Storage**
- SQLAlchemy 2.0: SQLite for local dev, PostgreSQL in CI and production.
- Raw results are rolled up into hourly rows (counts plus a latency histogram) and raw rows past retention (default 7 days) are deleted, but only after they are rolled up. SLO windows read rollups up to the watermark and raw rows after it.

**Web**
- Public status page: overall status banner, current incidents, components grouped as in the YAML with 90-day uptime bars (hover a bar for that day's uptime, incidents and downtime), 14-day incident history.
- Admin page (HTTP basic auth): SLO and error-budget table, burn rates for the three rule pairs, p95 latency against target, burn-rate rule table, YAML reload, a form to add or update checks, pause/resume/delete, and recent notifications.
- JSON API: `/api/v1/status`, `/api/v1/components/{id}/uptime?days=90`, `/api/v1/incidents`, `/api/v1/slo`; OpenAPI docs at `/api/docs`.
- Prometheus `/metrics`: run counters and latency histogram, plus scrape-time gauges for status, open incidents, SLO target, availability, error budget, burn rate per window, firing rules and p95 latency.

![Admin SLO view](docs/admin-slo.png)

## Quick start (demo, under 5 minutes)

The demo starts a small flaky service on port 8120 (HTTPS with a short-lived self-signed certificate), backfills 90 days of synthetic history, and runs the status page and scheduler on port 8119. You see bars, past incidents, one open incident and firing burn-rate alerts right away.

**Mac / Linux**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt -e .
uptimer demo
```

**Windows (PowerShell)**

```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt -e .
uptimer demo
```

Then open:

- Status page: http://127.0.0.1:8119/
- Admin: http://127.0.0.1:8119/admin (user `admin`, password `demo`; the demo password is for local use only, set `ADMIN_PASSWORD` for anything else)
- Metrics: http://127.0.0.1:8119/metrics

The demo service has these endpoints: `/healthy` (fast), `/api/orders` (JSON, keyword check), `/slow` (0.6–1.4 s), `/flaky` (503 for the first 3 minutes of every 20, plus 5% random 500s) and `/down` (always 503). Alerts print to the console. Watch the "Carrier payments" component open and resolve an incident during an outage window.

## Running it for real

```bash
export DATABASE_URL=postgresql+psycopg://uptimer:uptimer@localhost:5432/uptimer
export UPTIMER_CONFIG=examples/production.example.yaml   # copy and edit
export ADMIN_PASSWORD='choose-a-long-password'
export SLACK_WEBHOOK_URL=...                             # referenced by url_env in the YAML
uptimer validate          # check the YAML
uptimer check             # run every check once and print the results
uptimer serve --public-url https://status.example.com/
```

On Windows use `$env:DATABASE_URL = "..."` instead of `export`. All settings are listed in [.env.example](.env.example).

Other commands: `uptimer init-db`, `uptimer backfill --days 90`, `uptimer rollup` (the scheduler also rolls up hourly), `uptimer demo-service`, `uptimer serve --no-scheduler` (web only).

A check in YAML:

```yaml
checks:
  - id: orders-api
    name: Orders API
    group: Customer-facing
    type: http
    interval_s: 30
    timeout_s: 5
    retries: 1
    failure_threshold: 3      # open an incident after 3 failed runs in a row
    recovery_threshold: 2     # resolve after 2 good runs in a row
    latency_threshold_ms: 300 # slower answers count as degraded
    http:
      url: https://api.example.com/health
      keyword: '"status":"ok"'
    slo:
      availability_target: 0.999
      window_days: 30
      latency_p95_ms: 250
```

## Architecture

```mermaid
flowchart LR
    YAML[checks YAML] -->|validate + sync| Store
    Form[admin form] --> Store
    subgraph Process[uptimer serve]
        Sched[Scheduler<br/>jitter + semaphore] --> Runner[CheckRunner<br/>HTTP / TCP / DNS / TLS]
        Runner -->|CheckResult| SM[state machine<br/>flap protection]
        SM --> Store[(Store<br/>SQLite / PostgreSQL)]
        SM -->|opened / resolved| Disp[Dispatcher<br/>dedup keys]
        Maint[maintenance loop] -->|reminders, retries| Disp
        Maint -->|burn-rate rules| SLO[SLO math]
        Maint -->|hourly rollup + retention| Store
        Disp --> Hook[Webhook] & Mail[SMTP] & Con[Console]
        Web[FastAPI] --> Reports[reports / SLO]
        Reports --> Store
    end
    Web --> Status[public status page]
    Web --> Admin[admin + SLO view]
    Web --> API[JSON API]
    Web --> Metrics[/metrics/]
    Prom[Prometheus] --> Metrics
```

Pure logic with no I/O, tested directly: `state.py` (incident state machine), `slo.py` (budgets, burn rates, rule evaluation), `histogram.py` (latency buckets and quantiles), `rollup.py` (hourly rollups, daily bars), the `evaluate_*` functions in `checks/`, `forms.py`, and the message and payload builders in `notify/`. `store.py` holds all SQL. Time comes from a `Clock` so tests use a `FakeClock`.

```
uptimer/
  checks/        http.py tcp.py dns.py tls.py runner.py (retries, timeouts)
  notify/        channels.py (webhook, email, console)  dispatcher.py (dedup, reminders, burn alerts)
  web/           app.py, templates/, static/
  demo/          service.py (flaky service)  backfill.py (synthetic history)  certs.py
  state.py slo.py histogram.py rollup.py store.py db.py reports.py metrics.py scheduler.py config.py cli.py
```

## Testing

```bash
pip install -r requirements-dev.txt -e .
ruff check . && ruff format --check .
pytest --cov=uptimer
# Same suite against PostgreSQL:
TEST_DATABASE_URL=postgresql+psycopg://user:pass@localhost:5432/dbname pytest
```

142 tests, 96% line+branch coverage (measured locally on SQLite; the full suite also passes against PostgreSQL 16). They cover:

- the state machine: thresholds, flapping that never opens an incident, single good run during an outage, degraded counting as recovery, re-opening;
- SLO math with a fake clock: burn rate, budget remaining and overspent, the Table 5-8 parameters (2%/5%/10% budget, 1/12 short windows), fast burn firing during an outage, the short window clearing the alert after a fix, a slow leak that only opens a ticket;
- check runners with mocked transports (`respx`): status codes, keywords, redirects, timeouts, connection errors, retries, latency thresholds; real TCP sockets; a fake DNS resolver plus the system resolver;
- TLS expiry thresholds and parsing of certificates generated with `cryptography`, including a real TLS handshake against a local server with and without verification;
- notification dedup across dispatcher restarts and concurrent calls, partial and total channel failure, reminder numbering, burn-alert episodes, webhook payload shapes, SMTP with a fake server;
- rollups: idempotency, watermark, retention that never deletes un-rolled rows, latency histogram merging, day bars for incidents crossing midnight;
- web: status page, JSON API, metrics, admin auth, same-origin checks on POSTs, add/pause/delete, YAML reload with valid and broken files; CLI commands.

CI (`.github/workflows/ci.yml`) runs ruff, then the test suite twice (SQLite and a PostgreSQL 16 service container) with an 85% coverage floor, then a CLI smoke test (validate, backfill, rollup).

## Tech stack

| Area | Tools |
|---|---|
| Language | Python 3.12+ |
| Web | FastAPI, Uvicorn, Jinja2 |
| Checks | httpx (HTTP), dnspython (DNS), TLS certificate expiry (cryptography) |
| Database | SQLAlchemy 2 with SQLite or PostgreSQL |
| Metrics | Prometheus client, SLOs and burn-rate alerts |
| Config | YAML validated with Pydantic |
| Quality | pytest, respx, Ruff |
| CI | GitHub Actions |

## Project layout

```text
uptimer/         Scheduler, checks, SLO math, notifications and web app
uptimer/checks/  HTTP, DNS and TLS checks
examples/        Demo and production config files
docs/            Screenshots
tests/           pytest suite
```

## What CI checks

Every push and pull request runs [GitHub Actions](.github/workflows/ci.yml):

- **Lint**: Ruff lint; Ruff format check
- **Test**: Tests (sqlite / postgres); CLI smoke test

## Design decisions and trade-offs

- **Event-based availability.** Each check run is one event and a run is bad when it ends DOWN after retries. This is simple and matches how the workbook computes burn rates, but a check that runs every 15 s and one that runs every 5 min weigh the same per run, not per minute.
- **Degraded is not down.** Slow responses and certificates inside the warning window show as degraded and do not consume error budget. Slowness is handled by the separate latency SLO.
- **Burn rates use raw results only.** The longest burn window is 3 days and raw retention defaults to 7, so the alert math is exact. The 30-day budget uses hourly rollups, which count the first partial hour whole.
- **Latency SLO from histograms.** Percentiles cannot be averaged across hours, but bucket counts can be summed. p95 is interpolated inside the bucket, like Prometheus `histogram_quantile`, so it is an estimate with bucket-sized error.
- **Dedup in the database.** A unique key per message makes sending idempotent across restarts and between the scheduler and the reconciliation loop. The trade-off is that the key is recorded after delivery, so a crash between the two can send a duplicate. That is preferred over losing an alert.
- **Burn-alert state is in memory.** After a restart a burn rule that is still firing alerts again once. Storing it would avoid that, at the cost of more state.
- **YAML is the source of truth.** A reload adds, updates and removes YAML checks. Checks added in the form are kept, but a YAML check with the same id wins.
- **One process.** The scheduler runs inside the web process. This keeps deployment to one command; for high availability you would run the scheduler separately and the web tier with `--no-scheduler`.
- **Admin security.** Basic auth with constant-time comparison, admin disabled when no password is set, same-origin checks on all POSTs (basic-auth forms are otherwise open to CSRF), and a strict CSP with no scripts.

## Limitations

- Checks run from one location, so a network problem on the monitor's side looks like an outage. Real products confirm from several regions.
- No schema migrations (tables are created with `create_all`). A schema change needs Alembic.
- No manual incident posts or maintenance windows on the status page; incidents come only from checks.
- The email and webhook channels were tested with fakes and mocked HTTP, not against real Slack, Teams, Discord or SMTP servers.
- Times are shown in UTC only.
- The demo history is synthetic.

## Ideas for later

- Multi-region probes with quorum before opening an incident.
- Maintenance windows that pause alerts and exclude time from the SLO.
- Manual incident updates and subscriptions (email or RSS) on the status page.
- Alembic migrations and a Docker image / Helm chart.
- Persist burn-alert state; per-check notification routing (page vs. ticket channels).
- A Grafana dashboard and Prometheus alert rules built on `/metrics`.

## License

MIT
