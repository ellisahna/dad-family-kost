"""Main web server for DAD Family Kost (Static + REST API + Auth/RBAC + H-3 Scheduler)."""

import base64
import datetime
import hashlib
import hmac
import json
import mimetypes
import os
import re
import tempfile
import threading
import time
import urllib.parse
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from db import (
    BASE_DIR,
    CONFIG_PATH,
    DEFAULT_DB_PATH,
    IS_VERCEL,
    add_one_month,
    compute_next_due_from_checkin,
    ensure_db_initialized,
    get_connection,
    get_session_secret,
    hash_password,
    init_db,
    load_config,
    parse_iso_date,
    verify_password,
)
from notifier import run_h3_reminder_check

SESSION_COOKIE_NAME = "dfk_session"
SESSION_TTL_SECONDS = 60 * 60 * 24 * 7  # 7 days
UPLOAD_VIDEO_DIR = (
    os.path.join(tempfile.gettempdir(), "dfk_uploads")
    if IS_VERCEL
    else os.path.join(BASE_DIR, "public", "assets", "videos")
)

# Ensure video/audio MIME types are always registered on Windows
mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("video/mp4", ".mov")
mimetypes.add_type("video/webm", ".webm")
mimetypes.add_type("audio/mpeg", ".mp3")
mimetypes.add_type("audio/mpeg", ".mpeg")
mimetypes.add_type("audio/wav", ".wav")
mimetypes.add_type("image/jpeg", ".jpeg")
mimetypes.add_type("image/jpeg", ".jpg")
mimetypes.add_type("image/png", ".png")
mimetypes.add_type("image/webp", ".webp")


def _b64_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def create_session_token(user_row, secret: str) -> str:
    """Create HMAC-SHA256 signed session token for authenticated user."""
    payload = {
        "uid": user_row["id"],
        "username": user_row["username"],
        "full_name": user_row["full_name"],
        "role": user_row["role"],
        "exp": int(time.time()) + SESSION_TTL_SECONDS,
    }
    encoded = _b64_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{encoded}.{sig}"


def verify_session_token(token: str, secret: str) -> dict | None:
    """Verify HMAC signature and expiration of session token."""
    if not token or "." not in token:
        return None
    try:
        encoded, sig = token.split(".", 1)
        expected_sig = hmac.new(
            secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        payload = json.loads(_b64_decode(encoded).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def _row_to_room_dict(row) -> dict:
    features = []
    try:
        features = json.loads(row["features_json"] or "[]")
    except json.JSONDecodeError:
        features = []
    return {
        "id": row["id"],
        "property_type": row["property_type"],
        "ruko_id": row["ruko_id"],
        "ruko_name": row["ruko_name"] if "ruko_name" in row.keys() else None,
        "name": row["name"],
        "room_type": row["room_type"],
        "price": row["price"],
        "features": features,
        "status": row["status"],
        "video_url": row["video_url"] or "",
        "fallback_image": row["fallback_image"] or "images/interior-kamar.jpeg",
        "floor": row["floor"] or "Lantai 1",
        "description": row["description"] or "",
    }


def _to_optional_int(value) -> int | None:
    """Safely coerce an ID value to int or None (prevents empty strings in PostgreSQL)."""
    if value in (None, "", False):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _compute_due_meta(next_due_str: str, payment_status: str) -> dict:
    try:
        due = parse_iso_date(next_due_str)
        days_left = (due - datetime.date.today()).days
    except Exception:
        days_left = 999
    is_h3_active = payment_status != "Lunas" and days_left <= 3
    return {
        "days_until_due": days_left,
        "is_h3_reminder_active": is_h3_active,
        "is_overdue": payment_status != "Lunas" and days_left < 0,
    }


class KostAppHandler(BaseHTTPRequestHandler):
    """HTTP Request Handler for DAD Family Kost."""

    server_version = "DADFamilyKost/2.0"

    def address_string(self) -> str:
        # Avoid slow reverse-DNS lookups on Windows localhost requests
        return self.client_address[0] if self.client_address else "127.0.0.1"

    @property
    def db_path(self) -> str:
        path = getattr(getattr(self, "server", None), "db_path", DEFAULT_DB_PATH)
        if IS_VERCEL:
            return ensure_db_initialized(path)
        return path

    def log_message(self, format: str, *args) -> None:
        # Keep console output readable and clean
        print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {self.address_string()} - {format % args}")

    def _get_session_user(self) -> dict | None:
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return None
        jar = cookies.SimpleCookie()
        try:
            jar.load(raw_cookie)
        except cookies.CookieError:
            return None
        if SESSION_COOKIE_NAME not in jar:
            return None
        token = jar[SESSION_COOKIE_NAME].value
        secret = get_session_secret(self.db_path)
        payload = verify_session_token(token, secret)
        if not payload:
            return None
        # Confirm user still exists in DB and fetch current role
        conn = get_connection(self.db_path)
        try:
            row = conn.execute(
                "SELECT id, username, full_name, email, phone, role FROM users WHERE id = ?",
                (payload["uid"],),
            ).fetchone()
            if not row:
                return None
            return dict(row)
        finally:
            conn.close()

    def _read_json_body(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if length <= 0:
            return {}
        if length > 2_000_000:
            return None
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            return None

    def _send_json(self, status: int, data: dict, extra_headers: list[tuple[str, str]] | None = None) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _serve_file(self, rel_path: str, send_body: bool = True) -> None:
        safe_path = os.path.normpath(os.path.join(BASE_DIR, rel_path.lstrip("/\\")))
        if not safe_path.startswith(BASE_DIR) or not os.path.isfile(safe_path):
            self._send_json(404, {"error": "File tidak ditemukan."})
            return
        cache_header = "no-store"
        if IS_VERCEL and rel_path.lstrip("/\\").startswith(("images/", "public/")):
            cache_header = "public, max-age=3600"
        self._serve_absolute_file(safe_path, cache_header, send_body=send_body)

    def _serve_absolute_file(
        self,
        safe_path: str,
        cache_header: str | None = None,
        send_body: bool = True,
    ) -> None:
        if not os.path.isfile(safe_path):
            self._send_json(404, {"error": "File tidak ditemukan."})
            return

        ctype, _ = mimetypes.guess_type(safe_path)
        if not ctype:
            ctype = "application/octet-stream"

        file_size = os.path.getsize(safe_path)
        range_header = self.headers.get("Range")

        if range_header and range_header.startswith("bytes="):
            try:
                range_spec = range_header.replace("bytes=", "").split(",")[0].strip()
                start_str, end_str = range_spec.split("-", 1)
                start = int(start_str) if start_str else 0
                end = int(end_str) if end_str else file_size - 1
                end = min(end, file_size - 1)
                if start > end or start >= file_size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.end_headers()
                    return
                chunk_len = end - start + 1
                self.send_response(206)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                self.send_header("Content-Length", str(chunk_len))
                if cache_header:
                    self.send_header("Cache-Control", cache_header)
                self.end_headers()
                if not send_body:
                    return
                with open(safe_path, "rb") as f:
                    f.seek(start)
                    remaining = chunk_len
                    while remaining > 0:
                        chunk = f.read(min(65536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                return
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                return
            except ValueError:
                pass

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(file_size))
        if cache_header:
            self.send_header("Cache-Control", cache_header)
        self.end_headers()
        if not send_body:
            return
        try:
            with open(safe_path, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            return

    def _require_owner_api(self) -> dict | None:
        user = self._get_session_user()
        if not user:
            self._send_json(401, {"error": "Silakan login terlebih dahulu sebagai Owner."})
            return None
        if user["role"] != "owner":
            self._send_json(
                403,
                {"error": "Akses ditolak. Halaman/API ini khusus untuk role Owner."},
            )
            return None
        return user

    def _send_forbidden_owner_page(self, user: dict) -> None:
        html = f"""<!DOCTYPE html>
<html lang="id">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>403 - Akses Khusus Owner | DAD Family Kost</title>
  <style>
    body {{
      font-family: 'Segoe UI', sans-serif;
      background: #fcf9f5;
      color: #2b1f17;
      display: flex;
      align-items: center;
      justify-content: center;
      min-height: 100vh;
      margin: 0;
      padding: 1.5rem;
    }}
    .box {{
      max-width: 480px;
      background: #ffffff;
      border: 1px solid #e8ded2;
      border-radius: 18px;
      padding: 2.2rem;
      text-align: center;
      box-shadow: 0 12px 30px rgba(54, 34, 20, 0.08);
    }}
    h1 {{ color: #9e3d31; margin-bottom: 0.6rem; font-size: 1.8rem; }}
    p {{ color: #6e5d50; line-height: 1.6; margin-bottom: 1.4rem; }}
    .actions {{ display: flex; gap: 0.8rem; justify-content: center; flex-wrap: wrap; }}
    a {{
      text-decoration: none;
      padding: 0.7rem 1.2rem;
      border-radius: 10px;
      font-weight: 700;
      font-size: 0.92rem;
    }}
    .primary {{ background: #543824; color: #fff; }}
    .secondary {{ background: #f4ecdf; color: #543824; border: 1px solid #dbcdbd; }}
  </style>
</head>
<body>
  <div class="box">
    <h1>403 • Akses Ditolak</h1>
    <p>Maaf <strong>{user['full_name']}</strong> (role: <code>{user['role']}</code>), halaman Dashboard Owner hanya dapat diakses oleh akun dengan role <strong>owner</strong>.</p>
    <div class="actions">
      <a href="/tenant" class="primary">Ke Dashboard Penghuni</a>
      <a href="/" class="secondary">Kembali ke Beranda</a>
    </div>
  </div>
</body>
</html>"""
        self._send_html(403, html)

    # ==========================================================
    # GET / HEAD ROUTER
    # ==========================================================
    def do_HEAD(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            self._serve_file("index.html", send_body=False)
            return
        if path in ("/room", "/room.html"):
            self._serve_file("room.html", send_body=False)
            return
        if path.startswith("/images/") or path.startswith("/public/"):
            self._serve_file(path, send_body=False)
            return
        if path.startswith("/api/public/uploads/"):
            raw_name = path.split("/api/public/uploads/", 1)[1].strip("/")
            if not re.fullmatch(r"[A-Za-z0-9._-]+", raw_name):
                self._send_json(404, {"error": "File tidak ditemukan."})
                return
            self._serve_absolute_file(
                os.path.join(UPLOAD_VIDEO_DIR, raw_name),
                "no-store" if not IS_VERCEL else "public, max-age=3600",
                send_body=False,
            )
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        # Page routes & RBAC protected routes
        if path in ("/", "/index.html"):
            self._serve_file("index.html")
            return

        if path in ("/room", "/room.html"):
            self._serve_file("room.html")
            return

        if path in ("/login", "/login.html"):
            self._serve_file("login.html")
            return

        if path in ("/owner", "/owner.html"):
            user = self._get_session_user()
            if not user:
                self._send_redirect("/login?next=/owner")
                return
            if user["role"] != "owner":
                self._send_forbidden_owner_page(user)
                return
            self._serve_file("owner.html")
            return

        if path in ("/tenant", "/tenant.html"):
            user = self._get_session_user()
            if not user:
                self._send_redirect("/login?next=/tenant")
                return
            self._serve_file("tenant.html")
            return

        # Static assets (only allow safe subdirectories)
        if path.startswith("/images/") or path.startswith("/public/"):
            self._serve_file(path)
            return

        # API routes
        if path == "/api/auth/me":
            user = self._get_session_user()
            self._send_json(200, {"authenticated": bool(user), "user": user})
            return

        if path == "/api/public/catalog":
            self._handle_get_public_catalog()
            return

        if path.startswith("/api/public/rooms/"):
            room_id_str = path.split("/api/public/rooms/", 1)[1].strip("/")
            if not room_id_str.isdigit():
                self._send_json(400, {"error": "ID kamar tidak valid."})
                return
            self._handle_get_room_detail(int(room_id_str))
            return

        if path.startswith("/api/public/uploads/"):
            raw_name = path.split("/api/public/uploads/", 1)[1].strip("/")
            if not re.fullmatch(r"[A-Za-z0-9._-]+", raw_name):
                self._send_json(404, {"error": "File tidak ditemukan."})
                return
            self._serve_absolute_file(os.path.join(UPLOAD_VIDEO_DIR, raw_name), "public, max-age=3600")
            return

        if path == "/api/tenant/dashboard":
            user = self._get_session_user()
            if not user:
                self._send_json(401, {"error": "Silakan login terlebih dahulu."})
                return
            self._handle_get_tenant_dashboard(user)
            return

        if path == "/api/owner/overview":
            owner = self._require_owner_api()
            if not owner:
                return
            self._handle_get_owner_overview(owner)
            return

        self._send_json(404, {"error": f"Endpoint {path} tidak ditemukan."})

    # ==========================================================
    # POST / PUT / DELETE ROUTERS
    # ==========================================================
    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/owner/upload-video":
            owner = self._require_owner_api()
            if not owner:
                return
            self._handle_owner_upload_video(parsed.query)
            return

        body = self._read_json_body()
        if body is None:
            self._send_json(400, {"error": "Payload JSON tidak valid."})
            return

        if path == "/api/auth/login":
            self._handle_login(body)
            return
        if path == "/api/auth/register":
            self._handle_register(body)
            return
        if path == "/api/auth/logout":
            self._handle_logout()
            return
        if path == "/api/public/bookings":
            self._handle_create_booking(body)
            return
        if path == "/api/tenant/notifications/read":
            user = self._get_session_user()
            if not user:
                self._send_json(401, {"error": "Silakan login terlebih dahulu."})
                return
            self._handle_mark_notifications_read(user)
            return

        # Owner-only endpoints
        if path.startswith("/api/owner/"):
            owner = self._require_owner_api()
            if not owner:
                return
            if path == "/api/owner/rooms":
                self._handle_owner_create_room(body)
                return
            if path == "/api/owner/rukos":
                self._handle_owner_create_ruko(body)
                return
            if path == "/api/owner/tenancies":
                self._handle_owner_create_tenancy(body)
                return
            if path == "/api/owner/reminders/run":
                result = run_h3_reminder_check(self.db_path)
                self._send_json(200, {"ok": True, "summary": result})
                return

        self._send_json(404, {"error": f"Endpoint POST {path} tidak ditemukan."})

    def do_PUT(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = self._read_json_body()
        if body is None:
            self._send_json(400, {"error": "Payload JSON tidak valid."})
            return

        if not path.startswith("/api/owner/"):
            self._send_json(404, {"error": f"Endpoint PUT {path} tidak ditemukan."})
            return

        owner = self._require_owner_api()
        if not owner:
            return

        if path.startswith("/api/owner/rooms/"):
            rid = path.split("/api/owner/rooms/", 1)[1].strip("/")
            if rid.isdigit():
                self._handle_owner_update_room(int(rid), body)
                return
        if path.startswith("/api/owner/rukos/"):
            rk_id = path.split("/api/owner/rukos/", 1)[1].strip("/")
            if rk_id.isdigit():
                self._handle_owner_update_ruko(int(rk_id), body)
                return
        if path.startswith("/api/owner/tenancies/"):
            tid = path.split("/api/owner/tenancies/", 1)[1].strip("/")
            if tid.isdigit():
                self._handle_owner_update_tenancy(int(tid), body)
                return
        if path.startswith("/api/owner/bookings/"):
            bid = path.split("/api/owner/bookings/", 1)[1].strip("/")
            if bid.isdigit():
                self._handle_owner_update_booking(int(bid), body)
                return
        if path == "/api/owner/settings":
            self._handle_owner_update_settings(body)
            return

        self._send_json(404, {"error": f"Endpoint PUT {path} tidak ditemukan."})

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if not path.startswith("/api/owner/"):
            self._send_json(404, {"error": f"Endpoint DELETE {path} tidak ditemukan."})
            return

        owner = self._require_owner_api()
        if not owner:
            return

        if path.startswith("/api/owner/rooms/"):
            rid = path.split("/api/owner/rooms/", 1)[1].strip("/")
            if rid.isdigit():
                self._handle_owner_delete_room(int(rid))
                return
        if path.startswith("/api/owner/rukos/"):
            rk_id = path.split("/api/owner/rukos/", 1)[1].strip("/")
            if rk_id.isdigit():
                self._handle_owner_delete_ruko(int(rk_id))
                return
        if path.startswith("/api/owner/tenancies/"):
            tid = path.split("/api/owner/tenancies/", 1)[1].strip("/")
            if tid.isdigit():
                self._handle_owner_delete_tenancy(int(tid))
                return

        self._send_json(404, {"error": f"Endpoint DELETE {path} tidak ditemukan."})

    # ==========================================================
    # AUTH HANDLERS
    # ==========================================================
    def _handle_login(self, body: dict) -> None:
        username = (body.get("username") or "").strip()
        password = body.get("password") or ""
        if not username or not password:
            self._send_json(400, {"error": "Username dan password wajib diisi."})
            return

        conn = get_connection(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM users WHERE username = ? OR email = ?",
                (username, username),
            ).fetchone()
            if not row or not verify_password(password, row["password_hash"]):
                self._send_json(401, {"error": "Username atau password salah."})
                return

            secret = get_session_secret(self.db_path)
            token = create_session_token(row, secret)
            cookie_val = (
                f"{SESSION_COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Lax; "
                f"Max-Age={SESSION_TTL_SECONDS}"
            )
            user_data = {
                "id": row["id"],
                "username": row["username"],
                "full_name": row["full_name"],
                "email": row["email"],
                "phone": row["phone"],
                "role": row["role"],
            }
            redirect_to = "/owner" if row["role"] == "owner" else "/tenant"
            self._send_json(
                200,
                {"ok": True, "user": user_data, "redirect": redirect_to},
                extra_headers=[("Set-Cookie", cookie_val)],
            )
        finally:
            conn.close()

    def _handle_register(self, body: dict) -> None:
        username = (body.get("username") or "").strip().lower()
        full_name = (body.get("full_name") or "").strip()
        phone = (body.get("phone") or "").strip()
        email = (body.get("email") or "").strip()
        password = body.get("password") or ""

        if not username or not full_name or len(password) < 4:
            self._send_json(
                400,
                {"error": "Username, nama lengkap, dan password (min. 4 karakter) wajib diisi."},
            )
            return

        conn = get_connection(self.db_path)
        try:
            exists = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
            if exists:
                self._send_json(409, {"error": "Username sudah digunakan, pilih username lain."})
                return

            # Public registration always creates 'customer' role (never 'owner')
            cur = conn.execute(
                """
                INSERT INTO users (username, full_name, email, phone, password_hash, role)
                VALUES (?, ?, ?, ?, ?, 'customer')
                """,
                (username, full_name, email, phone, hash_password(password)),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
            secret = get_session_secret(self.db_path)
            token = create_session_token(row, secret)
            cookie_val = (
                f"{SESSION_COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Lax; "
                f"Max-Age={SESSION_TTL_SECONDS}"
            )
            self._send_json(
                201,
                {
                    "ok": True,
                    "user": {
                        "id": row["id"],
                        "username": row["username"],
                        "full_name": row["full_name"],
                        "role": row["role"],
                    },
                    "redirect": "/tenant",
                },
                extra_headers=[("Set-Cookie", cookie_val)],
            )
        finally:
            conn.close()

    def _handle_logout(self) -> None:
        expired = f"{SESSION_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
        self._send_json(200, {"ok": True}, extra_headers=[("Set-Cookie", expired)])

    # ==========================================================
    # PUBLIC CATALOG & BOOKING HANDLERS
    # ==========================================================
    def _handle_get_public_catalog(self) -> None:
        conn = get_connection(self.db_path)
        try:
            settings_rows = conn.execute("SELECT key, value FROM settings").fetchall()
            settings = {r["key"]: r["value"] for r in settings_rows if r["key"] != "session_secret"}

            kost_rows = conn.execute(
                """
                SELECT r.*, NULL AS ruko_name
                FROM rooms r
                WHERE r.property_type = 'kost'
                ORDER BY r.id ASC
                """
            ).fetchall()
            kost_rooms = [_row_to_room_dict(r) for r in kost_rows]

            ruko_rows = conn.execute("SELECT * FROM rukos ORDER BY id ASC").fetchall()
            rukos = []
            for rk in ruko_rows:
                r_rooms = conn.execute(
                    """
                    SELECT r.*, CAST(? AS TEXT) AS ruko_name
                    FROM rooms r
                    WHERE r.property_type = 'ruko' AND r.ruko_id = ?
                    ORDER BY r.id ASC
                    """,
                    (rk["name"], rk["id"]),
                ).fetchall()
                room_list = [_row_to_room_dict(rm) for rm in r_rooms]
                available_count = sum(1 for rm in room_list if rm["status"] == "Tersedia")
                rukos.append(
                    {
                        "id": rk["id"],
                        "name": rk["name"],
                        "address": rk["address"],
                        "description": rk["description"] or "",
                        "floor_info": rk["floor_info"] or "",
                        "video_url": rk["video_url"] or "",
                        "status": rk["status"],
                        "total_rooms": len(room_list),
                        "available_rooms": available_count,
                        "rooms": room_list,
                    }
                )

            self._send_json(
                200,
                {
                    "settings": settings,
                    "kost_rooms": kost_rooms,
                    "rukos": rukos,
                },
            )
        finally:
            conn.close()

    def _handle_get_room_detail(self, room_id: int) -> None:
        conn = get_connection(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT r.*, rk.name AS ruko_name, rk.address AS ruko_address,
                       rk.description AS ruko_description, rk.floor_info AS ruko_floor_info
                FROM rooms r
                LEFT JOIN rukos rk ON rk.id = r.ruko_id
                WHERE r.id = ?
                """,
                (room_id,),
            ).fetchone()
            if not row:
                self._send_json(404, {"error": "Kamar tidak ditemukan."})
                return

            settings_rows = conn.execute("SELECT key, value FROM settings").fetchall()
            settings = {r["key"]: r["value"] for r in settings_rows if r["key"] != "session_secret"}

            room_data = _row_to_room_dict(row)
            v_url = room_data["video_url"]
            upload_file = v_url.split("/api/public/uploads/", 1)[1].strip("/") if v_url.startswith("/api/public/uploads/") else ""
            room_data["video_exists"] = bool(
                v_url
                and (
                    (not v_url.startswith("http") and os.path.isfile(os.path.join(BASE_DIR, v_url.lstrip("/\\"))))
                    or (upload_file and os.path.isfile(os.path.join(UPLOAD_VIDEO_DIR, upload_file)))
                    or (IS_VERCEL and v_url.lstrip("/\\").startswith(("public/", "images/")))
                )
            )
            ruko_info = None
            if row["ruko_id"]:
                ruko_info = {
                    "id": row["ruko_id"],
                    "name": row["ruko_name"],
                    "address": row["ruko_address"],
                    "description": row["ruko_description"],
                    "floor_info": row["ruko_floor_info"],
                }

            self._send_json(200, {"room": room_data, "ruko": ruko_info, "settings": settings})
        finally:
            conn.close()

    def _handle_create_booking(self, body: dict) -> None:
        customer_name = (body.get("customer_name") or "").strip()
        customer_phone = (body.get("customer_phone") or "").strip()
        room_id = _to_optional_int(body.get("room_id"))
        planned_check_in = (body.get("planned_check_in") or "").strip()
        notes = (body.get("notes") or "").strip()

        if not customer_name or not customer_phone:
            self._send_json(400, {"error": "Nama lengkap dan nomor WhatsApp wajib diisi."})
            return

        conn = get_connection(self.db_path)
        try:
            room_name = "Informasi Umum Ketersediaan Kamar"
            if room_id:
                r = conn.execute("SELECT id, name FROM rooms WHERE id = ?", (room_id,)).fetchone()
                if r:
                    room_name = r["name"]
                else:
                    room_id = None

            cur = conn.execute(
                """
                INSERT INTO bookings (room_id, customer_name, customer_phone, planned_check_in, notes, status)
                VALUES (?, ?, ?, ?, ?, 'Baru')
                """,
                (room_id, customer_name, customer_phone, planned_check_in, notes),
            )
            conn.commit()
            self._send_json(
                201,
                {
                    "ok": True,
                    "booking_id": cur.lastrowid,
                    "room_name": room_name,
                    "message": "Permintaan pemesanan berhasil dicatat!",
                },
            )
        finally:
            conn.close()

    # ==========================================================
    # TENANT / CUSTOMER DASHBOARD HANDLERS
    # ==========================================================
    def _handle_get_tenant_dashboard(self, user: dict) -> None:
        conn = get_connection(self.db_path)
        try:
            tenancies_rows = conn.execute(
                """
                SELECT t.*, r.name AS room_name, r.property_type, r.video_url, r.floor,
                       rk.name AS ruko_name
                FROM tenancies t
                JOIN rooms r ON r.id = t.room_id
                LEFT JOIN rukos rk ON rk.id = r.ruko_id
                WHERE t.user_id = ? OR (t.tenant_phone != '' AND t.tenant_phone = ?)
                ORDER BY t.is_active DESC, t.id DESC
                """,
                (user["id"], user.get("phone") or "__none__"),
            ).fetchall()

            tenancies = []
            for row in tenancies_rows:
                item = dict(row)
                item.update(_compute_due_meta(row["next_due_date"], row["payment_status"]))
                tenancies.append(item)

            notif_rows = conn.execute(
                """
                SELECT n.*
                FROM notifications n
                LEFT JOIN tenancies t ON t.id = n.tenancy_id
                WHERE n.channel = 'in_app'
                  AND (n.user_id = ? OR t.user_id = ?)
                ORDER BY n.id DESC
                LIMIT 30
                """,
                (user["id"], user["id"]),
            ).fetchall()

            self._send_json(
                200,
                {
                    "user": user,
                    "tenancies": tenancies,
                    "notifications": [dict(n) for n in notif_rows],
                },
            )
        finally:
            conn.close()

    def _handle_mark_notifications_read(self, user: dict) -> None:
        conn = get_connection(self.db_path)
        try:
            conn.execute(
                """
                UPDATE notifications SET status = 'read'
                WHERE channel = 'in_app' AND user_id = ?
                """,
                (user["id"],),
            )
            conn.commit()
            self._send_json(200, {"ok": True})
        finally:
            conn.close()

    # ==========================================================
    # OWNER DASHBOARD & CRUD HANDLERS
    # ==========================================================
    def _handle_get_owner_overview(self, owner: dict) -> None:
        conn = get_connection(self.db_path)
        try:
            rooms_rows = conn.execute(
                """
                SELECT r.*, rk.name AS ruko_name
                FROM rooms r
                LEFT JOIN rukos rk ON rk.id = r.ruko_id
                ORDER BY r.property_type ASC, r.id ASC
                """
            ).fetchall()
            rooms = [_row_to_room_dict(r) for r in rooms_rows]

            rukos_rows = conn.execute("SELECT * FROM rukos ORDER BY id ASC").fetchall()
            rukos = [dict(rk) for rk in ruko_rows] if (ruko_rows := rukos_rows) else []

            tenancy_rows = conn.execute(
                """
                SELECT t.*, r.name AS room_name, r.property_type, rk.name AS ruko_name
                FROM tenancies t
                JOIN rooms r ON r.id = t.room_id
                LEFT JOIN rukos rk ON rk.id = r.ruko_id
                ORDER BY t.is_active DESC, t.next_due_date ASC
                """
            ).fetchall()
            tenancies = []
            h3_count = 0
            for t in tenancy_rows:
                td = dict(t)
                meta = _compute_due_meta(t["next_due_date"], t["payment_status"])
                td.update(meta)
                if t["is_active"] and meta["is_h3_reminder_active"]:
                    h3_count += 1
                tenancies.append(td)

            bookings_rows = conn.execute(
                """
                SELECT b.*, r.name AS room_name
                FROM bookings b
                LEFT JOIN rooms r ON r.id = b.room_id
                ORDER BY b.id DESC
                LIMIT 50
                """
            ).fetchall()

            notif_rows = conn.execute(
                """
                SELECT * FROM notifications
                ORDER BY id DESC
                LIMIT 50
                """
            ).fetchall()

            users_rows = conn.execute(
                "SELECT id, username, full_name, phone, email, role FROM users ORDER BY id ASC"
            ).fetchall()

            settings_rows = conn.execute("SELECT key, value FROM settings").fetchall()
            settings = {r["key"]: r["value"] for r in settings_rows if r["key"] != "session_secret"}
            cfg = load_config()

            available_videos = []
            seen_urls = set()
            video_dirs = [
                (os.path.join(BASE_DIR, "public", "assets", "videos"), "public/assets/videos"),
            ]
            if UPLOAD_VIDEO_DIR != os.path.join(BASE_DIR, "public", "assets", "videos"):
                video_dirs.append((UPLOAD_VIDEO_DIR, "/api/public/uploads"))
            for folder, url_prefix in video_dirs:
                if os.path.isdir(folder):
                    for fname in sorted(os.listdir(folder)):
                        if os.path.splitext(fname)[1].lower() in (".mp4", ".mov", ".webm", ".m4v"):
                            vurl = f"{url_prefix}/{fname}"
                            if vurl not in seen_urls:
                                seen_urls.add(vurl)
                                available_videos.append({"filename": fname, "url": vurl})

            stats = {
                "total_kost_rooms": sum(1 for r in rooms if r["property_type"] == "kost"),
                "total_ruko": len(rukos),
                "total_ruko_rooms": sum(1 for r in rooms if r["property_type"] == "ruko"),
                "available_rooms": sum(1 for r in rooms if r["status"] == "Tersedia"),
                "active_tenancies": sum(1 for t in tenancies if t["is_active"]),
                "h3_alerts": h3_count,
                "new_bookings": sum(1 for b in bookings_rows if b["status"] == "Baru"),
            }

            self._send_json(
                200,
                {
                    "owner": owner,
                    "is_vercel": IS_VERCEL,
                    "stats": stats,
                    "rooms": rooms,
                    "rukos": rukos,
                    "available_videos": available_videos,
                    "tenancies": tenancies,
                    "bookings": [dict(b) for b in bookings_rows],
                    "notifications": [dict(n) for n in notif_rows],
                    "users": [dict(u) for u in users_rows],
                    "settings": settings,
                },
            )
        finally:
            conn.close()

    def _handle_owner_upload_video(self, query_str: str) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "Header Content-Length tidak valid."})
            return

        max_bytes = 4_400_000 if IS_VERCEL else 200_000_000
        if length <= 0:
            self._send_json(400, {"error": "File video kosong."})
            return
        if length > max_bytes:
            limit_mb = "4.4 MB (batas Vercel serverless)" if IS_VERCEL else "200 MB"
            self._send_json(413, {"error": f"Ukuran video melebihi batas {limit_mb}."})
            return

        qs = urllib.parse.parse_qs(query_str)
        orig_name = (qs.get("filename") or ["video-kamar.mp4"])[0]
        base, ext = os.path.splitext(os.path.basename(orig_name))
        ext = ext.lower()
        if ext not in (".mp4", ".mov", ".webm", ".m4v"):
            self._send_json(400, {"error": "Format video harus .mp4, .mov, .webm, atau .m4v."})
            return

        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", base).strip("-").lower() or "video-kamar"
        safe_name = f"{slug}-{int(time.time())}{ext}"
        os.makedirs(UPLOAD_VIDEO_DIR, exist_ok=True)
        dest_path = os.path.join(UPLOAD_VIDEO_DIR, safe_name)

        written = 0
        with open(dest_path, "wb") as f:
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                f.write(chunk)
                written += len(chunk)
                remaining -= len(chunk)

        if written != length:
            try:
                os.remove(dest_path)
            except OSError:
                pass
            self._send_json(400, {"error": "Upload terputus sebelum file selesai dikirim."})
            return

        video_url = f"/api/public/uploads/{safe_name}" if IS_VERCEL else f"public/assets/videos/{safe_name}"
        self._send_json(201, {"ok": True, "video_url": video_url, "filename": safe_name, "size": written})

    def _handle_owner_create_room(self, body: dict) -> None:
        property_type = body.get("property_type", "kost")
        if property_type not in ("kost", "ruko"):
            self._send_json(400, {"error": "Tipe properti harus 'kost' atau 'ruko'."})
            return

        ruko_id = _to_optional_int(body.get("ruko_id"))
        if property_type == "ruko" and not ruko_id:
            self._send_json(400, {"error": "Kamar Ruko wajib dihubungkan ke salah satu Ruko."})
            return
        if property_type == "kost":
            ruko_id = None

        name = (body.get("name") or "").strip()
        room_type = (body.get("room_type") or "Isian Lengkap").strip()
        price = int(body.get("price") or 700000)
        status = body.get("status", "Tersedia")
        if status not in ("Tersedia", "Dipesan", "Terisi"):
            status = "Tersedia"

        features = body.get("features") or []
        if isinstance(features, str):
            features = [line.strip() for line in features.splitlines() if line.strip()]

        video_url = (body.get("video_url") or "").strip()
        fallback_image = (body.get("fallback_image") or "images/interior-kamar.jpeg").strip()
        floor = (body.get("floor") or "Lantai 1").strip()
        description = (body.get("description") or "").strip()

        if not name:
            self._send_json(400, {"error": "Nama kamar wajib diisi."})
            return

        conn = get_connection(self.db_path)
        try:
            cur = conn.execute(
                """
                INSERT INTO rooms (
                    property_type, ruko_id, name, room_type, price, features_json,
                    status, video_url, fallback_image, floor, description
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    property_type,
                    ruko_id,
                    name,
                    room_type,
                    price,
                    json.dumps(features, ensure_ascii=False),
                    status,
                    video_url,
                    fallback_image,
                    floor,
                    description,
                ),
            )
            conn.commit()
            self._send_json(201, {"ok": True, "id": cur.lastrowid})
        finally:
            conn.close()

    def _handle_owner_update_room(self, room_id: int, body: dict) -> None:
        conn = get_connection(self.db_path)
        try:
            existing = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if not existing:
                self._send_json(404, {"error": "Kamar tidak ditemukan."})
                return

            property_type = body.get("property_type", existing["property_type"])
            if property_type not in ("kost", "ruko"):
                self._send_json(400, {"error": "Kategori properti harus 'kost' atau 'ruko'."})
                return

            ruko_id = _to_optional_int(body["ruko_id"]) if "ruko_id" in body else existing["ruko_id"]
            if property_type == "kost":
                ruko_id = None
            else:
                if not ruko_id:
                    self._send_json(400, {"error": "Kamar Ruko wajib memilih bangunan Ruko."})
                    return
                rk_exists = conn.execute("SELECT id FROM rukos WHERE id = ?", (ruko_id,)).fetchone()
                if not rk_exists:
                    self._send_json(400, {"error": "Bangunan Ruko yang dipilih tidak ditemukan."})
                    return

            raw_price = body.get("price", existing["price"])
            try:
                parsed_price = int(raw_price) if raw_price not in (None, "") else int(existing["price"])
            except (TypeError, ValueError):
                self._send_json(400, {"error": "Harga sewa harus berupa angka yang valid."})
                return
            if parsed_price < 0:
                self._send_json(400, {"error": "Harga sewa tidak boleh bernilai negatif."})
                return

            status_val = body.get("status", existing["status"])
            if status_val not in ("Tersedia", "Dipesan", "Terisi"):
                status_val = existing["status"]

            features_val = existing["features_json"]
            if "features" in body:
                feats = body["features"]
                if isinstance(feats, str):
                    feats = [x.strip() for x in feats.splitlines() if x.strip()]
                features_val = json.dumps(feats, ensure_ascii=False)

            conn.execute(
                """
                UPDATE rooms SET
                    property_type = ?,
                    ruko_id = ?,
                    name = ?,
                    room_type = ?,
                    price = ?,
                    features_json = ?,
                    status = ?,
                    video_url = ?,
                    fallback_image = ?,
                    floor = ?,
                    description = ?
                WHERE id = ?
                """,
                (
                    property_type,
                    ruko_id,
                    (body.get("name") or existing["name"]).strip(),
                    (body.get("room_type") or existing["room_type"]).strip(),
                    parsed_price,
                    features_val,
                    status_val,
                    body.get("video_url", existing["video_url"] or ""),
                    body.get("fallback_image", existing["fallback_image"] or ""),
                    body.get("floor", existing["floor"] or "Lantai 1"),
                    body.get("description", existing["description"] or ""),
                    room_id,
                ),
            )
            conn.commit()
            self._send_json(200, {"ok": True})
        finally:
            conn.close()

    def _handle_owner_delete_room(self, room_id: int) -> None:
        conn = get_connection(self.db_path)
        try:
            conn.execute("DELETE FROM rooms WHERE id = ?", (room_id,))
            conn.commit()
            self._send_json(200, {"ok": True})
        finally:
            conn.close()

    def _handle_owner_create_ruko(self, body: dict) -> None:
        name = (body.get("name") or "").strip()
        address = (body.get("address") or "").strip()
        if not name or not address:
            self._send_json(400, {"error": "Nama dan alamat Ruko wajib diisi."})
            return

        conn = get_connection(self.db_path)
        try:
            cur = conn.execute(
                """
                INSERT INTO rukos (name, address, description, floor_info, video_url, status)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    address,
                    (body.get("description") or "").strip(),
                    (body.get("floor_info") or "2 Lantai").strip(),
                    (body.get("video_url") or "").strip(),
                    body.get("status", "Tersedia"),
                ),
            )
            conn.commit()
            self._send_json(201, {"ok": True, "id": cur.lastrowid})
        finally:
            conn.close()

    def _handle_owner_update_ruko(self, ruko_id: int, body: dict) -> None:
        conn = get_connection(self.db_path)
        try:
            existing = conn.execute("SELECT * FROM rukos WHERE id = ?", (ruko_id,)).fetchone()
            if not existing:
                self._send_json(404, {"error": "Ruko tidak ditemukan."})
                return
            conn.execute(
                """
                UPDATE rukos SET
                    name = ?, address = ?, description = ?, floor_info = ?, video_url = ?, status = ?
                WHERE id = ?
                """,
                (
                    (body.get("name") or existing["name"]).strip(),
                    (body.get("address") or existing["address"]).strip(),
                    body.get("description", existing["description"] or ""),
                    body.get("floor_info", existing["floor_info"] or ""),
                    body.get("video_url", existing["video_url"] or ""),
                    body.get("status", existing["status"]),
                    ruko_id,
                ),
            )
            conn.commit()
            self._send_json(200, {"ok": True})
        finally:
            conn.close()

    def _handle_owner_delete_ruko(self, ruko_id: int) -> None:
        conn = get_connection(self.db_path)
        try:
            conn.execute("DELETE FROM rukos WHERE id = ?", (ruko_id,))
            conn.commit()
            self._send_json(200, {"ok": True})
        finally:
            conn.close()

    def _handle_owner_create_tenancy(self, body: dict) -> None:
        room_id = _to_optional_int(body.get("room_id"))
        tenant_name = (body.get("tenant_name") or "").strip()
        tenant_phone = (body.get("tenant_phone") or "").strip()
        tenant_email = (body.get("tenant_email") or "").strip()
        check_in_date = (body.get("check_in_date") or datetime.date.today().isoformat()).strip()
        user_id = _to_optional_int(body.get("user_id"))
        payment_status = body.get("payment_status", "Belum Bayar")
        notes = (body.get("notes") or "").strip()

        if not room_id or not tenant_name or not tenant_phone:
            self._send_json(400, {"error": "Kamar, nama penghuni, dan nomor HP wajib diisi."})
            return

        try:
            parse_iso_date(check_in_date)
        except ValueError:
            self._send_json(400, {"error": "Format tanggal masuk harus YYYY-MM-DD."})
            return

        conn = get_connection(self.db_path)
        try:
            room = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if not room:
                self._send_json(404, {"error": "Kamar tidak ditemukan."})
                return

            monthly_rent = int(body.get("monthly_rent") or room["price"])
            next_due_date = (body.get("next_due_date") or "").strip()
            if not next_due_date:
                next_due_date = compute_next_due_from_checkin(check_in_date)

            # Deactivate previous active tenancy on the same room
            conn.execute("UPDATE tenancies SET is_active = 0 WHERE room_id = ? AND is_active = 1", (room_id,))

            cur = conn.execute(
                """
                INSERT INTO tenancies (
                    room_id, user_id, tenant_name, tenant_phone, tenant_email,
                    check_in_date, next_due_date, monthly_rent, payment_status, is_active, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    room_id,
                    user_id,
                    tenant_name,
                    tenant_phone,
                    tenant_email,
                    check_in_date,
                    next_due_date,
                    monthly_rent,
                    payment_status,
                    notes,
                ),
            )
            conn.execute("UPDATE rooms SET status = 'Terisi' WHERE id = ?", (room_id,))
            conn.commit()
            self._send_json(201, {"ok": True, "id": cur.lastrowid, "next_due_date": next_due_date})
        finally:
            conn.close()

    def _handle_owner_update_tenancy(self, tenancy_id: int, body: dict) -> None:
        conn = get_connection(self.db_path)
        try:
            existing = conn.execute("SELECT * FROM tenancies WHERE id = ?", (tenancy_id,)).fetchone()
            if not existing:
                self._send_json(404, {"error": "Data penghuni tidak ditemukan."})
                return

            check_in_date = (body.get("check_in_date") or existing["check_in_date"]).strip()
            next_due_date = (body.get("next_due_date") or existing["next_due_date"]).strip()
            payment_status = body.get("payment_status", existing["payment_status"])
            is_active = int(body.get("is_active", existing["is_active"]))

            # Convenience action: mark paid & automatically roll next_due_date forward 1 month
            if body.get("action") == "mark_paid_next_month":
                due_obj = parse_iso_date(existing["next_due_date"])
                next_due_date = add_one_month(due_obj).isoformat()
                payment_status = "Lunas"

            conn.execute(
                """
                UPDATE tenancies SET
                    tenant_name = ?,
                    tenant_phone = ?,
                    tenant_email = ?,
                    check_in_date = ?,
                    next_due_date = ?,
                    monthly_rent = ?,
                    payment_status = ?,
                    is_active = ?,
                    notes = ?,
                    updated_at = datetime('now', 'localtime')
                WHERE id = ?
                """,
                (
                    (body.get("tenant_name") or existing["tenant_name"]).strip(),
                    (body.get("tenant_phone") or existing["tenant_phone"]).strip(),
                    body.get("tenant_email", existing["tenant_email"] or ""),
                    check_in_date,
                    next_due_date,
                    int(body.get("monthly_rent", existing["monthly_rent"])),
                    payment_status,
                    is_active,
                    body.get("notes", existing["notes"] or ""),
                    tenancy_id,
                ),
            )
            if is_active == 0:
                conn.execute("UPDATE rooms SET status = 'Tersedia' WHERE id = ?", (existing["room_id"],))
            conn.commit()
            self._send_json(200, {"ok": True, "next_due_date": next_due_date, "payment_status": payment_status})
        finally:
            conn.close()

    def _handle_owner_delete_tenancy(self, tenancy_id: int) -> None:
        conn = get_connection(self.db_path)
        try:
            existing = conn.execute("SELECT room_id FROM tenancies WHERE id = ?", (tenancy_id,)).fetchone()
            if existing:
                conn.execute("DELETE FROM tenancies WHERE id = ?", (tenancy_id,))
                conn.execute("UPDATE rooms SET status = 'Tersedia' WHERE id = ?", (existing["room_id"],))
                conn.commit()
            self._send_json(200, {"ok": True})
        finally:
            conn.close()

    def _handle_owner_update_booking(self, booking_id: int, body: dict) -> None:
        status = body.get("status", "Diproses")
        if status not in ("Baru", "Diproses", "Disetujui", "Ditolak"):
            self._send_json(400, {"error": "Status booking tidak valid."})
            return
        conn = get_connection(self.db_path)
        try:
            conn.execute("UPDATE bookings SET status = ? WHERE id = ?", (status, booking_id))
            conn.commit()
            self._send_json(200, {"ok": True})
        finally:
            conn.close()

    def _handle_owner_update_settings(self, body: dict) -> None:
        conn = get_connection(self.db_path)
        try:
            for key in ("tiktok_url", "owner_whatsapp"):
                if key in body and body[key] is not None:
                    conn.execute(
                        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                        (key, str(body[key]).strip()),
                    )
            conn.commit()
        finally:
            conn.close()

        # Also update config.json when basic contact/social settings are provided
        cfg = load_config()
        cfg_changed = False
        if "tiktok_url" in body and body["tiktok_url"]:
            cfg["tiktok_url"] = str(body["tiktok_url"]).strip()
            cfg_changed = True
        if "owner_whatsapp" in body and body["owner_whatsapp"]:
            cfg["owner_whatsapp"] = str(body["owner_whatsapp"]).strip()
            cfg_changed = True

        if cfg_changed:
            try:
                with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, indent=2, ensure_ascii=False)
            except OSError:
                pass

        self._send_json(200, {"ok": True})


def start_reminder_scheduler(db_path: str = DEFAULT_DB_PATH, stop_event: threading.Event | None = None) -> threading.Thread:
    """Run H-3 payment reminder checks periodically in a daemon background thread."""
    cfg = load_config()
    interval = max(60, int(cfg.get("reminder", {}).get("check_interval_seconds", 3600)))

    def _loop() -> None:
        # Initial check 3 seconds after server startup
        time.sleep(3)
        while not (stop_event and stop_event.is_set()):
            try:
                res = run_h3_reminder_check(db_path)
                if res["reminders_triggered"] > 0:
                    print(f"[Scheduler H-3] Mengirim {res['reminders_triggered']} pengingat baru.")
            except Exception as exc:
                print(f"[Scheduler H-3] Error: {exc}")
            if stop_event:
                if stop_event.wait(interval):
                    break
            else:
                time.sleep(interval)

    thread = threading.Thread(target=_loop, name="H3ReminderScheduler", daemon=True)
    thread.start()
    return thread


def create_server(host: str = "127.0.0.1", port: int = 8000, db_path: str = DEFAULT_DB_PATH) -> ThreadingHTTPServer:
    """Initialize DB and create ThreadingHTTPServer instance."""
    init_db(db_path)
    server = ThreadingHTTPServer((host, port), KostAppHandler)
    server.daemon_threads = True
    server.db_path = db_path  # type: ignore[attr-defined]
    return server


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    srv = create_server(host, port, DEFAULT_DB_PATH)
    stop_evt = threading.Event()
    start_reminder_scheduler(DEFAULT_DB_PATH, stop_evt)
    print(f"DAD Family Kost server berjalan di http://{host}:{port}")
    print("Login Owner default -> username: owner | password: owner123")
    print("Login Penghuni demo -> username: budi  | password: budi123")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        stop_evt.set()
        srv.server_close()
