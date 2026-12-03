"""Настройки RB-моков.

Все переменные окружения новые и необязательные: без единой из них сервис стартует
на умолчаниях. Числа разбираются со страховкой: мусор в переменной даёт умолчание
и строку в логе, а не падение старта.

Умолчания таймаутов взяты из спецификаций шлюзов, а не из одной общей цифры:
платёжный шлюз (spec v8 §5) и фискальный (spec v1 §5.2) живут на разных числах.
"""
from __future__ import annotations

import os
from typing import List

from models import ServiceConfig, ServiceMode
from storage import storage

PAYMENT = "rb_payment"
FISCAL = "rb_fiscal"

DEFAULT_DATABASE_URL = "sqlite+aiosqlite:///./data/rbst_mocks.db"
DEFAULT_WEBHOOK_SECRET = "test-secret"

# business_rules реального платёжного шлюза (edge_payment_config.yaml), копейки.
MIN_PAYMENT_SUM = 100
MAX_PAYMENT_SUM = 10_000_000

# Потолок order_id, object_id: колонки BIGINT. Больше: 400, а не ошибка базы.
MAX_ID = 2**63 - 1

# Единственный вид печатного документа, известный шлюзу (spec v1 §3).
PRINT_DOCUMENT_KINDS = ("SlipAndPINCode",)

TERMINAL_ID = "00092240"


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        print(f"⚠️ {name}={raw!r} is not an integer, using default {default}")
        return default
    if value < 0:
        print(f"⚠️ {name}={raw!r} is negative, using default {default}")
        return default
    return value


def _flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _list(name: str) -> List[str]:
    return [item.strip() for item in os.getenv(name, "").split(",") if item.strip()]


def _mode(name: str) -> ServiceMode:
    raw = os.getenv(name, "AUTO_SUCCESS").strip().upper()
    return ServiceMode[raw] if raw in ServiceMode.__members__ else ServiceMode.AUTO_SUCCESS


class Settings:
    """Значения из окружения плюс то, что меняется на лету из Telegram."""

    def __init__(self) -> None:
        self.reload()

    def reload(self) -> None:
        self.database_url: str = os.getenv("RB_DATABASE_URL") or DEFAULT_DATABASE_URL
        # Платёжный шлюз: wait_max 30, compat_hold_max 30, pending_max 45 (spec v8 §5).
        self.payment_wait_max: float = _int("RB_WAIT_MAX", 30)
        self.compat_hold_max: float = _int("RB_COMPAT_HOLD_MAX", 30)
        self.payment_pending_max: float = _int("RB_PENDING_MAX", 45)
        # Фискальный шлюз: wait_max 10, pending_max 15 (spec v1 §5.2).
        self.fiscal_wait_max: float = _int("RB_FISCAL_WAIT_MAX", 10)
        self.fiscal_pending_max: float = _int("RB_FISCAL_PENDING_MAX", 15)
        # Пусто: киоск не проверяется. Задан: неизвестный киоск даёт 400, как у шлюзов.
        self.kiosk_ids: List[str] = _list("RB_KIOSK_IDS")
        # Стартовый список; /rb_callbacks меняет его до следующего рестарта.
        self.webhook_urls: List[str] = _list("RB_WEBHOOK_URLS")
        # /rb_paper: False превращает автоматический SUCCESS sell/sellReturn
        # в SUCCESS с document_printed: false.
        self.fiscal_paper: bool = True
        # Лента в Telegram: столько сообщений в минуту уходит по одному на событие,
        # сверх этого события собираются в сводку. 0: в Telegram лента не идёт.
        # Умолчание 20: предел Telegram на сообщения бота в один чат за минуту.
        self.feed_per_minute: int = _int("RB_FEED_PER_MINUTE", 20)
        # Вебхуки: общий клиент с keep-alive и потолок его соединений. Выключатель
        # возвращает поведение реального шлюза: новое соединение на каждую попытку.
        self.webhook_keepalive: bool = _flag("RB_WEBHOOK_KEEPALIVE", True)
        self.webhook_max_connections: int = _int("RB_WEBHOOK_MAX_CONNECTIONS", 20) or 20


settings = Settings()


def webhook_secret(service: str, kiosk_id: str) -> str:
    """Секрет подписи вебхука. Цепочка зеркалит сервер киоска
    (KIOSK integrations_config.py: EdgeConfig / EdgeFiscalConfig.webhook_secret_for):
    у платежа секрет киоска, затем общий; у фискального свой секрет киоска,
    свой общий, затем общий платёжный. Окружение читается на каждое событие."""
    shared = os.getenv("RB_WEBHOOK_SECRET") or DEFAULT_WEBHOOK_SECRET
    if service == FISCAL:
        return (os.getenv(f"RB_FISCAL_WEBHOOK_SECRET_{kiosk_id}")
                or os.getenv("RB_FISCAL_WEBHOOK_SECRET")
                or shared)
    return os.getenv(f"RB_WEBHOOK_SECRET_{kiosk_id}") or shared


def register_services() -> None:
    """Добавляет rb_payment и rb_fiscal в storage.configs рядом со старыми сервисами.
    Старые ключи не трогаются; повторный вызов ничего не меняет."""
    storage.configs.setdefault(PAYMENT, ServiceConfig(
        mode=_mode("RB_PAYMENT_MODE"),
        timeout_seconds=30,
        default_response="SUCCESS",
        delay_seconds=_int("RB_PAYMENT_DELAY_SECONDS", 0),
    ))
    storage.configs.setdefault(FISCAL, ServiceConfig(
        mode=_mode("RB_FISCAL_MODE"),
        timeout_seconds=30,
        default_response="SUCCESS",
        delay_seconds=_int("RB_FISCAL_DELAY_SECONDS", 0),
    ))
