"""Notification providers for FlowForge lifecycle events."""

from __future__ import annotations

import os
from collections.abc import Mapping

from .base import Notifier, NullNotifier, SafeNotifier, parse_bool
from .telegram import TelegramNotifier

__all__ = [
    "Notifier",
    "NullNotifier",
    "SafeNotifier",
    "TelegramNotifier",
    "parse_bool",
    "build_notifier",
]


def build_notifier(env: Mapping[str, str] | None = None) -> Notifier:
    env = os.environ if env is None else env
    if not parse_bool(env.get("TELEGRAM_ENABLED", "")):
        return NullNotifier()
    settings = {
        key: str(env.get(key, "")).strip()
        for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")
    }
    missing = [name for name, value in settings.items() if not value]
    if missing:
        raise ValueError("TELEGRAM_ENABLED is true but missing: " + ", ".join(missing))
    return SafeNotifier(
        TelegramNotifier(
            bot_token=settings["TELEGRAM_BOT_TOKEN"],
            chat_id=settings["TELEGRAM_CHAT_ID"],
            bot_id=str(env.get("TELEGRAM_BOT_ID", "")).strip() or None,
            timeout_sec=float(env.get("TELEGRAM_TIMEOUT_SECONDS", "") or 10.0),
        )
    )
