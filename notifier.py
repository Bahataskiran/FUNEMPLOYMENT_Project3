"""Polymorphic alert notification channels built on an abstract Notice interface.

Implements:
- Notice(ABC): defines the send(alert) -> str contract and clean(text) helper.
- ConsoleNotice(Notice): writes alerts to any text stream (stdout by default, StringIO in tests).
- NtfyNotice(Notice): sends real push notifications via ntfy.sh using `requests.post`,
  including interactive HTTP action buttons (Actions header) for UPCOMING_DOSE,
  LOW_STOCK, and OUT_OF_STOCK alerts. On network error, timeout, or HTTP 4xx/5xx failure,
  it safely falls back to ConsoleNotice without raising an exception or printing a traceback.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
import json
import os
import socket
import sys
from typing import TextIO

import requests

from models import Alert, validate_username


DEFAULT_NTFY_SERVER = "https://ntfy.sh"
DEFAULT_NTFY_TOPIC = "funemployment-supplement-alert"
DEFAULT_CALLBACK_PORT = 5000
DEFAULT_SNOOZE_MINUTES = 15
DEFAULT_RESTOCK_FALLBACK_QTY = 10

ALERT_PRIORITIES: dict[str, str] = {
    "OUT_OF_STOCK": "urgent",
    "UPPER_LIMIT": "urgent",
    "INSUFFICIENT_STOCK": "high",
    "LOW_STOCK": "high",
    "MISSED_DOSE": "high",
    "OVERDUE_DOSE": "high",
    "UPCOMING_DOSE": "default",
}


def detect_local_lan_ip() -> str:
    """Detect the machine's primary local LAN IPv4 address without sending packets."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass

    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip:
            return ip
    except OSError:
        pass

    return "127.0.0.1"


def resolve_callback_base_url(
    callback_base_url: str | None = None,
    port: int = DEFAULT_CALLBACK_PORT,
) -> str:
    """Resolve webhook callback base URL from argument, NTFY_CALLBACK_BASE_URL, or LAN IP."""
    if callback_base_url is not None and callback_base_url.strip():
        return callback_base_url.strip().rstrip("/")
    env_url = os.environ.get("NTFY_CALLBACK_BASE_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")
    return f"http://{detect_local_lan_ip()}:{port}"


def resolve_user_ntfy_topic(
    username: str | None = None,
    explicit_topic: str | None = None,
) -> str:
    """Resolve ntfy topic: explicit -> NTFY_TOPIC env -> funemployment-<user> -> default."""
    if explicit_topic is not None and explicit_topic.strip():
        return explicit_topic.strip()
    env_topic = os.environ.get("NTFY_TOPIC", "").strip()
    if env_topic:
        return env_topic
    if username is not None and username.strip():
        valid_user = validate_username(username.strip())
        return f"funemployment-{valid_user}"
    return DEFAULT_NTFY_TOPIC


class Notice(ABC):
    """Abstract base class defining the delivery contract for alert channels."""

    def clean(self, text: str) -> str:
        """Normalize surrounding whitespace before sending."""
        return text.strip()

    @abstractmethod
    def send(self, alert: Alert) -> str:
        """Deliver an alert and return a string acknowledgment."""


class ConsoleNotice(Notice):
    """Writes formatted alerts to a text stream (stdout by default, or StringIO in tests)."""

    def __init__(self, stream: TextIO | None = None) -> None:
        self._stream = stream if stream is not None else sys.stdout

    def send(self, alert: Alert) -> str:
        line = self.clean(alert.format_line())
        self._stream.write(line + "\n")
        return f"CONSOLE {line}"


class NtfyNotice(Notice):
    """Sends push notifications to an ntfy.sh topic with automatic ConsoleNotice fallback.

    Reads NTFY_TOPIC (default: 'funemployment-<user>' when user is set, else
    'funemployment-supplement-alert'), optional NTFY_SERVER (default: 'https://ntfy.sh'),
    and optional NTFY_CALLBACK_BASE_URL (auto-detects local LAN IP if unset).
    Any network error, timeout, or HTTP 4xx/5xx response is caught gracefully
    and delegated to `fallback` (ConsoleNotice by default).
    """

    def __init__(
        self,
        topic: str | None = None,
        server: str | None = None,
        fallback: Notice | None = None,
        timeout: float = 5.0,
        warning_stream: TextIO | None = None,
        user: str | None = None,
        callback_base_url: str | None = None,
        restock_qty_resolver: Callable[[str], int | None] | dict[str, int] | None = None,
    ) -> None:
        self._user = validate_username(user) if user is not None else None
        self._topic = resolve_user_ntfy_topic(username=self._user, explicit_topic=topic)
        raw_server = (
            server
            if server is not None
            else os.environ.get("NTFY_SERVER", DEFAULT_NTFY_SERVER)
        )
        self._server = (raw_server.strip() or DEFAULT_NTFY_SERVER).rstrip("/")
        self._callback_base_url = resolve_callback_base_url(callback_base_url)
        self._restock_qty_resolver = restock_qty_resolver
        self._fallback: Notice = fallback if fallback is not None else ConsoleNotice()
        self._timeout = timeout
        self._warning_stream = warning_stream if warning_stream is not None else sys.stderr
        self._fallback_notified = False

    @property
    def user(self) -> str | None:
        """Optional active username attached to interactive webhook payloads."""
        return self._user

    @property
    def topic(self) -> str:
        """Active ntfy topic name."""
        return self._topic

    @property
    def server(self) -> str:
        """Active ntfy server base URL."""
        return self._server

    @property
    def callback_base_url(self) -> str:
        """Base URL targeted by interactive ntfy action buttons."""
        return self._callback_base_url

    @property
    def endpoint(self) -> str:
        """Full POST endpoint URL for push delivery."""
        return f"{self._server}/{self._topic}"

    def _resolve_restock_qty(self, supplement_name: str) -> int:
        if isinstance(self._restock_qty_resolver, dict):
            qty = self._restock_qty_resolver.get(supplement_name)
            if qty is None:
                qty = self._restock_qty_resolver.get(supplement_name.casefold())
            if isinstance(qty, int) and qty > 0:
                return qty
        elif callable(self._restock_qty_resolver):
            qty = self._restock_qty_resolver(supplement_name)
            if isinstance(qty, int) and qty > 0:
                return qty
        return DEFAULT_RESTOCK_FALLBACK_QTY

    @staticmethod
    def _format_http_action(label: str, url: str, payload: dict[str, object]) -> str:
        body_json = json.dumps(payload, ensure_ascii=True).replace("'", "")
        return (
            f"http, {label}, {url}, method=POST, "
            f"headers.Content-Type=application/json, body='{body_json}', clear=true"
        )

    def build_actions_header(self, alert: Alert) -> str | None:
        """Build the ntfy.sh HTTP Actions header for actionable alert kinds."""
        if not alert.supplement_name or not self._callback_base_url:
            return None

        base = self._callback_base_url
        base_payload: dict[str, object] = {
            "user": self._user,
            "supplement_name": alert.supplement_name,
        }

        if alert.kind == "UPCOMING_DOSE":
            actions = [
                self._format_http_action(
                    "Aldım",
                    f"{base}/api/ntfy/take",
                    base_payload,
                ),
                self._format_http_action(
                    "Daha Sonra Haber Ver",
                    f"{base}/api/ntfy/snooze",
                    {**base_payload, "minutes": DEFAULT_SNOOZE_MINUTES},
                ),
                self._format_http_action(
                    "Almayacağım",
                    f"{base}/api/ntfy/skip",
                    base_payload,
                ),
            ]
            return "; ".join(actions)

        if alert.kind in ("LOW_STOCK", "OUT_OF_STOCK"):
            qty = self._resolve_restock_qty(alert.supplement_name)
            return self._format_http_action(
                f"Stok Ekle (+{qty})",
                f"{base}/api/ntfy/restock",
                {**base_payload, "qty": qty},
            )

        return None

    def build_headers(
        self,
        alert: Alert,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Build HTTP headers for ntfy.sh (Title, Priority, and optional Actions)."""
        headers: dict[str, str] = {
            "Title": f"Supplement Tracker [{alert.kind}]",
            "Priority": ALERT_PRIORITIES.get(alert.kind, "default"),
        }
        actions_header = self.build_actions_header(alert)
        if actions_header:
            headers["Actions"] = actions_header
        if extra_headers:
            headers.update(extra_headers)
        return headers

    def _warn_once(self, message: str) -> None:
        if not self._fallback_notified:
            self._warning_stream.write(message + "\n")
            self._fallback_notified = True

    def send(
        self,
        alert: Alert,
        extra_headers: dict[str, str] | None = None,
    ) -> str:
        body = self.clean(alert.format_line())
        headers = self.build_headers(alert, extra_headers=extra_headers)
        wire_headers: dict[str, str | bytes] = {
            k: (v if v.isascii() else v.encode("utf-8"))
            for k, v in headers.items()
        }
        try:
            response = requests.post(
                self.endpoint,
                data=body.encode("utf-8"),
                headers=wire_headers,
                timeout=self._timeout,
            )
            response.raise_for_status()
        except (requests.RequestException, UnicodeEncodeError):
            self._warn_once(
                f"Bilgi: ntfy.sh bildirimi gönderilemedi ({self.endpoint}); "
                "bildirimler ConsoleNotice üzerinden gösteriliyor."
            )
            ack = self._fallback.send(alert)
            return f"FALLBACK->{ack}"

        return f"NTFY {body}"


def build_notifier(
    stream: TextIO | None = None,
    *,
    user: str | None = None,
    callback_base_url: str | None = None,
    restock_qty_resolver: Callable[[str], int | None] | dict[str, int] | None = None,
) -> Notice:
    """Create the default NtfyNotice channel with automatic ConsoleNotice fallback."""
    return NtfyNotice(
        fallback=ConsoleNotice(stream),
        user=user,
        callback_base_url=callback_base_url,
        restock_qty_resolver=restock_qty_resolver,
    )


def build_notice_channels(
    use_ntfy: bool = True,
    stream: TextIO | None = None,
    *,
    user: str | None = None,
    callback_base_url: str | None = None,
    restock_qty_resolver: Callable[[str], int | None] | dict[str, int] | None = None,
) -> list[Notice]:
    """Create the active polymorphic list[Notice] for dispatching alerts."""
    if use_ntfy:
        return [
            build_notifier(
                stream=stream,
                user=user,
                callback_base_url=callback_base_url,
                restock_qty_resolver=restock_qty_resolver,
            )
        ]
    return [ConsoleNotice(stream)]
