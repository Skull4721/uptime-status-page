"""Turns the admin "add check" form into a validated CheckSpec (pure)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from .config import CheckSpec, ConfigError, parse_config


def _num(form: Mapping[str, str], key: str) -> float | None:
    raw = (form.get(key) or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{key}: not a number") from exc


def _host_port(target: str, default_port: int | None) -> tuple[str, int]:
    target = target.strip()
    if target.startswith("["):  # [ipv6]:port
        host, _, rest = target[1:].partition("]")
        port_text = rest.lstrip(":")
    else:
        host, sep, port_text = target.rpartition(":")
        if not sep:
            host, port_text = target, ""
    if not port_text:
        if default_port is None:
            raise ConfigError("target: expected host:port")
        return host, default_port
    if not port_text.isdigit():
        raise ConfigError("target: port must be a number")
    return host, int(port_text)


def spec_from_form(form: Mapping[str, str]) -> CheckSpec:
    check_type = (form.get("type") or "").strip()
    target = (form.get("target") or "").strip()
    if not target:
        raise ConfigError("target: required")
    data: dict[str, Any] = {
        "id": (form.get("id") or "").strip().lower(),
        "name": (form.get("name") or "").strip(),
        "type": check_type,
        "group": (form.get("group") or "").strip() or "Services",
    }
    for key in ("interval_s", "timeout_s", "latency_threshold_ms"):
        value = _num(form, key)
        if value is not None:
            data[key] = value
    for key in ("retries", "failure_threshold", "recovery_threshold"):
        value = _num(form, key)
        if value is not None:
            data[key] = int(value)

    slo: dict[str, Any] = {}
    target_pct = _num(form, "availability_target_pct")
    if target_pct is not None:
        slo["availability_target"] = target_pct / 100
    p95 = _num(form, "latency_p95_ms")
    if p95 is not None:
        slo["latency_p95_ms"] = p95
    if slo:
        data["slo"] = slo

    if check_type == "http":
        http: dict[str, Any] = {"url": target, "verify_tls": form.get("verify_tls") == "on"}
        if keyword := (form.get("keyword") or "").strip():
            http["keyword"] = keyword
        data["http"] = http
    elif check_type == "tcp":
        host, port = _host_port(target, None)
        data["tcp"] = {"host": host, "port": port}
    elif check_type == "dns":
        expected = [e.strip() for e in (form.get("expected") or "").split(",") if e.strip()]
        data["dns"] = {
            "name": target,
            "record_type": form.get("record_type") or "A",
            "expected": expected,
        }
    elif check_type == "tls":
        if "://" in target:
            parts = urlsplit(target)
            host, port = parts.hostname or "", parts.port or 443
        else:
            host, port = _host_port(target, 443)
        data["tls"] = {"host": host, "port": port, "verify": form.get("verify_tls") == "on"}

    config = parse_config({"checks": [data]})
    return config.checks[0]
