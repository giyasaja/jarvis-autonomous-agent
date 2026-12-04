"""
system_monitor_tool.py — Plugin Drop-in: Monitor Kesehatan & Resource Windows 11
================================================================================
Dimuat otomatis oleh `tool_loader.py` melalui ekspor `TOOLS = [cek_status_sistem]`.

Mengumpulkan metrik real-time laptop Windows 11 tanpa subprocess eksternal:
  - GPU NVIDIA (nama, beban GPU/memori, VRAM terpakai/total, suhu °C) langsung via
    `ctypes` ke `nvml.dll` (zero subprocess, aman untuk mode hemat daya/Eco).
  - CPU, RAM, Disk C:\\, baterai, uptime, jumlah proses, serta Top 5 proses terberat
    (beserta status proses `ollama`) melalui `psutil`.
"""

from __future__ import annotations

import atexit
import ctypes
import logging
import os
import sys
import threading
import time
from typing import Any

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Konstanta NVML & Unit
# ---------------------------------------------------------------------------
_GIB = 1024 ** 3
_MIB = 1024 ** 2

_NVML_SUCCESS = 0
_NVML_TEMPERATURE_GPU = 0
_NVML_NAME_BUF_LEN = 96

_NVML_CANDIDATE_PATHS: tuple[str, ...] = (
    "nvml",
    r"C:\Windows\System32\nvml.dll",
    r"C:\Program Files\NVIDIA Corporation\NVSMI\nvml.dll",
)

_GPU_INACTIVE_MSG = "Tidak aktif / sedang dalam mode hemat daya"


class _NvmlUtilization(ctypes.Structure):
    _fields_ = [
        ("gpu", ctypes.c_uint),
        ("memory", ctypes.c_uint),
    ]


class _NvmlMemory(ctypes.Structure):
    _fields_ = [
        ("total", ctypes.c_uint64),
        ("free", ctypes.c_uint64),
        ("used", ctypes.c_uint64),
    ]


_nvml_lock = threading.Lock()
_nvml_lib: Any = None
_nvml_initialized: bool = False


def _configure_nvml_signatures(lib: Any) -> None:
    """Mendeklarasikan `argtypes` dan `restype` secara eksplisit untuk setiap fungsi NVML."""
    lib.nvmlInit_v2.argtypes = []
    lib.nvmlInit_v2.restype = ctypes.c_int

    if hasattr(lib, "nvmlShutdown"):
        lib.nvmlShutdown.argtypes = []
        lib.nvmlShutdown.restype = ctypes.c_int

    lib.nvmlDeviceGetHandleByIndex_v2.argtypes = [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)]
    lib.nvmlDeviceGetHandleByIndex_v2.restype = ctypes.c_int

    lib.nvmlDeviceGetName.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint]
    lib.nvmlDeviceGetName.restype = ctypes.c_int

    lib.nvmlDeviceGetUtilizationRates.argtypes = [ctypes.c_void_p, ctypes.POINTER(_NvmlUtilization)]
    lib.nvmlDeviceGetUtilizationRates.restype = ctypes.c_int

    lib.nvmlDeviceGetMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_NvmlMemory)]
    lib.nvmlDeviceGetMemoryInfo.restype = ctypes.c_int

    lib.nvmlDeviceGetTemperature.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_uint)]
    lib.nvmlDeviceGetTemperature.restype = ctypes.c_int


def _load_nvml_dll() -> Any:
    """Mencari dan memuat `nvml.dll` dari daftar lokasi standar Windows."""
    if sys.platform != "win32":
        return None
    for candidate in _NVML_CANDIDATE_PATHS:
        try:
            lib = ctypes.WinDLL(candidate)
            _configure_nvml_signatures(lib)
            return lib
        except (OSError, AttributeError):
            continue
    return None


def _shutdown_nvml_atexit() -> None:
    """Menutup sesi NVML secara bersih saat proses Python berakhir."""
    global _nvml_initialized
    with _nvml_lock:
        if _nvml_initialized and _nvml_lib is not None and hasattr(_nvml_lib, "nvmlShutdown"):
            try:
                _nvml_lib.nvmlShutdown()
            except Exception:  # noqa: BLE001
                pass
        _nvml_initialized = False


atexit.register(_shutdown_nvml_atexit)


def _read_nvidia_gpu_status() -> str:
    """
    Membaca metrik GPU NVIDIA indeks 0 via `nvml.dll` (zero subprocess).
    Mengembalikan string status ringkas; bila GPU sedang tidur/Eco atau gagal merespons
    sementara, tidak crash dan tetap mengizinkan percobaan ulang pada panggilan berikutnya.
    """
    global _nvml_lib, _nvml_initialized

    with _nvml_lock:
        if _nvml_lib is None:
            _nvml_lib = _load_nvml_dll()
            if _nvml_lib is None:
                return _GPU_INACTIVE_MSG

        if not _nvml_initialized:
            try:
                rc_init = _nvml_lib.nvmlInit_v2()
            except Exception as exc:  # noqa: BLE001
                logger.debug("[SYSTEM MONITOR] nvmlInit_v2 exception: %s", exc)
                return _GPU_INACTIVE_MSG
            if rc_init != _NVML_SUCCESS:
                logger.debug("[SYSTEM MONITOR] nvmlInit_v2 gagal (rc=%s)", rc_init)
                return _GPU_INACTIVE_MSG
            _nvml_initialized = True

        lib = _nvml_lib
        dev = ctypes.c_void_p()
        try:
            rc_handle = lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(dev))
        except Exception as exc:  # noqa: BLE001
            logger.debug("[SYSTEM MONITOR] nvmlDeviceGetHandleByIndex_v2 exception: %s", exc)
            _nvml_initialized = False
            return _GPU_INACTIVE_MSG

        if rc_handle != _NVML_SUCCESS or not dev.value:
            # GPU kemungkinan masuk mode Eco / dinonaktifkan sementara; izinkan re-init berikutnya
            _nvml_initialized = False
            return _GPU_INACTIVE_MSG

        name_buf = ctypes.create_string_buffer(_NVML_NAME_BUF_LEN)
        gpu_name = "NVIDIA GPU"
        try:
            if lib.nvmlDeviceGetName(dev, name_buf, _NVML_NAME_BUF_LEN) == _NVML_SUCCESS:
                decoded = name_buf.value.decode("utf-8", errors="replace").strip()
                if decoded:
                    gpu_name = decoded
        except Exception:  # noqa: BLE001
            pass

        util = _NvmlUtilization()
        has_util = False
        try:
            has_util = lib.nvmlDeviceGetUtilizationRates(dev, ctypes.byref(util)) == _NVML_SUCCESS
        except Exception:  # noqa: BLE001
            pass

        mem = _NvmlMemory()
        has_mem = False
        try:
            has_mem = lib.nvmlDeviceGetMemoryInfo(dev, ctypes.byref(mem)) == _NVML_SUCCESS
        except Exception:  # noqa: BLE001
            pass

        temp = ctypes.c_uint(0)
        has_temp = False
        try:
            has_temp = (
                lib.nvmlDeviceGetTemperature(dev, _NVML_TEMPERATURE_GPU, ctypes.byref(temp))
                == _NVML_SUCCESS
            )
        except Exception:  # noqa: BLE001
            pass

        if not (has_util or has_mem or has_temp):
            _nvml_initialized = False
            return _GPU_INACTIVE_MSG

        parts: list[str] = [gpu_name]
        if has_util:
            parts.append(f"Beban GPU {util.gpu}% (Memori {util.memory}%)")
        if has_mem and mem.total > 0:
            used_gb = mem.used / _GIB
            total_gb = mem.total / _GIB
            vram_pct = (mem.used / mem.total) * 100.0
            parts.append(f"VRAM {used_gb:.2f}/{total_gb:.2f} GB ({vram_pct:.1f}%)")
        if has_temp:
            parts.append(f"Suhu {temp.value}°C")

        return " | ".join(parts)


# ---------------------------------------------------------------------------
# Metrik Sistem via psutil
# ---------------------------------------------------------------------------
def _format_cpu_line() -> str:
    cpu_pct = psutil.cpu_percent(interval=0.3)
    phys = psutil.cpu_count(logical=False)
    logical = psutil.cpu_count(logical=True)
    core_str = f"{phys}C/{logical}T" if phys and logical else f"{logical or '?'} core"

    freq_str = ""
    try:
        freq = psutil.cpu_freq()
        if freq and freq.current:
            freq_str = f" | {freq.current / 1000:.2f} GHz"
    except Exception:  # noqa: BLE001
        pass

    return f"CPU     : {cpu_pct:.1f}% ({core_str}{freq_str})"


def _format_ram_line() -> str:
    vm = psutil.virtual_memory()
    used_gb = vm.used / _GIB
    total_gb = vm.total / _GIB
    return f"RAM     : {used_gb:.2f}/{total_gb:.2f} GB ({vm.percent:.1f}%)"


def _format_disk_line() -> str:
    target = "C:\\" if sys.platform == "win32" else os.path.abspath(os.sep)
    try:
        usage = psutil.disk_usage(target)
    except OSError:
        return f"Disk {target} : Tidak dapat dibaca"

    used_gb = usage.used / _GIB
    total_gb = usage.total / _GIB
    free_gb = usage.free / _GIB
    return f"Disk C:\\ : {used_gb:.1f}/{total_gb:.1f} GB terpakai | Sisa {free_gb:.1f} GB ({usage.percent:.1f}%)"


def _format_battery_line() -> str | None:
    try:
        batt = psutil.sensors_battery()
    except Exception:  # noqa: BLE001
        return None
    if batt is None:
        return None

    status = "Sedang diisi" if batt.power_plugged else "Baterai"
    time_note = ""
    secsleft = getattr(batt, "secsleft", None)
    if (
        not batt.power_plugged
        and isinstance(secsleft, (int, float))
        and secsleft > 0
        and secsleft != getattr(psutil, "POWER_TIME_UNKNOWN", -1)
        and secsleft != getattr(psutil, "POWER_TIME_UNLIMITED", -2)
    ):
        rem_h = int(secsleft) // 3600
        rem_m = (int(secsleft) % 3600) // 60
        time_note = f" | Sisa ~{rem_h} jam {rem_m} menit"

    return f"Baterai : {batt.percent:.0f}% ({status}{time_note})"


def _format_uptime_and_procs_line() -> str:
    uptime_sec = max(0, int(time.time() - psutil.boot_time()))
    hours = uptime_sec // 3600
    minutes = (uptime_sec % 3600) // 60
    total_procs = len(psutil.pids())
    return f"Uptime  : {hours} jam {minutes} menit | Proses aktif: {total_procs}"


def _collect_heavy_processes_lines() -> list[str]:
    procs: list[tuple[float, int, str]] = []
    ollama_count = 0
    ollama_ram_mb = 0.0

    for proc in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            info = proc.info
            pid = info.get("pid")
            name = (info.get("name") or "").strip()
            mem_info = info.get("memory_info")
            if pid is None or not name or mem_info is None:
                continue
            rss_mb = mem_info.rss / _MIB
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

        procs.append((rss_mb, pid, name))
        if "ollama" in name.lower():
            ollama_count += 1
            ollama_ram_mb += rss_mb

    procs.sort(key=lambda item: item[0], reverse=True)
    top5 = procs[:5]

    lines = ["Top 5 Proses Terberat (RAM):"]
    for idx, (rss_mb, pid, name) in enumerate(top5, 1):
        lines.append(f"  {idx}. {name} (PID {pid}) — {rss_mb:.1f} MB")

    if ollama_count > 0:
        lines.append(
            f"Ollama  : Aktif ({ollama_count} proses, total {ollama_ram_mb:.1f} MB RAM)"
        )
    else:
        lines.append("Ollama  : Tidak berjalan")

    return lines


# ---------------------------------------------------------------------------
# Tool untuk LlmAgent
# ---------------------------------------------------------------------------
def cek_status_sistem() -> str:
    """
    Wajib dipanggil langsung untuk mengambil data real-time CPU, RAM, GPU NVIDIA/suhu/VRAM,
    Disk C:\\, baterai, dan aplikasi terberat di laptop Windows 11.
    Jangan menebak atau membuat angka/placeholder sendiri; panggil tool ini terlebih dahulu.
    """
    if psutil is None:
        return "[ERROR] Dependensi `psutil` belum terpasang di virtual environment."

    try:
        lines = [
            "=== STATUS SISTEM WINDOWS 11 ===",
            _format_cpu_line(),
            _format_ram_line(),
            f"GPU     : {_read_nvidia_gpu_status()}",
            _format_disk_line(),
        ]

        batt_line = _format_battery_line()
        if batt_line:
            lines.append(batt_line)

        lines.append(_format_uptime_and_procs_line())
        lines.append("")
        lines.extend(_collect_heavy_processes_lines())

        return "\n".join(lines)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SYSTEM MONITOR] Gagal membaca status sistem: %s", exc)
        return f"[ERROR] Gagal membaca status sistem: {exc.__class__.__name__}: {exc}"


TOOLS = [cek_status_sistem]
