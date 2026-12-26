import re
import json
import html
import asyncio
import csv
import io
import logging
import os
import threading
from collections import Counter
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import abs as abs_, aiexport, db, hardcover, hcpush, importer, series, sheet, stats, want
from .goodreads import ws
from .hardcover import HardcoverClient, HardcoverError, load_token

STATIC = Path(__file__).parent / "static"
INBOX = db.DATA_DIR / "inbox"
AUTO_SYNC_HOURS = float(os.environ.get("AUTO_SYNC_HOURS", "24"))  # 0 disables the daily Hardcover sync
ABS_SYNC_MINUTES = float(os.environ.get("ABS_SYNC_MINUTES", "60"))  # 0 disables the Audiobookshelf refresh
log = logging.getLogger("codex")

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


def start_sync(retry_unmatched=False, enrich=True, reason="manual", force=False) -> bool:
    return start_job(f"sync ({reason})", lambda c, report: series.run_sync(c, retry_unmatched, enrich, report=report, force=force))


ABS_STATE = {"running": False, "last_error": ""}
_abs_lock = threading.Lock()  # one Audiobookshelf refresh or write at a time


def abs_job(fn):
    """Run fn(conn, client) on its own connection, so a slow server never blocks the rest of the app."""
    with _abs_lock:
        ABS_STATE["running"] = True
        c = db.connect(_db_path())
        try:
            res = fn(c, abs_.AbsClient())
            ABS_STATE["last_error"] = ""
            return res
        except abs_.AbsError as e:
            ABS_STATE["last_error"] = str(e)
            raise
        finally:
            c.close()
            ABS_STATE["running"] = False


def abs_refresh():
    try:
        abs_job(abs_.sync)
    except Exception as e:  # noqa: BLE001 - keep the old mirror and try again next time
        ABS_STATE["last_error"] = str(e)
        log.warning("Audiobookshelf sync failed: %s", e)


def sync_due() -> bool:
    if not AUTO_SYNC_HOURS or not load_token():
        return False
    with lock:
        last = series.last_sync(conn)
        pending = conn.execute(f"SELECT COUNT(*) FROM tracked_series WHERE match_status = 'pending' AND muted = 0 AND NOT {series.HIDDEN_ONLY}").fetchone()[0]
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
        if ABS_SYNC_MINUTES and tick % max(1, round(ABS_SYNC_MINUTES)) == 0 and abs_.load_config():
            await asyncio.to_thread(abs_refresh)
        tick += 1
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app):
    task = asyncio.create_task(background_loop())
    yield
    task.cancel()


app = FastAPI(title="Codex", lifespan=lifespan, description="Reading stats, series radar, what's-next list and Audiobookshelf. "
              "Start with GET /api/summary. Recipes are in API.md in the project folder.")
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
@app.get("/api/export-ai")
def export_ai():
    """Read books as a short text file for an AI chat: one line per series with volumes, rating and last read month."""
    with lock:
        text = aiexport.build(conn)
    return Response(text, media_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="reading-history-{date.today()}.txt"'})


def _meta():
    job = {k: v for k, v in JOB.items() if k != "last_result"}
    return {"has_token": bool(load_token()), "last_sync": series.last_sync(conn), "job": job,
            "auto_sync_hours": AUTO_SYNC_HOURS, "usage": hardcover.usage(7)}


@app.get("/api/radar")
def radar(extras: int | None = None):
    with lock:
        r = series.build_radar(conn, None if extras is None else bool(extras))
        want.flag_downloaded(conn, r["out_now"])
        r["meta"] = _meta()
        return r


class SyncReq(BaseModel):
    retry_unmatched: bool = False
    enrich: bool = True
    force: bool = Field(False, description="refetch everything instead of only what is due (costs more Hardcover calls)")


@app.post("/api/sync")
def sync(req: SyncReq):
    if not load_token():
        raise HTTPException(400, "No Hardcover API key configured (HARDCOVER_API_KEY in .env)")
    if not start_sync(req.retry_unmatched, req.enrich, force=req.force):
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
def candidates(sid: int, q: str | None = None, author: str | None = None):
    """Hardcover series that could be this one, best first. q and author replace the stored name and author."""
    with lock:
        row = conn.execute("SELECT name, author FROM tracked_series WHERE id = ?", (sid,)).fetchone()
    if not row:
        raise HTTPException(404, "No such series")
    try:
        return series.series_candidates(_client(), q or row["name"], row["author"] if author is None else author)
    except HardcoverError as e:
        raise HTTPException(502, str(e))


class Link(BaseModel):
    hardcover_series_id: int


@app.post("/api/series/{sid}/link")
def link(sid: int, body: Link):
    client = _client()
    try:
        with lock:
            old = conn.execute("SELECT hardcover_author FROM tracked_series WHERE id = ?", (sid,)).fetchone()
            s = series.link_series(conn, client, sid, body.hardcover_series_id)
            want.relinked(conn, sid, (old and old[0]) or "", (s.get("author") or {}).get("name") or "")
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
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//codex//releases//EN", "X-WR-CALNAME:Book releases",
             "CALSCALE:GREGORIAN"]
    events = [(e["release_date"], f"{e['series_name']} #{e['position_raw']}: {e['title']}", e["author"], e["book_slug"],
               f"series-{e['release_id']}") for e in r["upcoming"]]
    events += [(e["release_date"], e["title"], e["author"], e["slug"], f"author-{e['id']}") for e in d["upcoming"]]
    for day, summary, author, slug, uid in events:
        if not day or len(day) != 10:
            continue
        start = date.fromisoformat(day)
        lines += ["BEGIN:VEVENT", f"UID:{uid}@bookstats",  # keep: calendars know the events by this id
                  f"DTSTAMP:{stamp}",
                  f"DTSTART;VALUE=DATE:{start:%Y%m%d}", f"DTEND;VALUE=DATE:{start + timedelta(days=1):%Y%m%d}",
                  f"SUMMARY:{esc('📚 ' + summary)}", f"DESCRIPTION:{esc('by ' + (author or ''))}"]
        if slug:
            lines.append(f"URL:https://hardcover.app/books/{slug}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return Response("\r\n".join(lines) + "\r\n", media_type="text/calendar; charset=utf-8")


# --------------------------------------------------------------------- what's next ----
class WantNew(BaseModel):
    name: str
    author: str = ""
    kind: Literal["series", "book"] = "series"
    category: str | None = None
    desire: int = Field(3, ge=1, le=5)
    status: Literal["want", "reading", "waiting", "done", "dropped"] = "want"
    notes: str | None = None
    tags: str | None = Field(None, description="relationship types or any other labels")
    total_books: int | None = Field(None, ge=0, description="only used while Hardcover has no book list for the series")
    is_complete: bool | None = Field(None, description="leave out to use Hardcover's answer")
    source: Literal["kindle"] | None = Field(None, description="kindle: you have it on Kindle/Audible, so nothing needs downloading")
    hardcover_series_id: int | None = Field(None, description="from /api/want/search; without it the series is matched in the background")


class WantEdit(BaseModel):
    """Send only the fields to change. is_complete: null goes back to Hardcover's answer."""
    name: str | None = None
    author: str | None = None
    category: str | None = None
    desire: int | None = Field(None, ge=1, le=5)
    status: Literal["want", "reading", "waiting", "done", "dropped"] | None = None
    notes: str | None = None
    tags: str | None = Field(None, description="relationship types or any other labels")
    total_books: int | None = Field(None, ge=0)
    is_complete: bool | None = None
    source: Literal["kindle"] | None = Field(None, description="kindle: you have it on Kindle/Audible, so nothing needs downloading; null: Audiobookshelf")


@app.get("/api/want")
def want_listing(status: str | None = None, stage: str | None = None, complete: Literal["yes", "no", "unknown"] | None = None,
                 category: str | None = None, q: str | None = None, hidden: Literal["no", "yes", "only"] = "no"):
    """Your what's-next list, best pick first. stage: ready | kindle | partial | needed | caught_up | unknown. complete: is the series finished.
    Series with desire 1 are "not interested" and left out unless you ask with hidden=yes or hidden=only, or search with q."""
    with lock:
        rows = want.listing(conn)
    text = lambda e: " ".join(str(e[k] or "") for k in ("name", "author", "category", "tags", "notes")).lower()
    return [e for e in rows if (not status or e["status"] == status) and (not stage or e["stage"] == stage)
            and (e["hidden"] if hidden == "only" else not e["hidden"] or hidden == "yes" or q)
            and (not complete or e["is_complete"] is {"yes": True, "no": False, "unknown": None}[complete])
            and (not category or (e["category"] or "").lower() == category.lower()) and (not q or q.lower() in text(e))]


@app.post("/api/want", status_code=201)
def want_add(body: WantNew):
    """Add a series or book. Costs at most one Hardcover call, and none if the series is already tracked."""
    data = None
    if body.kind == "series" and body.hardcover_series_id:
        with lock:
            known = conn.execute("SELECT 1 FROM tracked_series WHERE hardcover_series_id = ? AND last_synced_at IS NOT NULL",
                                 (body.hardcover_series_id,)).fetchone()
        if not known:
            try:
                data = next(iter(_client().fetch_series_batch([body.hardcover_series_id], tags=True)), None)
            except HardcoverError as e:
                raise HTTPException(502, str(e))
            if not data:
                raise HTTPException(404, "No such series on Hardcover")
    try:
        with lock:
            wid = want.add(conn, **body.model_dump(), hc_data=data)
            entry = next(e for e in want.listing(conn) if e["id"] == wid)
    except want.Duplicate as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    if entry["match_status"] == "pending" and not entry["hidden"]:
        start_sync(enrich=False, reason="new on what's next")
    return entry


@app.patch("/api/want/{wid}")
def want_edit(wid: int, body: WantEdit):
    changes = body.model_dump(exclude_unset=True)
    for k in ("name", "author", "desire", "status"):
        if k in changes and changes[k] is None:
            raise HTTPException(400, f"{k} can't be empty")
    try:
        with lock:
            want.update(conn, wid, changes)
            entry = next(e for e in want.listing(conn) if e["id"] == wid)
    except KeyError:
        raise HTTPException(404, "No such entry")
    except want.Duplicate as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    if changes.keys() & {"status", "desire"} and entry["match_status"] == "pending" and not entry["hidden"]:
        start_sync(enrich=False, reason="back on what's next")  # hidden before it was ever looked up
    return entry


@app.delete("/api/want/{wid}")
def want_remove(wid: int):
    try:
        with lock:
            want.remove(conn, wid)
    except KeyError:
        raise HTTPException(404, "No such entry")
    return {"ok": True}


def _plain(text: str | None) -> str:
    text = re.sub(r"(?i)<br\s*/?>|</p>", "\n", text or "")
    return re.sub(r"\n\s*\n+", "\n", html.unescape(re.sub(r"<[^>]+>", "", text))).strip()


@app.get("/api/want/{wid}/about")
def want_about(wid: int):
    """Blurb, cover, rating and narrator for one entry. Hardcover is asked at most once per series, up to 50 series per call."""
    with lock:
        row = conn.execute("SELECT w.id, t.hardcover_series_id AS hc FROM want_list w LEFT JOIN tracked_series t ON t.id = w.series_id WHERE w.id = ?",
                           (wid,)).fetchone()
        if not row:
            raise HTTPException(404, "not on the list")
        entry = next(e for e in want.listing(conn) if e["id"] == wid)
        known = row["hc"] and conn.execute("SELECT about FROM series_about WHERE hardcover_series_id = ?", (row["hc"],)).fetchone()
        todo = [] if known or not row["hc"] else [row["hc"]] + [r[0] for r in conn.execute(
            """SELECT DISTINCT t.hardcover_series_id FROM want_list w JOIN tracked_series t ON t.id = w.series_id
               WHERE t.hardcover_series_id IS NOT NULL AND t.hardcover_series_id != ? AND w.status NOT IN ('done', 'dropped') AND w.desire > 1
               AND t.hardcover_series_id NOT IN (SELECT hardcover_series_id FROM series_about) LIMIT 49""", (row["hc"],))]
    about = json.loads(known[0]) if known else {}
    if todo:
        try:
            got = HardcoverClient(min_interval=.3).about_series(todo)
            about = got[row["hc"]]
            with lock:
                conn.executemany("INSERT OR REPLACE INTO series_about VALUES (?, ?)", [(k, json.dumps(v)) for k, v in got.items()])
                conn.commit()
        except HardcoverError as e:
            log.warning("no blurbs from Hardcover: %s", e)  # the panel still works without
    items = [b["item_id"] for b in entry["books"] if b["item_id"]]
    out = {"blurb": _plain(about.get("blurb")), "blurb_from": about.get("blurb_from"), "rating": about.get("rating"),
           "ratings_count": about.get("ratings_count") or 0, "cover": f"/api/abs/cover/{items[0]}" if items else about.get("image"), "narrator": None}
    if items:
        try:
            m = abs_.AbsClient().item(items[0])["media"]["metadata"]
            out["narrator"] = ", ".join(m.get("narrators") or []) or None
            if not out["blurb"] and m.get("description"):
                out |= {"blurb": _plain(m["description"]), "blurb_from": m.get("title")}
        except (abs_.AbsError, KeyError, TypeError) as e:
            log.warning("no details from Audiobookshelf: %s", e)
    return out


@app.get("/api/abs/cover/{item_id}")
def abs_cover(item_id: str):
    """Cover picture of one of your audiobooks."""
    with lock:
        if not conn.execute("SELECT 1 FROM abs_items WHERE item_id = ?", (item_id,)).fetchone():
            raise HTTPException(404, "unknown audiobook")
    try:
        data, kind = abs_.AbsClient().cover(item_id)
    except abs_.AbsError as e:
        raise HTTPException(404, str(e))
    if not kind.startswith("image/") or "svg" in kind:
        raise HTTPException(404, "no cover")
    return Response(data, media_type=kind, headers={"Cache-Control": "private, max-age=604800"})


@app.get("/api/want/search")
def want_search(q: str, author: str = "", hardcover: bool = False):
    """Find a series to add. Local by default (free); hardcover=true also asks Hardcover (1-2 calls, cached 14 days)."""
    with lock:
        out = {"local": want.local_matches(conn, q), "hardcover": None}
    if hardcover:
        try:
            out["hardcover"] = [c for c in series.series_candidates(_client(), q, author) if c["books"]]
        except HardcoverError as e:
            raise HTTPException(502, str(e))
    return out


@app.get("/api/want/suggestions")
def want_suggestions():
    """Series you've downloaded or shelved as to-read but not started or listed."""
    with lock:
        return want.suggestions(conn)


class SheetImport(BaseModel):
    text: str = Field(description="CSV text, or cells copied from a spreadsheet (tab separated), with a header row")
    dry_run: bool = False


@app.post("/api/want/import")
def want_import(body: SheetImport):
    """Bulk add from a spreadsheet. Series are matched on Hardcover in the background."""
    try:
        parsed = want.parse_sheet(body.text)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if body.dry_run:
        return parsed
    with lock:
        res = want.import_rows(conn, parsed["rows"])
    if res["added"]:
        res["sync_started"] = start_sync(enrich=False, reason="what's next import")
    return {**res, "mapped": parsed["mapped"], "ignored": parsed["ignored"]}


# ------------------------------------------------------------------ Audiobookshelf ----
def _abs_call(fn):
    try:
        return abs_job(fn)
    except abs_.AbsError as e:
        raise HTTPException(502, str(e))


@app.get("/api/abs/status")
def abs_status():
    with lock:
        return {"configured": bool(abs_.load_config()), "last_sync": db.get_setting(conn, "abs_last_sync"), **ABS_STATE,
                "auto_sync_minutes": ABS_SYNC_MINUTES, "undoable": abs_.last_batch(conn)}


@app.post("/api/abs/sync")
def abs_sync():
    """Refresh the local copy of your Audiobookshelf library and progress now."""
    return _abs_call(abs_.sync)


@app.get("/api/abs/library")
def abs_library(library: str | None = None):
    """Everything on Audiobookshelf by series: have, read, left, hours. library: id or name."""
    with lock:
        return abs_.library(conn, library or None)


@app.get("/api/abs/finish")
def abs_finish_preview(threshold: float = Query(abs_.DEFAULT_THRESHOLD, ge=.5, lt=1)):
    """Books past the threshold that Audiobookshelf still lists as in progress. Changes nothing."""
    return _abs_call(lambda c, client: abs_.finish_plan(c, client, threshold))


class Finish(BaseModel):
    threshold: float = Field(abs_.DEFAULT_THRESHOLD, ge=.5, lt=1)
    item_ids: list[str] | None = Field(None, description="only these books; leave out for all past the threshold")


@app.post("/api/abs/finish")
def abs_finish(body: Finish):
    """Mark books past the threshold as finished ON AUDIOBOOKSHELF. Undo with /api/abs/finish/undo."""
    return _abs_call(lambda c, client: abs_.finish(c, client, body.threshold, body.item_ids))


class Undo(BaseModel):
    batch: str


@app.post("/api/abs/finish/undo")
def abs_undo(body: Undo):
    return _abs_call(lambda c, client: abs_.undo_finish(c, client, body.batch))


@app.get("/api/goodreads/missing")
def goodreads_missing(include_handled: bool = False):
    """Finished on Audiobookshelf but not read in your latest Goodreads export, with finish dates. date_reliable is false
    when many books were ticked off on the same day."""
    with lock:
        return [b for b in abs_.missing_on_goodreads(conn) if include_handled or not b["handled"]]


@app.post("/api/goodreads/missing/{item_id}/handled")
def goodreads_handled(item_id: str, f: Flag):
    """Tick a book off that list (on: false brings it back). Changes nothing on Goodreads."""
    with lock:
        if f.on:
            conn.execute("INSERT OR REPLACE INTO goodreads_handled VALUES (?, ?)", (item_id, db.utc_now()))
        else:
            conn.execute("DELETE FROM goodreads_handled WHERE item_id = ?", (item_id,))
        conn.commit()
    return {"ok": True}


# --------------------------------------------------------------------- Google Sheet ----
_sheet_lock = threading.Lock()


def _sheet_job(fn):
    if not _sheet_lock.acquire(blocking=False):
        raise HTTPException(409, "A sheet sync is already running")
    c = db.connect(_db_path())
    try:
        return fn(c)
    except sheet.ManyMissing as e:
        raise HTTPException(409, {"message": str(e), "missing": e.names})
    except sheet.SheetError as e:
        raise HTTPException(502, str(e))
    finally:
        c.close()
        _sheet_lock.release()


@app.get("/api/sheet/status")
def sheet_status():
    with lock:
        return {"connected": bool(db.get_setting(conn, "sheet_url")), "last_sync": db.get_setting(conn, "sheet_last_sync"), "tab": sheet.TAB}


@app.get("/api/sheet/script")
def sheet_script():
    """The Apps Script to paste into the Google Sheet (contains the shared secret)."""
    with lock:
        return Response(sheet.script(conn), media_type="text/plain; charset=utf-8")


class SheetConnect(BaseModel):
    url: str = Field(description="the deployed web app address, ending in /exec")


@app.post("/api/sheet/connect")
def sheet_connect(body: SheetConnect):
    """Save the web app address after checking that it answers. Creates the tab in the sheet if it isn't there."""
    def check(c):
        sheet.connect(c, body.url.strip())
        return {"ok": True}
    return _sheet_job(check)


class SheetSync(BaseModel):
    missing: Literal["ask", "restore", "remove"] = Field("ask", description="if many rows vanished from the sheet: refuse with 409, "
                                                         "put them back, or remove them here too")


@app.post("/api/sheet/sync")
def sheet_sync(body: SheetSync):
    """Two-way sync with the Google Sheet. Returns what changed on each side; if both changed a cell, the sheet wins."""
    res = _sheet_job(lambda c: sheet.sync(c, sheet.caller(c), body.missing))
    if res["added_here"]:
        res["sync_started"] = start_sync(enrich=False, reason="new from the sheet")
    return res


# -------------------------------------------------------------------------- summary ----
@app.get("/api/hardcover/usage")
def hardcover_usage(days: int = 30):
    """Hardcover API calls per day, against our own daily cap."""
    return hardcover.usage(days)


@app.get("/api/summary")
def summary():
    """Compact overview for scripts and assistants: top picks, next volumes, listening backlog, sync health. No external calls."""
    pick = ("id", "name", "author", "category", "desire", "status", "stage", "source", "total_books", "read", "left", "downloaded", "is_complete", "next")
    with lock:
        wl, lib, r = want.listing(conn), abs_.library(conn), series.build_radar(conn)
        want.flag_downloaded(conn, r["up_next"])
        reading = [dict(b) for b in conn.execute("SELECT title, author FROM books WHERE removed = 0 AND exclusive_shelf = 'currently-reading'")]
    active = [e for e in wl if e["status"] not in ("done", "dropped") and not e["hidden"]]
    return {"currently_reading": reading,
            "whats_next": [{k: e[k] for k in pick} for e in active if e["stage"] != "caught_up"][:15],
            "whats_next_counts": dict(Counter(e["stage"] for e in active)),
            "continue_series": [{k: e[k] for k in ("series_name", "position_raw", "title", "author", "downloaded")} for e in r["up_next"][:15]],
            "upcoming_releases": [{k: e[k] for k in ("series_name", "position_raw", "title", "release_date")} for e in r["upcoming"][:10]],
            "audiobookshelf": {**lib["totals"], **abs_status()}, "hardcover": _meta()}


@app.get("/healthz")
def health():
    return {"ok": True}
