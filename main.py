from fastapi import FastAPI, HTTPException, Request, Header, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from contextlib import asynccontextmanager
from typing import Union, Optional
import base64
import uvicorn

from models import (
    PaymentRequest, PaymentResponse,
    FiscalRequest, FiscalSuccessResponse, FiscalFailureResponse,
    KDSRequest, KDSSuccessResponse, KDSFailureResponse,
    ConfigUpdateRequest, LogEntry, ServiceConfig
)
from mocks import (
    handle_payment_request,
    handle_qr_create_payment, handle_qr_get_payment, handle_qr_create_refund, QRError,
    handle_fiscal_request, handle_kds_request,
    handle_new_fiscal_request, handle_printer_request, set_bot_application
)
from storage import storage
from storage import storage
from telegram_bot import start_bot, stop_bot, get_bot_application
import asyncio
import rbst


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan context manager for startup and shutdown"""
    # Startup
    print("🚀 Starting Unified Mocks Service...")
    await start_bot()

    # Give bot a moment to fully initialize
    await asyncio.sleep(1)

    # Set bot application for mocks to use
    bot_app = get_bot_application()
    if bot_app:
        set_bot_application(bot_app)
        print("✅ Bot application linked to mocks")
    else:
        print("⚠️ Bot application not available")

    # RB gateway mocks: open the task database, close tasks left AWAITING by the last run
    await rbst.startup()

    print("✅ Service started")

    yield

    # Shutdown
    print("🛑 Stopping Unified Mocks Service...")
    await rbst.shutdown()
    await stop_bot()
    print("✅ Service stopped")


app = FastAPI(
    title="Unified Mocks Service",
    description="Mock service for Payment Edge, Fiscal Edge, and KDS with Telegram management",
    version="1.0.0",
    lifespan=lifespan
)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# RB gateway mocks (task model): /mocks/RBPayment/*, /mocks/RBFiscal/* — see docs/RB_GATEWAY_MOCKS.md
app.include_router(rbst.router)


@app.get("/")
async def root():
    """Root endpoint"""
    return {
        "service": "Unified Mocks Service",
        "version": "1.0.0",
        "endpoints": {
            "payment": "/mocks/payment",
            "qr_payments": "/mocks/QRFirtsProvider/payments (async QR: create/poll/refund)",
            "fiscal": "/mocks/fiscal (old format)",
            "fiscal_receipt": "/mocks/fiscal_receipt (new format - tolerant)",
            "printer": "/mocks/printer",
            "kds": "/mocks/kds",
            "rb_payment": "/mocks/RBPayment/api/v1/dcpayment/payment (task model: POST/GET + webhook)",
            "rb_fiscal": "/mocks/RBFiscal/api/v1/tasks/{sell|sellReturn|print} (task model: POST/GET + webhook)",
            "config": "/mocks/config",
            "logs": "/mocks/logs"
        }
    }


@app.get("/health")
async def health():
    """Health check endpoint"""
    return {"status": "ok"}


# Payment Mock Endpoint
@app.post("/mocks/payment", response_model=PaymentResponse)
async def payment_mock(request: PaymentRequest):
    """
    Payment Edge Mock Endpoint

    Simulates payment terminal behavior with configurable responses.
    """
    try:
        response = await handle_payment_request(request)
        return response
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# QR Payment (async, YooKassa-style SBP QR) — see docs/QR_PAYMENT_SPEC.md
# ============================================================================

@app.exception_handler(QRError)
async def qr_error_handler(request: Request, exc: QRError):
    """Render QRError as a YooKassa-style {type, code, description} body."""
    return JSONResponse(
        status_code=exc.status_code,
        content={"type": "error", "code": exc.code, "description": exc.description},
    )


def require_qr_auth(
    x_api_key: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """Authenticate the kiosk. Matches real YooKassa (HTTP Basic: shopId:secretKey)
    and also accepts X-Api-Key / Bearer as convenience fallbacks for curl tests.

    Real YooKassa is stateless per-request Basic auth (no session/token): the store
    sends `Authorization: Basic base64("<shopId>:<secretKey>")` on every call. Here we
    accept any shopId and check the secretKey against QR_API_KEY (test-grade).
    """
    if not storage.qr_require_auth:
        return

    # 1) Convenience header for quick curl tests
    if x_api_key and x_api_key == storage.qr_api_key:
        return

    if authorization:
        scheme, _, rest = authorization.partition(" ")
        scheme = scheme.lower()
        # 2) HTTP Basic — the YooKassa way: base64("<shopId>:<secretKey>")
        if scheme == "basic":
            try:
                decoded = base64.b64decode(rest.strip()).decode("utf-8")
                _shop_id, _, secret = decoded.partition(":")  # any shopId; check secret
                if secret == storage.qr_api_key:
                    return
            except Exception:
                pass
        # 3) Bearer <secret> — also accepted
        elif scheme == "bearer" and rest.strip() == storage.qr_api_key:
            return

    raise QRError(401, "unauthorized", "Invalid or missing credentials")


@app.post("/mocks/QRFirtsProvider/payments")
async def qr_create_payment(request: Request, _auth: None = Depends(require_qr_auth)):
    """Create an async QR payment; returns `pending` + a Telegram deep-link QR."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    return await handle_qr_create_payment(body)


@app.get("/mocks/QRFirtsProvider/payments/{payment_id}")
async def qr_get_payment(payment_id: str, _auth: None = Depends(require_qr_auth)):
    """Poll a QR payment's current status."""
    return await handle_qr_get_payment(payment_id)


@app.post("/mocks/QRFirtsProvider/refunds")
async def qr_create_refund(request: Request, _auth: None = Depends(require_qr_auth)):
    """Full refund of a succeeded QR payment."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    return await handle_qr_create_refund(body)


# Fiscal Mock Endpoint (old format)
@app.post("/mocks/fiscal", response_model=Union[FiscalSuccessResponse, FiscalFailureResponse])
async def fiscal_mock(request: FiscalRequest):
    """
    Fiscal Edge Mock Endpoint (OLD FORMAT)

    Simulates fiscal printer behavior with configurable responses.
    """
    try:
        response = await handle_fiscal_request(request)
        return response
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# NEW Fiscal Mock Endpoint (tolerant to any format)
@app.post("/mocks/fiscal_receipt")
async def fiscal_receipt_mock(request: Request):
    """
    Fiscal Receipt Mock Endpoint (NEW FORMAT - Tolerant)

    Accepts ANY JSON format and returns response matching real API.
    Logs all incoming requests regardless of format.
    """
    try:
        # Parse body as JSON, default to empty dict if fails
        try:
            body = await request.json()
        except Exception:
            body = {}

        response = await handle_new_fiscal_request(body)
        return response
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# Printer Mock Endpoint
@app.post("/mocks/printer")
async def printer_mock(request: Request):
    """
    Printer Mock Endpoint (Tolerant)

    Accepts ANY JSON format and returns response matching real API.
    Logs all incoming requests regardless of format.
    """
    try:
        # Parse body as JSON, default to empty dict if fails
        try:
            body = await request.json()
        except Exception:
            body = {}

        response = await handle_printer_request(body)
        return response
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# KDS Mock Endpoint
@app.post("/mocks/kds")
async def kds_mock(request: Request):
    """
    KDS (Kitchen Display System) Mock Endpoint

    Simulates kitchen display system behavior with configurable responses.
    Tolerant to any input JSON format.
    """
    try:
        body = await request.json()
        response = await handle_kds_request(body)
        return response
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# Configuration Endpoints
@app.get("/mocks/config")
async def get_config():
    """
    Get current configuration for all services
    """
    configs = storage.get_all_configs()
    return {
        service: {
            "mode": config.mode.value,
            "timeout_seconds": config.timeout_seconds,
            "default_response": config.default_response,
            "sequence_config": config.sequence_config.dict() if config.sequence_config else None
        }
        for service, config in configs.items()
    }


@app.post("/mocks/config")
async def update_config(request: ConfigUpdateRequest):
    """
    Update configuration for services
    """
    updated = []

    if request.payment:
        storage.update_config("payment", request.payment)
        updated.append("payment")

    if request.qr_first_provider:
        storage.update_config("qr_first_provider", request.qr_first_provider)
        updated.append("qr_first_provider")

    if request.fiscal:
        storage.update_config("fiscal", request.fiscal)
        updated.append("fiscal")

    if request.kds:
        storage.update_config("kds", request.kds)
        updated.append("kds")

    if request.printer:
        storage.update_config("printer", request.printer)
        updated.append("printer")

    return {
        "status": "ok",
        "updated": updated,
        "message": f"Configuration updated for: {', '.join(updated)}"
    }


# Logs Endpoint
@app.get("/mocks/logs")
async def get_logs(limit: int = 100):
    """
    Get recent logs

    Parameters:
    - limit: Maximum number of logs to return (default: 100, max: 1000)
    """
    limit = min(limit, 1000)
    logs = storage.get_logs(limit)

    return {
        "logs": [log.dict() for log in logs]
    }


# Service-specific status endpoints
@app.get("/mocks/payment/status")
async def payment_status():
    """Get Payment service status"""
    config = storage.get_config("payment")
    return {
        "service": "payment",
        "mode": config.mode.value,
        "timeout_seconds": config.timeout_seconds,
        "default_response": config.default_response
    }


@app.get("/mocks/QRFirtsProvider/status")
async def qr_first_provider_status():
    """Get QR First Provider service status"""
    config = storage.get_config("qr_first_provider")
    return {
        "service": "qr_first_provider",
        "mode": config.mode.value,
        "timeout_seconds": config.timeout_seconds,
        "default_response": config.default_response
    }


@app.get("/mocks/fiscal/status")
async def fiscal_status():
    """Get Fiscal service status"""
    config = storage.get_config("fiscal")
    return {
        "service": "fiscal",
        "mode": config.mode.value,
        "timeout_seconds": config.timeout_seconds,
        "default_response": config.default_response
    }


@app.get("/mocks/kds/status")
async def kds_status():
    """Get KDS service status"""
    config = storage.get_config("kds")
    return {
        "service": "kds",
        "mode": config.mode.value,
        "timeout_seconds": config.timeout_seconds,
        "default_response": config.default_response
    }


@app.get("/mocks/printer/status")
async def printer_status():
    """Get Printer service status"""
    config = storage.get_config("printer")
    return {
        "service": "printer",
        "mode": config.mode.value,
        "timeout_seconds": config.timeout_seconds,
        "default_response": config.default_response
    }


if __name__ == "__main__":
    import os
    port = int(os.getenv("PORT", 8000))
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=port,
        reload=False
    )
