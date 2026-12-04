"""
system_control_tool.py — Plugin Drop-in: Kontrol Sistem Windows 11 (Zero PyAutoGUI)
===================================================================================
Dimuat otomatis oleh `tool_loader.py` melalui ekspor `TOOLS = [atur_sistem]`.

Mengontrol audio (`pycaw`), kecerahan layar (WMI), mode gelap (`winreg`), layar tidur,
tombol media (`keybd_event`), kunci layar (`LockWorkStation`), serta aksi daya berbahaya
(`shutdown`, `restart`, `sleep_pc`) yang dilindungi konfirmasi tombol Telegram.
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import re
import subprocess
import sys
import time
from typing import Any, Callable

try:
    import screen_brightness_control as sbc
except ImportError:  # pragma: no cover
    sbc = None

try:
    import comtypes
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
except ImportError:  # pragma: no cover
    comtypes = None
    CLSCTX_ALL = None
    AudioUtilities = None
    IAudioEndpointVolume = None

try:
    import winreg
except ImportError:  # pragma: no cover
    winreg = None

import approval_manager
from undo_manager import push_undo

logger = logging.getLogger(__name__)

_NO_WINDOW_FLAG = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_BRIGHTNESS_TIMEOUT_SEC = 6
_DEFAULT_STEP = 10

_PERSONALIZE_REG_PATH = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Themes\Personalize"

_ACTION_ALIASES: dict[str, str] = {
    "cek_suara": "cek_volume",
    "status_volume": "cek_volume",
    "suara": "volume_set",
    "set_volume": "volume_set",
    "atur_volume": "volume_set",
    "naikkan_volume": "volume_up",
    "tambah_volume": "volume_up",
    "turunkan_volume": "volume_down",
    "kurangi_volume": "volume_down",
    "bisukan": "mute",
    "senyap": "mute",
    "bunyikan": "unmute",
    "suarakan": "unmute",
    "cek_kecerahan": "cek_brightness",
    "status_brightness": "cek_brightness",
    "kecerahan": "brightness_set",
    "set_brightness": "brightness_set",
    "atur_brightness": "brightness_set",
    "naikkan_kecerahan": "brightness_up",
    "naikkan_brightness": "brightness_up",
    "turunkan_kecerahan": "brightness_down",
    "turunkan_brightness": "brightness_down",
    "matikan_layar": "sleep_display",
    "layar_mati": "sleep_display",
    "mode_gelap": "dark_mode",
    "tema_gelap": "dark_mode",
    "play_pause": "media_play_pause",
    "jeda_putar": "media_play_pause",
    "next": "media_next",
    "lagu_berikutnya": "media_next",
    "previous": "media_previous",
    "prev": "media_previous",
    "lagu_sebelumnya": "media_previous",
    "kunci_layar": "lock_screen",
    "lock": "lock_screen",
    "batalkan_shutdown": "batal_shutdown",
    "cancel_shutdown": "batal_shutdown",
    "matikan_laptop": "shutdown",
    "matikan_pc": "shutdown",
    "reboot": "restart",
    "tidur": "sleep_pc",
    "sleep": "sleep_pc",
}

_MEDIA_VK_MAP: dict[str, tuple[int, str]] = {
    "media_play_pause": (0xB3, "Play/Pause"),
    "media_next": (0xB0, "Track Berikutnya"),
    "media_previous": (0xB1, "Track Sebelumnya"),
}

_SENSITIVE_POWER_LABELS: dict[str, str] = {
    "shutdown": "Matikan Laptop / Shutdown (10 detik)",
    "restart": "Restart Laptop (10 detik)",
    "sleep_pc": "Tidurkan Laptop / Sleep PC",
}


# ---------------------------------------------------------------------------
# Utilitas Parsing Input & Normalisasi
# ---------------------------------------------------------------------------
def _normalize_action(aksi: Any) -> str:
    raw = re.sub(r"[\s\-]+", "_", str(aksi or "").strip().lower()).strip("_")
    return _ACTION_ALIASES.get(raw, raw)


def _parse_int_value(nilai: Any) -> int | None:
    """Mem-parse angka toleran dari int/float/string (mis. '50', '50%', 50 -> 50)."""
    if isinstance(nilai, bool) or nilai is None:
        return None
    if isinstance(nilai, (int, float)):
        return int(round(nilai))
    text = str(nilai).strip().rstrip("%").strip()
    if not text:
        return None
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    if not match:
        return None
    return int(round(float(match.group(0))))


def _clamp_percent(val: int) -> int:
    return max(0, min(100, val))


# ---------------------------------------------------------------------------
# Audio (pycaw + comtypes.CoInitialize / CoUninitialize)
# ---------------------------------------------------------------------------
def _with_audio_endpoint(fn: Callable[[Any], str]) -> str:
    if comtypes is None or AudioUtilities is None or IAudioEndpointVolume is None:
        return "[ERROR] Dependensi `pycaw` / `comtypes` belum terpasang."

    comtypes.CoInitialize()
    try:
        speakers = AudioUtilities.GetSpeakers()
        if hasattr(speakers, "EndpointVolume"):
            endpoint = speakers.EndpointVolume
        else:
            interface = speakers.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
            endpoint = ctypes.cast(interface, ctypes.POINTER(IAudioEndpointVolume))
        return fn(endpoint)
    finally:
        comtypes.CoUninitialize()


def _read_audio_state(endpoint: Any) -> tuple[int, bool]:
    level = int(round(float(endpoint.GetMasterVolumeLevelScalar()) * 100.0))
    muted = bool(endpoint.GetMute())
    return level, muted


def _restore_audio_state(prev_level: int, prev_muted: bool) -> str:
    """Memulihkan level volume dan status mute sebelumnya tanpa mendaftarkan undo ulang."""
    def _restore(endpoint: Any) -> str:
        safe_level = _clamp_percent(prev_level)
        endpoint.SetMasterVolumeLevelScalar(safe_level / 100.0, None)
        endpoint.SetMute(1 if prev_muted else 0, None)
        new_level, new_muted = _read_audio_state(endpoint)
        return f"Volume dikembalikan ke {new_level}% ({'Mute' if new_muted else 'Aktif'})."

    return _with_audio_endpoint(_restore)


def _handle_audio_action(action: str, parsed_val: int | None) -> str:
    def _run(endpoint: Any) -> str:
        cur_level, cur_muted = _read_audio_state(endpoint)

        if action == "cek_volume":
            status_mute = "Mute (Bisu)" if cur_muted else "Aktif (Tidak Bisu)"
            return f"[VOLUME] Volume saat ini: {cur_level}% | Status: {status_mute}."

        if action == "mute":
            endpoint.SetMute(1, None)
            new_level, new_muted = _read_audio_state(endpoint)
            push_undo(
                f"Mute audio (sebelumnya {'Mute' if cur_muted else 'Aktif'}, {cur_level}%)",
                lambda lvl=cur_level, m=cur_muted: _restore_audio_state(lvl, m),
            )
            return f"[VOLUME] Audio dibisukan | Terverifikasi: Mute={new_muted}, Volume={new_level}%."

        if action == "unmute":
            endpoint.SetMute(0, None)
            new_level, new_muted = _read_audio_state(endpoint)
            push_undo(
                f"Unmute audio (sebelumnya {'Mute' if cur_muted else 'Aktif'}, {cur_level}%)",
                lambda lvl=cur_level, m=cur_muted: _restore_audio_state(lvl, m),
            )
            return f"[VOLUME] Audio dinyalakan kembali | Terverifikasi: Mute={new_muted}, Volume={new_level}%."

        if action == "volume_set":
            if parsed_val is None:
                return "[INPUT DIBUTUHKAN] Sertakan angka target volume 0–100 pada parameter `nilai`."
            target = _clamp_percent(parsed_val)
            endpoint.SetMasterVolumeLevelScalar(target / 100.0, None)
            if target > 0 and cur_muted:
                endpoint.SetMute(0, None)
            new_level, new_muted = _read_audio_state(endpoint)
            push_undo(
                f"Ubah volume {cur_level}% -> {new_level}%",
                lambda lvl=cur_level, m=cur_muted: _restore_audio_state(lvl, m),
            )
            return (
                f"[VOLUME] Volume disetel ke {target}% | "
                f"Terverifikasi: {new_level}% ({'Mute' if new_muted else 'Aktif'})."
            )

        step = parsed_val if (parsed_val is not None and parsed_val > 0) else _DEFAULT_STEP
        target = _clamp_percent(cur_level + step if action == "volume_up" else cur_level - step)
        endpoint.SetMasterVolumeLevelScalar(target / 100.0, None)
        if target > 0 and cur_muted:
            endpoint.SetMute(0, None)
        new_level, new_muted = _read_audio_state(endpoint)
        push_undo(
            f"Ubah volume {cur_level}% -> {new_level}%",
            lambda lvl=cur_level, m=cur_muted: _restore_audio_state(lvl, m),
        )
        return (
            f"[VOLUME] Volume {'dinaikkan' if action == 'volume_up' else 'diturunkan'} "
            f"dari {cur_level}% -> {new_level}% ({'Mute' if new_muted else 'Aktif'})."
        )

    return _with_audio_endpoint(_run)


# ---------------------------------------------------------------------------
# Layar & Tampilan (WMI PowerShell, SendMessageW, winreg)
# ---------------------------------------------------------------------------
def _run_powershell(ps_script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_BRIGHTNESS_TIMEOUT_SEC,
        shell=False,
        creationflags=_NO_WINDOW_FLAG,
    )


def _extract_brightness_int(raw: Any) -> int | None:
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else None
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        return _clamp_percent(int(round(raw)))
    return None


def _read_brightness() -> tuple[int | None, str]:
    errors: list[str] = []

    if sbc is not None:
        for call_kwargs in ({"display": 0}, {}):
            try:
                val = _extract_brightness_int(sbc.get_brightness(**call_kwargs))
                if val is not None:
                    return val, ""
            except Exception as exc:  # noqa: BLE001
                errors.append(f"sbc({call_kwargs or 'default'}): {exc.__class__.__name__}: {exc}")

    try:
        proc = _run_powershell(
            "(Get-CimInstance -Namespace root/wmi -ClassName WmiMonitorBrightness | "
            "Select-Object -First 1 -ExpandProperty CurrentBrightness)"
        )
        if proc.returncode == 0:
            val = _parse_int_value(proc.stdout)
            if val is not None:
                return _clamp_percent(val), ""
            errors.append(f"CIM read kosong: {proc.stdout.strip()!r}")
        else:
            detail = (proc.stderr or proc.stdout or f"kode {proc.returncode}").strip()
            errors.append(f"CIM read gagal: {detail[:200]}")
    except subprocess.TimeoutExpired:
        errors.append("CIM read timeout (>6s)")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"CIM read error: {exc.__class__.__name__}: {exc}")

    return None, "; ".join(errors)


def _write_brightness(target: int) -> tuple[bool, str]:
    safe_target = _clamp_percent(int(target))
    errors: list[str] = []

    if sbc is not None:
        for call_kwargs in ({"display": 0}, {}):
            try:
                sbc.set_brightness(safe_target, **call_kwargs)
                return True, ""
            except Exception as exc:  # noqa: BLE001
                errors.append(f"sbc({call_kwargs or 'default'}): {exc.__class__.__name__}: {exc}")

    try:
        ps_script = (
            "Get-CimInstance -Namespace root/wmi -ClassName WmiMonitorBrightnessMethods | "
            "ForEach-Object { Invoke-CimMethod -InputObject $_ -MethodName WmiSetBrightness "
            f"-Arguments @{{Timeout=1; Brightness={safe_target}}} }}"
        )
        proc = _run_powershell(ps_script)
        if proc.returncode == 0:
            return True, ""
        detail = (proc.stderr or proc.stdout or f"kode {proc.returncode}").strip()
        errors.append(f"CIM set gagal: {detail[:200]}")
    except subprocess.TimeoutExpired:
        errors.append("CIM set timeout (>6s)")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"CIM set error: {exc.__class__.__name__}: {exc}")

    return False, "; ".join(errors)


def _restore_brightness(prev_brightness: int) -> str:
    """Memulihkan persentase kecerahan layar sebelumnya tanpa mendaftarkan undo ulang."""
    safe_prev = _clamp_percent(prev_brightness)
    ok, write_err = _write_brightness(safe_prev)
    if not ok:
        return f"[ERROR] Gagal mengembalikan kecerahan ke {safe_prev}% ({write_err or 'penyebab tidak diketahui'})."
    time.sleep(0.15)
    verified, _ = _read_brightness()
    final_val = verified if verified is not None else safe_prev
    return f"Kecerahan layar dikembalikan ke {final_val}%."


def _handle_brightness_action(action: str, parsed_val: int | None) -> str:
    current, read_err = _read_brightness()

    if current is None:
        err_note = f" Detail: {read_err}" if read_err else ""
        return (
            "[TIDAK DIDUKUNG] Monitor tidak mendukung kontrol kecerahan "
            f"(mis. monitor eksternal tanpa DDC/CI).{err_note}"
        )

    if action == "cek_brightness":
        return f"[BRIGHTNESS] Kecerahan layar saat ini: {current}%."

    if action == "brightness_set":
        if parsed_val is None:
            return "[INPUT DIBUTUHKAN] Sertakan angka kecerahan 0–100 pada parameter `nilai`."
        target = _clamp_percent(parsed_val)
    else:
        step = parsed_val if (parsed_val is not None and parsed_val > 0) else _DEFAULT_STEP
        target = _clamp_percent(current + step if action == "brightness_up" else current - step)

    ok, write_err = _write_brightness(target)
    if not ok:
        return f"[ERROR] Gagal menyetel kecerahan layar ke {target}% ({write_err or 'penyebab tidak diketahui'})."

    time.sleep(0.15)
    verified, verify_err = _read_brightness()
    if verified is None:
        return (
            f"[ERROR] Penyetelan kecerahan ke {target}% terkirim, tetapi verifikasi baca-ulang gagal "
            f"({verify_err or 'tidak dapat membaca WMI/SBC'})."
        )
    push_undo(
        f"Ubah kecerahan {current}% -> {verified}%",
        lambda prev=current: _restore_brightness(prev),
    )
    return f"[BRIGHTNESS] Kecerahan disetel {current}% -> {verified}% (terverifikasi)."


def _sleep_display() -> str:
    ctypes.windll.user32.SendMessageW(0xFFFF, 0x0112, 0xF170, 2)
    return "[LAYAR] Perintah mematikan layar (sleep display) berhasil dikirim."


def _broadcast_theme_change() -> None:
    """Memberi tahu shell Windows agar tema langsung diperbarui."""
    result_ptr = ctypes.c_ulong(0)
    ctypes.windll.user32.SendMessageTimeoutW(
        0xFFFF, 0x001A, 0, "ImmersiveColorSet", 0x0002, 1000, ctypes.byref(result_ptr)
    )


def _restore_theme(prev_apps_light: int, prev_system_light: int) -> str:
    """Memulihkan nilai registry tema Windows sebelumnya tanpa mendaftarkan undo ulang."""
    if winreg is None:
        return "[ERROR] Modul winreg tidak tersedia."

    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER, _PERSONALIZE_REG_PATH, 0, winreg.KEY_READ | winreg.KEY_WRITE
    ) as key:
        winreg.SetValueEx(key, "AppsUseLightTheme", 0, winreg.REG_DWORD, int(prev_apps_light))
        winreg.SetValueEx(key, "SystemUsesLightTheme", 0, winreg.REG_DWORD, int(prev_system_light))
        verified, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")

    _broadcast_theme_change()
    tema = "Gelap (Dark Mode)" if int(verified) == 0 else "Terang (Light Mode)"
    return f"Tema Windows dikembalikan ke: {tema}."


def _toggle_dark_mode() -> str:
    if winreg is None:
        return "[ERROR] Modul winreg tidak tersedia."

    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER, _PERSONALIZE_REG_PATH, 0, winreg.KEY_READ | winreg.KEY_WRITE
    ) as key:
        try:
            prev_apps, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
        except FileNotFoundError:
            prev_apps = 1
        try:
            prev_system, _ = winreg.QueryValueEx(key, "SystemUsesLightTheme")
        except FileNotFoundError:
            prev_system = int(prev_apps)
        new_val = 0 if int(prev_apps) != 0 else 1
        winreg.SetValueEx(key, "AppsUseLightTheme", 0, winreg.REG_DWORD, new_val)
        winreg.SetValueEx(key, "SystemUsesLightTheme", 0, winreg.REG_DWORD, new_val)
        verified, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")

    _broadcast_theme_change()
    tema = "Gelap (Dark Mode)" if int(verified) == 0 else "Terang (Light Mode)"
    push_undo(
        f"Ubah tema ke {tema}",
        lambda a=int(prev_apps), s=int(prev_system): _restore_theme(a, s),
    )
    return f"[TEMA] Tema Windows berhasil diubah menjadi: {tema}."


# ---------------------------------------------------------------------------
# Media & Keamanan Non-Destruktif
# ---------------------------------------------------------------------------
def _send_media_key(action: str) -> str:
    vk, label = _MEDIA_VK_MAP[action]
    user32 = ctypes.windll.user32
    user32.keybd_event(vk, 0, 0, 0)
    user32.keybd_event(vk, 0, 2, 0)
    return f"[MEDIA] Tombol media '{label}' berhasil dikirim."


def _lock_workstation() -> str:
    ok = ctypes.windll.user32.LockWorkStation()
    if not ok:
        return "[ERROR] Windows menolak perintah LockWorkStation."
    return "[KEAMANAN] Layar Windows dikunci (Lock Workstation)."


def _cancel_shutdown() -> str:
    proc = subprocess.run(
        ["shutdown", "/a"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        creationflags=_NO_WINDOW_FLAG,
    )
    if proc.returncode == 0:
        return "[DAYA] Jadwal shutdown/restart berhasil dibatalkan."
    detail = (proc.stderr or proc.stdout or "").strip()
    return f"[DAYA] Tidak ada jadwal shutdown aktif atau gagal membatalkan ({detail or f'kode {proc.returncode}'})."


# ---------------------------------------------------------------------------
# Aksi Daya Sensitif (Wajib Persetujuan Interaktif Telegram)
# ---------------------------------------------------------------------------
def _is_telegram_approval_ready() -> bool:
    loop = getattr(approval_manager, "bot_loop", None)
    return bool(
        getattr(approval_manager, "bot", None) is not None
        and getattr(approval_manager, "admin_chat_id", 0) != 0
        and loop is not None
        and loop.is_running()
    )


def _execute_power_action_sync(action: str) -> str:
    if action == "shutdown":
        proc = subprocess.run(
            ["shutdown", "/s", "/t", "10"],
            capture_output=True,
            text=True,
            shell=False,
            creationflags=_NO_WINDOW_FLAG,
        )
        if proc.returncode != 0:
            return f"[ERROR] Perintah shutdown gagal: {(proc.stderr or proc.stdout).strip()}"
        return "[DAYA] Shutdown dijadwalkan dalam 10 detik (`batal_shutdown` untuk membatalkan)."

    if action == "restart":
        proc = subprocess.run(
            ["shutdown", "/r", "/t", "10"],
            capture_output=True,
            text=True,
            shell=False,
            creationflags=_NO_WINDOW_FLAG,
        )
        if proc.returncode != 0:
            return f"[ERROR] Perintah restart gagal: {(proc.stderr or proc.stdout).strip()}"
        return "[DAYA] Restart dijadwalkan dalam 10 detik (`batal_shutdown` untuk membatalkan)."

    powrprof = ctypes.windll.powrprof
    powrprof.SetSuspendState.argtypes = [ctypes.c_bool, ctypes.c_bool, ctypes.c_bool]
    powrprof.SetSuspendState.restype = ctypes.c_bool
    ok = powrprof.SetSuspendState(False, False, False)
    return "[DAYA] Laptop memasuki mode Sleep." if ok else "[ERROR] Gagal menjalankan SetSuspendState."


async def _handle_sensitive_power_action(action: str) -> str:
    if not _is_telegram_approval_ready():
        return (
            f"[DITOLAK] Aksi daya '{action}' membutuhkan konfirmasi tombol Telegram yang aktif "
            f"(tidak dapat dijalankan di luar sesi bot Telegram)."
        )

    label = _SENSITIVE_POWER_LABELS[action]
    approved = await approval_manager.request_approval(
        action_title=f"Kontrol Daya Windows — {label}",
        detail=f"Aksi: {action}\nPerhatian: Aksi ini akan memengaruhi sesi Windows laptop.",
    )
    if not approved:
        return (
            f"[DITOLAK USER] Aksi daya '{action}' dibatalkan karena ditolak atau kedaluwarsa "
            f"di Telegram. DILARANG mengulangi aksi ini."
        )

    return await asyncio.to_thread(_execute_power_action_sync, action)


# ---------------------------------------------------------------------------
# Tool Utama untuk LlmAgent
# ---------------------------------------------------------------------------
async def atur_sistem(aksi: str, nilai: str = "") -> str:
    """
    WAJIB panggil tool ini untuk setiap perintah volume, kecerahan, layar, media, atau daya;
    dilarang keras mengaku berhasil tanpa memanggil `atur_sistem` terlebih dahulu.
    Aksi valid: cek_volume, volume_set, volume_up, volume_down, mute, unmute,
    cek_brightness, brightness_set, brightness_up, brightness_down, dark_mode,
    media_play_pause, media_next, media_previous, lock_screen, batal_shutdown, serta:
    - sleep_display: matikan layar monitor saja (bukan tidur/shutdown)
    - sleep_pc: mode tidur komputer (WAJIB konfirmasi tombol Telegram)
    - restart: mulai ulang komputer (WAJIB konfirmasi tombol Telegram)
    - shutdown: matikan komputer (WAJIB konfirmasi tombol Telegram)
    Isi `nilai` dengan angka 0-100 untuk volume_set/brightness_set atau langkah untuk *_up/*_down.
    """
    print(f"[SYSTEM CONTROL] Dipanggil -> aksi={aksi!r}, nilai={nilai!r}", flush=True)
    if sys.platform != "win32":
        return "[ERROR] Tool atur_sistem hanya mendukung Windows 11."

    action = _normalize_action(aksi)
    parsed_val = _parse_int_value(nilai)

    try:
        if action in {"cek_volume", "volume_set", "volume_up", "volume_down", "mute", "unmute"}:
            return await asyncio.to_thread(_handle_audio_action, action, parsed_val)

        if action in {"cek_brightness", "brightness_set", "brightness_up", "brightness_down"}:
            return await asyncio.to_thread(_handle_brightness_action, action, parsed_val)

        if action == "sleep_display":
            return await asyncio.to_thread(_sleep_display)

        if action == "dark_mode":
            return await asyncio.to_thread(_toggle_dark_mode)

        if action in _MEDIA_VK_MAP:
            return await asyncio.to_thread(_send_media_key, action)

        if action == "lock_screen":
            return await asyncio.to_thread(_lock_workstation)

        if action == "batal_shutdown":
            return await asyncio.to_thread(_cancel_shutdown)

        if action in _SENSITIVE_POWER_LABELS:
            return await _handle_sensitive_power_action(action)

        valid_list = (
            "cek_volume, volume_set, volume_up, volume_down, mute, unmute, "
            "cek_brightness, brightness_set, brightness_up, brightness_down, "
            "sleep_display, dark_mode, media_play_pause, media_next, media_previous, "
            "lock_screen, batal_shutdown, shutdown, restart, sleep_pc"
        )
        return f"[TIDAK VALID] Aksi '{aksi}' tidak dikenal. Pilih salah satu: {valid_list}."
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SYSTEM CONTROL] Error saat menjalankan aksi '%s': %s", action, exc)
        return f"[ERROR] Gagal menjalankan '{action}': {exc.__class__.__name__}: {exc}"


TOOLS = [atur_sistem]
