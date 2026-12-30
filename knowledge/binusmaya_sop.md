# SOP Referensi BINUSMAYA LMS

Panduan ringkas bagi AI Agent untuk membaca struktur halaman, menyaring data akademik, dan menyusun laporan BINUSMAYA LMS secara akurat.

---

## 1. Struktur Menu Sidebar BINUSMAYA
- **Dashboard**: Ringkasan aktivitas terbaru, jadwal terdekat, serta pintasan notifikasi/tugas.
- **Courses**: Daftar mata kuliah aktif per semester beserta materi sesi (*learning resources*), silabus, dan aktivitas kelas.
- **Forum**: Diskusi kelas per sesi antara dosen dan mahasiswa (sering menjadi komponen nilai keaktifan).
- **Assessment**: Daftar tugas individu/kelompok, kuis, proyek, dan status pengumpulannya.
- **Gradebook**: Rekap nilai komponen perkuliahan (`LEC`/`LAB`), bobot, dan progres evaluasi per mata kuliah.
- **Attendance**: Catatan presensi per mata kuliah yang terpisah antara sesi teori dan praktikum.
- **Schedule**: Jadwal kuliah aktif (`F2F / Onsite` maupun `Online / Vicon`), tanggal, jam, ruang, dan kode kelas.
- **Announcement**: Pengumuman resmi akademik, perubahan jadwal, ujian, atau informasi dari program studi/kampus.

---

## 2. Aturan Membaca `Assessment`
- **WAJIB periksa dua tab**: **`LAB`** dan **`LEC`** setiap kali memeriksa tugas.
- Jika kartu mata kuliah bertuliskan **"There is no assessment to be done"**, anggap mata kuliah tersebut **aman/kosong** — **JANGAN** diulang satu per satu dalam daftar tugas (cukup rangkum singkat bila semua kosong).
- Untuk setiap kartu dengan assessment aktif, ekstrak lengkap 5 data berikut:
  1. **Nama Mata Kuliah**
  2. **Kode Kelas** (mis. `LB20`, `COMP6365004`)
  3. **Judul Assessment**
  4. **Deadline** (tanggal & jam)
  5. **Status Pengumpulan** (`Submitted` / `Not Submitted`)
- Prioritaskan item berstatus `Not Submitted` yang tenggat waktunya paling dekat.

---

## 3. Aturan Membaca `Forum` (Deteksi Pengerjaan)
- Bedakan dengan jelas antara **thread/topik buatan dosen** dan **status balasan mahasiswa**.
- Jika mahasiswa **sudah membalas** thread tersebut, **JANGAN** masukkan ke daftar **"Forum Belum Dikerjakan"** (abaikan dari daftar tunggakan, atau tandai **Selesai / Sudah Dibalas** jika pengguna menanyakan detail forum tersebut).
- Masukkan ke daftar tunggakan hanya thread aktif yang **belum dibalas mahasiswa**, dan urutkan dari yang paling mendekati **tenggat waktu (deadline)**.

---

## 4. Aturan & Rumus `Attendance` (Jatah Bolos)
- **Wajib pisahkan** perhitungan presensi **`LEC`** dan **`LAB`** (masing-masing punya jatah absen independen).
- **Klasifikasi Batas Maksimal Absen per Semester:**
  - **Matkul 1 sesi/pertemuan** (biasanya 13 sesi/semester):
    - Maksimal bolos/absen F2F: **2 kali**.
    - Kuota Virtual Class (Vicon): **2 kali**.
  - **Matkul 2 sesi/pertemuan** (biasanya 26 sesi/semester, 2x lipat):
    - Maksimal bolos/absen F2F: **4 kali** *(JANGAN pakai rumus 20% yang menghasilkan 5)*.
    - Kuota Virtual Class (Vicon): **4 kali**.
- **Cara Hitung:**
  - `Sudah_Absen = Total_Sesi_Terlaksana - Jumlah_Hadir` *(atau baca langsung angka ketidakhadiran/absent yang tampil di layar)*.
  - `Sisa_Jatah_Bolos = Maks_Absen - Sudah_Absen`.
  - Jika halaman `Attendance` menampilkan rincian kehadiran Virtual Class secara terpisah, hitung juga sisa kuota Virtual Class-nya secara terpisah.
- **Peringatan Khusus:** Jika `Sisa_Jatah_Bolos <= 1` pada komponen mana pun (`LEC` atau `LAB`), wajib tampilkan peringatan tegas (mis. `⚠️ KRITIS: sisa jatah bolos tinggal 1x / 0x lagi, wajib hadir di sesi berikutnya`).

## 5. Aturan `Schedule` & `Virtual Class` (Vicon)
- **Kelas `F2F / Onsite`**: Wajib tampilkan **jam**, **ruang**, dan **kampus/gedung** (serta nama mata kuliah & kode kelas).
- **Kelas `Online / Vicon`**: Jelaskan jadwal **jam** sesi serta arahkan akses ke **menu sesi terkait / tautan meeting (Vicon/Zoom)** yang tersedia di dalam halaman sesi LMS BINUSMAYA.

---

## 6. Standar Format Laporan Telegram & Fallback BINUS Support
- **Standar Kartu Ringkas (*Compact Dashboard*)**:
  - Setiap laporan **Assessment**, **Attendance**, dan **Forum** ke Telegram **WAJIB** menggunakan format kartu ringkas ber-emoji dan bullet `•` berikut sebagai standar baku:

    ```text
    📌 **LMS BINUSMAYA — [N] TUGAS AKTIF**

    ⚠️ **Perlu Dikumpulkan (LEC/LAB)**
    • **[Nama Matkul]** — [X] tugas

    ✅ **Aman (*All Done*)**
    • **LEC:** [Daftar singkat nama matkul aman, pisahkan koma, boleh disingkat mis. CB Agama, Comp. Physics, OOP]
    • **LAB:** [Semua praktikum aman / daftar singkat]

    *Cek detail & deadline di BINUSMAYA.*
    ```

  - **Aturan Ketat**:
    - **DILARANG** menulis paragraf pembuka di atas `📌` serta **TANPA** prefix log sistem (`[NOTIFIKASI...]`, `[LMS WATCHER]`).
    - **DILARANG** mencantumkan kode mata kuliah (`COMP6365004`, `LB20`, dll.) atau terjemahan Inggris dalam kurung seperti `(*needs to be submitted*)`.
    - Terapkan format bullet `•` yang sama ringkasnya untuk **Attendance** (`📌 **PRESENSI BINUSMAYA**`, `⚠️ **Kritis / Perlu Perhatian**`, `✅ **Aman**`) dan **Forum** (`📌 **FORUM BINUSMAYA — [N] BELUM DIBALAS**`).
    - **DILARANG** menampilkan log mentah scraper, string mentah bertanda `|`, potongan HTML/JSON, atau dump teks debug ke balasan Telegram.
- **Fallback Prosedur Teknis Resmi**:
  - Jika pengguna menanyakan prosedur teknis/administratif di luar SOP ini (misalnya cara pengajuan izin sakit, akses rekaman Vicon, kendala SSO/akun, atau aturan kampus terbaru), arahkan pencarian ke sumber resmi menggunakan tool `cari_web` dengan kueri berawalan `site:support.binus.ac.id`.
