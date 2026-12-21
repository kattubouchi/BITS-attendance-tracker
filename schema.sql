-- Attendance tracker schema (SQLite / Turso).
-- Every table carries user_id so 300–500 students can share one database
-- while only ever seeing their own data. Safe to run repeatedly.

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT    NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT    NOT NULL DEFAULT '',  -- unused: sign-in is Google only
    created_at    TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Google accounts linked to users. google_sub is Google's permanent account id
-- (emails can change).
CREATE TABLE IF NOT EXISTS google_accounts (
    google_sub TEXT    PRIMARY KEY,
    user_id    INTEGER NOT NULL UNIQUE REFERENCES users(id),
    email      TEXT    NOT NULL DEFAULT ''
);

-- One active semester per user. Archived semesters keep a final snapshot.
CREATE TABLE IF NOT EXISTS semester (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    start_date  TEXT    NOT NULL,              -- YYYY-MM-DD
    end_date    TEXT    NOT NULL,              -- YYYY-MM-DD
    is_active   INTEGER NOT NULL DEFAULT 1,
    archived_at TEXT,
    lt_present  INTEGER, lt_held INTEGER,      -- final Lecture+Tutorial numbers
    pr_present  INTEGER, pr_held INTEGER       -- final Practical numbers
);
CREATE INDEX IF NOT EXISTS idx_semester_user ON semester(user_id, is_active);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_semester ON semester(user_id) WHERE is_active = 1;

-- Weekly timetable. weekday: 0 = Monday … 6 = Sunday.
CREATE TABLE IF NOT EXISTS timetable (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id),
    weekday    INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 6),
    subject    TEXT    NOT NULL,
    class_type TEXT    NOT NULL CHECK (class_type IN ('lecture', 'tutorial', 'practical')),
    start_time TEXT    NOT NULL,               -- HH:MM
    end_time   TEXT    NOT NULL                -- HH:MM
);
CREATE INDEX IF NOT EXISTS idx_timetable_user ON timetable(user_id, weekday);

-- Set by the admin and shared by every student. Only one row, id = 1. Each student's
-- own row in "semester" copies these dates when they join.
CREATE TABLE IF NOT EXISTS college_semester (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    start_date TEXT    NOT NULL,
    end_date   TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS college_holidays (
    date   TEXT PRIMARY KEY,                   -- YYYY-MM-DD
    reason TEXT NOT NULL DEFAULT ''
);

-- One row per slot-instance per date. status: 1 = present, 0 = absent, NULL = not marked.
-- cancelled = 1 means the class didn't happen: status stays NULL and it counts nowhere.
-- Rows are created the first time a slot is marked; a slot with no row is simply "not marked".
CREATE TABLE IF NOT EXISTS attendance (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL REFERENCES users(id),
    date         TEXT    NOT NULL,
    timetable_id INTEGER NOT NULL REFERENCES timetable(id),
    status       INTEGER CHECK (status IN (0, 1)),
    cancelled    INTEGER NOT NULL DEFAULT 0,
    UNIQUE (user_id, date, timetable_id)
);
CREATE INDEX IF NOT EXISTS idx_attendance_slot ON attendance(user_id, timetable_id);
