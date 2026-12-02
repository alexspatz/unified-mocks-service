"""RB Fiscal: сценарии 6-9 из задания, исходы sell, sellReturn и print."""
import asyncio

import rbst
from models import ServiceMode
from rbst import fiscal
from rbst.core import Outcome
from rbst.settings import FISCAL, settings

from conftest import FISCAL_URL, print_body, sell_body, set_mode, wait_until

SELL_FIELDS = [
    "task_id", "kiosk_id", "operation", "order_id", "status", "state", "error_code", "error_message",
    "device_error_code", "device_error_message", "created_at", "send_attempted_at", "completed_at",
    "resolved_by", "print_fact_reported", "document_printed", "fiscal_params",
]
FISCAL_PARAMS = {
    "total", "fnNumber", "registrationNumber", "fiscalDocumentNumber", "fiscalReceiptNumber",
    "fiscalDocumentSign", "fiscalDocumentDateTime", "shiftNumber", "fnsUrl",
}


async def test_sell_success_has_fiscal_params(client):
    """Сценарий 6а: sell → SUCCESS с fiscal_params и document_printed: true."""
    response = await client.post(f"{FISCAL_URL}/sell", params={"wait": 5}, json=sell_body(total=606.0))
    assert response.status_code == 200
    body = response.json()
    assert list(body) == SELL_FIELDS, "у sell нет ключей document_kind и object_id"
    assert (body["operation"], body["status"], body["state"]) == ("sell", "DONE", "SUCCESS")
    assert body["resolved_by"] == "device"
    assert body["print_fact_reported"] is True and body["document_printed"] is True
    params = body["fiscal_params"]
    assert set(params) == FISCAL_PARAMS
    assert params["total"] == 606.0
    assert isinstance(params["shiftNumber"], int) and isinstance(params["fiscalDocumentNumber"], int)
    assert len(params["fiscalDocumentSign"]) == 10 and params["fiscalDocumentSign"].isdigit()
    assert params["fiscalDocumentDateTime"].endswith("+03:00")

    got = await client.get(f"{FISCAL_URL}/sell/kiosk_001/131170", params={"wait": 0})
    assert got.status_code == 200 and got.json() == body


async def test_sell_return_needs_successful_sell(client):
    """Сценарий 6б: sellReturn до sell → 409 NO_SALE; после SUCCESS sell → задача создана."""
    early = await client.post(f"{FISCAL_URL}/sellReturn", params={"wait": 5}, json=sell_body())
    assert early.status_code == 409
    assert early.json() == {"code": "NO_SALE", "message": "нет успешной задачи sell для заказа 131170"}
    assert (await client.get(f"{FISCAL_URL}/sellReturn/kiosk_001/131170")).status_code == 404

    assert (await client.post(f"{FISCAL_URL}/sell", params={"wait": 5}, json=sell_body())).status_code == 200
    returned = await client.post(f"{FISCAL_URL}/sellReturn", params={"wait": 5}, json=sell_body())
    assert returned.status_code == 200
    body = returned.json()
    assert (body["operation"], body["state"]) == ("sellReturn", "SUCCESS")
    assert body["fiscal_params"]["total"] == 200.0


async def test_sell_return_after_failed_sell_is_409(client):
    """NO_SALE требует именно успешной sell: FAILED sell возврата не открывает."""
    set_mode(FISCAL, ServiceMode.AUTO_FAILURE)
    sell = await client.post(f"{FISCAL_URL}/sell", params={"wait": 5}, json=sell_body())
    assert sell.json()["state"] == "FAILED"
    assert (await client.post(f"{FISCAL_URL}/sellReturn", params={"wait": 5}, json=sell_body())).status_code == 409


async def test_sell_failure_is_device_declined(client):
    set_mode(FISCAL, ServiceMode.AUTO_FAILURE)
    body = (await client.post(f"{FISCAL_URL}/sell", params={"wait": 5}, json=sell_body())).json()
    assert (body["status"], body["state"], body["error_code"]) == ("DECLINED", "FAILED", "DEVICE_DECLINED")
    assert body["device_error_code"] == "79"
    assert body["error_message"] == f"устройство отказало: [79] {body['device_error_message']}"
    assert body["resolved_by"] == "device"
    assert body["document_printed"] is None and body["fiscal_params"] is None


async def test_print_by_document_kind_and_object_id(client):
    """Сценарий 7: print по ключу document_kind + object_id, GET по печатному маршруту."""
    posted = await client.post(f"{FISCAL_URL}/print", params={"wait": 5}, json=print_body())
    assert posted.status_code == 200
    body = posted.json()
    assert list(body) == SELL_FIELDS + ["document_kind", "object_id"]
    assert (body["operation"], body["status"], body["state"]) == ("print", "DONE", "SUCCESS")
    assert (body["document_kind"], body["object_id"], body["order_id"]) == ("SlipAndPINCode", 131170, 131170)
    assert body["document_printed"] is None and body["fiscal_params"] is None

    got = await client.get(f"{FISCAL_URL}/print/kiosk_001/SlipAndPINCode/131170", params={"wait": 0})
    assert got.status_code == 200 and got.json() == body
    assert (await client.get(f"{FISCAL_URL}/print/kiosk_001/SlipAndPINCode/1")).status_code == 404
    # Три сегмента после tasks попадают в маршрут чека, где print не операция: 400, как у шлюза.
    assert (await client.get(f"{FISCAL_URL}/print/kiosk_001/131170")).status_code == 400

    # Печать и чек одного заказа это разные ключи и разные задачи.
    assert (await client.get(f"{FISCAL_URL}/sell/kiosk_001/131170")).status_code == 404


async def test_print_pending_body_and_failure(client):
    set_mode(FISCAL, ServiceMode.AUTO_FAILURE, delay=0.3)
    posted = await client.post(f"{FISCAL_URL}/print", params={"wait": 0}, json=print_body())
    assert posted.status_code == 202
    assert set(posted.json()) == {"state", "kiosk_id", "operation", "order_id", "created_at",
                                  "document_kind", "object_id"}
    body = (await client.get(f"{FISCAL_URL}/print/kiosk_001/SlipAndPINCode/131170", params={"wait": 5})).json()
    assert (body["state"], body["error_code"], body["device_error_code"]) == ("FAILED", "DEVICE_DECLINED", "45")


async def test_validation_is_400(client):
    """Сценарий 8: POST без wait → 400; payload.orderNumber не равен order_id → 400."""
    no_wait = await client.post(f"{FISCAL_URL}/sell", json=sell_body())
    assert no_wait.status_code == 400
    assert no_wait.json() == {"code": "VALIDATION_ERROR", "detail": "параметр wait обязателен"}

    wrong_number = await client.post(f"{FISCAL_URL}/sell", params={"wait": 0}, json=sell_body(orderNumber="131171"))
    assert wrong_number.status_code == 400
    assert wrong_number.json() == {
        "code": "VALIDATION_ERROR", "detail": "payload: номер заказа '131171' не равен 131170",
    }

    no_items = await client.post(f"{FISCAL_URL}/sell", params={"wait": 0}, json=sell_body(items=[]))
    assert no_items.status_code == 400 and no_items.json()["detail"].startswith("payload.items: ")

    number_as_int = await client.post(f"{FISCAL_URL}/sell", params={"wait": 0}, json=sell_body(orderNumber=131170))
    assert number_as_int.status_code == 400 and "payload.orderNumber" in number_as_int.json()["detail"]

    unknown_operation = await client.post(f"{FISCAL_URL}/refund", params={"wait": 0}, json=sell_body())
    assert unknown_operation.status_code == 400

    wrong_kind = print_body()
    wrong_kind["document_kind"] = "Label"
    bad_kind = await client.post(f"{FISCAL_URL}/print", params={"wait": 0}, json=wrong_kind)
    assert bad_kind.status_code == 400
    assert bad_kind.json()["detail"] == "document_kind должен быть одним из ['SlipAndPINCode']"

    # Ни одна из отвергнутых заявок задачи не создала.
    assert (await client.get("/mocks/RBFiscal/tasks")).json() == {"tasks": []}


async def test_repeat_and_mismatch(client):
    """Повтор с тем же payload возвращает ту же задачу; другой состав → 422 с payload_hash."""
    first = (await client.post(f"{FISCAL_URL}/sell", params={"wait": 5}, json=sell_body())).json()
    again = await client.post(f"{FISCAL_URL}/sell", params={"wait": 5}, json=sell_body())
    assert again.status_code == 200 and again.json() == first

    # taxationType в сверку не входит (spec v1 §3: суммы оплат и состав items).
    same_goods = await client.post(f"{FISCAL_URL}/sell", params={"wait": 5}, json=sell_body(taxationType="osn"))
    assert same_goods.status_code == 200 and same_goods.json()["task_id"] == first["task_id"]

    other = await client.post(f"{FISCAL_URL}/sell", params={"wait": 5}, json=sell_body(total=300.0))
    assert other.status_code == 422
    body = other.json()
    assert body["code"] == "REQUEST_MISMATCH"
    assert body["message"] == "payload differs from existing task with the same key"
    assert set(body["existing"]) == {"state", "order_id", "document_kind", "object_id", "payload_hash"}
    assert (body["existing"]["state"], body["existing"]["order_id"]) == ("SUCCESS", 131170)
    assert body["existing"]["document_kind"] is None and body["existing"]["object_id"] is None
    assert len(body["existing"]["payload_hash"]) == 64

    await client.post(f"{FISCAL_URL}/print", params={"wait": 5}, json=print_body())
    changed = print_body()
    changed["payload"]["items"][0]["text"] = "другой текст"
    print_mismatch = (await client.post(f"{FISCAL_URL}/print", params={"wait": 5}, json=changed)).json()
    assert (print_mismatch["existing"]["document_kind"], print_mismatch["existing"]["object_id"]) == \
        ("SlipAndPINCode", 131170)


async def test_manual_success_without_paper(client):
    """Четвёртый исход: SUCCESS с document_printed: false (кнопка «Success no paper»)."""
    set_mode(FISCAL, ServiceMode.MANUAL)
    post = asyncio.create_task(client.post(f"{FISCAL_URL}/sell", params={"wait": 5}, json=sell_body()))
    decision = await wait_until(lambda: fiscal.receipt_engine._manual.get("kiosk_001:sell:131170"))
    assert decision.press(Outcome.NO_PAPER) is None

    body = (await post).json()
    assert (body["status"], body["state"]) == ("DONE", "SUCCESS")
    assert body["document_printed"] is False
    assert set(body["fiscal_params"]) == FISCAL_PARAMS


async def test_paper_off_setting(client):
    """/rb_paper off: автоматический SUCCESS чека идёт без бумаги, печать не затронута."""
    settings.fiscal_paper = False
    sell = (await client.post(f"{FISCAL_URL}/sell", params={"wait": 5}, json=sell_body())).json()
    assert sell["state"] == "SUCCESS" and sell["document_printed"] is False
    printed = (await client.post(f"{FISCAL_URL}/print", params={"wait": 5}, json=print_body())).json()
    assert printed["state"] == "SUCCESS" and printed["document_printed"] is None


async def test_manual_unknown_outcomes(client):
    set_mode(FISCAL, ServiceMode.MANUAL)
    sell = asyncio.create_task(client.post(f"{FISCAL_URL}/sell", params={"wait": 5}, json=sell_body()))
    (await wait_until(lambda: fiscal.receipt_engine._manual.get("kiosk_001:sell:131170"))).press(Outcome.UNKNOWN)
    body = (await sell).json()
    assert (body["state"], body["error_code"], body["resolved_by"]) == \
        ("UNKNOWN", "DEVICE_TIMEOUT_LOG_UNREADABLE", None)

    printing = asyncio.create_task(client.post(f"{FISCAL_URL}/print", params={"wait": 5}, json=print_body()))
    key = "kiosk_001:print:SlipAndPINCode:131170"
    (await wait_until(lambda: fiscal.print_engine._manual.get(key))).press(Outcome.UNKNOWN)
    body = (await printing).json()
    assert (body["state"], body["error_code"]) == ("UNKNOWN", "PRINT_LOST")


async def test_expiry_on_read_and_restart(client):
    """Сценарий 9 для фискального: EXPIRED_ON_READ и SERVICE_RESTART, resolved_by expiry."""
    settings.fiscal_pending_max = 0.3
    set_mode(FISCAL, delay=30)
    assert (await client.post(f"{FISCAL_URL}/sell", params={"wait": 0}, json=sell_body())).status_code == 202
    await asyncio.sleep(0.5)
    expired = (await client.get(f"{FISCAL_URL}/sell/kiosk_001/131170")).json()
    assert (expired["status"], expired["state"], expired["error_code"], expired["resolved_by"]) == \
        ("UNKNOWN", "UNKNOWN", "EXPIRED_ON_READ", "expiry")
    assert expired["document_printed"] is None and expired["fiscal_params"] is None

    settings.fiscal_pending_max = 15
    assert (await client.post(f"{FISCAL_URL}/print", params={"wait": 0}, json=print_body())).status_code == 202
    await rbst.shutdown()
    await rbst.startup()
    restarted = (await client.get(f"{FISCAL_URL}/print/kiosk_001/SlipAndPINCode/131170")).json()
    assert (restarted["state"], restarted["error_code"], restarted["resolved_by"]) == \
        ("UNKNOWN", "SERVICE_RESTART", "expiry")


async def test_status_and_tasks_routes(client):
    assert (await client.get("/mocks/RBFiscal/status")).json()["service"] == "rb_fiscal"
    await client.post(f"{FISCAL_URL}/sell", params={"wait": 5}, json=sell_body())
    await client.post(f"{FISCAL_URL}/print", params={"wait": 5}, json=print_body())
    tasks = (await client.get("/mocks/RBFiscal/tasks", params={"limit": 10})).json()["tasks"]
    assert [task["operation"] for task in tasks] == ["print", "sell"]
