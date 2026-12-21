"""Read verbs (jetsam#33) and the git option-injection fix (jetsam#32 path filter).

Intent: an agent must get a git/gh read answer from a typed verb, with output
capped, and a ref or path that begins with `-` must never reach git as an option.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from jetsam.cli.main import cli
from jetsam.config import runtime as rt
from jetsam.config.runtime import JetsamRuntimeConfig
from jetsam.platforms.github import GitHubPlatform

GIT = ["git", "-c", "commit.gpgsign=false", "-c", "user.email=t@t", "-c", "user.name=t"]


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch):
    rt._runtime = JetsamRuntimeConfig()
    rt._seed = JetsamRuntimeConfig()
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    yield
    rt._runtime = JetsamRuntimeConfig()
    rt._seed = JetsamRuntimeConfig()


@pytest.fixture
def tool():
    from mcp.server.fastmcp import FastMCP

    from jetsam.mcp.tools import register_tools

    server = FastMCP("test")
    register_tools(server)
    return lambda name: server._tool_manager._tools[name].fn


def _run(repo: Path, *args: str) -> str:
    return subprocess.run(
        [*GIT, *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _run(r, "init", "-b", "main")
    (r / "a.txt").write_text("one\n")
    _run(r, "add", "a.txt")
    _run(r, "commit", "-m", "add a", "-m", "body of add a")
    (r / "b.txt").write_text("two\nthree\n")
    (r / "a.txt").write_text("one\nmore\n")
    _run(r, "add", ".")
    _run(r, "commit", "-m", "add b and edit a")
    _run(r, "remote", "add", "origin", "git@github.com:own/proj.git")
    return r


# ── log (extended) ───────────────────────────────────────────────────


class TestLog:
    def test_path_filter(self, tool, repo):
        entries = tool("log")(cwd=str(repo), paths=["b.txt"])
        assert [e["message"] for e in entries] == ["add b and edit a"]

    def test_rev_range(self, tool, repo):
        entries = tool("log")(cwd=str(repo), rev="HEAD~1..HEAD")
        assert [e["message"] for e in entries] == ["add b and edit a"]

    def test_grep_and_author(self, tool, repo):
        assert len(tool("log")(cwd=str(repo), grep="add a")) == 1
        assert tool("log")(cwd=str(repo), author="nobody") == []

    def test_body_and_stat(self, tool, repo):
        entries = tool("log")(cwd=str(repo), body=True, stat=True)
        first = next(e for e in entries if e["message"] == "add a")
        assert first["body"] == "body of add a"
        assert first["files"] == [{"path": "a.txt", "added": 1, "deleted": 0}]

    def test_default_shape_unchanged(self, tool, repo):
        entries = tool("log")(cwd=str(repo))
        assert set(entries[0]) == {"sha", "short_sha", "author", "date", "message"}

    def test_cap_drops_whole_entries_and_says_so(self, tool, repo):
        entries = tool("log")(cwd=str(repo), max_bytes=200)
        assert entries[-1]["truncated"] is True
        assert entries[-1]["total"] == 2

    def test_cli_path_filter(self, repo, monkeypatch):
        monkeypatch.chdir(repo)
        out = CliRunner().invoke(cli, ["--json", "log", "--path", "b.txt"])
        assert out.exit_code == 0, out.output
        assert [e["message"] for e in json.loads(out.output)] == ["add b and edit a"]


# ── show ─────────────────────────────────────────────────────────────


class TestShow:
    def test_commit_metadata_and_stat(self, tool, repo):
        r = tool("show")(cwd=str(repo), rev="HEAD")
        assert Path(r["repo_root"]).resolve() == repo.resolve()
        assert r["subject"] == "add b and edit a"
        assert {f["path"] for f in r["files"]} == {"a.txt", "b.txt"}
        assert "patch" not in r

    def test_patch(self, tool, repo):
        r = tool("show")(cwd=str(repo), rev="HEAD", patch=True)
        assert "+three" in r["patch"]

    def test_file_at_rev(self, tool, repo):
        r = tool("show")(cwd=str(repo), rev="HEAD~1", path="a.txt")
        assert r["content"] == "one\n"

    def test_cap_cuts_text(self, tool, repo):
        r = tool("show")(cwd=str(repo), rev="HEAD", patch=True, max_bytes=20)
        assert r["truncated"] is True
        assert len(r["patch"].encode()) <= 20
        assert r["total_bytes"] > 20

    def test_bad_rev_is_an_error(self, tool, repo):
        assert tool("show")(cwd=str(repo), rev="nope")["error"] == "git_error"

    def test_cli(self, repo, monkeypatch):
        monkeypatch.chdir(repo)
        out = CliRunner().invoke(cli, ["--json", "show", "HEAD"])
        assert out.exit_code == 0, out.output
        assert json.loads(out.output)["subject"] == "add b and edit a"


# ── gh verbs ─────────────────────────────────────────────────────────


@pytest.fixture
def fake_gh(monkeypatch):
    calls: list[list[str]] = []
    replies: dict[str, Any] = {}

    def _run_gh(self, args, timeout=None):
        calls.append(args)
        for key, reply in replies.items():
            if key in " ".join(args):
                return True, reply, ""
        return False, "", "no fake reply"

    monkeypatch.setattr(GitHubPlatform, "_run_gh", _run_gh)
    return calls, replies


class TestRuns:
    def test_runs_filters_and_limit(self, tool, repo, fake_gh):
        calls, replies = fake_gh
        replies["run list"] = json.dumps([{"databaseId": 1, "status": "completed"}])
        r = tool("runs")(cwd=str(repo), branch="main", workflow="ci.yml", status="failure")
        assert r["runs"] == [{"databaseId": 1, "status": "completed"}]
        argv = calls[0]
        assert argv[:2] == ["run", "list"]
        assert argv[argv.index("--limit") + 1] == "20"
        assert argv[argv.index("--branch") + 1] == "main"

    def test_runs_cap_drops_whole_entries(self, tool, repo, fake_gh):
        _, replies = fake_gh
        replies["run list"] = json.dumps([{"databaseId": i, "name": "x" * 50} for i in range(10)])
        r = tool("runs")(cwd=str(repo), max_bytes=200)
        assert r["truncated"] is True and r["total"] == 10 and len(r["runs"]) < 10

    def test_gitlab_is_unsupported(self, tool, repo):
        _run(repo, "remote", "set-url", "origin", "git@gitlab.com:o/p.git")
        assert tool("runs")(cwd=str(repo))["error"] == "unsupported_platform"


class TestRunView:
    def test_jobs_listed(self, tool, repo, fake_gh):
        _, replies = fake_gh
        replies["run view 7 --json"] = json.dumps({
            "databaseId": 7, "conclusion": "failure", "headSha": "abc",
            "jobs": [{"name": "t", "conclusion": "failure",
                      "steps": [{"name": "pytest", "conclusion": "failure"}]}],
        })
        r = tool("run_view")(cwd=str(repo), run_id=7)
        assert r["jobs"][0]["steps"][0]["name"] == "pytest"

    def test_log_failed_is_capped(self, tool, repo, fake_gh):
        _, replies = fake_gh
        replies["run view 7 --json"] = json.dumps({"databaseId": 7, "jobs": []})
        replies["--log-failed"] = "x" * 500
        r = tool("run_view")(cwd=str(repo), run_id=7, log_failed=True, max_bytes=100)
        assert r["truncated"] is True and len(r["log_failed"]) == 100
        assert r["total_bytes"] == 500


class TestApiGet:
    def test_jq_output_is_returned_as_text(self, tool, repo, fake_gh):
        calls, replies = fake_gh
        replies["repos/own/proj"] = json.dumps({"full_name": "own/proj"})
        r = tool("api_get")(cwd=str(repo), endpoint="repos/own/proj", jq=".full_name")
        assert r["data"] == "own/proj\n"  # jq runs here, on the mocked response
        assert "--method" not in calls[0] and "-X" not in calls[0]

    @pytest.mark.parametrize("endpoint", ["-X", "--method=POST", "-f", "--input"])
    def test_option_shaped_endpoint_is_refused(self, tool, repo, fake_gh, endpoint):
        calls, _ = fake_gh
        r = tool("api_get")(cwd=str(repo), endpoint=endpoint)
        assert r["error"] == "bad_argument"
        assert calls == []

    def test_large_object_is_cut(self, tool, repo, fake_gh):
        _, replies = fake_gh
        replies["repos/own/proj"] = json.dumps({"k": "v" * 400})
        r = tool("api_get")(cwd=str(repo), endpoint="repos/own/proj", max_bytes=50)
        assert r["truncated"] is True and r["total_bytes"] > 50


# ── root resolution and injection ────────────────────────────────────


@pytest.mark.parametrize("name,kwargs", [
    ("show", {}), ("runs", {}), ("run_view", {"run_id": 1}),
    ("api_get", {"endpoint": "repos/x/y"}),
])
def test_new_verbs_refuse_without_a_root(tool, name, kwargs):
    assert tool(name)(**kwargs)["error"] == "no_root"


class TestInjection:
    """A value that begins with `-` is a git option unless the verb refuses it."""

    def test_log_branch_cannot_write_a_file(self, tool, repo, tmp_path):
        target = tmp_path / "pwned"
        r = tool("log")(cwd=str(repo), branch=f"--output={target}")
        assert not target.exists()
        assert r["error"] == "bad_argument"

    @pytest.mark.parametrize("field", ["rev", "author", "grep", "since"])
    def test_log_ref_fields(self, tool, repo, tmp_path, field):
        target = tmp_path / "pwned"
        r = tool("log")(cwd=str(repo), **{field: f"--output={target}"})
        assert not target.exists()
        # author/grep/since are bound to their flag with "=", so they stay data.
        assert field in {"author", "grep", "since"} or r["error"] == "bad_argument"

    def test_log_path_after_double_dash(self, tool, repo, tmp_path):
        target = tmp_path / "pwned"
        tool("log")(cwd=str(repo), paths=[f"--output={target}"])
        assert not target.exists()

    @pytest.mark.parametrize("stat", [True, False])
    def test_diff_target(self, tool, repo, tmp_path, stat):
        target = tmp_path / "pwned"
        r = tool("diff")(cwd=str(repo), target=f"--output={target}", stat=stat)
        assert not target.exists()
        assert r["error"] == "bad_argument"

    def test_show_rev_and_path(self, tool, repo, tmp_path):
        target = tmp_path / "pwned"
        assert tool("show")(cwd=str(repo), rev=f"--output={target}")["error"] == "bad_argument"
        r = tool("show")(cwd=str(repo), rev="HEAD", path=f"--output={target}")
        assert not target.exists() and "error" in r

    def test_cli_log_branch(self, repo, tmp_path, monkeypatch):
        monkeypatch.chdir(repo)
        target = tmp_path / "pwned"
        out = CliRunner().invoke(cli, ["log", "--branch", f"--output={target}"])
        assert not target.exists()
        assert out.exit_code != 0

    def test_cli_diff_target(self, repo, tmp_path, monkeypatch):
        monkeypatch.chdir(repo)
        target = tmp_path / "pwned"
        out = CliRunner().invoke(cli, ["diff", "--target", f"--output={target}"])
        assert not target.exists()
        assert out.exit_code != 0


class TestTimeout:
    def test_run_git_sync_timeout(self, repo):
        from jetsam.git.wrapper import run_git_sync

        res = run_git_sync(["hash-object", "--stdin"], cwd=str(repo), timeout=0.01)
        # stdin is inherited and may be closed in CI; either way a hang must not be possible
        assert res.returncode in (0, 124, 128)
