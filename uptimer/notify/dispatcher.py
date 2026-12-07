"""Deduplicated notification dispatch.

Every notification has a dedup key that is recorded in the database once it is
delivered, so each incident produces exactly one "opened" and one "resolved"
message, even across restarts or when the scheduler and the reconciliation loop
race. Reminders use a key per reminder interval, which makes them naturally
idempotent too.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..clock import Clock
from ..config import CheckSpec
from ..slo import BurnEvaluation
from ..store import Incident, NotificationEntry, Store
from .channels import Notification, Notifier

log = logging.getLogger(__name__)


def opened_key(incident_id: int) -> str:
    return f"incident:{incident_id}:opened"


def resolved_key(incident_id: int) -> str:
    return f"incident:{incident_id}:resolved"


def reminder_number(started_at: datetime, now: datetime, interval: timedelta) -> int:
    """How many full reminder intervals the incident has been open (0 = none due)."""
    if interval <= timedelta(0) or now <= started_at:
        return 0
    return int((now - started_at) / interval)


def reminder_key(incident_id: int, number: int) -> str:
    return f"incident:{incident_id}:reminder:{number}"


def burn_key(check_id: str, rule: str, since: datetime, state: str) -> str:
    return f"burn:{check_id}:{rule}:{since:%Y%m%dT%H%M%S}:{state}"


def _fmt_duration(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h"


def incident_opened(incident: Incident, spec: CheckSpec, url: str | None) -> Notification:
    return Notification(
        kind="incident_opened",
        severity="critical",
        check_id=spec.id,
        check_name=spec.name,
        title=f"{spec.name} is down",
        message=f"{spec.target}: {incident.reason}. Failing since "
        f"{incident.started_at:%Y-%m-%d %H:%M} UTC.",
        ts=incident.started_at,
        dedup_key=opened_key(incident.id),
        url=url,
    )


def incident_resolved(incident: Incident, spec: CheckSpec, url: str | None) -> Notification:
    end = incident.resolved_at or incident.started_at
    return Notification(
        kind="incident_resolved",
        severity="info",
        check_id=spec.id,
        check_name=spec.name,
        title=f"{spec.name} recovered",
        message=f"{spec.target} is back after {_fmt_duration(end - incident.started_at)}. "
        f"Cause: {incident.reason}.",
        ts=end,
        dedup_key=resolved_key(incident.id),
        url=url,
    )


def incident_reminder(
    incident: Incident, spec: CheckSpec, now: datetime, number: int, url: str | None
) -> Notification:
    return Notification(
        kind="incident_reminder",
        severity="critical",
        check_id=spec.id,
        check_name=spec.name,
        title=f"{spec.name} is still down",
        message=f"Down for {_fmt_duration(now - incident.started_at)}. "
        f"Last error: {incident.last_reason or incident.reason}.",
        ts=now,
        dedup_key=reminder_key(incident.id, number),
        url=url,
    )


def burn_notification(
    spec: CheckSpec,
    ev: BurnEvaluation,
    since: datetime,
    now: datetime,
    *,
    resolved: bool,
    url: str | None,
) -> Notification:
    rule = ev.rule
    window = f"{_fmt_duration(rule.long_window)}/{_fmt_duration(rule.short_window)}"
    if resolved:
        return Notification(
            kind="burn_rate_resolved",
            severity="info",
            check_id=spec.id,
            check_name=spec.name,
            title=f"{spec.name}: error budget burn back to normal ({rule.name})",
            message=f"Burn rate over {window} is below {rule.factor:g}x again.",
            ts=now,
            dedup_key=burn_key(spec.id, rule.name, since, "resolved"),
            url=url,
        )
    severity = "critical" if rule.severity == "page" else "warning"
    return Notification(
        kind="burn_rate",
        severity=severity,
        check_id=spec.id,
        check_name=spec.name,
        title=f"{spec.name}: error budget burning {ev.long_rate:.1f}x ({rule.name}, "
        f"{rule.severity})",
        message=f"Burn rate {ev.long_rate:.1f}x over {_fmt_duration(rule.long_window)} and "
        f"{ev.short_rate:.1f}x over {_fmt_duration(rule.short_window)} "
        f"(threshold {rule.factor:g}x) against a {spec.slo.availability_target:.3%} SLO.",
        ts=now,
        dedup_key=burn_key(spec.id, rule.name, since, "firing"),
        url=url,
    )


@dataclass(frozen=True, slots=True)
class BurnChange:
    check_id: str
    evaluation: BurnEvaluation
    since: datetime
    resolved: bool


class BurnAlertTracker:
    """Remembers which burn-rate rules are firing so each episode alerts once."""

    def __init__(self) -> None:
        self._active: dict[tuple[str, str], datetime] = {}

    def update(
        self, check_id: str, evaluations: list[BurnEvaluation], now: datetime
    ) -> list[BurnChange]:
        changes = []
        for ev in evaluations:
            key = (check_id, ev.rule.name)
            if ev.firing and key not in self._active:
                self._active[key] = now
                changes.append(BurnChange(check_id, ev, now, resolved=False))
            elif not ev.firing and key in self._active:
                since = self._active.pop(key)
                changes.append(BurnChange(check_id, ev, since, resolved=True))
        return changes

    def active(self, check_id: str) -> list[str]:
        return sorted(rule for cid, rule in self._active if cid == check_id)

    def forget(self, check_id: str) -> None:
        for key in [k for k in self._active if k[0] == check_id]:
            del self._active[key]


class Dispatcher:
    def __init__(
        self, store: Store, notifiers: list[Notifier], clock: Clock, status_url: str | None = None
    ) -> None:
        self.store = store
        self.notifiers = notifiers
        self.clock = clock
        self.status_url = status_url
        self._in_flight: set[str] = set()

    async def dispatch(self, n: Notification) -> bool:
        """Send once per dedup key. Returns True if this call sent it.

        The key is only recorded when at least one channel accepted the message,
        so a total delivery failure is retried by the next reconciliation pass.
        """
        if n.dedup_key in self._in_flight:
            return False
        self._in_flight.add(n.dedup_key)
        try:
            if await asyncio.to_thread(self.store.notification_sent, n.dedup_key):
                return False
            results = await asyncio.gather(*(self._send_one(ch, n) for ch in self.notifiers))
            delivered = any(results) if self.notifiers else True
            failed = [ch.name for ch, ok in zip(self.notifiers, results, strict=True) if not ok]
            if not delivered:
                log.warning("notification %s not delivered by any channel", n.dedup_key)
                return False
            detail = n.title if not failed else f"{n.title} (failed: {', '.join(failed)})"
            await asyncio.to_thread(
                self.store.record_notification,
                NotificationEntry(
                    n.dedup_key,
                    n.kind,
                    n.check_id,
                    self.clock.now(),
                    bool(self.notifiers),
                    detail,
                ),
            )
            return True
        finally:
            self._in_flight.discard(n.dedup_key)

    async def _send_one(self, channel: Notifier, n: Notification) -> bool:
        try:
            await channel.send(n)
        except Exception as exc:
            log.warning("notifier %s failed for %s: %s", channel.name, n.dedup_key, exc)
            return False
        return True

    # Convenience wrappers used by the scheduler -----------------------------
    async def incident_changed(self, incident: Incident, spec: CheckSpec) -> bool:
        if incident.is_open:
            return await self.dispatch(incident_opened(incident, spec, self.status_url))
        return await self.dispatch(incident_resolved(incident, spec, self.status_url))

    async def reconcile(self, specs: dict[str, CheckSpec], reminder_interval: timedelta) -> int:
        """Send anything missing: undelivered open/resolve messages and due reminders."""
        now = self.clock.now()
        sent = 0
        incidents = await asyncio.to_thread(
            self.store.incidents, since=now - timedelta(days=1), limit=500
        )
        for inc in incidents:
            spec = specs.get(inc.check_id)
            if spec is None:
                continue
            if await self.dispatch(incident_opened(inc, spec, self.status_url)):
                sent += 1
            if not inc.is_open:
                if await self.dispatch(incident_resolved(inc, spec, self.status_url)):
                    sent += 1
                continue
            number = reminder_number(inc.started_at, now, reminder_interval)
            if number >= 1 and await self.dispatch(
                incident_reminder(inc, spec, now, number, self.status_url)
            ):
                sent += 1
        return sent
