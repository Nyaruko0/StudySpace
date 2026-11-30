"""Admin room lifecycle operations: create, edit (with capacity safeguards), toggle, and reset."""
from booking_service import expire_stale_pending
from db import (
    DEFAULT_ROOMS,
    MAX_ROOM_SEATS,
    ensure_horizon,
    ensure_seats,
    min_group_party,
    now_clock,
    seed_demo_activity,
)


def validate_room_spec(name: str, zone: str, seats: int, room_type: str):
    min_seats = 2 if room_type == "group" else 1
    if not name or not zone or room_type not in {"quiet", "group"} or not (min_seats <= seats <= MAX_ROOM_SEATS):
        raise ValueError(
            f"Provide a valid room name, zone, type, and seats ({min_seats}-{MAX_ROOM_SEATS})."
        )


def create_room(db, name: str, zone: str, seats: int, room_type: str, has_whiteboard: int, has_display: int) -> int:
    validate_room_spec(name, zone, seats, room_type)
    db.execute("BEGIN IMMEDIATE")
    cur = db.execute(
        "INSERT INTO room(name, zone, seats, room_type, has_whiteboard, has_display, is_active) "
        "VALUES (?, ?, ?, ?, ?, ?, 1)",
        (name, zone, seats, room_type, has_whiteboard, has_display),
    )
    ensure_seats(db)
    ensure_horizon(db)
    return cur.lastrowid


def edit_room(db, room_id: int, name: str, zone: str, seats: int, has_whiteboard: int, has_display: int, clock=None):
    """Update room metadata, equipment, and seats while preserving seat and co-booker integrity."""
    today_str, current_hour = now_clock() if clock is None else clock
    db.execute("BEGIN IMMEDIATE")
    expire_stale_pending(db, clock=(today_str, current_hour), in_tx=True)
    room = db.execute("SELECT id, seats, room_type FROM room WHERE id = ?", (room_id,)).fetchone()
    if room is None:
        return None, 0
    validate_room_spec(name, zone, seats, room["room_type"])

    if room["room_type"] == "quiet" and seats < room["seats"]:
        ref = db.execute(
            """
            SELECT min(st.seat_no) AS seat_no
            FROM booking b
            JOIN seat st ON st.id = b.seat_id
            WHERE st.room_id = ? AND st.seat_no > ?
            """,
            (room_id, seats),
        ).fetchone()
        if ref and ref["seat_no"] is not None:
            raise ValueError(
                f"Cannot shrink quiet room below Seat #{ref['seat_no']} while bookings reference that seat."
            )
        db.execute("DELETE FROM seat WHERE room_id = ? AND seat_no > ?", (room_id, seats))

    activated_pending = 0
    if room["room_type"] == "group" and seats > room["seats"]:
        new_min = min_group_party(seats)
        pending = db.execute(
            """
            SELECT b.id,
                   (SELECT count(*) FROM booking_member bm
                    WHERE bm.booking_id = b.id AND bm.status IN ('invited', 'confirmed')) AS possible_peers
            FROM booking b
            JOIN slot s ON s.id = b.slot_id
            WHERE s.room_id = ? AND b.status = 'pending'
              AND (s.day > ? OR (s.day = ? AND s.hour >= ?))
            """,
            (room_id, today_str, today_str, current_hour),
        ).fetchall()
        for p in pending:
            if 1 + p["possible_peers"] < new_min:
                raise ValueError(
                    f"Cannot raise capacity to {seats} seats: a pending group booking has fewer than {new_min} invited/confirmed members."
                )

    db.execute(
        "UPDATE room SET name = ?, zone = ?, seats = ?, has_whiteboard = ?, has_display = ? WHERE id = ?",
        (name, zone, seats, has_whiteboard, has_display, room_id),
    )

    if room["room_type"] == "group" and seats < room["seats"]:
        new_min = min_group_party(seats)
        pending = db.execute(
            """
            SELECT b.id,
                   (SELECT count(*) FROM booking_member bm
                    WHERE bm.booking_id = b.id AND bm.status = 'confirmed') AS confirmed_peers
            FROM booking b
            JOIN slot s ON s.id = b.slot_id
            WHERE s.room_id = ? AND b.status = 'pending'
              AND (s.day > ? OR (s.day = ? AND s.hour >= ?))
            """,
            (room_id, today_str, today_str, current_hour),
        ).fetchall()
        for p in pending:
            if 1 + p["confirmed_peers"] >= new_min:
                db.execute("UPDATE booking SET status = 'active' WHERE id = ?", (p["id"],))
                activated_pending += 1

    ensure_seats(db)
    ensure_horizon(db)
    updated = dict(
        db.execute(
            "SELECT id, name, zone, seats, room_type, has_whiteboard, has_display, is_active FROM room WHERE id = ?",
            (room_id,),
        ).fetchone()
    )
    return updated, activated_pending


def toggle_room(db, room_id: int, clock=None):
    today_str, current_hour = now_clock() if clock is None else clock
    db.execute("BEGIN IMMEDIATE")
    row = db.execute(
        "UPDATE room SET is_active = CASE WHEN is_active = 1 THEN 0 ELSE 1 END "
        "WHERE id = ? RETURNING is_active",
        (room_id,),
    ).fetchone()
    if row is None:
        return None
    released = 0
    if row["is_active"] == 0:
        released = db.execute(
            "UPDATE booking SET status = 'cancelled', closed_at = datetime('now') "
            "WHERE status IN ('pending', 'active') AND slot_id IN ("
            "  SELECT id FROM slot WHERE room_id = ? AND (day > ? OR (day = ? AND hour > ?))"
            ")",
            (room_id, today_str, today_str, current_hour),
        ).rowcount
        db.execute(
            "UPDATE waitlist SET status = 'withdrawn', updated_at = datetime('now') "
            "WHERE status = 'waiting' AND slot_id IN ("
            "  SELECT id FROM slot WHERE room_id = ? AND (day > ? OR (day = ? AND hour >= ?))"
            ")",
            (room_id, today_str, today_str, current_hour),
        )
    return {"is_active": row["is_active"], "released_bookings": released}


def reset_demo_data(db):
    db.execute("BEGIN IMMEDIATE")
    db.execute("DELETE FROM waitlist")
    db.execute("DELETE FROM booking_member")
    db.execute("DELETE FROM booking")
    db.execute("DELETE FROM slot WHERE room_id > 8")
    db.execute("DELETE FROM seat")
    db.execute("DELETE FROM room WHERE id > 8")
    db.execute("UPDATE room SET name = '__reset_' || id WHERE id <= 8")
    db.executemany(
        "UPDATE room SET name = ?, zone = ?, seats = ?, room_type = ?, "
        "has_whiteboard = ?, has_display = ?, is_active = 1 WHERE id = ?",
        [(nm, zn, st, rt, wb, dp, rid) for rid, nm, zn, st, rt, wb, dp in DEFAULT_ROOMS],
    )
    ensure_seats(db)
    ensure_horizon(db)
    seed_demo_activity(db)
