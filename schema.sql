PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS room (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  zone TEXT NOT NULL,
  seats INTEGER NOT NULL CHECK(seats > 0),
  room_type TEXT NOT NULL DEFAULT 'group' CHECK(room_type IN ('quiet', 'group')),
  has_whiteboard INTEGER NOT NULL DEFAULT 1 CHECK(has_whiteboard IN (0, 1)),
  has_display INTEGER NOT NULL DEFAULT 0 CHECK(has_display IN (0, 1)),
  is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0, 1))
);

CREATE TABLE IF NOT EXISTS seat (
  id INTEGER PRIMARY KEY,
  room_id INTEGER NOT NULL REFERENCES room(id) ON DELETE CASCADE,
  seat_no INTEGER NOT NULL CHECK(seat_no > 0),
  UNIQUE(room_id, seat_no)
);

CREATE TABLE IF NOT EXISTS student (
  id INTEGER PRIMARY KEY,
  student_no TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'student' CHECK(role IN ('student', 'admin')),
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS user_session (
  token TEXT PRIMARY KEY,
  student_id INTEGER NOT NULL REFERENCES student(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS slot (
  id INTEGER PRIMARY KEY,
  room_id INTEGER NOT NULL REFERENCES room(id),
  day TEXT NOT NULL CHECK(length(day) = 10 AND date(day) IS day),
  hour INTEGER NOT NULL CHECK(hour BETWEEN 9 AND 19),
  UNIQUE(room_id, day, hour)
);

-- seat_id IS NULL  => whole-room reservation (group room)
-- seat_id NOT NULL => individual seat reservation (quiet room)
CREATE TABLE IF NOT EXISTS booking (
  id INTEGER PRIMARY KEY,
  slot_id INTEGER NOT NULL REFERENCES slot(id),
  seat_id INTEGER REFERENCES seat(id),
  student_id INTEGER NOT NULL REFERENCES student(id),
  status TEXT NOT NULL DEFAULT 'active'
    CHECK(status IN ('pending', 'active', 'checked_in', 'cancelled', 'no_show')),
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  checked_in_at TEXT,
  closed_at TEXT
);

CREATE TABLE IF NOT EXISTS booking_member (
  booking_id INTEGER NOT NULL REFERENCES booking(id) ON DELETE CASCADE,
  student_id INTEGER NOT NULL REFERENCES student(id),
  status TEXT NOT NULL DEFAULT 'invited'
    CHECK(status IN ('invited', 'confirmed', 'declined')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (booking_id, student_id)
);

CREATE TABLE IF NOT EXISTS waitlist (
  id INTEGER PRIMARY KEY,
  slot_id INTEGER NOT NULL REFERENCES slot(id),
  student_id INTEGER NOT NULL REFERENCES student(id),
  co_bookers TEXT, -- Comma-separated co-booker student_nos for group room waitlists; NULL for quiet rooms
  status TEXT NOT NULL DEFAULT 'waiting'
    CHECK(status IN ('waiting', 'withdrawn', 'promoted', 'skipped')),
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Integrity partial unique indexes
CREATE UNIQUE INDEX IF NOT EXISTS one_active_room_booking
  ON booking(slot_id)
  WHERE seat_id IS NULL AND status IN ('pending', 'active', 'checked_in');

CREATE UNIQUE INDEX IF NOT EXISTS one_active_seat_booking
  ON booking(slot_id, seat_id)
  WHERE seat_id IS NOT NULL AND status IN ('pending', 'active', 'checked_in');

CREATE UNIQUE INDEX IF NOT EXISTS waitlist_pending_student
  ON waitlist(slot_id, student_id) WHERE status = 'waiting';

-- Query performance indexes
CREATE INDEX IF NOT EXISTS room_seats_active ON room(is_active, seats, id);
CREATE INDEX IF NOT EXISTS seat_room ON seat(room_id, seat_no);
CREATE INDEX IF NOT EXISTS booking_pending_expiry
  ON booking(slot_id, created_at) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS booking_student_status ON booking(student_id, status, id DESC);
CREATE INDEX IF NOT EXISTS booking_member_student ON booking_member(student_id, status, booking_id DESC);
CREATE INDEX IF NOT EXISTS waitlist_fifo ON waitlist(slot_id, id) WHERE status = 'waiting';
CREATE INDEX IF NOT EXISTS waitlist_student ON waitlist(student_id, id DESC);
CREATE INDEX IF NOT EXISTS session_student ON user_session(student_id);

-- Enforce granularity match on INSERT and UPDATE
CREATE TRIGGER IF NOT EXISTS enforce_booking_granularity_insert
BEFORE INSERT ON booking
BEGIN
  SELECT CASE
    WHEN (SELECT r.room_type FROM slot s JOIN room r ON r.id = s.room_id WHERE s.id = NEW.slot_id) = 'quiet'
         AND (
           NEW.seat_id IS NULL
           OR NOT EXISTS (
             SELECT 1 FROM seat st JOIN slot s ON s.room_id = st.room_id
             WHERE st.id = NEW.seat_id AND s.id = NEW.slot_id
           )
         )
    THEN RAISE(ABORT, 'QUIET_ROOM_REQUIRES_VALID_SEAT')
    WHEN (SELECT r.room_type FROM slot s JOIN room r ON r.id = s.room_id WHERE s.id = NEW.slot_id) = 'group'
         AND NEW.seat_id IS NOT NULL
    THEN RAISE(ABORT, 'GROUP_ROOM_FORBIDS_SEAT_ID')
  END;
END;

CREATE TRIGGER IF NOT EXISTS enforce_booking_granularity_update
BEFORE UPDATE OF slot_id, seat_id ON booking
BEGIN
  SELECT CASE
    WHEN (SELECT r.room_type FROM slot s JOIN room r ON r.id = s.room_id WHERE s.id = NEW.slot_id) = 'quiet'
         AND (
           NEW.seat_id IS NULL
           OR NOT EXISTS (
             SELECT 1 FROM seat st JOIN slot s ON s.room_id = st.room_id
             WHERE st.id = NEW.seat_id AND s.id = NEW.slot_id
           )
         )
    THEN RAISE(ABORT, 'QUIET_ROOM_REQUIRES_VALID_SEAT')
    WHEN (SELECT r.room_type FROM slot s JOIN room r ON r.id = s.room_id WHERE s.id = NEW.slot_id) = 'group'
         AND NEW.seat_id IS NOT NULL
    THEN RAISE(ABORT, 'GROUP_ROOM_FORBIDS_SEAT_ID')
  END;
END;

-- Prevent a student from holding or co-booking two concurrent slots at the exact same (day, hour)
CREATE TRIGGER IF NOT EXISTS prevent_student_time_overlap
BEFORE INSERT ON booking
WHEN NEW.status IN ('pending', 'active', 'checked_in')
BEGIN
  SELECT CASE
    WHEN EXISTS (
      SELECT 1
      FROM booking b
      JOIN slot s_old ON s_old.id = b.slot_id
      JOIN slot s_new ON s_new.id = NEW.slot_id
      WHERE b.status IN ('pending', 'active', 'checked_in')
        AND s_old.day = s_new.day
        AND s_old.hour = s_new.hour
        AND (
          b.student_id = NEW.student_id
          OR EXISTS (
            SELECT 1 FROM booking_member bm
            WHERE bm.booking_id = b.id AND bm.student_id = NEW.student_id AND bm.status = 'confirmed'
          )
        )
    )
    THEN RAISE(ABORT, 'STUDENT_TIME_CONFLICT')
  END;
END;

CREATE TRIGGER IF NOT EXISTS prevent_student_time_overlap_update
BEFORE UPDATE OF status, slot_id, student_id ON booking
WHEN NEW.status IN ('pending', 'active', 'checked_in')
BEGIN
  SELECT CASE
    WHEN EXISTS (
      SELECT 1
      FROM booking b
      JOIN slot s_old ON s_old.id = b.slot_id
      JOIN slot s_new ON s_new.id = NEW.slot_id
      WHERE b.id != NEW.id
        AND b.status IN ('pending', 'active', 'checked_in')
        AND s_old.day = s_new.day
        AND s_old.hour = s_new.hour
        AND (
          b.student_id = NEW.student_id
          OR EXISTS (
            SELECT 1 FROM booking_member bm
            WHERE bm.booking_id = b.id AND bm.student_id = NEW.student_id AND bm.status = 'confirmed'
          )
        )
    )
    THEN RAISE(ABORT, 'STUDENT_TIME_CONFLICT')
  END;
END;

-- Enforce daily active/pending booking quota (max 3 hours per student per day, including confirmed co-bookings)
CREATE TRIGGER IF NOT EXISTS enforce_daily_quota
BEFORE INSERT ON booking
WHEN NEW.status IN ('pending', 'active', 'checked_in')
BEGIN
  SELECT CASE
    WHEN (
      SELECT count(*)
      FROM booking b
      JOIN slot s_old ON s_old.id = b.slot_id
      JOIN slot s_new ON s_new.id = NEW.slot_id
      WHERE b.status IN ('pending', 'active', 'checked_in')
        AND s_old.day = s_new.day
        AND (
          b.student_id = NEW.student_id
          OR EXISTS (
            SELECT 1 FROM booking_member bm
            WHERE bm.booking_id = b.id AND bm.student_id = NEW.student_id AND bm.status = 'confirmed'
          )
        )
    ) >= 3
    THEN RAISE(ABORT, 'DAILY_QUOTA_EXCEEDED')
  END;
END;

CREATE TRIGGER IF NOT EXISTS enforce_daily_quota_update
BEFORE UPDATE OF status, slot_id, student_id ON booking
WHEN NEW.status IN ('pending', 'active', 'checked_in')
BEGIN
  SELECT CASE
    WHEN (
      SELECT count(*)
      FROM booking b
      JOIN slot s_old ON s_old.id = b.slot_id
      JOIN slot s_new ON s_new.id = NEW.slot_id
      WHERE b.id != NEW.id
        AND b.status IN ('pending', 'active', 'checked_in')
        AND s_old.day = s_new.day
        AND (
          b.student_id = NEW.student_id
          OR EXISTS (
            SELECT 1 FROM booking_member bm
            WHERE bm.booking_id = b.id AND bm.student_id = NEW.student_id AND bm.status = 'confirmed'
          )
        )
    ) >= 3
    THEN RAISE(ABORT, 'DAILY_QUOTA_EXCEEDED')
  END;
END;

CREATE VIEW IF NOT EXISTS slot_demand AS
SELECT
  s.id,
  s.room_id,
  s.day,
  s.hour,
  CASE WHEN r.room_type = 'quiet' THEN r.seats ELSE 1 END AS capacity_units,
  (
    SELECT count(*) FROM booking b
    WHERE b.slot_id = s.id AND b.status IN ('pending', 'active', 'checked_in')
  ) AS occupied,
  (
    SELECT count(*) FROM booking b
    WHERE b.slot_id = s.id AND b.status = 'checked_in'
  ) AS checked_in,
  (
    SELECT count(*) FROM booking b
    WHERE b.slot_id = s.id AND b.status = 'no_show'
  ) AS no_shows,
  (
    SELECT count(*) FROM waitlist w
    WHERE w.slot_id = s.id AND w.status = 'waiting'
  ) AS waiting
FROM slot s
JOIN room r ON r.id = s.room_id;
