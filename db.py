"""Database schema, seeding, auth helpers, and monthly due-date logic for DAD Family Kost."""

import calendar
import datetime
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import tempfile

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
IS_VERCEL = bool(os.environ.get("VERCEL") or os.environ.get("VERCEL_ENV"))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")

_INITIALIZED_TARGETS: set[str] = set()
_ID_TABLES = ("users", "rukos", "rooms", "tenancies", "bookings", "notifications")


def get_database_url() -> str:
    """Return configured PostgreSQL/Supabase connection string from environment, if any."""
    raw = (os.environ.get("DATABASE_URL") or "").strip()
    if raw.startswith("postgres://"):
        return "postgresql://" + raw[len("postgres://") :]
    return raw


def is_postgres_target(target: str | None) -> bool:
    """Return True when target is a PostgreSQL connection URI."""
    if not target:
        return False
    lowered = target.strip().lower()
    return lowered.startswith("postgres://") or lowered.startswith("postgresql://")


def get_default_db_target() -> str:
    """Resolve active database target: DATABASE_URL (Supabase/Postgres) or local/tmp SQLite path."""
    db_url = get_database_url()
    if db_url:
        return db_url
    if IS_VERCEL:
        return os.path.join(tempfile.gettempdir(), "dad_family_kost.db")
    return os.path.join(BASE_DIR, "dad_family_kost.db")


DEFAULT_DB_PATH = get_default_db_target()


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


class _DbRow(dict):
    """Dict row that also supports integer positional indexing like sqlite3.Row."""

    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


def _pg_row_factory(cursor):
    """Build a psycopg row factory returning _DbRow instances."""
    cols = [desc.name for desc in (cursor.description or [])]

    def make_row(values):
        return _DbRow(zip(cols, values))

    return make_row


def prepare_pg_connect_args(dsn: str) -> tuple[str, dict]:
    """Normalize PostgreSQL URI and return connection kwargs compatible with Supabase poolers."""
    normalized = dsn.strip()
    if normalized.startswith("postgres://"):
        normalized = "postgresql://" + normalized[len("postgres://") :]

    kwargs: dict = {
        "row_factory": _pg_row_factory,
        # Required for Supabase Transaction Pooler (PgBouncer on port 6543)
        "prepare_threshold": None,
    }
    lowered = normalized.lower()
    is_local = "localhost" in lowered or "127.0.0.1" in lowered
    if "sslmode=" not in lowered and not is_local:
        kwargs["sslmode"] = "require"
    return normalized, kwargs


def _replace_qmark_outside_quotes(sql: str) -> str:
    """Replace SQLite '?' positional placeholders with PostgreSQL '%s' outside string literals."""
    out: list[str] = []
    in_single_quote = False
    i = 0
    length = len(sql)
    while i < length:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_single_quote and i + 1 < length and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_single_quote = not in_single_quote
        elif ch == "?" and not in_single_quote:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def translate_sql_for_postgres(sql: str) -> tuple[str, bool]:
    """Translate SQLite-flavored SQL statements to PostgreSQL and flag RETURNING id inserts."""
    translated = sql.strip().rstrip(";")

    translated = re.sub(
        r"datetime\(\s*'now'\s*,\s*'localtime'\s*\)",
        "TO_CHAR(NOW() AT TIME ZONE 'Asia/Jakarta', 'YYYY-MM-DD HH24:MI:SS')",
        translated,
        flags=re.IGNORECASE,
    )

    translated = re.sub(
        r"INSERT\s+OR\s+IGNORE\s+INTO\s+settings\s*\(\s*key\s*,\s*value\s*\)\s*VALUES\s*\(\s*\?\s*,\s*\?\s*\)",
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO NOTHING",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"INSERT\s+OR\s+REPLACE\s+INTO\s+settings\s*\(\s*key\s*,\s*value\s*\)\s*VALUES\s*\(\s*\?\s*,\s*\?\s*\)",
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        translated,
        flags=re.IGNORECASE,
    )

    translated = _replace_qmark_outside_quotes(translated)

    expects_id = False
    insert_match = re.match(r"INSERT\s+INTO\s+([a-zA-Z_][a-zA-Z0-9_]*)\b", translated, flags=re.IGNORECASE)
    if insert_match:
        table_name = insert_match.group(1).lower()
        upper_sql = translated.upper()
        if table_name in _ID_TABLES and "RETURNING" not in upper_sql and "ON CONFLICT" not in upper_sql:
            translated = f"{translated} RETURNING id"
            expects_id = True

    return translated, expects_id


class _PgCursorWrapper:
    """Thin cursor wrapper exposing lastrowid consistently with sqlite3.Cursor."""

    def __init__(self, raw_cursor, lastrowid: int | None = None) -> None:
        self._cur = raw_cursor
        self.lastrowid = lastrowid

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount


class _PgConnectionWrapper:
    """Thin connection wrapper providing sqlite3.Connection-compatible execute/executescript."""

    def __init__(self, raw_conn) -> None:
        self._conn = raw_conn

    def execute(self, sql: str, params=()) -> _PgCursorWrapper:
        pg_sql, expects_id = translate_sql_for_postgres(sql)
        cur = self._conn.cursor()
        if params:
            cur.execute(pg_sql, tuple(params))
        else:
            cur.execute(pg_sql)
        last_id = None
        if expects_id:
            row = cur.fetchone()
            if row is not None:
                last_id = row["id"] if isinstance(row, dict) else row[0]
        return _PgCursorWrapper(cur, last_id)

    def executescript(self, sql_script: str) -> None:
        cur = self._conn.cursor()
        for stmt in sql_script.split(";"):
            cleaned = stmt.strip()
            if cleaned:
                cur.execute(cleaned)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()


def get_connection(db_path: str | None = None):
    """Open a SQLite or PostgreSQL/Supabase connection depending on the target."""
    target = db_path if db_path is not None else get_default_db_target()
    if is_postgres_target(target):
        import psycopg

        dsn, kwargs = prepare_pg_connect_args(target)
        return _PgConnectionWrapper(psycopg.connect(dsn, **kwargs))

    conn = sqlite3.connect(target, check_same_thread=False)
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


PG_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    full_name TEXT NOT NULL,
    email TEXT,
    phone TEXT,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('owner', 'customer')),
    created_at TEXT NOT NULL DEFAULT TO_CHAR(NOW() AT TIME ZONE 'Asia/Jakarta', 'YYYY-MM-DD HH24:MI:SS')
);

CREATE TABLE IF NOT EXISTS rukos (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    address TEXT NOT NULL,
    description TEXT,
    floor_info TEXT,
    video_url TEXT,
    status TEXT NOT NULL DEFAULT 'Tersedia' CHECK (status IN ('Tersedia', 'Penuh')),
    created_at TEXT NOT NULL DEFAULT TO_CHAR(NOW() AT TIME ZONE 'Asia/Jakarta', 'YYYY-MM-DD HH24:MI:SS')
);

CREATE TABLE IF NOT EXISTS rooms (
    id SERIAL PRIMARY KEY,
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
    created_at TEXT NOT NULL DEFAULT TO_CHAR(NOW() AT TIME ZONE 'Asia/Jakarta', 'YYYY-MM-DD HH24:MI:SS')
);

CREATE TABLE IF NOT EXISTS tenancies (
    id SERIAL PRIMARY KEY,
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
    created_at TEXT NOT NULL DEFAULT TO_CHAR(NOW() AT TIME ZONE 'Asia/Jakarta', 'YYYY-MM-DD HH24:MI:SS'),
    updated_at TEXT NOT NULL DEFAULT TO_CHAR(NOW() AT TIME ZONE 'Asia/Jakarta', 'YYYY-MM-DD HH24:MI:SS')
);

CREATE TABLE IF NOT EXISTS bookings (
    id SERIAL PRIMARY KEY,
    room_id INTEGER REFERENCES rooms(id) ON DELETE SET NULL,
    customer_name TEXT NOT NULL,
    customer_phone TEXT NOT NULL,
    planned_check_in TEXT,
    notes TEXT,
    status TEXT NOT NULL DEFAULT 'Baru'
        CHECK (status IN ('Baru', 'Diproses', 'Disetujui', 'Ditolak')),
    created_at TEXT NOT NULL DEFAULT TO_CHAR(NOW() AT TIME ZONE 'Asia/Jakarta', 'YYYY-MM-DD HH24:MI:SS')
);

CREATE TABLE IF NOT EXISTS notifications (
    id SERIAL PRIMARY KEY,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    tenancy_id INTEGER REFERENCES tenancies(id) ON DELETE CASCADE,
    channel TEXT NOT NULL CHECK (channel IN ('in_app', 'whatsapp', 'email')),
    recipient TEXT,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    due_date TEXT,
    reminder_type TEXT NOT NULL DEFAULT 'H-3',
    status TEXT NOT NULL DEFAULT 'unread',
    created_at TEXT NOT NULL DEFAULT TO_CHAR(NOW() AT TIME ZONE 'Asia/Jakarta', 'YYYY-MM-DD HH24:MI:SS')
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def init_db(db_path: str | None = None) -> None:
    """Create database tables if they do not exist and seed initial data if empty."""
    target = db_path if db_path is not None else get_default_db_target()
    conn = get_connection(target)
    try:
        if is_postgres_target(target):
            conn.executescript(PG_SCHEMA_SQL)
        else:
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
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                ("session_secret", secrets.token_hex(32)),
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
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                ("kost_room_numbering_v4", "1"),
            )
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                ("clean_room_names_v5", "1"),
            )
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                ("door_image_order_v9", "1"),
            )
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                ("ruko_video_v8", "1"),
            )
        else:
            renumbered = conn.execute(
                "SELECT value FROM settings WHERE key = ?",
                ("kost_room_numbering_v4",),
            ).fetchone()
            if not renumbered:
                kost_rows = conn.execute(
                    "SELECT id, name FROM rooms WHERE property_type = 'kost' ORDER BY id ASC"
                ).fetchall()
                has_kamar_6 = any(re.match(r"^Kamar\s+6\b", r["name"] or "") for r in kost_rows)
                if not has_kamar_6:
                    for r in kost_rows:
                        old_name = r["name"] or ""
                        new_name = re.sub(
                            r"^Kamar\s+([1-5])\b",
                            lambda m: f"Kamar {int(m.group(1)) + 1}",
                            old_name,
                        )
                        if new_name != old_name:
                            conn.execute(
                                "UPDATE rooms SET name = ? WHERE id = ?",
                                (new_name, r["id"]),
                            )
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    ("kost_room_numbering_v4", "1"),
                )

            cleaned_names = conn.execute(
                "SELECT value FROM settings WHERE key = ?",
                ("clean_room_names_v5",),
            ).fetchone()
            if not cleaned_names:
                for r in conn.execute("SELECT id, name FROM rooms ORDER BY id ASC").fetchall():
                    orig_name = r["name"] or ""
                    clean_name = re.sub(r"\bType\s*[12]\b", "", orig_name, flags=re.IGNORECASE)
                    clean_name = clean_name.replace("•", " ").replace("(", " ").replace(")", " ")
                    clean_name = re.sub(r"\s+", " ", clean_name).strip()
                    if clean_name != orig_name:
                        conn.execute(
                            "UPDATE rooms SET name = ? WHERE id = ?",
                            (clean_name, r["id"]),
                        )
                for rk in conn.execute("SELECT id, floor_info FROM rukos ORDER BY id ASC").fetchall():
                    orig_info = rk["floor_info"] or ""
                    clean_info = orig_info.replace("•", " ").replace("(", " ").replace(")", " ")
                    clean_info = re.sub(r"\s+", " ", clean_info).strip()
                    if clean_info != orig_info:
                        conn.execute(
                            "UPDATE rukos SET floor_info = ? WHERE id = ?",
                            (clean_info, rk["id"]),
                        )
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    ("clean_room_names_v5", "1"),
                )

            door_fixed = conn.execute(
                "SELECT value FROM settings WHERE key = ?",
                ("door_image_order_v9",),
            ).fetchone()
            if not door_fixed:
                ruko_rows = conn.execute(
                    "SELECT id, fallback_image FROM rooms WHERE property_type = 'ruko' ORDER BY id ASC"
                ).fetchall()
                if ruko_rows:
                    first_ruko_fb = (ruko_rows[0]["fallback_image"] or "").strip()
                    if (
                        not first_ruko_fb
                        or "pintu-" in first_ruko_fb
                        or first_ruko_fb.endswith("interior-kamar.jpeg")
                    ):
                        conn.execute(
                            "UPDATE rooms SET fallback_image = ? WHERE id = ?",
                            ("images/pintu-1.jpeg", ruko_rows[0]["id"]),
                        )

                kost_rows = conn.execute(
                    "SELECT id, name, fallback_image FROM rooms WHERE property_type = 'kost' ORDER BY id ASC"
                ).fetchall()
                used_door_nums: set[int] = set()
                for idx, row in enumerate(kost_rows[:5]):
                    cur_fb = (row["fallback_image"] or "").strip()
                    if (
                        cur_fb
                        and "pintu-" not in cur_fb
                        and not cur_fb.endswith("interior-kamar.jpeg")
                    ):
                        continue
                    match_num = re.match(r"^\s*Kamar\s+([2-6])\b", row["name"] or "", flags=re.IGNORECASE)
                    door_num = int(match_num.group(1)) if match_num else (idx + 2)
                    if door_num in used_door_nums:
                        door_num = next(n for n in (2, 3, 4, 5, 6) if n not in used_door_nums)
                    used_door_nums.add(door_num)
                    target_img = f"images/pintu-{door_num}.jpeg"
                    if cur_fb != target_img:
                        conn.execute(
                            "UPDATE rooms SET fallback_image = ? WHERE id = ?",
                            (target_img, row["id"]),
                        )
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    ("door_image_order_v9", "1"),
                )

            ruko_vid = conn.execute(
                "SELECT value FROM settings WHERE key = ?",
                ("ruko_video_v8",),
            ).fetchone()
            if not ruko_vid:
                conn.execute(
                    """
                    UPDATE rukos
                    SET video_url = ?
                    WHERE video_url IS NULL OR video_url = '' OR video_url IN (?, ?)
                    """,
                    (
                        "public/assets/videos/review-ruko.mp4",
                        "public/assets/videos/review-type-1-lantai-bawah.mp4",
                        "public/assets/videos/review-ruko.mov",
                    ),
                )
                conn.execute(
                    """
                    UPDATE rooms
                    SET video_url = ?
                    WHERE property_type = 'ruko'
                      AND (video_url IS NULL OR video_url = '' OR video_url IN (?, ?))
                    """,
                    (
                        "public/assets/videos/review-ruko.mp4",
                        "public/assets/videos/review-type-1-lantai-bawah.mp4",
                        "public/assets/videos/review-ruko.mov",
                    ),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    ("ruko_video_v8", "1"),
                )

        conn.commit()
    finally:
        conn.close()


def _seed_initial_data(conn) -> None:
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
            "Kamar 2 Lantai 1 - Kos Kosongan",
            "Kos Kosongan",
            600000,
            json.dumps([
                "Kamar tanpa furnitur",
                "Kamar mandi dalam",
                "Akses tempat dapur",
            ]),
            "Terisi",
            "public/assets/videos/review-type-1-lantai-bawah.mp4",
            "images/pintu-2.jpeg",
            "Lantai 1",
            "Kos Kosongan (Rp600.000/bulan): kamar tanpa furnitur dengan kamar mandi dalam dan akses tempat dapur.",
        ),
        (
            "kost",
            None,
            "Kamar 3 Lantai 1 - Kos Isian",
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
            "Kamar 4 Lantai 1 - Kos Isian",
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
            "images/pintu-4.jpeg",
            "Lantai 1",
            "Kos Isian (Rp750.000/bulan): dilengkapi spring bed, kipas angin, meja dan kursi, lemari, kamar mandi dalam, serta akses tempat dapur.",
        ),
        (
            "kost",
            None,
            "Kamar 5 Lantai 1 - Kos dengan AC",
            "Kos dengan AC",
            1000000,
            json.dumps([
                "Fasilitas AC",
                "Kamar mandi dalam",
                "Akses tempat dapur",
            ]),
            "Tersedia",
            "public/assets/videos/review-type-1-lantai-bawah.mp4",
            "images/pintu-5.jpeg",
            "Lantai 1",
            "Kos dengan AC (Rp1.000.000/bulan): dilengkapi fasilitas AC, kamar mandi dalam, dan akses tempat dapur.",
        ),
        (
            "kost",
            None,
            "Kamar 6 Lantai 2 - Kos dengan AC",
            "Kos dengan AC",
            1000000,
            json.dumps([
                "Fasilitas AC",
                "Kamar mandi dalam",
                "Akses tempat dapur",
            ]),
            "Tersedia",
            "public/assets/videos/review-type-2-lantai-atas.mp4",
            "images/pintu-6.jpeg",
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
            "Unit Nomor 1 Ruko Area Usaha + Kamar Dalam",
            "public/assets/videos/review-ruko.mp4",
            "Tersedia",
        ),
    )
    ruko_id = ruko_cur.lastrowid

    ruko_rooms = [
        (
            "ruko",
            ruko_id,
            "Ruko Unit 1 Area Usaha + Kamar Dalam",
            "Type Ruko",
            1200000,
            json.dumps([
                "Unit nomor 1 merupakan ruko",
                "Harga sewa Rp1.200.000/bulan",
                "Area usaha depan & kamar dalam",
                "Kamar mandi dalam & akses dapur",
            ]),
            "Tersedia",
            "public/assets/videos/review-ruko.mp4",
            "images/pintu-1.jpeg",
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

    # 4. Seed active tenancy for Budi Santoso in Kamar 3 with next_due_date = today + 3 days (H-3!)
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
            "Penghuni aktif Kamar 3 (contoh data untuk demo pengingat H-3).",
        ),
    )


def ensure_db_initialized(db_path: str | None = None) -> str:
    """Initialize schema & seed once per cold-start/target and return resolved target."""
    target = db_path if db_path is not None else get_default_db_target()
    if target not in _INITIALIZED_TARGETS or (not is_postgres_target(target) and not os.path.exists(target)):
        init_db(target)
        _INITIALIZED_TARGETS.add(target)
    return target


def get_session_secret(db_path: str | None = None) -> str:
    """Read HMAC secret used for cookie sessions."""
    env_secret = os.environ.get("SESSION_SECRET", "").strip()
    if env_secret:
        return env_secret
    target = db_path if db_path is not None else get_default_db_target()
    if IS_VERCEL and not is_postgres_target(target):
        seed = os.environ.get("VERCEL_PROJECT_ID", "dad-family-kost") + "|dfk-vercel-session-v1"
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()
    conn = get_connection(target)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = 'session_secret'").fetchone()
        if row:
            return row["value"]
        if IS_VERCEL:
            seed = os.environ.get("VERCEL_PROJECT_ID", "dad-family-kost") + "|dfk-vercel-session-v1"
            return hashlib.sha256(seed.encode("utf-8")).hexdigest()
        return "dev-fallback-secret"
    finally:
        conn.close()
