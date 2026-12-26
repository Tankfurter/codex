"""What's-next list, Audiobookshelf matching and clean-up, and Hardcover call saving. No network."""
import json
from datetime import date, timedelta

import pytest

from app import abs as abs_, db, hardcover, importer, series, want
from tests.test_app import export, row


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "n.db")


class FakeAbs:
    """Behaves like Audiobookshelf 2.38: un-finishing wipes the position, and moving the position un-finishes."""

    def __init__(self, items, progress):
        self._items, self.p, self.broken = items, progress, set()

    def libraries(self): return [{"id": "L", "name": "Books"}]
    def items(self, _): return [{"id": i, "addedAt": 1, "media": {"duration": 36000, "metadata": {
        "title": t, "authorName": a, "seriesName": f"{s} #{n}" if s and n else s or ""}}} for i, t, a, s, n in self._items]
    def series(self, _):
        names = {s for *_, s, _ in self._items if s}
        return [{"name": s, "books": [{"id": i[0]} for i in self._items if i[3] == s]} for s in names]
    def progress(self): return json.loads(json.dumps(self.p))

    def update_progress(self, updates):
        for u in updates:
            if u["libraryItemId"] in self.broken:
                continue
            p = self.p[u["libraryItemId"]]
            if u.get("isFinished") is True and not p["isFinished"]:
                p.update(isFinished=True, progress=1, finishedAt=u.get("finishedAt", 999))
            elif u.get("isFinished") is False and p["isFinished"]:
                p.update(isFinished=False, progress=0, currentTime=0, finishedAt=None)
            elif "progress" in u:
                p.update(progress=u["progress"], currentTime=u["currentTime"], lastUpdate=u.get("lastUpdate"))


def prog(p, fin=False, t=1000):
    return {"progress": p, "currentTime": 36000 * p, "duration": 36000, "isFinished": fin, "lastUpdate": t, "finishedAt": t if fin else None}


def hc_series(n=4, **kw):
    return {"id": 99, "name": "Saga", "slug": "saga", "is_completed": False, "author": {"name": "A. Writer"}, "book_series": [
        {"position": i, "book": {"id": i, "title": f"Title {'ABCDEFG'[i - 1]}x", "release_date": "2020-01-01" if i < n else "2099-01-01",
                                 "users_count": 10, "cached_tags": {"Genre": [{"tag": "Fantasy", "count": 9}, {"tag": "litrpg", "count": 5}]}}}
        for i in range(1, n + 1)], **kw}


ITEMS = [("i1", "Title Ax", "A. Writer", "Saga", "1"), ("i2", "Saga 2 (Unabridged)", "A. Writer", "Saga", None), ("i9", "Lone Book", "B. Other", None, None)]


def test_position_from_messy_titles():
    d = abs_.derive_position
    assert d("Keeper of Elmwood 3", "Keeper of Elmwood") == (3, 3)
    assert d("Jack Reacher 9: One Shot (Jeff Harding)", "Jack Reacher") == (9, 9)
    assert d("Painting the Mists: Volume 4: Painting the Mists, Books 10-12", "Painting the Mists") == (10, 12)
    assert d("Defiance of the Fall: Volume XI", "Defiance of the Fall") == (11, 11)
    assert d("Dungeon Crawler Carl", "Dungeon Crawler Carl") == (1, 1)
    assert d("Assassin's Quest", "Farseer") == (None, None)


def test_title_hit_does_not_confuse_book_one_with_the_series():
    assert abs_.title_hit("15 - Hyperion - Dan Simmons - 1989", "Hyperion", ["Hyperion Cantos"])
    assert not abs_.title_hit("Dungeon Crawler Carl: Carl's Doomsday Scenario", "Dungeon Crawler Carl", ["Dungeon Crawler Carl"])


def test_entry_counts(conn):
    importer.import_csv(conn, export(row("1", "Title Ax (Saga, #1)", "read", 5, "2024/03/02", read_count=1)), "1.csv")
    abs_.sync(conn, FakeAbs(ITEMS, {"i2": prog(.5)}))
    want.add(conn, "Saga", "A. Writer", desire=5, hardcover_series_id=99, hc_data=hc_series())
    e = want.listing(conn)[0]
    assert (e["total_books"], e["read"], e["left"], e["downloaded"], e["ready"], e["announced"]) == (3, 1, 2, 2, 1, 1)
    assert e["stage"] == "partial" and e["next"]["position"] == 2 and [m["position"] for m in e["missing"]] == [3]
    assert e["category"] == "LitRPG" and e["is_complete"] is False
    want.update(conn, e["id"], {"is_complete": True, "status": "done"})
    e = want.listing(conn)[0]
    assert e["is_complete"] is True and e["finished_at"]
    with pytest.raises(want.Duplicate):
        want.add(conn, "The Saga", "A. Writer", hardcover_series_id=99)


def test_on_kindle_needs_no_downloads(conn):
    abs_.sync(conn, FakeAbs(ITEMS, {}))
    wid = want.add(conn, "Saga", "A. Writer", hardcover_series_id=99, hc_data=hc_series())
    typed = want.add(conn, "Typed", "Z", total_books=2, source="kindle")
    want.update(conn, wid, {"source": "kindle"})
    by = {e["id"]: e for e in want.listing(conn)}
    e = by[wid]
    assert e["stage"] == "kindle" and e["missing"] == [] and [m["position"] for m in e["on_kindle"]] == [3]
    assert (e["downloaded"], e["ready"], e["left"]) == (2, 2, 3)  # still what's really on Audiobookshelf
    assert by[typed]["stage"] == "kindle" and by[typed]["missing"] == [] and len(by[typed]["on_kindle"]) == 2
    want.update(conn, wid, {"source": None})
    e = next(e for e in want.listing(conn) if e["id"] == wid)
    assert e["stage"] == "partial" and [m["position"] for m in e["missing"]] == [3] and e["on_kindle"] == []


def test_author_comes_from_the_books_when_the_series_has_none(monkeypatch):
    by = lambda *names: {"book": {"contributions": [{"contribution": c, "author": {"name": n}} for c, n in names]}}
    data = [{"id": 1, "author": None, "book_series": [by((None, "A. Writer"), ("Author", "B. Other")), by(("Narrator", "N"), ("Author", "A. Writer")), by(("Author", "B. Other"))]},
            {"id": 2, "author": {"name": "Known"}, "book_series": [by(("Author", "X"))]}, {"id": 3, "author": None, "book_series": [by(("Author", "X")), by(("Author", "Y"))]}]
    c, sent = hardcover.HardcoverClient("t"), []
    monkeypatch.setattr(c, "query", lambda q, v, **k: sent.append(q) or {"series": data})
    assert [(s["author"] or {}).get("name") for s in c.fetch_series_batch([1, 2, 3], tags=True)] == ["A. Writer", "Known", None]  # a tie says nothing
    assert "cached_tags" in sent[0] and "contributions" in sent[0] and sent[0].count("{") == sent[0].count("}")


def test_correcting_the_author(conn):
    wid = want.add(conn, "Saga", hardcover_series_id=99, hc_data=hc_series(author=None))
    e = want.listing(conn)[0]
    assert e["author"] == ""
    want.update(conn, wid, {"author": "A. Writer"})
    assert want.listing(conn)[0]["author"] == "A. Writer"
    assert tuple(conn.execute("SELECT author, normalized_key FROM tracked_series").fetchone()) == ("A. Writer", "saga|a writer")
    want.relinked(conn, e["series_id"], "Someone", "New Name")
    assert want.listing(conn)[0]["author"] == "A. Writer"  # typed by you: kept
    want.relinked(conn, e["series_id"], "A. Writer", "New Name")
    assert want.listing(conn)[0]["author"] == "New Name"


def test_wanted_series_stay_off_the_radar_until_started(conn):
    wid = want.add(conn, "Saga", "A. Writer", hardcover_series_id=99, hc_data=hc_series())
    r = series.build_radar(conn)
    assert not r["out_now"] and not r["upcoming"] and not r["unmatched"]
    importer.import_csv(conn, export(row("1", "Title Ax (Saga, #1)", "read", 5, "2024/03/02", read_count=1)), "1.csv")
    assert [e["position"] for e in series.build_radar(conn)["out_now"]] == [2, 3]
    want.remove(conn, wid)  # a series you've started survives leaving the list
    assert conn.execute("SELECT COUNT(*) FROM tracked_series").fetchone()[0] == 1


def test_remove_forgets_unstarted_series(conn):
    want.remove(conn, want.add(conn, "Saga", "A. Writer", hardcover_series_id=99, hc_data=hc_series()))
    assert conn.execute("SELECT (SELECT COUNT(*) FROM tracked_series) + (SELECT COUNT(*) FROM series_releases)").fetchone()[0] == 0


def test_single_book_and_unmatched_series_use_audiobookshelf(conn):
    abs_.sync(conn, FakeAbs(ITEMS, {"i9": prog(1, True)}))
    want.add(conn, "Lone Book", "B. Other", kind="book")
    want.add(conn, "Saga", "A. Writer", total_books=5)
    by = {e["name"]: e for e in want.listing(conn)}
    assert by["Lone Book"]["stage"] == "caught_up"
    assert (by["Saga"]["total_books"], by["Saga"]["downloaded"], by["Saga"]["ready"]) == (5, 2, 2)


def test_finish_only_past_threshold_dated_and_undoable(conn):
    items = [(k, k, "A", None, None) for k in ("done", "low", "edge", "high", "bad")]
    fake = FakeAbs(items, {"done": prog(1, True), "low": prog(.8), "edge": prog(.85), "high": prog(.97, t=555), "bad": prog(.99), "gone": prog(.99)})
    abs_.sync(conn, fake)
    assert [b["item_id"] for b in abs_.finish_plan(conn, fake)] == ["high", "bad"]
    fake.broken = {"bad"}
    r = abs_.finish(conn, fake)
    assert [b["item_id"] for b in r["finished"]] == ["high"] and [b["item_id"] for b in r["failed"]] == ["bad"]
    assert fake.p["high"]["finishedAt"] == 555 and not fake.p["edge"]["isFinished"] and not fake.p["gone"]["isFinished"]
    assert conn.execute("SELECT is_finished FROM abs_items WHERE item_id = 'high'").fetchone()[0] == 1
    assert abs_.last_batch(conn)["books"] == 1
    assert abs_.undo_finish(conn, fake, r["batch"]) == {"restored": 1}
    assert fake.p["high"]["progress"] == .97 and fake.p["high"]["currentTime"] == 36000 * .97 and fake.p["high"]["lastUpdate"] == 555
    assert abs_.last_batch(conn) is None


def test_failed_sync_keeps_old_mirror(conn):
    fake = FakeAbs(ITEMS, {})
    abs_.sync(conn, fake)
    fake.items = lambda _: (_ for _ in ()).throw(abs_.AbsError("down"))
    with pytest.raises(abs_.AbsError):
        abs_.sync(conn, fake)
    assert conn.execute("SELECT COUNT(*) FROM abs_items").fetchone()[0] == 3


def test_sheet_parsing():
    r = want.parse_sheet("Series\tAuthor\t# of Books\tCatagory\tComplete\tDownloaded\n"
                         "Saga\tA. Writer\t7\tLitRPG\tYes\tx\nOther\tB\t\t\tNo\t\n\t\t\t\t\t\n")
    assert r["ignored"] == ["Downloaded"] and len(r["rows"]) == 2
    assert r["rows"][0] == {"name": "Saga", "author": "A. Writer", "category": "LitRPG", "notes": None, "tags": None, "total_books": 7,
                            "is_complete": 1, "status": "want", "desire": 3}
    assert r["rows"][1]["is_complete"] == 0
    s = want.parse_sheet("Name,Status,Priority\nA,Ongoing,High\nB,Reading,9\nC,Complete,2")["rows"]
    assert [(x["status"], x["desire"], x.get("is_complete")) for x in s] == [("want", 5, 0), ("reading", 4, None), ("want", 2, 1)]
    with pytest.raises(ValueError):
        want.parse_sheet("Foo,Bar\n1,2")


# ---------------------------------------------------------------- Hardcover budget ----
@pytest.fixture
def hc(tmp_path, monkeypatch):
    monkeypatch.setattr(hardcover, "CACHE_DB", tmp_path / "c.db")
    c = hardcover.HardcoverClient("t", min_interval=0)
    sent = []

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self): return b'{"data": {"search": {"results": {"hits": [{"document": {"id": 1}}]}}}}'
    monkeypatch.setattr(hardcover.urllib.request, "urlopen", lambda *a, **k: sent.append(1) or Resp())
    return c, sent


def test_searches_are_cached_and_counted(hc):
    c, sent = hc
    assert c.search_series("Dune") == c.search_series(" Dune ") == [{"id": 1}]
    assert len(sent) == 1 and hardcover.usage()["today"] == 1 and hardcover.usage()["cached_today"] == 1
    c.query("mutation { x }"); c.query("mutation { x }")
    assert len(sent) == 3  # writes and plain queries are never cached


def test_daily_cap(hc, monkeypatch):
    c, sent = hc
    monkeypatch.setattr(hardcover, "DAILY_LIMIT", 1)
    c.search_series("Dune")
    with pytest.raises(hardcover.HardcoverError, match="budget"):
        c.search_series("Emma")
    assert len(sent) == 1 and c.search_series("Dune")  # cached answers still work


def test_only_stale_series_are_refetched(conn):
    today = date(2026, 6, 1)
    ago = lambda n: (today - timedelta(days=n)).isoformat() + "T00:00:00Z"
    for hc_id, done, last in [(1, 0, 1), (2, 0, 4), (3, 1, 10), (4, 1, 31), (5, 0, 1)]:
        conn.execute("INSERT INTO tracked_series (name, author, normalized_key, hardcover_series_id, match_status, is_completed, last_synced_at) "
                     "VALUES (?, '', ?, ?, 'matched', ?, ?)", (str(hc_id), str(hc_id), hc_id, done, ago(last)))
    conn.execute("INSERT INTO series_releases (series_id, hardcover_book_id, title, release_date) VALUES (5, 50, 'Soon', '2026-06-20')")
    assert set(series.due_series(conn, today=today)) == {2, 4, 5}
    assert set(series.due_series(conn, force=True, today=today)) == {1, 2, 3, 4, 5}


def test_api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    monkeypatch.setattr(main, "conn", db.connect(tmp_path / "api.db"))
    fake = FakeAbs(ITEMS, {"i1": prog(.95)})
    monkeypatch.setattr(abs_, "AbsClient", lambda *a: fake)
    c = TestClient(main.app)
    assert c.post("/api/abs/sync").json()["items"] == 3
    e = c.post("/api/want", json={"name": "Saga", "author": "A. Writer", "desire": 4})
    assert e.status_code == 201 and e.json()["match_status"] == "pending"
    wid = e.json()["id"]
    assert c.post("/api/want", json={"name": "saga", "author": "A. Writer"}).status_code == 409
    assert c.patch(f"/api/want/{wid}", json={"desire": 9}).status_code == 422
    assert c.patch(f"/api/want/{wid}", json={"desire": None}).status_code == 400
    assert c.patch(f"/api/want/{wid}", json={"category": "Epic"}).json()["category"] == "Epic"
    assert c.patch(f"/api/want/{wid}", json={"source": "kindle"}).json()["source"] == "kindle"
    assert c.patch(f"/api/want/{wid}", json={"source": "tape"}).status_code == 422
    assert c.patch(f"/api/want/{wid}", json={"source": None}).json()["source"] is None
    assert c.get("/api/want/search?q=sag").json()["local"][0]["listed"] is True
    assert c.post("/api/want/import", json={"text": "Series\nNew One\nSaga"}).json()["added"] == ["New One"]  # Saga is recognised even without its author
    assert len(c.get("/api/abs/finish").json()) == 1 and not fake.p["i1"]["isFinished"]
    batch = c.post("/api/abs/finish", json={}).json()["batch"]
    assert fake.p["i1"]["isFinished"] and c.get("/api/abs/status").json()["undoable"]["books"] == 1
    assert c.post("/api/abs/finish/undo", json={"batch": batch}).json()["restored"] == 1
    assert c.get("/api/summary").json()["audiobookshelf"]["books"] == 3
    assert c.delete(f"/api/want/{wid}").status_code == 200 and c.delete(f"/api/want/{wid}").status_code == 404
