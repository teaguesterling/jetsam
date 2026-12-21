"""A repeated --include adds each pattern; it must not drop files."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from jetsam.cli.main import cli
from jetsam.core.executor import execute_plan
from jetsam.mcp import tools

BOTH = ["--include", "a.txt", "--include", "b.txt"]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def repo(tmp_git_repo: Path, tmp_path_factory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Changed a.txt and b.txt, pushed to a local bare remote, as the cwd."""
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    for name in ("a.txt", "b.txt"):
        (tmp_git_repo / name).write_text("1\n")
    _git(tmp_git_repo, "add", "a.txt", "b.txt")
    _git(tmp_git_repo, "commit", "-m", "files")
    remote = tmp_path_factory.mktemp("remote")
    _git(remote, "init", "--bare")
    _git(tmp_git_repo, "remote", "add", "origin", str(remote))
    _git(tmp_git_repo, "push", "-u", "origin", "HEAD")
    for name in ("a.txt", "b.txt"):
        (tmp_git_repo / name).write_text("2\n")
    monkeypatch.chdir(tmp_git_repo)
    return tmp_git_repo


def _committed(repo: Path, ref: str = "HEAD") -> list[str]:
    return sorted(_git(repo, "show", "--name-only", "--format=", ref).split())


def _mcp(name: str):
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("test")
    tools.register_tools(server)
    return server._tool_manager._tools[name]


def test_cli_ship_commits_and_pushes_every_include(repo: Path) -> None:
    result = CliRunner().invoke(cli, ["ship", "-m", "x", *BOTH, "--no-pr", "--execute"])

    assert result.exit_code == 0, result.output
    assert _committed(repo) == ["a.txt", "b.txt"]
    assert _git(repo, "rev-parse", "@{upstream}") == _git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize("verb", [["save"], ["ship", "--no-pr"]])
def test_cli_dry_run_lists_what_execute_commits(repo: Path, verb) -> None:
    dry = CliRunner().invoke(cli, ["--json", *verb, "-m", "x", *BOTH, "--dry-run"])
    steps = json.loads(dry.output)["steps"]
    planned = next(s for s in steps if s["action"] == "commit")

    result = CliRunner().invoke(cli, [*verb, "-m", "x", *BOTH, "--execute"])

    assert result.exit_code == 0, result.output
    assert sorted(planned["files"]) == _committed(repo) == ["a.txt", "b.txt"]


@pytest.mark.parametrize("verb", [["save"], ["ship", "--no-pr"]])
def test_cli_one_include_that_matches_nothing_refuses_all(repo: Path, verb) -> None:
    head = _git(repo, "rev-parse", "HEAD")
    result = CliRunner().invoke(
        cli, [*verb, "-m", "x", "--include", "c.txt", "--include", "a.txt", "--execute"]
    )

    assert result.exit_code == 1, result.output
    assert "'c.txt'" in result.output
    assert _git(repo, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("name", ["save", "ship"])
def test_mcp_include_takes_a_list(repo: Path, name: str) -> None:
    kwargs = {"pr": False} if name == "ship" else {}
    tool = _mcp(name)
    # Through the tool's own argument validation, as a client call goes.
    args = tool.fn_metadata.arg_model.model_validate(
        {"message": "x", "include": ["a.txt", "b.txt"], "cwd": str(repo), **kwargs}
    ).model_dump_one_level()
    result = tool.fn(**args)

    assert execute_plan(tools._get_store().load(result["plan_id"])).status == "ok"
    assert _committed(repo) == ["a.txt", "b.txt"]


def _refused_cli(repo: Path, verb: list[str], *patterns: str) -> None:
    head = _git(repo, "rev-parse", "HEAD")
    args = [a for p in patterns for a in ("--include", p)]

    result = CliRunner().invoke(cli, [*verb, "-m", "x", *args, "--execute"])

    assert result.exit_code == 1, result.output
    assert "empty" in result.output.lower()
    assert _git(repo, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("patterns", [[""], ["", "a.txt"]])
@pytest.mark.parametrize("verb", [["save"], ["ship", "--no-pr"]])
def test_cli_empty_include_is_refused(repo: Path, verb, patterns) -> None:
    _refused_cli(repo, verb, *patterns)


@pytest.mark.parametrize("include", [[], "[]", "", [""], ["", "a.txt"]])
@pytest.mark.parametrize("name", ["save", "ship"])
def test_mcp_empty_include_is_refused(repo: Path, name: str, include) -> None:
    """An empty filter names no file; it must not mean every modified file."""
    head = _git(repo, "rev-parse", "HEAD")
    kwargs = {"pr": False} if name == "ship" else {}
    tool = _mcp(name)
    # As a client call goes: a JSON string is parsed before it is validated.
    meta = tool.fn_metadata
    parsed = meta.pre_parse_json(
        {"message": "x", "include": include, "cwd": str(repo), **kwargs}
    )
    result = tool.fn(**meta.arg_model.model_validate(parsed).model_dump_one_level())

    assert result.get("error") == "commit_refused", result
    assert "empty" in result["message"].lower()
    assert _git(repo, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("verb", [["save"], ["ship", "--no-pr"]])
def test_cli_without_include_still_commits_modified_files(repo: Path, verb) -> None:
    result = CliRunner().invoke(cli, [*verb, "-m", "x", "--execute"])

    assert result.exit_code == 0, result.output
    assert _committed(repo) == ["a.txt", "b.txt"]
