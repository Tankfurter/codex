import asyncio
import csv
import io
import logging
import os
import threading
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import db, hcpush, importer, series, stats
from .goodreads import ws
from .hardcover import HardcoverClient, HardcoverError, load_token

STATIC = Path(__file__).parent / "static"
INBOX = db.DATA_DIR / "inbox"
AUTO_SYNC_HOURS = float(os.environ.get("AUTO_SYNC_HOURS", "24"))  # 0 disables the daily Hardcover sync
log = logging.getLogger("bookstats")

conn = db.connect()
lock = threading.Lock()  # one sqlite connection shared by the threadpool

# ------------------------------------------------------------- background sync ----
JOB = {"running": False, "message": "", "last_error": "", "last_summary": "", "started_at": None}
_job_lock = threading.Lock()


def _db_path() -> str:
    return conn.execute("PRAGMA database_list").fetchone()["file"]


def start_job(label: str, fn) -> bool:
    """Run fn(conn, report) -> result dict in a thread with its own connection. One Hardcover job at a time
    (sync or push), so they never interleave or blow the API rate limit. False if one is already running."""
    if not load_token() or not _job_lock.acquire(blocking=False):
        return False
    JOB.update(running=True, message=f"Starting {label}…", last_error="", kind=label,
               started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))

    def work():
        c = db.connect(_db_path())
        try:
            res = fn(c, lambda m: JOB.update(message=m))
            JOB.update(last_summary=res["summary"], message=res["summary"], last_result=res)
            if res.get("enrich_error") or res.get("author_error"):
                JOB["last_error"] = res.get("enrich_error") or res.get("author_error")
            if res.get("errors"):
                JOB["last_error"] = f"{len(res['errors'])} changes failed, e.g. {res['errors'][0]['title']}: {res['errors'][0]['error']}"
        except Exception as e:  # noqa: BLE001
            log.exception("%s failed", label)
            JOB.update(last_error=str(e), message="")
        finally:
            c.close()
            JOB["running"] = False
            _job_lock.release()

    threading.Thread(target=work, daemon=True, name=f"hardcover-{label}").start()
    return True


def start_sync(retry_unmatched=False, enrich=True, reason="manual") -> bool:
    return start_job(f"sync ({reason})", lambda c, report: series.run_sync(c, retry_unmatched, enrich, report=report))


def sync_due() -> bool:
    if not AUTO_SYNC_HOURS or not load_token():
        return False
    with lock:
        last = series.last_sync(conn)
        pending = conn.execute("SELECT COUNT(*) FROM tracked_series WHERE match_status = 'pending' AND muted = 0").fetchone()[0]
    if pending:
        return True
    if not last:
        return True
    age = datetime.now(timezone.utc) - datetime.fromisoformat(last.replace("Z", "+00:00"))
    return age > timedelta(hours=AUTO_SYNC_HOURS)


def after_import(result: dict):
    """Fresh books or series → enrich and sync them in the background."""
    if not result.get("duplicate") and (result.get("new_series") or result["import"]["added"] or result["import"]["updated"]):
        start_sync(reason="new import")


def scan_inbox():
    """Import any CSV dropped into data/inbox, then move it to inbox/done (or inbox/failed)."""
    INBOX.mkdir(parents=True, exist_ok=True)
    for path in sorted(INBOX.glob("*.csv")):
        dest = "done"
        try:
            with lock:
                result = importer.import_csv(conn, path.read_bytes(), path.name)
            log.warning("inbox: imported %s -> %s", path.name, result["import"])
            after_import(result)
        except Exception:
            log.exception("inbox: failed to import %s", path.name)
            dest = "failed"
        (INBOX / dest).mkdir(exist_ok=True)
        path.rename(INBOX / dest / f"{datetime.now():%Y%m%d-%H%M%S}_{path.name}")


async def background_loop():
    tick = 0
    while True:
        await asyncio.to_thread(scan_inbox)
        if tick % 30 == 0 and await asyncio.to_thread(sync_due):  # every 30 min
            start_sync(reason="scheduled")
        tick += 1
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app):
    task = asyncio.create_task(background_loop())
    yield
    task.cancel()


app = FastAPI(title="Bookstats", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


# ------------------------------------------------------------------ reading stats ----
@app.get("/api/stats")
def get_stats():
    with lock:
        return stats.compute(conn)


@app.get("/api/books")
def get_books():
    with lock:
        rows = conn.execute(
            """SELECT b.book_id, b.title, b.author, b.my_rating, COALESCE(b.avg_rating, h.rating) AS avg_rating,
                      COALESCE(b.pages, h.pages) AS pages, b.exclusive_shelf, b.date_read, b.effective_date_read,
                      b.date_read_source, b.date_added, b.orig_pub_year, b.year_published, b.bookshelves, b.read_count,
                      b.series_name, b.series_position_raw, h.genres, h.hc_slug
               FROM books b LEFT JOIN hc_books h ON h.book_id = b.book_id
               WHERE b.removed = 0 ORDER BY COALESCE(b.effective_date_read, b.date_added) DESC""")
        return [dict(r) for r in rows]


@app.get("/api/imports")
def get_imports():
    with lock:
        return {
            "imports": [dict(r) for r in conn.execute("SELECT * FROM imports ORDER BY id DESC")],
            "changes": stats.changes(conn),
            "sync_log": [dict(r) for r in conn.execute("SELECT * FROM sync_log ORDER BY id DESC LIMIT 20")],
        }


@app.post("/api/import")
async def upload(file: UploadFile):
    content = await file.read()
    try:
        with lock:
            result = importer.import_csv(conn, content, file.filename)
    except importer.ImportError_ as e:
        raise HTTPException(400, str(e))
    after_import(result)
    result["sync_started"] = JOB["running"]
    return result


class Settings(BaseModel):
    goal: int


@app.post("/api/settings")
def save_settings(s: Settings):
    with lock:
        db.set_setting(conn, "goal", max(0, s.goal))
    return {"ok": True}


@app.get("/api/dates")
def date_audit():
    """Yearly counts with Goodreads' raw Date Read vs. the inferred dates, plus every inferred book."""
    with lock:
        rows = [dict(r) for r in conn.execute(
            """SELECT book_id, title, author, date_read, date_added, effective_date_read, date_read_source, csv_row_index
               FROM books WHERE removed = 0 AND exclusive_shelf = 'read' ORDER BY COALESCE(csv_row_index, 999999)""")]
    raw, eff = {}, {}
    for r in rows:
        ry = (r["date_read"] or "")[:4] or "Undated"
        ey = (r["effective_date_read"] or "")[:4] or "Undated"
        raw[ry] = raw.get(ry, 0) + 1
        eff[ey] = eff.get(ey, 0) + 1
    years = sorted((set(raw) | set(eff)) - {"Undated"}, reverse=True) + ["Undated"]
    return {"yearly": [{"year": y, "raw": raw.get(y, 0), "effective": eff.get(y, 0)} for y in years],
            "inferred": [r for r in rows if (r["date_read_source"] or "explicit") != "explicit"]}


def _format_rating(v: str, mode: str) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "0"
    if f <= 0:
        return "0"
    return str(max(1, min(5, int(f + .5)))) if mode == "round" else (str(int(f)) if f.is_integer() else f"{f:g}")


@app.get("/api/export-clean")
def export_clean(rating_mode: str = "round"):
    """Your latest Goodreads export, cleaned for Hardcover/StoryGraph: inferred Date Read filled in (bulk
    backfills left blank), ="ISBN" wrappers removed, ratings normalised, author whitespace fixed."""
    import json
    if rating_mode not in ("round", "keep"):
        rating_mode = "round"
    with lock:
        rows = conn.execute("""SELECT raw, exclusive_shelf, effective_date_read, date_read_source FROM books
                               WHERE removed = 0 AND raw IS NOT NULL ORDER BY COALESCE(csv_row_index, 999999)""").fetchall()
    if not rows:
        raise HTTPException(404, "Import a Goodreads export first")
    buf = io.StringIO()
    header = list(json.loads(rows[0]["raw"]).keys())
    w = csv.DictWriter(buf, header, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        d = json.loads(r["raw"])
        for k in ("ISBN", "ISBN13"):
            if k in d:
                d[k] = (d[k] or "").strip().strip("=").strip('"').strip()
        if "Author" in d:
            d["Author"] = ws(d["Author"])
        if "My Rating" in d:
            d["My Rating"] = _format_rating(d["My Rating"], rating_mode)
        if r["exclusive_shelf"] == "read" and not (d.get("Date Read") or "").strip() and r["effective_date_read"]:
            d["Date Read"] = r["effective_date_read"].replace("-", "/")
        w.writerow(d)
    return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="goodreads_cleaned_{rating_mode}.csv"'})


# ------------------------------------------------------------------- series radar ----
def _meta():
    job = {k: v for k, v in JOB.items() if k != "last_result"}
    return {"has_token": bool(load_token()), "last_sync": series.last_sync(conn), "job": job,
            "auto_sync_hours": AUTO_SYNC_HOURS}


@app.get("/api/radar")
def radar(extras: int | None = None):
    with lock:
        r = series.build_radar(conn, None if extras is None else bool(extras))
        r["meta"] = _meta()
        return r


class SyncReq(BaseModel):
    retry_unmatched: bool = False
    enrich: bool = True


@app.post("/api/sync")
def sync(req: SyncReq):
    if not load_token():
        raise HTTPException(400, "No Hardcover API key configured (HARDCOVER_API_KEY in .env)")
    if not start_sync(req.retry_unmatched, req.enrich):
        raise HTTPException(409, "A sync is already running")
    return {"started": True}


@app.get("/api/sync/status")
def sync_status():
    with lock:
        return _meta()


class Flag(BaseModel):
    on: bool = True


@app.post("/api/series/{sid}/mute")
def mute_series(sid: int, f: Flag):
    with lock:
        row = conn.execute("SELECT hardcover_series_id FROM tracked_series WHERE id = ?", (sid,)).fetchone()
        if not row:
            raise HTTPException(404, "No such series")
        # mute every local duplicate of the same Hardcover series
        conn.execute("UPDATE tracked_series SET muted = ? WHERE id = ? OR (hardcover_series_id IS NOT NULL AND hardcover_series_id = ?)",
                     (int(f.on), sid, row["hardcover_series_id"]))
        conn.commit()
    return {"ok": True}


@app.post("/api/series/{sid}/extras")
def series_extras(sid: int, f: Flag):
    with lock:
        conn.execute("UPDATE tracked_series SET include_extras = ? WHERE id = ?", (int(f.on), sid))
        conn.commit()
    return {"ok": True}


@app.post("/api/release/{rid}/skip")
def skip_release(rid: int, f: Flag):
    with lock:
        conn.execute("UPDATE series_releases SET dismissed = ? WHERE id = ?", (int(f.on), rid))
        conn.commit()
    return {"ok": True}


@app.get("/api/releases/skipped")
def skipped():
    with lock:
        return [dict(r) for r in conn.execute(
            """SELECT r.id, r.title, r.position_raw, r.release_date, COALESCE(s.hardcover_name, s.name) AS series_name
               FROM series_releases r JOIN tracked_series s ON s.id = r.series_id WHERE r.dismissed = 1
               ORDER BY series_name, r.position""")]


def _client() -> HardcoverClient:
    try:
        return HardcoverClient(min_interval=.3)
    except HardcoverError as e:
        raise HTTPException(400, str(e))


@app.get("/api/series/{sid}/candidates")
def candidates(sid: int, q: str | None = None):
    with lock:
        row = conn.execute("SELECT name, author FROM tracked_series WHERE id = ?", (sid,)).fetchone()
    if not row:
        raise HTTPException(404, "No such series")
    try:
        return series.series_candidates(_client(), q or row["name"], row["author"])
    except HardcoverError as e:
        raise HTTPException(502, str(e))


class Link(BaseModel):
    hardcover_series_id: int


@app.post("/api/series/{sid}/link")
def link(sid: int, body: Link):
    client = _client()
    try:
        with lock:
            s = series.link_series(conn, client, sid, body.hardcover_series_id)
    except (ValueError, HardcoverError) as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "message": f"Linked to “{s.get('name')}” and fetched its books."}


@app.get("/api/discover")
def get_discover():
    with lock:
        d = series.discover(conn)
        d["meta"] = _meta()
        return d


@app.post("/api/author/{aid}/mute")
def mute_author(aid: int, f: Flag):
    with lock:
        conn.execute("UPDATE hc_authors SET muted = ? WHERE author_id = ?", (int(f.on), aid))
        conn.commit()
    return {"ok": True}


@app.post("/api/author-release/{bid}/skip")
def skip_author_release(bid: int, f: Flag):
    with lock:
        conn.execute("UPDATE author_releases SET dismissed = ? WHERE hc_book_id = ?", (int(f.on), bid))
        conn.commit()
    return {"ok": True}


# ---------------------------------------------------------------- push to Hardcover ----
def _push_plan(c, client, overwrite_ratings: bool, include_inferred: bool):
    library = hcpush.fetch_library(client)
    return hcpush.plan(c, library, overwrite_ratings, include_inferred)


@app.get("/api/push/preview")
def push_preview(overwrite_ratings: bool = False, include_inferred: bool = True):
    """What a push would change on your Hardcover account. Reads only."""
    client = _client()
    try:
        library = hcpush.fetch_library(client)
    except HardcoverError as e:
        raise HTTPException(502, str(e))
    with lock:
        actions = hcpush.plan(conn, library, overwrite_ratings, include_inferred)
    return {"library_size": len(library), "actions": actions}


class PushReq(BaseModel):
    overwrite_ratings: bool = False
    include_inferred: bool = True
    keys: list[str]  # "<kind>:<goodreads id>" of the previewed changes to apply


@app.post("/api/push")
def push(req: PushReq):
    if not req.keys:
        raise HTTPException(400, "Nothing selected")
    wanted = set(req.keys)

    def run(c, report):
        client = HardcoverClient()
        report("Reading your Hardcover library…")
        # re-plan against the library as it is now, then apply only what was previewed and ticked
        actions = [a for a in _push_plan(c, client, req.overwrite_ratings, req.include_inferred)
                   if f"{a['kind']}:{a['gr_id']}" in wanted]
        return hcpush.apply(c, client, actions, report)

    if not start_job("push to Hardcover", run):
        raise HTTPException(409, "A Hardcover sync or push is already running")
    return {"started": True}


@app.get("/calendar.ics")
def calendar():
    """Upcoming releases (your series + your authors) as a subscribable calendar."""
    with lock:
        r = series.build_radar(conn)
        d = series.discover(conn)
    esc = lambda s: str(s).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//bookstats//releases//EN", "X-WR-CALNAME:Book releases",
             "CALSCALE:GREGORIAN"]
    events = [(e["release_date"], f"{e['series_name']} #{e['position_raw']}: {e['title']}", e["author"], e["book_slug"],
               f"series-{e['release_id']}") for e in r["upcoming"]]
    events += [(e["release_date"], e["title"], e["author"], e["slug"], f"author-{e['id']}") for e in d["upcoming"]]
    for day, summary, author, slug, uid in events:
        if not day or len(day) != 10:
            continue
        start = date.fromisoformat(day)
        lines += ["BEGIN:VEVENT", f"UID:{uid}@bookstats", f"DTSTAMP:{stamp}",
                  f"DTSTART;VALUE=DATE:{start:%Y%m%d}", f"DTEND;VALUE=DATE:{start + timedelta(days=1):%Y%m%d}",
                  f"SUMMARY:{esc('📚 ' + summary)}", f"DESCRIPTION:{esc('by ' + (author or ''))}"]
        if slug:
            lines.append(f"URL:https://hardcover.app/books/{slug}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return Response("\r\n".join(lines) + "\r\n", media_type="text/calendar; charset=utf-8")


@app.get("/healthz")
def health():
    return {"ok": True}
