"""One-time merge of reading_stats (Shelflife) + new_book_finder into data/bookstats.db.

    .venv/bin/python -m scripts.migrate [--force]

1. Copies Shelflife's database (imports, books, change events, goal) — read from a temp copy so the
   originals, including their WAL files, are never touched.
2. Ports the book finder's tracked series, Hardcover matches, mutes, skipped releases and sync log,
   keeping their ids.
3. Imports the finder's Goodreads export (newer than Shelflife's last import) as a normal delta,
   dated by the file's timestamp, which also parses series and infers read dates for every book.
4. Writes the Hardcover API key to .env (chmod 600) and archives the source CSVs under data/exports/.
"""

import argparse
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from app import db, importer

CODE = Path(__file__).resolve().parents[2]
SHELFLIFE = CODE / "reading_stats" / "data" / "shelflife.db"
FINDER = CODE / "new_book_finder"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="overwrite an existing data/bookstats.db")
    args = ap.parse_args()
    if db.DB_PATH.exists() and not args.force:
        sys.exit(f"{db.DB_PATH} already exists; pass --force to rebuild it from the old projects")
    for p in [db.DB_PATH, *(db.DB_PATH.with_name(db.DB_PATH.name + s) for s in ("-wal", "-shm"))]:
        p.unlink(missing_ok=True)
    db.DATA_DIR.mkdir(parents=True, exist_ok=True)

    # ---- 1. Shelflife history ------------------------------------------------------
    with tempfile.TemporaryDirectory() as tmp:
        for suffix in ("", "-wal", "-shm"):
            src = SHELFLIFE.with_name(SHELFLIFE.name + suffix)
            if src.exists():
                shutil.copy2(src, Path(tmp) / f"shelflife.db{suffix}")
        old = sqlite3.connect(Path(tmp) / "shelflife.db")
        new = sqlite3.connect(db.DB_PATH)
        old.backup(new)
        old.close()
        new.close()
    conn = db.connect()  # adds the merged schema + new columns
    print("Shelflife:", {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("imports", "books", "events")})

    # ---- 2. book finder series state -------------------------------------------------
    f = sqlite3.connect(FINDER / "book_finder.db")
    f.row_factory = sqlite3.Row
    cols = ["id", "name", "author", "normalized_key", "hardcover_series_id", "hardcover_name", "hardcover_slug",
            "hardcover_author", "is_completed", "match_status", "muted", "include_extras", "last_synced_at"]
    conn.executemany(f"INSERT INTO tracked_series ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                     [[r[c] for c in cols] for r in f.execute("SELECT * FROM tracked_series")])
    rcols = ["id", "series_id", "hardcover_book_id", "title", "slug", "position", "position_raw", "release_date",
             "release_year", "users_count", "is_main_entry", "dismissed", "dismiss_reason"]
    conn.executemany(f"INSERT INTO series_releases ({', '.join(rcols)}, first_seen_at) VALUES ({', '.join('?' * len(rcols))}, ?)",
                     [[r[c] for c in rcols] + [None] for r in f.execute("SELECT * FROM series_releases")])
    for r in f.execute("SELECT event_type, summary, created_at FROM sync_log ORDER BY id"):
        conn.execute("INSERT INTO sync_log (event_type, summary, created_at) VALUES (?, ?, ?)",
                     (r["event_type"], "[book finder] " + r["summary"], r["created_at"]))
    last = f.execute("SELECT created_at FROM sync_log WHERE event_type = 'sync' ORDER BY id DESC LIMIT 1").fetchone()
    if last:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('last_sync', ?)", (last["created_at"],))
    conn.commit()
    print("Book finder:", {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("tracked_series", "series_releases")})

    # ---- 3. newest Goodreads export as a delta -----------------------------------------
    exports = db.DATA_DIR / "exports"
    exports.mkdir(exist_ok=True)
    csv_path = FINDER / "goodreads_library_export.csv"
    when = datetime.fromtimestamp(csv_path.stat().st_mtime).astimezone()
    shutil.copy2(csv_path, exports / f"{when:%Y-%m-%d}_goodreads_library_export.csv")
    res = importer.import_csv(conn, csv_path.read_bytes(), csv_path.name, when.isoformat(timespec="seconds"))
    if res["duplicate"]:  # Shelflife already had this exact file; still annotate every book
        cur = conn.cursor()
        importer.apply_derived(cur, importer.parse_csv(csv_path.read_bytes()))
        conn.commit()
    print("Delta import:", res["import"], "new series:", res.get("new_series"))
    unlinked = conn.execute("""SELECT COUNT(*) FROM books WHERE removed = 0 AND series_name IS NOT NULL
                               AND series_id IS NULL AND exclusive_shelf != 'to-read'""").fetchone()[0]
    print("Read/reading books in a series but not linked to a tracked series:", unlinked)

    # ---- 4. API key -------------------------------------------------------------------
    env = db.ROOT / ".env"
    if not env.exists():
        from app.hardcover import ENV_FILES, load_token
        ENV_FILES.insert(0, FINDER / ".env")
        tok = load_token()
        if tok:
            env.write_text(f"HARDCOVER_API_KEY={tok}\n")
            env.chmod(0o600)
            print("Wrote Hardcover API key to", env)
    conn.close()
    print("Done →", db.DB_PATH)


if __name__ == "__main__":
    main()
