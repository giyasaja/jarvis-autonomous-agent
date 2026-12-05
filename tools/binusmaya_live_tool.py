"""
binusmaya_live_tool.py — Plugin Drop-in: Pembaca Real-Time BINUSMAYA LMS
=========================================================================
Dimuat otomatis oleh `tool_loader.py` melalui ekspor `TOOLS = [cek_binusmaya_realtime]`.

Menggunakan ulang profil browser persisten (`browser_profile`) dan lock dari
`lms_watcher.py` agar tidak bentrok dengan pengecekan berkala BINUSMAYA, lalu
menggabungkan hasil scraping bersih dengan SOP di `knowledge/binusmaya_sop.md`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

try:
    from lms_watcher import BROWSER_PROFILE_LOCK, PROFILE_DIR
except Exception:  # pragma: no cover
    PROFILE_DIR = str((Path(__file__).resolve().parent.parent / "browser_profile").resolve())
    BROWSER_PROFILE_LOCK = threading.Lock()

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SOP_PATH = PROJECT_ROOT / "knowledge" / "binusmaya_sop.md"
LMS_DASHBOARD_URL = "https://lms.binus.ac.id/lms/dashboard"

_PAGE_TIMEOUT_MS = 28_000
_ACTION_TIMEOUT_MS = 12_000
_LOCK_WAIT_TIMEOUT_SEC = 45.0
_MAX_RAW_DATA_CHARS = 6_000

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
}

_FORUM_REPLIED_RE = re.compile(
    r"\b(?:you\s+replied|already\s+replied|sudah\s+(?:membalas|dibalas|reply|dijawab)|telah\s+membalas|submitted)\b",
    re.IGNORECASE,
)
_FORUM_UNREPLIED_RE = re.compile(
    r"\b(?:not\s+replied|no\s+reply\s+yet|belum\s+(?:membalas|dibalas|reply|dikerjakan)|not\s+submitted)\b",
    re.IGNORECASE,
)

_FALLBACK_ATTENDANCE_RULE = (
    "Aturan Jatah Bolos BINUS: 1 sesi/minggu = maks 2x F2F & 2x Vicon; "
    "2 sesi/minggu = maks 4x F2F & 4x Vicon. Pisahkan LEC dan LAB, dan beri peringatan jika sisa <= 1."
)


def _normalize_fokus(fokus: str | None) -> tuple[str, bool]:
    """Menormalisasi parameter `fokus` ke salah satu nilai valid."""
    raw = re.sub(r"\s+", " ", str(fokus or "semua").strip().lower())
    mapped = _FOKUS_ALIASES.get(raw, raw)
    if mapped in _VALID_FOKUS:
        return mapped, True
    return "semua", False


def _load_sop_reference() -> str:
    """Memuat SOP referensi BINUSMAYA beserta pengingat aturan jatah bolos."""
    sop_text = ""
    if SOP_PATH.exists():
        try:
            sop_text = SOP_PATH.read_text(encoding="utf-8", errors="replace").strip()
        except Exception as exc:  # pragma: no cover
            logger.warning("[BINUSMAYA LIVE] Gagal membaca %s: %s", SOP_PATH, exc)

    if not sop_text:
        return (
            f"{_FALLBACK_ATTENDANCE_RULE}\n"
            "Periksa Assessment tab LAB & LEC (lewati kartu 'There is no assessment to be done'), "
            "abaikan Forum yang sudah dibalas mahasiswa, serta format jawaban Telegram secara ringkas."
        )

    lower_sop = sop_text.lower()
    if "f2f" in lower_sop and "vicon" in lower_sop and ("2 kali" in lower_sop or "2x" in lower_sop):
        return sop_text
    return f"{sop_text}\n\n{_FALLBACK_ATTENDANCE_RULE}"


def _truncate_text(text: str, limit: int) -> str:
    clean = (text or "").strip()
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 22)].rstrip() + "\n... [data dipotong]"


def _clean_text_lines(raw_text: str) -> list[str]:
    """Membersihkan teks halaman dari elemen navigasi sidebar, copyright, dan baris kosong."""
    cleaned: list[str] = []
    for raw_line in (raw_text or "").splitlines():
        line = " ".join(raw_line.split()).strip()
        if not line or line in _IGNORED_CHROME_LINES or line.startswith("© "):
            continue
        if cleaned and cleaned[-1] == line:
            continue
        cleaned.append(line)
    return cleaned


def _is_login_redirect(page: Any) -> bool:
    """Mengembalikan True jika sesi BINUSMAYA habis dan diarahkan ke halaman login."""
    url_lower = (page.url or "").lower()
    if any(marker in url_lower for marker in ("login.microsoftonline.com", "/login", "signin", "adfs")):
        return True
    try:
        if page.locator("input[type='password']:visible").count() > 0:
            return True
    except Exception:
        pass
    return False


def _settle_page(page: Any, extra_ms: int = 1500) -> None:
    try:
        page.wait_for_load_state("domcontentloaded", timeout=_ACTION_TIMEOUT_MS)
    except Exception:
        pass
    try:
        page.wait_for_load_state("networkidle", timeout=3500)
    except Exception:
        pass
    page.wait_for_timeout(extra_ms)


def _click_sidebar(page: Any, menu_label: str) -> bool:
    """Mengklik menu sidebar BINUSMAYA secara toleran terhadap variasi DOM."""
    candidates = (
        page.locator("nav, aside, [class*='sidebar'], [class*='menu']").get_by_text(menu_label, exact=True),
        page.get_by_role("link", name=menu_label, exact=True),
        page.get_by_text(menu_label, exact=True),
    )
    for loc in candidates:
        try:
            count = loc.count()
            for idx in range(min(count, 4)):
                item = loc.nth(idx)
                if item.is_visible():
                    item.click(timeout=_ACTION_TIMEOUT_MS)
                    _settle_page(page, extra_ms=1800)
                    return True
        except Exception:
            continue
    return False


def _click_tab(page: Any, tab_label: str) -> bool:
    """Mengklik tab sub-bagian (mis. `LAB` atau `LEC`) bila tersedia dan terlihat."""
    pattern = re.compile(rf"^\s*{re.escape(tab_label)}\s*$", re.IGNORECASE)
    selectors = (
        page.locator("[role='tab'], button, a, li").filter(has_text=pattern),
        page.get_by_text(tab_label, exact=True),
    )
    for loc in selectors:
        try:
            count = loc.count()
            for idx in range(min(count, 5)):
                item = loc.nth(idx)
                if item.is_visible():
                    text_val = " ".join((item.inner_text() or "").split())
                    if pattern.match(text_val):
                        item.click(timeout=6000)
                        _settle_page(page, extra_ms=1400)
                        return True
        except Exception:
            continue
    return False


def _collect_leaf_cards(page: Any, selector: str) -> list[str]:
    """Mengumpulkan teks unik dari kartu DOM leaf-most agar tidak terduplikasi elemen pembungkus."""
    cards: list[str] = []
    seen: set[str] = set()
    try:
        loc = page.locator(selector)
        total = min(loc.count(), 40)
        for idx in range(total):
            try:
                raw = loc.nth(idx).inner_text(timeout=2000)
            except Exception:
                continue
            lines = _clean_text_lines(raw)
            if not lines:
                continue
            joined = " | ".join(lines)
            if len(joined) > 1600 and any(c in joined for c in cards):
                continue
            if joined not in seen:
                seen.add(joined)
                cards.append(joined)
    except Exception:
        pass
    return cards


def _detect_student_name(page: Any) -> str:
    """Mencoba membaca nama mahasiswa di header dashboard untuk membantu deteksi balasan forum."""
    try:
        header_text = page.locator("#defaultHeader").inner_text(timeout=3000)
        for line in _clean_text_lines(header_text):
            if len(line) >= 5 and line not in {"+", "Notification"} and not line.isdigit():
                return line
    except Exception:
        pass
    return ""


def _scrape_schedule(page: Any, include_schedule_page: bool) -> str:
    """Mengambil jadwal terdekat dari Dashboard Upcoming Class dan/atau menu Schedule."""
    parts: list[str] = []

    try:
        heading = page.get_by_text("Upcoming Class", exact=True)
        heading.wait_for(state="visible", timeout=8000)
        upcoming_card = heading.locator("..").locator("..")
        raw_text = upcoming_card.inner_text(timeout=4000)
        capture = False
        upcoming_lines: list[str] = []
        for line in _clean_text_lines(raw_text):
            if line == "Upcoming Class":
                capture = True
                continue
            if "Course Progress" in line:
                break
            if capture:
                upcoming_lines.append(line)
        if upcoming_lines:
            parts.append("Upcoming Class (Dashboard): " + " | ".join(upcoming_lines))
    except Exception:
        pass

    if include_schedule_page or not parts:
        if _click_sidebar(page, "Schedule"):
            cards = _collect_leaf_cards(
                page,
                "[class*='schedule']:not(:has([class*='schedule'])), [class*='card']:not(:has([class*='card'])), tr",
            )
            if cards:
                parts.append("Halaman Schedule:\n- " + "\n- ".join(cards[:15]))
            else:
                body_lines = _clean_text_lines(page.locator("body").inner_text(timeout=5000))
                if body_lines:
                    parts.append("Halaman Schedule:\n" + "\n".join(body_lines[:35]))

    return "\n".join(parts) if parts else "Jadwal terdekat tidak ditemukan di halaman."


def _scrape_assessment(page: Any) -> str:
    """Mengklik menu Assessment, membaca tab LAB & LEC, dan menyaring kartu kosong."""
    if not _click_sidebar(page, "Assessment"):
        return "Menu Assessment tidak ditemukan pada sidebar BINUSMAYA."

    tab_outputs: list[str] = []
    for tab_name in ("LAB", "LEC"):
        tab_clicked = _click_tab(page, tab_name)
        cards = _collect_leaf_cards(
            page,
            "[class*='card']:not(:has([class*='card'])), [class*='assessment']:not(:has([class*='assessment'])), article",
        )

        active_items: list[str] = []
        empty_count = 0
        for card_text in cards:
            lower_card = card_text.lower()
            has_empty_msg = "there is no assessment to be done" in lower_card
            has_task_signal = any(sig in lower_card for sig in ("not submitted", "submitted", "due", "deadline"))
            if has_empty_msg and not has_task_signal:
                empty_count += 1
                continue
            active_items.append(card_text)

        if not cards:
            body_lines = _clean_text_lines(page.locator("body").inner_text(timeout=5000))
            if body_lines:
                active_items.append(" | ".join(body_lines[:25]))

        header_note = f"[TAB {tab_name}{'' if tab_clicked else ' (tab fallback)'}]"
        if active_items:
            skip_note = f"\n({empty_count} kartu kosong 'There is no assessment to be done' dilewati)" if empty_count else ""
            tab_outputs.append(f"{header_note}\n- " + "\n- ".join(active_items[:20]) + skip_note)
        else:
            tab_outputs.append(
                f"{header_note} Aman — tidak ada assessment aktif ({empty_count} kartu 'There is no assessment to be done' dilewati)."
            )

    return "\n\n".join(tab_outputs)


def _scrape_attendance(page: Any) -> str:
    """Mengklik menu Attendance dan mengekstrak presensi mata kuliah (LEC, LAB, & Vicon)."""
    if not _click_sidebar(page, "Attendance"):
        return "Menu Attendance tidak ditemukan pada sidebar BINUSMAYA."

    sections: list[str] = []
    visited_tabs = False
    for tab_name in ("LEC", "LAB"):
        if _click_tab(page, tab_name):
            visited_tabs = True
            rows = _collect_leaf_cards(
                page,
                "table tr, [class*='card']:not(:has([class*='card'])), [class*='attendance']:not(:has([class*='attendance']))",
            )
            if rows:
                sections.append(f"[ATTENDANCE {tab_name}]\n- " + "\n- ".join(rows[:25]))
            else:
                body_lines = _clean_text_lines(page.locator("body").inner_text(timeout=5000))
                sections.append(f"[ATTENDANCE {tab_name}]\n" + "\n".join(body_lines[:40]))

    if not visited_tabs:
        rows = _collect_leaf_cards(
            page,
            "table tr, [class*='card']:not(:has([class*='card'])), [class*='attendance']:not(:has([class*='attendance']))",
        )
        if rows:
            sections.append("- " + "\n- ".join(rows[:35]))
        else:
            body_lines = _clean_text_lines(page.locator("body").inner_text(timeout=5000))
            sections.append("\n".join(body_lines[:50]))

    return "\n\n".join(sections) if sections else "Data Attendance kosong atau belum dimuat."


def _classify_forum_reply_status(card_text: str, student_name: str) -> str:
    lower_text = card_text.lower()
    if _FORUM_UNREPLIED_RE.search(card_text):
        return "BELUM_DIBALAS"
    if _FORUM_REPLIED_RE.search(card_text):
        return "SUDAH_DIBALAS"
    if student_name and len(student_name) >= 4 and student_name.lower() in lower_text:
        return "SUDAH_DIBALAS"
    return "PERLU_VERIFIKASI"


def _scrape_forum(page: Any, student_name: str) -> str:
    """Mengklik menu Forum, membaca daftar thread aktif, dan memberi tag status balasan mahasiswa."""
    if not _click_sidebar(page, "Forum"):
        return "Menu Forum tidak ditemukan pada sidebar BINUSMAYA."

    sections: list[str] = []
    visited_tabs = False
    for tab_name in ("LEC", "LAB"):
        if _click_tab(page, tab_name):
            visited_tabs = True
            items = _collect_leaf_cards(
                page,
                "[class*='forum']:not(:has([class*='forum'])), [class*='card']:not(:has([class*='card'])), table tr, article",
            )
            if items:
                tagged = [f"[{_classify_forum_reply_status(item, student_name)}] {item}" for item in items[:20]]
                sections.append(f"[FORUM {tab_name}]\n- " + "\n- ".join(tagged))

    if not visited_tabs:
        items = _collect_leaf_cards(
            page,
            "[class*='forum']:not(:has([class*='forum'])), [class*='card']:not(:has([class*='card'])), table tr, article",
        )
        if items:
            tagged = [f"[{_classify_forum_reply_status(item, student_name)}] {item}" for item in items[:25]]
            sections.append("- " + "\n- ".join(tagged))
        else:
            body_lines = _clean_text_lines(page.locator("body").inner_text(timeout=5000))
            sections.append("\n".join(body_lines[:45]))

    return "\n\n".join(sections) if sections else "Tidak ada thread forum aktif yang ditemukan."


def _scrape_binusmaya_sync(fokus: str) -> tuple[bool, str]:
    """Menjalankan sesi Playwright headless untuk membaca halaman BINUSMAYA sesuai `fokus`."""
    acquired = BROWSER_PROFILE_LOCK.acquire(timeout=_LOCK_WAIT_TIMEOUT_SEC)
    if not acquired:
        return False, (
            "[BINUSMAYA SIBUK] Profil browser BINUSMAYA sedang digunakan oleh proses latar belakang. "
            "Coba lagi beberapa detik lagi."
        )

    try:
        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=PROFILE_DIR,
                channel="chrome",
                headless=True,
                accept_downloads=False,
                args=["--disable-blink-features=AutomationControlled"],
                ignore_default_args=["--enable-automation"],
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.set_default_timeout(_PAGE_TIMEOUT_MS)

                page.goto(LMS_DASHBOARD_URL, wait_until="domcontentloaded", timeout=_PAGE_TIMEOUT_MS)
                _settle_page(page, extra_ms=1500)

                if _is_login_redirect(page):
                    return False, (
                        "[SESI LOGIN HABIS] Akun BINUSMAYA diarahkan ke halaman login Microsoft/SSO. "
                        "Jalankan ulang `python auth.py` di laptop untuk login kembali."
                    )

                student_name = _detect_student_name(page)
                targets = (
                    ["schedule", "assessment", "attendance", "forum"]
                    if fokus == "semua"
                    else [fokus]
                )
                per_section_limit = 1400 if len(targets) > 1 else _MAX_RAW_DATA_CHARS

                extracted_blocks: list[str] = []
                for idx, section in enumerate(targets):
                    if idx > 0 and _is_login_redirect(page):
                        return False, (
                            "[SESI LOGIN HABIS] Sesi BINUSMAYA berakhir saat berpindah menu. "
                            "Jalankan ulang `python auth.py` di laptop untuk login kembali."
                        )
                    try:
                        if section == "schedule":
                            raw_section = _scrape_schedule(page, include_schedule_page=(fokus == "schedule"))
                        elif section == "assessment":
                            raw_section = _scrape_assessment(page)
                        elif section == "attendance":
                            raw_section = _scrape_attendance(page)
                        elif section == "forum":
                            raw_section = _scrape_forum(page, student_name)
                        else:  # pragma: no cover
                            raw_section = ""
                    except Exception as exc:
                        raw_section = f"[ERROR {section.upper()}] Gagal membaca bagian {section}: {exc.__class__.__name__}: {exc}"

                    extracted_blocks.append(f"### {section.upper()}\n{_truncate_text(raw_section, per_section_limit)}")

                combined_raw = _truncate_text("\n\n".join(extracted_blocks), _MAX_RAW_DATA_CHARS)
                return True, combined_raw
            finally:
                context.close()
    except Exception as exc:
        if type(exc).__name__ == "TimeoutError" or "timeout" in str(exc).lower():
            return False, (
                "[BINUSMAYA TIMEOUT] Halaman BINUSMAYA lambat atau timeout (28s). "
                "Silakan ulangi beberapa saat lagi."
            )
        return False, f"[BINUSMAYA ERROR] Gagal membaca BINUSMAYA secara real-time ({exc.__class__.__name__}: {exc})."
    finally:
        BROWSER_PROFILE_LOCK.release()


async def cek_binusmaya_realtime(fokus: str = "semua") -> str:
    """
    Membaca halaman BINUSMAYA LMS secara real-time melalui browser Playwright.
    Gunakan untuk memeriksa assessment (LAB & LEC), attendance/absensi & sisa jatah bolos,
    forum aktif, atau jadwal kuliah langsung dari akun BINUSMAYA pengguna.
    Isi `fokus` dengan salah satu: "semua", "assessment", "forum", "attendance", "schedule".
    """
    norm_fokus, is_known = _normalize_fokus(fokus)
    print(f"[BINUSMAYA LIVE] Dipanggil -> fokus={fokus!r} (normalized={norm_fokus!r})", flush=True)

    ok, payload = await asyncio.to_thread(_scrape_binusmaya_sync, norm_fokus)
    if not ok:
        return payload

    raw_data = _truncate_text(payload, _MAX_RAW_DATA_CHARS)
    sop_ref = _load_sop_reference()
    note_unknown = "" if is_known else f"\nCatatan: parameter fokus '{fokus}' dialihkan ke 'semua'."

    return (
        f"[DATA BINUSMAYA REAL-TIME | FOKUS: {norm_fokus.upper()}]{note_unknown}\n"
        f"{raw_data}\n\n"
        f"[PANDUAN SOP BINUSMAYA]\n"
        f"{sop_ref}\n\n"
        "[INSTRUKSI FORMAT JAWABAN]\n"
        "Olahlah data mentah di atas mengikuti PANDUAN SOP BINUSMAYA dan sampaikan ke pengguna "
        "dalam Bahasa Indonesia yang natural, ringkas, dan terstruktur per kategori. "
        "Jangan tampilkan log mentah scraper atau placeholder."
    )


TOOLS = [cek_binusmaya_realtime]
