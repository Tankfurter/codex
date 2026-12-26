from app import aiexport, db, importer
from tests.test_app import export, row


def lines(tmp_path, *rows):
    c = db.connect(tmp_path / "t.db")
    importer.import_csv(c, export(*rows), "a.csv")
    text = aiexport.build(c)
    return text, text.split("\n\n", 1)[1].strip().splitlines()


def test_series_become_one_line_newest_first(tmp_path):
    text, out = lines(
        tmp_path,
        row("1", "Dune (Dune, #1)", "read", 5, "2024/01/02"), row("2", "Dune Messiah (Dune, #2)", "read", 3, "2024/03/02"),
        row("3", "Children of Dune (Dune, #3)", "read", 0, "2024/02/02"), row("4", "Heretics (Dune, #5)", "read", 4, "2024/02/03"),
        row("5", "Emma", "read", 4, "2025/05/01"), row("6", "Unread"), row("7", "Now (Thing, #1)", "currently-reading"))
    assert out == ["Emma | A. Writer | - | 4 | 2025-05", "Dune | A. Writer | 1-3,5 | 4 (3-5) | 2024-03"]
    assert "Reading now: Now by A. Writer" in text and "Unread" not in text


def test_titles_without_a_series_tag(tmp_path):
    other = row("6", "Cradle", "read", 4, "2024/01/01") | {"Author": "Somebody Else"}
    _, out = lines(
        tmp_path,
        row("1", "Herald", "read", 3, "2024/05/01"), row("2", "Herald 2: Rising", "read", 4, "2024/05/02"),
        row("3", "Richter 10", "read", 5, "2024/04/01"), row("4", "Fahrenheit 451", "read", 0, "2024/03/01"),
        row("5", "Unsouled (Cradle, #1)", "read", 5, "2024/02/01"), other)
    assert out == ["Herald | A. Writer | 1-2 | 3.5 | 2024-05", "Richter 10 | A. Writer | - | 5 | 2024-04",
                   "Fahrenheit 451 | A. Writer | - | - | 2024-03", "Unsouled (Cradle) | A. Writer | 1 | 5 | 2024-02",
                   "Cradle | Somebody Else | - | 4 | 2024-01"]


def test_empty_library_and_download(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    monkeypatch.setattr(main, "conn", db.connect(tmp_path / "api.db"))
    r = TestClient(main.app).get("/api/export-ai")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
