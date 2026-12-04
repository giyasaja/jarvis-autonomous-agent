"""
tool_loader.py — Auto Tool Loader (Drop-in Plugin Discovery untuk Google ADK)
=============================================================================
Memindai direktori `tools/` secara otomatis saat runtime dan memuat fungsi tool
baru yang diekspor melalui atribut modul `TOOLS` (list/tuple of callables) atau
`TOOL` (single callable) untuk didaftarkan ke `LlmAgent`.

File yang diawali garis bawah (`_`) dilewati (termasuk `_template.py` atau file
konfigurasi internal), dan setiap file dimuat secara terisolasi (fault-isolated)
sehingga modul yang rusak tidak menghentikan pemuatan modul tool lainnya.
"""

from __future__ import annotations

import importlib.util
import logging
import re
import sys
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

_VALID_TOOL_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")


def _extract_exported_callables(module: Any) -> list[Any] | None:
    """
    Mengambil daftar objek tool dari atribut modul `TOOLS` atau `TOOL`.
    Mengembalikan None jika modul tidak mengekspor keduanya (misalnya file helper).
    """
    has_tools = hasattr(module, "TOOLS")
    has_tool = hasattr(module, "TOOL")
    if not has_tools and not has_tool:
        return None

    exported: list[Any] = []
    if has_tools:
        raw_tools = getattr(module, "TOOLS")
        if not isinstance(raw_tools, (list, tuple)):
            raise TypeError(
                f"Atribut TOOLS harus berupa list/tuple of callables, bukan {type(raw_tools).__name__}."
            )
        exported.extend(raw_tools)

    if has_tool:
        exported.append(getattr(module, "TOOL"))

    return exported


def _validate_tool_callable(
    fn: Any,
    blocked_names: set[str],
    source_file: str,
) -> tuple[bool, str]:
    """Memvalidasi callable tool ADK (callable, nama valid, docstring wajib, unik)."""
    if not callable(fn):
        return False, f"Objek di {source_file} bukan callable ({type(fn).__name__})"

    name = getattr(fn, "__name__", None)
    if not isinstance(name, str) or "\n" in name or not _VALID_TOOL_NAME_RE.match(name):
        return False, f"Nama tool '{name}' di {source_file} tidak valid"

    doc = (getattr(fn, "__doc__", None) or "").strip()
    if not doc:
        return False, f"Tool '{name}' di {source_file} wajib memiliki docstring non-kosong"

    if name in blocked_names:
        return False, f"Nama tool '{name}' di {source_file} bentrok dengan tool inti atau plugin lain"

    return True, name


def discover_tools(
    tools_dir: Path,
    reserved_names: set[str] | None = None,
) -> list[Callable[..., Any]]:
    """
    Memindai file `*.py` di `tools_dir` dan mengembalikan daftar callable tool yang valid.

    Args:
        tools_dir: Direktori tempat file plugin tool diletakkan (otomatis dibuat jika belum ada).
        reserved_names: Kumpulan nama tool yang sudah dipakai (misalnya tool inti) agar
                        tidak terjadi bentrokan nama pada `LlmAgent`.

    Returns:
        Daftar callable tool plugin yang lolos validasi.
    """
    resolved_dir = Path(tools_dir)
    resolved_dir.mkdir(parents=True, exist_ok=True)

    blocked_names: set[str] = {n for n in (reserved_names or set()) if n}
    loaded_tools: list[Callable[..., Any]] = []

    candidate_files = sorted(
        (
            path
            for path in resolved_dir.glob("*.py")
            if path.is_file() and not path.name.startswith("_")
        ),
        key=lambda p: p.name.lower(),
    )

    for py_file in candidate_files:
        module_name = f"tools.{py_file.stem}"
        try:
            spec = importlib.util.spec_from_file_location(module_name, str(py_file))
            if spec is None or spec.loader is None:
                raise ImportError(f"Gagal membuat module spec untuk {py_file.name}")

            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            try:
                spec.loader.exec_module(module)
            except Exception:
                sys.modules.pop(module_name, None)
                raise

            exported = _extract_exported_callables(module)
            if exported is None:
                # File helper tanpa TOOLS/TOOL dilewati diam-diam
                continue

            for fn in exported:
                ok, info = _validate_tool_callable(fn, blocked_names, py_file.name)
                if not ok:
                    logger.warning("[TOOL LOADER] %s — dilewati.", info)
                    continue
                blocked_names.add(info)
                loaded_tools.append(fn)
        except Exception as exc:
            logger.warning(
                "[TOOL LOADER] Gagal memuat plugin '%s' (%s: %s) — file dilewati.",
                py_file.name,
                exc.__class__.__name__,
                exc,
            )

    logger.info(
        "[TOOL LOADER] %d tool aktif dimuat dari '%s'.",
        len(loaded_tools),
        resolved_dir,
    )
    return loaded_tools
