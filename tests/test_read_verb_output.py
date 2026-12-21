"""What a read verb returns: exact values, no crash, bounded time and useful bytes."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from jetsam.cli.main import cli
from jetsam.core import reads
from jetsam.platforms.github import GitHubPlatform

GIT = ["git", "-c", "commit.gpgsign=false", "-c", "user.email=t@t", "-c", "user.name=t"]

needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")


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
def server():
    from mcp.server.fastmcp import FastMCP

    from jetsam.mcp.tools import register_tools

    s = FastMCP("test")
    register_tools(s)
    return s


@pytest.fixture
def tool(server):
    return lambda name: server._tool_manager._tools[name].fn


@pytest.fixture
def fake_gh(monkeypatch: pytest.MonkeyPatch):
    replies: dict[str, str] = {}

    def _run_gh(self, args, timeout=None):
        for key, reply in replies.items():
            if key in " ".join(args):
                return True, reply, ""
        return False, "", "no fake reply"

    monkeypatch.setattr(GitHubPlatform, "_run_gh", _run_gh)
    return replies


def _cli(*args: str) -> str:
    out = CliRunner().invoke(cli, list(args))
    assert out.exit_code == 0, (out.output, out.exception)
    return out.output


# A jq result is the text that jq prints: a version or a short SHA stays a string.


@needs_jq
@pytest.mark.parametrize("value", ["1.10", "true", "1234e56", "123e456"])
def test_jq_value_is_unchanged(tool, repo, fake_gh, value):
    fake_gh["api "] = json.dumps({"tag_name": value})
    r = tool("api_get")(cwd=str(repo), endpoint="rate_limit", jq=".tag_name")
    assert r["data"] == f"{value}\n"
    assert _cli("api-get", "rate_limit", "--jq", ".tag_name") == f"{value}\n"


# Bytes that are not UTF-8 do not crash a read.


@pytest.fixture
def odd_bytes(repo: Path) -> Path:
    (repo / "latin.txt").write_bytes("caf\u00e9\n".encode("latin-1"))
    (repo / "bin.dat").write_bytes(bytes(range(1, 256)))
    _run(repo, "add", ".")
    _run(repo, "commit", "-m", "add odd bytes")
    return repo


@pytest.mark.parametrize("name", ["latin.txt", "bin.dat"])
def test_show_file_that_is_not_utf8(tool, odd_bytes, name):
    r = tool("show")(cwd=str(odd_bytes), rev=f"HEAD:{name}")
    assert "\ufffd" in r["content"]
    assert "\ufffd" in _cli("show", f"HEAD:{name}")


def test_show_patch_and_diff_that_are_not_utf8(tool, odd_bytes):
    assert "caf\ufffd" in tool("show")(cwd=str(odd_bytes), patch=True)["patch"]
    (odd_bytes / "latin.txt").write_bytes("th\u00e9\n".encode("latin-1"))
    assert "th\ufffd" in tool("diff")(cwd=str(odd_bytes), stat=False)["diff"]
    assert "th\ufffd" in _cli("diff")


# The list cap takes linear time and keeps the same entries.


def test_cap_of_a_long_list_is_fast():
    items = [{"body": "x" * 290} for _ in range(4000)]
    start = time.monotonic()
    kept, cut = reads.cap_list(items, reads.DEFAULT_MAX_BYTES)
    assert time.monotonic() - start < 1
    assert cut and reads._size(kept) <= reads.DEFAULT_MAX_BYTES
    assert reads._size(items[: len(kept) + 1]) > reads.DEFAULT_MAX_BYTES


@pytest.mark.parametrize("max_bytes", range(0, 60))
def test_cap_keeps_the_longest_prefix_that_fits(max_bytes):
    items: list[Any] = [1, "\u00e9\u00e9", {"k": "v"}, [], "x" * 20]
    kept, cut = reads.cap_list(items, max_bytes)
    n = max((i for i in range(len(items) + 1) if reads._size(items[:i]) <= max_bytes), default=0)
    assert (kept, cut) == (items[:n], n < len(items))


# One entry over the cap gives a cut prefix of it, not an empty list.


def test_api_get_one_huge_item(tool, repo, fake_gh):
    fake_gh["api "] = json.dumps([{"body": "y" * 500}])
    r = tool("api_get")(cwd=str(repo), endpoint="rate_limit", max_bytes=100)
    assert r["truncated"] is True and "yyy" in r["text"] and len(r["text"]) <= 100


def test_log_one_huge_commit(tool, repo):
    _run(repo, "commit", "--allow-empty", "-m", "big", "-m", "z" * 500)
    r = tool("log")(cwd=str(repo), n=1, body=True, max_bytes=300)
    assert r[0]["truncated"] is True and "big" in r[0]["text"] and len(r[0]["text"]) <= 300
    assert r[-1]["returned"] == 1
    assert "big" in _cli("log", "-n", "1", "--max-bytes", "150")


def test_runs_one_huge_run(tool, repo, fake_gh):
    fake_gh["run list"] = json.dumps([{"databaseId": 5, "name": "n" * 500}])
    r = tool("runs")(cwd=str(repo), max_bytes=100)
    assert "databaseId" in r["runs"][0]["text"] and r["truncated"] is True
    assert "databaseId" in _cli("runs", "--max-bytes", "100")


def test_run_view_one_huge_job(tool, repo, fake_gh):
    fake_gh["--json"] = json.dumps({"databaseId": 7, "jobs": [
        {"name": "j" * 500, "conclusion": "failure", "steps": []}]})
    r = tool("run_view")(cwd=str(repo), run_id=7, max_bytes=100)
    assert "jjj" in r["jobs"][0]["text"] and r["truncated"] is True


# A long failed log keeps its end, where the error is.


def test_log_failed_keeps_the_end(tool, repo, fake_gh):
    fake_gh["--json"] = json.dumps({"databaseId": 7, "jobs": []})
    fake_gh["--log-failed"] = "start\n" + "x" * 500 + "\nERROR at the end\n"
    r = tool("run_view")(cwd=str(repo), run_id=7, log_failed=True, max_bytes=100)
    assert r["log_failed"].endswith("ERROR at the end\n") and "start\n" not in r["log_failed"]
    assert r["log_failed"].startswith("[start of log cut]\n")
    assert len(r["log_failed"].encode()) <= 100


def test_cli_log_failed_prints_only_the_log(repo, fake_gh):
    log = "job\tstep\tboom\n" * 5
    fake_gh["--json"] = json.dumps({"databaseId": 7, "jobs": [
        {"name": f"job {i}", "conclusion": "success", "steps": []} for i in range(5)]})
    fake_gh["--log-failed"] = log
    assert _cli("run-view", "7", "--log-failed") == log
    whole = json.loads(_cli("--json", "run-view", "7", "--log-failed"))
    assert whole["log_failed"] == log and len(whole["jobs"]) == 5


# MCP read results are one compact JSON text.


@pytest.mark.parametrize("name,args", [
    ("show", {}), ("log", {}), ("runs", {}), ("run_view", {"run_id": 7}),
    ("api_get", {"endpoint": "rate_limit"}),
])
def test_mcp_result_is_compact(server, repo, fake_gh, name, args):
    fake_gh["run list"] = json.dumps([{"databaseId": 1}, {"databaseId": 2}])
    fake_gh["--json"] = json.dumps({"databaseId": 7, "jobs": []})
    fake_gh["api "] = json.dumps({"a": [1, 2]})
    _run(repo, "commit", "--allow-empty", "-m", "second")
    result = asyncio.run(server.call_tool(name, {**args, "cwd": str(repo)}))
    content = result[0] if isinstance(result, tuple) else result  # (text, structured)
    assert len(content) == 1
    value = json.loads(content[0].text)
    assert content[0].text == json.dumps(value, separators=(",", ":"), ensure_ascii=False)


# jq module statements stay refused; the words inside a string are data.


@needs_jq
@pytest.mark.parametrize("jq", [
    '.title|test("fix import")',
    'select(.title=="please include me")',
    '"a \\" include b"',
])
def test_jq_words_in_a_string_are_allowed(tool, repo, fake_gh, jq):
    fake_gh["api "] = json.dumps({"title": "please include me"})
    r = tool("api_get")(cwd=str(repo), endpoint="rate_limit", jq=jq)
    assert "error" not in r, r


@pytest.mark.parametrize("jq", [
    'import "m" as m; m::f',
    ' include "m"; f',
    'module {"a":"b"}; include "m"; f',
    '# "\nimport "m" as m; "x"',
    '# c \\\n "\nimport "m" as m; "x"',
    '"\\(modulemeta)"',
])
def test_jq_module_statements_are_refused(tool, repo, fake_gh, jq):
    fake_gh["api "] = "{}"
    assert tool("api_get")(cwd=str(repo), endpoint="rate_limit", jq=jq)["error"] == "bad_argument"
