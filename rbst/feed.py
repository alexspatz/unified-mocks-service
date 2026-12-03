"""Лента событий RB-моков: запись в общий буфер логов (GET /mocks/logs, /logs)
и строка в Telegram, в лог-канал или в личку админам, как у остальных моков.

Сообщения в Telegram уходят простым текстом без parse_mode: ключи и коды с
подчёркиваниями (rb_payment, EXPIRED_ON_READ) ломают legacy Markdown. По той же
причине поле status записи лога не содержит подчёркиваний: команда /logs
печатает его в Markdown.

Под нагрузкой лента не шлёт сообщение на каждое событие. Telegram принимает от
бота около 20 сообщений в минуту в один чат, а у бота 256 соединений на всё:
сотни отправок разом занимали весь пул, и вместе с лентой переставали уходить
кнопки MANUAL и ответы на /config. Поэтому отправляет одна корутина, по одному
сообщению за раз и не чаще RB_FEED_PER_MINUTE в минуту. Пока событий мало, каждое
уходит отдельным сообщением с телом, как раньше. Когда их больше, чем можно
отправить по одному, всё накопившееся уходит одной сводкой: счётчики по видам
событий, строки проблемных и последних событий. В логе сервиса (stdout) и в
буфере /mocks/logs каждое событие остаётся отдельной строкой.
"""
from __future__ import annotations

import asyncio
import json
import time
from collections import Counter, deque
from typing import Deque, List, Optional, Tuple

from telegram.error import RetryAfter

import mocks
from models import LogEntry
from storage import storage

from rbst.db import utcnow
from rbst.settings import FISCAL, PAYMENT, settings

STATE_EMOJI = {"SUCCESS": "✅", "FAILED": "❌", "UNKNOWN": "❓", "PENDING": "⏳"}

_TELEGRAM_LIMIT = 3800  # предел сообщения Telegram 4096 символов

# Окно, на которое приходится settings.feed_per_minute сообщений, секунды.
WINDOW = 60.0
# Столько событий ждут отправки с телом; сверх этого они сразу идут в сводку.
QUEUE_LIMIT = 100
# Сколько строк проблемных и последних событий помнит сводка.
DIGEST_LINES = 12

_LABELS = {PAYMENT: "RB Payment", FISCAL: "RB Fiscal"}
# События, которые в сводке показываются строкой, а не только числом.
_PROBLEMS = {"FAILED", "UNKNOWN", "MISMATCH", "NOSALE", "UNAVAILABLE", "WEBHOOK-FAIL", "IGNORED"}


class _Bucket:
    """Ведро жетонов: в запасе до per_minute сообщений, пополнение per_minute за WINDOW."""

    def __init__(self, per_minute: int):
        self.capacity = float(per_minute)
        self.rate = per_minute / WINDOW
        self.tokens = self.capacity
        self.stamp = time.monotonic()

    def available(self) -> int:
        now = time.monotonic()
        self.tokens = min(self.capacity, self.tokens + (now - self.stamp) * self.rate)
        self.stamp = now
        return int(self.tokens)

    async def take(self) -> None:
        while self.available() < 1:
            await asyncio.sleep((1 - self.tokens) / self.rate)
        self.tokens -= 1


class _Digest:
    """Сводка событий, которые не ушли отдельными сообщениями. Память не растёт с
    числом событий: счётчики и два коротких списка строк."""

    def __init__(self) -> None:
        self.total = 0
        self.counts: Counter = Counter()
        self.problem_count = 0
        self.problems: Deque[str] = deque(maxlen=DIGEST_LINES)
        self.latest: Deque[str] = deque(maxlen=DIGEST_LINES)
        self.since = time.monotonic()

    def add(self, service: str, status: str, title: str) -> None:
        if not self.total:
            self.since = time.monotonic()
        self.total += 1
        self.counts[f"{_LABELS.get(service, service)} {status}"] += 1
        if status in _PROBLEMS:
            self.problem_count += 1
            self.problems.append(title)
        else:
            self.latest.append(title)

    def absorb(self, later: "_Digest") -> None:
        """Дописать события, пришедшие позже: сводка не ушла, её надо отправить снова."""
        if not self.total:
            self.since = later.since
        self.total += later.total
        self.counts += later.counts
        self.problem_count += later.problem_count
        self.problems.extend(later.problems)
        self.latest.extend(later.latest)

    def render(self) -> str:
        seconds = max(time.monotonic() - self.since, 0.0)
        lines = [f"📊 RB feed: {self.total} event{'' if self.total == 1 else 's'} in {seconds:.0f} s, "
                 f"too many to send one by one"]
        lines += [f"{name}: {count}" for name, count in sorted(self.counts.items())]
        if self.problems:
            lines.append(f"\nProblems, last {len(self.problems)} of {self.problem_count}:")
            lines += [line[:150] for line in self.problems]
        if self.latest:
            lines.append("\nLatest of the rest:")
            lines += [line[:150] for line in self.latest]
        lines.append("\nEvery event: service log, /logs, GET /mocks/RBPayment/tasks, /mocks/RBFiscal/tasks")
        return "\n".join(lines)


_Event = Tuple[str, str, str, str]  # service, status, title, text

_queue: Deque[_Event] = deque()
_digest = _Digest()
_bucket: Optional[_Bucket] = None
_sender: Optional[asyncio.Task] = None
_digest_not_before = 0.0  # time.monotonic(), раньше которого следующая сводка не уходит


def reset() -> None:
    """Забыть неотправленное. Вызывается на остановке сервиса."""
    global _digest, _bucket, _sender, _digest_not_before
    _queue.clear()
    _digest = _Digest()
    _bucket = None
    _sender = None
    _digest_not_before = 0.0


def _fold_queue() -> None:
    while _queue:
        service, status, title, _ = _queue.popleft()
        _digest.add(service, status, title)


async def _deliver(text: str) -> float:
    """Одно сообщение всем получателям ленты. Возвращает паузу, которую попросил
    Telegram (flood control), или 0."""
    bot_app = mocks._bot_app
    if not bot_app:
        return 0.0
    pause = 0.0
    for target in mocks._log_targets():
        try:
            await bot_app.bot.send_message(chat_id=target, text=text[:_TELEGRAM_LIMIT])
        except RetryAfter as exc:
            pause = max(pause, float(exc.retry_after))
        except Exception as exc:  # noqa: BLE001
            print(f"Error sending RB log to {target}: {exc}")
    return pause


async def _send_loop() -> None:
    """Единственный отправитель ленты: одно сообщение за раз, в темпе ведра."""
    global _digest, _bucket, _digest_not_before
    while _queue or _digest.total:
        per_minute = settings.feed_per_minute
        if per_minute <= 0:
            reset()
            return
        if _bucket is None or _bucket.capacity != per_minute:
            _bucket = _Bucket(per_minute)
        await _bucket.take()
        # Сводка: она уже копится, или очередь не отправить по одному прямо сейчас.
        if _digest.total or len(_queue) - 1 > _bucket.available():
            _fold_queue()
            # Сводки идут с шагом, а не подряд: иначе поток за секунды тратит весь
            # запас сообщений на мелкие сводки. События за время паузы копятся в ней же.
            gap = _digest_not_before - time.monotonic()
            if gap > 0:
                await asyncio.sleep(gap)
            sent, _digest = _digest, _Digest()
            _digest_not_before = time.monotonic() + WINDOW / per_minute
            pause = await _deliver(sent.render())
            if pause:
                sent.absorb(_digest)
                _digest = sent
        else:
            service, status, title, text = _queue.popleft()
            pause = await _deliver(text)
            if pause:
                _digest.add(service, status, title)
        if pause:
            print(f"⚠️ RB feed: Telegram flood control, pausing for {pause:.0f} s")
            await asyncio.sleep(pause)


def _enqueue(event: _Event) -> None:
    global _sender
    from rbst.core import spawn

    # Сводка уже копится или только что ушла: поток ещё идёт, событие пойдёт в следующую.
    if _digest.total or time.monotonic() < _digest_not_before:
        _digest.add(*event[:3])
    else:
        _queue.append(event)
        if len(_queue) > QUEUE_LIMIT:
            _fold_queue()
    if _sender is None or _sender.done():
        _sender = spawn(_send_loop())


def emit(service: str, status: str, title: str,
         request: Optional[dict] = None, response: Optional[dict] = None) -> None:
    """Одно событие ленты. Не ждёт Telegram: отправка идёт фоновой корутиной."""
    config = storage.get_config(service)
    storage.add_log(LogEntry(
        timestamp=utcnow().isoformat(),
        service=service,
        request=request or {},
        response=response or {},
        mode=config.mode.value if config else "",
        status=status,
    ))
    print(title)
    if settings.feed_per_minute <= 0 or not mocks._bot_app:
        return
    text = title
    if response:
        text += "\n" + json.dumps(response, ensure_ascii=False, indent=2, default=str)
    _enqueue((service, status, title, text))
