"""
_template.py — Panduan Drop-in Plugin Tool untuk J.A.R.V.I.S. (Google ADK)
==========================================================================
Cara menambahkan tool baru tanpa mengedit `task_executor.py`:
  1. Salin file ini ke file baru di folder `tools/` tanpa awalan `_`
     (contoh: `tools/konversi_kurs.py`).
  2. Tulis fungsi Python (sinkron `def` maupun `async def`) dengan:
     - Type hints lengkap pada parameter dan nilai kembali.
     - Docstring yang jelas agar `LlmAgent` tahu kapan harus memanggilnya.
  3. Ekspor fungsi melalui `TOOLS = [...]` (bisa lebih dari satu fungsi)
     atau `TOOL = nama_fungsi` (untuk satu fungsi tunggal).

Catatan: File yang diawali `_` (seperti `_template.py`) otomatis dilewati saat runtime.
"""


def contoh_format_catatan(judul: str, isi: str) -> str:
    """
    Memformat catatan singkat menjadi blok ringkasan terstruktur.

    Gunakan tool contoh ini hanya sebagai referensi struktur pembuatan
    plugin tool baru di direktori `tools/`.

    Args:
        judul: Judul catatan singkat.
        isi: Konten teks catatan yang ingin diformat.
    """
    return f"=== {judul.strip()} ===\n{isi.strip()}"


TOOLS = [contoh_format_catatan]
