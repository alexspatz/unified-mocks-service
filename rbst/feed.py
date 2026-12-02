"""Лента событий RB-моков: запись в общий буфер логов (GET /mocks/logs, /logs)
и строка в Telegram, в лог-канал или в личку админам, как у остальных моков.

Сообщения в Telegram уходят простым текстом без parse_mode: ключи и коды с
подчёркиваниями (rb_payment, EXPIRED_ON_READ) ломают legacy Markdown. По той же
причине поле status записи лога не содержит подчёркиваний: команда /logs
печатает его в Markdown.
"""
from __future__ import annotations

import json
from typing import Optional

import mocks
from models import LogEntry
from storage import storage

from rbst.db import utcnow

STATE_EMOJI = {"SUCCESS": "✅", "FAILED": "❌", "UNKNOWN": "❓", "PENDING": "⏳"}

_TELEGRAM_LIMIT = 3800  # предел сообщения Telegram 4096 символов


async def _send(text: str) -> None:
    bot_app = mocks._bot_app
    if not bot_app:
        return
    for target in mocks._log_targets():
        try:
            await bot_app.bot.send_message(chat_id=target, text=text[:_TELEGRAM_LIMIT])
        except Exception as exc:  # noqa: BLE001
            print(f"Error sending RB log to {target}: {exc}")


def emit(service: str, status: str, title: str,
         request: Optional[dict] = None, response: Optional[dict] = None) -> None:
    """Одно событие ленты. Не ждёт Telegram: отправка идёт фоновой корутиной."""
    from rbst.core import spawn

    config = storage.get_config(service)
    storage.add_log(LogEntry(
        timestamp=utcnow().isoformat(),
        service=service,
        request=request or {},
        response=response or {},
        mode=config.mode.value if config else "",
        status=status,
    ))
    text = title
    if response:
        text += "\n" + json.dumps(response, ensure_ascii=False, indent=2, default=str)
    print(title)
    spawn(_send(text))
