"""Two-way sync between the what's-next list and one tab of a Google Sheet.

Google needs a signed-in owner to write, so the sheet carries a small Apps Script (sheet_script.gs) that the user deploys as a
web app; we call it with a shared secret. Rows are paired by a hidden App ID column, never by name.

Three-way merge: sheet_rows remembers what both sides last agreed on. A cell that differs from that was edited in the sheet;
an app value that differs from it was changed here. If both changed, the sheet wins and the clash is reported.
"""

from __future__ import annotations

import html
import json
import logging
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import want
from .db import get_setting, log_event, set_setting, utc_now
from .goodreads import ws

log = logging.getLogger("codex")
TAB = "What's next"
STATUS = {"want": "Want to read", "reading": "Reading", "waiting": "Waiting for release", "done": "Done", "dropped": "Dropped"}
STAGE = {"ready": "All downloaded", "kindle": "On Kindle/Audible", "partial": "Next one downloaded", "needed": "Need to download", "caught_up": "Nothing left to read", "unknown": ""}
# column title -> field; the first group can be edited in the sheet, the rest is filled in by the app
EDITABLE = {"Series": "name", "Author": "author", "Status": "status", "Desire": "desire", "Category": "category",
            "Relationship types": "tags", "Notes": "notes", "Series complete": "is_complete", "Books out": "total_books"}
COMPUTED = ["Read", "Downloaded", "Left", "Next book", "Audiobooks"]
ID = "App ID"
COLUMNS = [*EDITABLE, *COMPUTED, ID]
URL_RE = re.compile(r"https://script\.google\.com/(?:a/macros/[\w.-]+|macros)/s/[\w-]+/exec")


class SheetError(RuntimeError):
    pass


class ManyMissing(SheetError):
    def __init__(self, names):
        super().__init__(f"{len(names)} rows have disappeared from the sheet, which looks like an accident. Nothing was changed.")
        self.names = names


# ============================================================ connection ======
def script(conn) -> str:
    """The Apps Script to paste into the sheet, with this install's secret filled in."""
    secret = get_setting(conn, "sheet_secret")
    if not secret:
        secret = secrets.token_urlsafe(24)
        set_setting(conn, "sheet_secret", secret)
    src = (Path(__file__).parent / "sheet_script.gs").read_text(encoding="utf-8")
    conf = {"secret": secret, "tab": TAB, "columns": COLUMNS, "id": ID, "computed": COMPUTED,
            "lists": {"Status": list(STATUS.values()), "Desire": ["1", "2", "3", "4", "5"], "Series complete": ["Yes", "No"]}}
    return src.replace("__CONFIG__", json.dumps(conf, ensure_ascii=False, indent=2))


def explain(status: int, final_url: str, page: str) -> str:
    """Google answers every kind of failure with a web page. Say which one it was."""
    text = html.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(script|style).*?</\1>", " ", page)))
    text = " ".join(text.split())
    if urllib.parse.urlparse(final_url).hostname == "accounts.google.com" or status == 401:
        return ("Google asked for a sign-in, so this deployment isn't open to everyone. In Apps Script: Deploy → Manage deployments → pencil, "
                "set “Who has access” to “Anyone” (not “Anyone with Google account”, and not your organisation) and deploy again.")
    if "doPost" in text:
        return ("the deployment is reachable, but it doesn't contain the Codex script. Paste and save the script, then Deploy → "
                "Manage deployments → pencil → Version: New version → Deploy.")
    if re.search(r"authori[sz]ation|permission", text, re.I):
        return ("the script hasn't been allowed to use your sheet yet. In Apps Script pick the function doPost, press Run and accept the "
                f"permission request (an error after that is fine), then deploy a new version. Google said: “{text[:160]}”")
    if status == 404:
        return "Google doesn't know this address. Copy the web app URL again from Deploy → Manage deployments."
    return f"Google answered HTTP {status}: “{text[:200] or 'empty page'}”"


def plain_url(url: str) -> str:
    """Workspace accounts get …/a/macros/their-domain/s/…, which can insist on a sign-in. The short form doesn't."""
    return re.sub(r"/a/macros/[^/]+/s/", "/macros/s/", url)


def connect(conn, url: str) -> None:
    """Check the address (short form first) and save the one that works."""
    error = None
    for u in dict.fromkeys((plain_url(url), url)):
        try:
            caller(conn, u)("read")
        except SheetError as e:
            log.warning("sheet connect failed (%s address): %s", "short" if u != url else "given", e)
            error = error or e
        else:
            set_setting(conn, "sheet_url", u)
            return
    raise error


def caller(conn, url: str | None = None):
    url, secret = url or get_setting(conn, "sheet_url"), get_setting(conn, "sheet_secret")
    if not url or not secret:
        raise SheetError("The sheet isn't connected yet.")
    if not URL_RE.fullmatch(url):
        raise SheetError("That isn't a web app address. It should look like https://script.google.com/macros/s/…/exec")

    def call(action: str, **body) -> list[dict]:
        req = urllib.request.Request(url, data=json.dumps({"secret": secret, "action": action, **body}).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=240) as r:  # Google answers with a redirect, which urllib follows
                page, final, status = r.read().decode("utf-8", "replace"), r.geturl(), r.status
        except urllib.error.HTTPError as e:
            raise SheetError(explain(e.code, e.geturl() or url, e.read().decode("utf-8", "replace"))) from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise SheetError(f"Can't reach Google: {getattr(e, 'reason', e)}") from e
        try:
            res = json.loads(page)
        except ValueError:
            raise SheetError(explain(status, final, page)) from None
        if not res.get("ok"):
            raise SheetError(f"The sheet's script says: {res.get('error', 'unknown error')}")
        return res["rows"]
    return call


# ================================================================= merge ======
def norm(v) -> str:
    return str(v if v is not None else "").replace("\r\n", "\n").strip()


def render(e: dict) -> dict:
    """An entry as sheet cells (numbers stay numbers so the sheet can sort them)."""
    nxt = e["next"]
    blank = lambda v: "" if v is None else v
    return {"Series": e["name"], "Author": e["author"], "Status": STATUS[e["status"]], "Desire": e["desire"], "Category": blank(e["category"]),
            "Relationship types": blank(e["tags"]), "Notes": norm(e["notes"]), "Series complete": {True: "Yes", False: "No", None: ""}[e["is_complete"]],
            "Books out": blank(e["total_books"]), "Read": e["read"], "Downloaded": e["downloaded"], "Left": blank(e["left"]),
            "Next book": (f"#{nxt['position']:g} " if nxt["position"] is not None else "") + nxt["title"] if nxt else "",
            "Audiobooks": STAGE[e["stage"]], ID: e["id"]}


def parse(col: str, text: str):
    """A cell's text as an app value. ValueError if it makes no sense."""
    t = text.strip()
    if col == "Status":
        hit = {v.lower(): k for k, v in STATUS.items()} | {k: k for k in STATUS} | {"": "want", "complete": "done"}
        if t.lower() not in hit:
            raise ValueError(f"“{t}” isn't a status")
        return hit[t.lower()]
    if col == "Desire":
        if not t:
            return 3
        if not re.fullmatch(r"[1-5](?:\.0)?", t):
            raise ValueError(f"“{t}” isn't a desire from 1 to 5")
        return int(float(t))
    if col == "Series complete":
        if t.lower() not in ("", "yes", "no", "y", "n", "true", "false"):
            raise ValueError(f"“{t}” should be Yes or No")
        return None if not t else t.lower() in ("yes", "y", "true")
    if col == "Books out":
        if t and not re.fullmatch(r"\d{1,4}(?:\.0)?", t):
            raise ValueError(f"“{t}” isn't a number of books")
        return int(float(t)) if t else None
    if col == "Series" and not ws(t):
        raise ValueError("the series name is empty")
    return (ws(t) if col == "Series" else t) or ("" if col == "Author" else None)


def sync(conn, call, missing: str = "ask") -> dict:
    """missing: what to do when many rows vanished from the sheet: ask (raise), restore (put them back) or remove (delete here too)."""
    out = {k: [] for k in ("added_here", "changed_here", "removed_here", "clashes", "problems", "added_to_sheet", "removed_from_sheet")}
    rows = call("read")
    entries = {e["id"]: e for e in want.listing(conn)}
    base = {r["want_id"]: json.loads(r["row"]) for r in conn.execute("SELECT * FROM sheet_rows")}
    seen: dict[int, dict] = {}
    fresh = []
    for r in rows:
        rid = norm(r.get(ID))
        rid = int(rid) if rid.isdigit() else None
        if rid in seen or (rid not in entries and rid not in base):
            rid = None  # typed by hand, or a copied row that still carries the original's id
        if rid is None:
            fresh.append(r)
        else:
            seen[rid] = r

    # ---- rows gone from the sheet
    gone = [i for i in base if i in entries and i not in seen]
    if len(gone) > max(3, len(base) // 10) and missing == "ask":
        raise ManyMissing([entries[i]["name"] for i in gone])
    for i in gone:
        if missing == "restore":
            conn.execute("DELETE FROM sheet_rows WHERE want_id = ?", (i,))  # appended again below
        else:
            out["removed_here"].append(entries[i]["name"])
            want.remove(conn, i)
            conn.execute("DELETE FROM sheet_rows WHERE want_id = ?", (i,))
    conn.commit()

    # ---- edits made in the sheet
    for i, r in seen.items():
        if i not in entries:
            continue  # removed in the app: deleted from the sheet below
        mine, old = render(entries[i]), base.get(i, {})
        for col, field in EDITABLE.items():
            theirs, was, ours = norm(r.get(col)), norm(old.get(col, mine[col])), norm(mine[col])
            if theirs == was or theirs == ours:
                continue
            if col == "Books out" and entries[i]["match_status"] in ("matched", "manual"):
                continue  # Hardcover's count; the cell is put back below
            try:
                want.update(conn, i, {field: parse(col, theirs)})
            except ValueError as e:
                out["problems"].append(f"{entries[i]['name']}, {col}: {e}")
                continue
            out["changed_here"].append({"name": entries[i]["name"], "column": col, "from": ours, "to": theirs})
            if ours != was:
                out["clashes"].append({"name": entries[i]["name"], "column": col, "app": ours, "sheet": theirs})

    # ---- rows typed into the sheet
    set_ids = []
    for r in fresh:
        if not ws(r.get("Series")):
            out["problems"].append(f"Row {r['_row']}: no series name")
            continue
        fields = {}
        for col, field in EDITABLE.items():
            try:
                fields[field] = parse(col, norm(r.get(col)))
            except ValueError as e:
                out["problems"].append(f"{r['Series']}, {col}: {e}")
        try:
            wid = want.add(conn, **fields)
            out["added_here"].append(fields["name"])
        except want.Duplicate as e:
            if e.id in seen:
                out["problems"].append(f"Row {r['_row']}: {e}, so this row is ignored")
                continue
            wid = e.id
        seen[wid] = r
        set_ids.append({"row": r["_row"], "name": norm(r["Series"]), "id": wid})

    # ---- bring the sheet up to date. Each write names the value it replaces, so an edit made this second is never lost.
    final = {e["id"]: render(e) for e in want.listing(conn)}
    updates = [{"id": i, "column": col, "expect": norm(seen[i].get(col)), "value": final[i][col]}
               for i in seen if i in final for col in COLUMNS[:-1] if norm(final[i][col]) != norm(seen[i].get(col))]
    append = [final[i] for i in final if i not in seen]
    delete = [i for i in seen if i not in final]
    out["added_to_sheet"] = [r["Series"] for r in append]
    out["removed_from_sheet"] = [norm(seen[i].get("Series")) for i in delete]
    out["cells_updated"] = len(updates)
    if set_ids or updates or append or delete:
        call("write", ids=set_ids, updates=updates, append=append, delete=delete)
    with conn:
        conn.execute("DELETE FROM sheet_rows")
        conn.executemany("INSERT INTO sheet_rows VALUES (?, ?)", [(i, json.dumps({k: norm(v) for k, v in r.items()}, ensure_ascii=False))
                                                                  for i, r in final.items()])
    set_setting(conn, "sheet_last_sync", utc_now())
    out["summary"] = ", ".join(f"{n} {label}" for n, label in (
        (len(out["added_here"]), "added from the sheet"), (len(out["changed_here"]), "changes from the sheet"), (len(out["removed_here"]), "removed here"),
        (len(append), "rows added to the sheet"), (len(updates), "cells updated in the sheet"), (len(delete), "rows removed from the sheet"),
        (len(out["problems"]), "problems")) if n) or "already in step"
    log_event(conn, "sheet", f"Google Sheet sync: {out['summary']}")
    return out
