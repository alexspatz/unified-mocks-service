"""Лента RB-моков в Telegram под нагрузкой: одно сообщение на событие, пока событий
мало, и сводка, когда их больше, чем Telegram принимает. Бот подменён заглушкой.
"""
import asyncio
import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import RetryAfter

import mocks
import telegram_bot
from rbst import core, feed
from rbst.settings import PAYMENT, settings
from storage import storage

from conftest import wait_until

ADMIN_ID = 1001
DIGEST = re.compile(r"RB feed: (\d+) events?")


@pytest.fixture
async def bot(monkeypatch):
    """Config bot с перехватом send_message, один получатель ленты, чистое состояние ленты."""
    fake = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    monkeypatch.setattr(mocks, "_bot_app", fake)
    monkeypatch.setattr(telegram_bot, "TELEGRAM_ADMIN_IDS", [ADMIN_ID])
    monkeypatch.setattr(storage, "log_chat_id", None)
    settings.reload()
    feed.reset()
    yield fake.bot
    await core.cancel_background()
    feed.reset()
    settings.reload()


def _texts(bot) -> list:
    return [call.kwargs["text"] for call in bot.send_message.call_args_list]


def _accounted(bot) -> int:
    """Сколько событий дошло до Telegram: отдельными сообщениями и внутри сводок."""
    total = 0
    for text in _texts(bot):
        found = DIGEST.search(text)
        total += int(found.group(1)) if found else 1
    return total


def _emit(number: int, status: str = "SUCCESS", title: str = "") -> None:
    feed.emit(PAYMENT, status, title or f"✅ RB Payment {status} kiosk_001:payment:{number}",
              request={"key": number}, response={"state": status, "order_id": number})


async def test_few_events_are_sent_one_by_one_with_their_json(bot):
    for number in (1, 2, 3):
        _emit(number)
    texts = await wait_until(lambda: _texts(bot) if len(_texts(bot)) == 3 else None)
    assert [text.splitlines()[0] for text in texts] == [
        f"✅ RB Payment SUCCESS kiosk_001:payment:{number}" for number in (1, 2, 3)]
    assert all('"order_id"' in text for text in texts), "у одиночного события тело остаётся в сообщении"


async def test_burst_becomes_one_digest_instead_of_a_message_per_event(bot):
    settings.feed_per_minute = 3
    for number in range(100):
        _emit(number, "CREATED")
        _emit(number, "SUCCESS")
    texts = await wait_until(lambda: _texts(bot))
    await asyncio.sleep(0.1)
    assert len(_texts(bot)) == 1, "200 событий разом это одно сообщение, а не 200"
    assert DIGEST.search(texts[0]).group(1) == "200"
    assert "RB Payment CREATED: 100" in texts[0]
    assert "RB Payment SUCCESS: 100" in texts[0]
    assert len(texts[0]) <= 4096, "предел сообщения Telegram"


async def test_digest_names_the_problem_events(bot):
    settings.feed_per_minute = 3
    for number in range(300):
        _emit(number, "WEBHOOK-OK", f"📤 RB Payment webhook kiosk_001:payment:{number}:SUCCESS attempt 1 → HTTP 200")
    _emit(7, "WEBHOOK-FAIL", "⚠️ RB Payment webhook kiosk_001:payment:7:SUCCESS attempt 1 → ConnectError: refused")
    _emit(9, "UNKNOWN", "❓ RB Payment UNKNOWN kiosk_001:payment:9")
    for number in range(300, 600):
        _emit(number, "WEBHOOK-OK", f"📤 RB Payment webhook kiosk_001:payment:{number}:SUCCESS attempt 1 → HTTP 200")
    text = (await wait_until(lambda: _texts(bot)))[0]
    assert DIGEST.search(text).group(1) == "602"
    assert "kiosk_001:payment:7:SUCCESS attempt 1 → ConnectError: refused" in text
    assert "RB Payment UNKNOWN kiosk_001:payment:9" in text
    assert "RB Payment WEBHOOK-FAIL: 1" in text


async def test_only_one_message_is_on_the_wire_at_a_time(bot, monkeypatch):
    """Причина правки: сотни отправок разом занимали весь пул соединений бота."""
    monkeypatch.setattr(feed, "WINDOW", 0.5)
    settings.feed_per_minute = 5
    in_flight, peak = 0, 0

    async def slow_send(**kwargs):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1

    bot.send_message.side_effect = slow_send
    for number in range(120):
        _emit(number)
        await asyncio.sleep(0.002)
    await wait_until(lambda: _accounted(bot) == 120)
    assert peak == 1
    assert len(_texts(bot)) < 20, "120 событий не должны стать 120 сообщениями"


async def test_digests_are_spaced_and_do_not_burn_the_whole_allowance(bot, monkeypatch):
    """Поток при медленном Telegram: сводки идут с шагом WINDOW / per_minute, а не подряд."""
    monkeypatch.setattr(feed, "WINDOW", 4.0)   # 20 сообщений за 4 с: шаг сводок 0,2 с
    settings.feed_per_minute = 20

    async def slow_send(**kwargs):
        await asyncio.sleep(0.02)

    bot.send_message.side_effect = slow_send
    started = time.monotonic()
    for number in range(400):                  # около 0,5 с потока
        _emit(number)
        await asyncio.sleep(0.001)
    await wait_until(lambda: _accounted(bot) == 400)
    # Первое событие отдельно, первая сводка сразу, дальше по одной на шаг 0,2 с.
    allowed = 3 + (time.monotonic() - started) / 0.2
    assert len(_texts(bot)) <= allowed, f"сообщений {len(_texts(bot))}: сводки должны копиться, а не идти подряд"


async def test_flood_control_pauses_the_feed_and_keeps_the_event(bot):
    bot.send_message.side_effect = [RetryAfter(0.05), None]
    _emit(42)
    await wait_until(lambda: len(_texts(bot)) == 2)
    assert "kiosk_001:payment:42" in _texts(bot)[1], "после паузы событие доходит, а не теряется"


async def test_other_send_errors_do_not_stop_the_feed(bot):
    bot.send_message.side_effect = [RuntimeError("network down"), None]
    _emit(1)
    _emit(2)
    await wait_until(lambda: len(_texts(bot)) == 2)
    assert "kiosk_001:payment:2" in _texts(bot)[1]


async def test_zero_per_minute_turns_the_telegram_feed_off(bot):
    settings.feed_per_minute = 0
    _emit(77)
    await asyncio.sleep(0.05)
    assert _texts(bot) == []
    assert storage.get_logs(1)[0].response["order_id"] == 77, "в общий буфер логов событие всё равно пишется"


def test_feed_rate_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("RB_FEED_PER_MINUTE", "6")
    settings.reload()
    assert settings.feed_per_minute == 6
    monkeypatch.setenv("RB_FEED_PER_MINUTE", "many")
    settings.reload()
    assert settings.feed_per_minute == 20
    monkeypatch.delenv("RB_FEED_PER_MINUTE")
    settings.reload()
    assert settings.feed_per_minute == 20
