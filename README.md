# StudySpace

**DSC5003 Track 1 — Database-Backed Campus Study-Room Reservation System**

StudySpace is a full-stack relational database application built on SQLite (WAL mode) and Python's standard library. It provides authenticated room discovery, consecutive multi-hour booking, conflict-aware FIFO waitlists, staff-verified check-in/no-show handling, interactive room seating floor-plan visualization, and 7-day demand analytics.

---

## Project Structure

```text
StudySpace/
├── schema.sql           # BCNF relational schema, CHECK constraints, partial unique indexes,
│                        # BEFORE INSERT & BEFORE UPDATE triggers, and slot_demand view
├── app.py               # Threaded HTTP JSON API server, PBKDF2 + HttpOnly session auth,
│                        # BEGIN IMMEDIATE / SAVEPOINT transactions, and seed initializer
├── index.html           # Single-page web UI: login/register, room search, HTML5 Canvas
│                        # room seating floor plans, analytics charts, and staff admin panel
├── verify_demo.py       # Automated test suite (auth, concurrency, triggers, rollback, RBAC)
├── benchmark.py         # Index performance benchmark on 401,500 synthetic slots
├── results.json         # Latest reproducible benchmark output & EXPLAIN QUERY PLAN traces
├── build_report.py      # ReportLab script to build output/pdf/StudySpace-report.pdf
├── analytics.png        # Application UI screenshot embedded in the report
└── README.md            # Project overview, structure, dependencies, and run instructions
```

---

## Dependencies

- **Runtime (Application & Tests)**: **Zero third-party packages required.**
  - Python **3.11+**
  - SQLite **3.35+** (bundled with Python; required for `RETURNING` and partial unique indexes)
- **Optional (PDF Report Regeneration only)**:
  - `reportlab` (`pip install reportlab`) — only needed if running `python build_report.py`.

---

## How to Run

1. **Start the server** from the repository root:
   ```bash
   python app.py
   ```
   *(Optional custom port: `python app.py --port 8080`)*

2. **Open the web app** at `http://127.0.0.1:8000`.
   - On first launch, `app.py` automatically creates `studyspace.sqlite3`, applies `schema.sql`, and seeds 8 rooms, 6 student accounts, 1 staff account, 14 days of hourly slots, and realistic baseline reservations (including live in-progress bookings during 09:00–19:59).

3. **Sign in** (or click **Register** to create a new student account):

   | Role | ID | Password | Capabilities |
   |---|---|---|---|
   | Student | `S2026001` – `S2026006` | `study123` | Search rooms, inspect Canvas floor plans, book 1–3 consecutive hours, cancel, join/withdraw waitlists, view analytics |
   | Facilities Staff (Admin) | `ADMIN01` | `admin123` | Add rooms, toggle maintenance (auto-cancels future bookings), verify live check-in / mark no-show (auto-promotes FIFO waitlist), reset demo data |

---

## Verification & Benchmarking

Run the automated integrity, concurrency, and RBAC test suite (uses an isolated temporary database):
```bash
python verify_demo.py
```

Reproduce the index benchmark on 401,500 slots and 100,375 bookings (writes `results.json`):
```bash
python benchmark.py
```

Regenerate the PDF report:
```bash
python build_report.py --team "Member names & majors" --repo "https://github.com/..." --video "https://..."
```

---

## Database Highlights

- **BCNF Normalization**: `room`, `student`, `user_session`, `slot`, `booking`, and `waitlist`.
- **Database-Enforced Integrity**:
  - `CHECK(length(day) = 10 AND date(day) = day)` rejects invalid calendar dates (e.g., `2026-99-99`).
  - Partial unique index `one_active_booking` guarantees exclusive occupancy per slot.
  - `BEFORE INSERT` and `BEFORE UPDATE` triggers (`prevent_student_time_overlap*`, `enforce_daily_quota*`) prevent cross-room double booking per student and enforce the 3-hour daily active quota even against direct SQL updates.
- **Transactional Concurrency**: SQLite WAL mode + `BEGIN IMMEDIATE` for atomic multi-hour reservations, plus `SAVEPOINT`-protected FIFO waitlist promotion that automatically skips conflicted or quota-capped waiters.
- **Strict Operational Windows**: Staff check-in and no-show release are strictly enforced to the scheduled in-progress hour.
