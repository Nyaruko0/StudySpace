"""Automated verification suite for StudySpace hybrid quiet-seat & group-co-booker model."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, timedelta
from http.cookiejar import CookieJar
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener
import json
import sqlite3

import app


class Client:
    def __init__(self, base_url):
        self.base = base_url
        self.opener = build_opener(HTTPCookieProcessor(CookieJar()))

    def call(self, path, method="GET", body=None, raw_body=None):
        data = raw_body if raw_body is not None else (
            json.dumps(body).encode("utf-8") if body is not None else None
        )
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = Request(self.base + "/api/" + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req) as resp:
                return resp.status, json.load(resp)
        except HTTPError as err:
            return err.code, json.load(err)

    def login(self, student_no, password):
        st, payload = self.call("auth/login", "POST", {"student_no": student_no, "password": password})
        assert st == 200, (student_no, st, payload)
        return payload["user"]


with TemporaryDirectory() as directory:
    app.DATABASE = Path(directory) / "verify.db"
    app.initialize(seed_activity=False)
    tomorrow = (date.today() + timedelta(days=1)).isoformat()

    with closing(app.connect()) as db:
        # 1. Verify calendar CHECK rejects 2026-99-99
        try:
            with db:
                db.execute("INSERT INTO slot(room_id, day, hour) VALUES (1, '2026-99-99', 10)")
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("slot.day CHECK should reject 2026-99-99")

        slots_tmr = db.execute(
            "SELECT id, room_id, hour FROM slot WHERE day = ? ORDER BY hour, room_id",
            (tomorrow,),
        ).fetchall()
        # Room 1 = Cedar (quiet, 4 seats), Room 2 = Juniper (group, 6 seats), Room 3 = Maple (group, 8 seats)
        s_q1_09 = next(r["id"] for r in slots_tmr if r["room_id"] == 1 and r["hour"] == 9)
        s_q1_10 = next(r["id"] for r in slots_tmr if r["room_id"] == 1 and r["hour"] == 10)
        s_q1_12 = next(r["id"] for r in slots_tmr if r["room_id"] == 1 and r["hour"] == 12)
        s_g2_09 = next(r["id"] for r in slots_tmr if r["room_id"] == 2 and r["hour"] == 9)
        s_g2_13 = next(r["id"] for r in slots_tmr if r["room_id"] == 2 and r["hour"] == 13)
        s_g3_09 = next(r["id"] for r in slots_tmr if r["room_id"] == 3 and r["hour"] == 9)

        # Verify granularity trigger: quiet room with seat_id NULL must fail; group room with seat_id NOT NULL must fail
        try:
            with db:
                db.execute("INSERT INTO booking(slot_id, seat_id, student_id) VALUES (?, NULL, 1)", (s_q1_09,))
        except sqlite3.IntegrityError as exc:
            assert "QUIET_ROOM_REQUIRES_VALID_SEAT" in str(exc)
        else:
            raise AssertionError("Quiet room must require valid seat_id")

        first_seat_id = db.execute("SELECT id FROM seat WHERE room_id = 1 AND seat_no = 1").fetchone()["id"]
        try:
            with db:
                db.execute("INSERT INTO booking(slot_id, seat_id, student_id) VALUES (?, ?, 1)", (s_g2_09, first_seat_id))
        except sqlite3.IntegrityError as exc:
            assert "GROUP_ROOM_FORBIDS_SEAT_ID" in str(exc)
        else:
            raise AssertionError("Group room must forbid seat_id")

    with app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base = f"http://127.0.0.1:{server.server_port}"

        anon = Client(base)
        assert anon.call("slots")[0] == 401
        assert anon.call("auth/login", "POST", raw_body=b"[]")[0] == 400

        c1, c2, c3, c4, c5, c6, admin = [Client(base) for _ in range(7)]
        for cli, sno in [(c1, "S2026001"), (c2, "S2026002"), (c3, "S2026003"),
                         (c4, "S2026004"), (c5, "S2026005"), (c6, "S2026006")]:
            cli.login(sno, "study123")
        admin.login("ADMIN01", "admin123")

        # 2. Quiet room per-seat concurrency: c1 & c2 race for Cedar Seat #1 -> [200, 409]
        with ThreadPoolExecutor(2) as pool:
            outcomes = list(
                pool.map(lambda cli: cli.call(f"reserve/{s_q1_09}", "POST", {"seat_no": 1})[0], [c1, c2])
            )
        assert sorted(outcomes) == [200, 409], outcomes
        winner = c1 if outcomes[0] == 200 else c2
        loser = c2 if outcomes[0] == 200 else c1
        winner_id = 1 if outcomes[0] == 200 else 2

        # Loser CAN still reserve Seat #2 in the exact same quiet room & hour!
        st, res = loser.call(f"reserve/{s_q1_09}", "POST", {"seat_no": 2})
        assert st == 200 and res["seat_no"] == 2
        # Winner CANNOT reserve Seat #3 at the same hour (time-overlap trigger)
        st, err = winner.call(f"reserve/{s_q1_09}", "POST", {"seat_no": 3})
        assert st == 409

        # Winner reserves 2 consecutive hours (10:00-12:00) on Seat #1 -> hits 3h daily quota -> 4th hour blocked
        assert winner.call(f"reserve/{s_q1_10}?hours=2", "POST", {"seat_no": 1})[0] == 200
        st, err = winner.call(f"reserve/{s_q1_12}", "POST", {"seat_no": 1})
        assert st == 409 and "Daily limit" in err["error"]

        # 3. Group room booking requires co-booker ID and enters pending -> co-booker confirms -> active
        st, err = c3.call(f"reserve/{s_g2_09}", "POST", {})
        assert st == 409 and "co-booker" in err["error"].lower()
        # Self as co-booker rejected
        assert c3.call(f"reserve/{s_g2_09}", "POST", {"co_bookers": ["S2026003"]})[0] == 409
        # Valid co-booker c4 (S2026004) creates pending reservation
        st, grp = c3.call(f"reserve/{s_g2_09}", "POST", {"co_bookers": ["S2026004"]})
        assert st == 200 and grp["status"] == "pending"
        grp_bid = grp["booking_ids"][0]
        # Another student cannot book same group room while pending
        assert c5.call(f"reserve/{s_g2_09}", "POST", {"co_bookers": ["S2026006"]})[0] == 409
        # c4 confirms invitation -> booking becomes active!
        st, conf = c4.call(f"invitations/{grp_bid}/confirm", "POST")
        assert st == 200 and conf["activated"] is True

        # 4. Group room decline releases room and promotes FIFO waiter
        st, grp2 = c5.call(f"reserve/{s_g3_09}", "POST", {"co_bookers": ["S2026006"]})
        assert st == 200 and grp2["status"] == "pending"
        grp2_bid = grp2["booking_ids"][0]
        # Another student (no conflict at 09:00) registers and joins waitlist for Maple 09:00
        c7 = Client(base)
        assert c7.call("auth/register", "POST", {"student_no": "S2026007", "name": "Grace", "password": "password7"})[0] == 201
        assert c7.call(f"waitlist/{s_g3_09}", "POST")[0] == 200
        # c6 declines invitation -> Maple 09:00 cancels & promotes c7!
        st, dec = c6.call(f"invitations/{grp2_bid}/decline", "POST")
        assert st == 200 and dec["promoted_student_id"] is not None
        assert any(r["status"] == "active" for r in c7.call("bookings")[1])

        # 5. Atomic rollback on injected promotion failure
        c7_bid = next(r["id"] for r in c7.call("bookings")[1] if r["status"] == "active")
        c8 = Client(base)
        assert c8.call("auth/register", "POST", {"student_no": "S2026008", "name": "Henry", "password": "password8"})[0] == 201
        assert c8.call(f"waitlist/{s_g3_09}", "POST")[0] == 200
        with closing(app.connect()) as db:
            db.execute(
                """CREATE TRIGGER force_failure BEFORE INSERT ON booking
                   WHEN NEW.student_id = (SELECT id FROM student WHERE student_no = 'S2026008')
                   BEGIN SELECT RAISE(ABORT, 'test fault'); END"""
            )
            c7_id = db.execute("SELECT id FROM student WHERE student_no = 'S2026007'").fetchone()["id"]
            try:
                with db:
                    app.mutate(db, "cancel", c7_bid, {"id": c7_id, "role": "student", "student_no": "S2026007"})
            except sqlite3.IntegrityError:
                pass
            else:
                raise AssertionError("Expected injected failure rollback")
            assert db.execute("SELECT status FROM booking WHERE id = ?", (c7_bid,)).fetchone()[0] == "active"
            db.execute("DROP TRIGGER force_failure")

        # 6. Strict check-in / no-show time window + BEFORE UPDATE trigger check
        assert admin.call(f"checkin/{grp_bid}", "POST")[0] == 409
        assert admin.call(f"no_show/{grp_bid}", "POST")[0] == 409
        with closing(app.connect()) as db:
            with db:
                res = app.mutate(db, "checkin", grp_bid, {"id": 7, "role": "admin"}, clock=(tomorrow, 9))
            assert res["changed"] == 1

        # Group booking at 13:00 -> staff marks no-show at 13:00 -> promotes waiter
        st, grp3 = c3.call(f"reserve/{s_g2_13}", "POST", {"co_bookers": ["S2026004"]})
        g3_bid = grp3["booking_ids"][0]
        assert c4.call(f"invitations/{g3_bid}/confirm", "POST")[0] == 200
        assert c5.call(f"waitlist/{s_g2_13}", "POST")[0] == 200
        with closing(app.connect()) as db:
            with db:
                res = app.mutate(db, "no_show", g3_bid, {"id": 7, "role": "admin"}, clock=(tomorrow, 13))
            assert res["changed"] == 1 and res["promoted_student_id"] == 5

        # 7. Floorplan returns per-seat states for quiet rooms and group states for group rooms
        st, fp = winner.call(f"floorplan?day={tomorrow}&hour=9")
        assert st == 200
        cedar = next(r for r in fp["rooms"] if r["name"] == "Cedar")
        assert cedar["room_type"] == "quiet" and cedar["free_seats"] == 2
        assert [s["state"] for s in cedar["seat_states"]] == ["yours", "occupied", "available", "available"]

        # 8. Admin room creation + maintenance release + reset
        assert admin.call(f"reserve/{s_q1_12}", "POST", {"seat_no": 1})[0] == 403
        st, created = admin.call(
            "admin/rooms", "POST",
            {"name": "Pine", "zone": "Library / L3", "seats": 4, "room_type": "quiet"},
        )
        assert st == 201
        with closing(app.connect()) as db:
            pine_slot = db.execute(
                "SELECT id FROM slot WHERE room_id = ? AND day = ? AND hour = 16",
                (created["room_id"], tomorrow),
            ).fetchone()["id"]
        assert c6.call(f"reserve/{pine_slot}", "POST", {"seat_no": 2})[0] == 200
        st, tog = admin.call(f"admin/rooms/{created['room_id']}/toggle", "POST")
        assert st == 200 and tog["is_active"] == 0 and tog["released_bookings"] == 1
        assert admin.call("admin/reset", "POST")[0] == 200

        server.shutdown()
        worker.join()

print("PASS: hybrid per-seat quiet rooms, co-booker group confirmation/decline, granularity triggers,")
print("      concurrency, daily quota, strict check-in/no-show windows, FIFO rollback, floorplan, and RBAC.")
