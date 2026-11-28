from pathlib import Path
from playwright.sync_api import sync_playwright

# Folder tempat menyimpan cookies & session login
PROFILE_DIR = Path("./browser_profile").resolve()

def login_manual():
    print("Membuka browser untuk login BINUSMAYA...")
    with sync_playwright() as p:
        # Membuka browser dengan profil persisten (headless=False agar jendela terlihat)
        browser = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=False,
            viewport={"width": 1280, "height": 800}
        )
        
        page = browser.pages[0]
        page.goto("https://binusmaya.binus.ac.id")
        
        print("\n=== INSTRUKSI ===")
        print("1. Silakan login menggunakan akun Microsoft BINUS kamu di jendela browser.")
        print("2. Tunggu sampai halaman utama / Dashboard BINUSMAYA terbuka penuh.")
        input("3. Jika sudah masuk dashboard, kembali ke sini dan tekan tombol ENTER...")
        
        browser.close()
        print(f"Berhasil! Session login tersimpan di folder: {PROFILE_DIR}")

if __name__ == "__main__":
    login_manual()