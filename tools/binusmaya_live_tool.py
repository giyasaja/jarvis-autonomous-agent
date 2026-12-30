"""
binusmaya_live_tool.py — Plugin Drop-in: Pembaca Real-Time BINUSMAYA LMS
=========================================================================
Dimuat otomatis oleh `tool_loader.py` melalui ekspor `TOOLS = [cek_binusmaya_realtime]`.

Menggunakan Direct URL Routing (`lms.binus.ac.id/lms/...`) dengan `playwright.async_api`,
anchor `COURSE_CODE_RE`, modal/session guard, serta selective safe drill-down:
  - Layer A: Structured scrapers (`_scrape_assessment`, `_scrape_attendance`,
    `_scrape_forum`, `_scrape_schedule`) -> dict/list Python bersih.
  - Layer B: Formatters -> `jalankan_binusmaya_fastpath()` (0-LLM compact cards)
    dan `cek_binusmaya_realtime()` (konteks terstruktur + SOP untuk LLM).

HARD SAFETY RULE: Dilarang menavigasi ke `/lms/course/assessment-student/...` (Level 4)
atau mengklik tombol `CONTINUE` / `START` / `BEGIN` / `ATTEMPT`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from playwright.async_api import async_playwright

try:
    from lms_watcher import BROWSER_PROFILE_LOCK, PROFILE_DIR
except Exception:  # pragma: no cover
    PROFILE_DIR = str((Path(__file__).resolve().parent.parent / "browser_profile").resolve())
    BROWSER_PROFILE_LOCK = threading.Lock()

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Direct URLs, Konstanta Waktu, & Regex Anchor Universal
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent.parent
SOP_PATH = PROJECT_ROOT / "knowledge" / "binusmaya_sop.md"
WIB_TZ = timezone(timedelta(hours=7))

PORTAL_URL = "https://binusmaya.binus.ac.id/"
LMS_BASE_URL = "https://lms.binus.ac.id/lms"
LMS_DASHBOARD_URL = f"{LMS_BASE_URL}/dashboard"
ASSESSMENT_URL = f"{LMS_BASE_URL}/assessment"
ATTENDANCE_URL = f"{LMS_BASE_URL}/attendance"
LMS_ASSESSMENT_URL = ASSESSMENT_URL
LMS_ATTENDANCE_URL = ATTENDANCE_URL
DEFAULT_SEMESTER_CODE = os.getenv("BINUS_SEMESTER_CODE", "2610")
FORUM_URL = f"{LMS_BASE_URL}/forum/{DEFAULT_SEMESTER_CODE}"
SCHEDULE_MONTH_URL = f"{LMS_BASE_URL}/schedule/{datetime.now(WIB_TZ).strftime('%Y-%m')}"

_PAGE_TIMEOUT_MS = 30_000
_NETWORKIDLE_TIMEOUT_MS = 10_000
_HYDRATION_TIMEOUT_SEC = 10.0
_DETAIL_TIMEOUT_MS = 8_000
_ATTENDANCE_DETAIL_TIMEOUT_MS = 6_000
_LOCK_WAIT_TIMEOUT_SEC = 45.0
_MAX_RAW_DATA_CHARS = 6_000

_LOGIN_EXPIRED_MSG = "⚠️ Sesi login LMS BINUSMAYA habis. Jalankan auth.py untuk login ulang."

# Anchor wajib untuk seluruh kartu matkul valid (menolak modal Attention! & kartu hantu)
COURSE_CODE_RE = re.compile(r"\b[A-Z]{4}\d{7}\b")
_CLASS_CODE_INLINE_RE = re.compile(
    r"\b(?:L[A-Z]\d{2}|B[A-Z]\d{2})(?:\s*-\s*(?:LEC|LAB|TUT|SEM))?\b",
    re.IGNORECASE,
)
_CLASS_CODE_TOKEN_RE = re.compile(
    r"^(?:L[A-Z]\d{2}|B[A-Z]\d{2})(?:\s*-\s*(?:LEC|LAB|TUT|SEM))?$",
    re.IGNORECASE,
)

# Guardrails keras anti-Level 4 (mencegah terpicunya timer ujian / attempt)
_FORBIDDEN_ASSESSMENT_URL_FRAGMENT = "/assessment-student/"
_FORBIDDEN_ASSESSMENT_BTN_RE = re.compile(r"\b(?:continue|start|begin|attempt)\b", re.IGNORECASE)

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_IGNORED_CHROME_LINES = {
    "BINUSMAYA",
    "LEARNING MANAGEMENT SYSTEM",
    "Role",
    "CHANGE",
    "Student",
    "Dashboard",
    "Courses",
    "Forum",
    "Assessment",
    "Gradebook",
    "Attendance",
    "Schedule",
    "Announcement",
    "Attention!",
}

_VALID_FOKUS = ("semua", "assessment", "forum", "attendance", "schedule")
_FOKUS_ALIASES: dict[str, str] = {
    "": "semua",
    "all": "semua",
    "lengkap": "semua",
    "rekap": "semua",
    "tugas": "assessment",
    "assignment": "assessment",
    "assessments": "assessment",
    "kuis": "assessment",
    "quiz": "assessment",
    "diskusi": "forum",
    "forums": "forum",
    "absen": "attendance",
    "absensi": "attendance",
    "presensi": "attendance",
    "kehadiran": "attendance",
    "jatah_bolos": "attendance",
    "jatah bolos": "attendance",
    "jadwal": "schedule",
    "jadwal_kuliah": "schedule",
    "jadwal kuliah": "schedule",
    "kelas": "schedule",
    "vicon": "schedule",
}

_ASSESSMENT_PENDING_RE = re.compile(
    r"(?:([1-9]\d*)\s*assessments?\s*needs?\s*to\s*be\s*submitted|needs?\s*to\s*be\s*submitted|"
    r"([1-9]\d*)\s*assessments?\s*pending)",
    re.IGNORECASE,
)
_ASSESSMENT_ZERO_RE = re.compile(
    r"(?:there\s+is\s+no\s+assessment\s+to\s+be\s+done|\ball\s+done\b|\b0\s+assessments?\b|\b0\s+pending\b)",
    re.IGNORECASE,
)
_ASSESS_LEVEL3_DONE_RE = re.compile(r"\b(?:completed|graded|done|finished|submitted)\b", re.IGNORECASE)
_ASSESS_LEVEL3_OPEN_RE = re.compile(
    r"\b(?:in\s+progress|not\s+started|overdue|not\s+submitted|open|pending)\b",
    re.IGNORECASE,
)

_SCHEDULE_BADGES = ("Onsite Class", "Online Class", "Assignment", "Administration")
_SCHEDULE_DATE_HEADER_RE = re.compile(
    r"^(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun|Sen|Sel|Rab|Kam|Jum|Sab|Min)[a-z]*[\s,]+\d{1,2}(?:\s+[A-Za-z]{3,9})?|"
    r"\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Mei|Jun|Jul|Aug|Agu|Sep|Oct|Okt|Nov|Dec|Des)[a-z]*(?:\s+20\d{2})?|"
    r"Today|Hari Ini)$",
    re.IGNORECASE,
)
_CALENDAR_GARBAGE_RE = re.compile(
    r"(?:S\s*M\s*T\s*W\s*T\s*F\s*S|SMTWTFS|JanFebMar|AprMayJun|JulAugSep|OctNovDec|"
    r"^(?:20\d{2})$|^[\d\s]+$)",
    re.IGNORECASE,
)

_FALLBACK_ATTENDANCE_RULE = (
    "Aturan Jatah Bolos BINUS: <=6 sesi = maks 1x; 7-13 sesi = maks 2x F2F & 2x Vicon; "
    ">13 sesi = maks 4x F2F & 4x Vicon. Pisahkan LEC dan LAB, dan beri peringatan jika sisa <= 1."
)

_ASYNC_LOCK_GUARD = threading.Lock()
_LOOP_LOCKS: dict[int, asyncio.Lock] = {}


def get_forum_url(semester_code: str | None = None) -> str:
    """Membangun URL langsung halaman Forum BINUSMAYA berdasarkan kode semester."""
    code = (semester_code or os.getenv("BINUS_SEMESTER_CODE") or DEFAULT_SEMESTER_CODE).strip()
    return f"{LMS_BASE_URL}/forum/{code}"


def get_schedule_url(target: datetime | date | str | None = None) -> str:
    """
    Membangun URL langsung halaman Schedule bulanan (`/lms/schedule/{YYYY-MM}`)
    atau tanggal spesifik (`/lms/schedule/{YYYY-MM-DD}`).
    """
    if isinstance(target, str):
        clean = target.strip()
        if re.fullmatch(r"20\d{2}-\d{2}(?:-\d{2})?", clean):
            return f"{LMS_BASE_URL}/schedule/{clean}"
        dt = datetime.now(WIB_TZ)
        return f"{LMS_BASE_URL}/schedule/{dt.strftime('%Y-%m')}"
    if isinstance(target, datetime):
        return f"{LMS_BASE_URL}/schedule/{target.strftime('%Y-%m')}"
    if isinstance(target, date):
        return f"{LMS_BASE_URL}/schedule/{target.strftime('%Y-%m-%d')}"
    dt = datetime.now(WIB_TZ)
    return f"{LMS_BASE_URL}/schedule/{dt.strftime('%Y-%m')}"


def _get_async_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    with _ASYNC_LOCK_GUARD:
        lock = _LOOP_LOCKS.get(loop_id)
        if lock is None:
            lock = asyncio.Lock()
            _LOOP_LOCKS[loop_id] = lock
        return lock


def _strip_invisible(text: str) -> str:
    """Menghapus karakter Unicode tak terlihat (`\u200b`, `\u200c`, `\u200d`, `\ufeff`) dan NBSP."""
    return _ZERO_WIDTH_RE.sub("", text or "").replace("\u00a0", " ")


def _clean_text_lines(raw_text: str) -> list[str]:
    """Membersihkan teks halaman dari karakter tak terlihat, chrome UI, copyright, dan duplikat."""
    cleaned: list[str] = []
    for raw_line in _strip_invisible(raw_text).splitlines():
        line = " ".join(raw_line.split()).strip()
        if not line or line in _IGNORED_CHROME_LINES or line.startswith("© "):
            continue
        if cleaned and cleaned[-1] == line:
            continue
        cleaned.append(line)
    return cleaned


def _normalize_fokus(fokus: str | None) -> tuple[str, bool]:
    raw = re.sub(r"\s+", " ", _strip_invisible(str(fokus or "semua")).strip().lower())
    mapped = _FOKUS_ALIASES.get(raw, raw)
    if mapped in _VALID_FOKUS:
        return mapped, True
    return "semua", False


def _normalize_wib_time(text: str) -> str:
    """Mengubah `UTC+7` / `GMT+7` menjadi `WIB` dan merapikan spasi."""
    res = re.sub(r"\b(?:UTC|GMT)\s*\+\s*7\b", "WIB", _strip_invisible(text or ""), flags=re.IGNORECASE)
    return " ".join(res.split()).strip()


def _truncate_text(text: str, limit: int) -> str:
    clean = (text or "").strip()
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 22)].rstrip() + "\n... [data dipotong]"


def _load_sop_reference() -> str:
    """Memuat SOP referensi BINUSMAYA dari `knowledge/binusmaya_sop.md`."""
    sop_text = ""
    if SOP_PATH.exists():
        try:
            sop_text = SOP_PATH.read_text(encoding="utf-8", errors="replace").strip()
        except Exception as exc:  # pragma: no cover
            logger.warning("[BINUSMAYA LIVE] Gagal membaca %s: %s", SOP_PATH, exc)
    if not sop_text:
        return _FALLBACK_ATTENDANCE_RULE
    lower_sop = sop_text.lower()
    if "f2f" in lower_sop and "vicon" in lower_sop:
        return sop_text
    return f"{sop_text}\n\n{_FALLBACK_ATTENDANCE_RULE}"


# ---------------------------------------------------------------------------
# Universal Course Card Anchor & Pembersihan Nama Matkul
# ---------------------------------------------------------------------------
def _strip_codes_for_display(text: str) -> str:
    """Menghapus kode mata kuliah (`COMP...`) dan kode kelas (`LB20`, `BC20`) dari tampilan Telegram."""
    cleaned = COURSE_CODE_RE.sub("", _strip_invisible(text or ""))
    cleaned = _CLASS_CODE_INLINE_RE.sub("", cleaned)
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"(?:\s*[—–\-·|]+\s*){2,}", " — ", cleaned)
    cleaned = re.sub(r"\s*[—–\-·|]+\s*$", "", cleaned)
    cleaned = re.sub(r"^\s*[—–\-·|]+\s*", "", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned.strip()


def _extract_course_name_and_code(card_text: str) -> tuple[str, str] | None:
    """
    Universal Course Card Validator:
      - Kartu WAJIB mengandung kode matkul BINUS (`COURSE_CODE_RE`, mis. `SCIE6067004`).
      - Mengembalikan `(nama_matkul_bersih, kode_matkul)` atau `None` jika kartu tidak valid /
        modal `Attention!`.
    """
    lines = _clean_text_lines(card_text)
    if not lines:
        return None
    joined = "\n".join(lines)
    if lines[0].lower().startswith("attention!"):
        return None

    code_match = COURSE_CODE_RE.search(joined)
    if not code_match:
        return None
    course_code = code_match.group(0)

    code_line_idx = next((idx for idx, line in enumerate(lines) if course_code in line), 0)
    candidate_name = ""

    for line in lines[:code_line_idx]:
        if _CLASS_CODE_TOKEN_RE.match(line) or line.upper() in {"LEC", "LAB", "TUT", "SEM"}:
            continue
        cleaned = _strip_codes_for_display(line)
        if cleaned and len(cleaned) >= 2:
            candidate_name = cleaned
            break

    if not candidate_name:
        same_line_cleaned = _strip_codes_for_display(lines[code_line_idx])
        if same_line_cleaned and len(same_line_cleaned) >= 2:
            candidate_name = same_line_cleaned

    if not candidate_name:
        for line in lines[code_line_idx + 1 :]:
            cleaned = _strip_codes_for_display(line)
            if cleaned and not _CLASS_CODE_TOKEN_RE.match(line):
                candidate_name = cleaned
                break

    if not candidate_name:
        return None
    return candidate_name, course_code


def _assert_safe_assessment_url(url: str) -> None:
    """Menjamin navigasi Assessment tidak pernah menyentuh Level 4 (`/assessment-student/`)."""
    if _FORBIDDEN_ASSESSMENT_URL_FRAGMENT in (url or "").lower():
        raise ValueError(f"Blocked unsafe Level-4 assessment URL: {url}")


def _is_safe_click_target(text: str, href: str = "") -> bool:
    """Menolak klik terhadap tombol ujian (`CONTINUE`, `START`, `BEGIN`, `ATTEMPT`) atau link Level 4."""
    if _FORBIDDEN_ASSESSMENT_URL_FRAGMENT in (href or "").lower():
        return False
    if _FORBIDDEN_ASSESSMENT_BTN_RE.search(_strip_invisible(text or "")):
        return False
    return True


# ---------------------------------------------------------------------------
# Global Navigation, Modal Guard, Tab Switching, & Lock Lifecycle
# ---------------------------------------------------------------------------
async def _is_login_page(page: Any) -> bool:
    url_lower = (page.url or "").lower()
    if any(marker in url_lower for marker in ("login", "signin", "auth", "microsoftonline", "adfs")):
        return True
    try:
        if await page.locator("input[type='password']:visible, input[name='loginfmt']:visible").count() > 0:
            return True
    except Exception:
        pass
    try:
        body_lower = _strip_invisible(await page.locator("body").inner_text(timeout=2000)).lower()
        if any(
            phrase in body_lower
            for phrase in (
                "your session has expired",
                "redirected to the login page",
                "sign in to your account",
                "pick an account",
                "enter password",
            )
        ):
            return True
        if "running period" in body_lower and "not available" in body_lower:
            return True
    except Exception:
        pass
    return False


async def _dismiss_attention_modals(page: Any) -> None:
    """Menutup popup/modal `Attention!` secara aman bila muncul di halaman LMS (kecuali modal sesi habis)."""
    modal_sel = "[role='dialog']:visible, [class*='modal']:visible"
    try:
        modals = page.locator(modal_sel)
        count = min(await modals.count(), 4)
        for idx in range(count):
            modal = modals.nth(idx)
            txt = _strip_invisible(await modal.inner_text(timeout=1000) or "")
            txt_low = txt.lower()
            if "attention" not in txt_low:
                continue
            if "session has expired" in txt_low or "redirected to the login page" in txt_low:
                continue
            close_sel = (
                "button[aria-label*='close' i], button:has-text('Close'), "
                "button:has-text('OK'), button:has-text('Tutup'), [class*='close']"
            )
            btns = modal.locator(close_sel)
            if await btns.count() > 0 and await btns.first.is_visible():
                await btns.first.click(timeout=2000)
                await page.wait_for_timeout(300)
    except Exception:
        pass


async def _attempt_portal_lms_handoff(page: Any) -> bool:
    """
    Mencoba 1x auto-handoff SSO diam-diam melalui portal utama `binusmaya.binus.ac.id`
    saat token `lms.binus.ac.id` kedaluwarsa tetapi sesi portal masih aktif.
    Mengembalikan True jika berhasil memperoleh sesi LMS aktif, False jika portal
    juga meminta login / handoff gagal.
    """
    logger.info("[BINUSMAYA LIVE] Sesi LMS expired; mencoba 1x auto-handoff via %s", PORTAL_URL)
    print("[BINUSMAYA LIVE] 🔄 Sesi LMS expired; mencoba 1x auto-handoff via portal...", flush=True)
    popup_page: Any = None
    try:
        await page.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=_PAGE_TIMEOUT_MS)
        try:
            await page.wait_for_load_state("networkidle", timeout=6_000)
        except Exception:
            pass

        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            if await _is_login_page(page):
                return False
            try:
                body_len = len(" ".join(_strip_invisible(await page.locator("body").inner_text(timeout=1500)).split()))
            except Exception:
                body_len = 0
            if body_len >= 60:
                break
            await page.wait_for_timeout(300)

        if await _is_login_page(page):
            return False

        lms_el = page.get_by_text("LMS", exact=True).first
        if await lms_el.count() == 0:
            return False

        target_page = page
        try:
            async with page.context.expect_page(timeout=8_000) as new_pg_info:
                await lms_el.click(timeout=5_000)
            popup_page = await new_pg_info.value
            target_page = popup_page
        except Exception:
            await page.wait_for_timeout(3_500)

        try:
            await target_page.wait_for_load_state("networkidle", timeout=8_000)
        except Exception:
            pass
        await target_page.wait_for_timeout(1_200)

        if "lms.binus.ac.id" not in (target_page.url or "").lower():
            return False
        if await _is_login_page(target_page):
            return False
        return True
    except Exception as exc:
        logger.debug("[BINUSMAYA LIVE] Auto-handoff portal gagal: %s", exc)
        return False
    finally:
        if popup_page is not None:
            try:
                await popup_page.close()
            except Exception:
                pass


async def _open_lms_page(page: Any, url: str, _allow_handoff: bool = True) -> tuple[bool, str]:
    """
    Membuka rute LMS BINUSMAYA secara langsung dengan menunggu hidrasi SPA,
    menutup modal `Attention!`, menjaga terhadap redirect login/SSO, serta
    mencoba maksimal 1x auto-handoff via portal utama jika modal expired muncul.
    """
    _assert_safe_assessment_url(url)
    await page.goto(url, wait_until="domcontentloaded", timeout=_PAGE_TIMEOUT_MS)

    try:
        await page.wait_for_load_state("networkidle", timeout=_NETWORKIDLE_TIMEOUT_MS)
    except Exception:
        pass

    spinner_sel = (
        "[class*='spinner']:visible, [class*='loading']:visible, "
        "[role='progressbar']:visible, .ant-spin-spinning:visible, .MuiCircularProgress-root:visible"
    )
    deadline = time.monotonic() + _HYDRATION_TIMEOUT_SEC
    while time.monotonic() < deadline:
        if await _is_login_page(page):
            if _allow_handoff and await _attempt_portal_lms_handoff(page):
                return await _open_lms_page(page, url, _allow_handoff=False)
            return False, _LOGIN_EXPIRED_MSG

        try:
            spinner_count = await page.locator(spinner_sel).count()
        except Exception:
            spinner_count = 0

        body_len = 0
        try:
            body_text = _strip_invisible(await page.locator("body").inner_text(timeout=2000))
            body_len = len(" ".join(body_text.split()))
        except Exception:
            body_len = 0

        if spinner_count == 0 and body_len >= 80:
            break
        await page.wait_for_timeout(350)

    if await _is_login_page(page):
        if _allow_handoff and await _attempt_portal_lms_handoff(page):
            return await _open_lms_page(page, url, _allow_handoff=False)
        return False, _LOGIN_EXPIRED_MSG

    await _dismiss_attention_modals(page)
    return True, ""


async def _switch_lms_tab(page: Any, tab_name: str) -> bool:
    """Mengklik tab persis `LAB` atau `LEC` dan menunggu status aktif & kartu selesai render."""
    pattern = re.compile(rf"^\s*{re.escape(tab_name)}\s*$", re.IGNORECASE)
    selectors = (
        page.locator("[role='tab'], button, a, li").filter(has_text=pattern),
        page.get_by_text(tab_name, exact=True),
    )

    before_body = ""
    try:
        before_body = _strip_invisible(await page.locator("body").inner_text(timeout=1500))
    except Exception:
        pass
    before_snap = before_body[:600]
    before_codes = set(COURSE_CODE_RE.findall(before_body))

    for loc in selectors:
        try:
            count = await loc.count()
            for idx in range(min(count, 6)):
                item = loc.nth(idx)
                if not await item.is_visible():
                    continue
                txt = " ".join(_strip_invisible(await item.inner_text() or "").split())
                if not pattern.match(txt):
                    continue
                await item.click(timeout=6000)
                try:
                    await page.wait_for_load_state("networkidle", timeout=3500)
                except Exception:
                    pass
                start_wait = time.monotonic()
                deadline = start_wait + 6.0
                while time.monotonic() < deadline:
                    await page.wait_for_timeout(300)
                    try:
                        aria_sel = await item.get_attribute("aria-selected")
                        cls_val = (await item.get_attribute("class") or "").lower()
                        is_active = aria_sel == "true" or "active" in cls_val
                        after_body = _strip_invisible(await page.locator("body").inner_text(timeout=1500))
                        after_codes = set(COURSE_CODE_RE.findall(after_body))
                        if after_codes and (after_codes != before_codes):
                            break
                        if after_codes and is_active and after_body[:600] != before_snap:
                            break
                        if after_codes and is_active and (time.monotonic() - start_wait) >= 1.2:
                            break
                    except Exception:
                        break
                await page.wait_for_timeout(400)
                return True
        except Exception:
            continue
    return False


async def _collect_valid_course_cards(page: Any, tab_name: str = "") -> list[dict[str, Any]]:
    """
    Mengumpulkan kartu mata kuliah valid di area konten utama (di luar modal/dialog)
    yang cocok dengan `COURSE_CODE_RE`, beserta key komposit `(tab_name, code)` dan href
    agar tidak pernah bertabrakan antar tab `LAB` dan `LEC`.
    """
    tab_prefix = (tab_name or "").strip().upper()
    raw_items: list[dict[str, Any]] = await page.evaluate(
        r"""(tabPrefix) => {
            const codeRe = /\b[A-Z]{4}\d{7}\b/;
            const clean = (s) => (s || '').replace(/[\u200b\u200c\u200d\ufeff]/g, '').replace(/\u00a0/g, ' ').trim();
            const isVisible = (el) => {
                if (!el) return false;
                const st = window.getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden') return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            };
            const inModal = (el) => Boolean(el.closest('[role="dialog"], [class*="modal" i]'));

            // Bersihkan penanda lama agar tidak terjadi tabrakan antar tab LAB vs LEC
            for (const oldEl of document.querySelectorAll('[data-jarvis-card-code], [data-jarvis-card-key]')) {
                oldEl.removeAttribute('data-jarvis-card-code');
                oldEl.removeAttribute('data-jarvis-card-key');
            }

            const candidates = Array.from(document.querySelectorAll('a, article, [class*="card" i], [class*="course" i]'));
            const results = [];
            const seenCodes = new Set();

            for (const el of candidates) {
                if (!isVisible(el) || inModal(el)) continue;
                const txt = clean(el.innerText);
                if (!txt || txt.length > 900 || /^attention!/i.test(txt)) continue;
                const m = txt.match(codeRe);
                if (!m) continue;
                // Pilih elemen kartu paling spesifik (jangan pilih kontainer yang membungkus banyak kode matkul)
                const allCodes = txt.match(/\b[A-Z]{4}\d{7}\b/g) || [];
                const uniqueCodes = new Set(allCodes);
                if (uniqueCodes.size > 1) continue;
                const code = m[0];
                if (seenCodes.has(code)) continue;
                seenCodes.add(code);

                let href = el.getAttribute('href') || '';
                if (!href) {
                    const anchor = el.closest('a[href]') || el.querySelector('a[href]');
                    if (anchor) href = anchor.getAttribute('href') || '';
                }
                const key = tabPrefix ? `${tabPrefix}:${code}` : code;
                el.setAttribute('data-jarvis-card-code', code);
                el.setAttribute('data-jarvis-card-key', key);
                results.push({ code, key, text: txt, href });
            }
            return results;
        }""",
        tab_prefix,
    )

    valid_cards: list[dict[str, Any]] = []
    for item in raw_items or []:
        parsed = _extract_course_name_and_code(item.get("text", ""))
        if not parsed:
            continue
        course_name, course_code = parsed
        card_key = item.get("key") or (f"{tab_prefix}:{course_code}" if tab_prefix else course_code)
        valid_cards.append(
            {
                "code": course_code,
                "key": card_key,
                "course": course_name,
                "text": _strip_invisible(item.get("text", "")),
                "href": item.get("href", ""),
            }
        )
    return valid_cards


async def _run_with_lms_page(worker_fn: Callable[[Any], Awaitable[tuple[bool, Any]]]) -> tuple[bool, Any]:
    """Menjalankan Playwright async secara eksklusif di atas profil persisten dengan lock ganda."""
    async_lock = _get_async_lock()
    async with async_lock:
        acquired = await asyncio.to_thread(BROWSER_PROFILE_LOCK.acquire, True, _LOCK_WAIT_TIMEOUT_SEC)
        if not acquired:
            return False, (
                "⚠️ Profil browser BINUSMAYA sedang digunakan oleh proses pengecekan berkala. "
                "Coba lagi beberapa detik lagi."
            )
        try:
            async with async_playwright() as p:
                context = await p.chromium.launch_persistent_context(
                    user_data_dir=PROFILE_DIR,
                    channel="chrome",
                    headless=True,
                    accept_downloads=False,
                    args=["--disable-blink-features=AutomationControlled"],
                    ignore_default_args=["--enable-automation"],
                )
                try:
                    page = context.pages[0] if context.pages else await context.new_page()
                    page.set_default_timeout(_PAGE_TIMEOUT_MS)
                    return await worker_fn(page)
                finally:
                    await context.close()
        except Exception as exc:
            if type(exc).__name__ == "TimeoutError" or "timeout" in str(exc).lower():
                return False, "⚠️ Halaman BINUSMAYA lambat atau timeout. Silakan ulangi beberapa saat lagi."
            return False, f"⚠️ Gagal membaca BINUSMAYA secara real-time ({exc.__class__.__name__}: {exc})."
        finally:
            BROWSER_PROFILE_LOCK.release()


# ---------------------------------------------------------------------------
# MODULE A — Assessment (Selective Safe 3-Level Drill-Down)
# ---------------------------------------------------------------------------
def _extract_pending_assessment_count(text: str) -> int:
    """Mengembalikan jumlah tugas pending (> 0), atau 0 bila `0 assessment` / `All Done` / kosong."""
    clean = _strip_invisible(text or "")
    explicit_m = re.search(
        r"\b(\d+)\s*assessments?\s*(?:needs?\s*to\s*be\s*submitted|pending)\b",
        clean,
        re.IGNORECASE,
    )
    if explicit_m:
        return int(explicit_m.group(1))
    if _ASSESSMENT_ZERO_RE.search(clean):
        return 0
    if _ASSESSMENT_PENDING_RE.search(clean):
        return 1
    num_m = re.search(r"\b([1-9]\d*)\s*assessments?\b", clean, re.IGNORECASE)
    if num_m:
        return int(num_m.group(1))
    return 0


def _parse_assessment_level1_cards(tab_cards: dict[str, list[str]]) -> dict[str, Any]:
    """Mem-parse kartu Level 1 per tab (`LAB`/`LEC`) memakai anchor wajib `COURSE_CODE_RE`."""
    tabs_data: dict[str, dict[str, list[dict[str, Any]]]] = {
        "LEC": {"active": [], "safe": []},
        "LAB": {"active": [], "safe": []},
    }
    total_valid = 0

    for tab_name in ("LEC", "LAB"):
        seen_codes: set[str] = set()
        for raw_card in tab_cards.get(tab_name, []):
            parsed = _extract_course_name_and_code(raw_card)
            if not parsed:
                continue
            course_name, course_code = parsed
            if course_code in seen_codes:
                continue
            seen_codes.add(course_code)
            total_valid += 1

            clean_card = _strip_invisible(raw_card)
            task_count = _extract_pending_assessment_count(clean_card)

            if task_count > 0:
                tabs_data[tab_name]["active"].append(
                    {
                        "course": course_name,
                        "code": course_code,
                        "count": task_count,
                        "tab": tab_name,
                        "items": [],
                        "raw": clean_card,
                    }
                )
            else:
                tabs_data[tab_name]["safe"].append({"course": course_name, "code": course_code})

    return {"ok": True, "tabs": tabs_data, "total_cards": total_valid}


def _parse_assessment_level2_categories(category_items: list[dict[str, str]]) -> list[dict[str, str]]:
    """Menyaring kategori Assessment Level 2 yang memiliki tanggungan pending (> 0)."""
    pending_cats: list[dict[str, str]] = []
    for item in category_items:
        txt = _strip_invisible(item.get("text", ""))
        href = item.get("href", "")
        if not txt or not _is_safe_click_target(txt, href):
            continue
        if _extract_pending_assessment_count(txt) > 0:
            pending_cats.append({"text": txt, "href": href})
    return pending_cats


def _parse_assessment_level3_items(task_card_texts: list[str]) -> list[dict[str, str]]:
    """
    Mem-parse kartu tugas Level 3 dan menyaring hanya item yang BELUM selesai
    (`In Progress`, `Not Started`, `Overdue`, atau selain `Completed`).
    Mengambil `Due` secara ketat dari blok label `Due` (multi-baris) dan
    TIDAK pernah fallback ke timestamp `Start`.
    """
    items: list[dict[str, str]] = []
    seen_titles: set[str] = set()

    stop_token_re = re.compile(
        r"^(?:STATUS|Start|Due(?:\s+Date)?|Completed|In\s+Progress|Not\s+Started|Overdue|"
        r"Not\s+Submitted|Graded|Submitted|CONTINUE|START|BEGIN|ATTEMPT|VIEW|DETAIL)\b",
        re.IGNORECASE,
    )
    bare_dt_re = re.compile(
        r"^(?:\d{1,2}\s+[A-Za-z]{3,9}\s+20\d{2}(?:[,\s]+\d{1,2}[:.]\d{2}.*)?|"
        r"\d{1,2}[:.]\d{2}(?:\s*(?:UTC|GMT)\s*\+\s*7|\s*WIB)?)$",
        re.IGNORECASE,
    )

    for raw_card in task_card_texts:
        lines = _clean_text_lines(raw_card)
        if not lines:
            continue
        joined = " | ".join(lines)

        # Ekstrak STATUS (mendukung multi-baris: `STATUS\nCompleted`)
        status = ""
        for idx, line in enumerate(lines):
            if re.fullmatch(r"STATUS\s*[:\-]?", line, re.IGNORECASE) and idx + 1 < len(lines):
                next_line = lines[idx + 1].strip()
                if next_line:
                    status = next_line
                    break
            sm_inline = re.match(r"^STATUS\s*[:\-]\s*(.+)$", line, re.IGNORECASE)
            if sm_inline:
                status = sm_inline.group(1).strip()
                break
        if not status:
            status_m = re.search(
                r"\b(Completed|In\s+Progress|Not\s+Started|Overdue|Not\s+Submitted|Graded|Submitted)\b",
                joined,
                re.IGNORECASE,
            )
            status = status_m.group(1).strip() if status_m else ""

        if status and _ASSESS_LEVEL3_DONE_RE.search(status) and not _ASSESS_LEVEL3_OPEN_RE.search(status):
            continue

        # Ekstrak badge sesi (prioritaskan baris badge mandiri seperti S24 agar tidak tertukar judul 'Session 15-24')
        session = ""
        for line in lines:
            badge_m = re.fullmatch(r"(?:S(\d{1,2})|Session\s+(\d{1,2}))", line, re.IGNORECASE)
            if badge_m:
                s_num = badge_m.group(1) or badge_m.group(2)
                session = f"S{s_num}"
                break
        if not session:
            sess_m = re.search(r"\bS(\d{1,2})\b", joined, re.IGNORECASE)
            if sess_m:
                session = f"S{sess_m.group(1)}"

        # Ekstrak Due date & jam WIB HANYA dari blok label `Due` (multi-baris: Due\n21 Dec 2026\n23:59 UTC+7)
        due = ""
        for idx, line in enumerate(lines):
            due_m = re.match(r"^Due(?:\s+Date)?\s*[:\-]?\s*(.*)$", line, re.IGNORECASE)
            if not due_m:
                continue
            parts: list[str] = []
            rem = due_m.group(1).strip()
            if rem:
                parts.append(rem)
            for nxt in lines[idx + 1 : idx + 3]:
                if stop_token_re.match(nxt):
                    break
                parts.append(nxt.strip())
            if parts:
                joined_due = ", ".join(p.rstrip(",") for p in parts if p.strip())
                due = _normalize_wib_time(joined_due)
            break

        # Ekstrak judul tugas (abaikan blok Start, Due, STATUS, tombol CONTINUE/START, badge sesi, dan baris tanggal)
        title = ""
        skip_mode = ""
        for line in lines:
            if re.match(r"^Start(?:\s+Date)?\s*[:\-]?\s*.*$", line, re.IGNORECASE) and not re.search(r"\bassignment\b", line, re.IGNORECASE):
                skip_mode = "start"
                continue
            if re.match(r"^Due(?:\s+Date)?\s*[:\-]?\s*.*$", line, re.IGNORECASE):
                skip_mode = "due"
                continue
            if re.match(r"^STATUS\s*[:\-]?\s*.*$", line, re.IGNORECASE):
                skip_mode = "status"
                continue
            if skip_mode in ("start", "due") and bare_dt_re.match(line):
                continue
            if skip_mode == "status":
                skip_mode = ""
                continue
            skip_mode = ""

            if (_FORBIDDEN_ASSESSMENT_BTN_RE.match(line) and len(line) <= 24) or line.upper() in {"VIEW", "DETAIL", "STATUS"}:
                continue
            if re.fullmatch(r"S\d{1,2}|Session\s+\d{1,2}", line, re.IGNORECASE):
                continue
            if bare_dt_re.match(line):
                continue
            if status and line.lower() == status.lower():
                continue
            title = _strip_codes_for_display(line)
            if title and len(title) >= 3:
                break

        if not title:
            continue
        title_key = title.lower()
        if title_key in seen_titles:
            continue
        seen_titles.add(title_key)

        items.append(
            {
                "title": title,
                "session": session,
                "due": due,
                "status": status or "Pending",
            }
        )

    return items


async def _drill_course_assessment_details(page: Any, course_code: str, href: str) -> list[dict[str, str]]:
    """
    Selective Safe Drill-Down Level 2 -> Level 3 untuk 1 mata kuliah bertanggungan > 0.
    HARD GUARD: tidak pernah mengunjungi `/assessment-student/` atau mengklik `CONTINUE`/`START`.
    """
    collected_items: list[dict[str, str]] = []
    _wait_l2_js = (
        "() => Array.from(document.querySelectorAll('.card__body.class-body'))"
        ".some(el => (el.innerText || '').replace(/[\\u200b\\u200c\\u200d\\ufeff\\s]/g, '').length > 5 "
        "&& /assessment/i.test(el.innerText || ''))"
    )
    _wait_l3_js = (
        "() => Array.from(document.querySelectorAll('.assessment-card, .C--card.assessment-card'))"
        ".some(el => (el.innerText || '').replace(/[\\u200b\\u200c\\u200d\\ufeff\\s]/g, '').length > 10 "
        "&& /(Due|STATUS|Completed|Not Started|In Progress|Overdue)/i.test(el.innerText || ''))"
    )

    if href:
        target_url = href if href.startswith("http") else f"https://lms.binus.ac.id{href}"
        _assert_safe_assessment_url(target_url)
        ok_lvl2, _ = await _open_lms_page(page, target_url)
        if not ok_lvl2:
            return []
    else:
        card_loc = page.locator(f"[data-jarvis-card-code='{course_code}']").first
        if await card_loc.count() == 0:
            return []
        card_txt = _strip_invisible(await card_loc.inner_text(timeout=2000) or "")
        if not _is_safe_click_target(card_txt):
            return []
        await card_loc.click(timeout=_DETAIL_TIMEOUT_MS)
        try:
            await page.wait_for_url("**/lms/course/**", timeout=8000)
        except Exception:
            pass
        try:
            await page.wait_for_function(_wait_l2_js, timeout=10000)
        except Exception:
            await page.wait_for_timeout(1500)
        _assert_safe_assessment_url(page.url)

    try:
        await page.wait_for_function(_wait_l2_js, timeout=10000)
    except Exception:
        pass

    # Level 2: kumpulkan kategori pending (prioritaskan `.card__body.class-body`)
    cat_candidates: list[dict[str, str]] = await page.evaluate(
        r"""() => {
            const clean = (s) => (s || '').replace(/[\u200b\u200c\u200d\ufeff]/g, '').replace(/\u00a0/g, ' ').trim();
            let nodes = Array.from(document.querySelectorAll('.card__body.class-body'));
            if (nodes.length === 0) {
                nodes = Array.from(document.querySelectorAll('a, [class*="card" i], article'));
            }
            const out = [];
            const seen = new Set();
            for (const el of nodes) {
                const r = el.getBoundingClientRect();
                if (r.width === 0 || r.height === 0) continue;
                const txt = clean(el.innerText);
                if (!txt || txt.length > 500 || seen.has(txt)) continue;
                if (/assessment/i.test(txt) || /theory:|lab:/i.test(txt)) {
                    let href = el.getAttribute('href') || '';
                    if (!href) {
                        const a = el.closest('a[href]') || el.querySelector('a[href]');
                        if (a) href = a.getAttribute('href') || '';
                    }
                    el.setAttribute('data-jarvis-cat-idx', String(out.length));
                    seen.add(txt);
                    out.push({ text: txt, href, idx: String(out.length) });
                }
            }
            return out;
        }"""
    )

    pending_cats = _parse_assessment_level2_categories(cat_candidates or [])
    if not pending_cats:
        return []

    level2_url = page.url
    for cat_idx, cat in enumerate(pending_cats):
        try:
            cat_href = cat.get("href", "")
            if cat_href:
                cat_url = cat_href if cat_href.startswith("http") else f"https://lms.binus.ac.id{cat_href}"
                _assert_safe_assessment_url(cat_url)
                ok_lvl3, _ = await _open_lms_page(page, cat_url)
                if not ok_lvl3:
                    continue
            else:
                if cat_idx > 0 and page.url != level2_url:
                    try:
                        await page.go_back(wait_until="domcontentloaded", timeout=8000)
                        await page.wait_for_function(_wait_l2_js, timeout=10000)
                    except Exception:
                        await _open_lms_page(page, level2_url)
                        try:
                            await page.wait_for_function(_wait_l2_js, timeout=10000)
                        except Exception:
                            pass
                cat_first_line = (cat["text"].splitlines()[0] if cat.get("text") else "").strip()[:60]
                cat_loc = page.locator(".card__body.class-body").filter(has_text=cat_first_line).first
                if await cat_loc.count() == 0:
                    cat_loc = page.locator("a, [class*='card' i], article").filter(has_text=cat_first_line).first
                if await cat_loc.count() == 0:
                    continue
                if not _is_safe_click_target(cat["text"]):
                    continue
                await cat_loc.click(timeout=_DETAIL_TIMEOUT_MS)
                try:
                    await page.wait_for_function(_wait_l3_js, timeout=10000)
                except Exception:
                    await page.wait_for_timeout(1200)
                _assert_safe_assessment_url(page.url)

            # Level 3: baca seluruh kartu tugas secara read-only (DILARANG klik CONTINUE/START)
            task_texts: list[str] = await page.evaluate(
                r"""() => {
                    const clean = (s) => (s || '').replace(/[\u200b\u200c\u200d\ufeff]/g, '').replace(/\u00a0/g, ' ').trim();
                    const primary = Array.from(document.querySelectorAll('.assessment-card, .C--card.assessment-card'));
                    let targetNodes = primary.filter(el => {
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    });
                    if (targetNodes.length === 0) {
                        const fallback = Array.from(document.querySelectorAll('[class*="card" i], article')).filter(el => {
                            const r = el.getBoundingClientRect();
                            if (r.width === 0 || r.height === 0) return false;
                            const txt = clean(el.innerText);
                            return txt && txt.length <= 900 && /(Due|STATUS|In Progress|Not Started|Overdue|Completed)/i.test(txt);
                        });
                        targetNodes = fallback.filter(el => !fallback.some(other => other !== el && other.contains(el)));
                    }
                    const out = [];
                    const seen = new Set();
                    for (const el of targetNodes) {
                        const txt = clean(el.innerText);
                        if (!txt || seen.has(txt)) continue;
                        seen.add(txt);
                        out.push(txt);
                    }
                    return out;
                }"""
            )
            collected_items.extend(_parse_assessment_level3_items(task_texts or []))
        except Exception as exc:
            logger.debug("[BINUSMAYA ASSESSMENT L3] Skip kategori %s: %s", cat.get("text", "")[:40], exc)

    return collected_items


async def _scrape_assessment(page: Any) -> dict[str, Any]:
    """Level 1 (`/lms/assessment`) + Selective Safe Drill-Down Level 2/3 hanya untuk matkul bertanggungan > 0."""
    ok, err = await _open_lms_page(page, ASSESSMENT_URL)
    if not ok:
        return {"ok": False, "error": err}

    tab_raw_cards: dict[str, list[str]] = {"LAB": [], "LEC": []}
    tab_href_map: dict[tuple[str, str], str] = {}

    for tab_name in ("LAB", "LEC"):
        await _switch_lms_tab(page, tab_name)
        valid_cards = await _collect_valid_course_cards(page)
        tab_raw_cards[tab_name] = [c["text"] for c in valid_cards]
        for c in valid_cards:
            tab_href_map[(tab_name, c["code"])] = c.get("href", "")

    parsed = _parse_assessment_level1_cards(tab_raw_cards)

    # Selective Drill-Down Level 2 -> Level 3 HANYA untuk matkul dengan tanggungan > 0
    for tab_name in ("LAB", "LEC"):
        active_list = parsed["tabs"][tab_name]["active"]
        if not active_list:
            continue
        for entry in active_list:
            try:
                ok_lvl1, _ = await _open_lms_page(page, ASSESSMENT_URL)
                if not ok_lvl1:
                    break
                await _switch_lms_tab(page, tab_name)
                await _collect_valid_course_cards(page)
                href = tab_href_map.get((tab_name, entry["code"]), "")
                items = await asyncio.wait_for(
                    _drill_course_assessment_details(page, entry["code"], href),
                    timeout=45.0,
                )
                if items:
                    entry["items"] = items
            except Exception as exc:
                logger.debug("[BINUSMAYA ASSESSMENT] Fallback Level 1 untuk %s: %s", entry["course"], exc)

    return parsed


# ---------------------------------------------------------------------------
# MODULE B — Attendance (`/lms/attendance` + Smart Detail Verification)
# ---------------------------------------------------------------------------
def _fallback_maks_absen(total_sessions: int) -> int:
    if total_sessions <= 6:
        return 1
    if total_sessions <= 13:
        return 2
    return 4


def _parse_attendance_overview_card(card_text: str, has_warning_icon: bool = False) -> dict[str, Any] | None:
    """Mem-parse kartu overview Attendance memakai `COURSE_CODE_RE` dan `X of Y Sessions Attended`."""
    parsed_course = _extract_course_name_and_code(card_text)
    if not parsed_course:
        return None
    course_name, course_code = parsed_course
    clean = _strip_invisible(card_text)

    sess_m = re.search(r"\b(\d+)\s+of\s+(\d+)\s+Sessions?\s+Attended\b", clean, re.IGNORECASE)
    if not sess_m:
        return None
    attended = int(sess_m.group(1))
    total_sessions = int(sess_m.group(2))
    return {
        "course": course_name,
        "code": course_code,
        "attended": attended,
        "total_sessions": total_sessions,
        "has_warning_icon": has_warning_icon,
        "raw": clean,
    }


def _parse_attendance_detail_summary(body_text: str, row_statuses: list[str]) -> dict[str, Any]:
    """
    Mem-parse halaman detail Attendance:
      - Total Session, Total Attendance, Minimal Attendance -> `maks_absen = Total Session - Minimal Attendance`
      - Mendukung urutan `Label -> Angka` (satu/multi-baris) maupun `Angka -> Label`.
      - Warning banner (`almost reached the maximum limit of absent`).
      - Hitung `actual_absent` HANYA dari baris tabel yang eksplisit ditandai absent/red-cross.
    """
    clean = _strip_invisible(body_text or "")

    lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
    any_lbl_re = re.compile(r"^(?:Total\s+Session|Total\s+Attendance|Minimal\s+Attendance)\s*[:\-]?\s*$", re.IGNORECASE)
    label_indices = [j for j, ln in enumerate(lines) if any_lbl_re.match(ln)]
    is_reversed = bool(label_indices) and any(
        (j + 1 >= len(lines) or not re.fullmatch(r"\d+", lines[j + 1])) for j in label_indices
    )

    def _extract_metric(label_pattern: str) -> int | None:
        lbl_re = re.compile(rf"^{label_pattern}\s*[:\-]?\s*$", re.IGNORECASE)
        lbl_inline_re = re.compile(rf"^{label_pattern}\s*[:\-]?\s*(\d+)\s*$", re.IGNORECASE)
        for i, ln in enumerate(lines):
            m_in = lbl_inline_re.match(ln)
            if m_in:
                return int(m_in.group(1))
            if lbl_re.match(ln):
                if is_reversed:
                    if i > 0 and re.fullmatch(r"\d+", lines[i - 1]):
                        return int(lines[i - 1])
                    if i + 1 < len(lines) and re.fullmatch(r"\d+", lines[i + 1]):
                        return int(lines[i + 1])
                else:
                    if i + 1 < len(lines) and re.fullmatch(r"\d+", lines[i + 1]):
                        return int(lines[i + 1])
                    if i > 0 and re.fullmatch(r"\d+", lines[i - 1]):
                        return int(lines[i - 1])
        m_after = re.search(rf"{label_pattern}\s*[:\-]?\s*(\d+)\b", clean, re.IGNORECASE)
        if m_after:
            return int(m_after.group(1))
        m_before = re.search(rf"\b(\d+)\s*{label_pattern}\b", clean, re.IGNORECASE)
        if m_before:
            return int(m_before.group(1))
        return None

    total_session = _extract_metric(r"Total\s+Session")
    total_attendance = _extract_metric(r"Total\s+Attendance")
    minimal_attendance = _extract_metric(r"Minimal\s+Attendance")

    maks_absen: int | None = None
    if total_session is not None and minimal_attendance is not None:
        maks_absen = max(0, total_session - minimal_attendance)
    elif total_session is not None:
        maks_absen = _fallback_maks_absen(total_session)

    has_banner = bool(re.search(r"almost\s+reached\s+the\s+maximum\s+limit\s+of\s+absent", clean, re.IGNORECASE))

    actual_absent = 0
    for st in row_statuses:
        low = (st or "").lower()
        if any(marker in low for marker in ("absent", "not_attend", "not attend", "red_cross", "cross", "failed")):
            actual_absent += 1

    return {
        "total_session": total_session,
        "total_attendance": total_attendance,
        "minimal_attendance": minimal_attendance,
        "maks_absen": maks_absen,
        "actual_absent": actual_absent,
        "has_banner": has_banner,
    }


async def _detect_card_warning_icon(page: Any, course_code: str, tab_name: str = "") -> bool:
    """Mendeteksi ikon tanda seru peringatan (`!`) berwarna oranye/merah pada kartu Attendance."""
    card_key = f"{tab_name.upper()}:{course_code}" if tab_name else course_code
    try:
        return bool(
            await page.evaluate(
                r"""({key, code}) => {
                    const el = document.querySelector(`[data-jarvis-card-key="${key}"]`)
                        || document.querySelector(`[data-jarvis-card-code="${code}"]`);
                    if (!el) return false;
                    if (el.querySelector('[class*="warn" i], [class*="orange" i], [class*="alert" i], [class*="exclamation" i], [data-icon*="exclamation" i]')) {
                        return true;
                    }
                    return false;
                }""",
                {"key": card_key, "code": course_code},
            )
        )
    except Exception:
        return False


async def _scrape_attendance_detail_rows(page: Any) -> tuple[str, list[str]]:
    """Membaca teks ringkasan detail Attendance dan status HANYA dari kolom header `Attend`."""
    body_text = _strip_invisible(await page.locator("body").inner_text(timeout=3000) or "")
    row_statuses: list[str] = await page.evaluate(
        r"""() => {
            const headers = Array.from(document.querySelectorAll('table thead th'));
            let attendIdx = headers.findIndex(th => (th.innerText || '').trim().toLowerCase() === 'attend');
            if (attendIdx < 0) attendIdx = 4;

            const rows = Array.from(document.querySelectorAll('table tbody tr'));
            const statuses = [];
            for (const row of rows) {
                const tds = Array.from(row.querySelectorAll('td'));
                if (tds.length <= attendIdx) continue;
                const cell = tds[attendIdx];
                const cellHtml = (cell.innerHTML || '').toLowerCase();
                const cellTxt = (cell.innerText || '').trim().toLowerCase();

                if (cellHtml.includes('#76b743') || /\bpresent\b|\bhadir\b/i.test(cellTxt)) {
                    statuses.push('present');
                } else if (
                    cellHtml.includes('#d12119') ||
                    cellHtml.includes('#d73930') ||
                    cellHtml.includes('icon-attendance-failed') ||
                    cellHtml.includes('close-circle') ||
                    cellHtml.includes('times-circle') ||
                    /\babsent\b|not\s+attend|tidak\s+hadir/i.test(cellTxt)
                ) {
                    statuses.push('absent');
                } else {
                    statuses.push('upcoming');
                }
            }
            return statuses;
        }"""
    )
    return body_text, row_statuses or []


async def _verify_attendance_detail_component(page: Any, expected_tab: str, body_txt: str) -> tuple[bool, str]:
    """
    Memverifikasi header halaman detail Attendance (`.header-main-couse-detail`) cocok
    dengan komponen yang diharapkan (`- LEC` vs `- LAB`).
    """
    header_text = ""
    try:
        hdr_loc = page.locator(".header-main-couse-detail").first
        if await hdr_loc.count() > 0:
            header_text = _strip_invisible(await hdr_loc.inner_text(timeout=2000) or "")
    except Exception:
        pass
    sample = header_text or (body_txt or "")[:500]
    comp_m = re.search(r"-\s*(LAB|LEC)\b", sample, re.IGNORECASE)
    if comp_m:
        found = comp_m.group(1).upper()
        return (found == expected_tab.upper()), found
    return True, ""


async def _ensure_attendance_tab_cards(page: Any, tab_name: str) -> list[dict[str, Any]]:
    """Memastikan kembali berada di `/lms/attendance`, tab target terpilih, dan kartu ter-stamp ulang."""
    if "/lms/attendance" not in (page.url or "").lower():
        await _open_lms_page(page, ATTENDANCE_URL)
    await _switch_lms_tab(page, tab_name)
    cards = await _collect_valid_course_cards(page, tab_name=tab_name)
    if not cards:
        await page.wait_for_timeout(800)
        await _switch_lms_tab(page, tab_name)
        cards = await _collect_valid_course_cards(page, tab_name=tab_name)
    return cards


async def _scrape_attendance(page: Any) -> dict[str, Any]:
    """Layer A Attendance: baca `LAB` & `LEC` dengan key komposit `(tab, code)` dan verifikasi header detail."""
    ok, err = await _open_lms_page(page, ATTENDANCE_URL)
    if not ok:
        return {"ok": False, "error": err}

    records: list[dict[str, Any]] = []
    seen_entries: set[tuple[str, str]] = set()

    for tab_name in ("LAB", "LEC"):
        valid_cards = await _ensure_attendance_tab_cards(page, tab_name)

        for card in valid_cards:
            key = (tab_name, card["code"])
            if key in seen_entries:
                continue
            has_warn_icon = await _detect_card_warning_icon(page, card["code"], tab_name=tab_name)
            overview = _parse_attendance_overview_card(card["text"], has_warning_icon=has_warn_icon)
            if not overview:
                continue
            seen_entries.add(key)

            attended = overview["attended"]
            total_sess = overview["total_sessions"]

            if attended >= total_sess:
                maks_absen = _fallback_maks_absen(total_sess)
                records.append(
                    {
                        "course": overview["course"],
                        "code": overview["code"],
                        "comp": tab_name,
                        "attended": attended,
                        "total_sessions": total_sess,
                        "actual_absent": 0,
                        "maks_absen": maks_absen,
                        "sisa_bolos": maks_absen,
                        "has_warning": has_warn_icon,
                        "verified_detail": True,
                    }
                )
                continue

            # Jika attended < total_sessions, verifikasi detail untuk menghindari false-absent sesi masa depan
            detail_parsed: dict[str, Any] | None = None
            try:
                card_href = card.get("href", "")
                if card_href:
                    detail_url = card_href if card_href.startswith("http") else f"https://lms.binus.ac.id{card_href}"
                    ok_det, _ = await _open_lms_page(page, detail_url)
                    if ok_det:
                        try:
                            await page.wait_for_selector("table tbody tr", timeout=5000)
                        except Exception:
                            pass
                else:
                    card_key = card.get("key") or f"{tab_name}:{card['code']}"
                    loc = page.locator(f"[data-jarvis-card-key='{card_key}']").first
                    if await loc.count() == 0:
                        loc = page.locator(f"[data-jarvis-card-code='{card['code']}']").first
                    ok_det = False
                    if await loc.count() > 0:
                        await loc.click(timeout=_ATTENDANCE_DETAIL_TIMEOUT_MS)
                        try:
                            await page.wait_for_url("**/lms/course/**/attendance/**", timeout=8000)
                        except Exception:
                            pass
                        try:
                            await page.wait_for_function(
                                "(code) => {"
                                "  const h = document.querySelector('.header-main-couse-detail');"
                                "  const rows = document.querySelectorAll('table tbody tr').length;"
                                "  return rows > 0 && (!h || (h.innerText || '').includes(code));"
                                "}",
                                arg=card["code"],
                                timeout=8000,
                            )
                        except Exception:
                            deadline = time.monotonic() + 5.0
                            while time.monotonic() < deadline:
                                try:
                                    btxt = _strip_invisible(await page.locator("body").inner_text(timeout=1500) or "")
                                    if "attendance summary" in btxt.lower() and card["code"] in btxt:
                                        break
                                except Exception:
                                    pass
                                await page.wait_for_timeout(300)
                        ok_det = True

                if ok_det:
                    body_txt, row_statuses = await asyncio.wait_for(
                        _scrape_attendance_detail_rows(page),
                        timeout=6.0,
                    )
                    comp_ok, found_comp = await _verify_attendance_detail_component(page, tab_name, body_txt)
                    candidate_parsed = _parse_attendance_detail_summary(body_txt, row_statuses)
                    if not comp_ok:
                        logger.warning(
                            "[BINUSMAYA ATTENDANCE] Component mismatch untuk %s (%s): header detail=%s. Fallback overview.",
                            overview["course"],
                            tab_name,
                            found_comp,
                        )
                    elif (
                        candidate_parsed.get("total_session") is not None
                        and candidate_parsed["total_session"] != total_sess
                    ):
                        logger.warning(
                            "[BINUSMAYA ATTENDANCE] Total Session mismatch untuk %s (%s): overview=%s, detail=%s. Fallback overview.",
                            overview["course"],
                            tab_name,
                            total_sess,
                            candidate_parsed["total_session"],
                        )
                    else:
                        detail_parsed = candidate_parsed

                try:
                    await page.go_back(wait_until="domcontentloaded", timeout=6000)
                    await page.wait_for_timeout(700)
                except Exception:
                    await _open_lms_page(page, ATTENDANCE_URL)
                await _ensure_attendance_tab_cards(page, tab_name)
            except Exception as exc:
                logger.debug("[BINUSMAYA ATTENDANCE] Fallback overview untuk %s (%s): %s", overview["course"], tab_name, exc)
                try:
                    await _open_lms_page(page, ATTENDANCE_URL)
                    await _ensure_attendance_tab_cards(page, tab_name)
                except Exception:
                    pass

            if detail_parsed and detail_parsed.get("maks_absen") is not None:
                maks_absen = detail_parsed["maks_absen"]
                actual_absent = detail_parsed["actual_absent"]
                final_total = detail_parsed["total_session"] or total_sess
                final_att = detail_parsed["total_attendance"] if detail_parsed["total_attendance"] is not None else attended
                has_warning = bool(has_warn_icon or detail_parsed["has_banner"])
                records.append(
                    {
                        "course": overview["course"],
                        "code": overview["code"],
                        "comp": tab_name,
                        "attended": final_att,
                        "total_sessions": final_total,
                        "actual_absent": actual_absent,
                        "maks_absen": maks_absen,
                        "sisa_bolos": maks_absen - actual_absent,
                        "has_warning": has_warning,
                        "verified_detail": True,
                    }
                )
            else:
                maks_absen = _fallback_maks_absen(total_sess)
                records.append(
                    {
                        "course": overview["course"],
                        "code": overview["code"],
                        "comp": tab_name,
                        "attended": attended,
                        "total_sessions": total_sess,
                        "actual_absent": None,
                        "maks_absen": maks_absen,
                        "sisa_bolos": maks_absen if not has_warn_icon else 1,
                        "has_warning": has_warn_icon,
                        "verified_detail": False,
                    }
                )

    return {"ok": True, "records": records}


# ---------------------------------------------------------------------------
# MODULE C — Forum (`/lms/forum/{SEMESTER_CODE}` + Smart Unread Verification)
# ---------------------------------------------------------------------------
def _parse_forum_overview_card(card_text: str) -> dict[str, Any] | None:
    """Mem-parse kartu Forum overview (`COURSE_CODE_RE`, `Session N`, `N unread posts`)."""
    parsed_course = _extract_course_name_and_code(card_text)
    if not parsed_course:
        return None
    course_name, course_code = parsed_course
    clean = _strip_invisible(card_text)

    sess_m = re.search(r"\bSession\s+(\d+)\b", clean, re.IGNORECASE)
    session_num = sess_m.group(1) if sess_m else ""

    unread_m = re.search(r"\b(\d+)\s+unread\s+posts?\b", clean, re.IGNORECASE)
    unread = int(unread_m.group(1)) if unread_m else 0

    return {
        "course": course_name,
        "code": course_code,
        "session": session_num,
        "unread": unread,
        "raw": clean,
    }


def _parse_forum_detail_header(body_text: str, structured: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    Mem-parse header detail sesi Forum (`Total Post`, `End` deadline WIB, dan `Result(s)` terpisah).
    Mendukung objek `structured` dari container `.header-content` maupun fallback teks multi-baris.
    """
    clean = _strip_invisible(body_text or "")
    total_post: int | None = None
    end_raw = ""
    thread_count: int | None = None

    if structured:
        tp_txt = _strip_invisible(str(structured.get("total_post_text", "") or "")).strip()
        tp_struct_m = re.search(r"\d+", tp_txt)
        if tp_struct_m:
            total_post = int(tp_struct_m.group(0))
        end_struct = _strip_invisible(str(structured.get("end_text", "") or "")).strip()
        if end_struct:
            end_raw = end_struct
        res_txt = _strip_invisible(str(structured.get("result_text", "") or "")).strip()
        res_struct_m = re.search(r"\b(\d+)\s+Result\(s\)", res_txt, re.IGNORECASE)
        if res_struct_m:
            thread_count = int(res_struct_m.group(1))

    if total_post is None:
        tp_m = re.search(r"Total\s+Post\s*[:\-]?\s*\n?\s*(\d+)", clean, re.IGNORECASE)
        total_post = int(tp_m.group(1)) if tp_m else None
    if not end_raw:
        end_m = re.search(r"\bEnd\s*[:\-]?\s*\n?\s*([^\n|]+)", clean, re.IGNORECASE)
        end_raw = end_m.group(1) if end_m else ""
    if thread_count is None:
        res_m = re.search(r"\b(\d+)\s+Result\(s\)", clean, re.IGNORECASE)
        thread_count = int(res_m.group(1)) if res_m else None

    return {
        "total_post": total_post,
        "end": _normalize_wib_time(end_raw) if end_raw else "",
        "thread_count": thread_count,
    }


async def _scrape_forum(page: Any) -> dict[str, Any]:
    """Layer A Forum: buka `/lms/forum/{SEMESTER_CODE}`, baca `LAB` & `LEC`, cek detail bila `unread > 0`."""
    forum_url = get_forum_url()
    ok, err = await _open_lms_page(page, forum_url)
    if not ok:
        return {"ok": False, "error": err}

    pending: list[dict[str, Any]] = []
    replied_with_new: list[dict[str, Any]] = []
    safe_by_tab: dict[str, list[str]] = {"LEC": [], "LAB": []}
    seen_cards: set[tuple[str, str]] = set()

    for tab_name in ("LAB", "LEC"):
        await _switch_lms_tab(page, tab_name)
        valid_cards = await _collect_valid_course_cards(page)

        for card in valid_cards:
            key = (tab_name, card["code"])
            if key in seen_cards:
                continue
            ov = _parse_forum_overview_card(card["text"])
            if not ov:
                continue
            seen_cards.add(key)

            if ov["unread"] == 0:
                safe_by_tab[tab_name].append(ov["course"])
                continue

            # Smart detail check hanya untuk kartu dengan unread > 0
            detail: dict[str, Any] = {"total_post": None, "end": "", "thread_count": None}
            try:
                card_href = card.get("href", "")
                if card_href:
                    det_url = card_href if card_href.startswith("http") else f"https://lms.binus.ac.id{card_href}"
                    ok_det, _ = await _open_lms_page(page, det_url)
                else:
                    loc = page.locator(f"[data-jarvis-card-code='{card['code']}']").first
                    ok_det = False
                    if await loc.count() > 0:
                        await loc.click(timeout=_ATTENDANCE_DETAIL_TIMEOUT_MS)
                        try:
                            await page.wait_for_selector(".header-content, .text-forum-info", timeout=6000)
                        except Exception:
                            await page.wait_for_timeout(1200)
                        ok_det = True

                if ok_det:
                    try:
                        await page.wait_for_selector(".header-content, .text-forum-info", timeout=6000)
                    except Exception:
                        pass
                    header_data: dict[str, Any] = await page.evaluate(
                        r"""() => {
                            const clean = (s) => (s || '').replace(/[\u200b\u200c\u200d\ufeff]/g, '').replace(/\u00a0/g, ' ').trim();
                            const headerEl = document.querySelector('.header-content');
                            let end_text = '';
                            let total_post_text = '';
                            let header_text = '';
                            if (headerEl) {
                                header_text = clean(headerEl.innerText);
                                const labels = Array.from(headerEl.querySelectorAll('.title2'));
                                for (const lbl of labels) {
                                    const key = clean(lbl.innerText).toLowerCase();
                                    const parent = lbl.parentElement;
                                    const valEl = parent ? parent.querySelector('.text-forum-info') : null;
                                    const val = valEl ? clean(valEl.innerText) : '';
                                    if (key === 'end') end_text = val;
                                    if (key === 'total post') total_post_text = val;
                                }
                            }
                            const pagEl = document.querySelector('.C--pagination');
                            const result_text = pagEl ? clean(pagEl.innerText) : '';
                            return { header_text, end_text, total_post_text, result_text };
                        }"""
                    )
                    detail = _parse_forum_detail_header(
                        header_data.get("header_text", ""),
                        structured=header_data,
                    )

                try:
                    await page.go_back(wait_until="domcontentloaded", timeout=6000)
                    await page.wait_for_timeout(700)
                except Exception:
                    await _open_lms_page(page, forum_url)
                await _switch_lms_tab(page, tab_name)
                await _collect_valid_course_cards(page)
            except Exception as exc:
                logger.debug("[BINUSMAYA FORUM] Gagal baca detail %s: %s", ov["course"], exc)
                try:
                    await _open_lms_page(page, forum_url)
                    await _switch_lms_tab(page, tab_name)
                    await _collect_valid_course_cards(page)
                except Exception:
                    pass

            entry = {
                "course": ov["course"],
                "code": ov["code"],
                "tab": tab_name,
                "session": ov["session"],
                "unread": ov["unread"],
                "total_post": detail["total_post"],
                "end": detail["end"],
                "thread_count": detail["thread_count"],
            }
            if detail["total_post"] is not None and detail["total_post"] > 0:
                replied_with_new.append(entry)
            else:
                pending.append(entry)

    return {
        "ok": True,
        "semester": (os.getenv("BINUS_SEMESTER_CODE") or DEFAULT_SEMESTER_CODE),
        "pending": pending,
        "replied_with_new": replied_with_new,
        "safe": safe_by_tab,
    }


# ---------------------------------------------------------------------------
# MODULE D — Schedule (`/lms/schedule/{YYYY-MM}` & DOM Isolation)
# ---------------------------------------------------------------------------
def _is_calendar_widget_garbage(text: str) -> bool:
    clean = " ".join(_strip_invisible(text or "").split()).strip()
    if not clean:
        return True
    return bool(_CALENDAR_GARBAGE_RE.search(clean))


def _parse_schedule_agenda_blocks(blocks: list[dict[str, str]]) -> dict[str, Any]:
    """
    Mem-parse daftar blok agenda kiri dari `/lms/schedule/{YYYY-MM}`:
      - Membuang teks widget mini-kalender (`SMTWTFS`, `JanFebMar`, `2026`, angka grid).
      - Menerima HANYA kartu agenda ber-badge resmi (`Onsite Class`, `Online Class`,
        `Assignment`, `Administration`).
    """
    classes: list[dict[str, str]] = []
    deadlines: list[dict[str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()

    current_date = ""
    for blk in blocks:
        raw_text = _strip_invisible(blk.get("text", ""))
        hdr = " ".join(_strip_invisible(blk.get("date", "")).split()).strip()
        if hdr and not _is_calendar_widget_garbage(hdr):
            current_date = hdr

        if not raw_text or _is_calendar_widget_garbage(raw_text):
            continue

        lines = _clean_text_lines(raw_text)
        if not lines:
            continue

        if len(lines) <= 2:
            merged_hdr = " ".join(lines).strip()
            if _SCHEDULE_DATE_HEADER_RE.match(merged_hdr):
                current_date = merged_hdr
                continue

        joined = " | ".join(lines)
        badge = next((b for b in _SCHEDULE_BADGES if re.search(rf"\b{re.escape(b)}\b", joined, re.IGNORECASE)), "")
        if not badge:
            continue

        date_str = hdr or current_date
        comp = ""
        time_or_due = ""
        location_parts: list[str] = []
        title_parts: list[str] = []

        for line in lines:
            if _is_calendar_widget_garbage(line):
                continue
            if line.lower() == badge.lower():
                continue
            if _SCHEDULE_DATE_HEADER_RE.match(line):
                date_str = line
                continue
            if not comp and _CLASS_CODE_TOKEN_RE.match(line):
                cm = re.search(r"\b(LEC|LAB|TUT|SEM)\b", line, re.IGNORECASE)
                if cm:
                    comp = cm.group(1).upper()
                continue
            if COURSE_CODE_RE.fullmatch(line):
                continue
            if not time_or_due and re.search(
                r"(?:\d{1,2}[:.]\d{2}|(?:UTC|GMT)\s*\+\s*7|\bWIB\b|^Due\b)",
                line,
                re.IGNORECASE,
            ):
                due_clean = re.sub(r"^Due(?:\s+Date)?\s*[:\-]?\s*", "", line, flags=re.IGNORECASE)
                time_or_due = _normalize_wib_time(due_clean)
                continue
            if re.match(r"^(?:Malang|Kemanggisan|Alam Sutera|Bekasi|Bandung|Semarang|Senayan|Session\s+\d+|Ruang|Room|\d{3,4}\s*-)", line, re.IGNORECASE):
                cleaned_loc = _strip_codes_for_display(line)
                if cleaned_loc:
                    location_parts.append(cleaned_loc)
                continue

            cleaned_line = _strip_codes_for_display(line)
            if cleaned_line:
                title_parts.append(cleaned_line)

        course_or_title = title_parts[0] if title_parts else badge
        extra_sub = title_parts[1] if len(title_parts) > 1 else ""
        if location_parts:
            location_or_subtitle = " · ".join(location_parts)
        elif badge == "Online Class":
            location_or_subtitle = "Online / Vicon (cek link di sesi LMS)"
        else:
            location_or_subtitle = extra_sub

        dedup_key = (badge, date_str, course_or_title.lower(), time_or_due)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        item = {
            "badge": badge,
            "date": date_str,
            "comp": comp,
            "course_or_title": course_or_title,
            "time_or_due": time_or_due,
            "location_or_subtitle": location_or_subtitle,
            "raw": joined,
        }
        if badge in ("Onsite Class", "Online Class"):
            classes.append(item)
        else:
            deadlines.append(item)

    return {"ok": True, "empty": (not classes and not deadlines), "classes": classes, "deadlines": deadlines}


async def _scrape_schedule(page: Any, target_date: datetime | date | str | None = None) -> dict[str, Any]:
    """Layer A Schedule: buka `/lms/schedule/{YYYY-MM}` dengan isolasi panel agenda kiri `.schedule-data`."""
    url = get_schedule_url(target_date)
    ok, err = await _open_lms_page(page, url)
    if not ok:
        return {"ok": False, "error": err}

    try:
        await page.wait_for_selector(".schedule-data", timeout=6000)
    except Exception:
        pass

    empty_check: dict[str, Any] = await page.evaluate(
        r"""() => {
            const clean = (s) => (s || '').replace(/[\u200b\u200c\u200d\ufeff]/g, '').replace(/\u00a0/g, ' ').trim();
            const panel = document.querySelector('.schedule-data');
            const cardCount = panel ? panel.querySelectorAll('.c-schedule-container').length : 0;
            const textLower = clean(panel ? panel.innerText : document.body.innerText).toLowerCase();
            return { hasPanel: !!panel, cardCount, textLower };
        }"""
    )
    txt_lower = empty_check.get("textLower", "")
    if (
        empty_check.get("cardCount", 0) == 0
        and "there is no activity schedule" in txt_lower
        and not any(b.lower() in txt_lower for b in _SCHEDULE_BADGES)
    ):
        return {"ok": True, "empty": True, "classes": [], "deadlines": []}

    agenda_blocks: list[dict[str, str]] = await page.evaluate(
        r"""() => {
            const clean = (s) => (s || '').replace(/[\u200b\u200c\u200d\ufeff]/g, '').replace(/\u00a0/g, ' ').trim();
            const blocks = [];
            const panel = document.querySelector('.schedule-data');
            if (panel) {
                const seenEl = new Set();
                const groups = Array.from(panel.querySelectorAll('.c-schedule-group-container'));
                for (const grp of groups) {
                    const dEl = grp.querySelector('.schedule-group-date');
                    const dateStr = dEl ? clean(dEl.innerText).replace(/\s+/g, ' ').trim() : '';
                    const cards = Array.from(grp.querySelectorAll('.schedule-group-list > .c-schedule-container, .c-schedule-container'));
                    for (const card of cards) {
                        if (seenEl.has(card)) continue;
                        seenEl.add(card);
                        const txt = clean(card.innerText);
                        if (!txt) continue;
                        blocks.push({ date: dateStr, text: txt });
                    }
                }
                // Tangkap kartu standalone (mis. Administration tanpa class code) di luar group container
                const standaloneCards = Array.from(panel.querySelectorAll('.c-schedule-container'));
                for (const card of standaloneCards) {
                    if (seenEl.has(card)) continue;
                    seenEl.add(card);
                    const txt = clean(card.innerText);
                    if (!txt) continue;
                    blocks.push({ date: '', text: txt });
                }
            }

            if (blocks.length === 0 && panel) {
                const badgeRe = /\b(Onsite Class|Online Class|Assignment|Administration)\b/i;
                const dateRe = /^(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun|Sen|Sel|Rab|Kam|Jum|Sab|Min)[a-z]*[\s,]+\d{1,2}|\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Mei|Jun|Jul|Aug|Agu|Sep|Oct|Okt|Nov|Dec|Des)|Today|Hari Ini)/i;
                let lastDate = '';
                const candidates = Array.from(panel.querySelectorAll('h2, h3, h4, h5, [class*="date" i], [class*="card" i], [class*="schedule-container" i], article'))
                    .filter(el => !el.closest('.schedule-calendar'));
                const topMatched = [];
                for (const el of candidates) {
                    const r = el.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0) continue;
                    const txt = clean(el.innerText);
                    if (!txt || txt.length > 700) continue;
                    const lines = txt.split('\n').map(l => l.trim()).filter(Boolean);
                    const mergedHdr = lines.slice(0, 2).join(' ');
                    if (lines.length <= 2 && dateRe.test(mergedHdr) && !badgeRe.test(txt)) {
                        lastDate = mergedHdr;
                        continue;
                    }
                    if (!badgeRe.test(txt)) continue;
                    const matches = txt.match(/\b(?:Onsite Class|Online Class|Assignment|Administration)\b/gi) || [];
                    if (matches.length > 1) continue;
                    topMatched.push({ el, date: lastDate, text: txt });
                }
                const seen = new Set();
                for (const item of topMatched) {
                    if (topMatched.some(other => other.el !== item.el && other.el.contains(item.el))) continue;
                    if (seen.has(item.text)) continue;
                    seen.add(item.text);
                    blocks.push({ date: item.date, text: item.text });
                }
            }
            return blocks;
        }"""
    )

    return _parse_schedule_agenda_blocks(agenda_blocks or [])


# ---------------------------------------------------------------------------
# LAYER B — Telegram Compact Formatters (Fast-Path) & LLM Formatter
# ---------------------------------------------------------------------------
def _format_assessment_fastpath(data: dict[str, Any]) -> str:
    """Memformat output Assessment (Level 1 + drill-down Level 3) ke kartu Telegram ringkas."""
    if not data.get("ok"):
        return data.get("error") or "⚠️ Gagal membaca halaman Assessment BINUSMAYA."

    if data.get("total_cards", 0) == 0:
        return (
            "⚠️ Belum bisa membaca kartu Assessment dari BINUSMAYA (daftar kartu kosong atau tampilan berubah). "
            "Coba periksa langsung di LMS BINUSMAYA."
        )

    tabs = data["tabs"]
    active_all = tabs["LEC"]["active"] + tabs["LAB"]["active"]
    total_tasks = sum(int(item["count"]) for item in active_all)

    if total_tasks == 0:
        lines = ["📌 **LMS BINUSMAYA — SEMUA TUGAS AMAN**"]
    else:
        lines = [f"📌 **LMS BINUSMAYA — {total_tasks} TUGAS AKTIF**", "", "⚠️ **Perlu Dikumpulkan**"]
        for item in active_all:
            lines.append(f"• **{item['course']} ({item['tab']})** — {item['count']} tugas")
            for sub in item.get("items", []):
                sess_part = f" ({sub['session']})" if sub.get("session") else ""
                due_part = f" — Due: {sub['due']}" if sub.get("due") else ""
                lines.append(f"  ◦ *{sub['title']}*{sess_part}{due_part}")

    safe_lec = [s["course"] for s in tabs["LEC"]["safe"]]
    safe_lab = [s["course"] for s in tabs["LAB"]["safe"]]
    lec_str = ", ".join(safe_lec) if safe_lec else (
        "Tidak ada kelas aman lainnya" if tabs["LEC"]["active"] else "Semua mata kuliah aman"
    )
    lab_str = ", ".join(safe_lab) if safe_lab else (
        "Semua praktikum aman" if not tabs["LAB"]["active"] else "Tidak ada praktikum aman lainnya"
    )

    lines.append("")
    lines.append("✅ **Aman (*All Done*)**")
    lines.append(f"• **LEC:** {lec_str}")
    lines.append(f"• **LAB:** {lab_str}")
    lines.append("")
    lines.append("*Buka LMS BINUSMAYA untuk melihat instruksi & submit tugas.*")
    return "\n".join(lines)


def _format_attendance_fastpath(data: dict[str, Any]) -> str:
    """Memformat output Attendance ke kartu Telegram ringkas dengan klasifikasi `<=1` -> `⚠️` & `>=2` -> `✅`."""
    if not data.get("ok"):
        return data.get("error") or "⚠️ Gagal membaca halaman Attendance BINUSMAYA."

    records = data.get("records") or []
    if not records:
        return (
            "⚠️ Data presensi di halaman Attendance BINUSMAYA belum bisa diparse otomatis. "
            "Cek detail langsung di LMS BINUSMAYA."
        )

    def _is_completed_perfect(r: dict[str, Any]) -> bool:
        return (
            r.get("actual_absent") == 0
            and int(r.get("total_sessions") or 0) > 0
            and int(r.get("attended") or 0) >= int(r.get("total_sessions") or 0)
        )

    critical = [
        r
        for r in records
        if not _is_completed_perfect(r) and (r["sisa_bolos"] <= 1 or r.get("has_warning"))
    ]
    safe = [
        r
        for r in records
        if _is_completed_perfect(r) or (r["sisa_bolos"] >= 2 and not r.get("has_warning"))
    ]

    def _render_row(r: dict[str, Any]) -> str:
        hadir_str = f"Hadir {r['attended']}/{r['total_sessions']}"
        if r.get("actual_absent") is None:
            return f"• **{r['course']} ({r['comp']}):** {hadir_str} • Perlu cek detail presensi"
        sisa = r["sisa_bolos"]
        sisa_label = "**0 kali / HABIS**" if sisa <= 0 else f"**{sisa} kali**"
        return f"• **{r['course']} ({r['comp']}):** {hadir_str} • Absen {r['actual_absent']}x (Sisa jatah bolos: {sisa_label})"

    lines = ["📌 **PRESENSI BINUSMAYA**"]
    if critical:
        lines.append("")
        lines.append("⚠️ **Perlu Perhatian (Sisa Jatah Bolos Menipis)**")
        for r in critical:
            lines.append(_render_row(r))

    lines.append("")
    lines.append("✅ **Aman**")
    if safe:
        for r in safe:
            lines.append(_render_row(r))
    else:
        lines.append("• Tidak ada komponen dengan sisa jatah bolos ≥ 2 kali.")

    lines.append("")
    lines.append("*Cek detail presensi & riwayat sesi di LMS BINUSMAYA.*")
    return "\n".join(lines)


def _format_forum_fastpath(data: dict[str, Any]) -> str:
    """Memformat output Forum per `LEC` & `LAB` menjadi kartu Telegram ringkas."""
    if not data.get("ok"):
        return data.get("error") or "⚠️ Gagal membaca halaman Forum BINUSMAYA."

    pending = data.get("pending") or []
    replied_with_new = data.get("replied_with_new") or []
    safe = data.get("safe") or {"LEC": [], "LAB": []}

    if not pending:
        lines = ["📌 **FORUM BINUSMAYA — SEMUA FORUM AMAN**"]
    else:
        lines = [f"📌 **FORUM BINUSMAYA — {len(pending)} PERLU DIBALAS**", "", "⚠️ **Belum Dibalas / Ada Aktivitas Baru**"]
        for item in pending:
            sess = f"Session {item['session']}" if item.get("session") else "Forum Aktif"
            end_note = f" • End: {item['end']}" if item.get("end") else ""
            lines.append(f"• **{item['course']} ({item['tab']})** — {sess} • {item['unread']} unread{end_note}")

    if replied_with_new:
        lines.append("")
        lines.append("✅ **Sudah Dibalas (Ada Balasan Baru)**")
        for item in replied_with_new:
            sess = f"Session {item['session']}" if item.get("session") else "Forum Aktif"
            lines.append(f"• **{item['course']} ({item['tab']})** — {sess} • {item['unread']} balasan baru")

    lines.append("")
    lines.append("✅ **Aman (Tidak Ada Postingan Baru)**")
    lec_safe = ", ".join(safe.get("LEC", [])) or "Semua matkul LEC dicek di atas"
    lab_safe = ", ".join(safe.get("LAB", [])) or "Semua kelas LAB aman"
    lines.append(f"• **LEC:** {lec_safe}")
    lines.append(f"• **LAB:** {lab_safe}")
    lines.append("")
    lines.append("*Buka menu Forum di LMS BINUSMAYA untuk membalas diskusi.*")
    return "\n".join(lines)


def _format_schedule_fastpath(data: dict[str, Any]) -> str:
    """Memformat output Schedule bulanan terisolasi menjadi kartu Telegram ringkas."""
    if not data.get("ok"):
        return data.get("error") or "⚠️ Gagal membaca halaman Schedule BINUSMAYA."

    if data.get("empty"):
        return (
            "📌 **JADWAL BINUSMAYA**\n\n"
            "✅ Tidak ada jadwal kuliah atau tenggat tersisa untuk periode ini.\n\n"
            "*Cek kalender lengkap di LMS BINUSMAYA.*"
        )

    classes = data.get("classes") or []
    deadlines = data.get("deadlines") or []
    lines = ["📌 **JADWAL BINUSMAYA**"]

    if classes:
        lines.append("")
        lines.append("📅 **Kelas Terdekat**")
        for item in classes[:7]:
            comp = f" ({item['comp']})" if item.get("comp") else ""
            dt_part = " · ".join(p for p in (item.get("date", ""), item.get("time_or_due", "")) if p)
            loc_part = f" — {item['location_or_subtitle']}" if item.get("location_or_subtitle") else ""
            lines.append(f"• **{item['course_or_title']}{comp}** ({dt_part}){loc_part}")

    if deadlines:
        lines.append("")
        lines.append("📝 **Deadline Tugas & Administrasi**")
        for item in deadlines[:7]:
            dt_part = " · ".join(p for p in (item.get("date", ""), item.get("time_or_due", "")) if p)
            sub_part = f" — {item['location_or_subtitle']}" if item.get("location_or_subtitle") else ""
            lines.append(f"• **{item['course_or_title']}** [{item['badge']}] ({dt_part}){sub_part}")

    lines.append("")
    lines.append("*Cek detail selengkapnya di LMS BINUSMAYA.*")
    return "\n".join(lines)


def _format_structured_for_llm(scraped_sections: dict[str, dict[str, Any]]) -> str:
    """Mengubah hasil Layer A menjadi blok terstruktur bersih untuk kueri LLM `cek_binusmaya_realtime`."""
    blocks: list[str] = []
    for section, payload in scraped_sections.items():
        if not payload.get("ok"):
            blocks.append(f"### {section.upper()}\n{payload.get('error', 'Gagal memuat halaman.')}")
            continue

        if section == "assessment":
            tabs = payload["tabs"]
            sec_lines = []
            for tab_name in ("LAB", "LEC"):
                act = tabs[tab_name]["active"]
                safe = [s["course"] for s in tabs[tab_name]["safe"]]
                if act:
                    rows = []
                    for item in act:
                        sub_txt = "; ".join(
                            f"{s['title']} ({s['session'] or '-'}, Due: {s['due'] or '-'}, Status: {s['status']})"
                            for s in item.get("items", [])
                        )
                        rows.append(f"- {item['course']} ({item['count']} tugas){': ' + sub_txt if sub_txt else ''}")
                    safe_txt = f"\nAman/All Done ({tab_name}): {', '.join(safe)}" if safe else ""
                    sec_lines.append(f"[TAB {tab_name}]\n" + "\n".join(rows) + safe_txt)
                else:
                    sec_lines.append(f"[TAB {tab_name}] Semua aman ({', '.join(safe) if safe else 'kosong'}).")
            blocks.append("### ASSESSMENT\n" + "\n\n".join(sec_lines))

        elif section == "attendance":
            recs = payload.get("records") or []
            lines = [
                f"- {r['course']} ({r['comp']}): Hadir {r['attended']}/{r['total_sessions']}, "
                f"Absen={r['actual_absent']}, Maks={r['maks_absen']}, Sisa={r['sisa_bolos']}"
                for r in recs
            ]
            blocks.append("### ATTENDANCE\n" + ("\n".join(lines) if lines else "Data Attendance kosong."))

        elif section == "forum":
            lines = []
            for item in payload.get("pending") or []:
                lines.append(f"- [BELUM DIBALAS | {item['tab']}] {item['course']} Session {item['session']} ({item['unread']} unread, End: {item['end'] or '-'})")
            for item in payload.get("replied_with_new") or []:
                lines.append(f"- [SUDAH DIBALAS | {item['tab']}] {item['course']} Session {item['session']} ({item['unread']} balasan baru)")
            safe = payload.get("safe") or {}
            lines.append(f"- Aman LEC: {', '.join(safe.get('LEC', [])) or '-'}; LAB: {', '.join(safe.get('LAB', [])) or '-'}")
            blocks.append("### FORUM\n" + "\n".join(lines))

        elif section == "schedule":
            classes = payload.get("classes") or []
            deadlines = payload.get("deadlines") or []
            lines = [f"- [{c['badge']}] {c['date']} {c['time_or_due']} | {c['course_or_title']} ({c['comp']}) | {c['location_or_subtitle']}" for c in (classes + deadlines)[:15]]
            blocks.append("### SCHEDULE\n" + ("\n".join(lines) if lines else "Tidak ada jadwal aktif."))

    return _truncate_text("\n\n".join(blocks), _MAX_RAW_DATA_CHARS)


# ---------------------------------------------------------------------------
# Public Entry Points (Kontrak Publik Tetap Terjaga)
# ---------------------------------------------------------------------------
async def jalankan_binusmaya_fastpath(fokus: str) -> str:
    """
    Fast-Path Python Murni (0 LLM) berbasis Direct URL Routing untuk pengecekan rutin
    BINUSMAYA (`assessment`, `attendance`, `forum`, `schedule`).
    """
    norm_fokus, is_known = _normalize_fokus(fokus)
    if not is_known or norm_fokus == "semua":
        return "⚠️ Fokus Fast-Path BINUSMAYA harus salah satu dari: assessment, attendance, forum, atau schedule."

    print(f"[FAST-PATH BINUSMAYA] fokus={norm_fokus!r} (0 LLM)", flush=True)

    async def _worker(page: Any) -> tuple[bool, str]:
        if norm_fokus == "assessment":
            data = await _scrape_assessment(page)
            return bool(data.get("ok")), _format_assessment_fastpath(data)
        if norm_fokus == "attendance":
            data = await _scrape_attendance(page)
            return bool(data.get("ok")), _format_attendance_fastpath(data)
        if norm_fokus == "forum":
            data = await _scrape_forum(page)
            return bool(data.get("ok")), _format_forum_fastpath(data)
        if norm_fokus == "schedule":
            data = await _scrape_schedule(page)
            return bool(data.get("ok")), _format_schedule_fastpath(data)
        return False, f"⚠️ Fokus Fast-Path '{norm_fokus}' tidak dikenal."

    _, output = await _run_with_lms_page(_worker)
    return output


async def cek_binusmaya_realtime(fokus: str = "semua") -> str:
    """
    Membaca halaman BINUSMAYA LMS secara real-time melalui Direct URL Playwright.
    Gunakan untuk memeriksa assessment (LAB & LEC), attendance/absensi & sisa jatah bolos,
    forum aktif, atau jadwal kuliah langsung dari akun BINUSMAYA pengguna.
    Isi `fokus` dengan salah satu: "semua", "assessment", "forum", "attendance", "schedule".
    """
    norm_fokus, is_known = _normalize_fokus(fokus)
    print(f"[BINUSMAYA LIVE] Dipanggil -> fokus={fokus!r} (normalized={norm_fokus!r})", flush=True)

    targets = ["schedule", "assessment", "attendance", "forum"] if norm_fokus == "semua" else [norm_fokus]

    async def _worker(page: Any) -> tuple[bool, Any]:
        scraped: dict[str, dict[str, Any]] = {}
        for section in targets:
            if section == "schedule":
                res = await _scrape_schedule(page)
            elif section == "assessment":
                res = await _scrape_assessment(page)
            elif section == "attendance":
                res = await _scrape_attendance(page)
            elif section == "forum":
                res = await _scrape_forum(page)
            else:  # pragma: no cover
                res = {"ok": False, "error": "Bagian tidak dikenal."}

            if not res.get("ok") and res.get("error") == _LOGIN_EXPIRED_MSG:
                return False, _LOGIN_EXPIRED_MSG
            scraped[section] = res
        return True, scraped

    ok, payload = await _run_with_lms_page(_worker)
    if not ok:
        return str(payload)

    raw_data = _format_structured_for_llm(payload)
    sop_ref = _load_sop_reference()
    note_unknown = "" if is_known else f"\nInfo fokus: parameter '{fokus}' dialihkan ke 'semua'."

    return (
        f"[DATA BINUSMAYA REAL-TIME | FOKUS: {norm_fokus.upper()}]{note_unknown}\n"
        f"{raw_data}\n\n"
        f"[PANDUAN SOP BINUSMAYA]\n"
        f"{sop_ref}\n\n"
        "[INSTRUKSI FORMAT JAWABAN WAJIB]\n"
        "Wajib tiru struktur dan keringkasan kartu ringkas (compact dashboard) berikut secara persis "
        "(sesuaikan angka & isinya dengan data real-time):\n\n"
        "📌 **LMS BINUSMAYA — [N] TUGAS AKTIF**\n\n"
        "⚠️ **Perlu Dikumpulkan (LEC/LAB)**\n"
        "• **[Nama Matkul]** — [X] tugas\n\n"
        "✅ **Aman (*All Done*)**\n"
        "• **LEC:** [Daftar singkat nama matkul aman, pisahkan koma, boleh disingkat mis. CB Agama, Comp. Physics, OOP]\n"
        "• **LAB:** [Semua praktikum aman / daftar singkat]\n\n"
        "*Cek detail & deadline di LMS BINUSMAYA.*\n\n"
        "Aturan ketat:\n"
        "- DILARANG menulis paragraf pembuka di atas `📌`.\n"
        "- DILARANG mencantumkan kode mata kuliah (`COMP6365004`, `LB20`, dll.) atau terjemahan Inggris dalam kurung seperti `(*needs to be submitted*)`.\n"
        "- Gunakan bullet `•` dan format kartu ringkas yang sama untuk menu **Attendance** (`📌 **PRESENSI BINUSMAYA**`, `⚠️ **Kritis / Perlu Perhatian**`, `✅ **Aman**`) dan **Forum** (`📌 **FORUM BINUSMAYA — [N] BELUM DIBALAS**`).\n"
        "- Jangan tampilkan log mentah scraper maupun string mentah bertanda `|`."
    )


TOOLS = [cek_binusmaya_realtime]
