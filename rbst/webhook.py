"""Вебхук с результатом задачи, формат реальных шлюзов
(EdgePaymentController и EdgeFiscalController, app/tasks/webhook.py; spec v8 §7.3).

Заголовки: Content-Type, X-Edge-Kiosk, X-Edge-Event, X-Edge-Attempt,
X-Edge-Timestamp, X-Edge-Signature. Подпись: HMAC-SHA256 от f"{timestamp}." + тело
на секрете, hex. Подписываются ровно те байты, которые уходят в теле. Timestamp и
подпись считаются заново на каждой попытке, X-Edge-Event один на все попытки.

До 3 попыток, успех при 2xx. Цикл дословно как у шлюзов: пауза идёт после
неудачной попытки, если она не последняя, поэтому из пауз 1, 5, 15 реально
используются 1 и 5.

Отличия от шлюзов:

- Адресов может быть несколько (RB_WEBHOOK_URLS, /rb_callbacks), каждое событие на
  каждый адрес доставляет своя корутина.
- Соединения. Шлюз открывает новое соединение на каждую попытку: он обслуживает один
  киоск, и вебхуков у него единицы в минуту. Мок под нагрузочным тестом шлёт их
  сотнями, и туннель перед сервером киоска (у бесплатного ngrok около 100 новых
  соединений в минуту) обрывал лишние: до сервера доходила треть вебхуков. Поэтому
  все вебхуки идут через один клиент с keep-alive и потолком соединений
  (RB_WEBHOOK_MAX_CONNECTIONS). Вебхук, которому не досталось свободного соединения
  за HTTP_TIMEOUT, считается неудачной попыткой (PoolTimeout в ленте) и повторяется
  как обычно. RB_WEBHOOK_KEEPALIVE=0 возвращает поведение шлюза.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from typing import Any, Optional

import httpx

from rbst import feed
from rbst.settings import settings, webhook_secret

DELAYS = (1, 5, 15)
HTTP_TIMEOUT = 10
# Простаивающее соединение закрывается через столько секунд. Меньше, чем держит его
# сервер (у uvicorn 5 с): иначе запрос может уйти в соединение, которое сервер как
# раз закрывает.
KEEPALIVE_EXPIRY = 3

_client: Optional[httpx.AsyncClient] = None
# Места на соединения общего клиента. Свой счётчик, а не очередь пула httpx: пул
# отсчитывает таймаут ожидания заново при каждом освободившемся соединении, и общее
# время ожидания у него не ограничено. Здесь оно не дольше HTTP_TIMEOUT, очередь FIFO.
_slots: Optional[asyncio.Semaphore] = None


def sign(secret: str, timestamp: str, body: bytes) -> str:
    return hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()


def client_factory() -> httpx.AsyncClient:
    limits = httpx.Limits(
        max_connections=settings.webhook_max_connections,
        max_keepalive_connections=settings.webhook_max_connections,
        keepalive_expiry=KEEPALIVE_EXPIRY,
    )
    return httpx.AsyncClient(timeout=HTTP_TIMEOUT, limits=limits)


async def _post(url: str, body: bytes, headers: dict) -> httpx.Response:
    global _client, _slots
    if not settings.webhook_keepalive:
        async with client_factory() as client:   # как шлюз: соединение на попытку
            return await client.post(url, content=body, headers=headers)
    if _client is None or _client.is_closed or _slots is None:
        _client = client_factory()
        _slots = asyncio.Semaphore(settings.webhook_max_connections)
    client, slots = _client, _slots
    try:
        await asyncio.wait_for(slots.acquire(), timeout=HTTP_TIMEOUT)
    except asyncio.TimeoutError:
        raise httpx.PoolTimeout(f"no free connection in {HTTP_TIMEOUT} s") from None
    try:
        return await client.post(url, content=body, headers=headers)
    finally:
        slots.release()


async def close() -> None:
    """Закрыть общий клиент со всеми соединениями. Вызывается на остановке сервиса;
    следующий вебхук, если он будет, откроет клиент заново."""
    global _client, _slots
    client, _client, _slots = _client, None, None
    if client is not None:
        await client.aclose()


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
            response = await _post(url, body, headers)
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
