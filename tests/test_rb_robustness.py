"""Устойчивость RB-моков: недоступная база, неизменность терминального состояния,
нестандартный ввод, режимы SEQUENCE и MANUAL в гонках, потолки wait.
"""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import mocks
import rbst
import telegram_bot
from models import SequenceConfig, ServiceMode
from rbst import db, fiscal, payment
from rbst import telegram as rb_telegram
from rbst.core import Outcome
from rbst.db import utcnow
from rbst.settings import FISCAL, PAYMENT, settings
from storage import storage

from conftest import FISCAL_URL, PAYMENT_URL, POSTGRES_URL, print_body, sell_body, set_mode, wait_until

BODY = {"kiosk_id": "kiosk_001", "order_id": 109308, "sum": 20000}
GET_URL = f"{PAYMENT_URL}/kiosk_001/109308"


# --- терминальное состояние не меняется ---------------------------------------------

async def test_terminal_state_never_changes(client):
    """Два претендента на одну задачу: просрочка закрыла её раньше «устройства».
    Опоздавший исход устройства не должен ничего менять."""
    settings.payment_pending_max = 0.2
    set_mode(PAYMENT, delay=0.6)
    assert (await client.post(PAYMENT_URL, params={"wait": 0}, json=BODY)).status_code == 202
    await asyncio.sleep(0.3)
    expired = (await client.get(GET_URL)).json()
    assert expired["error_code"] == "EXPIRED_ON_READ"

    await asyncio.sleep(0.6)   # «устройство» доработало и попыталось записать SUCCESS
    assert (await client.get(GET_URL)).json() == expired

    # То же прямым вызовом: второй finalize по закрытой задаче ничего не пишет.
    row = await payment.engine.find(payment.payment_key("kiosk_001", 109308))
    values = payment.flavor.outcome_values(row, Outcome.SUCCESS, utcnow())
    assert await payment.engine.finalize(row, values) is None
    assert (await client.get(GET_URL)).json() == expired


async def test_completed_at_is_not_before_send_mark(client):
    """При нулевой задержке результат не может оказаться раньше отметки отправки."""
    body = (await client.post(PAYMENT_URL, params={"wait": 5}, json=BODY)).json()
    assert body["payment_date"] < body["send_attempted_at"] <= body["completed_at"]


# --- просрочка и сверка повтора на POST ---------------------------------------------

async def test_post_applies_expiry_rule(client):
    """Правило просрочки применяет и POST, не только GET."""
    settings.payment_pending_max = 0.2
    set_mode(PAYMENT, delay=30)
    assert (await client.post(PAYMENT_URL, params={"wait": 0}, json=BODY)).status_code == 202
    await asyncio.sleep(0.4)
    # Просроченную задачу POST закрывает сразу, до ожидания: с wait=5 ответ мгновенный.
    started = time.monotonic()
    again = await client.post(PAYMENT_URL, params={"wait": 5}, json=BODY)
    assert time.monotonic() - started < 1.5
    assert again.status_code == 200
    assert again.json()["error_code"] == "EXPIRED_ON_READ"


async def test_mismatch_on_pending_task(client):
    """422 выдаётся и по задаче в AWAITING: existing.state равен PENDING."""
    set_mode(PAYMENT, delay=30)
    await client.post(PAYMENT_URL, params={"wait": 0}, json=BODY)
    other = await client.post(PAYMENT_URL, params={"wait": 0}, json={**BODY, "sum": 20001})
    assert other.status_code == 422
    assert other.json()["existing"] == {"state": "PENDING", "order_id": 109308, "amount": 20000}


async def test_get_wait_is_capped(client):
    """Потолок wait действует и на GET: платёж RB_WAIT_MAX, фискальный RB_FISCAL_WAIT_MAX."""
    settings.payment_wait_max = 0.3
    settings.fiscal_wait_max = 0.3
    set_mode(PAYMENT, delay=30)
    set_mode(FISCAL, delay=30)
    await client.post(PAYMENT_URL, params={"wait": 0}, json=BODY)
    await client.post(f"{FISCAL_URL}/sell", params={"wait": 0}, json=sell_body())

    started = time.monotonic()
    assert (await client.get(GET_URL, params={"wait": 25})).status_code == 202
    assert (await client.get(f"{FISCAL_URL}/sell/kiosk_001/131170", params={"wait": 25})).status_code == 202
    assert time.monotonic() - started < 3


# --- режимы ----------------------------------------------------------------------

async def test_sequence_mode(client):
    """SEQUENCE: исходы идут из очереди сервиса, один элемент на задачу."""
    set_mode(PAYMENT, ServiceMode.SEQUENCE, sequence_config=SequenceConfig(success_count=1, failure_count=2))
    states = []
    for order_id in (1, 2, 3):
        response = await client.post(PAYMENT_URL, params={"wait": 5}, json={**BODY, "order_id": order_id})
        states.append(response.json()["state"])
    assert sorted(states) == ["FAILED", "FAILED", "SUCCESS"]


async def test_sequence_is_not_consumed_by_race_losers(client):
    """Пять одинаковых POST создают одну задачу и берут из очереди один элемент."""
    config = set_mode(PAYMENT, ServiceMode.SEQUENCE, delay=0.2,
                      sequence_config=SequenceConfig(success_count=3, failure_count=3))
    before = len(config.sequence_config.remaining)
    responses = await asyncio.gather(*[client.post(PAYMENT_URL, params={"wait": 5}, json=BODY) for _ in range(5)])
    assert len({r.json()["payment_id"] for r in responses}) == 1
    assert len(storage.get_config(PAYMENT).sequence_config.remaining) == before - 1


async def test_manual_timeout_default_success(client):
    """Таймаут MANUAL с default_response SUCCESS и с OK (его ставит /config) даёт успех."""
    set_mode(PAYMENT, ServiceMode.MANUAL, timeout_seconds=1, default_response="SUCCESS")
    assert (await client.post(PAYMENT_URL, params={"wait": 5}, json=BODY)).json()["state"] == "SUCCESS"
    set_mode(FISCAL, ServiceMode.MANUAL, timeout_seconds=1, default_response="OK")
    sell = (await client.post(f"{FISCAL_URL}/sell", params={"wait": 5}, json=sell_body())).json()
    assert sell["state"] == "SUCCESS" and sell["document_printed"] is True


@pytest.fixture
def bot(monkeypatch):
    fake = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    monkeypatch.setattr(mocks, "_bot_app", fake)
    monkeypatch.setattr(telegram_bot, "TELEGRAM_ADMIN_IDS", [1001])
    return fake.bot


def _manual_messages(bot):
    return [call for call in bot.send_message.call_args_list if call.kwargs.get("reply_markup")]


async def test_two_posts_share_one_manual_decision(client, bot):
    """Повторный POST того же ключа, пока оператор думает: одно решение, одно сообщение,
    одна задача на оба ответа."""
    set_mode(PAYMENT, ServiceMode.MANUAL)
    first = asyncio.create_task(client.post(PAYMENT_URL, params={"wait": 5}, json=BODY))
    decision = await wait_until(lambda: payment.engine._manual.get("kiosk_001:payment:109308"))
    second = asyncio.create_task(client.post(PAYMENT_URL, params={"wait": 5}, json=BODY))
    await asyncio.sleep(0.2)
    assert payment.engine._manual["kiosk_001:payment:109308"] is decision
    assert len(_manual_messages(bot)) == 1

    decision.press(Outcome.SUCCESS)
    one, two = await first, await second
    assert one.status_code == two.status_code == 200
    assert one.json()["payment_id"] == two.json()["payment_id"]
    await wait_until(lambda: not payment.engine._manual)   # решение закрыто и убрано


async def test_late_manual_press_is_reported(client, bot):
    """Кнопка нажата после того, как задачу закрыла просрочка: исход не меняется,
    оператор видит «Too late», а не подтверждение."""
    settings.fiscal_pending_max = 0.2
    set_mode(FISCAL, ServiceMode.MANUAL)
    assert (await client.post(f"{FISCAL_URL}/sell", params={"wait": 0}, json=sell_body())).status_code == 202
    await asyncio.sleep(0.4)
    expired = (await client.get(f"{FISCAL_URL}/sell/kiosk_001/131170")).json()
    assert expired["error_code"] == "EXPIRED_ON_READ"

    message = (await wait_until(lambda: _manual_messages(bot)))[0]
    success = next(button.callback_data for row in message.kwargs["reply_markup"].inline_keyboard
                   for button in row if button.text == "✅ Success")
    query = SimpleNamespace(data=success, answer=AsyncMock(), edit_message_text=AsyncMock())
    await rb_telegram.rb_manual_callback(SimpleNamespace(callback_query=query), None)
    assert "Too late" in query.edit_message_text.await_args.args[0]
    assert (await client.get(f"{FISCAL_URL}/sell/kiosk_001/131170")).json() == expired


# --- нестандартный ввод: 400, а не 500 -------------------------------------------------

async def test_odd_input_is_400_not_500(client):
    huge = 2 ** 63
    cases = [
        client.post(PAYMENT_URL, params={"wait": 0}, json={**BODY, "order_id": huge}),
        client.get(f"{PAYMENT_URL}/kiosk_001/{huge}"),
        client.post(PAYMENT_URL, params={"wait": 0}, content=b'{"kiosk_id":"k1","order_id":14,"sum":NaN}'),
        client.post(PAYMENT_URL, params={"wait": 0}, content=b'{"kiosk_id":"k1","order_id":1e999,"sum":100}'),
        client.post(PAYMENT_URL, params={"wait": 0}, content=b'{"kiosk_id":"\\ud800","order_id":1,"sum":100}'),
        client.post(f"{FISCAL_URL}/sell", params={"wait": 0}, json=sell_body(order_id=huge)),
        client.get(f"{FISCAL_URL}/sell/kiosk_001/{huge}"),
        client.get(f"{FISCAL_URL}/print/kiosk_001/SlipAndPINCode/{huge}"),
        client.post(f"{FISCAL_URL}/sell", params={"wait": 0}, json=sell_body(kiosk_id="k" * 300)),
        client.post(f"{FISCAL_URL}/sell", params={"wait": 0}, json=sell_body(kiosk_id="k\x00")),
        client.post(f"{FISCAL_URL}/print", params={"wait": 0}, json={**print_body(), "object_id": huge}),
    ]
    for response in await asyncio.gather(*cases):
        assert response.status_code == 400, (response.request.url, response.status_code, response.text)
        assert response.json()["code"] == "VALIDATION_ERROR"


async def test_infinite_receipt_sum_is_rejected(client):
    """Infinity и переполнение суммы чека: 400, задача не создаётся, логи остаются читаемыми."""
    payload = ('{"kiosk_id":"kiosk_001","order_id":131170,"payload":{"taxationType":"osn","orderNumber":"131170",'
               '"items":[{"name":"x"}],"payments":[%s]}}')
    for payments in ('{"type":"cash","sum":1e999}', '{"type":"cash","sum":1e308},{"type":"cash","sum":1e308}'):
        response = await client.post(f"{FISCAL_URL}/sell", params={"wait": 0}, content=(payload % payments).encode())
        assert response.status_code == 400, response.text
    assert (await client.get("/mocks/RBFiscal/tasks")).json() == {"tasks": []}
    assert (await client.get("/mocks/logs")).status_code == 200


async def test_impossible_path_is_404(client):
    """NUL и слишком длинный kiosk_id в пути GET: такой задачи быть не может, 404."""
    assert (await client.get(f"{PAYMENT_URL}/k%00/1")).status_code == 404
    assert (await client.get(f"{PAYMENT_URL}/{'k' * 300}/1")).status_code == 404
    assert (await client.get(f"{FISCAL_URL}/sell/k%00/1")).status_code == 404
    assert (await client.get(f"{FISCAL_URL}/print/kiosk_001/Slip%00/1")).status_code == 404


# --- база недоступна -------------------------------------------------------------------

async def test_database_unavailable_gives_503_and_old_routes_live(client, tmp_path):
    """База не поднялась на старте: RB-маршруты отвечают 503 DB_UNAVAILABLE, старые
    маршруты работают, сервис не падает. База вернулась: RB-маршруты оживают сами."""
    await rbst.shutdown()
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x")
    good_url = settings.database_url
    settings.database_url = f"sqlite+aiosqlite:///{blocker}/sub/rb.db"   # каталог создать нельзя
    await rbst.startup()                                               # не бросает
    assert not db.is_started()

    for response in (
        await client.post(PAYMENT_URL, params={"wait": 0}, json=BODY),
        await client.get(GET_URL),
        await client.post(f"{FISCAL_URL}/sell", params={"wait": 0}, json=sell_body()),
        await client.get(f"{FISCAL_URL}/print/kiosk_001/SlipAndPINCode/1"),
        await client.get("/mocks/RBPayment/tasks"),
    ):
        assert response.status_code == 503 and response.json() == {"code": "DB_UNAVAILABLE"}

    assert (await client.get("/mocks/RBPayment/status")).status_code == 200
    old = await client.post("/mocks/payment", json={"kiosk_id": "kiosk_001", "order_id": 42, "sum": 20000})
    assert old.status_code == 200 and old.json()["status"] == "SUCCESS"
    # Ошибка формы остаётся 400 и без базы: до базы запрос не доходит.
    assert (await client.post(PAYMENT_URL, params={"wait": 0}, json={})).status_code == 400

    # База «вернулась»: следующая попытка по запросу поднимает её без рестарта сервиса.
    db._url = good_url
    db._last_attempt = 0.0
    assert (await client.post(PAYMENT_URL, params={"wait": 5}, json=BODY)).status_code == 200


@pytest.mark.skipif(bool(POSTGRES_URL), reason="сценарий про файл SQLite")
async def test_lost_connection_is_503(client, monkeypatch):
    """Ошибка связи с базой посреди работы превращается в 503, а не в 500."""
    from sqlalchemy.exc import OperationalError

    async def broken(*args, **kwargs):
        raise OperationalError("select 1", {}, Exception("connection lost"))

    monkeypatch.setattr("sqlalchemy.ext.asyncio.AsyncSession.execute", broken)
    response = await client.get(GET_URL)
    assert response.status_code == 503 and response.json() == {"code": "DB_UNAVAILABLE"}


def test_url_normalisation():
    assert db.normalize_url("postgres://u:p@h:5432/d") == "postgresql+asyncpg://u:p@h:5432/d"
    assert db.normalize_url("postgresql://u:p@h/d?sslmode=require") == "postgresql+asyncpg://u:p@h/d?ssl=require"
    assert db.normalize_url("sqlite:///./x.db") == "sqlite+aiosqlite:///./x.db"
    assert db.normalize_url("sqlite+aiosqlite:///./x.db") == "sqlite+aiosqlite:///./x.db"


# --- Telegram: новые сервисы в старых меню -----------------------------------------------

def _keyboard_data(call) -> list:
    markup = call.kwargs["reply_markup"]
    return [button.callback_data for row in markup.inline_keyboard for button in row]


async def test_rb_services_in_config_delay_and_config_all(monkeypatch):
    monkeypatch.setattr(telegram_bot, "TELEGRAM_ADMIN_IDS", [1001])
    user = SimpleNamespace(id=1001)

    message = SimpleNamespace(reply_text=AsyncMock())
    await telegram_bot.config_start(SimpleNamespace(effective_user=user, callback_query=None, message=message), None)
    data = _keyboard_data(message.reply_text.await_args)
    assert data[:5] == ["service_payment", "service_qr_first_provider", "service_fiscal",
                        "service_printer", "service_kds"], "старые пункты на своих местах"
    assert data[5:] == ["service_rb_payment", "service_rb_fiscal", "cancel"]

    message = SimpleNamespace(reply_text=AsyncMock())
    await telegram_bot.delay_command(SimpleNamespace(effective_user=user, callback_query=None, message=message), None)
    data = _keyboard_data(message.reply_text.await_args)
    assert "delay_rb_payment" in data and "delay_rb_fiscal" in data
    assert "RB Payment" in message.reply_text.await_args.args[0]

    for service in (PAYMENT, FISCAL, "payment"):
        set_mode(service, ServiceMode.AUTO_SUCCESS)
    query = SimpleNamespace(data="all_AUTO_FAILURE", answer=AsyncMock(), edit_message_text=AsyncMock())
    await telegram_bot.config_all_callback(SimpleNamespace(callback_query=query), None)
    assert storage.get_config(PAYMENT).mode == storage.get_config(FISCAL).mode == ServiceMode.AUTO_FAILURE
    assert storage.get_config("payment").mode == ServiceMode.AUTO_FAILURE

    query = SimpleNamespace(data="setdelay_5", answer=AsyncMock(), edit_message_text=AsyncMock())
    await telegram_bot.setdelay_callback(SimpleNamespace(callback_query=query), SimpleNamespace(user_data={}))
    assert storage.get_config(PAYMENT).delay_seconds == storage.get_config(FISCAL).delay_seconds == 5

    # Диалог /config для нового сервиса: service_rb_fiscal → rb_fiscal → режим применён.
    context = SimpleNamespace(user_data={})
    query = SimpleNamespace(data="service_rb_fiscal", answer=AsyncMock(), edit_message_text=AsyncMock())
    await telegram_bot.select_service(SimpleNamespace(callback_query=query), context)
    assert context.user_data["selected_service"] == "rb_fiscal"
    assert "RB Fiscal" in query.edit_message_text.await_args.args[0]
    query = SimpleNamespace(data="mode_MANUAL", answer=AsyncMock(), edit_message_text=AsyncMock())
    await telegram_bot.select_mode(SimpleNamespace(callback_query=query), context)
    assert storage.get_config(FISCAL).mode == ServiceMode.MANUAL

    for service in ("payment", "qr_first_provider", "fiscal", "kds", "printer"):
        set_mode(service, ServiceMode.AUTO_SUCCESS)
    storage.configs["kds"].default_response = "OK"
