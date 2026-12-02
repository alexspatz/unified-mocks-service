"""Вебхук с результатом задачи, формат реальных шлюзов
(EdgePaymentController и EdgeFiscalController, app/tasks/webhook.py; spec v8 §7.3).

Заголовки: Content-Type, X-Edge-Kiosk, X-Edge-Event, X-Edge-Attempt,
X-Edge-Timestamp, X-Edge-Signature. Подпись: HMAC-SHA256 от f"{timestamp}." + тело
на секрете, hex. Подписываются ровно те байты, которые уходят в теле. Timestamp и
подпись считаются заново на каждой попытке, X-Edge-Event один на все попытки.

До 3 попыток, успех при 2xx. Цикл дословно как у шлюзов: пауза идёт после
неудачной попытки, если она не последняя, поэтому из пауз 1, 5, 15 реально
используются 1 и 5.

Отличие от шлюзов: адресов может быть несколько (RB_WEBHOOK_URLS, /rb_callbacks),
каждое событие на каждый адрес доставляет своя корутина.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from typing import Any

import httpx

from rbst import feed
from rbst.settings import settings, webhook_secret

DELAYS = (1, 5, 15)
HTTP_TIMEOUT = 10


def sign(secret: str, timestamp: str, body: bytes) -> str:
    return hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()


def client_factory() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=HTTP_TIMEOUT)


def schedule(flavor: Any, row: Any) -> None:
    """Вызывается после записи терминального состояния. Без адресов ничего не делает."""
    from rbst.core import spawn

    urls = list(settings.webhook_urls)
    if not urls:
        return
    body = flavor.webhook_bytes(row)
    event_id = f"{flavor.key_text(row)}:{flavor.state(row)}"
    for url in urls:
        spawn(deliver(flavor.service, flavor.label, row.kiosk_id, event_id, url, body))


async def deliver(service: str, label: str, kiosk_id: str, event_id: str, url: str, body: bytes) -> bool:
    for attempt, delay in enumerate(DELAYS, start=1):
        timestamp = str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "X-Edge-Kiosk": kiosk_id,
            "X-Edge-Event": event_id,
            "X-Edge-Attempt": str(attempt),
            "X-Edge-Timestamp": timestamp,
            "X-Edge-Signature": sign(webhook_secret(service, kiosk_id), timestamp, body),
        }
        try:
            async with client_factory() as client:
                response = await client.post(url, content=body, headers=headers)
            outcome = f"HTTP {response.status_code}"
            delivered = 200 <= response.status_code < 300
        except Exception as exc:  # noqa: BLE001
            outcome = f"{type(exc).__name__}: {exc}"
            delivered = False
        feed.emit(service, "WEBHOOK-OK" if delivered else "WEBHOOK-FAIL",
                  f"{'📤' if delivered else '⚠️'} {label} webhook {event_id} attempt {attempt} → {outcome}",
                  request={"event": event_id, "url": url, "attempt": attempt},
                  response={"url": url, "attempt": attempt, "result": outcome})
        if delivered:
            return True
        if attempt < len(DELAYS):
            await asyncio.sleep(delay)
    return False
