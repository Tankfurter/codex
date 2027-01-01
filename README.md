<p align="center"><img src="app/static/img/logo.png" alt="Codex logo" width="180"></p>

# Codex

**Know what you've read, what's coming, and what to listen to next.**

Codex is a self-hosted app for people who read a lot of series. Goodreads knows what you've read, [Hardcover](https://hardcover.app) knows
which books exist, and [Audiobookshelf](https://www.audiobookshelf.org) knows which audiobooks you have. Codex joins the three, so one page
can answer questions none of them can alone: which series can I start tonight, which books am I still missing, and did a new
volume come out in something I was reading?

It runs on your own computer or home server, and your data stays there. Hardcover and Audiobookshelf are both optional: with just a
Goodreads export you still get all the reading stats.

## Features

**Decide what's next**
* One list of the series you want to read, ranked by how much you want them and whether they're ready to start
* Download checklist of every audiobook you're still missing, with an **On Kindle/Audible** tick for series you don't need to download
* Your own notes on every series, saved as you type
* Popup for each series with its books, description, cover and progress
* Fix a wrong or missing author, or search Hardcover again, without leaving the page

**Never miss a release**
* Series radar: books out now or announced in every series you've started
* Discover: new books by authors you already read
* A release calendar your phone can subscribe to

**See your reading**
* Yearly goal and race, finish-date calendar, ratings, authors, eras, genres and moods
* Missing read dates worked out from the books around them
* What changed between one Goodreads export and the next

**Keep everything in step**
* Audiobookshelf progress and downloads, refreshed every hour
* Two-way Google Sheet sync for the what's-next list
* Marks nearly finished audiobooks as finished, and lists what to mark as read on Goodreads
* Pushes shelves, ratings and dates to Hardcover, always with a preview first
* Exports: a cleaned CSV, and a short text file to give an AI when asking what to read
* Everything is also available over an [HTTP API](API.md)

More on each of these under [Features in detail](#features-in-detail). Built with Python (FastAPI) and SQLite, with a plain JavaScript
front end and no build step.

## Screenshots

All books, authors and numbers shown here are made up.

**What's next**: how much you want each series, and whether it's ready to start.
![What's next list with desire dots, progress bars and download status](docs/screenshots/whats-next.png)

**Download checklist**: what's still missing from Audiobookshelf.
![Download checklist with the missing books of each series](docs/screenshots/download-checklist.png)

| Series panel | Series radar |
|---|---|
| ![Panel with a series' books, description and notes](docs/screenshots/series-panel.png) | ![New and upcoming books in series you've read](docs/screenshots/series-radar.png) |
| **Overview** | **Finish-date calendar** |
| ![Yearly goal, totals and the yearly race chart](docs/screenshots/overview.png) | ![Calendar of every day a book was finished](docs/screenshots/time.png) |

## Quick start

You need Docker with Compose.

```sh
git clone https://github.com/Tankfurter/codex.git
cd codex
cp .env.example .env      # then add your keys (see below); all are optional
mkdir -p data             # create it yourself, or Docker makes it root-owned and the app can't write to it
docker compose up -d --build
```

Open <http://localhost:8000> and drop your Goodreads export on the page (see [Importing](#importing)). To look around
without your own data, import the made-up files in `sample/`, oldest first.

The container runs as user id 1000. If yours is different (`id -u`), run `sudo chown 1000 data`. The time zone is set in `docker-compose.yml`.

To update: `git pull && docker compose up -d --build`.

> **There is no login.** Anyone who can reach port 8000 can read and change everything, so keep it on your home network
> or behind a VPN or a proxy with a login.

## Getting your API keys

Both are optional, and you can add them later. A key works like a password: put it only in `.env`, never in code or an issue.

### Hardcover

1. Sign in at [hardcover.app](https://hardcover.app).
2. Open **[this link](https://hardcover.app/account/api/keys/new?scope=read:catalog+read:me:content+read:library+write:library)**. It's the
   *New API Key* form with the permissions Codex uses already ticked. (By hand: account settings → **Hardcover API** → **New API Key**.)

   | Permission | Used for |
   |---|---|
   | `read:catalog` | Series, books, release dates, genres |
   | `read:me:content`, `read:library` | Previewing *Push to Hardcover* |
   | `write:library` | Doing the push. Untick it if you won't use that |

3. Name it, for example `Codex`, and choose when it expires. Codex can't reach Hardcover after that date until you make a new key.
4. Create it, copy the key and paste it into `.env`:

   ```sh
   HARDCOVER_API_KEY=paste-it-here
   ```

### Audiobookshelf

API keys need Audiobookshelf 2.26 or newer, and an admin account to create them.

1. In Audiobookshelf's web page, go to **Settings → API Keys** (on some versions it's under **Settings → Users**) and add a key.
2. Name it, for example `Codex`. For the **user**, pick the account you listen with: Codex reads that user's progress, and marks books finished for it.
3. Leave the expiry empty, or you'll need a new key when it runs out. Make sure the key is active.
4. Copy the key straight away, because it's only shown once. Put it in `.env` with your server's address:

   ```sh
   ABS_URL=http://192.168.1.50:13378
   ABS_API_TOKEN=paste-it-here
   ```

   Use the address you open Audiobookshelf with from another device. `localhost` won't work, because inside Docker that means the Codex
   container itself.

### Check that they work

Run `docker compose up -d` again so Codex picks up the changes. Then press **Refresh from Audiobookshelf** on the *Audiobooks* tab, and search
for a series on the *What's next* tab with **Search Hardcover**. An error mentioning 401 or 403 means the key is wrong, expired, or
missing a permission. If a key ever leaks, delete it on the same page you made it and create a new one.

## Settings

All in `.env`. A missing key only switches off the features that need it.

| Setting | What it's for |
|---|---|
| `HARDCOVER_API_KEY` | Series, release dates, genres ([how to get it](#hardcover)) |
| `ABS_URL`, `ABS_API_TOKEN` | Your Audiobookshelf server and API key ([how to get it](#audiobookshelf)) |
| `ABS_LIBRARIES` | Library names or ids, comma-separated. Blank = all book libraries. Any others are left out of Codex completely |
| `AUTO_SYNC_HOURS` | Hours between Hardcover syncs (24; `0` = off) |
| `ABS_SYNC_MINUTES` | Minutes between Audiobookshelf refreshes (60; `0` = off) |
| `HARDCOVER_DAILY_LIMIT` | Safety cap on Hardcover calls per day (1000; `0` = off) |

## What isn't in this repository

* `.env`: your API keys.
* `data/`: your database, backups and Goodreads exports. **GitHub is not a backup of these**, so back up `data/` separately.
* Docker images: they're built from the `Dockerfile`.

## Features in detail

### Reading stats and releases

| | |
|---|---|
| **Up next** (Overview) | The next volume of each series you're reading that's already out, most recently active series first. |
| **Smarter read dates** | Books Goodreads left without a Date Read are dated from neighbouring books in the series, then the export's row order, then Date Added. Big bulk-add days stay undated. *Imports & sync → Read-date detective* shows every inferred date. |
| **Genres & moods** tab | Hardcover's community genres and moods for your books: what you read, how it changed by year, TBR vs. read. |
| **Crowd ratings are back** | Goodreads dropped *Average Rating* from exports in 2026, which hid the "you vs. the crowd" charts. Hardcover's community rating fills it in. Missing page counts are filled the same way. |
| **Discover** tab | Recent and announced books by authors you read (2+ books, or one you rated 4★+), minus anything already in your library or on the series radar. |
| **Release calendar** | `http://<host>:8000/calendar.ics` lists every dated upcoming release (your series and your authors). Subscribe to it from your phone or desktop calendar. |
| **Automatic sync** | Each import starts a background Hardcover sync. A scheduled one runs every 24 h (`AUTO_SYNC_HOURS`, `0` = off). New releases get a **new** badge for 14 days. |
| **Clean CSV export** | Your latest export with inferred dates filled in and ISBNs unwrapped, ready for Hardcover/StoryGraph. It's rebuilt from the database, so the original file isn't needed. |
| **Export for AI** (top bar) | Your reading history as a small text file to attach to Claude, Gemini or another AI when asking what to read: one line per series with the volumes you read, your rating and when you last read it. |
| **Push to Hardcover** | *Imports & sync → Push to Hardcover* previews what your Goodreads data would change on your Hardcover account (add missing books, move shelves forward, fill missing ratings and finish dates). You untick anything you don't want, then confirm. It never downgrades a shelf, never touches books you marked Paused, DNF or Ignored on Hardcover, and only overwrites ratings if you tick that option. |
| **Sortable tables** | Click any column header to sort; click again to reverse. |
| **Match picker** | Unmatched series get a *Find on Hardcover* button that lists scored candidates. No need to look up ids by hand. |

### What's next and Audiobookshelf

| | |
|---|---|
| **What's next** tab | The series and books you want to read, with desire (1–5; one dot hides it under "Not interested"), category, notes and status. Book counts and "series complete" come from Hardcover, read counts from Goodreads and Audiobookshelf, downloads from Audiobookshelf. Add by search, from suggestions, or by pasting a spreadsheet. **Copy titles** copies the series names in the current view (search, filters and sort order included), one per line, to paste into an AI chat. |
| **Audiobooks** tab | Your whole Audiobookshelf library by series: owned, read, left, hours left. |
| **Clear out "Continue listening"** | Marks books over 85% (adjustable) as finished on Audiobookshelf, dated to when you last played them. Undoable. |
| **Series panel** | Click a series name for its books (downloaded, left, read, upcoming), description, cover and a Hardcover link. **Edit** next to the author corrects the author or searches Hardcover again. **Your notes** are at the top: type your thoughts (up to 4,000 characters) and they save by themselves. The start of a note shows in the list, where you can click it to edit. Search and the Google Sheet include notes too. |
| **Series radar → What's next** | On "Out now, unread", one click adds the whole series to What's next. |
| **Download checklist** | On the What's next tab: every book still missing from Audiobookshelf, series by series, with tick boxes and a copy button. Tick **On Kindle/Audible** (here or in the series panel) for a series you have on Kindle/Audible: it leaves the checklist and counts as ready to start. |
| **Mark these read on Goodreads** | Books finished on Audiobookshelf that your latest Goodreads export doesn't have as read, with finish dates. |
| **Google Sheet** | Two-way sync with a "What's next" tab in your own sheet (setup steps are in the app). Other tabs are never touched. |
| **API** | Everything above and the rest of the app over HTTP: see [API.md](API.md), or `/docs` on the running server. |

**Hardcover calls** are kept low: searches are cached for 14 days, series are only refetched when due (daily if a book is about to
come out, otherwise every 3 days, monthly for finished series), the author check is weekly, and a daily cap stops runaways.
Usage per day: `GET /api/hardcover/usage`.

## Importing

1. Goodreads → My Books → **Import and export** → **Export Library**.
2. Drop `goodreads_library_export.csv` anywhere on the page, **or** copy it into `data/inbox/`. Files there
   are picked up within a minute.

Each import is a delta: changes are logged, re-uploading the same file is a no-op, and reading start
dates are inferred from when a book first shows up on *currently-reading*. Mutes, skips and manual links
survive re-imports.

## Terminal

```sh
.venv/bin/python -m app.cli import data/exports/2026-12-05_goodreads_library_export.csv
.venv/bin/python -m app.cli sync [--retry-unmatched] [--no-enrich]
.venv/bin/python -m app.cli radar [--extras] [--search Dinniman] [--limit 0]
.venv/bin/python -m app.cli discover
.venv/bin/python -m app.cli series --unmatched
.venv/bin/python -m app.cli mute|unmute <series_id> · skip|unskip <release_id> · link <series_id> <hardcover_id>
```

## Layout

```
app/main.py        FastAPI routes, inbox watcher, background Hardcover sync + scheduler, calendar feed, clean export
app/importer.py    Goodreads CSV parsing and delta merge; series tracking
app/goodreads.py   series-in-title parsing and read-date inference
app/hardcover.py   Hardcover GraphQL client (rate limited to 60 req/min), tag clean-up
app/series.py      series matching, release sync, book enrichment, author watch, radar, discover
app/abs.py         Audiobookshelf client, local mirror, matching, mark-as-finished and undo
app/want.py        what's-next list: entries, counts, suggestions, spreadsheet import
app/sheet.py       two-way Google Sheet sync (three-way merge); sheet_script.gs is the Apps Script side
app/hcpush.py      plan + apply for pushing shelves/ratings/dates up to your Hardcover library
app/stats.py       every aggregate the stats tabs draw (one /api/stats payload)
app/cli.py         terminal commands
app/static/        index.html, app.js (charts and tabs), next.js (What's next, Audiobooks), style.css, vendored ECharts
docs/screenshots/  pictures for this README, taken with invented data
assets/            original artwork; scripts/make_icons.py turns it into app/static/img/
scripts/migrate.py one-time move from the two older apps Codex replaced; not needed for a new install
tests/             pytest (no network; never touches data/)
```

## Development

```sh
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/uvicorn app.main:app --reload --port 8000
.venv/bin/python -m pytest -q       # no network, never touches data/; the sheet tests need Node.js
```

Before you commit, switch on the privacy check (once per clone):

```sh
git config core.hooksPath .githooks
```

It refuses to commit or push `.env`, `data/`, databases, exports, anything that looks like a key, the values in your own `.env`, and any
phrase you list in `.private-words` (git-ignored, one per line).

`AGENTS.md` has notes for AI coding assistants.

## License

[MIT](LICENSE). The bundled [Apache ECharts](https://echarts.apache.org) (`app/static/vendor/`) is under the Apache License 2.0.
