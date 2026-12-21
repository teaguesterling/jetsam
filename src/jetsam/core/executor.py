"""Plan execution with step-by-step results."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from jetsam.core.planner import Plan, PlanStep
from jetsam.core.state import build_state
from jetsam.git.wrapper import GitResult, run_git_sync


@dataclass
class StepResult:
    """Result of executing a single plan step."""

    step: str
    ok: bool
    error: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"step": self.step, "ok": self.ok}
        if self.error:
            d["error"] = self.error
        d.update(self.details)
        return d


@dataclass
class ExecutionResult:
    """Result of executing a full plan."""

    plan_id: str
    status: str  # "ok", "partial", "failed"
    results: list[StepResult]

    @property
    def completed_steps(self) -> int:
        return sum(1 for r in self.results if r.ok)

    @property
    def total_steps(self) -> int:
        return len(self.results)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "plan_id": self.plan_id,
            "status": self.status,
            "results": [r.to_dict() for r in self.results],
            "completed_steps": self.completed_steps,
            "total_steps": self.total_steps,
        }
        if self.status == "partial":
            d["rollback_hint"] = self._rollback_hint()
        return d

    def _rollback_hint(self) -> str:
        # Check what was completed
        committed = any(r.step == "commit" and r.ok for r in self.results)
        pushed = any(r.step == "push" and r.ok for r in self.results)
        if committed and not pushed:
            sha = ""
            for r in self.results:
                if r.step == "commit" and r.ok:
                    sha = r.details.get("sha", "")
            return f"Commit {sha} is local-only. Safe to amend or reset."
        if pushed:
            return "Changes were pushed. Consider reverting with a new commit."
        return "No persistent changes were made."


def _suggest_recovery(step_name: str, error_text: str) -> str | None:
    """Map common step failures to recovery suggestions."""
    error_lower = error_text.lower()

    if step_name == "push" and "rejected" in error_lower:
        return "sync"
    if step_name == "rebase" and "conflict" in error_lower:
        return "Resolve conflicts, then: git rebase --continue"
    if step_name == "pr_create" and "no upstream" in error_lower:
        return "push -u origin <branch> first"
    if step_name == "checkout" and ("dirty" in error_lower or "overwritten" in error_lower):
        return "save or stash changes first"
    if step_name == "push" and ("non-fast-forward" in error_lower or "fetch first" in error_lower):
        return "sync"
    if step_name == "merge" and "conflict" in error_lower:
        return "Resolve conflicts, then: git merge --continue"
    if step_name in ("tag_create",) and "already exists" in error_lower:
        return "Delete existing tag first: git tag -d <tag>"

    return None


def execute_plan(plan: Plan, cwd: str | None = None) -> ExecutionResult:
    """Execute a plan step by step.

    Validates state hash before executing. Stops on first failure.
    """
    # Validate state hasn't changed
    current_state = build_state(cwd=cwd)
    current_hash = current_state.compute_hash(
        scope=plan.scope,
        exclude_remote_tracking=plan.exclude_remote_tracking,
    )
    if current_hash != plan.state_hash:
        return ExecutionResult(
            plan_id=plan.plan_id,
            status="failed",
            results=[
                StepResult(
                    step="validate",
                    ok=False,
                    error="stale_plan",
                    details={
                        "message": "Repository state changed since plan was created.",
                        "expected_hash": plan.state_hash,
                        "current_hash": current_hash,
                        "suggested_action": "Re-run the command to create a fresh plan",
                    },
                )
            ],
        )

    results: list[StepResult] = []
    for step in plan.steps:
        result = _execute_step(step, cwd=cwd, prior_results=results)
        results.append(result)
        if not result.ok:
            return ExecutionResult(
                plan_id=plan.plan_id,
                status="partial" if results else "failed",
                results=results,
            )

    return ExecutionResult(
        plan_id=plan.plan_id,
        status="ok",
        results=results,
    )


def _execute_step(
    step: PlanStep, cwd: str | None = None, prior_results: list[StepResult] | None = None,
) -> StepResult:
    """Execute a single plan step."""
    executor = _STEP_EXECUTORS.get(step.action)
    if executor is None:
        return StepResult(
            step=step.action,
            ok=False,
            error=f"Unknown step action: {step.action}",
        )

    # Some steps inspect earlier results (e.g. stash_pop checks if stash
    # actually stored anything). Register such actions in _STEPS_NEEDING_PRIOR.
    if step.action in _STEPS_NEEDING_PRIOR:
        result: StepResult = executor(step, cwd, prior_results=prior_results)
    else:
        result = executor(step, cwd)

    # Add recovery suggestion for failed steps
    if not result.ok and result.error:
        suggestion = _suggest_recovery(result.step, result.error)
        if suggestion:
            result.details["suggested_action"] = suggestion

    return result


def _literal(files: list[str]) -> list[str]:
    """Pathspecs that match each name as written, not as a pattern.

    Per path, not `git --literal-pathspecs`: that flag reaches the commit hooks
    as GIT_LITERAL_PATHSPECS, and their globs then match nothing.
    """
    if "" in files:  # a bare ":(literal)" matches everything
        raise ValueError("empty file name in the plan; nothing was committed")
    return [f":(literal){f}" for f in files]


def _exec_stage(step: PlanStep, cwd: str | None) -> StepResult:
    files = step.params.get("files", [])
    if not files:
        return StepResult(step="stage", ok=True, details={"files": 0})

    result = run_git_sync(["add", "--", *_literal(files)], cwd=cwd)
    if result.ok:
        return StepResult(step="stage", ok=True, details={"files": len(files)})
    return StepResult(step="stage", ok=False, error=result.stderr.strip())


def _exec_commit(step: PlanStep, cwd: str | None) -> StepResult:
    message = step.params.get("message", "update")
    # Commit an explicit pathspec (the plan's file list) rather than the whole
    # index, so an unrelated already-staged file — or one removed via
    # modify_plan(exclude=...) — is not swept into the commit (issue #19).
    # Fall back to a bare commit only when a plan carries no file list (older
    # plans / steps that don't set one).
    files = step.params.get("files")
    if files == []:
        # modify_plan(exclude=...) removed every file; a bare commit would take the index.
        return StepResult(step="commit", ok=False, error="No files left to commit")
    if files:
        result = run_git_sync(["commit", "-m", message, "--", *_literal(files)], cwd=cwd)
    else:
        result = run_git_sync(["commit", "-m", message], cwd=cwd)
    if result.ok:
        # Extract SHA from output
        sha_result = run_git_sync(["rev-parse", "--short", "HEAD"], cwd=cwd)
        sha = sha_result.stdout.strip() if sha_result.ok else ""
        return StepResult(step="commit", ok=True, details={"sha": sha, "message": message})
    return StepResult(step="commit", ok=False, error=_commit_failure(result, files, cwd))


def _commit_failure(result: GitResult, files: list[str] | None, cwd: str | None) -> str:
    """Say why a commit failed; git reports "nothing to commit" on stdout only."""
    if files:
        status = run_git_sync(["status", "--porcelain", "--", *_literal(files)], cwd=cwd)
        if status.ok and not status.stdout.strip():
            return f"nothing to commit for: {', '.join(files)}"
    return result.stderr.strip() or result.stdout.strip()


def _exec_push(step: PlanStep, cwd: str | None) -> StepResult:
    branch = step.params.get("branch", "")
    remote = step.params.get("remote", "origin")
    args = ["push"]
    if step.params.get("force_with_lease"):
        args.append("--force-with-lease")
    elif step.params.get("force"):
        args.append("--force")
    if step.params.get("set_upstream"):
        args.extend(["-u", remote, branch])
    else:
        args.extend([remote, branch])

    result = run_git_sync(args, cwd=cwd)
    if result.ok:
        return StepResult(step="push", ok=True, details={"branch": branch, "remote": remote})
    return StepResult(
        step="push",
        ok=False,
        error=result.stderr.strip(),
        details={"recoverable": "rejected" in result.stderr.lower()},
    )


def _exec_fetch(step: PlanStep, cwd: str | None) -> StepResult:
    remote = step.params.get("remote", "origin")
    result = run_git_sync(["fetch", remote], cwd=cwd)
    if result.ok:
        return StepResult(step="fetch", ok=True)
    return StepResult(step="fetch", ok=False, error=result.stderr.strip())


def _exec_rebase(step: PlanStep, cwd: str | None) -> StepResult:
    onto = step.params.get("onto", "")
    result = run_git_sync(["rebase", onto], cwd=cwd)
    if result.ok:
        return StepResult(step="rebase", ok=True, details={"onto": onto})
    return StepResult(step="rebase", ok=False, error=result.stderr.strip())


def _exec_merge(step: PlanStep, cwd: str | None) -> StepResult:
    from_ref = step.params.get("from", "")
    result = run_git_sync(["merge", from_ref], cwd=cwd)
    if result.ok:
        return StepResult(step="merge", ok=True, details={"from": from_ref})
    return StepResult(step="merge", ok=False, error=result.stderr.strip())


def _stash_ref(cwd: str | None) -> str | None:
    """Return the current stash tip SHA, or None if the stash is empty."""
    ref = run_git_sync(["rev-parse", "--verify", "--quiet", "refs/stash"], cwd=cwd)
    return ref.stdout.strip() if ref.ok else None


def _exec_stash(step: PlanStep, cwd: str | None) -> StepResult:
    message = step.params.get("message", "")
    ref_before = _stash_ref(cwd)
    args = ["stash", "push"]
    if message:
        args.extend(["-m", message])
    result = run_git_sync(args, cwd=cwd)
    if result.ok:
        actually_stashed = _stash_ref(cwd) != ref_before
        return StepResult(step="stash", ok=True, details={"stashed": actually_stashed})
    return StepResult(step="stash", ok=False, error=result.stderr.strip())


def _exec_stash_pop(
    step: PlanStep, cwd: str | None, *, prior_results: list[StepResult] | None = None,
) -> StepResult:
    # Check if a prior stash step actually stashed anything
    for r in prior_results or []:
        if r.step == "stash" and not r.details.get("stashed", True):
            return StepResult(step="stash_pop", ok=True, details={"skipped": True})
    result = run_git_sync(["stash", "pop"], cwd=cwd)
    if result.ok:
        return StepResult(step="stash_pop", ok=True)
    return StepResult(step="stash_pop", ok=False, error=result.stderr.strip())


def _get_platform(cwd: str | None) -> Any:
    """Lazily resolve the platform adapter."""
    from jetsam.core.state import build_state
    from jetsam.platforms import get_platform

    state = build_state(cwd=cwd)
    return get_platform(state.platform, cwd=cwd)


def _exec_pr_create(step: PlanStep, cwd: str | None) -> StepResult:
    platform = _get_platform(cwd)
    if platform is None:
        return StepResult(step="pr_create", ok=False, error="No platform configured")

    title = step.params.get("title", "")
    base = step.params.get("base", "main")
    body = step.params.get("body", "")
    draft = step.params.get("draft", False)

    try:
        pr = platform.pr_create(title=title, body=body, base=base, draft=draft)
        return StepResult(
            step="pr_create",
            ok=True,
            details={"number": pr.number, "url": pr.url, "title": pr.title},
        )
    except Exception as e:
        return StepResult(step="pr_create", ok=False, error=str(e))


def _exec_pr_update(step: PlanStep, cwd: str | None) -> StepResult:
    # PR update is a no-op for now — pushing to the branch updates the PR
    number = step.params.get("number", 0)
    return StepResult(
        step="pr_update", ok=True, details={"number": number, "note": "PR updated via push"},
    )


def _exec_pr_merge(step: PlanStep, cwd: str | None) -> StepResult:
    platform = _get_platform(cwd)
    if platform is None:
        return StepResult(step="pr_merge", ok=False, error="No platform configured")

    strategy = step.params.get("strategy", "squash")
    delete_branch = step.params.get("delete_branch", True)
    pr_number = step.params.get("number")

    if pr_number is None:
        # Fall back to looking up by current branch
        from jetsam.core.state import build_state

        state = build_state(cwd=cwd)
        pr = platform.pr_for_branch(state.branch)
        if pr is None:
            return StepResult(step="pr_merge", ok=False, error="No PR found for current branch")
        pr_number = pr.number

    ok = platform.pr_merge(pr_number, strategy=strategy, delete_branch=delete_branch)
    if ok:
        return StepResult(
            step="pr_merge", ok=True, details={"number": pr_number, "strategy": strategy},
        )
    return StepResult(step="pr_merge", ok=False, error="Merge failed")


def _exec_checkout(step: PlanStep, cwd: str | None) -> StepResult:
    branch = step.params.get("branch", "")
    create = step.params.get("create", False)
    start_point = step.params.get("start_point")
    args = ["checkout"]
    if create:
        args.append("-b")
    args.append(branch)
    if start_point and create:
        args.append(start_point)

    result = run_git_sync(args, cwd=cwd)
    if result.ok:
        return StepResult(step="checkout", ok=True, details={"branch": branch})
    return StepResult(step="checkout", ok=False, error=result.stderr.strip())


def _exec_worktree_add(step: PlanStep, cwd: str | None) -> StepResult:
    branch = step.params.get("branch", "")
    base = step.params.get("base", "HEAD")

    # Determine worktree path from config
    from jetsam.config.manager import load_config
    from jetsam.core.state import build_state

    state = build_state(cwd=cwd)
    repo_root = state.repo_root or "."
    config = load_config(repo_root)
    import os

    wt_dir = os.path.join(repo_root, config.worktree_dir)
    wt_path = os.path.join(wt_dir, branch)

    args = ["worktree", "add", "-b", branch, wt_path, base]
    result = run_git_sync(args, cwd=cwd)
    if result.ok:
        # Set up shared paths (e.g. .env, node_modules)
        from jetsam.worktree.integration import setup_shared_paths

        shared = setup_shared_paths(repo_root, wt_path)
        return StepResult(
            step="worktree_add", ok=True,
            details={"branch": branch, "path": wt_path, "shared_paths": shared},
        )
    return StepResult(step="worktree_add", ok=False, error=result.stderr.strip())


def _exec_worktree_remove(step: PlanStep, cwd: str | None) -> StepResult:
    path = step.params.get("path", "")
    force = step.params.get("force", False)

    args = ["worktree", "remove", path]
    if force:
        args.append("--force")
    result = run_git_sync(args, cwd=cwd)
    if result.ok:
        return StepResult(step="worktree_remove", ok=True, details={"path": path})
    return StepResult(step="worktree_remove", ok=False, error=result.stderr.strip())


def _exec_branch_delete(step: PlanStep, cwd: str | None) -> StepResult:
    branch = step.params.get("branch", "")
    force = step.params.get("force", False)

    flag = "-D" if force else "-d"
    result = run_git_sync(["branch", flag, branch], cwd=cwd)
    if result.ok:
        return StepResult(step="branch_delete", ok=True, details={"branch": branch})
    return StepResult(step="branch_delete", ok=False, error=result.stderr.strip())


def _exec_remote_prune(step: PlanStep, cwd: str | None) -> StepResult:
    remote = step.params.get("remote", "origin")
    result = run_git_sync(["remote", "prune", remote], cwd=cwd)
    if result.ok:
        return StepResult(step="remote_prune", ok=True, details={"remote": remote})
    return StepResult(step="remote_prune", ok=False, error=result.stderr.strip())


def _exec_prune_merged_branches(step: PlanStep, cwd: str | None) -> StepResult:
    """Delete local branches whose upstream tracking branch is gone."""
    # List branches with gone upstream
    result = run_git_sync(
        ["branch", "-vv", "--format", "%(refname:short) %(upstream:track)"],
        cwd=cwd,
    )
    if not result.ok:
        return StepResult(step="prune_merged_branches", ok=False, error=result.stderr.strip())

    pruned: list[str] = []
    for line in result.stdout.strip().splitlines():
        parts = line.strip().split(" ", 1)
        if len(parts) == 2 and "[gone]" in parts[1]:
            branch_name = parts[0]
            del_result = run_git_sync(["branch", "-d", branch_name], cwd=cwd)
            if del_result.ok:
                pruned.append(branch_name)

    return StepResult(
        step="prune_merged_branches", ok=True,
        details={"pruned": pruned, "count": len(pruned)},
    )


def _alternates_hits(step: PlanStep, cwd: str | None) -> tuple[str | None, list[tuple[str, str]]]:
    from jetsam.worktree.integration import common_git_dir, find_alternates_into

    common = common_git_dir(cwd)
    if common is None:
        return None, []
    return common, find_alternates_into(
        step.params.get("admin_dir", ""), step.params.get("path"), common,
    )


def _exec_alternates_refuse(step: PlanStep, cwd: str | None) -> StepResult:
    """Always fails: the plan was built to refuse. Names the files found now
    (or at plan time, if they are gone since)."""
    _, hits = _alternates_hits(step, cwd)
    files = sorted({f for f, _ in hits}) or step.params.get("files", [])
    label = step.params.get("path") or step.params.get("admin_dir")
    return StepResult(
        step="alternates_refuse", ok=False,
        error=(
            f"Other worktrees borrow submodule objects from {label}. "
            f"These alternates files point into it: {', '.join(files)}. "
            "Re-run with repoint_alternates=True to point them at the primary store first."
        ),
        details={"files": files},
    )


def _exec_alternates_repoint(step: PlanStep, cwd: str | None) -> StepResult:
    from jetsam.worktree.integration import repoint_alternates

    common, hits = _alternates_hits(step, cwd)
    if common is None:
        return StepResult(step="alternates_repoint", ok=False,
                          error="could not find the common git dir")
    if hits:
        error = repoint_alternates(
            step.params.get("admin_dir", ""), step.params.get("path"), common, hits,
        )
        if error:
            return StepResult(step="alternates_repoint", ok=False, error=error)
    files = sorted({f for f, _ in hits})
    return StepResult(step="alternates_repoint", ok=True, details={"repointed": files})


def _exec_worktree_prune(step: PlanStep, cwd: str | None) -> StepResult:
    # Backstop for the plan TTL: refuse if a borrow appeared since planning.
    from jetsam.worktree.integration import (
        common_git_dir,
        find_alternates_into,
        stale_worktree_admin_dirs,
    )

    common = common_git_dir(cwd)
    if common:
        for admin_dir, path in stale_worktree_admin_dirs(common):
            hits = find_alternates_into(admin_dir, path, common)
            if hits:
                files = ", ".join(sorted({f for f, _ in hits}))
                return StepResult(
                    step="worktree_prune", ok=False,
                    error=f"Other worktrees borrow submodule objects from {path or admin_dir}: "
                          f"{files}. Re-plan tidy.",
                )
    result = run_git_sync(["worktree", "prune"], cwd=cwd)
    if result.ok:
        return StepResult(step="worktree_prune", ok=True)
    return StepResult(step="worktree_prune", ok=False, error=result.stderr.strip())


def _exec_tag_create(step: PlanStep, cwd: str | None) -> StepResult:
    tag = step.params.get("tag", "")
    message = step.params.get("message")
    annotate = step.params.get("annotate", True)
    target = step.params.get("target")

    args = ["tag"]
    if annotate:
        args.extend(["-a", tag, "-m", message or tag])
    else:
        args.append(tag)
    if target:
        args.append(target)

    result = run_git_sync(args, cwd=cwd)
    if result.ok:
        return StepResult(step="tag_create", ok=True, details={"tag": tag})
    return StepResult(step="tag_create", ok=False, error=result.stderr.strip())


def _exec_tag_delete(step: PlanStep, cwd: str | None) -> StepResult:
    tag = step.params.get("tag", "")
    result = run_git_sync(["tag", "-d", tag], cwd=cwd)
    if result.ok:
        return StepResult(step="tag_delete", ok=True, details={"tag": tag})
    return StepResult(step="tag_delete", ok=False, error=result.stderr.strip())


def _exec_push_tag(step: PlanStep, cwd: str | None) -> StepResult:
    tag = step.params.get("tag", "")
    remote = step.params.get("remote", "origin")
    result = run_git_sync(["push", remote, tag], cwd=cwd)
    if result.ok:
        return StepResult(step="push_tag", ok=True, details={"tag": tag, "remote": remote})
    return StepResult(step="push_tag", ok=False, error=result.stderr.strip())


def _exec_push_tag_delete(step: PlanStep, cwd: str | None) -> StepResult:
    tag = step.params.get("tag", "")
    remote = step.params.get("remote", "origin")
    result = run_git_sync(["push", remote, f":refs/tags/{tag}"], cwd=cwd)
    if result.ok:
        return StepResult(step="push_tag_delete", ok=True, details={"tag": tag, "remote": remote})
    return StepResult(step="push_tag_delete", ok=False, error=result.stderr.strip())


def _exec_release_create(step: PlanStep, cwd: str | None) -> StepResult:
    platform = _get_platform(cwd)
    if platform is None:
        return StepResult(step="release_create", ok=False, error="No platform configured")

    tag = step.params.get("tag", "")
    title = step.params.get("title", tag)
    notes = step.params.get("notes", "")
    draft = step.params.get("draft", False)

    try:
        result = platform.release_create(tag=tag, title=title, notes=notes, draft=draft)
        return StepResult(
            step="release_create", ok=True,
            details={"tag": result["tag"], "url": result.get("url", "")},
        )
    except Exception as e:
        return StepResult(step="release_create", ok=False, error=str(e))


_STEP_EXECUTORS: dict[str, Callable[..., StepResult]] = {
    "stage": _exec_stage,
    "commit": _exec_commit,
    "push": _exec_push,
    "fetch": _exec_fetch,
    "rebase": _exec_rebase,
    "merge": _exec_merge,
    "stash": _exec_stash,
    "stash_pop": _exec_stash_pop,
    "pr_create": _exec_pr_create,
    "pr_update": _exec_pr_update,
    "pr_merge": _exec_pr_merge,
    "checkout": _exec_checkout,
    "worktree_add": _exec_worktree_add,
    "worktree_remove": _exec_worktree_remove,
    "branch_delete": _exec_branch_delete,
    "remote_prune": _exec_remote_prune,
    "prune_merged_branches": _exec_prune_merged_branches,
    "worktree_prune": _exec_worktree_prune,
    "alternates_refuse": _exec_alternates_refuse,
    "alternates_repoint": _exec_alternates_repoint,
    "tag_create": _exec_tag_create,
    "tag_delete": _exec_tag_delete,
    "push_tag": _exec_push_tag,
    "push_tag_delete": _exec_push_tag_delete,
    "release_create": _exec_release_create,
}

# Steps whose executors accept prior_results kwarg (see _execute_step).
_STEPS_NEEDING_PRIOR: set[str] = {"stash_pop"}
