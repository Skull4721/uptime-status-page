from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from uptimer.clock import FakeClock
from uptimer.config import CheckSpec
from uptimer.db import Base, make_engine
from uptimer.store import Store

# Set TEST_DATABASE_URL (CI does) to run the storage tests against PostgreSQL.
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "sqlite://")

T0 = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(T0)


@pytest.fixture
def store() -> Iterator[Store]:
    engine = make_engine(TEST_DATABASE_URL)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield Store(engine)
    Base.metadata.drop_all(engine)
    engine.dispose()


def _spec(**overrides: Any) -> CheckSpec:
    data: dict[str, Any] = {
        "id": "api",
        "name": "API",
        "type": "http",
        "interval_s": 30,
        "timeout_s": 5,
        "retries": 0,
        "failure_threshold": 3,
        "recovery_threshold": 2,
        "http": {"url": "https://api.example.test/health"},
    }
    data.update(overrides)
    return CheckSpec.model_validate(data)


@pytest.fixture
def make_spec() -> Callable[..., CheckSpec]:
    return _spec
