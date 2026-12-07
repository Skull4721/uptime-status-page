"""Incident state machine with flap protection (pure logic, no I/O).

An incident opens after ``failure_threshold`` consecutive failed runs and resolves
after ``recovery_threshold`` consecutive successful runs. Between those points the
displayed status does not change, so a single blip neither pages anyone nor
paints the status page red, and a single good run during an outage does not
resolve the incident.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from .domain import Outcome, Status


@dataclass(frozen=True, slots=True)
class CheckState:
    status: Status = Status.UNKNOWN
    consecutive_failures: int = 0
    consecutive_successes: int = 0
    incident_open: bool = False


@dataclass(frozen=True, slots=True)
class Transition:
    state: CheckState
    opened: bool = False
    resolved: bool = False


def apply_result(
    state: CheckState,
    outcome: Outcome,
    *,
    failure_threshold: int,
    recovery_threshold: int,
) -> Transition:
    if failure_threshold < 1 or recovery_threshold < 1:
        raise ValueError("thresholds must be >= 1")

    if outcome is Outcome.DOWN:
        failures = state.consecutive_failures + 1
        if not state.incident_open and failures >= failure_threshold:
            new = CheckState(Status.DOWN, failures, 0, incident_open=True)
            return Transition(new, opened=True)
        # Below threshold: keep the previous displayed status (flap protection).
        return Transition(replace(state, consecutive_failures=failures, consecutive_successes=0))

    successes = state.consecutive_successes + 1
    observed = Status.UP if outcome is Outcome.UP else Status.DEGRADED
    if state.incident_open:
        if successes >= recovery_threshold:
            recovered = CheckState(observed, 0, successes, incident_open=False)
            return Transition(recovered, resolved=True)
        return Transition(replace(state, consecutive_failures=0, consecutive_successes=successes))
    return Transition(CheckState(observed, 0, successes, incident_open=False))
