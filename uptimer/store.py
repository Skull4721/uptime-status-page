"""Data access layer. All SQL lives here; callers get plain dataclasses back."""

from __future__ import annotations

import threading
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import case, delete, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from . import histogram
from .clock import ensure_utc, floor_hour
from .config import CheckSpec
from .db import (
    CheckResultRow,
    CheckRow,
    CheckStateRow,
    HourlyRollupRow,
    IncidentRow,
    NotificationLogRow,
    create_schema,
)
from .domain import CheckResult, Outcome, Status
from .rollup import DayBar, HourRollup, IncidentSpan, RawSample, build_day_bars, rollup_samples
from .slo import Counts
from .state import CheckState, Transition, apply_result


@dataclass(frozen=True, slots=True)
class Incident:
    id: int
    check_id: str
    started_at: datetime
    resolved_at: datetime | None
    reason: str
    last_reason: str

    @property
    def is_open(self) -> bool:
        return self.resolved_at is None

    def duration(self, now: datetime) -> timedelta:
        return (self.resolved_at or now) - self.started_at


@dataclass(frozen=True, slots=True)
class StateView:
    check_id: str
    status: Status
    consecutive_failures: int
    consecutive_successes: int
    open_incident_id: int | None
    last_checked_at: datetime | None
    last_outcome: Outcome | None
    last_latency_ms: float | None
    last_reason: str


@dataclass(frozen=True, slots=True)
class Recorded:
    transition: Transition
    incident: Incident | None  # the incident that was opened or resolved, if any


@dataclass(frozen=True, slots=True)
class StoredCheck:
    spec: CheckSpec
    source: str
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class SyncReport:
    added: list[str]
    updated: list[str]
    removed: list[str]


@dataclass(frozen=True, slots=True)
class NotificationEntry:
    dedup_key: str
    kind: str
    check_id: str
    sent_at: datetime
    delivered: bool
    detail: str


def _incident(row: IncidentRow) -> Incident:
    return Incident(
        row.id, row.check_id, row.started_at, row.resolved_at, row.reason, row.last_reason
    )


class Store:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self._sessions = sessionmaker(engine, expire_on_commit=False)
        # SQLite has a single writer, and the in-memory database shares one connection
        # between threads, so sessions are serialised there. PostgreSQL runs them in parallel.
        self._lock = threading.RLock() if engine.dialect.name == "sqlite" else nullcontext()

    def create_schema(self) -> None:
        create_schema(self.engine)

    @contextmanager
    def session(self) -> Iterator[Session]:
        with self._lock, self._sessions() as s, s.begin():
            yield s

    # ------------------------------------------------------------------ checks
    def list_checks(self, *, enabled_only: bool = False) -> list[StoredCheck]:
        with self.session() as s:
            rows = s.scalars(select(CheckRow).order_by(CheckRow.position, CheckRow.id)).all()
        checks = [
            StoredCheck(CheckSpec.model_validate(r.spec), r.source, r.updated_at) for r in rows
        ]
        if enabled_only:
            checks = [c for c in checks if c.spec.enabled]
        return checks

    def get_check(self, check_id: str) -> StoredCheck | None:
        with self.session() as s:
            row = s.get(CheckRow, check_id)
        if row is None:
            return None
        return StoredCheck(CheckSpec.model_validate(row.spec), row.source, row.updated_at)

    def upsert_check(self, spec: CheckSpec, source: str, now: datetime) -> bool:
        """Insert or replace a check. Returns True when it was new."""
        data = spec.model_dump(mode="json")
        with self.session() as s:
            row = s.get(CheckRow, spec.id)
            if row is None:
                s.add(CheckRow(id=spec.id, spec=data, source=source, updated_at=now, position=1000))
                return True
            row.spec, row.source, row.updated_at = data, source, now
            return False

    def sync_checks(self, specs: Sequence[CheckSpec], now: datetime) -> SyncReport:
        """Make the YAML-managed checks match ``specs``. Form-created checks are kept."""
        added, updated = [], []
        wanted = {s.id for s in specs}
        with self.session() as s:
            existing = {r.id: r for r in s.scalars(select(CheckRow)).all()}
            for position, spec in enumerate(specs):
                data = spec.model_dump(mode="json")
                row = existing.get(spec.id)
                if row is None:
                    s.add(
                        CheckRow(
                            id=spec.id, spec=data, source="yaml", updated_at=now, position=position
                        )
                    )
                    added.append(spec.id)
                else:
                    row.position = position
                    if row.spec != data or row.source != "yaml":
                        row.spec, row.source, row.updated_at = data, "yaml", now
                        updated.append(spec.id)
            removed = [
                cid for cid, r in existing.items() if r.source == "yaml" and cid not in wanted
            ]
            for cid in removed:
                s.delete(existing[cid])
                s.execute(delete(CheckStateRow).where(CheckStateRow.check_id == cid))
        return SyncReport(added, updated, sorted(removed))

    def delete_check(self, check_id: str) -> bool:
        """Remove a check's configuration and live state. History is kept."""
        with self.session() as s:
            row = s.get(CheckRow, check_id)
            if row is None:
                return False
            s.delete(row)
            s.execute(delete(CheckStateRow).where(CheckStateRow.check_id == check_id))
            return True

    # ----------------------------------------------------------- live results
    def record_result(self, result: CheckResult, spec: CheckSpec) -> Recorded:
        """Persist one result and advance the incident state machine atomically."""
        with self.session() as s:
            s.add(
                CheckResultRow(
                    check_id=result.check_id,
                    ts=result.ts,
                    outcome=result.outcome.value,
                    latency_ms=result.latency_ms,
                    reason=result.reason[:500],
                    attempts=result.attempts,
                )
            )
            row = s.get(CheckStateRow, result.check_id, with_for_update=True)
            if row is None:
                row = CheckStateRow(
                    check_id=result.check_id,
                    status=Status.UNKNOWN.value,
                    consecutive_failures=0,
                    consecutive_successes=0,
                    last_reason="",
                )
                s.add(row)
            before = CheckState(
                status=Status(row.status),
                consecutive_failures=row.consecutive_failures,
                consecutive_successes=row.consecutive_successes,
                incident_open=row.open_incident_id is not None,
            )
            transition = apply_result(
                before,
                result.outcome,
                failure_threshold=spec.failure_threshold,
                recovery_threshold=spec.recovery_threshold,
            )
            if result.ok:
                row.failing_since = None
                if before.consecutive_successes == 0:
                    row.recovering_since = result.ts
            else:
                row.recovering_since = None
                if before.consecutive_failures == 0:
                    row.failing_since = result.ts

            incident: Incident | None = None
            if transition.opened:
                started = row.failing_since or result.ts
                inc = IncidentRow(
                    check_id=result.check_id,
                    started_at=started,
                    reason=result.reason[:500],
                    last_reason=result.reason[:500],
                )
                s.add(inc)
                s.flush()
                row.open_incident_id = inc.id
                incident = _incident(inc)
            elif row.open_incident_id is not None:
                inc = s.get(IncidentRow, row.open_incident_id)
                if inc is not None:
                    if not result.ok:
                        inc.last_reason = result.reason[:500]
                    if transition.resolved:
                        inc.resolved_at = row.recovering_since or result.ts
                        incident = _incident(inc)
                if transition.resolved:
                    row.open_incident_id = None

            new = transition.state
            row.status = new.status.value
            row.consecutive_failures = new.consecutive_failures
            row.consecutive_successes = new.consecutive_successes
            row.last_checked_at = result.ts
            row.last_outcome = result.outcome.value
            row.last_latency_ms = result.latency_ms
            row.last_reason = result.reason[:500]
        return Recorded(transition, incident)

    def states(self) -> dict[str, StateView]:
        with self.session() as s:
            rows = s.scalars(select(CheckStateRow)).all()
        return {
            r.check_id: StateView(
                check_id=r.check_id,
                status=Status(r.status),
                consecutive_failures=r.consecutive_failures,
                consecutive_successes=r.consecutive_successes,
                open_incident_id=r.open_incident_id,
                last_checked_at=r.last_checked_at,
                last_outcome=Outcome(r.last_outcome) if r.last_outcome else None,
                last_latency_ms=r.last_latency_ms,
                last_reason=r.last_reason,
            )
            for r in rows
        }

    def recent_results(self, check_id: str, limit: int = 20) -> list[CheckResult]:
        with self.session() as s:
            rows = s.scalars(
                select(CheckResultRow)
                .where(CheckResultRow.check_id == check_id)
                .order_by(CheckResultRow.ts.desc())
                .limit(limit)
            ).all()
        return [
            CheckResult(r.check_id, r.ts, Outcome(r.outcome), r.reason, r.latency_ms, r.attempts)
            for r in rows
        ]

    # ---------------------------------------------------------------- windows
    def raw_counts(self, check_id: str, start: datetime, end: datetime) -> Counts:
        bad = func.coalesce(
            func.sum(case((CheckResultRow.outcome == Outcome.DOWN.value, 1), else_=0)), 0
        )
        with self.session() as s:
            total, bad_count = s.execute(
                select(func.count(), bad).where(
                    CheckResultRow.check_id == check_id,
                    CheckResultRow.ts >= start,
                    CheckResultRow.ts < end,
                )
            ).one()
        return Counts(int(total), int(bad_count))

    def watermark(self, check_id: str) -> datetime | None:
        """End of the last rolled-up hour; raw data from here on is not in rollups."""
        with self.session() as s:
            last = s.scalar(
                select(func.max(HourlyRollupRow.hour_start)).where(
                    HourlyRollupRow.check_id == check_id
                )
            )
        if last is None:
            return None
        # func.max() can bypass the column type, so normalise the timezone here.
        return ensure_utc(last) + timedelta(hours=1)

    def _rollups(self, check_id: str, start: datetime, end: datetime) -> list[HourlyRollupRow]:
        with self.session() as s:
            return list(
                s.scalars(
                    select(HourlyRollupRow)
                    .where(
                        HourlyRollupRow.check_id == check_id,
                        HourlyRollupRow.hour_start >= floor_hour(start),
                        HourlyRollupRow.hour_start < end,
                    )
                    .order_by(HourlyRollupRow.hour_start)
                ).all()
            )

    def window_counts(self, check_id: str, start: datetime, end: datetime) -> Counts:
        """Counts over a long window: hourly rollups up to the watermark, raw after it.

        Rollups have hour granularity, so the first partial hour is counted whole.
        """
        wm = self.watermark(check_id)
        if wm is None or wm <= start:
            return self.raw_counts(check_id, start, end)
        total = Counts()
        for r in self._rollups(check_id, start, min(wm, end)):
            total = total + Counts(r.total, r.bad)
        if wm < end:
            total = total + self.raw_counts(check_id, wm, end)
        return total

    def window_latency_hist(self, check_id: str, start: datetime, end: datetime) -> list[int]:
        wm = self.watermark(check_id)
        hists: list[list[int]] = []
        raw_start = start
        if wm is not None and wm > start:
            hists.extend(r.latency_hist for r in self._rollups(check_id, start, min(wm, end)))
            raw_start = wm
        if raw_start < end:
            with self.session() as s:
                latencies = s.scalars(
                    select(CheckResultRow.latency_ms).where(
                        CheckResultRow.check_id == check_id,
                        CheckResultRow.ts >= raw_start,
                        CheckResultRow.ts < end,
                        CheckResultRow.outcome != Outcome.DOWN.value,
                        CheckResultRow.latency_ms.is_not(None),
                    )
                ).all()
            hists.append(histogram.from_samples(v for v in latencies if v is not None))
        return histogram.merge(hists)

    def day_bars(self, check_id: str, now: datetime, days: int = 90) -> list[DayBar]:
        start = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
        wm = self.watermark(check_id)
        hourly: list[tuple[datetime, Counts]] = []
        raw_start = start
        if wm is not None and wm > start:
            hourly.extend(
                (r.hour_start, Counts(r.total, r.bad)) for r in self._rollups(check_id, start, wm)
            )
            raw_start = wm
        with self.session() as s:
            rows = s.execute(
                select(CheckResultRow.ts, CheckResultRow.outcome).where(
                    CheckResultRow.check_id == check_id,
                    CheckResultRow.ts >= raw_start,
                    CheckResultRow.ts <= now,
                )
            ).all()
        hourly.extend(
            (ts, Counts(1, 1 if outcome == Outcome.DOWN.value else 0)) for ts, outcome in rows
        )
        spans = [
            IncidentSpan(i.started_at, i.resolved_at)
            for i in self.incidents(check_id=check_id, since=start, limit=10_000)
        ]
        return build_day_bars(hourly, spans, now, days)

    # -------------------------------------------------------------- incidents
    def incidents(
        self,
        *,
        check_id: str | None = None,
        open_only: bool = False,
        since: datetime | None = None,
        limit: int = 50,
    ) -> list[Incident]:
        stmt = select(IncidentRow)
        if check_id is not None:
            stmt = stmt.where(IncidentRow.check_id == check_id)
        if open_only:
            stmt = stmt.where(IncidentRow.resolved_at.is_(None))
        if since is not None:
            stmt = stmt.where(
                (IncidentRow.resolved_at.is_(None)) | (IncidentRow.resolved_at >= since)
            )
        stmt = stmt.order_by(IncidentRow.started_at.desc()).limit(limit)
        with self.session() as s:
            return [_incident(r) for r in s.scalars(stmt).all()]

    def get_incident(self, incident_id: int) -> Incident | None:
        with self.session() as s:
            row = s.get(IncidentRow, incident_id)
            return _incident(row) if row else None

    # ---------------------------------------------------- rollups & retention
    def rollup(self, now: datetime) -> int:
        """Roll every complete hour after each check's watermark. Idempotent."""
        current_hour = floor_hour(now)
        written = 0
        with self.session() as s:
            check_ids = s.scalars(select(CheckResultRow.check_id).distinct()).all()
        for check_id in check_ids:
            start = self.watermark(check_id)
            with self.session() as s:
                stmt = select(
                    CheckResultRow.ts, CheckResultRow.outcome, CheckResultRow.latency_ms
                ).where(CheckResultRow.check_id == check_id, CheckResultRow.ts < current_hour)
                if start is not None:
                    stmt = stmt.where(CheckResultRow.ts >= start)
                samples = [
                    RawSample(check_id, ts, Outcome(o), lat) for ts, o, lat in s.execute(stmt).all()
                ]
                rollups = rollup_samples(samples)
                if rollups:
                    s.execute(
                        delete(HourlyRollupRow).where(
                            HourlyRollupRow.check_id == check_id,
                            HourlyRollupRow.hour_start.in_([r.hour_start for r in rollups]),
                        )
                    )
                    s.add_all(_rollup_row(r) for r in rollups)
                written += len(rollups)
        return written

    def insert_rollups(self, rollups: Iterable[HourRollup]) -> int:
        rows = [_rollup_row(r) for r in rollups]
        with self.session() as s:
            s.add_all(rows)
        return len(rows)

    def prune(
        self,
        now: datetime,
        raw_retention: timedelta,
        rollup_retention: timedelta = timedelta(days=400),
    ) -> tuple[int, int]:
        """Delete raw results past retention (only once rolled up) and very old rollups."""
        raw_deleted = 0
        cutoff = now - raw_retention
        with self.session() as s:
            check_ids = s.scalars(select(CheckResultRow.check_id).distinct()).all()
        for check_id in check_ids:
            wm = self.watermark(check_id)
            if wm is None:
                continue
            with self.session() as s:
                res = s.execute(
                    delete(CheckResultRow).where(
                        CheckResultRow.check_id == check_id,
                        CheckResultRow.ts < min(cutoff, wm),
                    )
                )
                raw_deleted += res.rowcount or 0
        with self.session() as s:
            res = s.execute(
                delete(HourlyRollupRow).where(HourlyRollupRow.hour_start < now - rollup_retention)
            )
            rollups_deleted = res.rowcount or 0
        return raw_deleted, rollups_deleted

    # ---------------------------------------------------------- notifications
    def notification_sent(self, dedup_key: str) -> bool:
        with self.session() as s:
            return (
                s.scalar(
                    select(NotificationLogRow.id).where(NotificationLogRow.dedup_key == dedup_key)
                )
                is not None
            )

    def record_notification(self, entry: NotificationEntry) -> bool:
        """Returns False if another worker already recorded this key."""
        try:
            with self.session() as s:
                s.add(
                    NotificationLogRow(
                        dedup_key=entry.dedup_key[:200],
                        kind=entry.kind,
                        check_id=entry.check_id,
                        sent_at=entry.sent_at,
                        delivered=entry.delivered,
                        detail=entry.detail[:500],
                    )
                )
        except IntegrityError:
            return False
        return True

    def recent_notifications(self, limit: int = 20) -> list[NotificationEntry]:
        with self.session() as s:
            rows = s.scalars(
                select(NotificationLogRow).order_by(NotificationLogRow.sent_at.desc()).limit(limit)
            ).all()
        return [
            NotificationEntry(r.dedup_key, r.kind, r.check_id, r.sent_at, r.delivered, r.detail)
            for r in rows
        ]

    # ------------------------------------------------------- demo / backfill
    def bulk_insert_results(self, results: Iterable[CheckResult]) -> int:
        rows = [
            {
                "check_id": r.check_id,
                "ts": r.ts,
                "outcome": r.outcome.value,
                "latency_ms": r.latency_ms,
                "reason": r.reason[:500],
                "attempts": r.attempts,
            }
            for r in results
        ]
        if rows:
            with self.session() as s:
                s.execute(CheckResultRow.__table__.insert(), rows)
        return len(rows)

    def insert_incident(
        self, check_id: str, started_at: datetime, resolved_at: datetime | None, reason: str
    ) -> Incident:
        with self.session() as s:
            row = IncidentRow(
                check_id=check_id,
                started_at=started_at,
                resolved_at=resolved_at,
                reason=reason,
                last_reason=reason,
            )
            s.add(row)
            s.flush()
            return _incident(row)

    def set_state(
        self,
        check_id: str,
        status: Status,
        *,
        open_incident_id: int | None,
        last: CheckResult | None,
        failures: int = 0,
        successes: int = 0,
    ) -> None:
        with self.session() as s:
            row = s.get(CheckStateRow, check_id) or CheckStateRow(check_id=check_id)
            row.status = status.value
            row.consecutive_failures = failures
            row.consecutive_successes = successes
            row.open_incident_id = open_incident_id
            row.last_checked_at = last.ts if last else None
            row.last_outcome = last.outcome.value if last else None
            row.last_latency_ms = last.latency_ms if last else None
            row.last_reason = last.reason if last else ""
            s.add(row)

    def reset_history(self, check_ids: Sequence[str]) -> None:
        with self.session() as s:
            s.execute(delete(CheckStateRow).where(CheckStateRow.check_id.in_(check_ids)))
            for model in (CheckResultRow, HourlyRollupRow, IncidentRow, NotificationLogRow):
                s.execute(delete(model).where(model.check_id.in_(check_ids)))


def _rollup_row(r: HourRollup) -> HourlyRollupRow:
    return HourlyRollupRow(
        check_id=r.check_id,
        hour_start=r.hour_start,
        total=r.total,
        bad=r.bad,
        degraded=r.degraded,
        latency_count=r.latency_count,
        latency_sum_ms=r.latency_sum_ms,
        latency_max_ms=r.latency_max_ms,
        latency_hist=list(r.latency_hist),
    )
