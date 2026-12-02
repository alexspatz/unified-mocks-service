import os
import asyncio
from typing import Optional
from datetime import datetime, timezone
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
    ConversationHandler
)
from models import ServiceMode, ServiceConfig, SequenceConfig
from storage import storage

# Environment variables
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")  # legacy single-bot token (fallback)
TELEGRAM_ADMIN_IDS = [int(id.strip()) for id in os.getenv("TELEGRAM_ADMIN_IDS", "").split(",") if id.strip()]
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

# Three-entity model (all optional; falls back to the single TELEGRAM_BOT_TOKEN):
#   - Config bot: commands + posts the activity/QR-payload feed to the log channel.
#   - Approve bot: the QR deep link points here; DMs the tester Approve/Decline.
#   - Log channel: receives the feed (config bot must be an admin of it).
TELEGRAM_CONFIG_BOT_TOKEN = os.getenv("TELEGRAM_CONFIG_BOT_TOKEN") or TELEGRAM_BOT_TOKEN
TELEGRAM_APPROVE_BOT_TOKEN = os.getenv("TELEGRAM_APPROVE_BOT_TOKEN") or TELEGRAM_CONFIG_BOT_TOKEN
# Anyone may tap Approve/Decline (true "user emulation") vs. admins only.
TELEGRAM_APPROVE_OPEN = os.getenv("TELEGRAM_APPROVE_OPEN", "false").lower() == "true"

# Conversation states
SELECT_SERVICE, SELECT_MODE, INPUT_SEQUENCE = range(3)


def is_admin(user_id: int) -> bool:
    return user_id in TELEGRAM_ADMIN_IDS


# Display names for service keys. Keys with underscores (e.g. "qr_first_provider")
# break legacy Telegram Markdown when interpolated as-is, so map them to safe labels.
SERVICE_LABELS = {"qr_first_provider": "QR", "rb_payment": "RB Payment", "rb_fiscal": "RB Fiscal"}


def service_label(service: str) -> str:
    """Markdown-safe display name for a service key."""
    return SERVICE_LABELS.get(service, service.upper())


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start command handler. Doubles as the QR deep-link approval screen:
    scanning a QR opens `https://t.me/<bot>?start=<payment_id>`, which lands here
    with the payment id as the deep-link payload."""
    # Deep-link payload present -> QR payment approval flow.
    if context.args:
        await qr_deeplink_approve(update, context, context.args[0])
        return

    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Access denied")
        return

    await update.message.reply_text(
        "🤖 *Unified Mocks Service*\n\n"
        "Available commands:\n"
        "/status - Service status\n"
        "/status\\_detailed - Detailed status\n"
        "/config - Configure services\n"
        "/config\\_all - Configure all services\n"
        "/delay - Response delay\n"
        "/qr\\_timeout - QR confirmation timeout\n"
        "/qr\\_ttl - QR record retention\n"
        "/callbacks - Kiosk callback URLs\n"
        "/rb\\_callbacks - RB webhook URLs\n"
        "/rb\\_paper - RB Fiscal paper on/off\n"
        "/logs - View recent logs\n"
        "/help - Help",
        parse_mode="Markdown"
    )


async def qr_deeplink_approve(update: Update, context: ContextTypes.DEFAULT_TYPE, payment_id: str):
    """Render the Approve/Decline screen for a pending QR payment (from a scanned QR)."""
    rec = storage.qr_payments.get(payment_id)
    if not rec:
        await update.message.reply_text("⚠️ QR payment not found or expired.")
        return
    if rec["status"] != "pending":
        await update.message.reply_text(f"ℹ️ Payment already *{rec['status']}*.", parse_mode="Markdown")
        return
    if not (TELEGRAM_APPROVE_OPEN or is_admin(update.effective_user.id)):
        await update.message.reply_text("⛔ Only admins can confirm payments.")
        return

    amount = rec["amount"]
    order_line = f"\nOrder: `{rec['order_id']}`" if rec.get("order_id") else ""
    keyboard = [[
        InlineKeyboardButton("✅ Approve", callback_data=f"qrok_{payment_id}"),
        InlineKeyboardButton("❌ Decline", callback_data=f"qrno_{payment_id}"),
    ]]
    await update.message.reply_text(
        f"📲 *QR Payment*\n`{payment_id}`\n"
        f"Sum: *{amount['value']} {amount['currency']}*{order_line}\n\n"
        f"Approve or decline:",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="Markdown",
    )


async def qr_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle the Approve/Decline tap from a QR deep-link screen."""
    query = update.callback_query
    await query.answer()

    action, payment_id = query.data.split("_", 1)
    rec = storage.qr_payments.get(payment_id)
    if not rec or rec["status"] != "pending":
        await query.edit_message_text("⚠️ Payment no longer pending.")
        return

    from mocks import resolve_qr_payment
    if action == "qrok":
        await resolve_qr_payment(payment_id, "succeeded")
        await query.edit_message_text(f"✅ Approved payment\n`{payment_id}`", parse_mode="Markdown")
    else:
        await resolve_qr_payment(payment_id, "canceled", "general_decline")
        await query.edit_message_text(f"❌ Declined payment\n`{payment_id}`", parse_mode="Markdown")


async def qr_timeout_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Configure the QR confirmation timeout (seconds)."""
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Access denied")
        return
    keyboard = [[
        InlineKeyboardButton("10s", callback_data="qrtimeout_10"),
        InlineKeyboardButton("20s", callback_data="qrtimeout_20"),
        InlineKeyboardButton("30s", callback_data="qrtimeout_30"),
        InlineKeyboardButton("41s", callback_data="qrtimeout_41"),
        InlineKeyboardButton("60s", callback_data="qrtimeout_60"),
    ]]
    await update.message.reply_text(
        f"⏳ *QR Manual Confirmation Timeout*\n\n"
        f"Current: *{storage.qr_confirmation_timeout}s*\n"
        f"*MANUAL mode only* — how long to wait for Approve/Decline before the QR payment "
        f"auto-declines (`expired_on_confirmation`).\n"
        f"For AUTO/SEQUENCE timing use /delay → QR.\n\nSelect:",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="Markdown",
    )


async def qr_timeout_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Apply the selected QR confirmation timeout."""
    query = update.callback_query
    await query.answer()
    seconds = int(query.data.replace("qrtimeout_", ""))
    storage.qr_confirmation_timeout = seconds
    await query.edit_message_text(
        f"✅ QR confirmation timeout set to *{seconds}s*", parse_mode="Markdown"
    )


async def qr_ttl_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Configure how long a QR payment/refund stays in memory (queryable + refundable)."""
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Access denied")
        return
    keyboard = [[
        InlineKeyboardButton("1 min", callback_data="qrttl_60"),
        InlineKeyboardButton("2 min", callback_data="qrttl_120"),
        InlineKeyboardButton("5 min", callback_data="qrttl_300"),
    ], [
        InlineKeyboardButton("10 min", callback_data="qrttl_600"),
        InlineKeyboardButton("30 min", callback_data="qrttl_1800"),
    ]]
    cur = storage.qr_record_ttl
    await update.message.reply_text(
        f"🗄 *QR Record Retention*\n\n"
        f"Current: *{cur}s* ({cur // 60}m {cur % 60}s)\n"
        f"How long a QR payment stays queryable *and refundable* in memory before it is "
        f"purged (no DB). Never shorter than the active timer + poll window.\n\nSelect:",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="Markdown",
    )


async def qr_ttl_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Apply the selected QR record retention."""
    query = update.callback_query
    await query.answer()
    seconds = int(query.data.replace("qrttl_", ""))
    storage.qr_record_ttl = seconds
    await query.edit_message_text(
        f"✅ QR record retention set to *{seconds}s* ({seconds // 60}m)",
        parse_mode="Markdown",
    )


async def callbacks_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """View / replace / clear the kiosk callback URLs (ngrok + Hetzner)."""
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Access denied")
        return

    if context.args:
        if context.args[0].lower() == "clear":
            storage.kiosk_callback_urls = []
            await update.message.reply_text("🗑 Kiosk callback URLs cleared (polling only).")
            return
        storage.kiosk_callback_urls = [u.strip() for u in context.args if u.strip()]
        listed = "\n".join(f"  • {u}" for u in storage.kiosk_callback_urls)
        await update.message.reply_text(f"✅ Kiosk callback URLs set:\n{listed}")
        return

    current = storage.kiosk_callback_urls
    listed = "\n".join(f"  • `{u}`" for u in current) if current else "  _(none — polling only)_"
    await update.message.reply_text(
        f"🌐 *Kiosk Callback URLs*\n{listed}\n\n"
        f"*Usage:*\n"
        f"`/callbacks <url1> <url2>` — replace list\n"
        f"`/callbacks clear` — remove all",
        parse_mode="Markdown",
    )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show brief status of all services"""
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Access denied")
        return

    configs = storage.get_all_configs()

    status_text = "📊 *Services Status*\n\n"

    for service_name, config in configs.items():
        emoji = "✅" if config.mode == ServiceMode.AUTO_SUCCESS else "❌" if config.mode == ServiceMode.AUTO_FAILURE else "👤" if config.mode == ServiceMode.MANUAL else "🔄"
        status_text += f"{emoji} *{service_label(service_name)}*: `{config.mode.value}`\n"

    await update.message.reply_text(status_text, parse_mode="Markdown")


async def status_detailed(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show detailed status with sequence information"""
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Access denied")
        return

    configs = storage.get_all_configs()

    status_text = "📊 *Detailed Services Status*\n\n"

    for service_name, config in configs.items():
        emoji = "✅" if config.mode == ServiceMode.AUTO_SUCCESS else "❌" if config.mode == ServiceMode.AUTO_FAILURE else "👤" if config.mode == ServiceMode.MANUAL else "🔄"
        status_text += f"{emoji} *{service_label(service_name)}*\n"
        status_text += f"  Mode: `{config.mode.value}`\n"
        status_text += f"  Delay: {config.delay_seconds}s\n"
        status_text += f"  Timeout: {config.timeout_seconds}s\n"
        status_text += f"  Default: {config.default_response}\n"

        if config.mode == ServiceMode.SEQUENCE and config.sequence_config:
            seq = config.sequence_config
            status_text += f"  Sequence: {seq.success_count} success, {seq.failure_count} failure\n"
            status_text += f"  Remaining: {len(seq.remaining)} responses\n"

        status_text += "\n"

    await update.message.reply_text(status_text, parse_mode="Markdown")


async def config_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start configuration conversation.

    Works both as the /config command (update.message) and when re-entered from the
    « Back button (update.callback_query) — the latter has no update.message.
    """
    if not is_admin(update.effective_user.id):
        if update.callback_query:
            await update.callback_query.edit_message_text("⛔ Access denied")
        else:
            await update.message.reply_text("⛔ Access denied")
        return ConversationHandler.END

    keyboard = [
        [InlineKeyboardButton("💳 Payment", callback_data="service_payment")],
        [InlineKeyboardButton("📲 QR (async·SBP)", callback_data="service_qr_first_provider")],
        [InlineKeyboardButton("🧾 Fiscal", callback_data="service_fiscal")],
        [InlineKeyboardButton("🖨 Printer", callback_data="service_printer")],
        [InlineKeyboardButton("🍽 KDS", callback_data="service_kds")],
        [InlineKeyboardButton("🏦 RB Payment", callback_data="service_rb_payment")],
        [InlineKeyboardButton("🧾 RB Fiscal", callback_data="service_rb_fiscal")],
        [InlineKeyboardButton("❌ Cancel", callback_data="cancel")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    text = "⚙️ *Service Configuration*\n\nSelect service to configure:"
    if update.callback_query:
        await update.callback_query.edit_message_text(
            text, reply_markup=reply_markup, parse_mode="Markdown"
        )
    else:
        await update.message.reply_text(
            text, reply_markup=reply_markup, parse_mode="Markdown"
        )

    return SELECT_SERVICE


async def select_service(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle service selection"""
    query = update.callback_query
    await query.answer()

    if query.data == "cancel":
        await query.edit_message_text("❌ Configuration cancelled")
        return ConversationHandler.END

    service = query.data.replace("service_", "")
    context.user_data["selected_service"] = service

    keyboard = [
        [InlineKeyboardButton("✅ Always Success", callback_data="mode_AUTO_SUCCESS")],
        [InlineKeyboardButton("❌ Always Failure", callback_data="mode_AUTO_FAILURE")],
        [InlineKeyboardButton("👤 Manual Mode", callback_data="mode_MANUAL")],
        [InlineKeyboardButton("🔄 Sequence", callback_data="mode_SEQUENCE")],
        [InlineKeyboardButton("« Back", callback_data="back")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    # QR is the odd one out: async, stateful, scan-to-confirm. Call it out clearly.
    # Keep this plain (no italics/arrows/escaped underscores) — legacy Markdown chokes
    # on those and the message silently fails to render.
    if service == "qr_first_provider":
        header = (
            "⚙️ *Configure QR (async·SBP)*\n\n"
            "Stateful QR payment. Manual = user scans the QR and approves/declines "
            "in Telegram; other modes auto-resolve. Timeout auto-declines.\n\n"
            "Select mode:"
        )
    else:
        header = f"⚙️ *Configure {service_label(service)}*\n\nSelect mode:"

    await query.edit_message_text(
        header,
        reply_markup=reply_markup,
        parse_mode="Markdown"
    )

    return SELECT_MODE


async def select_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle mode selection"""
    query = update.callback_query
    await query.answer()

    if query.data == "back":
        return await config_start(update, context)

    mode = query.data.replace("mode_", "")
    service = context.user_data["selected_service"]

    if mode == "SEQUENCE":
        await query.edit_message_text(
            "🔄 *Sequence Configuration*\n\n"
            "Enter sequence in format: `success_count,failure_count`\n"
            "Example: `5,2` (5 successes, 2 failures)",
            parse_mode="Markdown"
        )
        context.user_data["selected_mode"] = mode
        return INPUT_SEQUENCE

    # Update configuration
    config = ServiceConfig(
        mode=ServiceMode(mode),
        timeout_seconds=30,
        default_response="SUCCESS" if service in ["payment", "qr_first_provider", "fiscal", "printer"] else "OK"
    )
    storage.update_config(service, config)

    await query.edit_message_text(
        f"✅ *{service_label(service)}* configured\n\n"
        f"Mode: `{mode}`",
        parse_mode="Markdown"
    )

    return ConversationHandler.END


async def input_sequence(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle sequence input"""
    service = context.user_data["selected_service"]

    try:
        success_count, failure_count = map(int, update.message.text.split(","))

        config = ServiceConfig(
            mode=ServiceMode.SEQUENCE,
            timeout_seconds=30,
            default_response="SUCCESS" if service in ["payment", "qr_first_provider", "fiscal", "printer"] else "OK",
            sequence_config=SequenceConfig(
                success_count=success_count,
                failure_count=failure_count
            )
        )
        storage.update_config(service, config)

        await update.message.reply_text(
            f"✅ *{service_label(service)}* configured\n\n"
            f"Mode: SEQUENCE\n"
            f"Success: {success_count}\n"
            f"Failure: {failure_count}",
            parse_mode="Markdown"
        )
    except Exception as e:
        await update.message.reply_text(
            f"❌ Invalid format. Use: `success_count,failure_count`\n"
            f"Example: `5,2`",
            parse_mode="Markdown"
        )
        return INPUT_SEQUENCE

    return ConversationHandler.END


async def config_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Configure all services at once"""
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Access denied")
        return

    keyboard = [
        [InlineKeyboardButton("✅ All Success", callback_data="all_AUTO_SUCCESS")],
        [InlineKeyboardButton("❌ All Failure", callback_data="all_AUTO_FAILURE")],
        [InlineKeyboardButton("👤 All Manual", callback_data="all_MANUAL")],
        [InlineKeyboardButton("❌ Cancel", callback_data="all_cancel")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    await update.message.reply_text(
        "⚙️ *Configure All Services*\n\nSelect mode for all:",
        reply_markup=reply_markup,
        parse_mode="Markdown"
    )


async def config_all_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle config all callback"""
    query = update.callback_query
    await query.answer()

    if query.data == "all_cancel":
        await query.edit_message_text("❌ Configuration cancelled")
        return

    mode = query.data.replace("all_", "")

    for service in ["payment", "qr_first_provider", "fiscal", "kds", "printer", "rb_payment", "rb_fiscal"]:
        config = ServiceConfig(
            mode=ServiceMode(mode),
            timeout_seconds=30,
            default_response="SUCCESS" if service in ["payment", "qr_first_provider", "fiscal", "printer"] else "OK"
        )
        storage.update_config(service, config)

    await query.edit_message_text(
        f"✅ *All services configured*\n\n"
        f"Mode: `{mode}`",
        parse_mode="Markdown"
    )


async def logs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show recent logs"""
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Access denied")
        return

    limit = 10
    if context.args and context.args[0].isdigit():
        limit = min(int(context.args[0]), 50)

    log_entries = storage.get_logs(limit)

    if not log_entries:
        await update.message.reply_text("📋 No logs available")
        return

    logs_text = f"📋 *Last {len(log_entries)} logs*\n\n"

    for log in log_entries:
        emoji = "✅" if log.status in ["SUCCESS", "OK"] else "❌"
        time = datetime.fromisoformat(log.timestamp).strftime("%H:%M:%S")
        logs_text += f"{emoji} `{time}` {service_label(log.service)} - {log.status}\n"

    await update.message.reply_text(logs_text, parse_mode="Markdown")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show help"""
    await update.message.reply_text(
        "🤖 *Unified Mocks Service Help*\n\n"
        "*Commands:*\n"
        "/status - Brief service status\n"
        "/status\\_detailed - Detailed status with sequences\n"
        "/config - Configure individual service\n"
        "/config\\_all - Configure all services\n"
        "/delay - Set response delay for services\n"
        "/qr\\_timeout - Set QR confirmation timeout\n"
        "/qr\\_ttl - Set QR record retention (memory)\n"
        "/callbacks - View/set kiosk callback URLs\n"
        "/rb\\_callbacks - View/set RB webhook URLs\n"
        "/rb\\_paper - RB Fiscal success with/without paper\n"
        "/logs \\[N\\] - Show last N logs (default 10, max 50)\n"
        "/help - This help message\n\n"
        "*QR (async·SBP):* create → pending + Telegram-deep-link QR → user scans → "
        "Approve/Decline in bot (Manual), or auto-resolve; poll + push callbacks.\n\n"
        "*RB Payment / RB Fiscal (task model):* POST → 202 pending, GET poll, signed webhook. "
        "Manual buttons: Success / Failure / Unknown / 503 (+ Success no paper for fiscal).\n\n"
        "*Modes:*\n"
        "✅ AUTO\\_SUCCESS - Always return success\n"
        "❌ AUTO\\_FAILURE - Always return failure\n"
        "👤 MANUAL - Manual approval via Telegram\n"
        "🔄 SEQUENCE - Configurable success/failure sequence",
        parse_mode="Markdown"
    )


async def delay_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Set delay for services. Works as the /delay command (update.message) and when
    re-entered from the « Back button (update.callback_query, no update.message)."""
    if not is_admin(update.effective_user.id):
        if update.callback_query:
            await update.callback_query.edit_message_text("⛔ Access denied")
        else:
            await update.message.reply_text("⛔ Access denied")
        return

    keyboard = [
        [InlineKeyboardButton("💳 Payment", callback_data="delay_payment")],
        [InlineKeyboardButton("📲 QR (async·SBP)", callback_data="delay_qr_first_provider")],
        [InlineKeyboardButton("🧾 Fiscal", callback_data="delay_fiscal")],
        [InlineKeyboardButton("🖨 Printer", callback_data="delay_printer")],
        [InlineKeyboardButton("🍽 KDS", callback_data="delay_kds")],
        [InlineKeyboardButton("🏦 RB Payment", callback_data="delay_rb_payment")],
        [InlineKeyboardButton("🧾 RB Fiscal", callback_data="delay_rb_fiscal")],
        [InlineKeyboardButton("🌐 All Services", callback_data="delay_all")],
        [InlineKeyboardButton("❌ Cancel", callback_data="delay_cancel")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    # Show current delays (service_label keeps qr_first_provider's underscores out of Markdown)
    configs = storage.get_all_configs()
    delays_text = "\n".join([f"  {service_label(s)}: {c.delay_seconds}s" for s, c in configs.items()])

    text = (
        f"⏱ *Response Delay Configuration*\n\n"
        f"*Current delays:*\n{delays_text}\n\n"
        f"Select service to configure:"
    )
    if update.callback_query:
        await update.callback_query.edit_message_text(text, reply_markup=reply_markup, parse_mode="Markdown")
    else:
        await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="Markdown")


async def delay_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle delay configuration callback"""
    query = update.callback_query
    await query.answer()

    if query.data == "delay_cancel":
        await query.edit_message_text("❌ Delay configuration cancelled")
        return

    # « Back from the duration screen -> return to the service list.
    if query.data == "delay_back":
        return await delay_command(update, context)

    # Extract service from callback
    service = query.data.replace("delay_", "")
    context.user_data["delay_service"] = service

    keyboard = [
        [
            InlineKeyboardButton("0s", callback_data="setdelay_0"),
            InlineKeyboardButton("2s", callback_data="setdelay_2"),
            InlineKeyboardButton("3s", callback_data="setdelay_3")
        ],
        [
            InlineKeyboardButton("5s", callback_data="setdelay_5"),
            InlineKeyboardButton("10s", callback_data="setdelay_10"),
            InlineKeyboardButton("15s", callback_data="setdelay_15")
        ],
        [
            InlineKeyboardButton("30s", callback_data="setdelay_30"),
            InlineKeyboardButton("45s", callback_data="setdelay_45"),
            InlineKeyboardButton("60s", callback_data="setdelay_60")
        ],
        [
            InlineKeyboardButton("90s", callback_data="setdelay_90"),
            InlineKeyboardButton("120s", callback_data="setdelay_120")
        ],
        [InlineKeyboardButton("« Back", callback_data="delay_back")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    service_name = "All Services" if service == "all" else service_label(service)
    # For QR this knob is the AUTO-RESOLVE delay (auto modes), not a response delay —
    # spell that out so it's not confused with the manual confirmation timeout.
    if service == "qr_first_provider":
        body = (
            "⏱ *QR Auto-resolve Delay*\n\n"
            "In AUTO/SEQUENCE modes, how long the QR payment stays *pending* before it "
            "auto-resolves (simulates the user scanning & paying).\n"
            "For the manual confirmation window use `/qr_timeout`.\n\n"
            "Select duration:"
        )
    else:
        body = f"⏱ *Set Delay for {service_name}*\n\nSelect delay duration:"
    await query.edit_message_text(
        body,
        reply_markup=reply_markup,
        parse_mode="Markdown"
    )


async def setdelay_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle setting the actual delay value"""
    query = update.callback_query
    await query.answer()

    # Note: "delay_back" (« Back) is routed by delay_callback (pattern ^delay_),
    # not here — setdelay_callback only matches ^setdelay_.
    delay = int(query.data.replace("setdelay_", ""))
    service = context.user_data.get("delay_service", "all")

    if service == "all":
        services = ["payment", "qr_first_provider", "fiscal", "kds", "printer", "rb_payment", "rb_fiscal"]
    else:
        services = [service]

    for svc in services:
        config = storage.get_config(svc)
        config.delay_seconds = delay
        storage.update_config(svc, config)

    service_name = "All Services" if service == "all" else service_label(service)
    await query.edit_message_text(
        f"✅ *Delay Updated*\n\n"
        f"Service: {service_name}\n"
        f"Delay: {delay} seconds",
        parse_mode="Markdown"
    )


async def handle_manual_response(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle manual response from inline button"""
    query = update.callback_query
    await query.answer()

    # Parse callback data: "manual_<request_id>_<response>"
    parts = query.data.split("_")
    if len(parts) != 3:
        return

    request_id = parts[1]
    response = parts[2]

    pending = storage.get_pending_request(request_id)
    if not pending:
        await query.edit_message_text("⚠️ Request expired or already processed")
        return

    # Store response for the waiting request
    response_key = f"manual_response_{request_id}"
    storage.manual_responses[response_key] = response

    emoji = "✅" if response == "SUCCESS" else "❌"
    await query.edit_message_text(
        f"{emoji} *Manual Response Recorded*\n\n"
        f"Service: {pending.service.upper()}\n"
        f"Response: {response}",
        parse_mode="Markdown"
    )


async def send_manual_request_notification(service: str, request_id: str, request_data: dict):
    """Send notification to Telegram for manual handling"""
    if not TELEGRAM_CHAT_ID or not TELEGRAM_BOT_TOKEN:
        return

    keyboard = [
        [
            InlineKeyboardButton("✅ Success", callback_data=f"manual_{request_id}_SUCCESS"),
            InlineKeyboardButton("❌ Failure", callback_data=f"manual_{request_id}_FAILURE")
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    text = (
        f"👤 *Manual Request - {service.upper()}*\n\n"
        f"Request ID: `{request_id}`\n"
        f"Time: {datetime.now(timezone.utc).strftime('%H:%M:%S')}\n\n"
        f"Choose response:"
    )

    # This would be sent via the bot application
    # Implementation depends on how the bot is integrated with FastAPI


async def approve_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/start handler for the APPROVE bot — only the QR deep-link flow."""
    if context.args:
        await qr_deeplink_approve(update, context, context.args[0])
    else:
        await update.message.reply_text(
            "👋 Scan a payment QR to approve or decline it here."
        )


def _register_config_handlers(app: Application):
    """Config bot: commands, config/delay menus, status/logs. Also the manual-approval
    callback for the non-QR services."""
    from telegram.ext import MessageHandler, filters

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("status_detailed", status_detailed))
    app.add_handler(CommandHandler("logs", logs))
    app.add_handler(CommandHandler("help", help_command))

    conv_handler = ConversationHandler(
        entry_points=[CommandHandler("config", config_start)],
        states={
            SELECT_SERVICE: [CallbackQueryHandler(select_service, pattern="^(service_|cancel$)")],
            SELECT_MODE: [CallbackQueryHandler(select_mode, pattern="^(mode_|back$)")],
            INPUT_SEQUENCE: [MessageHandler(filters.TEXT & ~filters.COMMAND, input_sequence)]
        },
        fallbacks=[CommandHandler("cancel", lambda u, c: ConversationHandler.END)],
        per_message=False, per_chat=True, per_user=True, allow_reentry=True
    )
    app.add_handler(conv_handler)

    app.add_handler(CommandHandler("config_all", config_all))
    app.add_handler(CallbackQueryHandler(config_all_callback, pattern="^all_"))
    app.add_handler(CommandHandler("delay", delay_command))
    app.add_handler(CallbackQueryHandler(delay_callback, pattern="^delay_"))
    app.add_handler(CallbackQueryHandler(setdelay_callback, pattern="^setdelay_"))
    app.add_handler(CommandHandler("qr_timeout", qr_timeout_command))
    app.add_handler(CommandHandler("qr_ttl", qr_ttl_command))
    app.add_handler(CommandHandler("callbacks", callbacks_command))
    app.add_handler(CallbackQueryHandler(qr_timeout_callback, pattern="^qrtimeout_"))
    app.add_handler(CallbackQueryHandler(qr_ttl_callback, pattern="^qrttl_"))
    app.add_handler(CallbackQueryHandler(handle_manual_response, pattern="^manual_"))

    # RB gateway mocks: /rb_callbacks, /rb_paper and the manual-outcome buttons ("rbm:" prefix).
    from rbst.telegram import register_rb_handlers
    register_rb_handlers(app)


def _register_approve_handlers(app: Application):
    """Approve bot: the QR deep-link start + Approve/Decline taps."""
    app.add_handler(CommandHandler("start", approve_start))
    app.add_handler(CallbackQueryHandler(qr_confirm_callback, pattern="^qr(ok|no)_"))


# Global bot applications
config_application: Optional[Application] = None
approve_application: Optional[Application] = None


async def _start_app(app: Application, label: str, set_username: bool = False):
    await app.initialize()
    await app.start()
    if set_username:
        try:
            me = await app.bot.get_me()
            storage.bot_username = me.username  # deep link points to the APPROVE bot
            print(f"   Approve bot username: @{storage.bot_username}")
        except Exception as e:
            print(f"⚠️ Could not fetch approve bot username: {e}")
    await app.updater.start_polling()
    print(f"✅ {label} started")


async def start_bot():
    """Start the config bot (+ separate approve bot if a distinct token is set)."""
    global config_application, approve_application

    if not TELEGRAM_CONFIG_BOT_TOKEN:
        print("⚠️ No config bot token set (TELEGRAM_CONFIG_BOT_TOKEN / TELEGRAM_BOT_TOKEN), bot disabled")
        return
    if not TELEGRAM_ADMIN_IDS:
        print("⚠️ TELEGRAM_ADMIN_IDS not set, bot will not work properly")

    two_bots = bool(TELEGRAM_APPROVE_BOT_TOKEN) and TELEGRAM_APPROVE_BOT_TOKEN != TELEGRAM_CONFIG_BOT_TOKEN
    print(f"🤖 Starting Telegram bot(s)... mode={'two-bot' if two_bots else 'single-bot'}")
    print(f"   Admin IDs: {TELEGRAM_ADMIN_IDS} | Log chat: {storage.log_chat_id or '(admin DMs)'}")

    config_application = Application.builder().token(TELEGRAM_CONFIG_BOT_TOKEN).build()
    _register_config_handlers(config_application)

    if two_bots:
        # Config bot: no approve handlers (those live on the approve bot).
        await _start_app(config_application, "Config bot", set_username=False)
        approve_application = Application.builder().token(TELEGRAM_APPROVE_BOT_TOKEN).build()
        _register_approve_handlers(approve_application)
        await _start_app(approve_application, "Approve bot", set_username=True)
    else:
        # Single-bot mode: one bot does everything (start() branches to the deep link).
        config_application.add_handler(CallbackQueryHandler(qr_confirm_callback, pattern="^qr(ok|no)_"))
        approve_application = config_application
        await _start_app(config_application, "Bot (single)", set_username=True)


async def stop_bot():
    """Stop both bots."""
    global config_application, approve_application
    apps = [config_application]
    if approve_application is not None and approve_application is not config_application:
        apps.append(approve_application)
    for app in apps:
        if app:
            try:
                await app.updater.stop()
                await app.stop()
                await app.shutdown()
            except Exception as e:
                print(f"⚠️ Error stopping bot: {e}")


def get_bot_application() -> Optional[Application]:
    """Config bot — used by mocks to post the activity/QR-payload feed."""
    return config_application


def get_approve_application() -> Optional[Application]:
    return approve_application
