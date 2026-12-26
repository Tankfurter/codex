"""Hardcover GraphQL API client (standard library only). Ported from new_book_finder and extended."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from collections import Counter, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import DATA_DIR, ROOT

ENDPOINT = "https://api.hardcover.app/v1/graphql"
ENV_FILES = [ROOT / ".env", DATA_DIR / ".env"]
KEY_NAMES = ("HARDCOVER_API_KEY", "HARDCOVER_TOKEN", "API_KEY")


def load_token() -> str | None:
    """Hardcover API token from the environment, or a .env file in the project root or data dir."""
    for k in KEY_NAMES[:2]:
        if v := os.environ.get(k, "").strip().strip("\"'"):
            return v
    for p in ENV_FILES:
        if not p.is_file():
            continue
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                k, v = line.split("=", 1)
                if k.strip().upper() in KEY_NAMES and (v := v.strip().strip("\"'")):
                    return v
            else:
                return line.strip("\"'")
    return None


class HardcoverError(RuntimeError):
    pass


# ---- shared by every client in the process: response cache, call counter, rate limit ----------
DAILY_LIMIT = int(os.environ.get("HARDCOVER_DAILY_LIMIT") or 1000)  # our own safety cap per UTC day, 0 = off
PER_MINUTE = 50  # Hardcover allows 60; leave headroom
DAY = 86400
CACHE_DB = DATA_DIR / "hardcover_cache.db"  # disposable: deleting it only costs a few extra calls
_net_lock = threading.Lock()
_recent: deque[float] = deque()


def _cache() -> sqlite3.Connection:
    CACHE_DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(CACHE_DB, timeout=30)
    c.execute("CREATE TABLE IF NOT EXISTS responses (key TEXT PRIMARY KEY, body TEXT NOT NULL, stored REAL NOT NULL)")
    c.execute("CREATE TABLE IF NOT EXISTS calls (day TEXT PRIMARY KEY, n INTEGER NOT NULL, cached INTEGER NOT NULL DEFAULT 0)")
    return c


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _count(column: str) -> None:
    c = _cache()
    with c:
        c.execute("INSERT INTO calls (day, n) VALUES (?, 0) ON CONFLICT(day) DO NOTHING", (_today(),))
        c.execute(f"UPDATE calls SET {column} = {column} + 1 WHERE day = ?", (_today(),))
    c.close()


def usage(days: int = 30) -> dict:
    """API calls made per UTC day, and how many were answered from the cache instead."""
    c = _cache()
    rows = c.execute("SELECT day, n, cached FROM calls ORDER BY day DESC LIMIT ?", (days,)).fetchall()
    c.close()
    today = next((r for r in rows if r[0] == _today()), (_today(), 0, 0))
    return {"today": today[1], "cached_today": today[2], "daily_limit": DAILY_LIMIT,
            "days": [{"day": d, "calls": n, "cached": k} for d, n, k in rows]}


def main_author(s: dict) -> str | None:
    """Who wrote most of a series' books. Hardcover leaves the author of some series empty, but not of their books."""
    names = Counter()
    for bs in s.get("book_series") or []:
        for c in (bs.get("book") or {}).get("contributions") or []:
            if c.get("contribution") in (None, "", "Author") and (name := (c.get("author") or {}).get("name")):
                names[name] += 1
                break  # the first one named is the main author
    top = names.most_common(2)
    return top[0][0] if top and (len(top) == 1 or top[0][1] > top[1][1]) else None


class HardcoverClient:
    """Rate-limited, counted client. Every real request goes through query()."""

    def __init__(self, token: str | None = None, min_interval: float = 1.05):
        tok = token or load_token()
        if not tok:
            raise HardcoverError("No Hardcover API key. Put HARDCOVER_API_KEY=... in .env "
                                 "(get one at https://hardcover.app/account/api).")
        self.auth = tok if tok.lower().startswith("bearer ") else f"Bearer {tok}"
        self.min_interval = min_interval
        self.requests = 0

    def _throttle(self):
        if DAILY_LIMIT and usage(1)["today"] >= DAILY_LIMIT:
            raise HardcoverError(f"Daily Hardcover budget of {DAILY_LIMIT} calls used up; it resets at 00:00 UTC "
                                 "(HARDCOVER_DAILY_LIMIT in .env)")
        with _net_lock:  # one queue for all clients, so a sync and a search can't add up past the limit
            now = time.monotonic()
            while _recent and now - _recent[0] > 60:
                _recent.popleft()
            wait = self.min_interval - (now - _recent[-1]) if _recent else 0
            if len(_recent) >= PER_MINUTE:
                wait = max(wait, 60 - (now - _recent[0]))
            if wait > 0:
                time.sleep(wait)
            _recent.append(time.monotonic())
        _count("n")

    def query(self, gql: str, variables: dict | None = None, retries: int = 4, ttl: float = 0) -> dict[str, Any]:
        """Run a query. ttl > 0 answers from (and stores in) the on-disk cache for that many seconds."""
        if not ttl:
            return self._request(gql, variables, retries)
        key = hashlib.sha256(json.dumps([" ".join(gql.split()), variables], sort_keys=True).encode()).hexdigest()
        c = _cache()
        row = c.execute("SELECT body FROM responses WHERE key = ? AND stored > ?", (key, time.time() - ttl)).fetchone()
        c.close()
        if row:
            _count("cached")
            return json.loads(row[0])
        data = self._request(gql, variables, retries)
        c = _cache()
        with c:
            c.execute("DELETE FROM responses WHERE stored < ?", (time.time() - 60 * DAY,))
            c.execute("INSERT OR REPLACE INTO responses VALUES (?, ?, ?)", (key, json.dumps(data), time.time()))
        c.close()
        return data

    def _request(self, gql: str, variables: dict | None, retries: int) -> dict[str, Any]:
        payload = json.dumps({"query": gql, "variables": variables or {}}).encode()
        last: Exception | None = None
        for attempt in range(retries):
            self._throttle()
            self.requests += 1
            req = urllib.request.Request(ENDPOINT, data=payload, method="POST", headers={
                "Authorization": self.auth, "Content-Type": "application/json", "User-Agent": "codex/1.0"})
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    data = json.loads(resp.read().decode())
                if data.get("errors"):
                    raise HardcoverError("; ".join(e.get("message", str(e)) for e in data["errors"]))
                return data.get("data") or {}
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="replace")[:300]
                if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                    time.sleep((2 ** attempt) * 3)
                    last = HardcoverError(f"HTTP {e.code}: {body}")
                    continue
                raise HardcoverError(f"Hardcover HTTP {e.code}: {body}") from e
            except (urllib.error.URLError, TimeoutError) as e:
                if attempt < retries - 1:
                    time.sleep((2 ** attempt) * 2)
                    last = e
                    continue
                raise HardcoverError(f"Hardcover network error: {e}") from e
        raise HardcoverError(f"Hardcover request failed after retries: {last}")

    # ---- search ------------------------------------------------------------------
    def _search(self, text: str, kind: str, per_page: int) -> list[dict]:
        data = self.query("""query($q: String!, $t: String!, $n: Int!) {
            search(query: $q, query_type: $t, per_page: $n, page: 1) { results } }""",
                          {"q": " ".join(text.split()), "t": kind, "n": per_page}, ttl=14 * DAY)
        hits = ((data.get("search") or {}).get("results") or {}).get("hits") or []
        return [h.get("document") or {} for h in hits if isinstance(h, dict)]

    def search_series(self, text: str, per_page: int = 8) -> list[dict]:
        return self._search(text, "Series", per_page)

    def search_series_many(self, texts: list[str], per_page: int = 6) -> list[list[dict]]:
        """Several series searches in ONE API call (GraphQL aliases). Results in the same order."""
        if not texts:
            return []
        n = range(len(texts))
        q = (f"query({', '.join(f'$q{i}: String!' for i in n)}) {{ "
             + " ".join(f's{i}: search(query: $q{i}, query_type: "Series", per_page: {per_page}, page: 1) {{ results }}' for i in n) + " }")
        data = self.query(q, {f"q{i}": " ".join(t.split()) for i, t in enumerate(texts)}, ttl=14 * DAY)
        return [[h.get("document") or {} for h in ((data.get(f"s{i}") or {}).get("results") or {}).get("hits") or []] for i in n]

    def search_books(self, text: str, per_page: int = 5) -> list[dict]:
        return self._search(text, "Book", per_page)

    # ---- series --------------------------------------------------------------------
    def fetch_book_series_links(self, book_id: int) -> list[dict]:
        data = self.query("""query($id: Int!) { books(where: {id: {_eq: $id}}, limit: 1) {
            book_series { position series { id name slug books_count primary_books_count author { name } } } } }""",
                          {"id": book_id}, ttl=30 * DAY)
        books = data.get("books") or []
        return books[0].get("book_series") or [] if books else []

    def fetch_series_batch(self, ids: list[int], tags: bool = False) -> list[dict]:
        """Series with their books. tags adds each book's genre tags (bigger response, same single call)."""
        if not ids:
            return []
        q = """query($ids: [Int!]!) { series(where: {id: {_in: $ids}}) {
            id name slug books_count primary_books_count is_completed author { name }
            book_series(where: {book: {compilation: {_eq: false}, book_status_id: {_eq: 1}}},
                        order_by: {position: asc_nulls_last}) {
              position details book { id title slug release_date release_year users_count
                contributions(limit: 3) { contribution author { name } } } } } }"""
        if tags:
            q = q.replace("release_year users_count\n", "release_year users_count cached_tags\n")
        data = self.query(q, {"ids": ids})
        out = data.get("series") or []
        for s in out:
            if not (s.get("author") or {}).get("name") and (name := main_author(s)):
                s["author"] = {"name": name}
        return out

    def about_series(self, ids: list[int]) -> dict[int, dict]:
        """Blurb, rating and cover for many series in one call; the first book speaks for the series when it has no text of its own."""
        data = self.query("""query($ids: [Int!]!) { series(where: {id: {_in: $ids}}) { id description
            book_series(where: {position: {_eq: 1}, book: {compilation: {_eq: false}}}, order_by: {book: {users_count: desc}}, limit: 1) {
              book { title description rating ratings_count image { url } } } } }""", {"ids": ids})
        out = {i: {} for i in ids}
        for s in data.get("series") or []:
            b = (s["book_series"] or [{}])[0].get("book") or {}
            out[s["id"]] = {"blurb": s["description"] or b.get("description"), "blurb_from": None if s["description"] else b.get("title"),
                            "rating": b.get("rating"), "ratings_count": b.get("ratings_count") or 0, "image": (b.get("image") or {}).get("url")}
        return out

    # ---- book enrichment -------------------------------------------------------------
    BOOK_FIELDS = """id title slug pages rating ratings_count release_date cached_tags users_count
                     contributions { contribution author { id name } }"""

    def editions_by_isbn(self, isbn13: list[str], isbn10: list[str]) -> list[dict]:
        data = self.query(f"""query($a: [String!]!, $b: [String!]!) {{
            editions(where: {{_or: [{{isbn_13: {{_in: $a}}}}, {{isbn_10: {{_in: $b}}}}]}}) {{
              isbn_13 isbn_10 book {{ {self.BOOK_FIELDS} }} }} }}""", {"a": isbn13 or [""], "b": isbn10 or [""]})
        return data.get("editions") or []

    def books_by_ids(self, ids: list[int]) -> list[dict]:
        if not ids:
            return []
        data = self.query(f"""query($ids: [Int!]!) {{ books(where: {{id: {{_in: $ids}}}}) {{ {self.BOOK_FIELDS} }} }}""",
                          {"ids": ids})
        return data.get("books") or []

    def author_books(self, author_ids: list[int], since_year: int) -> list[dict]:
        """Recent and upcoming books where one of these authors is the primary author."""
        data = self.query("""query($a: [Int!]!, $y: Int!) {
            books(where: {contributions: {author_id: {_in: $a}, _or: [{contribution: {_is_null: true}}, {contribution: {_eq: "Author"}}]},
                          release_year: {_gte: $y}, compilation: {_eq: false}, book_status_id: {_eq: 1}},
                  order_by: {release_date: desc_nulls_last}, limit: 400) {
              id title slug release_date release_year users_count
              contributions(where: {_or: [{contribution: {_is_null: true}}, {contribution: {_eq: "Author"}}]}) { author_id }
              book_series { position series { id name } } } }""", {"a": author_ids, "y": since_year})
        return data.get("books") or []


GENERIC_TAGS = {"epopeyas", "aventura", "aventuras", "fantasia", "ficcion", "ciencia ficcion", "novela", "literatura", "fantastique", "roman", "fiction", "adult", "novel", "novels", "audiobook", "ebook", "books", "general", "kindle", "nonfiction"}
TAG_ALIASES = {"sci fi": "Science Fiction", "scifi": "Science Fiction", "sf": "Science Fiction",
               "litrpg": "LitRPG", "lit rpg": "LitRPG", "gamelit": "GameLit", "game lit": "GameLit", "progression fantasy": "Progression Fantasy", "ya": "Young Adult", "lgbt": "LGBTQ", "lgbtq": "LGBTQ"}


def clean_tag(tag: str) -> str | None:
    """Hardcover's community tags mix languages and spellings; keep a tidy English label or None."""
    t = re.sub(r"\s+", " ", (tag or "").replace("&", " and ").replace("_", " ")).strip()
    t = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", t)  # DarkFantasy -> Dark Fantasy
    if not t or not re.fullmatch(r"[A-Za-z][A-Za-z '\-]*", t):
        return None  # non-Latin script, accents (other languages), digits
    k = t.lower().replace("-", " ")
    if k in GENERIC_TAGS:
        return None
    if k in TAG_ALIASES:
        return TAG_ALIASES[k]
    return " ".join(w if w.isupper() and len(w) > 1 else w.capitalize() if i == 0 or w not in ("and", "of", "the")
                    else w for i, w in enumerate(k.split()))


def clean_tags(tags: list[str]) -> list[str]:
    out = []
    for t in tags:
        c = clean_tag(t)
        if c and c not in out:
            out.append(c)
    return out


def top_tags(cached_tags, category: str, n: int) -> list[str]:
    tags = (cached_tags or {}).get(category) or []
    tags = sorted((t for t in tags if t.get("tag") and (t.get("spoilerRatio") or 0) < .5),
                  key=lambda t: -(t.get("count") or 0))
    return clean_tags([t["tag"] for t in tags])[:n]
