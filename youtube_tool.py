"""
youtube_tool.py — Jalur Cepat YouTube Tanpa Error Playwright
============================================================
Menyediakan dua tool cepat dan ringan untuk J.A.R.V.I.S.:
  1. `putar_youtube(query)`  : Mencari video pertama (non-Shorts) di YouTube via
     HTTP request dan langsung membukanya menggunakan Google Chrome (`chrome.exe`,
     atau browser default Windows sebagai fallback jika Chrome tidak ditemukan).
  2. `rangkum_youtube(url)`  : Mengekstrak Video ID dari URL YouTube, mengambil
     transkrip (id/en, manual maupun auto-generated) dengan `youtube-transcript-api`
     (kompatibel v0.6.x dan v1.x), memotong hingga 15.000 karakter, dan membungkusnya
     dengan penanda `<<<UNTRUSTED_DATA>>>` agar aman dari prompt injection.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import webbrowser
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, urlparse

import requests
from dotenv import load_dotenv
from youtube_transcript_api import YouTubeTranscriptApi
from youtube_transcript_api._errors import (
    NoTranscriptFound,
    TranscriptsDisabled,
    VideoUnavailable,
)

load_dotenv(Path(__file__).resolve().parent / ".env")

YOUTUBE_SEARCH_URL_TEMPLATE = (
    "https://www.youtube.com/results?search_query={query}&sp=EgIQAQ%3D%3D"
)
YOUTUBE_WATCH_URL_TEMPLATE = "https://www.youtube.com/watch?v={video_id}"
REQUEST_TIMEOUT_SEC = 10
MAX_TRANSCRIPT_CHARS = 15000

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "id-ID,id;q=0.9,en-US;q=0.8,en;q=0.7",
}

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_SHORTS_PATH_RE = re.compile(r"(?:\\?/)shorts(?:\\?/)([A-Za-z0-9_-]{11})")
_HTML_VIDEO_ID_PATTERNS = (
    re.compile(r'"videoId"\s*:\s*"([A-Za-z0-9_-]{11})"'),
    re.compile(r'\\"videoId\\"\s*:\s*\\"([A-Za-z0-9_-]{11})\\"'),
)


def extract_video_id_from_url(url: str) -> str | None:
    """
    Mengekstrak Video ID YouTube 11-karakter dari berbagai format URL:
    `watch?v=`, `youtu.be/`, `shorts/`, `embed/`, `live/`, `v/`.
    """
    raw = (url or "").strip()
    if not raw:
        return None

    if _VIDEO_ID_RE.match(raw):
        return raw

    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", raw):
        raw = f"https://{raw}"

    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if not host:
        return None

    if host == "youtu.be" or host.endswith(".youtu.be"):
        segment = parsed.path.strip("/").split("/")[0]
        return segment if _VIDEO_ID_RE.match(segment) else None

    is_youtube_host = (
        host == "youtube.com"
        or host.endswith(".youtube.com")
        or host == "youtube-nocookie.com"
        or host.endswith(".youtube-nocookie.com")
    )
    if not is_youtube_host:
        return None

    query_v = parse_qs(parsed.query).get("v", [])
    if query_v and _VIDEO_ID_RE.match(query_v[0]):
        return query_v[0]

    path_parts = [p for p in parsed.path.split("/") if p]
    if len(path_parts) >= 2 and path_parts[0].lower() in {"shorts", "embed", "live", "v"}:
        candidate = path_parts[1]
        if _VIDEO_ID_RE.match(candidate):
            return candidate

    return None


def _extract_first_non_short_video_id(html: str) -> str | None:
    """Mengambil videoId 11-karakter pertama dari HTML hasil pencarian yang bukan YouTube Shorts."""
    if not html:
        return None

    shorts_ids = set(_SHORTS_PATH_RE.findall(html))
    for pattern in _HTML_VIDEO_ID_PATTERNS:
        for match in pattern.finditer(html):
            vid = match.group(1)
            if vid not in shorts_ids:
                return vid
    return None


def resolve_youtube_search_url(query: str) -> tuple[str, str | None, bool]:
    """
    Mengambil halaman pencarian YouTube terfilter (Video only) dan mengekstrak
    URL video pertama yang bukan Shorts.

    Returns:
        tuple[str, str | None, bool]: (target_url, video_id_atau_None, is_fallback_search)
    """
    clean_query = (query or "").strip()
    search_url = YOUTUBE_SEARCH_URL_TEMPLATE.format(query=quote_plus(clean_query))

    try:
        resp = requests.get(
            search_url,
            headers=DEFAULT_HEADERS,
            timeout=REQUEST_TIMEOUT_SEC,
        )
        if resp.status_code == 200:
            video_id = _extract_first_non_short_video_id(resp.text)
            if video_id:
                watch_url = YOUTUBE_WATCH_URL_TEMPLATE.format(video_id=video_id)
                return watch_url, video_id, False
    except requests.RequestException:
        pass

    return search_url, None, True



def _find_chrome_executable() -> str | None:
    """
    Mencari executable Google Chrome (`chrome.exe`) secara berurutan di:
      1. `os.getenv("CHROME_PATH")`
      2. `C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe`
      3. `C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe`
      4. `%LOCALAPPDATA%\\Google\\Chrome\\Application\\chrome.exe`
      5. `shutil.which("chrome")`
    """
    env_chrome = (os.getenv("CHROME_PATH") or "").strip().strip('"').strip("'")
    if env_chrome:
        env_path = Path(env_chrome).expanduser()
        if env_path.is_file():
            return str(env_path)

    candidate_paths: list[Path] = [
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    ]
    local_app_data = (os.getenv("LOCALAPPDATA") or "").strip()
    if local_app_data:
        candidate_paths.append(
            Path(local_app_data) / "Google" / "Chrome" / "Application" / "chrome.exe"
        )

    for cand in candidate_paths:
        if cand.is_file():
            return str(cand)

    return shutil.which("chrome")


def _open_url_in_chrome_or_default(url: str) -> str:
    """
    Membuka URL langsung menggunakan Google Chrome (`chrome.exe`) tanpa Playwright.
    Jika `CHROME_PROFILE_DIR` disetel di `.env`, menyertakan `--profile-directory=...`.
    Fallback ke `cmd /c start` hanya jika `chrome.exe` tidak ditemukan.
    """
    chrome_path = _find_chrome_executable()
    if chrome_path:
        profile_dir = (os.getenv("CHROME_PROFILE_DIR") or "").strip().strip('"').strip("'")
        cmd = [chrome_path, "--autoplay-policy=no-user-gesture-required"]
        if profile_dir:
            cmd.append(f"--profile-directory={profile_dir}")
        cmd.append(url)
        subprocess.Popen(cmd, shell=False)
        return "Google Chrome"

    if os.name == "nt":
        # Escaping '&' dengan '^&' mencegah cmd.exe memutus query string setelah '&'
        cmd_safe_url = url.replace("&", "^&")
        subprocess.Popen(["cmd", "/c", "start", "", cmd_safe_url], shell=False)
        return "browser default Windows"

    webbrowser.open(url)
    return "browser default"


def putar_youtube(query: str) -> str:
    """
    Khusus untuk mencari dan memutar video atau musik di YouTube secara langsung
    menggunakan Google Chrome (jalur cepat tanpa Playwright).

    Gunakan tool ini setiap kali pengguna meminta memutar, menyetel, atau membuka
    lagu, musik, podcast, atau video di YouTube berdasarkan judul atau kata kunci.
    Jangan gunakan browser agent (`jalankan_tugas_browser`) untuk memutar YouTube.
    """
    clean_query = (query or "").strip()
    if not clean_query:
        return "[ERROR] Kata kunci pencarian YouTube kosong."

    target_url, video_id, is_fallback = resolve_youtube_search_url(clean_query)

    try:
        browser_label = _open_url_in_chrome_or_default(target_url)
    except Exception as exc:
        return (
            f"[ERROR] Gagal membuka {target_url} untuk query '{clean_query}': {exc}"
        )

    if is_fallback or not video_id:
        return (
            f"[YOUTUBE DIBUKA - FALLBACK PENCARIAN via {browser_label}] "
            f"Query: \"{clean_query}\" | URL: {target_url}"
        )

    return (
        f"[YOUTUBE DIPUTAR via {browser_label}] "
        f"Query: \"{clean_query}\" | URL: {target_url}"
    )


def _list_transcripts_compat(video_id: str):
    """
    Mengambil objek TranscriptList secara kompatibel untuk `youtube-transcript-api`
    versi 0.6.x (static `list_transcripts`) maupun versi 1.x (instance `.list()`).
    """
    if hasattr(YouTubeTranscriptApi, "list_transcripts"):
        return YouTubeTranscriptApi.list_transcripts(video_id)
    api = YouTubeTranscriptApi()
    return api.list(video_id)


def _select_transcript(transcript_list, preferred_languages: tuple[str, ...] = ("id", "en")):
    """
    Memilih transkrip sesuai prioritas bahasa `['id', 'en']`, mendukung transkrip
    manual maupun auto-generated, serta fallback ke varian bahasa terdekat atau
    transkrip pertama yang tersedia.
    """
    try:
        return transcript_list.find_transcript(list(preferred_languages))
    except NoTranscriptFound:
        pass

    available = list(transcript_list)
    if not available:
        raise NoTranscriptFound(
            getattr(transcript_list, "video_id", ""),
            list(preferred_languages),
            transcript_list,
        )

    for prefix in preferred_languages:
        for tr in available:
            lang_code = (getattr(tr, "language_code", "") or "").lower()
            if lang_code == prefix or lang_code.startswith(f"{prefix}-"):
                return tr

    manual = [tr for tr in available if not getattr(tr, "is_generated", True)]
    return manual[0] if manual else available[0]


def _normalize_transcript_text(raw_fetched) -> str:
    """Mengubah hasil fetch transkrip (v0.6 list[dict] atau v1.x FetchedTranscript) menjadi teks."""
    if hasattr(raw_fetched, "to_raw_data"):
        entries = raw_fetched.to_raw_data()
    else:
        entries = raw_fetched

    parts: list[str] = []
    for item in entries:
        if isinstance(item, dict):
            text = str(item.get("text", "")).strip()
        else:
            text = str(getattr(item, "text", "")).strip()
        if text:
            parts.append(re.sub(r"\s+", " ", text))

    return " ".join(parts).strip()


def rangkum_youtube(url: str) -> str:
    """
    Khusus untuk mengambil dan membaca transkrip video dari link/URL YouTube
    (`watch?v=`, `youtu.be/`, `shorts/`, `embed/`) agar isinya dapat dirangkum.

    Gunakan tool ini setiap kali pengguna memberikan tautan video YouTube dan meminta
    ringkasan, poin penting, terjemahan, atau penjelasan isi videonya.
    """
    video_id = extract_video_id_from_url(url)
    if not video_id:
        return (
            "[ERROR] URL YouTube tidak valid atau Video ID 11-karakter tidak ditemukan. "
            f"Input: {url}"
        )

    try:
        transcript_list = _list_transcripts_compat(video_id)
        transcript_obj = _select_transcript(transcript_list, preferred_languages=("id", "en"))
        fetched = transcript_obj.fetch()
        transcript_text = _normalize_transcript_text(fetched)
    except TranscriptsDisabled:
        return f"[TRANSSKRIP NONAKTIF] Video {video_id} menonaktifkan fitur subtitle/transkrip."
    except NoTranscriptFound:
        return f"[TRANSSKRIP TIDAK DITEMUKAN] Video {video_id} tidak memiliki subtitle/transkrip yang tersedia."
    except VideoUnavailable:
        return f"[VIDEO TIDAK TERSEDIA] Video YouTube {video_id} tidak ditemukan atau bersifat privat."
    except Exception as exc:
        return f"[ERROR TRANSKRIP YOUTUBE] Gagal mengambil transkrip untuk {video_id}: {exc}"

    if not transcript_text:
        return f"[TRANSSKRIP KOSONG] Transkrip video {video_id} tidak berisi teks."

    truncated = False
    if len(transcript_text) > MAX_TRANSCRIPT_CHARS:
        transcript_text = transcript_text[:MAX_TRANSCRIPT_CHARS].rstrip()
        truncated = True

    lang_code = getattr(transcript_obj, "language_code", "unknown")
    is_generated = getattr(transcript_obj, "is_generated", False)
    kind = "auto-generated" if is_generated else "manual"
    trunc_note = " | Dipangkas: 15.000 karakter" if truncated else ""

    return (
        f"Video ID: {video_id} | Bahasa: {lang_code} ({kind}){trunc_note}\n"
        f'<<<UNTRUSTED_DATA source="youtube_transcript">>>\n'
        f"{transcript_text}\n"
        f"<<<END_UNTRUSTED_DATA>>>"
    )

