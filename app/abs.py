"""Audiobookshelf: API client, local mirror, matching to series/books, and the "almost finished" clean-up.

Reads never touch Audiobookshelf directly except sync(): everything else works from the abs_items mirror. The only
writes are finish() and undo_finish(), and both re-read live progress first.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import Counter, defaultdict
from datetime import datetime
from functools import lru_cache

from . import hardcover
from .db import log_event, set_setting, utc_now
from .goodreads import normalize_key, parse_position_range, roman_to_int, strip_article
from .series import _author_matches, _title_matches, numbers_compatible

DEFAULT_THRESHOLD = .85


class AbsError(RuntimeError):
    pass


def load_config() -> dict | None:
    """ABS_URL / ABS_API_TOKEN / ABS_LIBRARIES from the environment or the project's .env. None if not configured."""
    env = {}
    for p in hardcover.ENV_FILES:
        if p.is_file():
            for line in p.read_text(encoding="utf-8").splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    env.setdefault(k.strip(), v)
    get = lambda k: (os.environ.get(k) or env.get(k) or "").strip().strip("\"'")
    if not get("ABS_URL") or not get("ABS_API_TOKEN"):
        return None
    return {"url": get("ABS_URL").rstrip("/"), "token": get("ABS_API_TOKEN"),
            "libraries": [x.strip().lower() for x in get("ABS_LIBRARIES").split(",") if x.strip()]}


class AbsClient:
    def __init__(self, config: dict | None = None):
        self.config = config or load_config()
        if not self.config:
            raise AbsError("Audiobookshelf isn't configured. Put ABS_URL and ABS_API_TOKEN in .env.")

    def _call(self, method: str, path: str, body=None):
        req = urllib.request.Request(self.config["url"] + path, method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Authorization": f"Bearer {self.config['token']}",
                                              "Content-Type": "application/json", "User-Agent": "bookstats/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            hint = " (check ABS_API_TOKEN)" if e.code in (401, 403) else ""
            raise AbsError(f"Audiobookshelf HTTP {e.code}{hint}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise AbsError(f"Can't reach Audiobookshelf: {getattr(e, 'reason', e)}") from e
        try:
            return json.loads(raw)
        except ValueError:
            return None  # plain "OK"

    def item(self, item_id: str) -> dict:
        return self._call("GET", f"/api/items/{urllib.parse.quote(item_id, safe='')}")

    def cover(self, item_id: str, width: int = 240) -> tuple[bytes, str]:
        req = urllib.request.Request(f"{self.config['url']}/api/items/{urllib.parse.quote(item_id, safe='')}/cover?width={width}",
                                     headers={"Authorization": f"Bearer {self.config['token']}", "User-Agent": "bookstats/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read(), r.headers.get_content_type()
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise AbsError(f"No cover: {getattr(e, 'reason', e)}") from e

    def libraries(self) -> list[dict]:
        want = self.config["libraries"]
        return [x for x in self._call("GET", "/api/libraries")["libraries"] if x["mediaType"] == "book"
                and (not want or x["id"].lower() in want or x["name"].lower() in want)]

    def items(self, library_id: str) -> list[dict]:
        return self._call("GET", f"/api/libraries/{library_id}/items?limit=0")["results"]

    def series(self, library_id: str) -> list[dict]:
        out, page = [], 0
        while True:
            r = self._call("GET", f"/api/libraries/{library_id}/series?limit=500&page={page}&minified=1")
            out += r["results"]
            page += 1
            if not r["results"] or len(out) >= r["total"]:
                return out

    def progress(self) -> dict[str, dict]:
        """Your listening progress by library item id (books only)."""
        return {p["libraryItemId"]: p for p in self._call("GET", "/api/me").get("mediaProgress") or []
                if p.get("libraryItemId") and not p.get("episodeId")}

    def update_progress(self, updates: list[dict]) -> None:
        self._call("PATCH", "/api/me/progress/batch/update", updates)


# ================================================================= mirror ======
def _series_of(item: dict, names: list[str]) -> list[dict]:
    """[{name, seq}] — names come from the series listing (exact), numbers from the item's "Name #3" text."""
    text = item["media"]["metadata"].get("seriesName") or ""
    if not names and text:
        names = [re.sub(r"\s+#[\d.\-–]+$", "", text)]
    out = []
    for n in names:
        m = re.search(re.escape(n) + r"\s+#([\d.]+(?:\s*[-–]\s*[\d.]+)?)", text)
        out.append({"name": n, "seq": m.group(1) if m else None})
    return out


def _progress_cols(p: dict | None) -> tuple:
    p = p or {}
    fin = bool(p.get("isFinished"))
    return (1.0 if fin else float(p.get("progress") or 0), float(p.get("currentTime") or 0), int(fin),
            p.get("lastUpdate"), p.get("finishedAt"), p.get("startedAt"))


def sync(conn, client: AbsClient | None = None) -> dict:
    """Rebuild the local mirror. A handful of requests, all to your own server."""
    client = client or AbsClient()
    progress, rows, libs = client.progress(), [], client.libraries()
    for lib in libs:
        names = defaultdict(list)
        for s in client.series(lib["id"]):
            for b in s.get("books") or []:
                names[b["id"]].append(s["name"])
        for it in client.items(lib["id"]):
            media, md = it["media"], it["media"]["metadata"]
            rows.append((it["id"], lib["id"], lib["name"], md.get("title") or it.get("relPath") or "?", md.get("authorName") or "",
                         json.dumps(_series_of(it, names[it["id"]])), media.get("duration") or 0, media.get("size") or it.get("size") or 0,
                         it.get("addedAt"), int(bool(it.get("isMissing"))), *_progress_cols(progress.get(it["id"]))))
    with conn:  # all or nothing: a failed sync above leaves the old mirror in place
        conn.execute("DELETE FROM abs_items")
        conn.executemany(f"""INSERT INTO abs_items (item_id, library_id, library_name, title, author, series, duration, size, added_at,
                             is_missing, progress, position, is_finished, last_played, finished_at, started_at) VALUES ({','.join('?' * 16)})""", rows)
    set_setting(conn, "abs_last_sync", utc_now())
    return {"items": len(rows), "libraries": [x["name"] for x in libs]}


# =============================================================== matching ======
def series_key(name: str) -> str:
    k = re.sub(r"(?<=\S)\s+book \d+\b.*$", "", strip_article(normalize_key(name)))  # "Garden Path, Book 01 - A Quiet Season"
    return re.sub(r"\s+(?:series|saga|trilogy)$", "", k)


def _series_keys(name: str, author: str) -> set[str]:
    """Keys to file an Audiobookshelf series under; "Walter D. Finch (Harbor Lights)" is also just Harbor Lights."""
    keys = {series_key(name)}
    if (m := re.match(r"^(.+?)\s*\((.+)\)$", name)) and _author_matches(m.group(1), author):
        keys.add(series_key(m.group(2)))
    return keys


GENERIC_SUBTITLE = re.compile(r"^an? .*\b(?:epic|litrpg|fantasy|adventure|harem|novel|gamelit|isekai|series)$")


@lru_cache(maxsize=20000)
def _segments(title: str) -> tuple[str, ...]:
    """'Liveship Traders 01 - Ship of Magic (Unabridged)' -> whole title first, then its parts, normalised."""
    t = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", title or "")
    parts = [normalize_key(p) for p in re.split(r"\s[-–]\s|:", t)]
    return tuple(dict.fromkeys(p for p in (normalize_key(t), *parts) if p))


@lru_cache(maxsize=20000)
def derive_position(title: str, series_name: str) -> tuple[float | None, float | None]:
    """Volume number(s) from a title, for files whose series number was never filled in."""
    t = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", title or "")
    key, whole = series_key(series_name), strip_article(normalize_key(t))
    m = re.search(r"(?:\b(?:books?|volumes?|vols?\.?)\s*|\s)(\d{1,3})\s*[-–]\s*(\d{1,3})(?!\d)", t, re.I)
    if m and int(m.group(1)) < int(m.group(2)):
        return float(m.group(1)), float(m.group(2))
    segs = _segments(title)
    if whole == key or (len(segs) == 3 and strip_article(segs[1]) == key and GENERIC_SUBTITLE.match(segs[2])):
        return 1.0, 1.0  # "Mark of the Fool" or "Mark of the Fool: A Progression Fantasy Epic"
    if key and (m := re.search(rf"\b{re.escape(key)}(?: (?:series|saga|trilogy))?(?: (?:book|volume|vol|part))? (\d{{1,3}})\b", whole)):
        return float(m.group(1)), float(m.group(1))
    if m := re.search(r"\b(?:book|volume|vol|part) (\d{1,3}|[ivxl]+)\b", whole):
        n = int(m.group(1)) if m.group(1).isdigit() else roman_to_int(m.group(1))
        return (float(n), float(n)) if n else (None, None)
    if m := re.search(r" (\d{1,2})$", _segments(title)[-1] if _segments(title) else ""):
        return float(m.group(1)), float(m.group(1))
    return None, None


def title_hit(item_title: str, title: str, series_names=()) -> bool:
    """The item's title, or one ' - ' / ':' part of it, is exactly this book's title."""
    want = strip_article(normalize_key(re.sub(r"\([^)]*\)", " ", title or "")))
    segs = [strip_article(s) for s in _segments(item_title)]
    if not want or not segs:
        return False
    if want in (segs[0], re.sub(r"^\d{1,2} ", "", segs[0])):  # "06 Tongue Eater"
        return True
    # "Series: Some Later Book" is not book one, even when book one is named after the series
    return len(want) >= 4 and want in segs and series_key(want) not in {series_key(n) for n in series_names}


class Shelf:
    """The Audiobookshelf mirror, indexed for matching."""

    def __init__(self, conn, library: str | None = None):
        self.items = [dict(r) for r in conn.execute(
            "SELECT * FROM abs_items WHERE is_missing = 0 AND (? IS NULL OR library_id = ? OR library_name = ?)", (library,) * 3)]
        self.by_series, self.by_token = defaultdict(list), defaultdict(list)
        for it in self.items:
            it["series"] = json.loads(it["series"])
            for k in {k for s in it["series"] for k in _series_keys(s["name"], it["author"])}:
                self.by_series[k].append(it)
            for tok in {t for t in normalize_key(it["author"]).split() if len(t) > 1}:
                self.by_token[tok].append(it)

    def by_author(self, authors: list[str]) -> list[dict]:
        seen = {}
        for a in authors:
            for tok in {t for t in normalize_key(a).split() if len(t) > 1}:
                for it in self.by_token.get(tok, []):
                    if it["item_id"] not in seen and _author_matches(a, it["author"]):
                        seen[it["item_id"]] = it
        return list(seen.values())

    def series_items(self, names: list[str], authors: list[str]) -> list[tuple[dict, float | None, float | None]]:
        """Items belonging to a series, with the volume numbers they cover."""
        authors = [a for a in authors if a]
        keys = {series_key(n): n for n in names if n and series_key(n)}
        out = {}
        for key, name in keys.items():
            for it in self.by_series.get(key, []):
                if authors and it["author"] and not any(_author_matches(a, it["author"]) for a in authors):
                    continue
                seq = next((s["seq"] for s in it["series"] if key in _series_keys(s["name"], it["author"])), None)
                lo, hi = parse_position_range(seq)
                if lo is None:
                    lo, hi = derive_position(it["title"], name)
                out[it["item_id"]] = (it, lo, hi)
            for it in self.by_author(authors):  # files with no series set: "Keeper of Elmwood 3"
                if it["item_id"] in out or it["series"]:
                    continue
                if re.match(rf"(?:the |a |an )?{re.escape(key)}(?: |$)", _segments(it["title"])[0] if _segments(it["title"]) else ""):
                    lo, hi = derive_position(it["title"], name)
                    if lo is not None:
                        out[it["item_id"]] = (it, lo, hi)
        return list(out.values())

    def match_books(self, books: list[dict], names: list[str], authors: list[str]) -> tuple[dict[int, list[dict]], list[dict]]:
        """books: [{position, title}] in one series. Returns ({index in books: [items]}, series items matching none)."""
        hits, used = defaultdict(list), set()
        items = self.series_items(names, authors)
        by_author = None

        def take(i, it):
            hits[i].append(it)
            used.add(it["item_id"])

        for i, b in enumerate(books):  # 1. volume number
            if b["position"] is not None:
                for it, lo, hi in items:
                    if lo is not None and lo <= b["position"] <= hi and (lo == hi or float(b["position"]).is_integer()):
                        take(i, it)
        for i, b in enumerate(books):  # 2. title, for series files without a usable number
            if not hits[i]:
                for it, lo, _ in items:
                    if it["item_id"] not in used and (title_hit(it["title"], b["title"], names) or (
                            lo is None and _title_matches(b["title"], it["title"])
                            and numbers_compatible(b["title"], b["position"], it["title"]))):
                        take(i, it)
        for i, b in enumerate(books):  # 3. exact title by the same author, filed under no or another series
            if not hits[i] and any(authors):
                by_author = self.by_author([a for a in authors if a]) if by_author is None else by_author
                for it in by_author:
                    if it["item_id"] not in used and title_hit(it["title"], b["title"], names):
                        take(i, it)
        return {i: h for i, h in hits.items() if h}, [it for it, _, _ in items if it["item_id"] not in used]


class GoodreadsReads:
    """Which books Goodreads says you've read, looked up by series + number or by title + author."""

    def __init__(self, conn, shelves=("read",)):
        self.by_series, self.by_token = defaultdict(list), defaultdict(list)
        for r in conn.execute(f"""SELECT book_id, title, clean_title, author, series_name, series_position, series_position_raw, exclusive_shelf
                                 FROM books WHERE removed = 0 AND exclusive_shelf IN ({','.join('?' * len(shelves))})""", shelves):
            b = dict(r)
            if b["series_name"]:
                self.by_series[series_key(b["series_name"])].append(b)
            for tok in {t for t in normalize_key(b["author"]).split() if len(t) > 1}:
                self.by_token[tok].append(b)

    def has(self, *args) -> bool:
        return self.find(*args) is not None

    def find(self, title: str, names: list[str], authors: list[str], lo: float | None, hi: float | None = None) -> dict | None:
        authors = [a for a in authors if a]
        hi = lo if hi is None else hi
        ok = lambda b: not authors or any(_author_matches(a, b["author"] or "") for a in authors)
        for n in names if lo is not None else []:
            key, spans = series_key(n or ""), []
            for b in self.by_series.get(key, []):
                blo, bhi = parse_position_range(b["series_position_raw"])
                if blo is None:
                    blo = bhi = b["series_position"]
                # a long series name is proof enough when the author uses a pen name (Shirtaloon / Travis Deverell)
                if blo is not None and (ok(b) or len(key.split()) >= 4):
                    spans.append((blo, bhi, b))
            need = [float(x) for x in range(int(lo), int(hi) + 1)] if hi > lo else [lo]
            if spans and all(any(s <= x <= e for s, e, _ in spans) for x in need):
                return next(b for s, e, b in spans if s <= need[0] <= e)
        seen = set()
        for a in authors:
            for tok in {t for t in normalize_key(a).split() if len(t) > 1}:
                for b in self.by_token.get(tok, []):
                    if id(b) in seen:
                        continue
                    seen.add(id(b))
                    if None not in (lo, b["series_position"]) and lo != b["series_position"]:
                        continue
                    main = (b["clean_title"] or b["title"]).split(":")[0]  # "The Iron Baker 12: King of Loaves"
                    if ok(b) and (title_hit(title, b["clean_title"] or b["title"], names) or (re.search(r"\d", main) and title_hit(title, main, names))):
                        return b
        return None


# =========================================================== library page ======
def library(conn, library_id: str | None = None) -> dict:
    """Everything on Audiobookshelf, grouped by series, with what you've finished there or on Goodreads."""
    shelf, reads = Shelf(conn, library_id), GoodreadsReads(conn)
    totals = _known_totals(conn)
    groups, singles = {}, []
    for it in shelf.items:
        s = it["series"][0] if it["series"] else None
        lo = hi = None
        if s:
            lo, hi = parse_position_range(s["seq"])
            if lo is None:
                lo, hi = derive_position(it["title"], s["name"])
        book = {"item_id": it["item_id"], "title": it["title"], "author": it["author"], "library": it["library_name"],
                "position": lo, "position_end": hi, "hours": round(it["duration"] / 3600, 1), "added_at": it["added_at"],
                "progress": round(it["progress"], 3), "last_played": it["last_played"], "finished": bool(it["is_finished"]),
                "read": bool(it["is_finished"]) or reads.has(it["title"], [s["name"]] if s else [], [it["author"]], lo, hi)}
        book["hours_left"] = 0 if book["read"] else round(max(0, it["duration"] * (1 - it["progress"])) / 3600, 1)
        if not s:
            singles.append(book)
            continue
        g = groups.setdefault((series_key(s["name"]), it["library_name"]), {"name": s["name"], "author": it["author"],
                                                                             "library": it["library_name"], "books": []})
        g["books"].append(book)
    out = []
    for (key, _), g in groups.items():
        bs = g["books"] = sorted(g["books"], key=lambda b: (b["position"] is None, b["position"] or 0, b["title"]))
        known = next((t for t in totals.get(key, []) if _author_matches(t["author"], g["author"])), None)
        g.update(have=len(bs), read=sum(b["read"] for b in bs), listening=sum(0 < b["progress"] < 1 and not b["read"] for b in bs),
                 hours=round(sum(b["hours"] for b in bs), 1), hours_left=round(sum(b["hours_left"] for b in bs), 1),
                 released=known and known["released"], is_complete=known and known["is_completed"],
                 last_played=max((b["last_played"] or 0 for b in bs), default=0) or None)
        g["left"] = g["have"] - g["read"]
        out.append(g)
    every = singles + [b for g in out for b in g["books"]]
    libs = [dict(r) for r in conn.execute("""SELECT library_id AS id, library_name AS name, COUNT(*) AS items FROM abs_items
                                             WHERE is_missing = 0 GROUP BY library_id ORDER BY items DESC""")]
    return {"libraries": libs, "series": sorted(out, key=lambda g: g["name"].lower()),
            "standalone": sorted(singles, key=lambda b: b["title"].lower()),
            "totals": {"books": len(every), "series": len(out), "read": sum(b["read"] for b in every),
                       "read_elsewhere": sum(b["read"] and not b["finished"] for b in every),
                       "listening": sum(0 < b["progress"] < 1 and not b["read"] for b in every),
                       "unread": sum(not b["read"] for b in every),
                       "hours": round(sum(b["hours"] for b in every)), "hours_left": round(sum(b["hours_left"] for b in every)),
                       "missing_files": conn.execute("SELECT COUNT(*) FROM abs_items WHERE is_missing = 1").fetchone()[0]}}


def _known_totals(conn) -> dict[str, list[dict]]:
    """Released main-series book counts for every series we already have from Hardcover (no API calls)."""
    out = defaultdict(list)
    for r in conn.execute("""SELECT t.name, t.hardcover_name, COALESCE(NULLIF(t.hardcover_author, ''), t.author) AS author, t.is_completed,
                               COUNT(DISTINCT CASE WHEN r.is_main_entry AND (r.release_date <= date('now') OR (r.release_date IS NULL
                                 AND r.release_year <= CAST(strftime('%Y', 'now') AS INTEGER))) THEN r.position END) AS released
                             FROM tracked_series t JOIN series_releases r ON r.series_id = t.id GROUP BY t.id"""):
        for k in {series_key(r["name"]), series_key(r["hardcover_name"] or r["name"])}:
            out[k].append(dict(r))
    return out


# ======================================== finished here, not on Goodreads ======
BULK_DAY = 8  # this many books "finished" on one day means they were ticked off in bulk, not read that day


def missing_on_goodreads(conn) -> list[dict]:
    """Books finished on Audiobookshelf that your latest Goodreads export doesn't have as read, newest first."""
    reads, other = GoodreadsReads(conn), GoodreadsReads(conn, shelves=("to-read", "currently-reading"))
    handled = {r[0] for r in conn.execute("SELECT item_id FROM goodreads_handled")}
    rows = [dict(r) for r in conn.execute("SELECT * FROM abs_items WHERE is_finished = 1")]
    day = lambda ms: datetime.fromtimestamp(ms / 1000).date().isoformat() if ms else None
    per_day = Counter(day(r["finished_at"]) for r in rows)
    out, seen = [], set()
    for r in sorted(rows, key=lambda r: r["finished_at"] or 0, reverse=True):
        ser = json.loads(r["series"])
        lo = hi = None
        if ser:
            lo, hi = parse_position_range(ser[0]["seq"])
            if lo is None:
                lo, hi = derive_position(r["title"], ser[0]["name"])
        names, key = [s["name"] for s in ser], (series_key(ser[0]["name"]), lo) if ser and lo else (r["title"], r["author"])
        if key in seen or reads.has(r["title"], names, [r["author"]], lo, hi):
            continue
        seen.add(key)
        gr = other.find(r["title"], names, [r["author"]], lo, hi)
        finished = day(r["finished_at"])
        bulk = per_day[finished] >= BULK_DAY
        title = re.sub(r"\s*\((?:un)?abridged\)", "", r["title"], flags=re.I)
        out.append({"item_id": r["item_id"], "title": title, "author": r["author"], "library": r["library_name"],
                    "series": names[0] if names else None, "position": lo, "finished": finished, "started": day(r["started_at"]),
                    "date_reliable": bool(finished) and not bulk, "goodreads_shelf": gr and gr["exclusive_shelf"], "handled": r["item_id"] in handled,
                    "goodreads_url": f"https://www.goodreads.com/book/show/{gr['book_id']}" if gr else
                    "https://www.goodreads.com/search?q=" + urllib.parse.quote_plus(f"{_segments(title)[0]} {r['author'].split(',')[0]}")})
    return out


# ================================================== finish almost-done books ======
def finish_plan(conn, client: AbsClient, threshold: float = DEFAULT_THRESHOLD) -> list[dict]:
    """Books more than `threshold` listened but not marked finished, from live progress. Changes nothing."""
    items = {r["item_id"]: r for r in conn.execute("SELECT item_id, title, author, library_name, duration FROM abs_items")}
    out = []
    for iid, p in client.progress().items():
        done = float(p.get("progress") or 0)
        if p.get("isFinished") or done <= threshold or iid not in items:
            continue
        length = p.get("duration") or items[iid]["duration"]
        out.append({"item_id": iid, "title": items[iid]["title"], "author": items[iid]["author"], "library": items[iid]["library_name"],
                    "progress": round(done, 4), "position": p.get("currentTime") or 0, "last_played": p.get("lastUpdate"),
                    "minutes_left": round(max(0, length - (p.get("currentTime") or 0)) / 60)})
    return sorted(out, key=lambda b: b["progress"])


def finish(conn, client: AbsClient, threshold: float = DEFAULT_THRESHOLD, item_ids: list[str] | None = None) -> dict:
    """Mark those books finished, dated to when you last played them, and log the old positions for undo."""
    todo = [b for b in finish_plan(conn, client, threshold) if item_ids is None or b["item_id"] in set(item_ids)]
    if not todo:
        return {"batch": None, "finished": [], "failed": []}
    batch = uuid.uuid4().hex[:12]
    with conn:  # written first: if the connection drops halfway, undo still knows every old position
        conn.executemany("""INSERT INTO abs_finish_log (batch, item_id, title, progress, position, last_played, applied_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?)""",
                         [(batch, b["item_id"], b["title"], b["progress"], b["position"], b["last_played"], utc_now()) for b in todo])
    client.update_progress([{"libraryItemId": b["item_id"], "isFinished": True,
                             **({"finishedAt": b["last_played"]} if b["last_played"] else {})} for b in todo])
    live = _refresh_progress(conn, client, [b["item_id"] for b in todo])  # the batch call hides per-book errors, so check
    ok = [b for b in todo if (live.get(b["item_id"]) or {}).get("isFinished")]
    failed = [b for b in todo if b not in ok]
    with conn:
        conn.executemany("DELETE FROM abs_finish_log WHERE batch = ? AND item_id = ?", [(batch, b["item_id"]) for b in failed])
    log_event(conn, "audiobookshelf", f"Marked {len(ok)} books over {threshold:.0%} as finished"
                                      + (f"; {len(failed)} failed" if failed else ""))
    return {"batch": batch, "finished": ok, "failed": failed}


def last_batch(conn) -> dict | None:
    r = conn.execute("""SELECT batch, applied_at, COUNT(*) AS books FROM abs_finish_log WHERE undone = 0
                        GROUP BY batch ORDER BY MAX(id) DESC LIMIT 1""").fetchone()
    return dict(r) if r else None


def undo_finish(conn, client: AbsClient, batch: str) -> dict:
    """Put a batch back to unfinished at the positions it had. Books you've since un-finished yourself are left alone."""
    rows = conn.execute("SELECT * FROM abs_finish_log WHERE batch = ? AND undone = 0", (batch,)).fetchall()
    live = client.progress()
    rows = [r for r in rows if (live.get(r["item_id"]) or {}).get("isFinished")]
    updates = []
    for r in rows:  # un-finishing resets the position to 0, so a second update puts it back
        updates.append({"libraryItemId": r["item_id"], "isFinished": False})
        updates.append({"libraryItemId": r["item_id"], "currentTime": r["position"], "progress": r["progress"],
                        **({"lastUpdate": r["last_played"]} if r["last_played"] else {})})
    if updates:
        client.update_progress(updates)
        _refresh_progress(conn, client, [r["item_id"] for r in rows])
    with conn:
        conn.execute("UPDATE abs_finish_log SET undone = 1 WHERE batch = ?", (batch,))
    log_event(conn, "audiobookshelf", f"Undid marking {len(rows)} books as finished")
    return {"restored": len(rows)}


def _refresh_progress(conn, client: AbsClient, ids: list[str]) -> dict:
    live = client.progress()
    with conn:
        conn.executemany("""UPDATE abs_items SET progress = ?, position = ?, is_finished = ?, last_played = ?, finished_at = ?, started_at = ?
                            WHERE item_id = ?""", [(*_progress_cols(live.get(i)), i) for i in ids])
    return live
