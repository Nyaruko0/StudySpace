# StudySpace

**DSC5003 Track 1 — Database-Backed Campus Study-Room & Seat Reservation System**

StudySpace is a full-stack relational database application built on SQLite (WAL mode) and Python's standard library. It models two real-world campus scheduling granularities in one unified BCNF schema:

- **Quiet Study Rooms (`quiet`) — Per-Seat Booking**: Students view an interactive time-slot floor map showing every individual desk (`Available` / `Occupied` / `Yours`), click any open desk directly on the HTML5 Canvas floor plan, and reserve 1–3 consecutive hours for that exact seat.
- **Group Study Rooms (`group`) — Whole-Room Booking with Half-Capacity Co-Booker Verification**: A host must invite enough real co-booker student IDs so the total party reaches at least half of room capacity (`ceil(seats / 2)` — e.g., 3/6 for Juniper, 4/8 for Maple, 6/12 for Willow, 8/16 for Oak). The booking stays `pending` until enough invited peers sign in and click **Confirm** to reach half capacity (or until a **Decline** or start-time timeout makes half capacity unreachable, automatically releasing the room and promoting the next FIFO waitlist student).

---

## Project Structure

```text
StudySpace/
├── schema.sql           # 8-table BCNF schema (room, seat, student, user_session, slot,
│                        # booking, booking_member, waitlist), CHECK constraints, dual
│                        # partial unique indexes, 6 integrity triggers, and slot_demand view
├── app.py               # HTTP server entrypoint, auth & API router, static asset handler
├── db.py                # SQLite WAL connection, PBKDF2 auth/sessions, filters, demo seeding
├── booking_service.py   # Transactional booking, invitation confirm/decline, check-in, cancellation
├── waitlist_service.py  # Quota checks, co-booker validation, FIFO promotion, pending auto-expiry
├── admin_service.py     # Admin room creation, capacity-safe edits, maintenance toggle, demo reset
├── queries.py           # Read-only queries for floorplan, availability, waitlist, analytics, admin
├── index.html           # Web UI shell (login/register, floor map, activity, admin layout)
├── static/              # Frontend styles & modules (styles.css, canvas.js, floorplan.js, views.js, admin.js, app.js)
├── verify_demo.py       # Automated test suite covering auth, per-seat concurrency, co-booker
│                        # confirm/decline, granularity triggers, rollback, admin edits & force cancel
├── benchmark.py         # Index performance benchmark on 401,500 synthetic slots
├── results.json         # Latest reproducible benchmark output & EXPLAIN QUERY PLAN traces
├── analytics.png        # Application live floor-map screenshot
├── USER_GUIDE.md        # Complete feature walkthrough for students and facilities staff
├── AGENTS.md            # Project run commands, gotchas, and housekeeping rules
└── README.md            # Project overview, structure, dependencies, and run instructions
```

---

## Dependencies

- **Zero third-party packages required.**
  - Python **3.11+**
  - SQLite **3.35+** (bundled with Python; required for `RETURNING` and partial unique indexes)

---

## How to Run

1. **Start the server** from the repository root:
   ```bash
   python app.py
   ```
   *(Optional custom port: `python app.py --port 8080`)*

2. **Open `http://127.0.0.1:8000`** in a browser.
   - On first launch, `app.py` automatically creates `studyspace.sqlite3`, applies `schema.sql`, seeds 8 rooms (3 quiet per-seat rooms + 5 group rooms), 10 student accounts, 1 staff account, 14 days of hourly slots, and baseline demo reservations (including mixed red/green/white seats in `Cedar`, a pending group invitation for Alice in `Maple`, and live in-progress bookings during 09:00–19:59).

3. **Sign in** (or click **Register** to create a new student account):

   | Role | ID | Password | Capabilities |
   |---|---|---|---|
   | Student | `S2026001` – `S2026010` | `study123` | Inspect live time-slot floor map, click individual quiet-room seats to book, request group rooms with half-capacity co-booker IDs, confirm/decline group invitations, join/withdraw waitlists, view analytics |
   | Facilities Staff (Admin) | `ADMIN01` | `admin123` | Add quiet/group rooms, toggle maintenance (auto-cancels future bookings), verify live check-in / mark no-show during scheduled hour, reset demo data |

---

## Verification & Benchmarking

Run the automated integrity, concurrency, and workflow test suite:
```bash
python verify_demo.py
```

Reproduce the index benchmark on 401,500 slots and 100,375 bookings:
```bash
python benchmark.py
```
