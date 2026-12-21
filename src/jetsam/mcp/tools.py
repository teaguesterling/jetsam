"""MCP tool definitions mapping to core operations."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict
from typing import TYPE_CHECKING, Any, cast

# pydantic refuses to build a schema from `typing.TypedDict` below 3.12
# ("Please use typing_extensions.TypedDict instead"). jetsam supports 3.10+,
# so the stdlib import breaks every MCP tool there — as it did in 1.2.0, whose
# CI caught it on 3.10 while a 3.14 dev interpreter did not.
if sys.version_info >= (3, 12):
    from typing import TypedDict
else:
    from typing_extensions import TypedDict

if TYPE_CHECKING:
    from jetsam.platforms.base import Platform

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.utilities.func_metadata import FuncMetadata
from mcp.types import TextContent

from jetsam.config.manager import load_config
from jetsam.config.runtime import SYNC_STRATEGIES
from jetsam.core import reads
from jetsam.core.executor import execute_plan
from jetsam.core.output import JetsamError
from jetsam.core.planner import (
    plan_finish,
    plan_release,
    plan_save,
    plan_ship,
    plan_start,
    plan_switch,
    plan_sync,
    plan_tag,
    plan_tidy,
)
from jetsam.core.plans import PlanStore, generate_plan_id, update_plan
from jetsam.core.state import attach_open_pr, build_state
from jetsam.git.parsers import parse_diff_numstat, parse_tag_list
from jetsam.git.wrapper import run_git_sync
from jetsam.platforms.base import (
    ISSUE_CLOSE_REASONS,
    ISSUE_STATES,
    PR_STATES,
    REVIEW_EVENTS,
)

_plan_store: PlanStore | None = None


# ── Published result shapes ──────────────────────────────────────────
#
# FastMCP derives each tool's outputSchema from its return annotation, so a
# bare `dict[str, Any]` published {"additionalProperties": true} — an object
# with no key names. A programmatic caller then guesses, and a wrong guess
# produces a program that validates, runs, and answers incorrectly (measured:
# 0/24 correct while 17/24 called the right tool).
#
# These matter more than most because they carry jetsam's central invariant:
# the planning verbs return a PLAN and commit nothing; `confirm` executes it.
# A caller that cannot see `plan_id` in the response has no reason to suspect
# a second call is needed — which is the reported failure exactly, a model
# calling save and stopping, 4/4 trials.
#
# Keys are taken from Plan.to_dict() and ExecutionResult.to_dict(). total=False
# because several are conditional: `exclude_remote_tracking` is only emitted
# when set, `rollback_hint` only on a partial execution, and every verb can
# return an error shape instead.


class JetsamErrorResult(TypedDict, total=False):
    """JetsamError.to_dict() — the alternative return of almost every tool."""
    error: str
    message: str
    suggested_action: str
    recoverable: bool


class PlanResult(TypedDict, total=False):
    """Plan.to_dict(). `plan_id` is the handle confirm() requires."""
    plan_id: str
    verb: str
    steps: list[dict[str, Any]]
    warnings: list[str]
    params: dict[str, Any]
    scope: list[str] | None
    state_hash: str
    exclude_remote_tracking: bool


class ExecutionResult(TypedDict, total=False):
    """ExecutionResult.to_dict() — what confirm() returns once it has run."""
    plan_id: str
    status: str
    results: list[dict[str, Any]]
    completed_steps: int
    total_steps: int
    rollback_hint: str


class GitResult(TypedDict, total=False):
    ok: bool
    stdout: str
    stderr: str
    returncode: int


class CancelResult(TypedDict, total=False):
    ok: bool
    id: str


def _get_platform(state: Any) -> Platform | None:
    """Resolve the platform adapter from state."""
    from jetsam.platforms import get_platform
    return get_platform(state.platform, cwd=state.repo_root)


def _get_store() -> PlanStore:
    global _plan_store
    if _plan_store is None:
        # The store lives in a fixed per-user directory, independent of the
        # server's cwd/repo (issue #17), so it no longer needs build_state().
        _plan_store = PlanStore()
        _plan_store.cleanup_expired()
    return _plan_store


def _resolve_root(cwd: str | None) -> str | None:
    """Return the repository root for this call, or None if none was named.

    The order is the `cwd` argument, then the session's `active_root`.  There
    is deliberately no fall-through to the server's process cwd: that
    directory is a real repository often enough that reading it answers
    confidently about a project nobody asked about.  Measured 2026-11-03,
    before this guard existed: with `active_root` set to one repo, `log()` and
    `diff()` still answered for the server's own directory while `status()`
    answered for `active_root` — two verbs disagreeing about the subject.

    The resolver belongs to the MCP layer only.  `build_state`, `run_git_sync`
    and the CLI verbs resolve from the process cwd on purpose, because for a
    CLI that is the repository the user is standing in.
    """
    if cwd:
        return cwd
    from jetsam.config.runtime import get_runtime

    return get_runtime().active_root


def _root_error(root: str | None, cwd: str | None) -> dict[str, Any] | None:
    """Return the error for an unusable root, or None when it is usable.

    Two distinct failures, because the fix differs. Nothing was named, or
    what was named is not a directory. The second is reachable through the
    launch environment: an `.mcp.json` env value that does not expand lands
    in active_root verbatim, and `run_git_sync` would then report it as
    "git: command not found" (returncode 127), because its FileNotFoundError
    handler cannot tell a missing git from a missing cwd.
    """
    if root is None:
        return _no_root_error()
    if not os.path.isdir(root):
        source = "the cwd= argument" if cwd else "the session's active_root"
        return JetsamError(
            error="bad_root",
            message=f"{root!r}, from {source}, is not a directory.",
            suggested_action=(
                "Check the path. An unexpanded placeholder such as "
                '"${CLAUDE_PROJECT_DIR}" in a JETSAM_ACTIVE_ROOT env value '
                "arrives here verbatim."
            ),
            recoverable=True,
        ).to_dict()
    return None


def _no_root_error() -> dict[str, Any]:
    """Standard error for a call that named no repository."""
    return JetsamError(
        error="no_root",
        message=(
            "No repository root for this call. The MCP server's own directory "
            "is not used as a fallback, because it is usually not the repo you "
            "mean."
        ),
        suggested_action=(
            'Pass cwd="/path/to/repo" for this call, or set it for the session '
            'with config(set={"active_root": "/path/to/repo"}).'
        ),
        recoverable=True,
    ).to_dict()


def _no_platform_error() -> dict[str, Any]:
    """Standard error for missing platform configuration."""
    return JetsamError(
        error="no_platform",
        message="No platform configured.",
        suggested_action="Configure a GitHub or GitLab remote.",
        recoverable=False,
    ).to_dict()


def _no_pr_error(branch: str) -> dict[str, Any]:
    """Standard error for missing PR."""
    return JetsamError(
        error="no_pr",
        message=f"No PR found for branch '{branch}'.",
        recoverable=True,
    ).to_dict()


def _invalid_argument_error(
    param: str, value: Any, allowed: tuple[str, ...]
) -> dict[str, Any]:
    """Standard error for an argument outside its fixed value set.

    Fixed-set values (merge strategy, review event, state filters, close
    reason) end up in a gh/glab/git argv; an out-of-set value is rejected
    here — before anything reaches subprocess argv — never coerced
    (GHSA-w893-5jfc-rwq9, issue #19 follow-up audit).
    """
    return JetsamError(
        error="invalid_argument",
        message=f"Invalid {param} {value!r}; expected one of {list(allowed)}.",
        recoverable=True,
    ).to_dict()


_COMPACT_TOOLS = ("log", "show", "runs", "run_view", "api_get")


class _CompactResult(FuncMetadata):
    """Make the text of a result one compact JSON value.

    FastMCP indents its JSON and sends a list as one block per entry. The
    output schema and the structured result stay as FastMCP makes them.
    """

    def convert_result(self, result: Any) -> Any:
        text = json.dumps(result, separators=(",", ":"), ensure_ascii=False, default=str)
        content = [TextContent(type="text", text=text)]
        converted = super().convert_result(result)
        return (content, converted[1]) if isinstance(converted, tuple) else content


def register_tools(mcp: FastMCP) -> None:
    """Register all jetsam tools with the MCP server."""

    @mcp.tool()
    def status(cwd: str | None = None) -> dict[str, Any]:
        """Get repository state snapshot.

        Returns branch, dirty state, staged/unstaged/untracked files,
        ahead/behind counts, platform info, and PR details if available.

        Args:
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return root_error

        state = build_state(cwd=root)
        return state.to_dict()

    @mcp.tool()
    def save(
        message: str | None = None,
        include: str | list[str] | None = None,
        exclude: str | None = None,
        files: list[str] | None = None,
        cwd: str | None = None,
    ) -> PlanResult | JetsamErrorResult:
        """Stage and commit changes. Returns a plan to confirm().

        Args:
            message: Commit message. Auto-generated if omitted.
            include: Glob pattern, or list of patterns, to filter files to stage.
                Each pattern must match a changed file.
            exclude: Glob pattern to filter files out.
            files: Explicit file paths to stage. Pass [] to stage nothing
                (e.g. ship(files=[]) = push + PR only on an already-committed
                branch); None (default) auto-stages modified tracked files.
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return cast("PlanResult | JetsamErrorResult", root_error)

        state = build_state(cwd=root)
        config = load_config(state.repo_root)
        pid = generate_plan_id()
        plan = plan_save(
            state, plan_id=pid,
            message=message, include=include, exclude=exclude, files=files,
            config=config,
        )
        if plan.error:
            return cast("PlanResult | JetsamErrorResult", JetsamError(
                error="commit_refused", message=plan.error,
            ).to_dict())
        _get_store().save(plan)
        return cast("PlanResult | JetsamErrorResult", plan.to_dict())

    @mcp.tool()
    def sync(
        strategy: str | None = None,
        force_with_lease: bool = False,
        force: bool = False,
        cwd: str | None = None,
    ) -> PlanResult | JetsamErrorResult:
        """Fetch, rebase/merge, and push. Returns a plan to confirm().

        Args:
            strategy: "rebase" or "merge". Defaults to rebase on feature
                     branches, merge on default branch.
            force_with_lease: Force push with lease (--force-with-lease).
            force: Force push (--force).
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
        """
        if strategy is not None and strategy not in SYNC_STRATEGIES:
            return cast(
                "PlanResult | JetsamErrorResult",
                _invalid_argument_error("sync strategy", strategy, SYNC_STRATEGIES),
            )
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return cast("PlanResult | JetsamErrorResult", root_error)

        state = build_state(cwd=root)
        pid = generate_plan_id()
        plan = plan_sync(
            state,
            plan_id=pid,
            strategy=strategy,
            force_with_lease=force_with_lease,
            force=force,
        )
        _get_store().save(plan)
        return cast("PlanResult | JetsamErrorResult", plan.to_dict())

    @mcp.tool()
    def ship(
        message: str | None = None,
        include: str | list[str] | None = None,
        exclude: str | None = None,
        files: list[str] | None = None,
        to: str | None = None,
        pr: bool | None = None,
        merge: bool | None = None,
        draft: bool | None = None,
        force_with_lease: bool = False,
        force: bool = False,
        cwd: str | None = None,
    ) -> PlanResult | JetsamErrorResult:
        """Full pipeline: stage, commit, push, open PR. Returns a plan.

        Args:
            message: Commit message and PR title.
            include: Glob pattern, or list of patterns, to filter files to stage.
                Each pattern must match a changed file.
            exclude: Glob pattern to filter files out.
            files: Explicit file paths to stage. Pass [] to stage nothing
                (e.g. ship(files=[]) = push + PR only on an already-committed
                branch); None (default) auto-stages modified tracked files.
            to: Target branch for PR (default: main/master).
            pr: Create/update a PR. Defaults to config value or true.
            merge: Also merge the PR after creating it. Defaults to config value or false.
            draft: Create the PR as a draft. Defaults to config value or false.
            force_with_lease: Force push with lease (--force-with-lease).
            force: Force push (--force).
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return cast("PlanResult | JetsamErrorResult", root_error)

        state = build_state(cwd=root)
        config = load_config(state.repo_root)
        pid = generate_plan_id()
        plan = plan_ship(
            state, plan_id=pid,
            message=message, include=include, exclude=exclude,
            files=files, to=to, open_pr=pr, merge=merge, draft=draft,
            config=config,
            force_with_lease=force_with_lease, force=force,
        )
        if plan.error:
            return cast("PlanResult | JetsamErrorResult", JetsamError(
                error="commit_refused", message=plan.error,
            ).to_dict())
        _get_store().save(plan)
        return cast("PlanResult | JetsamErrorResult", plan.to_dict())

    @mcp.tool()
    def log(
        n: int = 10,
        branch: str | None = None,
        cwd: str | None = None,
        rev: str | None = None,
        paths: list[str] | None = None,
        author: str | None = None,
        grep: str | None = None,
        since: str | None = None,
        all: bool = False,
        stat: bool = False,
        body: bool = False,
        max_bytes: int = reads.DEFAULT_MAX_BYTES,
    ) -> list[dict[str, Any]] | dict[str, Any]:
        """Condensed commit history (replaces `git log`). Needs no plan or confirm.

        Args:
            n: Number of commits (default: 10).
            branch: Branch to show (default: current). Same as rev.
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
            rev: Ref or range, e.g. "main" or "A..B". Must not begin with "-".
            paths: Only commits that touch these paths (`git log -- <paths>`).
            author: Only commits by this author (substring match).
            grep: Only commits whose message matches.
            since: Only commits after this date, e.g. "2 weeks ago".
            all: Include every ref, not only the current branch.
            stat: Add `files` (path, added, deleted) to each commit.
            body: Add the message body to each commit.
            max_bytes: Cap for the result (default 20,000). Whole trailing
                commits are dropped and a final {"truncated": true, "total": N}
                entry says so.
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return cast("list[dict[str, Any]] | dict[str, Any]", root_error)
        assert root is not None
        return reads.log_commits(
            root, n=n, rev=rev or branch, paths=paths, author=author, grep=grep,
            since=since, all_refs=all, stat=stat, body=body, max_bytes=max_bytes,
        )

    @mcp.tool()
    def show(
        rev: str = "HEAD",
        path: str | None = None,
        stat: bool = True,
        patch: bool = False,
        max_bytes: int = reads.DEFAULT_MAX_BYTES,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """One commit, or one file at a revision (replaces `git show`). No plan needed.

        Returns repo_root, sha, author, date, subject, body and, with stat,
        `files` (path, added, deleted). With patch, the diff text. With path
        (or rev="REV:path"), the file's content at rev. The text parts and file
        list share max_bytes (default 20,000); `truncated`/`total_bytes` say
        what was cut.

        Args:
            rev: Commit, tag or branch. Must not begin with "-".
            path: Return this file as it was at rev instead of the commit.
            stat: Include per-file added/deleted counts (default: true).
            patch: Include the diff text (default: false).
            max_bytes: Byte cap for the result.
            cwd: Repository to act on (see log).
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return root_error
        assert root is not None
        return reads.show(root, rev=rev, path=path, stat=stat, patch=patch, max_bytes=max_bytes)

    @mcp.tool()
    def runs(
        branch: str | None = None,
        workflow: str | None = None,
        status: str | None = None,
        limit: int = 20,
        max_bytes: int = reads.DEFAULT_MAX_BYTES,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """GitHub Actions runs (replaces `gh run list`). GitHub only. No plan needed.

        Returns repo_root and `runs` (databaseId, name, status, conclusion,
        headBranch, headSha, createdAt; the URL is
        https://github.com/<owner>/<repo>/actions/runs/<databaseId>).

        Args:
            branch: Only runs on this branch.
            workflow: Workflow file name or id.
            status: e.g. "failure", "in_progress", "success".
            limit: Number of runs (default: 20).
            max_bytes: Cap; whole trailing runs are dropped (default 20,000).
            cwd: Repository to act on (see log).
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return root_error
        assert root is not None
        return reads.runs(
            root, branch=branch, workflow=workflow, status=status, limit=limit,
            max_bytes=max_bytes,
        )

    @mcp.tool()
    def run_view(
        run_id: int,
        log_failed: bool = False,
        max_bytes: int = reads.DEFAULT_MAX_BYTES,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """One Actions run (replaces `gh run view`). GitHub only. No plan needed.

        Returns the run and its jobs. A job that did not succeed lists its steps
        with conclusions; a successful job gives `steps_total` only. With
        log_failed, `log_failed` holds the failed-step log. Jobs and log share
        max_bytes; a log over its share keeps the end.

        Args:
            run_id: The run's databaseId (see runs).
            log_failed: Include the failed-step log.
            max_bytes: Byte cap (default 20,000).
            cwd: Repository to act on (see log).
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return root_error
        assert root is not None
        return reads.run_view(root, run_id=run_id, log_failed=log_failed, max_bytes=max_bytes)

    @mcp.tool()
    def api_get(
        endpoint: str,
        jq: str | None = None,
        paginate: bool = False,
        max_bytes: int = reads.DEFAULT_MAX_BYTES,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """GET any GitHub API endpoint (replaces `gh api` reads). GitHub only.

        Never sends a method or body, so it cannot change state. The endpoint
        must be a relative API path (no scheme, host or spaces). `{owner}` and
        `{repo}` expand from the repository's remote. Output over max_bytes
        (default 20,000): a list loses whole trailing entries; anything else is
        cut into `text`. `truncated` and `total_bytes` say so.

        Args:
            endpoint: e.g. "repos/{owner}/{repo}/pulls/5/comments".
            jq: A jq filter for the response, to return fewer bytes. It runs
                without environment variables or modules. `data` is then jq's
                output as text, as `jq -r -c` prints it.
            paginate: Fetch every page.
            max_bytes: Byte cap.
            cwd: Repository to act on (see log).
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return root_error
        assert root is not None
        return reads.api_get(root, endpoint, jq=jq, paginate=paginate, max_bytes=max_bytes)

    @mcp.tool()
    def diff(
        target: str | None = None,
        stat: bool = True,
        staged: bool = False,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """Show diff. Returns stat summary by default, full diff if stat=false.

        Args:
            target: Diff target ref (default: working tree changes).
            stat: Return stat summary instead of full diff (default: true).
            staged: Diff staged changes instead of unstaged.
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return root_error
        if (bad := reads.check_refs(target=target)) is not None:
            return bad

        if stat:
            args = ["diff", "--numstat"]
            if staged:
                args.append("--cached")
            if target:
                args.append(target)

            result = run_git_sync(args, cwd=root)
            if not result.ok:
                return JetsamError(
                    error="git_error",
                    message=result.stderr.strip(),
                    recoverable=True,
                ).to_dict()

            parsed = parse_diff_numstat(result.stdout)
            return asdict(parsed)
        else:
            args = ["diff"]
            if staged:
                args.append("--cached")
            if target:
                args.append(target)

            result = run_git_sync(args, cwd=root)
            if not result.ok:
                return JetsamError(
                    error="git_error",
                    message=result.stderr.strip(),
                    recoverable=True,
                ).to_dict()
            return {"diff": result.stdout, "ok": result.ok}

    @mcp.tool()
    def switch(
        branch: str, create: bool = False, cwd: str | None = None
    ) -> PlanResult | JetsamErrorResult:
        """Switch branches with automatic stash/unstash. Returns a plan.

        Args:
            branch: Target branch to switch to.
            create: Create the branch if it doesn't exist.
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return cast("PlanResult | JetsamErrorResult", root_error)

        state = build_state(cwd=root)
        pid = generate_plan_id()
        plan = plan_switch(state, plan_id=pid, branch=branch, create=create)
        _get_store().save(plan)
        return cast("PlanResult | JetsamErrorResult", plan.to_dict())

    @mcp.tool()
    def pr_view(branch: str | None = None, cwd: str | None = None) -> dict[str, Any]:
        """Get PR details for a branch.

        Args:
            branch: Branch to check (default: current branch).
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return root_error

        state = build_state(cwd=root)
        actual_branch = branch or state.branch
        platform = _get_platform(state)
        if platform is None:
            return _no_platform_error()
        pr = platform.pr_for_branch(actual_branch)
        if pr is None:
            return {"pr": None, "branch": actual_branch}
        return asdict(pr)

    @mcp.tool()
    def pr_list(
        state: str = "open",
        author: str | None = None,
        cwd: str | None = None,
    ) -> list[dict[str, Any]] | dict[str, Any]:
        """List pull requests.

        Args:
            state: Filter by state: open, closed, merged, all.
            author: Filter by author username.
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
        """
        if state not in PR_STATES:
            return _invalid_argument_error("PR state filter", state, PR_STATES)
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return cast("list[dict[str, Any]] | dict[str, Any]", root_error)

        repo_state = build_state(cwd=root)
        platform = _get_platform(repo_state)
        if platform is None:
            return _no_platform_error()
        prs = platform.pr_list(state=state, author=author)
        return [asdict(p) for p in prs]

    @mcp.tool()
    def checks(
        pr_number: int | None = None, cwd: str | None = None
    ) -> list[dict[str, Any]] | dict[str, Any]:
        """CI check status for current branch or a specific PR.

        Args:
            pr_number: PR number (default: PR for current branch).
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return cast("list[dict[str, Any]] | dict[str, Any]", root_error)

        repo_state = build_state(cwd=root)
        platform = _get_platform(repo_state)
        if platform is None:
            return _no_platform_error()

        actual_pr = pr_number
        if actual_pr is None:
            pr = platform.pr_for_branch(repo_state.branch)
            if pr is None:
                return _no_pr_error(repo_state.branch)
            actual_pr = pr.number

        results = platform.pr_checks(actual_pr)
        return [asdict(c) for c in results]

    @mcp.tool()
    def start(
        target: str,
        worktree: bool | None = None,
        base: str | None = None,
        prefix: str | None = None,
        cwd: str | None = None,
    ) -> PlanResult | JetsamErrorResult:
        """Start work on an issue or feature. Returns a plan to confirm().

        Args:
            target: Issue number (e.g. "42") or branch name (e.g. "fix-parser").
            worktree: Create a worktree instead of switching branches.
            base: Base branch (default: main/master).
            prefix: Branch name prefix (e.g. "feature/").
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return cast("PlanResult | JetsamErrorResult", root_error)

        state = build_state(cwd=root)
        config = load_config(state.repo_root)
        pid = generate_plan_id()

        # Fetch issue title if target is numeric
        issue_title = None
        if target.isdigit():
            platform = _get_platform(state)
            if platform:
                issue = platform.issue_get(int(target))
                if issue:
                    issue_title = issue.title

        plan = plan_start(
            state, plan_id=pid,
            target=target, issue_title=issue_title,
            branch_prefix=prefix, worktree=worktree, base=base,
            config=config,
        )
        _get_store().save(plan)
        return cast("PlanResult | JetsamErrorResult", plan.to_dict())

    @mcp.tool()
    def finish(
        strategy: str | None = None,
        no_delete: bool | None = None,
        repoint_alternates: bool = False,
        cwd: str | None = None,
    ) -> PlanResult | JetsamErrorResult:
        """Merge PR and clean up branch. Returns a plan to confirm().

        Args:
            strategy: Merge strategy: "squash", "merge", or "rebase".
            no_delete: Keep the branch after merging.
            repoint_alternates: If other worktrees' submodules borrow objects
                (objects/info/alternates) from a worktree this plan deletes,
                repoint them to the primary store first. Without it, the plan
                refuses in its first step and names each file.
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return cast("PlanResult | JetsamErrorResult", root_error)

        state = attach_open_pr(build_state(cwd=root))
        config = load_config(state.repo_root)
        pid = generate_plan_id()

        worktree_path = None
        if state.worktree and state.worktree.active:
            worktree_path = state.worktree.current

        try:
            plan = plan_finish(
                state, plan_id=pid,
                strategy=strategy, no_delete=no_delete,
                worktree_path=worktree_path,
                config=config,
                repoint_alternates=repoint_alternates,
            )
        except ValueError as e:
            # plan_finish allowlists the merge strategy (explicit param or a
            # bad config value); surface it as the standard error dict.
            return cast("PlanResult | JetsamErrorResult", JetsamError(
                error="invalid_argument",
                message=str(e),
                recoverable=True,
            ).to_dict())
        _get_store().save(plan)
        return cast("PlanResult | JetsamErrorResult", plan.to_dict())

    @mcp.tool()
    def tidy(
        repoint_alternates: bool = False,
        cwd: str | None = None,
    ) -> PlanResult | JetsamErrorResult:
        """Prune merged branches and stale refs. Returns a plan to confirm().

        Args:
            repoint_alternates: If other worktrees' submodules borrow objects
                (objects/info/alternates) from a worktree this plan deletes,
                repoint them to the primary store first. Without it, the plan
                refuses in its first step and names each file.
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return cast("PlanResult | JetsamErrorResult", root_error)

        state = build_state(cwd=root)
        pid = generate_plan_id()
        plan = plan_tidy(state, plan_id=pid, repoint_alternates=repoint_alternates)
        _get_store().save(plan)
        return cast("PlanResult | JetsamErrorResult", plan.to_dict())

    @mcp.tool()
    def issues(
        state: str = "open",
        labels: list[str] | None = None,
        cwd: str | None = None,
    ) -> list[dict[str, Any]] | dict[str, Any]:
        """List issues from the project tracker.

        Args:
            state: Filter by state: open, closed, all.
            labels: Filter by labels.
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
        """
        if state not in ISSUE_STATES:
            return _invalid_argument_error("issue state filter", state, ISSUE_STATES)
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return cast("list[dict[str, Any]] | dict[str, Any]", root_error)

        repo_state = build_state(cwd=root)
        platform = _get_platform(repo_state)
        if platform is None:
            return _no_platform_error()
        issue_list = platform.issue_list(state=state, labels=labels)
        return [asdict(i) for i in issue_list]

    @mcp.tool()
    def pr_comment(
        body: str,
        branch: str | None = None,
        pr_number: int | None = None,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """Post a comment on a pull request.

        Args:
            body: Comment text.
            branch: Branch to find PR for (default: current branch).
            pr_number: PR number (overrides branch resolution).
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return root_error

        repo_state = build_state(cwd=root)
        platform = _get_platform(repo_state)
        if platform is None:
            return _no_platform_error()

        actual_pr = pr_number
        if actual_pr is None:
            actual_branch = branch or repo_state.branch
            pr = platform.pr_for_branch(actual_branch)
            if pr is None:
                return _no_pr_error(actual_branch)
            actual_pr = pr.number

        return platform.pr_comment(actual_pr, body)

    @mcp.tool()
    def pr_review(
        event: str,
        body: str = "",
        branch: str | None = None,
        pr_number: int | None = None,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """Submit a PR review.

        Args:
            event: Review action: "approve", "request-changes", or "comment".
            body: Review body text. Required for request-changes and comment.
            branch: Branch to find PR for (default: current branch).
            pr_number: PR number (overrides branch resolution).
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
        """
        if event not in REVIEW_EVENTS:
            return _invalid_argument_error("review event", event, REVIEW_EVENTS)
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return root_error

        repo_state = build_state(cwd=root)
        platform = _get_platform(repo_state)
        if platform is None:
            return _no_platform_error()

        actual_pr = pr_number
        if actual_pr is None:
            actual_branch = branch or repo_state.branch
            pr = platform.pr_for_branch(actual_branch)
            if pr is None:
                return _no_pr_error(actual_branch)
            actual_pr = pr.number

        return platform.pr_review(actual_pr, body, event)

    @mcp.tool()
    def pr_comments(
        branch: str | None = None,
        pr_number: int | None = None,
        cwd: str | None = None,
    ) -> list[dict[str, Any]] | dict[str, Any]:
        """Read comments and reviews on a pull request.

        Args:
            branch: Branch to find PR for (default: current branch).
            pr_number: PR number (overrides branch resolution).
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return cast("list[dict[str, Any]] | dict[str, Any]", root_error)

        repo_state = build_state(cwd=root)
        platform = _get_platform(repo_state)
        if platform is None:
            return _no_platform_error()

        actual_pr = pr_number
        if actual_pr is None:
            actual_branch = branch or repo_state.branch
            pr = platform.pr_for_branch(actual_branch)
            if pr is None:
                return _no_pr_error(actual_branch)
            actual_pr = pr.number

        return platform.pr_comments(actual_pr)

    @mcp.tool()
    def issue_close(
        number: int,
        comment: str | None = None,
        reason: str = "completed",
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """Close an issue, optionally with a comment.

        Args:
            number: Issue number.
            comment: Optional comment to post before closing.
            reason: Close reason: "completed" (default) or "not-planned"
                (also accepted as "not planned").
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
        """
        if reason not in ISSUE_CLOSE_REASONS:
            return _invalid_argument_error("close reason", reason, ISSUE_CLOSE_REASONS)
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return root_error

        repo_state = build_state(cwd=root)
        platform = _get_platform(repo_state)
        if platform is None:
            return _no_platform_error()

        return platform.issue_close(number, comment=comment, reason=reason)

    @mcp.tool()
    def release(
        tag: str,
        title: str | None = None,
        notes: str = "",
        draft: bool = False,
        cwd: str | None = None,
    ) -> PlanResult | JetsamErrorResult:
        """Tag, push, and create a platform release. Returns a plan to confirm().

        Args:
            tag: Tag name (e.g. "v0.1.0").
            title: Release title (defaults to tag name).
            notes: Release notes text.
            draft: Create as a draft release.
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return cast("PlanResult | JetsamErrorResult", root_error)

        state = build_state(cwd=root)
        pid = generate_plan_id()
        plan = plan_release(
            state, plan_id=pid,
            tag=tag, title=title, notes=notes, draft=draft,
        )
        _get_store().save(plan)
        return cast("PlanResult | JetsamErrorResult", plan.to_dict())

    @mcp.tool()
    def tag(
        action: str = "list",
        name: str | None = None,
        message: str | None = None,
        annotate: bool = True,
        push: bool = False,
        remote: str = "origin",
        target: str | None = None,
        count: int = 20,
        sort: str = "-v:refname",
        cwd: str | None = None,
    ) -> list[dict[str, Any]] | PlanResult | JetsamErrorResult:
        """List, create, delete, or push git tags.

        For action="list", returns tag entries directly.
        For action="create", "delete", "push", returns a plan to confirm().

        Args:
            action: "list" (default), "create", "delete", or "push".
            name: Tag name (required for create, delete, push).
            message: Optional tag annotation message (for create).
            annotate: Create annotated tag (-a) if true (default), lightweight if false.
            push: Also push (or delete on remote) when creating/deleting.
            remote: Remote name for push operations (default: "origin").
            target: Commit/ref to tag (default: HEAD).
            count: Max tags to return when listing (default: 20).
            sort: Sort field when listing (default: "-v:refname").
            cwd: Repository to act on. Falls back to the session's
                active_root; with neither, the call is refused rather than run
                against the MCP server's own directory.
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return cast("list[dict[str, Any]] | PlanResult | JetsamErrorResult", root_error)

        if action == "list":
            fmt = "%(refname:short)|%(objectname:short)|%(creatordate:iso-strict)|%(subject)"
            args = ["tag", "-l", f"--sort={sort}", f"--format={fmt}"]
            result = run_git_sync(args, cwd=root)
            if not result.ok:
                return cast(
                    "JetsamErrorResult",
                    JetsamError(
                        error="git_error",
                        message=result.stderr.strip(),
                        recoverable=True,
                    ).to_dict(),
                )
            entries = parse_tag_list(result.stdout)
            if count and len(entries) > count:
                entries = entries[:count]
            return [asdict(e) for e in entries]

        if not name:
            return cast(
                "JetsamErrorResult",
                JetsamError(
                    error="missing_argument",
                    message="Tag name is required for create, delete, and push actions.",
                    recoverable=False,
                ).to_dict(),
            )

        state = build_state(cwd=root)
        pid = generate_plan_id()
        try:
            plan = plan_tag(
                state,
                plan_id=pid,
                action=action,
                tag=name,
                message=message,
                annotate=annotate,
                push=push,
                remote=remote,
                target=target,
            )
        except ValueError as e:
            return cast(
                "JetsamErrorResult",
                JetsamError(
                    error="invalid_argument",
                    message=str(e),
                    recoverable=False,
                ).to_dict(),
            )

        _get_store().save(plan)
        return cast("PlanResult | JetsamErrorResult", plan.to_dict())

    @mcp.tool()
    def show_plan(id: str) -> PlanResult | JetsamErrorResult:
        """Show current state of a plan.

        Args:
            id: Plan ID returned by a workflow tool.
        """
        plan = _get_store().load(id)
        if plan is None:
            return cast("PlanResult | JetsamErrorResult", JetsamError(
                error="plan_not_found",
                message=f"Plan {id} not found or expired.",
                suggested_action="Re-run the original command.",
                recoverable=True,
            ).to_dict())
        return cast("PlanResult | JetsamErrorResult", plan.to_dict())

    @mcp.tool()
    def modify_plan(
        id: str,
        message: str | None = None,
        exclude: str | None = None,
    ) -> PlanResult | JetsamErrorResult:
        """Modify an existing plan before confirming.

        Args:
            id: Plan ID to modify.
            message: New commit message.
            exclude: Glob pattern for files to remove from staging.
        """
        plan = _get_store().load(id)
        if plan is None:
            return cast("PlanResult | JetsamErrorResult", JetsamError(
                error="plan_not_found",
                message=f"Plan {id} not found or expired.",
                suggested_action="Re-run the original command.",
                recoverable=True,
            ).to_dict())

        plan_diff = update_plan(plan, message=message, exclude=exclude)
        if "error" in plan_diff:
            return cast("PlanResult | JetsamErrorResult", JetsamError(
                error="commit_refused", message=plan_diff["error"],
            ).to_dict())
        _get_store().save(plan)
        result = plan.to_dict()
        result["diff"] = plan_diff
        return cast("PlanResult | JetsamErrorResult", result)

    @mcp.tool()
    def confirm(id: str) -> ExecutionResult | JetsamErrorResult:
        """Execute a plan. Validates repo state hasn't changed since planning.

        Args:
            id: Plan ID to execute.
        """
        store = _get_store()
        plan = store.load(id)
        if plan is None:
            return cast("ExecutionResult | JetsamErrorResult", JetsamError(
                error="plan_not_found",
                message=(
                    f"Plan {id} not found or expired "
                    f"(looked in {store.plans_dir})."
                ),
                suggested_action="Re-run the original command.",
                recoverable=True,
            ).to_dict())

        result = execute_plan(plan, cwd=plan.repo_root or None)
        store.delete(id)
        return cast("ExecutionResult | JetsamErrorResult", result.to_dict())

    @mcp.tool()
    def cancel(id: str) -> CancelResult:
        """Cancel a plan without executing.

        Args:
            id: Plan ID to cancel.
        """
        _get_store().delete(id)
        return {"ok": True, "id": id}

    @mcp.tool()
    def git(args: list[str], cwd: str | None = None) -> GitResult | JetsamErrorResult:
        """Run any git command (pass-through).

        Args:
            args: Git arguments, e.g. ["rebase", "-i", "HEAD~3"].
            cwd: Repository to act on. Falls back to the session's active_root;
                with neither, the call is refused. Callers used to prepend
                ["-C", "<repo>"] by hand because this argument did not exist.
        """
        root = _resolve_root(cwd)
        root_error = _root_error(root, cwd)
        if root_error is not None:
            return cast("JetsamErrorResult", root_error)

        result = run_git_sync(args, cwd=root)
        return {
            "ok": result.ok,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "returncode": result.returncode,
        }

    @mcp.tool()
    def config(
        set: dict[str, Any] | None = None,
        reset: bool = False,
    ) -> dict[str, Any]:
        """Read or update jetsam's in-memory session config.

        Returns the full current config dict. With `set=`, merges values
        and returns the new state. With `reset=true`, reverts to the
        env-seeded values captured at server launch. Wiped on server
        restart — no disk persistence.

        Keys:
            active_root         — fallback when a verb's cwd= is omitted
            log_level           — debug | info | warn | error
            default_sync_strategy — rebase | merge
            default_base_branch — override for "main"
            signing_required    — fail fast if GPG not configured

        Env vars (seed at launch only): JETSAM_ACTIVE_ROOT,
        JETSAM_LOG_LEVEL, JETSAM_DEFAULT_SYNC_STRATEGY,
        JETSAM_DEFAULT_BASE_BRANCH, JETSAM_SIGNING_REQUIRED.

        Args:
            set: Dict of keys to update. Unknown keys raise; invalid
                values raise; either way the config is left unchanged.
            reset: If True, reset to env-seeded values (ignores `set`).
        """
        from jetsam.config.runtime import get_runtime, reset_runtime, update_runtime

        if reset:
            cfg = reset_runtime()
            return cfg.to_dict()

        if set:
            try:
                cfg = update_runtime(set)
            except ValueError as e:
                return JetsamError(
                    error="invalid_config",
                    message=str(e),
                    recoverable=True,
                ).to_dict()
            return cfg.to_dict()

        return get_runtime().to_dict()

    for name in _COMPACT_TOOLS:  # the read verbs: their bytes are the agent's tokens
        registered = mcp._tool_manager._tools[name]
        registered.fn_metadata = _CompactResult(**dict(registered.fn_metadata))
