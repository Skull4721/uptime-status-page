"""Notification channels: webhook (Slack/Discord/Teams/generic JSON), SMTP email, console."""

from __future__ import annotations

import asyncio
import smtplib
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from typing import Any, Literal, Protocol, TextIO

import httpx

from ..config import EmailConfig, NotificationConfig, WebhookConfig

Kind = Literal[
    "incident_opened", "incident_resolved", "incident_reminder", "burn_rate", "burn_rate_resolved"
]
Severity = Literal["critical", "warning", "info"]

_COLORS = {"critical": "#d1242f", "warning": "#bf8700", "info": "#1a7f37"}
_EMOJI_FREE_PREFIX = {"critical": "[DOWN]", "warning": "[WARN]", "info": "[OK]"}


@dataclass(frozen=True, slots=True)
class Notification:
    kind: Kind
    severity: Severity
    check_id: str
    check_name: str
    title: str
    message: str
    ts: datetime
    dedup_key: str
    url: str | None = None


class Notifier(Protocol):
    name: str

    async def send(self, notification: Notification) -> None:
        """Deliver or raise. The dispatcher handles errors per channel."""
        ...


def build_webhook_payload(n: Notification, fmt: str) -> dict[str, Any]:
    """Chat-tool compatible JSON body (pure)."""
    headline = f"{_EMOJI_FREE_PREFIX[n.severity]} {n.title}"
    link = f"\n{n.url}" if n.url else ""
    if fmt == "slack":
        return {
            "text": headline,
            "attachments": [
                {
                    "color": _COLORS[n.severity],
                    "title": n.title,
                    "text": n.message + link,
                    "footer": f"uptimer | {n.check_id}",
                    "ts": int(n.ts.timestamp()),
                }
            ],
        }
    if fmt == "discord":
        return {
            "content": headline,
            "embeds": [
                {
                    "title": n.title,
                    "description": n.message + link,
                    "color": int(_COLORS[n.severity].lstrip("#"), 16),
                    "timestamp": n.ts.isoformat(),
                }
            ],
        }
    if fmt == "teams":
        return {
            "@type": "MessageCard",
            "@context": "https://schema.org/extensions",
            "summary": headline,
            "themeColor": _COLORS[n.severity].lstrip("#"),
            "title": headline,
            "text": n.message + link,
        }
    return {
        "kind": n.kind,
        "severity": n.severity,
        "check_id": n.check_id,
        "check_name": n.check_name,
        "title": n.title,
        "message": n.message,
        "timestamp": n.ts.isoformat(),
        "dedup_key": n.dedup_key,
        "url": n.url,
    }


class WebhookNotifier:
    def __init__(self, url: str, fmt: str, client: httpx.AsyncClient, name: str = "webhook"):
        self.url = url
        self.fmt = fmt
        self.client = client
        self.name = name

    async def send(self, notification: Notification) -> None:
        response = await self.client.post(
            self.url, json=build_webhook_payload(notification, self.fmt), timeout=10
        )
        response.raise_for_status()


def build_email(n: Notification, cfg: EmailConfig) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = f"{_EMOJI_FREE_PREFIX[n.severity]} {n.title}"
    msg["From"] = cfg.sender
    msg["To"] = ", ".join(cfg.recipients)
    body = f"{n.message}\n\nCheck: {n.check_name} ({n.check_id})\nTime: {n.ts.isoformat()}\n"
    if n.url:
        body += f"Status page: {n.url}\n"
    msg.set_content(body)
    return msg


class EmailNotifier:
    name = "email"

    def __init__(
        self,
        cfg: EmailConfig,
        password: str | None = None,
        smtp_factory: Callable[..., smtplib.SMTP] = smtplib.SMTP,
    ) -> None:
        self.cfg = cfg
        self.password = password
        self.smtp_factory = smtp_factory

    def _send_sync(self, msg: EmailMessage) -> None:
        with self.smtp_factory(self.cfg.host, self.cfg.port, timeout=15) as smtp:
            if self.cfg.starttls:
                smtp.starttls()
            if self.cfg.username and self.password:
                smtp.login(self.cfg.username, self.password)
            smtp.send_message(msg)

    async def send(self, notification: Notification) -> None:
        await asyncio.to_thread(self._send_sync, build_email(notification, self.cfg))


class ConsoleNotifier:
    name = "console"

    def __init__(self, stream: TextIO | None = None) -> None:
        self.stream = stream or sys.stdout

    async def send(self, notification: Notification) -> None:
        n = notification
        line = (
            f"{n.ts:%Y-%m-%d %H:%M:%S}Z {_EMOJI_FREE_PREFIX[n.severity]} {n.title} | {n.message}\n"
        )
        self.stream.write(line)
        self.stream.flush()


def build_notifiers(
    cfg: NotificationConfig,
    client: httpx.AsyncClient,
    env: dict[str, str],
) -> list[Notifier]:
    notifiers: list[Notifier] = []
    if cfg.console:
        notifiers.append(ConsoleNotifier())
    for hook in cfg.webhooks:
        url = _resolve_webhook(hook, env)
        if url:
            notifiers.append(WebhookNotifier(url, hook.format, client, name=hook.name))
    if cfg.email is not None:
        password = env.get(cfg.email.password_env) if cfg.email.password_env else None
        notifiers.append(EmailNotifier(cfg.email, password))
    return notifiers


def _resolve_webhook(hook: WebhookConfig, env: dict[str, str]) -> str | None:
    return hook.url or (env.get(hook.url_env) if hook.url_env else None)
