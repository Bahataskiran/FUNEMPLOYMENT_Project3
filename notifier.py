"""Polymorphic alert notification channels built on an abstract Notice interface.

Implements:
- Notice(ABC): defines the send(alert) -> str contract and clean(text) helper.
- ConsoleNotice(Notice): writes alerts to any text stream (stdout by default, StringIO in tests).
- NtfyNotice(Notice): sends real push notifications via ntfy.sh using `requests.post`.
  On network error, timeout, or HTTP 4xx/5xx failure, it safely falls back to
  ConsoleNotice without raising an exception or printing a traceback.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import os
import sys
from typing import TextIO

import requests

from models import Alert


DEFAULT_NTFY_SERVER = "https://ntfy.sh"
DEFAULT_NTFY_TOPIC = "funemployment-supplement-alert"

ALERT_PRIORITIES: dict[str, str] = {
    "OUT_OF_STOCK": "urgent",
    "UPPER_LIMIT": "urgent",
    "INSUFFICIENT_STOCK": "high",
    "LOW_STOCK": "high",
    "MISSED_DOSE": "high",
    "OVERDUE_DOSE": "high",
    "UPCOMING_DOSE": "default",
}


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

    Reads NTFY_TOPIC (default: 'funemployment-supplement-alert') and optional
    NTFY_SERVER (default: 'https://ntfy.sh') from environment variables.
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
    ) -> None:
        raw_topic = (
            topic
            if topic is not None
            else os.environ.get("NTFY_TOPIC", DEFAULT_NTFY_TOPIC)
        )
        raw_server = (
            server
            if server is not None
            else os.environ.get("NTFY_SERVER", DEFAULT_NTFY_SERVER)
        )
        self._topic = raw_topic.strip() or DEFAULT_NTFY_TOPIC
        self._server = (raw_server.strip() or DEFAULT_NTFY_SERVER).rstrip("/")
        self._fallback: Notice = fallback if fallback is not None else ConsoleNotice()
        self._timeout = timeout
        self._warning_stream = warning_stream if warning_stream is not None else sys.stderr
        self._fallback_notified = False

    @property
    def topic(self) -> str:
        """Active ntfy topic name."""
        return self._topic

    @property
    def server(self) -> str:
        """Active ntfy server base URL."""
        return self._server

    @property
    def endpoint(self) -> str:
        """Full POST endpoint URL for push delivery."""
        return f"{self._server}/{self._topic}"

    def build_headers(self, alert: Alert) -> dict[str, str]:
        """Build ASCII-safe HTTP headers for ntfy.sh (Title & Priority)."""
        return {
            "Title": f"Supplement Tracker [{alert.kind}]",
            "Priority": ALERT_PRIORITIES.get(alert.kind, "default"),
        }

    def _warn_once(self, message: str) -> None:
        if not self._fallback_notified:
            self._warning_stream.write(message + "\n")
            self._fallback_notified = True

    def send(self, alert: Alert) -> str:
        body = self.clean(alert.format_line())
        headers = self.build_headers(alert)
        try:
            response = requests.post(
                self.endpoint,
                data=body.encode("utf-8"),
                headers=headers,
                timeout=self._timeout,
            )
            response.raise_for_status()
        except requests.RequestException:
            self._warn_once(
                f"Bilgi: ntfy.sh bildirimi gönderilemedi ({self.endpoint}); "
                "bildirimler ConsoleNotice üzerinden gösteriliyor."
            )
            ack = self._fallback.send(alert)
            return f"FALLBACK->{ack}"

        return f"NTFY {body}"


def build_notifier(stream: TextIO | None = None) -> Notice:
    """Create the default NtfyNotice channel with automatic ConsoleNotice fallback."""
    return NtfyNotice(fallback=ConsoleNotice(stream))


def build_notice_channels(
    use_ntfy: bool = True,
    stream: TextIO | None = None,
) -> list[Notice]:
    """Create the active polymorphic list[Notice] for dispatching alerts."""
    if use_ntfy:
        return [build_notifier(stream=stream)]
    return [ConsoleNotice(stream)]
