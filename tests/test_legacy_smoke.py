"""Smoke: старые маршруты отвечают как раньше, новые сервисы стоят рядом и ничего не меняют."""
from rbst.settings import DEFAULT_DATABASE_URL, settings

OLD_SERVICES = ["payment", "qr_first_provider", "fiscal", "kds", "printer"]
CONFIG_FIELDS = {"mode", "timeout_seconds", "default_response", "sequence_config"}


async def test_old_payment_route(client):
    response = await client.post("/mocks/payment", json={"kiosk_id": "kiosk_001", "order_id": 42, "sum": 20000})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "SUCCESS" and body["response_code"] == "00" and body["amount"] == 20000
    assert "state" not in body, "старый ответ не получает полей модели задач"


async def test_old_validation_is_still_422(client):
    """Ошибки формы на старых маршрутах остаются 422 FastAPI: глобального обработчика нет."""
    response = await client.post("/mocks/payment", json={"kiosk_id": "kiosk_001"})
    assert response.status_code == 422
    assert "detail" in response.json() and "code" not in response.json()


async def test_old_fiscal_printer_kds_routes(client):
    receipt = await client.post("/mocks/fiscal_receipt", json={"anything": True})
    assert receipt.status_code == 200 and receipt.json()["success"] is True
    assert "fiscalParams" in receipt.json()

    printer = await client.post("/mocks/printer", json={"items": []})
    assert printer.status_code == 200 and printer.json()["success"] is True

    kds = await client.post("/mocks/kds", json={"order_id": 42, "kiosk_id": "kiosk_001", "items": []})
    assert kds.status_code == 200 and kds.json()["status"] == "OK"

    fiscal = await client.post("/mocks/fiscal", json={
        "order_id": 42, "kiosk_id": "kiosk_001", "total_net": 100, "total_vat": 20, "total_gross": 120,
        "payment_method": "card",
        "items": [{"item_id": 1, "item_description": "x", "item_price_net": 100, "item_price_gross": 120,
                   "item_vat_value": 20, "quantity": 1}],
    })
    assert fiscal.status_code == 200 and fiscal.json()["status"] == "OK"


async def test_config_keeps_old_services_and_adds_new(client):
    config = (await client.get("/mocks/config")).json()
    assert list(config)[:5] == OLD_SERVICES, "старые ключи на своих местах и в прежнем порядке"
    assert set(config) == set(OLD_SERVICES) | {"rb_payment", "rb_fiscal"}
    for service in config.values():
        assert set(service) == CONFIG_FIELDS


async def test_status_routes_and_root(client):
    for path, service in [("/mocks/payment/status", "payment"), ("/mocks/QRFirtsProvider/status", "qr_first_provider"),
                          ("/mocks/fiscal/status", "fiscal"), ("/mocks/kds/status", "kds"),
                          ("/mocks/printer/status", "printer")]:
        body = (await client.get(path)).json()
        assert body["service"] == service
        assert set(body) == {"service", "mode", "timeout_seconds", "default_response"}

    root = (await client.get("/")).json()
    assert root["endpoints"]["payment"] == "/mocks/payment"
    assert "rb_payment" in root["endpoints"] and "rb_fiscal" in root["endpoints"]
    assert (await client.get("/health")).json() == {"status": "ok"}
    assert "logs" in (await client.get("/mocks/logs")).json()


def test_defaults_without_any_new_env():
    """Без единой новой переменной сервис стартует на умолчаниях (conftest чистит RB_*)."""
    settings.reload()
    assert settings.database_url == DEFAULT_DATABASE_URL
    assert settings.webhook_urls == [] and settings.kiosk_ids == []
    assert (settings.payment_wait_max, settings.compat_hold_max, settings.payment_pending_max) == (30, 30, 45)
    assert (settings.fiscal_wait_max, settings.fiscal_pending_max) == (10, 15)
