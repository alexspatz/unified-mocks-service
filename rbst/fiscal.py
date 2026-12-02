"""RB Fiscal: мок фискального шлюза EdgeFiscalController по spec v1.

Три операции под одним сервисом rb_fiscal: sell и sellReturn (таблица
rb_fiscal_tasks) и print (таблица rb_print_tasks). Здесь валидация запроса,
отпечаток payload для сверки повтора, исходы «кассы», тела ответов и вебхука.
Порядок шагов POST и GET в core.py.
"""
from __future__ import annotations

import hashlib
import json
import math
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from rbst.core import Kind, Outcome, Result, TaskEngine, TaskKey, ValidationFailed
from rbst.settings import FISCAL, MAX_ID, PRINT_DOCUMENT_KINDS, settings
from rbst.tables import AWAITING, RbFiscalTask, RbPrintTask

OPERATIONS = ("sell", "sellReturn", "print")
FISCAL_OPERATIONS = ("sell", "sellReturn")

# status → state (spec v1 §4).
STATE_OF = {"AWAITING": "PENDING", "DONE": "SUCCESS", "DECLINED": "FAILED", "UNKNOWN": "UNKNOWN"}

_MSK = timezone(timedelta(hours=3))


# --- форма запроса ------------------------------------------------------------
# Оболочка и верхний уровень payload, как в api/task_schemas.py шлюза. Позиции чека
# и элементы печати принимаются как есть: полную схему АТОЛ мок не повторяет.

class _TaxationType(str, Enum):
    osn = "osn"
    usnIncome = "usnIncome"
    usnIncomeOutcome = "usnIncomeOutcome"
    esn = "esn"
    patent = "patent"


class _PaymentType(str, Enum):
    cash = "cash"
    electronically = "electronically"
    prepaid = "prepaid"
    credit = "credit"
    other = "other"


class _Payment(BaseModel):
    model_config = ConfigDict(extra="allow")
    type: _PaymentType
    sum: float = Field(ge=0, allow_inf_nan=False)


class _ReceiptPayload(BaseModel):
    model_config = ConfigDict(extra="allow")
    taxationType: _TaxationType
    orderNumber: str
    items: List[Dict[str, Any]] = Field(min_length=1)
    payments: List[_Payment] = Field(min_length=1)


class _FiscalBody(BaseModel):
    kiosk_id: str = Field(max_length=50)
    order_id: int = Field(le=MAX_ID)
    payload: _ReceiptPayload


class _PrintPayload(BaseModel):
    model_config = ConfigDict(extra="allow")
    orderNumber: str
    items: List[Dict[str, Any]] = Field(min_length=1)
    printFooter: bool = True


class _PrintBody(BaseModel):
    kiosk_id: str = Field(max_length=50)
    document_kind: str
    object_id: int = Field(le=MAX_ID)
    order_id: Optional[int] = Field(None, le=MAX_ID)
    payload: _PrintPayload


def error_text(exc: ValidationError, *prefix: str) -> List[str]:
    """Ошибки схемы строкой, как их собирает фискальный шлюз (main.py шлюза):
    «loc: msg», элементы через «; », из loc выброшен body."""
    parts = []
    for error in exc.errors(include_url=False):
        loc = ".".join(str(item) for item in (*prefix, *error.get("loc", ())))
        parts.append(f"{loc}: {error.get('msg')}" if loc else str(error.get("msg")))
    return parts


def payload_hash(fingerprint: dict) -> str:
    """Контрольная сумма отпечатка payload, формула шлюза (app/tasks/service.py)."""
    canonical = json.dumps(fingerprint, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass
class ReceiptRequest:
    operation: str
    kiosk_id: str
    order_id: int
    total: float
    digest: str

    @property
    def key(self) -> TaskKey:
        return receipt_key(self.operation, self.kiosk_id, self.order_id)


@dataclass
class PrintRequest:
    kiosk_id: str
    document_kind: str
    object_id: int
    order_id: Optional[int]
    digest: str
    operation: str = "print"

    @property
    def key(self) -> TaskKey:
        return print_key(self.kiosk_id, self.document_kind, self.object_id)


def receipt_key(operation: str, kiosk_id: str, order_id: int) -> TaskKey:
    return TaskKey(f"{kiosk_id}:{operation}:{order_id}",
                   {"kiosk_id": kiosk_id, "operation": operation, "order_id": order_id})


def print_key(kiosk_id: str, document_kind: str, object_id: int) -> TaskKey:
    return TaskKey(f"{kiosk_id}:print:{document_kind}:{object_id}",
                   {"kiosk_id": kiosk_id, "document_kind": document_kind, "object_id": object_id})


def _check_kiosk(kiosk_id: str) -> None:
    if not kiosk_id:
        raise ValidationFailed("kiosk_id обязателен")
    if "\x00" in kiosk_id:
        raise ValidationFailed("kiosk_id содержит недопустимый символ")
    if settings.kiosk_ids and kiosk_id not in settings.kiosk_ids:
        raise ValidationFailed(f"kiosk_id {kiosk_id!r} неизвестен шлюзу (список kiosks в конфигурации)")


def _check_order_number(order_number: str, expected: int) -> None:
    if not order_number:
        raise ValidationFailed("payload: номер заказа обязателен (печатается на документе, §2 п.6)")
    if str(order_number) != str(expected):
        raise ValidationFailed(f"payload: номер заказа {order_number!r} не равен {expected}")


def parse_receipt(operation: str, raw: Any, parsed: _FiscalBody) -> ReceiptRequest:
    """Проверки сервиса после схемы, тексты как у шлюза (app/tasks/service.py).

    Отпечаток для сверки повтора: суммы оплат по порядку и состав items
    (spec v1 §3). taxationType, orderNumber и прочее в сверку не входят. Позиции
    берутся как пришли, без подстановки умолчаний схемы АТОЛ, поэтому сам хэш
    не совпадает с хэшем реального шлюза для того же payload."""
    _check_kiosk(parsed.kiosk_id)
    payload = raw["payload"]
    if "type" in payload:
        raise ValidationFailed("payload: поле type не передаётся: тип документа задаёт operation (§7.1)")
    _check_order_number(parsed.payload.orderNumber, parsed.order_id)
    sums = [round(payment.sum, 2) for payment in parsed.payload.payments]
    total = round(sum(sums), 2)
    if not math.isfinite(total):
        raise ValidationFailed("payload: сумма чека вне допустимого диапазона")
    return ReceiptRequest(
        operation=operation,
        kiosk_id=parsed.kiosk_id,
        order_id=parsed.order_id,
        total=total,
        digest=payload_hash({"payments": sums, "items": payload["items"]}),
    )


def parse_print(raw: Any, parsed: _PrintBody) -> PrintRequest:
    _check_kiosk(parsed.kiosk_id)
    if parsed.document_kind not in PRINT_DOCUMENT_KINDS:
        raise ValidationFailed(f"document_kind должен быть одним из {list(PRINT_DOCUMENT_KINDS)}")
    # Как в шлюзе: номер заказа сверяется с order_id, а без него с object_id.
    expected = parsed.order_id if parsed.order_id is not None else parsed.object_id
    _check_order_number(parsed.payload.orderNumber, expected)
    return PrintRequest(
        kiosk_id=parsed.kiosk_id,
        document_kind=parsed.document_kind,
        object_id=parsed.object_id,
        order_id=parsed.order_id,
        digest=payload_hash({"items": raw["payload"]["items"]}),
    )


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


# --- общее для чека и печати --------------------------------------------------

class _FiscalFlavor:
    service = FISCAL
    label = "RB Fiscal"
    pk_name = "task_id"
    is_print = False

    def wait_max(self) -> float:
        return settings.fiscal_wait_max

    def pending_max(self) -> float:
        return settings.fiscal_pending_max

    def created_at(self, row: Any) -> datetime:
        return row.created_at

    def state(self, row: Any) -> str:
        return STATE_OF[row.status]

    def mismatch(self, row: Any, request: Any) -> bool:
        return row.payload_hash != request.digest

    def mismatch_body(self, row: Any) -> dict:
        return {
            "code": "REQUEST_MISMATCH",
            "message": "payload differs from existing task with the same key",
            "existing": {
                "state": self.state(row),
                "order_id": row.order_id,
                "document_kind": row.document_kind if self.is_print else None,
                "object_id": row.object_id if self.is_print else None,
                "payload_hash": row.payload_hash,
            },
        }

    def expiry_values(self, row: Any, code: str, now: datetime) -> Dict[str, Any]:
        # Отметка стоит всегда, поэтому просрочка даёт UNKNOWN (spec v1 §9.5).
        # Сверки по журналу, которую шлюз делает для чеков перед UNKNOWN, в моке нет.
        return {
            "status": "UNKNOWN",
            "error_code": code,
            "error_message": "обращение к устройству начато, результата нет",
            "resolved_by": "expiry",
            "completed_at": now,
        }

    def response(self, row: Any) -> dict:
        """Тело 200 по §7.4, ключи в порядке app/tasks/responses.py шлюза.
        document_kind и object_id есть только у print."""
        done = row.status == "DONE"
        body = {
            "task_id": row.task_id,
            "kiosk_id": row.kiosk_id,
            "operation": row.operation,
            "order_id": row.order_id,
            "status": row.status,
            "state": self.state(row),
            "error_code": row.error_code,
            "error_message": row.error_message,
            "device_error_code": row.device_error_code,
            "device_error_message": row.device_error_message,
            "created_at": _iso(row.created_at),
            "send_attempted_at": _iso(row.send_attempted_at),
            "completed_at": _iso(row.completed_at),
            "resolved_by": row.resolved_by,
            "print_fact_reported": True,
            "document_printed": row.document_printed if (done and not self.is_print) else None,
            "fiscal_params": row.fiscal_params if (done and not self.is_print) else None,
        }
        if self.is_print:
            body["document_kind"] = row.document_kind
            body["object_id"] = row.object_id
        return body

    def pending(self, row: Any) -> dict:
        body = {
            "state": "PENDING",
            "kiosk_id": row.kiosk_id,
            "operation": row.operation,
            "order_id": row.order_id,
            "created_at": _iso(row.created_at),
        }
        if self.is_print:
            body["document_kind"] = row.document_kind
            body["object_id"] = row.object_id
        return body

    def log_view(self, body: dict) -> dict:
        return body

    def webhook_bytes(self, row: Any) -> bytes:
        body = {
            "service": "fiscal",
            "operation": row.operation,
            "kiosk_id": row.kiosk_id,
            "order_id": row.order_id,
            "document_kind": row.document_kind if self.is_print else None,
            "object_id": row.object_id if self.is_print else None,
            "state": self.state(row),
            "finished_at": _iso(row.completed_at),
            "result": self.response(row),
        }
        return json.dumps(body, ensure_ascii=False, default=str).encode()

    def _unknown(self, code: str, message: str, now: datetime) -> Dict[str, Any]:
        return {"status": "UNKNOWN", "error_code": code, "error_message": message,
                "resolved_by": None, "completed_at": now}

    def _declined(self, device_code: str, device_message: str, now: datetime) -> Dict[str, Any]:
        return {
            "status": "DECLINED",
            "error_code": "DEVICE_DECLINED",
            "error_message": f"устройство отказало: [{device_code}] {device_message}",
            "device_error_code": device_code,
            "device_error_message": device_message,
            "resolved_by": "device",
            "completed_at": now,
        }


# --- sell и sellReturn ----------------------------------------------------------

class ReceiptFlavor(_FiscalFlavor):
    model = RbFiscalTask

    def key_text(self, row: RbFiscalTask) -> str:
        return f"{row.kiosk_id}:{row.operation}:{row.order_id}"

    def describe(self, request: ReceiptRequest) -> dict:
        return {"kiosk_id": request.kiosk_id, "operation": request.operation,
                "order_id": request.order_id, "total": request.total}

    def auto_variant(self, request: ReceiptRequest, outcome: Outcome) -> Outcome:
        """/rb_paper off: автоматический успех чека становится успехом без бумаги."""
        if outcome is Outcome.SUCCESS and not settings.fiscal_paper:
            return Outcome.NO_PAPER
        return outcome

    async def before_create(self, engine: TaskEngine, request: ReceiptRequest) -> Optional[Result]:
        """sellReturn создаётся только при задаче sell того же заказа в SUCCESS, иначе
        409 NO_SALE (spec v1 §3). Как в шлюзе, правило просрочки к sell здесь не
        применяется: зависшая sell в AWAITING тоже даёт 409."""
        if request.operation != "sellReturn":
            return None
        sale = await engine.find(receipt_key("sell", request.kiosk_id, request.order_id))
        if sale is not None and sale.status == "DONE":
            return None
        return Result(Kind.NO_SALE, message=f"нет успешной задачи sell для заказа {request.order_id}")

    def new_row(self, request: ReceiptRequest, now: datetime) -> RbFiscalTask:
        return RbFiscalTask(
            kiosk_id=request.kiosk_id,
            operation=request.operation,
            order_id=request.order_id,
            total=request.total,
            payload_hash=request.digest,
            status=AWAITING,
            created_at=now,
            send_attempted_at=now + timedelta(seconds=0.3),
        )

    def outcome_values(self, row: RbFiscalTask, outcome: Outcome, now: datetime) -> Dict[str, Any]:
        if outcome in (Outcome.SUCCESS, Outcome.NO_PAPER):
            return {
                "status": "DONE",
                "resolved_by": "device",
                # false: документ записан в журнал кассы, бумага не вышла (spec v1 §7.4).
                "document_printed": outcome is Outcome.SUCCESS,
                "fiscal_params": {
                    "total": row.total,
                    "fnNumber": "9999078902005431",
                    "registrationNumber": "0000000001012345",
                    "fiscalDocumentNumber": 1000 + row.task_id,
                    "fiscalReceiptNumber": row.task_id,
                    "fiscalDocumentSign": f"{random.randint(1000000000, 9999999999)}",
                    "fiscalDocumentDateTime": now.astimezone(_MSK).replace(microsecond=0).isoformat(),
                    "shiftNumber": 1,
                    "fnsUrl": "https://ofd.example/check",
                },
                "completed_at": now,
            }
        if outcome is Outcome.FAILURE:
            return self._declined("79", "Операция запрещена при закрытой смене", now)
        return self._unknown("DEVICE_TIMEOUT_LOG_UNREADABLE",
                             "нет ответа на закрытии, журнал не прочитан: mock: журнал недоступен", now)


# --- print -----------------------------------------------------------------------

class PrintFlavor(_FiscalFlavor):
    model = RbPrintTask
    is_print = True

    def key_text(self, row: RbPrintTask) -> str:
        return f"{row.kiosk_id}:print:{row.document_kind}:{row.object_id}"

    def describe(self, request: PrintRequest) -> dict:
        return {"kiosk_id": request.kiosk_id, "operation": "print", "document_kind": request.document_kind,
                "object_id": request.object_id, "order_id": request.order_id}

    def auto_variant(self, request: PrintRequest, outcome: Outcome) -> Outcome:
        return outcome

    async def before_create(self, engine: TaskEngine, request: PrintRequest) -> Optional[Result]:
        return None

    def new_row(self, request: PrintRequest, now: datetime) -> RbPrintTask:
        return RbPrintTask(
            kiosk_id=request.kiosk_id,
            document_kind=request.document_kind,
            object_id=request.object_id,
            order_id=request.order_id,
            payload_hash=request.digest,
            status=AWAITING,
            created_at=now,
            send_attempted_at=now + timedelta(seconds=0.3),
        )

    def outcome_values(self, row: RbPrintTask, outcome: Outcome, now: datetime) -> Dict[str, Any]:
        if outcome in (Outcome.SUCCESS, Outcome.NO_PAPER):
            return {"status": "DONE", "resolved_by": "device", "completed_at": now}
        if outcome is Outcome.FAILURE:
            return self._declined("45", "Нет бумаги", now)
        return self._unknown("PRINT_LOST",
                             "печать начата, подтверждения нет: mock: обрыв после начала печати", now)


receipt_flavor = ReceiptFlavor()
print_flavor = PrintFlavor()
receipt_engine = TaskEngine(receipt_flavor)
print_engine = TaskEngine(print_flavor)
