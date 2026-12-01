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
from verify_admin import run_admin_tests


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

        c1, c2, c3, c4, c5, c6, c7, c8, c9, c10, admin = [Client(base) for _ in range(11)]
        for cli, sno in [
            (c1, "S2026001"), (c2, "S2026002"), (c3, "S2026003"), (c4, "S2026004"),
            (c5, "S2026005"), (c6, "S2026006"), (c7, "S2026007"), (c8, "S2026008"),
            (c9, "S2026009"), (c10, "S2026010"),
        ]:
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

        # Verify /api/auth/me exposes daily_quota and server clock
        st, me = winner.call("auth/me")
        assert st == 200 and me["daily_quota"] == app.DAILY_QUOTA and me["server_day"]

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

        # 3. Group room booking requires total party >= half of seats (Juniper 6 seats -> min 3 = host + 2 peers)
        st, err = c3.call(f"reserve/{s_g2_09}", "POST", {})
        assert st == 409 and "requires at least 3 members" in err["error"]
        # Only 1 co-booker (2/6 < half) must be rejected
        st, err = c3.call(f"reserve/{s_g2_09}", "POST", {"co_bookers": ["S2026004"]})
        assert st == 409 and "requires at least 3 members" in err["error"]
        # Self as co-booker rejected
        assert c3.call(f"reserve/{s_g2_09}", "POST", {"co_bookers": ["S2026003", "S2026004"]})[0] == 409
        # 2 valid co-bookers (c4 + c5 => 3/6 members) create pending reservation
        st, grp = c3.call(f"reserve/{s_g2_09}", "POST", {"co_bookers": ["S2026004", "S2026005"]})
        assert st == 200 and grp["status"] == "pending"
        grp_bid = grp["booking_ids"][0]
        # Another student cannot book same group room while pending
        assert c6.call(f"reserve/{s_g2_09}", "POST", {"co_bookers": ["S2026007", "S2026008"]})[0] == 409
        # First co-booker confirms -> still pending (not yet all confirmed)
        st, conf1 = c4.call(f"invitations/{grp_bid}/confirm", "POST")
        assert st == 200 and conf1["activated"] is False
        # Second co-booker confirms -> booking activates!
        st, conf2 = c5.call(f"invitations/{grp_bid}/confirm", "POST")
        assert st == 200 and conf2["activated"] is True

        # 4. Group room (Maple 8 seats -> min 4 = host + 3 peers) waitlist ALSO enforces co-bookers;
        #    decline releases room and promotes FIFO waiter to PENDING (with invitations, never bypassing verification!)
        st, grp2 = c6.call(f"reserve/{s_g3_09}", "POST", {"co_bookers": ["S2026007", "S2026008", "S2026009"]})
        assert st == 200 and grp2["status"] == "pending"
        grp2_bid = grp2["booking_ids"][0]
        # Register 3 fresh students so c10 has valid co-bookers for Maple waitlist
        c11, c12, c13 = Client(base), Client(base), Client(base)
        for cli, sno, nm in [
            (c11, "S2026011", "Kevin"), (c12, "S2026012", "Luna"), (c13, "S2026013", "Mason")
        ]:
            assert cli.call("auth/register", "POST", {"student_no": sno, "name": nm, "password": "password99"})[0] == 201
        # Joining group waitlist without enough co-bookers must be rejected (409)
        assert c10.call(f"waitlist/{s_g3_09}", "POST", {})[0] == 409
        assert c10.call(f"waitlist/{s_g3_09}", "POST", {"co_bookers": ["S2026011", "S2026012", "S2026013"]})[0] == 200
        # c7 declines invitation -> Maple 09:00 cancels & promotes c10 into PENDING with peer invitations
        st, dec = c7.call(f"invitations/{grp2_bid}/decline", "POST")
        assert st == 200 and dec["cancelled"] is True and dec["promoted_student_id"] == 10
        c10_row = next(r for r in c10.call("bookings")[1] if r["kind"] == "booking" and r["status"] == "pending")
        c10_bid = c10_row["id"]
        # Confirm by all 3 co-bookers activates Maple 09:00
        assert c11.call(f"invitations/{c10_bid}/confirm", "POST")[0] == 200
        assert c12.call(f"invitations/{c10_bid}/confirm", "POST")[0] == 200
        st, act = c13.call(f"invitations/{c10_bid}/confirm", "POST")
        assert st == 200 and act["activated"] is True

        # 5. BEFORE UPDATE granularity trigger + /api/occupied marks confirmed co-bookers as 'held'
        st, occ_peer = c4.call(f"occupied?day={tomorrow}")
        assert st == 200
        jun_occ = next(r for r in occ_peer if r["id"] == s_g2_09)
        assert jun_occ["action"] == "held" and jun_occ["min_party"] == 3
        with closing(app.connect()) as db:
            try:
                with db:
                    db.execute("UPDATE booking SET seat_id = ? WHERE id = ?", (first_seat_id, grp_bid))
            except sqlite3.IntegrityError as exc:
                assert "GROUP_ROOM_FORBIDS_SEAT_ID" in str(exc)
            else:
                raise AssertionError("BEFORE UPDATE granularity trigger should block setting seat_id on group room")

        # 6. Strict check-in / no-show time window & co-booker waitlist promotion on no-show + rollback
        assert admin.call(f"checkin/{grp_bid}", "POST")[0] == 409
        assert admin.call(f"no_show/{grp_bid}", "POST")[0] == 409
        with closing(app.connect()) as db:
            with db:
                res = app.mutate(db, "checkin", grp_bid, {"id": 11, "role": "admin"}, clock=(tomorrow, 9))
            assert res["changed"] == 1

        # Group booking at 13:00 (Juniper 6 seats -> 3 members, invite 3 peers -> activates as soon as 2 confirm!)
        too_many = {"co_bookers": [f"S20260{i:02d}" for i in range(4, 10)]}
        assert c3.call(f"reserve/{s_g2_13}", "POST", too_many)[0] == 409
        st, grp3 = c3.call(f"reserve/{s_g2_13}", "POST", {"co_bookers": ["S2026004", "S2026005", "S2026006"]})
        g3_bid = grp3["booking_ids"][0]
        assert c4.call(f"invitations/{g3_bid}/confirm", "POST")[1]["activated"] is False
        assert c5.call(f"invitations/{g3_bid}/confirm", "POST")[1]["activated"] is True  # 3/6 reached -> active immediately!
        # c7 joins waitlist with valid co-bookers (c8, c9)
        assert c7.call(f"waitlist/{s_g2_13}", "POST", {
            "co_bookers": [f"S20260{i:02d}" for i in (1, 2, 3, 4, 5, 6)],
        })[0] == 409
        assert c7.call(f"waitlist/{s_g2_13}", "POST", {"co_bookers": ["S2026008", "S2026009"]})[0] == 200
        # Inject failure during no_show promotion -> atomic rollback keeps g3_bid active
        with closing(app.connect()) as db:
            db.execute(
                """CREATE TRIGGER force_failure BEFORE INSERT ON booking
                   WHEN NEW.student_id = 7
                   BEGIN SELECT RAISE(ABORT, 'test fault'); END"""
            )
            try:
                with db:
                    app.mutate(db, "no_show", g3_bid, {"id": 11, "role": "admin"}, clock=(tomorrow, 13))
            except sqlite3.IntegrityError:
                pass
            else:
                raise AssertionError("Expected injected failure rollback")
            assert db.execute("SELECT status FROM booking WHERE id = ?", (g3_bid,)).fetchone()[0] == "active"
            db.execute("DROP TRIGGER force_failure")
        # Real no_show at 13:00 promotes c7 to pending with invitations for c8, c9
        with closing(app.connect()) as db:
            with db:
                res = app.mutate(db, "no_show", g3_bid, {"id": 11, "role": "admin"}, clock=(tomorrow, 13))
            assert res["changed"] == 1 and res["promoted_student_id"] == 7
            # Promoted waiter's peers CAN confirm during the in-progress grace window,
            # while a >15m stale pending booking auto-expires and promotes the next waiter.
            promoted_bid = db.execute(
                "SELECT id FROM booking WHERE slot_id = ? AND student_id = 7 AND status = 'pending'",
                (s_g2_13,),
            ).fetchone()["id"]
            db.execute(
                "INSERT INTO waitlist(slot_id, student_id, co_bookers) VALUES (?, 10, 'S2026011,S2026012')",
                (s_g2_13,),
            )
            db.execute(
                "UPDATE booking SET created_at = datetime('now', '-20 minutes') WHERE id = ?",
                (promoted_bid,),
            )
            db.commit()
            assert app.expire_stale_pending(db, clock=(tomorrow, 13, 14)) == 0
            assert app.expire_stale_pending(db, clock=(tomorrow, 13, 15)) == 1
            assert db.execute("SELECT status FROM booking WHERE id = ?", (promoted_bid,)).fetchone()[0] == "cancelled"
            next_row = db.execute(
                "SELECT id, student_id, status FROM booking WHERE slot_id = ? AND status = 'pending'",
                (s_g2_13,),
            ).fetchone()
            assert next_row is not None and next_row["student_id"] == 10
            assert app.expire_stale_pending(db, clock=(tomorrow, 13, 16)) == 0
            # Peers can confirm this fresh in-progress promotion within grace window
            c11_id = db.execute("SELECT id FROM student WHERE student_no = 'S2026011'").fetchone()["id"]
            c12_id = db.execute("SELECT id FROM student WHERE student_no = 'S2026012'").fetchone()["id"]
            with db:
                assert app.mutate(db, "confirm_invite", next_row["id"], {"id": c11_id, "role": "student"}, clock=(tomorrow, 13))["activated"] is False
            with db:
                assert app.mutate(db, "confirm_invite", next_row["id"], {"id": c12_id, "role": "student"}, clock=(tomorrow, 13))["activated"] is True

        # 7. Floorplan per-seat states + multi-hour span_bookable check (hours=2)
        st, fp = winner.call(f"floorplan?day={tomorrow}&hour=9&hours=2")
        assert st == 200
        cedar = next(r for r in fp["rooms"] if r["name"] == "Cedar")
        assert cedar["room_type"] == "quiet" and cedar["free_seats"] == 2
        assert [s["state"] for s in cedar["seat_states"]] == ["yours", "occupied", "available", "available"]
        # Juniper is booked at 13:00 -> at 12:00 with hours=2, bookable=True (12:00 free) but span_bookable=False!
        st, fp12 = c6.call(f"floorplan?day={tomorrow}&hour=12&hours=2")
        jun12 = next(r for r in fp12["rooms"] if r["name"] == "Juniper")
        assert st == 200 and jun12["bookable"] is True and jun12["span_bookable"] is False

        # 8. Admin room CRUD, capacity safeguards, force cancel, maintenance, and reset
        run_admin_tests(admin, {"c3": c3, "c4": c4, "c5": c5, "c6": c6, "c8": c8}, s_q1_12, tomorrow)

        server.shutdown()
        worker.join()

print("PASS: hybrid per-seat quiet rooms, co-booker group confirmation/decline, granularity triggers,")
print("      concurrency, daily quota, strict check-in/no-show windows, FIFO rollback, floorplan, and RBAC.")
