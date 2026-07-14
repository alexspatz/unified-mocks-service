from datetime import datetime, timezone, timedelta
import uuid
import random
import asyncio
from typing import Union
from fastapi import HTTPException
from models import (
    PaymentRequest, PaymentResponse,
    FiscalRequest, FiscalSuccessResponse, FiscalFailureResponse, FiscalReceipt, FiscalReceiptItem,
    KDSRequest, KDSSuccessResponse, KDSFailureResponse,
    ServiceMode, LogEntry, PendingRequest, ResponseStatus,
    NewFiscalParams, NewFiscalError, NewFiscalSuccessResponse, NewFiscalFailureResponse,
    PrinterSuccessResponse, PrinterFailureResponse
)
from storage import storage

# Global reference to bot for sending messages
_bot_app = None

def set_bot_application(app):
    global _bot_app
    _bot_app = app


def generate_session_id(order_id: int) -> str:
    now = datetime.now(timezone.utc)
    timestamp = now.strftime("%Y%m%dT%H%M%SZ")
    return f"{order_id}-{timestamp}"


def generate_field_90_raw(amount: int, response_code: str, response_message: str, auth_code: str = None, rrn: str = None) -> str:
    now = datetime.now(timezone.utc)
    timestamp = now.strftime("%Y%m%d%H%M%S")

    if response_code == "00":  # Success
        return f'''<?xml version="1.0" encoding="UTF-8" standalone="no"?><response><field id="0">{amount}</field><field id="4">643</field><field id="6">{timestamp}</field><field id="13">{auth_code}</field><field id="14">{rrn}</field><field id="15">{response_code}</field><field id="19">{response_message}</field><field id="21">{timestamp}</field><field id="23">0</field><field id="25">1</field><field id="26">0</field><field id="27">00092240</field><field id="28">11111111</field><field id="39">00</field></response>'''
    else:  # Failure
        return f'''<?xml version="1.0" encoding="UTF-8" standalone="no"?><response><field id="0">{amount}</field><field id="4">643</field><field id="6">{timestamp}</field><field id="15">{response_code}</field><field id="19">{response_message}</field><field id="21">{timestamp}</field><field id="23">0</field><field id="25">1</field><field id="26">0</field><field id="27">00092240</field><field id="28">0</field><field id="39">53</field></response>'''


def generate_receipt_text() -> str:
    return """<html><body>
    <div style='font-family: monospace;'>
    ===========================<br>
    ТЕСТОВЫЙ ЧЕК<br>
    ===========================<br>
    Дата: """ + datetime.now(timezone.utc).strftime("%d.%m.%Y %H:%M") + """<br>
    Терминал: 00092240<br>
    ===========================<br>
    ОПЛАТА ОДОБРЕНА<br>
    ===========================<br>
    </div></body></html>"""


async def handle_payment_request(request: PaymentRequest) -> PaymentResponse:
    config = storage.get_config("payment")

    # Apply delay if configured
    if config.delay_seconds > 0:
        await asyncio.sleep(config.delay_seconds)

    # Determine response type based on mode
    response_status = await determine_response("payment", config, request.dict())

    # Check for service unavailable
    if response_status == ResponseStatus.UNAVAILABLE:
        raise HTTPException(status_code=503, detail="Service Unavailable")

    should_succeed = response_status == ResponseStatus.SUCCESS

    payment_id = storage.get_next_payment_id()
    session_id = generate_session_id(request.order_id)
    now = datetime.now(timezone.utc)
    payment_date = now.isoformat()
    completed_at = now.isoformat()

    if should_succeed:
        auth_code = str(random.randint(100000, 999999))
        rrn = f"{random.randint(1, 999999):012d}"
        response = PaymentResponse(
            payment_id=payment_id,
            order_id=request.order_id,
            session_id=session_id,
            status="SUCCESS",
            auth_code=auth_code,
            rrn=rrn,
            transaction_id="0",
            terminal_id="00092240",
            merchant_id="11111111",
            response_code="00",
            response_message="ОДОБРЕНО",
            amount=request.sum,
            currency_code="643",
            payment_date=payment_date,
            completed_at=completed_at,
            receipt_available=True,
            field_90_raw=generate_field_90_raw(request.sum, "00", "ОДОБРЕНО", auth_code, rrn),
            customer_receipt=generate_receipt_text(),
            merchant_receipt=generate_receipt_text()
        )
    else:
        response = PaymentResponse(
            payment_id=payment_id,
            order_id=request.order_id,
            session_id=session_id,
            status="DECLINED",
            auth_code=None,
            rrn=None,
            transaction_id="0",
            terminal_id="00092240",
            merchant_id="0",
            response_code="ER3",
            response_message="ОПЕРАЦИЯ ПРЕРВАНА^TERMINATED.JPG~",
            amount=request.sum,
            currency_code="643",
            payment_date=payment_date,
            completed_at=completed_at,
            receipt_available=False,
            field_90_raw=generate_field_90_raw(request.sum, "ER3", "ОПЕРАЦИЯ ПРЕРВАНА^TERMINATED.JPG~"),
            customer_receipt=None,
            merchant_receipt=None
        )

    # Log the request
    log = LogEntry(
        timestamp=now.isoformat(),
        service="payment",
        request=request.dict(),
        response=response.dict(),
        mode=config.mode.value,
        status=response.status
    )
    storage.add_log(log)

    # Send instant notification
    await send_log_notification(log)

    return response


# ============================================================================
# QR Payment (async, YooKassa-style SBP QR) — see docs/QR_PAYMENT_SPEC.md
# ============================================================================

class QRError(Exception):
    """YooKassa-style error, converted to {type, code, description} in main.py."""
    def __init__(self, status_code: int, code: str, description: str):
        self.status_code = status_code
        self.code = code
        self.description = description
        super().__init__(description)


def qr_response(rec: dict) -> dict:
    """Build the YooKassa-shaped payment object from an internal record."""
    out = {
        "id": rec["id"],
        "status": rec["status"],
        "paid": rec["paid"],
        "amount": rec["amount"],
        "created_at": rec["created_at"],
        "description": rec.get("description"),
        "metadata": rec.get("metadata") or {},
        "test": True,
    }
    if rec["status"] == "pending":
        out["confirmation"] = {"type": "qr", "confirmation_data": rec["confirmation_data"]}
        out["expires_at"] = rec["expires_at"]
    elif rec["status"] == "succeeded":
        out["captured_at"] = rec.get("captured_at")
        out["refundable"] = True
    elif rec["status"] == "canceled":
        out["cancellation_details"] = rec.get("cancellation_details")
        out["refundable"] = False
    return out


def qr_webhook_body(event: str, obj: dict) -> dict:
    """YooKassa-style notification envelope shared by the kiosk webhook and the
    Telegram payload message."""
    return {"event": event, "type": "notification", "object": obj}


async def notify_kiosks(body: dict):
    """Best-effort push of a webhook body to every configured kiosk URL."""
    urls = list(storage.kiosk_callback_urls)
    if not urls:
        return
    try:
        import httpx
    except Exception as e:  # pragma: no cover
        print(f"⚠️ httpx unavailable, cannot push callback: {e}")
        return
    async with httpx.AsyncClient(timeout=3.0) as client:
        for url in urls:
            try:
                await client.post(url, json=body)
                print(f"📤 QR callback {body.get('event')} -> {url}")
            except Exception as e:
                print(f"❌ QR callback to {url} failed: {e}")


def _log_targets():
    """Where the activity/QR feed goes: the log channel if configured, else admin DMs."""
    from telegram_bot import TELEGRAM_ADMIN_IDS
    return [storage.log_chat_id] if storage.log_chat_id else TELEGRAM_ADMIN_IDS


async def send_qr_telegram(title: str, payload: dict):
    """Post the full QR event payload (as-is JSON) to the log channel (config bot),
    ALWAYS — independent of whether a kiosk callback URL is set. Plain text so arbitrary
    JSON never breaks parsing. Falls back to admin DMs if no log channel is set."""
    if not _bot_app:
        return
    targets = _log_targets()
    if not targets:
        return
    import json
    text = f"{title}\n{json.dumps(payload, ensure_ascii=False, indent=2)}"
    for target in targets:
        try:
            await _bot_app.bot.send_message(chat_id=target, text=text)
        except Exception as e:
            print(f"Error sending QR payload to {target}: {e}")


async def resolve_qr_payment(payment_id: str, status: str, reason: str = None):
    """Terminal-transition a pending QR payment, then log + push callbacks.

    No-op if the payment is missing or already terminal (idempotent), which lets the
    manual-timeout task and a Telegram tap race harmlessly.
    """
    rec = storage.qr_payments.get(payment_id)
    if not rec or rec["status"] != "pending":
        return

    now = datetime.now(timezone.utc)
    rec["status"] = status
    if status == "succeeded":
        rec["paid"] = True
        rec["captured_at"] = now.isoformat()
        event, log_status = "payment.succeeded", "SUCCESS"
    else:
        rec["cancellation_details"] = {"party": "yoo_kassa", "reason": reason or "general_decline"}
        event, log_status = "payment.canceled", "FAILURE"

    config = storage.get_config("qr_first_provider")
    body = qr_webhook_body(event, qr_response(rec))
    storage.add_log(LogEntry(
        timestamp=now.isoformat(),
        service="qr_first_provider",
        request={"payment_id": payment_id, "order_id": rec.get("order_id")},
        response=body,
        mode=config.mode.value,
        status=log_status,
    ))
    # Always send the full payload to the bot (zc-edge-connector); then push to kiosk URLs.
    await send_qr_telegram(f"📲 QR {status.upper()} — {event}", body)
    await notify_kiosks(body)


async def _qr_resolve_after_create(payment_id: str):
    """Drive the outcome per configured mode (async, non-blocking on create).

    Two independent QR timers (see spec §4):
    - MANUAL: `qr_confirmation_timeout` — wait for the Telegram decision, else auto-decline.
    - AUTO_*/SEQUENCE: `delay_seconds` (the QR "auto-resolve delay") — stay pending that
      long to simulate the user scanning & paying, then resolve.
    """
    rec = storage.qr_payments.get(payment_id)
    if not rec:
        return
    config = storage.get_config("qr_first_provider")
    mode = config.mode

    if mode == ServiceMode.MANUAL:
        # Wait for a Telegram Approve/Decline; if none arrives in time, auto-decline.
        await asyncio.sleep(storage.qr_confirmation_timeout)
        await resolve_qr_payment(payment_id, "canceled", "expired_on_confirmation")
        return

    # AUTO_SUCCESS / AUTO_FAILURE / SEQUENCE: simulate time-to-pay, then resolve.
    if config.delay_seconds > 0:
        await asyncio.sleep(config.delay_seconds)

    if mode == ServiceMode.AUTO_FAILURE:
        await resolve_qr_payment(payment_id, "canceled", "general_decline")
    elif mode == ServiceMode.SEQUENCE:
        seq = storage.get_next_sequence_response("qr_first_provider")
        if seq == "SUCCESS":
            await resolve_qr_payment(payment_id, "succeeded")
        else:
            await resolve_qr_payment(payment_id, "canceled", "general_decline")
    else:  # AUTO_SUCCESS (and any default)
        await resolve_qr_payment(payment_id, "succeeded")


async def _qr_purge_after(payment_id: str, ttl: int):
    """In-memory retention: drop the record after its TTL (no DB)."""
    await asyncio.sleep(ttl)
    storage.qr_payments.pop(payment_id, None)


# Hold strong references to background tasks — asyncio only keeps weak refs, so
# without this a resolution/timeout task can be GC'd before it runs.
_qr_tasks: set = set()


def _spawn(coro):
    task = asyncio.create_task(coro)
    _qr_tasks.add(task)
    task.add_done_callback(_qr_tasks.discard)
    return task


async def handle_qr_create_payment(body: dict) -> dict:
    """POST /mocks/QRFirtsProvider/payments — create an async QR payment (pending).

    Create ALWAYS returns `pending` immediately (no response delay). The two QR timers
    are applied afterwards by _qr_resolve_after_create: the auto-resolve `delay_seconds`
    (auto modes) or the `qr_confirmation_timeout` (manual).
    """
    config = storage.get_config("qr_first_provider")

    # Tolerant amount extraction — accept YooKassa `amount.value`, the kiosk's existing
    # `sum` field, or a bare numeric `amount`. Never reject on a missing/odd amount
    # (test mock): fall back to "0.00".
    amount = body.get("amount") if isinstance(body.get("amount"), dict) else {}
    value = amount.get("value")
    if value is None:
        if body.get("sum") is not None:
            value = body.get("sum")
        elif isinstance(body.get("amount"), (int, float)):
            value = body.get("amount")
        else:
            value = "0.00"
    currency = amount.get("currency", "RUB")

    metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    order_id = metadata.get("order_id") or body.get("order_id")
    description = body.get("description")

    payment_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    timeout = storage.qr_confirmation_timeout
    expires_at = now + timedelta(seconds=timeout)

    bot_username = storage.bot_username or "your_bot"
    confirmation_data = f"https://{storage.deeplink_host}/{bot_username}?start={payment_id}"

    rec = {
        "id": payment_id,
        "status": "pending",
        "paid": False,
        "amount": {"value": str(value), "currency": currency},
        "order_id": order_id,
        "description": description,
        "metadata": metadata,
        "confirmation_data": confirmation_data,
        "created_at": now.isoformat(),
        "expires_at": expires_at.isoformat(),
        "captured_at": None,
        "cancellation_details": None,
        "refunds": [],
    }
    storage.qr_payments[payment_id] = rec

    # Log creation and notify the bot with the pending payload (non-blocking so the
    # create response stays instant).
    storage.add_log(LogEntry(
        timestamp=now.isoformat(),
        service="qr_first_provider",
        request=body,
        response=qr_response(rec),
        mode=config.mode.value,
        status="pending",
    ))
    _spawn(send_qr_telegram("📲 QR CREATED (pending)", qr_response(rec)))

    # Kick off async resolution + TTL purge (kept referenced to avoid GC).
    # Retention (default 5 min, Telegram-settable) — but never shorter than whichever
    # timer applies (auto-resolve delay OR confirmation timeout) plus a poll window.
    ttl = max(storage.qr_record_ttl, timeout + 40, config.delay_seconds + 40)
    _spawn(_qr_resolve_after_create(payment_id))
    _spawn(_qr_purge_after(payment_id, ttl))

    return qr_response(rec)


async def handle_qr_get_payment(payment_id: str) -> dict:
    """GET /mocks/QRFirtsProvider/payments/{id} — poll current status."""
    rec = storage.qr_payments.get(payment_id)
    if not rec:
        raise QRError(404, "not_found", "Payment not found")
    return qr_response(rec)


async def handle_qr_create_refund(body: dict) -> dict:
    """POST /mocks/QRFirtsProvider/refunds — full refund of a succeeded payment."""
    payment_id = body.get("payment_id")
    if not payment_id:
        raise QRError(400, "invalid_request", "payment_id is required")

    rec = storage.qr_payments.get(payment_id)
    if not rec:
        raise QRError(404, "not_found", "Payment not found")
    if rec["status"] != "succeeded":
        raise QRError(400, "invalid_request", "Only succeeded payments can be refunded")

    # Amount is optional — default to the payment's full amount. Tolerant: an odd/
    # unparseable value falls back to the full amount rather than erroring.
    req_amount = body.get("amount") if isinstance(body.get("amount"), dict) else {}
    value = req_amount.get("value", rec["amount"]["value"])
    currency = req_amount.get("currency", rec["amount"]["currency"])
    try:
        if float(value) > float(rec["amount"]["value"]):
            raise QRError(400, "invalid_request", "Refund amount exceeds payment amount")
    except (TypeError, ValueError):
        value = rec["amount"]["value"]

    refund_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    refund = {
        "id": refund_id,
        "status": "succeeded",
        "payment_id": payment_id,
        "amount": {"value": str(value), "currency": currency},
        "created_at": now.isoformat(),
        "test": True,
    }
    storage.qr_refunds[refund_id] = refund
    rec["refunds"].append(refund_id)

    config = storage.get_config("qr_first_provider")
    wh = qr_webhook_body("refund.succeeded", refund)
    storage.add_log(LogEntry(
        timestamp=now.isoformat(),
        service="qr_first_provider",
        request=body,
        response=wh,
        mode=config.mode.value,
        status="SUCCESS",
    ))
    await send_qr_telegram("📲 QR REFUND — refund.succeeded", wh)
    await notify_kiosks(wh)

    return refund


async def handle_fiscal_request(request: FiscalRequest) -> Union[FiscalSuccessResponse, FiscalFailureResponse]:
    config = storage.get_config("fiscal")

    # Determine response type based on mode
    response_status = await determine_response("fiscal", config, request.dict())

    # Check for service unavailable
    if response_status == ResponseStatus.UNAVAILABLE:
        raise HTTPException(status_code=503, detail="Service Unavailable")

    should_succeed = response_status == ResponseStatus.SUCCESS

    now = datetime.now(timezone.utc)

    if should_succeed:
        items = [
            FiscalReceiptItem(
                item_id=item.item_id,
                description=item.item_description,
                quantity=item.quantity,
                price_net=item.item_price_net,
                vat=item.item_vat_value,
                price_gross=item.item_price_gross
            )
            for item in request.items
        ]

        receipt = FiscalReceipt(
            ofd_reg_number="1234567890",
            fiscal_document_number=storage.get_next_fiscal_doc_number(),
            fn_number="TEST-FN-0000000000000",
            order_id=request.order_id,
            issued_at=now.isoformat(),
            items=items,
            total_net=request.total_net,
            total_vat=request.total_vat,
            total_gross=request.total_gross,
            message="Fiscal receipt generated (test)"
        )

        response = FiscalSuccessResponse(fiscal_receipt=receipt)
        status = "OK"
    else:
        response = FiscalFailureResponse(
            error_code="FISCAL_ERR_01",
            error_message="Fiscalization failed: OFD communication error (simulated)"
        )
        status = "NOT_OK"

    # Log the request
    log = LogEntry(
        timestamp=now.isoformat(),
        service="fiscal",
        request=request.dict(),
        response=response.dict(),
        mode=config.mode.value,
        status=status
    )
    storage.add_log(log)

    # Send instant notification
    await send_log_notification(log)

    return response


def extract_total_from_request(request_data: dict) -> float:
    """Extract total amount from various request formats"""
    # Try payments sum first (new format)
    if "payments" in request_data and isinstance(request_data["payments"], list):
        total = sum(p.get("sum", 0) for p in request_data["payments"])
        if total > 0:
            return total

    # Try items amount (new format)
    if "items" in request_data and isinstance(request_data["items"], list):
        total = sum(item.get("amount", 0) for item in request_data["items"])
        if total > 0:
            return total

    # Try total_gross (old format)
    if "total_gross" in request_data:
        return float(request_data["total_gross"])

    # Try total field
    if "total" in request_data:
        return float(request_data["total"])

    # Default random total
    return round(random.uniform(100, 1000), 2)


async def handle_new_fiscal_request(request_data: dict) -> dict:
    """
    Handle fiscal request in new format (tolerant to any input).
    Returns response matching real API format.
    """
    config = storage.get_config("fiscal")

    # Apply delay if configured
    if config.delay_seconds > 0:
        await asyncio.sleep(config.delay_seconds)

    # Determine response type based on mode
    response_status = await determine_response("fiscal", config, request_data)

    # Check for service unavailable
    if response_status == ResponseStatus.UNAVAILABLE:
        raise HTTPException(status_code=503, detail="Service Unavailable")

    should_succeed = response_status == ResponseStatus.SUCCESS

    now = datetime.now(timezone.utc)

    # Extract total from request (tolerant parsing)
    total = extract_total_from_request(request_data)

    if should_succeed:
        response = {
            "success": True,
            "error": None,
            "fiscalParams": {
                "total": total,
                "fnNumber": f"{random.randint(1000000000000000, 9999999999999999)}",
                "registrationNumber": f"{random.randint(1, 9999999999999999):016d}",
                "fiscalDocumentNumber": random.randint(1, 9999),
                "fiscalReceiptNumber": random.randint(1, 999),
                "fiscalDocumentSign": str(random.randint(1000000000, 9999999999)),
                "fiscalDocumentDateTime": now.strftime("%Y-%m-%dT%H:%M:%S"),
                "shiftNumber": random.randint(1, 100),
                "fnsUrl": "www.nalog.gov.ru"
            }
        }
        status = "SUCCESS"
    else:
        response = {
            "success": False,
            "error": {
                "code": 44,
                "message": "Нет связи"
            },
            "fiscalParams": None
        }
        status = "FAILURE"

    # Log the request
    log = LogEntry(
        timestamp=now.isoformat(),
        service="fiscal",
        request=request_data,
        response=response,
        mode=config.mode.value,
        status=status
    )
    storage.add_log(log)

    # Send instant notification
    await send_log_notification(log)

    return response


async def handle_printer_request(request_data: dict) -> dict:
    """
    Handle printer request (tolerant to any input).
    Returns response matching real API format.
    """
    config = storage.get_config("printer")

    # Apply delay if configured
    if config.delay_seconds > 0:
        await asyncio.sleep(config.delay_seconds)

    # Determine response type based on mode
    response_status = await determine_response("printer", config, request_data)

    # Check for service unavailable
    if response_status == ResponseStatus.UNAVAILABLE:
        raise HTTPException(status_code=503, detail="Service Unavailable")

    should_succeed = response_status == ResponseStatus.SUCCESS

    now = datetime.now(timezone.utc)

    if should_succeed:
        response = {
            "success": True,
            "error": None
        }
        status = "SUCCESS"
    else:
        response = {
            "success": False,
            "error": "Printer communication error"
        }
        status = "FAILURE"

    # Log the request
    log = LogEntry(
        timestamp=now.isoformat(),
        service="printer",
        request=request_data,
        response=response,
        mode=config.mode.value,
        status=status
    )
    storage.add_log(log)

    # Send instant notification
    await send_log_notification(log)

    return response


async def handle_kds_request(request_data: dict) -> dict:
    """
    Handle KDS request (tolerant to any input).
    Returns response matching real KDS API format.
    """
    config = storage.get_config("kds")

    # Apply delay if configured
    if config.delay_seconds > 0:
        await asyncio.sleep(config.delay_seconds)

    # Determine response type based on mode
    response_status = await determine_response("kds", config, request_data)

    # Check for service unavailable
    if response_status == ResponseStatus.UNAVAILABLE:
        raise HTTPException(status_code=503, detail="Service Unavailable")

    should_succeed = response_status == ResponseStatus.SUCCESS

    now = datetime.now(timezone.utc)

    if should_succeed:
        response = {
            "status": "OK",
            "kds_ticket_id": storage.get_next_kds_ticket_id(),
            "received_at": now.isoformat()
        }
        status = "OK"
    else:
        response = {
            "status": "NOT_OK",
            "error_code": "KDS_ERR_01",
            "error_message": "KDS reject: kitchen busy (simulated)"
        }
        status = "NOT_OK"

    # Log the request
    log = LogEntry(
        timestamp=now.isoformat(),
        service="kds",
        request=request_data,
        response=response,
        mode=config.mode.value,
        status=status
    )
    storage.add_log(log)

    # Send instant notification
    await send_log_notification(log)

    return response

    return response


async def determine_response(service: str, config, request_data: dict = None) -> ResponseStatus:
    """Determine if the response should be successful based on the service mode"""
    if config.mode == ServiceMode.AUTO_SUCCESS:
        return ResponseStatus.SUCCESS
    elif config.mode == ServiceMode.AUTO_FAILURE:
        return ResponseStatus.FAILURE
    elif config.mode == ServiceMode.SEQUENCE:
        response = storage.get_next_sequence_response(service)
        return ResponseStatus.SUCCESS if response == "SUCCESS" else ResponseStatus.FAILURE
    elif config.mode == ServiceMode.MANUAL:
        # Create pending request for manual handling
        request_id = str(uuid.uuid4())
        pending = PendingRequest(
            request_id=request_id,
            service=service,
            request_data=request_data or {},
            created_at=datetime.now(timezone.utc)
        )
        storage.add_pending_request(pending)

        # Send notification to Telegram
        if _bot_app:
            await send_manual_request_notification(service, request_id, request_data or {})

        # Wait for response with timeout
        timeout = config.timeout_seconds
        start_time = datetime.now(timezone.utc)

        while (datetime.now(timezone.utc) - start_time).total_seconds() < timeout:
            # Check if response received
            response_key = f"manual_response_{request_id}"
            if response_key in storage.manual_responses:
                response = storage.manual_responses[response_key]
                del storage.manual_responses[response_key]
                storage.remove_pending_request(request_id)

                # Map response to ResponseStatus
                if response == "UNAVAILABLE":
                    return ResponseStatus.UNAVAILABLE
                elif response in ["SUCCESS", "OK"]:
                    return ResponseStatus.SUCCESS
                else:
                    return ResponseStatus.FAILURE

            await asyncio.sleep(0.5)

        # Timeout - use default response
        storage.remove_pending_request(request_id)
        if config.default_response in ["SUCCESS", "OK"]:
            return ResponseStatus.SUCCESS
        else:
            return ResponseStatus.FAILURE

    return ResponseStatus.SUCCESS


async def send_manual_request_notification(service: str, request_id: str, request_data: dict):
    """Send notification to Telegram for manual handling"""
    if not _bot_app:
        print("⚠️ Bot application not set")
        return

    from telegram_bot import TELEGRAM_ADMIN_IDS
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    if not TELEGRAM_ADMIN_IDS:
        print("⚠️ No admin IDs configured")
        return

    keyboard = [
        [
            InlineKeyboardButton("✅ Success", callback_data=f"manual_{request_id}_SUCCESS"),
            InlineKeyboardButton("❌ Failure", callback_data=f"manual_{request_id}_FAILURE")
        ],
        [
            InlineKeyboardButton("⚠️ Service Unavailable", callback_data=f"manual_{request_id}_UNAVAILABLE")
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    # Format request data
    data_str = "\n".join([f"  {k}: {v}" for k, v in request_data.items()])

    text = (
        f"👤 *Manual Request - {service.upper()}*\n\n"
        f"Request ID: `{request_id}`\n"
        f"Time: {datetime.now(timezone.utc).strftime('%H:%M:%S UTC')}\n\n"
        f"*Request Data:*\n{data_str}\n\n"
        f"Choose response:"
    )

    # Send to all admins
    for admin_id in TELEGRAM_ADMIN_IDS:
        try:
            await _bot_app.bot.send_message(
                chat_id=admin_id,
                text=text,
                reply_markup=reply_markup,
                parse_mode="Markdown"
            )
            print(f"✅ Sent manual request to admin {admin_id}")
        except Exception as e:
            print(f"❌ Error sending manual request notification to {admin_id}: {e}")


async def send_log_notification(log: LogEntry):
    """Post a brief activity summary to the log channel (config bot), or admin DMs."""
    if not _bot_app:
        return

    from telegram_bot import service_label

    targets = _log_targets()
    if not targets:
        return

    emoji = "✅" if log.status in ["SUCCESS", "OK"] else "❌"
    time = datetime.fromisoformat(log.timestamp).strftime("%H:%M:%S")

    text = (
        f"{emoji} *{service_label(log.service)}* - {log.status}\n"
        f"Time: `{time}`\n"
        f"Mode: `{log.mode}`"
    )

    for target in targets:
        try:
            await _bot_app.bot.send_message(
                chat_id=target,
                text=text,
                parse_mode="Markdown"
            )
        except Exception as e:
            print(f"Error sending log notification to {target}: {e}")
