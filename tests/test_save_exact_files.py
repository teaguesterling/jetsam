"""save and ship commit exactly the named files, and fail loudly."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from jetsam.cli.main import cli
from jetsam.core.executor import execute_plan
from jetsam.core.planner import plan_save, plan_ship
from jetsam.core.state import build_state


@pytest.fixture
def repo(tmp_git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repo with tracked a.txt and b.txt, as the process cwd."""
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    (tmp_git_repo / "a.txt").write_text("a\n")
    (tmp_git_repo / "b.txt").write_text("b\n")
    _git(tmp_git_repo, "add", "a.txt", "b.txt")
    _git(tmp_git_repo, "commit", "-m", "files")
    monkeypatch.chdir(tmp_git_repo)
    return tmp_git_repo


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout


def _head_changes(repo: Path) -> set[str]:
    out = _git(repo, "show", "--name-status", "--no-renames", "--format=", "HEAD")
    return set(out.splitlines())


def _status(repo: Path) -> str:
    return _git(repo, "status", "--porcelain", "--untracked-files=no")


def _stage_b_and_edit_a(repo: Path) -> None:
    (repo / "b.txt").write_text("b2\n")
    _git(repo, "add", "b.txt")
    (repo / "a.txt").write_text("a2\n")


def _mcp(name: str):
    from mcp.server.fastmcp import FastMCP

    from jetsam.mcp import tools

    server = FastMCP("test")
    tools.register_tools(server)
    return server._tool_manager._tools[name].fn


# --- A: named files only ---


@pytest.mark.parametrize("planner", [plan_save, plan_ship])
@pytest.mark.parametrize("named", [{"files": ["a.txt"]}, {"include": "a.*"}])
def test_named_files_leave_other_staged_files_staged(repo: Path, planner, named) -> None:
    _stage_b_and_edit_a(repo)
    kwargs = {"open_pr": False} if planner is plan_ship else {}
    plan = planner(build_state(), plan_id="p_deadbeef", message="m", **named, **kwargs)

    commit = next(s for s in plan.steps if s.action == "commit")
    assert commit.params["files"] == ["a.txt"]


def test_cli_save_named_file_commits_only_that_file(repo: Path) -> None:
    _stage_b_and_edit_a(repo)
    result = CliRunner().invoke(cli, ["save", "-m", "m", "--execute", "a.txt"])

    assert result.exit_code == 0, result.output
    assert _head_changes(repo) == {"M\ta.txt"}
    assert _status(repo) == "M  b.txt\n"


def test_include_matching_a_staged_file_commits_it(repo: Path) -> None:
    _stage_b_and_edit_a(repo)
    plan = plan_save(build_state(), plan_id="p_deadbeef", message="m", include="b.*")

    assert execute_plan(plan).status == "ok"
    assert _head_changes(repo) == {"M\tb.txt"}


def test_emptied_commit_list_does_not_commit_the_index(repo: Path) -> None:
    """modify_plan(exclude=...) can remove every named file."""
    from jetsam.core.plans import update_plan

    _stage_b_and_edit_a(repo)
    plan = plan_save(build_state(), plan_id="p_deadbeef", message="m", files=["a.txt"])
    update_plan(plan, exclude="a.*")
    head = _git(repo, "rev-parse", "HEAD")

    assert execute_plan(plan).status != "ok"
    assert _git(repo, "rev-parse", "HEAD") == head


# --- B: nothing matches the named files ---


@pytest.mark.parametrize("planner", [plan_save, plan_ship])
def test_include_matching_nothing_is_a_plan_error(repo: Path, planner) -> None:
    _stage_b_and_edit_a(repo)
    plan = planner(build_state(), plan_id="p_deadbeef", message="m", include="nope.txt")

    assert plan.steps == []
    assert "nope.txt" in plan.error


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_cli_ship_include_matching_nothing_fails(repo: Path, flags) -> None:
    result = CliRunner().invoke(
        cli, [*flags, "ship", "--include", "nope.txt", "--no-pr", "--execute"]
    )

    assert result.exit_code == 1
    assert "nope.txt" in result.output


@pytest.mark.parametrize("tool", ["save", "ship"])
def test_mcp_include_matching_nothing_is_an_error(repo: Path, tool) -> None:
    result = _mcp(tool)(include="nope.txt", cwd=str(repo))

    assert result["error"] == "commit_refused"
    assert "nope.txt" in result["message"]


# --- C: warnings reach --execute ---


@pytest.mark.parametrize(
    ("args", "warning"),
    [
        (["save", "-m", "m", "--execute"], "No files to stage or commit"),
        (["ship", "--no-pr", "--force", "--execute"], "Force push enabled"),
        (["sync", "--force", "--execute"], "Force push enabled"),
    ],
)
@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_cli_execute_prints_plan_warnings(repo: Path, args, warning, flags) -> None:
    result = CliRunner().invoke(cli, [*flags, *args])

    assert warning in result.output


# --- D: renames are committed whole (issue #38) ---


RENAMED = {"D\ta.txt", "A\tc.txt"}


@pytest.mark.parametrize(
    "named",
    [{}, {"files": ["c.txt"]}, {"files": ["a.txt"]}, {"files": ["a.txt", "c.txt"]},
     {"include": "c.*"}],
)
@pytest.mark.parametrize("planner", [plan_save, plan_ship])
def test_rename_is_committed_whole(repo: Path, planner, named) -> None:
    _git(repo, "mv", "a.txt", "c.txt")
    kwargs = {"open_pr": False} if planner is plan_ship else {}
    plan = planner(build_state(), plan_id="p_deadbeef", message="m", **named, **kwargs)
    plan.steps = [s for s in plan.steps if s.action != "push"]  # no remote here

    result = execute_plan(plan)

    assert result.status == "ok", result.to_dict()
    assert _head_changes(repo) == RENAMED
    assert _status(repo) == ""


def test_cli_save_new_name_from_a_subdirectory(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / "sub").mkdir()
    _git(repo, "mv", "a.txt", "sub/c.txt")
    monkeypatch.chdir(repo / "sub")

    result = CliRunner().invoke(cli, ["save", "-m", "m", "--execute", "c.txt"])

    assert result.exit_code == 0, result.output
    assert _head_changes(repo) == {"D\ta.txt", "A\tsub/c.txt"}
    assert _status(repo) == ""


def test_rename_with_a_new_file_at_the_old_name_is_refused(repo: Path) -> None:
    """Committing the old path would also commit the unnamed new file."""
    _git(repo, "mv", "a.txt", "c.txt")
    (repo / "a.txt").write_text("another file\n")
    head = _git(repo, "rev-parse", "HEAD")

    result = CliRunner().invoke(cli, ["save", "-m", "m", "--execute", "c.txt"])

    assert result.exit_code == 1
    assert "a.txt" in result.output
    assert _git(repo, "rev-parse", "HEAD") == head


def test_renamed_directory_named_by_its_old_name(repo: Path) -> None:
    (repo / "old").mkdir()
    _git(repo, "mv", "a.txt", "old/a.txt")
    _git(repo, "commit", "-m", "move")
    _git(repo, "mv", "old", "new")
    plan = plan_save(build_state(), plan_id="p_deadbeef", message="m", files=["old"])

    assert execute_plan(plan).status == "ok"
    assert _head_changes(repo) == {"D\told/a.txt", "A\tnew/a.txt"}
    assert _status(repo) == ""
