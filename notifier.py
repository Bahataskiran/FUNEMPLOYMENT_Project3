"""Polymorphic alert notification channels built on an abstract Notice interface.

Implements:
- Notice(ABC): defines the send(alert) -> str contract and clean(text) helper.
- ConsoleNotice(Notice): writes alerts to any text stream (duck typing: stdout, StringIO).
- TelegramNotice(Notice): sends alerts to Telegram Bot API with an inline "Aldım"
  button (callback_data), using only Python's standard library (urllib.request).
  If TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is unset (or network fails), it safely
  falls back to ConsoleNotice without crashing.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import json
import os
import sys
from typing import Callable, TextIO
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from models import Alert


class Notice(ABC):
    """Abstract base class defining the delivery contract for alert channels."""

    def clean(self, text: str) -> str:
        """Normalize surrounding whitespace before sending."""
        return text.strip()

    @abstractmethod
    def send(self, alert: Alert) -> str:
        """Deliver an alert and return a string acknowledgment (LSP contract)."""


class ConsoleNotice(Notice):
    """Writes formatted alerts to a text stream (stdout by default, or StringIO in tests)."""

    def __init__(self, stream: TextIO | None = None) -> None:
        self._stream = stream if stream is not None else sys.stdout

    def send(self, alert: Alert) -> str:
        line = self.clean(alert.format_line())
        self._stream.write(line + "\n")
        return f"CONSOLE {line}"


class TelegramNotice(Notice):
    """Sends alerts via Telegram Bot API with an inline 'Aldım' callback button.

    Reads TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID from environment variables.
    If credentials are missing or the HTTP request fails, falls back gracefully
    to `fallback` (ConsoleNotice by default) without raising an exception.
    """

    def __init__(
        self,
        bot_token: str | None = None,
        chat_id: str | None = None,
        fallback: Notice | None = None,
        timeout: float = 10.0,
        http_sender: Callable[[str, dict], dict] | None = None,
        warning_stream: TextIO | None = None,
    ) -> None:
        self._bot_token = (
            bot_token.strip()
            if bot_token is not None
            else os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        )
        self._chat_id = (
            chat_id.strip()
            if chat_id is not None
            else os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        )
        self._fallback: Notice = fallback if fallback is not None else ConsoleNotice()
        self._timeout = timeout
        self._http_sender = http_sender
        self._warning_stream = warning_stream if warning_stream is not None else sys.stderr
        self._fallback_notified = False

    @property
    def is_configured(self) -> bool:
        """True when both bot token and chat id are present."""
        return bool(self._bot_token and self._chat_id)

    def build_callback_data(self, alert: Alert) -> str:
        """Build Telegram inline button callback_data for acknowledging intake."""
        if alert.supplement_id is not None:
            return f"take:{alert.supplement_id}"
        if alert.supplement_name:
            safe_name = alert.supplement_name.strip().replace(" ", "_")[:48]
            return f"take:{safe_name}"
        return "take:ack"

    def build_payload(self, alert: Alert) -> dict:
        """Build JSON payload for Telegram sendMessage API with 'Aldım' inline button."""
        return {
            "chat_id": self._chat_id,
            "text": self.clean(alert.format_line()),
            "reply_markup": {
                "inline_keyboard": [
                    [
                        {
                            "text": "Aldım",
                            "callback_data": self.build_callback_data(alert),
                        }
                    ]
                ]
            },
        }

    def _post_json(self, url: str, payload: dict) -> dict:
        if self._http_sender is not None:
            return self._http_sender(url, payload)
        body = json.dumps(payload).encode("utf-8")
        req = Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=self._timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {"ok": True}

    def _warn_once(self, message: str) -> None:
        if not self._fallback_notified:
            self._warning_stream.write(message + "\n")
            self._fallback_notified = True

    def send(self, alert: Alert) -> str:
        if not self.is_configured:
            self._warn_once(
                "Bilgi: TELEGRAM_BOT_TOKEN veya TELEGRAM_CHAT_ID tanımlı değil; "
                "bildirimler ConsoleNotice üzerinden gönderiliyor."
            )
            ack = self._fallback.send(alert)
            return f"FALLBACK->{ack}"

        url = f"https://api.telegram.org/bot{self._bot_token}/sendMessage"
        payload = self.build_payload(alert)
        try:
            response = self._post_json(url, payload)
            if not response.get("ok", False):
                desc = response.get("description", "Bilinmeyen Telegram API yanıtı")
                self._warn_once(
                    f"Uyarı: Telegram gönderimi başarısız ({desc}); ConsoleNotice kullanılıyor."
                )
                ack = self._fallback.send(alert)
                return f"FALLBACK->{ack}"
        except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
            self._warn_once(
                f"Uyarı: Telegram bağlantısı kurulamadı ({exc}); ConsoleNotice kullanılıyor."
            )
            ack = self._fallback.send(alert)
            return f"FALLBACK->{ack}"

        return f"TELEGRAM {self.clean(alert.format_line())}"


def build_notice_channels(
    use_telegram: bool = False,
    stream: TextIO | None = None,
) -> list[Notice]:
    """Create the active polymorphic list[Notice] for dispatching alerts."""
    console = ConsoleNotice(stream)
    if use_telegram:
        return [TelegramNotice(fallback=console)]
    return [console]
