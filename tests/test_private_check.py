"""The commit/push guard in .githooks, run for real in a throwaway repository."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

HOOKS = Path(__file__).parent.parent / ".githooks"


@pytest.fixture
def repo(tmp_path):
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    work = tmp_path / "outer" / "work"
    work.mkdir(parents=True)

    def run(*args, ok=True):
        r = subprocess.run(["git", *args], cwd=work, env=env, capture_output=True, text=True)
        assert (r.returncode == 0) is ok, r.stdout + r.stderr
        return r.stderr
    subprocess.run(["git", "init", "-q", "--bare", str(tmp_path / "remote.git")], env=env, check=True)
    run("init", "-q", "-b", "main")
    shutil.copytree(HOOKS, work / ".githooks", ignore=shutil.ignore_patterns("__pycache__"))
    for k, v in (("user.name", "t"), ("user.email", "t@example.com"), ("core.hooksPath", ".githooks")):
        run("config", k, v)
    run("remote", "add", "origin", str(tmp_path / "remote.git"))
    (work / ".env").write_text("API_KEY=not-a-real-secret-1\n")
    (work / ".private-words").write_text("# comment\nSecret Title\n")
    (work / "ok.txt").write_text("fine\n")
    run("add", "ok.txt"); run("commit", "-qm", "ok"); run("push", "-q", "origin", "main")
    return work, run


@pytest.mark.parametrize("name, text", [("a.txt", "x = 'not-a-real-secret-1'"), ("a.txt", "I like SECRET title"), (".env", "A=1"), (".env.local", "A=1"),
                                        ("data/x.txt", "x"), ("my.db", "x"), ("a.txt", "gh" + "p_" + "a" * 36)])
def test_private_things_are_stopped_at_commit_and_push(repo, name, text):
    work, run = repo
    (work / name).parent.mkdir(exist_ok=True)
    (work / name).write_text(text)
    run("add", "-f", name)
    err = run("commit", "-qm", "oops", ok=False)
    assert "STOPPED" in err and "not-a-real-secret-1" not in err
    run("commit", "-qnm", "oops")          # the commit check skipped...
    run("rm", "-q", "--cached", name); run("commit", "-qnm", "removed again")
    assert "STOPPED" in run("push", "-q", "origin", "main", ok=False)  # ...the push still looks at every commit


def test_template_and_ordinary_changes_pass(repo):
    work, run = repo
    (work / ".env.example").write_text("API_KEY=\n")
    run("add", ".env.example"); run("commit", "-qm", "template"); run("push", "-q", "origin", "main")
