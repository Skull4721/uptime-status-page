from __future__ import annotations

import io
import json
from datetime import timedelta
from typing import ClassVar

import httpx
import pytest
import respx

from uptimer.config import EmailConfig, NotificationConfig
from uptimer.notify import (
    BurnAlertTracker,
    ConsoleNotifier,
    Dispatcher,
    EmailNotifier,
    Notification,
    WebhookNotifier,
    build_notifiers,
)
from uptimer.notify.channels import build_email, build_webhook_payload
from uptimer.notify.dispatcher import (
    burn_notification,
    incident_opened,
    incident_reminder,
    incident_resolved,
    reminder_key,
    reminder_number,
)
from uptimer.slo import DEFAULT_BURN_RULES, BurnEvaluation

from .conftest import T0

HOOK = "https://hooks.example.test/T000/B000"


class Recorder:
    def __init__(self, name="rec", fail=False):
        self.name = name
        self.fail = fail
        self.sent: list[Notification] = []

    async def send(self, n):
        if self.fail:
            raise RuntimeError("channel down")
        self.sent.append(n)


def make_notification(key="incident:1:opened", severity="critical"):
    return Notification(
        "incident_opened",
        severity,
        "api",
        "API",
        "API is down",
        "https://api: unexpected status 503",
        T0,
        key,
        "http://status.test/",
    )


# ------------------------------------------------------------ dedup / retry
async def test_dispatch_sends_once_per_key(store, clock):
    rec = Recorder()
    d = Dispatcher(store, [rec], clock)
    n = make_notification()
    assert await d.dispatch(n) is True
    assert await d.dispatch(n) is False
    # A fresh dispatcher (e.g. after restart) still sees the persisted key.
    assert await Dispatcher(store, [rec], clock).dispatch(n) is False
    assert len(rec.sent) == 1


async def test_partial_failure_counts_as_delivered(store, clock):
    good, bad = Recorder("good"), Recorder("bad", fail=True)
    d = Dispatcher(store, [good, bad], clock)
    assert await d.dispatch(make_notification()) is True
    [entry] = store.recent_notifications()
    assert "failed: bad" in entry.detail


async def test_total_failure_is_retried_later(store, clock):
    flaky = Recorder(fail=True)
    d = Dispatcher(store, [flaky], clock)
    n = make_notification()
    assert await d.dispatch(n) is False
    assert not store.notification_sent(n.dedup_key)
    flaky.fail = False
    assert await d.dispatch(n) is True


async def test_no_channels_records_without_sending(store, clock):
    d = Dispatcher(store, [], clock)
    assert await d.dispatch(make_notification()) is True
    assert store.recent_notifications()[0].delivered is False


async def test_concurrent_dispatch_of_same_key_sends_once(store, clock):
    import asyncio

    rec = Recorder()
    d = Dispatcher(store, [rec], clock)
    n = make_notification()
    results = await asyncio.gather(d.dispatch(n), d.dispatch(n), d.dispatch(n))
    assert sorted(results) == [False, False, True]
    assert len(rec.sent) == 1


# -------------------------------------------------------------- reminders
def test_reminder_numbers():
    hour = timedelta(hours=1)
    assert reminder_number(T0, T0 + timedelta(minutes=59), hour) == 0
    assert reminder_number(T0, T0 + timedelta(minutes=60), hour) == 1
    assert reminder_number(T0, T0 + timedelta(hours=5, minutes=1), hour) == 5
    assert reminder_number(T0, T0 + timedelta(hours=5), timedelta(0)) == 0
    assert reminder_number(T0, T0 - timedelta(hours=1), hour) == 0
    assert reminder_key(7, 2) == "incident:7:reminder:2"


async def test_reconcile_sends_open_resolve_and_reminders_once(store, clock, make_spec):
    spec = make_spec()
    rec = Recorder()
    d = Dispatcher(store, [rec], clock)
    open_inc = store.insert_incident("api", clock.now(), None, "unexpected status 503")
    closed = store.insert_incident(
        "api", clock.now() - timedelta(hours=3), clock.now() - timedelta(hours=2), "timeout"
    )
    store.insert_incident("gone", clock.now(), None, "check was deleted")
    specs = {"api": spec}

    assert await d.reconcile(specs, timedelta(minutes=30)) == 3  # 2x opened + 1x resolved
    clock.advance(minutes=31)
    assert await d.reconcile(specs, timedelta(minutes=30)) == 1  # reminder 1
    assert await d.reconcile(specs, timedelta(minutes=30)) == 0  # deduplicated
    clock.advance(minutes=30)
    assert await d.reconcile(specs, timedelta(minutes=30)) == 1  # reminder 2
    kinds = [n.kind for n in rec.sent]
    assert kinds.count("incident_opened") == 2
    assert kinds.count("incident_resolved") == 1
    assert kinds.count("incident_reminder") == 2
    assert {n.dedup_key for n in rec.sent} >= {
        f"incident:{open_inc.id}:opened",
        f"incident:{closed.id}:resolved",
    }


async def test_incident_changed_picks_message(store, clock, make_spec):
    rec = Recorder()
    d = Dispatcher(store, [rec], clock)
    inc = store.insert_incident("api", T0, T0 + timedelta(minutes=90), "boom")
    assert await d.incident_changed(inc, make_spec())
    assert rec.sent[0].kind == "incident_resolved"
    assert "1h 30m" in rec.sent[0].message


# ---------------------------------------------------------------- messages
def test_message_builders(store, make_spec):
    spec = make_spec()
    inc = store.insert_incident("api", T0, None, "unexpected status 503")
    opened = incident_opened(inc, spec, None)
    assert opened.title == "API is down"
    assert opened.severity == "critical"
    reminder = incident_reminder(inc, spec, T0 + timedelta(days=1, hours=2), 26, None)
    assert "1d 2h" in reminder.message
    assert reminder.dedup_key.endswith(":26")
    resolved = incident_resolved(inc, spec, None)
    assert "0m" in resolved.message


def test_burn_tracker_alerts_once_per_episode(make_spec):
    rule = DEFAULT_BURN_RULES[0]
    tracker = BurnAlertTracker()
    firing = [BurnEvaluation(rule, 20, 20)]
    calm = [BurnEvaluation(rule, 20, 1)]
    first = tracker.update("api", firing, T0)
    assert len(first) == 1
    assert not first[0].resolved
    assert tracker.update("api", firing, T0 + timedelta(minutes=1)) == []
    assert tracker.active("api") == ["fast-burn"]
    resolved = tracker.update("api", calm, T0 + timedelta(minutes=9))
    assert resolved[0].resolved
    assert resolved[0].since == T0
    tracker.update("api", firing, T0)
    tracker.forget("api")
    assert tracker.active("api") == []

    spec = make_spec()
    n = burn_notification(spec, firing[0], T0, T0, resolved=False, url=None)
    assert n.severity == "critical"
    assert "20.0x" in n.title
    ticket = burn_notification(
        spec, BurnEvaluation(DEFAULT_BURN_RULES[2], 2, 2), T0, T0, resolved=False, url=None
    )
    assert ticket.severity == "warning"
    ok = burn_notification(spec, calm[0], T0, T0, resolved=True, url=None)
    assert ok.kind == "burn_rate_resolved"
    assert ok.dedup_key != n.dedup_key


# ---------------------------------------------------------------- channels
@pytest.mark.parametrize("fmt", ["slack", "discord", "teams", "generic"])
def test_webhook_payloads_are_json_serialisable(fmt):
    payload = build_webhook_payload(make_notification(), fmt)
    text = json.dumps(payload)
    assert "API is down" in text


def test_webhook_payload_shapes():
    n = make_notification()
    assert build_webhook_payload(n, "slack")["attachments"][0]["color"] == "#d1242f"
    assert build_webhook_payload(n, "discord")["embeds"][0]["color"] == 0xD1242F
    assert build_webhook_payload(n, "teams")["@type"] == "MessageCard"
    assert build_webhook_payload(n, "generic")["dedup_key"] == "incident:1:opened"


@respx.mock
async def test_webhook_notifier_posts_and_raises_on_error():
    route = respx.post(HOOK).respond(200)
    async with httpx.AsyncClient() as client:
        await WebhookNotifier(HOOK, "slack", client).send(make_notification())
        assert json.loads(route.calls[0].request.content)["text"].startswith("[DOWN]")
        route.respond(500)
        with pytest.raises(httpx.HTTPStatusError):
            await WebhookNotifier(HOOK, "slack", client).send(make_notification())


class FakeSMTP:
    instances: ClassVar[list[FakeSMTP]] = []

    def __init__(self, host, port, timeout):
        self.host, self.port = host, port
        self.calls = []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self):
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def send_message(self, msg):
        self.calls.append(("send", msg["Subject"], msg["To"]))


async def test_email_notifier_uses_starttls_and_login():
    cfg = EmailConfig(
        host="smtp.example.test",
        sender="alerts@example.test",
        recipients=["a@example.test", "b@example.test"],
        username="alerts",
        password_env="SMTP_PASSWORD",
    )
    await EmailNotifier(cfg, "pw", smtp_factory=FakeSMTP).send(make_notification())
    smtp = FakeSMTP.instances[-1]
    assert smtp.calls[0] == "starttls"
    assert smtp.calls[1] == ("login", "alerts", "pw")
    assert smtp.calls[2] == ("send", "[DOWN] API is down", "a@example.test, b@example.test")
    body = build_email(make_notification(), cfg).get_content()
    assert "http://status.test/" in body


async def test_console_notifier_writes_line():
    out = io.StringIO()
    await ConsoleNotifier(out).send(make_notification(severity="info"))
    assert out.getvalue().startswith("2026-03-02 12:00:00Z [OK] API is down")


def test_build_notifiers_resolves_env_secrets():
    cfg = NotificationConfig.model_validate(
        {
            "console": True,
            "webhooks": [{"url_env": "HOOK_URL", "format": "slack"}, {"url_env": "MISSING_URL"}],
            "email": {
                "host": "smtp.example.test",
                "sender": "a@example.test",
                "recipients": ["b@example.test"],
                "password_env": "SMTP_PASSWORD",
            },
        }
    )
    notifiers = build_notifiers(cfg, httpx.AsyncClient(), {"HOOK_URL": HOOK, "SMTP_PASSWORD": "pw"})
    names = [n.name for n in notifiers]
    assert names == ["console", "webhook", "email"]  # missing env var is skipped
    assert notifiers[2].password == "pw"
