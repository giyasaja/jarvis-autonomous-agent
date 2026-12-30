import os
import re
import threading
import zipfile
from pathlib import Path
from playwright.sync_api import sync_playwright
from database import init_db, is_item_new, mark_item_seen, check_schedule_change

PROFILE_DIR = os.path.abspath("browser_profile")
BROWSER_PROFILE_LOCK = threading.Lock()
DOWNLOAD_DIR = Path("./downloads").resolve()

def sanitize_filename(name: str) -> str:
    """Membersihkan karakter ilegal dan membatasi panjang nama folder di Windows."""
    clean = re.sub(r'[\\/*?:"<>|\n\r\t]', " ", name)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean[:80] if clean else "Tanpa_Judul"

def _strip_countdown(text: str) -> str:
    """
    Menghapus token hitung mundur waktu dari string jadwal sebelum dibandingkan
    ke database, agar pergeseran hitung mundur per jam (mis. '2d 18h' → '2d 17h')
    tidak dianggap sebagai perubahan jadwal kelas.

    Pola yang dihapus (kombinasi apa pun dari d/h/m yang berdiri sendiri sebagai token):
      contoh: '2d 18h', '45m', '3h', '1d', '2d 18h 5m', dll.

    Karakter ruang kelas, mode F2F/Online, dan jam kuliah (HH:MM) TIDAK disentuh.
    """
    # Hapus token berupa angka diikuti huruf satuan waktu (d, h, m) —
    # hanya jika dikelilingi word-boundary agar '10:30' atau 'Room101' aman.
    stripped = re.sub(r"\b\d+[dhm]\b", "", text)
    # Bersihkan spasi ganda yang tersisa setelah token dihapus
    stripped = re.sub(r"\s{2,}", " ", stripped).strip()
    # Bersihkan sisa separator " | " yang kini bisa jadi kosong atau "  | "
    stripped = re.sub(r"\s*\|\s*", " | ", stripped)
    # Hapus segment kosong hasil pembersihan (mis. " |  | ")
    segments = [s.strip() for s in stripped.split(" | ") if s.strip()]
    return " | ".join(segments)


def check_upcoming_class(page):
    """Mengecek kotak Upcoming Class dan mendeteksi perubahan jadwal mendadak."""
    print("\n--- [1] Mengecek Upcoming Class ---")
    heading = page.get_by_text("Upcoming Class", exact=True)
    heading.wait_for(state="visible", timeout=15000)

    upcoming_card = heading.locator("..").locator("..")
    raw_text = upcoming_card.inner_text()

    lines = [line.strip() for line in raw_text.split("\n") if line.strip()]
    clean_lines = []
    capture = False
    for line in lines:
        if line == "Upcoming Class":
            capture = True
            continue
        if "Course Progress" in line:
            break
        # Buang baris yang SELURUHNYA berisi format hitung mundur "Xh Ym"
        if capture and not re.match(r"^\d+h\s*\d+m$", line):
            clean_lines.append(line)

    schedule_summary = " | ".join(clean_lines)
    print(f"Jadwal Terdekat: {schedule_summary}")

    if schedule_summary:
        # Bersihkan semua token hitung mundur (2d, 18h, 45m, dll.) dari string
        # yang akan dibandingkan ke DB — tampilan terminal TIDAK diubah.
        schedule_for_db = _strip_countdown(schedule_summary)
        print(f"Jadwal (untuk DB, tanpa hitung mundur): {schedule_for_db}")

        alert = check_schedule_change("upcoming_class", "Upcoming Class", schedule_for_db, "Dashboard")
        if alert:
            print(f"[NOTIFIKASI JADWAL BERUBAH] {alert}")
            return alert
    return None

def extract_if_zip(file_path: Path, target_folder: Path) -> list[Path]:
    """Jika file yang diunduh berupa .zip, otomatis ekstrak isinya."""
    if file_path.suffix.lower() != ".zip":
        return [file_path]
    
    extracted_files = []
    extract_dir = target_folder / file_path.stem
    extract_dir.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            zf.extractall(extract_dir)
            for item in extract_dir.rglob("*"):
                if item.is_file():
                    extracted_files.append(item)
        print(f"      [UNZIP] {file_path.name} diekstrak ({len(extracted_files)} file)")
    except Exception as e:
        print(f"      [WARNING] Gagal ekstrak ZIP {file_path.name}: {e}")
        return [file_path]
    return extracted_files

def download_all_attachments(target_page, folder_name: str) -> list[Path]:
    """Meng-scroll dan mengklik semua ikon download (#Oval-Copy-55) di halaman detail."""
    saved_files = []
    target_page.wait_for_timeout(2500)
    
    # Scroll perlahan ke bawah agar elemen lazy-load / di luar viewport muncul
    target_page.mouse.wheel(0, 800)
    target_page.wait_for_timeout(1000)

    download_icons = target_page.locator("#Oval-Copy-55").all()
    if not download_icons:
        print("   -> Tidak ada file lampiran untuk diunduh.")
        return saved_files

    target_folder = DOWNLOAD_DIR / sanitize_filename(folder_name)
    target_folder.mkdir(parents=True, exist_ok=True)
    print(f"   -> Ditemukan {len(download_icons)} lampiran. Mengunduh ke: {target_folder}")

    for idx, icon in enumerate(download_icons):
        try:
            with target_page.expect_download(timeout=5000) as download_info:
                icon.dispatch_event("click")
            download = download_info.value
            file_path = target_folder / download.suggested_filename
            download.save_as(str(file_path))
            print(f"      [BERHASIL] {download.suggested_filename}")
            
            final_files = extract_if_zip(file_path, target_folder)
            saved_files.extend(final_files)
        except Exception as e:
            print(f"      [GAGAL] Lampiran #{idx+1} gagal diunduh: {e}")
    return saved_files

def extract_task_detail(target_page) -> str:
    """Mengambil seluruh teks instruksi dari halaman detail tugas/forum."""
    target_page.wait_for_load_state("domcontentloaded")
    target_page.wait_for_timeout(2000)
    
    body_text = target_page.locator("body").inner_text()
    lines = [line.strip() for line in body_text.split("\n") if line.strip()]
    
    ignored_menus = {
        "BINUSMAYA", "LEARNING MANAGEMENT SYSTEM", "Role", "CHANGE", "Student",
        "Dashboard", "Courses", "Forum", "Assessment", "Gradebook", "Attendance",
        "Schedule", "Announcement"
    }
    filtered_lines = [l for l in lines if l not in ignored_menus and not l.startswith("© 2026")]
    return "\n".join(filtered_lines)

def check_notifications_and_tasks(context, page) -> list[dict]:
    """Membuka lonceng notifikasi, menyaring tugas/forum baru, & mengunduh lampiran."""
    print("\n--- [2] Mengecek Lonceng Notifikasi ---")
    header = page.locator("#defaultHeader")
    if header.get_by_text("+").count() > 0:
        header.get_by_text("+").click()
    else:
        header.locator("img, svg").nth(-2).click()

    page.wait_for_timeout(2500)
    
    notif_rows = page.locator(".w-100:has(> .C--avatar)").all()
    total_found = len(notif_rows)
    print(f"Ditemukan {total_found} item di daftar notifikasi awal.")

    new_tasks_collected = []
    max_check = min(total_found, 6)

    for i in range(max_check):
        rows = page.locator(".w-100:has(> .C--avatar)")
        if rows.count() == 0:
            if header.get_by_text("+").count() > 0:
                header.get_by_text("+").click()
            else:
                header.locator("img, svg").nth(-2).click()
            page.wait_for_timeout(2000)
            rows = page.locator(".w-100:has(> .C--avatar)")

        current_row = rows.nth(i)
        notif_text = " ".join(current_row.inner_text().split())
        item_id = f"notif_{sanitize_filename(notif_text[:75])}"

        if not is_item_new(item_id):
            print(f"  [{i+1}] (SUDAH DIPROSES) {notif_text[:65]}...")
            continue

        # FILTER: Abaikan notifikasi pengingat kelas 'In 30 minutes your class...'
        if "in 30 minutes your class" in notif_text.lower():
            print(f"  [{i+1}] (DIABAIKAN - Pengingat Kelas) {notif_text[:65]}...")
            mark_item_seen(item_id, "class_reminder", "Schedule", notif_text[:100])
            continue

        print(f"\n  [{i+1}] [TUGAS / FORUM BARU] {notif_text}")
        
        detail_page = page
        opened_new_tab = False
        try:
            with context.expect_page(timeout=4000) as new_page_info:
                current_row.locator(".C--avatar").click()
            detail_page = new_page_info.value
            opened_new_tab = True
        except Exception:
            pass

        instruction_text = extract_task_detail(detail_page)
        downloaded_files = download_all_attachments(detail_page, notif_text[:50])

        mark_item_seen(item_id, "task_or_forum", "BINUSMAYA LMS", notif_text[:100])

        new_tasks_collected.append({
            "title": notif_text[:100],
            "instruction": instruction_text,
            "files": [str(f) for f in downloaded_files]
        })

        if opened_new_tab:
            detail_page.close()
        else:
            page.goto("https://lms.binus.ac.id/lms/dashboard", wait_until="domcontentloaded", timeout=60000)
            page.get_by_text("Upcoming Class", exact=True).wait_for(state="visible", timeout=20000)

    return new_tasks_collected

def run_watcher():
    init_db()
    DOWNLOAD_DIR.mkdir(exist_ok=True)

    with BROWSER_PROFILE_LOCK:
        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=PROFILE_DIR,
                channel="chrome",
                headless=True,
                accept_downloads=True,
                args=["--disable-blink-features=AutomationControlled"],
                ignore_default_args=["--enable-automation"],
            )
            try:
                page = context.pages[0]

                print("Membuka LMS Dashboard...")
                page.goto("https://lms.binus.ac.id/lms/dashboard", wait_until="domcontentloaded", timeout=60000)

                if "login.microsoftonline.com" in page.url:
                    print("[ALERT] Session habis! Jalankan ulang python auth.py")
                    return

                page.get_by_text("Upcoming Class", exact=True).wait_for(state="visible", timeout=30000)

                schedule_alert = check_upcoming_class(page)
                new_tasks = check_notifications_and_tasks(context, page)

                print(f"\n=== RINGKASAN SIKLUS INI ===")
                print(f"Perubahan Jadwal : {'ADA' if schedule_alert else 'Tidak ada'}")
                print(f"Tugas/Forum Baru : {len(new_tasks)} item diproses")

                return {"schedule_alert": schedule_alert, "new_tasks": new_tasks}
            finally:
                context.close()

if __name__ == "__main__":
    run_watcher()