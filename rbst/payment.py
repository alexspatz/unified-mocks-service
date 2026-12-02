"""RB Payment: мок платёжного шлюза EdgePaymentController по spec v8.

Что здесь: валидация запроса, исходы «терминала», тело ответа 200 (§7.4),
тело 202, тело 422 и тело вебхука. Сам порядок шагов POST и GET в core.py.
"""
from __future__ import annotations

import json
import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field, ValidationError

from mocks import generate_field_90_raw, generate_receipt_text

from rbst.core import Outcome, Result, TaskEngine, TaskKey, ValidationFailed
from rbst.settings import MAX_ID, MAX_PAYMENT_SUM, MIN_PAYMENT_SUM, PAYMENT, TERMINAL_ID, settings
from rbst.tables import AWAITING, RbPaymentTask

# status → state (EdgePaymentController app/tasks/classification.py, spec v8 §4).
STATE_OF = {
    "AWAITING": "PENDING",
    "SUCCESS": "SUCCESS",
    "DECLINED": "FAILED",
    "ERROR": "FAILED",
    "UNKNOWN": "UNKNOWN",
}

# Колонки ответа терминала: правило просрочки обнуляет их все (repository.finalize шлюза).
_TERMINAL_FIELDS = (
    "auth_code", "rrn", "transaction_id", "terminal_transaction_id", "merchant_id",
    "response_code", "response_message", "approved_amount",
)


class _Body(BaseModel):
    """Форма запроса, как DCPaymentRequest шлюза (models/DCPaymentPydanticModel.py)."""
    kiosk_id: str = Field(min_length=1, max_length=50)
    order_id: int = Field(ge=1, le=MAX_ID)
    sum: int = Field(ge=1)


@dataclass
class PaymentRequest:
    kiosk_id: str
    order_id: int
    sum: int

    @property
    def key(self) -> TaskKey:
        return payment_key(self.kiosk_id, self.order_id)


def payment_key(kiosk_id: str, order_id: int) -> TaskKey:
    return TaskKey(f"{kiosk_id}:payment:{order_id}", {"kiosk_id": kiosk_id, "order_id": order_id})


def schema_errors(exc: ValidationError, *prefix: str) -> list:
    """Ошибки схемы в том виде, в каком их отдаёт платёжный шлюз: список Pydantic
    в detail (main.py шлюза: content={"code": "VALIDATION_ERROR", "detail": exc.errors()})."""
    errors = jsonable_encoder(exc.errors(include_url=False))
    for error in errors:
        error["loc"] = [*prefix, *error.get("loc", [])]
    return errors


def parse_request(body: Any) -> PaymentRequest:
    """400 на ошибку формы и бизнес-правил (spec v8 §7.1).

    Ошибки схемы: detail списком. Бизнес-правила: detail строкой, тексты как у шлюза
    (logic/PaymentValidators.py). Список киосков мок не ведёт; если задан
    RB_KIOSK_IDS, неизвестный киоск даёт 400, как terminal_mapping у шлюза."""
    try:
        parsed = _Body.model_validate(body)
    except ValidationError as exc:
        raise ValidationFailed(schema_errors(exc, "body")) from exc

    kiosk_id = parsed.kiosk_id.strip()
    if not kiosk_id:
        raise ValidationFailed("KIOSK ID cannot be empty")
    if not kiosk_id.replace("_", "").replace("-", "").isalnum():
        raise ValidationFailed("KIOSK ID must contain only alphanumeric characters, underscores, and hyphens")
    if parsed.sum < MIN_PAYMENT_SUM:
        raise ValidationFailed(
            f"Payment amount must be at least {MIN_PAYMENT_SUM / 100:.2f} RUB ({MIN_PAYMENT_SUM} kopecks)")
    if parsed.sum > MAX_PAYMENT_SUM:
        raise ValidationFailed(
            f"Payment amount cannot exceed {MAX_PAYMENT_SUM / 100:.2f} RUB ({MAX_PAYMENT_SUM} kopecks)")
    if settings.kiosk_ids and kiosk_id not in settings.kiosk_ids:
        raise ValidationFailed(f"KIOSK ID '{kiosk_id}' not found in terminal mapping")
    return PaymentRequest(kiosk_id=kiosk_id, order_id=parsed.order_id, sum=parsed.sum)


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


class PaymentFlavor:
    service = PAYMENT
    label = "RB Payment"
    model = RbPaymentTask
    pk_name = "payment_id"

    def wait_max(self) -> float:
        return settings.payment_wait_max

    def pending_max(self) -> float:
        return settings.payment_pending_max

    def created_at(self, row: RbPaymentTask) -> datetime:
        return row.payment_date

    def key_text(self, row: RbPaymentTask) -> str:
        return f"{row.kiosk_id}:payment:{row.order_id}"

    def state(self, row: RbPaymentTask) -> str:
        return STATE_OF[row.status]

    def describe(self, request: PaymentRequest) -> dict:
        return {"kiosk_id": request.kiosk_id, "order_id": request.order_id, "sum": request.sum}

    def auto_variant(self, request: PaymentRequest, outcome: Outcome) -> Outcome:
        return outcome

    async def before_create(self, engine: TaskEngine, request: PaymentRequest) -> Optional[Result]:
        return None

    def new_row(self, request: PaymentRequest, now: datetime) -> RbPaymentTask:
        return RbPaymentTask(
            kiosk_id=request.kiosk_id,
            order_id=request.order_id,
            # Формат шлюза: order_id и локальное время хоста без пояса
            # (sa_protocol/dual_connector_request_helper.py).
            session_id=f"{request.order_id}-{datetime.now().strftime('%Y%m%d%H%M%S')}",
            status=AWAITING,
            amount=request.sum,
            currency_code="643",
            # У шлюза terminal_id пишется при создании из terminal_mapping и заполнен
            # в любом состоянии, включая PENDING и UNKNOWN.
            terminal_id=TERMINAL_ID,
            payment_date=now,
            # Отметка «пытались отправить». Мок ставит её сразу, поэтому просрочка
            # всегда даёт UNKNOWN, а не FAILED (spec v8 §9.5).
            send_attempted_at=now + timedelta(seconds=0.3),
        )

    def mismatch(self, row: RbPaymentTask, request: PaymentRequest) -> bool:
        return row.amount != request.sum

    def mismatch_body(self, row: RbPaymentTask) -> dict:
        return {
            "code": "REQUEST_MISMATCH",
            "message": f"sum differs from existing task: existing {row.amount}",
            "existing": {"state": self.state(row), "order_id": row.order_id, "amount": row.amount},
        }

    def outcome_values(self, row: RbPaymentTask, outcome: Outcome, now: datetime) -> Dict[str, Any]:
        if outcome in (Outcome.SUCCESS, Outcome.NO_PAPER):
            auth_code = f"{random.randint(0, 999999):06d}"
            rrn = f"{random.randint(0, 999999999999):012d}"
            return {
                "status": "SUCCESS",
                "auth_code": auth_code,
                "rrn": rrn,
                "transaction_id": "0",
                "terminal_transaction_id": "0",
                "merchant_id": "11111111",
                "response_code": "00",
                "response_message": "ОДОБРЕНО",
                "approved_amount": row.amount,
                "field_90_raw": generate_field_90_raw(row.amount, "00", "ОДОБРЕНО", auth_code, rrn),
                "customer_receipt": generate_receipt_text(),
                "merchant_receipt": generate_receipt_text(),
                "completed_at": now,
            }
        if outcome is Outcome.FAILURE:
            # Отказ терминала: status DECLINED, error_code null, код и текст из полей 15 и 19.
            message = "ОПЕРАЦИЯ ПРЕРВАНА^TERMINATED.JPG~"
            return {
                "status": "DECLINED",
                "transaction_id": "0",
                "terminal_transaction_id": "0",
                "merchant_id": "0",
                "response_code": "ER3",
                "response_message": message,
                "field_90_raw": generate_field_90_raw(row.amount, "ER3", message),
                "completed_at": now,
            }
        # UNKNOWN: ответа терминала нет (providers/inpas/classification.py, asyncio.TimeoutError).
        return {
            "status": "UNKNOWN",
            "error_code": "DC_NO_RESPONSE",
            "error_message": "истёк purchase_http_timeout, ответа нет",
            "completed_at": now,
        }

    def expiry_values(self, row: RbPaymentTask, code: str, now: datetime) -> Dict[str, Any]:
        values: Dict[str, Any] = {name: None for name in _TERMINAL_FIELDS}
        values.update(
            status="UNKNOWN",
            error_code=code,
            error_message="отправка в DualConnector начата, результата нет",
            completed_at=now,
        )
        return values

    def response(self, row: RbPaymentTask) -> dict:
        """Тело 200 по §7.4, поля в порядке DCPaymentResponse шлюза. Для UNKNOWN
        слипы и field_90_raw не отдаются (app/tasks/responses.py)."""
        hide = row.status == "UNKNOWN"
        customer = None if hide else row.customer_receipt
        merchant = None if hide else row.merchant_receipt
        return {
            "payment_id": row.payment_id,
            "order_id": row.order_id,
            "session_id": row.session_id,
            "status": row.status,
            "state": self.state(row),
            "error_code": row.error_code,
            "error_message": row.error_message,
            "auth_code": row.auth_code,
            "rrn": row.rrn,
            "transaction_id": row.transaction_id,
            "terminal_transaction_id": row.terminal_transaction_id,
            "terminal_id": row.terminal_id,
            "merchant_id": row.merchant_id,
            "response_code": row.response_code,
            "response_message": row.response_message,
            "amount": row.amount,
            "approved_amount": row.approved_amount,
            "currency_code": row.currency_code,
            "payment_date": _iso(row.payment_date),
            "send_attempted_at": _iso(row.send_attempted_at),
            "completed_at": _iso(row.completed_at),
            "receipt_available": bool(customer or merchant),
            "field_90_raw": None if hide else row.field_90_raw,
            "customer_receipt": customer,
            "merchant_receipt": merchant,
        }

    def pending(self, row: RbPaymentTask) -> dict:
        return {
            "state": "PENDING",
            "kiosk_id": row.kiosk_id,
            "operation": "payment",
            "order_id": row.order_id,
            "created_at": _iso(row.payment_date),
        }

    def log_view(self, body: dict) -> dict:
        """Для ленты: без слипов и field_90_raw, как журнал сервера киоска."""
        return {k: v for k, v in body.items() if k not in ("customer_receipt", "merchant_receipt", "field_90_raw")}

    def webhook_bytes(self, row: RbPaymentTask) -> bytes:
        body = {
            "service": "payment",
            "operation": "payment",
            "kiosk_id": row.kiosk_id,
            "order_id": row.order_id,
            "state": self.state(row),
            "finished_at": _iso(row.completed_at),
            "result": self.response(row),
        }
        return json.dumps(body, ensure_ascii=False).encode()


flavor = PaymentFlavor()
engine = TaskEngine(flavor)
