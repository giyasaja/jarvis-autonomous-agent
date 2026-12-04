"""
safety_guard.py — Perisai Anti-Bocor Output & Rem Anti-Loop Tool
=================================================================
Menyediakan dua lapis perlindungan runtime untuk J.A.R.V.I.S.:
  1. `sanitize_output(text)`: menyensor rahasia `.env` aktif, pola token/API key
     umum, tag internal `<<<UNTRUSTED_DATA>>>`, serta mendeteksi placeholder
     halusinasi sebelum balasan akhir dikirim ke Telegram.
  2. `ToolLoopGuard` & `wrap_tools_with_loop_guard`: menghentikan model lokal/cloud
     yang memanggil tool + argumen identik berulang kali atau melewati batas aman
     dalam satu sesi eksekusi tugas.
"""

from __future__ import annotations

import functools
import inspect
import json
import os
import re
import threading
from typing import Any

LOOP_GUARD_WARNING = (
    "[LOOP_GUARD] Pemanggilan tool dihentikan karena berulang. "
    "Berhenti memanggil tool dan langsung jawab pengguna berdasarkan data yang sudah ada."
)

_ENV_SECRET_KEY_MARKERS: tuple[str, ...] = (
    "KEY",
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASS",
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"AIza[0-9A-Za-z\-_]{30,}"),
    re.compile(r"sk-[A-Za-z0-9\-_]{20,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b"),
)

_UNTRUSTED_TAG_RE = re.compile(r"<<<\s*(?:END_)?UNTRUSTED_DATA[^>]*>>>", re.IGNORECASE)

_MARKDOWN_LINK_RE = re.compile(r"\[[^\]\n]+\]\([^\)\n]+\)")

_HALLUCINATION_PLACEHOLDER_RE = re.compile(
    r"(?:"
    r"\[\s*(?:[A-Za-z]{1,2}|\?{1,3})\s*%+\s*\]"
    r"|\[\s*(?:[A-Za-z]{1,2}|\?{1,3})\s*°\s*[CF]\s*\]"
    r"|\[\s*(?:[A-Za-z]{1,2}|\?{1,3})(?:\s*/\s*(?:[A-Za-z]{1,2}|\?{1,3}))?\s*(?:KB|MB|GB|TB|MHz|GHz)\s*\]"
    r"|\[\s*(?:Nama\s+(?:Aplikasi|Proses|Program|File)|App\s*Name|Process\s*Name|Placeholder|Nilai\s+\w+|Angka\s+\w+)(?:\s+\d+)?\s*\]"
    r")(?!\s*\()",
    re.IGNORECASE,
)

_PLACEHOLDER_NOTE = (
    "\n\n⚠️ Catatan: Sebagian angka atau placeholder pada balasan di atas "
    "tidak valid/belum terverifikasi dari data real-time."
)


def _collect_env_secrets() -> list[str]:
    """Mengambil nilai variabel lingkungan sensitif dengan panjang >= 8 karakter."""
    secrets: set[str] = set()
    for key, val in os.environ.items():
        if not val or val == "[REDACTED_SECRET]":
            continue
        upper_key = key.upper()
        if any(marker in upper_key for marker in _ENV_SECRET_KEY_MARKERS):
            if len(val.strip()) >= 8:
                secrets.add(val)
    return sorted(secrets, key=len, reverse=True)


def sanitize_output(text: str) -> str:
    """
    Membersihkan balasan akhir sebelum dikirim ke Telegram:
      - Menutup nilai rahasia aktif dari `os.environ`
      - Menutup pola API key / token umum via regex
      - Menghapus tag internal `<<<UNTRUSTED_DATA>>>` / `<<<END_UNTRUSTED_DATA>>>`
      - Menambahkan catatan peringatan jika terdeteksi placeholder halusinasi
    """
    if text is None:
        return ""

    result = str(text)

    for secret_val in _collect_env_secrets():
        if secret_val in result:
            result = result.replace(secret_val, "[REDACTED_SECRET]")

    for pattern in _SECRET_PATTERNS:
        result = pattern.sub("[REDACTED_SECRET]", result)

    result = _UNTRUSTED_TAG_RE.sub("", result)
    result = re.sub(r"\n{3,}", "\n\n", result).strip()

    check_text = _MARKDOWN_LINK_RE.sub("", result)
    if _HALLUCINATION_PLACEHOLDER_RE.search(check_text) and _PLACEHOLDER_NOTE.strip() not in result:
        result = f"{result}{_PLACEHOLDER_NOTE}"

    return result


class ToolLoopGuard:
    """Pelacak pemanggilan tool thread-safe per 1 sesi eksekusi untuk mencegah infinite loop."""

    def __init__(self, max_same_call: int = 3, max_total_calls: int = 8) -> None:
        self._lock = threading.Lock()
        self._call_counts: dict[tuple[str, str], int] = {}
        self._total_calls: int = 0
        self.max_same_call = max_same_call
        self.max_total_calls = max_total_calls

    def check_and_record(self, tool_name: str, args_sig: str) -> str | None:
        """
        Mencatat pemanggilan tool dan mengembalikan pesan peringatan loop jika
        kombinasi `(tool_name, args_sig)` dipanggil >= `max_same_call` kali atau
        total pemanggilan melebihi `max_total_calls`.
        """
        key = (str(tool_name), str(args_sig))
        with self._lock:
            self._total_calls += 1
            count = self._call_counts.get(key, 0) + 1
            self._call_counts[key] = count
            if count >= self.max_same_call or self._total_calls > self.max_total_calls:
                return LOOP_GUARD_WARNING
        return None


def _build_args_signature(sig: inspect.Signature | None, args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
    """Menyusun tanda tangan argumen kanonis agar urutan kwargs/default tidak memicu false miss."""
    if sig is not None:
        try:
            bound = sig.bind_partial(*args, **kwargs)
            bound.apply_defaults()
            payload: dict[str, Any] = dict(bound.arguments)
            return json.dumps(payload, sort_keys=True, ensure_ascii=False, default=repr)
        except Exception:
            pass
    return json.dumps({"args": args, "kwargs": kwargs}, sort_keys=True, ensure_ascii=False, default=repr)


def wrap_tools_with_loop_guard(tools: list, guard: ToolLoopGuard) -> list:
    """
    Membungkus fungsi tool sync maupun async dengan `ToolLoopGuard` sambil menjaga
    `__name__`, `__doc__`, dan `inspect.signature` asli untuk skema Google ADK / LiteLLM.
    """
    wrapped_tools: list[Any] = []

    for tool in tools:
        if not callable(tool):
            wrapped_tools.append(tool)
            continue

        tool_name = getattr(tool, "__name__", "") or getattr(tool, "name", "") or repr(tool)
        try:
            orig_sig: inspect.Signature | None = inspect.signature(tool)
        except (TypeError, ValueError):
            orig_sig = None

        if inspect.iscoroutinefunction(tool):

            @functools.wraps(tool)
            async def _async_wrapped(
                *args: Any,
                _fn: Any = tool,
                _name: str = tool_name,
                _sig: inspect.Signature | None = orig_sig,
                **kwargs: Any,
            ) -> Any:
                args_sig = _build_args_signature(_sig, args, kwargs)
                warning = guard.check_and_record(_name, args_sig)
                if warning is not None:
                    return warning
                return await _fn(*args, **kwargs)

            if orig_sig is not None:
                _async_wrapped.__signature__ = orig_sig
            wrapped_tools.append(_async_wrapped)
        else:

            @functools.wraps(tool)
            def _sync_wrapped(
                *args: Any,
                _fn: Any = tool,
                _name: str = tool_name,
                _sig: inspect.Signature | None = orig_sig,
                **kwargs: Any,
            ) -> Any:
                args_sig = _build_args_signature(_sig, args, kwargs)
                warning = guard.check_and_record(_name, args_sig)
                if warning is not None:
                    return warning
                return _fn(*args, **kwargs)

            if orig_sig is not None:
                _sync_wrapped.__signature__ = orig_sig
            wrapped_tools.append(_sync_wrapped)

    return wrapped_tools
