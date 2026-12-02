"""Вебхук RB-моков: сценарий 10 из задания.

Приёмник в тестах повторяет проверку сервера киоска (KIOSK rbst_webhook.py,
authenticate): обязательные заголовки, свежесть timestamp, подпись HMAC-SHA256 от
f"{timestamp}." + сырые байты тела, совпадение kiosk_id в теле и в заголовке.
"""
import asyncio
import hashlib
import hmac
import json
import time

import httpx
import pytest

import rbst
from rbst import webhook
from rbst.settings import FISCAL, PAYMENT, settings

from conftest import FISCAL_URL, PAYMENT_URL, print_body, sell_body, set_mode, wait_until

WEBHOOK_URL = "https://kiosk.test/api/v1/edge/webhook"
PAYMENT_BODY = {"kiosk_id": "kiosk_001", "order_id": 109308, "sum": 20000}


class Receiver:
    """Тестовый приёмник вместо сервера киоска."""

    def __init__(self, statuses=()):
        self.requests = []
        self._statuses = list(statuses)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status = self._statuses.pop(0) if self._statuses else 200
        return httpx.Response(status, json={"received": status == 200})

    def events(self):
        return [request.headers["X-Edge-Event"] for request in self.requests]


@pytest.fixture
def receiver(monkeypatch):
    target = Receiver()
    monkeypatch.setattr(
        webhook, "client_factory",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(target.handle)),
    )
    settings.webhook_urls = [WEBHOOK_URL]
    return target


def kiosk_accepts(request: httpx.Request, secret: str) -> dict:
    """Проверка подлинности, как на сервере киоска. Возвращает разобранное тело."""
    headers = request.headers
    for name in ("X-Edge-Kiosk", "X-Edge-Event", "X-Edge-Timestamp", "X-Edge-Signature"):
        assert headers.get(name), f"нет заголовка {name}"
    assert headers["Content-Type"] == "application/json"
    timestamp = headers["X-Edge-Timestamp"]
    assert abs(time.time() - int(timestamp)) <= 300
    raw = request.content
    expected = hmac.new(secret.encode(), f"{timestamp}.".encode() + raw, hashlib.sha256).hexdigest()
    assert hmac.compare_digest(expected, headers["X-Edge-Signature"]), "подпись не сходится"
    payload = json.loads(raw)
    assert payload["kiosk_id"] == headers["X-Edge-Kiosk"]
    return payload


async def test_payment_webhook_is_signed_and_carries_full_result(client, receiver):
    """Тело с верной подписью, result равен телу 200, после 2xx повторов нет."""
    result = (await client.post(PAYMENT_URL, params={"wait": 5}, json=PAYMENT_BODY)).json()
    await wait_until(lambda: receiver.requests)
    await asyncio.sleep(0.2)
    assert len(receiver.requests) == 1, "после 2xx повторов быть не должно"

    request = receiver.requests[0]
    assert str(request.url) == WEBHOOK_URL
    assert request.headers["X-Edge-Event"] == "kiosk_001:payment:109308:SUCCESS"
    assert request.headers["X-Edge-Attempt"] == "1"
    payload = kiosk_accepts(request, "test-secret")   # умолчание RB_WEBHOOK_SECRET
    assert list(payload) == ["service", "operation", "kiosk_id", "order_id", "state", "finished_at", "result"]
    assert (payload["service"], payload["operation"], payload["state"]) == ("payment", "payment", "SUCCESS")
    assert payload["order_id"] == 109308 and isinstance(payload["order_id"], int)
    assert payload["finished_at"] == result["completed_at"]
    assert payload["result"] == result
    # Сервер принимает SUCCESS из вебхука только с этими непустыми полями (rbst_flow.py).
    assert all(payload["result"][name] for name in ("payment_id", "session_id", "amount"))


async def test_webhook_retries_until_2xx(client, receiver):
    """500 на первой попытке → вторая попытка; X-Edge-Event один на все попытки."""
    receiver._statuses = [500]
    await client.post(PAYMENT_URL, params={"wait": 5}, json=PAYMENT_BODY)
    await wait_until(lambda: len(receiver.requests) >= 2)
    await asyncio.sleep(0.2)

    assert [request.headers["X-Edge-Attempt"] for request in receiver.requests] == ["1", "2"]
    assert receiver.events() == ["kiosk_001:payment:109308:SUCCESS"] * 2
    assert receiver.requests[0].content == receiver.requests[1].content
    for request in receiver.requests:
        kiosk_accepts(request, "test-secret")


async def test_webhook_gives_up_after_three_attempts(client, receiver):
    receiver._statuses = [500, 502, 503, 500]
    await client.post(PAYMENT_URL, params={"wait": 5}, json=PAYMENT_BODY)
    await wait_until(lambda: len(receiver.requests) >= 3)
    await asyncio.sleep(0.2)
    assert [request.headers["X-Edge-Attempt"] for request in receiver.requests] == ["1", "2", "3"]


async def test_fiscal_webhooks_use_fiscal_secret(client, receiver, monkeypatch):
    """sell и print: service fiscal, свой секрет, ключи document_kind и object_id в оболочке."""
    monkeypatch.setenv("RB_FISCAL_WEBHOOK_SECRET", "fiscal-secret")
    sell = (await client.post(f"{FISCAL_URL}/sell", params={"wait": 5}, json=sell_body())).json()
    printed = (await client.post(f"{FISCAL_URL}/print", params={"wait": 5}, json=print_body())).json()
    await wait_until(lambda: len(receiver.requests) >= 2)

    by_event = {request.headers["X-Edge-Event"]: request for request in receiver.requests}
    assert set(by_event) == {"kiosk_001:sell:131170:SUCCESS", "kiosk_001:print:SlipAndPINCode:131170:SUCCESS"}

    payload = kiosk_accepts(by_event["kiosk_001:sell:131170:SUCCESS"], "fiscal-secret")
    assert list(payload) == ["service", "operation", "kiosk_id", "order_id", "document_kind", "object_id",
                             "state", "finished_at", "result"]
    assert (payload["service"], payload["operation"], payload["order_id"]) == ("fiscal", "sell", 131170)
    assert payload["document_kind"] is None and payload["object_id"] is None
    assert payload["result"] == sell
    assert isinstance(payload["result"]["fiscal_params"], dict)

    payload = kiosk_accepts(by_event["kiosk_001:print:SlipAndPINCode:131170:SUCCESS"], "fiscal-secret")
    assert (payload["operation"], payload["document_kind"], payload["object_id"]) == \
        ("print", "SlipAndPINCode", 131170)
    assert isinstance(payload["object_id"], int)
    assert payload["result"] == printed


async def test_secret_per_kiosk(client, receiver, monkeypatch):
    """RB_WEBHOOK_SECRET_<kiosk_id> сильнее общего; фискальный без своих переменных
    берёт общий RB_WEBHOOK_SECRET, как сервер киоска берёт EDGE_WEBHOOK_SECRET."""
    monkeypatch.setenv("RB_WEBHOOK_SECRET", "shared")
    monkeypatch.setenv("RB_WEBHOOK_SECRET_kiosk_001", "only-kiosk-001")
    await client.post(PAYMENT_URL, params={"wait": 5}, json=PAYMENT_BODY)
    await client.post(PAYMENT_URL, params={"wait": 5}, json={**PAYMENT_BODY, "kiosk_id": "kiosk_002"})
    await client.post(f"{FISCAL_URL}/sell", params={"wait": 5}, json=sell_body())
    await wait_until(lambda: len(receiver.requests) >= 3)

    by_event = {request.headers["X-Edge-Event"]: request for request in receiver.requests}
    kiosk_accepts(by_event["kiosk_001:payment:109308:SUCCESS"], "only-kiosk-001")
    kiosk_accepts(by_event["kiosk_002:payment:109308:SUCCESS"], "shared")
    kiosk_accepts(by_event["kiosk_001:sell:131170:SUCCESS"], "shared")


async def test_expiry_and_restart_send_webhooks(client, receiver):
    """Задача, закрытая правилом просрочки или стартом сервиса, тоже уходит вебхуком."""
    settings.payment_pending_max = 0.3
    set_mode(PAYMENT, delay=30)
    await client.post(PAYMENT_URL, params={"wait": 0}, json=PAYMENT_BODY)
    await asyncio.sleep(0.5)
    await client.get(f"{PAYMENT_URL}/kiosk_001/109308")
    await wait_until(lambda: receiver.requests)
    payload = kiosk_accepts(receiver.requests[0], "test-secret")
    assert receiver.events() == ["kiosk_001:payment:109308:UNKNOWN"]
    assert payload["result"]["error_code"] == "EXPIRED_ON_READ"
    assert payload["result"]["field_90_raw"] is None

    set_mode(FISCAL, delay=30)
    await client.post(f"{FISCAL_URL}/sell", params={"wait": 0}, json=sell_body())
    await rbst.shutdown()
    await rbst.startup()
    await wait_until(lambda: len(receiver.requests) >= 2)
    payload = kiosk_accepts(receiver.requests[1], "test-secret")
    assert receiver.requests[1].headers["X-Edge-Event"] == "kiosk_001:sell:131170:UNKNOWN"
    assert payload["result"]["error_code"] == "SERVICE_RESTART"


async def test_no_urls_no_webhook(client, receiver):
    """RB_WEBHOOK_URLS пуст: вебхуки выключены."""
    settings.webhook_urls = []
    await client.post(PAYMENT_URL, params={"wait": 5}, json=PAYMENT_BODY)
    await asyncio.sleep(0.2)
    assert receiver.requests == []
