"""
model_router.py — Hybrid Multi-Model Brain Router
==================================================
Menentukan urutan model yang digunakan oleh ADK Agent berdasarkan:
  - Ketersediaan file multimodal (PDF/PNG/JPG → wajib Gemini native)
  - Status server Ollama lokal (is_ollama_online)
  - Kompleksitas tugas ("normal" vs "heavy")
  - Ketersediaan OPENROUTER_API_KEY untuk model heavy cloud

Import:
    from model_router import get_routed_models, is_ollama_online
"""

import os
import logging
import requests
from dotenv import load_dotenv
from google.adk.models.lite_llm import LiteLlm

load_dotenv()

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Konstanta dari .env
# ---------------------------------------------------------------------------
OLLAMA_API_BASE    = os.getenv("OLLAMA_API_BASE", "http://localhost:11434")
LOCAL_CODER_MODEL  = os.getenv("LOCAL_CODER_MODEL", "ollama_chat/qwen2.5-coder:7b")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
HEAVY_DEBUG_MODEL  = os.getenv("HEAVY_DEBUG_MODEL", "openrouter/anthropic/claude-3.7-sonnet")

# ---------------------------------------------------------------------------
# Daftar fallback Gemini native — diimpor langsung dari ai_analyzer.MODEL_PRIORITY
# agar sumber kebenaran (source of truth) tetap satu tempat.
# Jika import gagal (mis. modul belum ada), pakai daftar bawaan sebagai cadangan.
# ---------------------------------------------------------------------------
try:
    from ai_analyzer import MODEL_PRIORITY as _ANALYZER_PRIORITY
    GEMINI_FALLBACK_MODELS: list[str] = list(_ANALYZER_PRIORITY)
except Exception:
    GEMINI_FALLBACK_MODELS = [
        "gemini-3.5-flash-lite",
        "gemini-flash-lite-latest",
        "gemini-3.8-flash",
        "gemini-3.7-flash",
    ]


# ---------------------------------------------------------------------------
# Fungsi 1 — Cek Koneksi Ollama
# ---------------------------------------------------------------------------
def is_ollama_online() -> bool:
    """
    Mengecek apakah server Ollama lokal sedang berjalan (timeout 1.5 detik).
    Returns True jika endpoint /api/tags merespons HTTP 200.
    """
    try:
        resp = requests.get(f"{OLLAMA_API_BASE}/api/tags", timeout=1.5)
        return resp.status_code == 200
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Fungsi 2 — Routing Utama
# ---------------------------------------------------------------------------
def get_routed_models(has_multimodal_files: bool, complexity: str = "normal") -> list:
    """
    Mengembalikan daftar model (string atau LiteLlm) dalam urutan prioritas.

    Args:
        has_multimodal_files (bool): True jika ada file .pdf/.png/.jpg yang
                                     sudah diunggah ke Gemini File API.
        complexity (str)           : "normal" (default) atau "heavy"
                                     (memerlukan model reasoning besar).

    Returns:
        list: Campuran string model Gemini native dan/atau objek LiteLlm,
              sesuai prioritas. ADK akan mencoba dari indeks 0 dan fallback
              ke indeks berikutnya jika terjadi error.
    """
    # -----------------------------------------------------------------
    # KASUS A: Ada file multimodal → WAJIB model Gemini native
    # LiteLlm (Ollama/OpenRouter) tidak mendukung Gemini File API URI
    # -----------------------------------------------------------------
    if has_multimodal_files:
        print(
            "[MODEL ROUTER] 🖼️  File multimodal terdeteksi → "
            "Routing ke Gemini native (mendukung Gemini File URI)."
        )
        return list(GEMINI_FALLBACK_MODELS)

    # -----------------------------------------------------------------
    # KASUS B: Tidak ada file multimodal → Optimalkan biaya & latensi
    # -----------------------------------------------------------------
    models = []

    # B1: Heavy / debugging → prioritaskan OpenRouter jika API key tersedia
    if complexity == "heavy" and OPENROUTER_API_KEY.strip():
        print(
            f"[MODEL ROUTER] 🧠 Kompleksitas HEAVY + OpenRouter tersedia → "
            f"Prioritas: {HEAVY_DEBUG_MODEL}"
        )
        models.append(LiteLlm(model=HEAVY_DEBUG_MODEL))

    # B2: Ollama lokal tersedia → hemat API cloud, utamakan inferensi lokal
    ollama_up = is_ollama_online()
    if ollama_up:
        print(
            f"[MODEL ROUTER] 🟢 Ollama ONLINE → Otak utama: {LOCAL_CODER_MODEL} "
            f"(0 kredit API). Gemini disiapkan sebagai fallback otomatis."
        )
        models.append(LiteLlm(model=LOCAL_CODER_MODEL))
    else:
        print(
            "[MODEL ROUTER] 🔴 Ollama OFFLINE → Melewati model lokal, "
            "routing langsung ke Gemini cloud."
        )

    # B3: Tambahkan Gemini native sebagai fallback akhir
    models.extend(GEMINI_FALLBACK_MODELS)

    # Jika tidak ada satupun yang masuk di atas (edge-case), kembalikan Gemini saja
    if not models:
        print("[MODEL ROUTER] ⚠️  Tidak ada model lokal tersedia → Gemini native fallback.")
        models = list(GEMINI_FALLBACK_MODELS)

    return models


# ---------------------------------------------------------------------------
# CLI self-test (python model_router.py)
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    print("=" * 60)
    print("MODEL ROUTER — Self-Test")
    print("=" * 60)
    ollama_status = is_ollama_online()
    print(f"  Ollama online : {ollama_status}")
    print(f"  OLLAMA_BASE   : {OLLAMA_API_BASE}")
    print(f"  LOCAL_MODEL   : {LOCAL_CODER_MODEL}")
    print(f"  HEAVY_MODEL   : {HEAVY_DEBUG_MODEL}")
    print(f"  OpenRouter    : {'configured' if OPENROUTER_API_KEY.strip() else 'NOT configured'}")
    print()

    for scenario, kwargs in [
        ("Normal — text only",        {"has_multimodal_files": False, "complexity": "normal"}),
        ("Heavy — text only",          {"has_multimodal_files": False, "complexity": "heavy"}),
        ("Multimodal — PDF/PNG",       {"has_multimodal_files": True,  "complexity": "normal"}),
        ("Multimodal + Heavy",         {"has_multimodal_files": True,  "complexity": "heavy"}),
    ]:
        print(f"\n--- Scenario: {scenario} ---")
        result = get_routed_models(**kwargs)
        for i, m in enumerate(result):
            label = getattr(m, "model", m) if not isinstance(m, str) else m
            print(f"  [{i}] {label}")
