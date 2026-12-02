"""База RB-моков: SQLAlchemy 2.x async, SQLite по умолчанию, Postgres через RB_DATABASE_URL.

Задачи лежат в базе, а не в памяти, чтобы переживать рестарт процесса: без этого
нельзя проверить идемпотентность повтора и закрытие по SERVICE_RESTART.
Остальные моки остаются на InMemoryStorage.
"""
from __future__ import annotations

import asyncio
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import AsyncIterator, Optional

from sqlalchemy import DateTime
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.types import TypeDecorator


class DbUnavailable(Exception):
    """База недоступна: наружу это 503 DB_UNAVAILABLE."""


class Base(DeclarativeBase):
    pass


class UTCDateTime(TypeDecorator):
    """Время в UTC с часовым поясом на обоих диалектах.

    SQLite пояс не хранит: пишем цифры UTC, при чтении возвращаем пояс. Postgres
    хранит timestamptz сам. Все отметки времени ставит процесс мока, часы базы
    не используются, поэтому правило просрочки одинаково на обоих диалектах."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: Optional[datetime], dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime: все отметки времени обязаны нести пояс")
        return value.astimezone(timezone.utc)

    def process_result_value(self, value: Optional[datetime], dialect):
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# Предел на подключение и создание схемы. Без него старт сервиса висел бы на
# недоступном хосте базы до таймаута драйвера (у asyncpg 60 с), а с ним и старые моки.
START_TIMEOUT = 10
RETRY_TIMEOUT = 5
RETRY_EVERY = 15

_engine: Optional[AsyncEngine] = None
_sessions: Optional[async_sessionmaker[AsyncSession]] = None
_url: Optional[str] = None      # строка последнего start(); None после stop()
_last_attempt = 0.0
_retrying = False


def normalize_url(url: str) -> str:
    """Подставляет async-драйвер, если в строке его нет: Railway отдаёт DATABASE_URL
    как postgres:// или postgresql://. Параметр sslmode переводится в ssl: asyncpg
    понимает только его."""
    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://"):]
    elif url.startswith("sqlite://"):
        url = "sqlite+aiosqlite://" + url[len("sqlite://"):]
    if url.startswith("postgresql+asyncpg://") and "sslmode=" in url:
        parsed = make_url(url)
        query = dict(parsed.query)
        query["ssl"] = query.pop("sslmode")
        url = parsed.set(query=query).render_as_string(hide_password=False)
    return url


async def _create_schema(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def start(url: str, timeout: float = START_TIMEOUT) -> None:
    """Открывает базу и создаёт схему. Миграций нет: metadata.create_all."""
    global _engine, _sessions, _url, _last_attempt
    from rbst import tables  # noqa: F401  регистрирует таблицы в Base.metadata

    _url = url
    _last_attempt = time.monotonic()
    url = normalize_url(url)
    parsed = make_url(url)
    if parsed.get_backend_name() == "sqlite" and parsed.database and parsed.database != ":memory:":
        directory = os.path.dirname(os.path.abspath(parsed.database))
        os.makedirs(directory, exist_ok=True)
    # pool_pre_ping: соединение, протухшее после рестарта базы, заменяется до запроса.
    engine = create_async_engine(url, pool_pre_ping=True)
    try:
        await asyncio.wait_for(_create_schema(engine), timeout=timeout)
    except Exception:
        await engine.dispose()
        raise
    _engine = engine
    _sessions = async_sessionmaker(engine, expire_on_commit=False)


async def stop() -> None:
    global _engine, _sessions, _url
    engine, _engine, _sessions, _url = _engine, None, None, None
    if engine is not None:
        await engine.dispose()


async def _retry_start() -> None:
    """База не поднялась на старте: пробуем снова по запросу, не чаще раза в
    RETRY_EVERY секунд. Задачи, оставшиеся в AWAITING с прошлого запуска, в этом
    случае закроет не старт, а правило просрочки при первом чтении."""
    global _retrying
    if _url is None or _retrying or time.monotonic() - _last_attempt < RETRY_EVERY:
        return
    _retrying = True
    try:
        await start(_url, timeout=RETRY_TIMEOUT)
        print("✅ RB mocks database is back")
    except Exception as exc:  # noqa: BLE001
        print(f"⚠️ RB mocks database still unavailable: {type(exc).__name__}: {exc}")
    finally:
        _retrying = False


def is_started() -> bool:
    return _sessions is not None


@asynccontextmanager
async def session() -> AsyncIterator[AsyncSession]:
    """Сессия базы. Недоступность базы (в том числе база, не поднятая на старте)
    превращается в DbUnavailable; IntegrityError проходит как есть."""
    if _sessions is None:
        await _retry_start()
    if _sessions is None:
        raise DbUnavailable("database is not initialised")
    try:
        async with _sessions() as db_session:
            yield db_session
    except IntegrityError:
        raise
    except DBAPIError as exc:
        # Потеря связи приходит и как OperationalError, и как голый DBAPIError
        # с connection_invalidated (asyncpg после рестарта Postgres).
        if isinstance(exc, (OperationalError, InterfaceError)) or exc.connection_invalidated:
            raise DbUnavailable(f"{type(exc).__name__}: {exc}") from exc
        raise
    except OSError as exc:
        raise DbUnavailable(f"{type(exc).__name__}: {exc}") from exc
