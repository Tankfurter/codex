"""Hardcover matching + release sync, book enrichment, author watch, and the unread-release radar.

The matching/radar logic is ported from new_book_finder/sync.py, now reading the shared `books` table.
Background jobs use their own sqlite connection and commit in small steps, so the UI stays responsive.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from datetime import date, timedelta
from typing import Any, Callable

from .db import get_setting, log_event, set_setting, utc_now
from .goodreads import normalize_key, parse_position_range, roman_to_int, strip_article
from .hardcover import HardcoverClient, top_tags

Progress = Callable[[str], None]
BOX_SET_RE = re.compile(r"\b(box\s*set|omnibus|collection|books?\s+\d+\s*[-–]\s*\d+|boxed set)\b", re.I)
GAME_RE = re.compile(r"roleplaying|\brpg\b|adventure for the|coloring book|calendar|art of|companion|summary|study guide", re.I)
# Translations show up as separate books with few readers; announced books naturally have few readers too.
MIN_READERS_RELEASED, MIN_READERS_UPCOMING = 15, 2
NEW_DAYS = 14  # a release first seen this recently gets a "new" badge


# =============================================================== matching ======
def _author_matches(a: str, b: str) -> bool:
    if not a or not b:
        return False
    a1, a2 = normalize_key(a), normalize_key(b)
    if a1 == a2 or a1 in a2 or a2 in a1:
        return True
    t1 = {t for t in a1.split() if len(t) > 1}
    t2 = {t for t in a2.split() if len(t) > 1}
    if not t1 or not t2:
        return False
    if a1.split()[-1] == a2.split()[-1] and len(a1.split()[-1]) >= 3:
        return True
    if SequenceMatcher(None, a1, a2).ratio() >= .8:  # Sclazi / Scalzi, Whiteknight / Knight
        return True
    return len(t1 & t2) >= min(2, len(t1))


def _score_series(gr_name: str, gr_author: str, doc: dict) -> float:
    hc_name = doc.get("name") or ""
    hc_author = doc.get("author_name") or ((doc.get("author") or {}).get("name") if isinstance(doc.get("author"), dict) else "") or ""
    count = int(doc.get("primary_books_count") or doc.get("books_count") or 0)
    if count == 0:
        return -10.0
    n1, n2 = strip_article(normalize_key(gr_name)), strip_article(normalize_key(hc_name))
    if not n1 or not n2:
        return -5.0
    penalty = sum(40.0 for noise in ("graphic novel", "omnibus", "box set", "season ", "anthology")
                  if noise in hc_name.lower() and noise not in gr_name.lower())
    if n1 == n2:
        score = 100.0
    elif n1 in n2 or n2 in n1:
        # one shared word proves little ("Harvest" is not "Harvest Road") unless it stands alone: "Lighthouse (Evan Cole)"
        parts = {strip_article(normalize_key(p)) for name in (gr_name, hc_name) for p in re.split(r"[:()]", name)[:2]}
        short, long_ = sorted((n1, n2), key=len)
        score = 65.0 if " " in short or (short in parts and re.search(r"[:(]", gr_name + hc_name)) else 25.0
    else:
        w1, w2 = set(n1.split()), set(n2.split())
        overlap = len(w1 & w2) / max(len(w1 | w2), 1)
        if overlap < .5:
            return -5.0
        score = overlap * 60
    score += 50 if _author_matches(gr_author, hc_author) else (-25 if hc_author and gr_author else 0)
    return score + min(count, 25) * .4 - penalty


def series_candidates(client: HardcoverClient, name: str, author: str) -> list[dict]:
    """Scored Hardcover series candidates, best first (for the manual-link picker)."""
    seen, out = set(), []
    for q in dict.fromkeys((f"{name} {author}".strip(), name)):
        if any(c["score"] >= 95 for c in out):
            break  # already a confident match: save the second call
        for d in client.search_series(q, per_page=8):
            if not d.get("id") or d["id"] in seen:
                continue
            seen.add(d["id"])
            out.append({"id": int(d["id"]), "name": d.get("name"), "slug": d.get("slug"),
                        "author": d.get("author_name") or "", "books": d.get("primary_books_count") or d.get("books_count"),
                        "score": round(_score_series(name, author, d), 1)})
    return sorted(out, key=lambda c: -c["score"])


def _find_series(client: HardcoverClient, conn, row) -> dict | None:
    name, author = row["name"], row["author"]
    best, best_score = None, 0.0
    for q, threshold in (((f"{name} {author}", 95.0), (name, 85.0)) if author else ((name, 85.0),)):
        for d in client.search_series(q, per_page=8):
            sc = _score_series(name, author, d)
            if sc > best_score:
                best, best_score = d, sc
        if best and best_score >= threshold:
            return best
    # Fall back to looking up one of your books in the series and following its series links.
    sample = conn.execute("""SELECT clean_title, author FROM books WHERE series_id = ? AND removed = 0
                             AND exclusive_shelf IN ('read', 'currently-reading')
                             ORDER BY COALESCE(series_position, 999) LIMIT 1""", (row["id"],)).fetchone()
    if sample:
        for hit in client.search_books(f"{sample['clean_title']} {sample['author']}", per_page=4):
            if not hit.get("id"):
                continue
            for link in client.fetch_book_series_links(int(hit["id"])):
                s = link.get("series") or {}
                if not s.get("id"):
                    continue
                doc = {"id": s["id"], "name": s.get("name"), "slug": s.get("slug"),
                       "author_name": (s.get("author") or {}).get("name") or "",
                       "books_count": s.get("books_count") or 0, "primary_books_count": s.get("primary_books_count") or 0}
                sc = _score_series(name, author, doc)
                if sc >= 45 and sc > best_score:
                    best, best_score = doc, sc
            if best and best_score >= 45:
                return best
    return best if best_score >= 80 else None


def _match_in_batches(client: HardcoverClient, rows, report: Progress) -> tuple[dict[int, dict], set[int]]:
    """Match many series with five searches per API call: name + author first, then name alone for what's left.
    Returns (confident hits, ids that were searched without one)."""
    hits, misses, best = {}, set(), {}
    for queries, threshold in ((lambda r: f"{r['name']} {r['author']}", 95.0), (lambda r: r["name"], 80.0)):
        todo = [r for r in rows if r["id"] not in hits]
        for start in range(0, len(todo), 5):
            chunk = todo[start:start + 5]
            report(f"Matching series {len(hits)}/{len(rows)}")
            try:
                results = client.search_series_many([queries(r) for r in chunk])
            except Exception as e:  # noqa: BLE001 - these fall back to one at a time
                report(f"Batch search failed: {e}")
                continue
            for r, docs in zip(chunk, results):
                for d in docs:
                    if d.get("id") and (sc := _score_series(r["name"], r["author"], d)) > best.get(r["id"], (0, None))[0]:
                        best[r["id"]] = (sc, d)
                if best.get(r["id"], (0, None))[0] >= threshold:
                    hits[r["id"]] = best[r["id"]][1]
                elif threshold == 80.0:
                    misses.add(r["id"])
    return hits, misses


# Series that are only here because you gave them one dot (hidden, not interested): never spend Hardcover calls on these.
HIDDEN_ONLY = """(source = 'want' AND id IN (SELECT series_id FROM want_list WHERE desire = 1 AND status IN ('want', 'waiting'))
                   AND id NOT IN (SELECT series_id FROM books WHERE removed = 0 AND series_id IS NOT NULL))"""


def match_series(conn, client: HardcoverClient, retry_unmatched=False, report: Progress = print) -> tuple[int, int]:
    statuses = ("pending", "unmatched") if retry_unmatched else ("pending",)
    rows = conn.execute(f"SELECT * FROM tracked_series WHERE muted = 0 AND NOT {HIDDEN_ONLY} AND match_status IN ({','.join('?' * len(statuses))}) "
                        "ORDER BY id", statuses).fetchall()
    matched = unmatched = 0
    known, misses = _match_in_batches(client, rows, report) if len(rows) > 1 else ({}, set())
    has_books = {r[0] for r in conn.execute("SELECT DISTINCT series_id FROM books WHERE removed = 0 AND series_id IS NOT NULL")}
    for i, row in enumerate(rows, 1):
        report(f"Matching series {i}/{len(rows)}: {row['name']}")
        try:
            hit = known.get(row["id"])
            if not hit and (row["id"] not in misses or row["id"] in has_books):  # one of your books may lead to the series
                hit = _find_series(client, conn, row)
        except Exception as e:  # noqa: BLE001 - one bad series shouldn't stop the sync
            report(f"Error matching {row['name']}: {e}")
            continue
        if hit:
            conn.execute("""UPDATE tracked_series SET hardcover_series_id = ?, hardcover_name = ?, hardcover_slug = ?,
                            hardcover_author = ?, match_status = 'matched' WHERE id = ?""",
                         (int(hit["id"]), hit.get("name"), hit.get("slug"), hit.get("author_name") or "", row["id"]))
            matched += 1
        else:
            conn.execute("UPDATE tracked_series SET match_status = 'unmatched' WHERE id = ?", (row["id"],))
            unmatched += 1
        conn.commit()
    return matched, unmatched


def link_series(conn, client: HardcoverClient, series_id: int, hc_id: int) -> dict:
    batch = client.fetch_series_batch([hc_id], tags=True)
    if not batch:
        raise ValueError(f"Hardcover series {hc_id} not found")
    link_series_data(conn, series_id, batch[0])
    return batch[0]


def link_series_data(conn, series_id: int, s: dict) -> None:
    """link_series, for series data that has already been fetched."""
    conn.execute("""UPDATE tracked_series SET hardcover_series_id = ?, hardcover_name = ?, hardcover_slug = ?,
                    hardcover_author = ?, match_status = 'manual' WHERE id = ?""",
                 (int(s["id"]), s.get("name"), s.get("slug"), (s.get("author") or {}).get("name") or "", series_id))
    conn.execute("DELETE FROM series_releases WHERE series_id = ?", (series_id,))  # old match's books
    _store_series(conn, s, [series_id])
    conn.commit()


# ============================================================ release sync ======
# The specific label says more than "Fantasy" when a series has both.
SPECIFIC_GENRES = ("LitRPG", "GameLit", "Progression Fantasy", "Cultivation", "Urban Fantasy", "Epic Fantasy", "Dark Fantasy",
                   "Space Opera", "Military Science Fiction", "Cozy Fantasy")


def _category(sdata: dict) -> str | None:
    """A genre label for a series, from its most-read book (only when tags were fetched)."""
    books = [bs["book"] for bs in sdata.get("book_series") or [] if (bs.get("book") or {}).get("cached_tags")]
    if not books:
        return None
    return pick_category(top_tags(max(books, key=lambda b: int(b.get("users_count") or 0))["cached_tags"], "Genre", 5))


def pick_category(genres: list[str]) -> str | None:
    return next((g for g in genres if g in SPECIFIC_GENRES), genres[0] if genres else None)


def due_series(conn, force=False, today: date | None = None) -> dict[int, list[int]]:
    """Hardcover series id -> local ids that need refetching.

    Release lists change slowly, so: a series with a book due in the next 60 days (or just out) is checked daily, other
    ongoing series every 3 days, finished ones monthly. Series only on the what's-next list stop once dropped or hidden.
    """
    today = today or date.today()
    soon = {r[0] for r in conn.execute("SELECT DISTINCT series_id FROM series_releases WHERE release_date BETWEEN ? AND ?",
                                       ((today - timedelta(days=7)).isoformat(), (today + timedelta(days=60)).isoformat()))}
    due, groups = set(), defaultdict(list)
    for r in conn.execute("""SELECT t.id, t.hardcover_series_id AS hc, t.is_completed, t.last_synced_at FROM tracked_series t
                             WHERE t.muted = 0 AND t.match_status IN ('matched', 'manual') AND t.hardcover_series_id IS NOT NULL
                             AND (t.source != 'want' OR EXISTS (SELECT 1 FROM books b WHERE b.series_id = t.id AND b.removed = 0)
                                  OR EXISTS (SELECT 1 FROM want_list w WHERE w.series_id = t.id AND w.status != 'dropped' AND NOT (w.desire = 1 AND w.status IN ('want', 'waiting'))))"""):
        groups[int(r["hc"])].append(int(r["id"]))
        every = 1 if r["id"] in soon else 30 if r["is_completed"] else 3
        if force or not r["last_synced_at"] or r["last_synced_at"][:10] <= (today - timedelta(days=every)).isoformat():
            due.add(int(r["hc"]))
    return {hc: ids for hc, ids in groups.items() if hc in due}


def _store_series(conn, sdata: dict, local_ids: list[int]) -> int:
    now = utc_now()
    completed = sdata.get("is_completed")
    hc_author = (sdata.get("author") or {}).get("name") or ""
    by_pos: dict[tuple, dict] = {}
    for bs in sdata.get("book_series") or []:
        book = bs.get("book") or {}
        if not book.get("id") or not book.get("title"):
            continue
        pos = float(bs["position"]) if bs.get("position") is not None else None
        details = str(bs.get("details") or (bs.get("position") if bs.get("position") is not None else ""))
        if re.match(r"^\d+\s*[-–]\s*\d+$", details.strip()):
            continue  # "1-3" box sets that slipped past the compilation flag
        key = (pos, "") if pos is not None else (None, normalize_key(book["title"]))
        if key not in by_pos or int(book.get("users_count") or 0) > int(by_pos[key]["book"].get("users_count") or 0):
            by_pos[key] = {"pos": pos, "details": details, "book": book}
    n = 0
    category = _category(sdata)
    for sid in local_ids:
        if category:
            conn.execute("UPDATE want_list SET category = ? WHERE series_id = ? AND category IS NULL", (category, sid))
        if completed:  # Hardcover now says it's finished: a "not complete" you noted earlier is out of date
            conn.execute("""UPDATE want_list SET is_complete = NULL WHERE series_id = ? AND is_complete = 0
                            AND EXISTS (SELECT 1 FROM tracked_series t WHERE t.id = ? AND COALESCE(t.is_completed, 0) = 0)""", (sid, sid))
        conn.execute("""UPDATE tracked_series SET hardcover_name = COALESCE(?, hardcover_name),
                        hardcover_slug = COALESCE(?, hardcover_slug),
                        hardcover_author = CASE WHEN ? != '' THEN ? ELSE hardcover_author END,
                        is_completed = ?, last_synced_at = ? WHERE id = ?""",
                     (sdata.get("name"), sdata.get("slug"), hc_author, hc_author,
                      None if completed is None else int(bool(completed)), now, sid))
        for it in by_pos.values():
            b, pos = it["book"], it["pos"]
            conn.execute("""INSERT INTO series_releases (series_id, hardcover_book_id, title, slug, position, position_raw,
                              release_date, release_year, users_count, is_main_entry, first_seen_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(series_id, hardcover_book_id) DO UPDATE SET title = excluded.title,
                              slug = excluded.slug, position = excluded.position, position_raw = excluded.position_raw,
                              release_date = excluded.release_date, release_year = excluded.release_year,
                              users_count = excluded.users_count, is_main_entry = excluded.is_main_entry""",
                         (sid, int(b["id"]), b["title"], b.get("slug"), pos, it["details"], b.get("release_date"),
                          b.get("release_year"), int(b.get("users_count") or 0),
                          int(pos is not None and pos >= 1 and float(pos).is_integer()), now))
            n += 1
    return n


def sync_releases(conn, client: HardcoverClient, report: Progress = print, force=False) -> tuple[int, int]:
    hc_to_local = due_series(conn, force)
    no_category = {r[0] for r in conn.execute("SELECT series_id FROM want_list WHERE category IS NULL AND series_id IS NOT NULL")}
    # series that still need a category go first, so as few batches as possible carry the heavier tags
    ids = sorted(hc_to_local, key=lambda h: no_category.isdisjoint(hc_to_local[h]))
    total = 0
    for start in range(0, len(ids), 20):
        report(f"Fetching releases {start + 1}–{min(start + 20, len(ids))} of {len(ids)} series")
        chunk = ids[start:start + 20]
        tags = any(not no_category.isdisjoint(hc_to_local[h]) for h in chunk)
        for sdata in client.fetch_series_batch(chunk, tags):
            total += _store_series(conn, sdata, hc_to_local.get(int(sdata["id"]), []))
        conn.commit()
    return len(ids), total


# =========================================================== enrichment =========
def _title_matches(t1: str, t2: str) -> bool:
    n1, n2 = normalize_key(t1), normalize_key(t2)
    if not n1 or not n2:
        return False
    return n1 == n2 or (len(n1) >= 8 and len(n2) >= 8 and (n1 in n2 or n2 in n1))


def _numbers(title: str) -> set[int]:
    """Numbers in a title, counting Roman numerals after Volume/Book/Part or of 2+ letters (not the word 'I')."""
    toks = normalize_key(title).split()
    out = set()
    for i, t in enumerate(toks):
        if t.isdigit():
            out.add(int(t))
        elif (len(t) >= 2 or (i and toks[i - 1] in ("volume", "vol", "book", "part"))) and (r := roman_to_int(t)):
            out.add(r)
    return out


def numbers_compatible(gr_title: str, position: float | None, hc_title: str) -> bool:
    """'Mending Clockmakers' (#1) is not 'Mending Clockmakers 3'; 'Volume VI' (#6) is 'Volume 6: Book 6'."""
    mine = _numbers(gr_title)
    allowed = mine | ({int(position)} if position is not None and float(position).is_integer() else set())
    return _numbers(hc_title) <= allowed and mine <= _numbers(hc_title) | allowed


def same_book_title(t1: str, t2: str, position: float | None = None) -> bool:
    return _title_matches(t1, t2) and numbers_compatible(t1, position, t2)


def _store_enrichment(conn, gr_id: str, hc: dict | None, method: str) -> None:
    if hc is None:
        conn.execute("""INSERT OR REPLACE INTO hc_books (book_id, hc_book_id, match_method, fetched_at)
                        VALUES (?, NULL, 'none', ?)""", (gr_id, utc_now()))
        return
    authors = [c["author"]["id"] for c in hc.get("contributions") or []
               if c.get("author") and c.get("contribution") in (None, "Author")]
    for c in hc.get("contributions") or []:
        if c.get("author") and c.get("contribution") in (None, "Author"):
            conn.execute("INSERT INTO hc_authors (author_id, name) VALUES (?, ?) ON CONFLICT(author_id) DO UPDATE SET name = excluded.name",
                         (c["author"]["id"], c["author"]["name"]))
    conn.execute("""INSERT OR REPLACE INTO hc_books (book_id, hc_book_id, match_method, hc_title, hc_slug, rating,
                      ratings_count, pages, release_date, genres, moods, author_ids, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                 (gr_id, hc["id"], method, hc.get("title"), hc.get("slug"),
                  round(hc["rating"], 3) if hc.get("rating") else None, hc.get("ratings_count"), hc.get("pages"),
                  hc.get("release_date"), json.dumps(top_tags(hc.get("cached_tags"), "Genre", 6)),
                  json.dumps(top_tags(hc.get("cached_tags"), "Mood", 4)), json.dumps(authors), utc_now()))


def _pick_search_hit(hits: list[dict], title: str, author: str, position: float | None = None) -> int | None:
    best, best_score = None, 0
    for h in hits:
        if not h.get("id"):
            continue
        names = h.get("author_names") or []
        if not any(_author_matches(author, n) for n in names):
            continue
        if not (_title_matches(title, h.get("title") or "") or
                any(_title_matches(title, t) for t in h.get("alternative_titles") or [])):
            continue
        if not numbers_compatible(title, position, h.get("title") or ""):
            continue
        score = 1 + int(h.get("users_count") or 0)
        if score > best_score:
            best, best_score = int(h["id"]), score
    return best


def enrich_books(conn, client: HardcoverClient, report: Progress = print, max_searches: int = 400) -> dict:
    """Match library books to Hardcover (ISBN first, then title+author search) and store genres/moods/ratings.

    Books are looked up once; misses are remembered (match_method 'none') and retried after 60 days.
    """
    stale = (date.today() - timedelta(days=60)).isoformat()
    # Re-check title-search matches with the current (strict) title rule; drop bad ones so they're retried.
    bad = [r["book_id"] for r in conn.execute("""SELECT h.book_id, h.hc_title, b.clean_title, b.title, b.series_position
                                                FROM hc_books h JOIN books b ON b.book_id = h.book_id
                                                WHERE h.match_method = 'search'""")
           if not numbers_compatible(r["clean_title"] or r["title"], r["series_position"], r["hc_title"] or "")]
    conn.executemany("DELETE FROM hc_books WHERE book_id = ?", [(b,) for b in bad])
    conn.commit()
    todo = conn.execute("""SELECT b.book_id, b.clean_title, b.title, b.author, b.isbn, b.isbn13, b.series_position FROM books b
                           LEFT JOIN hc_books h ON h.book_id = b.book_id
                           WHERE b.removed = 0 AND (h.book_id IS NULL OR (h.hc_book_id IS NULL AND h.fetched_at < ?))
                           ORDER BY CASE b.exclusive_shelf WHEN 'currently-reading' THEN 0 WHEN 'read' THEN 1 ELSE 2 END,
                                    COALESCE(b.effective_date_read, b.date_added) DESC""", (stale,)).fetchall()
    stats = Counter()
    # ---- 1. ISBN batches
    with_isbn = [b for b in todo if b["isbn13"] or b["isbn"]]
    for start in range(0, len(with_isbn), 50):
        chunk = with_isbn[start:start + 50]
        report(f"Matching books by ISBN {start + 1}–{start + len(chunk)} of {len(with_isbn)}")
        eds = client.editions_by_isbn([b["isbn13"] for b in chunk if b["isbn13"]], [b["isbn"] for b in chunk if b["isbn"]])
        by13 = {e["isbn_13"]: e["book"] for e in eds if e.get("isbn_13") and e.get("book")}
        by10 = {e["isbn_10"]: e["book"] for e in eds if e.get("isbn_10") and e.get("book")}
        for b in chunk:
            hc = by13.get(b["isbn13"]) or by10.get(b["isbn"])
            if hc:
                _store_enrichment(conn, b["book_id"], hc, "isbn")
                stats["isbn"] += 1
        conn.commit()
    done = {r["book_id"] for r in conn.execute("SELECT book_id FROM hc_books WHERE hc_book_id IS NOT NULL")}
    # ---- 2. title + author search, details fetched in batches
    rest = [b for b in todo if b["book_id"] not in done][:max_searches]
    pending: dict[int, list[str]] = defaultdict(list)

    def flush():
        if not pending:
            return
        for hc in client.books_by_ids(list(pending)):
            for gid in pending.pop(hc["id"], []):
                _store_enrichment(conn, gid, hc, "search")
                stats["search"] += 1
        for ids in pending.values():  # ids Hardcover didn't return
            for gid in ids:
                _store_enrichment(conn, gid, None, "none")
        pending.clear()
        conn.commit()

    for i, b in enumerate(rest, 1):
        if i % 10 == 1:
            report(f"Searching Hardcover for books {i}–{min(i + 9, len(rest))} of {len(rest)} without an ISBN match")
        title = b["clean_title"] or b["title"]
        try:
            hit = _pick_search_hit(client.search_books(f"{title} {b['author'] or ''}", per_page=6), title, b["author"] or "",
                                   b["series_position"])
        except Exception as e:  # noqa: BLE001
            report(f"Search failed for {title}: {e}")
            continue
        if hit:
            pending[hit].append(b["book_id"])
        else:
            _store_enrichment(conn, b["book_id"], None, "none")
            stats["none"] += 1
        if len(pending) >= 40:
            flush()
    flush()
    stats["remaining"] = max(0, len(todo) - len(with_isbn) - max_searches) if len(todo) > max_searches else 0
    return dict(stats)


# ========================================================== author watch ========
def watched_authors(conn) -> list[dict]:
    """Authors with 2+ read books, or any book you rated 4+ — by Hardcover author id."""
    rows = conn.execute("""SELECT h.author_ids, b.my_rating FROM hc_books h JOIN books b ON b.book_id = h.book_id
                           WHERE b.removed = 0 AND b.exclusive_shelf IN ('read', 'currently-reading')
                           AND h.author_ids IS NOT NULL""").fetchall()
    count, loved = Counter(), set()
    for r in rows:
        for a in json.loads(r["author_ids"] or "[]")[:2]:
            count[a] += 1
            if (r["my_rating"] or 0) >= 4:
                loved.add(a)
    names = {r["author_id"]: (r["name"], r["muted"]) for r in conn.execute("SELECT * FROM hc_authors")}
    return [{"id": a, "name": names.get(a, ("?", 0))[0], "books": n, "muted": bool(names.get(a, ("", 0))[1])}
            for a, n in count.most_common() if (n >= 2 or a in loved)]


def sync_author_releases(conn, client: HardcoverClient, report: Progress = print) -> int:
    authors = [a["id"] for a in watched_authors(conn) if not a["muted"]]
    since = date.today().year - 1
    now = utc_now()
    n = 0
    for start in range(0, len(authors), 25):
        report(f"Checking new books by your authors {start + 1}–{min(start + 25, len(authors))} of {len(authors)}")
        for b in client.author_books(authors[start:start + 25], since):
            if BOX_SET_RE.search(b["title"] or "") or GAME_RE.search(b["title"] or ""):
                continue
            aid = next((c["author_id"] for c in b.get("contributions") or [] if c["author_id"] in authors), None)
            if aid is None:
                continue
            ser = (b.get("book_series") or [{}])[0] if b.get("book_series") else {}
            conn.execute("""INSERT INTO author_releases (hc_book_id, author_id, title, slug, release_date, release_year,
                              users_count, series_name, position, first_seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(hc_book_id) DO UPDATE SET title = excluded.title, slug = excluded.slug,
                              release_date = excluded.release_date, release_year = excluded.release_year,
                              users_count = excluded.users_count, series_name = excluded.series_name,
                              position = excluded.position""",
                         (b["id"], aid, b["title"], b.get("slug"), b.get("release_date"), b.get("release_year"),
                          int(b.get("users_count") or 0), (ser.get("series") or {}).get("name"), ser.get("position"), now))
            n += 1
        conn.commit()
    return n


# ============================================================== full sync =======
def run_sync(conn, retry_unmatched=False, enrich=True, report: Progress = print, force=False) -> dict:
    """force refetches everything; otherwise only what is due (see due_series; author watch is weekly)."""
    client = HardcoverClient()
    out: dict[str, Any] = {}
    out["matched"], out["unmatched"] = match_series(conn, client, retry_unmatched, report)
    out["series"], out["releases"] = sync_releases(conn, client, report, force)
    if enrich:
        try:
            out["enriched"] = enrich_books(conn, client, report)
        except Exception as e:  # noqa: BLE001 - enrichment is a bonus; keep the release sync
            out["enrich_error"] = str(e)
        try:
            week_ago = (date.today() - timedelta(days=7)).isoformat()
            new_books = sum(out.get("enriched", {}).get(k, 0) for k in ("isbn", "search"))
            if force or new_books or (get_setting(conn, "last_author_sync") or "")[:10] <= week_ago:
                out["author_releases"] = sync_author_releases(conn, client, report)
                set_setting(conn, "last_author_sync", utc_now())
        except Exception as e:  # noqa: BLE001
            out["author_error"] = str(e)
    e = out.get("enriched") or {}
    out["summary"] = (f"Synced {out['series']} series ({out['releases']} releases); newly matched {out['matched']}, "
                      f"unmatched {out['unmatched']}"
                      + (f"; enriched {e.get('isbn', 0) + e.get('search', 0)} books" if e else "")
                      + (f"; {out['author_releases']} author releases checked" if "author_releases" in out else "")
                      + f" · {client.requests} API calls.")
    log_event(conn, "sync", out["summary"])
    set_setting(conn, "last_sync", utc_now())
    return out


# ================================================================== radar ======
def build_radar(conn, include_extras: bool | None = None, today: date | None = None) -> dict:
    """Out Now (unread), Upcoming, Caught Up, Unmatched, Muted, per-series status and Up Next."""
    today = today or date.today()
    today_s, year = today.isoformat(), today.year
    new_cutoff = (today - timedelta(days=NEW_DAYS)).isoformat()
    out_now, upcoming, caught_up, unmatched, muted, status = [], [], [], [], [], []

    all_series = conn.execute("SELECT * FROM tracked_series ORDER BY LOWER(name)").fetchall()
    by_series: dict[int, list] = defaultdict(list)
    by_author: dict[str, list] = defaultdict(list)
    for b in conn.execute("""SELECT book_id, title, clean_title, author, exclusive_shelf, series_id, series_position,
                             series_position_raw, effective_date_read FROM books WHERE removed = 0"""):
        if b["series_id"] is not None:
            by_series[b["series_id"]].append(b)
        by_author[normalize_key(b["author"])].append(b)

    def highest(books) -> float:
        vals = [hi for b in books for _, hi in [parse_position_range(b["series_position_raw"])] if hi is not None]
        vals += [float(b["series_position"]) for b in books if b["series_position"] is not None]
        return max(vals, default=0.0)

    groups: dict[int, list] = defaultdict(list)
    for s in all_series:
        books = by_series.get(s["id"], [])
        rd = [b for b in books if b["exclusive_shelf"] in ("read", "currently-reading")]
        summary = {"series_id": s["id"], "name": s["hardcover_name"] or s["name"], "goodreads_name": s["name"],
                   "author": s["author"], "hardcover_series_id": s["hardcover_series_id"],
                   "hardcover_slug": s["hardcover_slug"], "is_completed": s["is_completed"],
                   "match_status": s["match_status"], "muted": bool(s["muted"]),
                   "read_count": sum(1 for b in books if b["exclusive_shelf"] == "read"), "highest_read": highest(rd)}
        if s["source"] == "want" and not rd:
            continue  # wanted but not started: that's the what's-next list's job, not the radar's
        if s["muted"]:
            muted.append(summary)
        elif s["match_status"] not in ("matched", "manual") or not s["hardcover_series_id"]:
            unmatched.append(summary)
        else:
            groups[int(s["hardcover_series_id"])].append(s)

    for hc_id, group in groups.items():
        # Goodreads spelling/pseudonym duplicates of one Hardcover series merge into one entry.
        group.sort(key=lambda r: len(by_series.get(r["id"], [])), reverse=True)
        s, ids = group[0], [r["id"] for r in group]
        books, author_books, seen = [], [], set()
        for r in group:
            books += by_series.get(r["id"], [])
            if (ak := normalize_key(r["author"])) not in seen:
                seen.add(ak)
                author_books += by_author.get(ak, [])
        read = [b for b in books if b["exclusive_shelf"] == "read"]
        cr = [b for b in books if b["exclusive_shelf"] == "currently-reading"]
        tbr = [b for b in books if b["exclusive_shelf"] == "to-read"]
        positions, ranges = set(), []
        for b in read + cr:
            lo, hi = parse_position_range(b["series_position_raw"])
            if lo is not None and hi is not None:
                (positions.add(lo) if lo == hi else ranges.append((lo, hi)))
            elif b["series_position"] is not None:
                positions.add(float(b["series_position"]))
        high = max(list(positions) + [hi for _, hi in ranges], default=0.0)
        last_read = max((b["effective_date_read"] for b in read if b["effective_date_read"]), default=None)
        name = s["hardcover_name"] or s["name"]
        show_extras = include_extras if include_extras is not None else any(r["include_extras"] for r in group)

        rels = conn.execute(f"""SELECT * FROM series_releases WHERE series_id IN ({','.join('?' * len(ids))})
                                ORDER BY CASE WHEN series_id = ? THEN 0 ELSE 1 END""", (*ids, s["id"])).fetchall()
        uniq, dismissed = {}, set()
        for r in rels:
            if r["dismissed"]:
                dismissed.add(r["hardcover_book_id"])
            uniq.setdefault(r["hardcover_book_id"], r)
        rels = sorted(uniq.values(), key=lambda r: (r["position"] if r["position"] is not None else 9999, r["release_date"] or "9999"))

        def released(r) -> bool:
            return bool((r["release_date"] and r["release_date"] <= today_s) or
                        (not r["release_date"] and r["release_year"] and r["release_year"] <= year))
        max_released = max((float(r["position"]) for r in rels if released(r) and r["position"] is not None), default=0.0)

        unread_out = unread_up = 0
        next_release = None
        for r in rels:
            if not show_extras and not r["is_main_entry"]:
                continue
            pos, title = r["position"], r["title"]
            is_read = pos is not None and (pos in positions or any(lo <= pos <= hi for lo, hi in ranges))
            is_read = is_read or any(_title_matches(b["clean_title"] or b["title"], title) for b in read)
            is_read = is_read or any(b["exclusive_shelf"] == "read" and _title_matches(b["clean_title"] or b["title"], title)
                                     for b in author_books)
            is_cr = any((pos is not None and b["series_position"] == pos) or _title_matches(b["clean_title"] or b["title"], title) for b in cr)
            if r["hardcover_book_id"] in dismissed or is_read or is_cr:
                continue
            on_tbr = any((pos is not None and b["series_position"] == pos) or _title_matches(b["clean_title"] or b["title"], title) for b in tbr)
            if r["release_date"]:
                is_up = r["release_date"] > today_s
            elif r["release_year"]:
                is_up = r["release_year"] > year
            else:
                is_up = pos is not None and pos > max_released
            entry = {"release_id": r["id"], "series_id": s["id"], "series_name": name, "series_slug": s["hardcover_slug"],
                     "author": s["hardcover_author"] or s["author"], "title": title, "book_slug": r["slug"],
                     "position": pos, "position_raw": r["position_raw"] or (f"{pos:g}" if pos is not None else "?"),
                     "release_date": r["release_date"], "release_year": r["release_year"],
                     "is_main_entry": bool(r["is_main_entry"]), "on_to_read": on_tbr, "highest_read": high,
                     "users_count": r["users_count"], "last_read": last_read,
                     "is_new": bool(r["first_seen_at"] and r["first_seen_at"][:10] >= new_cutoff and not r["dismissed"]),
                     "is_next": pos is not None and high > 0 and pos == min((x["position"] for x in rels if x["position"] is not None and x["position"] > high and x["is_main_entry"]), default=None)}
            if is_up:
                upcoming.append(entry)
                unread_up += 1
                if next_release is None or (entry["release_date"] or "9999") < (next_release["release_date"] or "9999"):
                    next_release = entry
            else:
                out_now.append(entry)
                unread_out += 1

        main_released = sum(1 for r in rels if r["is_main_entry"] and released(r))
        summary = {"series_id": s["id"], "name": name, "goodreads_name": s["name"], "author": s["hardcover_author"] or s["author"],
                   "hardcover_series_id": hc_id, "hardcover_slug": s["hardcover_slug"], "is_completed": s["is_completed"],
                   "match_status": s["match_status"], "muted": False, "read_count": len(read), "reading": len(cr),
                   "include_extras": any(r["include_extras"] for r in group),
                   "highest_read": high, "released": main_released, "unread_out": unread_out, "unread_upcoming": unread_up,
                   "last_read": last_read, "next_release": next_release and (next_release["release_date"] or str(next_release["release_year"] or "TBA"))}
        summary["state"] = ("reading" if cr else "behind" if unread_out else
                            "finished" if s["is_completed"] else "waiting" if unread_up else "caught up")
        status.append(summary)
        if not unread_out:  # nothing released left to read (the next one may already be announced)
            caught_up.append(summary)

    out_now.sort(key=lambda x: (x["release_date"] or f"{x['release_year'] or 0:04d}-00-00", x["series_name"].lower(), -(x["position"] or 0)), reverse=True)
    upcoming.sort(key=lambda x: (x["release_date"] or (f"{x['release_year']:04d}-12-31" if x["release_year"] else "9999-12-31"),
                                 x["series_name"].lower(), x["position"] or 9999))
    # Up next: the next volume of series you've been reading, most recently active first.
    up_next = sorted((e for e in out_now if e["is_next"] and e["is_main_entry"]), key=lambda e: e["last_read"] or "", reverse=True)
    return {"today": today_s, "out_now": out_now, "upcoming": upcoming, "caught_up": caught_up, "unmatched": unmatched,
            "muted": muted, "status": sorted(status, key=lambda s: s["last_read"] or "", reverse=True), "up_next": up_next}


def discover(conn, today: date | None = None) -> dict:
    """New and upcoming books by authors you read, minus what's in your library or already on the radar."""
    today = today or date.today()
    today_s = today.isoformat()
    year_ago = (today - timedelta(days=365)).isoformat()
    lib_titles = defaultdict(list)
    for b in conn.execute("SELECT clean_title, title, author FROM books WHERE removed = 0"):
        lib_titles[normalize_key(b["author"])].append(b["clean_title"] or b["title"])
    lib_ids = {r[0] for r in conn.execute("SELECT hc_book_id FROM hc_books WHERE hc_book_id IS NOT NULL")}
    radar_ids = {r[0] for r in conn.execute(
        """SELECT r.hardcover_book_id FROM series_releases r JOIN tracked_series t ON t.id = r.series_id
           WHERE t.source != 'want' OR EXISTS (SELECT 1 FROM books b WHERE b.series_id = t.id AND b.removed = 0
                                               AND b.exclusive_shelf IN ('read', 'currently-reading'))""")}
    authors = {a["id"]: a for a in watched_authors(conn)}
    out, up = [], []
    for r in conn.execute("SELECT * FROM author_releases WHERE dismissed = 0"):
        a = authors.get(r["author_id"])
        if not a or a["muted"] or r["hc_book_id"] in lib_ids or r["hc_book_id"] in radar_ids:
            continue
        if any(_title_matches(t, r["title"]) for t in lib_titles.get(normalize_key(a["name"]), [])):
            continue
        if r["release_date"]:
            rd = r["release_date"]
        elif r["release_year"]:
            rd = "9999" if r["release_year"] > today.year else f"{r['release_year']}-01-01"
        else:
            continue
        e = {"id": r["hc_book_id"], "title": r["title"], "slug": r["slug"], "author": a["name"], "author_id": a["id"],
             "author_books": a["books"], "release_date": r["release_date"], "release_year": r["release_year"],
             "users_count": r["users_count"], "series_name": r["series_name"], "position": r["position"]}
        if rd > today_s:
            if r["users_count"] >= MIN_READERS_UPCOMING:
                up.append(e)
        elif rd >= year_ago and r["users_count"] >= MIN_READERS_RELEASED:
            out.append(e)
    out.sort(key=lambda e: e["release_date"] or "", reverse=True)
    up.sort(key=lambda e: e["release_date"] or "9999")
    return {"recent": out, "upcoming": up,
            "authors": [a for a in authors.values()]}


def last_sync(conn) -> str | None:
    return get_setting(conn, "last_sync")
