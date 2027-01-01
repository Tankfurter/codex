"""The Overview page around New Year, in timezones on both sides of UTC (needs node)."""
import json
import os
import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest

from app import db, importer, stats
from tests.test_app import export, row


@pytest.mark.parametrize("tz", ["America/Chicago", "UTC", "Pacific/Auckland"])
@pytest.mark.parametrize("today, day, days, best", [
    (date(2026, 12, 31), 365, 365, []),
    (date(2027, 1, 1), 1, 365, ["2026 (best)"]),
    (date(2027, 7, 1), 182, 365, ["2026 (best)"]),
    (date(2028, 12, 31), 366, 366, ["2026 (best)"]),
])
def test_overview_year(tmp_path, tz, today, day, days, best):
    if not shutil.which("node"):
        pytest.skip("node not installed")
    conn = db.connect(tmp_path / "o.db")
    importer.import_csv(conn, export(row("1", "Invented One", "read", 4, "2026/03/01", read_count=1),
                                     row("2", "Invented Two", "read", 4, "2026/12/30", read_count=1),
                                     row("3", "Invented Three", "read", 4, "2027/01/01", read_count=1)), "a.csv")
    db.set_setting(conn, "goal", 100)
    s = stats.compute(conn, today)
    r = subprocess.run(["node", str(Path(__file__).parent / "overview_mock.js")], input=json.dumps(s, default=str),
                       env={**os.environ, "TZ": tz}, capture_output=True, text=True, check=True)
    o = json.loads(r.stdout)
    assert f"books finished in {today.year} " in o["hero"]
    assert (o["day"], o["days"]) == (day, days)
    assert o["current"] == [str(today.year)] and o["highlighted"] == [today.year]
    assert o["best"] == best
    assert ("on track for" in o["hero"]) == (day >= 14)
