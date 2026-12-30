"""
model_router.py — Smart Intent Router & Dynamic Tool Scoping
=============================================================
Menentukan model utama, urutan fallback, serta subset tool yang sesuai untuk
setiap pesan pengguna berdasarkan:
  - Ketersediaan file multimodal (PDF/PNG/JPG -> wajib Gemini native)
  - Manual override prefix (/code, /deep, /pro, /local)
  - Klasifikasi intent 0-ms (action_os, coding, architect_deep, chat, multimodal)
  - Model Ollama yang benar-benar terpasang di /api/tags (dengan cache TTL)
  - Ketersediaan OPENROUTER_API_KEY untuk model reasoning berat

Import kompatibel:
    from model_router import (
        is_ollama_online,
        get_installed_ollama_models,
        classify_intent,
        get_routed_models,
        filter_tools_for_intent,
    )
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import Any

import requests
from dotenv import load_dotenv
from google.adk.models.lite_llm import LiteLlm

load_dotenv()

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Konstanta Model dari .env
# ---------------------------------------------------------------------------
OLLAMA_API_BASE = os.getenv("OLLAMA_API_BASE", "http://localhost:11434").rstrip("/")
LOCAL_GENERAL_MODEL = os.getenv("LOCAL_GENERAL_MODEL", "ollama_chat/qwen2.5:7b")
LOCAL_CODER_MODEL = os.getenv("LOCAL_CODER_MODEL", "ollama_chat/qwen2.5-coder:7b")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
HEAVY_DEBUG_MODEL = os.getenv("HEAVY_DEBUG_MODEL", "openrouter/anthropic/claude-3.7-sonnet")

# Daftar fallback Gemini native — sumber kebenaran tunggal dari ai_analyzer.MODEL_PRIORITY
try:
    from ai_analyzer import MODEL_PRIORITY as _ANALYZER_PRIORITY

    GEMINI_FALLBACK_MODELS: list[str] = list(_ANALYZER_PRIORITY)
except Exception:
    GEMINI_FALLBACK_MODELS = [
        "gemini-4-hydrogen",
        "gemini-3.5-flash-lite",
        "gemini-flash-lite-latest",
        "gemini-3.8-flash",
        "gemini-3.7-flash",
    ]


def _build_deep_gemini_models(fallback_models: list[str]) -> list[str]:
    """Memprioritaskan model Gemini non-lite dari GEMINI_FALLBACK_MODELS tanpa duplikat."""
    unique_models = list(dict.fromkeys(m for m in fallback_models if m))
    non_lite = [m for m in unique_models if "lite" not in m.lower()]
    lite = [m for m in unique_models if "lite" in m.lower()]
    return non_lite + lite


GEMINI_DEEP_MODELS: list[str] = _build_deep_gemini_models(GEMINI_FALLBACK_MODELS)


def _build_binusmaya_gemini_models(fallback_models: list[str]) -> list[str]:
    """Urutan model Gemini untuk `binusmaya_live`: langsung Flash 3.8 -> 3.7 -> Lite, tanpa Hydrogen."""
    deep_ordered = _build_deep_gemini_models(fallback_models)
    filtered = [m for m in deep_ordered if "hydrogen" not in m.lower()]
    if filtered:
        return filtered
    return [
        "gemini-3.8-flash",
        "gemini-3.7-flash",
        "gemini-3.5-flash-lite",
        "gemini-flash-lite-latest",
    ]


GEMINI_BINUSMAYA_MODELS: list[str] = _build_binusmaya_gemini_models(GEMINI_FALLBACK_MODELS)

# ---------------------------------------------------------------------------
# Cache Thread-Safe untuk Status & Daftar Model Terpasang di Ollama
# ---------------------------------------------------------------------------
_ollama_cache_lock = threading.Lock()
_ollama_models_cache: set[str] = set()
_ollama_online_cache: bool = False
_ollama_cache_ts: float = 0.0

# ---------------------------------------------------------------------------
# Pola Klasifikasi Intent 0-ms (Bahasa Indonesia & Inggris)
# ---------------------------------------------------------------------------
_MANUAL_OVERRIDE_RE = re.compile(r"^\s*/(code|deep|pro|local)(?:@[a-zA-Z0-9_]+)?(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)

_ACTION_OS_RE = re.compile(
    r"\b("
    r"undo|batalkan|balikin|kembalikan|"
    r"volume|suara|bisukan|mute|unmute|bunyikan|"
    r"kecerahan|brightness|sleep_display|matikan\s+layar|kunci\s+layar|lock\s+screen|"
    r"dark\s*mode|mode\s*gelap|tema\s+gelap|shutdown|restart|reboot|batal_shutdown|"
    r"sleep_pc|tidurkan\s+(?:laptop|pc|komputer)|"
    r"buka\s+(?:aplikasi|app|notepad|spotify|discord|vs\s*code|vscode|chrome|whatsapp|wa|"
    r"explorer|file\s+explorer|terminal|wt|calc|kalkulator|word|excel|powerpoint|settings|pengaturan)|"
    r"media_play_pause|media_next|media_previous|play_pause|"
    r"(?:cek|status|kondisi)\s+(?:sistem|laptop|pc|komputer|cpu|ram|gpu|vram|baterai|disk)|"
    r"suhu\s+gpu|pemakaian\s+(?:cpu|ram|vram|gpu)|"
    r"(?:putar|setel|mainkan|nyalakan|rangkum|ringkas)\s+(?:video\s+|lagu\s+|musik\s+|link\s+)?youtube|"
    r"youtu\.be/|youtube\.com/watch|"
    r"(?:cari|cek|info|berita|cuaca|prakiraan|harga|kisaran)\s+"
    r"(?:berita|cuaca|harga|web|internet|di\s+internet|hari\s+ini|terkini|terbaru)|"
    r"bmkg|cari_web|binusmaya|lms|cek_tugas_forum_lms|cek_binusmaya_realtime|"
    r"assessment|attendance|absensi|jatah\s+bolos|forum|jadwal\s+kuliah|"
    r"(?:cek|daftar|jadwal|deadline)\s+(?:tugas|assignment|forum|kuliah|kelas)"
    r")\b",
    re.IGNORECASE,
)

_BINUSMAYA_TOPIC_RE = re.compile(
    r"\b(?:binusmaya|lms|cek_binusmaya_realtime|cek_tugas_forum_lms|"
    r"assessment|attendance|absensi|presensi|jatah\s+bolos|jadwal\s+kuliah|forum)\b",
    re.IGNORECASE,
)

_CODING_RE = re.compile(
    r"```|"
    r"\b("
    r"buat(?:kan)?\s+(?:kode|skrip|script|program|fungsi|class|modul|regex|query)|"
    r"perbaiki\s+(?:kode|bug|error|skrip|script)|"
    r"debug(?:ging)?|traceback|exception|stack\s*trace|"
    r"python|laravel|php|sql|postgres(?:ql)?|html|css|javascript|typescript|js|"
    r"regex|git|docker|fastapi|endpoint|api|refactor|algoritma|query\s+sql|unit\s*test"
    r")\b",
    re.IGNORECASE,
)

_ARCHITECT_DEEP_RE = re.compile(
    r"\b("
    r"rancang(?:\s+ulang)?|desain\s+arsitektur|arsitektur\s+sistem|"
    r"brainstorm(?:ing)?(?:\s+ide)?|strategi|rencana\s+proyek|"
    r"analisis\s+mendalam|bandingkan\s+secara\s+mendalam|review\s+menyeluruh"
    r")\b",
    re.IGNORECASE,
)

# Kelompok Nama Tool untuk Dynamic Tool Scoping
_OS_ACTION_TOOLS = {
    "buka_aplikasi",
    "atur_sistem",
    "cek_status_sistem",
    "batalkan_aksi_terakhir",
}
_YOUTUBE_TOOLS = {
    "putar_youtube",
    "rangkum_youtube",
}
_WEB_LMS_ACTION_TOOLS = {
    "cari_web",
    "cek_tugas_forum_lms",
    "cek_binusmaya_realtime",
    "jalankan_tugas_browser",
}
_BINUSMAYA_LIVE_TOOLS = {
    "cek_binusmaya_realtime",
    "cari_web",
}
_CODING_ONLY_TOOLS = {
    "search_skill_library",
    "run_saved_skill",
    "promote_to_skill_library",
    "save_long_term_memory",
    "list_workspace_files",
    "read_local_file",
    "save_solution_file",
    "run_and_test_code",
    "run_terminal_command",
}
_CHAT_LIGHT_TOOLS = {
    "cari_web",
    "cek_status_sistem",
    "cek_tugas_forum_lms",
    "cek_binusmaya_realtime",
    "buka_aplikasi",
    "atur_sistem",
    "batalkan_aksi_terakhir",
}

_OS_PROMPT_HINT_RE = re.compile(
    r"\b(undo|batalkan|balikin|kembalikan|"
    r"buka\s+aplikasi|notepad|spotify|discord|vscode|chrome|volume|brightness|kecerahan|"
    r"mute|unmute|suhu|baterai|ram|gpu|cpu|status\s+laptop|dark\s*mode|lock\s*screen|"
    r"kunci\s+layar|shutdown|restart|sleep)\b",
    re.IGNORECASE,
)
_YT_PROMPT_HINT_RE = re.compile(r"\b(youtube|youtu\.be)\b", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Utilitas Ollama (Deteksi Model Terpasang & Status Online)
# ---------------------------------------------------------------------------
def _strip_ollama_prefix(model_name: str) -> str:
    """Menghapus prefix provider LiteLLM (`ollama_chat/` atau `ollama/`)."""
    name = (model_name or "").strip()
    for prefix in ("ollama_chat/", "ollama/"):
        if name.startswith(prefix):
            return name[len(prefix) :]
    return name


def _is_ollama_model_installed(model_spec: str, installed: set[str]) -> bool:
    """Mencocokkan nama model konfigurasi dengan daftar model dari `/api/tags`."""
    if not installed:
        return False
    raw_name = _strip_ollama_prefix(model_spec)
    if not raw_name:
        return False
    if raw_name in installed:
        return True
    if ":" not in raw_name and f"{raw_name}:latest" in installed:
        return True
    return False


def get_installed_ollama_models(cache_ttl: float = 15.0) -> set[str]:
    """
    Mengambil daftar nama model yang terpasang di Ollama lokal (`/api/tags`, timeout 1.5s)
    dengan cache thread-safe selama `cache_ttl` detik.
    """
    global _ollama_models_cache, _ollama_online_cache, _ollama_cache_ts

    now = time.monotonic()
    with _ollama_cache_lock:
        if cache_ttl > 0 and _ollama_cache_ts > 0 and (now - _ollama_cache_ts) < cache_ttl:
            return set(_ollama_models_cache)

    fetched_models: set[str] = set()
    online = False
    try:
        resp = requests.get(f"{OLLAMA_API_BASE}/api/tags", timeout=1.5)
        if resp.status_code == 200:
            online = True
            payload = resp.json() if resp.content else {}
            for entry in payload.get("models", []) or []:
                if not isinstance(entry, dict):
                    continue
                name = (entry.get("name") or entry.get("model") or "").strip()
                if name:
                    fetched_models.add(name)
    except Exception:
        online = False
        fetched_models = set()

    with _ollama_cache_lock:
        _ollama_online_cache = online
        _ollama_models_cache = fetched_models
        _ollama_cache_ts = time.monotonic()
        return set(_ollama_models_cache)


def is_ollama_online() -> bool:
    """
    Mengecek apakah server Ollama lokal sedang berjalan (menggunakan `get_installed_ollama_models`).
    """
    installed = get_installed_ollama_models()
    with _ollama_cache_lock:
        return bool(installed) or _ollama_online_cache


# ---------------------------------------------------------------------------
# Klasifikasi Intent 0-ms
# ---------------------------------------------------------------------------
def classify_intent(
    user_prompt: str,
    has_multimodal_files: bool = False,
    complexity: str = "normal",
) -> tuple[str, str]:
    """
    Mengklasifikasikan intent pesan pengguna secara lokal (0 ms) dan membersihkan
    manual override prefix (`/code`, `/deep`, `/pro`, `/local`) jika ada.

    Returns:
        tuple[str, str]: `(intent, cleaned_prompt)`
        dengan intent bernilai `"multimodal"`, `"binusmaya_live"`, `"action_os"`,
        `"coding"`, `"architect_deep"`, atau `"chat"`.
    """
    raw_prompt = (user_prompt or "").replace("\u00a0", " ").strip()
    cleaned_prompt = raw_prompt
    override_intent: str | None = None

    override_match = _MANUAL_OVERRIDE_RE.match(raw_prompt)
    if override_match:
        tag = override_match.group(1).lower()
        cleaned_prompt = (override_match.group(2) or "").strip()
        override_map = {
            "code": "coding",
            "deep": "architect_deep",
            "pro": "architect_deep",
            "local": "action_os",
        }
        override_intent = override_map[tag]

    if has_multimodal_files:
        return "multimodal", cleaned_prompt

    if override_intent is not None:
        return override_intent, cleaned_prompt

    if (complexity or "normal").strip().lower() == "heavy":
        return "architect_deep", cleaned_prompt

    if _BINUSMAYA_TOPIC_RE.search(cleaned_prompt):
        return "binusmaya_live", cleaned_prompt

    if _ACTION_OS_RE.search(cleaned_prompt):
        return "action_os", cleaned_prompt

    if _CODING_RE.search(cleaned_prompt):
        return "coding", cleaned_prompt

    if _ARCHITECT_DEEP_RE.search(cleaned_prompt) or len(cleaned_prompt) > 600:
        return "architect_deep", cleaned_prompt

    return "chat", cleaned_prompt


# ---------------------------------------------------------------------------
# Smart Model Routing
# ---------------------------------------------------------------------------
def _append_unique_model(target: list[Any], seen: set[str], model_item: Any) -> None:
    key = getattr(model_item, "model", model_item) if not isinstance(model_item, str) else model_item
    if key not in seen:
        seen.add(key)
        target.append(model_item)


def get_routed_models(
    has_multimodal_files: bool,
    complexity: str = "normal",
    user_prompt: str = "",
    intent: str | None = None,
) -> list:
    """
    Mengembalikan daftar model (objek `LiteLlm` atau string model Gemini) sesuai
    prioritas intent. Tetap kompatibel dengan pemanggilan lama dua argumen.
    """
    if intent is None:
        intent, _ = classify_intent(
            user_prompt,
            has_multimodal_files=has_multimodal_files,
            complexity=complexity,
        )

    if intent == "multimodal" or has_multimodal_files:
        print(
            f"[MODEL ROUTER] Intent=multimodal -> Otak utama: {GEMINI_FALLBACK_MODELS[0]} "
            "(Gemini Cloud, mendukung File URI)."
        )
        return list(GEMINI_FALLBACK_MODELS)

    installed_ollama = get_installed_ollama_models()
    has_general = _is_ollama_model_installed(LOCAL_GENERAL_MODEL, installed_ollama)
    has_coder = _is_ollama_model_installed(LOCAL_CODER_MODEL, installed_ollama)

    models: list[Any] = []
    seen: set[str] = set()

    if intent == "coding":
        if has_coder:
            _append_unique_model(models, seen, LiteLlm(model=LOCAL_CODER_MODEL))
        if has_general:
            _append_unique_model(models, seen, LiteLlm(model=LOCAL_GENERAL_MODEL))
        for gm in GEMINI_FALLBACK_MODELS:
            _append_unique_model(models, seen, gm)

    elif intent == "binusmaya_live":
        for gm in GEMINI_BINUSMAYA_MODELS:
            _append_unique_model(models, seen, gm)
        if has_general:
            _append_unique_model(models, seen, LiteLlm(model=LOCAL_GENERAL_MODEL))

    elif intent == "architect_deep":
        if OPENROUTER_API_KEY.strip():
            _append_unique_model(models, seen, LiteLlm(model=HEAVY_DEBUG_MODEL))
        for gm in GEMINI_DEEP_MODELS:
            _append_unique_model(models, seen, gm)
        if has_general:
            _append_unique_model(models, seen, LiteLlm(model=LOCAL_GENERAL_MODEL))

    else:
        # action_os dan chat: utamakan otak umum lokal 0 kredit, fallback ke Gemini Cloud
        if has_general:
            _append_unique_model(models, seen, LiteLlm(model=LOCAL_GENERAL_MODEL))
        for gm in GEMINI_FALLBACK_MODELS:
            _append_unique_model(models, seen, gm)

    if not models:
        if intent == "architect_deep":
            models = list(GEMINI_DEEP_MODELS)
        elif intent == "binusmaya_live":
            models = list(GEMINI_BINUSMAYA_MODELS)
        else:
            models = list(GEMINI_FALLBACK_MODELS)

    primary = models[0]
    if isinstance(primary, LiteLlm):
        primary_label = getattr(primary, "model", str(primary))
        credit_note = "(0 kredit)" if primary_label.startswith("ollama") else "(OpenRouter)"
    else:
        primary_label = str(primary)
        credit_note = "(Gemini Cloud)"

    print(f"[MODEL ROUTER] Intent={intent} -> Otak utama: {primary_label} {credit_note}")
    return models


# ---------------------------------------------------------------------------
# Dynamic Tool Scoping
# ---------------------------------------------------------------------------
def _tool_name(tool_obj: Any) -> str:
    return getattr(tool_obj, "__name__", "") or getattr(tool_obj, "name", "") or ""


def filter_tools_for_intent(
    all_tools: list,
    intent: str,
    user_prompt: str = "",
) -> list:
    """
    Memangkas daftar tool yang dikirim ke model lokal 7B sesuai intent aktif tanpa
    memutuskan kapabilitas yang dibutuhkan (selalu mengembalikan subset non-kosong
    jika `all_tools` tidak kosong).
    """
    if not all_tools:
        return []

    if intent == "binusmaya_live":
        scoped = [t for t in all_tools if _tool_name(t) in _BINUSMAYA_LIVE_TOOLS]
        return scoped if scoped else list(all_tools)

    if intent in {"multimodal", "architect_deep"}:
        return list(all_tools)

    if intent == "coding":
        allow_os = bool(_OS_PROMPT_HINT_RE.search(user_prompt or ""))
        allow_yt = bool(_YT_PROMPT_HINT_RE.search(user_prompt or ""))
        excluded = set()
        if not allow_os:
            excluded.update(_OS_ACTION_TOOLS)
        if not allow_yt:
            excluded.update(_YOUTUBE_TOOLS)
        scoped = [t for t in all_tools if _tool_name(t) not in excluded]
        return scoped if scoped else list(all_tools)

    if intent == "action_os":
        action_allowed = _OS_ACTION_TOOLS | _YOUTUBE_TOOLS | _WEB_LMS_ACTION_TOOLS
        scoped = [
            t
            for t in all_tools
            if _tool_name(t) in action_allowed or _tool_name(t) not in _CODING_ONLY_TOOLS
        ]
        return scoped if scoped else list(all_tools)

    if intent == "chat":
        scoped = [t for t in all_tools if _tool_name(t) in _CHAT_LIGHT_TOOLS]
        return scoped if scoped else list(all_tools)

    return list(all_tools)


# ---------------------------------------------------------------------------
# CLI Self-Test (python model_router.py)
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    print("=" * 68)
    print("SMART INTENT ROUTER & DYNAMIC TOOL SCOPING — Self-Test")
    print("=" * 68)
    installed = get_installed_ollama_models(cache_ttl=0.0)
    print(f"  Ollama online    : {is_ollama_online()}")
    print(f"  OLLAMA_API_BASE  : {OLLAMA_API_BASE}")
    print(f"  Installed Ollama : {sorted(installed) if installed else '[]'}")
    print(f"  LOCAL_GENERAL    : {LOCAL_GENERAL_MODEL}")
    print(f"  LOCAL_CODER      : {LOCAL_CODER_MODEL}")
    print(f"  HEAVY_MODEL      : {HEAVY_DEBUG_MODEL}")
    print(f"  OpenRouter       : {'configured' if OPENROUTER_API_KEY.strip() else 'NOT configured'}")

    def _dummy_tool_factory(name: str):
        def _fn() -> str:
            """Dummy tool for self-test."""
            return name

        _fn.__name__ = name
        return _fn

    sample_tools = [
        _dummy_tool_factory(n)
        for n in (
            "cari_web",
            "putar_youtube",
            "rangkum_youtube",
            "cek_tugas_forum_lms",
            "jalankan_tugas_browser",
            "buka_aplikasi",
            "cek_status_sistem",
            "atur_sistem",
            "search_skill_library",
            "run_saved_skill",
            "promote_to_skill_library",
            "save_long_term_memory",
            "list_workspace_files",
            "read_local_file",
            "save_solution_file",
            "run_and_test_code",
            "run_terminal_command",
        )
    ]

    scenarios = [
        ("action_os", "Setel volume ke 40% dan cek suhu GPU", False, "normal"),
        ("coding", "Perbaiki bug traceback Python di script parser", False, "normal"),
        ("architect_deep", "Rancang arsitektur sistem antrean untuk bot Telegram", False, "normal"),
        ("chat", "Halo Jarvis, apa kabar hari ini?", False, "normal"),
        ("multimodal", "Tolong baca gambar soal ini", True, "normal"),
        ("override /code", "/code buatkan query sql untuk rekap nilai", False, "normal"),
        ("override /deep", "/deep bandingkan strategi caching lokal vs cloud", False, "normal"),
        ("override /local", "/local halo tes", False, "normal"),
    ]

    for label, prompt, mm, comp in scenarios:
        print(f"\n--- Scenario: {label} ---")
        detected_intent, cleaned = classify_intent(prompt, has_multimodal_files=mm, complexity=comp)
        print(f"  Prompt   : {prompt!r}")
        print(f"  Cleaned  : {cleaned!r}")
        routed = get_routed_models(has_multimodal_files=mm, complexity=comp, user_prompt=cleaned, intent=detected_intent)
        scoped = filter_tools_for_intent(sample_tools, detected_intent, cleaned)
        model_labels = [getattr(m, "model", m) if not isinstance(m, str) else m for m in routed]
        print(f"  Models   : {model_labels}")
        print(f"  Tools({len(scoped)}): {[_tool_name(t) for t in scoped]}")
