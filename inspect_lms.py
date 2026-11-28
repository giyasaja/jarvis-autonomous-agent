from pathlib import Path
from playwright.sync_api import sync_playwright

PROFILE_DIR = Path("./browser_profile").resolve()

with sync_playwright() as p:
    context = p.chromium.launch_persistent_context(
        user_data_dir=str(PROFILE_DIR),
        headless=False
    )
    page = context.pages[0]
    page.goto("https://lms.binus.ac.id/lms/dashboard", wait_until="domcontentloaded", timeout=60000)
    
    # Berhenti di halaman Dashboard dengan Playwright Inspector aktif
    page.pause()