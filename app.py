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

# Available slots: group rooms require whole-room availability across all consecutive hours;
# quiet rooms require at least one individual seat free across all consecutive hours.
AVAILABILITY = """
SELECT s.id, s.day, s.hour, r.id AS room_id, r.name, r.zone, r.seats,
       r.room_type, r.has_whiteboard, r.has_display,
       CASE
         WHEN r.room_type = 'group' THEN 1
         ELSE (
           SELECT count(*) FROM seat st
           WHERE st.room_id = r.id
             AND (
               SELECT count(*) FROM slot s2
               WHERE s2.room_id = r.id AND s2.day = s.day
                 AND s2.hour >= s.hour AND s2.hour < s.hour + ?
                 AND NOT EXISTS (
                   SELECT 1 FROM booking b
                   WHERE b.slot_id = s2.id AND b.seat_id = st.id
                     AND b.status IN ('pending', 'active', 'checked_in')
                 )
             ) = ?
         )
       END AS free_units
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
    (r.room_type = 'group' AND (
      SELECT count(*) FROM slot s2
      WHERE s2.room_id = s.room_id AND s2.day = s.day
        AND s2.hour >= s.hour AND s2.hour < s.hour + ?
        AND NOT EXISTS (
          SELECT 1 FROM booking b
          WHERE b.slot_id = s2.id AND b.seat_id IS NULL
            AND b.status IN ('pending', 'active', 'checked_in')
        )
    ) = ?)
    OR
    (r.room_type = 'quiet' AND EXISTS (
      SELECT 1 FROM seat st
      WHERE st.room_id = r.id
        AND (
          SELECT count(*) FROM slot s2
          WHERE s2.room_id = r.id AND s2.day = s.day
            AND s2.hour >= s.hour AND s2.hour < s.hour + ?
            AND NOT EXISTS (
              SELECT 1 FROM booking b
              WHERE b.slot_id = s2.id AND b.seat_id = st.id
                AND b.status IN ('pending', 'active', 'checked_in')
            )
        ) = ?
    ))
  )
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
    WHERE b.slot_id = s.id AND b.seat_id IS NULL
      AND b.status IN ('pending', 'active', 'checked_in')
  )
ORDER BY s.hour, r.name
"""


def now_clock():
    """Return current (iso_date, current_hour) for expiration and check-in windows."""
    current = datetime.now()
    return current.date().isoformat(), current.hour


def min_group_party(seats: int) -> int:
    """Group rooms require a total party of at least half capacity (minimum 2)."""
    return max(2, (int(seats) + 1) // 2)


def _slot_is_past(day_str: str, hour: int, today_str: str, current_hour: int) -> bool:
    return day_str < today_str or (day_str == today_str and hour <= current_hour)


def _auth_payload(user, today_str: str, current_hour: int):
    return {
        "user": user,
        "server_day": today_str,
        "server_hour": current_hour,
        "daily_quota": DAILY_QUOTA,
    }


def parse_room_filters(params, today_str: str, with_hour: bool = False):
    """Parse and validate common room filter query parameters."""
    day = date.fromisoformat(params.get("day", [today_str])[0])
    seats = int(params.get("seats", ["1"])[0])
    hours = int(params.get("hours", ["1"])[0])
    room_type = params.get("room_type", ["all"])[0]
    whiteboard = int(params.get("whiteboard", ["0"])[0])
    display = int(params.get("display", ["0"])[0])
    hour = int(params.get("hour", ["10"])[0]) if with_hour else None
    if (
        seats < 1
        or not 1 <= hours <= MAX_BATCH_HOURS
        or room_type not in {"all", "quiet", "group"}
        or (with_hour and not 9 <= hour <= 19)
    ):
        raise ValueError("Invalid filter parameters.")
    return day, seats, hours, room_type, whiteboard, display, hour


def expire_stale_pending(db, clock=None, in_tx: bool = False) -> int:
    """Cancel unconfirmed pending group bookings once their slot has ended or started (>15m unconfirmed)."""
    today_str, current_hour = now_clock() if clock is None else clock
    stale = db.execute(
        """
        SELECT b.id, b.slot_id, b.seat_id, s.day, s.hour
        FROM booking b
        JOIN slot s ON s.id = b.slot_id
        WHERE b.status = 'pending'
          AND (
            s.day < ?
            OR (s.day = ? AND s.hour < ?)
            OR (s.day = ? AND s.hour = ? AND b.created_at <= datetime('now', '-15 minutes'))
          )
        """,
        (today_str, today_str, current_hour, today_str, current_hour),
    ).fetchall()
    if not stale:
        return 0

    def _apply():
        expired = 0
        for row in stale:
            changed = db.execute(
                "UPDATE booking SET status = 'cancelled', closed_at = datetime('now') "
                "WHERE id = ? AND status = 'pending'",
                (row["id"],),
            ).rowcount
            if changed:
                expired += 1
                if row["day"] == today_str and row["hour"] == current_hour:
                    _promote_next_waiter(
                        db,
                        row["slot_id"],
                        seat_id=row["seat_id"],
                        allow_current_hour=True,
                        clock=(today_str, current_hour),
                    )
        return expired

    if in_tx:
        return _apply()
    with db:
        db.execute("BEGIN IMMEDIATE")
        return _apply()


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


def ensure_seats(db):
    """Ensure individual seat rows exist for every quiet room."""
    quiet_rooms = db.execute("SELECT id, seats FROM room WHERE room_type = 'quiet'").fetchall()
    db.executemany(
        "INSERT OR IGNORE INTO seat(room_id, seat_no) VALUES (?, ?)",
        ((r["id"], seat_no) for r in quiet_rooms for seat_no in range(1, r["seats"] + 1)),
    )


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
    """Populate realistic baseline bookings (quiet individual seats + group co-booked rooms) and waitlists."""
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

    def seat_id(room_id, seat_no):
        row = db.execute(
            "SELECT id FROM seat WHERE room_id = ? AND seat_no = ?",
            (room_id, seat_no),
        ).fetchone()
        return row["id"] if row else None

    # Historical records (yesterday)
    history = [
        (1, 1, yesterday, 10, 1, "checked_in"),
        (2, None, yesterday, 10, 2, "checked_in"),
        (3, None, yesterday, 14, 3, "no_show"),
        (4, None, yesterday, 15, 4, "checked_in"),
        (5, 2, yesterday, 11, 5, "cancelled"),
        (6, None, yesterday, 16, 6, "checked_in"),
    ]
    for rid, sno, d, hr, sid, st in history:
        sl = slot_id(rid, d, hr)
        se = seat_id(rid, sno) if sno is not None else None
        if sl:
            db.execute(
                "INSERT INTO booking(slot_id, seat_id, student_id, status, checked_in_at, closed_at) "
                "VALUES (?, ?, ?, ?, CASE WHEN ? = 'checked_in' THEN datetime('now', '-1 day') END, "
                "CASE WHEN ? IN ('cancelled', 'no_show') THEN datetime('now', '-1 day') END)",
                (sl, se, sid, st, st, st),
            )

    # Live in-progress bookings during operating hours (09:00-19:59) so staff can verify check-in / no-show
    if 9 <= current_hour <= 19:
        sl_q = slot_id(1, today_str, current_hour)
        se_q = seat_id(1, 1)
        if sl_q and se_q:
            db.execute(
                "INSERT INTO booking(slot_id, seat_id, student_id, status) VALUES (?, ?, 1, 'active')",
                (sl_q, se_q),
            )
        sl_g = slot_id(2, today_str, current_hour)
        if sl_g:
            cur = db.execute(
                "INSERT INTO booking(slot_id, seat_id, student_id, status) VALUES (?, NULL, 2, 'active')",
                (sl_g,),
            )
            # Juniper (6 seats -> min 3 members: host 2 + confirmed 3, 7)
            for mid in (3, 7):
                db.execute(
                    "INSERT INTO booking_member(booking_id, student_id, status) VALUES (?, ?, 'confirmed')",
                    (cur.lastrowid, mid),
                )
            db.execute(
                "INSERT INTO waitlist(slot_id, student_id, co_bookers) VALUES (?, 4, 'S2026008,S2026009')",
                (sl_g,),
            )
            db.execute(
                "INSERT INTO waitlist(slot_id, student_id, co_bookers) VALUES (?, 5, 'S2026009,S2026010')",
                (sl_g,),
            )

    # Tomorrow 10:00 showcase:
    # - Cedar (quiet 4 seats): Seat 1 = Alice (green), Seat 2 = Chloe (red), Seats 3 & 4 = open (white)
    # - Aspen (quiet 6 seats): Seat 1 = David (red), Seat 4 = Emma (red), Seats 2,3,5,6 = open (white)
    # - Juniper (group 6 seats -> min 3): Confirmed group booking by Ben + Chloe + Grace (red), with 2 waiters
    for rid, sno, sid in [(1, 1, 1), (1, 2, 3), (5, 1, 4), (5, 4, 5)]:
        sl = slot_id(rid, tomorrow, 10)
        se = seat_id(rid, sno)
        if sl and se:
            db.execute(
                "INSERT INTO booking(slot_id, seat_id, student_id, status) VALUES (?, ?, ?, 'active')",
                (sl, se, sid),
            )

    sl_jun = slot_id(2, tomorrow, 10)
    if sl_jun:
        cur = db.execute(
            "INSERT INTO booking(slot_id, seat_id, student_id, status) VALUES (?, NULL, 2, 'active')",
            (sl_jun,),
        )
        for mid in (7, 8):
            db.execute("INSERT INTO booking_member(booking_id, student_id, status) VALUES (?, ?, 'confirmed')", (cur.lastrowid, mid))
        db.execute(
            "INSERT INTO waitlist(slot_id, student_id, co_bookers) VALUES (?, 6, 'S2026009,S2026010')",
            (sl_jun,),
        )

    # Tomorrow 11:00 Maple (8 seats -> min 4 members):
    # Frank (host) + Grace & Henry (already confirmed) + Alice (invited -> 1 click completes 4/8!)
    sl_map_11 = slot_id(3, tomorrow, 11)
    if sl_map_11:
        cur = db.execute(
            "INSERT INTO booking(slot_id, seat_id, student_id, status) VALUES (?, NULL, 6, 'pending')",
            (sl_map_11,),
        )
        for mid in (7, 8):
            db.execute("INSERT INTO booking_member(booking_id, student_id, status) VALUES (?, ?, 'confirmed')", (cur.lastrowid, mid))
        db.execute("INSERT INTO booking_member(booking_id, student_id, status) VALUES (?, 1, 'invited')", (cur.lastrowid,))

    # Additional afternoon / day+2 confirmed group bookings satisfying >= half capacity & <= 3h/day per student
    extra_group = [
        (3, tomorrow, 14, 3, (2, 7, 8)),            # Maple 8 seats -> 4 members
        (3, tomorrow, 15, 3, (2, 9, 10)),           # Maple 8 seats -> 4 members
        (4, tomorrow, 14, 4, (5, 6, 9, 10, 1)),     # Willow 12 seats -> 6 members
        (6, day2, 14, 6, (1, 7, 8)),                # Birch 8 seats -> 4 members
        (8, day2, 15, 2, (3, 4, 5, 6, 7, 8, 9)),    # Oak 16 seats -> 8 members
    ]
    for rid, d, hr, host_id, mates in extra_group:
        sl = slot_id(rid, d, hr)
        if sl:
            cur = db.execute(
                "INSERT INTO booking(slot_id, seat_id, student_id, status) VALUES (?, NULL, ?, 'active')",
                (sl, host_id),
            )
            for mate_id in mates:
                db.execute(
                    "INSERT INTO booking_member(booking_id, student_id, status) VALUES (?, ?, 'confirmed')",
                    (cur.lastrowid, mate_id),
                )
    sl_w1 = slot_id(3, tomorrow, 14)
    sl_w2 = slot_id(4, tomorrow, 14)
    if sl_w1:
        db.execute(
            "INSERT INTO waitlist(slot_id, student_id, co_bookers) VALUES (?, 2, 'S2026006,S2026009,S2026010')",
            (sl_w1,),
        )
    if sl_w2:
        db.execute(
            "INSERT INTO waitlist(slot_id, student_id, co_bookers) VALUES (?, 6, 'S2026001,S2026002,S2026003,S2026007,S2026008')",
            (sl_w2,),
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
        ensure_seats(db)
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
                    (7, "S2026007", "Grace Tse", student_pw, "student"),
                    (8, "S2026008", "Henry Mak", student_pw, "student"),
                    (9, "S2026009", "Iris Yip", student_pw, "student"),
                    (10, "S2026010", "Jason Leung", student_pw, "student"),
                    (11, "ADMIN01", "Facilities Staff", admin_pw, "admin"),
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
    return not _slot_is_past(slot_row["day"], slot_row["hour"], today_str, current_hour)


def _slot_is_in_progress(slot_row, today_str, current_hour):
    if slot_row is None:
        return False
    return slot_row["day"] == today_str and slot_row["hour"] == current_hour


def _student_daily_used(db, sid: int, day_str: str) -> int:
    """Count hours used on day_str across hosted bookings AND confirmed co-bookings."""
    return db.execute(
        """
        SELECT count(*) FROM booking b JOIN slot s ON s.id = b.slot_id
        WHERE b.status IN ('pending', 'active', 'checked_in')
          AND s.day = ?
          AND (
            b.student_id = ?
            OR EXISTS (
              SELECT 1 FROM booking_member bm
              WHERE bm.booking_id = b.id AND bm.student_id = ? AND bm.status = 'confirmed'
            )
          )
        """,
        (day_str, sid, sid),
    ).fetchone()[0]


def _validate_co_bookers(db, host_student_no: str, room_name: str, room_seats: int, target_slots, raw_mates):
    """Validate half-capacity co-booker list and return list of peer student IDs."""
    min_party = min_group_party(room_seats)
    required_mates = min_party - 1
    clean_nos = []
    for code in (raw_mates or []):
        norm = str(code).strip().upper()
        if norm and norm not in clean_nos:
            clean_nos.append(norm)
    if host_student_no.upper() in clean_nos:
        raise ValueError("Co-bookers must be other students, not yourself.")
    if len(clean_nos) < required_mates:
        raise ValueError(
            f"{room_name} ({room_seats} seats) requires at least {min_party} members "
            f"({required_mates} co-booker student IDs)."
        )
    mate_ids = []
    for code in clean_nos:
        m = db.execute(
            "SELECT id, role FROM student WHERE upper(student_no) = ?",
            (code,),
        ).fetchone()
        if m is None or m["role"] != "student":
            raise ValueError(f"Co-booker student ID '{code}' not found.")
        for sl in target_slots:
            if _has_student_overlap(db, m["id"], sl["day"], sl["hour"]):
                raise ValueError(f"Co-booker {code} already has a reservation at {sl['hour']:02d}:00.")
        day_str = target_slots[0]["day"]
        if _student_daily_used(db, m["id"], day_str) + len(target_slots) > DAILY_QUOTA:
            raise ValueError(f"Co-booker {code} would exceed the {DAILY_QUOTA}-hour daily limit.")
        mate_ids.append(m["id"])
    return clean_nos, mate_ids


def _promote_next_waiter(db, slot_id, seat_id=None, allow_current_hour=False, clock=None):
    """Promote the earliest eligible waiting student in FIFO order.
    - Quiet rooms (seat_id!=None): promotes directly to an active individual seat booking.
    - Group rooms (seat_id=None): validates stored co-bookers (>= half capacity) and creates
      a pending booking + co-booker invitations so group verification cannot be bypassed."""
    today_str, current_hour = now_clock() if clock is None else clock
    slot_row = db.execute(
        "SELECT s.id, s.day, s.hour, r.is_active, r.room_type, r.seats, r.name "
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
        """
        SELECT w.id, w.student_id, w.co_bookers, st.student_no
        FROM waitlist w JOIN student st ON st.id = w.student_id
        WHERE w.slot_id = ? AND w.status = 'waiting'
        ORDER BY w.id
        """,
        (slot_id,),
    ).fetchall()
    for entry in candidates:
        try:
            db.execute("SAVEPOINT promote_try")
            if slot_row["room_type"] == "group":
                raw = [x.strip() for x in (entry["co_bookers"] or "").split(",") if x.strip()]
                _, mate_ids = _validate_co_bookers(
                    db, entry["student_no"], slot_row["name"], slot_row["seats"], [slot_row], raw
                )
                cur = db.execute(
                    "INSERT INTO booking(slot_id, seat_id, student_id, status) VALUES (?, NULL, ?, 'pending')",
                    (slot_id, entry["student_id"]),
                )
                bid = cur.lastrowid
                for mid in mate_ids:
                    db.execute(
                        "INSERT INTO booking_member(booking_id, student_id, status) VALUES (?, ?, 'invited')",
                        (bid, mid),
                    )
            else:
                db.execute(
                    "INSERT INTO booking(slot_id, seat_id, student_id, status) VALUES (?, ?, ?, 'active')",
                    (slot_id, seat_id, entry["student_id"]),
                )
            db.execute(
                "UPDATE waitlist SET status = 'promoted', updated_at = datetime('now') WHERE id = ?",
                (entry["id"],),
            )
            db.execute("RELEASE SAVEPOINT promote_try")
            return entry["student_id"]
        except (sqlite3.IntegrityError, ValueError) as exc:
            db.execute("ROLLBACK TO SAVEPOINT promote_try")
            db.execute("RELEASE SAVEPOINT promote_try")
            msg = str(exc)
            if isinstance(exc, ValueError) or "STUDENT_TIME_CONFLICT" in msg or "DAILY_QUOTA_EXCEEDED" in msg:
                db.execute(
                    "UPDATE waitlist SET status = 'skipped', updated_at = datetime('now') WHERE id = ?",
                    (entry["id"],),
                )
                continue
            raise
    return None


def _has_student_overlap(db, sid: int, day_str: str, hour: int) -> bool:
    """True if student already holds or confirmed another room/seat at (day, hour)."""
    row = db.execute(
        """
        SELECT 1 FROM booking b JOIN slot s ON s.id = b.slot_id
        WHERE b.status IN ('pending', 'active', 'checked_in')
          AND s.day = ? AND s.hour = ?
          AND (
            b.student_id = ?
            OR EXISTS (
              SELECT 1 FROM booking_member bm
              WHERE bm.booking_id = b.id AND bm.student_id = ? AND bm.status = 'confirmed'
            )
          )
        """,
        (day_str, hour, sid, sid),
    ).fetchone()
    return row is not None


def mutate(db, action, item, actor, hours=1, seat_no=None, co_bookers=None, clock=None):
    """Execute a transactional write operation with BEGIN IMMEDIATE."""
    today_str, current_hour = now_clock() if clock is None else clock
    student_id = actor["id"]
    db.execute("BEGIN IMMEDIATE")
    expire_stale_pending(db, clock=(today_str, current_hour), in_tx=True)

    if action == "withdraw":
        changed = db.execute(
            "UPDATE waitlist SET status = 'withdrawn', updated_at = datetime('now') "
            "WHERE id = ? AND student_id = ? AND status = 'waiting'",
            (item, student_id),
        ).rowcount
        return {"changed": changed}

    if action == "confirm_invite":
        if actor["role"] != "student":
            raise PermissionError("Only invited students can confirm a group reservation.")
        row = db.execute(
            """
            SELECT b.id, b.slot_id, b.status AS booking_status, s.day, s.hour, r.is_active, r.seats
            FROM booking_member bm
            JOIN booking b ON b.id = bm.booking_id
            JOIN slot s ON s.id = b.slot_id
            JOIN room r ON r.id = s.room_id
            WHERE bm.booking_id = ? AND bm.student_id = ? AND bm.status = 'invited'
              AND b.status IN ('pending', 'active')
            """,
            (item, student_id),
        ).fetchone()
        if row is None:
            return {"changed": 0}
        if not (
            _slot_is_bookable(row, today_str, current_hour)
            or (row["is_active"] == 1 and _slot_is_in_progress(row, today_str, current_hour))
        ):
            raise ValueError("This reservation can no longer be confirmed.")
        if _has_student_overlap(db, student_id, row["day"], row["hour"]):
            raise ValueError("You already have another reservation at this date and hour.")
        if _student_daily_used(db, student_id, row["day"]) >= DAILY_QUOTA:
            raise ValueError(f"Daily limit reached (maximum {DAILY_QUOTA} active hours per day).")
        db.execute(
            "UPDATE booking_member SET status = 'confirmed', updated_at = datetime('now') "
            "WHERE booking_id = ? AND student_id = ?",
            (item, student_id),
        )
        confirmed_peers = db.execute(
            "SELECT count(*) FROM booking_member WHERE booking_id = ? AND status = 'confirmed'",
            (item,),
        ).fetchone()[0]
        min_party = min_group_party(row["seats"])
        activated = False
        if row["booking_status"] == "pending" and (1 + confirmed_peers) >= min_party:
            db.execute("UPDATE booking SET status = 'active' WHERE id = ?", (item,))
            activated = True
        return {"changed": 1, "activated": activated}

    if action == "decline_invite":
        if actor["role"] != "student":
            raise PermissionError("Only invited students can decline a group reservation.")
        row = db.execute(
            """
            SELECT b.id, b.slot_id, b.seat_id, b.status AS booking_status, r.seats
            FROM booking_member bm
            JOIN booking b ON b.id = bm.booking_id
            JOIN slot s ON s.id = b.slot_id
            JOIN room r ON r.id = s.room_id
            WHERE bm.booking_id = ? AND bm.student_id = ? AND bm.status = 'invited'
              AND b.status IN ('pending', 'active')
            """,
            (item, student_id),
        ).fetchone()
        if row is None:
            return {"changed": 0}
        db.execute(
            "UPDATE booking_member SET status = 'declined', updated_at = datetime('now') "
            "WHERE booking_id = ? AND student_id = ?",
            (item, student_id),
        )
        # Cancel only if remaining host + confirmed + still-invited peers can no longer reach min_party
        possible_peers = db.execute(
            "SELECT count(*) FROM booking_member WHERE booking_id = ? AND status IN ('invited', 'confirmed')",
            (item,),
        ).fetchone()[0]
        min_party = min_group_party(row["seats"])
        promoted = None
        cancelled = False
        if row["booking_status"] == "pending" and (1 + possible_peers) < min_party:
            db.execute(
                "UPDATE booking SET status = 'cancelled', closed_at = datetime('now') WHERE id = ?",
                (item,),
            )
            cancelled = True
            promoted = _promote_next_waiter(
                db, row["slot_id"], seat_id=row["seat_id"], allow_current_hour=False, clock=(today_str, current_hour)
            )
        return {"changed": 1, "cancelled": cancelled, "promoted_student_id": promoted}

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
            "SELECT b.id, b.slot_id, b.seat_id, s.day, s.hour "
            "FROM booking b JOIN slot s ON s.id = b.slot_id "
            "WHERE b.id = ? AND b.student_id = ? AND b.status IN ('pending', 'active')",
            (item, student_id),
        ).fetchone()
        if row is None:
            return {"changed": 0}
        if _slot_is_past(row["day"], row["hour"], today_str, current_hour):
            raise ValueError("Cannot cancel a slot that has already started.")
        db.execute(
            "UPDATE booking SET status = 'cancelled', closed_at = datetime('now') WHERE id = ?",
            (item,),
        )
        promoted = _promote_next_waiter(
            db, row["slot_id"], seat_id=row["seat_id"], allow_current_hour=False, clock=(today_str, current_hour)
        )
        return {"changed": 1, "promoted_student_id": promoted}

    if action == "no_show":
        if actor["role"] != "admin":
            raise PermissionError("Administrator privileges required.")
        row = db.execute(
            "SELECT b.id, b.slot_id, b.seat_id, s.day, s.hour "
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
        promoted = _promote_next_waiter(
            db, row["slot_id"], seat_id=row["seat_id"], allow_current_hour=True, clock=(today_str, current_hour)
        )
        return {"changed": 1, "promoted_student_id": promoted}

    slot_row = db.execute(
        "SELECT s.id, s.room_id, s.day, s.hour, r.is_active, r.room_type, r.seats, r.name "
        "FROM slot s JOIN room r ON r.id = s.room_id WHERE s.id = ?",
        (item,),
    ).fetchone()
    if not _slot_is_bookable(slot_row, today_str, current_hour):
        return {"changed": 0}

    if action == "reserve":
        if actor["role"] != "student":
            raise PermissionError("Switch to a student account to reserve a room or seat.")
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

        if slot_row["room_type"] == "quiet":
            # Individual seat booking in a quiet study room
            if seat_no is not None:
                seat_row = db.execute(
                    "SELECT id, seat_no FROM seat WHERE room_id = ? AND seat_no = ?",
                    (slot_row["room_id"], seat_no),
                ).fetchone()
                if seat_row is None:
                    raise ValueError(f"Seat #{seat_no} does not exist in this room.")
                chosen_seat_id = seat_row["id"]
                chosen_seat_no = seat_row["seat_no"]
            else:
                # Auto-pick the first seat available across all consecutive hours
                seat_row = db.execute(
                    """
                    SELECT st.id, st.seat_no FROM seat st
                    WHERE st.room_id = ?
                      AND NOT EXISTS (
                        SELECT 1 FROM booking b
                        JOIN slot s2 ON s2.id = b.slot_id
                        WHERE b.seat_id = st.id
                          AND b.status IN ('pending', 'active', 'checked_in')
                          AND s2.room_id = ? AND s2.day = ?
                          AND s2.hour >= ? AND s2.hour < ?
                      )
                    ORDER BY st.seat_no LIMIT 1
                    """,
                    (slot_row["room_id"], slot_row["room_id"], slot_row["day"], slot_row["hour"], slot_row["hour"] + hours),
                ).fetchone()
                if seat_row is None:
                    raise ValueError("No single seat is free across all requested consecutive hours.")
                chosen_seat_id = seat_row["id"]
                chosen_seat_no = seat_row["seat_no"]

            for sl in target_slots:
                if not _slot_is_bookable(sl, today_str, current_hour):
                    raise ValueError("One or more requested hours are unavailable.")
                if _has_student_overlap(db, student_id, sl["day"], sl["hour"]):
                    raise ValueError("You already hold or joined another room during this date and hour.")
                db.execute(
                    "INSERT INTO booking(slot_id, seat_id, student_id, status) VALUES (?, ?, ?, 'active')",
                    (sl["id"], chosen_seat_id, student_id),
                )
            return {"changed": hours, "seat_no": chosen_seat_no, "status": "active"}

        # Group room reservation: requires total party >= half of room capacity (ceil(seats/2), min 2)
        _, mate_ids = _validate_co_bookers(
            db, actor["student_no"], slot_row["name"], slot_row["seats"], target_slots, co_bookers
        )

        booking_ids = []
        for sl in target_slots:
            if not _slot_is_bookable(sl, today_str, current_hour):
                raise ValueError("One or more requested hours are unavailable.")
            if _has_student_overlap(db, student_id, sl["day"], sl["hour"]):
                raise ValueError("You already hold or joined another room during this date and hour.")
            cur = db.execute(
                "INSERT INTO booking(slot_id, seat_id, student_id, status) VALUES (?, NULL, ?, 'pending')",
                (sl["id"], student_id),
            )
            bid = cur.lastrowid
            booking_ids.append(bid)
            for mid in mate_ids:
                db.execute(
                    "INSERT INTO booking_member(booking_id, student_id, status) VALUES (?, ?, 'invited')",
                    (bid, mid),
                )
        return {"changed": hours, "status": "pending", "booking_ids": booking_ids}

    if action == "waitlist":
        if actor["role"] != "student":
            raise PermissionError("Switch to a student account to join a waitlist.")
        # Check if room/slot is actually full
        cap = slot_row["seats"] if slot_row["room_type"] == "quiet" else 1
        occ_rows = db.execute(
            "SELECT student_id FROM booking WHERE slot_id = ? AND status IN ('pending', 'active', 'checked_in')",
            (item,),
        ).fetchall()
        if len(occ_rows) < cap:
            raise ValueError("Open seats are still available in this slot; reserve directly instead.")
        if any(r["student_id"] == student_id for r in occ_rows):
            raise ValueError("You already have a reservation in this slot.")
        if _has_student_overlap(db, student_id, slot_row["day"], slot_row["hour"]):
            raise ValueError("You already have an active reservation at this date and hour.")
        if _student_daily_used(db, student_id, slot_row["day"]) >= DAILY_QUOTA:
            raise ValueError(f"Daily limit reached (maximum {DAILY_QUOTA} active hours per day).")
        co_str = None
        if slot_row["room_type"] == "group":
            clean_nos, _ = _validate_co_bookers(
                db, actor["student_no"], slot_row["name"], slot_row["seats"], [slot_row], co_bookers
            )
            co_str = ",".join(clean_nos)
        inserted = db.execute(
            "INSERT INTO waitlist(slot_id, student_id, co_bookers) VALUES (?, ?, ?) "
            "ON CONFLICT(slot_id, student_id) WHERE status = 'waiting' DO NOTHING",
            (item, student_id, co_str),
        ).rowcount
        return {"changed": 1, "already_queued": inserted == 0}

    raise ValueError("Unsupported action.")


def map_integrity_error(error):
    msg = str(error)
    if "STUDENT_TIME_CONFLICT" in msg:
        return "You already hold another room or seat during this date and hour."
    if "DAILY_QUOTA_EXCEEDED" in msg:
        return f"Daily limit reached (maximum {DAILY_QUOTA} active hours per day)."
    if "QUIET_ROOM_REQUIRES_VALID_SEAT" in msg:
        return "Quiet study rooms require selecting a valid seat number."
    if "GROUP_ROOM_FORBIDS_SEAT_ID" in msg:
        return "Group rooms are reserved as a whole room."
    if "one_active_room_booking" in msg or "one_active_seat_booking" in msg or "UNIQUE constraint failed: booking" in msg:
        return "This room or seat was already reserved."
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
                    return self.respond(200, _auth_payload(actor, today_str, current_hour))

                expire_stale_pending(db, clock=(today_str, current_hour))

                if url.path == "/api/floorplan":
                    day, seats, _, room_type, whiteboard, display, hour = parse_room_filters(
                        params, today_str, with_hour=True
                    )
                    day_iso = day.isoformat()
                    is_past = _slot_is_past(day_iso, hour, today_str, current_hour)

                    rooms = db.execute(
                        """
                        SELECT r.id AS room_id, r.name, r.zone, r.seats, r.room_type,
                               r.has_whiteboard, r.has_display, r.is_active,
                               s.id AS slot_id, s.day, s.hour,
                               w.id AS my_waitlist_id,
                               (SELECT count(*) FROM waitlist w2
                                WHERE w2.slot_id = s.id AND w2.status = 'waiting') AS waiting
                        FROM room r
                        LEFT JOIN slot s ON s.room_id = r.id AND s.day = ? AND s.hour = ?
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
                        if item["room_type"] == "quiet":
                            # Per-seat occupancy breakdown
                            seat_rows = db.execute(
                                """
                                SELECT st.id AS seat_id, st.seat_no,
                                       b.id AS booking_id, b.student_id AS holder_id, b.status AS booking_status
                                FROM seat st
                                LEFT JOIN booking b ON b.slot_id = ? AND b.seat_id = st.id
                                  AND b.status IN ('pending', 'active', 'checked_in')
                                WHERE st.room_id = ?
                                ORDER BY st.seat_no
                                """,
                                (item["slot_id"], item["room_id"]),
                            ).fetchall()
                            seat_states = []
                            my_booking_id = None
                            my_booking_status = None
                            occupied_cnt = 0
                            for sr in seat_rows:
                                if item["is_active"] != 1:
                                    sst = "maintenance"
                                elif sr["holder_id"] == actor["id"]:
                                    sst = "yours"
                                    my_booking_id = sr["booking_id"]
                                    my_booking_status = sr["booking_status"]
                                    occupied_cnt += 1
                                elif sr["holder_id"] is not None:
                                    sst = "occupied"
                                    occupied_cnt += 1
                                elif is_past or item["slot_id"] is None:
                                    sst = "past"
                                else:
                                    sst = "available"
                                seat_states.append(
                                    {
                                        "seat_no": sr["seat_no"],
                                        "state": sst,
                                        "booking_id": sr["booking_id"] if sst == "yours" else None,
                                    }
                                )
                            free_cnt = sum(1 for x in seat_states if x["state"] == "available")
                            if item["is_active"] != 1:
                                state = "maintenance"
                            elif is_past or item["slot_id"] is None:
                                state = "past"
                            elif my_booking_id is not None:
                                state = "yours"
                            elif free_cnt == 0:
                                state = "queued" if item["my_waitlist_id"] is not None else "occupied"
                            else:
                                state = "available"
                            item["state"] = state
                            item["seat_states"] = seat_states
                            item["free_seats"] = free_cnt
                            item["occupied_seats"] = occupied_cnt
                            item["booking_id"] = my_booking_id
                            item["booking_status"] = my_booking_status
                            item["bookable"] = (free_cnt > 0) and (my_booking_id is None) and (not is_past) and (item["is_active"] == 1)
                            item["can_cancel"] = (
                                my_booking_id is not None and my_booking_status in ("pending", "active") and (not is_past)
                            )
                            item["can_join"] = (free_cnt == 0) and (my_booking_id is None) and (item["my_waitlist_id"] is None) and (not is_past) and (item["is_active"] == 1)
                        else:
                            # Whole-room group booking status + co-booker details
                            bk = db.execute(
                                """
                                SELECT b.id, b.student_id AS holder_id, b.status
                                FROM booking b
                                WHERE b.slot_id = ? AND b.seat_id IS NULL
                                  AND b.status IN ('pending', 'active', 'checked_in')
                                """,
                                (item["slot_id"],),
                            ).fetchone()
                            members = []
                            is_member = False
                            if bk is not None:
                                mrows = db.execute(
                                    """
                                    SELECT st.id, st.student_no, st.name, bm.status
                                    FROM booking_member bm
                                    JOIN student st ON st.id = bm.student_id
                                    WHERE bm.booking_id = ?
                                    """,
                                    (bk["id"],),
                                ).fetchall()
                                members = [dict(m) for m in mrows]
                                is_member = any(m["id"] == actor["id"] and m["status"] in ("invited", "confirmed") for m in members)

                            if item["is_active"] != 1:
                                state = "maintenance"
                            elif bk is not None and bk["status"] == "pending":
                                state = "pending"
                            elif bk is not None and (bk["holder_id"] == actor["id"] or is_member):
                                state = "yours"
                            elif bk is not None:
                                state = "queued" if item["my_waitlist_id"] is not None else "occupied"
                            elif is_past or item["slot_id"] is None:
                                state = "past"
                            else:
                                state = "available"
                            item["state"] = state
                            item["seat_states"] = []
                            item["min_party"] = min_group_party(item["seats"])
                            confirmed_mates = sum(1 for m in members if m["status"] == "confirmed")
                            # Only count confirmed members (host + confirmed peers) on chairs
                            item["party_size"] = (1 + confirmed_mates) if bk else 0
                            item["booking_id"] = bk["id"] if bk and (bk["holder_id"] == actor["id"] or is_member) else None
                            item["booking_status"] = bk["status"] if bk else None
                            item["is_host"] = bool(bk and bk["holder_id"] == actor["id"])
                            item["invited_me"] = any(m["id"] == actor["id"] and m["status"] == "invited" for m in members)
                            item["members"] = [
                                {"student_no": m["student_no"], "name": m["name"], "status": m["status"]}
                                for m in members
                            ] if (bk and (bk["holder_id"] == actor["id"] or is_member or actor["role"] == "admin")) else []
                            item["bookable"] = (state == "available") and (not is_past)
                            item["can_cancel"] = (
                                bk is not None and bk["holder_id"] == actor["id"]
                                and bk["status"] in ("pending", "active") and (not is_past)
                            )
                            item["can_join"] = (state in ("occupied", "pending")) and (not is_member) and (not (bk and bk["holder_id"] == actor["id"])) and (item["my_waitlist_id"] is None) and (not is_past) and (item["is_active"] == 1)

                        room_list.append(item)

                    hourly = db.execute(
                        """
                        SELECT s.hour,
                               sum(CASE WHEN r.room_type = 'quiet' THEN r.seats ELSE 1 END) AS total,
                               sum((
                                 SELECT count(*) FROM booking b
                                 WHERE b.slot_id = s.id AND b.status IN ('pending', 'active', 'checked_in')
                               )) AS occupied
                        FROM slot s
                        JOIN room r ON r.id = s.room_id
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
                    day, seats, hours, room_type, whiteboard, display, _ = parse_room_filters(
                        params, today_str
                    )

                    if url.path == "/api/slots":
                        rows = db.execute(
                            AVAILABILITY,
                            (
                                hours, hours,
                                day.isoformat(), seats,
                                room_type, room_type,
                                whiteboard, display,
                                today_str, current_hour,
                                hours, hours,
                                hours, hours,
                            ),
                        ).fetchall()
                        payload = []
                        for r in rows:
                            entry = dict(r)
                            if entry["room_type"] == "group":
                                entry["min_party"] = min_group_party(entry["seats"])
                            payload.append(entry)
                        return self.respond(200, payload)

                    if url.path == "/api/occupied":
                        # Only show completely full slots eligible for waitlisting
                        rows = db.execute(
                            """
                            SELECT d.id, d.day, d.hour, r.id AS room_id, r.name, r.zone, r.seats,
                                   r.room_type, r.has_whiteboard, r.has_display, d.waiting,
                                   CASE
                                     WHEN EXISTS (
                                       SELECT 1 FROM booking b
                                       WHERE b.slot_id = d.id
                                         AND b.status IN ('pending', 'active', 'checked_in')
                                         AND (
                                           b.student_id = ?
                                           OR EXISTS (
                                             SELECT 1 FROM booking_member bm
                                             WHERE bm.booking_id = b.id AND bm.student_id = ? AND bm.status = 'confirmed'
                                           )
                                         )
                                     ) THEN 'held'
                                     WHEN w.id IS NOT NULL THEN 'queued'
                                     ELSE 'join' END AS action
                            FROM slot_demand d
                            JOIN room r ON r.id = d.room_id
                            LEFT JOIN waitlist w ON w.slot_id = d.id
                              AND w.student_id = ? AND w.status = 'waiting'
                            WHERE d.day = ?
                              AND d.occupied >= d.capacity_units
                              AND r.is_active = 1
                              AND r.seats >= ?
                              AND (? = 'all' OR r.room_type = ?)
                              AND (? = 0 OR r.has_whiteboard = 1)
                              AND (? = 0 OR r.has_display = 1)
                              AND (d.day > ? OR d.hour > ?)
                            ORDER BY d.hour, r.name
                            """,
                            (
                                actor["id"], actor["id"], actor["id"],
                                day.isoformat(), seats,
                                room_type, room_type,
                                whiteboard, display,
                                today_str, current_hour,
                            ),
                        ).fetchall()
                        payload = []
                        for r in rows:
                            entry = dict(r)
                            if entry["room_type"] == "group":
                                entry["min_party"] = min_group_party(entry["seats"])
                            payload.append(entry)
                        return self.respond(200, payload)

                    # /api/analytics: room summary + peak hour distribution
                    until = day + timedelta(days=7)
                    rooms = db.execute(
                        """
                        SELECT r.name, r.zone, r.room_type,
                               sum(d.capacity_units) AS slots,
                               sum(d.occupied) AS occupied,
                               sum(d.checked_in) AS checked_in,
                               sum(d.no_shows) AS no_shows,
                               sum(d.waiting) AS waiting,
                               round(100.0 * sum(d.occupied) / sum(d.capacity_units), 1) AS utilization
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
                               sum(d.capacity_units) AS slots,
                               sum(d.occupied) AS occupied,
                               sum(d.waiting) AS waiting,
                               round(100.0 * sum(d.occupied) / sum(d.capacity_units), 1) AS utilization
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
                               st.seat_no, 'booking' AS kind, NULL AS position,
                               NULL AS host_name, b.created_at AS timestamp
                        FROM booking b
                        JOIN slot s ON s.id = b.slot_id
                        JOIN room r ON r.id = s.room_id
                        LEFT JOIN seat st ON st.id = b.seat_id
                        WHERE b.student_id = ?
                        UNION ALL
                        SELECT b.id AS id, bm.status, s.day, s.hour, r.name, r.zone,
                               NULL AS seat_no, 'invitation' AS kind, NULL AS position,
                               host.name || ' (' || host.student_no || ')' AS host_name,
                               b.created_at AS timestamp
                        FROM booking_member bm
                        JOIN booking b ON b.id = bm.booking_id
                        JOIN slot s ON s.id = b.slot_id
                        JOIN room r ON r.id = s.room_id
                        JOIN student host ON host.id = b.student_id
                        WHERE bm.student_id = ? AND b.status IN ('pending', 'active', 'checked_in')
                        UNION ALL
                        SELECT w.id AS id, w.status, s.day, s.hour, r.name, r.zone,
                               NULL AS seat_no, 'queue' AS kind,
                               CASE WHEN w.status = 'waiting' THEN (
                                   SELECT count(*) FROM waitlist ahead
                                   WHERE ahead.slot_id = w.slot_id
                                     AND ahead.status = 'waiting' AND ahead.id <= w.id
                               ) END, NULL AS host_name, w.created_at AS timestamp
                        FROM waitlist w
                        JOIN slot s ON s.id = w.slot_id
                        JOIN room r ON r.id = s.room_id
                        WHERE w.student_id = ?
                        ORDER BY day DESC, hour, kind, id DESC
                        """,
                        (actor["id"], actor["id"], actor["id"]),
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
                               se.seat_no, st.name AS student_name, st.student_no,
                               CASE WHEN s.day = ? AND s.hour = ? THEN 1 ELSE 0 END AS in_progress,
                               (SELECT group_concat(m.name || ' (' || bm.status || ')', ', ')
                                FROM booking_member bm JOIN student m ON m.id = bm.student_id
                                WHERE bm.booking_id = b.id) AS co_bookers
                        FROM booking b
                        JOIN slot s ON s.id = b.slot_id
                        JOIN room r ON r.id = s.room_id
                        JOIN student st ON st.id = b.student_id
                        LEFT JOIN seat se ON se.id = b.seat_id
                        WHERE b.status IN ('pending', 'active', 'checked_in')
                          AND (s.day > ? OR (s.day = ? AND s.hour + 1 > ?))
                        ORDER BY s.day, s.hour, r.name, se.seat_no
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
                    today_str, current_hour = now_clock()
                    cookie = f"{SESSION_COOKIE}={token}; HttpOnly; SameSite=Lax; Path=/; Max-Age={SESSION_TTL_HOURS * 3600}"
                    return self.respond(
                        200,
                        {"ok": True, **_auth_payload(user, today_str, current_hour)},
                        [("Set-Cookie", cookie)],
                    )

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
                    today_str, current_hour = now_clock()
                    cookie = f"{SESSION_COOKIE}={token}; HttpOnly; SameSite=Lax; Path=/; Max-Age={SESSION_TTL_HOURS * 3600}"
                    return self.respond(
                        201,
                        {"ok": True, **_auth_payload(user, today_str, current_hour)},
                        [("Set-Cookie", cookie)],
                    )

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

                # Co-booker invitation confirm / decline
                if len(parts) == 4 and parts[:2] == ["api", "invitations"] and parts[3] in {"confirm", "decline"}:
                    try:
                        bid = int(parts[2])
                    except ValueError:
                        raise BadRequestError("Invalid booking ID.")
                    act = "confirm_invite" if parts[3] == "confirm" else "decline_invite"
                    result = mutate(db, act, bid, actor)
                    if not result.get("changed"):
                        return self.respond(404, {"error": "Invitation is no longer pending."})
                    return self.respond(200, {"ok": True, **result})

                if parts == ["api", "admin", "reset"]:
                    if actor["role"] != "admin":
                        return self.respond(403, {"error": "Administrator privileges required."})
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("DELETE FROM waitlist")
                    db.execute("DELETE FROM booking_member")
                    db.execute("DELETE FROM booking")
                    db.execute("DELETE FROM slot WHERE room_id > 8")
                    db.execute("DELETE FROM seat WHERE room_id > 8")
                    db.execute("DELETE FROM room WHERE id > 8")
                    db.execute("UPDATE room SET is_active = 1")
                    ensure_seats(db)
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
                    ensure_seats(db)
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
                            "WHERE status IN ('pending', 'active') AND slot_id IN ("
                            "  SELECT id FROM slot WHERE room_id = ? AND (day > ? OR (day = ? AND hour > ?))"
                            ")",
                            (rid, today_str, today_str, current_hour),
                        ).rowcount
                        db.execute(
                            "UPDATE waitlist SET status = 'withdrawn', updated_at = datetime('now') "
                            "WHERE status = 'waiting' AND slot_id IN ("
                            "  SELECT id FROM slot WHERE room_id = ? AND (day > ? OR (day = ? AND hour >= ?))"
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
                    seat_no_raw = params.get("seat_no", [None])[0]
                    seat_no = int(seat_no_raw) if seat_no_raw is not None else None
                except ValueError:
                    raise BadRequestError("Invalid record ID, duration, or seat number.")
                if not 0 < item <= 2**63 - 1:
                    raise BadRequestError("Invalid record ID.")

                co_bookers = None
                if parts[1] in {"reserve", "waitlist"}:
                    body = self.read_json_object()
                    if "seat_no" in body and body["seat_no"] is not None:
                        try:
                            seat_no = int(body["seat_no"])
                        except (TypeError, ValueError):
                            raise BadRequestError("seat_no must be an integer.")
                    if "co_bookers" in body and body["co_bookers"] is not None:
                        if not isinstance(body["co_bookers"], list):
                            raise BadRequestError("co_bookers must be a list of student IDs.")
                        co_bookers = body["co_bookers"]

                result = mutate(db, parts[1], item, actor, hours=hours, seat_no=seat_no, co_bookers=co_bookers)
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
