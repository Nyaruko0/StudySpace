# StudySpace Agent Guide

DSC5003 Track 1 campus study-room & quiet-seat reservation app (Python 3 stdlib + SQLite WAL, zero third-party runtime dependencies).

## Run & Verify
- Start server: `python app.py` (default `http://127.0.0.1:8000`)
- Integrity & concurrency tests: `python verify_demo.py`
- Index benchmark (401,500 slots): `python benchmark.py`

## Project-Specific Gotchas
- **SQLite 3-valued CHECK logic**: Always use `CHECK(length(day) = 10 AND date(day) IS day)` — `=` passes `NULL` on invalid dates like `'2026-99-99'`.
- **Index trap**: Do NOT add `slot(day, hour, room_id)` — under `ANALYZE` it regresses availability latency ~4x; keep `room_seats_active(is_active, seats, id)` + `UNIQUE(room_id, day, hour)` + `one_active_room_booking`.
- **Hybrid granularity**: Quiet rooms (`seat_id NOT NULL`) book per seat directly to `active`; group rooms (`seat_id IS NULL`) require `min_group_party(seats) = max(2, ceil(seats/2))` total members, enter `pending`, activate immediately upon reaching half capacity, and auto-expire if unconfirmed >15m once the slot starts.
- **Confirmed co-booker accounting**: Both `booking.student_id` and confirmed `booking_member.student_id` count toward time-overlap exclusion, daily 3h quota, and `/api/occupied` `held` state. Seeded demo data must obey these triggers or `/api/admin/reset` fails.
- **Timestamps**: SQLite `datetime('now')` is UTC while `slot.day/hour` is local time — never mix them in one comparison.
- **Shell**: Windows PowerShell 5.1 does not support `&&`; chain commands with `;` and check `$LASTEXITCODE`.
- **UI**: Monochrome `#fafafa/#ffffff/#e5e5e5/#171717` base; functional colors (`#166534`, `#dc2626`, `#d97706`) reserved strictly for occupancy states.

## Housekeeping Rules
- 提交被 pre-commit 大小钩子（>5,000 token / ~20 KB）拒了，照报错按功能拆文件再提交。
- 写新函数、新业务规则前，先搜项目里有没有现成的（如 `min_group_party`、`parse_room_filters`、`_slot_is_past`、`pastRecordKey`）。
