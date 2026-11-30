"""Admin workflow regression tests (called by verify_demo.py)."""
from contextlib import closing

import app


def run_admin_tests(admin, clients, s_q1_12, tomorrow):
    c3, c4, c5, c6, c8 = clients["c3"], clients["c4"], clients["c5"], clients["c6"], clients["c8"]

    # Admin cannot reserve as a student; group rooms require seats >= 2
    assert admin.call(f"reserve/{s_q1_12}", "POST", {"seat_no": 1})[0] == 403
    assert admin.call(
        "admin/rooms", "POST",
        {"name": "BadGroup", "zone": "L1", "seats": 1, "room_type": "group"},
    )[0] == 400

    # Create quiet room with custom equipment flags
    st, created = admin.call(
        "admin/rooms", "POST",
        {
            "name": "Pine",
            "zone": "Library / L3",
            "seats": 4,
            "room_type": "quiet",
            "has_whiteboard": False,
            "has_display": True,
        },
    )
    assert st == 201
    pine_id = created["room_id"]
    with closing(app.connect()) as db:
        pine_slot = db.execute(
            "SELECT id FROM slot WHERE room_id = ? AND day = ? AND hour = 16",
            (pine_id, tomorrow),
        ).fetchone()["id"]
        pine_row = db.execute("SELECT has_whiteboard, has_display FROM room WHERE id = ?", (pine_id,)).fetchone()
        assert pine_row["has_whiteboard"] == 0 and pine_row["has_display"] == 1
    assert c6.call(f"reserve/{pine_slot}", "POST", {"seat_no": 3})[0] == 200

    # Edit quiet room: grow 4->5 adds seat; shrink below referenced Seat #3 fails 409; shrink 5->4 succeeds
    st, ed1 = admin.call(
        f"admin/rooms/{pine_id}/edit", "POST",
        {"name": "Pine Plus", "zone": "Library / L3", "seats": 5, "has_whiteboard": True, "has_display": True},
    )
    assert st == 200 and ed1["room"]["seats"] == 5 and ed1["room"]["has_whiteboard"] == 1
    assert admin.call(
        f"admin/rooms/{pine_id}/edit", "POST",
        {"name": "Pine Plus", "zone": "Library / L3", "seats": 2, "has_whiteboard": True, "has_display": True},
    )[0] == 409
    st, ed2 = admin.call(
        f"admin/rooms/{pine_id}/edit", "POST",
        {"name": "Pine", "zone": "Library / L3", "seats": 4, "has_whiteboard": True, "has_display": False},
    )
    assert st == 200 and ed2["room"]["seats"] == 4 and ed2["room"]["has_display"] == 0
    assert c6.call(
        f"admin/rooms/{pine_id}/edit", "POST",
        {"name": "Hacked", "zone": "L1", "seats": 4, "has_whiteboard": True, "has_display": False},
    )[0] == 403

    # Force-cancel pending group booking promotes FIFO waiter; shrinking group room auto-activates pending
    with closing(app.connect()) as db:
        s_g6_16 = db.execute(
            "SELECT id FROM slot WHERE room_id = 6 AND day = ? AND hour = 16",
            (tomorrow,),
        ).fetchone()["id"]
    st, pend_g = c8.call(f"reserve/{s_g6_16}", "POST", {"co_bookers": ["S2026009", "S2026010", "S2026011"]})
    assert st == 200 and pend_g["status"] == "pending"
    pend_bid = pend_g["booking_ids"][0]
    assert c3.call(f"waitlist/{s_g6_16}", "POST", {"co_bookers": ["S2026004", "S2026005", "S2026007"]})[0] == 200
    assert admin.call(
        "admin/rooms/6/edit", "POST",
        {"name": "Birch", "zone": "Science Bldg / L3", "seats": 12, "has_whiteboard": True, "has_display": True},
    )[0] == 409
    assert c3.call(f"admin/bookings/{pend_bid}/cancel", "POST")[0] == 403
    st, fcan = admin.call(f"admin/bookings/{pend_bid}/cancel", "POST")
    assert st == 200 and fcan["promoted_student_id"] == 3

    with closing(app.connect()) as db:
        c3_bid = db.execute(
            "SELECT id FROM booking WHERE slot_id = ? AND student_id = 3 AND status = 'pending'",
            (s_g6_16,),
        ).fetchone()["id"]
    assert c4.call(f"invitations/{c3_bid}/confirm", "POST")[1]["activated"] is False
    assert c5.call(f"invitations/{c3_bid}/confirm", "POST")[1]["activated"] is False
    st, shrink = admin.call(
        "admin/rooms/6/edit", "POST",
        {"name": "Birch", "zone": "Science Bldg / L3", "seats": 6, "has_whiteboard": True, "has_display": True},
    )
    assert st == 200 and shrink["activated_pending"] == 1
    with closing(app.connect()) as db:
        assert db.execute("SELECT status FROM booking WHERE id = ?", (c3_bid,)).fetchone()[0] == "active"

    # Maintenance toggle releases Pine booking; reset restores edited default rooms cleanly
    assert admin.call(
        "admin/rooms/1/edit", "POST",
        {"name": "Cedar Renamed", "zone": "Library / L9", "seats": 6, "has_whiteboard": False, "has_display": True},
    )[0] == 200
    st, tog = admin.call(f"admin/rooms/{pine_id}/toggle", "POST")
    assert st == 200 and tog["is_active"] == 0 and tog["released_bookings"] == 1
    assert admin.call("admin/reset", "POST")[0] == 200
    with closing(app.connect()) as db:
        cedar_reset = db.execute(
            "SELECT name, zone, seats, has_whiteboard, has_display FROM room WHERE id = 1"
        ).fetchone()
        assert dict(cedar_reset) == {
            "name": "Cedar", "zone": "Library / L2", "seats": 4, "has_whiteboard": 1, "has_display": 0
        }
