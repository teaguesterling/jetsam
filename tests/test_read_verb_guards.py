"""Guards on the read verbs: no token leaves GitHub's API, and output is bounded.

Intent: a read verb needs no plan, so its arguments must not be able to name
another host or read the environment, and its output must not flood a reader.
All token values here are fake and `gh` is always mocked.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from jetsam.cli.main import cli
from jetsam.platforms.github import GitHubPlatform

GIT = ["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false",
       "-c", "user.email=t@t", "-c", "user.name=t"]
FAKE = "fake-value-for-the-env-test"


def _run(repo: Path, *args: str) -> str:
    return subprocess.run(
        [*GIT, *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    r = tmp_path / "repo"
    r.mkdir()
    _run(r, "init", "-b", "main")
    (r / "a.txt").write_text("one\n")
    _run(r, "add", "a.txt")
    _run(r, "commit", "-m", "add a")
    _run(r, "remote", "add", "origin", "git@github.com:own/proj.git")
    monkeypatch.chdir(r)
    return r


@pytest.fixture
def big(repo: Path) -> Path:
    """A commit whose body and file list are both far over a small cap."""
    for i in range(60):
        (repo / f"file-with-a-long-name-{i:03}.txt").write_text("x\n")
    _run(repo, "add", ".")
    _run(repo, "commit", "-m", "big commit", "-m", "café body line\n" * 200)
    return repo


@pytest.fixture
def tool():
    from mcp.server.fastmcp import FastMCP

    from jetsam.mcp.tools import register_tools

    server = FastMCP("test")
    register_tools(server)
    return lambda name: server._tool_manager._tools[name].fn


@pytest.fixture
def fake_gh(monkeypatch: pytest.MonkeyPatch):
    calls: list[list[str]] = []
    replies: dict[str, str] = {}

    def _run_gh(self, args, timeout=None):
        calls.append(args)
        for key, reply in replies.items():
            if key in " ".join(args):
                return True, reply, ""
        return False, "", "no fake reply"

    monkeypatch.setattr(GitHubPlatform, "_run_gh", _run_gh)
    return calls, replies


def _cli(*args: str) -> Any:
    return CliRunner().invoke(cli, list(args))


def _bytes(value: Any) -> int:
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return len(value.encode())


# F1: the endpoint is a relative API path and nothing else.

REFUSED = {
    "url": "http://api.github.com/user",
    "other_url": "https://other.example.invalid/x",
    "scheme_inside": "repos/o/r?u=http://other.example.invalid",
    "scheme_one_slash": "https:/other.example.invalid/x",
    "scheme_no_slash": "mailto:a@example.invalid",
    "protocol_relative": "//other.example.invalid/x",
    "bare_host": "other.example.invalid/x",
    "host_port": "localhost:8000/x",
    "userinfo": "a@other.example.invalid/x",
    "leading_dash": "--hostname=other.example.invalid",
    "space": "repos/o/r x",
    "newline": "repos/o/r\nHost: x",
    "control": "repos/o/r\x00",
    "delete_char": "repos/o/r\x7f",
    "backslash": "\\\\other.example.invalid\\x",
    "empty": "",
}


@pytest.mark.parametrize("endpoint", REFUSED.values(), ids=REFUSED.keys())
def test_endpoint_outside_the_grammar_never_reaches_gh(tool, repo, fake_gh, endpoint):
    calls, _ = fake_gh
    r = tool("api_get")(cwd=str(repo), endpoint=endpoint)
    assert r["error"] == "bad_argument"
    assert calls == []


@pytest.mark.parametrize("endpoint", [
    "rate_limit",
    "/repos/own/proj",
    "repos/{owner}/{repo}/pulls/5/comments",
    "repos/own/proj/compare/main...me:feat/x",
    "repos/own/proj/contents/src/a.py?ref=v1.0.0",
    "search/issues?q=repo:own/proj+is:pr&per_page=5",
])
def test_relative_api_paths_are_accepted(tool, repo, fake_gh, endpoint):
    calls, replies = fake_gh
    replies["api "] = "{}"
    assert "error" not in tool("api_get")(cwd=str(repo), endpoint=endpoint)
    assert calls == [["api", endpoint]]


# F2: the jq filter runs without the environment and without module files.


@pytest.mark.parametrize("jq", ["env.GH_TOKEN", "$ENV", "env|keys", "$ENV.GH_TOKEN"])
def test_jq_cannot_read_the_environment(tool, repo, fake_gh, monkeypatch, jq):
    monkeypatch.setenv("GH_TOKEN", FAKE)
    calls, replies = fake_gh
    replies["api "] = "{}"
    r = tool("api_get")(cwd=str(repo), endpoint="rate_limit", jq=jq)
    assert "error" not in r, r
    out = json.dumps(r["data"])
    assert FAKE not in out and "GH_TOKEN" not in out and "PATH" not in out
    assert not any("jq" in a for a in calls[0])  # gh never sees the filter


@pytest.mark.parametrize("jq", [
    'import "data" as $d {search:"DIR"}; $d',
    'include "mod" {search:"DIR"}; f',
    'include"mod"; f',
])
def test_jq_cannot_load_files(tool, repo, fake_gh, tmp_path, jq):
    (tmp_path / "data.json").write_text(json.dumps(FAKE))
    (tmp_path / "mod.jq").write_text(f'def f: "{FAKE}";')
    _, replies = fake_gh
    replies["api "] = "{}"
    r = tool("api_get")(cwd=str(repo), endpoint="rate_limit",
                        jq=jq.replace("DIR", str(tmp_path)))
    assert r["error"] == "bad_argument"
    assert FAKE not in json.dumps(r)


def test_jq_filters_like_gh(tool, repo, fake_gh):
    _, replies = fake_gh
    replies["api "] = json.dumps([{"name": "a"}, {"name": "b"}])
    r = tool("api_get")(cwd=str(repo), endpoint="rate_limit", jq=".[].name")
    assert r["data"] == "a\nb\n"


def test_jq_syntax_error_is_reported(tool, repo, fake_gh):
    _, replies = fake_gh
    replies["api "] = "{}"
    r = tool("api_get")(cwd=str(repo), endpoint="rate_limit", jq=".[")
    assert r["error"] == "jq_error"


# F3: a cut log says so in plain words.


def test_cli_cut_log_prints_a_notice(big):
    out = _cli("log", "--max-bytes", "200")
    assert out.exit_code == 0, out.output
    assert "???" not in out.output
    assert "truncated: showing 1 of 2 commits" in out.output


# F4: the cap is in bytes and covers every part of every read verb.

CAP = 600
SLACK = 300  # header line and truncation notice


def test_log_over_cap(tool, big):
    entries = tool("log")(cwd=str(big), body=True, stat=True, max_bytes=CAP)
    assert entries[-1]["truncated"] is True
    assert _bytes(entries[:-1]) <= CAP


def test_log_cap_counts_utf8_bytes(tool, repo):
    _run(repo, "commit", "--allow-empty", "-m", "é" * 100)
    entries = tool("log")(cwd=str(repo), n=1, max_bytes=400)
    assert "truncated" not in entries[-1]  # about 350 bytes; 850 if escaped


def test_cli_json_log_over_cap(big):
    out = _cli("--json", "log", "--max-bytes", "250")
    assert out.exit_code == 0, out.output
    assert len(out.output.encode()) <= 250 + SLACK


def test_show_body_and_files_over_cap(tool, big):
    r = tool("show")(cwd=str(big), max_bytes=CAP)
    assert r["truncated"] is True and r["total_bytes"] > CAP
    parts = [r["subject"], r["author"], r.get("body", "")]
    assert sum(map(_bytes, parts)) + _bytes(r.get("files", [])) <= CAP + 2


def test_show_files_over_cap(tool, big):
    r = tool("show")(cwd=str(big), max_bytes=4000)
    assert r["truncated"] is True and 0 < len(r["files"]) < 60


def test_show_patch_shares_the_cap(tool, big):
    r = tool("show")(cwd=str(big), patch=True, max_bytes=CAP)
    parts = [r["subject"], r["author"], r.get("body", ""), r["patch"]]
    assert sum(map(_bytes, parts)) + _bytes(r.get("files", [])) <= CAP + 2


def test_cli_show_over_cap(big):
    out = _cli("show", "--patch", "--max-bytes", str(CAP))
    assert out.exit_code == 0, out.output
    assert len(out.output.encode()) <= CAP + SLACK
    assert "truncated" in out.output


def _run_reply(jobs: int) -> str:
    return json.dumps({"databaseId": 7, "conclusion": "failure", "jobs": [
        {"name": f"job {i}", "conclusion": "failure",
         "steps": [{"name": "pytest " + "x" * 40, "conclusion": "failure"}]}
        for i in range(jobs)]})


def test_run_view_jobs_over_cap(tool, repo, fake_gh):
    _, replies = fake_gh
    replies["--json"] = _run_reply(40)
    r = tool("run_view")(cwd=str(repo), run_id=7, max_bytes=CAP)
    assert r["truncated"] is True and r["total_bytes"] > CAP
    assert _bytes(r["jobs"]) <= CAP
    out = _cli("run-view", "7", "--max-bytes", str(CAP))
    assert len(out.output.encode()) <= CAP + SLACK and "truncated" in out.output


def test_run_view_jobs_and_log_share_the_cap(tool, repo, fake_gh):
    _, replies = fake_gh
    replies["--json"] = _run_reply(40)
    replies["--log-failed"] = "é" * 1000
    r = tool("run_view")(cwd=str(repo), run_id=7, log_failed=True, max_bytes=CAP)
    assert r["truncated"] is True and r["jobs"]
    assert _bytes(r["jobs"]) + _bytes(r["log_failed"]) <= CAP + 2


def test_runs_over_cap_cli(repo, fake_gh):
    _, replies = fake_gh
    replies["run list"] = json.dumps(
        [{"databaseId": i, "name": "é" * 40} for i in range(20)])
    out = _cli("runs", "--max-bytes", str(CAP))
    assert len(out.output.encode()) <= CAP + SLACK and "truncated" in out.output


def test_api_get_over_cap_cli(repo, fake_gh):
    _, replies = fake_gh
    replies["api "] = json.dumps({"k": "é" * 1000}, ensure_ascii=False)
    out = _cli("api-get", "rate_limit", "--max-bytes", str(CAP))
    assert len(out.output.encode()) <= CAP + SLACK and "truncated" in out.output


# F5: an annotated tag shows its commit.


def test_show_annotated_tag(tool, repo):
    _run(repo, "tag", "-a", "v1", "-m", "release note")
    r = tool("show")(cwd=str(repo), rev="v1")
    assert r["sha"] == _run(repo, "rev-parse", "HEAD").strip()
    assert r["subject"] == "add a"


# F6: the forms of `git show` that agents use.


def test_show_rev_colon_path(tool, repo):
    assert tool("show")(cwd=str(repo), rev="HEAD:a.txt")["content"] == "one\n"
    out = _cli("show", "HEAD:a.txt")
    assert out.output == "one\n", out.output


def test_cli_show_stat_flag(repo):
    out = _cli("show", "--stat", "HEAD")
    assert out.exit_code == 0 and "a.txt" in out.output, out.output


@pytest.mark.parametrize("args", [
    ["--oneline"], ["--name-only", "HEAD"], ["--format=%H"],
    ["HEAD", "--", "a.txt"], ["HEAD", "HEAD"],
])
def test_cli_refused_show_forms_name_the_supported_one(repo, args):
    out = _cli("show", *args)
    assert out.exit_code != 0
    assert "REV:path" in out.output and "jetsam log" in out.output


def test_show_range_names_the_supported_verb(tool, repo):
    r = tool("show")(cwd=str(repo), rev="HEAD..HEAD")
    assert "log" in r["suggested_action"]


# F7


@pytest.mark.parametrize("run_id", [0, -5])
def test_run_id_below_one_is_refused(tool, repo, fake_gh, run_id):
    calls, _ = fake_gh
    assert tool("run_view")(cwd=str(repo), run_id=run_id)["error"] == "bad_argument"
    assert calls == []
