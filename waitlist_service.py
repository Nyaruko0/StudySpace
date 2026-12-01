"""Quota accounting, co-booker validation, FIFO waitlist promotion, and pending expiry."""
import sqlite3

from db import (
    DAILY_QUOTA,
    _slot_is_bookable,
    _slot_is_in_progress,
    min_group_party,
    now_clock,
)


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


def _validate_co_bookers(db, host_student_no: str, room_name: str, room_seats: int, target_slots, raw_mates):
    """Validate half-capacity co-booker list and return (normalized_nos, peer_ids)."""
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
    if len(clean_nos) + 1 > room_seats:
        raise ValueError(f"{room_name} accommodates at most {room_seats} members including the host.")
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
    """Promote the earliest eligible waiting student in FIFO order."""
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


def expire_stale_pending(db, clock=None, in_tx: bool = False) -> int:
    """Allow 15 minutes from slot start or a later promotion, bounded by slot end."""
    clock = now_clock(with_minute=True) if clock is None else clock
    today_str, current_hour = clock[:2]
    grace_elapsed = len(clock) == 3 and clock[2] >= 15
    stale = db.execute(
        """
        SELECT b.id, b.slot_id, b.seat_id, s.day, s.hour
        FROM booking b
        JOIN slot s ON s.id = b.slot_id
        WHERE b.status = 'pending'
          AND (
            s.day < ?
            OR (s.day = ? AND s.hour < ?)
            OR (? AND s.day = ? AND s.hour = ?
                AND b.created_at <= datetime('now', '-15 minutes'))
          )
        """,
        (today_str, today_str, current_hour, grace_elapsed, today_str, current_hour),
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
