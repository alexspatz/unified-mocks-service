"""RB Payment: сценарии 1-5, 9, 11 из задания и режим MANUAL."""
import asyncio
import time

import rbst
from models import ServiceMode
from rbst import core, payment
from rbst.core import Outcome
from rbst.settings import PAYMENT, settings

from conftest import PAYMENT_URL, set_mode, wait_until

BODY = {"kiosk_id": "kiosk_001", "order_id": 109308, "sum": 20000}
GET_URL = f"{PAYMENT_URL}/kiosk_001/109308"

# Поля тела 200 в порядке DCPaymentResponse реального шлюза (spec v8 §7.4).
RESPONSE_FIELDS = [
    "payment_id", "order_id", "session_id", "status", "state", "error_code", "error_message",
    "auth_code", "rrn", "transaction_id", "terminal_transaction_id", "terminal_id", "merchant_id",
    "response_code", "response_message", "amount", "approved_amount", "currency_code", "payment_date",
    "send_attempted_at", "completed_at", "receipt_available", "field_90_raw", "customer_receipt",
    "merchant_receipt",
]


async def test_post_wait0_is_202_then_get_returns_full_success(client):
    """Сценарий 1: POST wait=0 → 202 PENDING; GET wait=5 при delay=1 → 200 SUCCESS."""
    set_mode(PAYMENT, delay=1)

    posted = await client.post(PAYMENT_URL, params={"wait": 0}, json=BODY)
    assert posted.status_code == 202
    pending = posted.json()
    assert set(pending) == {"state", "kiosk_id", "operation", "order_id", "created_at"}
    assert (pending["state"], pending["kiosk_id"], pending["operation"], pending["order_id"]) == \
        ("PENDING", "kiosk_001", "payment", 109308)

    started = time.monotonic()
    got = await client.get(GET_URL, params={"wait": 5})
    assert time.monotonic() - started < 3, "GET должен вернуться по Event, а не досидеть wait"
    assert got.status_code == 200
    body = got.json()
    assert list(body) == RESPONSE_FIELDS
    assert (body["status"], body["state"]) == ("SUCCESS", "SUCCESS")
    assert body["error_code"] is None and body["error_message"] is None
    assert len(body["auth_code"]) == 6 and body["auth_code"].isdigit()
    assert len(body["rrn"]) == 12 and body["rrn"].isdigit()
    assert body["transaction_id"] == "0" and body["terminal_transaction_id"] == "0"
    assert body["terminal_id"] == "00092240" and body["merchant_id"] == "11111111"
    assert body["response_code"] == "00" and body["response_message"] == "ОДОБРЕНО"
    assert body["amount"] == 20000 and body["approved_amount"] == 20000
    assert body["currency_code"] == "643"
    assert body["receipt_available"] is True
    assert body["field_90_raw"] and body["customer_receipt"] and body["merchant_receipt"]
    assert isinstance(body["payment_id"], int) and body["payment_id"] > 0
    assert body["session_id"].startswith("109308-") and len(body["session_id"]) == len("109308-") + 14
    assert body["payment_date"] < body["send_attempted_at"] < body["completed_at"]


async def test_repeat_post_returns_same_task(client):
    """Сценарий 2: повтор с тем же ключом и суммой возвращает ту же задачу."""
    first = await client.post(PAYMENT_URL, params={"wait": 5}, json=BODY)
    second = await client.post(PAYMENT_URL, params={"wait": 5}, json=BODY)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()

    tasks = (await client.get("/mocks/RBPayment/tasks")).json()["tasks"]
    assert [task["payment_id"] for task in tasks] == [first.json()["payment_id"]]


async def test_concurrent_posts_create_one_task(client):
    """Гонка двух одинаковых POST: уникальный индекс, одна задача на оба ответа."""
    set_mode(PAYMENT, delay=0.3)
    responses = await asyncio.gather(*[
        client.post(PAYMENT_URL, params={"wait": 5}, json=BODY) for _ in range(5)
    ])
    assert {r.status_code for r in responses} == {200}
    assert len({r.json()["payment_id"] for r in responses}) == 1
    assert len((await client.get("/mocks/RBPayment/tasks")).json()["tasks"]) == 1


async def test_same_key_other_sum_is_422(client):
    """Сценарий 3: тот же ключ, другая сумма → 422 REQUEST_MISMATCH с existing."""
    await client.post(PAYMENT_URL, params={"wait": 5}, json=BODY)
    other = await client.post(PAYMENT_URL, params={"wait": 5}, json={**BODY, "sum": 20001})
    assert other.status_code == 422
    assert other.json() == {
        "code": "REQUEST_MISMATCH",
        "message": "sum differs from existing task: existing 20000",
        "existing": {"state": "SUCCESS", "order_id": 109308, "amount": 20000},
    }


async def test_get_unknown_key_is_404(client):
    """Сценарий 4: GET неизвестного ключа → 404 {"code": "NOT_FOUND"}."""
    got = await client.get(f"{PAYMENT_URL}/kiosk_001/1")
    assert got.status_code == 404
    assert got.json() == {"code": "NOT_FOUND"}


async def test_auto_failure_is_declined(client):
    """Сценарий 5а: AUTO_FAILURE → FAILED с status DECLINED, отказ терминала без error_code."""
    set_mode(PAYMENT, ServiceMode.AUTO_FAILURE)
    body = (await client.post(PAYMENT_URL, params={"wait": 5}, json=BODY)).json()
    assert (body["status"], body["state"]) == ("DECLINED", "FAILED")
    assert body["error_code"] is None
    assert body["response_code"] == "ER3"
    assert body["response_message"] == "ОПЕРАЦИЯ ПРЕРВАНА^TERMINATED.JPG~"
    assert body["auth_code"] is None and body["rrn"] is None and body["approved_amount"] is None
    assert body["customer_receipt"] is None and body["merchant_receipt"] is None
    assert body["receipt_available"] is False


async def _press(key: str, outcome: Outcome):
    """Нажатие кнопки MANUAL без Telegram: то же, что делает rb_manual_callback."""
    decision = await wait_until(lambda: payment.engine._manual.get(key))
    assert core.decisions[decision.id] is decision
    return decision, decision.press(outcome)


async def test_manual_unknown_hides_slips(client):
    """Сценарий 5б: исход UNKNOWN (кнопка MANUAL) → слипы и field_90_raw null."""
    set_mode(PAYMENT, ServiceMode.MANUAL)
    post = asyncio.create_task(client.post(PAYMENT_URL, params={"wait": 5}, json=BODY))
    _, refusal = await _press("kiosk_001:payment:109308", Outcome.UNKNOWN)
    assert refusal is None

    response = await post
    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["state"]) == ("UNKNOWN", "UNKNOWN")
    assert body["error_code"] == "DC_NO_RESPONSE"
    assert body["error_message"] == "истёк purchase_http_timeout, ответа нет"
    assert body["field_90_raw"] is None and body["customer_receipt"] is None and body["merchant_receipt"] is None
    assert body["receipt_available"] is False
    assert body["auth_code"] is None and body["rrn"] is None and body["response_code"] is None
    assert body["terminal_id"] == "00092240"


async def test_manual_503_creates_no_task(client):
    """Кнопка 503 до истечения wait: POST отвечает 503 DB_UNAVAILABLE, задачи нет."""
    set_mode(PAYMENT, ServiceMode.MANUAL)
    post = asyncio.create_task(client.post(PAYMENT_URL, params={"wait": 5}, json=BODY))
    _, refusal = await _press("kiosk_001:payment:109308", Outcome.UNAVAILABLE)
    assert refusal is None

    response = await post
    assert response.status_code == 503
    assert response.json() == {"code": "DB_UNAVAILABLE"}
    assert (await client.get(GET_URL)).status_code == 404


async def test_manual_button_after_wait_expired(client):
    """Главный сценарий MANUAL: wait истёк раньше кнопки → 202, задача создана и ждёт;
    503 после этого отклоняется; Success будит GET."""
    set_mode(PAYMENT, ServiceMode.MANUAL)
    posted = await client.post(PAYMENT_URL, params={"wait": 1}, json=BODY)
    assert posted.status_code == 202

    decision, refusal = await _press("kiosk_001:payment:109308", Outcome.UNAVAILABLE)
    assert refusal is not None, "после создания задачи 503 невозможен"
    assert (await client.get(GET_URL)).status_code == 202

    polling = asyncio.create_task(client.get(GET_URL, params={"wait": 5}))
    await asyncio.sleep(0.1)
    assert decision.press(Outcome.SUCCESS) is None
    got = await polling
    assert got.status_code == 200 and got.json()["state"] == "SUCCESS"


async def test_manual_timeout_uses_default_response(client):
    """Нет нажатия за timeout_seconds → default_response сервиса."""
    set_mode(PAYMENT, ServiceMode.MANUAL, timeout_seconds=1, default_response="FAILURE")
    response = await client.post(PAYMENT_URL, params={"wait": 5}, json=BODY)
    assert response.status_code == 200
    assert response.json()["status"] == "DECLINED"


async def test_expired_on_read(client):
    """Сценарий 9а: задача старше RB_PENDING_MAX закрывается при GET как UNKNOWN EXPIRED_ON_READ."""
    settings.payment_pending_max = 0.3
    set_mode(PAYMENT, delay=30)
    assert (await client.post(PAYMENT_URL, params={"wait": 0}, json=BODY)).status_code == 202
    await asyncio.sleep(0.5)

    got = await client.get(GET_URL)
    assert got.status_code == 200
    body = got.json()
    assert (body["status"], body["state"], body["error_code"]) == ("UNKNOWN", "UNKNOWN", "EXPIRED_ON_READ")
    assert body["error_message"] == "отправка в DualConnector начата, результата нет"
    assert body["field_90_raw"] is None and body["customer_receipt"] is None
    assert body["completed_at"] is not None

    # Терминальное состояние не меняется: повторное чтение отдаёт то же тело.
    assert (await client.get(GET_URL)).json() == body


async def test_service_restart_closes_awaiting(client):
    """Сценарий 9б: после рестарта задачи в AWAITING закрыты как UNKNOWN SERVICE_RESTART."""
    set_mode(PAYMENT, delay=30)
    assert (await client.post(PAYMENT_URL, params={"wait": 0}, json=BODY)).status_code == 202

    await rbst.shutdown()   # процесс «умер» вместе с корутиной устройства
    await rbst.startup()    # та же база на диске

    got = await client.get(GET_URL)
    assert got.status_code == 200
    body = got.json()
    assert (body["status"], body["state"], body["error_code"]) == ("UNKNOWN", "UNKNOWN", "SERVICE_RESTART")

    # Повтор POST после рестарта идемпотентен: та же задача, новая не создаётся.
    again = await client.post(PAYMENT_URL, params={"wait": 0}, json=BODY)
    assert again.status_code == 200 and again.json()["payment_id"] == body["payment_id"]


async def test_post_without_wait_is_compat_mode(client):
    """Сценарий 11: без wait при delay больше RB_COMPAT_HOLD_MAX → 200, status AWAITING, state PENDING."""
    settings.compat_hold_max = 0.3
    set_mode(PAYMENT, delay=30)
    started = time.monotonic()
    response = await client.post(PAYMENT_URL, json=BODY)
    assert 0.25 < time.monotonic() - started < 2
    assert response.status_code == 200
    body = response.json()
    assert list(body) == RESPONSE_FIELDS
    assert (body["status"], body["state"]) == ("AWAITING", "PENDING")
    assert body["terminal_id"] == "00092240" and body["amount"] == 20000
    assert body["auth_code"] is None and body["completed_at"] is None and body["receipt_available"] is False


async def test_wait_is_capped_and_returns_202(client):
    """wait больше потолка срезается до RB_WAIT_MAX; не дождался → 202."""
    settings.payment_wait_max = 0.3
    set_mode(PAYMENT, delay=30)
    started = time.monotonic()
    response = await client.post(PAYMENT_URL, params={"wait": 25}, json=BODY)
    assert time.monotonic() - started < 2
    assert response.status_code == 202


async def test_validation_errors_are_400(client):
    """Ошибки формы дают 400 VALIDATION_ERROR, а не 422 FastAPI."""
    schema = await client.post(PAYMENT_URL, params={"wait": 0}, json={"kiosk_id": "kiosk_001", "order_id": 1, "sum": 0})
    assert schema.status_code == 400
    assert schema.json()["code"] == "VALIDATION_ERROR"
    assert schema.json()["detail"][0]["loc"] == ["body", "sum"]

    business = await client.post(PAYMENT_URL, params={"wait": 0}, json={**BODY, "sum": 50})
    assert business.status_code == 400
    assert business.json() == {
        "code": "VALIDATION_ERROR",
        "detail": "Payment amount must be at least 1.00 RUB (100 kopecks)",
    }

    bad_wait = await client.post(PAYMENT_URL, params={"wait": -1}, json=BODY)
    assert bad_wait.status_code == 400 and bad_wait.json()["detail"][0]["loc"] == ["query", "wait"]

    not_json = await client.post(PAYMENT_URL, params={"wait": 0}, content=b"not json")
    assert not_json.status_code == 400

    bad_path = await client.get(f"{PAYMENT_URL}/kiosk_001/abc")
    assert bad_path.status_code == 400 and bad_path.json()["detail"][0]["loc"] == ["path", "order_id"]


async def test_kiosk_list_is_optional(client):
    """Список киосков мок не ведёт; с RB_KIOSK_IDS неизвестный киоск даёт 400, как у шлюза."""
    settings.kiosk_ids = ["kiosk_001"]
    unknown = await client.post(PAYMENT_URL, params={"wait": 0}, json={**BODY, "kiosk_id": "kiosk_777"})
    assert unknown.status_code == 400
    assert unknown.json()["detail"] == "KIOSK ID 'kiosk_777' not found in terminal mapping"
    assert (await client.post(PAYMENT_URL, params={"wait": 5}, json=BODY)).status_code == 200


async def test_status_route(client):
    assert (await client.get("/mocks/RBPayment/status")).json() == {
        "service": "rb_payment", "mode": "AUTO_SUCCESS", "timeout_seconds": 30, "default_response": "SUCCESS",
    }
