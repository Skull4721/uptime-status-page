from __future__ import annotations

import pytest

from uptimer.domain import Outcome, Status
from uptimer.state import CheckState, apply_result

UP, DEG, DOWN = Outcome.UP, Outcome.DEGRADED, Outcome.DOWN


def run(outcomes, n=3, m=2, state=None):
    state = state or CheckState()
    events = []
    for o in outcomes:
        t = apply_result(state, o, failure_threshold=n, recovery_threshold=m)
        state = t.state
        events.append("open" if t.opened else "resolve" if t.resolved else "")
    return state, events


def test_first_success_sets_up():
    state, events = run([UP])
    assert state.status is Status.UP
    assert events == [""]


def test_incident_opens_only_after_n_consecutive_failures():
    state, events = run([UP, DOWN, DOWN, DOWN])
    assert events == ["", "", "", "open"]
    assert state.status is Status.DOWN
    assert state.incident_open


def test_status_does_not_flip_below_failure_threshold():
    state, _ = run([UP, DOWN, DOWN])
    assert state.status is Status.UP
    assert state.consecutive_failures == 2
    assert not state.incident_open


def test_flapping_never_opens_an_incident():
    state, events = run([UP, DOWN, DOWN, UP, DOWN, DOWN, UP, DOWN, DOWN, UP])
    assert "open" not in events
    assert state.status is Status.UP


def test_single_success_during_outage_does_not_resolve():
    state, events = run([DOWN, DOWN, DOWN, UP, DOWN, UP])
    assert events == ["", "", "open", "", "", ""]
    assert state.incident_open
    assert state.status is Status.DOWN


def test_resolves_after_m_consecutive_successes():
    state, events = run([DOWN, DOWN, DOWN, UP, UP])
    assert events[-1] == "resolve"
    assert state.status is Status.UP
    assert not state.incident_open


def test_degraded_counts_as_success_for_recovery():
    state, events = run([DOWN, DOWN, DOWN, DEG, DEG])
    assert events[-1] == "resolve"
    assert state.status is Status.DEGRADED


def test_continued_failures_while_open_do_not_reopen():
    _, events = run([DOWN] * 10)
    assert events.count("open") == 1


def test_threshold_of_one_opens_and_resolves_immediately():
    _, events = run([DOWN, UP], n=1, m=1)
    assert events == ["open", "resolve"]


def test_unknown_stays_unknown_while_failures_below_threshold():
    state, _ = run([DOWN])
    assert state.status is Status.UNKNOWN


def test_invalid_thresholds_rejected():
    with pytest.raises(ValueError, match="thresholds"):
        apply_result(CheckState(), UP, failure_threshold=0, recovery_threshold=1)


def test_reopens_after_resolution():
    _, events = run([DOWN, DOWN, DOWN, UP, UP, DOWN, DOWN, DOWN])
    assert events.count("open") == 2
    assert events.count("resolve") == 1
