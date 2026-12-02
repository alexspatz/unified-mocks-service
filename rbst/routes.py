"""HTTP-маршруты RB-моков. Префиксы подобраны так, чтобы в kiosk_config.yaml менялся
только адрес, а endpoint оставался как у реальных шлюзов:

  POS_TERMINAL_ADDRESS:  https://<host>/mocks/RBPayment   POS_TERMINAL_ENDPOINT:  /api/v1/dcpayment/payment
  FISCAL_DEVICE_ADDRESS: https://<host>/mocks/RBFiscal    FISCAL_DEVICE_ENDPOINT: /api/v1/tasks

Авторизации нет, как у шлюзов. Тело, query и параметры пути разбираются руками, а не
схемой FastAPI: ошибка формы обязана дать 400 VALIDATION_ERROR (422 занят под
REQUEST_MISMATCH), а глобальный обработчик RequestValidationError изменил бы ответы
старых маршрутов.
"""
from __future__ import annotations

from typing import Any, List, Optional, Tuple

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from storage import storage

from rbst import feed, fiscal, payment
from rbst.core import Kind, Result, TaskEngine, ValidationFailed
from rbst.db import DbUnavailable
from rbst.settings import FISCAL, MAX_ID, PAYMENT

router = APIRouter(prefix="/mocks", tags=["RB gateway mocks (task model)"])


class _Wait(BaseModel):
    wait: Optional[int] = Field(None, ge=0)


class _IntPath(BaseModel):
    value: int = Field(le=MAX_ID)


async def _json(request: Request) -> Any:
    try:
        return await request.json()
    except Exception:  # noqa: BLE001  не JSON: отдаём схеме, она объяснит
        return None


def _wait(request: Request) -> Tuple[Optional[int], Optional[ValidationError]]:
    """Параметр wait: (значение или None, если не передан; ошибка формы)."""
    try:
        return _Wait.model_validate({"wait": request.query_params.get("wait")}).wait, None
    except ValidationError as exc:
        return None, exc


def _bad_request(detail: Any) -> JSONResponse:
    try:
        return JSONResponse(status_code=400, content={"code": "VALIDATION_ERROR", "detail": detail})
    except ValueError:  # сюда же попадает UnicodeError
        # В detail попало эхо запроса, которое не ложится в JSON: NaN, Infinity,
        # одиночный суррогат. Ответ всё равно обязан быть 400, а не 500.
        return JSONResponse(status_code=400, content={
            "code": "VALIDATION_ERROR",
            "detail": "request contains values that cannot be represented in JSON",
        })


def _impossible(*parts: str) -> bool:
    """Строка из пути, с которой задачи быть не может: NUL (Postgres его в тексте не
    принимает) или kiosk_id длиннее колонки. Для GET это просто 404."""
    return any("\x00" in part for part in parts) or len(parts[0]) > 50


def _render(flavor: Any, result: Result, request_view: dict) -> JSONResponse:
    """Result модели задач → HTTP. Тела как у реальных шлюзов (api/DCPayment.py, api/tasks.py)."""
    if result.kind is Kind.NOT_FOUND:
        return JSONResponse(status_code=404, content={"code": "NOT_FOUND"})
    if result.kind is Kind.PENDING:
        return JSONResponse(status_code=202, content=flavor.pending(result.row))
    if result.kind is Kind.NO_SALE:
        body = {"code": "NO_SALE", "message": result.message}
        feed.emit(flavor.service, "NOSALE", f"⚠️ {flavor.label} 409 NO_SALE", request=request_view, response=body)
        return JSONResponse(status_code=409, content=body)
    if result.kind is Kind.MISMATCH:
        body = flavor.mismatch_body(result.row)
        feed.emit(flavor.service, "MISMATCH", f"⚠️ {flavor.label} 422 REQUEST_MISMATCH {flavor.key_text(result.row)}",
                  request=request_view, response=body)
        return JSONResponse(status_code=422, content=body)
    if result.kind is Kind.UNAVAILABLE:
        return _unavailable(flavor.service, flavor.label, request_view, "503 button")
    return JSONResponse(status_code=200, content=flavor.response(result.row))


def _unavailable(service: str, label: str, request_view: dict, reason: str) -> JSONResponse:
    body = {"code": "DB_UNAVAILABLE"}
    feed.emit(service, "UNAVAILABLE", f"🚫 {label} 503 DB_UNAVAILABLE ({reason})", request=request_view, response=body)
    return JSONResponse(status_code=503, content=body)


# --- RB Payment ----------------------------------------------------------------

@router.post("/RBPayment/api/v1/dcpayment/payment")
async def rb_payment_post(request: Request):
    """Создать задачу оплаты или получить существующую (spec v8 §7.1).

    wait=N: держать ответ до N секунд (потолок RB_WAIT_MAX), 200 или 202.
    Без wait: режим совместимости, 200 с текущим состоянием."""
    wait, wait_error = _wait(request)
    if wait_error is not None:
        return _bad_request(payment.schema_errors(wait_error, "query"))
    body = await _json(request)
    try:
        task = payment.parse_request(body)
        result = await payment.engine.submit(task, wait)
    except ValidationFailed as exc:
        return _bad_request(exc.detail)
    except DbUnavailable as exc:
        return _unavailable(PAYMENT, payment.flavor.label, body if isinstance(body, dict) else {}, str(exc))
    return _render(payment.flavor, result, payment.flavor.describe(task))


@router.get("/RBPayment/api/v1/dcpayment/payment/{kiosk_id}/{order_id}")
async def rb_payment_get(kiosk_id: str, order_id: str, request: Request):
    """Опрос задачи оплаты по ключу (spec v8 §7.2). Без wait: 0."""
    wait, wait_error = _wait(request)
    if wait_error is not None:
        return _bad_request(payment.schema_errors(wait_error, "query"))
    try:
        order = _IntPath.model_validate({"value": order_id}).value
    except ValidationError as exc:
        errors = payment.schema_errors(exc, "path")
        for error in errors:
            error["loc"] = ["path", "order_id"]
        return _bad_request(errors)
    view = {"kiosk_id": kiosk_id, "order_id": order}
    if _impossible(kiosk_id):
        return JSONResponse(status_code=404, content={"code": "NOT_FOUND"})
    try:
        result = await payment.engine.get(payment.payment_key(kiosk_id, order), wait or 0)
    except DbUnavailable as exc:
        return _unavailable(PAYMENT, payment.flavor.label, view, str(exc))
    return _render(payment.flavor, result, view)


@router.get("/RBPayment/status")
async def rb_payment_status():
    """Режим сервиса, по образцу /mocks/payment/status."""
    return _status(PAYMENT)


@router.get("/RBPayment/tasks")
async def rb_payment_tasks(limit: int = 20):
    """Последние задачи из базы, новые первыми (отладка)."""
    return await _tasks([payment.engine], limit)


# --- RB Fiscal -----------------------------------------------------------------

def _fiscal_errors(body_error: Optional[ValidationError], wait_error: Optional[ValidationError]) -> List[str]:
    parts = fiscal.error_text(body_error) if body_error is not None else []
    if wait_error is not None:
        parts += fiscal.error_text(wait_error, "query")
    return parts


@router.post("/RBFiscal/api/v1/tasks/{operation}")
async def rb_fiscal_post(operation: str, request: Request):
    """Создать задачу sell, sellReturn или print (spec v1 §7.1). wait обязателен."""
    if operation not in fiscal.OPERATIONS:
        return _bad_request(f"operation должна быть одной из {list(fiscal.OPERATIONS)}, получено {operation!r}")
    is_print = operation == "print"
    flavor = fiscal.print_flavor if is_print else fiscal.receipt_flavor
    engine: TaskEngine = fiscal.print_engine if is_print else fiscal.receipt_engine
    body = await _json(request)

    schema = fiscal._PrintBody if is_print else fiscal._FiscalBody
    parsed, body_error = None, None
    try:
        parsed = schema.model_validate(body)
    except ValidationError as exc:
        body_error = exc
    wait, wait_error = _wait(request)
    parts = _fiscal_errors(body_error, wait_error)
    if parts:
        return _bad_request("; ".join(parts))
    if wait is None:
        return _bad_request("параметр wait обязателен")

    try:
        task = fiscal.parse_print(body, parsed) if is_print else fiscal.parse_receipt(operation, body, parsed)
        result = await engine.submit(task, wait)
    except ValidationFailed as exc:
        return _bad_request(exc.detail)
    except DbUnavailable as exc:
        return _unavailable(FISCAL, flavor.label, {"operation": operation}, str(exc))
    return _render(flavor, result, flavor.describe(task))


async def _fiscal_get(request: Request, engine: TaskEngine, key, view: dict) -> JSONResponse:
    wait, wait_error = _wait(request)
    parts = _fiscal_errors(None, wait_error)
    if parts:
        return _bad_request("; ".join(parts))
    if _impossible(view["kiosk_id"], *[value for value in view.values() if isinstance(value, str)]):
        return JSONResponse(status_code=404, content={"code": "NOT_FOUND"})
    try:
        result = await engine.get(key, wait or 0)
    except DbUnavailable as exc:
        return _unavailable(FISCAL, engine.flavor.label, view, str(exc))
    return _render(engine.flavor, result, view)


def _path_int(name: str, raw: str) -> int:
    try:
        return _IntPath.model_validate({"value": raw}).value
    except ValidationError as exc:
        message = exc.errors(include_url=False)[0].get("msg")
        raise ValidationFailed(f"path.{name}: {message}") from exc


@router.get("/RBFiscal/api/v1/tasks/print/{kiosk_id}/{document_kind}/{object_id}")
async def rb_fiscal_get_print(kiosk_id: str, document_kind: str, object_id: str, request: Request):
    """Опрос задачи печати по ключу печати (spec v1 §7.2)."""
    try:
        obj = _path_int("object_id", object_id)
    except ValidationFailed as exc:
        return _bad_request(exc.detail)
    view = {"kiosk_id": kiosk_id, "operation": "print", "document_kind": document_kind, "object_id": obj}
    return await _fiscal_get(request, fiscal.print_engine, fiscal.print_key(kiosk_id, document_kind, obj), view)


@router.get("/RBFiscal/api/v1/tasks/{operation}/{kiosk_id}/{order_id}")
async def rb_fiscal_get_receipt(operation: str, kiosk_id: str, order_id: str, request: Request):
    """Опрос задачи sell или sellReturn по ключу (spec v1 §7.2)."""
    if operation not in fiscal.FISCAL_OPERATIONS:
        return _bad_request("path.operation: Input should be 'sell' or 'sellReturn'")
    try:
        order = _path_int("order_id", order_id)
    except ValidationFailed as exc:
        return _bad_request(exc.detail)
    view = {"kiosk_id": kiosk_id, "operation": operation, "order_id": order}
    return await _fiscal_get(request, fiscal.receipt_engine, fiscal.receipt_key(operation, kiosk_id, order), view)


@router.get("/RBFiscal/status")
async def rb_fiscal_status():
    """Режим сервиса, по образцу /mocks/fiscal/status."""
    return _status(FISCAL)


@router.get("/RBFiscal/tasks")
async def rb_fiscal_tasks(limit: int = 20):
    """Последние задачи sell, sellReturn и print из базы, новые первыми (отладка)."""
    return await _tasks([fiscal.receipt_engine, fiscal.print_engine], limit)


# --- служебное -------------------------------------------------------------------

def _status(service: str) -> dict:
    config = storage.get_config(service)
    return {
        "service": service,
        "mode": config.mode.value,
        "timeout_seconds": config.timeout_seconds,
        "default_response": config.default_response,
    }


async def _tasks(engines: List[TaskEngine], limit: int):
    limit = max(1, min(limit, 200))
    bodies = []
    try:
        for engine in engines:
            for row in await engine.recent(limit):
                bodies.append((engine.flavor.created_at(row), engine.flavor.response(row)))
    except DbUnavailable:
        return JSONResponse(status_code=503, content={"code": "DB_UNAVAILABLE"})
    bodies.sort(key=lambda item: item[0], reverse=True)
    return {"tasks": [body for _, body in bodies[:limit]]}
