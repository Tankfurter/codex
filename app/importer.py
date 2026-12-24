"""Parse Goodreads library exports and merge them into the database as a delta."""

import csv
import hashlib
import io
import json
from datetime import datetime

from . import goodreads

# Goodreads CSV header -> our column name, plus a parser for the cell.
def _text(v):
    v = (v or "").strip()
    return v or None


def _isbn(v):
    # Goodreads wraps ISBNs as ="0123456789" so spreadsheets keep leading zeros.
    v = (v or "").strip().removeprefix("=").strip('"')
    return v or None


def _int(v):
    v = (v or "").strip()
    try:
        return int(float(v)) if v else None
    except ValueError:
        return None


def _float(v):
    v = (v or "").strip()
    try:
        return float(v) if v else None
    except ValueError:
        return None


def _rating(v):
    r = _int(v)
    return r if r else None  # Goodreads uses 0 for "not rated"


def _date(v):
    v = (v or "").strip()
    if not v:
        return None
    for fmt in ("%Y/%m/%d", "%Y-%m-%d", "%m/%d/%Y", "%Y/%m", "%Y"):
        try:
            return datetime.strptime(v, fmt).date().isoformat()
        except ValueError:
            pass
    return None


COLUMNS = {
    "Book Id": ("book_id", _text),
    "Title": ("title", _text),
    "Author": ("author", _text),
    "Author l-f": ("author_lf", _text),
    "Additional Authors": ("additional_authors", _text),
    "ISBN": ("isbn", _isbn),
    "ISBN13": ("isbn13", _isbn),
    "My Rating": ("my_rating", _rating),
    "Average Rating": ("avg_rating", _float),
    "Publisher": ("publisher", _text),
    "Binding": ("binding", _text),
    "Number of Pages": ("pages", _int),
    "Year Published": ("year_published", _int),
    "Original Publication Year": ("orig_pub_year", _int),
    "Date Read": ("date_read", _date),
    "Date Added": ("date_added", _date),
    "Bookshelves": ("bookshelves", _text),
    "Exclusive Shelf": ("exclusive_shelf", _text),
    "My Review": ("my_review", _text),
    "Read Count": ("read_count", _int),
    "Owned Copies": ("owned_copies", _int),
}
FIELDS = [name for name, _ in COLUMNS.values()]
# Average Rating drifts on every export; tracking it would bury the real changes.
UNTRACKED = {"book_id", "avg_rating"}


class ImportError_(ValueError):
    pass


def parse_csv(content: bytes) -> list[dict]:
    text = content.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    missing = {"Book Id", "Title", "Exclusive Shelf"} - set(reader.fieldnames or [])
    if missing:
        raise ImportError_(f"Not a Goodreads export (missing columns: {', '.join(sorted(missing))})")
    books = []
    for raw in reader:
        book = {name: parse(raw.get(col)) for col, (name, parse) in COLUMNS.items()}
        if not book["book_id"] or not book["title"]:
            continue
        book["raw"] = json.dumps(raw, ensure_ascii=False)
        books.append(book)
    return books


def _event_kind(field, old, new):
    if field == "exclusive_shelf":
        return "shelf"
    if field == "my_rating":
        return "rating"
    if field == "date_read" and new:
        return "finished"
    if field == "read_count" and (new or 0) > max(old or 0, 1):
        return "reread"
    return "field"


def import_csv(conn, content: bytes, filename: str | None = None, imported_at: str | None = None) -> dict:
    sha = hashlib.sha256(content).hexdigest()
    dup = conn.execute("SELECT * FROM imports WHERE sha256 = ?", (sha,)).fetchone()
    if dup:
        return {"duplicate": True, "import": dict(dup)}

    books = parse_csv(content)
    if not books:
        raise ImportError_("The file contains no books")

    # local time, so the date part matches the calendar day you imported on
    now = imported_at or datetime.now().astimezone().isoformat(timespec="seconds")
    prev = conn.execute("SELECT imported_at FROM imports ORDER BY id DESC LIMIT 1").fetchone()
    prev_at = prev["imported_at"] if prev else None

    cur = conn.cursor()
    cur.execute(
        "INSERT INTO imports(imported_at, filename, sha256, row_count) VALUES (?, ?, ?, ?)",
        (now, filename, sha, len(books)),
    )
    import_id = cur.lastrowid
    existing = {r["book_id"]: dict(r) for r in cur.execute("SELECT * FROM books")}
    counts = {"added": 0, "updated": 0, "removed": 0, "unchanged": 0}
    events = []

    def event(book_id, kind, field=None, old=None, new=None):
        events.append((import_id, book_id, kind, field,
                       None if old is None else str(old), None if new is None else str(new)))

    seen = set()
    for b in books:
        bid = b["book_id"]
        if bid in seen:
            continue
        seen.add(bid)
        old = existing.get(bid)
        reading_now = b["exclusive_shelf"] == "currently-reading"

        if old is None:
            counts["added"] += 1
            event(bid, "added", "exclusive_shelf", None, b["exclusive_shelf"])
            started = (now, prev_at) if reading_now else (None, None)
            cols = FIELDS + ["raw", "first_seen_import", "last_seen_import", "started_at", "started_after"]
            vals = [b[f] for f in FIELDS] + [b["raw"], import_id, import_id, *started]
            cur.execute(f"INSERT INTO books({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", vals)
            continue

        changed = [f for f in FIELDS if f not in UNTRACKED and b[f] != old[f]]
        if old["removed"]:
            event(bid, "restored")
        for f in changed:
            event(bid, _event_kind(f, old[f], b[f]), f, old[f], b[f])

        updates = {f: b[f] for f in FIELDS}
        updates.update(raw=b["raw"], last_seen_import=import_id, removed=0)
        if reading_now and old["exclusive_shelf"] != "currently-reading":
            updates.update(started_at=now, started_after=prev_at)
        sets = ", ".join(f"{k} = ?" for k in updates)
        cur.execute(f"UPDATE books SET {sets} WHERE book_id = ?", [*updates.values(), bid])
        counts["updated" if changed or old["removed"] else "unchanged"] += 1

    for bid, old in existing.items():
        if bid not in seen and not old["removed"]:
            counts["removed"] += 1
            event(bid, "removed", "exclusive_shelf", old["exclusive_shelf"], None)
            cur.execute("UPDATE books SET removed = 1 WHERE book_id = ?", (bid,))

    cur.executemany(
        "INSERT INTO events(import_id, book_id, kind, field, old_value, new_value) VALUES (?, ?, ?, ?, ?, ?)",
        events,
    )
    unique, ids = [], set()
    for b in books:  # export order, first occurrence wins (same rule as the merge above)
        if b["book_id"] not in ids:
            ids.add(b["book_id"])
            unique.append(b)
    new_series = apply_derived(cur, unique)
    cur.execute(
        "UPDATE imports SET added = ?, updated = ?, removed = ?, unchanged = ? WHERE id = ?",
        (counts["added"], counts["updated"], counts["removed"], counts["unchanged"], import_id),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM imports WHERE id = ?", (import_id,)).fetchone()
    return {"duplicate": False, "import": dict(row), "first_import": prev_at is None, "new_series": new_series}


DERIVED = ["clean_title", "series_name", "series_position", "series_position_raw", "csv_row_index",
           "effective_date_read", "date_read_source"]


def apply_derived(cur, books: list[dict]) -> int:
    """Store parsed series / smart read dates for the books in this export, and track their series.

    Every series with a read or currently-reading book becomes a tracked_series row (kept forever, so
    mutes, manual Hardcover links and skipped releases survive re-imports). Returns how many are new.
    """
    goodreads.annotate(books)
    cur.executemany(
        f"UPDATE books SET {', '.join(f'{c} = ?' for c in DERIVED)} WHERE book_id = ?",
        [[b[c] for c in DERIVED] + [b["book_id"]] for b in books],
    )
    known = {r["normalized_key"]: r["id"] for r in cur.execute("SELECT id, normalized_key FROM tracked_series")}
    new = 0
    for b in books:
        if b["series_name"] and b["exclusive_shelf"] in ("read", "currently-reading"):
            key = goodreads.series_key(b["series_name"], b["author"] or "")
            if key not in known:
                cur.execute("INSERT INTO tracked_series (name, author, normalized_key) VALUES (?, ?, ?)",
                            (b["series_name"], b["author"] or "", key))
                known[key] = cur.lastrowid
                new += 1
    links = []
    for b in books:
        sid = known.get(goodreads.series_key(b["series_name"], b["author"] or "")) if b["series_name"] else None
        links.append((sid, b["book_id"]))
    cur.executemany("UPDATE books SET series_id = ? WHERE book_id = ?", links)
    return new
