"""Ядро модели задач RB-моков: то, что у платёжного и фискального шлюза одинаково.

Порядок шагов POST и GET повторяет реальные шлюзы (EdgePaymentController и
EdgeFiscalController, app/tasks/service.py; spec v8 §7.1-7.2):

POST: чтение по ключу с правилом просрочки → нет строки: создание → сверка
повтора (422) → терминальна: 200 → ожидание Event не дольше wait → чтение →
200 или 202.
GET: чтение с правилом просрочки → 404 / 200 → ожидание Event → чтение.

Чем мок отличается внутри: «устройство» это корутина, которая спит delay_seconds
и пишет исход, выбранный режимом сервиса. Замка устройства, сверки по журналу и
дедлайна исполнителя нет.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from enum import Enum
from typing import Any, Dict, Optional, Set, Tuple

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from models import ServiceConfig, ServiceMode
from storage import storage

from rbst import db, feed, webhook
from rbst.db import DbUnavailable, utcnow
from rbst.settings import settings
from rbst.tables import AWAITING

EXPIRED_ON_READ = "EXPIRED_ON_READ"
SERVICE_RESTART = "SERVICE_RESTART"


class Outcome(str, Enum):
    """Исход «устройства». Шире, чем ResponseStatus старых моков."""
    SUCCESS = "SUCCESS"
    NO_PAPER = "NO_PAPER"        # фискальный SUCCESS с document_printed: false
    FAILURE = "FAILURE"
    UNKNOWN = "UNKNOWN"
    UNAVAILABLE = "UNAVAILABLE"  # 503, задача не создаётся (только MANUAL)


class Kind(str, Enum):
    DONE = "done"                # 200
    PENDING = "pending"          # 202
    NOT_FOUND = "not_found"      # 404
    MISMATCH = "mismatch"        # 422
    NO_SALE = "no_sale"          # 409
    UNAVAILABLE = "unavailable"  # 503


@dataclass
class Result:
    kind: Kind
    row: Any = None
    message: Optional[str] = None


class ValidationFailed(Exception):
    """400 VALIDATION_ERROR. detail уходит в тело как есть: строка или список."""

    def __init__(self, detail: Any):
        super().__init__(str(detail))
        self.detail = detail


@dataclass
class TaskKey:
    text: str                    # он же основа X-Edge-Event
    filters: Dict[str, Any] = field(default_factory=dict)


# --- фоновые корутины -------------------------------------------------------

# asyncio держит на задачи только слабые ссылки: без этого набора корутину
# «устройства» или вебхука может собрать сборщик мусора до завершения.
_background: Set[asyncio.Task] = set()


def spawn(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


async def cancel_background() -> None:
    tasks = list(_background)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _background.clear()


# --- ожидание результата -----------------------------------------------------

class Events:
    """Event на ключ задачи: POST и GET ждут его, а не опрашивают базу."""

    def __init__(self) -> None:
        self._events: Dict[str, asyncio.Event] = {}

    def get(self, key: str) -> asyncio.Event:
        return self._events.setdefault(key, asyncio.Event())

    def set_done(self, key: str) -> None:
        event = self._events.get(key)
        if event is None:
            return
        event.set()
        asyncio.get_running_loop().call_later(60, self._events.pop, key, None)

    def clear(self) -> None:
        self._events.clear()


# --- режимы -----------------------------------------------------------------

def auto_outcome(service: str, config: ServiceConfig) -> Outcome:
    """Исход в автоматических режимах. Правила те же, что в determine_response
    старых моков: AUTO_SUCCESS, AUTO_FAILURE, SEQUENCE (нет очереди: отказ)."""
    if config.mode == ServiceMode.AUTO_FAILURE:
        return Outcome.FAILURE
    if config.mode == ServiceMode.SEQUENCE:
        return Outcome.SUCCESS if storage.get_next_sequence_response(service) == "SUCCESS" else Outcome.FAILURE
    return Outcome.SUCCESS


def default_outcome(config: ServiceConfig) -> Outcome:
    return Outcome.SUCCESS if config.default_response in ("SUCCESS", "OK") else Outcome.FAILURE


# Открытые решения MANUAL по идентификатору из callback_data кнопки.
decisions: Dict[str, "ManualDecision"] = {}


class ManualDecision:
    """Решение оператора по одному POST в режиме MANUAL.

    Создание задачи откладывается до нажатия кнопки, чтобы кнопка «503» могла
    значить «задача не создана». Пока решения нет, POST держит соединение в
    пределах wait. Если wait истёк раньше кнопки, задача всё-таки создаётся в
    AWAITING и ждёт кнопку дальше; после этого «503» уже невозможен, нажатие
    отклоняется с пометкой, остальные кнопки работают. Нет нажатия за
    timeout_seconds: берётся default_response сервиса.
    """

    def __init__(self, engine: "TaskEngine", request: Any, allow_503: bool):
        self.id = uuid.uuid4().hex[:16]
        self.engine = engine
        self.request = request
        self.allow_503 = allow_503
        self.future: asyncio.Future = asyncio.get_running_loop().create_future()
        self.created = False
        self.row: Any = None
        self.inserted = False
        self.pressed = False
        self._lock = asyncio.Lock()

    def press(self, outcome: Outcome) -> Optional[str]:
        """Принять нажатие. Возвращает текст отказа или None."""
        if self.future.done():
            return "already decided"
        if outcome is Outcome.UNAVAILABLE and (self.created or not self.allow_503):
            return "503 is not available: the task is already created"
        self.pressed = True
        self.future.set_result(outcome)
        return None

    async def closed_state(self) -> Optional[str]:
        """Состояние задачи, если она уже терминальна: её закрыла просрочка или её
        создал и завершил другой запрос после смены режима. Кнопка тогда опоздала."""
        row = await self.engine.find(self.request.key)
        if row is None or row.status == AWAITING:
            return None
        return self.engine.flavor.state(row)

    async def ensure_created(self) -> Any:
        """Создать задачу ровно один раз. None: оператор выбрал 503 до создания."""
        async with self._lock:
            if self.row is not None:
                return self.row
            if self.future.done() and self.future.result() is Outcome.UNAVAILABLE:
                return None
            self.created = True
            self.row, self.inserted = await self.engine.insert(self.request)
            return self.row


# --- задачи -----------------------------------------------------------------

class TaskEngine:
    """Модель задач для одной таблицы. Отличия шлюзов живут во flavor:
    ключ, сверка повтора, исходы, тела ответов (см. payment.py и fiscal.py)."""

    def __init__(self, flavor: Any):
        self.flavor = flavor
        self.events = Events()
        self._manual: Dict[str, ManualDecision] = {}

    @property
    def _pk(self):
        # Колонка первичного ключа. Во flavor лежит только имя: атрибут модели
        # в поле другого класса сработал бы как дескриптор.
        return getattr(self.flavor.model, self.flavor.pk_name)

    def reset(self) -> None:
        self.events.clear()
        for decision in self._manual.values():
            decisions.pop(decision.id, None)
        self._manual.clear()

    # --- чтение ---

    async def find(self, key: TaskKey) -> Any:
        async with db.session() as session:
            found = await session.execute(select(self.flavor.model).filter_by(**key.filters))
            return found.scalar_one_or_none()

    async def read(self, key: TaskKey) -> Any:
        """Чтение с правилом просрочки читателя (spec v8 §9.5): задача в AWAITING
        старше pending_max закрывается до ответа."""
        row = await self.find(key)
        if row is None or row.status != AWAITING:
            return row
        now = utcnow()
        if self.flavor.created_at(row) > now - timedelta(seconds=self.flavor.pending_max()):
            return row
        closed = await self.finalize(row, self.flavor.expiry_values(row, EXPIRED_ON_READ, now))
        return closed if closed is not None else await self.find(key)

    async def recent(self, limit: int) -> list:
        model = self.flavor.model
        async with db.session() as session:
            found = await session.execute(select(model).order_by(self._pk.desc()).limit(limit))
            return list(found.scalars().all())

    # --- запись ---

    async def insert(self, request: Any) -> Tuple[Any, bool]:
        """INSERT AWAITING. Гонка двух одинаковых POST: уникальный индекс, второй
        перечитывает строку (spec v8 §7.1 шаг 4). Возвращает (строка, создана ли нами)."""
        row = self.flavor.new_row(request, utcnow())
        try:
            async with db.session() as session:
                session.add(row)
                await session.commit()
                # Строка уходит из сессии: дочитать все колонки, пока сессия открыта.
                await session.refresh(row)
        except IntegrityError:
            existing = await self.read(request.key)
            if existing is None:
                raise DbUnavailable("IntegrityError без видимой строки задачи")
            return existing, False
        self.events.get(request.key.text)
        feed.emit(self.flavor.service, "CREATED", f"🆕 {self.flavor.label} task created {request.key.text}",
                  request=self.flavor.describe(request), response=self.flavor.pending(row))
        return row, True

    async def finalize(self, row: Any, values: Dict[str, Any]) -> Any:
        """Перевод в терминальное состояние условным UPDATE WHERE status = AWAITING:
        терминальные состояния не меняются никогда, из двух претендентов побеждает один.
        Победитель будит ожидающих и отправляет вебхук. None: задача уже закрыта."""
        model, pk = self.flavor.model, self._pk
        pk_value = getattr(row, self.flavor.pk_name)
        # Отметка отправки стоит на 0.3 с позже создания; при нулевой задержке
        # результат не может оказаться раньше неё.
        if values.get("completed_at") and row.send_attempted_at and values["completed_at"] < row.send_attempted_at:
            values = {**values, "completed_at": row.send_attempted_at}
        async with db.session() as session:
            done = await session.execute(
                update(model).where(pk == pk_value, model.status == AWAITING).values(**values)
            )
            await session.commit()
            if done.rowcount != 1:
                return None
            fresh = await session.get(model, pk_value)
        key = self.flavor.key_text(fresh)
        self.events.set_done(key)
        try:
            body = self.flavor.response(fresh)
            feed.emit(self.flavor.service, body["state"],
                      f"{feed.STATE_EMOJI.get(body['state'], '•')} {self.flavor.label} {body['state']} {key}",
                      request={"key": key}, response=self.flavor.log_view(body))
            webhook.schedule(self.flavor, fresh)
        except Exception as exc:  # noqa: BLE001  ответ на запрос важнее ленты и вебхука
            print(f"❌ RB post-finalize step failed for {key}: {type(exc).__name__}: {exc}")
        return fresh

    async def recover(self) -> int:
        """Старт сервиса: все AWAITING закрываются с SERVICE_RESTART (spec v8 §9.6)."""
        model = self.flavor.model
        async with db.session() as session:
            found = await session.execute(select(model).where(model.status == AWAITING))
            rows = list(found.scalars().all())
        closed = 0
        for row in rows:
            if await self.finalize(row, self.flavor.expiry_values(row, SERVICE_RESTART, utcnow())) is not None:
                closed += 1
        return closed

    # --- «устройство» ---

    async def _device(self, row: Any, outcome: Outcome, delay: float) -> None:
        try:
            if delay and delay > 0:
                await asyncio.sleep(delay)
            await self.finalize(row, self.flavor.outcome_values(row, outcome, utcnow()))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001  фоновая корутина: потерять молча нельзя
            print(f"❌ RB device step lost for {self.flavor.key_text(row)}: {type(exc).__name__}: {exc}")

    async def _manual_driver(self, decision: ManualDecision, timeout: float, fallback: Outcome) -> None:
        key = decision.request.key.text
        try:
            try:
                await asyncio.wait_for(asyncio.shield(decision.future), timeout=timeout)
            except asyncio.TimeoutError:
                if not decision.future.done():
                    decision.future.set_result(fallback)
            row = await decision.ensure_created()
            if row is not None:
                closed = None
                if decision.inserted:
                    closed = await self.finalize(
                        row, self.flavor.outcome_values(row, decision.future.result(), utcnow()))
                if closed is None and decision.pressed:
                    # Задачу уже закрыла просрочка или другой запрос: терминальное
                    # состояние не меняется, нажатие не действует.
                    feed.emit(self.flavor.service, "IGNORED",
                              f"⚠️ {self.flavor.label} manual decision came too late, task {key} is already closed")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            print(f"❌ RB manual decision lost for {key}: {type(exc).__name__}: {exc}")
        finally:
            self._manual.pop(key, None)
            decisions.pop(decision.id, None)

    def _open_manual(self, request: Any, config: ServiceConfig, allow_503: bool) -> ManualDecision:
        from rbst.telegram import notify_manual

        decision = ManualDecision(self, request, allow_503)
        self._manual[request.key.text] = decision
        decisions[decision.id] = decision
        fallback = self.flavor.auto_variant(request, default_outcome(config))
        spawn(self._manual_driver(decision, config.timeout_seconds, fallback))
        spawn(notify_manual(decision, config))
        return decision

    async def _create(self, request: Any, effective_wait: float) -> Any:
        """Создание задачи по режиму сервиса. None: 503 по кнопке, задачи нет."""
        config = storage.get_config(self.flavor.service)
        if config.mode == ServiceMode.MANUAL:
            # Повторный POST того же ключа, пока оператор думает, ждёт то же решение.
            decision = self._manual.get(request.key.text)
            if decision is None:
                decision = self._open_manual(request, config, allow_503=effective_wait > 0)
            if effective_wait > 0 and not decision.future.done():
                await asyncio.wait({decision.future}, timeout=effective_wait)
            return await decision.ensure_created()
        row, inserted = await self.insert(request)
        if inserted:
            # Исход берётся после INSERT: проигравший гонку одинаковых POST не должен
            # расходовать элемент очереди SEQUENCE.
            outcome = self.flavor.auto_variant(request, auto_outcome(self.flavor.service, config))
            spawn(self._device(row, outcome, config.delay_seconds))
        return row

    # --- POST и GET ---

    async def _wait_and_read(self, key: TaskKey, wait: float) -> Result:
        if wait > 0:
            event = self.events.get(key.text)
            try:
                await asyncio.wait_for(event.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass
        row = await self.read(key)
        if row is None:
            return Result(Kind.NOT_FOUND)
        return Result(Kind.PENDING if row.status == AWAITING else Kind.DONE, row)

    async def submit(self, request: Any, wait: Optional[int]) -> Result:
        """POST. wait None: режим совместимости платёжного шлюза (spec v8 §7.1):
        удержание не дольше compat_hold_max, затем 200 с текущим состоянием,
        в том числе status AWAITING, state PENDING."""
        compat = wait is None
        effective = settings.compat_hold_max if compat else min(wait, self.flavor.wait_max())
        started = time.monotonic()

        row = await self.read(request.key)
        if row is None:
            blocked = await self.flavor.before_create(self, request)
            if blocked is not None:
                return blocked
            row = await self._create(request, effective)
            if row is None:
                return Result(Kind.UNAVAILABLE)
        if self.flavor.mismatch(row, request):
            return Result(Kind.MISMATCH, row)
        if row.status != AWAITING:
            return Result(Kind.DONE, row)
        remaining = max(0.0, effective - (time.monotonic() - started))
        result = await self._wait_and_read(request.key, remaining)
        if compat and result.kind is Kind.PENDING:
            return Result(Kind.DONE, result.row)
        return result

    async def get(self, key: TaskKey, wait: int) -> Result:
        row = await self.read(key)
        if row is None:
            return Result(Kind.NOT_FOUND)
        if row.status != AWAITING:
            return Result(Kind.DONE, row)
        return await self._wait_and_read(key, min(max(wait, 0), self.flavor.wait_max()))
