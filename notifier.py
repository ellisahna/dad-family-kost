"""H-3 due-date checker and notification dispatcher (In-App & WhatsApp via Fonnte)."""

import datetime
import json
import urllib.error
import urllib.parse
import urllib.request

from db import DEFAULT_DB_PATH, get_connection, load_config, parse_iso_date


def format_rupiah(amount: int) -> str:
    """Format integer amount as Indonesian Rupiah string."""
    return f"Rp {amount:,.0f}".replace(",", ".")


def normalize_whatsapp_number(phone: str) -> str:
    """Convert Indonesian phone number like 0812... into 62812... format."""
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if digits.startswith("0"):
        return "62" + digits[1:]
    if digits.startswith("62"):
        return digits
    if digits.startswith("8"):
        return "62" + digits
    return digits


def send_fonnte_whatsapp(phone: str, message: str, cfg: dict) -> tuple[str, str]:
    """
    Send WhatsApp notification using Fonnte API (https://api.fonnte.com/send).
    Returns (status, detail) where status is 'sent', 'simulated', or 'failed'.
    """
    fonnte = cfg.get("fonnte", {})
    token = (fonnte.get("api_token") or "").strip()
    enabled = bool(fonnte.get("enabled"))
    target = normalize_whatsapp_number(phone)

    if not enabled or not token or token == "ISI_TOKEN_FONNTE_ANDA_DI_SINI":
        return (
            "simulated",
            "Token Fonnte belum diisi/diaktifkan di config.json — notifikasi dicatat di log.",
        )

    api_url = fonnte.get("api_url", "https://api.fonnte.com/send")
    payload = urllib.parse.urlencode({"target": target, "message": message}).encode("utf-8")
    req = urllib.request.Request(
        api_url,
        data=payload,
        headers={
            "Authorization": token,
            "User-Agent": "DADFamilyKost/2.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            body = resp.read().decode("utf-8", errors="ignore")
            try:
                parsed = json.loads(body)
                if parsed.get("status") is False:
                    return ("failed", parsed.get("reason") or parsed.get("detail") or body[:300])
            except json.JSONDecodeError:
                pass
            return ("sent", body[:300])
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="ignore")
        return ("failed", f"HTTP {exc.code}: {err_body[:250]}")
    except urllib.error.URLError as exc:
        return ("failed", str(exc))


def run_h3_reminder_check(
    db_path: str = DEFAULT_DB_PATH,
    today: datetime.date | None = None,
    config_override: dict | None = None,
) -> dict:
    """
    Check all active unpaid tenancies where next_due_date is within H-3 (days_left <= 3).
    Creates idempotent notifications for the billing cycle (in_app & whatsapp).
    """
    if today is None:
        today = datetime.date.today()

    cfg = config_override if config_override is not None else load_config()
    days_before = int(cfg.get("reminder", {}).get("days_before_due", 3))

    conn = get_connection(db_path)
    summary = {
        "checked_date": today.isoformat(),
        "total_active_unpaid": 0,
        "reminders_triggered": 0,
        "skipped_already_notified": 0,
        "details": [],
    }

    try:
        rows = conn.execute(
            """
            SELECT t.*, r.name AS room_name, r.property_type, rk.name AS ruko_name
            FROM tenancies t
            JOIN rooms r ON r.id = t.room_id
            LEFT JOIN rukos rk ON rk.id = r.ruko_id
            WHERE t.is_active = 1 AND t.payment_status != 'Lunas'
            """
        ).fetchall()

        summary["total_active_unpaid"] = len(rows)

        for row in rows:
            due_date = parse_iso_date(row["next_due_date"])
            days_left = (due_date - today).days

            if days_left > days_before:
                continue

            if days_left == 0:
                reminder_type = "H-0"
                time_label = "HARI INI (Jatuh Tempo)"
            elif days_left < 0:
                reminder_type = "Terlambat"
                time_label = f"TERLAMBAT {abs(days_left)} hari"
            else:
                reminder_type = f"H-{days_left}"
                time_label = f"{days_left} hari lagi (H-{days_left})"

            lokasi_kamar = (
                f"{row['room_name']} ({row['ruko_name']})" if row["ruko_name"] else row["room_name"]
            )
            nominal = format_rupiah(row["monthly_rent"])
            title = f"Pengingat Pembayaran Kost ({reminder_type}): {lokasi_kamar}"
            message = (
                f"Halo {row['tenant_name']}, tagihan sewa {lokasi_kamar} sebesar {nominal} "
                f"akan jatuh tempo pada {row['next_due_date']} ({time_label}). "
                f"Silakan lakukan pembayaran atau konfirmasi ke Bpk. Sutrisno (0823-1373-6013). Terima kasih!"
            )

            # Avoid duplicate in-app notification for the same tenancy, due_date, and reminder_type,
            # BUT retry WhatsApp if it was previously 'simulated' and Fonnte is now active.
            existing = conn.execute(
                """
                SELECT id FROM notifications
                WHERE tenancy_id = ? AND due_date = ? AND reminder_type = ? AND channel = 'in_app'
                """,
                (row["id"], row["next_due_date"], reminder_type),
            ).fetchone()

            if existing:
                retried = False
                fonnte_ready = bool(
                    cfg.get("fonnte", {}).get("enabled")
                    and (cfg.get("fonnte", {}).get("api_token") or "").strip()
                )

                wa_row = conn.execute(
                    """
                    SELECT id, status FROM notifications
                    WHERE tenancy_id = ? AND due_date = ? AND reminder_type = ? AND channel = 'whatsapp'
                    """,
                    (row["id"], row["next_due_date"], reminder_type),
                ).fetchone()
                if fonnte_ready and wa_row and wa_row["status"] != "sent":
                    wa_status, wa_detail = send_fonnte_whatsapp(row["tenant_phone"], message, cfg)
                    conn.execute(
                        "UPDATE notifications SET status = ?, message = ?, created_at = datetime('now', 'localtime') WHERE id = ?",
                        (wa_status, f"{message} | Status Fonnte: {wa_detail}", wa_row["id"]),
                    )
                    retried = True

                if retried:
                    summary["reminders_triggered"] += 1
                    summary["details"].append(
                        {
                            "tenancy_id": row["id"],
                            "tenant_name": row["tenant_name"],
                            "room_name": lokasi_kamar,
                            "due_date": row["next_due_date"],
                            "days_left": days_left,
                            "reminder_type": reminder_type,
                            "retried": True,
                        }
                    )
                else:
                    summary["skipped_already_notified"] += 1
                continue

            # 1. In-App notification (for Tenant dashboard & Owner monitor)
            conn.execute(
                """
                INSERT INTO notifications (
                    user_id, tenancy_id, channel, recipient, title, message,
                    due_date, reminder_type, status
                ) VALUES (?, ?, 'in_app', ?, ?, ?, ?, ?, 'unread')
                """,
                (
                    row["user_id"],
                    row["id"],
                    row["tenant_name"],
                    title,
                    message,
                    row["next_due_date"],
                    reminder_type,
                ),
            )

            # 2. WhatsApp via Fonnte
            wa_status, wa_detail = send_fonnte_whatsapp(row["tenant_phone"], message, cfg)
            conn.execute(
                """
                INSERT INTO notifications (
                    user_id, tenancy_id, channel, recipient, title, message,
                    due_date, reminder_type, status
                ) VALUES (?, ?, 'whatsapp', ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["user_id"],
                    row["id"],
                    row["tenant_phone"],
                    title,
                    f"{message} | Status Fonnte: {wa_detail}",
                    row["next_due_date"],
                    reminder_type,
                    wa_status,
                ),
            )

            summary["reminders_triggered"] += 1
            summary["details"].append(
                {
                    "tenancy_id": row["id"],
                    "tenant_name": row["tenant_name"],
                    "room_name": lokasi_kamar,
                    "due_date": row["next_due_date"],
                    "days_left": days_left,
                    "reminder_type": reminder_type,
                    "wa_status": wa_status,
                }
            )

        conn.commit()
        return summary
    finally:
        conn.close()
