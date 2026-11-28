"""
approval_manager.py — Telegram Interactive Approval Mode
========================================================
Menyediakan mekanisme persetujuan interaktif ([✅ Izinkan] / [❌ Tolak])
melalui bot Telegram sebelum agent mengeksekusi aksi atau perintah sensitif.

Komponen utama:
  - pending_approvals : dict[str, asyncio.Future]
  - bot               : referensi instance telegram.Bot aktif
  - admin_chat_id     : ID Telegram admin dari .env (TELEGRAM_CHAT_ID)
  - request_approval(action_title, detail, timeout=120) -> bool
  - handle_approval_callback(update, context)
"""

import os
import html
import uuid
import asyncio
import logging
from typing import Optional
from dotenv import load_dotenv
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

load_dotenv()

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# State Global Approval Manager
# ---------------------------------------------------------------------------
pending_approvals: dict[str, asyncio.Future] = {}
bot: Optional[Bot] = None
admin_chat_id: int = int(os.getenv("TELEGRAM_CHAT_ID") or os.getenv("ADMIN_CHAT_ID") or "0")
bot_loop: Optional[asyncio.AbstractEventLoop] = None


def init_approval_manager(
    bot_instance: Bot,
    chat_id: Optional[int] = None,
    loop: Optional[asyncio.AbstractEventLoop] = None,
) -> None:
    """
    Menginisialisasi referensi bot, admin_chat_id, dan event loop saat bot startup.
    """
    global bot, admin_chat_id, bot_loop
    bot = bot_instance
    if chat_id is not None and chat_id != 0:
        admin_chat_id = int(chat_id)
    if loop is not None:
        bot_loop = loop
    else:
        try:
            bot_loop = asyncio.get_running_loop()
        except RuntimeError:
            pass


def _resolve_future_threadsafe(future: asyncio.Future, value: bool) -> None:
    """Menetapkan hasil Future secara aman baik di loop yang sama maupun lintas loop."""
    if future.done():
        return
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    target_loop = future.get_loop()
    if current_loop is target_loop:
        future.set_result(value)
    else:
        target_loop.call_soon_threadsafe(future.set_result, value)


# ---------------------------------------------------------------------------
# Pengirim Permintaan Persetujuan (Dipanggil dari Tool Agent)
# ---------------------------------------------------------------------------
async def request_approval(action_title: str, detail: str, timeout: int = 120) -> bool:
    """
    Mengirim prompt persetujuan interaktif ke admin Telegram dan menunggu klik
    tombol [✅ Izinkan] atau [❌ Tolak] hingga batas waktu `timeout` detik.

    Returns:
        True jika diizinkan admin, False jika ditolak, timeout, atau bot belum siap.
    """
    if bot is None or admin_chat_id == 0:
        logger.warning(
            "[APPROVAL] Bot atau admin_chat_id belum diinisialisasi. Aksi sensitif otomatis ditolak."
        )
        return False

    request_id = uuid.uuid4().hex[:8]
    loop = asyncio.get_running_loop()
    future: asyncio.Future[bool] = loop.create_future()
    pending_approvals[request_id] = future

    safe_detail = (detail or "-")[:2500]
    message_html = (
        f"⚠️ <b>PERMINTAAN PERSETUJUAN AKSI SENSITIF</b>\n\n"
        f"<b>Aksi:</b> {html.escape(action_title)}\n"
        f"<b>Detail:</b>\n<pre>{html.escape(safe_detail)}</pre>\n"
        f"<i>ID: {request_id} • Batas waktu: {timeout} detik</i>"
    )

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Izinkan", callback_data=f"approve:{request_id}"),
                InlineKeyboardButton("❌ Tolak", callback_data=f"reject:{request_id}"),
            ]
        ]
    )

    try:
        sent_message = await bot.send_message(
            chat_id=admin_chat_id,
            text=message_html,
            reply_markup=keyboard,
            parse_mode="HTML",
        )
    except Exception as send_err:
        pending_approvals.pop(request_id, None)
        logger.error(f"[APPROVAL] Gagal mengirim pesan permintaan ke Telegram: {send_err}")
        return False

    try:
        result = await asyncio.wait_for(future, timeout=timeout)
        return bool(result)
    except asyncio.TimeoutError:
        pending_approvals.pop(request_id, None)
        if not future.done():
            future.cancel()
        timeout_html = (
            f"⌛ Permintaan kedaluwarsa (Otomatis Ditolak)\n\n"
            f"<b>Aksi:</b> {html.escape(action_title)}\n"
            f"<b>Detail:</b>\n<pre>{html.escape(safe_detail)}</pre>"
        )
        try:
            await bot.edit_message_text(
                chat_id=admin_chat_id,
                message_id=sent_message.message_id,
                text=timeout_html,
                reply_markup=None,
                parse_mode="HTML",
            )
        except Exception as edit_err:
            logger.warning(f"[APPROVAL] Gagal mengedit pesan timeout: {edit_err}")
        return False
    except Exception as exc:
        logger.error(f"[APPROVAL] Error saat menunggu persetujuan ({request_id}): {exc}")
        return False
    finally:
        pending_approvals.pop(request_id, None)


def request_approval_sync(action_title: str, detail: str, timeout: int = 120) -> bool:
    """
    Jembatan thread-safe bagi tool sinkron yang berjalan di thread pekerja
    untuk memanggil `request_approval(...)` di event loop bot utama.
    """
    if bot_loop is None or not bot_loop.is_running():
        logger.warning("[APPROVAL] Event loop bot tidak aktif; aksi sensitif ditolak.")
        return False
    fut = asyncio.run_coroutine_threadsafe(
        request_approval(action_title=action_title, detail=detail, timeout=timeout),
        bot_loop,
    )
    return bool(fut.result(timeout=timeout + 5))


# ---------------------------------------------------------------------------
# Callback Handler Tombol Inline Telegram
# ---------------------------------------------------------------------------
async def handle_approval_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Menangani klik tombol inline [✅ Izinkan] / [❌ Tolak] dari Telegram.
    Hanya mengizinkan user yang ID-nya cocok dengan `admin_chat_id`.
    """
    query = update.callback_query
    if query is None:
        return

    user = update.effective_user
    if user is None or user.id != admin_chat_id:
        await query.answer("Unauthorized", show_alert=True)
        return

    data = query.data or ""
    if ":" not in data:
        await query.answer("Data callback tidak valid.", show_alert=True)
        return

    action, request_id = data.split(":", 1)
    if action not in {"approve", "reject"}:
        await query.answer("Aksi tidak dikenal.", show_alert=True)
        return

    future = pending_approvals.pop(request_id, None)
    if future is None or future.done():
        await query.answer("Permintaan sudah kedaluwarsa atau sudah diproses.", show_alert=True)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    approved = action == "approve"
    _resolve_future_threadsafe(future, approved)

    await query.answer("✅ Diizinkan!" if approved else "❌ Ditolak!")

    status_badge = "✅ DIIZINKAN" if approved else "❌ DITOLAK"
    orig_text = (
        query.message.text
        if query.message is not None and isinstance(getattr(query.message, "text", None), str)
        else ""
    )
    updated_text = f"{status_badge}\n\n{orig_text}" if orig_text else status_badge

    try:
        await query.edit_message_text(
            text=updated_text[:4000],
            reply_markup=None,
        )
    except Exception as edit_err:
        logger.warning(f"[APPROVAL] Gagal memperbarui pesan setelah callback: {edit_err}")
