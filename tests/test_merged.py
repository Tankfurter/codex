"""Tests for the merged features: series parsing, read-date inference, radar, discover, exports, calendar."""
import json
from datetime import date

import pytest

from app import db, goodreads, importer, series
from app.hardcover import clean_tags
from tests.test_app import export, row


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "m.db")


def test_title_series_parsing():
    p = goodreads.parse_title_series
    assert p("Dune (Dune, #1)")[1:] == ("Dune", 1.0, "1")
    assert p("The Way of Kings (The Stormlight Archive #1)")[1] == "The Stormlight Archive"
    assert p("Mistborn Trilogy (Mistborn, #1-3)")[1:] == ("Mistborn", None, "1-3")
    assert p("Defiance of the Fall: Volume XI")[1:3] == ("Defiance of the Fall", 11.0)
    assert p("Just A Book")[1] is None


def test_series_neighbour_inference():
    books = [
        {"book_id": "3", "title": "S 3 (Saga, #3)", "author": "A", "exclusive_shelf": "read", "date_read": "2024-03-10", "date_added": "2024-03-01"},
        {"book_id": "2", "title": "S 2 (Saga, #2)", "author": "A", "exclusive_shelf": "read", "date_read": None, "date_added": "2024-02-01"},
        {"book_id": "1", "title": "S 1 (Saga, #1)", "author": "A", "exclusive_shelf": "read", "date_read": "2024-03-01", "date_added": "2024-01-01"},
    ]
    goodreads.annotate(books)
    b = books[1]
    assert b["date_read_source"] == "series_neighbor" and b["effective_date_read"] == "2024-03-05"


def test_bulk_backfill_stays_undated():
    books = [{"book_id": str(i), "title": f"Old {i}", "author": "A", "exclusive_shelf": "read", "date_read": None,
              "date_added": "2023-02-23"} for i in range(goodreads.BULK_THRESHOLD)]
    goodreads.annotate(books)
    assert {b["date_read_source"] for b in books} == {"bulk_import_undated"}


def test_import_tracks_series_and_keeps_user_state(conn):
    importer.import_csv(conn, export(row("1", "Dune (Dune, #1)", "read", 5, "2024/03/02", read_count=1),
                                     row("2", "Dune Messiah (Dune, #2)")), "1.csv")
    s = conn.execute("SELECT * FROM tracked_series").fetchall()
    assert len(s) == 1 and s[0]["name"] == "Dune"
    conn.execute("UPDATE tracked_series SET muted = 1")
    importer.import_csv(conn, export(row("1", "Dune (Dune, #1)", "read", 5, "2024/03/02", read_count=1),
                                     row("2", "Dune Messiah (Dune, #2)", "read", 4, "2024/04/01", read_count=1)), "2.csv")
    assert conn.execute("SELECT COUNT(*), MAX(muted) FROM tracked_series").fetchone()[:] == (1, 1)
    assert conn.execute("SELECT COUNT(*) FROM books WHERE series_id IS NOT NULL").fetchone()[0] == 2


def _fake_series(conn):
    importer.import_csv(conn, export(row("1", "Dune (Dune, #1)", "read", 5, "2024/03/02", read_count=1),
                                     row("2", "Dune Messiah (Dune, #2)")), "1.csv")
    sid = conn.execute("SELECT id FROM tracked_series").fetchone()[0]
    series._store_series(conn, {"id": 99, "name": "Dune", "slug": "dune", "is_completed": False, "author": {"name": "A. Writer"},
                                "book_series": [
                                    {"position": 1, "book": {"id": 1, "title": "Dune", "release_date": "1965-08-01"}},
                                    {"position": 2, "book": {"id": 2, "title": "Dune Messiah", "release_date": "1969-01-01"}},
                                    {"position": 2.5, "book": {"id": 25, "title": "A Novella", "release_date": "1970-01-01"}},
                                    {"position": 3, "book": {"id": 3, "title": "Children of Dune", "release_date": "2099-01-01"}},
                                ]}, [sid])
    conn.execute("UPDATE tracked_series SET hardcover_series_id = 99, match_status = 'matched'")
    conn.commit()
    return sid


def test_radar(conn):
    sid = _fake_series(conn)
    r = series.build_radar(conn, today=date(2026, 1, 1))
    assert [e["title"] for e in r["out_now"]] == ["Dune Messiah"]  # the novella is an extra, #1 is read
    assert r["out_now"][0]["on_to_read"] and r["out_now"][0]["is_next"]
    assert [e["title"] for e in r["upcoming"]] == ["Children of Dune"]
    assert [e["title"] for e in r["up_next"]] == ["Dune Messiah"]
    assert r["status"][0]["state"] == "behind" and r["status"][0]["released"] == 2
    assert "A Novella" in [e["title"] for e in series.build_radar(conn, include_extras=True, today=date(2026, 1, 1))["out_now"]]
    rid = r["out_now"][0]["release_id"]
    conn.execute("UPDATE series_releases SET dismissed = 1 WHERE id = ?", (rid,))
    r = series.build_radar(conn, today=date(2026, 1, 1))
    assert not r["out_now"] and r["caught_up"][0]["series_id"] == sid


def test_discover_filters_library_and_radar(conn):
    _fake_series(conn)
    conn.execute("INSERT INTO hc_authors VALUES (7, 'A. Writer', 0)")
    conn.execute("""INSERT INTO hc_books (book_id, hc_book_id, match_method, author_ids, fetched_at)
                    VALUES ('1', 1, 'isbn', '[7]', 'x'), ('2', 2, 'isbn', '[7]', 'x')""")
    for bid, title, d in [(500, "Brand New Book", "2025-10-01"), (501, "Dune Messiah", "2025-11-01"),
                          (3, "Children of Dune", "2099-01-01"), (502, "Coming Later", "2026-06-01")]:
        conn.execute("INSERT INTO author_releases (hc_book_id, author_id, title, release_date, users_count) VALUES (?, 7, ?, ?, 50)", (bid, title, d))
    conn.execute("UPDATE books SET exclusive_shelf = 'read' WHERE book_id = '2'")
    d = series.discover(conn, today=date(2026, 1, 1))
    assert [e["title"] for e in d["recent"]] == ["Brand New Book"]  # Dune Messiah is in the library
    assert [e["title"] for e in d["upcoming"]] == ["Coming Later"]  # Children of Dune is on the series radar


def test_clean_tags():
    assert clean_tags(["Fantasy", "Fantasía", "DarkFantasy", "Action & Adventure", "litrpg", "adult", "スーパー"]) == \
        ["Fantasy", "Dark Fantasy", "Action and Adventure", "LitRPG"]


def test_match_scoring():
    good = series._score_series("The Stormlight Archive", "Brandon Sanderson",
                                {"name": "The Stormlight Archive", "author_name": "Brandon Sanderson", "primary_books_count": 5})
    bad = series._score_series("The Stormlight Archive", "Brandon Sanderson",
                               {"name": "Stormlight Archive Graphic Novel", "author_name": "Someone Else", "primary_books_count": 2})
    assert good >= 95 > bad
    assert not series.same_book_title("Mending Clockmakers", "Mending Clockmakers 3", 1.0)
    assert series.numbers_compatible("Towers of Brindle Volume VI", 6.0, "The Wandering Core Volume 6: Towers of Brindle, Book 6")
    assert series.numbers_compatible("Lanterns Rising", 6.0, "Lanterns Rising: Cartographers' Legacy, Book 6")
    assert not series.numbers_compatible("Candlewick", 1.0, "Candlewick 2: The Winter Academy")
    assert series.numbers_compatible("I, Robot", None, "I, Robot")


def test_api_merged_endpoints(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    c = db.connect(tmp_path / "api.db")
    monkeypatch.setattr(main, "conn", c)
    client = TestClient(main.app)
    client.post("/api/import", files={"file": ("e.csv", export(
        row("1", "Dune (Dune, #1)", "read", 4, "2024/03/02", read_count=1),
        row("2", "Dune Messiah (Dune, #2)", "read", 0, "")), "text/csv")})
    _fake_series_ids = c.execute("SELECT id FROM tracked_series").fetchone()[0]
    r = client.get("/api/radar").json()
    assert r["meta"]["has_token"] is False and len(r["unmatched"]) == 1
    assert client.post("/api/sync", json={}).status_code == 400  # no API key
    assert client.post(f"/api/series/{_fake_series_ids}/mute", json={"on": True}).status_code == 200
    assert len(client.get("/api/radar").json()["muted"]) == 1
    d = client.get("/api/dates").json()
    assert d["inferred"][0]["book_id"] == "2"
    csv_text = client.get("/api/export-clean").text
    lines = csv_text.splitlines()
    assert lines[0].startswith("Book Id,Title") and '="' not in csv_text
    assert "2024/03/02" in lines[2]  # Dune Messiah got its neighbour's date (row order)
    ics = client.get("/calendar.ics")
    assert ics.status_code == 200 and ics.text.startswith("BEGIN:VCALENDAR")
    s = client.get("/api/stats").json()
    assert s["kpis"]["books_read"] == 2 and s["crowd_source"] == "Goodreads"


def _push_fixture(conn):
    importer.import_csv(conn, export(
        row("1", "Dune (Dune, #1)", "read", 5, "2024/03/02", read_count=1),    # on HC as want-to-read, no rating
        row("2", "Dune Messiah (Dune, #2)", "read", 4, ""),                     # missing from HC
        row("3", "Emma", "to-read"),                                            # HC: read -> never downgraded
        row("4", "Persuasion", "read", 3, "2024/01/05", read_count=1),          # HC: DNF -> untouched
        row("5", "Ulysses", "read", 2, "2024/02/01", read_count=1)), "p.csv")  # HC: rated 4, has date
    for gid, hcid in [("1", 101), ("2", 102), ("3", 103), ("4", 104), ("5", 105)]:
        conn.execute("INSERT INTO hc_books (book_id, hc_book_id, match_method, fetched_at) VALUES (?, ?, 'isbn', 'x')", (gid, hcid))
    conn.commit()
    lib = [
        {"id": 1, "book_id": 101, "status_id": 1, "rating": None, "user_book_reads": [], "book": {"title": "Dune"}},
        {"id": 3, "book_id": 103, "status_id": 3, "rating": 5, "user_book_reads": [], "book": {"title": "Emma"}},
        {"id": 4, "book_id": 104, "status_id": 5, "rating": None, "user_book_reads": [], "book": {"title": "Persuasion"}},
        {"id": 5, "book_id": 105, "status_id": 3, "rating": 4, "user_book_reads": [{"id": 9, "finished_at": "2024-02-01"}],
         "book": {"title": "Ulysses"}},
    ]
    return lib


def test_push_plan_is_conservative(conn):
    from app import hcpush
    lib = _push_fixture(conn)
    acts = {(a["kind"], a["gr_id"]): a for a in hcpush.plan(conn, lib)}
    assert set(acts) == {("status", "1"), ("rating", "1"), ("date", "1"), ("add", "2")}
    assert acts[("date", "1")]["finished_at"] == "2024-03-02"
    assert acts[("add", "2")]["status_id"] == 3 and acts[("add", "2")]["rating"] == 4
    # Dune Messiah has no Date Read; its inferred date is only sent when allowed
    assert acts[("add", "2")]["finished_at"] and acts[("add", "2")]["inferred_date"]
    assert hcpush.plan(conn, lib, include_inferred=False)[-1]["finished_at"] is None
    # overwriting differing ratings is opt-in
    over = {(a["kind"], a["gr_id"]) for a in hcpush.plan(conn, lib, overwrite_ratings=True)}
    assert ("rating", "5") in over


def test_push_plan_matches_library_by_title(conn):
    from app import hcpush
    lib = _push_fixture(conn)
    # Hardcover has Dune Messiah under a different book id: don't add a duplicate
    lib.append({"id": 7, "book_id": 999, "status_id": 3, "rating": 4, "user_book_reads": [],
                "book": {"title": "Dune Messiah", "contributions": [{"author": {"name": "A. Writer"}}]}})
    kinds = {(a["kind"], a["gr_id"]) for a in hcpush.plan(conn, lib)}
    assert ("add", "2") not in kinds and ("date", "2") in kinds


def test_push_apply_calls_mutations(conn):
    from app import hcpush
    lib = _push_fixture(conn)
    calls = []

    class Fake:
        def query(self, gql, v=None):
            name = gql.split("{")[1].split("(")[0].strip()
            calls.append((name, v))
            return {name: {"id": 50, "error": None}}

    res = hcpush.apply(conn, Fake(), hcpush.plan(conn, lib), report=lambda m: None)
    assert res["done"] == {"add": 1, "status": 1, "rating": 1, "date": 1} and not res["errors"]
    names = [c[0] for c in calls]
    assert names.count("insert_user_book") == 1 and names.count("insert_user_book_read") == 2
    assert ("update_user_book", {"id": 1, "o": {"status_id": 3}}) in calls
