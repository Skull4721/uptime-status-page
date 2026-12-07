"""Check and notification configuration (YAML) plus process settings (environment)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

CheckType = Literal["http", "tcp", "dns", "tls"]
SLUG_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,62}$"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HttpOptions(_Strict):
    url: Annotated[str, Field(pattern=r"^https?://")]
    method: Literal["GET", "HEAD", "POST"] = "GET"
    expected_status: list[int] = Field(default_factory=lambda: list(range(200, 400)))
    keyword: str | None = None
    keyword_absent: bool = False
    follow_redirects: bool = True
    verify_tls: bool = True
    headers: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _keyword_rules(self) -> HttpOptions:
        if self.keyword_absent and not self.keyword:
            raise ValueError("keyword_absent requires keyword")
        if not self.expected_status:
            raise ValueError("expected_status must not be empty")
        return self


class TcpOptions(_Strict):
    host: str
    port: Annotated[int, Field(ge=1, le=65535)]


class DnsOptions(_Strict):
    name: str
    record_type: Literal["A", "AAAA", "CNAME", "MX", "TXT", "NS"] = "A"
    expected: list[str] = Field(default_factory=list)
    nameserver: str | None = None


class TlsOptions(_Strict):
    host: str
    port: Annotated[int, Field(ge=1, le=65535)] = 443
    server_name: str | None = None
    verify: bool = True
    warn_days: Annotated[int, Field(ge=1)] = 21
    critical_days: Annotated[int, Field(ge=0)] = 7

    @model_validator(mode="after")
    def _thresholds(self) -> TlsOptions:
        if self.critical_days >= self.warn_days:
            raise ValueError("critical_days must be lower than warn_days")
        return self


class SloSpec(_Strict):
    availability_target: Annotated[float, Field(gt=0, lt=1)] = 0.999
    window_days: Annotated[int, Field(ge=1, le=90)] = 30
    latency_p95_ms: Annotated[float | None, Field(gt=0)] = None


class CheckSpec(_Strict):
    id: Annotated[str, Field(pattern=SLUG_PATTERN)]
    name: Annotated[str, Field(min_length=1, max_length=120)]
    type: CheckType
    group: str = "Services"
    description: str = ""
    enabled: bool = True
    interval_s: Annotated[float, Field(ge=1, le=86400)] = 60
    timeout_s: Annotated[float, Field(gt=0, le=120)] = 10
    retries: Annotated[int, Field(ge=0, le=5)] = 1
    retry_delay_s: Annotated[float, Field(ge=0, le=60)] = 1
    failure_threshold: Annotated[int, Field(ge=1, le=100)] = 3
    recovery_threshold: Annotated[int, Field(ge=1, le=100)] = 2
    latency_threshold_ms: Annotated[float | None, Field(gt=0)] = None
    slo: SloSpec = Field(default_factory=SloSpec)
    http: HttpOptions | None = None
    tcp: TcpOptions | None = None
    dns: DnsOptions | None = None
    tls: TlsOptions | None = None

    @model_validator(mode="after")
    def _options_match_type(self) -> CheckSpec:
        options = {"http": self.http, "tcp": self.tcp, "dns": self.dns, "tls": self.tls}
        if options[self.type] is None:
            raise ValueError(f"check type '{self.type}' needs a '{self.type}' section")
        extra = [name for name, value in options.items() if value is not None and name != self.type]
        if extra:
            raise ValueError(f"check type '{self.type}' must not have sections: {extra}")
        if self.timeout_s > self.interval_s:
            raise ValueError("timeout_s must not be longer than interval_s")
        return self

    @property
    def target(self) -> str:
        """Short human-readable target, used in tables and notifications."""
        if self.http:
            return self.http.url
        if self.tcp:
            return f"{self.tcp.host}:{self.tcp.port}"
        if self.dns:
            return f"{self.dns.name} {self.dns.record_type}"
        if self.tls:
            return f"{self.tls.host}:{self.tls.port}"
        return ""  # pragma: no cover - validator guarantees one section


class WebhookConfig(_Strict):
    name: str = "webhook"
    url: str | None = None
    url_env: str | None = None
    format: Literal["slack", "discord", "teams", "generic"] = "generic"

    @model_validator(mode="after")
    def _one_url(self) -> WebhookConfig:
        if bool(self.url) == bool(self.url_env):
            raise ValueError("set exactly one of url or url_env")
        return self


class EmailConfig(_Strict):
    host: str
    port: int = 587
    starttls: bool = True
    username: str | None = None
    password_env: str | None = None
    sender: str
    recipients: Annotated[list[str], Field(min_length=1)]


class NotificationConfig(_Strict):
    console: bool = True
    webhooks: list[WebhookConfig] = Field(default_factory=list)
    email: EmailConfig | None = None
    reminder_interval_minutes: Annotated[int, Field(ge=0)] = 60
    burn_rate_alerts: bool = True


class AppConfig(_Strict):
    title: str = "Service Status"
    checks: list[CheckSpec] = Field(default_factory=list)
    notifications: NotificationConfig = Field(default_factory=NotificationConfig)

    @model_validator(mode="after")
    def _unique_ids(self) -> AppConfig:
        seen: set[str] = set()
        dupes = {c.id for c in self.checks if c.id in seen or seen.add(c.id)}
        if dupes:
            raise ValueError(f"duplicate check ids: {sorted(dupes)}")
        return self


class ConfigError(Exception):
    pass


def parse_config(data: dict[str, Any] | None) -> AppConfig:
    try:
        return AppConfig.model_validate(data or {})
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(exc)) from exc


def load_config(path: str | Path) -> AppConfig:
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    if raw is not None and not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    return parse_config(raw)


def _format_validation_error(exc: ValidationError) -> str:
    lines = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "<root>"
        lines.append(f"{loc}: {err['msg']}")
    return "; ".join(lines)


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str = "sqlite:///./uptimer.db"
    config_path: str = "examples/demo.yaml"
    admin_user: str = "admin"
    admin_password: str | None = None
    raw_retention_days: int = 7
    max_concurrency: int = 10
    maintenance_interval_s: float = 60.0

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        env = dict(os.environ if env is None else env)
        d = cls()
        return cls(
            database_url=env.get("DATABASE_URL", d.database_url),
            config_path=env.get("UPTIMER_CONFIG", d.config_path),
            admin_user=env.get("ADMIN_USER", d.admin_user),
            admin_password=env.get("ADMIN_PASSWORD") or None,
            raw_retention_days=int(env.get("RAW_RETENTION_DAYS", d.raw_retention_days)),
            max_concurrency=int(env.get("MAX_CONCURRENCY", d.max_concurrency)),
            maintenance_interval_s=float(
                env.get("MAINTENANCE_INTERVAL_S", d.maintenance_interval_s)
            ),
        )
