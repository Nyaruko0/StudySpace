"""HTTP server entrypoint and API router for StudySpace."""
import argparse
import json
import sqlite3
from contextlib import closing
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import db as db_mod
from admin_service import create_room, edit_room, reset_demo_data, toggle_room
from booking_service import expire_stale_pending, map_integrity_error, mutate
from db import (
    BENCHMARK_AVAILABILITY,
    DAILY_QUOTA,
    ROOT,
    SESSION_COOKIE,
    SESSION_TTL_HOURS,
    _auth_payload,
    authenticate_token,
    create_session,
    hash_password,
    now_clock,
    parse_room_filters,
    verify_password,
)
from queries import (
    query_admin_overview,
    query_analytics,
    query_available_slots,
    query_floorplan,
    query_occupied_slots,
    query_user_activity,
)

DATABASE = db_mod.DATABASE
STATIC_DIR = ROOT / "static"
STATIC_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
}


def connect(path=None):
    return db_mod.connect(DATABASE if path is None else path)


def initialize(seed_activity=True):
    return db_mod.initialize(seed_activity=seed_activity, db_path=DATABASE)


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

    def serve_static(self, rel_name: str):
        if "/" in rel_name or "\\" in rel_name or ".." in rel_name:
            return self.respond(404, {"error": "Asset not found."})
        target = STATIC_DIR / rel_name
        ctype = STATIC_TYPES.get(target.suffix.lower())
        if not ctype or not target.is_file():
            return self.respond(404, {"error": "Asset not found."})
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(target.read_bytes())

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
        if url.path.startswith("/static/"):
            return self.serve_static(url.path[len("/static/"):])

        try:
            params = parse_qs(url.query)
            clock = now_clock(with_minute=True)
            today_str, current_hour = clock[:2]
            with closing(connect()) as db:
                actor = authenticate_token(db, self.session_token())
                if actor is None:
                    return self.respond(401, {"error": "Please sign in to continue."})

                if url.path == "/api/auth/me":
                    return self.respond(200, _auth_payload(actor, today_str, current_hour))

                expire_stale_pending(db, clock=clock)

                if url.path == "/api/floorplan":
                    day, seats, hours, room_type, wb, disp, hour = parse_room_filters(params, today_str, with_hour=True)
                    return self.respond(
                        200,
                        query_floorplan(
                            db, actor, day, hour, seats, room_type, wb, disp, today_str, current_hour, hours=hours
                        ),
                    )

                if url.path in {"/api/slots", "/api/occupied", "/api/analytics"}:
                    day, seats, hours, room_type, wb, disp, _ = parse_room_filters(params, today_str)
                    if url.path == "/api/slots":
                        return self.respond(
                            200,
                            query_available_slots(db, day, seats, hours, room_type, wb, disp, today_str, current_hour),
                        )
                    if url.path == "/api/occupied":
                        return self.respond(
                            200,
                            query_occupied_slots(db, actor, day, seats, room_type, wb, disp, today_str, current_hour),
                        )
                    return self.respond(200, query_analytics(db, day, seats, room_type, wb, disp))

                if url.path == "/api/bookings":
                    return self.respond(200, query_user_activity(db, actor["id"]))

                if url.path == "/api/admin/overview":
                    if actor["role"] != "admin":
                        return self.respond(403, {"error": "Administrator privileges required."})
                    return self.respond(200, query_admin_overview(db, today_str, current_hour))

                return self.respond(404, {"error": "Route unavailable."})
        except (ValueError, OverflowError):
            self.respond(400, {"error": "Enter valid date and filter parameters."})

    def do_POST(self):
        url = urlsplit(self.path)
        parts = url.path.strip("/").split("/")
        params = parse_qs(url.query)

        try:
            with closing(connect()) as db, db:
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
                    return self.respond(200, {"ok": True, **_auth_payload(user, today_str, current_hour)}, [("Set-Cookie", cookie)])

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
                    return self.respond(201, {"ok": True, **_auth_payload(user, today_str, current_hour)}, [("Set-Cookie", cookie)])

                if parts == ["api", "auth", "logout"]:
                    token = self.session_token()
                    if token:
                        db.execute("BEGIN IMMEDIATE")
                        db.execute("DELETE FROM user_session WHERE token = ?", (token,))
                    clear = f"{SESSION_COOKIE}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0"
                    return self.respond(200, {"ok": True}, [("Set-Cookie", clear)])

                actor = authenticate_token(db, self.session_token())
                if actor is None:
                    return self.respond(401, {"error": "Please sign in to continue."})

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

                if len(parts) >= 3 and parts[:2] == ["api", "admin"]:
                    if actor["role"] != "admin":
                        return self.respond(403, {"error": "Administrator privileges required."})
                    if parts == ["api", "admin", "reset"]:
                        reset_demo_data(db)
                        return self.respond(200, {"ok": True})
                    if parts == ["api", "admin", "rooms"]:
                        body = self.read_json_object()
                        try:
                            seats = int(body.get("seats", 4))
                        except (TypeError, ValueError):
                            raise BadRequestError("Seats must be a positive integer.")
                        try:
                            rid = create_room(
                                db,
                                str(body.get("name", "")).strip(),
                                str(body.get("zone", "")).strip(),
                                seats,
                                str(body.get("room_type", "group")),
                                1 if body.get("has_whiteboard") else 0,
                                1 if body.get("has_display") else 0,
                            )
                        except ValueError as exc:
                            return self.respond(400, {"error": str(exc)})
                        return self.respond(201, {"ok": True, "room_id": rid})
                    if len(parts) == 5 and parts[2] == "rooms" and parts[4] in {"edit", "toggle"}:
                        try:
                            rid = int(parts[3])
                        except ValueError:
                            raise BadRequestError("Invalid room ID.")
                        if parts[4] == "toggle":
                            res = toggle_room(db, rid)
                            if res is None:
                                return self.respond(404, {"error": "Room not found."})
                            return self.respond(200, {"ok": True, **res})
                        body = self.read_json_object()
                        try:
                            seats = int(body.get("seats"))
                        except (TypeError, ValueError):
                            raise BadRequestError("Seats must be a positive integer.")
                        updated, activated = edit_room(
                            db,
                            rid,
                            str(body.get("name", "")).strip(),
                            str(body.get("zone", "")).strip(),
                            seats,
                            1 if body.get("has_whiteboard") else 0,
                            1 if body.get("has_display") else 0,
                        )
                        if updated is None:
                            return self.respond(404, {"error": "Room not found."})
                        return self.respond(200, {"ok": True, "room": updated, "activated_pending": activated})
                    if len(parts) == 5 and parts[2] == "bookings" and parts[4] == "cancel":
                        try:
                            bid = int(parts[3])
                        except ValueError:
                            raise BadRequestError("Invalid booking ID.")
                        result = mutate(db, "admin_cancel", bid, actor)
                        if not result.get("changed"):
                            return self.respond(404, {"error": "Booking is no longer active or pending."})
                        return self.respond(200, {"ok": True, **result})
                    return self.respond(404, {"error": "Route unavailable."})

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
