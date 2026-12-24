"""Goodreads title parsing (series + position) and smart Date Read inference.

Ported from new_book_finder. Works on the dict rows produced by importer.parse_csv, in export order
(Goodreads writes rows newest-updated first, which the row-order inference relies on).
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import date, timedelta

# "(Series Name, #7)", "(Series Name #7)", "(Series Name, #1-3)", "(Series Name, Book 7)"
PAREN_SERIES_RE = re.compile(
    r"\(([^()]+?)(?:,\s*|\s+)(?:#|Book\s+|Vol\.?\s*|Volume\s+)([\d]+(?:\.\d+)?(?:-\d+(?:\.\d+)?)?)\)\s*$",
    re.IGNORECASE,
)
# "Title: Volume XI" / "Title Book 4"
VOLUME_RE = re.compile(
    r"^(.+?)(?::|\s+-)?\s+(?:Volume|Vol\.?|Book)\s+([IVXLCDM]+|\d+(?:\.\d+)?)\s*$", re.IGNORECASE)
# "Series Omnibus: Books 1-5"
OMNIBUS_RE = re.compile(
    r"^(.+?)(?:\s+Omnibus|\s+Box\s*Set|\s+Collection)?(?::|\s+-)?\s*(?:Books?|Volumes?)\s+(\d+)\s*[-–to]+\s*(\d+)\s*$",
    re.IGNORECASE,
)
# "He Who Fights with Monsters 13" (only trusted when the series is already known for that author)
TRAILING_NUM_RE = re.compile(r"^(.+?)\s+(\d{1,2})\s*$")
ROMAN = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}

# A day on which this many undated read books were added is a library backfill, not a reading day.
BULK_THRESHOLD = 15


def roman_to_int(s: str) -> int | None:
    s = s.upper().strip()
    if not s or any(c not in ROMAN for c in s):
        return None
    total = prev = 0
    for ch in reversed(s):
        v = ROMAN[ch]
        if v < prev:
            total -= v
        else:
            total += v
            prev = v
    return total or None


def ws(text: str | None) -> str:
    return " ".join((text or "").split())


def normalize_key(text: str | None) -> str:
    """Lowercase alphanumeric key for fuzzy matching."""
    t = ws(text).lower().replace("&", " and ")
    t = re.sub(r"['’`]", "", t)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return " ".join(t.split())


def strip_article(s: str) -> str:
    return re.sub(r"^(?:the|a|an)\s+", "", s).strip()


def series_key(series: str, author: str) -> str:
    return f"{strip_article(normalize_key(series))}|{normalize_key(author)}"


def _float(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def parse_position_range(raw: str | None) -> tuple[float | None, float | None]:
    """(min, max) for '7', '2.5' or '1-5'."""
    if not raw:
        return (None, None)
    m = re.match(r"^(\d+(?:\.\d+)?)\s*[-–]\s*(\d+(?:\.\d+)?)$", raw.strip())
    if m:
        return (float(m.group(1)), float(m.group(2)))
    v = _float(raw.strip())
    return (v, v) if v is not None else (None, None)


def parse_title_series(title: str) -> tuple[str, str | None, float | None, str | None]:
    """(clean_title, series_name, numeric_position, raw_position)."""
    t = ws(title)
    m = PAREN_SERIES_RE.search(t)
    if m:
        pos_raw = m.group(2).strip()
        clean = ws(t[: m.start()])
        return (clean or t, ws(m.group(1).rstrip(",")), None if "-" in pos_raw else _float(pos_raw), pos_raw)
    m = OMNIBUS_RE.match(t)
    if m:
        return (t, ws(m.group(1)), None, f"{m.group(2)}-{m.group(3)}")
    m = VOLUME_RE.match(t)
    if m:
        tok = m.group(2).strip()
        num = _float(tok)
        if num is None and (r := roman_to_int(tok)) is not None:
            num = float(r)
        if num is not None:
            return (t, ws(m.group(1)), num, str(int(num)) if num.is_integer() else str(num))
    return (t, None, None, None)


def annotate(books: list[dict]) -> None:
    """Add clean_title / series_* / csv_row_index / effective_date_read / date_read_source in place.

    `books` must be in export order. Dates are ISO strings (importer already normalised them).
    """
    for i, b in enumerate(books):
        b["csv_row_index"] = i
        clean, s, pos, raw = parse_title_series(b["title"])
        b.update(clean_title=clean, series_name=s, series_position=pos, series_position_raw=raw)

    # Trailing-number titles, only for (series, author) pairs seen elsewhere in the export.
    known: dict[str, dict[str, str]] = {}
    for b in books:
        if b["series_name"]:
            known.setdefault(normalize_key(b["author"]), {})[normalize_key(b["series_name"])] = b["series_name"]
    for b in books:
        if b["series_name"] or not (m := TRAILING_NUM_RE.match(b["clean_title"])):
            continue
        hit = known.get(normalize_key(b["author"]), {}).get(normalize_key(m.group(1)))
        if hit:
            b.update(series_name=hit, series_position=float(m.group(2)), series_position_raw=m.group(2))

    infer_read_dates(books)


def _d(s):
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


def infer_read_dates(books: list[dict], bulk_threshold: int = BULK_THRESHOLD) -> None:
    """Fill effective_date_read + date_read_source for read books.

    Sources: explicit · series_neighbor · row_order · date_added_fallback · bulk_import_undated · undated.
    1. A Date Added shared by >= bulk_threshold undated read books is a backfill: leave those undated.
    2. Series neighbours: bracketed by the previous/next book of the same series (within 60 days), or an
       adjacent volume close in export order / date added.
    3. Export row order (newest-updated first): interpolate between nearby explicit dates (span <= 90 days),
       ignoring explicit dates that were edit-bumped far out of order.
    4. Date Added as a last resort.
    """
    for b in books:
        b["effective_date_read"], b["date_read_source"] = None, None
    read = [b for b in books if b["exclusive_shelf"] == "read"]
    undated_added = Counter(b["date_added"] for b in read if not b["date_read"] and b["date_added"])
    bulk_days = {d for d, n in undated_added.items() if n >= bulk_threshold}

    series_explicit: dict[tuple[str, str], list[tuple[float, date, int]]] = {}
    explicit_rows: list[tuple[int, date]] = []
    for b in read:
        if (dr := _d(b["date_read"])):
            b["effective_date_read"], b["date_read_source"] = dr.isoformat(), "explicit"
            explicit_rows.append((b["csv_row_index"], dr))
            if b["series_name"] and b["series_position"] is not None:
                key = (normalize_key(b["series_name"]), normalize_key(b["author"]))
                series_explicit.setdefault(key, []).append((b["series_position"], dr, b["csv_row_index"]))

    anchors = []
    for i, (r, dt) in enumerate(explicit_rows):
        prev_dt = explicit_rows[i - 1][1] if i else None
        next_dt = explicit_rows[i + 1][1] if i + 1 < len(explicit_rows) else None
        if prev_dt and next_dt and (prev_dt - dt).days > 90 and (next_dt - dt).days > 90:
            continue  # an old book bumped to the top by a later edit
        anchors.append((r, dt))

    for b in read:
        if b["date_read_source"] == "explicit":
            continue
        da = _d(b["date_added"])
        if da and b["date_added"] in bulk_days:
            b["date_read_source"] = "bulk_import_undated"
            continue
        inferred, source = None, None
        pos, row = b["series_position"], b["csv_row_index"]

        if b["series_name"] and pos is not None:
            peers = sorted(series_explicit.get((normalize_key(b["series_name"]), normalize_key(b["author"])), []))
            prev = next((p for p in reversed(peers) if p[0] < pos), None)
            nxt = next((p for p in peers if p[0] > pos), None)
            if prev and nxt and abs((nxt[1] - prev[1]).days) <= 60:
                span = nxt[0] - prev[0]
                frac = (pos - prev[0]) / span if span > 0 else .5
                inferred, source = prev[1] + timedelta(days=round((nxt[1] - prev[1]).days * frac)), "series_neighbor"
            if inferred is None:
                for peer in (prev, nxt):
                    if peer and abs(peer[0] - pos) <= 1 and (
                            abs(peer[2] - row) <= 12 or (da and abs((da - peer[1]).days) <= 14)):
                        inferred, source = peer[1], "series_neighbor"
                        break

        if inferred is None and anchors:
            above = below = None
            for r, dt in anchors:
                if r < row:
                    above = (r, dt)
                elif r > row:
                    below = (r, dt)
                    break
            if above and below:
                span_days = (above[1] - below[1]).days
                if 0 <= span_days <= 90:
                    rs = below[0] - above[0]
                    frac = (row - above[0]) / rs if rs > 0 else .5
                    inferred, source = above[1] - timedelta(days=round(span_days * frac)), "row_order"
            elif above and row - above[0] <= 8:
                inferred, source = above[1], "row_order"
            elif below and below[0] - row <= 8:
                inferred, source = below[1], "row_order"

        if inferred is None and da:
            inferred, source = da, "date_added_fallback"
        b["effective_date_read"] = inferred.isoformat() if inferred else None
        b["date_read_source"] = source or "undated"
