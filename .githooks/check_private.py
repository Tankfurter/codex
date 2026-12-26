"""Stops private information from being committed or pushed. Called by the pre-commit and pre-push hooks next to this file.

Switch it on once per clone:  git config core.hooksPath .githooks
It refuses private files (.env, data/, databases, exports), anything that looks like a key, the actual values in your .env files,
your Google Sheet's address and secret, and any phrase listed in .private-words (git-ignored, one per line).
"""
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

MAX_MB = 10
FILES = re.compile(r"(^|/)(\.env(\.(?!example$)[^/]*)?|\.private-words|id_(rsa|ed25519|ecdsa)|[^/]*\.(pem|key|p12|pfx|bundle|tar|tar\.gz|tgz|zip|log|sql"
                   r"|db|db-\w+|sqlite\w*)|goodreads_library_export[^/]*\.csv)$|^data/", re.I)
KEYS = {"a private key": r"BEGIN [A-Z ]*PRIVATE KEY", "a login token (JWT)": r"\beyJ[\w-]{15,}\.[\w-]{10,}", "a GitHub token": r"\b(gh[pousr]_\w{30,}|github_pat_\w{30,})",
        "an AWS key": r"\bAKIA[0-9A-Z]{16}\b", "a Google key": r"\bAIza[\w-]{35}", "an AI service key": r"\bsk-[\w-]{20,}",
        "a Google Sheet script address": r"script\.google\.com/\S*/s/[\w-]{30,}"}
ZERO = re.compile(r"^0+$")


def git(*args) -> str:
    return subprocess.run(["git", *args], capture_output=True, check=True).stdout.decode("utf-8", "replace")


def private_values(root: Path) -> dict[str, str]:
    """{value: what to call it}. The values themselves are never printed."""
    out = {}
    for f in (root / ".env", root.parent / ".env"):
        for line in f.read_text(encoding="utf-8").splitlines() if f.is_file() else ():
            k, eq, v = line.partition("=")
            v = v.split(" #")[0].strip().strip("\"'")
            if eq and not k.lstrip().startswith("#") and len(v) >= 8:
                out[v] = f"the value of {k.strip()} from {f}"
    db = root / "data" / "codex.db"
    if db.is_file():
        conn = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)
        try:
            for k, v in conn.execute("SELECT key, value FROM settings WHERE key IN ('sheet_url', 'sheet_secret')"):
                if v:
                    out[v] = f"your {k.replace('_', ' ')}"
        finally:
            conn.close()
    return out


def private_words(root: Path) -> list[str]:
    f = root / ".private-words"
    return [w for line in f.read_text(encoding="utf-8").splitlines() if (w := line.strip()) and not w.startswith("#")] if f.is_file() else []


def check_text(text: str, values: dict, words: list, where: str) -> set[str]:
    low = text.lower()
    return ({f"{where}: contains {name}" for v, name in values.items() if v in text}
            | {f"{where}: looks like it contains {name}" for name, p in KEYS.items() if re.search(p, text)}
            | {f"{where}: contains “{w}” from .private-words" for w in words if w.lower() in low})


def check_files(listing: str, where: str) -> set[str]:
    """listing: git's raw -z output, ':mode mode sha sha status' then the path."""
    out, parts = set(), listing.split("\0")
    for meta, path in zip(parts[::2], parts[1::2]):
        sha, status = meta.split()[-2:]
        if status == "D":
            continue
        if FILES.search(path):
            out.add(f"{where}: {path} is a private file")
        elif not ZERO.match(sha) and meta.split()[1] != "160000" and int(git("cat-file", "-s", sha)) > MAX_MB * 2**20:
            out.add(f"{where}: {path} is over {MAX_MB} MB")
    return out


def added(patch: str) -> str:
    return "\n".join(line[1:] for line in patch.splitlines() if line.startswith("+"))


def main(mode: str) -> int:
    root = Path(git("rev-parse", "--show-toplevel").strip())
    values, words, bad = private_values(root), private_words(root), set()
    diff = ("--no-renames", "--no-ext-diff", "--no-textconv", "--no-color", "--src-prefix=a/", "--dst-prefix=b/")
    if mode == "commit":
        bad |= check_files(git("diff", "--cached", "--raw", "-z", "--no-abbrev", "--no-renames"), "staged")
        bad |= check_text(added(git("diff", "--cached", *diff)), values, words, "staged")
    else:
        for line in sys.stdin.read().splitlines():
            _, sha, _, remote = line.split()
            if ZERO.match(sha):
                continue  # deleting a branch
            known = not ZERO.match(remote) and subprocess.run(["git", "cat-file", "-e", remote], capture_output=True).returncode == 0
            # every commit on its way out, not just the latest files: something added and later removed is still public
            for c in git("rev-list", sha, *([f"^{remote}"] if known else [])).split():
                where = f"commit {c[:7]}"
                bad |= check_files(git("diff-tree", "-r", "-m", "--root", "--no-commit-id", "--raw", "-z", "--no-abbrev", "--no-renames", c), where)
                bad |= check_text(git("log", "-1", "--format=%B", c) + added(git("diff-tree", "-r", "-m", "-p", "--root", "--no-commit-id", *diff, c)),
                                  values, words, where)
    if bad:
        print(f"\nSTOPPED: this {mode} contains private information. Nothing was {'pushed' if mode == 'push' else 'committed'}.\n", file=sys.stderr)
        print("\n".join(f"  - {b}" for b in sorted(bad)), file=sys.stderr)
        print("\nTake it out and try again. If a commit already contains it, that commit has to be rewritten, not just followed by a fix.\n", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
