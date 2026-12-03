"""
web_agent.py — Universal Autonomous Browser Agent
=================================================
Menyediakan tool `jalankan_tugas_browser(instruksi: str)` agar J.A.R.V.I.S.
dapat menjalankan perintah browser bebas langsung dari Telegram menggunakan
`browser-use` (Playwright/CDP + Accessibility-Tree / Python REPL engine) dengan
Google Chrome sistem dan sesi login persisten di `./browser_profile/`.

Catatan kompatibilitas browser-use 1.0+:
  - `browser-use 1.0.9` menggunakan `browser_use.ChatGoogle` (berbasis `google-genai`
    & Pydantic AI, bukan wrapper LangChain) untuk mengendalikan aksi browser.
  - `Browser('chromium', user_data_dir=..., executable_path=..., headless=False)`
    meluncurkan Google Chrome sistem dengan folder profil persisten proyek.
  - Batas langkah (`max_steps=15`) diteruskan ke `agent.run(max_steps=15)`.
"""

import os
import re
import json
import shutil
import asyncio
import logging
from pathlib import Path
from dotenv import load_dotenv

WORKSPACE_ROOT = Path(__file__).resolve().parent
load_dotenv(WORKSPACE_ROOT / ".env")

# Arahkan direktori runtime/temp browser-harness ke dalam workspace proyek
# agar bebas error izin penulisan di lingkungan terbatas maupun Windows normal.
_HARNESS_HOME = (WORKSPACE_ROOT / "general_workspace" / ".browser_harness").resolve()
_HARNESS_HOME.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("BH_HOME", str(_HARNESS_HOME))
os.environ.setdefault("ANONYMIZED_TELEMETRY", "false")
os.environ.setdefault("BROWSER_USE_SETUP_LOGGING", "false")

from browser_use import Agent as BrowserAgent, Browser, ChatGoogle  # noqa: E402
from approval_manager import request_approval  # noqa: E402

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Konstanta Konfigurasi Browser & Model Gemini
# ---------------------------------------------------------------------------
BROWSER_PROFILE_DIR = Path(os.path.abspath("browser_profile"))
BROWSER_PROFILE_DIR.mkdir(parents=True, exist_ok=True)

BROWSER_WORKSPACE_DIR = (WORKSPACE_ROOT / "general_workspace" / "browser_agent").resolve()
BROWSER_WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)

GEMINI_API_KEY = (os.getenv("GEMINI_API_KEY") or "").strip()
MAX_BROWSER_STEPS = 15
BROWSER_RUN_TIMEOUT_SEC = 180

try:
    from ai_analyzer import MODEL_PRIORITY as _ANALYZER_MODEL_PRIORITY
    BROWSER_MODEL_PRIORITY: list[str] = list(_ANALYZER_MODEL_PRIORITY)
except Exception:
    BROWSER_MODEL_PRIORITY = [
        "gemini-3.5-flash-lite",
        "gemini-flash-lite-latest",
        "gemini-3.8-flash",
        "gemini-3.7-flash",
    ]

_OVERRIDE_BROWSER_MODEL = (os.getenv("BROWSER_AGENT_MODEL") or "").strip()
if _OVERRIDE_BROWSER_MODEL and _OVERRIDE_BROWSER_MODEL not in BROWSER_MODEL_PRIORITY:
    BROWSER_MODEL_PRIORITY.insert(0, _OVERRIDE_BROWSER_MODEL)

# State runtime agar Chrome persisten tidak menabrak lock browser_profile/
_browser_lock = asyncio.Lock()
_active_browser: Browser | None = None

# ---------------------------------------------------------------------------
# Guardrail Persetujuan Telegram untuk Aksi Finalisasi / Perubahan Data
# ---------------------------------------------------------------------------
_APPROVAL_PATTERNS: list[tuple[re.Pattern, str]] = [
    (
        re.compile(r"\b(submit|submitting|submitted|unggah|upload|uploading)\b", re.IGNORECASE),
        "Aksi submit atau pengunggahan berkas (submit/upload)",
    ),
    (
        re.compile(
            r"\bkirim\s+(?:jawaban|tugas|assignment|file|berkas|formulir|form|email|pesan|komentar|post(?:ing)?|balasan|reply)\b",
            re.IGNORECASE,
        ),
        "Aksi pengiriman jawaban, formulir, atau pesan (kirim jawaban/data)",
    ),
    (
        re.compile(r"\b(hapus|menghapus|delete|removing|remove|drop\s+class|unenroll)\b", re.IGNORECASE),
        "Aksi penghapusan atau pembatalan data (hapus/delete)",
    ),
    (
        re.compile(
            r"\b(checkout|check\s+out|bayar|pembayaran|beli|purchase|pay|place\s+order|buat\s+pesanan|konfirmasi\s+(?:pesanan|order|pembayaran))\b",
            re.IGNORECASE,
        ),
        "Aksi transaksi, pembelian, atau checkout",
    ),
    (
        re.compile(
            r"\b(publish|posting\s+(?:forum|komentar|thread)|post\s+(?:comment|reply|forum)|ubah\s+(?:password|profil|nilai|data)|ganti\s+password)\b",
            re.IGNORECASE,
        ),
        "Aksi publikasi atau pengubahan data akun/forum",
    ),
]

_CLOSE_BROWSER_RE = re.compile(
    r"^\s*(?:tolong\s+)?(?:tutup|close|matikan|hentikan)\s+(?:jendela\s+)?browser\b",
    re.IGNORECASE,
)

_MEDIA_PLAYBACK_RE = re.compile(
    r"\b(youtube|spotify|putar|play|nyalakan|musik|music|lagu|video|tonton|dengarkan|streaming|biarkan\s+terbuka|tetap\s+buka)\b",
    re.IGNORECASE,
)

_READ_SUMMARY_RE = re.compile(
    r"\b(rangkum|ringkas|ringkasan|daftar\s+tugas|jadwal|forum|baca\s+jadwal|cek\s+tugas|binusmaya)\b",
    re.IGNORECASE,
)


def find_chrome_executable() -> str | None:
    """
    Mencari executable Google Chrome sistem di Windows/OS (atau env CHROME_PATH)
    agar browser menggunakan profil Chrome sistem, bukan Chromium generik.
    """
    for env_key in ("CHROME_PATH", "BH_CHROME_PATH"):
        cand = (os.getenv(env_key) or "").strip()
        if cand and Path(cand).expanduser().is_file():
            return str(Path(cand).expanduser())

    if os.name == "nt":
        roots = [
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        for root in roots:
            if not root:
                continue
            chrome_path = Path(root) / "Google" / "Chrome" / "Application" / "chrome.exe"
            if chrome_path.is_file():
                return str(chrome_path)

    for binary in ("chrome", "google-chrome", "google-chrome-stable"):
        resolved = shutil.which(binary)
        if resolved:
            return resolved
    return None


def _check_browser_approval_needed(instruksi: str) -> tuple[bool, str]:
    """
    Memeriksa apakah instruksi browser mengandung aksi finalisasi/perubahan data
    yang berisiko (submit, upload, kirim jawaban, hapus, checkout, dll.).
    """
    text = (instruksi or "").strip()
    if not text:
        return False, ""

    for pattern, reason in _APPROVAL_PATTERNS:
        m = pattern.search(text)
        if m:
            return True, f"{reason} ('{m.group(0)}')"
    return False, ""


def is_sensitive_browser_action(instruksi: str) -> bool:
    """Mengembalikan True jika instruksi browser memerlukan konfirmasi admin Telegram."""
    sensitive, _ = _check_browser_approval_needed(instruksi)
    return sensitive


def _should_keep_browser_alive(instruksi: str) -> bool:
    """
    Menjaga jendela Chrome tetap terbuka setelah tugas selesai bila user memutar
    media (YouTube, Spotify, musik/video), namun menutupnya bila hanya membaca/merangkum
    data (mis. BINUSMAYA LMS) agar tidak mengunci `browser_profile/` untuk `lms_watcher.py`.
    """
    text = (instruksi or "").strip()
    has_media = bool(_MEDIA_PLAYBACK_RE.search(text))
    has_read_only_lms = bool(_READ_SUMMARY_RE.search(text))
    return has_media and not has_read_only_lms


def _is_chrome_process_alive(browser: Browser | None) -> bool:
    """Mengecek apakah proses Chrome lokal milik instance Browser masih berjalan."""
    if browser is None:
        return False
    local = getattr(browser, "_local", None)
    proc = getattr(local, "proc", None) if local is not None else None
    if proc is None:
        return False
    try:
        return proc.poll() is None
    except Exception:
        return False


def _patch_browser_use_chrome_args() -> None:
    """
    Menambahkan flag anti-deteksi `--disable-blink-features=AutomationControlled`
    dan memastikan `--enable-automation` dikecualikan pada peluncuran Chrome
    di `browser-use 1.0.9` (`browser_use.browser.local.chrome_args`), karena
    `BrowserProfile`/`BrowserSession` sudah dihapus di `browser-use 1.0+`.
    """
    try:
        from browser_use.browser import local as _bu_local
    except Exception as exc:
        logger.warning(f"[WEB AGENT] Tidak dapat mengimpor browser_use.browser.local: {exc}")
        return

    orig_chrome_args = getattr(_bu_local, "chrome_args", None)
    if orig_chrome_args is None or getattr(orig_chrome_args, "_jarvis_patched", False):
        return

    def _patched_chrome_args(
        user_data_dir: Path,
        *,
        headless: bool,
        fresh: bool,
        profile_directory: str | None = None,
    ) -> list[str]:
        args = orig_chrome_args(
            user_data_dir,
            headless=headless,
            fresh=fresh,
            profile_directory=profile_directory,
        )
        filtered = [arg for arg in args if arg != "--enable-automation"]
        anti_detect_flag = "--disable-blink-features=AutomationControlled"
        if anti_detect_flag not in filtered:
            if filtered and filtered[-1] == "about:blank":
                filtered.insert(-1, anti_detect_flag)
            else:
                filtered.append(anti_detect_flag)
        return filtered

    _patched_chrome_args._jarvis_patched = True  # type: ignore[attr-defined]
    _bu_local.chrome_args = _patched_chrome_args


_patch_browser_use_chrome_args()


def _create_browser(keep_alive: bool = False) -> Browser:
    """Membuat instance Browser lokal menggunakan Google Chrome sistem & `browser_profile/`."""
    _patch_browser_use_chrome_args()
    chrome_exe = find_chrome_executable()
    return Browser(
        "chromium",
        headless=False,
        user_data_dir=str(BROWSER_PROFILE_DIR),
        executable_path=chrome_exe,
        keep_alive=keep_alive,
    )


def _extract_agent_output(result) -> str:
    """Mengambil hasil teks terbaik dari `AgentHistoryList` browser-use."""
    final = result.final_result() if hasattr(result, "final_result") else None
    if final and str(final).strip():
        return str(final).strip()

    text = getattr(result, "text", None)
    if text and str(text).strip():
        return str(text).strip()

    partial = getattr(result, "partial", None)
    if partial is not None:
        return partial if isinstance(partial, str) else json.dumps(partial, ensure_ascii=False)

    return ""


async def jalankan_tugas_browser(instruksi: str) -> str:
    """
    Khusus untuk mengoperasikan browser Google Chrome secara otonom pada interaksi situs
    web langsung yang membutuhkan klik, login, atau pengisian formulir (misalnya BINUSMAYA
    LMS live, Spotify Web, portal kuliah, atau halaman SPA interaktif).

    JANGAN gunakan tool ini untuk tugas yang bisa diselesaikan tool instan (`cari_web`
    untuk pencarian fakta, berita, cuaca, harga, atau riset internet; `putar_youtube`
    untuk memutar YouTube; `rangkum_youtube` untuk merangkum URL YouTube; dan
    `cek_tugas_forum_lms` untuk cek cepat data BINUSMAYA dari database lokal).

    Aksi finalisasi/perubahan data (`submit`, `upload`, `kirim jawaban`, `hapus`,
    `checkout`, dll.) otomatis meminta persetujuan tombol Telegram terlebih dahulu.
    """
    global _active_browser

    clean_instruction = (instruksi or "").strip()
    if not clean_instruction:
        return "[ERROR] Instruksi browser kosong. Berikan perintah navigasi yang jelas."

    # Guardrail 1: Persetujuan Interaktif Telegram untuk aksi finalisasi/perubahan data
    needs_approval, reason = _check_browser_approval_needed(clean_instruction)
    if needs_approval:
        approved = await request_approval(
            action_title="Eksekusi Browser — Aksi Finalisasi / Perubahan Data",
            detail=(
                f"Alasan: {reason}\n"
                f"Profil Browser: {BROWSER_PROFILE_DIR}\n"
                f"Instruksi:\n{clean_instruction}"
            ),
        )
        if not approved:
            return (
                "[DITOLAK USER] User menolak aksi browser yang bersifat "
                "finalisasi/perubahan data melalui Telegram. Kamu DILARANG mengulangi aksi ini."
            )

    # Perintah khusus untuk menutup Chrome yang sedang dibiarkan terbuka (media/YouTube/Spotify)
    if _CLOSE_BROWSER_RE.match(clean_instruction):
        async with _browser_lock:
            if _active_browser is not None:
                try:
                    await _active_browser.stop()
                except Exception as close_err:
                    logger.warning(f"[WEB AGENT] Gagal menutup browser aktif: {close_err}")
                _active_browser = None
                return "[Browser] Jendela browser berhasil ditutup dan sesi login tetap tersimpan di `browser_profile/`."
            return "[Browser] Tidak ada jendela browser otonom yang sedang terbuka."

    if not GEMINI_API_KEY:
        return "[Browser Error] GEMINI_API_KEY belum diisi di file .env."

    browser_system_extension = (
        "Kamu adalah asisten browser otonom J.A.R.V.I.S. yang berjalan di Google Chrome lokal "
        "dengan profil persisten (`browser_profile/`), di mana akun seperti BINUSMAYA, YouTube, "
        "dan Spotify umumnya sudah login.\n"
        "Aturan eksekusi:\n"
        "1. Untuk aplikasi SPA (seperti `lms.binus.ac.id`), tunggu konten utama selesai dimuat "
        "sebelum membaca atau mengklik elemen.\n"
        "2. Jika halaman berhenti di layar login SSO, autentikasi 2FA, atau CAPTCHA yang butuh "
        "tindakan manual user, JANGAN menebak kredensial atau melewati CAPTCHA; segera panggil "
        "`finish` dengan `success=False` dan jelaskan hambatan secara jujur.\n"
        "3. Jika diminta memutar media di YouTube/Spotify, pastikan mengklik item/tombol Putar "
        "(Play) sampai pemutaran aktif, dan jangan menutup tab tersebut.\n"
        "4. Akhiri tugas dengan memanggil `finish` berisi ringkasan hasil pengamatan yang rapi "
        "dan faktual dalam Bahasa Indonesia."
    )

    want_keep_alive = _should_keep_browser_alive(clean_instruction)

    async with _browser_lock:
        # Jika browser lama sudah ditutup manual oleh user, bersihkan referensinya
        if _active_browser is not None and not _is_chrome_process_alive(_active_browser):
            try:
                await _active_browser.stop()
            except Exception:
                pass
            _active_browser = None

        if _active_browser is not None:
            browser = _active_browser
            # Pertahankan browser tetap hidup jika sebelumnya dibuka untuk pemutaran media
            browser.keep_alive = bool(browser.keep_alive or want_keep_alive)
        else:
            browser = _create_browser(keep_alive=want_keep_alive)

        last_error = ""
        try:
            for model_name in BROWSER_MODEL_PRIORITY:
                try:
                    logger.info(
                        f"[WEB AGENT] Menjalankan tugas browser dengan model Gemini '{model_name}' "
                        f"(max_steps={MAX_BROWSER_STEPS}, keep_alive={browser.keep_alive})"
                    )
                    llm = ChatGoogle(model=model_name, api_key=GEMINI_API_KEY)
                    browser_agent = BrowserAgent(
                        task=clean_instruction,
                        llm=llm,
                        browser=browser,
                        extend_system_message=browser_system_extension,
                        workspace=str(BROWSER_WORKSPACE_DIR),
                        judge=False,
                    )
                    result = await browser_agent.run(
                        max_steps=MAX_BROWSER_STEPS,
                        timeout=BROWSER_RUN_TIMEOUT_SEC,
                    )

                    if browser.keep_alive and _is_chrome_process_alive(browser):
                        _active_browser = browser
                    else:
                        _active_browser = None

                    output_text = _extract_agent_output(result)
                    errors = result.errors() if hasattr(result, "errors") else []
                    status = getattr(result, "status", "unknown")
                    steps = getattr(result, "steps", 0)

                    # Jika gagal sebelum langkah browser berjalan akibat error API/model, coba model cadangan
                    if status == "error" and steps == 0 and errors:
                        err_joined = "; ".join(errors)
                        last_error = err_joined
                        is_browser_err = "Browser(" in err_joined or "Chrome" in err_joined or "DevTools" in err_joined
                        if not is_browser_err:
                            logger.warning(f"[WEB AGENT] Model {model_name} gagal preflight/API ({err_joined}); mencoba fallback...")
                            continue

                    if status == "completed":
                        if not output_text:
                            return f"[Browser Selesai ({steps} langkah)] Tugas browser selesai dijalankan."
                        note = (
                            "\n\n_(Browser Chrome dibiarkan terbuka agar pemutaran/sesi tetap aktif.)_"
                            if browser.keep_alive and _active_browser is not None
                            else ""
                        )
                        return f"{output_text[:3400]}{note}"

                    # Tangani status max_steps / timeout / error dengan ringkasan informatif
                    err_info = f" | Error: {'; '.join(errors)}" if errors else ""
                    if output_text:
                        return (
                            f"[Browser Berhenti ({status}, {steps}/{MAX_BROWSER_STEPS} langkah){err_info}]\n"
                            f"{output_text[:3000]}"
                        )
                    last_error = f"Status={status}, steps={steps}{err_info}"
                    break
                except Exception as exc:
                    last_error = f"{exc.__class__.__name__}: {exc}"
                    logger.warning(f"[WEB AGENT] Model {model_name} melempar exception ({last_error}); mencoba fallback...")
                    if "Chrome" in last_error or "Browser" in last_error:
                        break
                    await asyncio.sleep(2)
        finally:
            if not browser.keep_alive:
                try:
                    await browser.stop()
                except Exception:
                    pass
                if _active_browser is browser:
                    _active_browser = None

        return f"[Browser Gagal] Tidak dapat menyelesaikan tugas browser: {last_error[:1500]}"
