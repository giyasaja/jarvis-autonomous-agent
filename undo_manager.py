"""
undo_manager.py — Manajemen Riwayat Undo Thread-Safe (LIFO, Maks. 10 Aksi)
==========================================================================
Menyimpan callback pemulihan untuk perubahan sistem non-destruktif yang bisa
dibatalkan (volume, mute, kecerahan layar, dan tema Windows).
"""

from __future__ import annotations

import threading
from collections import deque
from typing import Callable

MAX_UNDO_HISTORY = 10

_undo_lock = threading.Lock()
_undo_stack: deque[tuple[str, Callable[[], str]]] = deque(maxlen=MAX_UNDO_HISTORY)


def push_undo(label: str, undo_fn: Callable[[], str]) -> None:
    """Mendaftarkan aksi beserta fungsi pemulihannya ke puncak stack undo."""
    if not callable(undo_fn):
        raise TypeError("undo_fn harus berupa callable.")
    clean_label = (label or "Aksi terakhir").strip()
    with _undo_lock:
        _undo_stack.append((clean_label, undo_fn))


def pop_and_run_undo() -> str:
    """Mengambil aksi paling baru dari stack, menjalankannya, dan mengembalikan laporan hasil."""
    with _undo_lock:
        if not _undo_stack:
            return "[UNDO] Belum ada aksi yang dapat dibatalkan."
        label, undo_fn = _undo_stack.pop()

    try:
        detail = str(undo_fn() or "").strip()
    except Exception as exc:  # noqa: BLE001
        return f"[UNDO GAGAL] Tidak dapat membatalkan '{label}': {exc.__class__.__name__}: {exc}"

    if detail:
        return f"[UNDO] Berhasil membatalkan '{label}'. {detail}"
    return f"[UNDO] Berhasil membatalkan '{label}'."


def list_undo_history() -> list[str]:
    """Mengembalikan daftar label riwayat undo dari yang paling baru hingga terlama."""
    with _undo_lock:
        return [label for label, _ in reversed(_undo_stack)]
