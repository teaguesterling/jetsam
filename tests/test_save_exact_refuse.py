"""When jetsam cannot be sure which files a request means, it commits nothing."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from jetsam.cli.main import cli
from jetsam.core.executor import _literal
from tests.test_save_exact_files import _git, _mcp, repo

__all__ = ["repo"]

HOWS = [("cli", "save"), ("mcp", "save"), ("mcp", "ship")]  # CLI ship takes no names
INCLUDE_HOWS = [*HOWS, ("cli", "ship")]


@pytest.fixture
def pushed(repo: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """`repo` on a feature branch with a remote, dir/d1.txt and sub/s.txt tracked."""
    remote = tmp_path_factory.mktemp("remote")
    _git(remote, "init", "-q", "--bare")
    (repo / "dir").mkdir()
    (repo / "dir" / "d1.txt").write_text("one\n" * 20)
    (repo / "dir" / "d2.txt").write_text("two\n" * 20)
    (repo / "sub").mkdir()
    (repo / "sub" / "s.txt").write_text("s\n")
    _add_all(repo)
    _git(repo, "checkout", "-qb", "feat")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-qu", "origin", "feat")
    return repo


def _add_all(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "more")


def _snapshot(repo: Path) -> tuple[str, str, str]:
    return (
        _git(repo, "rev-parse", "HEAD"),
        _git(repo, "ls-files", "-s"),
        _git(repo, "ls-remote", "origin"),
    )


def _refusal(repo: Path, how: str, verb: str, *, files=None, include=None) -> str:
    """Run the request; assert nothing changed and return the refusal text."""
    before = _snapshot(repo)
    if how == "cli":
        args = [verb, "-m", "m", "--execute"]
        args += ["--no-pr"] if verb == "ship" else []
        args += ["--include", include] if include else []
        args += ["--", *files] if files else []
        result = CliRunner().invoke(cli, args)
        assert result.exit_code != 0, result.output
        text = result.output
    else:
        kwargs = {"pr": False} if verb == "ship" else {}
        plan = _mcp(verb)(message="m", cwd=str(repo), files=files, include=include, **kwargs)
        assert plan.get("error") == "commit_refused", plan
        text = plan["message"]
    assert _snapshot(repo) == before
    return text


# --- empty names ---


@pytest.mark.parametrize("names", [[""], ["a.txt", ""], [" "], ["\t\n"]])
@pytest.mark.parametrize("how,verb", HOWS)
def test_an_empty_name_is_refused(pushed: Path, how, verb, names) -> None:
    (pushed / "a.txt").write_text("edit\n")
    (pushed / "secret.local").write_text("untracked\n")

    assert "empty" in _refusal(pushed, how, verb, files=names).lower()


def test_no_pathspec_is_ever_a_bare_literal() -> None:
    with pytest.raises(ValueError):
        _literal(["a.txt", ""])


# --- symlinks inside the work tree ---


def _dir_moved_link_left(repo: Path) -> None:
    _git(repo, "mv", "dir", "dir2")
    (repo / "dir").symlink_to("dir2")
    (repo / "b.txt").write_text("b2\n")
    _git(repo, "add", "b.txt")


@pytest.mark.parametrize("names", [["dir2"], ["dir2/d1.txt"], ["dir"]])
@pytest.mark.parametrize("how,verb", HOWS)
def test_a_rename_from_a_directory_that_is_now_a_link_is_refused(
    pushed: Path, how, verb, names
) -> None:
    _dir_moved_link_left(pushed)

    text = _refusal(pushed, how, verb, files=names)

    assert "symlink" in text and "dir/d1.txt" in text


@pytest.mark.parametrize("how,verb", INCLUDE_HOWS)
def test_an_include_that_touches_that_rename_is_refused(pushed: Path, how, verb) -> None:
    _dir_moved_link_left(pushed)

    text = _refusal(pushed, how, verb, include="dir2/*")

    assert "symlink" in text and "dir/d1.txt" in text


@pytest.mark.parametrize("how,verb", HOWS)
def test_a_file_moved_out_of_a_directory_that_is_now_a_link_is_refused(
    pushed: Path, how, verb
) -> None:
    _git(pushed, "mv", "dir/d1.txt", "sub/d1.txt")
    _git(pushed, "rm", "-qr", "dir")
    (pushed / "dir").symlink_to("sub")

    text = _refusal(pushed, how, verb, files=["sub/d1.txt"])

    assert "symlink" in text and "dir/d1.txt" in text


@pytest.mark.parametrize("name", ["dlink/d2.txt", "dlink/", "dlink/../a.txt"])
@pytest.mark.parametrize("how,verb", HOWS)
def test_a_name_that_passes_through_a_link_is_refused(pushed: Path, how, verb, name) -> None:
    (pushed / "dlink").symlink_to("dir")
    _add_all(pushed)
    (pushed / "dir" / "d2.txt").write_text("edit\n")
    (pushed / "a.txt").write_text("edit\n")

    text = _refusal(pushed, how, verb, files=[name])

    assert "symlink" in text and name in text


def test_no_names_still_refuses_that_layout(pushed: Path) -> None:
    _dir_moved_link_left(pushed)
    before = _snapshot(pushed)

    result = CliRunner().invoke(cli, ["save", "-m", "m", "--execute"])

    assert result.exit_code != 0
    assert "unnamed new file" in result.output
    assert _snapshot(pushed) == before


# --- inherited pathspec variables ---


@pytest.mark.parametrize(
    "variable",
    ["GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS",
     "GIT_ICASE_PATHSPECS"],
)
@pytest.mark.parametrize(
    "how,verb,request_",
    [(*h, {"files": ["a.txt"]}) for h in HOWS]
    + [(*h, {"include": "a.*"}) for h in INCLUDE_HOWS],
)
def test_named_files_with_a_pathspec_variable_are_refused(
    pushed: Path, monkeypatch: pytest.MonkeyPatch, how, verb, request_, variable
) -> None:
    (pushed / "A.TXT").write_text("upper\n")
    _add_all(pushed)
    (pushed / "A.TXT").write_text("edit\n")
    (pushed / "a.txt").write_text("edit\n")
    with monkeypatch.context() as env:
        env.setenv(variable, "1")
        # The snapshot runs git with the same environment; it names no paths.
        text = _refusal(pushed, how, verb, **request_)

    assert variable in text
