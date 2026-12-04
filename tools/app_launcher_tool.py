"""
app_launcher_tool.py — Plugin Drop-in: Peluncur Aplikasi Desktop Windows 11
===========================================================================
Dimuat otomatis oleh `tool_loader.py` melalui ekspor `TOOLS = [buka_aplikasi]`.

Alur kerja `buka_aplikasi`:
  1. Validasi input ketat (anti command-injection; TIDAK pernah memakai `shell=True` / `cmd /c`).
  2. Jika aplikasi sudah berjalan dan punya jendela terlihat -> pulihkan & angkat ke depan.
  3. Jika belum: coba jalur peluncuran berurutan (PATH -> App Paths Registry -> Start Menu .lnk
     -> UWP/Microsoft Store via Get-StartApps -> URI scheme terdaftar).
  4. Verifikasi jujur: snapshot PID sebelum peluncuran, polling 0.3 detik s.d. 5 detik sesudahnya.
"""

import ctypes
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

try:
    import psutil
except ImportError:  # pragma: no cover - dilaporkan sebagai pesan error oleh tool
    psutil = None

try:
    import win32con
    import win32gui
    import win32process
except ImportError:  # pragma: no cover
    win32con = win32gui = win32process = None

try:
    import winreg
except ImportError:  # pragma: no cover (non-Windows)
    winreg = None

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Konstanta
# ---------------------------------------------------------------------------
MAX_INPUT_LEN = 80
VERIFY_TIMEOUT_SEC = 5.0
VERIFY_INTERVAL_SEC = 0.3
POWERSHELL_TIMEOUT_SEC = 6

_SHELL_INJECTION_CHARS = set("&|;><`$\n\r")
_PATH_SEPARATOR_CHARS = set("\\/")

_DETACH_FLAGS = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
_NO_WINDOW_FLAG = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Executable sistem berisiko tinggi yang tidak boleh diluncurkan lewat tool ini
_BLOCKED_TARGETS = {
    "shutdown", "format", "diskpart", "taskkill", "bcdedit", "vssadmin",
    "cipher", "sfc", "reg", "regedit", "mshta", "wscript", "cscript", "rundll32",
}

# Skema URI yang tidak boleh dibuka (web/file/script) — tool ini bukan untuk situs web
_BLOCKED_URI_SCHEMES = {
    "http", "https", "ftp", "ftps", "file", "javascript", "vbscript", "data",
    "about", "ms-msdt", "search-ms", "ldap", "mailto",
}

_URI_RE = re.compile(r"^[a-z][a-z0-9+.\-]{1,31}:[^\s&|;<>`$\"'^%]*$")

# Kelas jendela shell Windows yang bukan jendela aplikasi
_SHELL_WINDOW_CLASSES = {
    "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
    "NotifyIconOverflowWindow", "TopLevelWindowForOverflowXamlIsland",
}

_DWMWA_CLOAKED = 14

_SKIP_SHORTCUT_WORDS = ("uninstall", "unins", "hapus", "remove")

# ---------------------------------------------------------------------------
# Peta alias nama populer -> (nama tampilan, executable, nama proses, URI)
# ---------------------------------------------------------------------------
_ALIASES: dict[str, dict] = {}


def _register_alias(keys, names, exe=(), proc=(), uri=None) -> None:
    entry = {"names": list(names), "exe": list(exe), "proc": list(proc), "uri": uri}
    for key in keys:
        _ALIASES[key] = entry


_register_alias(("vs code", "vscode", "visual studio code"),
                ["Visual Studio Code"], exe=["code"], proc=["code"])
_register_alias(("wa", "whatsapp", "whatsapp desktop"),
                ["WhatsApp"], exe=["whatsapp"], proc=["whatsapp"])
_register_alias(("calc", "kalkulator", "calculator"),
                ["Calculator", "Kalkulator"], exe=["calc"], proc=["calculatorapp", "calculator", "calc"])
_register_alias(("notepad",), ["Notepad"], exe=["notepad"], proc=["notepad"])
_register_alias(("terminal", "wt", "windows terminal"),
                ["Terminal", "Windows Terminal"], exe=["wt"], proc=["windowsterminal", "wt"])
_register_alias(("explorer", "file explorer", "windows explorer"),
                ["File Explorer"], exe=["explorer"], proc=["explorer"])
_register_alias(("spotify",), ["Spotify"], exe=["spotify"], proc=["spotify"], uri="spotify:")
_register_alias(("discord",), ["Discord"], exe=["discord"], proc=["discord"], uri="discord:")
_register_alias(("chrome", "google chrome"), ["Google Chrome"], exe=["chrome"], proc=["chrome"])
_register_alias(("word", "microsoft word", "winword"),
                ["Word", "Microsoft Word"], exe=["winword"], proc=["winword"])
_register_alias(("excel", "microsoft excel"),
                ["Excel", "Microsoft Excel"], exe=["excel"], proc=["excel"])
_register_alias(("powerpoint", "microsoft powerpoint"),
                ["PowerPoint", "Microsoft PowerPoint"], exe=["powerpnt"], proc=["powerpnt"])
_register_alias(("edge", "microsoft edge"), ["Microsoft Edge"], exe=["msedge"], proc=["msedge"])
_register_alias(("paint", "mspaint"), ["Paint"], exe=["mspaint"], proc=["mspaint"])
_register_alias(("settings", "setting", "pengaturan"),
                ["Settings", "Pengaturan"], proc=["systemsettings"], uri="ms-settings:")


# ---------------------------------------------------------------------------
# Utilitas teks & validasi input
# ---------------------------------------------------------------------------
def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _compact(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _exe_stem_compact(name: str) -> str:
    return _compact(re.sub(r"\.exe$", "", name or "", flags=re.IGNORECASE))


def _validate_input(raw) -> tuple[str | None, str]:
    """Mengembalikan (nama_bersih, '') jika valid, atau (None, alasan_penolakan)."""
    if not isinstance(raw, str) or not raw.strip():
        return None, "Nama aplikasi kosong."
    if len(raw) > MAX_INPUT_LEN:
        return None, f"Nama aplikasi terlalu panjang (maks {MAX_INPUT_LEN} karakter)."
    for ch in raw:
        if ch in _SHELL_INJECTION_CHARS or ord(ch) < 32:
            return None, "Nama aplikasi mengandung karakter terlarang (& | ; > < ` $ atau karakter kontrol)."
        if ch in _PATH_SEPARATOR_CHARS:
            return None, "Tulis nama aplikasi saja, bukan path file."
    return raw.strip(), ""


def _short_title(title: str) -> str:
    return re.sub(r"\s+", " ", title or "").strip()[:60]


# ---------------------------------------------------------------------------
# Rencana peluncuran
# ---------------------------------------------------------------------------
@dataclass
class _LaunchPlan:
    query: str
    names: list[str] = field(default_factory=list)
    exes: list[str] = field(default_factory=list)
    uris: list[str] = field(default_factory=list)
    targets: set[str] = field(default_factory=set)
    tokens: set[str] = field(default_factory=set)


def _build_plan(cleaned: str) -> _LaunchPlan:
    norm = _normalize(cleaned)
    entry = _ALIASES.get(norm)
    if entry:
        names = list(entry["names"])
        exes = list(entry["exe"])
        uris = [entry["uri"]] if entry["uri"] else []
        targets = {_exe_stem_compact(x) for x in entry["proc"] + entry["exe"]}
    else:
        names = [cleaned]
        exes = list(dict.fromkeys(x for x in (cleaned, cleaned.replace(" ", "")) if x))
        targets = {_compact(cleaned)}
        uris = []
        if _URI_RE.match(cleaned.lower()):
            uris.append(cleaned)
        elif re.fullmatch(r"[a-z][a-z0-9]{1,31}", _compact(cleaned) or "-"):
            uris.append(f"{_compact(cleaned)}:")
    targets.discard("")
    tokens = {t for t in targets if len(t) >= 4} | {_compact(n) for n in names if len(_compact(n)) >= 4}
    return _LaunchPlan(query=cleaned, names=names, exes=exes, uris=uris, targets=targets, tokens=tokens)


def _is_blocked(plan: _LaunchPlan) -> bool:
    candidates = [plan.query] + plan.exes
    return any(_exe_stem_compact(c) in _BLOCKED_TARGETS for c in candidates)


# ---------------------------------------------------------------------------
# Proses & jendela (psutil + pywin32)
# ---------------------------------------------------------------------------
def _snapshot_pids() -> set[int]:
    return set(psutil.pids())


def _matching_processes(targets: set[str]) -> list[tuple[int, str]]:
    """Proses berjalan yang namanya cocok dengan target (Python/J.A.R.V.I.S. sendiri diabaikan)."""
    allow_python = any(t.startswith("python") or t in {"py", "idle"} for t in targets)
    own_pid = os.getpid()
    found: list[tuple[int, str]] = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            pid = proc.info.get("pid")
            name = proc.info.get("name") or ""
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if pid is None or pid == own_pid or not name:
            continue
        stem = _exe_stem_compact(name)
        if not stem:
            continue
        if not allow_python and (stem.startswith("python") or stem in {"py", "pyw", "pythonw"}):
            continue
        for target in targets:
            if stem == target or (len(target) >= 4 and stem.startswith(target)):
                found.append((pid, name))
                break
    return found


def _enum_visible_windows() -> list[tuple[int, int, str, str]]:
    """Jendela top-level yang terlihat: (hwnd, pid, judul, kelas)."""
    windows: list[tuple[int, int, str, str, bool]] = []

    def _callback(hwnd, _extra):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            if not win32gui.GetWindowText(hwnd).strip():
                return True
            if win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOOLWINDOW:
                return True
            if _is_cloaked(hwnd):
                return True
            cls = win32gui.GetClassName(hwnd)
            if cls in _SHELL_WINDOW_CLASSES:
                return True
            has_owner = bool(win32gui.GetWindow(hwnd, win32con.GW_OWNER))
            title = win32gui.GetWindowText(hwnd)
            _tid, pid = win32process.GetWindowThreadProcessId(hwnd)
            windows.append((hwnd, pid, title, cls, has_owner))
        except Exception:  # noqa: BLE001 - jendela bisa hilang saat enumerasi
            pass
        return True

    win32gui.EnumWindows(_callback, None)
    # Prioritaskan jendela top-level tanpa owner (sort stabil: urutan Z-order tetap dipertahankan)
    windows.sort(key=lambda w: w[4])
    return [(hwnd, pid, title, cls) for hwnd, pid, title, cls, _owned in windows]


def _is_cloaked(hwnd: int) -> bool:
    """True jika jendela DWM-cloaked (mis. di desktop virtual lain / UWP tersembunyi)."""
    cloaked = ctypes.c_int(0)
    try:
        hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            ctypes.c_void_p(hwnd), ctypes.c_uint(_DWMWA_CLOAKED),
            ctypes.byref(cloaked), ctypes.sizeof(cloaked),
        )
    except Exception:  # noqa: BLE001 - DWM tidak tersedia: anggap tidak cloaked
        return False
    return hr == 0 and cloaked.value != 0


def _windows_for(pids: set[int], tokens: set[str]) -> list[tuple[int, int, str]]:
    """Jendela milik PID target; untuk aplikasi UWP (host ApplicationFrameHost) cocokkan judul jendela."""
    result: list[tuple[int, int, str]] = []
    for hwnd, pid, title, cls in _enum_visible_windows():
        if pid in pids:
            result.append((hwnd, pid, title))
        elif cls == "ApplicationFrameWindow" and any(tok in _compact(title) for tok in tokens):
            result.append((hwnd, pid, title))
    return result


def _restore_window(hwnd: int) -> None:
    """Pulihkan jendela minimize (SW_RESTORE, lalu SW_SHOWNORMAL jika masih iconic); selain itu SW_SHOW."""
    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_SHOWNORMAL)
    else:
        win32gui.ShowWindow(hwnd, win32con.SW_SHOW)


def _raise_with_attached_input(hwnd: int) -> None:
    """Angkat jendela dengan AttachThreadInput (thread ini -> foreground & target); selalu dilepas di finally."""
    user32 = ctypes.windll.user32
    cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
    target_tid = win32process.GetWindowThreadProcessId(hwnd)[0]
    fg_hwnd = win32gui.GetForegroundWindow()
    fg_tid = win32process.GetWindowThreadProcessId(fg_hwnd)[0] if fg_hwnd else 0

    attached: list[int] = []
    try:
        for tid in dict.fromkeys(t for t in (fg_tid, target_tid) if t and t != cur_tid):
            if user32.AttachThreadInput(cur_tid, tid, True):
                attached.append(tid)
        win32gui.BringWindowToTop(hwnd)
        win32gui.SetForegroundWindow(hwnd)
    finally:
        for tid in attached:
            user32.AttachThreadInput(cur_tid, tid, False)


def _zorder_nudge(hwnd: int) -> None:
    """Fallback: tekan-lepas Alt, ulangi SetForegroundWindow, angkat sementara TOPMOST lalu kembalikan NOTOPMOST."""
    user32 = ctypes.windll.user32
    user32.keybd_event(0x12, 0, 0, 0)
    user32.keybd_event(0x12, 0, 2, 0)
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[APP LAUNCHER] SetForegroundWindow (setelah Alt) ditahan: %s", exc)
    flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_SHOWWINDOW
    try:
        win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0, flags)
    finally:
        try:
            win32gui.SetWindowPos(hwnd, win32con.HWND_NOTOPMOST, 0, 0, 0, 0, flags)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[APP LAUNCHER] Gagal mengembalikan NOTOPMOST: %s", exc)


def _focus_window(hwnd: int) -> bool:
    """
    Pulihkan (jika minimize) dan angkat jendela ke depan. Mengembalikan True HANYA jika jendela
    benar-benar tidak minimize dan sudah menjadi jendela foreground; False jika tidak terverifikasi.
    """
    try:
        _restore_window(hwnd)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[APP LAUNCHER] Gagal memulihkan jendela: %s", exc)
        return False

    try:
        _raise_with_attached_input(hwnd)
    except Exception as exc:  # noqa: BLE001 - pembatasan fokus Windows
        logger.debug("[APP LAUNCHER] Pengangkatan via AttachThreadInput gagal: %s", exc)

    try:
        if win32gui.GetForegroundWindow() != hwnd:
            _zorder_nudge(hwnd)
        if win32gui.IsIconic(hwnd):  # masih minimize: coba pulihkan sekali lagi
            _restore_window(hwnd)
        time.sleep(0.08)
        return (not win32gui.IsIconic(hwnd)) and win32gui.GetForegroundWindow() == hwnd
    except Exception as exc:  # noqa: BLE001
        logger.debug("[APP LAUNCHER] Verifikasi fokus jendela gagal: %s", exc)
        return False


# ---------------------------------------------------------------------------
# Jalur peluncuran (semua shell=False)
# ---------------------------------------------------------------------------
def _spawn(args: list[str]) -> None:
    subprocess.Popen(
        args,
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=_DETACH_FLAGS,
    )


def _pick_best(names: list[str], entries: list[tuple[str, object]]):
    """Pilih entri terbaik: exact (nama dipadatkan) dulu, lalu substring dengan label terpendek."""
    compact_names = [c for c in (_compact(n) for n in names) if c]
    for cname in compact_names:
        for label, payload in entries:
            if _compact(label) == cname:
                return payload
    best = None
    best_len = 10 ** 9
    for cname in compact_names:
        if len(cname) < 3:
            continue
        for label, payload in entries:
            clabel = _compact(label)
            if cname in clabel and len(clabel) < best_len:
                best, best_len = payload, len(clabel)
    return best


def _launch_via_path(plan: _LaunchPlan) -> str | None:
    for cand in plan.exes:
        cand = cand.strip()
        if not cand or ":" in cand:
            continue
        resolved = shutil.which(cand)
        if not resolved or Path(resolved).suffix.lower() not in (".exe", ".com"):
            continue
        _spawn([resolved])
        return Path(resolved).name
    return None


def _launch_via_app_paths(plan: _LaunchPlan) -> str | None:
    if winreg is None:
        return None
    base_key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
    for cand in plan.exes:
        cand = cand.strip()
        if not cand or ":" in cand:
            continue
        exe_name = cand if cand.lower().endswith(".exe") else f"{cand}.exe"
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, f"{base_key}\\{exe_name}") as key:
                    value, _type = winreg.QueryValueEx(key, "")
            except OSError:
                continue
            exe_path = Path(os.path.expandvars(str(value).strip().strip('"')))
            if exe_path.suffix.lower() == ".exe" and exe_path.is_file():
                _spawn([str(exe_path)])
                return exe_path.name
    return None


def _launch_via_start_menu(plan: _LaunchPlan) -> str | None:
    roots = []
    for env_key in ("APPDATA", "PROGRAMDATA"):
        base = os.environ.get(env_key)
        if base:
            root = Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
            if root.is_dir():
                roots.append(root)

    entries: list[tuple[str, Path]] = []
    for root in roots:
        for lnk in root.rglob("*.lnk"):
            stem_lower = lnk.stem.lower()
            if any(word in stem_lower for word in _SKIP_SHORTCUT_WORDS):
                continue
            entries.append((lnk.stem, lnk))

    best = _pick_best(plan.names, entries)
    if best is None:
        return None
    os.startfile(str(best))  # noqa: S606 - path .lnk hasil pemindaian, bukan input mentah
    return best.name


def _launch_via_uwp(plan: _LaunchPlan) -> str | None:
    ps_command = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        "Get-StartApps | ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_command],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=POWERSHELL_TIMEOUT_SEC,
            shell=False,
            creationflags=_NO_WINDOW_FLAG,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    if isinstance(data, dict):
        data = [data]

    entries: list[tuple[str, str]] = []
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        name, app_id = item.get("Name"), item.get("AppID")
        if (
            isinstance(name, str) and isinstance(app_id, str) and app_id.strip()
            and len(app_id) < 512 and not any(ord(c) < 32 for c in app_id)
        ):
            entries.append((name, app_id.strip()))

    app_id = _pick_best(plan.names, entries)
    if app_id is None:
        return None
    _spawn(["explorer.exe", f"shell:AppsFolder\\{app_id}"])
    return "Get-StartApps"


def _is_registered_uri_scheme(scheme: str) -> bool:
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, scheme) as key:
            winreg.QueryValueEx(key, "URL Protocol")
        return True
    except OSError:
        return False


def _launch_via_uri(plan: _LaunchPlan) -> str | None:
    for uri in plan.uris:
        candidate = uri.strip()
        if not _URI_RE.match(candidate.lower()):
            continue
        scheme = candidate.split(":", 1)[0].lower()
        if len(scheme) <= 1 or scheme in _BLOCKED_URI_SCHEMES:
            continue
        if not _is_registered_uri_scheme(scheme):
            continue
        os.startfile(candidate)  # noqa: S606 - skema terdaftar & tervalidasi
        return candidate
    return None


# ---------------------------------------------------------------------------
# Verifikasi before/after
# ---------------------------------------------------------------------------
def _verify_launch(plan: _LaunchPlan, before_pids: set[int], before_hwnds: set[int]):
    deadline = time.monotonic() + VERIFY_TIMEOUT_SEC
    while True:
        procs = _matching_processes(plan.targets)
        new_procs = [(pid, name) for pid, name in procs if pid not in before_pids]
        if new_procs:
            return "proc", new_procs[0]
        wins = _windows_for({pid for pid, _ in procs}, plan.tokens)
        new_wins = [w for w in wins if w[0] not in before_hwnds]
        if new_wins:
            return "window", new_wins[0]
        if time.monotonic() >= deadline:
            return None
        time.sleep(VERIFY_INTERVAL_SEC)


def _open_application(cleaned: str) -> str:
    plan = _build_plan(cleaned)
    if _is_blocked(plan):
        return f"[DITOLAK] '{cleaned}' termasuk executable sistem berisiko dan tidak boleh dibuka lewat tool ini."

    before_pids = _snapshot_pids()
    running = _matching_processes(plan.targets)
    running_pids = {pid for pid, _ in running}
    existing_windows = _windows_for(running_pids, plan.tokens) if running_pids else []

    if existing_windows:
        for hwnd, pid, title in existing_windows:
            if _focus_window(hwnd):
                return (
                    f"[SUDAH BERJALAN] '{cleaned}' sudah berjalan (PID {pid}); jendela "
                    f"'{_short_title(title)}' sudah diangkat ke depan."
                )
        hwnd, pid, title = existing_windows[0]
        try:
            still_minimized = bool(win32gui.IsIconic(hwnd))
        except Exception:  # noqa: BLE001
            still_minimized = True
        state = (
            "masih minimize (Windows menolak memulihkannya)"
            if still_minimized
            else "sudah tidak minimize, tetapi Windows menahan perpindahan fokus"
        )
        return (
            f"[SUDAH BERJALAN] '{cleaned}' sudah berjalan (PID {pid}); jendela "
            f"'{_short_title(title)}' {state} (cek tombol di taskbar)."
        )

    routes = (
        ("PATH", _launch_via_path),
        ("App Paths", _launch_via_app_paths),
        ("Start Menu", _launch_via_start_menu),
        ("UWP/Store", _launch_via_uwp),
        ("URI", _launch_via_uri),
    )
    route_used = ""
    for label, launcher in routes:
        try:
            detail = launcher(plan)
        except Exception as exc:  # noqa: BLE001 - lanjut ke jalur berikutnya
            logger.debug("[APP LAUNCHER] Jalur %s gagal: %s", label, exc)
            continue
        if detail:
            route_used = f"{label} ({detail})"
            break

    if not route_used:
        return (
            f"[TIDAK DITEMUKAN] Aplikasi '{cleaned}' tidak ditemukan di PATH, Registry App Paths, "
            f"Start Menu, aplikasi Microsoft Store, maupun URI scheme terdaftar. "
            f"Coba tulis nama lengkap aplikasi."
        )

    result = _verify_launch(plan, before_pids, {w[0] for w in existing_windows})
    if result is None:
        return (
            f"[BELUM TERKONFIRMASI] Permintaan membuka '{cleaned}' sudah dikirim lewat {route_used}, "
            f"tetapi belum ada proses atau jendela baru dalam {VERIFY_TIMEOUT_SEC:.0f} detik "
            f"(mungkin masih loading atau berjalan di dalam proses host sistem)."
        )
    kind, info = result
    if kind == "proc":
        pid, name = info
        return f"[BERHASIL DIBUKA] '{cleaned}' dibuka lewat {route_used}; proses baru terdeteksi: {name} (PID {pid})."
    _hwnd, pid, title = info
    return (
        f"[BERHASIL DIBUKA] '{cleaned}' dibuka lewat {route_used}; jendela '{_short_title(title)}' "
        f"terdeteksi (PID {pid})."
    )


# ---------------------------------------------------------------------------
# Tool untuk LlmAgent
# ---------------------------------------------------------------------------
def buka_aplikasi(nama_aplikasi: str) -> str:
    """
    Membuka aplikasi desktop Windows 11 di laptop pengguna (contoh: Notepad, Calculator,
    VS Code, Spotify, Discord, WhatsApp, File Explorer, Word, Excel). Jika aplikasi sudah
    berjalan, jendelanya diangkat ke depan; jika belum, aplikasi diluncurkan lalu hasilnya
    diverifikasi (berhasil / belum terkonfirmasi / tidak ditemukan).

    Gunakan tool ini HANYA untuk membuka aplikasi desktop Windows. JANGAN gunakan untuk
    membuka situs web, mencari berita/cuaca, atau memutar YouTube — untuk itu gunakan
    `putar_youtube`, `cari_web`, atau `jalankan_tugas_browser`.

    Tulis nama LENGKAP aplikasi, bukan singkatan 2 huruf (contoh: "WhatsApp" bukan "wp",
    "Visual Studio Code" bukan "vsc").

    Args:
        nama_aplikasi: Nama lengkap aplikasi desktop yang ingin dibuka (tanpa path atau perintah).

    Returns:
        Status singkat berawalan [BERHASIL DIBUKA], [SUDAH BERJALAN], [BELUM TERKONFIRMASI],
        [TIDAK DITEMUKAN], atau [ERROR].
    """
    if sys.platform != "win32":
        return "[ERROR] Tool buka_aplikasi hanya mendukung Windows."
    if psutil is None or win32gui is None or win32process is None or win32con is None:
        return "[ERROR] Dependensi belum terpasang. Jalankan: pip install psutil pywin32"

    cleaned, reason = _validate_input(nama_aplikasi)
    if cleaned is None:
        return f"[DITOLAK] {reason}"

    try:
        return _open_application(cleaned)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[APP LAUNCHER] Error tak terduga saat membuka '%s': %s", cleaned, exc)
        return f"[ERROR] Gagal membuka '{cleaned}': {exc.__class__.__name__}: {exc}"


TOOLS = [buka_aplikasi]
