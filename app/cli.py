"""Terminal commands (the old book_finder.py workflow).

    .venv/bin/python -m app.cli import path/to/goodreads_library_export.csv
    .venv/bin/python -m app.cli sync [--retry-unmatched] [--no-enrich]
    .venv/bin/python -m app.cli radar [--extras] [--limit 40] [--search TEXT]
    .venv/bin/python -m app.cli discover
    .venv/bin/python -m app.cli series [--unmatched | --muted]
    .venv/bin/python -m app.cli mute|unmute SERIES_ID      skip|unskip RELEASE_ID
    .venv/bin/python -m app.cli link SERIES_ID HARDCOVER_SERIES_ID
"""

import argparse
import sys
from pathlib import Path

from . import db, importer, series
from .hardcover import HardcoverClient


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.cli", description="Bookstats: Goodreads stats + Hardcover series radar")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("import", help="import a Goodreads CSV export (delta)")
    p.add_argument("csv")
    p = sub.add_parser("sync", help="match series, fetch releases, enrich books from Hardcover")
    p.add_argument("--retry-unmatched", action="store_true")
    p.add_argument("--no-enrich", action="store_true", help="skip genres/ratings and author releases")
    p = sub.add_parser("radar", help="unread released and upcoming books in your series")
    p.add_argument("--extras", action="store_true", help="include novellas / #x.5 entries")
    p.add_argument("--limit", type=int, default=40, help="rows per section, 0 = all")
    p.add_argument("--search", default="")
    sub.add_parser("discover", help="new books by authors you read")
    p = sub.add_parser("series", help="list tracked series")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--unmatched", action="store_true")
    g.add_argument("--muted", action="store_true")
    for name in ("mute", "unmute"):
        sub.add_parser(name).add_argument("series_id", type=int)
    for name in ("skip", "unskip"):
        sub.add_parser(name).add_argument("release_id", type=int)
    p = sub.add_parser("link", help="link a tracked series to a Hardcover series id")
    p.add_argument("series_id", type=int)
    p.add_argument("hardcover_series_id", type=int)
    a = ap.parse_args(argv)
    conn = db.connect()

    if a.cmd == "import":
        res = importer.import_csv(conn, Path(a.csv).read_bytes(), Path(a.csv).name)
        i = res["import"]
        print("Already imported." if res["duplicate"] else
              f"{i['added']} new, {i['updated']} changed, {i['removed']} removed; {res['new_series']} new series. Run `sync` next.")
    elif a.cmd == "sync":
        print(series.run_sync(conn, a.retry_unmatched, not a.no_enrich, report=lambda m: print(m, flush=True))["summary"])
    elif a.cmd == "radar":
        r = series.build_radar(conn, True if a.extras else None)
        q = a.search.lower()
        keep = lambda e: not q or q in f"{e['series_name']} {e['title']} {e['author']}".lower()
        for label, rows in (("OUT NOW (UNREAD)", r["out_now"]), ("UPCOMING", r["upcoming"])):
            rows = [e for e in rows if keep(e)]
            print(f"\n=== {label}: {len(rows)} ===")
            for e in rows[: a.limit or None]:
                flags = " ".join(f for f, on in (("next", e["is_next"]), ("to-read", e["on_to_read"]),
                                                 ("extra", not e["is_main_entry"]), ("new", e["is_new"])) if on)
                when = e["release_date"] or e["release_year"] or "TBA"
                print(f"  [rel:{e['release_id']:>4} ser:{e['series_id']:>3}] {when!s:<10} {e['series_name']} #{e['position_raw']} — "
                      f"{e['title']} ({e['author']}){f' [{flags}]' if flags else ''}")
        print(f"\n{len(r['caught_up'])} caught up · {len(r['unmatched'])} unmatched · {len(r['muted'])} muted")
    elif a.cmd == "discover":
        d = series.discover(conn)
        for label, rows in (("RECENT (12 months)", d["recent"]), ("ANNOUNCED", d["upcoming"])):
            print(f"\n=== {label}: {len(rows)} ===")
            for e in rows:
                in_series = f" ({e['series_name']})" if e["series_name"] else ""
                print(f"  {e['release_date'] or e['release_year']!s:<10} {e['title']} — {e['author']}{in_series}")
    elif a.cmd == "series":
        where = "muted = 0 AND match_status = 'unmatched'" if a.unmatched else "muted = 1" if a.muted else "1"
        rows = conn.execute(f"SELECT * FROM tracked_series WHERE {where} ORDER BY LOWER(name)").fetchall()
        for r in rows:
            print(f"  [ser:{r['id']:>3}] {'muted' if r['muted'] else r['match_status']:<9} "
                  f"{'HC:' + str(r['hardcover_series_id']) if r['hardcover_series_id'] else '-':<11} {r['name']} — {r['author']}")
        print(f"Total: {len(rows)}")
    elif a.cmd in ("mute", "unmute"):
        conn.execute("UPDATE tracked_series SET muted = ? WHERE id = ?", (int(a.cmd == "mute"), a.series_id))
        conn.commit()
    elif a.cmd in ("skip", "unskip"):
        conn.execute("UPDATE series_releases SET dismissed = ? WHERE id = ?", (int(a.cmd == "skip"), a.release_id))
        conn.commit()
    elif a.cmd == "link":
        s = series.link_series(conn, HardcoverClient(), a.series_id, a.hardcover_series_id)
        print(f"Linked to {s.get('name')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
