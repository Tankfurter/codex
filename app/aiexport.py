"""Your reading history as a small text file to attach to an AI chat: one line per series, not per book."""

from __future__ import annotations

import re
from collections import Counter

from .goodreads import normalize_key, parse_position_range, strip_article, ws
from .series import _author_matches

# "Keeper of Elmwood 5", "The Iron Baker 14: King of Loaves", "Silver River Chronicle: The Long Way Home (…)"
NUMBERED_RE = re.compile(r"^(.+?)\s+(\d{1,2})(?=\s*(?:$|[:(]))")
HEADER = """My reading history. One line per series or standalone book, most recently read first.
Format: title or series | author | volumes read | my rating out of 5 | last read (year-month)
A series rating is the average of its volumes, with (lowest-highest) when they vary by 2 or more. "-" = unknown or unrated.
Don't recommend anything already listed here, except the next volume of a series.
"""


def _key(name: str) -> str:
    return strip_article(normalize_key(name))


def _bare(title: str) -> str:
    """Title without trailing (notes)."""
    return ws(re.sub(r"\s*\([^()]*\)\s*$", "", ws(title))) or ws(title)


def _volumes(raws: list[str]) -> str:
    """['1', '2', '3', '2.5', '6'] -> '1-3,2.5,6'"""
    whole, other = set(), set()
    for raw in raws:
        lo, hi = parse_position_range(raw)
        if lo is None:
            continue
        if lo.is_integer() and hi.is_integer() and hi - lo < 100:
            whole.update(range(int(lo), int(hi) + 1))
        else:
            other.add((lo, raw.strip()))
    runs: list[list[int]] = []
    for n in sorted(whole):
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    parts = [(a, str(a) if a == b else f"{a}-{b}") for a, b in runs] + sorted(other)
    return ",".join(p for _, p in sorted(parts))


def _group(books: list[dict]) -> list[dict]:
    groups: list[dict] = []

    def find(name: str, author: str) -> dict | None:
        return next((g for g in groups if g["key"] == _key(name) and _author_matches(g["books"][0]["author"], author)), None)

    def add(name: str, book: dict, raw: str) -> None:
        g = find(name, book["author"])
        if not g:
            groups.append(g := {"key": _key(name), "name": name.strip(" ,"), "books": [], "raws": []})
        g["books"].append(book)
        g["raws"].append(raw)

    loose = []
    for b in books:
        if b["series_name"]:
            add(b["series_name"], b, b["series_position_raw"] or "")
        else:
            loose.append(b)

    # Titles Goodreads gave no series: number 2 and up show there is one, then an unnumbered title can be its first book.
    numbered = [(b, m) for b in loose if (m := NUMBERED_RE.match(ws(b["title"])))]
    sizes = Counter((_key(m[1]), normalize_key(b["author"])) for b, m in numbered)
    unnumbered = [ws(b["title"]) for b in loose]
    done = set()
    for b, m in numbered:
        first = any(_key(re.split(r"[:(]", t)[0]) == _key(m[1]) for t in unnumbered)
        if find(m[1], b["author"]) or sizes[_key(m[1]), normalize_key(b["author"])] > 1 or first:
            add(m[1], b, m[2])
            done.add(b["book_id"])
    for b in loose:
        if b["book_id"] in done:
            continue
        g = find(re.split(r"[:(]", ws(b["title"]))[0], b["author"])
        if g and "1" not in _volumes(g["raws"]).replace("-", ",").split(","):
            g["books"].append(b)
            g["raws"].append("1")
        else:
            groups.append({"key": None, "name": _bare(b["title"]), "books": [b], "raws": []})
    return groups


def _line(g: dict) -> str:
    books, name, vols = g["books"], g["name"], _volumes(g["raws"])
    if len(books) == 1 and g["key"]:  # one book of a series: its own title says more
        title = _bare(books[0]["title"])
        if vols and _key(title) != g["key"] and not _key(title).startswith(g["key"]):
            name = f"{title} ({name})"
    ratings = [b["my_rating"] for b in books if b["my_rating"]]
    rating = "-"
    if ratings:
        rating = f"{round(sum(ratings) / len(ratings), 1):g}"
        if max(ratings) - min(ratings) >= 2:
            rating += f" ({min(ratings):g}-{max(ratings):g})"
    author = Counter(ws(b["author"]) for b in books).most_common(1)[0][0]
    return " | ".join(ws(x).replace("|", "/") for x in (name, author or "-", vols or "-", rating, g["last"][:7] or "-"))


def build(conn) -> str:
    books = [dict(r) for r in conn.execute(
        """SELECT book_id, title, author, my_rating, series_name, series_position_raw, exclusive_shelf,
                  effective_date_read FROM books
           WHERE removed = 0 AND exclusive_shelf IN ('read', 'currently-reading')
           ORDER BY COALESCE(effective_date_read, '') DESC, COALESCE(csv_row_index, 999999)""")]
    for b in books:
        b["author"] = b["author"] or ""
    groups = _group([b for b in books if b["exclusive_shelf"] == "read"])
    for g in groups:
        g["last"] = max(b["effective_date_read"] or "" for b in g["books"])
    groups.sort(key=lambda g: g["last"], reverse=True)
    out = HEADER
    if now := [f"{_bare(b['title'])} by {ws(b['author'])}" for b in books if b["exclusive_shelf"] == "currently-reading"]:
        out += "Reading now: " + "; ".join(now) + "\n"
    return out + "\n" + "\n".join(map(_line, groups)) + "\n"
