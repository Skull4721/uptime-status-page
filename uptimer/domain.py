"""Core value types shared by checks, the state machine, storage and the web layer."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any


class Outcome(StrEnum):
    """Result of a single check run.

    DEGRADED means the target answered correctly but something needs attention
    (slow response, certificate close to expiry). It counts as available for the
    availability SLO and does not open incidents.
    """

    UP = "up"
    DEGRADED = "degraded"
    DOWN = "down"


class Status(StrEnum):
    """Component status shown on the status page (after flap protection)."""

    UNKNOWN = "unknown"
    UP = "up"
    DEGRADED = "degraded"
    DOWN = "down"


@dataclass(frozen=True, slots=True)
class Probe:
    """What a check runner observed in one attempt."""

    outcome: Outcome
    reason: str
    latency_ms: float | None = None
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CheckResult:
    check_id: str
    ts: datetime
    outcome: Outcome
    reason: str
    latency_ms: float | None = None
    attempts: int = 1
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.outcome is not Outcome.DOWN
