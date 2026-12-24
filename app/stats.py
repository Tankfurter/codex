"""Turn the books table into every aggregate the dashboard draws."""

import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from .db import get_setting
from .goodreads import BULK_THRESHOLD
from .hardcover import clean_tags

SERIES_RE = re.compile(r"\(([^()]+?),?\s*#(\d+(?:\.\d+)?)\)\s*$")
EXCLUSIVE = {"read", "to-read", "currently-reading"}
MM_PER_PAGE = 0.06  # one sheet ≈ 0.1 mm holds two pages, plus a little for covers
WORDS_PER_PAGE = 275
WPM = 250
# Goodreads often leaves Date Read empty (e.g. every book after the first in a binged series). The importer
# infers a date (goodreads.infer_read_dates: series neighbours, export row order, then Date Added). A day on
# which this many or more undated read books were added is a library backfill, so those stay undated.
BACKFILL_DAY_MIN = BULK_THRESHOLD
SOURCE_LABEL = {
    "series_neighbor": "dated from the neighbouring books in its series",
    "row_order": "dated from its position in the Goodreads export",
    "date_added_fallback": "dated by when it was added",
}
LANDMARKS = [  # metres
    ("a coffee mug", 0.1), ("a cat", 0.3), ("a bookshelf", 1.8), ("a double-decker bus", 4.4),
    ("a giraffe", 5.5), ("a two-storey house", 7.5), ("a telephone pole", 12),
    ("a blue whale (on its nose)", 25), ("the Statue of Liberty", 93),
    ("Big Ben", 96), ("the Great Pyramid", 139), ("the Eiffel Tower", 330),
]


def _d(s):
    return date.fromisoformat(s) if s else None


def _bins(values, edges, labels=None):
    counts = [0] * (len(edges) - 1)
    for v in values:
        for i in range(len(edges) - 1):
            if edges[i] <= v < edges[i + 1]:
                counts[i] += 1
                break
    labels = labels or [f"{edges[i]}–{edges[i + 1] - 1}" for i in range(len(edges) - 1)]
    return [{"label": l, "count": c} for l, c in zip(labels, counts)]


def _book(b, **extra):
    out = {
        "id": b["book_id"], "title": b["title"], "author": b["author"], "pages": b["pages"],
        "rating": b["my_rating"], "avg": b["avg_rating"], "date_read": b["date_read"],
        "date_added": b["date_added"], "shelf": b["exclusive_shelf"], "estimated": b.get("estimated", False),
        "source": b.get("date_read_source"), "hc_slug": b.get("hc_slug"),
    }
    out.update(extra)
    return out


def _short_title(t):
    return SERIES_RE.sub("", t).strip()


def compute(conn, today: date | None = None) -> dict:
    today = today or date.today()
    books = [dict(r) for r in conn.execute(
        """SELECT b.*, h.rating AS hc_rating, h.ratings_count AS hc_ratings, h.pages AS hc_pages, h.genres, h.moods,
                  h.hc_slug, h.hc_book_id FROM books b LEFT JOIN hc_books h ON h.book_id = b.book_id
           WHERE b.removed = 0""")]
    goal = int(get_setting(conn, "goal", 0) or 0)
    last_import = conn.execute("SELECT * FROM imports ORDER BY id DESC LIMIT 1").fetchone()
    out = {
        "today": today.isoformat(),
        "goal": goal,
        "has_data": bool(books),
        "last_import": dict(last_import) if last_import else None,
    }
    if not books:
        return out

    # Goodreads' crowd average left the export in 2026; Hardcover's community rating stands in for it.
    crowd_src = "Goodreads" if any(b["avg_rating"] for b in books) else "Hardcover"
    for b in books:
        b["goodreads_pages"] = b["pages"]
        b["pages"] = b["pages"] or b["hc_pages"]
        if not b["avg_rating"] and b["hc_rating"] and (b["hc_ratings"] or 0) >= 3:
            b["avg_rating"] = b["hc_rating"]
        b["genre_list"] = clean_tags(json.loads(b["genres"])) if b["genres"] else []
        b["mood_list"] = clean_tags(json.loads(b["moods"])) if b["moods"] else []
    read = [b for b in books if b["exclusive_shelf"] == "read"]
    backfill_days = {b["date_added"] for b in read if b["date_read_source"] == "bulk_import_undated" and b["date_added"]}
    for b in read:
        if b["date_read_source"] is None:  # not annotated (shouldn't happen after an import): Goodreads only
            continue
        if b["effective_date_read"] and b["date_read_source"] != "explicit":
            b["date_read"], b["estimated"] = b["effective_date_read"], True
    dated = sorted((b for b in read if b["date_read"]), key=lambda b: b["date_read"])
    for b in dated:
        b["_d"] = _d(b["date_read"])
    rated = [b for b in read if b["my_rating"]]
    reading = [b for b in books if b["exclusive_shelf"] == "currently-reading"]
    tbr = [b for b in books if b["exclusive_shelf"] == "to-read"]
    pages_total = sum(b["pages"] or 0 for b in read)
    this_year = [b for b in dated if b["_d"].year == today.year]
    years = list(range(dated[0]["_d"].year, today.year + 1)) if dated else []

    # ---- headline -------------------------------------------------------
    doy = today.timetuple().tm_yday
    days_in_year = 366 if date(today.year, 12, 31).timetuple().tm_yday == 366 else 365
    lags = [(b["_d"] - _d(b["date_added"])).days for b in dated
            if b["date_added"] and not b.get("estimated") and b["_d"] >= _d(b["date_added"])]
    month_keys = sorted({(b["_d"].year, b["_d"].month) for b in dated})
    streak_best = streak_cur = 0
    if month_keys:
        run, prev = 0, None
        for y, m in month_keys:
            run = run + 1 if prev and (y * 12 + m) - (prev[0] * 12 + prev[1]) == 1 else 1
            streak_best = max(streak_best, run)
            prev = (y, m)
        last = month_keys[-1]
        months_since = (today.year * 12 + today.month) - (last[0] * 12 + last[1])
        streak_cur = run if months_since <= 1 else 0

    out["kpis"] = {
        "books_read": len(read),
        "books_undated": len(read) - len(dated),
        "books_estimated": sum(1 for b in dated if b.get("estimated")),
        "date_sources": dict(Counter(b["date_read_source"] or "explicit" for b in read)),
        "this_year_estimated": sum(1 for b in this_year if b.get("estimated")),
        "backfill_days": sorted(backfill_days),
        "pages_read": pages_total,
        "this_year_books": len(this_year),
        "this_year_pages": sum(b["pages"] or 0 for b in this_year),
        "projected_year": round(len(this_year) / doy * days_in_year) if this_year else 0,
        "avg_rating": round(sum(b["my_rating"] for b in rated) / len(rated), 2) if rated else None,
        "currently_reading": len(reading),
        "tbr": len(tbr),
        "median_lag_days": sorted(lags)[len(lags) // 2] if lags else None,
        "avg_pages": round(pages_total / max(1, sum(1 for b in read if b["pages"]))),
        "authors": len({b["author"] for b in read if b["author"]}),
        "month_streak_current": streak_cur,
        "month_streak_best": streak_best,
        "words": pages_total * WORDS_PER_PAGE,
        "hours": round(pages_total * WORDS_PER_PAGE / WPM / 60),
    }

    # ---- time -------------------------------------------------------------
    per_year = []
    for y in years:
        ys = [b for b in dated if b["_d"].year == y]
        yr = [b["my_rating"] for b in ys if b["my_rating"]]
        yp = [b["pages"] for b in ys if b["pages"]]
        per_year.append({
            "year": y, "books": len(ys), "pages": sum(yp),
            "avg_rating": round(sum(yr) / len(yr), 2) if yr else None,
            "avg_pages": round(sum(yp) / len(yp)) if yp else None,
        })
    out["per_year"] = per_year

    month_counts = Counter((b["_d"].year, b["_d"].month) for b in dated)
    out["per_month"] = [[y, m, month_counts.get((y, m), 0)] for y in years for m in range(1, 13)
                        if date(y, m, 1) <= today]
    out["per_day"] = [[d.isoformat(), c] for d, c in sorted(Counter(b["_d"] for b in dated).items())]
    day_titles = defaultdict(list)
    for b in dated:
        day_titles[b["date_read"]].append(_short_title(b["title"]))
    out["day_titles"] = day_titles
    out["dow"] = [sum(1 for b in dated if b["_d"].weekday() == i) for i in range(7)]
    out["month_of_year"] = [sum(1 for b in dated if b["_d"].month == m) for m in range(1, 13)]
    out["cumulative"] = [[b["date_read"], i + 1] for i, b in enumerate(dated)]

    race = {}
    for y in years:
        pts, n = [[0, 0]], 0
        for b in dated:
            if b["_d"].year == y:
                n += 1
                pts.append([b["_d"].timetuple().tm_yday, n])
        end = doy if y == today.year else (366 if date(y, 12, 31).timetuple().tm_yday == 366 else 365)
        pts.append([end, n])
        race[y] = pts
    out["race"] = race

    gaps = []
    for a, b in zip(dated, dated[1:]):
        gaps.append({"days": (b["_d"] - a["_d"]).days, "from": a["date_read"], "to": b["date_read"],
                     "before": _short_title(a["title"]), "after": _short_title(b["title"])})
    out["gaps_hist"] = _bins([g["days"] for g in gaps], [0, 1, 4, 8, 15, 31, 61, 10**6],
                             ["same day", "1–3 d", "4–7 d", "1–2 wk", "2–4 wk", "1–2 mo", "2 mo+"])
    out["longest_gaps"] = sorted(gaps, key=lambda g: -g["days"])[:8]
    if dated:
        out["kpis"]["days_since_finish"] = (today - dated[-1]["_d"]).days

    timeline = []
    for b in books:
        if not b["started_at"]:
            continue
        start = b["started_at"][:10]
        end = b["date_read"] if b["exclusive_shelf"] == "read" and b["date_read"] else None
        if end and end < start:
            start = b["started_after"][:10] if b["started_after"] else end
        timeline.append(_book(b, title=_short_title(b["title"]), start=start,
                              end=end or today.isoformat(), open=end is None,
                              started_after=(b["started_after"] or "")[:10] or None))
    out["timeline"] = sorted(timeline, key=lambda t: t["start"])[-40:]

    # ---- books --------------------------------------------------------------
    paged = [b for b in read if b["pages"]]
    out["pages_hist"] = _bins([b["pages"] for b in paged], [0, 100, 200, 300, 400, 500, 600, 800, 1000, 10**6],
                              ["<100", "100s", "200s", "300s", "400s", "500s", "600–799", "800–999", "1000+"])
    spines = []
    for y in reversed(years):
        ys = [_book(b, title=_short_title(b["title"])) for b in dated if b["_d"].year == y]
        if ys:
            spines.append({"year": y, "books": ys})
    out["spines"] = spines

    metres = pages_total * MM_PER_PAGE / 1000
    beaten = [l for l in LANDMARKS if l[1] <= metres]
    nxt = next((l for l in LANDMARKS if l[1] > metres), None)
    out["stack"] = {
        "metres": round(metres, 2),
        "taller_than": beaten[-1][0] if beaten else None,
        "next": {"name": nxt[0], "metres": nxt[1], "pages_to_go": round((nxt[1] - metres) * 1000 / MM_PER_PAGE)} if nxt else None,
        "war_and_peace": round(pages_total / 1225, 1),
    }
    out["longest"] = [_book(b) for b in sorted(paged, key=lambda b: -b["pages"])[:10]]
    out["shortest"] = [_book(b) for b in sorted(paged, key=lambda b: b["pages"])[:10]]
    out["recent"] = [_book(b) for b in dated[::-1][:12]]
    out["currently_reading"] = [
        _book(b, days=max(0, (today - _d(b["started_at"][:10])).days) if b["started_at"] else None) for b in reading
    ]

    # ---- ratings ------------------------------------------------------------
    out["rating_dist"] = [sum(1 for b in rated if b["my_rating"] == s) for s in range(1, 6)]
    out["unrated"] = len(read) - len(rated)
    out["rating_scatter"] = [[b["avg_rating"], b["my_rating"], _short_title(b["title"]), b["author"]]
                             for b in rated if b["avg_rating"]]
    diffs = [_book(b, delta=round(b["my_rating"] - b["avg_rating"], 2)) for b in rated if b["avg_rating"]]
    out["loved_more"] = sorted(diffs, key=lambda d: -d["delta"])[:8]
    out["loved_less"] = sorted(diffs, key=lambda d: d["delta"])[:8]
    buckets = [(0, 200, "<200"), (200, 300, "200s"), (300, 400, "300s"), (400, 500, "400s"),
               (500, 700, "500–699"), (700, 10**6, "700+")]
    out["rating_by_length"] = []
    for lo, hi, label in buckets:
        rs = [b["my_rating"] for b in rated if b["pages"] and lo <= b["pages"] < hi]
        out["rating_by_length"].append({"label": label, "avg": round(sum(rs) / len(rs), 2) if rs else None, "n": len(rs)})
    out["has_avg"] = any(b["avg_rating"] for b in books)
    out["crowd_source"] = crowd_src
    out["top_rated"] = [_book(b) for b in sorted(rated, key=lambda b: (-b["my_rating"], -(b["avg_rating"] or 0)))[:12]]

    # ---- authors & publication ----------------------------------------------
    by_author = defaultdict(list)
    for b in read:
        if b["author"]:
            by_author[b["author"]].append(b)
    out["top_authors"] = [
        {"author": a, "books": len(bs), "pages": sum(x["pages"] or 0 for x in bs),
         "avg_rating": round(sum(x["my_rating"] for x in bs if x["my_rating"]) / max(1, sum(1 for x in bs if x["my_rating"])), 2)}
        for a, bs in sorted(by_author.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:15]
    ]
    out["top_authors_pages"] = sorted(
        ({"author": a, "pages": sum(x["pages"] or 0 for x in bs)} for a, bs in by_author.items()),
        key=lambda r: -r["pages"])[:15]
    loyalty = Counter(min(len(bs), 5) for bs in by_author.values())
    out["author_loyalty"] = [{"label": l, "count": loyalty.get(k, 0)} for k, l in
                             [(1, "1 book"), (2, "2 books"), (3, "3 books"), (4, "4 books"), (5, "5+ books")]]

    first_year = {}
    for b in dated:
        if b["author"] and b["author"] not in first_year:
            first_year[b["author"]] = b["_d"].year
    new_authors = Counter(first_year.values())
    out["new_authors_per_year"] = [{"year": p["year"], "new": new_authors.get(p["year"], 0),
                                    "returning": p["books"] - new_authors.get(p["year"], 0)} for p in per_year]

    def pub_year(b):
        return b["orig_pub_year"] or b["year_published"]

    decades = Counter((pub_year(b) // 10) * 10 for b in read if pub_year(b))
    out["decades"] = [{"decade": d, "count": decades[d]} for d in sorted(decades)]
    ages = [b["_d"].year - pub_year(b) for b in dated if pub_year(b) and b["_d"].year >= pub_year(b)]
    out["age_hist"] = _bins(ages, [0, 2, 6, 11, 26, 51, 101, 10**6],
                            ["new (0–1 y)", "2–5 y", "6–10 y", "11–25 y", "26–50 y", "51–100 y", "100+ y"])
    out["pub_vs_read"] = [[b["date_read"], pub_year(b), _short_title(b["title"])] for b in dated if pub_year(b)]

    series = defaultdict(list)
    for b in books:
        if b["series_name"] and b["series_position"] is not None:
            series[b["series_name"]].append((float(b["series_position"]), b))
    out["series"] = sorted(
        ({"name": name, "read": sum(1 for _, b in items if b["exclusive_shelf"] == "read"),
          "total": len(items), "highest": max(n for n, _ in items),
          "books": [{"n": n, "title": _short_title(b["title"]), "shelf": b["exclusive_shelf"]} for n, b in sorted(items, key=lambda x: x[0])]}
         for name, items in series.items()),
        key=lambda s: (-s["read"], -s["total"], s["name"]))[:20]

    out["publishers"] = [{"name": p, "count": c} for p, c in
                         Counter(b["publisher"] for b in read if b["publisher"]).most_common(12)]
    out["bindings"] = [{"name": p, "count": c} for p, c in
                       Counter(b["binding"] for b in read if b["binding"]).most_common(8)]
    tags = Counter()
    for b in books:
        for t in (b["bookshelves"] or "").split(","):
            t = t.strip()
            if t and t not in EXCLUSIVE:
                tags[t] += 1
    out["tags"] = [{"name": t, "count": c} for t, c in tags.most_common(40)]

    # ---- genres & moods (Hardcover) ---------------------------------------------
    enriched = [b for b in books if b["hc_book_id"]]
    out["hc_coverage"] = {"matched": len(enriched), "total": len(books)}
    g_count, g_ratings, m_count = Counter(), defaultdict(list), Counter()
    for b in read:
        for g in b["genre_list"][:3]:
            g_count[g] += 1
            if b["my_rating"]:
                g_ratings[g].append(b["my_rating"])
        for m in b["mood_list"][:3]:
            m_count[m] += 1
    out["genres"] = [{"name": g, "count": c, "avg_rating": round(sum(g_ratings[g]) / len(g_ratings[g]), 2) if g_ratings[g] else None}
                     for g, c in g_count.most_common(20)]
    out["moods"] = [{"name": m, "count": c} for m, c in m_count.most_common(15)]
    top_g = [g["name"] for g in out["genres"][:6]]
    out["genre_years"] = {"genres": top_g, "rows": [
        [y] + [sum(1 for b in dated if b["_d"].year == y and g in b["genre_list"][:3]) for g in top_g] for y in years]}
    tbr_g = Counter(g for b in tbr for g in b["genre_list"][:3])
    out["tbr_genres"] = [{"name": g, "tbr": c, "read": g_count.get(g, 0)} for g, c in tbr_g.most_common(12)]

    # ---- library / TBR --------------------------------------------------------
    shelf_counts = Counter(b["exclusive_shelf"] or "unknown" for b in books)
    out["shelves"] = [{"name": s, "count": c} for s, c in shelf_counts.most_common()]
    added_dates = sorted(_d(b["date_added"]) for b in books if b["date_added"])
    growth = []
    if added_dates:
        y, m = added_dates[0].year, added_dates[0].month
        ai = ri = 0
        read_dates = [b["_d"] for b in dated]
        while (y, m) <= (today.year, today.month):
            nxt_month = date(y + (m == 12), m % 12 + 1, 1)
            while ai < len(added_dates) and added_dates[ai] < nxt_month:
                ai += 1
            while ri < len(read_dates) and read_dates[ri] < nxt_month:
                ri += 1
            growth.append([f"{y:04d}-{m:02d}", ai, ri])
            y, m = nxt_month.year, nxt_month.month
    out["growth"] = growth
    out["lag_hist"] = _bins(lags, [0, 1, 8, 31, 91, 181, 366, 731, 10**6],
                            ["same day", "≤1 wk", "≤1 mo", "1–3 mo", "3–6 mo", "6–12 mo", "1–2 y", "2 y+"])
    out["tbr_oldest"] = [_book(b, days=(today - _d(b["date_added"])).days)
                         for b in sorted((b for b in tbr if b["date_added"]), key=lambda b: b["date_added"])[:10]]
    tbr_ages = [(today - _d(b["date_added"])).days for b in tbr if b["date_added"]]
    out["tbr_age_hist"] = _bins(tbr_ages, [0, 31, 91, 181, 366, 731, 1826, 10**6],
                                ["<1 mo", "1–3 mo", "3–6 mo", "6–12 mo", "1–2 y", "2–5 y", "5 y+"])

    # Sankey: library -> shelf -> star rating (read books only)
    links = [{"source": "Library", "target": s["name"], "value": s["count"]} for s in out["shelves"]]
    for stars, n in enumerate(out["rating_dist"], 1):
        if n:
            links.append({"source": "read", "target": f"{stars}★", "value": n})
    if out["unrated"]:
        links.append({"source": "read", "target": "unrated", "value": out["unrated"]})
    nodes = ["Library"] + [s["name"] for s in out["shelves"]] + \
        [f"{n}★" for n in range(5, 0, -1) if out["rating_dist"][n - 1]] + (["unrated"] if out["unrated"] else [])
    out["sankey"] = {"nodes": [{"name": n} for n in nodes], "links": links}

    # ---- changes observed across imports ----------------------------------------
    moves = Counter()
    for r in conn.execute("SELECT old_value, new_value FROM events WHERE kind = 'shelf'"):
        moves[(r["old_value"] or "?", r["new_value"] or "?")] += 1
    out["shelf_moves"] = [{"from": a, "to": b, "count": c} for (a, b), c in moves.most_common()]
    return out


def changes(conn, limit=200):
    rows = conn.execute(
        """SELECT e.*, i.imported_at, b.title, b.author FROM events e
           JOIN imports i ON i.id = e.import_id LEFT JOIN books b ON b.book_id = e.book_id
           WHERE NOT (e.kind = 'added' AND e.import_id = (SELECT MIN(id) FROM imports))
           ORDER BY e.id DESC LIMIT ?""", (limit,))
    return [dict(r, title=_short_title(r["title"] or "")) for r in rows]
