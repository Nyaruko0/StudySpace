"""Benchmark availability and student-history queries with and without secondary indexes."""
import json
import statistics
import tempfile
from contextlib import closing
from datetime import date, timedelta
from time import perf_counter

from app import BENCHMARK_AVAILABILITY, ROOT, connect, hash_password

from waitlist_service import PENDING_EXPIRY

DAYS = 365
ROOMS = 100
TOTAL_SLOTS = DAYS * ROOMS * 11

STUDENT_HISTORY = """
SELECT b.id, b.status, s.day, s.hour, r.name
FROM booking b
JOIN slot s ON s.id = b.slot_id
JOIN room r ON r.id = s.room_id
WHERE b.student_id = ?
ORDER BY b.id DESC
LIMIT 50
"""

with tempfile.TemporaryDirectory() as directory, closing(connect(directory + "/bench.db")) as db:
    db.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))
    db.executemany(
        "INSERT INTO room(id, name, zone, seats, room_type, has_whiteboard, has_display, is_active) "
        "VALUES (?, ?, 'Campus', ?, 'group', 1, 1, 1)",
        ((i, f"Room {i:03}", 2 + i % 11) for i in range(1, ROOMS + 1)),
    )
    pw = hash_password("bench123")
    db.executemany(
        "INSERT INTO student(id, student_no, name, password_hash, role) VALUES (?, ?, ?, ?, 'student')",
        ((i, f"S{i:06d}", f"Student {i}", pw) for i in range(1, 201)),
    )
    # Disable write triggers for synthetic bulk load only
    for trig in (
        "enforce_booking_granularity_insert",
        "enforce_booking_granularity_update",
        "prevent_student_time_overlap",
        "prevent_student_time_overlap_update",
        "enforce_daily_quota",
        "enforce_daily_quota_update",
    ):
        db.execute(f"DROP TRIGGER {trig}")

    days = [(date(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(DAYS)]
    db.executemany(
        "INSERT INTO slot(room_id, day, hour) VALUES (?, ?, ?)",
        ((room, day, hour) for room in range(1, ROOMS + 1) for day in days for hour in range(9, 20)),
    )
    db.execute("INSERT INTO booking(slot_id, seat_id, student_id) SELECT id, NULL, 1 + (id % 200) FROM slot WHERE id % 4 = 0")
    bookings_count = db.execute("SELECT count(*) FROM booking").fetchone()[0]

    avail_args = (days[180], 8)
    hist_args = (42,)
    results = {}

    for label in ("without", "with"):
        if label == "without":
            db.execute("DROP INDEX IF EXISTS one_active_room_booking")
            db.execute("DROP INDEX IF EXISTS booking_student_status")
            db.execute("DROP INDEX IF EXISTS room_seats_active")
        else:
            db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS one_active_room_booking "
                "ON booking(slot_id) WHERE seat_id IS NULL AND status IN ('pending', 'active', 'checked_in')"
            )
            db.execute("CREATE INDEX IF NOT EXISTS booking_student_status ON booking(student_id, status, id DESC)")
            db.execute("CREATE INDEX IF NOT EXISTS room_seats_active ON room(is_active, seats, id)")
        db.execute("ANALYZE")

        avail_plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + BENCHMARK_AVAILABILITY, avail_args)]
        avail_rows = [tuple(row) for row in db.execute(BENCHMARK_AVAILABILITY, avail_args)]
        if label == "without":
            baseline_avail = avail_rows
        else:
            assert baseline_avail == avail_rows

        # Symmetric warm-up + identical sample count for fair warm-cache comparison
        for _ in range(2):
            db.execute(BENCHMARK_AVAILABILITY, avail_args).fetchall()
        avail_times = []
        for _ in range(9):
            t0 = perf_counter()
            db.execute(BENCHMARK_AVAILABILITY, avail_args).fetchall()
            avail_times.append((perf_counter() - t0) * 1000)

        hist_plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + STUDENT_HISTORY, hist_args)]
        hist_rows = [tuple(row) for row in db.execute(STUDENT_HISTORY, hist_args)]
        if label == "without":
            baseline_hist = hist_rows
        else:
            assert baseline_hist == hist_rows

        for _ in range(2):
            db.execute(STUDENT_HISTORY, hist_args).fetchall()
        hist_times = []
        for _ in range(31):
            t0 = perf_counter()
            db.execute(STUDENT_HISTORY, hist_args).fetchall()
            hist_times.append((perf_counter() - t0) * 1000)

        results[label] = {
            "median_ms": round(statistics.median(avail_times), 3),
            "plan": avail_plan,
            "history_median_ms": round(statistics.median(hist_times), 3),
            "history_plan": hist_plan,
        }

    # Measure the actual request-path expiry query with sparse pending reservations.
    db.execute("""
        UPDATE booking SET status = 'pending'
        WHERE id <= 100
    """)
    expiry_args = (days[180], days[180], 13, True, days[180], 13)
    expiry_results = {}
    db.execute("DROP INDEX booking_pending_expiry")
    for label in ("without", "with"):
        if label == "with":
            db.execute("""
                CREATE INDEX booking_pending_expiry
                ON booking(slot_id, created_at) WHERE status = 'pending'
            """)
        db.execute("ANALYZE")
        plan = [r[3] for r in db.execute("EXPLAIN QUERY PLAN " + PENDING_EXPIRY, expiry_args)]
        matches = {tuple(r) for r in db.execute(PENDING_EXPIRY, expiry_args)}
        if label == "without":
            baseline_expiry = matches
        else:
            assert baseline_expiry == matches
        times = []
        for _ in range(31):
            t0 = perf_counter()
            db.execute(PENDING_EXPIRY, expiry_args).fetchall()
            times.append((perf_counter() - t0) * 1000)
        expiry_results[label] = {"median_ms": round(statistics.median(times), 3), "plan": plan}

    summary = {
        "expiry": {"pending": 100, "rows": len(baseline_expiry), **expiry_results},
        "slots": TOTAL_SLOTS,
        "bookings": bookings_count,
        "rows": len(baseline_avail),
        "query_day": avail_args[0],
        "minimum_seats": avail_args[1],
        "speedup_x": round(results["without"]["median_ms"] / max(results["with"]["median_ms"], 0.001), 1),
        "history_speedup_x": round(
            results["without"]["history_median_ms"] / max(results["with"]["history_median_ms"], 0.001), 1
        ),
        **results,
    }
    (ROOT / "results.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
