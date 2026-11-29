import os
from playwright.sync_api import sync_playwright

# Folder tempat menyimpan cookies & session login
PROFILE_DIR = os.path.abspath("browser_profile")

def login_manual():
    print("Membuka browser untuk login BINUSMAYA...")
    with sync_playwright() as p:
        # Membuka Google Chrome sistem dengan profil persisten (headless=False agar jendela terlihat)
        browser = p.chromium.launch_persistent_context(
            user_data_dir=PROFILE_DIR,
            channel="chrome",
            headless=False,
            viewport={"width": 1280, "height": 800},
            args=["--disable-blink-features=AutomationControlled"],
            ignore_default_args=["--enable-automation"],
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