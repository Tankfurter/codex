import csv
import io
from datetime import date

import pytest

from app import db, importer, stats

HEADER = ["Book Id", "Title", "Author", "Author l-f", "Additional Authors", "ISBN", "ISBN13", "My Rating",
          "Average Rating", "Publisher", "Binding", "Number of Pages", "Year Published",
          "Original Publication Year", "Date Read", "Date Added", "Bookshelves", "Bookshelves with positions",
          "Exclusive Shelf", "My Review", "Spoiler", "Private Notes", "Read Count", "Owned Copies"]


def row(book_id, title, shelf="to-read", rating=0, date_read="", pages=300, read_count=0, avg=4.0):
    return {"Book Id": book_id, "Title": title, "Author": "A. Writer", "ISBN": '="0451526538"',
            "ISBN13": '="9780451526533"', "My Rating": rating, "Average Rating": avg, "Number of Pages": pages,
            "Original Publication Year": 1999, "Date Read": date_read, "Date Added": "2024/01/10",
            "Exclusive Shelf": shelf, "Read Count": read_count, "Bookshelves": "fantasy, favorites"}


def export(*rows):
    buf = io.StringIO()
    w = csv.DictWriter(buf, HEADER)
    w.writeheader()
    for r in rows:
        w.writerow(r)
    return buf.getvalue().encode()


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


def test_first_import_parses_goodreads_quirks(conn):
    r = importer.import_csv(conn, export(row("1", "Dune (Dune, #1)", "read", 5, "2024/03/02", read_count=1)), "a.csv")
    assert r["first_import"] and r["import"]["added"] == 1
    b = dict(conn.execute("SELECT * FROM books").fetchone())
    assert b["isbn"] == "0451526538" and b["date_read"] == "2024-03-02" and b["my_rating"] == 5


def test_unrated_is_null(conn):
    importer.import_csv(conn, export(row("1", "X")), "a.csv")
    assert conn.execute("SELECT my_rating FROM books").fetchone()[0] is None


def test_delta_tracks_changes_and_infers_start(conn):
    importer.import_csv(conn, export(row("1", "A"), row("2", "B")), "1.csv", "2024-01-01T00:00:00")
    r = importer.import_csv(conn, export(row("1", "A", "currently-reading"), row("2", "B"), row("3", "C")),
                            "2.csv", "2024-02-01T00:00:00")
    assert (r["import"]["added"], r["import"]["updated"], r["import"]["unchanged"]) == (1, 1, 1)
    b = conn.execute("SELECT started_at, started_after FROM books WHERE book_id='1'").fetchone()
    assert b["started_at"].startswith("2024-02-01") and b["started_after"].startswith("2024-01-01")

    importer.import_csv(conn, export(row("1", "A", "read", 4, "2024/02/20", read_count=1), row("2", "B"), row("3", "C")),
                        "3.csv", "2024-03-01T00:00:00")
    kinds = {r["kind"] for r in conn.execute("SELECT kind FROM events WHERE import_id = 3")}
    assert kinds == {"shelf", "rating", "finished", "field"}  # read_count 0 -> 1 is a first read, not a re-read
    s = stats.compute(conn, date(2024, 3, 1))
    assert s["timeline"][0]["start"] == "2024-02-01" and s["timeline"][0]["end"] == "2024-02-20"
    assert {"from": "to-read", "to": "currently-reading", "count": 1} in s["shelf_moves"]


def test_reread_detected(conn):
    importer.import_csv(conn, export(row("1", "A", "read", 4, "2023/01/01", read_count=1)), "1.csv")
    importer.import_csv(conn, export(row("1", "A", "read", 4, "2024/05/01", read_count=2)), "2.csv")
    kinds = {r["kind"] for r in conn.execute("SELECT kind FROM events WHERE import_id = 2")}
    assert kinds == {"finished", "reread"}


def test_duplicate_file_is_noop(conn):
    data = export(row("1", "A"))
    importer.import_csv(conn, data, "a.csv")
    assert importer.import_csv(conn, data, "again.csv")["duplicate"]
    assert conn.execute("SELECT COUNT(*) FROM imports").fetchone()[0] == 1


def test_average_rating_drift_is_not_a_change(conn):
    importer.import_csv(conn, export(row("1", "A", avg=4.01)), "1.csv")
    r = importer.import_csv(conn, export(row("1", "A", avg=4.02)), "2.csv")
    assert r["import"]["unchanged"] == 1


def test_removed_then_restored(conn):
    importer.import_csv(conn, export(row("1", "A"), row("2", "B")), "1.csv")
    r = importer.import_csv(conn, export(row("1", "A")), "2.csv")
    assert r["import"]["removed"] == 1
    assert stats.compute(conn)["kpis"]["tbr"] == 1
    importer.import_csv(conn, export(row("1", "A"), row("2", "B", "to-read", pages=301)), "3.csv")
    assert conn.execute("SELECT removed FROM books WHERE book_id='2'").fetchone()[0] == 0


def test_rejects_non_goodreads_csv(conn):
    with pytest.raises(importer.ImportError_):
        importer.import_csv(conn, b"name,age\nbob,3\n", "x.csv")


def test_stats_on_empty_db(conn):
    assert stats.compute(conn)["has_data"] is False


def test_stats_on_sample(conn):
    from scripts.make_sample import simulate, snapshot, HEADER as H
    rows = snapshot(simulate(), date(2026, 10, 5))
    buf = io.StringIO()
    w = csv.DictWriter(buf, H)
    w.writeheader()
    w.writerows(rows)
    importer.import_csv(conn, buf.getvalue().encode(), "s.csv")
    s = stats.compute(conn, date(2026, 10, 5))
    assert s["kpis"]["books_read"] == sum(1 for r in rows if r["Exclusive Shelf"] == "read")
    assert sum(r["books"] for r in s["per_year"]) == s["kpis"]["books_read"]
    assert s["sankey"]["nodes"][0]["name"] == "Library"


def test_api_roundtrip(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    monkeypatch.setattr(main, "conn", db.connect(tmp_path / "api.db"))
    client = TestClient(main.app)
    r = client.post("/api/import", files={"file": ("e.csv", export(row("1", "A", "read", 3, "2025/01/01")), "text/csv")})
    assert r.status_code == 200 and r.json()["import"]["added"] == 1
    assert client.post("/api/import", files={"file": ("x.csv", b"a,b\n1,2\n", "text/csv")}).status_code == 400
    assert client.post("/api/settings", json={"goal": 40}).status_code == 200
    s = client.get("/api/stats").json()
    assert s["goal"] == 40 and s["kpis"]["books_read"] == 1
    assert len(client.get("/api/books").json()) == 1
    assert client.get("/").status_code == 200


# The 2026 Goodreads export has no "Average Rating" column and writes ratings as "4.0".
REAL_HEADER = [h for h in HEADER if h != "Average Rating"]
REAL_ROWS = '''\
10000001,"The Iron Baker (The Iron Baker, #1)",Nolan Harper,"Harper, Nolan",,"=""""","=""""",4.0,,Kindle Edition,514,2020,,2026/10/02,2026/10/02,,,read,,,,1,0
10000002,"The Iron Baker 4 (The Iron Baker, #4)",Nolan Harper,"Harper, Nolan",,"=""""","=""""",4.0,,Kindle Edition,537,2021,,,2026/10/04,,,read,,,,1,0
10000003,"The Iron Baker 5 (The Iron Baker, #5)",Nolan Harper,"Harper, Nolan",,"=""""","=""""",0,,Kindle Edition,651,2021,,,2026/10/05,,,read,,,,1,0
10000004,"The Iron Baker 7 (The Iron Baker, #7)",Nolan Harper,"Harper, Nolan",,"=""""","=""""",0,,Kindle Edition,559,2021,,,2026/10/05,currently-reading,currently-reading (#2),currently-reading,,,,1,0
90202302,"Iron Flame (The Empyrean, #2)",Rebecca Yarros,"Yarros, Rebecca",,"=""1649374178""","=""9781649374172""",0,Entangled: Red Tower Books,Hardcover,623,2023,2023,,2026/10/05,to-read,to-read (#225),to-read,,,,0,0
'''


def real_export(extra=""):
    return (",".join(REAL_HEADER) + "\n" + REAL_ROWS + extra).encode()


def test_real_export_format(conn):
    importer.import_csv(conn, real_export(), "goodreads_library_export.csv")
    b = dict(conn.execute("SELECT * FROM books WHERE book_id='90202302'").fetchone())
    assert b["isbn"] == "1649374178" and b["avg_rating"] is None
    assert conn.execute("SELECT my_rating FROM books WHERE book_id='10000001'").fetchone()[0] == 4
    assert conn.execute("SELECT isbn FROM books WHERE book_id='10000001'").fetchone()[0] is None


def test_read_without_date_is_inferred(conn):
    importer.import_csv(conn, real_export(), "e.csv")
    s = stats.compute(conn, date(2026, 10, 7))
    assert s["kpis"]["books_read"] == 3 and s["kpis"]["this_year_books"] == 3
    assert s["kpis"]["this_year_estimated"] == 2 and s["kpis"]["books_undated"] == 0
    # the undated books sit right below a dated one in the export, so they inherit its date (row order)
    src = dict(conn.execute("SELECT book_id, date_read_source FROM books").fetchall())
    assert src["10000002"] == "row_order" and src["10000001"] == "explicit"
    assert [d for d, _ in s["per_day"]] == ["2026-10-02"]
    recent = {b["id"]: b for b in s["recent"]}
    assert recent["10000003"]["estimated"] and not recent["10000001"]["estimated"]
    assert s["kpis"]["median_lag_days"] == 0  # estimated dates don't feed the shelf-to-finish wait
    assert s["has_avg"] is False and s["rating_scatter"] == []
    # the stored row keeps Goodreads' empty Date Read, so a real date arriving later is a logged change
    assert conn.execute("SELECT date_read FROM books WHERE book_id='10000003'").fetchone()[0] is None


def test_bulk_added_day_stays_undated(conn):
    backfill = "".join(f'{900 + i},"Old Book {i}",A Writer,"Writer, A",,"=""""","=""""",5.0,,Paperback,300,1990,1990,,2023/02/23,,,read,,,,1,0\n'
                       for i in range(stats.BACKFILL_DAY_MIN))
    importer.import_csv(conn, real_export(backfill), "e.csv")
    s = stats.compute(conn, date(2026, 10, 7))
    assert s["kpis"]["books_undated"] == stats.BACKFILL_DAY_MIN
    assert s["kpis"]["backfill_days"] == ["2023-02-23"]
    assert all(not d.startswith("2023") for d, _ in s["per_day"])
