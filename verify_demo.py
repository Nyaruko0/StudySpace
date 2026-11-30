"""Automated verification suite for StudySpace auth, DB integrity, concurrency, and API flows."""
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
    today_str = date.today().isoformat()
    tomorrow = (date.today() + timedelta(days=1)).isoformat()

    with closing(app.connect()) as db:
        # Verify calendar-date CHECK constraint rejects invalid dates like 2026-99-99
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
        s_r1_09 = next(r["id"] for r in slots_tmr if r["room_id"] == 1 and r["hour"] == 9)
        s_r2_09 = next(r["id"] for r in slots_tmr if r["room_id"] == 2 and r["hour"] == 9)
        s_r1_10 = next(r["id"] for r in slots_tmr if r["room_id"] == 1 and r["hour"] == 10)
        s_r1_12 = next(r["id"] for r in slots_tmr if r["room_id"] == 1 and r["hour"] == 12)
        s_r1_13 = next(r["id"] for r in slots_tmr if r["room_id"] == 1 and r["hour"] == 13)

    with app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base = f"http://127.0.0.1:{server.server_port}"

        # 0. Unauthenticated requests must return 401; login & register work with session cookies
        anon = Client(base)
        assert anon.call("slots")[0] == 401
        assert anon.call("auth/login", "POST", {"student_no": "S2026001", "password": "wrong"})[0] == 401
        # Malformed / non-object JSON returns clean 400
        assert anon.call("auth/login", "POST", raw_body=b"[1,2,3]")[0] == 400

        c1, c2, c3, c4, c5, c6, admin = [Client(base) for _ in range(7)]
        c1.login("S2026001", "study123")
        c2.login("S2026002", "study123")
        c3.login("S2026003", "study123")
        c4.login("S2026004", "study123")
        c5.login("S2026005", "study123")
        c6.login("S2026006", "study123")
        admin.login("ADMIN01", "admin123")

        # Register a brand-new student account
        reg = Client(base)
        st, reg_res = reg.call(
            "auth/register",
            "POST",
            {"student_no": "S2026999", "name": "New Student", "password": "password99"},
        )
        assert st == 201 and reg_res["user"]["role"] == "student"

        # 1. Concurrent reservation race on the exact same slot
        with ThreadPoolExecutor(2) as pool:
            outcomes = list(
                pool.map(lambda cli: cli.call(f"reserve/{s_r1_09}", "POST")[0], [c1, c2])
            )
        assert sorted(outcomes) == [200, 409], f"Expected [200, 409], got {outcomes}"
        owner_cli = c1 if outcomes[0] == 200 else c2
        other_cli = c2 if outcomes[0] == 200 else c1
        owner_id = 1 if outcomes[0] == 200 else 2
        booking_id = owner_cli.call("bookings")[1][0]["id"]

        # 2. Prevent same student from booking another room at the same (day, hour)
        code, payload = owner_cli.call(f"reserve/{s_r2_09}", "POST")
        assert code == 409 and "already hold another room" in payload["error"], (code, payload)

        # 3. Wrong student cannot cancel someone else's booking
        assert other_cli.call(f"cancel/{booking_id}", "POST")[0] == 404

        # 4. Consecutive 2-hour atomic booking + daily quota enforcement (max 3h/day)
        assert owner_cli.call(f"reserve/{s_r1_10}?hours=2", "POST")[0] == 200
        code, payload = owner_cli.call(f"reserve/{s_r1_12}", "POST")
        assert code == 409 and "Daily limit" in payload["error"], (code, payload)

        # 5. Waitlist idempotency, withdrawal, and conflict-skipping FIFO promotion
        st, res = c3.call(f"waitlist/{s_r1_09}", "POST")
        assert st == 200 and res["already_queued"] is False
        st, res = c3.call(f"waitlist/{s_r1_09}", "POST")
        assert st == 200 and res["already_queued"] is True
        assert c3.call(f"reserve/{s_r2_09}", "POST")[0] == 200
        assert c4.call(f"waitlist/{s_r1_09}", "POST")[0] == 200
        assert c5.call(f"waitlist/{s_r1_09}", "POST")[0] == 200
        w4_id = c4.call("bookings")[1][0]["id"]
        assert c4.call(f"withdraw/{w4_id}", "POST")[0] == 200

        # 6. Atomic rollback on injected promotion failure + BEFORE UPDATE trigger enforcement
        with closing(app.connect()) as db:
            db.execute(
                """CREATE TRIGGER force_failure BEFORE INSERT ON booking
                   WHEN NEW.student_id = 5
                   BEGIN SELECT RAISE(ABORT, 'test fault'); END"""
            )
            try:
                with db:
                    app.mutate(db, "cancel", booking_id, {"id": owner_id, "role": "student"})
            except sqlite3.IntegrityError:
                pass
            else:
                raise AssertionError("Expected injected promotion failure")
            assert db.execute("SELECT status FROM booking WHERE id = ?", (booking_id,)).fetchone()[0] == "active"
            db.execute("DROP TRIGGER force_failure")

        # 7. Real cancellation skips conflicted Student 3, skips withdrawn Student 4, promotes Student 5
        st, res = owner_cli.call(f"cancel/{booking_id}", "POST")
        assert st == 200 and res["promoted_student_id"] == 5, (st, res)
        assert {r["status"] for r in c3.call("bookings")[1]} == {"active", "skipped"}
        assert {r["status"] for r in c5.call("bookings")[1]} == {"active", "promoted"}

        # Direct SQL UPDATE reactivation must be blocked by BEFORE UPDATE quota/overlap triggers
        with closing(app.connect()) as db:
            # owner still holds 2h (10:00, 11:00); reactivating cancelled booking at 09:00 while s_r1_09 is owned by Student 5 fails
            # Create a separate cancelled booking on s_r2_10 (same time as owner's s_r1_10) and attempt UPDATE to active
            s_r2_10 = db.execute(
                "SELECT id FROM slot WHERE room_id = 2 AND day = ? AND hour = 10", (tomorrow,)
            ).fetchone()["id"]
            with db:
                cur = db.execute(
                    "INSERT INTO booking(slot_id, student_id, status) VALUES (?, ?, 'cancelled')",
                    (s_r2_10, owner_id),
                )
                cancelled_overlap_id = cur.lastrowid
            try:
                with db:
                    db.execute("UPDATE booking SET status = 'active' WHERE id = ?", (cancelled_overlap_id,))
            except sqlite3.IntegrityError as exc:
                assert "STUDENT_TIME_CONFLICT" in str(exc)
            else:
                raise AssertionError("BEFORE UPDATE trigger should block status reactivation overlap")

        # 8. Strict time window for check-in and no-show (cannot run before slot starts)
        s5_booking = next(r["id"] for r in c5.call("bookings")[1] if r["status"] == "active")
        assert c5.call(f"checkin/{s5_booking}", "POST")[0] == 403
        assert c1.call("admin/overview")[0] == 403
        assert c1.call(f"no_show/{s5_booking}", "POST")[0] == 403
        # Tomorrow's booking cannot be checked in or marked no-show early (409)
        assert admin.call(f"checkin/{s5_booking}", "POST")[0] == 409
        assert admin.call(f"no_show/{s5_booking}", "POST")[0] == 409

        # In-progress clock test: check-in succeeds during exact scheduled hour; no-show releases and promotes
        with closing(app.connect()) as db:
            with db:
                res = app.mutate(db, "checkin", s5_booking, {"id": 7, "role": "admin"}, clock=(tomorrow, 9))
            assert res["changed"] == 1
        assert c6.call(f"reserve/{s_r1_13}", "POST")[0] == 200
        assert c4.call(f"waitlist/{s_r1_13}", "POST")[0] == 200
        s6_bk = next(r["id"] for r in c6.call("bookings")[1] if r["status"] == "active")
        with closing(app.connect()) as db:
            with db:
                res = app.mutate(db, "no_show", s6_bk, {"id": 7, "role": "admin"}, clock=(tomorrow, 13))
            assert res["changed"] == 1 and res["promoted_student_id"] == 4

        # 9. Admin cannot book; room maintenance cancels future bookings; analytics filters whiteboard
        assert admin.call(f"reserve/{s_r1_12}", "POST")[0] == 403
        st, created = admin.call(
            "admin/rooms",
            "POST",
            {"name": "Pine", "zone": "Library / L3", "seats": 6, "room_type": "quiet"},
        )
        assert st == 201 and created["room_id"] > 8
        assert admin.call("admin/rooms", "POST", raw_body=b"[]")[0] == 400
        st, dup = admin.call(
            "admin/rooms",
            "POST",
            {"name": "Pine", "zone": "Library / L3", "seats": 6, "room_type": "quiet"},
        )
        assert st == 409 and "already exists" in dup["error"]

        with closing(app.connect()) as db:
            pine_slot = db.execute(
                "SELECT id FROM slot WHERE room_id = ? AND day = ? AND hour = 16",
                (created["room_id"], tomorrow),
            ).fetchone()["id"]
        assert c6.call(f"reserve/{pine_slot}", "POST")[0] == 200
        st, tog = admin.call(f"admin/rooms/{created['room_id']}/toggle", "POST")
        assert st == 200 and tog["is_active"] == 0 and tog["released_bookings"] == 1

        st, analytics = c1.call(f"analytics?day={tomorrow}")
        assert st == 200 and len(analytics["rooms"]) == 8 and len(analytics["hours"]) == 11
        st, wb_analytics = c1.call(f"analytics?day={tomorrow}&whiteboard=1")
        assert st == 200 and len(wb_analytics["rooms"]) == 7

        st, fp = c1.call(f"floorplan?day={tomorrow}&hour=9")
        assert st == 200 and len(fp["rooms"]) == 9 and len(fp["hourly"]) == 11
        fp_by_name = {r["name"]: r["state"] for r in fp["rooms"]}
        assert fp_by_name["Cedar"] == "occupied" and fp_by_name["Pine"] == "maintenance"
        # Floorplan respects whiteboard & seat filters
        st, fp_wb = c1.call(f"floorplan?day={tomorrow}&hour=9&whiteboard=1&seats=8")
        assert st == 200 and all(r["has_whiteboard"] == 1 and r["seats"] >= 8 for r in fp_wb["rooms"])

        assert admin.call("admin/reset", "POST")[0] == 200
        assert c1.call("auth/logout", "POST")[0] == 200
        assert c1.call("bookings")[0] == 401

        server.shutdown()
        worker.join()

print("PASS: session auth, calendar CHECK, BEFORE INSERT/UPDATE triggers, concurrency, daily quota,")
print("      strict check-in/no-show windows, conflict-skipping FIFO, rollback, maintenance release, and RBAC.")
