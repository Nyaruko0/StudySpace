import argparse
import hashlib
import hmac
import json
import secrets
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
DATABASE = ROOT / "studyspace.sqlite3"
DAILY_QUOTA = 3
MAX_BATCH_HOURS = 3
SESSION_COOKIE = "studyspace_session"
SESSION_TTL_HOURS = 24
PBKDF2_ITERS = 120_000

AVAILABILITY = """
SELECT s.id, s.day, s.hour, r.id AS room_id, r.name, r.zone, r.seats,
       r.room_type, r.has_whiteboard, r.has_display
FROM slot s
JOIN room r ON r.id = s.room_id
WHERE s.day = ?
  AND r.is_active = 1
  AND r.seats >= ?
  AND (? = 'all' OR r.room_type = ?)
  AND (? = 0 OR r.has_whiteboard = 1)
  AND (? = 0 OR r.has_display = 1)
  AND (s.day > ? OR s.hour > ?)
  AND (
    SELECT count(*)
    FROM slot s2
    WHERE s2.room_id = s.room_id
      AND s2.day = s.day
      AND s2.hour >= s.hour
      AND s2.hour < s.hour + ?
      AND NOT EXISTS (
        SELECT 1 FROM booking b
        WHERE b.slot_id = s2.id AND b.status IN ('active', 'checked_in')
      )
  ) = ?
ORDER BY s.hour, r.name
"""

# Simplified availability query aligned with leading index columns (r.is_active, r.seats)
BENCHMARK_AVAILABILITY = """
SELECT s.id, s.hour, r.name, r.zone, r.seats
FROM slot s
JOIN room r ON r.id = s.room_id
WHERE s.day = ? AND r.is_active = 1 AND r.seats >= ?
  AND NOT EXISTS (
    SELECT 1 FROM booking b
    WHERE b.slot_id = s.id AND b.status IN ('active', 'checked_in')
  )
ORDER BY s.hour, r.name
"""


def now_clock():
    """Return current (iso_date, current_hour) for expiration and check-in windows."""
    current = datetime.now()
    return current.date().isoformat(), current.hour


def hash_password(password: str, salt: str | None = None) -> str:
    salt_hex = secrets.token_hex(16) if salt is None else salt
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt_hex.encode("utf-8"), PBKDF2_ITERS
    ).hex()
    return f"pbkdf2_sha256${salt_hex}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, salt_hex, expected = stored.split("$", 2)
    except ValueError:
        return False
    if algo != "pbkdf2_sha256":
        return False
    candidate = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt_hex.encode("utf-8"), PBKDF2_ITERS
    ).hex()
    return hmac.compare_digest(candidate, expected)


def connect(path=None):
    db = sqlite3.connect(DATABASE if path is None else path, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA journal_mode = WAL")
    db.execute("PRAGMA busy_timeout = 5000")
    return db


def ensure_horizon(db, days_ahead=14):
    """Ensure slots exist for all rooms across [today - 2, today + days_ahead)."""
    today = date.today()
    days = [(today + timedelta(days=n)).isoformat() for n in range(-2, days_ahead)]
    room_ids = [row["id"] for row in db.execute("SELECT id FROM room").fetchall()]
    db.executemany(
        "INSERT OR IGNORE INTO slot(room_id, day, hour) VALUES (?, ?, ?)",
        ((rid, day, hour) for rid in room_ids for day in days for hour in range(9, 20)),
    )


def seed_demo_activity(db, clock=None):
    """Populate realistic baseline bookings and waitlists on a fresh database."""
    if db.execute("SELECT count(*) FROM booking").fetchone()[0] > 0:
        return
    today_str, current_hour = now_clock() if clock is None else clock
    today = date.fromisoformat(today_str)
    yesterday = (today - timedelta(days=1)).isoformat()
    tomorrow = (today + timedelta(days=1)).isoformat()
    day2 = (today + timedelta(days=2)).isoformat()

    def slot_id(room_id, day_str, hour):
        row = db.execute(
            "SELECT id FROM slot WHERE room_id = ? AND day = ? AND hour = ?",
            (room_id, day_str, hour),
        ).fetchone()
        return row["id"] if row else None

    # Historical records (yesterday: checked_in, cancelled, no_show)
    history = [
        (1, yesterday, 10, 1, "checked_in"),
        (2, yesterday, 10, 2, "checked_in"),
        (3, yesterday, 14, 3, "no_show"),
        (4, yesterday, 15, 4, "checked_in"),
        (5, yesterday, 11, 5, "cancelled"),
        (6, yesterday, 16, 6, "checked_in"),
    ]
    for rid, d, hr, sid, st in history:
        sl = slot_id(rid, d, hr)
        if sl:
            db.execute(
                "INSERT INTO booking(slot_id, student_id, status, checked_in_at, closed_at) "
                "VALUES (?, ?, ?, CASE WHEN ? = 'checked_in' THEN datetime('now', '-1 day') END, "
                "CASE WHEN ? IN ('cancelled', 'no_show') THEN datetime('now', '-1 day') END)",
                (sl, sid, st, st, st),
            )

    # In-progress slots for today (when within operating hours 09:00-19:59) so staff can verify live check-in / no-show
    if 9 <= current_hour <= 19:
        for rid, sid in [(1, 1), (2, 2)]:
            sl = slot_id(rid, today_str, current_hour)
            if sl:
                db.execute(
                    "INSERT INTO booking(slot_id, student_id, status) VALUES (?, ?, 'active')",
                    (sl, sid),
                )
        live_sl = slot_id(1, today_str, current_hour)
        if live_sl:
            db.execute("INSERT INTO waitlist(slot_id, student_id) VALUES (?, 4)", (live_sl,))
            db.execute("INSERT INTO waitlist(slot_id, student_id) VALUES (?, 5)", (live_sl,))

    # Upcoming bookings (tomorrow & day+2) + waitlist demand
    upcoming = [
        (1, tomorrow, 10, 1, "active"),
        (2, tomorrow, 10, 2, "active"),
        (3, tomorrow, 14, 3, "active"),
        (3, tomorrow, 15, 3, "active"),
        (4, tomorrow, 14, 4, "active"),
        (5, day2, 11, 5, "active"),
        (6, day2, 14, 6, "active"),
        (8, day2, 15, 2, "active"),
    ]
    for rid, d, hr, sid, st in upcoming:
        sl = slot_id(rid, d, hr)
        if sl:
            db.execute(
                "INSERT INTO booking(slot_id, student_id, status) VALUES (?, ?, ?)",
                (sl, sid, st),
            )

    wait_entries = [
        (1, tomorrow, 10, 4),
        (1, tomorrow, 10, 5),
        (3, tomorrow, 14, 2),
        (4, tomorrow, 14, 6),
    ]
    for rid, d, hr, sid in wait_entries:
        sl = slot_id(rid, d, hr)
        if sl:
            db.execute(
                "INSERT INTO waitlist(slot_id, student_id) VALUES (?, ?)",
                (sl, sid),
            )


def initialize(seed_activity=True):
    with closing(connect()) as db, db:
        db.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))
        db.executemany(
            "INSERT OR IGNORE INTO room(id, name, zone, seats, room_type, has_whiteboard, has_display, is_active) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
            [
                (1, "Cedar", "Library / L2", 4, "quiet", 1, 0),
                (2, "Juniper", "Library / L2", 6, "group", 1, 1),
                (3, "Maple", "Learning Commons / L1", 8, "group", 1, 1),
                (4, "Willow", "Learning Commons / L1", 12, "group", 1, 1),
                (5, "Aspen", "Science Bldg / L3", 6, "quiet", 1, 0),
                (6, "Birch", "Science Bldg / L3", 8, "group", 1, 1),
                (7, "Elm", "Library / L4", 10, "quiet", 0, 0),
                (8, "Oak", "Library / L4", 16, "group", 1, 1),
            ],
        )
        if db.execute("SELECT count(*) FROM student").fetchone()[0] == 0:
            student_pw = hash_password("study123")
            admin_pw = hash_password("admin123")
            db.executemany(
                "INSERT OR IGNORE INTO student(id, student_no, name, password_hash, role) VALUES (?, ?, ?, ?, ?)",
                [
                    (1, "S2026001", "Alice Chen", student_pw, "student"),
                    (2, "S2026002", "Ben Wong", student_pw, "student"),
                    (3, "S2026003", "Chloe Lam", student_pw, "student"),
                    (4, "S2026004", "David Ho", student_pw, "student"),
                    (5, "S2026005", "Emma Lau", student_pw, "student"),
                    (6, "S2026006", "Frank Ng", student_pw, "student"),
                    (7, "ADMIN01", "Facilities Staff", admin_pw, "admin"),
                ],
            )
        ensure_horizon(db)
        if seed_activity:
            seed_demo_activity(db)


def create_session(db, student_id: int) -> str:
    token = secrets.token_urlsafe(32)
    expires_at = (datetime.now() + timedelta(hours=SESSION_TTL_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    db.execute(
        "INSERT INTO user_session(token, student_id, expires_at) VALUES (?, ?, ?)",
        (token, student_id, expires_at),
    )
    return token


def authenticate_token(db, token: str | None):
    if not token:
        return None
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    row = db.execute(
        """
        SELECT st.id, st.student_no, st.name, st.role
        FROM user_session us
        JOIN student st ON st.id = us.student_id
        WHERE us.token = ? AND us.expires_at > ?
        """,
        (token, now_str),
    ).fetchone()
    return dict(row) if row else None


def _slot_is_bookable(slot_row, today_str, current_hour):
    if slot_row is None or slot_row["is_active"] != 1:
        return False
    return slot_row["day"] > today_str or (
        slot_row["day"] == today_str and slot_row["hour"] > current_hour
    )


def _slot_is_in_progress(slot_row, today_str, current_hour):
    if slot_row is None:
        return False
    return slot_row["day"] == today_str and slot_row["hour"] == current_hour


def _promote_next_waiter(db, slot_id, allow_current_hour=False, clock=None):
    """Promote the earliest eligible waiting student in FIFO order.
    Promotes only when the room is active and the slot is upcoming (or in-progress on no-show).
    Skips waiters who already hold an overlapping slot or exceeded daily quota."""
    today_str, current_hour = now_clock() if clock is None else clock
    slot_row = db.execute(
        "SELECT s.id, s.day, s.hour, r.is_active "
        "FROM slot s JOIN room r ON r.id = s.room_id WHERE s.id = ?",
        (slot_id,),
    ).fetchone()
    if slot_row is None or slot_row["is_active"] != 1:
        return None
    eligible_time = _slot_is_bookable(slot_row, today_str, current_hour) or (
        allow_current_hour and _slot_is_in_progress(slot_row, today_str, current_hour)
    )
    if not eligible_time:
        return None

    candidates = db.execute(
        "SELECT id, student_id FROM waitlist "
        "WHERE slot_id = ? AND status = 'waiting' ORDER BY id",
        (slot_id,),
    ).fetchall()
    for entry in candidates:
        try:
            db.execute("SAVEPOINT promote_try")
            db.execute(
                "INSERT INTO booking(slot_id, student_id) VALUES (?, ?)",
                (slot_id, entry["student_id"]),
            )
            db.execute(
                "UPDATE waitlist SET status = 'promoted', updated_at = datetime('now') WHERE id = ?",
                (entry["id"],),
            )
            db.execute("RELEASE SAVEPOINT promote_try")
            return entry["student_id"]
        except sqlite3.IntegrityError as exc:
            db.execute("ROLLBACK TO SAVEPOINT promote_try")
            db.execute("RELEASE SAVEPOINT promote_try")
            msg = str(exc)
            if "STUDENT_TIME_CONFLICT" in msg or "DAILY_QUOTA_EXCEEDED" in msg:
                db.execute(
                    "UPDATE waitlist SET status = 'skipped', updated_at = datetime('now') WHERE id = ?",
                    (entry["id"],),
                )
                continue
            raise
    return None


def mutate(db, action, item, actor, hours=1, clock=None):
    """Execute a transactional write operation with BEGIN IMMEDIATE."""
    today_str, current_hour = now_clock() if clock is None else clock
    student_id = actor["id"]
    db.execute("BEGIN IMMEDIATE")

    if action == "withdraw":
        changed = db.execute(
            "UPDATE waitlist SET status = 'withdrawn', updated_at = datetime('now') "
            "WHERE id = ? AND student_id = ? AND status = 'waiting'",
            (item, student_id),
        ).rowcount
        return {"changed": changed}

    if action == "checkin":
        if actor["role"] != "admin":
            raise PermissionError("Check-in is verified by facilities staff.")
        row = db.execute(
            "SELECT b.id, s.day, s.hour FROM booking b JOIN slot s ON s.id = b.slot_id "
            "WHERE b.id = ? AND b.status = 'active'",
            (item,),
        ).fetchone()
        if row is None:
            return {"changed": 0}
        if row["day"] > today_str or (row["day"] == today_str and row["hour"] > current_hour):
            raise ValueError("Cannot check in before the scheduled hour starts.")
        if row["day"] < today_str or (row["day"] == today_str and row["hour"] < current_hour):
            raise ValueError("Cannot check in after the scheduled hour has ended.")
        db.execute(
            "UPDATE booking SET status = 'checked_in', checked_in_at = datetime('now') WHERE id = ?",
            (item,),
        )
        return {"changed": 1}

    if action == "cancel":
        row = db.execute(
            "SELECT b.id, b.slot_id, s.day, s.hour "
            "FROM booking b JOIN slot s ON s.id = b.slot_id "
            "WHERE b.id = ? AND b.student_id = ? AND b.status = 'active'",
            (item, student_id),
        ).fetchone()
        if row is None:
            return {"changed": 0}
        if row["day"] < today_str or (row["day"] == today_str and row["hour"] <= current_hour):
            raise ValueError("Cannot cancel a slot that has already started.")
        db.execute(
            "UPDATE booking SET status = 'cancelled', closed_at = datetime('now') WHERE id = ?",
            (item,),
        )
        promoted = _promote_next_waiter(db, row["slot_id"], allow_current_hour=False, clock=(today_str, current_hour))
        return {"changed": 1, "promoted_student_id": promoted}

    if action == "no_show":
        if actor["role"] != "admin":
            raise PermissionError("Administrator privileges required.")
        row = db.execute(
            "SELECT b.id, b.slot_id, s.day, s.hour "
            "FROM booking b JOIN slot s ON s.id = b.slot_id "
            "WHERE b.id = ? AND b.status = 'active'",
            (item,),
        ).fetchone()
        if row is None:
            return {"changed": 0}
        if row["day"] > today_str or (row["day"] == today_str and row["hour"] > current_hour):
            raise ValueError("Cannot mark no-show before the scheduled hour starts.")
        if row["day"] < today_str or (row["day"] == today_str and row["hour"] < current_hour):
            raise ValueError("Cannot mark no-show after the scheduled hour has ended.")
        db.execute(
            "UPDATE booking SET status = 'no_show', closed_at = datetime('now') WHERE id = ?",
            (item,),
        )
        promoted = _promote_next_waiter(db, row["slot_id"], allow_current_hour=True, clock=(today_str, current_hour))
        return {"changed": 1, "promoted_student_id": promoted}

    slot_row = db.execute(
        "SELECT s.id, s.room_id, s.day, s.hour, r.is_active "
        "FROM slot s JOIN room r ON r.id = s.room_id WHERE s.id = ?",
        (item,),
    ).fetchone()
    if not _slot_is_bookable(slot_row, today_str, current_hour):
        return {"changed": 0}

    if action == "reserve":
        if actor["role"] != "student":
            raise PermissionError("Switch to a student account to reserve a room.")
        if not 1 <= hours <= MAX_BATCH_HOURS:
            raise ValueError(f"Reserve between 1 and {MAX_BATCH_HOURS} consecutive hours.")
        target_slots = db.execute(
            "SELECT s.id, s.day, s.hour, r.is_active FROM slot s "
            "JOIN room r ON r.id = s.room_id "
            "WHERE s.room_id = ? AND s.day = ? AND s.hour >= ? AND s.hour < ? "
            "ORDER BY s.hour",
            (slot_row["room_id"], slot_row["day"], slot_row["hour"], slot_row["hour"] + hours),
        ).fetchall()
        if len(target_slots) != hours:
            raise ValueError("Requested consecutive hours exceed daily operating schedule.")
        for sl in target_slots:
            if not _slot_is_bookable(sl, today_str, current_hour):
                raise ValueError("One or more requested hours are unavailable.")
            db.execute(
                "INSERT INTO booking(slot_id, student_id) VALUES (?, ?)",
                (sl["id"], student_id),
            )
        return {"changed": hours}

    if action == "waitlist":
        if actor["role"] != "student":
            raise PermissionError("Switch to a student account to join a waitlist.")
        active = db.execute(
            "SELECT student_id FROM booking WHERE slot_id = ? AND status IN ('active', 'checked_in')",
            (item,),
        ).fetchone()
        if active is None or active["student_id"] == student_id:
            raise ValueError("Join the waitlist only for a slot held by another student.")
        overlap = db.execute(
            "SELECT 1 FROM booking b JOIN slot s ON s.id = b.slot_id "
            "WHERE b.student_id = ? AND b.status IN ('active', 'checked_in') "
            "  AND s.day = ? AND s.hour = ?",
            (student_id, slot_row["day"], slot_row["hour"]),
        ).fetchone()
        if overlap is not None:
            raise ValueError("You already have an active reservation at this date and hour.")
        used_today = db.execute(
            "SELECT count(*) FROM booking b JOIN slot s ON s.id = b.slot_id "
            "WHERE b.student_id = ? AND b.status IN ('active', 'checked_in') AND s.day = ?",
            (student_id, slot_row["day"]),
        ).fetchone()[0]
        if used_today >= DAILY_QUOTA:
            raise ValueError(f"Daily limit reached (maximum {DAILY_QUOTA} active hours per day).")
        inserted = db.execute(
            "INSERT INTO waitlist(slot_id, student_id) VALUES (?, ?) "
            "ON CONFLICT(slot_id, student_id) WHERE status = 'waiting' DO NOTHING",
            (item, student_id),
        ).rowcount
        return {"changed": 1, "already_queued": inserted == 0}

    raise ValueError("Unsupported action.")


def map_integrity_error(error):
    msg = str(error)
    if "STUDENT_TIME_CONFLICT" in msg:
        return "You already hold another room during this date and hour."
    if "DAILY_QUOTA_EXCEEDED" in msg:
        return f"Daily limit reached (maximum {DAILY_QUOTA} active hours per day)."
    if "one_active_booking" in msg or "UNIQUE constraint failed: booking.slot_id" in msg:
        return "This slot was already reserved."
    if "UNIQUE constraint failed: room.name" in msg:
        return "A room with this name already exists."
    if "UNIQUE constraint failed: student.student_no" in msg:
        return "This student ID is already registered."
    return "Database constraint prevented this operation."


class BadRequestError(Exception):
    pass


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def respond(self, status, payload, extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if extra_headers:
            for key, val in extra_headers:
                self.send_header(key, val)
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode("utf-8"))

    def session_token(self) -> str | None:
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return None
        jar = SimpleCookie()
        jar.load(raw_cookie)
        morsel = jar.get(SESSION_COOKIE)
        return morsel.value if morsel else None

    def read_json_object(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            raise BadRequestError("Invalid Content-Length header.")
        if length < 0 or length > 65536:
            raise BadRequestError("Request payload size out of bounds.")
        if length == 0:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise BadRequestError("Request body must be valid JSON.")
        if not isinstance(data, dict):
            raise BadRequestError("Request body must be a JSON object.")
        return data

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write((ROOT / "index.html").read_bytes())
            return

        try:
            params = parse_qs(url.query)
            today_str, current_hour = now_clock()
            with closing(connect()) as db:
                actor = authenticate_token(db, self.session_token())
                if actor is None:
                    return self.respond(401, {"error": "Please sign in to continue."})

                if url.path == "/api/auth/me":
                    return self.respond(
                        200,
                        {"user": actor, "server_day": today_str, "server_hour": current_hour},
                    )

                if url.path == "/api/floorplan":
                    day = date.fromisoformat(params.get("day", [today_str])[0])
                    hour = int(params.get("hour", ["10"])[0])
                    seats = int(params.get("seats", ["1"])[0])
                    room_type = params.get("room_type", ["all"])[0]
                    whiteboard = int(params.get("whiteboard", ["0"])[0])
                    display = int(params.get("display", ["0"])[0])
                    if not 9 <= hour <= 19 or seats < 1 or room_type not in {"all", "quiet", "group"}:
                        raise ValueError("Invalid floorplan parameters.")
                    day_iso = day.isoformat()
                    is_past = day_iso < today_str or (day_iso == today_str and hour <= current_hour)
                    rooms = db.execute(
                        """
                        SELECT r.id AS room_id, r.name, r.zone, r.seats, r.room_type,
                               r.has_whiteboard, r.has_display, r.is_active,
                               s.id AS slot_id, s.day, s.hour,
                               b.id AS booking_id, b.student_id AS holder_id, b.status AS booking_status,
                               w.id AS my_waitlist_id,
                               (SELECT count(*) FROM waitlist w2
                                WHERE w2.slot_id = s.id AND w2.status = 'waiting') AS waiting
                        FROM room r
                        LEFT JOIN slot s ON s.room_id = r.id AND s.day = ? AND s.hour = ?
                        LEFT JOIN booking b ON b.slot_id = s.id AND b.status IN ('active', 'checked_in')
                        LEFT JOIN waitlist w ON w.slot_id = s.id AND w.student_id = ? AND w.status = 'waiting'
                        WHERE r.seats >= ?
                          AND (? = 'all' OR r.room_type = ?)
                          AND (? = 0 OR r.has_whiteboard = 1)
                          AND (? = 0 OR r.has_display = 1)
                        ORDER BY r.zone, r.name
                        """,
                        (day_iso, hour, actor["id"], seats, room_type, room_type, whiteboard, display),
                    ).fetchall()
                    room_list = []
                    for r in rooms:
                        item = dict(r)
                        if item["is_active"] != 1:
                            state = "maintenance"
                        elif item["holder_id"] == actor["id"]:
                            state = "yours"
                        elif item["holder_id"] is not None:
                            state = "queued" if item["my_waitlist_id"] is not None else "occupied"
                        elif is_past or item["slot_id"] is None:
                            state = "past"
                        else:
                            state = "available"
                        item["state"] = state
                        item["bookable"] = (state == "available") and (not is_past)
                        item["can_cancel"] = (
                            state == "yours" and item["booking_status"] == "active" and (not is_past)
                        )
                        item["can_join"] = (state == "occupied") and (not is_past)
                        item.pop("holder_id", None)
                        room_list.append(item)

                    hourly = db.execute(
                        """
                        SELECT s.hour,
                               count(*) AS total,
                               sum(CASE WHEN b.id IS NOT NULL THEN 1 ELSE 0 END) AS occupied
                        FROM slot s
                        JOIN room r ON r.id = s.room_id
                        LEFT JOIN booking b ON b.slot_id = s.id AND b.status IN ('active', 'checked_in')
                        WHERE s.day = ?
                          AND r.is_active = 1
                          AND r.seats >= ?
                          AND (? = 'all' OR r.room_type = ?)
                          AND (? = 0 OR r.has_whiteboard = 1)
                          AND (? = 0 OR r.has_display = 1)
                        GROUP BY s.hour
                        ORDER BY s.hour
                        """,
                        (day_iso, seats, room_type, room_type, whiteboard, display),
                    ).fetchall()
                    return self.respond(
                        200,
                        {
                            "day": day_iso,
                            "hour": hour,
                            "is_past": is_past,
                            "rooms": room_list,
                            "hourly": [dict(h) for h in hourly],
                        },
                    )

                if url.path in {"/api/slots", "/api/occupied", "/api/analytics"}:
                    day = date.fromisoformat(params.get("day", [today_str])[0])
                    seats = int(params.get("seats", ["1"])[0])
                    hours = int(params.get("hours", ["1"])[0])
                    room_type = params.get("room_type", ["all"])[0]
                    whiteboard = int(params.get("whiteboard", ["0"])[0])
                    display = int(params.get("display", ["0"])[0])
                    if seats < 1 or not 1 <= hours <= MAX_BATCH_HOURS or room_type not in {"all", "quiet", "group"}:
                        raise ValueError("Invalid filter parameters.")

                    if url.path == "/api/slots":
                        rows = db.execute(
                            AVAILABILITY,
                            (
                                day.isoformat(),
                                seats,
                                room_type,
                                room_type,
                                whiteboard,
                                display,
                                today_str,
                                current_hour,
                                hours,
                                hours,
                            ),
                        ).fetchall()
                        return self.respond(200, [dict(r) for r in rows])

                    if url.path == "/api/occupied":
                        rows = db.execute(
                            """
                            SELECT d.id, d.day, d.hour, r.id AS room_id, r.name, r.zone, r.seats,
                                   r.room_type, r.has_whiteboard, r.has_display, d.waiting,
                                   CASE WHEN b.student_id = ? THEN 'held'
                                        WHEN w.id IS NOT NULL THEN 'queued'
                                        ELSE 'join' END AS action
                            FROM slot_demand d
                            JOIN room r ON r.id = d.room_id
                            JOIN booking b ON b.slot_id = d.id AND b.status IN ('active', 'checked_in')
                            LEFT JOIN waitlist w ON w.slot_id = d.id
                              AND w.student_id = ? AND w.status = 'waiting'
                            WHERE d.day = ?
                              AND r.is_active = 1
                              AND r.seats >= ?
                              AND (? = 'all' OR r.room_type = ?)
                              AND (? = 0 OR r.has_whiteboard = 1)
                              AND (? = 0 OR r.has_display = 1)
                              AND (d.day > ? OR d.hour > ?)
                            ORDER BY d.hour, r.name
                            """,
                            (
                                actor["id"],
                                actor["id"],
                                day.isoformat(),
                                seats,
                                room_type,
                                room_type,
                                whiteboard,
                                display,
                                today_str,
                                current_hour,
                            ),
                        ).fetchall()
                        return self.respond(200, [dict(r) for r in rows])

                    # /api/analytics: room summary + peak hour distribution
                    until = day + timedelta(days=7)
                    rooms = db.execute(
                        """
                        SELECT r.name, r.zone, r.room_type,
                               count(*) AS slots,
                               sum(d.occupied) AS occupied,
                               sum(d.checked_in) AS checked_in,
                               sum(d.no_shows) AS no_shows,
                               sum(d.waiting) AS waiting,
                               round(100.0 * sum(d.occupied) / count(*), 1) AS utilization
                        FROM slot_demand d
                        JOIN room r ON r.id = d.room_id
                        WHERE d.day >= ? AND d.day < ?
                          AND r.is_active = 1
                          AND r.seats >= ?
                          AND (? = 'all' OR r.room_type = ?)
                          AND (? = 0 OR r.has_whiteboard = 1)
                          AND (? = 0 OR r.has_display = 1)
                        GROUP BY r.id
                        ORDER BY utilization DESC, waiting DESC, r.name
                        """,
                        (day.isoformat(), until.isoformat(), seats, room_type, room_type, whiteboard, display),
                    ).fetchall()
                    hours_dist = db.execute(
                        """
                        SELECT d.hour,
                               count(*) AS slots,
                               sum(d.occupied) AS occupied,
                               sum(d.waiting) AS waiting,
                               round(100.0 * sum(d.occupied) / count(*), 1) AS utilization
                        FROM slot_demand d
                        JOIN room r ON r.id = d.room_id
                        WHERE d.day >= ? AND d.day < ?
                          AND r.is_active = 1
                          AND r.seats >= ?
                          AND (? = 'all' OR r.room_type = ?)
                          AND (? = 0 OR r.has_whiteboard = 1)
                          AND (? = 0 OR r.has_display = 1)
                        GROUP BY d.hour
                        ORDER BY d.hour
                        """,
                        (day.isoformat(), until.isoformat(), seats, room_type, room_type, whiteboard, display),
                    ).fetchall()
                    return self.respond(
                        200,
                        {
                            "rooms": [dict(r) for r in rooms],
                            "hours": [dict(r) for r in hours_dist],
                        },
                    )

                if url.path == "/api/bookings":
                    rows = db.execute(
                        """
                        SELECT b.id AS id, b.status, s.day, s.hour, r.name, r.zone,
                               'booking' AS kind, NULL AS position, b.created_at AS timestamp
                        FROM booking b
                        JOIN slot s ON s.id = b.slot_id
                        JOIN room r ON r.id = s.room_id
                        WHERE b.student_id = ?
                        UNION ALL
                        SELECT w.id AS id, w.status, s.day, s.hour, r.name, r.zone,
                               'queue', CASE WHEN w.status = 'waiting' THEN (
                                   SELECT count(*) FROM waitlist ahead
                                   WHERE ahead.slot_id = w.slot_id
                                     AND ahead.status = 'waiting' AND ahead.id <= w.id
                               ) END, w.created_at AS timestamp
                        FROM waitlist w
                        JOIN slot s ON s.id = w.slot_id
                        JOIN room r ON r.id = s.room_id
                        WHERE w.student_id = ?
                        ORDER BY day DESC, hour, kind, id DESC
                        """,
                        (actor["id"], actor["id"]),
                    ).fetchall()
                    return self.respond(200, [dict(r) for r in rows])

                if url.path == "/api/admin/overview":
                    if actor["role"] != "admin":
                        return self.respond(403, {"error": "Administrator privileges required."})
                    rooms = db.execute(
                        "SELECT id, name, zone, seats, room_type, has_whiteboard, has_display, is_active "
                        "FROM room ORDER BY id"
                    ).fetchall()
                    active_bookings = db.execute(
                        """
                        SELECT b.id, b.status, s.day, s.hour, r.name AS room_name,
                               st.name AS student_name, st.student_no,
                               CASE WHEN s.day = ? AND s.hour = ? THEN 1 ELSE 0 END AS in_progress
                        FROM booking b
                        JOIN slot s ON s.id = b.slot_id
                        JOIN room r ON r.id = s.room_id
                        JOIN student st ON st.id = b.student_id
                        WHERE b.status IN ('active', 'checked_in')
                          AND (s.day > ? OR (s.day = ? AND s.hour + 1 > ?))
                        ORDER BY s.day, s.hour, r.name
                        """,
                        (today_str, current_hour, today_str, today_str, current_hour),
                    ).fetchall()
                    return self.respond(
                        200,
                        {
                            "rooms": [dict(r) for r in rooms],
                            "bookings": [dict(r) for r in active_bookings],
                            "server_day": today_str,
                            "server_hour": current_hour,
                        },
                    )

                return self.respond(404, {"error": "Route unavailable."})
        except (ValueError, OverflowError):
            self.respond(400, {"error": "Enter valid date and filter parameters."})

    def do_POST(self):
        url = urlsplit(self.path)
        parts = url.path.strip("/").split("/")
        params = parse_qs(url.query)

        try:
            with closing(connect()) as db, db:
                # Public auth routes
                if parts == ["api", "auth", "login"]:
                    body = self.read_json_object()
                    student_no = str(body.get("student_no", "")).strip().upper()
                    password = str(body.get("password", ""))
                    if not student_no or not password:
                        return self.respond(400, {"error": "Enter your ID and password."})
                    row = db.execute(
                        "SELECT id, student_no, name, password_hash, role FROM student WHERE upper(student_no) = ?",
                        (student_no,),
                    ).fetchone()
                    if row is None or not verify_password(password, row["password_hash"]):
                        return self.respond(401, {"error": "Invalid ID or password."})
                    db.execute("BEGIN IMMEDIATE")
                    token = create_session(db, row["id"])
                    user = {k: row[k] for k in ("id", "student_no", "name", "role")}
                    cookie = f"{SESSION_COOKIE}={token}; HttpOnly; SameSite=Lax; Path=/; Max-Age={SESSION_TTL_HOURS * 3600}"
                    return self.respond(200, {"ok": True, "user": user}, [("Set-Cookie", cookie)])

                if parts == ["api", "auth", "register"]:
                    body = self.read_json_object()
                    student_no = str(body.get("student_no", "")).strip().upper()
                    name = str(body.get("name", "")).strip()
                    password = str(body.get("password", ""))
                    if not student_no or len(student_no) < 4 or not name or len(password) < 6:
                        return self.respond(
                            400,
                            {"error": "Provide a valid student ID (4+ chars), name, and password (6+ chars)."},
                        )
                    db.execute("BEGIN IMMEDIATE")
                    cur = db.execute(
                        "INSERT INTO student(student_no, name, password_hash, role) VALUES (?, ?, ?, 'student')",
                        (student_no, name, hash_password(password)),
                    )
                    token = create_session(db, cur.lastrowid)
                    user = {"id": cur.lastrowid, "student_no": student_no, "name": name, "role": "student"}
                    cookie = f"{SESSION_COOKIE}={token}; HttpOnly; SameSite=Lax; Path=/; Max-Age={SESSION_TTL_HOURS * 3600}"
                    return self.respond(201, {"ok": True, "user": user}, [("Set-Cookie", cookie)])

                if parts == ["api", "auth", "logout"]:
                    token = self.session_token()
                    if token:
                        db.execute("BEGIN IMMEDIATE")
                        db.execute("DELETE FROM user_session WHERE token = ?", (token,))
                    clear = f"{SESSION_COOKIE}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0"
                    return self.respond(200, {"ok": True}, [("Set-Cookie", clear)])

                # All routes below require an authenticated session
                actor = authenticate_token(db, self.session_token())
                if actor is None:
                    return self.respond(401, {"error": "Please sign in to continue."})

                if parts == ["api", "admin", "reset"]:
                    if actor["role"] != "admin":
                        return self.respond(403, {"error": "Administrator privileges required."})
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("DELETE FROM waitlist")
                    db.execute("DELETE FROM booking")
                    db.execute("DELETE FROM slot WHERE room_id > 8")
                    db.execute("DELETE FROM room WHERE id > 8")
                    db.execute("UPDATE room SET is_active = 1")
                    ensure_horizon(db)
                    seed_demo_activity(db)
                    return self.respond(200, {"ok": True})

                if parts == ["api", "admin", "rooms"]:
                    if actor["role"] != "admin":
                        return self.respond(403, {"error": "Administrator privileges required."})
                    body = self.read_json_object()
                    name = str(body.get("name", "")).strip()
                    zone = str(body.get("zone", "")).strip()
                    try:
                        seats = int(body.get("seats", 4))
                    except (TypeError, ValueError):
                        raise BadRequestError("Seats must be a positive integer.")
                    room_type = body.get("room_type", "group")
                    wb = 1 if body.get("has_whiteboard") else 0
                    disp = 1 if body.get("has_display") else 0
                    if not name or not zone or seats < 1 or room_type not in {"quiet", "group"}:
                        return self.respond(400, {"error": "Provide valid room name, zone, seats, and type."})
                    db.execute("BEGIN IMMEDIATE")
                    cur = db.execute(
                        "INSERT INTO room(name, zone, seats, room_type, has_whiteboard, has_display, is_active) "
                        "VALUES (?, ?, ?, ?, ?, ?, 1)",
                        (name, zone, seats, room_type, wb, disp),
                    )
                    ensure_horizon(db)
                    return self.respond(201, {"ok": True, "room_id": cur.lastrowid})

                if len(parts) == 5 and parts[:3] == ["api", "admin", "rooms"] and parts[4] == "toggle":
                    if actor["role"] != "admin":
                        return self.respond(403, {"error": "Administrator privileges required."})
                    try:
                        rid = int(parts[3])
                    except ValueError:
                        raise BadRequestError("Invalid room ID.")
                    today_str, current_hour = now_clock()
                    db.execute("BEGIN IMMEDIATE")
                    row = db.execute(
                        "UPDATE room SET is_active = CASE WHEN is_active = 1 THEN 0 ELSE 1 END "
                        "WHERE id = ? RETURNING is_active",
                        (rid,),
                    ).fetchone()
                    if row is None:
                        return self.respond(404, {"error": "Room not found."})
                    released = 0
                    if row["is_active"] == 0:
                        released = db.execute(
                            "UPDATE booking SET status = 'cancelled', closed_at = datetime('now') "
                            "WHERE status = 'active' AND slot_id IN ("
                            "  SELECT id FROM slot WHERE room_id = ? AND (day > ? OR (day = ? AND hour > ?))"
                            ")",
                            (rid, today_str, today_str, current_hour),
                        ).rowcount
                        db.execute(
                            "UPDATE waitlist SET status = 'withdrawn', updated_at = datetime('now') "
                            "WHERE status = 'waiting' AND slot_id IN ("
                            "  SELECT id FROM slot WHERE room_id = ? AND (day > ? OR (day = ? AND hour > ?))"
                            ")",
                            (rid, today_str, today_str, current_hour),
                        )
                    return self.respond(200, {"ok": True, "is_active": row["is_active"], "released_bookings": released})

                if len(parts) != 3 or parts[0] != "api" or parts[1] not in {
                    "reserve", "cancel", "waitlist", "withdraw", "checkin", "no_show"
                }:
                    return self.respond(404, {"error": "Route unavailable."})

                try:
                    item = int(parts[2])
                    hours = int(params.get("hours", ["1"])[0])
                except ValueError:
                    raise BadRequestError("Invalid record ID or duration.")
                if not 0 < item <= 2**63 - 1:
                    raise BadRequestError("Invalid record ID.")

                result = mutate(db, parts[1], item, actor, hours=hours)
        except BadRequestError as error:
            return self.respond(400, {"error": str(error)})
        except PermissionError as error:
            return self.respond(403, {"error": str(error)})
        except ValueError as error:
            return self.respond(409, {"error": str(error)})
        except sqlite3.IntegrityError as error:
            return self.respond(409, {"error": map_integrity_error(error)})
        except sqlite3.OperationalError as error:
            if getattr(error, "sqlite_errorname", "") in {"SQLITE_BUSY", "SQLITE_LOCKED"}:
                return self.respond(503, {"error": "Database busy. Please retry."})
            raise

        if not result.get("changed"):
            return self.respond(404, {"error": "This record is no longer available."})
        self.respond(200, {"ok": True, **result})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run StudySpace locally.")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    initialize()
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        print(f"StudySpace is running at http://127.0.0.1:{args.port}", flush=True)
        server.serve_forever()
