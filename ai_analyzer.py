import os
import asyncio
import logging
logging.getLogger("google.adk").setLevel(logging.CRITICAL)
from pathlib import Path
from dotenv import load_dotenv
from docx import Document
from pptx import Presentation
from winotify import Notification, audio

from google import genai
from google.genai import types
from google.adk.agents import Agent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService

load_dotenv()

BRIEFS_DIR = Path("./briefs").resolve()
BRIEFS_DIR.mkdir(exist_ok=True)

genai_client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

# Urutan prioritas model: jika model pertama 503 (padat), otomatis pindah ke berikutnya
MODEL_PRIORITY = [
    "gemini-4-hydrogen",        # Otak Cloud utama untuk fallback agentic & /deep
    "gemini-3.5-flash-lite",    # Cadangan 1: terbukti stabil & cepat di Free Tier
    "gemini-flash-lite-latest", # Cadangan 2
    "gemini-3.8-flash",         # Cadangan 3 (non-lite)
    "gemini-3.7-flash",         # Cadangan 4 (non-lite)
]

SYSTEM_INSTRUCTION = """
Kamu adalah asisten akademik pribadi untuk mahasiswa Computer Science BINUS University.
Tugasmu adalah menganalisis instruksi dosen dari LMS BINUSMAYA beserta seluruh lampiran file (PDF, Word, PPT, Gambar/Foto soal) menjadi ringkasan dalam bahasa Indonesia yang natural, hangat, to-the-point, dan mudah dipindai di layar HP.

Aturan penulisan:
- Langsung masuk ke inti di kalimat pertama tanpa pembukaan kaku seperti "Berikut adalah hasil analisis..." atau "Berdasarkan materi yang diberikan...".
- Hindari dinding teks panjang serta hindari label penutup kaku seperti "Kesimpulan:" atau "Catatan Tambahan:".
- Gunakan struktur ringkas berikut:
  **Judul / Mata Kuliah**
  Sebutkan nama mata kuliah dan jenis aktivitas (Tugas/Forum/Materi) dalam 1 baris jelas.

  **Inti Tugas / Pertanyaan Forum**
  Rangkum singkat inti soal, pertanyaan diskusi, atau topik utama yang diminta dosen.

  **Yang Perlu Kamu Lakukan**
  - Poin-poin langkah atau syarat teknis (bahasa pemrograman, format file, aturan penamaan, hal wajib) dalam bullet singkat dan padat.

  **Batas Waktu**
  Cantumkan tenggat pengumpulan bila tertera (lewati bagian ini bila memang tidak ada keterangan deadline).
"""


def extract_office_text(file_path: Path) -> str:
    """Mengekstrak teks dari file Word (.docx) atau PowerPoint (.pptx)."""
    ext = file_path.suffix.lower()
    text_parts = []
    try:
        if ext == ".docx":
            doc = Document(str(file_path))
            for para in doc.paragraphs:
                if para.text.strip():
                    text_parts.append(para.text)
            for table in doc.tables:
                for row in table.rows:
                    text_parts.append(" | ".join(cell.text.strip() for cell in row.cells))
        elif ext == ".pptx":
            prs = Presentation(str(file_path))
            for idx, slide in enumerate(prs.slides, 1):
                slide_texts = [
                    shape.text.strip()
                    for shape in slide.shapes
                    if hasattr(shape, "text") and shape.text.strip()
                ]
                if slide_texts:
                    text_parts.append(f"[Slide {idx}]\n" + "\n".join(slide_texts))
    except Exception as e:
        return f"[Gagal membaca {file_path.name}: {e}]"

    return "\n".join(text_parts)


def send_windows_notification(title: str, message: str, folder_to_open: str | None = None):
    """Memunculkan pop-up notifikasi native Windows 11 yang aman dari karakter khusus."""
    def clean_xml(text: str) -> str:
        for ch in ["'", '"', "&", "<", ">"]:
            text = text.replace(ch, "")
        return text.strip()

    toast = Notification(
        app_id="BINUSMAYA AI Agent",
        title=clean_xml(title)[:60],
        msg=clean_xml(message)[:200],
        duration="long"
    )
    toast.set_audio(audio.Default, loop=False)

    if folder_to_open:
        folder_uri = Path(folder_to_open).resolve().as_uri()
        toast.add_actions(label="Buka Folder Materi", launch=folder_uri)
    toast.add_actions(label="Buka NotebookLM", launch="https://notebooklm.google.com")
    toast.show()


async def analyze_task_with_adk(task_data: dict) -> Path | None:
    """Memproses teks + lampiran tugas memakai Google ADK dengan fallback model otomatis."""
    title = task_data["title"]
    instruction = task_data["instruction"]
    files = [Path(f) for f in task_data.get("files", [])]

    print(f"\n[AI AGENT] Sedang menganalisis: {title[:60]}...")

    content_parts = [
        types.Part.from_text(text=f"JUDUL NOTIFIKASI LMS:\n{title}\n\nTEKS HALAMAN LMS:\n{instruction}")
    ]
    uploaded_gemini_files = []

    for f_path in files:
        if not f_path.exists():
            continue
        ext = f_path.suffix.lower()

        if ext in {".docx", ".pptx"}:
            extracted = extract_office_text(f_path)
            content_parts.append(
                types.Part.from_text(text=f"\n--- ISI FILE {f_path.name} ---\n{extracted}")
            )
        elif ext in {".pdf", ".png", ".jpg", ".jpeg", ".webp"}:
            print(f"   -> Mengunggah {f_path.name} ke Gemini Multimodal...")
            uploaded = genai_client.files.upload(file=str(f_path))
            uploaded_gemini_files.append(uploaded)
            content_parts.append(
                types.Part.from_uri(
                    file_uri=uploaded.uri,
                    mime_type=uploaded.mime_type
                )
            )

    final_response = ""
    for model_name in MODEL_PRIORITY:
        try:
            print(f"   -> Mencoba analisis dengan model: {model_name}...")
            agent = Agent(
                name="binus_academic_analyzer",
                model=model_name,
                description="Asisten AI akademik mahasiswa Computer Science BINUS.",
                instruction=SYSTEM_INSTRUCTION
            )
            session_service = InMemorySessionService()
            session = await session_service.create_session(
                app_name="binusmaya_agent",
                user_id="giyas",
                session_id=f"session_{os.urandom(4).hex()}"
            )
            runner = Runner(
                agent=agent,
                app_name="binusmaya_agent",
                session_service=session_service
            )

            user_message = types.Content(role="user", parts=content_parts)
            async for event in runner.run_async(user_id="giyas", session_id=session.id, new_message=user_message):
                if event.is_final_response() and event.content and event.content.parts:
                    final_response = event.content.parts[0].text

            if final_response:
                print(f"   -> Berhasil dianalisis menggunakan {model_name}!")
                break
        except Exception as e:
            print(f"   [WARNING] Model {model_name} gagal/padat ({e.__class__.__name__}), jeda 4 detik lalu coba cadangan...")
            await asyncio.sleep(4)

    # Hapus file sementara dari server cloud Gemini
    for uf in uploaded_gemini_files:
        try:
            genai_client.files.delete(name=uf.name)
        except Exception:
            pass

    if not final_response:
        print("   [ERROR] Semua model sedang padat. Analisis akan dicoba lagi pada siklus berikutnya.")
        return None

    # Simpan hasil analisis ke folder lokal
    if files:
        output_folder = files[0].parent
    else:
        safe_name = "".join(c for c in title[:50] if c.isalnum() or c in (" ", "-", "_")).strip()
        output_folder = BRIEFS_DIR / (safe_name or "Tugas_Baru")
        output_folder.mkdir(parents=True, exist_ok=True)

    brief_path = output_folder / "BRIEF_ANALISIS_AI.md"
    brief_path.write_text(final_response, encoding="utf-8")
    print(f"   [SELESAI] Brief analisis tersimpan di: {brief_path}")

    # Munculkan Notifikasi Desktop Windows
    send_windows_notification(
        title="Tugas / Materi Baru BINUSMAYA",
        message=f"{title[:90]}\nKlik untuk buka folder materi & prompt siap pakai.",
        folder_to_open=str(output_folder)
    )
    return brief_path