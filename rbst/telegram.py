"""Telegram-часть RB-моков: кнопки режима MANUAL и команды /rb_callbacks, /rb_paper.

Всё работает через config bot, как ручной режим старых моков: сообщение с кнопками
уходит в личку админам (TELEGRAM_ADMIN_IDS). Тексты без parse_mode: ключи задач и
коды с подчёркиваниями ломают legacy Markdown.

callback_data кнопок: "rbm:<id решения>:<код>". Префикс не пересекается ни с одним
существующим pattern (manual_, all_, delay_, setdelay_, qr..., service_, mode_).
"""
from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import mocks
from models import ServiceConfig

from rbst.core import ManualDecision, Outcome, decisions
from rbst.db import DbUnavailable
from rbst.settings import settings

_CODES = {
    "S": Outcome.SUCCESS,
    "NP": Outcome.NO_PAPER,
    "F": Outcome.FAILURE,
    "U": Outcome.UNKNOWN,
    "503": Outcome.UNAVAILABLE,
}
_TITLES = {
    Outcome.SUCCESS: "✅ Success",
    Outcome.NO_PAPER: "🧾 Success no paper",
    Outcome.FAILURE: "❌ Failure",
    Outcome.UNKNOWN: "❓ Unknown",
    Outcome.UNAVAILABLE: "🚫 503",
}


def _button(decision: ManualDecision, code: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(_TITLES[_CODES[code]], callback_data=f"rbm:{decision.id}:{code}")


def _keyboard(decision: ManualDecision) -> InlineKeyboardMarkup:
    """RB Payment: Success, Failure, Unknown, 503. RB Fiscal: то же плюс «Success no
    paper» для sell и sellReturn. Кнопки 503 нет, если задача создана сразу (wait=0)."""
    request = decision.request
    rows = [[_button(decision, "S")]]
    if getattr(request, "operation", None) in ("sell", "sellReturn"):
        rows[0].append(_button(decision, "NP"))
    rows.append([_button(decision, "F"), _button(decision, "U")])
    if decision.allow_503:
        rows.append([_button(decision, "503")])
    return InlineKeyboardMarkup(rows)


async def notify_manual(decision: ManualDecision, config: ServiceConfig) -> None:
    """Сообщение с кнопками на один POST в режиме MANUAL."""
    bot_app = mocks._bot_app
    if not bot_app:
        return
    from telegram_bot import TELEGRAM_ADMIN_IDS

    flavor = decision.engine.flavor
    lines = [f"👤 {flavor.label} manual request", f"Key: {decision.request.key.text}"]
    lines += [f"  {name}: {value}" for name, value in flavor.describe(decision.request).items()]
    lines.append(f"\nNo answer in {config.timeout_seconds}s → default {config.default_response}.")
    if decision.allow_503:
        lines.append("503 works only until the kiosk's wait runs out and the task is created.")
    for admin_id in TELEGRAM_ADMIN_IDS:
        try:
            await bot_app.bot.send_message(chat_id=admin_id, text="\n".join(lines), reply_markup=_keyboard(decision))
        except Exception as exc:  # noqa: BLE001
            print(f"❌ Error sending RB manual request to {admin_id}: {exc}")


async def rb_manual_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Нажатие кнопки MANUAL."""
    query = update.callback_query
    parts = query.data.split(":")
    decision = decisions.get(parts[1]) if len(parts) == 3 else None
    outcome = _CODES.get(parts[2]) if len(parts) == 3 else None
    if decision is None or outcome is None:
        await query.answer()
        await query.edit_message_text("⚠️ Request expired or already processed")
        return

    try:
        closed = await decision.closed_state()
    except DbUnavailable:
        closed = None
    if closed is not None:
        # Задачу уже закрыла просрочка или другой запрос: исход не изменить.
        await query.answer()
        await query.edit_message_text(
            f"⚠️ Too late: task is already {closed}\n"
            f"{decision.engine.flavor.label} {decision.request.key.text}")
        return

    refusal = decision.press(outcome)
    if refusal:
        # 503 после создания задачи: нажатие не принимается, остальные кнопки остаются.
        print(f"⚠️ RB manual {decision.request.key.text}: {_TITLES[outcome]} ignored: {refusal}")
        await query.answer(refusal, show_alert=True)
        return
    await query.answer()
    flavor = decision.engine.flavor
    await query.edit_message_text(f"{_TITLES[outcome]}\n{flavor.label} {decision.request.key.text}")


async def rb_callbacks_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Показать, заменить или очистить адреса вебхуков RB-моков (стартовое значение
    из RB_WEBHOOK_URLS). По образцу /callbacks для QR."""
    from telegram_bot import is_admin

    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Access denied")
        return

    if context.args:
        if context.args[0].lower() == "clear":
            settings.webhook_urls = []
            await update.message.reply_text("🗑 RB webhook URLs cleared (polling only).")
            return
        settings.webhook_urls = [u.strip() for u in context.args if u.strip()]
        listed = "\n".join(f"  • {u}" for u in settings.webhook_urls)
        await update.message.reply_text(f"✅ RB webhook URLs set:\n{listed}")
        return

    current = settings.webhook_urls
    listed = "\n".join(f"  • {u}" for u in current) if current else "  (none — polling only)"
    await update.message.reply_text(
        f"🌐 RB webhook URLs\n{listed}\n\n"
        f"Usage:\n"
        f"/rb_callbacks <url1> <url2> — replace list\n"
        f"/rb_callbacks clear — remove all"
    )


async def rb_paper_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Бумага у фискального SUCCESS в автоматических режимах: on (document_printed true)
    или off (document_printed false, сервер киоска делает sellReturn)."""
    from telegram_bot import is_admin

    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Access denied")
        return

    if context.args and context.args[0].lower() in ("on", "off"):
        settings.fiscal_paper = context.args[0].lower() == "on"
    state = "on (document_printed: true)" if settings.fiscal_paper else "off (document_printed: false)"
    await update.message.reply_text(
        f"🧾 RB Fiscal paper: {state}\n\n"
        f"Applies to sell and sellReturn SUCCESS in AUTO_SUCCESS, SEQUENCE and on MANUAL timeout.\n"
        f"Usage: /rb_paper on | /rb_paper off"
    )


def register_rb_handlers(app: Application) -> None:
    """Регистрация на config bot. Вызывается из telegram_bot._register_config_handlers."""
    app.add_handler(CommandHandler("rb_callbacks", rb_callbacks_command))
    app.add_handler(CommandHandler("rb_paper", rb_paper_command))
    app.add_handler(CallbackQueryHandler(rb_manual_callback, pattern="^rbm:"))
