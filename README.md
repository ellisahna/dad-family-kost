# 🏠 Website Kos "Dad Family Kos"

> **Media Informasi, Ketersediaan Kamar, dan Pemesanan (Booking) Digital Kos Dad Family**  
> Proyek Manajemen Proyek Sistem Informasi / Bisnis Digital — Semester 5

---

## 📌 Tentang Proyek

Website **Dad Family Kos** dirancang sebagai platform informasi dan pemasaran digital yang memudahkan calon penghuni untuk:
- Mengetahui informasi tipe kamar, harga sewa, dan fasilitas yang tersedia.
- Memeriksa status ketersediaan kamar secara *real-time* (Tersedia, Dipesan, atau Terisi).
- Melihat dokumentasi foto dan video lingkungan kos.
- Menemukan lokasi kos yang terintegrasi langsung dengan **Google Maps**.
- Melakukan pemesanan (*booking*) kamar secara langsung dan menghubungi pemilik/pengelola kos.

---

## 🚀 Panduan Menjalankan Proyek Secara Lokal (*Localhost*)

Pilih salah satu cara di bawah ini yang paling sesuai dengan peralatan (*tools*) yang Anda gunakan di komputer lokal:

### 🔹 Metode 1: Menggunakan Ekstensi VS Code *Live Server* (Direkomendasikan)
Metode ini paling cepat dan praktis jika proyek menggunakan HTML, CSS, dan JavaScript.

1. Buka folder proyek di **Visual Studio Code**:
   - Buka VS Code.
   - Pilih menu **File** > **Open Folder...** > arahkan ke folder `dad-family-kost`.
2. Pasang ekstensi **Live Server**:
   - Klik ikon *Extensions* di bilah samping kiri (atau tekan `Ctrl + Shift + X`).
   - Cari ekstensi bernama **"Live Server"** (oleh Ritwick Dey) lalu klik **Install**.
3. Jalankan server:
   - Buka file `index.html`.
   - Klik kanan pada editor dan pilih **"Open with Live Server"**, atau klik tombol **"Go Live"** di pojok kanan bawah jendela VS Code.
4. Website akan terbuka secara otomatis di browser pada alamat:
   ```
   http://127.0.0.1:5500/
   ```

---

### 🔹 Metode 2: Menggunakan PHP Built-in Server
Metode ini sangat fleksibel dan cocok jika komputer Anda sudah terpasang PHP atau XAMPP.

1. Buka terminal (PowerShell, Command Prompt, atau Git Bash) di dalam folder proyek:
   ```bash
   cd "d:\semester 5\MANAJEMEN PROYEK\dad-family-kost"
   ```
2. Jalankan perintah server bawaan PHP:
   - Jika PHP sudah ada di Environment Variable / PATH:
     ```bash
     php -S localhost:8000
     ```
   - Atau jika menggunakan PHP dari instalasi XAMPP:
     ```bash
     C:\xampp\php\php.exe -S localhost:8000
     ```
3. Buka browser (Chrome, Edge, Firefox) dan akses:
   ```
   http://localhost:8000
   ```
4. Untuk menghentikan server, tekan `Ctrl + C` di terminal.

---

### 🔹 Metode 3: Menggunakan XAMPP (Apache)
Cocok jika proyek dikembangkan dengan script PHP dinamis atau terhubung dengan basis data MySQL.

1. Buka aplikasi **XAMPP Control Panel**.
2. Klik tombol **Start** pada modul **Apache** (dan **MySQL** jika proyek menggunakan database).
3. Pindahkan atau buat *symlink* folder proyek ke dalam direktori `htdocs`:
   - Lokasi folder: `C:\xampp\htdocs\dad-family-kost`
4. Buka browser dan buka tautan berikut:
   ```
   http://localhost/dad-family-kost/
   ```

---

### 🔹 Metode 4: Menggunakan Python (Alternatif Ringan)
Jika Anda memiliki Python yang sudah terpasang:

1. Buka terminal di folder proyek:
   ```bash
   cd "d:\semester 5\MANAJEMEN PROYEK\dad-family-kost"
   ```
2. Jalankan modul HTTP server bawaan Python:
   ```bash
   python -m http.server 8000
   ```
3. Akses website melalui browser di:
   ```
   http://localhost:8000
   ```
4. Tekan `Ctrl + C` untuk menghentikan server.

---

## 📂 Struktur Direktori (Rekomendasi)

```plaintext
dad-family-kost/
│
├── index.html              # Halaman Beranda (Landing Page & Informasi Utama)
├── kamar.html              # Halaman Detail Kamar, Tipe, & Harga
├── fasilitas.html          # Halaman Fasilitas Kos
├── lokasi.html             # Halaman Kontak & Integrasi Google Maps
├── booking.html            # Formulir Pemesanan Kamar Kos
│
├── assets/
│   ├── css/
│   │   └── style.css       # File Styling & Tata Letak
│   ├── js/
│   │   └── main.js         # Interaktivitas & Logika Ketersediaan Kamar
│   └── images/
│       ├── logo/           # Logo Kos Dad Family
│       ├── kamar/          # Foto-foto kamar kos
│       └── fasilitas/      # Foto-foto fasilitas kos
│
└── README.md               # Dokumentasi Proyek & Panduan Menjalankan
```

---

## 🛠️ Fitur Utama Website

| No | Fitur | Deskripsi |
|---|---|---|
| 1 | **Informasi Kos & Kamar** | Menampilkan detail spesifikasi, harga sewa bulanan, dan foto kamar. |
| 2 | **Status Ketersediaan Kamar** | Menandai status kamar: **Tersedia (Kosong)**, **Dipesan**, atau **Terisi**. |
| 3 | **Fasilitas Kos** | Informasi lengkap sarana & prasarana (WiFi, parkir, kamar mandi dalam/luar, dll). |
| 4 | **Peta & Lokasi (Google Maps)** | Peta interaktif penunjuk arah menuju lokasi kos. |
| 5 | **Sistem Booking / Pemesanan** | Form pemesanan yang menghubungkan calon penghuni ke WhatsApp pengelola. |
| 6 | **Responsif & Mobile-Friendly** | Tampilan nyaman diakses melalui smartphone maupun laptop/desktop. |

---

## 👥 Tim Pengembang & Pemangku Kepentingan

- **Project Sponsor:** Sutrisno (Pemilik Kos Dad Family)
- **Project Manager:** Ellisah Nur Awaliyah
- **Repository GitHub:** [https://github.com/ellisahna/dad-family-kost](https://github.com/ellisahna/dad-family-kost)

---

## 📝 Catatan Tambahan

Jika terjadi kendala saat menjalankan secara lokal:
1. Pastikan port (misalnya `8000` atau `5500`) tidak sedang digunakan oleh aplikasi lain. Jika port bentrok, Anda bisa mengganti nomor port (contoh: `php -S localhost:8080`).
2. Pastikan file halaman utama diberi nama `index.html` atau `index.php` agar otomatis dimuat saat membuka alamat *root*.
