"""The what's-next list: series (or single books) you want to read, joined with Hardcover, Goodreads and Audiobookshelf.

Wanted series live in tracked_series (source = 'want'), so the regular batched Hardcover sync covers them at no extra cost.
"""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import date
from difflib import SequenceMatcher

from . import abs as abs_, series
from .db import utc_now
from .goodreads import normalize_key, series_key, ws

EDITABLE = ("name", "author", "category", "desire", "status", "notes", "tags", "total_books", "is_complete", "source")


class Duplicate(ValueError):
    def __init__(self, row):
        super().__init__(f"“{row['name']}” is already on your list")
        self.id = row["id"]


# ============================================================ add / edit ======
def find_tracked(conn, name: str, author: str, hc_id: int | None = None) -> sqlite3.Row | None:
    if hc_id:
        r = conn.execute("""SELECT * FROM tracked_series WHERE hardcover_series_id = ?
                            ORDER BY source = 'want', id LIMIT 1""", (hc_id,)).fetchone()
        if r:
            return r
    r = conn.execute("SELECT * FROM tracked_series WHERE normalized_key = ?", (series_key(name, author),)).fetchone()
    if r and not (hc_id and r["hardcover_series_id"] not in (None, hc_id)):
        return r
    if hc_id:
        return None
    key = abs_.series_key(name)
    same = [t for t in conn.execute("SELECT * FROM tracked_series") if key in (abs_.series_key(t["name"]), abs_.series_key(t["hardcover_name"] or ""))
            and (not author or series._author_matches(author, t["author"]) or series._author_matches(author, t["hardcover_author"] or ""))]
    same = same or [t for t in conn.execute("SELECT * FROM tracked_series") if _misspelt(key, abs_.series_key(t["name"]))
                    and (not author or series._author_matches(author, t["author"]))]
    return same[0] if len({t["hardcover_series_id"] or -t["id"] for t in same}) == 1 else None


def _misspelt(a: str, b: str) -> bool:
    """'copper apocolpyse' ~ 'copper apocalypse': same number of words, each one close. Never '… 2' or '… uk edition'."""
    x, y = a.split(), b.split()
    return len(a) >= 8 and len(x) == len(y) and SequenceMatcher(None, a, b).ratio() >= .85 and all(
        p == q or (not p.isdigit() and not q.isdigit() and SequenceMatcher(None, p, q).ratio() >= .7) for p, q in zip(x, y))


def is_hidden(w) -> bool:
    """One dot means "not interested": kept, but out of the way until you give it more dots."""
    return w["desire"] < 2 and w["status"] in ("want", "waiting")


def add(conn, name: str, author: str = "", kind: str = "series", category=None, desire: int = 3, status: str = "want", notes=None, tags=None,
        total_books=None, is_complete=None, source=None, hardcover_series_id: int | None = None, hc_data: dict | None = None) -> int:
    """Add an entry. hc_data is the already-fetched Hardcover series (the caller does the network part outside the DB lock).

    A series we know nothing about is stored as 'pending'; the background sync matches it later.
    """
    name, author = ws(name), ws(author)
    if not name:
        raise ValueError("Name is required")
    sid = None
    if kind == "series":
        t = find_tracked(conn, name, author, hardcover_series_id)
        if t:
            sid = t["id"]
            author = author or t["hardcover_author"] or t["author"]
            dup = conn.execute("""SELECT w.* FROM want_list w JOIN tracked_series x ON x.id = w.series_id
                                  WHERE x.id = ? OR x.hardcover_series_id = ?""", (sid, t["hardcover_series_id"])).fetchone()
            if dup:
                raise Duplicate(dup)
    key = f"{kind}|{series_key(name, author)}"
    if dup := conn.execute("SELECT * FROM want_list WHERE normalized_key = ?", (key,)).fetchone():
        raise Duplicate(dup)
    if kind == "series" and sid is None:
        skey = series_key(name, author)
        if conn.execute("SELECT 1 FROM tracked_series WHERE normalized_key = ?", (skey,)).fetchone():
            skey += f"|hc{hardcover_series_id}"  # same name and author, different Hardcover series
        sid = conn.execute("INSERT INTO tracked_series (name, author, normalized_key, source) VALUES (?, ?, ?, 'want')",
                           (name, author, skey)).lastrowid
    now = utc_now()
    wid = conn.execute("""INSERT INTO want_list (kind, name, author, normalized_key, category, desire, status, notes, tags, total_books,
                            is_complete, source, series_id, added_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                       (kind, name, author, key, category or None, max(1, min(5, desire)), status, notes or None, tags or None, total_books,
                        is_complete, source, sid, now, now)).lastrowid
    if hc_data and sid is not None:
        series.link_series_data(conn, sid, hc_data)
    if sid is not None:  # books of this series already in your library carry genres: no need to ask Hardcover
        tally = Counter(g for r in conn.execute("""SELECT h.genres FROM hc_books h JOIN books b ON b.book_id = h.book_id
                                                   WHERE b.series_id = ? AND h.genres IS NOT NULL""", (sid,)) for g in json.loads(r[0]))
        conn.execute("UPDATE want_list SET category = ? WHERE id = ? AND category IS NULL",
                     (series.pick_category([g for g, _ in tally.most_common(5)]), wid))
    conn.commit()
    return wid


def update(conn, wid: int, changes: dict) -> None:
    row = conn.execute("SELECT * FROM want_list WHERE id = ?", (wid,)).fetchone()
    if not row:
        raise KeyError(wid)
    sets = {k: v for k, v in changes.items() if k in EDITABLE}
    for k in ("name", "author"):
        if k in sets:
            sets[k] = ws(sets[k])
    if "name" in sets and not sets["name"]:
        raise ValueError("Name is required")
    if "name" in sets or "author" in sets:
        sets["normalized_key"] = f"{row['kind']}|{series_key(sets.get('name', row['name']), sets.get('author', row['author']))}"
        if dup := conn.execute("SELECT * FROM want_list WHERE normalized_key = ? AND id != ?", (sets["normalized_key"], wid)).fetchone():
            raise Duplicate(dup)
    if "status" in sets and sets["status"] != row["status"]:
        sets["finished_at"] = utc_now() if sets["status"] == "done" else None
    if sets:
        sets["updated_at"] = utc_now()
        conn.execute(f"UPDATE want_list SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?", (*sets.values(), wid))
        if sets.get("author") and row["series_id"]:  # so matching, and a later Goodreads import, know the author too
            t = conn.execute("SELECT * FROM tracked_series WHERE id = ? AND source = 'want'", (row["series_id"],)).fetchone()
            key = t and series_key(t["name"], sets["author"])
            if t and not conn.execute("SELECT 1 FROM tracked_series WHERE normalized_key = ? AND id != ?", (key, t["id"])).fetchone():
                conn.execute("UPDATE tracked_series SET author = ?, normalized_key = ? WHERE id = ?", (sets["author"], key, t["id"]))
        conn.commit()


def relinked(conn, series_id: int, old_author: str, new_author: str) -> None:
    """A series now points to another one on Hardcover: take over its author, unless you typed a different one yourself."""
    for w in conn.execute("SELECT id, author FROM want_list WHERE series_id = ?", (series_id,)).fetchall():
        if new_author and w["author"] in ("", old_author):
            try:
                update(conn, w["id"], {"author": new_author})
            except Duplicate:
                pass


def remove(conn, wid: int) -> None:
    row = conn.execute("SELECT * FROM want_list WHERE id = ?", (wid,)).fetchone()
    if not row:
        raise KeyError(wid)
    conn.execute("DELETE FROM want_list WHERE id = ?", (wid,))
    # forget the series too, unless you've since started it (then the radar owns it)
    conn.execute("""DELETE FROM tracked_series WHERE id = ? AND source = 'want'
                    AND NOT EXISTS (SELECT 1 FROM books b WHERE b.series_id = tracked_series.id)""", (row["series_id"],))
    conn.commit()


# ================================================================== view ======
def _released(r, today: str) -> bool:
    if r["release_date"]:
        return r["release_date"] <= today
    return bool(r["release_year"] and r["release_year"] <= int(today[:4]))


def listing(conn, today: date | None = None) -> list[dict]:
    """Every entry with counts. All local data: no Hardcover or Audiobookshelf calls."""
    today_s = (today or date.today()).isoformat()
    shelf, reads = abs_.Shelf(conn), abs_.GoodreadsReads(conn)
    rels = defaultdict(list)
    for r in conn.execute("""SELECT r.* FROM series_releases r WHERE r.is_main_entry = 1 AND r.series_id IN (SELECT series_id FROM want_list)
                             ORDER BY r.position, r.users_count DESC"""):
        if not any(x["position"] == r["position"] for x in rels[r["series_id"]]):
            rels[r["series_id"]].append(r)
    out = [_entry(w, rels.get(w["series_id"], []), shelf, reads, today_s) for w in conn.execute(
        """SELECT w.*, t.name AS t_name, t.author AS t_author, t.hardcover_name, t.hardcover_author, t.hardcover_slug, t.hardcover_series_id,
                  t.is_completed, t.match_status, t.last_synced_at FROM want_list w LEFT JOIN tracked_series t ON t.id = w.series_id""")]
    return sorted(out, key=lambda e: (-e["score"], e["name"].lower()))


def _entry(w, rels, shelf: abs_.Shelf, reads: abs_.GoodreadsReads, today: str) -> dict:
    names = list(dict.fromkeys(n for n in (w["name"], w["t_name"], w["hardcover_name"]) if n))
    authors = list(dict.fromkeys(a for a in (w["author"], w["t_author"], w["hardcover_author"]) if a))
    if w["kind"] == "book":
        books = [{"position": None, "title": w["name"], "release_date": None, "released": True}]
        names = []
    else:
        books = [{"position": r["position"], "title": r["title"], "slug": r["slug"], "release_date": r["release_date"] or r["release_year"],
                  "released": _released(r, today), "undated": not r["release_date"] and not r["release_year"]} for r in rels]
    hits, extra = shelf.match_books(books, names, authors)
    # Hardcover often lacks dates for small-press books: go by your own count, what's downloaded, and later volumes
    out_to = max([b["position"] for i, b in enumerate(books) if b["position"] is not None and (b["released"] or i in hits)] + [w["total_books"] or 0])
    for i, b in enumerate(books):
        b["released"] = b["released"] or i in hits or bool(b.pop("undated", False) and b["position"] is not None and b["position"] <= out_to)
        b.pop("undated", None)
    if not books:  # nothing from Hardcover (yet): fall back to what's on Audiobookshelf
        for it, lo, hi in sorted(shelf.series_items(names, authors), key=lambda x: (x[1] is None, x[1] or 0)):
            if lo is None or not any(b["position"] == lo for b in books):
                hits[len(books)] = [it]
                books.append({"position": lo, "title": it["title"], "release_date": None, "released": True})
        extra = []
    for i, b in enumerate(books):
        items = hits.get(i, [])
        best = max(items, key=lambda it: (it["is_finished"], it["progress"]), default=None)
        single = [it for it in items if len(hits) == 1 or sum(it in h for h in hits.values()) == 1]
        b["downloaded"] = bool(items)
        b["item_id"] = best and best["item_id"]
        b["progress"] = round(best["progress"], 3) if best else 0
        b["read"] = bool(best and best["is_finished"]) or reads.has(b["title"], names, authors, b["position"])
        b["hours"] = round(single[0]["duration"] / 3600, 1) if single else None
    out = [b for b in books if b["released"]]
    left = [b for b in out if not b["read"]]
    read, have = len(out) - len(left), sum(b["downloaded"] for b in out)
    total = len(out) if (rels or w["kind"] == "book") else max(w["total_books"] or 0, len(out)) or None
    n_left = None if total is None else total - read
    missing = [{"position": b["position"], "title": b["title"]} for b in left if not b["downloaded"]]
    if total and total > len(out):  # not on Hardcover: only your count is known, so name the gaps by number where that's certain
        gaps = [n for n in range(1, total + 1) if n not in {b["position"] for b in out}]
        missing += [{"position": n, "title": None} for n in (gaps if len(gaps) == total - len(out) else [None] * (total - len(out)))]
    on_kindle = []
    if w["source"] == "kindle":  # you have these on Kindle/Audible: nothing to download
        missing, on_kindle = [], missing
    ready = sum(b["downloaded"] for b in left)
    nxt = left[0] if left else None
    if total is None:
        stage = "unknown"
    elif not n_left:
        stage = "caught_up"
    elif ready >= n_left:
        stage = "ready"          # everything left to read is downloaded
    elif w["source"] == "kindle":
        stage = "kindle"         # whatever isn't downloaded is on Kindle/Audible
    elif nxt and nxt["downloaded"]:
        stage = "partial"        # you can start, but will run out
    else:
        stage = "needed"
    complete = w["is_complete"] if w["is_complete"] is not None else w["is_completed"]
    score = w["desire"] * 10 + {"ready": 9, "kindle": 9, "partial": 5}.get(stage, 0) + (4 if read else 0) + (2 if complete else 0)
    return {"id": w["id"], "kind": w["kind"], "name": w["name"], "author": w["author"] or w["hardcover_author"] or "", "category": w["category"],
            "desire": w["desire"], "hidden": is_hidden(w), "status": w["status"], "notes": w["notes"], "tags": w["tags"], "added_at": w["added_at"], "finished_at": w["finished_at"],
            "is_complete": None if complete is None else bool(complete), "is_complete_overridden": w["is_complete"] is not None,
            "total_books": total, "manual_total": w["total_books"], "announced": len(books) - len(out), "read": read, "left": n_left, "downloaded": have,
            "ready": ready, "hours_ready": round(sum((b["hours"] or 0) * (1 - b["progress"]) for b in left if b["downloaded"]), 1),
            "source": w["source"], "missing": missing, "on_kindle": on_kindle, "next": nxt and {k: nxt[k] for k in ("position", "title", "downloaded", "progress")}, "stage": stage,
            "score": score, "unmatched_files": [it["title"] for it in extra], "books": books, "series_id": w["series_id"],
            "hardcover_series_id": w["hardcover_series_id"], "hardcover_name": w["hardcover_name"], "hardcover_slug": w["hardcover_slug"],
            "match_status": w["match_status"], "last_synced_at": w["last_synced_at"]}


def flag_downloaded(conn, entries: list[dict]) -> None:
    """Add 'downloaded' to radar entries (each has series_name, author, position, title)."""
    shelf, groups = abs_.Shelf(conn), defaultdict(list)
    for e in entries:
        groups[(e["series_name"], e["author"])].append(e)
    for (name, author), es in groups.items():
        hits, _ = shelf.match_books(es, [name], [author])
        for i, e in enumerate(es):
            e["downloaded"] = i in hits


def suggestions(conn) -> list[dict]:
    """Series you own on Audiobookshelf or shelved to-read on Goodreads, haven't started, and haven't listed."""
    listed = {abs_.series_key(n) for r in conn.execute("""SELECT w.name, t.name AS a, t.hardcover_name AS b FROM want_list w
                                                          LEFT JOIN tracked_series t ON t.id = w.series_id""") for n in r if n}
    started, tbr = set(), {}
    for r in conn.execute("SELECT series_name, author, exclusive_shelf FROM books WHERE removed = 0 AND series_name IS NOT NULL"):
        k = abs_.series_key(r["series_name"])
        if r["exclusive_shelf"] == "to-read":
            tbr.setdefault(k, {"name": r["series_name"], "author": r["author"] or "", "n": 0})["n"] += 1
        else:
            started.add(k)
    out = {}
    for g in abs_.library(conn)["series"]:
        k = abs_.series_key(g["name"])
        if k in listed or k in started or g["read"] or g["listening"]:
            continue
        out[k] = {"name": g["name"], "author": g["author"], "library": g["library"], "downloaded": g["have"], "hours": g["hours"],
                  "to_read_shelf": tbr.get(k, {}).get("n", 0)}
    for k, t in tbr.items():
        if k not in out and k not in listed and k not in started:
            out[k] = {"name": t["name"], "author": t["author"], "library": None, "downloaded": 0, "hours": 0, "to_read_shelf": t["n"]}
    return sorted(out.values(), key=lambda s: (-(s["to_read_shelf"] > 0) - (s["downloaded"] > 0), -s["downloaded"], s["name"].lower()))


def local_matches(conn, q: str) -> list[dict]:
    """Series we already know about, for type-ahead (no API calls)."""
    k = normalize_key(q)
    if len(k) < 2:
        return []
    out = {}
    listed = {r["series_id"]: r for r in conn.execute("SELECT id, series_id, status, desire FROM want_list WHERE series_id IS NOT NULL")}
    entry = lambda w: {"listed": w is not None, "want_id": w and w["id"], "status": w and w["status"], "hidden": w is not None and is_hidden(w)}
    for t in conn.execute("SELECT * FROM tracked_series ORDER BY LOWER(name)"):
        name, author = t["hardcover_name"] or t["name"], t["hardcover_author"] or t["author"]
        if k in normalize_key(f"{name} {t['name']} {author}"):
            out[abs_.series_key(name)] = {"name": name, "author": author, "hardcover_series_id": t["hardcover_series_id"], "source": "tracked",
                                          **entry(listed.get(t["id"]))}
    for w in conn.execute("SELECT * FROM want_list"):  # including done, dropped and hidden
        if k in normalize_key(f"{w['name']} {w['author']}") and not any(o.get("want_id") == w["id"] for o in out.values()):
            out[f"want {w['id']}"] = {"name": w["name"], "author": w["author"], "hardcover_series_id": None, "source": w["kind"], **entry(w)}
    for s in suggestions(conn):
        if k in normalize_key(f"{s['name']} {s['author']}"):
            out.setdefault(abs_.series_key(s["name"]), {"name": s["name"], "author": s["author"], "hardcover_series_id": None, **entry(None),
                                                        "source": "audiobookshelf" if s["downloaded"] else "goodreads to-read"})
    return list(out.values())[:12]


# =========================================================== spreadsheet ======
HEADERS = {
    "name": ("series", "series name", "name", "title", "book", "book series"),
    "author": ("author", "authors", "writer"),
    "category": ("category", "catagory", "genre", "type"),
    "total_books": ("books", "of books", "number of books", "num books", "book count", "total books", "no of books", "count", "total"),
    "is_complete": ("complete", "completed", "series complete", "is complete", "is it complete", "finished", "complete or not", "series completed", "series status"),
    "desire": ("desire", "priority", "interest", "want", "rank", "desire to read", "score", "rating"),
    "status": ("status", "my status", "read status"),
    "notes": ("notes", "note", "comments", "comment", "details", "description"),
    "tags": ("relationship types", "types of relationships", "relationships", "tags"),
}
YES = {"y", "yes", "true", "x", "1", "complete", "completed", "finished", "done", "✓", "✔", "✅"}
NO = {"n", "no", "false", "0", "ongoing", "incomplete", "in progress", "not complete", "unfinished"}


def parse_sheet(text: str) -> dict:
    """Rows from a CSV file or cells pasted from a spreadsheet. Returns {rows, mapped, ignored}."""
    text = text.lstrip("\ufeff").strip("\r\n")
    first = text.split("\n", 1)[0]
    grid = [r for r in csv.reader(io.StringIO(text), delimiter="\t" if "\t" in first else ",") if any(c.strip() for c in r)]
    if not grid:
        raise ValueError("Nothing to import")
    cols, ignored = {}, []
    for i, h in enumerate(grid[0]):
        k = normalize_key(h)
        k = "types of relationships" if k.startswith("types of relationsh") else k  # whatever else the title goes on to say
        field = next((f for f, names in HEADERS.items() if k in names and f not in cols), None)
        if field:
            cols[field] = i
        elif h.strip():
            ignored.append(h.strip())
    if "name" not in cols:
        raise ValueError(f"The first row needs a Series (or Name / Title) column. Found: {', '.join(c for c in grid[0] if c.strip())}")
    rows, index = [], {}
    for r in grid[1:]:
        get = lambda f: ws(r[cols[f]]) if f in cols and cols[f] < len(r) else ""
        if not get("name"):
            continue
        num = lambda s: float(m.group()) if (m := re.search(r"\d+(?:\.\d+)?", s)) else None
        row = {"name": get("name"), "author": get("author"), "category": get("category") or None, "notes": get("notes") or None, "tags": get("tags") or None}
        if n := num(get("total_books")):
            row["total_books"] = int(n)
        done = get("is_complete").lower()
        st = get("status").lower()
        if "is_complete" not in cols and st in YES | NO - {"0", "1"} and st not in ("done", "finished"):
            done = st  # a "Status" column that is about the series, not about you
        if done in YES:
            row["is_complete"] = 1
        elif done in NO:
            row["is_complete"] = 0
        row["status"] = {"reading": "reading", "in progress": "reading", "read": "done", "done": "done", "finished": "done",
                         "complete": "done" if done != st else "want", "dropped": "dropped", "dnf": "dropped"}.get(
                             st, "waiting" if st.startswith("waiting") else "want")
        # free-form remarks ("First one is on audible") are worth keeping; download states come live from Audiobookshelf
        if row["status"] == "want" and st and st != done and not re.match(r"want|staged|downloaded|to read|not started", st):
            row["notes"] = f"{row['notes'] or ''} ({get('status')})".strip()
        d = get("desire").lower()
        if d in ("complete", "completed", "done"):  # one column too far to the right
            row["status"] = "done"
        n = num(d)
        row["desire"] = {"high": 5, "medium": 3, "med": 3, "low": 1}.get(d) or (max(1, min(5, round(n / 2 if n > 5 else n))) if n else 3)
        key = series_key(row["name"], row["author"])
        if key in index:  # listed twice: keep the first, fill its gaps from the second
            first = index[key]
            for k, v in row.items():
                if first.get(k) in (None, "") or (k == "status" and first[k] == "want") or (k == "desire" and first[k] == 3):
                    first[k] = v
            continue
        index[key] = row
        rows.append(row)
    return {"rows": rows, "mapped": {f: grid[0][i].strip() for f, i in cols.items()}, "ignored": ignored}


def import_rows(conn, rows: list[dict]) -> dict:
    added, skipped = [], []
    for r in rows:
        try:
            add(conn, **r)
            added.append(r["name"])
        except Duplicate:
            skipped.append(r["name"])
    return {"added": added, "already_listed": skipped}
