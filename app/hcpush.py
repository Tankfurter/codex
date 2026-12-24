"""Push your Goodreads shelves, ratings and read dates UP to your Hardcover library.

Conservative by design — the plan is previewed in the UI before anything is written:
* books missing from Hardcover are added (status, rating, date added, finish date);
* status only moves forward (want to read -> reading -> read); Paused / DNF / Ignored on Hardcover are left alone;
* ratings are only filled where Hardcover has none, unless overwrite_ratings is set;
* a finish date is added only to read books with no finished read on Hardcover (inferred dates optional,
  bulk-import books never get one).
"""

from __future__ import annotations

from typing import Callable

from .db import log_event
from .goodreads import normalize_key
from .hardcover import HardcoverClient

STATUS = {"to-read": 1, "currently-reading": 2, "read": 3}
STATUS_NAME = {1: "want to read", 2: "reading", 3: "read", 4: "paused", 5: "did not finish", 6: "ignored"}
RANK = {1: 1, 2: 2, 3: 3}  # forward-only moves among these; 4/5/6 are never touched


def fetch_library(client: HardcoverClient) -> list[dict]:
    rows: list[dict] = []
    while True:
        data = client.query("""query($o: Int!) { me { user_books(limit: 500, offset: $o, order_by: {id: asc}) {
            id book_id status_id rating date_added
            book { title contributions { author { name } } }
            user_book_reads { id started_at finished_at } } } }""", {"o": len(rows)})
        batch = (data.get("me") or [{}])[0].get("user_books") or []
        rows += batch
        if len(batch) < 500:
            return rows


def _title_author_key(title: str, author: str) -> str:
    return f"{normalize_key(title)}|{normalize_key(author).split(' ')[-1] if author else ''}"


def plan(conn, library: list[dict], overwrite_ratings=False, include_inferred=True) -> list[dict]:
    by_book = {ub["book_id"]: ub for ub in library}
    by_title = {}
    for ub in library:
        b = ub.get("book") or {}
        authors = [c["author"]["name"] for c in b.get("contributions") or [] if c.get("author")]
        by_title.setdefault(_title_author_key(b.get("title") or "", authors[0] if authors else ""), ub)

    actions, seen = [], set()
    rows = conn.execute("""SELECT b.book_id, b.title, b.clean_title, b.author, b.exclusive_shelf, b.my_rating, b.date_added,
                                  b.date_read, b.effective_date_read, b.date_read_source, h.hc_book_id, h.hc_title
                           FROM books b JOIN hc_books h ON h.book_id = b.book_id
                           WHERE b.removed = 0 AND h.hc_book_id IS NOT NULL
                           ORDER BY COALESCE(b.csv_row_index, 999999)""").fetchall()
    for b in rows:
        want = STATUS.get(b["exclusive_shelf"])
        if not want or b["hc_book_id"] in seen:
            continue
        seen.add(b["hc_book_id"])
        ub = by_book.get(b["hc_book_id"]) or by_title.get(_title_author_key(b["clean_title"] or b["title"], b["author"] or ""))
        if ub:
            seen.add(ub["book_id"])
        finish = None
        if want == 3:
            if b["date_read_source"] == "explicit" or (b["date_read"] and not b["date_read_source"]):
                finish = b["date_read"]
            elif include_inferred and b["date_read_source"] not in ("bulk_import_undated", "undated", None):
                finish = b["effective_date_read"]
        base = {"gr_id": b["book_id"], "title": b["clean_title"] or b["title"], "author": b["author"],
                "hc_book_id": ub["book_id"] if ub else b["hc_book_id"], "user_book_id": ub and ub["id"],
                "inferred_date": bool(finish and b["date_read_source"] not in ("explicit", None))}

        if not ub:
            actions.append({**base, "kind": "add", "status_id": want, "rating": b["my_rating"],
                            "date_added": b["date_added"], "finished_at": finish,
                            "detail": f"add as {STATUS_NAME[want]}" + (f", {b['my_rating']}★" if b["my_rating"] else "")
                                      + (f", finished {finish}" if finish else "")})
            continue
        cur = ub["status_id"]
        if cur not in RANK:
            continue  # Paused / Did Not Finish / Ignored on Hardcover: your call there, leave it alone
        if RANK[want] > RANK[cur]:
            actions.append({**base, "kind": "status", "status_id": want,
                            "detail": f"{STATUS_NAME[cur]} → {STATUS_NAME[want]}"})
        if b["my_rating"] and (not ub["rating"] or (overwrite_ratings and float(ub["rating"]) != float(b["my_rating"]))):
            actions.append({**base, "kind": "rating", "rating": b["my_rating"],
                            "detail": f"{ub['rating'] or 'none'} → {b['my_rating']}★"})
        reads = ub.get("user_book_reads") or []
        if finish and (cur == 3 or want == 3) and not any(r.get("finished_at") for r in reads):
            open_read = next((r for r in reads if not r.get("finished_at")), None)
            actions.append({**base, "kind": "date", "finished_at": finish, "read_id": open_read and open_read["id"],
                            "detail": f"finished {finish}" + (" (inferred)" if base["inferred_date"] else "")})
    return actions


def _check(res: dict, key: str) -> int | None:
    r = res.get(key) or {}
    if r.get("error"):
        raise RuntimeError(r["error"])
    return r.get("id")


def apply(conn, client: HardcoverClient, actions: list[dict], report: Callable[[str], None] = print) -> dict:
    done, errors = {"add": 0, "status": 0, "rating": 0, "date": 0}, []
    for i, a in enumerate(actions, 1):
        if i % 5 == 1:
            report(f"Pushing to Hardcover {i}–{min(i + 4, len(actions))} of {len(actions)}")
        try:
            if a["kind"] == "add":
                obj = {"book_id": a["hc_book_id"], "status_id": a["status_id"]}
                if a["rating"]:
                    obj["rating"] = a["rating"]
                if a["date_added"]:
                    obj["date_added"] = a["date_added"]
                ub_id = _check(client.query("""mutation($o: UserBookCreateInput!) { insert_user_book(object: $o) { id error } }""",
                                            {"o": obj}), "insert_user_book")
                if a["finished_at"] and ub_id:
                    _check(client.query("""mutation($id: Int!, $r: DatesReadInput!) {
                        insert_user_book_read(user_book_id: $id, user_book_read: $r) { id error } }""",
                                        {"id": ub_id, "r": {"finished_at": a["finished_at"]}}), "insert_user_book_read")
            elif a["kind"] in ("status", "rating"):
                obj = {"status_id": a["status_id"]} if a["kind"] == "status" else {"rating": a["rating"]}
                _check(client.query("""mutation($id: Int!, $o: UserBookUpdateInput!) { update_user_book(id: $id, object: $o) { id error } }""",
                                    {"id": a["user_book_id"], "o": obj}), "update_user_book")
            elif a["kind"] == "date":
                if a.get("read_id"):
                    _check(client.query("""mutation($id: Int!, $r: DatesReadInput!) { update_user_book_read(id: $id, object: $r) { id error } }""",
                                        {"id": a["read_id"], "r": {"finished_at": a["finished_at"]}}), "update_user_book_read")
                else:
                    _check(client.query("""mutation($id: Int!, $r: DatesReadInput!) {
                        insert_user_book_read(user_book_id: $id, user_book_read: $r) { id error } }""",
                                        {"id": a["user_book_id"], "r": {"finished_at": a["finished_at"]}}), "insert_user_book_read")
            done[a["kind"]] += 1
        except Exception as e:  # noqa: BLE001 - keep going, report every failure
            errors.append({"title": a["title"], "kind": a["kind"], "error": str(e)[:200]})
    summary = (f"Pushed to Hardcover: {done['add']} added, {done['status']} status, {done['rating']} ratings, "
               f"{done['date']} finish dates" + (f"; {len(errors)} failed" if errors else "") + ".")
    log_event(conn, "push", summary)
    return {"done": done, "errors": errors, "summary": summary}
