import os
import re
import asyncio
from pathlib import Path
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, CallbackQueryHandler, ContextTypes, filters

from lms_watcher import run_watcher
from ai_analyzer import analyze_task_with_adk, send_windows_notification
from task_executor import save_active_task_context, execute_user_command, get_active_task_context
from approval_manager import handle_approval_callback, init_approval_manager

load_dotenv()

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
ALLOWED_CHAT_ID = int(os.getenv("TELEGRAM_CHAT_ID", "0"))

def is_authorized(update: Update) -> bool:
    return bool(update.effective_chat and update.effective_chat.id == ALLOWED_CHAT_ID)

async def periodic_lms_check(context: ContextTypes.DEFAULT_TYPE):
    """Tugas berkala tiap 15 menit: cek BINUSMAYA -> analisis -> kirim notif ke Windows & HP."""
    print("\n==================================================")
    print("Memulai pengecekan berkala BINUSMAYA...")

    try:
        # Jalankan Playwright sync di thread terpisah agar tidak memblokir bot Telegram
        result = await asyncio.to_thread(run_watcher)
    except Exception as exc:
        if type(exc).__name__ == "TimeoutError" or "Timeout" in str(exc):
            print("[LMS WATCHER] ⏱️ BINUSMAYA lambat / timeout (30s). Dilewati, akan dicoba lagi pada siklus berikutnya.", flush=True)
        else:
            print(f"[LMS WATCHER] ⚠️ Gagal cek berkala ({type(exc).__name__}): {exc}", flush=True)
        return

    try:
        if not result:
            msg = "Session SSO BINUSMAYA habis! Jalankan `python auth.py` di laptop."
            send_windows_notification(title="Session BINUSMAYA Habis!", message=msg)
            await context.bot.send_message(chat_id=ALLOWED_CHAT_ID, text=f"⚠️ {msg}")
            return

        # 1. Jika ada perubahan jadwal mendadak
        schedule_alert = result.get("schedule_alert")
        if schedule_alert:
            send_windows_notification(title="PERUBAHAN JADWAL KELAS!", message=schedule_alert)
            await context.bot.send_message(
                chat_id=ALLOWED_CHAT_ID,
                text=f"🚨 *PERUBAHAN JADWAL KELAS!*\n{schedule_alert}",
                parse_mode="Markdown"
            )

        # 2. Jika ada tugas / forum baru
        new_tasks = result.get("new_tasks", [])
        for task in new_tasks:
            brief_path = await analyze_task_with_adk(task)
            if brief_path and brief_path.exists():
                task_folder = brief_path.parent
                save_active_task_context(task["title"], str(task_folder))

                # Kirim pesan & dokumen BRIEF_ANALISIS_AI.md langsung ke Telegram HP
                await context.bot.send_message(
                    chat_id=ALLOWED_CHAT_ID,
                    text=(
                        f"📚 *TUGAS / MATERI BARU BINUSMAYA*\n\n"
                        f"*{task['title']}*\n\n"
                        f"File materi & analisis sudah tersimpan di laptop.\n"
                        f"💬 *Balas chat ini untuk menyuruh laptop langsung mengerjakannya* "
                        f"(contoh: _\"Kerjain semua soalnya dan buatin file kodenya\"_)."
                    ),
                    parse_mode="Markdown"
                )
                with open(brief_path, "rb") as doc_file:
                    await context.bot.send_document(
                        chat_id=ALLOWED_CHAT_ID,
                        document=doc_file,
                        filename="BRIEF_ANALISIS_AI.md"
                    )
    except Exception as exc:
        print(f"[LMS WATCHER] ⚠️ Gagal cek berkala ({type(exc).__name__}): {exc}", flush=True)
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    await update.message.reply_text(f"✅ Bot terhubung! Chat ID kamu: `{chat_id}`", parse_mode="Markdown")

async def cmd_cek(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Perintah manual /cek dari HP untuk memicu pengecekan BINUSMAYA detik itu juga."""
    if not is_authorized(update):
        return
    await update.message.reply_text("🔍 Mengecek BINUSMAYA dari laptop sekarang...")
    await periodic_lms_check(context)
    await update.message.reply_text("✅ Pengecekan selesai.")

async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Perintah /status untuk melihat tugas aktif yang sedang dipegang laptop."""
    if not is_authorized(update):
        return
    ctx = get_active_task_context()
    if ctx:
        await update.message.reply_text(f"📌 *Tugas Aktif di Laptop:*\n{ctx['title']}\n📂 `{ctx['folder']}`", parse_mode="Markdown")
    else:
        await update.message.reply_text("Belum ada tugas aktif yang tersimpan.")

async def cmd_skills(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Melihat daftar skill lokal yang sudah dipelajari agen."""
    if not is_authorized(update):
        return
    from memory_manager import JarvisMemoryManager
    skills = JarvisMemoryManager().list_all_skills()
    if not skills:
        await update.message.reply_text("🧠 Skill Library masih kosong. Suruh aku membuat skrip baru terlebih dahulu!")
        return
    lines = ["🧠 *Daftar Skill Lokal Tersimpan:*\n"]
    for s in skills:
        lines.append(f"• `{s['filename']}` — {s['description']}")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")

async def handle_remote_instruction(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Menangkap setiap pesan chat dari HP dan memerintahkan AI di laptop bekerja."""
    if not is_authorized(update):
        return

    if not update.message or not update.message.text:
        return

    user_cmd = update.message.text
    bare_match = re.match(
        r"^\s*/(deep|pro|code|local)(?:@[a-zA-Z0-9_]+)?\s*$",
        user_cmd.replace("\u00a0", " "),
        re.IGNORECASE,
    )
    if bare_match:
        cmd_name = bare_match.group(1).lower()
        await update.message.reply_text(
            f"Format: /{cmd_name} <pertanyaan atau permintaan>\n"
            f"Contoh: /{cmd_name} bantu analisis masalah ini"
        )
        return

    status_msg = await update.message.reply_text("⚙️ Laptop menerima aba-aba. AI sedang membaca materi dan mengerjakan tugas...")

    reply_text, created_files = await execute_user_command(user_cmd)

    # Kirim laporan hasil pengerjaan ke Telegram
    await status_msg.edit_text(reply_text[:4000])

    # Kirim semua file hasil pengerjaan (.py, .cpp, .docx, dll) ke HP
    for f_path in created_files:
        if f_path.exists():
            with open(f_path, "rb") as f_out:
                await context.bot.send_document(
                    chat_id=ALLOWED_CHAT_ID,
                    document=f_out,
                    filename=f_path.name
                )

async def on_bot_startup(application):
    """Inisialisasi referensi bot & event loop untuk Telegram Interactive Approval Mode."""
    init_approval_manager(application.bot, chat_id=ALLOWED_CHAT_ID)
    print("🛡️  Telegram Interactive Approval Mode AKTIF!")


if __name__ == "__main__":
    if not BOT_TOKEN or ALLOWED_CHAT_ID == 0:
        raise ValueError("Pastikan TELEGRAM_BOT_TOKEN dan TELEGRAM_CHAT_ID sudah diisi di .env!")

    # concurrent_updates(True) wajib agar CallbackQueryHandler tetap bisa jalan
    # sementara handle_remote_instruction sedang menunggu approval Future.
    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)
        .post_init(on_bot_startup)
        .build()
    )

    app.add_handler(CommandHandler("cek", cmd_cek))
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("skills", cmd_skills))
    app.add_handler(CommandHandler(["deep", "pro", "code", "local"], handle_remote_instruction))
    app.add_handler(CallbackQueryHandler(handle_approval_callback, pattern=r"^(approve|reject):"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_remote_instruction))

    # Jalankan pengecekan BINUSMAYA 5 detik setelah bot nyala, lalu ulangi tiap 15 menit (900 detik)
    app.job_queue.run_repeating(periodic_lms_check, interval=900, first=5)

    print("🤖 BINUSMAYA Autonomous Agent + Telegram Remote Control AKTIF!")
    app.run_polling()