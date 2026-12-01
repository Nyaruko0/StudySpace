"""Transactional write logic for reservations, invitations, check-in, no-show, and cancellation."""
from db import (
    DAILY_QUOTA,
    MAX_BATCH_HOURS,
    _slot_is_bookable,
    _slot_is_ended,
    _slot_is_in_progress,
    _slot_is_past,
    min_group_party,
    now_clock,
)
from waitlist_service import (
    _has_student_overlap,
    _promote_next_waiter,
    _student_daily_used,
    _validate_co_bookers,
    expire_stale_pending,
)


def mutate(db, action, item, actor, hours=1, seat_no=None, co_bookers=None, clock=None):
    """Execute a transactional write operation with BEGIN IMMEDIATE."""
    student_id = actor["id"]
    db.execute("BEGIN IMMEDIATE")
    clock = now_clock(with_minute=True) if clock is None else clock
    today_str, current_hour = clock[:2]
    expire_stale_pending(db, clock=clock, in_tx=True)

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

    if action == "admin_cancel":
        if actor["role"] != "admin":
            raise PermissionError("Administrator privileges required.")
        row = db.execute(
            "SELECT b.id, b.slot_id, b.seat_id, s.day, s.hour "
            "FROM booking b JOIN slot s ON s.id = b.slot_id "
            "WHERE b.id = ? AND b.status IN ('pending', 'active')",
            (item,),
        ).fetchone()
        if row is None:
            return {"changed": 0}
        if _slot_is_ended(row["day"], row["hour"], today_str, current_hour):
            raise ValueError("Cannot cancel a slot that has already ended.")
        db.execute(
            "UPDATE booking SET status = 'cancelled', closed_at = datetime('now') WHERE id = ?",
            (item,),
        )
        allow_now = _slot_is_in_progress(row, today_str, current_hour)
        promoted = _promote_next_waiter(
            db, row["slot_id"], seat_id=row["seat_id"], allow_current_hour=allow_now, clock=(today_str, current_hour)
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
