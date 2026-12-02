"""Фикстуры тестов RB-моков.

Приложение поднимается через httpx.ASGITransport: lifespan из main.py не
выполняется, поэтому Telegram-бот не стартует вовсе. База: SQLite во временном
каталоге теста, её открывает и закрывает сама фикстура через rbst.startup() и
rbst.shutdown(), теми же функциями, что вызывает lifespan.
"""
import asyncio
import os
import sys
import time

import httpx
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# Необязательно: прогнать те же тесты на Postgres, например
# TEST_RB_DATABASE_URL=postgresql+asyncpg://user@127.0.0.1:5432/rbmocks pytest
# Таблицы rb_* в этой базе удаляются перед каждым тестом.
POSTGRES_URL = os.environ.get("TEST_RB_DATABASE_URL")

# Ни токенов бота, ни RB-переменных из окружения разработчика: тесты идут на умолчаниях.
for _name in list(os.environ):
    if _name.startswith(("TELEGRAM_", "RB_")):
        del os.environ[_name]

import main  # noqa: E402
import rbst  # noqa: E402
from models import ServiceConfig, ServiceMode  # noqa: E402
from rbst import tables, webhook  # noqa: E402,F401
from rbst.db import Base, normalize_url  # noqa: E402
from rbst.settings import FISCAL, PAYMENT, settings  # noqa: E402
from storage import storage  # noqa: E402

PAYMENT_URL = "/mocks/RBPayment/api/v1/dcpayment/payment"
FISCAL_URL = "/mocks/RBFiscal/api/v1/tasks"


@pytest.fixture
async def client(tmp_path, monkeypatch):
    settings.reload()
    settings.database_url = f"sqlite+aiosqlite:///{tmp_path}/rb.db"
    if POSTGRES_URL:
        settings.database_url = POSTGRES_URL
        await _drop_tables(POSTGRES_URL)
    for service in (PAYMENT, FISCAL):
        storage.configs[service] = ServiceConfig(mode=ServiceMode.AUTO_SUCCESS)
    # Паузы между попытками вебхука в тестах не нужны.
    monkeypatch.setattr(webhook, "DELAYS", (0.01, 0.01, 0.01))
    await rbst.startup()
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://mock") as http:
        yield http
    await rbst.shutdown()


async def _drop_tables(url: str) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(normalize_url(url))
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


def set_mode(service: str, mode: ServiceMode = ServiceMode.AUTO_SUCCESS, delay: float = 0, **extra) -> ServiceConfig:
    config = ServiceConfig(mode=mode, **extra)
    config.delay_seconds = delay  # в тестах задержка бывает дробной
    storage.update_config(service, config)
    return config


async def wait_until(condition, timeout: float = 5.0, step: float = 0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        await asyncio.sleep(step)
    raise AssertionError("condition was not met in time")


def sell_body(order_id: int = 131170, kiosk_id: str = "kiosk_001", total: float = 200.0, **payload_overrides) -> dict:
    """Тело sell в том виде, в каком его шлёт сервер киоска (rbst_payload.py)."""
    payload = {
        "taxationType": "usnIncomeOutcome",
        "orderNumber": str(order_id),
        "items": [{"type": "position", "name": "КАПУЧИНО", "price": total, "quantity": 1,
                   "amount": total, "tax": {"type": "vat20"}}],
        "payments": [{"type": "electronically", "sum": total}],
    }
    payload.update(payload_overrides)
    return {"kiosk_id": kiosk_id, "order_id": order_id, "payload": payload}


def print_body(object_id: int = 131170, kiosk_id: str = "kiosk_001") -> dict:
    """Тело print, как в print_step.py сервера киоска."""
    return {
        "kiosk_id": kiosk_id,
        "document_kind": "SlipAndPINCode",
        "object_id": object_id,
        "order_id": object_id,
        "payload": {
            "orderNumber": str(object_id),
            "printFooter": False,
            "items": [{"type": "text", "text": f"ORDER = {object_id}\nPIN = 1234", "alignment": "center", "font": 4}],
        },
    }
