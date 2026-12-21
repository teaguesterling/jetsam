"""Hooks see a normal environment, and every route to a rename agrees."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from jetsam.cli.main import cli
from jetsam.core.planner import plan_save, plan_ship
from jetsam.core.state import build_state
from tests.test_save_exact_files import RENAMED, _git, _head_changes, _mcp, _status, repo
from tests.test_save_exact_review import _commit_all

__all__ = ["repo"]


def _hook(repo: Path, name: str, body: str) -> None:
    path = repo / ".git" / "hooks" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def _save(repo: Path, how: str, *names: str) -> bool:
    """Save the named files (none: the default selection); True on success."""
    if how == "cli":
        args = ["save", "-m", "m", "--execute", "--", *names]
        return CliRunner().invoke(cli, args).exit_code == 0
    named = {"files": list(names)} if names else {}
    plan = _mcp("save")(message="m", cwd=str(repo), **named)
    return _mcp("confirm")(plan["plan_id"])["status"] == "ok"


# --- commit hooks ---


@pytest.mark.parametrize("how", ["cli", "mcp"])
@pytest.mark.parametrize("named", [True, False])
def test_a_hook_that_uses_a_glob_still_blocks(repo: Path, how, named) -> None:
    (repo / "gate.py").write_text("x = 1\n")
    _git(repo, "add", "gate.py")
    _hook(repo, "pre-commit",
          "if git diff --cached --name-only -- '*.py' | grep -q .; then exit 1; fi")
    head = _git(repo, "rev-parse", "HEAD")

    ok = _save(repo, how, *(["gate.py"] if named else []))

    assert not ok
    assert _git(repo, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("how", ["cli", "mcp"])
def test_hooks_get_no_pathspec_variable(repo: Path, tmp_path: Path, how) -> None:
    log = tmp_path / "env.log"
    for name in ("pre-commit", "post-commit", "post-index-change"):
        _hook(repo, name, f"echo ran {name} >> '{log}'\nenv >> '{log}'")
    (repo / "new.txt").write_text("n\n")

    assert _save(repo, how, "new.txt")

    seen = log.read_text()
    assert "ran pre-commit" in seen and "ran post-index-change" in seen
    assert [v for v in seen.splitlines() if v.startswith("GIT_") and "PATHSPEC" in v] == []


@pytest.mark.parametrize("name", ["*.txt", ":x", ":!x", ":(glob)*", "a\\b"])
@pytest.mark.parametrize("how", ["cli", "mcp"])
def test_magic_looking_names_commit_only_that_file(repo: Path, name, how) -> None:
    _commit_all(repo, name)
    (repo / name).write_text("changed\n")
    (repo / "b.txt").write_text("changed\n")
    _git(repo, "add", "b.txt")

    assert _save(repo, how, name)

    assert _head_changes(repo) == {f"M\t{name}" if "\\" not in name else 'M\t"a\\\\b"'}
    assert _status(repo) == "M  b.txt\n"


# --- a named path through a symlinked directory ---


@pytest.fixture
def link(repo: Path, tmp_path: Path) -> Path:
    path = tmp_path / "link"
    path.symlink_to(repo, target_is_directory=True)
    return path


@pytest.mark.parametrize("how", ["cli", "mcp"])
@pytest.mark.parametrize("side", ["c.txt", "a.txt"])
def test_rename_is_whole_through_a_symlinked_directory(
    repo: Path, link: Path, how, side
) -> None:
    _git(repo, "mv", "a.txt", "c.txt")

    assert _save(link, how, str(link / side))

    assert _head_changes(repo) >= RENAMED
    assert _status(repo) == ""


def test_modify_plan_accepts_a_rename_named_through_a_symlink(
    repo: Path, link: Path
) -> None:
    _git(repo, "mv", "a.txt", "c.txt")
    plan = _mcp("save")(message="m", files=[str(link / "c.txt")], cwd=str(link))

    result = _mcp("modify_plan")(plan["plan_id"], exclude="*.log")

    assert "error" not in result
    assert _mcp("confirm")(plan["plan_id"])["status"] == "ok"
    assert _head_changes(repo) >= RENAMED


@pytest.mark.parametrize("how", ["cli", "mcp"])
def test_a_named_symlink_file_is_the_link(repo: Path, link: Path, how) -> None:
    (repo / "s.txt").symlink_to("a.txt")

    assert _save(link, how, str(link / "s.txt"))

    assert _head_changes(repo) == {"A\ts.txt"}


# --- an exclude is honoured or refused ---


@pytest.mark.parametrize("excluded", ["dir2/d1.txt", "dir2/*"])
def test_modify_plan_refuses_an_exclude_that_a_directory_still_covers(
    repo: Path, excluded
) -> None:
    _commit_all(repo, "dir/d1.txt")
    _git(repo, "mv", "dir", "dir2")
    _git(repo, "mv", "a.txt", "c.txt")  # an unrelated rename
    plan = _mcp("save")(message="m", files=["dir2"], cwd=str(repo))

    result = _mcp("modify_plan")(plan["plan_id"], exclude=excluded)

    assert result["error"] == "commit_refused"
    assert "dir2/d1.txt" in result["message"]


@pytest.mark.parametrize("planner", [plan_save, plan_ship])
@pytest.mark.parametrize(("named", "excluded"), [("c.txt", "a.txt"), ("a.txt", "c.txt")])
def test_exclude_of_one_side_of_a_named_rename_is_refused(
    repo: Path, planner, named, excluded
) -> None:
    _git(repo, "mv", "a.txt", "c.txt")
    kwargs = {"open_pr": False} if planner is plan_ship else {}

    plan = planner(
        build_state(), plan_id="p_deadbeef", message="m",
        files=[named, excluded], exclude=excluded, **kwargs,
    )

    assert plan.steps == []
    assert plan.error and "a.txt" in plan.error and "c.txt" in plan.error
