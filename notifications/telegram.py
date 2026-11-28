"""Telegram lifecycle alerts using an existing bot, without polling for updates."""

from __future__ import annotations

import json
import math
import re
import urllib.error
import urllib.request
from collections.abc import Callable

from .messages import MAX_MESSAGE_CHARS, LifecycleNotifier


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TelegramNotifier(LifecycleNotifier):
    """Send plain text to a configured chat; never alter the existing bot listener."""

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        timeout_sec: float = 10.0,
        bot_id: str | None = None,
        transport: Callable[[str], None] | None = None,
    ) -> None:
        if not re.fullmatch(r"[1-9][0-9]*:[A-Za-z0-9_-]{20,100}", bot_token):
            raise ValueError("Invalid TELEGRAM_BOT_TOKEN")
        if not re.fullmatch(r"-?[1-9][0-9]*", chat_id):
            raise ValueError("TELEGRAM_CHAT_ID must be a numeric chat ID")
        if bot_id is not None and bot_token.split(":", 1)[0] != bot_id:
            raise ValueError("TELEGRAM_BOT_ID does not match TELEGRAM_BOT_TOKEN")
        if not math.isfinite(timeout_sec) or timeout_sec <= 0:
            raise ValueError("TELEGRAM_TIMEOUT_SECONDS must be positive and finite")
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.timeout_sec = timeout_sec
        self.transport = transport

    def _send(self, body: str) -> None:
        # At most 4000 UTF-16 code units, below Telegram's 4096-character limit.
        body = body[:MAX_MESSAGE_CHARS]
        if self.transport is not None:
            self.transport(body)
            return
        payload = json.dumps(
            {"chat_id": self.chat_id, "text": body, "link_preview_options": {"is_disabled": True}},
            ensure_ascii=False,
        ).encode("utf-8")
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{self.bot_token}/sendMessage",
            data=payload,
            method="POST",
            headers={"Content-Type": "application/json", "User-Agent": "FlowForge/1.0"},
        )
        try:
            opener = urllib.request.build_opener(_NoRedirect())
            with opener.open(request, timeout=self.timeout_sec) as response:
                result = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"Telegram returned HTTP {exc.code}") from None
        except (OSError, ValueError):
            # Provider URLs contain the token. Never include raw errors or chained tracebacks.
            raise RuntimeError("Telegram request failed") from None
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise RuntimeError("Telegram rejected the notification")
