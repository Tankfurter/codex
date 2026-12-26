# Codex API

Base URL: `http://localhost:8000` on the host, or `http://<host>:8000` on the LAN. JSON in and out, no login.
Live schema: `/openapi.json`; interactive docs: `/docs`.

Errors return `{"detail": "..."}`: 400 bad input, 404 not found, 409 already exists or a sync is running, 422 invalid field,
502 Hardcover or Audiobookshelf failed.

**Cost column:** *local* = no outside calls. *ABS* = calls your own Audiobookshelf. *HC n* = uses up to n Hardcover calls.

## Start here

| Endpoint | Cost | What you get |
|---|---|---|
| `GET /api/summary` | local | Currently reading, top 15 what's-next picks, next volumes of series in progress, upcoming releases, audiobook totals, sync health |

```sh
curl -s localhost:8000/api/summary | jq .whats_next
```

## What's next

| Endpoint | Cost | Notes |
|---|---|---|
| `GET /api/want?status=&stage=&complete=&category=&q=` | local | The list, best pick first. `complete`: `yes` `no` `unknown`. Series with desire 1 ("not interested") are left out unless you use `hidden=yes`, `hidden=only` or search with `q` |
| `POST /api/want` | HC 0–1 | Add. 409 if already listed |
| `PATCH /api/want/{id}` | local | Send only the fields to change |
| `GET /api/want/{id}/about` | ≤1 call, then stored | Blurb, cover, rating, narrator. One call covers up to 50 series |
| `DELETE /api/want/{id}` | local | Remove. To keep a record, set `status` to `done` or `dropped` instead; to hide it, set `desire` to 1 |
| `GET /api/want/search?q=&author=&hardcover=false` | local, or HC 1–2 | Find a series to add. Hardcover searches are cached 14 days |
| `GET /api/want/suggestions` | local | Downloaded or shelved to-read, but not started or listed |
| `POST /api/want/import` | local, then background | `{"text": "<CSV or pasted cells with a header row>", "dry_run": true}` |

Fields you can set: `name`, `author`, `category`, `desire` (1–5; 1 = not interested: hidden and never looked up while the status is `want` or `waiting`), `status` (`want` `reading` `waiting` `done` `dropped`), `notes`,
`tags` (relationship types or other labels),
`total_books` (only used while Hardcover has no book list), `is_complete` (is the *series* finished; `null` = use Hardcover's answer).
`source` (`kindle` = you have the series on Kindle/Audible, so nothing needs downloading; `null` = Audiobookshelf).
When adding, also `kind` (`series` or `book`) and `hardcover_series_id`.

Fields worked out for you:

| Field | Meaning |
|---|---|
| `total_books`, `announced` | Main-series books already out / not out yet |
| `read`, `left` | Read on Goodreads or finished on Audiobookshelf / still to read |
| `downloaded`, `ready` | On Audiobookshelf / on Audiobookshelf and unread |
| `missing` | Unread books still to download: not on Audiobookshelf. Always empty when `source` is `kindle` |
| `on_kindle` | With `source` `kindle`: the unread books that aren't on Audiobookshelf |
| `next` | The next unread book |
| `stage` | `ready` everything left is downloaded · `kindle` everything left is downloaded or on Kindle/Audible · `partial` the next book is · `needed` the next book isn't · `caught_up` · `unknown` no book list yet |
| `books` | Every book with `position`, `title`, `released`, `read`, `downloaded`, `progress` |
| `match_status` | `pending` (being looked up), `matched`, `manual`, or `unmatched` (needs a link, below) |

```sh
# What can I start right now?
curl -s 'localhost:8000/api/want?stage=ready' | jq '.[] | {name, author, desire, left, hours_ready}'

# Add a series: check what's known locally, then Hardcover, then add with the id
curl -s 'localhost:8000/api/want/search?q=mother+of+learning&hardcover=true' | jq
curl -s localhost:8000/api/want -H 'Content-Type: application/json' \
  -d '{"name": "Mother of Learning", "author": "Domagoj Kurmaić", "hardcover_series_id": 17353, "desire": 5}'

# Without an id it's matched in the background (check match_status a minute later)
curl -s localhost:8000/api/want -H 'Content-Type: application/json' -d '{"name": "Cradle", "author": "Will Wight"}'

# Every book still to download (title is null when only its number is known)
curl -s localhost:8000/api/want | jq '.[] | select(.status != "done" and .status != "dropped" and (.missing | length) > 0) | {name, author, missing}'

# Finished series I could start tonight; then hide one, and find hidden ones later
curl -s 'localhost:8000/api/want?complete=yes&stage=ready' | jq '.[].name'
curl -s -X PATCH localhost:8000/api/want/12 -H 'Content-Type: application/json' -d '{"desire": 1}'
curl -s 'localhost:8000/api/want?hidden=only' | jq '.[] | {id, name}'

# On Kindle/Audible: nothing to download (null puts it back to Audiobookshelf)
curl -s -X PATCH localhost:8000/api/want/12 -H 'Content-Type: application/json' -d '{"source": "kindle"}'

# Change or finish an entry
curl -s -X PATCH localhost:8000/api/want/12 -H 'Content-Type: application/json' -d '{"desire": 5, "notes": "after Dune"}'
curl -s -X PATCH localhost:8000/api/want/12 -H 'Content-Type: application/json' -d '{"status": "done"}'
```

Fix a wrong or missing match using the entry's `series_id`: `GET /api/series/{series_id}/candidates?q=&author=` (HC 1–2), then
`POST /api/series/{series_id}/link` with `{"hardcover_series_id": 123}` (HC 1).

## Audiobookshelf

| Endpoint | Cost | Notes |
|---|---|---|
| `GET /api/abs/library?library=` | local | Everything by series: `have`, `read`, `left`, `hours_left`, `released`, plus `standalone` and `totals`. `library` is a name or id. Large |
| `GET /api/abs/status` | local | Last refresh, last error, what can be undone |
| `POST /api/abs/sync` | ABS | Refresh now (automatic every hour) |
| `GET /api/abs/finish?threshold=0.85` | ABS | Preview: books past the threshold but not finished. Changes nothing |
| `POST /api/abs/finish` | **ABS write** | `{"threshold": 0.85, "item_ids": [...]}`. Leave out `item_ids` for all of them |
| `POST /api/abs/finish/undo` | **ABS write** | `{"batch": "..."}` from the finish reply or `/api/abs/status` |

Finishing changes the real Audiobookshelf account, so show the preview and ask first.

```sh
curl -s localhost:8000/api/abs/finish | jq '.[] | {title, progress, minutes_left}'
curl -s localhost:8000/api/abs/finish -H 'Content-Type: application/json' -d '{"threshold": 0.85}' | jq '{batch, n: (.finished|length), failed}'
```

## Goodreads to-do list

| Endpoint | Cost | Notes |
|---|---|---|
| `GET /api/goodreads/missing?include_handled=false` | local | Finished on Audiobookshelf but not read in the latest Goodreads export: `title`, `author`, `started`, `finished`, `date_reliable`, `goodreads_shelf`, `goodreads_url` |
| `POST /api/goodreads/missing/{item_id}/handled` | local | `{"on": true}` ticks a book off. Doesn't touch Goodreads, which has no API |

`date_reliable: false` means many books were ticked off on that day, so `finished` isn't the day it was read.

```sh
curl -s localhost:8000/api/goodreads/missing | jq '.[] | {title, author, finished, date_reliable}'
```

## Google Sheet

| Endpoint | Cost | Notes |
|---|---|---|
| `GET /api/sheet/status` | local | Connected? Last sync? |
| `POST /api/sheet/sync` | **Google write** | `{"missing": "ask"}`. Two-way sync of the "What's next" tab |
| `GET /api/sheet/script` · `POST /api/sheet/connect` | local · Google | One-time setup, normally done in the app. The script contains a secret |

The sync reply lists `changed_here`, `added_here`, `removed_here`, `added_to_sheet`, `removed_from_sheet`, `cells_updated`, `clashes`
(edited on both sides; the sheet wins) and `problems`. Removing a row on either side removes it on the other. If many rows vanish from the
sheet at once you get a 409 and nothing changes: ask the user, then repeat with `"missing": "restore"` or `"remove"`.

## Series radar and discover

| Endpoint | Cost | Notes |
|---|---|---|
| `GET /api/radar?extras=0` | local | Series you've started: `out_now` (with `downloaded`), `upcoming`, `caught_up`, `unmatched`, `muted`, `status`, `up_next`. `extras=1` adds novellas |
| `POST /api/series/{id}/mute` · `/extras` | local | `{"on": true}` or `false` |
| `POST /api/release/{id}/skip` | local | `{"on": true}`; `GET /api/releases/skipped` lists them |
| `GET /api/discover` | local | New and announced books by authors you read |
| `POST /api/author/{id}/mute` · `POST /api/author-release/{id}/skip` | local | `{"on": true}` |
| `GET /calendar.ics` | local | Release calendar feed |

## Reading history

| Endpoint | Cost | Notes |
|---|---|---|
| `GET /api/stats` | local | Every number behind the charts. Large |
| `GET /api/books` | local | All Goodreads books with shelf, rating, dates, series, genres |
| `GET /api/imports` · `GET /api/dates` | local | Import history and changes · inferred read dates |
| `POST /api/import` | local, then background sync | Goodreads CSV: `curl -F file=@export.csv localhost:8000/api/import` |
| `POST /api/settings` | local | `{"goal": 100}` books per year |
| `GET /api/export-clean?rating_mode=round` | local | Cleaned CSV (`round` or `keep`) |
| `GET /api/export-ai` | local | Reading history as compact text for an AI prompt: one line per series with volumes, rating, last read month |

## Hardcover sync

| Endpoint | Cost | Notes |
|---|---|---|
| `GET /api/hardcover/usage?days=30` | local | Calls per day, cache hits, daily cap |
| `GET /api/sync/status` | local | Whether a background job is running |
| `POST /api/sync` | HC, only what's due | `{"retry_unmatched": false, "enrich": true, "force": false}`. `force` refetches everything (about 10+ calls); rarely needed |
| `GET /api/push/preview` | HC several | What a push would change on your Hardcover account |
| `POST /api/push` | **HC write** | `{"keys": ["add:123", ...]}` from the preview, as `"<kind>:<gr_id>"`. Ask first |
