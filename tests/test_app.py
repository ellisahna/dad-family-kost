"""Automated integration tests for DAD Family Kost backend, RBAC, Ruko->Room, and H-3 reminders."""

import datetime
import io
import json
import os
import sys
import tempfile
import unittest
from http import cookies
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import KostAppHandler
from db import (
    _DbRow,
    _PgConnectionWrapper,
    add_one_month,
    compute_next_due_from_checkin,
    ensure_db_initialized,
    get_connection,
    init_db,
    is_postgres_target,
    prepare_pg_connect_args,
    translate_sql_for_postgres,
)
from notifier import run_h3_reminder_check


class InMemoryClient:
    """Dispatches real HTTP requests directly through KostAppHandler with cookie persistence."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self.cookies: dict[str, str] = {}

    def request(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict, str]:
        status, headers, raw = self.request_raw(method, path, body)
        return status, headers, raw.decode("utf-8", errors="replace")

    def request_raw(
        self,
        method: str,
        path: str,
        body: dict | bytes | None = None,
        content_type: str | None = None,
    ) -> tuple[int, dict, bytes]:
        if isinstance(body, (bytes, bytearray)):
            raw_body = bytes(body)
        elif body is not None:
            raw_body = json.dumps(body).encode("utf-8")
        else:
            raw_body = b""
        req_headers: dict[str, str] = {}
        if body is not None:
            req_headers["Content-Type"] = content_type or (
                "application/octet-stream" if isinstance(body, (bytes, bytearray)) else "application/json"
            )
            req_headers["Content-Length"] = str(len(raw_body))
        if self.cookies:
            req_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())

        rfile = io.BytesIO(raw_body)
        wfile = io.BytesIO()

        captured = {"status": 200, "headers": []}

        class _TestHandler(KostAppHandler):
            def __init__(self_inner) -> None:
                self_inner.server = SimpleNamespace(db_path=self.db_path)
                self_inner.path = path
                self_inner.command = method
                self_inner.headers = req_headers
                self_inner.rfile = rfile
                self_inner.wfile = wfile
                self_inner.request_version = "HTTP/1.1"
                self_inner.client_address = ("127.0.0.1", 12345)

            def send_response(self_inner, code: int, message: str | None = None) -> None:
                captured["status"] = code

            def send_header(self_inner, keyword: str, value: str) -> None:
                captured["headers"].append((keyword, value))

            def end_headers(self_inner) -> None:
                pass

            def log_message(self_inner, format: str, *args) -> None:
                pass

        handler = _TestHandler()
        getattr(handler, f"do_{method}")()

        resp_headers = {}
        for k, v in captured["headers"]:
            if k.lower() == "set-cookie":
                jar = cookies.SimpleCookie()
                jar.load(v)
                for name, morsel in jar.items():
                    if morsel["max-age"] == "0":
                        self.cookies.pop(name, None)
                    else:
                        self.cookies[name] = morsel.value
            resp_headers[k] = v

        return captured["status"], resp_headers, wfile.getvalue()


class DADFamilyKostTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test.db")
        init_db(self.db_path)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_public_catalog_has_kost_and_ruko_relation(self) -> None:
        client = InMemoryClient(self.db_path)
        status, _, body = client.request("GET", "/api/public/catalog")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(len(data["kost_rooms"]), 5)
        self.assertGreaterEqual(len(data["rukos"]), 1)

        self.assertEqual(
            [r["name"] for r in data["kost_rooms"]],
            [
                "Kamar 2 Lantai 1 - Kos Kosongan",
                "Kamar 3 Lantai 1 - Kos Isian",
                "Kamar 4 Lantai 1 - Kos Isian",
                "Kamar 5 Lantai 1 - Kos dengan AC",
                "Kamar 6 Lantai 2 - Kos dengan AC",
            ],
        )
        self.assertEqual(
            [r["fallback_image"] for r in data["kost_rooms"]],
            [
                "images/pintu-2.jpeg",
                "images/pintu-3.jpeg",
                "images/pintu-4.jpeg",
                "images/pintu-5.jpeg",
                "images/pintu-6.jpeg",
            ],
        )

        first_ruko = data["rukos"][0]
        self.assertEqual(len(first_ruko["rooms"]), 1)
        self.assertEqual(first_ruko["available_rooms"], 1)
        self.assertEqual(first_ruko["rooms"][0]["name"], "Ruko Unit 1 Area Usaha + Kamar Dalam")
        self.assertEqual(first_ruko["rooms"][0]["fallback_image"], "images/pintu-1.jpeg")

        ruko_room_id = first_ruko["rooms"][0]["id"]
        st2, _, detail_body = client.request("GET", f"/api/public/rooms/{ruko_room_id}")
        self.assertEqual(st2, 200)
        detail = json.loads(detail_body)
        self.assertIsNotNone(detail["ruko"])
        self.assertEqual(detail["room"]["property_type"], "ruko")
        self.assertEqual(detail["room"]["video_url"], "public/assets/videos/review-ruko.mp4")

    def test_owner_route_protection_and_rbac(self) -> None:
        # 1. Anonymous user accessing /owner must be redirected to /login
        anon = InMemoryClient(self.db_path)
        status, headers, _ = anon.request("GET", "/owner")
        self.assertEqual(status, 302)
        self.assertIn("/login", headers.get("Location", ""))

        # 2. Anonymous user accessing /api/owner/overview gets 401
        st_api_anon, _, _ = anon.request("GET", "/api/owner/overview")
        self.assertEqual(st_api_anon, 401)

        # 3. Customer ('budi') gets 403 Forbidden on /owner and /api/owner/overview
        cust = InMemoryClient(self.db_path)
        st_login, _, _ = cust.request("POST", "/api/auth/login", {"username": "budi", "password": "budi123"})
        self.assertEqual(st_login, 200)

        st_cust_owner, _, _ = cust.request("GET", "/owner")
        self.assertEqual(st_cust_owner, 403)

        st_cust_api, _, _ = cust.request("GET", "/api/owner/overview")
        self.assertEqual(st_cust_api, 403)

        # 4. Owner ('owner') can access /owner and /api/owner/overview and create Ruko + Room
        owner = InMemoryClient(self.db_path)
        st_own_login, _, _ = owner.request(
            "POST", "/api/auth/login", {"username": "owner", "password": "owner123"}
        )
        self.assertEqual(st_own_login, 200)

        st_own_page, _, html = owner.request("GET", "/owner")
        self.assertEqual(st_own_page, 200)
        self.assertIn("Dashboard Khusus Owner", html)

        st_own_api, _, overview_json = owner.request("GET", "/api/owner/overview")
        self.assertEqual(st_own_api, 200)
        overview = json.loads(overview_json)
        self.assertGreaterEqual(overview["stats"]["h3_alerts"], 1)

        # Owner creates a new Ruko and a new room inside it
        st_rk, _, rk_resp = owner.request(
            "POST",
            "/api/owner/rukos",
            {"name": "Ruko Baru Comal", "address": "Jl. Ahmad Yani No. 8", "floor_info": "2 Lantai"},
        )
        self.assertEqual(st_rk, 201)
        new_ruko_id = json.loads(rk_resp)["id"]

        st_rm, _, rm_resp = owner.request(
            "POST",
            "/api/owner/rooms",
            {
                "property_type": "ruko",
                "ruko_id": new_ruko_id,
                "name": "Ruko Baru Kamar 1",
                "room_type": "Isian AC",
                "price": 1000000,
                "status": "Tersedia",
                "video_url": "public/assets/videos/ruko-2-kamar-1.mp4",
            },
        )
        self.assertEqual(st_rm, 201)

    def test_monthly_due_date_and_h3_reminder_scheduler(self) -> None:
        self.assertEqual(add_one_month(datetime.date(2026, 1, 31)), datetime.date(2026, 2, 28))
        self.assertEqual(compute_next_due_from_checkin("2026-12-05"), "2027-01-05")

        summary1 = run_h3_reminder_check(self.db_path)
        self.assertEqual(summary1["reminders_triggered"], 1)
        self.assertEqual(summary1["details"][0]["reminder_type"], "H-3")

        summary2 = run_h3_reminder_check(self.db_path)
        self.assertEqual(summary2["reminders_triggered"], 0)
        self.assertEqual(summary2["skipped_already_notified"], 1)

        conn = get_connection(self.db_path)
        try:
            channels = [
                r["channel"]
                for r in conn.execute("SELECT channel FROM notifications ORDER BY id ASC").fetchall()
            ]
            self.assertEqual(channels, ["in_app", "whatsapp"])
        finally:
            conn.close()

        # If Fonnte becomes configured later, running check again retries simulated WhatsApp
        from unittest.mock import patch
        with patch("notifier.send_fonnte_whatsapp", return_value=("sent", '{"status":true}')):
            summary3 = run_h3_reminder_check(
                self.db_path,
                config_override={
                    "fonnte": {"enabled": True, "api_token": "dummy-token"},
                    "reminder": {"days_before_due": 3},
                },
            )
            self.assertEqual(summary3["reminders_triggered"], 1)
            self.assertTrue(summary3["details"][0]["retried"])

        conn = get_connection(self.db_path)
        try:
            wa_status = conn.execute(
                "SELECT status FROM notifications WHERE channel = 'whatsapp' ORDER BY id DESC LIMIT 1"
            ).fetchone()["status"]
            self.assertEqual(wa_status, "sent")
        finally:
            conn.close()

    def test_booking_submission_persists_to_db(self) -> None:
        client = InMemoryClient(self.db_path)
        status, _, body = client.request(
            "POST",
            "/api/public/bookings",
            {
                "room_id": 6,
                "customer_name": "Siti Rahma",
                "customer_phone": "085612345678",
                "planned_check_in": "2026-12-15",
                "notes": "Mau survey ruko unit 1",
            },
        )
        self.assertEqual(status, 201)
        resp = json.loads(body)
        self.assertTrue(resp["ok"])
        self.assertIn("Ruko Unit 1", resp["room_name"])

    def test_welcome_audio_asset_served(self) -> None:
        client = InMemoryClient(self.db_path)
        status, headers, raw = client.request_raw("GET", "/public/assets/audio/selamat-datang.mp3")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "audio/mpeg")
        self.assertGreater(len(raw), 100000)

    def test_facility_review_videos_served_with_range(self) -> None:
        client = InMemoryClient(self.db_path)
        for path in (
            "/public/assets/videos/review-type-1-lantai-bawah.mp4",
            "/public/assets/videos/review-type-2-lantai-atas.mp4",
            "/public/assets/videos/review-type-1-lantai-bawah.mov",
            "/public/assets/videos/review-type-2-lantai-atas.mov",
            "/public/assets/videos/review-ruko.mp4",
        ):
            status, headers, raw = client.request_raw("GET", path)
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("Content-Type"), "video/mp4")
            self.assertGreater(len(raw), 1_000_000)

    def test_owner_video_upload_and_ui_cleanup(self) -> None:
        sample_mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"\x00" * 64)
        with patch("app.UPLOAD_VIDEO_DIR", self.tmpdir.name):
            anon = InMemoryClient(self.db_path)
            st_anon, _, _ = anon.request_raw(
                "POST", "/api/owner/upload-video?filename=demo.mp4", sample_mp4, "video/mp4"
            )
            self.assertEqual(st_anon, 401)

            cust = InMemoryClient(self.db_path)
            cust.request("POST", "/api/auth/login", {"username": "budi", "password": "budi123"})
            st_cust, _, _ = cust.request_raw(
                "POST", "/api/owner/upload-video?filename=demo.mp4", sample_mp4, "video/mp4"
            )
            self.assertEqual(st_cust, 403)

            owner = InMemoryClient(self.db_path)
            owner.request("POST", "/api/auth/login", {"username": "owner", "password": "owner123"})
            st_ok, _, raw_ok = owner.request_raw(
                "POST", "/api/owner/upload-video?filename=demo.mp4", sample_mp4, "video/mp4"
            )
            self.assertEqual(st_ok, 201)
            resp_ok = json.loads(raw_ok.decode("utf-8"))
            self.assertTrue(resp_ok["video_url"].startswith("public/assets/videos/") or resp_ok["video_url"].startswith("/api/public/uploads/"))

            st_get, hdr_get, body_get = anon.request_raw("GET", f"/api/public/uploads/{resp_ok['filename']}")
            self.assertEqual(st_get, 200)
            self.assertEqual(hdr_get.get("Content-Type"), "video/mp4")
            self.assertEqual(body_get, sample_mp4)

            with patch("app.IS_VERCEL", True):
                st_v, _, raw_v = owner.request_raw(
                    "POST", "/api/owner/upload-video?filename=vercel-demo.mp4", sample_mp4, "video/mp4"
                )
                self.assertEqual(st_v, 201)
                vercel_url = json.loads(raw_v.decode("utf-8"))["video_url"]
                self.assertTrue(vercel_url.startswith("/api/public/uploads/"))
                st_vg, _, body_vg = anon.request_raw("GET", vercel_url)
                self.assertEqual(st_vg, 200)
                self.assertEqual(body_vg, sample_mp4)

        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(base_dir, "login.html"), encoding="utf-8") as f:
            login_html = f.read()
        self.assertNotIn("demo-box", login_html)
        self.assertNotIn("owner123", login_html)
        self.assertNotIn("budi123", login_html)

        with open(os.path.join(base_dir, "owner.html"), encoding="utf-8") as f:
            owner_html = f.read()
        self.assertNotIn("setFonnteToken", owner_html)
        self.assertNotIn("setFonnteEnabled", owner_html)
        self.assertIn("uploadVideoAsset", owner_html)
        self.assertIn("<video controls", owner_html)
        self.assertIn("quickEditRoomSelect", owner_html)
        self.assertIn("rVideoPreset", owner_html)
        self.assertIn("cancelEditRoomBtn", owner_html)
        self.assertIn("uploadingVideoMap", owner_html)

        with open(os.path.join(base_dir, "index.html"), encoding="utf-8") as f:
            index_html = f.read()
        self.assertNotIn("wa.me", index_html.split("async function handleBooking")[1].split("function scrollToSection")[0])

        with open(os.path.join(base_dir, "room.html"), encoding="utf-8") as f:
            room_html = f.read()
        self.assertNotIn("wa.me", room_html.split("async function submitRoomBooking")[1])

    def test_owner_edit_room_validation_and_available_videos(self) -> None:
        owner = InMemoryClient(self.db_path)
        owner.request("POST", "/api/auth/login", {"username": "owner", "password": "owner123"})

        st_ov, _, body_ov = owner.request("GET", "/api/owner/overview")
        self.assertEqual(st_ov, 200)
        ov = json.loads(body_ov)
        self.assertIn("available_videos", ov)
        self.assertGreaterEqual(len(ov["available_videos"]), 2)

        first_room = ov["rooms"][0]
        st_bad_price, _, _ = owner.request(
            "PUT",
            f"/api/owner/rooms/{first_room['id']}",
            {"price": "bukan-angka"},
        )
        self.assertEqual(st_bad_price, 400)

        st_bad_ruko, _, _ = owner.request(
            "PUT",
            f"/api/owner/rooms/{first_room['id']}",
            {"property_type": "ruko", "ruko_id": 99999},
        )
        self.assertEqual(st_bad_ruko, 400)

        st_ok, _, _ = owner.request(
            "PUT",
            f"/api/owner/rooms/{first_room['id']}",
            {
                "property_type": "kost",
                "name": "Kamar 1 Updated",
                "room_type": first_room["room_type"],
                "price": 650000,
                "status": "Tersedia",
                "floor": "Lantai 1",
                "video_url": "public/assets/videos/review-type-2-lantai-atas.mp4",
                "features": "Kamar mandi dalam\nDapur",
                "description": "Sudah diperbarui.",
            },
        )
        self.assertEqual(st_ok, 200)

        _, _, body_ov2 = owner.request("GET", "/api/owner/overview")
        updated = next(r for r in json.loads(body_ov2)["rooms"] if r["id"] == first_room["id"])
        self.assertEqual(updated["name"], "Kamar 1 Updated")
        self.assertEqual(updated["price"], 650000)
        self.assertEqual(updated["video_url"], "public/assets/videos/review-type-2-lantai-atas.mp4")

    def test_postgres_supabase_translation_and_pooler_config(self) -> None:
        self.assertTrue(is_postgres_target("postgres://user:pass@aws-0.pooler.supabase.com:6543/postgres"))
        self.assertTrue(is_postgres_target("postgresql://user:pass@localhost:5432/db"))
        self.assertFalse(is_postgres_target(self.db_path))

        dsn, kwargs = prepare_pg_connect_args("postgres://postgres.abc:secret@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres")
        self.assertTrue(dsn.startswith("postgresql://"))
        self.assertEqual(kwargs.get("sslmode"), "require")
        self.assertIsNone(kwargs.get("prepare_threshold"))

        local_dsn, local_kwargs = prepare_pg_connect_args("postgresql://postgres:pass@localhost:5432/postgres")
        self.assertEqual(local_dsn, "postgresql://postgres:pass@localhost:5432/postgres")
        self.assertNotIn("sslmode", local_kwargs)

        row = _DbRow([("id", 7), ("name", "Kamar 1")])
        self.assertEqual(row["id"], 7)
        self.assertEqual(row[0], 7)
        self.assertEqual(dict(row), {"id": 7, "name": "Kamar 1"})

        # Verify SQL translation handles ?, quotes, datetime, ON CONFLICT, and RETURNING id
        sql_ins, exp_id = translate_sql_for_postgres(
            "INSERT INTO bookings (room_id, customer_name, notes) VALUES (?, ?, 'halo?')"
        )
        self.assertTrue(exp_id)
        self.assertIn("VALUES (%s, %s, 'halo?') RETURNING id", sql_ins)

        sql_set, exp_set = translate_sql_for_postgres("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)")
        self.assertFalse(exp_set)
        self.assertIn("ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", sql_set)

        sql_ign, exp_ign = translate_sql_for_postgres("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)")
        self.assertFalse(exp_ign)
        self.assertIn("ON CONFLICT (key) DO NOTHING", sql_ign)

        sql_upd, exp_upd = translate_sql_for_postgres(
            "UPDATE tenancies SET updated_at = datetime('now', 'localtime') WHERE id = ?"
        )
        self.assertFalse(exp_upd)
        self.assertIn("TO_CHAR(NOW() AT TIME ZONE 'Asia/Jakarta', 'YYYY-MM-DD HH24:MI:SS')", sql_upd)
        self.assertTrue(sql_upd.endswith("WHERE id = %s"))

        # Verify _PgConnectionWrapper captures RETURNING id cleanly
        executed = []

        class _FakeCur:
            rowcount = 1

            def execute(self, q, params=None):
                executed.append((q, params))

            def fetchone(self):
                return _DbRow([("id", 42)])

            def fetchall(self):
                return []

        class _FakeRawConn:
            def cursor(self):
                return _FakeCur()

            def commit(self):
                pass

            def rollback(self):
                pass

            def close(self):
                pass

        pg_conn = _PgConnectionWrapper(_FakeRawConn())
        cur = pg_conn.execute("INSERT INTO bookings (customer_name) VALUES (?)", ("Andi",))
        self.assertEqual(cur.lastrowid, 42)
        self.assertEqual(executed[0][1], ("Andi",))

        # Verify ensure_db_initialized caches Postgres target after first init
        pg_url = "postgresql://postgres.test:pw@aws-0.pooler.supabase.com:6543/postgres"
        with patch("db.init_db") as mock_init:
            ensure_db_initialized(pg_url)
            ensure_db_initialized(pg_url)
            mock_init.assert_called_once_with(pg_url)

    def test_door_image_migration_is_idempotent(self) -> None:
        conn = get_connection(self.db_path)
        try:
            conn.execute("DELETE FROM settings WHERE key = 'door_image_order_v9'")
            kost_rows = conn.execute(
                "SELECT id FROM rooms WHERE property_type = 'kost' ORDER BY id ASC"
            ).fetchall()
            # Simulate shifted/duplicated state (3, 4, 5, 5, 6) from Vercel screenshot
            broken_imgs = [3, 4, 5, 5, 6]
            for img_num, row in zip(broken_imgs, kost_rows):
                conn.execute(
                    "UPDATE rooms SET fallback_image = ? WHERE id = ?",
                    (f"images/pintu-{img_num}.jpeg", row["id"]),
                )
            conn.execute(
                "UPDATE rooms SET fallback_image = ? WHERE property_type = 'ruko'",
                ("images/pintu-6.jpeg",),
            )
            conn.commit()
        finally:
            conn.close()

        init_db(self.db_path)
        init_db(self.db_path)

        conn = get_connection(self.db_path)
        try:
            kost_imgs = [
                r["fallback_image"]
                for r in conn.execute(
                    "SELECT fallback_image FROM rooms WHERE property_type = 'kost' ORDER BY id ASC"
                ).fetchall()
            ]
            ruko_imgs = [
                r["fallback_image"]
                for r in conn.execute(
                    "SELECT fallback_image FROM rooms WHERE property_type = 'ruko' ORDER BY id ASC"
                ).fetchall()
            ]
            self.assertEqual(
                kost_imgs,
                [
                    "images/pintu-2.jpeg",
                    "images/pintu-3.jpeg",
                    "images/pintu-4.jpeg",
                    "images/pintu-5.jpeg",
                    "images/pintu-6.jpeg",
                ],
            )
            self.assertEqual(ruko_imgs, ["images/pintu-1.jpeg"])
        finally:
            conn.close()


        # Also verify old Kamar 1..5 / Type 1 / • / () names migrate cleanly to Kamar 2..6
        conn = get_connection(self.db_path)
        try:
            conn.execute("DELETE FROM settings WHERE key = 'kost_room_numbering_v4'")
            conn.execute("DELETE FROM settings WHERE key = 'clean_room_names_v5'")
            old_names = [
                "Kamar 1 (Type 1 • Lantai 1 - Kos Kosongan)",
                "Kamar 2 (Type 1 • Lantai 1 - Kos Isian)",
                "Kamar 3 (Type 1 • Lantai 1 - Kos Isian)",
                "Kamar 4 (Type 1 • Lantai 1 - Kos dengan AC)",
                "Kamar 5 (Type 2 • Lantai 2 - Kos dengan AC)",
            ]
            kost_ids = [
                r["id"]
                for r in conn.execute(
                    "SELECT id FROM rooms WHERE property_type = 'kost' ORDER BY id ASC"
                ).fetchall()
            ]
            for rid, old_name in zip(kost_ids, old_names):
                conn.execute("UPDATE rooms SET name = ? WHERE id = ?", (old_name, rid))
            conn.commit()
        finally:
            conn.close()

        init_db(self.db_path)
        conn = get_connection(self.db_path)
        try:
            migrated_names = [
                r["name"]
                for r in conn.execute(
                    "SELECT name FROM rooms WHERE property_type = 'kost' ORDER BY id ASC"
                ).fetchall()
            ]
            self.assertEqual(
                migrated_names,
                [
                    "Kamar 2 Lantai 1 - Kos Kosongan",
                    "Kamar 3 Lantai 1 - Kos Isian",
                    "Kamar 4 Lantai 1 - Kos Isian",
                    "Kamar 5 Lantai 1 - Kos dengan AC",
                    "Kamar 6 Lantai 2 - Kos dengan AC",
                ],
            )
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
