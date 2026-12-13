# 🏠 Website DAD Family Kost

> **"Hunian Nyaman Serba Dekat"**  
> Platform Informasi, Video Tour Kamar, Unit Ruko, Autentikasi Owner/Penghuni, & Pengingat Tagihan H-3 Otomatis  
> Kabongan, Susukan, Kec. Comal, Kabupaten Pemalang, Jawa Tengah 52363

---

## 📌 Fitur Utama Sistem

1. **Halaman Home Estetik (Coklat, Cream & Putih):**
   - **3 Karakter Chibi Animasi:** 2 karakter laki-laki & 1 karakter perempuan berjilbab menggunakan SVG kustom + animasi CSS halus yang responsif.
   - **Suara Sambutan Otomatis ("Selamat Datang"):** Mencoba memutar `public/assets/audio/selamat-datang.mp3`, fallback ke Web Speech API Bahasa Indonesia (`id-ID`), aman terhadap kebijakan *autoplay* browser (dilengkapi tombol Mute/Unmute serta pemicu otomatis pada interaksi pertama pengunjung).
   - **Daftar Kamar Kost & Properti Ruko (`Ruko -> Kamar`):** Menampilkan kamar kost serta bangunan **Ruko** dengan daftar unit kamar di dalamnya.
   - **Tautan Akun TikTok Review:** Bagian CTA khusus & tautan di footer yang mengarah ke akun TikTok review properti.
2. **Halaman Detail Kamar dengan Pemutar Video (`room.html`):**
   - Menampilkan pemutar video HTML5 (`<video controls>`) sebagai media utama, lengkap dengan kontrol play/pause dan fallback/placeholder jika file `.mp4` belum diunggah.
3. **Autentikasi & Dashboard Khusus Owner (`/owner`):**
   - Halaman `/owner` & endpoint `/api/owner/*` dilindungi cookie sesi bertanda tangan HMAC + otorisasi role (`owner`). Pengguna biasa (`customer`) otomatis ditolak (`403`) atau diarahkan ke `/login`.
   - Owner dapat mengelola Kamar Kost, Ruko & kamar di dalamnya, link video, data penghuni, tanggal masuk, status pembayaran, pengingat H-3, booking masuk, dan URL TikTok.
4. **Sistem Pengingat Pembayaran Otomatis (H-3):**
   - Menghitung jatuh tempo bulanan otomatis dari tanggal masuk penghuni.
   - Memicu pengingat otomatis **3 hari sebelum jatuh tempo (H-3)** via scheduler di backend (`app.py`) maupun skrip cron (`cron_reminders.py`).
   - Terintegrasi dengan notifikasi **In-App** (Dashboard Penghuni `/tenant`) dan **WhatsApp** (otomatis via **Fonnte** maupun tombol **WA Manual** 1-klik di Dashboard Owner).

---

## 💰 Daftar Tipe & Harga Kamar Kos serta Ruko

1. **Kos Kosongan (`Kamar 1`) — Rp 600.000 / bulan**
   - Kamar tanpa furnitur, kamar mandi dalam, akses tempat dapur.
2. **Kos Isian (`Kamar 2 & 3`) — Rp 750.000 / bulan**
   - Spring bed, kipas angin, meja dan kursi, lemari, kamar mandi dalam, akses tempat dapur.
3. **Kos dengan AC (`Kamar 4 & 5`) — Rp 1.000.000 / bulan**
   - Fasilitas AC, kamar mandi dalam, akses tempat dapur.
4. **Type Ruko (`Unit Nomor 1`) — Rp 1.200.000 / bulan**
   - Unit nomor 1 merupakan ruko dengan area usaha depan dan kamar tidur pribadi di dalamnya.

---

## 🗄️ Struktur Database SQLite (`dad_family_kost.db`)

- `users`: akun pengguna (`owner` dan `customer`) dengan password hash `PBKDF2-HMAC-SHA256`.
- `rukos`: daftar properti Ruko (`name`, `address`, `floor_info`, `video_url`, `status`).
- `rooms`: daftar unit kamar dengan `property_type` (`'kost'` | `'ruko'`) dan relasi `ruko_id -> rukos.id`.
- `tenancies`: catatan penghuni aktif (`room_id`, `user_id`, `check_in_date`, `next_due_date`, `monthly_rent`, `payment_status`).
- `bookings`: data permintaan pemesanan/survey dari pengunjung.
- `notifications`: log notifikasi (`in_app`, `whatsapp`) termasuk status pengingat H-3.
- `settings`: pengaturan URL TikTok dan nomor WhatsApp Owner.

---

## 🚀 Cara Menjalankan Aplikasi Secara Lokal

### 1. Jalankan Server Full-Stack (Direkomendasikan)
Pastikan Python 3 sudah terpasang, lalu jalankan di terminal:

```powershell
cd "d:\semester 5\MANAJEMEN PROYEK\dad-family-kost"
python app.py
```

Setelah berjalan, buka browser dan akses:
- **Halaman Utama (Home):** `http://127.0.0.1:8000`
- **Halaman Login / Daftar:** `http://127.0.0.1:8000/login`
- **Dashboard Khusus Owner:** `http://127.0.0.1:8000/owner`
- **Dashboard Penghuni:** `http://127.0.0.1:8000/tenant`

### Akun Login Default
| Role | Username | Password | Akses |
|---|---|---|---|
| **Owner** | `owner` | `owner123` | Penuh (`/owner` & seluruh manajemen data) |
| **Penghuni (Demo H-3)** | `budi` | `budi123` | Dashboard penghuni (`/tenant`), ditolak di `/owner` |

### 2. Menjalankan Cron Job Pengingat H-3 Secara Manual / Terjadwal
Selain berjalan otomatis di latar belakang saat `app.py` aktif, Anda dapat menjalankan pengecekan H-3 lewat Windows Task Scheduler atau cron:

```powershell
python cron_reminders.py
```

### 3. Mengaktifkan Integrasi WhatsApp Otomatis (Fonnte)
Edit file `config.json` (atau langsung isi melalui **Dashboard Owner -> Booking & Pengaturan**):
- Isi `fonnte.api_token` dengan token dari dashboard Fonnte dan ubah `fonnte.enabled` menjadi `true`.

---

## 📁 Aset Manual yang Perlu Disiapkan (`public/assets/`)

Silakan masukkan file aset Anda ke dalam folder berikut:

1. **Suara Sambutan (`public/assets/audio/`):**
   - `public/assets/audio/selamat-datang.mp3` *(opsional — jika belum ada, otomatis memakai suara Bahasa Indonesia bawaan browser)*.
2. **Video Tour Kamar & Ruko (`public/assets/videos/`):**
   - `kamar-1.mp4` s.d. `kamar-6.mp4` (untuk Kamar Kost 1–6)
   - `ruko-1.mp4` (untuk bangunan Ruko)
   - `ruko-1-kamar-1.mp4`, `ruko-1-kamar-2.mp4`, `ruko-1-kamar-3.mp4` (untuk unit kamar di dalam Ruko)
3. **Link TikTok Asli:**
   - Ganti URL placeholder `https://www.tiktok.com/@dadfamilykost` di `config.json`, atau langsung ubah melalui **Dashboard Owner -> Pengaturan**.

---

## 🧪 Menjalankan Pengujian Otomatis

```powershell
python -m unittest discover -s tests -v
```
