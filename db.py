"""Database connection, authentication helpers, filter parsing, and baseline seeding."""
import hashlib
import hmac
import secrets
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATABASE = ROOT / "studyspace.sqlite3"
DAILY_QUOTA = 3
MAX_BATCH_HOURS = 3
MAX_ROOM_SEATS = 64
SESSION_COOKIE = "studyspace_session"
SESSION_TTL_HOURS = 24
PBKDF2_ITERS = 120_000

DEFAULT_ROOMS = [
    (1, "Cedar", "Library / L2", 4, "quiet", 1, 0),
    (2, "Juniper", "Library / L2", 6, "group", 1, 1),
    (3, "Maple", "Learning Commons / L1", 8, "group", 1, 1),
    (4, "Willow", "Learning Commons / L1", 12, "group", 1, 1),
    (5, "Aspen", "Science Bldg / L3", 6, "quiet", 1, 0),
    (6, "Birch", "Science Bldg / L3", 8, "group", 1, 1),
    (7, "Elm", "Library / L4", 10, "quiet", 0, 0),
    (8, "Oak", "Library / L4", 16, "group", 1, 1),
]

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


def now_clock(*, with_minute=False):
    """Return the local date and hour, optionally including the minute."""
    current = datetime.now()
    clock = (current.date().isoformat(), current.hour)
    return (*clock, current.minute) if with_minute else clock


def min_group_party(seats: int) -> int:
    """Group rooms require a total party of at least half capacity (minimum 2)."""
    return max(2, (int(seats) + 1) // 2)


def _slot_is_past(day_str: str, hour: int, today_str: str, current_hour: int) -> bool:
    return day_str < today_str or (day_str == today_str and hour <= current_hour)


def _slot_is_ended(day_str: str, hour: int, today_str: str, current_hour: int) -> bool:
    return day_str < today_str or (day_str == today_str and hour < current_hour)


def _slot_is_bookable(slot_row, today_str, current_hour):
    if slot_row is None or slot_row["is_active"] != 1:
        return False
    return not _slot_is_past(slot_row["day"], slot_row["hour"], today_str, current_hour)


def _slot_is_in_progress(slot_row, today_str, current_hour):
    if slot_row is None:
        return False
    return slot_row["day"] == today_str and slot_row["hour"] == current_hour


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
        or whiteboard not in {0, 1}
        or display not in {0, 1}
        or (with_hour and not 9 <= hour <= 19)
    ):
        raise ValueError("Invalid filter parameters.")
    return day, seats, hours, room_type, whiteboard, display, hour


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
    """Populate realistic baseline bookings (quiet seats + group co-booked rooms) and waitlists."""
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
            db.execute(
                "INSERT INTO booking_member(booking_id, student_id, status) VALUES (?, ?, 'confirmed')",
                (cur.lastrowid, mid),
            )
        db.execute(
            "INSERT INTO waitlist(slot_id, student_id, co_bookers) VALUES (?, 6, 'S2026009,S2026010')",
            (sl_jun,),
        )

    sl_map_11 = slot_id(3, tomorrow, 11)
    if sl_map_11:
        cur = db.execute(
            "INSERT INTO booking(slot_id, seat_id, student_id, status) VALUES (?, NULL, 6, 'pending')",
            (sl_map_11,),
        )
        for mid in (7, 8):
            db.execute(
                "INSERT INTO booking_member(booking_id, student_id, status) VALUES (?, ?, 'confirmed')",
                (cur.lastrowid, mid),
            )
        db.execute(
            "INSERT INTO booking_member(booking_id, student_id, status) VALUES (?, 1, 'invited')",
            (cur.lastrowid,),
        )

    extra_group = [
        (3, tomorrow, 14, 3, (2, 7, 8)),
        (3, tomorrow, 15, 3, (2, 9, 10)),
        (4, tomorrow, 14, 4, (5, 6, 9, 10, 1)),
        (6, day2, 14, 6, (1, 7, 8)),
        (8, day2, 15, 2, (3, 4, 5, 6, 7, 8, 9)),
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


def initialize(seed_activity=True, db_path=None):
    with closing(connect(db_path)) as db, db:
        db.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))
        db.executemany(
            "INSERT OR IGNORE INTO room(id, name, zone, seats, room_type, has_whiteboard, has_display, is_active) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
            DEFAULT_ROOMS,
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
