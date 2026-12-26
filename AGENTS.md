# Codex: notes for AI assistants

This is the user's single, current project for reading stats, series tracking, the what's-next list and Audiobookshelf.
`../reading_stats`, `../depreciated_book_finder` and `../book_tracker` are deprecated; don't work there.

- **To answer questions or change the list, use the HTTP API: read [API.md](API.md).** Start with `GET /api/summary`.
- Don't edit `data/codex.db` directly while the container runs.
- `POST /api/abs/finish`, `POST /api/push` and `POST /api/sheet/sync` write to outside accounts. Show the preview and get the user's OK first.
- Hardcover calls are limited. Prefer local endpoints; don't loop over `hardcover=true` searches or use `force`.
- `.env` holds API keys: never print or commit it.
- The GitHub repo is public. No real titles from the user's library in code, tests or commit messages: invent them. Never bypass the privacy
  hooks (`--no-verify`); in a new clone run `git config core.hooksPath .githooks`.

Working on the code: `.venv/bin/python -m pytest -q` (no network, never touches `data/`), then
`docker compose up -d --build`. Back up `data/codex.db` before schema changes.
