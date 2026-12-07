from __future__ import annotations

from datetime import timedelta

import pytest

from uptimer.clock import floor_hour
from uptimer.domain import CheckResult, Outcome, Status
from uptimer.rollup import DayBar, IncidentSpan, RawSample, build_day_bars, rollup_samples
from uptimer.slo import Counts
from uptimer.store import NotificationEntry

from .conftest import T0


def result(ts, outcome=Outcome.UP, latency=50.0, reason="ok", check_id="api"):
    return CheckResult(check_id, ts, outcome, reason, latency if outcome != Outcome.DOWN else None)


def feed(store, spec, clock, outcomes, step=timedelta(seconds=30)):
    recorded = []
    for o in outcomes:
        recorded.append(store.record_result(result(clock.now(), o, reason=f"{o.value}"), spec))
        clock.advance(step)
    return recorded


# ------------------------------------------------------------ checks config
def test_sync_checks_add_update_remove_keeps_form_checks(store, make_spec):
    a, b = make_spec(id="a"), make_spec(id="b")
    form = make_spec(id="form-only")
    store.upsert_check(form, "form", T0)
    report = store.sync_checks([a, b], T0)
    assert (report.added, report.updated, report.removed) == (["a", "b"], [], [])

    renamed = make_spec(id="a", name="A renamed")
    report = store.sync_checks([renamed], T0)
    assert report.updated == ["a"]
    assert report.removed == ["b"]
    ids = [c.spec.id for c in store.list_checks()]
    assert ids == ["a", "form-only"]  # YAML order first, form checks after
    assert store.get_check("a").spec.name == "A renamed"
    assert store.get_check("nope") is None


def test_upsert_toggle_delete(store, make_spec):
    assert store.upsert_check(make_spec(), "form", T0) is True
    assert store.upsert_check(make_spec(enabled=False), "form", T0) is False
    assert store.list_checks(enabled_only=True) == []
    assert store.delete_check("api") is True
    assert store.delete_check("api") is False


# ---------------------------------------------------------- state machine IO
def test_incident_lifecycle_records_real_start_and_end(store, make_spec, clock):
    spec = make_spec()
    feed(store, spec, clock, [Outcome.UP])
    first_failure = clock.now()
    rec = feed(store, spec, clock, [Outcome.DOWN, Outcome.DOWN, Outcome.DOWN])
    assert [r.transition.opened for r in rec] == [False, False, True]
    incident = rec[-1].incident
    assert incident.is_open
    assert incident.started_at == first_failure  # not when it was confirmed

    feed(store, spec, clock, [Outcome.DOWN])
    first_success = clock.now()
    rec = feed(store, spec, clock, [Outcome.UP, Outcome.UP])
    assert rec[-1].transition.resolved
    closed = rec[-1].incident
    assert closed.resolved_at == first_success
    assert closed.duration(clock.now()) == timedelta(seconds=120)
    assert store.incidents(open_only=True) == []
    assert store.get_incident(closed.id).resolved_at == first_success
    state = store.states()["api"]
    assert state.status is Status.UP
    assert state.open_incident_id is None


def test_last_reason_tracks_latest_error(store, make_spec, clock):
    spec = make_spec()
    feed(store, spec, clock, [Outcome.DOWN] * 3)
    store.record_result(result(clock.now(), Outcome.DOWN, reason="timeout after 5s"), spec)
    [inc] = store.incidents(open_only=True)
    assert inc.reason == "down"
    assert inc.last_reason == "timeout after 5s"
    assert store.states()["api"].last_reason == "timeout after 5s"


def test_recent_results_and_flap_protection(store, make_spec, clock):
    spec = make_spec()
    feed(store, spec, clock, [Outcome.UP, Outcome.DOWN, Outcome.DOWN, Outcome.UP])
    assert store.incidents() == []
    assert [r.outcome for r in store.recent_results("api", 2)] == [Outcome.UP, Outcome.DOWN]


# --------------------------------------------------------- windows & rollup
def test_raw_and_window_counts_with_rollups(store, make_spec, clock):
    spec = make_spec()
    start = clock.now()
    # 3 hours at 1/minute, 6 failures in hour 2.
    for i in range(180):
        bad = 60 <= i < 66
        store.bulk_insert_results(
            [result(start + timedelta(minutes=i), Outcome.DOWN if bad else Outcome.UP)]
        )
    end = start + timedelta(hours=3)
    assert store.raw_counts("api", start, end) == Counts(180, 6)
    assert store.watermark("api") is None

    rolled = store.rollup(start + timedelta(hours=2, minutes=30))
    assert rolled == 2
    assert store.watermark("api") == start + timedelta(hours=2)
    # Rolling again is a no-op and does not double count.
    assert store.rollup(start + timedelta(hours=2, minutes=30)) == 0
    assert store.window_counts("api", start, end) == Counts(180, 6)
    assert store.window_counts("api", start + timedelta(hours=2), end) == Counts(60, 0)
    del spec


def test_prune_keeps_unrolled_raw(store, clock):
    start = clock.now()
    store.bulk_insert_results([result(start + timedelta(minutes=i)) for i in range(120)])
    later = start + timedelta(days=10)
    assert store.prune(later, timedelta(days=7)) == (0, 0)  # nothing rolled yet
    store.rollup(start + timedelta(hours=1, minutes=5))
    raw, _ = store.prune(later, timedelta(days=7))
    assert raw == 60  # only the rolled-up hour is deleted
    assert store.window_counts("api", start, later) == Counts(120, 0)
    _, old = store.prune(
        start + timedelta(days=500), timedelta(days=7), rollup_retention=timedelta(days=400)
    )
    assert old == 1


def test_latency_hist_merges_rollups_and_raw(store, clock):
    start = clock.now()
    store.bulk_insert_results(
        [result(start + timedelta(minutes=i), latency=40.0) for i in range(60)]
    )
    store.bulk_insert_results(
        [result(start + timedelta(hours=1, minutes=i), latency=900.0) for i in range(10)]
    )
    store.bulk_insert_results([result(start + timedelta(hours=1, minutes=30), Outcome.DOWN)])
    store.rollup(start + timedelta(hours=1, minutes=40))
    hist = store.window_latency_hist("api", start, start + timedelta(hours=2))
    assert sum(hist) == 70  # DOWN runs carry no latency


def test_day_bars_combine_rollups_raw_and_incidents(store, make_spec, clock):
    spec = make_spec()
    day0 = T0.replace(hour=0)
    store.bulk_insert_results([result(day0 + timedelta(hours=h)) for h in range(24)])
    store.rollup(day0 + timedelta(days=1))
    store.insert_incident(
        "api", day0 + timedelta(hours=3), day0 + timedelta(hours=3, minutes=30), "boom"
    )
    now = day0 + timedelta(days=1, hours=2)
    store.record_result(result(day0 + timedelta(days=1, hours=1), Outcome.DOWN), spec)
    bars = store.day_bars("api", now, days=3)
    assert [b.counts for b in bars] == [Counts(), Counts(24, 0), Counts(1, 1)]
    assert bars[1].incidents == 1
    assert bars[1].downtime_minutes == 30
    assert bars[0].level == "nodata"
    assert bars[1].level == "minor"


# ------------------------------------------------------------ notifications
def test_notification_log_dedup(store):
    entry = NotificationEntry("k1", "incident_opened", "api", T0, True, "x")
    assert not store.notification_sent("k1")
    assert store.record_notification(entry) is True
    assert store.record_notification(entry) is False  # unique key
    assert store.notification_sent("k1")
    assert store.recent_notifications()[0].dedup_key == "k1"


def test_reset_history_and_set_state(store, make_spec, clock):
    spec = make_spec()
    feed(store, spec, clock, [Outcome.DOWN] * 3)
    store.reset_history(["api"])
    assert store.incidents() == []
    assert store.states() == {}
    store.set_state(
        "api", Status.DEGRADED, open_incident_id=None, last=result(clock.now(), Outcome.DEGRADED)
    )
    assert store.states()["api"].status is Status.DEGRADED


def test_naive_datetimes_are_rejected(store):
    with pytest.raises(Exception, match="naive"):
        store.bulk_insert_results([result(T0.replace(tzinfo=None))])


# -------------------------------------------------------------- pure rollup
def test_rollup_samples_groups_by_hour_and_skips_down_latency():
    h = floor_hour(T0)
    rollups = rollup_samples(
        [
            RawSample("a", h, Outcome.UP, 100),
            RawSample("a", h + timedelta(minutes=59), Outcome.DEGRADED, 900),
            RawSample("a", h + timedelta(minutes=10), Outcome.DOWN, 5000),
            RawSample("a", h + timedelta(hours=1), Outcome.UP, 10),
            RawSample("b", h, Outcome.UP, 10),
        ]
    )
    assert [(r.check_id, r.hour_start - h) for r in rollups] == [
        ("a", timedelta(0)),
        ("a", timedelta(hours=1)),
        ("b", timedelta(0)),
    ]
    first = rollups[0]
    assert (first.total, first.bad, first.degraded, first.latency_count) == (3, 1, 1, 2)
    assert first.latency_max_ms == 900
    assert first.counts == Counts(3, 1)


def test_build_day_bars_splits_incident_across_midnight():
    day0 = T0.replace(hour=0)
    span = IncidentSpan(day0 + timedelta(hours=23), day0 + timedelta(days=1, minutes=30))
    open_span = IncidentSpan(day0 + timedelta(days=1, hours=5), None)
    now = day0 + timedelta(days=1, hours=6)
    bars = build_day_bars([], [span, open_span], now, 2)
    assert [b.incidents for b in bars] == [1, 2]
    assert [b.downtime_minutes for b in bars] == [60, 90]
    with pytest.raises(ValueError, match="days"):
        build_day_bars([], [], now, 0)


@pytest.mark.parametrize(
    ("counts", "incidents", "level"),
    [
        (Counts(1000, 0), 0, "ok"),
        (Counts(1000, 0), 1, "minor"),
        (Counts(1000, 5), 0, "minor"),
        (Counts(1000, 30), 0, "major"),
        (Counts(1000, 400), 0, "critical"),
    ],
)
def test_day_bar_levels(counts, incidents, level):
    assert DayBar(T0.date(), counts, incidents, 0).level == level
