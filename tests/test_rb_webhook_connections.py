"""Соединения вебхуков RB-моков: общий клиент с keep-alive вместо нового соединения
на каждую попытку. Приёмник здесь настоящий TCP-сервер: считать надо соединения,
а не запросы, подмена транспорта этого не покажет.
"""
import asyncio

import pytest

from rbst import core, feed, webhook
from rbst.settings import PAYMENT, settings
from storage import storage


class TcpReceiver:
    """HTTP/1.1 сервер на 127.0.0.1: отвечает 200, считает соединения и запросы."""

    def __init__(self, delay: float = 0.0, close_after_response: bool = False):
        self.delay = delay
        self.close_after_response = close_after_response
        self.connections = 0
        self.open_now = 0
        self.peak = 0
        self.requests = 0
        self.url = ""
        self._server = None

    async def start(self) -> "TcpReceiver":
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/api/v1/edge/webhook"
        return self

    async def stop(self) -> None:
        self._server.close()

    async def _serve(self, reader, writer):
        self.connections += 1
        self.open_now += 1
        self.peak = max(self.peak, self.open_now)
        try:
            while True:
                try:
                    head = await reader.readuntil(b"\r\n\r\n")
                except (asyncio.IncompleteReadError, ConnectionError):
                    break
                length = 0
                for line in head.decode("latin-1").split("\r\n")[1:]:
                    if line.lower().startswith("content-length:"):
                        length = int(line.split(":", 1)[1])
                await reader.readexactly(length)
                self.requests += 1
                if self.delay:
                    await asyncio.sleep(self.delay)
                body = b'{"received": true}'
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                             + str(len(body)).encode() + b"\r\n\r\n" + body)
                await writer.drain()
                if self.close_after_response:
                    break
        finally:
            self.open_now -= 1
            writer.close()


@pytest.fixture
async def hooks(monkeypatch):
    """Чистые настройки и состояние вебхуков; паузы между попытками в тестах не нужны."""
    settings.reload()
    monkeypatch.setattr(webhook, "DELAYS", (0.01, 0.01, 0.01))
    receivers = []

    async def make(**kwargs) -> TcpReceiver:
        receivers.append(await TcpReceiver(**kwargs).start())
        return receivers[-1]

    yield make
    await core.cancel_background()
    await webhook.close()
    feed.reset()
    for receiver in receivers:
        await receiver.stop()
    settings.reload()


def _deliver(receiver: TcpReceiver, number: int):
    return webhook.deliver(PAYMENT, "RB Payment", "kiosk_001", f"kiosk_001:payment:{number}:SUCCESS",
                           receiver.url, b'{"kiosk_id": "kiosk_001"}')


async def test_a_burst_of_webhooks_goes_over_a_few_reused_connections(hooks):
    """Причина правки: туннель перед сервером киоска считает новые соединения."""
    receiver = await hooks(delay=0.02)
    settings.webhook_max_connections = 4
    delivered = await asyncio.gather(*[_deliver(receiver, number) for number in range(40)])
    assert all(delivered)
    assert receiver.requests == 40
    assert receiver.connections <= 4, f"соединений {receiver.connections} на 40 вебхуков"
    assert receiver.peak <= 4


async def test_webhooks_one_after_another_share_one_connection(hooks):
    receiver = await hooks()
    for number in range(10):
        assert await _deliver(receiver, number)
    assert receiver.connections == 1


async def test_waiting_too_long_for_a_free_connection_is_a_failed_attempt(hooks, monkeypatch):
    """Все соединения заняты дольше таймаута: попытка неудачна и видна в ленте, дальше повтор."""
    monkeypatch.setattr(webhook, "HTTP_TIMEOUT", 0.5)
    settings.webhook_max_connections = 1
    receiver = await hooks(delay=0.3)   # третий в очереди ждёт 0,6 с при таймауте 0,5
    delivered = await asyncio.gather(*[_deliver(receiver, number) for number in range(3)])
    assert all(delivered), "после неудачной попытки вебхук доходит повтором"
    failures = [entry.response["result"] for entry in storage.get_logs(50) if entry.status == "WEBHOOK-FAIL"]
    assert any("PoolTimeout" in result for result in failures), failures
    assert receiver.peak == 1


async def test_connection_closed_by_the_server_is_replaced(hooks):
    """Сервер закрыл соединение после ответа: следующий вебхук идёт по новому."""
    receiver = await hooks(close_after_response=True)
    for number in range(3):
        assert await _deliver(receiver, number)
    assert receiver.requests == 3


async def test_close_shuts_the_shared_client_and_its_connections(hooks):
    receiver = await hooks()
    assert await _deliver(receiver, 1)
    await asyncio.sleep(0.2)
    assert receiver.open_now == 1, "соединение осталось открытым для следующих вебхуков"
    await webhook.close()
    for _ in range(50):
        if receiver.open_now == 0:
            break
        await asyncio.sleep(0.02)
    assert receiver.open_now == 0
    assert await _deliver(receiver, 2), "после close следующий вебхук открывает клиент заново"


async def test_keepalive_off_opens_a_connection_per_attempt_as_the_real_gateway_does(hooks):
    receiver = await hooks()
    settings.webhook_keepalive = False
    for number in range(5):
        assert await _deliver(receiver, number)
    assert receiver.connections == 5


def test_connection_settings_come_from_the_environment(monkeypatch):
    settings.reload()
    assert settings.webhook_keepalive is True and settings.webhook_max_connections == 20
    monkeypatch.setenv("RB_WEBHOOK_KEEPALIVE", "0")
    monkeypatch.setenv("RB_WEBHOOK_MAX_CONNECTIONS", "5")
    settings.reload()
    assert settings.webhook_keepalive is False and settings.webhook_max_connections == 5
    monkeypatch.setenv("RB_WEBHOOK_KEEPALIVE", "false")
    monkeypatch.setenv("RB_WEBHOOK_MAX_CONNECTIONS", "0")
    settings.reload()
    assert settings.webhook_keepalive is False
    assert settings.webhook_max_connections == 20, "ноль соединений не имеет смысла: умолчание"
    monkeypatch.delenv("RB_WEBHOOK_KEEPALIVE")
    monkeypatch.delenv("RB_WEBHOOK_MAX_CONNECTIONS")
    settings.reload()
