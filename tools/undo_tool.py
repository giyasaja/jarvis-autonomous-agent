"""
undo_tool.py — Plugin Drop-in: Pembatalan Aksi Sistem Terakhir (Undo)
=====================================================================
Dimuat otomatis oleh `tool_loader.py` melalui ekspor `TOOLS = [batalkan_aksi_terakhir]`.
"""

from __future__ import annotations

from undo_manager import pop_and_run_undo


def batalkan_aksi_terakhir() -> str:
    """
    Batalkan perubahan sistem terakhir yang dapat di-undo (volume, mute, kecerahan layar, atau tema gelap/terang).
    WAJIB panggil tool ini saat pengguna meminta undo, membatalkan perubahan terakhir, atau mengembalikan volume/kecerahan/tema seperti sebelumnya.
    """
    print("[UNDO TOOL] Dipanggil -> batalkan_aksi_terakhir()", flush=True)
    return pop_and_run_undo()


TOOLS = [batalkan_aksi_terakhir]
