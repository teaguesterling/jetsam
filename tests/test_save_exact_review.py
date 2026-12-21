"""Named files are literal, renames are never halved, and refusals say why."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from jetsam.cli.main import cli
from jetsam.core.executor import execute_plan
from jetsam.core.planner import plan_save, plan_ship
from jetsam.core.state import build_state
from tests.test_save_exact_files import RENAMED, _git, _head_changes, _mcp, _status, repo

__all__ = ["repo"]


def _commit_all(repo: Path, *names: str) -> None:
    for name in names:
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text(f"{name}\n")
    _git(repo, "--literal-pathspecs", "add", "--", *names)
    _git(repo, "commit", "-m", "more")


# --- modify_plan(exclude=...) and renames ---


@pytest.mark.parametrize("other_staged", [False, True])
@pytest.mark.parametrize("excluded", ["a.txt", "c.txt"])
@pytest.mark.parametrize("named", [{}, {"files": ["c.txt"]}, {"include": "c.*"}])
def test_modify_plan_refuses_to_halve_a_rename(
    repo: Path, named, excluded, other_staged
) -> None:
    _git(repo, "mv", "a.txt", "c.txt")
    if other_staged and not named:
        (repo / "b.txt").write_text("b2\n")
        _git(repo, "add", "b.txt")
    plan = _mcp("save")(message="m", cwd=str(repo), **named)

    result = _mcp("modify_plan")(plan["plan_id"], exclude=excluded)

    assert result["error"] == "commit_refused"
    assert "a.txt" in result["message"] and "c.txt" in result["message"]
    # the stored plan is unchanged
    assert _mcp("confirm")(plan["plan_id"])["status"] == "ok"
    assert _head_changes(repo) >= RENAMED


def test_modify_plan_refuses_when_a_directory_entry_keeps_one_side(repo: Path) -> None:
    _commit_all(repo, "old/f.txt")
    (repo / "new").mkdir()
    _git(repo, "mv", "old/f.txt", "new/f.txt")
    plan = _mcp("save")(message="m", files=["old"], cwd=str(repo))

    result = _mcp("modify_plan")(plan["plan_id"], exclude="new/*")

    assert result["error"] == "commit_refused"


def test_modify_plan_may_drop_a_whole_rename(repo: Path) -> None:
    _git(repo, "mv", "a.txt", "c.txt")
    (repo / "b.txt").write_text("b2\n")
    plan = _mcp("save")(message="m", cwd=str(repo))

    _mcp("modify_plan")(plan["plan_id"], exclude="[ac].txt")

    assert _mcp("confirm")(plan["plan_id"])["status"] == "ok"
    assert _head_changes(repo) == {"M\tb.txt"}
    assert _status(repo) == "R  a.txt -> c.txt\n"


@pytest.mark.parametrize("planner", [plan_save, plan_ship])
@pytest.mark.parametrize("excluded", ["a.txt", "c.txt"])
def test_include_with_exclude_on_one_side_leaves_the_rename_staged(
    repo: Path, planner, excluded
) -> None:
    _git(repo, "mv", "a.txt", "c.txt")
    (repo / "c.txt").write_text("a\nmore\n")  # the new name is also modified
    (repo / "b.txt").write_text("b2\n")
    kwargs = {"open_pr": False} if planner is plan_ship else {}
    plan = planner(
        build_state(), plan_id="p_deadbeef", message="m",
        include="*.txt", exclude=excluded, **kwargs,
    )
    plan.steps = [s for s in plan.steps if s.action != "push"]  # no remote here

    assert execute_plan(plan).status == "ok"
    assert _head_changes(repo) == {"M\tb.txt"}
    assert _status(repo) == "RM a.txt -> c.txt\n"


# --- a named file is a literal path ---


@pytest.mark.parametrize(
    ("name", "neighbour"),
    [("x[1].txt", "x1.txt"), ("y*.txt", "yz.txt"), ("q?.txt", "qa.txt"), (":z.txt", "z.txt")],
)
@pytest.mark.parametrize("how", ["cli", "mcp"])
@pytest.mark.parametrize("staged", [False, True])
def test_a_named_file_is_a_literal_path(
    repo: Path, name, neighbour, how, staged
) -> None:
    _commit_all(repo, name, neighbour)
    (repo / name).write_text("changed\n")
    (repo / neighbour).write_text("changed\n")
    if staged:
        _git(repo, "add", neighbour)

    if how == "cli":
        result = CliRunner().invoke(cli, ["save", "-m", "m", "--execute", "--", name])
        assert result.exit_code == 0, result.output
    else:
        plan = _mcp("save")(message="m", files=[name], cwd=str(repo))
        assert _mcp("confirm")(plan["plan_id"])["status"] == "ok"

    assert _head_changes(repo) == {f"M\t{name}"}
    # the neighbour is left as it was: not staged by the way
    assert _status(repo) == f"{'M ' if staged else ' M'} {neighbour}\n"


def test_an_include_match_is_passed_as_a_literal_path(repo: Path) -> None:
    _commit_all(repo, "x[1].txt", "x1.txt")
    (repo / "x[1].txt").write_text("changed\n")
    (repo / "x1.txt").write_text("changed\n")
    plan = plan_save(build_state(), plan_id="p_deadbeef", message="m", include="x[[]1].txt")

    assert execute_plan(plan).status == "ok"
    assert _head_changes(repo) == {"M\tx[1].txt"}


# --- refusals say why ---


@pytest.mark.parametrize("verb", [["save"], ["ship", "--no-pr"]])
@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_cli_dry_run_with_no_match_fails(repo: Path, verb, flags) -> None:
    result = CliRunner().invoke(cli, [*flags, *verb, "--include", "zzz", "--dry-run"])

    assert result.exit_code == 1
    assert "zzz" in result.output


def test_naming_an_unchanged_file_says_so(repo: Path) -> None:
    (repo / "b.txt").write_text("b2\n")
    _git(repo, "add", "b.txt")
    head = _git(repo, "rev-parse", "HEAD")

    result = CliRunner().invoke(cli, ["save", "-m", "m", "--execute", "a.txt"])

    assert result.exit_code == 1
    assert "nothing to commit for: a.txt" in result.output
    assert _git(repo, "rev-parse", "HEAD") == head


# --- renames do not depend on config ---


def test_rename_is_whole_with_rename_status_off(repo: Path) -> None:
    _git(repo, "config", "status.renames", "false")
    _git(repo, "mv", "a.txt", "c.txt")

    result = CliRunner().invoke(cli, ["save", "-m", "m", "--execute", "c.txt"])

    assert result.exit_code == 0, result.output
    assert _head_changes(repo) == RENAMED
    assert _git(repo, "diff", "--cached", "--name-only") == ""


def test_a_directory_that_holds_both_sides_is_not_refused(repo: Path) -> None:
    _commit_all(repo, "dir/d1")
    _git(repo, "mv", "dir/d1", "dir/e1")
    (repo / "dir/d1").write_text("another file\n")

    result = CliRunner().invoke(cli, ["save", "-m", "m", "--execute", "dir"])

    assert result.exit_code == 0, result.output
    assert _status(repo) == ""
