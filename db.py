"""Database schema, seeding, auth helpers, and monthly due-date logic for DAD Family Kost."""

import calendar
import datetime
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import tempfile

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
IS_VERCEL = bool(os.environ.get("VERCEL") or os.environ.get("VERCEL_ENV"))
DEFAULT_DB_PATH = (
    os.path.join(tempfile.gettempdir(), "dad_family_kost.db")
    if IS_VERCEL
    else os.path.join(BASE_DIR, "dad_family_kost.db")
)
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")


def load_config(config_path: str = CONFIG_PATH) -> dict:
    """Load configuration from config.json with safe defaults."""
    defaults = {
        "app_name": "DAD Family Kost",
        "owner_whatsapp": "6282313736013",
        "tiktok_url": "https://www.tiktok.com/@dadfamilykost?_r=1&_t=ZS-9BxE8U5ulUn",
        "fonnte": {
            "enabled": False,
            "api_url": "https://api.fonnte.com/send",
            "api_token": "",
        },
        "reminder": {
            "days_before_due": 3,
            "check_interval_seconds": 3600,
        },
    }
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                user_cfg = json.load(f)
            for key, val in user_cfg.items():
                if isinstance(val, dict) and isinstance(defaults.get(key), dict):
                    defaults[key].update(val)
                else:
                    defaults[key] = val
        except (OSError, json.JSONDecodeError):
            pass
    if os.environ.get("OWNER_WHATSAPP"):
        defaults["owner_whatsapp"] = os.environ["OWNER_WHATSAPP"].strip()
    if os.environ.get("TIKTOK_URL"):
        defaults["tiktok_url"] = os.environ["TIKTOK_URL"].strip()
    if os.environ.get("FONNTE_API_TOKEN"):
        defaults["fonnte"]["api_token"] = os.environ["FONNTE_API_TOKEN"].strip()
        defaults["fonnte"]["enabled"] = os.environ.get("FONNTE_ENABLED", "true").lower() in ("1", "true", "yes")
    elif os.environ.get("FONNTE_ENABLED"):
        defaults["fonnte"]["enabled"] = os.environ["FONNTE_ENABLED"].lower() in ("1", "true", "yes")
    return defaults


def get_connection(db_path: str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Open a SQLite connection with row_factory and foreign keys enabled."""
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def hash_password(password: str) -> str:
    """Hash password with PBKDF2-HMAC-SHA256 and random 16-byte salt."""
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return f"{salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify password against stored salt$hex hash."""
    if not stored_hash or "$" not in stored_hash:
        return False
    salt, expected_hex = stored_hash.split("$", 1)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return hmac.compare_digest(dk.hex(), expected_hex)


def add_one_month(date_obj: datetime.date) -> datetime.date:
    """Add exactly one calendar month, clamping day to the target month's last day."""
    year = date_obj.year + (date_obj.month // 12)
    month = (date_obj.month % 12) + 1
    last_day = calendar.monthrange(year, month)[1]
    return datetime.date(year, month, min(date_obj.day, last_day))


def subtract_one_month(date_obj: datetime.date) -> datetime.date:
    """Subtract one calendar month, clamping day to the target month's last day."""
    if date_obj.month == 1:
        year = date_obj.year - 1
        month = 12
    else:
        year = date_obj.year
        month = date_obj.month - 1
    last_day = calendar.monthrange(year, month)[1]
    return datetime.date(year, month, min(date_obj.day, last_day))


def parse_iso_date(value: str) -> datetime.date:
    """Parse YYYY-MM-DD string to datetime.date."""
    return datetime.date.fromisoformat(value.strip())


def compute_next_due_from_checkin(check_in_str: str, reference_date: datetime.date | None = None) -> str:
    """Compute initial next monthly payment due date from check-in date."""
    check_in = parse_iso_date(check_in_str)
    due = add_one_month(check_in)
    if reference_date is not None:
        while due < reference_date:
            due = add_one_month(due)
    return due.isoformat()


def init_db(db_path: str = DEFAULT_DB_PATH) -> None:
    """Create database tables if they do not exist and seed initial data if empty."""
    conn = get_connection(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                full_name TEXT NOT NULL,
                email TEXT,
                phone TEXT,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('owner', 'customer')),
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );

            CREATE TABLE IF NOT EXISTS rukos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                address TEXT NOT NULL,
                description TEXT,
                floor_info TEXT,
                video_url TEXT,
                status TEXT NOT NULL DEFAULT 'Tersedia' CHECK (status IN ('Tersedia', 'Penuh')),
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );

            CREATE TABLE IF NOT EXISTS rooms (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                property_type TEXT NOT NULL CHECK (property_type IN ('kost', 'ruko')),
                ruko_id INTEGER REFERENCES rukos(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                room_type TEXT NOT NULL,
                price INTEGER NOT NULL,
                features_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'Tersedia' CHECK (status IN ('Tersedia', 'Dipesan', 'Terisi')),
                video_url TEXT,
                fallback_image TEXT,
                floor TEXT DEFAULT 'Lantai 1',
                description TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );

            CREATE TABLE IF NOT EXISTS tenancies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                tenant_name TEXT NOT NULL,
                tenant_phone TEXT NOT NULL,
                tenant_email TEXT,
                check_in_date TEXT NOT NULL,
                next_due_date TEXT NOT NULL,
                monthly_rent INTEGER NOT NULL,
                payment_status TEXT NOT NULL DEFAULT 'Belum Bayar'
                    CHECK (payment_status IN ('Lunas', 'Belum Bayar', 'Menunggu Verifikasi')),
                is_active INTEGER NOT NULL DEFAULT 1,
                notes TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );

            CREATE TABLE IF NOT EXISTS bookings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id INTEGER REFERENCES rooms(id) ON DELETE SET NULL,
                customer_name TEXT NOT NULL,
                customer_phone TEXT NOT NULL,
                planned_check_in TEXT,
                notes TEXT,
                status TEXT NOT NULL DEFAULT 'Baru'
                    CHECK (status IN ('Baru', 'Diproses', 'Disetujui', 'Ditolak')),
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );

            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
                tenancy_id INTEGER REFERENCES tenancies(id) ON DELETE CASCADE,
                channel TEXT NOT NULL CHECK (channel IN ('in_app', 'whatsapp', 'email')),
                recipient TEXT,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                due_date TEXT,
                reminder_type TEXT NOT NULL DEFAULT 'H-3',
                status TEXT NOT NULL DEFAULT 'unread',
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )

        # Ensure app_secret exists for signing session cookies
        secret_row = conn.execute("SELECT value FROM settings WHERE key = 'session_secret'").fetchone()
        if not secret_row:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES ('session_secret', ?)",
                (secrets.token_hex(32),),
            )

        cfg = load_config()
        default_settings = {
            "tiktok_url": cfg.get("tiktok_url", "https://www.tiktok.com/@dadfamilykost?_r=1&_t=ZS-9BxE8U5ulUn"),
            "owner_whatsapp": cfg.get("owner_whatsapp", "6282313736013"),
        }
        for k, v in default_settings.items():
            conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, str(v)))

        user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if user_count == 0:
            _seed_initial_data(conn)

        conn.commit()
    finally:
        conn.close()


def _seed_initial_data(conn: sqlite3.Connection) -> None:
    """Seed initial Owner, Customer, 6 Kost rooms, 1 Ruko with 3 rooms, and sample H-3 tenancy."""
    # 1. Users
    conn.execute(
        """
        INSERT INTO users (username, full_name, email, phone, password_hash, role)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("owner", "Bpk. Sutrisno", "sutrisno@dadfamilykost.local", "082313736013", hash_password("owner123"), "owner"),
    )
    cur = conn.execute(
        """
        INSERT INTO users (username, full_name, email, phone, password_hash, role)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("budi", "Budi Santoso", "budi@example.com", "081234567890", hash_password("budi123"), "customer"),
    )
    budi_id = cur.lastrowid

    # 2. Kost rooms:
    #    - Type 1 Lantai 1: 3 unit dengan Kipas + 1 unit dengan AC (total 4 unit)
    #    - Type 2 Lantai 2: 1 unit dengan AC
    kost_rooms = [
        (
            "kost",
            None,
            "Kamar 1 (Type 1 • Lantai 1 - Kos Kosongan)",
            "Kos Kosongan",
            600000,
            json.dumps([
                "Kamar tanpa furnitur",
                "Kamar mandi dalam",
                "Akses tempat dapur",
            ]),
            "Terisi",
            "public/assets/videos/review-type-1-lantai-bawah.mp4",
            "images/pintu-1.jpeg",
            "Lantai 1",
            "Kos Kosongan (Rp600.000/bulan): kamar tanpa furnitur dengan kamar mandi dalam dan akses tempat dapur.",
        ),
        (
            "kost",
            None,
            "Kamar 2 (Type 1 • Lantai 1 - Kos Isian)",
            "Kos Isian",
            750000,
            json.dumps([
                "Spring bed",
                "Kipas angin",
                "Meja dan kursi",
                "Lemari",
                "Kamar mandi dalam",
                "Akses tempat dapur",
            ]),
            "Terisi",
            "public/assets/videos/review-type-1-lantai-bawah.mp4",
            "images/pintu-2.jpeg",
            "Lantai 1",
            "Kos Isian (Rp750.000/bulan): dilengkapi spring bed, kipas angin, meja dan kursi, lemari, kamar mandi dalam, serta akses tempat dapur.",
        ),
        (
            "kost",
            None,
            "Kamar 3 (Type 1 • Lantai 1 - Kos Isian)",
            "Kos Isian",
            750000,
            json.dumps([
                "Spring bed",
                "Kipas angin",
                "Meja dan kursi",
                "Lemari",
                "Kamar mandi dalam",
                "Akses tempat dapur",
            ]),
            "Terisi",
            "public/assets/videos/review-type-1-lantai-bawah.mp4",
            "images/pintu-3.jpeg",
            "Lantai 1",
            "Kos Isian (Rp750.000/bulan): dilengkapi spring bed, kipas angin, meja dan kursi, lemari, kamar mandi dalam, serta akses tempat dapur.",
        ),
        (
            "kost",
            None,
            "Kamar 4 (Type 1 • Lantai 1 - Kos dengan AC)",
            "Kos dengan AC",
            1000000,
            json.dumps([
                "Fasilitas AC",
                "Kamar mandi dalam",
                "Akses tempat dapur",
            ]),
            "Tersedia",
            "public/assets/videos/review-type-1-lantai-bawah.mp4",
            "images/pintu-4.jpeg",
            "Lantai 1",
            "Kos dengan AC (Rp1.000.000/bulan): dilengkapi fasilitas AC, kamar mandi dalam, dan akses tempat dapur.",
        ),
        (
            "kost",
            None,
            "Kamar 5 (Type 2 • Lantai 2 - Kos dengan AC)",
            "Kos dengan AC",
            1000000,
            json.dumps([
                "Fasilitas AC",
                "Kamar mandi dalam",
                "Akses tempat dapur",
            ]),
            "Tersedia",
            "public/assets/videos/review-type-2-lantai-atas.mp4",
            "images/pintu-5.jpeg",
            "Lantai 2",
            "Kos dengan AC lantai 2 (Rp1.000.000/bulan): dilengkapi fasilitas AC, kamar mandi dalam, dan akses tempat dapur.",
        ),
    ]
    kost_ids = []
    for row in kost_rooms:
        c = conn.execute(
            """
            INSERT INTO rooms (
                property_type, ruko_id, name, room_type, price,
                features_json, status, video_url, fallback_image, floor, description
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            row,
        )
        kost_ids.append(c.lastrowid)

    # 3. Type Ruko: 1 unit Ruko dengan kamar di dalamnya (Ruko -> Kamar)
    ruko_cur = conn.execute(
        """
        INSERT INTO rukos (name, address, description, floor_info, video_url, status)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            "Ruko DAD Family Comal",
            "Jl. Raya Susukan - Kabongan, Kec. Comal, Kab. Pemalang",
            "Unit nomor 1 merupakan ruko strategis pinggir jalan dengan area usaha di depan dan kamar tidur pribadi di dalamnya (Rp1.200.000/bulan).",
            "Unit Nomor 1 (Ruko • Area Usaha + Kamar Dalam)",
            "public/assets/videos/review-type-1-lantai-bawah.mp4",
            "Tersedia",
        ),
    )
    ruko_id = ruko_cur.lastrowid

    ruko_rooms = [
        (
            "ruko",
            ruko_id,
            "Ruko Unit 1 (Area Usaha + Kamar Dalam)",
            "Type Ruko",
            1200000,
            json.dumps([
                "Unit nomor 1 merupakan ruko",
                "Harga sewa Rp1.200.000/bulan",
                "Area usaha depan & kamar dalam",
                "Kamar mandi dalam & akses dapur",
            ]),
            "Tersedia",
            "public/assets/videos/review-type-1-lantai-bawah.mp4",
            "images/pintu-6.jpeg",
            "Lantai 1",
            "Unit nomor 1 merupakan ruko dengan harga sewa Rp1.200.000/bulan. Menggabungkan ruang usaha di bagian depan dan kamar tidur pribadi lengkap di dalamnya.",
        ),
    ]
    for row in ruko_rooms:
        conn.execute(
            """
            INSERT INTO rooms (
                property_type, ruko_id, name, room_type, price,
                features_json, status, video_url, fallback_image, floor, description
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            row,
        )

    # 4. Seed active tenancy for Budi Santoso in Kamar 2 with next_due_date = today + 3 days (H-3!)
    today = datetime.date.today()
    due_h3 = today + datetime.timedelta(days=3)
    check_in = subtract_one_month(due_h3)

    conn.execute(
        """
        INSERT INTO tenancies (
            room_id, user_id, tenant_name, tenant_phone, tenant_email,
            check_in_date, next_due_date, monthly_rent, payment_status, is_active, notes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
        """,
        (
            kost_ids[1],
            budi_id,
            "Budi Santoso",
            "081234567890",
            "budi@example.com",
            check_in.isoformat(),
            due_h3.isoformat(),
            750000,
            "Belum Bayar",
            "Penghuni aktif Kamar 2 (contoh data untuk demo pengingat H-3).",
        ),
    )


def get_session_secret(db_path: str = DEFAULT_DB_PATH) -> str:
    """Read HMAC secret used for cookie sessions."""
    env_secret = os.environ.get("SESSION_SECRET", "").strip()
    if env_secret:
        return env_secret
    if IS_VERCEL:
        seed = os.environ.get("VERCEL_PROJECT_ID", "dad-family-kost") + "|dfk-vercel-session-v1"
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()
    conn = get_connection(db_path)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = 'session_secret'").fetchone()
        return row["value"] if row else "dev-fallback-secret"
    finally:
        conn.close()
