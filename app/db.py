import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("CODEX_DATA") or ROOT / "data")
DB_PATH = DATA_DIR / "codex.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS imports (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    imported_at   TEXT NOT NULL,
    filename      TEXT,
    sha256        TEXT NOT NULL UNIQUE,
    row_count     INTEGER NOT NULL,
    added         INTEGER NOT NULL DEFAULT 0,
    updated       INTEGER NOT NULL DEFAULT 0,
    removed       INTEGER NOT NULL DEFAULT 0,
    unchanged     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS books (
    book_id            TEXT PRIMARY KEY,
    title              TEXT NOT NULL,
    author             TEXT,
    author_lf          TEXT,
    additional_authors TEXT,
    isbn               TEXT,
    isbn13             TEXT,
    my_rating          INTEGER,
    avg_rating         REAL,
    publisher          TEXT,
    binding            TEXT,
    pages              INTEGER,
    year_published     INTEGER,
    orig_pub_year      INTEGER,
    date_read          TEXT,
    date_added         TEXT,
    bookshelves        TEXT,
    exclusive_shelf    TEXT,
    my_review          TEXT,
    read_count         INTEGER,
    owned_copies       INTEGER,
    -- bookkeeping derived from successive imports
    first_seen_import  INTEGER REFERENCES imports(id),
    last_seen_import   INTEGER REFERENCES imports(id),
    removed            INTEGER NOT NULL DEFAULT 0,
    -- Goodreads exports have no start date; we infer one when a book is first
    -- observed on currently-reading. The true start lies in (started_after, started_at].
    started_at         TEXT,
    started_after      TEXT,
    raw                TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id  INTEGER NOT NULL REFERENCES imports(id),
    book_id    TEXT NOT NULL,
    kind       TEXT NOT NULL,   -- added | removed | restored | shelf | rating | finished | reread | field
    field      TEXT,
    old_value  TEXT,
    new_value  TEXT
);
CREATE INDEX IF NOT EXISTS events_import ON events(import_id);
CREATE INDEX IF NOT EXISTS events_book ON events(book_id);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- ---- series radar (from new_book_finder) ----------------------------------------
CREATE TABLE IF NOT EXISTS tracked_series (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    author TEXT NOT NULL,
    normalized_key TEXT UNIQUE NOT NULL,
    hardcover_series_id INTEGER,
    hardcover_name TEXT,
    hardcover_slug TEXT,
    hardcover_author TEXT,
    is_completed INTEGER,
    match_status TEXT NOT NULL DEFAULT 'pending',   -- pending | matched | manual | unmatched
    muted INTEGER NOT NULL DEFAULT 0,
    include_extras INTEGER NOT NULL DEFAULT 0,
    last_synced_at TEXT
);

CREATE TABLE IF NOT EXISTS series_releases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    series_id INTEGER NOT NULL REFERENCES tracked_series(id) ON DELETE CASCADE,
    hardcover_book_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    slug TEXT,
    position REAL,
    position_raw TEXT,
    release_date TEXT,
    release_year INTEGER,
    users_count INTEGER NOT NULL DEFAULT 0,
    is_main_entry INTEGER NOT NULL DEFAULT 1,
    dismissed INTEGER NOT NULL DEFAULT 0,
    dismiss_reason TEXT,
    first_seen_at TEXT,
    UNIQUE(series_id, hardcover_book_id)
);
CREATE INDEX IF NOT EXISTS idx_releases_series ON series_releases(series_id);

CREATE TABLE IF NOT EXISTS sync_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    summary TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- ---- Hardcover enrichment of your Goodreads books -------------------------------
CREATE TABLE IF NOT EXISTS hc_books (
    book_id        TEXT PRIMARY KEY,          -- Goodreads book id
    hc_book_id     INTEGER,                   -- NULL = looked up, no match
    match_method   TEXT,                      -- isbn | search | none
    hc_title       TEXT,
    hc_slug        TEXT,
    rating         REAL,
    ratings_count  INTEGER,
    pages          INTEGER,
    release_date   TEXT,
    genres         TEXT,                      -- JSON list, most-voted first
    moods          TEXT,                      -- JSON list
    author_ids     TEXT,                      -- JSON list of Hardcover author ids
    fetched_at     TEXT NOT NULL
);

-- ---- new books by authors you read -------------------------------------------------
CREATE TABLE IF NOT EXISTS hc_authors (
    author_id   INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    muted       INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS author_releases (
    hc_book_id    INTEGER PRIMARY KEY,
    author_id     INTEGER NOT NULL,
    title         TEXT NOT NULL,
    slug          TEXT,
    release_date  TEXT,
    release_year  INTEGER,
    users_count   INTEGER NOT NULL DEFAULT 0,
    series_name   TEXT,
    position      REAL,
    dismissed     INTEGER NOT NULL DEFAULT 0,
    first_seen_at TEXT
);

-- ---- what's next: series (or single books) you want to read -------------------------
CREATE TABLE IF NOT EXISTS want_list (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    kind           TEXT NOT NULL DEFAULT 'series',     -- series | book
    name           TEXT NOT NULL,
    author         TEXT NOT NULL DEFAULT '',
    normalized_key TEXT UNIQUE NOT NULL,
    category       TEXT,
    desire         INTEGER NOT NULL DEFAULT 3,         -- 1..5; 1 = not interested, hidden
    status         TEXT NOT NULL DEFAULT 'want',       -- want | reading | waiting | done | dropped
    notes          TEXT,
    tags           TEXT,                               -- relationship types etc., free text
    total_books    INTEGER,                            -- typed by you; used when Hardcover has no book list
    is_complete    INTEGER,                            -- your override; NULL = whatever Hardcover says
    source         TEXT,                               -- where you get it: NULL = Audiobookshelf, kindle = nothing to download
    series_id      INTEGER REFERENCES tracked_series(id) ON DELETE SET NULL,
    added_at       TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    finished_at    TEXT
);

-- ---- Audiobookshelf mirror (rebuilt on every Audiobookshelf sync) --------------------
CREATE TABLE IF NOT EXISTS abs_items (
    item_id      TEXT PRIMARY KEY,
    library_id   TEXT NOT NULL,
    library_name TEXT NOT NULL,
    title        TEXT NOT NULL,
    author       TEXT NOT NULL DEFAULT '',
    series       TEXT NOT NULL DEFAULT '[]',           -- JSON [{name, seq}]
    duration     REAL NOT NULL DEFAULT 0,              -- seconds
    size         INTEGER NOT NULL DEFAULT 0,
    added_at     INTEGER,                              -- epoch ms, as Audiobookshelf sends it
    is_missing   INTEGER NOT NULL DEFAULT 0,
    progress     REAL NOT NULL DEFAULT 0,              -- 0..1
    position     REAL NOT NULL DEFAULT 0,              -- seconds
    is_finished  INTEGER NOT NULL DEFAULT 0,
    last_played  INTEGER,
    finished_at  INTEGER,
    started_at   INTEGER
);

-- What "mark as finished" changed on Audiobookshelf, so it can be undone.
CREATE TABLE IF NOT EXISTS abs_finish_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch       TEXT NOT NULL,
    item_id     TEXT NOT NULL,
    title       TEXT,
    progress    REAL,
    position    REAL,
    last_played INTEGER,
    applied_at  TEXT NOT NULL,
    undone      INTEGER NOT NULL DEFAULT 0
);

-- Finished audiobooks you've dealt with on Goodreads (or don't want there); hides them from the to-do list.
CREATE TABLE IF NOT EXISTS goodreads_handled (
    item_id TEXT PRIMARY KEY,
    at      TEXT NOT NULL
);

-- Google Sheet sync: each row as both sides last agreed on it, so we can tell who changed what.
CREATE TABLE IF NOT EXISTS series_about (
    hardcover_series_id INTEGER PRIMARY KEY,
    about               TEXT NOT NULL                  -- JSON {blurb, blurb_from, rating, ratings_count, image}; fetched once
);
CREATE TABLE IF NOT EXISTS sheet_rows (
    want_id INTEGER PRIMARY KEY,
    row     TEXT NOT NULL                              -- JSON {column: text}
);
"""

# Columns added to books for the merged app (computed on every import).
BOOK_MIGRATIONS = [
    ("clean_title", "TEXT"),
    ("series_name", "TEXT"),
    ("series_position", "REAL"),
    ("series_position_raw", "TEXT"),
    ("series_id", "INTEGER"),
    ("csv_row_index", "INTEGER"),
    ("effective_date_read", "TEXT"),
    ("date_read_source", "TEXT"),
]


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = Path(path or DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.executescript(SCHEMA)
    have = {r["name"] for r in conn.execute("PRAGMA table_info(books)")}
    for col, typ in BOOK_MIGRATIONS:
        if col not in have:
            conn.execute(f"ALTER TABLE books ADD COLUMN {col} {typ}")
    have = {r["name"] for r in conn.execute("PRAGMA table_info(series_releases)")}
    if "first_seen_at" not in have:
        conn.execute("ALTER TABLE series_releases ADD COLUMN first_seen_at TEXT")
    have = {r["name"] for r in conn.execute("PRAGMA table_info(tracked_series)")}
    if "source" not in have:  # library = you've read it; want = only on the what's-next list
        conn.execute("ALTER TABLE tracked_series ADD COLUMN source TEXT NOT NULL DEFAULT 'library'")
    for table, col, typ in (("want_list", "tags", "TEXT"), ("want_list", "source", "TEXT"), ("abs_items", "started_at", "INTEGER")):
        if col not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    conn.execute("CREATE INDEX IF NOT EXISTS books_series ON books(series_id)")
    conn.commit()
    return conn


def get_setting(conn, key, default=None):
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn, key, value):
    conn.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )
    conn.commit()


def log_event(conn, event_type: str, summary: str) -> None:
    conn.execute("INSERT INTO sync_log (event_type, summary, created_at) VALUES (?, ?, ?)",
                 (event_type, summary, utc_now()))
    conn.commit()
