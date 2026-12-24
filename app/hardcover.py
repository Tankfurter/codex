"""Hardcover GraphQL API client (standard library only). Ported from new_book_finder and extended."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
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


class HardcoverClient:
    """Rate-limited client. Hardcover allows 60 requests/minute."""

    def __init__(self, token: str | None = None, min_interval: float = 1.05):
        tok = token or load_token()
        if not tok:
            raise HardcoverError("No Hardcover API key. Put HARDCOVER_API_KEY=... in .env "
                                 "(get one at https://hardcover.app/account/api).")
        self.auth = tok if tok.lower().startswith("bearer ") else f"Bearer {tok}"
        self.min_interval = min_interval
        self._last = 0.0
        self.requests = 0

    def _throttle(self):
        wait = self.min_interval - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()

    def query(self, gql: str, variables: dict | None = None, retries: int = 4) -> dict[str, Any]:
        payload = json.dumps({"query": gql, "variables": variables or {}}).encode()
        last: Exception | None = None
        for attempt in range(retries):
            self._throttle()
            self.requests += 1
            req = urllib.request.Request(ENDPOINT, data=payload, method="POST", headers={
                "Authorization": self.auth, "Content-Type": "application/json", "User-Agent": "bookstats/1.0"})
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
                          {"q": text, "t": kind, "n": per_page})
        hits = ((data.get("search") or {}).get("results") or {}).get("hits") or []
        return [h.get("document") or {} for h in hits if isinstance(h, dict)]

    def search_series(self, text: str, per_page: int = 8) -> list[dict]:
        return self._search(text, "Series", per_page)

    def search_books(self, text: str, per_page: int = 5) -> list[dict]:
        return self._search(text, "Book", per_page)

    # ---- series --------------------------------------------------------------------
    def fetch_book_series_links(self, book_id: int) -> list[dict]:
        data = self.query("""query($id: Int!) { books(where: {id: {_eq: $id}}, limit: 1) {
            book_series { position series { id name slug books_count primary_books_count author { name } } } } }""",
                          {"id": book_id})
        books = data.get("books") or []
        return books[0].get("book_series") or [] if books else []

    def fetch_series_batch(self, ids: list[int]) -> list[dict]:
        if not ids:
            return []
        data = self.query("""query($ids: [Int!]!) { series(where: {id: {_in: $ids}}) {
            id name slug books_count primary_books_count is_completed author { name }
            book_series(where: {book: {compilation: {_eq: false}, book_status_id: {_eq: 1}}},
                        order_by: {position: asc_nulls_last}) {
              position details book { id title slug release_date release_year users_count } } } }""",
                          {"ids": ids})
        return data.get("series") or []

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
