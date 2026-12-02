"""Telegram-часть RB-моков без сети: клавиатуры MANUAL, обработка нажатия, команды,
регистрация хендлеров. Бот не запускается: Update и bot подменены заглушками.
"""
import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.ext import Application, CallbackQueryHandler, CommandHandler

import mocks
import telegram_bot
from models import ServiceMode
from rbst import telegram as rb_telegram
from rbst.settings import FISCAL, PAYMENT, settings
from storage import storage

from conftest import FISCAL_URL, PAYMENT_URL, print_body, sell_body, set_mode, wait_until

ADMIN_ID = 1001
PAYMENT_BODY = {"kiosk_id": "kiosk_001", "order_id": 109308, "sum": 20000}


@pytest.fixture
def bot(monkeypatch):
    """Config bot с перехватом send_message и одним админом."""
    fake = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    monkeypatch.setattr(mocks, "_bot_app", fake)
    monkeypatch.setattr(telegram_bot, "TELEGRAM_ADMIN_IDS", [ADMIN_ID])
    return fake.bot


def _buttons(call) -> dict:
    """Кнопки сообщения: подпись → callback_data."""
    markup = call.kwargs["reply_markup"]
    return {button.text: button.callback_data for row in markup.inline_keyboard for button in row}


async def _manual_message(bot):
    """Сообщение с кнопками (отличается от строк ленты наличием reply_markup)."""
    def find():
        return [call for call in bot.send_message.call_args_list if call.kwargs.get("reply_markup")]
    return (await wait_until(find))[0]


def _press_update(callback_data: str):
    query = SimpleNamespace(data=callback_data, answer=AsyncMock(), edit_message_text=AsyncMock())
    return SimpleNamespace(callback_query=query), query


def _command_update(user_id: int = ADMIN_ID):
    message = SimpleNamespace(reply_text=AsyncMock())
    return SimpleNamespace(effective_user=SimpleNamespace(id=user_id), message=message), message


async def test_payment_manual_message_and_press(client, bot):
    """MANUAL: сообщение уходит админу без parse_mode, кнопка решает исход POST."""
    set_mode(PAYMENT, ServiceMode.MANUAL)
    post = asyncio.create_task(client.post(PAYMENT_URL, params={"wait": 5}, json=PAYMENT_BODY))
    call = await _manual_message(bot)

    assert call.kwargs["chat_id"] == ADMIN_ID
    assert "parse_mode" not in call.kwargs, "ключи с подчёркиваниями ломают Markdown"
    assert "kiosk_001:payment:109308" in call.kwargs["text"]
    buttons = _buttons(call)
    assert list(buttons) == ["✅ Success", "❌ Failure", "❓ Unknown", "🚫 503"]
    assert all(data.startswith("rbm:") and len(data.encode()) <= 64 for data in buttons.values())

    update, query = _press_update(buttons["❌ Failure"])
    await rb_telegram.rb_manual_callback(update, None)
    query.edit_message_text.assert_awaited_once()
    assert (await post).json()["status"] == "DECLINED"

    # Повторное нажатие на уже решённый запрос.
    update, query = _press_update(buttons["✅ Success"])
    await rb_telegram.rb_manual_callback(update, None)
    assert "expired" in query.edit_message_text.await_args.args[0]


async def test_fiscal_keyboards(client, bot):
    """sell: есть «Success no paper»; print: нет. wait=0: кнопки 503 нет, задача уже создана."""
    set_mode(FISCAL, ServiceMode.MANUAL)
    sell = asyncio.create_task(client.post(f"{FISCAL_URL}/sell", params={"wait": 5}, json=sell_body()))
    call = await _manual_message(bot)
    buttons = _buttons(call)
    assert list(buttons) == ["✅ Success", "🧾 Success no paper", "❌ Failure", "❓ Unknown", "🚫 503"]
    update, _ = _press_update(buttons["🧾 Success no paper"])
    await rb_telegram.rb_manual_callback(update, None)
    assert (await sell).json()["document_printed"] is False

    bot.send_message.reset_mock()
    assert (await client.post(f"{FISCAL_URL}/print", params={"wait": 0}, json=print_body())).status_code == 202
    call = await _manual_message(bot)
    assert list(_buttons(call)) == ["✅ Success", "❌ Failure", "❓ Unknown"]


async def test_503_press_after_task_created_is_refused(client, bot):
    """503 после истечения wait: нажатие отклоняется алертом, сообщение с кнопками остаётся."""
    set_mode(PAYMENT, ServiceMode.MANUAL)
    assert (await client.post(PAYMENT_URL, params={"wait": 1}, json=PAYMENT_BODY)).status_code == 202
    buttons = _buttons(await _manual_message(bot))

    update, query = _press_update(buttons["🚫 503"])
    await rb_telegram.rb_manual_callback(update, None)
    assert query.answer.await_args.kwargs.get("show_alert") is True
    query.edit_message_text.assert_not_awaited()

    update, query = _press_update(buttons["✅ Success"])
    await rb_telegram.rb_manual_callback(update, None)
    got = await client.get(f"{PAYMENT_URL}/kiosk_001/109308", params={"wait": 5})
    assert got.json()["state"] == "SUCCESS"


async def test_feed_hides_slips(client, bot):
    """Лента: строка на создание и на исход; у платежа без слипов и field_90_raw."""
    await client.post(PAYMENT_URL, params={"wait": 5}, json=PAYMENT_BODY)
    texts = await wait_until(lambda: [c.kwargs["text"] for c in bot.send_message.call_args_list
                                      if "RB Payment SUCCESS" in c.kwargs["text"]])
    assert "customer_receipt" not in texts[0] and "field_90_raw" not in texts[0]
    assert "auth_code" in texts[0]
    statuses = [entry.status for entry in storage.get_logs(50) if entry.service == PAYMENT]
    assert statuses[-2:] == ["CREATED", "SUCCESS"]
    assert all("_" not in status for status in statuses), "status печатается командой /logs в Markdown"


async def test_rb_callbacks_command():
    settings.webhook_urls = []
    update, message = _command_update()
    await rb_telegram.rb_callbacks_command(
        update, SimpleNamespace(args=["https://a.test/api/v1/edge/webhook", "https://b.test/api/v1/edge/webhook"]))
    assert settings.webhook_urls == ["https://a.test/api/v1/edge/webhook", "https://b.test/api/v1/edge/webhook"]

    update, message = _command_update()
    await rb_telegram.rb_callbacks_command(update, SimpleNamespace(args=[]))
    assert "https://a.test/api/v1/edge/webhook" in message.reply_text.await_args.args[0]

    update, message = _command_update()
    await rb_telegram.rb_callbacks_command(update, SimpleNamespace(args=["clear"]))
    assert settings.webhook_urls == []

    update, message = _command_update(user_id=42)
    await rb_telegram.rb_callbacks_command(update, SimpleNamespace(args=["https://evil.test"]))
    assert settings.webhook_urls == [] and "Access denied" in message.reply_text.await_args.args[0]


async def test_rb_paper_command(monkeypatch):
    monkeypatch.setattr(telegram_bot, "TELEGRAM_ADMIN_IDS", [ADMIN_ID])
    settings.fiscal_paper = True
    update, _ = _command_update()
    await rb_telegram.rb_paper_command(update, SimpleNamespace(args=["off"]))
    assert settings.fiscal_paper is False
    update, _ = _command_update()
    await rb_telegram.rb_paper_command(update, SimpleNamespace(args=["on"]))
    assert settings.fiscal_paper is True


@pytest.fixture(autouse=True)
def _admin(monkeypatch):
    monkeypatch.setattr(telegram_bot, "TELEGRAM_ADMIN_IDS", [ADMIN_ID])


def test_handlers_are_registered_on_config_bot():
    """Старые хендлеры на месте, новые добавлены в конец и не пересекаются с ними."""
    app = Application.builder().token("123456:TEST-TOKEN").build()
    telegram_bot._register_config_handlers(app)
    handlers = app.handlers[0]

    commands = {cmd for h in handlers if isinstance(h, CommandHandler) for cmd in h.commands}
    for old in ("start", "status", "status_detailed", "logs", "help", "config_all", "delay",
                "qr_timeout", "qr_ttl", "callbacks"):
        assert old in commands
    assert {"rb_callbacks", "rb_paper"} <= commands

    patterns = [h.pattern.pattern for h in handlers if isinstance(h, CallbackQueryHandler)]
    assert patterns[-1] == "^rbm:"
    old_patterns = [p for p in patterns if p != "^rbm:"]
    assert old_patterns == ["^all_", "^delay_", "^setdelay_", "^qrtimeout_", "^qrttl_", "^manual_"]
    assert not any(re.match(p, "rbm:0123456789abcdef:S") for p in old_patterns)


def test_labels_and_service_lists():
    assert telegram_bot.service_label("rb_payment") == "RB Payment"
    assert telegram_bot.service_label("rb_fiscal") == "RB Fiscal"
    assert telegram_bot.service_label("qr_first_provider") == "QR"
    assert telegram_bot.service_label("payment") == "PAYMENT"
