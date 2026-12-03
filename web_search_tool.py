"""
web_search_tool.py — Instant Web Search Tool (DDGS-First + Gemini Grounding Fallback)
====================================================================================
Menyediakan tool `cari_web(query: str, mode: str = "search") -> str` untuk J.A.R.V.I.S.
agar dapat menjawab pertanyaan cuaca hari ini, berita terkini, harga barang,
fakta terbaru, dokumentasi teknis, atau riset cepat secara instan (0 kredit lewat
`ddgs`, dengan deteksi wilayah otomatis `id-id` -> fallback `wt-wt`, penyederhanaan
query, filter recency berita, serta fallback opsional Google Search Grounding yang
dilindungi circuit breaker thread-safe 15 menit saat terkena `429`/`RESOURCE_EXHAUSTED`).

Semua keluaran dipangkas aman maks 12.000 karakter dan dibungkus penanda:
`<<<UNTRUSTED_DATA source="web_search">>> ... <<<END_UNTRUSTED_DATA>>>`
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Sequence

from ddgs import DDGS
from ddgs.exceptions import DDGSException, TimeoutException
from dotenv import load_dotenv
from google import genai

load_dotenv(Path(__file__).resolve().parent / ".env")

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Konstanta Konfigurasi Pencarian & Keamanan
# ---------------------------------------------------------------------------
DDGS_TIMEOUT_SEC = 10.0
DDGS_PER_ATTEMPT_TIMEOUT = 3
MAX_OUTPUT_CHARS = 12_000
GEMINI_CIRCUIT_BREAKER_SEC = 15 * 60  # 15 menit cooldown saat kuota 429 habis

# Backend cepat non-DuckDuckGo diprioritaskan dulu agar bebas blokir TLS ISP,
# tetap menyediakan "auto" sebagai cadangan jika diperlukan.
_TEXT_PRIMARY_BACKENDS = "yahoo,brave,wikipedia,mojeek,startpage"
_NEWS_PRIMARY_BACKENDS = "bing,yahoo"

_MODE_CONFIG: dict[str, dict[str, Any]] = {
    "search": {"kind": "text", "max_results": 6},
    "news": {"kind": "news", "max_results": 8},
    "research": {"kind": "text", "max_results": 10},
    "price": {"kind": "text", "max_results": 6},
}

_INDONESIAN_HINT_RE = re.compile(
    r"\b("
    r"hari ini|besok|kemarin|sekarang|saat ini|terbaru|terkini|cuaca|suhu|hujan|"
    r"prakiraan|bmkg|harga|kisaran|perkiraan|sekitar|jual|beli|murah|termurah|"
    r"berita|perkembangan|kabar|info|informasi|soal|cek|berapa|apa|bagaimana|"
    r"kenapa|siapa|dimana|kapan|atau|dan|yang|untuk|dengan|dalam|tentang|"
    r"cara|daftar|rekomendasi|perbandingan|spesifikasi|fitur|indonesia|rupiah|idr|"
    r"jakarta|bandung|surabaya|malang|yogyakarta|jogja|medan|semarang|bali|laptop"
    r")\b",
    re.IGNORECASE,
)

_FILLER_PHRASES_RE = re.compile(
    r"\b("
    r"hari ini|saat ini|cek|tolong|carikan|coba|lihat|kisaran|sekitar|"
    r"perkembangan|soal|mengenai|tentang|terkait|kabar|dong|please|check"
    r")\b",
    re.IGNORECASE,
)

_WEATHER_QUERY_RE = re.compile(
    r"\b(cuaca|suhu|hujan|prakiraan|iklim|mendung|cerah|weather|forecast|temperature)\b",
    re.IGNORECASE,
)

_PRICE_KEYWORD_RE = re.compile(
    r"\b(harga|price|prices|pricing|cost|biaya|tarif)\b",
    re.IGNORECASE,
)

_TODAY_RECENCY_RE = re.compile(r"\b(hari ini|today)\b", re.IGNORECASE)

try:
    from ai_analyzer import MODEL_PRIORITY as _ANALYZER_MODEL_PRIORITY

    GEMINI_GROUNDING_MODELS: list[str] = list(_ANALYZER_MODEL_PRIORITY)
except Exception:
    GEMINI_GROUNDING_MODELS = [
        "gemini-3.5-flash-lite",
        "gemini-flash-lite-latest",
        "gemini-3.8-flash",
        "gemini-3.7-flash",
    ]

# ---------------------------------------------------------------------------
# Circuit Breaker Thread-Safe 15 Menit untuk Fallback Gemini Search Grounding
# ---------------------------------------------------------------------------
_circuit_lock = threading.Lock()
_gemini_circuit_open_until: float = 0.0


def _get_circuit_breaker_remaining_sec() -> float:
    """Mengembalikan sisa waktu cooldown circuit breaker Gemini dalam detik (0 jika tertutup)."""
    with _circuit_lock:
        remaining = _gemini_circuit_open_until - time.monotonic()
        return max(0.0, remaining)


def _trip_gemini_circuit_breaker(duration_sec: float = GEMINI_CIRCUIT_BREAKER_SEC) -> None:
    """Membuka circuit breaker Gemini selama `duration_sec` detik (default 15 menit)."""
    global _gemini_circuit_open_until
    with _circuit_lock:
        _gemini_circuit_open_until = time.monotonic() + duration_sec


def _reset_gemini_circuit_breaker() -> None:
    """Mereset state circuit breaker Gemini (berguna untuk pengujian)."""
    global _gemini_circuit_open_until
    with _circuit_lock:
        _gemini_circuit_open_until = 0.0


def _is_rate_limit_error(exc: Exception) -> bool:
    """Mendeteksi error kuota/rate-limit Gemini (`429` atau `RESOURCE_EXHAUSTED`)."""
    status_code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if status_code == 429:
        return True
    msg = f"{exc.__class__.__name__}: {exc}".upper()
    return "429" in msg or "RESOURCE_EXHAUSTED" in msg


# ---------------------------------------------------------------------------
# Deteksi Wilayah, Penyederhanaan Query, Filter Waktu & Utilitas Keamanan
# ---------------------------------------------------------------------------
def _normalize_mode(mode: str | None) -> str:
    """Menormalisasi mode pencarian dan fallback ke `'search'` bila tidak dikenal."""
    candidate = (mode or "search").strip().lower()
    return candidate if candidate in _MODE_CONFIG else "search"


def _detect_region(query: str) -> str:
    """Mendeteksi wilayah otomatis (`'id-id'` jika berbahasa Indonesia, fallback `'wt-wt'`)."""
    if _INDONESIAN_HINT_RE.search(query or ""):
        return "id-id"
    return "wt-wt"


def _simplify_query(query: str) -> str:
    """Menyederhanakan kata kunci dengan membuang kata pengisi seperti cek, kisaran, perkembangan, soal, hari ini."""
    cleaned = _FILLER_PHRASES_RE.sub(" ", query or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned if cleaned else (query or "").strip()


def _is_weather_query(query: str) -> bool:
    """Mengembalikan True jika query menanyakan informasi cuaca/suhu/prakiraan."""
    return bool(_WEATHER_QUERY_RE.search(query or ""))


def _build_news_timelimits(query: str) -> list[str | None]:
    """
    Menentukan urutan filter rentang waktu berita DDGS agar artikel lama tidak tercampur:
    `'d'` terlebih dulu bila ada kata `'hari ini'` / `'today'`, selain itu mulai dari `'w'`,
    lalu fallback bertahap ke `'m'` -> `None`.
    """
    if _TODAY_RECENCY_RE.search(query or ""):
        return ["d", "w", "m", None]
    return ["w", "m", None]


def _build_effective_query(clean_query: str, mode: str) -> str:
    """
    Menyesuaikan query sesuai mode:
    - Pada mode `'price'`: tambahkan `'harga'` (untuk query Indonesia) atau `'price'`
      (untuk query non-Indonesia) HANYA jika belum ada kata kunci harga — tidak pernah
      menumpuk `'harga'` dan `'price'` sekaligus.
    """
    if mode != "price":
        return clean_query
    if _PRICE_KEYWORD_RE.search(clean_query):
        return clean_query
    suffix = "harga" if _detect_region(clean_query) == "id-id" else "price"
    return f"{clean_query} {suffix}"


def _build_query_variants(clean_query: str, effective_query: str, mode: str) -> list[str]:
    """
    Menyusun daftar variasi query yang terarah untuk DDGS:
    - Query cuaca: menyertakan penyederhanaan (tanpa kata pengisi seperti `'hari ini'`)
      serta variasi `'BMKG'` sebelum fallback.
    - Query umum/berita/harga: menyertakan query efektif dan versi sederhana bebas kata pengisi.
    """
    variants: list[str] = []

    def _add(q: str) -> None:
        q_norm = re.sub(r"\s+", " ", (q or "")).strip()
        if q_norm and q_norm not in variants:
            variants.append(q_norm)

    simplified = _simplify_query(effective_query)

    if _is_weather_query(effective_query):
        base_weather = simplified or effective_query
        if "bmkg" not in base_weather.lower() and _detect_region(clean_query) == "id-id":
            _add(f"{base_weather} BMKG")
        _add(base_weather)
        _add(effective_query)
        return variants

    if mode == "price":
        if _PRICE_KEYWORD_RE.search(simplified):
            _add(simplified)
        elif simplified and simplified.lower() != effective_query.lower():
            suffix = "harga" if _detect_region(simplified) == "id-id" else "price"
            _add(f"{simplified} {suffix}")
        _add(effective_query)
        return variants

    # Untuk mode news / search / research: prioritaskan query asli lalu versi disederhanakan
    _add(effective_query)
    _add(simplified)
    return variants


def _sanitize_untrusted_text(text: str) -> str:
    """Menghindari kemunculan tag pembungkus untrusted data di dalam cuplikan web."""
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    cleaned = cleaned.replace("<<<", "< < <").replace(">>>", "> > >")
    return cleaned


def _wrap_untrusted_web_data(body_text: str) -> str:
    """
    Membungkus hasil pencarian dengan penanda `<<<UNTRUSTED_DATA source="web_search">>>`
    dan memangkas isi secara aman agar total panjang tidak melebihi `MAX_OUTPUT_CHARS` (12.000).
    """
    prefix = '<<<UNTRUSTED_DATA source="web_search">>>\n'
    suffix = "\n<<<END_UNTRUSTED_DATA>>>"
    trunc_notice = "\n... [Hasil dipangkas pada batas 12.000 karakter]"

    max_body_chars = MAX_OUTPUT_CHARS - len(prefix) - len(suffix)
    text = (body_text or "").strip()
    if len(text) > max_body_chars:
        cut_limit = max(0, max_body_chars - len(trunc_notice))
        text = text[:cut_limit].rstrip() + trunc_notice

    return f"{prefix}{text}{suffix}"


def _run_in_daemon_thread(fn: Callable[[], Any], timeout_sec: float = DDGS_TIMEOUT_SEC) -> Any:
    """
    Menjalankan fungsi pencarian blocking pada daemon thread dengan batas waktu `timeout_sec`
    agar pemanggilan tidak pernah menggantung terlalu lama.
    """
    box: dict[str, Any] = {"value": None, "error": None}

    def _worker() -> None:
        try:
            box["value"] = fn()
        except Exception as exc:  # noqa: BLE001
            box["error"] = exc

    worker = threading.Thread(target=_worker, name="ddgs-web-search", daemon=True)
    worker.start()
    worker.join(timeout=timeout_sec)

    if worker.is_alive():
        raise TimeoutError(f"Pencarian DDGS melewati batas waktu {timeout_sec:.0f} detik.")
    if box["error"] is not None:
        raise box["error"]
    return box["value"]


# ---------------------------------------------------------------------------
# Engine 1: DDGS-First (0 Kredit)
# ---------------------------------------------------------------------------
def _make_ddgs_client(provided: DDGS | None = None) -> DDGS:
    """Mengembalikan instance `DDGS` segar per percobaan agar cache/TLS fingerprint tidak macet."""
    if provided is not None:
        return provided
    return DDGS(timeout=DDGS_PER_ATTEMPT_TIMEOUT)


def _region_candidates(primary_region: str) -> list[str]:
    """Mengembalikan urutan wilayah pencarian (`[primary_region, 'wt-wt']` tanpa duplikat)."""
    return ["id-id", "wt-wt"] if primary_region == "id-id" else ["wt-wt"]


def _ddgs_text_search(
    ddgs_client: DDGS | None,
    queries: str | Sequence[str],
    max_results: int,
    *,
    region: str = "wt-wt",
    timelimit: str | None = None,
    deadline: float | None = None,
) -> tuple[list[dict[str, Any]], str, str]:
    """
    Menjalankan `ddgs.text` dengan dukungan variasi query, deteksi wilayah (`id-id` ->
    fallback `wt-wt`), serta instance `DDGS` segar per percobaan.

    Returns:
        (rows, used_query, used_region)
    """
    query_list = [queries] if isinstance(queries, str) else list(queries)
    regions = _region_candidates(region)

    # Prioritaskan backend non-DuckDuckGo terlebih dulu (cepat & bebas HandshakeFailure TLS ISP),
    # diikuti yahoo tunggal (profil TLS segar) dan auto sebagai cadangan umum.
    backend_steps: tuple[str | None, ...] = (
        (_TEXT_PRIMARY_BACKENDS, "yahoo", None) if ddgs_client is None else (None, _TEXT_PRIMARY_BACKENDS)
    )

    for backend in backend_steps:
        for reg in regions:
            for q in query_list:
                if deadline is not None and time.monotonic() >= deadline:
                    return [], query_list[0], reg
                kwargs: dict[str, Any] = {"max_results": max_results}
                if reg:
                    kwargs["region"] = reg
                if timelimit is not None:
                    kwargs["timelimit"] = timelimit
                if backend is not None:
                    kwargs["backend"] = backend
                try:
                    client = _make_ddgs_client(ddgs_client)
                    rows = client.text(q, **kwargs)
                    if rows:
                        return list(rows), q, reg
                except (DDGSException, TimeoutException, Exception) as exc:
                    logger.debug(
                        "[WEB SEARCH] ddgs.text gagal (q=%r, region=%s, backend=%s): %s",
                        q,
                        reg,
                        backend or "auto",
                        exc,
                    )

    return [], query_list[0], regions[-1]


def _ddgs_news_search(
    ddgs_client: DDGS | None,
    queries: str | Sequence[str],
    max_results: int,
    *,
    region: str = "wt-wt",
    timelimits: Sequence[str | None] | None = None,
    deadline: float | None = None,
) -> tuple[list[dict[str, Any]], str, str, str]:
    """
    Menjalankan `ddgs.news` (maks 8 hasil) dengan filter rentang waktu terbaru bertahap
    (`d`/`w` -> `m` -> `None`) dan wilayah (`id-id` -> `wt-wt`). Jika seluruh upaya
    berita kosong/gagal, otomatis fallback ke `ddgs.text`.

    Returns:
        (rows, engine_label, used_query, used_region)
    """
    query_list = [queries] if isinstance(queries, str) else list(queries)
    regions = _region_candidates(region)
    tl_sequence = list(timelimits) if timelimits is not None else ["w", "m", None]

    backend_steps: tuple[str | None, ...] = (
        (_NEWS_PRIMARY_BACKENDS, None) if ddgs_client is None else (None, _NEWS_PRIMARY_BACKENDS)
    )

    for backend in backend_steps:
        for tl in tl_sequence:
            for reg in regions:
                for q in query_list:
                    if deadline is not None and time.monotonic() >= deadline:
                        break
                    kwargs: dict[str, Any] = {"max_results": max_results}
                    if reg:
                        kwargs["region"] = reg
                    if tl is not None:
                        kwargs["timelimit"] = tl
                    if backend is not None:
                        kwargs["backend"] = backend
                    try:
                        client = _make_ddgs_client(ddgs_client)
                        rows = client.news(q, **kwargs)
                        if rows:
                            tl_note = f", timelimit={tl}" if tl else ""
                            return list(rows), f"ddgs.news (region={reg}{tl_note})", q, reg
                    except (DDGSException, TimeoutException, Exception) as exc:
                        logger.debug(
                            "[WEB SEARCH] ddgs.news gagal (q=%r, region=%s, timelimit=%s, backend=%s): %s",
                            q,
                            reg,
                            tl,
                            backend or "auto",
                            exc,
                        )

    # Fallback otomatis dari mode news ke ddgs.text bila berita kosong
    text_rows, used_q, used_reg = _ddgs_text_search(
        ddgs_client,
        query_list,
        max_results=max_results,
        region=region,
        timelimit="w" if "w" in tl_sequence else None,
        deadline=deadline,
    )
    if text_rows:
        return text_rows, f"ddgs.text (fallback news, region={used_reg})", used_q, used_reg
    return [], "ddgs.news", query_list[0], regions[-1]


def _search_via_ddgs(
    query_variants: Sequence[str],
    mode: str,
    *,
    region: str,
    timelimits: Sequence[str | None] | None = None,
) -> tuple[list[dict[str, Any]], str, str]:
    """Menjalankan pencarian DDGS sesuai mode dalam daemon thread berbatas waktu aman."""
    cfg = _MODE_CONFIG[mode]
    max_results = int(cfg["max_results"])
    kind = cfg["kind"]

    def _task() -> tuple[list[dict[str, Any]], str, str]:
        soft_deadline = time.monotonic() + (DDGS_TIMEOUT_SEC - 0.5)
        if kind == "news":
            rows, engine_lbl, used_q, _used_reg = _ddgs_news_search(
                None,
                query_variants,
                max_results=max_results,
                region=region,
                timelimits=timelimits,
                deadline=soft_deadline,
            )
            return rows, engine_lbl, used_q

        rows, used_q, used_reg = _ddgs_text_search(
            None,
            query_variants,
            max_results=max_results,
            region=region,
            deadline=soft_deadline,
        )
        return rows, f"ddgs.text (region={used_reg})", used_q

    return _run_in_daemon_thread(_task, timeout_sec=DDGS_TIMEOUT_SEC)


def _format_ddgs_results(
    rows: list[dict[str, Any]],
    *,
    original_query: str,
    effective_query: str,
    mode: str,
    engine_label: str,
) -> str:
    """Memformat daftar hasil DDGS menjadi teks terstruktur (judul, cuplikan, sumber/URL)."""
    query_info = (
        f'"{original_query}" (query efektif: "{effective_query}")'
        if effective_query != original_query
        else f'"{original_query}"'
    )
    lines = [
        f"Hasil Pencarian Web | Query: {query_info} | Mode: {mode} | Mesin: {engine_label} | Jumlah: {len(rows)}",
        "",
    ]

    for idx, item in enumerate(rows, 1):
        title = _sanitize_untrusted_text(item.get("title") or "(Tanpa Judul)")
        url = _sanitize_untrusted_text(item.get("href") or item.get("url") or "-")
        snippet = _sanitize_untrusted_text(item.get("body") or item.get("snippet") or "-")
        if len(snippet) > 450:
            snippet = snippet[:447].rstrip() + "..."

        meta_parts: list[str] = []
        source_name = _sanitize_untrusted_text(item.get("source") or "")
        date_str = _sanitize_untrusted_text(item.get("date") or "")
        if source_name:
            meta_parts.append(f"Media: {source_name}")
        if date_str:
            meta_parts.append(f"Tanggal: {date_str}")

        lines.append(f"{idx}. {title}")
        if meta_parts:
            lines.append(f"   Info    : {' | '.join(meta_parts)}")
        lines.append(f"   Sumber  : {url}")
        lines.append(f"   Cuplikan: {snippet}")
        lines.append("")

    return "\n".join(lines).strip()


# ---------------------------------------------------------------------------
# Engine 2: Fallback Google Search Grounding (google-genai + Circuit Breaker)
# ---------------------------------------------------------------------------
def _extract_grounding_sources(response: Any) -> list[tuple[str, str]]:
    """Mengambil pasangan (judul, URL) dari grounding_metadata jika tersedia."""
    sources: list[tuple[str, str]] = []
    seen_urls: set[str] = set()

    candidates = getattr(response, "candidates", None) or []
    for cand in candidates:
        metadata = getattr(cand, "grounding_metadata", None)
        chunks = getattr(metadata, "grounding_chunks", None) or []
        for chunk in chunks:
            web = getattr(chunk, "web", None)
            if not web:
                continue
            uri = _sanitize_untrusted_text(getattr(web, "uri", "") or "")
            title = _sanitize_untrusted_text(getattr(web, "title", "") or uri or "Sumber Web")
            if uri and uri not in seen_urls:
                seen_urls.add(uri)
                sources.append((title, uri))
    return sources


def _search_via_gemini_grounding(query: str, original_query: str, mode: str) -> str:
    """
    Fallback menggunakan Google Search Grounding (`google-genai`) apabila DDGS
    gagal/kosong dan `GEMINI_API_KEY` tersedia. Dilindungi circuit breaker 15 menit.
    """
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return ""

    cooldown_left = _get_circuit_breaker_remaining_sec()
    if cooldown_left > 0:
        logger.warning(
            "[WEB SEARCH] Circuit breaker Gemini Google Search aktif (sisa %.0f detik).",
            cooldown_left,
        )
        return (
            f"[INFO] Pencarian DDGS tidak menemukan hasil dan fallback Google Search "
            f"sedang dalam jeda proteksi kuota (sisa ~{int(cooldown_left)} detik)."
        )

    client = genai.Client(api_key=api_key)
    prompt = (
        f"Cari informasi web terkini dan faktual untuk query berikut (mode: {mode}): {query}\n"
        "Berikan ringkasan poin-poin penting beserta fakta konkret (tanggal, angka, harga, atau status bila ada)."
    )

    last_err = ""
    for model_name in GEMINI_GROUNDING_MODELS:
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config={"tools": [{"google_search": {}}]},
            )
            answer_text = _sanitize_untrusted_text(getattr(response, "text", "") or "")
            sources = _extract_grounding_sources(response)
            if not answer_text and not sources:
                continue

            lines = [
                f'Hasil Pencarian Web | Query: "{original_query}" | Mode: {mode} | Mesin: Gemini Google Search Grounding ({model_name})',
                "",
                answer_text or "(Ringkasan teks kosong; lihat daftar sumber di bawah.)",
            ]
            if sources:
                lines.append("")
                lines.append("Sumber Referensi:")
                for idx, (title, url) in enumerate(sources[:10], 1):
                    lines.append(f"{idx}. {title} — {url}")
            return "\n".join(lines).strip()
        except Exception as exc:
            last_err = f"{exc.__class__.__name__}: {exc}"
            if _is_rate_limit_error(exc):
                _trip_gemini_circuit_breaker()
                logger.warning(
                    "[WEB SEARCH] Gemini Google Search terkena 429/RESOURCE_EXHAUSTED; "
                    "circuit breaker dibuka 15 menit (%s).",
                    last_err,
                )
                return (
                    "[BATAS KUOTA] Pencarian DDGS tidak menghasilkan temuan dan fallback "
                    "Google Search terkena batas kuota (429/RESOURCE_EXHAUSTED). "
                    "Circuit breaker aktif selama 15 menit."
                )
            logger.warning("[WEB SEARCH] Gemini grounding (%s) gagal: %s", model_name, last_err)

    if last_err:
        logger.warning("[WEB SEARCH] Semua model fallback Gemini grounding gagal: %s", last_err)
    return ""


# ---------------------------------------------------------------------------
# Fungsi Tool Utama untuk LlmAgent
# ---------------------------------------------------------------------------
def cari_web(query: str, mode: str = "search") -> str:
    """
    Khusus untuk pencarian web instan dan fakta terkini (0 kredit DDGS + fallback
    Google Search Grounding) TANPA membuka browser Chrome dan TANPA menulis kode simulasi.

    WAJIB panggil tool ini secara nyata untuk menjawab pertanyaan seputar:
    - cuaca hari ini (prakiraan cuaca kota / data BMKG),
    - berita terkini & peristiwa terbaru,
    - harga barang / kisaran harga pasar,
    - fakta terbaru, dokumentasi teknis, riset cepat, atau perbandingan produk.

    DILARANG menulis skrip Python simulasi/dummy atau mengarang jawaban; gunakan hasil
    nyata dari tool ini lalu sampaikan ringkas ke pengguna. JANGAN buka
    `jalankan_tugas_browser` untuk tugas pencarian informasi ini.

    Args:
        query: Kata kunci pencarian web yang jelas dan spesifik.
        mode: Mode pencarian yang didukung (otomatis fallback ke `"search"` jika nilai lain):
              - `"search"`: pencarian web umum / cuaca / fakta terbaru (maks 6 hasil).
              - `"news"`: artikel berita terkini dengan filter waktu terbaru (`ddgs.news`,
                maks 8 hasil; otomatis fallback ke `ddgs.text` bila kosong).
              - `"research"`: riset/dokumentasi lebih luas (maks 10 hasil).
              - `"price"`: cek harga pasar (menambahkan konteks `'harga'`/`'price'` hanya
                jika belum ada kata kunci harga, maks 6 hasil).
    """
    clean_query = (query or "").strip()
    if not clean_query:
        return _wrap_untrusted_web_data(
            "[ERROR] Kata kunci pencarian web kosong. Masukkan query yang spesifik."
        )

    norm_mode = _normalize_mode(mode)
    primary_region = _detect_region(clean_query)
    effective_query = _build_effective_query(clean_query, norm_mode)
    query_variants = _build_query_variants(clean_query, effective_query, norm_mode)
    timelimits = _build_news_timelimits(clean_query) if norm_mode == "news" else None

    ddgs_error_note = ""
    rows: list[dict[str, Any]] = []
    engine_label = "ddgs"
    used_query = effective_query

    try:
        rows, engine_label, used_query = _search_via_ddgs(
            query_variants,
            norm_mode,
            region=primary_region,
            timelimits=timelimits,
        )
    except Exception as exc:
        ddgs_error_note = f"{exc.__class__.__name__}: {exc}"
        logger.warning("[WEB SEARCH] Pencarian DDGS gagal/timeout: %s", ddgs_error_note)

    if rows:
        formatted = _format_ddgs_results(
            rows,
            original_query=clean_query,
            effective_query=used_query,
            mode=norm_mode,
            engine_label=engine_label,
        )
        return _wrap_untrusted_web_data(formatted)

    # Fallback ke Gemini Google Search Grounding jika DDGS kosong/gagal & API key ada
    grounding_result = _search_via_gemini_grounding(effective_query, clean_query, norm_mode)
    if grounding_result:
        return _wrap_untrusted_web_data(grounding_result)

    err_suffix = f" Detail DDGS: {ddgs_error_note}" if ddgs_error_note else ""
    return _wrap_untrusted_web_data(
        f'Tidak ditemukan hasil pencarian web untuk "{clean_query}" (mode: {norm_mode}).{err_suffix}'
    )
