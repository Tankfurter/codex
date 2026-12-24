"""Google Sheet sync, against the real Apps Script running on a mock spreadsheet (needs node), and the Goodreads to-do list."""
import json
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from app import abs as abs_, db, importer, sheet, want
from tests.test_app import export, row
from tests.test_next import FakeAbs, hc_series, prog


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "s.db")


class Sheet:
    def __init__(self, conn):
        self.p = subprocess.Popen(["node", str(Path(__file__).parent / "sheet_mock.js")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.secret, self.fail_write, self.before_write = None, False, None
        self.ask(script=sheet.script(conn))
        self.secret = db.get_setting(conn, "sheet_secret")

    def ask(self, **m):
        self.p.stdin.write(json.dumps(m) + "\n"); self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def __call__(self, action, **body):
        if action == "write":
            if self.before_write:
                self.before_write()
            if self.fail_write:
                raise sheet.SheetError("offline")
        r = self.ask(post={"secret": self.secret, "action": action, **body})
        if not r["ok"]:
            raise sheet.SheetError(r["error"])
        return r["rows"]

    def rows(self): return {r["Series"]: r for r in self("read")}
    def set(self, name, col, value):
        c = sheet.COLUMNS.index(col)
        self.ask(eval=f"put(grid.findIndex(r => r[0] === {json.dumps(name)}) + 1, {c + 1}, {json.dumps(value)})")
    def add(self, **cells):
        self.ask(eval=f"grid.push({json.dumps([cells.get(c.replace(' ', '_'), '') for c in sheet.COLUMNS])})")
    def delete(self, name): self.ask(eval=f"grid.splice(grid.findIndex(r => r[0] === {json.dumps(name)}), 1)")


@pytest.fixture
def gs(conn):
    if not shutil.which("node"):
        pytest.skip("node not installed")
    s = Sheet(conn)
    yield s
    s.p.kill()


def entry(conn, name): return next(e for e in want.listing(conn) if e["name"] == name)


def test_first_sync_fills_the_tab_and_the_second_is_quiet(conn, gs):
    want.add(conn, "Saga", "A. Writer", desire=5, hardcover_series_id=99, hc_data=hc_series(), notes="=SUM(1) & more\r\nline two", tags="Cozy, Slow burn")
    want.add(conn, "Other", status="waiting")
    assert sheet.sync(conn, gs)["added_to_sheet"] == ["Saga", "Other"]
    r = gs.rows()["Saga"]
    assert (r["Status"], r["Desire"], r["Books out"], r["Left"], r["Audiobooks"], r["Next book"]) == ("Want to read", "5", "3", "3", "Need to download", "#1 Title Ax")
    assert r["Notes"].startswith("=SUM(1)") and gs.rows()["Other"]["Status"] == "Waiting for release"
    assert sheet.sync(conn, gs)["summary"] == "already in step"


def test_edits_flow_both_ways(conn, gs):
    a, b = want.add(conn, "Alpha", "X"), want.add(conn, "Beta", "Y")
    sheet.sync(conn, gs)
    gs.set("Alpha", "Desire", 5); gs.set("Alpha", "Status", "Done"); gs.set("Alpha", "Series", "Alpha Prime")
    want.update(conn, b, {"notes": "from the app", "desire": 1})
    gs.add(Series="Gamma", Author="Z", Status="Reading", Books_out="7")
    r = sheet.sync(conn, gs)
    assert r["added_here"] == ["Gamma"] and not r["clashes"] and not r["problems"] and len(r["changed_here"]) == 3
    assert (entry(conn, "Alpha Prime")["id"], entry(conn, "Alpha Prime")["desire"], entry(conn, "Alpha Prime")["status"]) == (a, 5, "done")
    assert (entry(conn, "Gamma")["status"], entry(conn, "Gamma")["total_books"]) == ("reading", 7)
    assert gs.rows()["Beta"]["Notes"] == "from the app" and gs.rows()["Beta"]["Desire"] == "1" and gs.rows()["Gamma"]["App ID"]
    assert sheet.sync(conn, gs)["summary"] == "already in step"


def test_clash_bad_value_and_computed_cells(conn, gs):
    a = want.add(conn, "Alpha", "X", notes="old")
    sheet.sync(conn, gs)
    want.update(conn, a, {"notes": "app"})
    gs.set("Alpha", "Notes", "sheet"); gs.set("Alpha", "Desire", "loads"); gs.set("Alpha", "Read", 99)
    r = sheet.sync(conn, gs)
    assert r["clashes"] == [{"name": "Alpha", "column": "Notes", "app": "app", "sheet": "sheet"}] and len(r["problems"]) == 1
    assert entry(conn, "Alpha")["notes"] == "sheet" and entry(conn, "Alpha")["desire"] == 3
    assert (gs.rows()["Alpha"]["Desire"], gs.rows()["Alpha"]["Read"]) == ("3", "0")


def test_removals_both_ways_and_accidental_wipe(conn, gs):
    ids = [want.add(conn, f"S{i}", "X") for i in range(8)]
    sheet.sync(conn, gs)
    want.remove(conn, ids[0]); gs.delete("S1")
    r = sheet.sync(conn, gs)
    assert r["removed_from_sheet"] == ["S0"] and r["removed_here"] == ["S1"] and len(gs.rows()) == len(want.listing(conn)) == 6
    gs.ask(eval="grid.splice(1, 5)")
    with pytest.raises(sheet.ManyMissing):
        sheet.sync(conn, gs)
    assert len(want.listing(conn)) == 6
    sheet.sync(conn, gs, missing="restore")
    assert len(gs.rows()) == len(want.listing(conn)) == 6


def test_nothing_is_lost_when_a_write_fails_or_races(conn, gs):
    a = want.add(conn, "Alpha", "X")
    sheet.sync(conn, gs)
    want.update(conn, a, {"notes": "keep me"}); gs.set("Alpha", "Desire", 4); gs.add(Series="New")
    gs.fail_write = True
    with pytest.raises(sheet.SheetError):
        sheet.sync(conn, gs)
    gs.fail_write = False
    r = sheet.sync(conn, gs)
    assert gs.rows()["Alpha"]["Notes"] == "keep me" and entry(conn, "Alpha")["desire"] == 4 and not r["clashes"]
    assert len(want.listing(conn)) == len(gs.rows()) == 2 and gs.rows()["New"]["App ID"]
    # you type in a cell between our read and our write
    want.update(conn, a, {"category": "app"})
    gs.before_write = lambda: gs.set("Alpha", "Category", "typed just now")
    sheet.sync(conn, gs)
    gs.before_write = None
    assert gs.rows()["Alpha"]["Category"] == "typed just now"
    sheet.sync(conn, gs)
    assert entry(conn, "Alpha")["category"] == "typed just now"


def test_wrong_secret_copied_row_and_moved_columns(conn, gs):
    want.add(conn, "Alpha", "X")
    sheet.sync(conn, gs)
    assert gs.ask(post={"secret": "nope", "action": "read"})["ok"] is False
    gs.ask(eval="grid.push([...grid[1]]), put(3, 1, 'Copied')")  # duplicate a row, then rename it
    assert sheet.sync(conn, gs)["added_here"] == ["Copied"]
    assert len({r["App ID"] for r in gs.rows().values()}) == 2
    gs.ask(eval="grid.forEach(r => r.unshift(r.pop()))")  # move the last column to the front
    assert sheet.sync(conn, gs)["summary"] == "already in step"


def test_only_google_web_app_addresses(conn):
    sheet.script(conn)
    for bad in ("http://localhost:8000/", "https://script.google.com.evil.com/macros/s/x/exec", "https://docs.google.com/spreadsheets/d/x/edit"):
        with pytest.raises(sheet.SheetError):
            sheet.caller(conn, bad)
    assert sheet.caller(conn, "https://script.google.com/macros/s/AKfy-x_1/exec")


# ------------------------------------------------------------ the user's real layout ----
def test_freeform_sheet():
    r = want.parse_sheet(",,,,,,,\nBook Series,Book Count,Author,Details,Status,Desire to read,Types of Relationshps and content,Is it complete?\n"
                         'A,5,X,,Complete,4,,\nB,5,X,Good,Staged to audiobookshelf,2,"Cozy, Slow burn",Yes\nC,6,X,,Waiting for final release,,,No\n'
                         "D,5,X,Sci-fi,First one is on audible,,,\nE,15,X,,Staged to audiobookshelf,Complete,,\nB,9,X,More,,5,,\n")
    rows = {x["name"]: x for x in r["rows"]}
    assert not r["ignored"] and len(r["rows"]) == 5
    assert (rows["A"]["status"], rows["A"].get("is_complete")) == ("done", None)  # you're done, not the series
    assert (rows["B"]["status"], rows["B"]["is_complete"], rows["B"]["tags"], rows["B"]["desire"], rows["B"]["notes"]) == ("want", 1, "Cozy, Slow burn", 2, "Good")
    assert rows["C"]["status"] == "waiting" and rows["C"]["is_complete"] == 0
    assert rows["D"]["notes"] == "Sci-fi (First one is on audible)" and rows["E"]["status"] == "done"


def test_misspelt_names_find_the_tracked_series(conn):
    conn.execute("INSERT INTO tracked_series (name, author, normalized_key) VALUES ('Copper Apocalypse', 'Martin Wells', 'k')")
    assert want.find_tracked(conn, "Copper Apocolpyse", "Martin Wells")
    assert not want.find_tracked(conn, "Copper Apocalypse UK", "Martin Wells") and not want._misspelt("mountain village 2", "mountain village 3")


# --------------------------------------------------------------- missing on Goodreads ----
def test_missing_on_goodreads(conn):
    ms = lambda d: int(datetime.fromisoformat(d + "T12:00").timestamp() * 1000)
    items = [("a", "Saga Trilogy 02 - Mad Ship", "A. Writer", None, None), ("b", "Saga 3", "A. Writer", "Saga", "3"), ("c", "Other One", "Z", None, None)]
    items += [(f"x{i}", f"Bulk {i}x", "Q", None, None) for i in range(8)]
    p = {"a": prog(1, True), "b": prog(1, True, ms("2026-05-02")), "c": prog(.5)} | {f"x{i}": prog(1, True, ms("2026-10-08")) for i in range(8)}
    importer.import_csv(conn, export(row("1", "The Mad Ship (Saga, #2)", "read", 5, "2024/03/02", read_count=1),
                                     row("7", "Saga 3 (Saga, #3)", "to-read")), "1.csv")
    abs_.sync(conn, FakeAbs(items, p))
    m = {b["item_id"]: b for b in abs_.missing_on_goodreads(conn)}
    assert "a" not in m and "c" not in m and len(m) == 9
    assert (m["b"]["finished"], m["b"]["date_reliable"], m["b"]["goodreads_shelf"]) == ("2026-05-02", True, "to-read")
    assert m["b"]["goodreads_url"].endswith("/book/show/7") and not m["x1"]["date_reliable"] and "search?q=Bulk+1x" .lower() in m["x1"]["goodreads_url"].lower()


# ------------------------------------------------------------------ found while importing ----
def test_one_shared_word_is_not_a_match():
    from app.series import _score_series
    sc = lambda a, b: _score_series(a, "Nolan Harper", {"name": b, "author_name": "Nolan Harper", "books_count": 6})
    assert sc("Harvest", "Harvest Road") < 80 and sc("Lighthouse", "Lighthouse (Nolan Harper)") >= 95
    assert sc("Patient Hunter", "The Patient Hunter") >= 95 and sc("Gathering Storms", "SkyVerse: Gathering Storms") >= 95


def test_undated_books_count_as_out_up_to_your_own_total(conn):
    hc = hc_series(4)
    for bs in hc["book_series"]:
        bs["book"]["release_date"] = None
    want.add(conn, "Saga", "A. Writer", hardcover_series_id=99, hc_data=hc, total_books=3)
    e = want.listing(conn)[0]
    assert (e["total_books"], e["announced"]) == (3, 1)


def test_batched_matching_saves_calls(conn):
    from app import series
    calls = []

    class Client:
        def search_series_many(self, qs): calls.append(qs); return [[{"id": 7, "name": "S1", "author_name": "X", "books_count": 3}] if q.startswith("S1") else [] for q in qs]
        def search_series(self, *a, **k): raise AssertionError("already searched")
    for i in range(7):
        want.add(conn, f"S{i}", "X")
    assert series.match_series(conn, Client(), report=lambda m: None) == (1, 6)
    assert [len(c) for c in calls] == [5, 2, 5, 1]


def test_connect_errors_name_the_real_cause_and_short_address_is_tried(conn, monkeypatch):
    assert "asked for a sign-in" in sheet.explain(200, "https://accounts.google.com/v3/signin", "<title>Sign in</title>")
    assert "doesn't contain" in sheet.explain(200, "https://script.google.com/x", "<p>Script function not found: doPost</p>")
    assert "hasn't been allowed" in sheet.explain(200, "https://script.google.com/x", "Authorization is required to perform that action.")
    tried = []

    def caller(c, url):
        def call(action):
            tried.append(url)
            if "/a/" in url:
                raise sheet.SheetError("sign-in")
        return call
    monkeypatch.setattr(sheet, "caller", caller)
    sheet.connect(conn, "https://script.google.com/a/macros/example.com/s/AK_1-x/exec")
    assert tried == ["https://script.google.com/macros/s/AK_1-x/exec"] == [db.get_setting(conn, "sheet_url")]


# ------------------------------------------------------------------------ not interested ----
def test_one_dot_hides_costs_nothing_and_comes_back(conn, gs):
    from app import series
    a = want.add(conn, "Alpha", "X", desire=1)

    class NoCalls:
        def __getattr__(self, name): raise AssertionError("no Hardcover calls for hidden series")
    assert entry(conn, "Alpha")["hidden"] and series.match_series(conn, NoCalls(), report=lambda m: None) == (0, 0)
    assert want.local_matches(conn, "alpha")[0]["hidden"]
    sheet.sync(conn, gs)
    gs.set("Alpha", "Desire", 4)  # the sheet's Desire column works the same way
    sheet.sync(conn, gs)
    assert not entry(conn, "Alpha")["hidden"]
    want.update(conn, a, {"desire": 1, "status": "reading"})
    assert not entry(conn, "Alpha")["hidden"]  # never hide what you're in the middle of


def test_listing_filters(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    monkeypatch.setattr(main, "conn", db.connect(tmp_path / "f.db"))
    c = TestClient(main.app)
    for n, d, k in (("A", 2, True), ("B", 3, None), ("C", 1, False)):
        assert c.post("/api/want", json={"name": n, "desire": d, "is_complete": k, "category": "Epic"}).status_code == 201
    names = lambda q="": sorted(e["name"] for e in c.get(f"/api/want{q}").json())
    assert names() == ["A", "B"] and names("?hidden=only") == ["C"] and names("?hidden=yes") == ["A", "B", "C"]
    assert names("?complete=yes") == ["A"] and names("?complete=unknown") == ["B"] and names("?q=c&category=epic") == ["A", "B", "C"]


def test_missing_books_are_numbered_when_only_a_count_is_known(conn):
    want.add(conn, "Uncharted", "X", total_books=3)
    assert entry(conn, "Uncharted")["missing"] == [{"position": n, "title": None} for n in (1, 2, 3)]


def test_about_asks_hardcover_once_for_everything(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    c = db.connect(tmp_path / "a.db"); monkeypatch.setattr(main, "conn", c)
    a = want.add(c, "Saga", "A. Writer", hardcover_series_id=99, hc_data=hc_series())
    b = want.add(c, "Other", "B", hardcover_series_id=98, hc_data={**hc_series(), "id": 98, "name": "Other"})
    calls = []

    class HC:
        def __init__(self, **k): pass
        def about_series(self, ids): calls.append(sorted(ids)); return {i: {"blurb": "<p>Hi &amp; bye</p>", "image": None} for i in ids}
    monkeypatch.setattr(main, "HardcoverClient", HC)
    t = TestClient(main.app)
    assert t.get(f"/api/want/{a}/about").json()["blurb"] == t.get(f"/api/want/{b}/about").json()["blurb"] == "Hi & bye"
    assert calls == [[98, 99]] and t.get("/api/want/999/about").status_code == 404 and t.get("/api/abs/cover/nope").status_code == 404
