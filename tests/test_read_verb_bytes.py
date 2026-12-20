"""Byte budget: a read verb must not cost more bytes than its raw command.

Intent: an agent that routes `git show` or `gh run list` through jetsam must
never pay more tokens for the same answer (a dearer verb is a product defect).
Each test compares the CLI output of a verb with the raw command's output on a
fixed fixture. Dates and identities are pinned, so the sizes are stable.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from jetsam.cli.main import cli
from jetsam.platforms.github import GitHubPlatform

_ENV = {
    "GIT_AUTHOR_NAME": "Test Author", "GIT_AUTHOR_EMAIL": "author@example.com",
    "GIT_COMMITTER_NAME": "Test Author", "GIT_COMMITTER_EMAIL": "author@example.com",
    "GIT_AUTHOR_DATE": "2026-01-02T03:04:05+00:00",
    "GIT_COMMITTER_DATE": "2026-01-02T03:04:05+00:00",
}


def _git(repo: Path, *args: str) -> str:
    import os

    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args], cwd=repo, check=True,
        capture_output=True, text=True, env={**os.environ, **_ENV},
    ).stdout


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-b", "main")
    lines = "".join(f"line {i} of the fixture file, with some words\n" for i in range(60))
    (r / "doc.txt").write_text(lines)
    (r / "b.txt").write_text("two\nthree\n")
    _git(r, "add", ".")
    _git(r, "commit", "-m", "add fixture files", "-m", "Body paragraph of the first commit.")
    (r / "doc.txt").write_text(lines.replace("line 7 ", "LINE 7 ").replace("line 40 ", "L40 "))
    (r / "c.txt").write_text("new file\n")
    _git(r, "add", ".")
    _git(r, "commit", "-m", "edit doc and add c", "-m", "Second body.")
    _git(r, "remote", "add", "origin", "git@github.com:own/proj.git")
    monkeypatch.chdir(r)
    return r


def _cli(*args: str) -> str:
    out = CliRunner().invoke(cli, list(args))
    assert out.exit_code == 0, out.output
    return out.output


def test_show_stat_not_dearer_than_git_show_stat(repo):
    raw = _git(repo, "show", "--stat", "HEAD")
    assert len(_cli("show", "HEAD").encode()) <= len(raw.encode())


def test_show_patch_not_dearer_than_git_show(repo):
    raw = _git(repo, "show", "HEAD")
    assert len(_cli("show", "HEAD", "--patch").encode()) <= len(raw.encode())


def test_file_at_rev_not_dearer_than_git_show_rev_path(repo):
    raw = _git(repo, "show", "HEAD~1:doc.txt")
    assert len(_cli("show", "HEAD~1", "--path", "doc.txt").encode()) <= len(raw.encode())


@pytest.fixture
def fake_gh(monkeypatch):
    replies: dict[str, str] = {}

    def _run_gh(self, args, timeout=None):
        for key, reply in replies.items():
            if key in " ".join(args):
                return True, reply, ""
        return False, "", "no fake reply"

    monkeypatch.setattr(GitHubPlatform, "_run_gh", _run_gh)
    return replies


def test_api_get_not_dearer_than_gh_api(repo, fake_gh):
    raw = json.dumps(
        {"title": "Caf\u00e9 \u2014 issue", "body": "text\nmore \u201cquoted\u201d",
         "labels": [{"name": "bug", "color": "d73a4a"}], "user": {"login": "someone"}},
        separators=(",", ":"), ensure_ascii=False,
    )
    fake_gh["repos/own/proj/issues/1"] = raw
    out = _cli("api-get", "repos/own/proj/issues/1")
    assert len(out.encode()) <= len((raw + "\n").encode())


def test_runs_not_dearer_than_gh_run_list(repo, fake_gh):
    rows = [{
        "databaseId": 50677917311 + i, "name": "ci", "status": "completed",
        "conclusion": "success" if i % 3 else "failure", "headBranch": "feat/read-verbs",
        "headSha": "11f759c0123456789abcdef0123456789abcdef0",
        "createdAt": "2026-12-20T20:45:24Z",
    } for i in range(20)]
    fake_gh["run list"] = json.dumps(rows)
    # What `gh run list` prints when piped: status, conclusion, title, workflow,
    # branch, event, id, elapsed, created.
    raw = "".join(
        f"{r['status']}\t{r['conclusion']}\tAdd read verbs and refuse option-shaped refs\t"
        f"ci\t{r['headBranch']}\tpull_request\t{r['databaseId']}\t28s\t{r['createdAt']}\n"
        for r in rows
    )
    assert len(_cli("runs").encode()) <= len(raw.encode())
