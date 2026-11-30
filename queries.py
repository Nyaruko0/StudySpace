"""Read-only SQL query builders for floorplan, availability, waitlist, analytics, and admin overview."""
from datetime import timedelta

from db import AVAILABILITY, _slot_is_past, min_group_party


def query_floorplan(db, actor, day, hour, seats, room_type, whiteboard, display, today_str, current_hour, hours=1):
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
            seat_rows = db.execute(
                """
                SELECT st.id AS seat_id, st.seat_no,
                       b.id AS booking_id, b.student_id AS holder_id, b.status AS booking_status,
                       (
                         SELECT count(*) FROM slot s2
                         WHERE s2.room_id = ? AND s2.day = ?
                           AND s2.hour >= ? AND s2.hour < ?
                           AND NOT EXISTS (
                             SELECT 1 FROM booking b2
                             WHERE b2.slot_id = s2.id AND b2.seat_id = st.id
                               AND b2.status IN ('pending', 'active', 'checked_in')
                           )
                       ) AS free_span_hours
                FROM seat st
                LEFT JOIN booking b ON b.slot_id = ? AND b.seat_id = st.id
                  AND b.status IN ('pending', 'active', 'checked_in')
                WHERE st.room_id = ?
                ORDER BY st.seat_no
                """,
                (item["room_id"], day_iso, hour, hour + hours, item["slot_id"], item["room_id"]),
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
                        "span_bookable": (sst == "available") and (sr["free_span_hours"] == hours),
                        "booking_id": sr["booking_id"] if sst == "yours" else None,
                    }
                )
            free_cnt = sum(1 for x in seat_states if x["state"] == "available")
            span_ok = any(x["span_bookable"] for x in seat_states)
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
            item["span_bookable"] = span_ok and (my_booking_id is None) and (not is_past) and (item["is_active"] == 1)
            item["bookable"] = (free_cnt > 0) and (my_booking_id is None) and (not is_past) and (item["is_active"] == 1)
            item["can_cancel"] = (
                my_booking_id is not None and my_booking_status in ("pending", "active") and (not is_past)
            )
            item["can_join"] = (
                (free_cnt == 0)
                and (my_booking_id is None)
                and (item["my_waitlist_id"] is None)
                and (not is_past)
                and (item["is_active"] == 1)
            )
        else:
            bk = db.execute(
                """
                SELECT b.id, b.student_id AS holder_id, b.status
                FROM booking b
                WHERE b.slot_id = ? AND b.seat_id IS NULL
                  AND b.status IN ('pending', 'active', 'checked_in')
                """,
                (item["slot_id"],),
            ).fetchone()
            free_span = db.execute(
                """
                SELECT count(*) FROM slot s2
                WHERE s2.room_id = ? AND s2.day = ?
                  AND s2.hour >= ? AND s2.hour < ?
                  AND NOT EXISTS (
                    SELECT 1 FROM booking b2
                    WHERE b2.slot_id = s2.id AND b2.seat_id IS NULL
                      AND b2.status IN ('pending', 'active', 'checked_in')
                  )
                """,
                (item["room_id"], day_iso, hour, hour + hours),
            ).fetchone()[0]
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
            item["party_size"] = (1 + confirmed_mates) if bk else 0
            item["booking_id"] = bk["id"] if bk and (bk["holder_id"] == actor["id"] or is_member) else None
            item["booking_status"] = bk["status"] if bk else None
            item["is_host"] = bool(bk and bk["holder_id"] == actor["id"])
            item["invited_me"] = any(m["id"] == actor["id"] and m["status"] == "invited" for m in members)
            item["members"] = (
                [{"student_no": m["student_no"], "name": m["name"], "status": m["status"]} for m in members]
                if (bk and (bk["holder_id"] == actor["id"] or is_member or actor["role"] == "admin"))
                else []
            )
            item["bookable"] = (state == "available") and (not is_past)
            item["span_bookable"] = item["bookable"] and (free_span == hours)
            item["can_cancel"] = (
                bk is not None
                and bk["holder_id"] == actor["id"]
                and bk["status"] in ("pending", "active")
                and (not is_past)
            )
            item["can_join"] = (
                (state in ("occupied", "pending"))
                and (not is_member)
                and (not (bk and bk["holder_id"] == actor["id"]))
                and (item["my_waitlist_id"] is None)
                and (not is_past)
                and (item["is_active"] == 1)
            )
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
    return {
        "day": day_iso,
        "hour": hour,
        "hours": hours,
        "is_past": is_past,
        "rooms": room_list,
        "hourly": [dict(h) for h in hourly],
    }


def query_available_slots(db, day, seats, hours, room_type, whiteboard, display, today_str, current_hour):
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
    return payload


def query_occupied_slots(db, actor, day, seats, room_type, whiteboard, display, today_str, current_hour):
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
    return payload


def query_analytics(db, day, seats, room_type, whiteboard, display):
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
    return {"rooms": [dict(r) for r in rooms], "hours": [dict(h) for h in hours_dist]}


def query_user_activity(db, actor_id: int):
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
        (actor_id, actor_id, actor_id),
    ).fetchall()
    return [dict(r) for r in rows]


def query_admin_overview(db, today_str: str, current_hour: int):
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
    return {
        "rooms": [dict(r) for r in rooms],
        "bookings": [dict(r) for r in active_bookings],
        "server_day": today_str,
        "server_hour": current_hour,
    }
