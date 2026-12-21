"""Plan generation from state + intent."""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass, field
from typing import Any

from jetsam.config.manager import JetsamConfig, load_config
from jetsam.core.state import RepoState
from jetsam.git.wrapper import run_git_sync


def _signing_required_check(state: RepoState, op: str) -> list[str]:
    """If runtime.signing_required is set, fail fast if gpg signing is off.

    Returns a single warning string if signing is required but not
    configured in the repo, else an empty list. Callers should refuse
    to add any execution steps when this returns non-empty.
    """
    from jetsam.config.runtime import get_runtime
    if not get_runtime().signing_required:
        return []
    result = run_git_sync(
        ["config", "--get", "commit.gpgsign"], cwd=state.repo_root,
    )
    val = result.stdout.strip().lower() if result.ok else ""
    if val in ("true", "1", "yes"):
        return []
    return [
        f"Refusing to plan {op}: runtime config signing_required is set, "
        f"but commit.gpgsign is not enabled in this repo "
        f"(got {val!r}). Set `git config commit.gpgsign true` or unset "
        f"signing_required via `config(set={{'signing_required': false}})`."
    ]


@dataclass
class PlanStep:
    """A single step in a plan."""

    action: str  # "stage", "commit", "push", "pr_create", "pr_update", "fetch", "rebase", etc.
    params: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"action": self.action, **self.params}


@dataclass
class Plan:
    """A mutable execution plan."""

    plan_id: str
    verb: str  # "save", "ship", "sync", etc.
    steps: list[PlanStep]
    state_hash: str
    scope: list[str] | None = None  # files this plan touches
    exclude_remote_tracking: bool = False  # if True, hash ignores ahead/behind
    warnings: list[str] = field(default_factory=list)
    params: dict[str, Any] = field(default_factory=dict)
    repo_root: str = ""  # repo the plan was built for; confirm validates/executes here
    error: str | None = None  # the request cannot be met; never stored or serialized
    # Stored for modify_plan, not serialized: staged renames (new -> old) and cwd.
    renames: dict[str, str] = field(default_factory=dict)
    prefix: str = ""

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "plan_id": self.plan_id,
            "verb": self.verb,
            "steps": [s.to_dict() for s in self.steps],
            "warnings": self.warnings,
            "params": self.params,
            "scope": self.scope,
            "state_hash": self.state_hash,
        }
        if self.exclude_remote_tracking:
            d["exclude_remote_tracking"] = True
        return d


def plan_save(
    state: RepoState,
    plan_id: str,
    message: str | None = None,
    include: str | list[str] | None = None,
    exclude: str | None = None,
    files: list[str] | None = None,
    config: JetsamConfig | None = None,
) -> Plan:
    """Generate a plan for the 'save' verb (stage + commit).

    files=None auto-stages modified tracked files (minus config noise_paths);
    files=[] stages nothing.
    """
    if config is None:
        config = load_config(state.repo_root)

    # Fail fast if signing is required but commit.gpgsign isn't set.
    signing_warnings = _signing_required_check(state, "save")
    if signing_warnings:
        return Plan(
            plan_id=plan_id, verb="save", steps=[],
            repo_root=state.repo_root, state_hash=state.compute_hash(),
            warnings=signing_warnings,
            params={"message": message, "include": include, "exclude": exclude, "files": files},
        )

    # Determine which files to stage
    target_files = _resolve_files(state, include, exclude, files, noise_paths=config.noise_paths)
    stage_files, commit_files, error = _scope_commit(state, target_files, include, exclude, files)
    warnings: list[str] = []

    if error or not commit_files:
        warnings.append(error or "No files to stage or commit")
        return Plan(
            plan_id=plan_id,
            verb="save",
            steps=[],
            repo_root=state.repo_root, state_hash=state.compute_hash(),
            warnings=warnings,
            error=error,
            params={"message": message, "include": include, "exclude": exclude, "files": files},
        )

    # Determine commit message
    if not message:
        message = _generate_message_heuristic(target_files)

    steps: list[PlanStep] = []

    if stage_files:
        steps.append(PlanStep(action="stage", params={"files": stage_files}))

    steps.append(
        PlanStep(
            action="commit",
            params={
                "message": message,
                "file_count": len(commit_files),
                # Explicit pathspec so the commit is scoped to the plan's files
                # (issue #19); see _exec_commit.
                "files": commit_files,
            },
        )
    )

    # Auto-push if configured (but not on default branch)
    if config.auto_push and state.branch != state.default_branch:
        steps.append(
            PlanStep(
                action="push",
                params={
                    "branch": state.branch,
                    "remote": "origin",
                    "set_upstream": state.upstream is None,
                },
            )
        )

    scope = target_files or commit_files

    return Plan(
        plan_id=plan_id,
        verb="save",
        steps=steps,
        repo_root=state.repo_root, state_hash=state.compute_hash(scope=scope),
        scope=scope,
        warnings=warnings,
        params={"message": message, "include": include, "exclude": exclude, "files": files},
        renames=state.renames, prefix=state.prefix,
    )


def plan_sync(
    state: RepoState,
    plan_id: str,
    strategy: str | None = None,
    force_with_lease: bool = False,
    force: bool = False,
) -> Plan:
    """Generate a plan for the 'sync' verb (fetch + rebase/merge + push)."""
    # Allowlist the sync strategy at plan-build time (mirrors the CLI's
    # click.Choice). An out-of-set value is rejected, never coerced — the
    # previous behavior silently fell back to "merge" (issue #19 follow-up).
    from jetsam.config.runtime import SYNC_STRATEGIES

    if strategy is not None and strategy not in SYNC_STRATEGIES:
        raise ValueError(
            f"invalid sync strategy {strategy!r}; expected one of {SYNC_STRATEGIES}"
        )

    steps: list[PlanStep] = []
    warnings: list[str] = []

    is_default = state.branch == state.default_branch
    if is_default and (force_with_lease or force):
        warnings.append(
            f"Warning: force pushing to default branch ({state.default_branch}) is dangerous"
        )
    if force_with_lease:
        warnings.append("Force push with lease enabled (--force-with-lease)")
    elif force:
        warnings.append("Force push enabled (--force)")

    needs_stash = bool(state.staged or state.unstaged)

    if needs_stash:
        warnings.append("Working tree is dirty — changes will be stashed during sync")
        steps.append(PlanStep(action="stash", params={"message": "jetsam sync auto-stash"}))

    # Fast path: default branch, ahead only, clean tree,
    # no explicit strategy, and no force options.
    fast_path = (
        is_default and state.ahead > 0 and state.behind == 0
        and not needs_stash and strategy is None and not (force_with_lease or force)
    )
    if fast_path:
        steps.append(
            PlanStep(
                action="push",
                params={
                    "branch": state.branch,
                    "remote": "origin",
                    "set_upstream": state.upstream is None,
                },
            )
        )
        return Plan(
            plan_id=plan_id,
            verb="sync",
            steps=steps,
            repo_root=state.repo_root, state_hash=state.compute_hash(exclude_remote_tracking=True),
            exclude_remote_tracking=True,
            warnings=warnings,
            params={"strategy": strategy, "force_with_lease": force_with_lease, "force": force},
        )

    # Fetch
    steps.append(PlanStep(action="fetch", params={"remote": "origin"}))
    # Strategy precedence: explicit > runtime config > branch-based default.
    # default_sync_strategy applies to feature branches; default branch
    # always uses merge (rebasing on a publicly-pushed default branch is
    # almost always wrong).
    if strategy is None:
        from jetsam.config.runtime import get_runtime
        runtime_strategy = get_runtime().default_sync_strategy
        actual_strategy = "merge" if is_default else runtime_strategy
    else:
        actual_strategy = strategy

    if state.upstream:
        if actual_strategy == "rebase":
            steps.append(
                PlanStep(action="rebase", params={"onto": state.upstream})
            )
        else:
            steps.append(
                PlanStep(action="merge", params={"from": state.upstream})
            )
    elif not is_default:
        # No upstream, rebase onto default
        default_remote = f"origin/{state.default_branch}"
        if actual_strategy == "rebase":
            steps.append(
                PlanStep(action="rebase", params={"onto": default_remote})
            )
        else:
            steps.append(
                PlanStep(action="merge", params={"from": default_remote})
            )

    # Push if there are local commits or after rebase or if force push requested
    if state.ahead > 0 or not is_default or force_with_lease or force:
        push_params: dict[str, Any] = {
            "branch": state.branch,
            "remote": "origin",
            "set_upstream": state.upstream is None,
        }
        if force_with_lease:
            push_params["force_with_lease"] = True
        elif force:
            push_params["force"] = True
        steps.append(PlanStep(action="push", params=push_params))

    if needs_stash:
        steps.append(PlanStep(action="stash_pop"))

    return Plan(
        plan_id=plan_id,
        verb="sync",
        steps=steps,
        repo_root=state.repo_root, state_hash=state.compute_hash(exclude_remote_tracking=True),
        exclude_remote_tracking=True,
        warnings=warnings,
        params={"strategy": strategy, "force_with_lease": force_with_lease, "force": force},
    )


def plan_ship(
    state: RepoState,
    plan_id: str,
    message: str | None = None,
    include: str | list[str] | None = None,
    exclude: str | None = None,
    files: list[str] | None = None,
    to: str | None = None,
    open_pr: bool | None = None,
    merge: bool | None = None,
    draft: bool | None = None,
    config: JetsamConfig | None = None,
    force_with_lease: bool = False,
    force: bool = False,
) -> Plan:
    """Generate a plan for the 'ship' verb (stage + commit + push + PR).

    files=None auto-stages modified tracked files; files=[] stages nothing, so
    an already-committed branch ships as push + PR only.
    """
    if config is None:
        config = load_config(state.repo_root)

    signing_warnings = _signing_required_check(state, "ship")
    if signing_warnings:
        return Plan(
            plan_id=plan_id, verb="ship", steps=[],
            repo_root=state.repo_root, state_hash=state.compute_hash(),
            warnings=signing_warnings,
            params={
                "message": message,
                "include": include,
                "exclude": exclude,
                "files": files,
                "force_with_lease": force_with_lease,
                "force": force,
            },
        )

    # Resolve defaults from config when not explicitly set
    if open_pr is None and merge is None:
        if config.ship_default == "merge":
            open_pr = True
            merge = True
        else:
            open_pr = True
            merge = False
    else:
        if open_pr is None:
            open_pr = True
        if merge is None:
            merge = False

    if draft is None:
        draft = config.pr_draft

    steps: list[PlanStep] = []
    warnings: list[str] = []
    target_branch = to or state.default_branch

    if force_with_lease:
        warnings.append("Force push with lease enabled (--force-with-lease)")
    elif force:
        warnings.append("Force push enabled (--force)")

    # Stage files
    target_files = _resolve_files(state, include, exclude, files, noise_paths=config.noise_paths)
    stage_files, commit_files, error = _scope_commit(state, target_files, include, exclude, files)
    if error:
        return Plan(
            plan_id=plan_id, verb="ship", steps=[],
            repo_root=state.repo_root, state_hash=state.compute_hash(),
            warnings=[*warnings, error], error=error,
            params={"message": message, "include": include, "exclude": exclude, "files": files},
        )
    if stage_files:
        steps.append(PlanStep(action="stage", params={"files": stage_files}))

    # Commit — only if there's something to commit
    has_something_to_commit = bool(commit_files)
    if has_something_to_commit:
        if not message:
            message = _generate_message_heuristic(commit_files)
        steps.append(
            PlanStep(
                action="commit",
                params={
                    "message": message,
                    "file_count": len(commit_files),
                    # Explicit pathspec so the commit is scoped to the plan's
                    # files (issue #19); see _exec_commit.
                    "files": commit_files,
                },
            )
        )
    elif not message:
        message = ""

    # Push — if there are commits to push or we just committed or force requested. A branch
    # with no upstream reports ahead=0 (nothing to count against), so it
    # must push regardless — otherwise ship(files=[]) on a fresh branch
    # plans pr_create against a branch the remote has never seen.
    if (
        has_something_to_commit
        or state.ahead > 0
        or state.upstream is None
        or force_with_lease
        or force
    ):
        push_params: dict[str, Any] = {
            "branch": state.branch,
            "remote": "origin",
            "set_upstream": state.upstream is None,
        }
        if force_with_lease:
            push_params["force_with_lease"] = True
        elif force:
            push_params["force"] = True
        steps.append(
            PlanStep(
                action="push",
                params=push_params,
            )
        )

    # PR
    if open_pr:
        if state.pr:
            steps.append(
                PlanStep(
                    action="pr_update",
                    params={"number": state.pr.number},
                )
            )
        else:
            steps.append(
                PlanStep(
                    action="pr_create",
                    params={
                        "title": message or state.branch,
                        "base": target_branch,
                        "draft": draft,
                    },
                )
            )

    # Merge
    if merge:
        if state.branch == target_branch:
            warnings.append("Cannot merge branch into itself")
        else:
            steps.append(
                PlanStep(
                    action="pr_merge",
                    params={
                        "base": target_branch,
                        "strategy": config.merge_strategy,
                    },
                )
            )

    if not steps:
        warnings.append("Nothing to commit or push")

    # Warnings
    if state.behind > 0:
        warnings.append(
            f"Branch is {state.behind} commits behind {state.upstream or state.default_branch}"
        )

    scope = target_files or commit_files
    return Plan(
        plan_id=plan_id,
        verb="ship",
        steps=steps,
        repo_root=state.repo_root, state_hash=state.compute_hash(scope=scope),
        scope=scope,
        warnings=warnings,
        params={
            "message": message,
            "include": include,
            "exclude": exclude,
            "files": files,
            "to": to,
            "open_pr": open_pr,
            "merge": merge,
            "draft": draft,
        },
        renames=state.renames, prefix=state.prefix,
    )


def plan_switch(
    state: RepoState,
    plan_id: str,
    branch: str,
    create: bool = False,
) -> Plan:
    """Generate a plan for the 'switch' verb (stash-aware branch switch)."""
    steps: list[PlanStep] = []
    warnings: list[str] = []

    # `git stash push` (as jetsam invokes it, without -u) only captures
    # tracked changes; untracked files are left in place by both stash and
    # checkout. Only plan (and claim) a stash when there is tracked dirt, so
    # the warning is truthful for untracked-only trees (issue #19).
    tracked_dirty = state.dirty and bool(state.staged or state.unstaged)

    if tracked_dirty:
        msg = f"jetsam switch from {state.branch}"
        steps.append(PlanStep(action="stash", params={"message": msg}))

    steps.append(PlanStep(action="checkout", params={"branch": branch, "create": create}))

    if tracked_dirty:
        steps.append(PlanStep(action="stash_pop"))
        warnings.append("Tracked changes will be stashed and restored on the target branch")
    elif state.dirty and state.untracked:
        warnings.append(
            "Untracked files present — they are not stashed and stay in the "
            "working tree (no data-loss risk)"
        )

    return Plan(
        plan_id=plan_id,
        verb="switch",
        steps=steps,
        repo_root=state.repo_root, state_hash=state.compute_hash(),
        warnings=warnings,
        params={"branch": branch, "create": create},
    )


def plan_start(
    state: RepoState,
    plan_id: str,
    target: str,
    issue_title: str | None = None,
    branch_prefix: str | None = None,
    worktree: bool | None = None,
    base: str | None = None,
    config: JetsamConfig | None = None,
) -> Plan:
    """Generate a plan for the 'start' verb (begin work on issue/feature).

    Args:
        target: Issue number (e.g. "42") or branch name (e.g. "fix-parser").
        issue_title: Title of the issue (for slug generation if target is numeric).
        branch_prefix: Optional prefix for branch names (e.g. "feature/").
            None means use config default; "" means no prefix.
        worktree: If True, create a worktree instead of switching branches.
            None means use config default.
        base: Base branch to create from (default: default_branch).
    """
    if config is None:
        config = load_config(state.repo_root)

    # Resolve branch_prefix: explicit (including "") > config
    if branch_prefix is None:
        branch_prefix = config.branch_prefix

    # Resolve worktree: explicit bool > config
    if worktree is None:
        worktree = config.worktree == "always"

    steps: list[PlanStep] = []
    warnings: list[str] = []
    actual_base = base or state.default_branch

    # Determine branch name
    if target.isdigit():
        issue_num = int(target)
        if issue_title:
            slug = _slugify(issue_title)
            branch_name = f"{issue_num}-{slug}"
        else:
            branch_name = f"issue-{issue_num}"
    else:
        branch_name = target

    # Apply branch prefix
    if branch_prefix and not branch_name.startswith(branch_prefix):
        branch_name = f"{branch_prefix}{branch_name}"

    if worktree:
        steps.append(PlanStep(
            action="worktree_add",
            params={"branch": branch_name, "base": actual_base},
        ))
    else:
        # See plan_switch: `git stash push` (no -u) does not capture untracked
        # files, so only plan/claim a stash when there is tracked dirt.
        tracked_dirty = state.dirty and bool(state.staged or state.unstaged)

        if tracked_dirty:
            warnings.append("Tracked changes will be stashed and restored before switching")
            steps.append(PlanStep(
                action="stash",
                params={"message": f"jetsam start: stash before {branch_name}"},
            ))
        elif state.dirty and state.untracked:
            warnings.append(
                "Untracked files present — they are not stashed and stay in the "
                "working tree (no data-loss risk)"
            )

        steps.append(PlanStep(
            action="checkout",
            params={"branch": branch_name, "create": True, "start_point": actual_base},
        ))

        if tracked_dirty:
            steps.append(PlanStep(action="stash_pop"))

    return Plan(
        plan_id=plan_id,
        verb="start",
        steps=steps,
        repo_root=state.repo_root, state_hash=state.compute_hash(),
        warnings=warnings,
        params={
            "target": target,
            "branch": branch_name,
            "base": actual_base,
            "worktree": worktree,
        },
    )


def _alternates_guard_steps(
    common: str,
    targets: list[tuple[str, str | None]],
    repoint: bool,
) -> tuple[list[PlanStep], list[str]]:
    """Plan steps that refuse (or repoint) before a worktree's git dir is deleted.

    ``targets`` are (admin dir, worktree folder) pairs about to be removed or
    pruned. For each one that another worktree's submodule store borrows
    objects from (objects/info/alternates), return a first step that refuses,
    or with ``repoint`` one that repoints to the primary store, plus warnings
    that name each file so the caller sees them before confirm().
    """
    from jetsam.worktree.integration import find_alternates_into

    steps: list[PlanStep] = []
    warnings: list[str] = []
    for admin_dir, path in targets:
        hits = find_alternates_into(admin_dir, path, common)
        if not hits:
            continue
        files = sorted({f for f, _ in hits})
        label = path or admin_dir
        params = {"admin_dir": admin_dir, "path": path, "files": files}
        if repoint:
            steps.append(PlanStep(action="alternates_repoint", params=params))
            warnings.append(
                f"Will repoint submodule alternates that borrow from {label} "
                f"to the primary store first: {', '.join(files)}"
            )
        else:
            steps.append(PlanStep(action="alternates_refuse", params=params))
            warnings.append(
                f"Refusing: other worktrees borrow submodule objects from {label}. "
                f"These alternates files point into it: {', '.join(files)}. "
                "Re-run with repoint_alternates=True to point them at the "
                "primary store first."
            )
    return steps, warnings


def plan_finish(
    state: RepoState,
    plan_id: str,
    strategy: str | None = None,
    no_delete: bool | None = None,
    worktree_path: str | None = None,
    config: JetsamConfig | None = None,
    repoint_alternates: bool = False,
) -> Plan:
    """Generate a plan for the 'finish' verb (merge PR, clean up branch).

    Args:
        strategy: Merge strategy ("squash", "merge", "rebase"). None means use config.
        no_delete: Skip branch deletion. None means use config.delete_on_merge.
        worktree_path: If in a worktree, path to remove.
        repoint_alternates: If other worktrees' submodules borrow objects from
            worktree_path, repoint them to the primary store first instead of
            refusing.
    """
    if config is None:
        config = load_config(state.repo_root)

    # Resolve defaults from config
    if strategy is None:
        strategy = config.merge_strategy
    if no_delete is None:
        no_delete = not config.delete_on_merge

    # Allowlist the merge strategy at plan-build time so an injected value
    # (e.g. "admin" -> `gh pr merge --admin`) is rejected before it is stored in
    # a plan, never coerced (GHSA-w893-5jfc-rwq9). The platform layer applies the
    # same check as a backstop.
    from jetsam.platforms.base import MERGE_STRATEGIES

    if strategy not in MERGE_STRATEGIES:
        raise ValueError(
            f"invalid merge strategy {strategy!r}; expected one of {MERGE_STRATEGIES}"
        )

    steps: list[PlanStep] = []
    warnings: list[str] = []

    if state.branch == state.default_branch:
        warnings.append("Already on default branch — nothing to finish")
        return Plan(
            plan_id=plan_id,
            verb="finish",
            steps=[],
            repo_root=state.repo_root, state_hash=state.compute_hash(exclude_remote_tracking=True),
            exclude_remote_tracking=True,
            warnings=warnings,
            params={"strategy": strategy, "no_delete": no_delete},
        )

    if state.dirty:
        warnings.append("Working tree has uncommitted changes")

    # Before pr_merge: refuse (or repoint) if other trees borrow objects
    # from the worktree that this plan removes.
    if worktree_path:
        from jetsam.worktree.integration import common_git_dir, worktree_admin_dir

        common = common_git_dir(state.repo_root)
        admin_dir = worktree_admin_dir(worktree_path, common) if common else None
        if common and admin_dir:
            guard_steps, guard_warnings = _alternates_guard_steps(
                common, [(admin_dir, worktree_path)], repoint_alternates,
            )
            steps.extend(guard_steps)
            warnings.extend(guard_warnings)

    # Merge the PR if one exists. state.pr is only populated when the caller
    # ran attach_open_pr() — build_state() alone always leaves it None.
    if state.pr:
        steps.append(PlanStep(
            action="pr_merge",
            params={
                "number": state.pr.number,
                "strategy": strategy,
                "delete_branch": not no_delete,
            },
        ))
    else:
        warnings.append(
            f"No open PR for '{state.branch}' — nothing to merge, "
            "planning local cleanup only"
        )

    # Switch back to default branch
    if worktree_path:
        steps.append(PlanStep(
            action="worktree_remove",
            params={"path": worktree_path},
        ))
    else:
        steps.append(PlanStep(
            action="checkout",
            params={"branch": state.default_branch},
        ))

    # Fetch to update refs after merge
    steps.append(PlanStep(action="fetch", params={"remote": "origin"}))

    # Delete branch locally (if not already deleted by merge)
    if not no_delete and not (state.pr and not worktree_path):
        # Only add explicit delete if pr_merge didn't handle it
        steps.append(PlanStep(
            action="branch_delete",
            params={"branch": state.branch},
        ))

    return Plan(
        plan_id=plan_id,
        verb="finish",
        steps=steps,
        repo_root=state.repo_root, state_hash=state.compute_hash(exclude_remote_tracking=True),
        exclude_remote_tracking=True,
        warnings=warnings,
        params={
            "branch": state.branch,
            "strategy": strategy,
            "no_delete": no_delete,
        },
    )


def plan_release(
    state: RepoState,
    plan_id: str,
    tag: str,
    title: str | None = None,
    notes: str = "",
    draft: bool = False,
) -> Plan:
    """Generate a plan for the 'release' verb (tag + push tag + create release).

    Args:
        tag: Tag name (e.g. "v0.1.0").
        title: Release title (defaults to tag).
        notes: Release notes text.
        draft: Create as a draft release.
    """
    signing_warnings = _signing_required_check(state, "release")
    if signing_warnings:
        return Plan(
            plan_id=plan_id, verb="release", steps=[],
            repo_root=state.repo_root, state_hash=state.compute_hash(),
            warnings=signing_warnings,
            params={"tag": tag, "title": title, "notes": notes, "draft": draft},
        )

    steps: list[PlanStep] = []
    warnings: list[str] = []
    actual_title = title or tag

    if state.dirty:
        warnings.append("Working tree has uncommitted changes")

    if state.branch != state.default_branch:
        warnings.append(f"Not on default branch ({state.default_branch})")

    # Check if tag already exists
    from jetsam.git.wrapper import run_git_sync

    tag_check = run_git_sync(["tag", "-l", tag], cwd=state.repo_root)
    if tag_check.ok and tag_check.stdout.strip():
        warnings.append(f"Tag {tag} already exists")
    else:
        steps.append(PlanStep(
            action="tag_create",
            params={"tag": tag, "message": actual_title},
        ))

    steps.append(PlanStep(
        action="push_tag",
        params={"tag": tag, "remote": "origin"},
    ))

    steps.append(PlanStep(
        action="release_create",
        params={"tag": tag, "title": actual_title, "notes": notes, "draft": draft},
    ))

    return Plan(
        plan_id=plan_id,
        verb="release",
        steps=steps,
        # release tags/pushes; a background fetch may shift ahead/behind
        # between plan and confirm, so ignore remote-tracking like sync/finish.
        repo_root=state.repo_root,
        state_hash=state.compute_hash(exclude_remote_tracking=True),
        exclude_remote_tracking=True,
        warnings=warnings,
        params={"tag": tag, "title": actual_title, "notes": notes, "draft": draft},
    )


def plan_tag(
    state: RepoState,
    plan_id: str,
    action: str,  # "create", "delete", "push"
    tag: str,
    message: str | None = None,
    annotate: bool = True,
    push: bool = False,
    remote: str = "origin",
    target: str | None = None,
) -> Plan:
    """Generate a plan for the 'tag' verb (create, delete, push tag).

    Args:
        state: Active repository state.
        plan_id: Unique ID for the plan.
        action: One of 'create', 'delete', 'push'.
        tag: Tag name (e.g. "v1.0.0").
        message: Optional tag annotation message.
        annotate: If True, creates an annotated tag (-a). If False, lightweight.
        push: If True with create/delete, also pushes/deletes tag on remote.
        remote: Remote name (default "origin").
        target: Optional specific commit/ref to tag.
    """
    from jetsam.git.wrapper import run_git_sync

    steps: list[PlanStep] = []
    warnings: list[str] = []

    if action == "create":
        tag_check = run_git_sync(["tag", "-l", tag], cwd=state.repo_root)
        if tag_check.ok and tag_check.stdout.strip():
            warnings.append(f"Tag {tag} already exists")
        steps.append(
            PlanStep(
                action="tag_create",
                params={
                    "tag": tag,
                    "message": message or tag,
                    "annotate": annotate,
                    "target": target,
                },
            )
        )
        if push:
            steps.append(PlanStep(action="push_tag", params={"tag": tag, "remote": remote}))

    elif action == "delete":
        steps.append(PlanStep(action="tag_delete", params={"tag": tag}))
        if push:
            steps.append(PlanStep(action="push_tag_delete", params={"tag": tag, "remote": remote}))

    elif action == "push":
        steps.append(PlanStep(action="push_tag", params={"tag": tag, "remote": remote}))

    else:
        raise ValueError(f"Invalid tag action: {action!r}; expected 'create', 'delete', or 'push'")

    return Plan(
        plan_id=plan_id,
        verb="tag",
        steps=steps,
        repo_root=state.repo_root,
        state_hash=state.compute_hash(exclude_remote_tracking=True),
        exclude_remote_tracking=True,
        warnings=warnings,
        params={
            "action": action,
            "tag": tag,
            "message": message,
            "annotate": annotate,
            "push": push,
            "remote": remote,
            "target": target,
        },
    )


def plan_tidy(
    state: RepoState,
    plan_id: str,
    repoint_alternates: bool = False,
) -> Plan:
    """Generate a plan for the 'tidy' verb (prune merged branches + remotes).

    Args:
        repoint_alternates: If a stale worktree that ``git worktree prune``
            would delete lends submodule objects to another worktree, repoint
            the borrowers to the primary store first instead of refusing.
    """
    steps: list[PlanStep] = []
    warnings: list[str] = []

    # First: refuse (or repoint) if pruning would delete a lender store.
    if state.worktree is not None:
        from jetsam.worktree.integration import common_git_dir, stale_worktree_admin_dirs

        common = common_git_dir(state.repo_root)
        if common:
            guard_steps, guard_warnings = _alternates_guard_steps(
                common, stale_worktree_admin_dirs(common), repoint_alternates,
            )
            steps.extend(guard_steps)
            warnings.extend(guard_warnings)

    # Prune stale remote-tracking refs
    steps.append(PlanStep(
        action="remote_prune",
        params={"remote": "origin"},
    ))

    # Prune local branches whose upstream is gone
    steps.append(PlanStep(action="prune_merged_branches"))

    # Prune stale worktree refs
    if state.worktree is not None:
        steps.append(PlanStep(action="worktree_prune"))

    return Plan(
        plan_id=plan_id,
        verb="tidy",
        steps=steps,
        # tidy prunes remote-tracking refs; ahead/behind may shift via fetch
        # between plan and confirm, so ignore remote-tracking like sync/finish.
        repo_root=state.repo_root, state_hash=state.compute_hash(exclude_remote_tracking=True),
        exclude_remote_tracking=True,
        warnings=warnings,
        params={},
    )


def _slugify(text: str, max_length: int = 50) -> str:
    """Convert text to a branch-name-safe slug.

    Examples:
        "Fix parser bug" -> "fix-parser-bug"
        "Add  feature!! (important)" -> "add-feature-important"
    """
    text = text.lower()
    text = re.sub(r"[^a-z0-9\s-]", "", text)
    text = re.sub(r"[\s_]+", "-", text)
    text = re.sub(r"-+", "-", text)
    text = text.strip("-")
    if len(text) > max_length:
        # Truncate at word boundary
        text = text[:max_length].rsplit("-", 1)[0]
    return text


def _is_noise(path: str, patterns: list[str]) -> bool:
    """True if `path` matches a noise pattern: a glob (``*.sqlite``) or a
    directory name/prefix (``.kibitzer`` matches anything under it, at any depth)."""
    padded = "/" + path + "/"
    for p in patterns:
        if fnmatch.fnmatch(path, p):
            return True
        seg = p.strip("/")
        if seg and "/" + seg + "/" in padded:
            return True
    return False


def _patterns(include: str | list[str] | None) -> list[str]:
    """`include` as a list of glob patterns; empty strings are dropped."""
    given = [include] if isinstance(include, str) else include or []
    return [p for p in given if p]


def _resolve_files(
    state: RepoState,
    include: str | list[str] | None = None,
    exclude: str | None = None,
    files: list[str] | None = None,
    noise_paths: list[str] | None = None,
) -> list[str]:
    """Resolve which files to stage based on include/exclude/files patterns.

    `files` carries two distinct sentinels:
      * ``None`` (default) — no preference; auto-detect modified tracked files.
      * ``[]`` — explicitly stage nothing (e.g. ``ship(files=[])`` = push + PR only).
    `noise_paths` are agent/tool runtime artifacts the auto-detect path never
    sweeps; they have no effect when `files` is given explicitly.
    """
    if files is not None:
        if exclude:
            return [f for f in files if not fnmatch.fnmatch(f, exclude)]
        return files

    # Pool of candidates: unstaged + untracked (staged are already staged)
    candidates = state.unstaged + state.untracked

    patterns = _patterns(include)
    if patterns:
        candidates = [f for f in candidates if any(fnmatch.fnmatch(f, p) for p in patterns)]

    if exclude:
        candidates = [f for f in candidates if not fnmatch.fnmatch(f, exclude)]

    # If no include pattern, default to modified tracked files only (not untracked)
    if not patterns:
        candidates = [f for f in candidates if f in state.unstaged]

    # Never auto-stage agent/tool runtime churn (.kibitzer/, .jetsam/, *.sqlite …)
    if noise_paths:
        candidates = [f for f in candidates if not _is_noise(f, noise_paths)]

    return candidates


_PATHSPEC_VARIABLES = (
    "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS",
    "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS",
)


def _locate(root: str, prefix: str, path: str) -> tuple[str, bool]:
    """`path` relative to the repository root, and whether it passes through a link.

    Symlinks that lead to the work tree are resolved, so a repository reached
    through a linked path works. A symlink inside the work tree is not: the
    name stays as written and the flag is True. The last component is never
    followed, so a symlink file is still the link.
    """
    root = os.path.realpath(root)
    *parents, name = os.path.join(root, prefix, path).split("/")
    current, linked = "/", False
    for part in parents:
        step = os.path.join(current, part)
        inside = current == root or current.startswith(root + os.sep)
        linked = linked or (inside and os.path.islink(step))
        current = step if linked else os.path.realpath(step)
    return os.path.relpath(os.path.join(current, name), root), linked


def root_relative(root: str, prefix: str, path: str) -> str:
    """`path` (absolute, or relative to `prefix`) relative to the repository root."""
    return _locate(root, prefix, path)[0]


def _scope_commit(
    state: RepoState,
    target_files: list[str],
    include: str | list[str] | None,
    exclude: str | None,
    files: list[str] | None,
) -> tuple[list[str], list[str], str | None]:
    """Return (paths to stage, commit pathspec, error).

    When files are named (`files`, or an `include` pattern) the commit holds
    those and nothing else; other staged changes stay staged. Otherwise it
    holds everything staged plus `target_files`. A staged rename is always
    taken whole. All paths are relative to cwd, as git status reports them.

    A request with names that jetsam cannot be sure of is an error: it commits
    nothing rather than guess.
    """
    if files and not all(f.strip() for f in files):
        return [], [], "An empty or blank file name was given; nothing was committed"
    # None means no filter; an empty list or string must not mean the same.
    if files is None and include is not None:
        given = [include] if isinstance(include, str) else include
        if not given or not all(given):
            return [], [], "An empty include pattern was given; nothing was committed"
    patterns = _patterns(include)
    variables = [v for v in _PATHSPEC_VARIABLES if v in os.environ]
    if variables and (files or (files is None and patterns)):
        return [], [], (
            f"{', '.join(variables)} is set and changes what a file name matches; "
            "unset it to commit named files; nothing was committed"
        )

    base = os.path.join(state.repo_root, state.prefix)

    def from_root(path: str) -> str:
        return root_relative(state.repo_root, state.prefix, path)

    def covers(named_path: str, path: str) -> bool:
        parent, child = from_root(named_path), from_root(path)
        return parent == "." or child == parent or child.startswith(parent + "/")

    def exists(path: str) -> bool:
        return os.path.lexists(os.path.join(base, path))

    def matches(pattern: str | None, *paths: str) -> bool:
        return pattern is not None and any(fnmatch.fnmatch(p, pattern) for p in paths)

    def included(*paths: str) -> bool:
        return any(matches(p, *paths) for p in patterns)

    renames = list(state.renames.items())  # (new, old)
    unmatched: list[str] = []
    halved: list[str] = []
    if files:
        named = True
        commit = list(target_files)
        renames = [
            pair for pair in renames if any(covers(f, p) for f in commit for p in pair)
        ]
        halved = [
            f"{old} -> {new}" for new, old in renames
            if matches(exclude, new) != matches(exclude, old)
        ]
    elif files is None and patterns:
        named = True
        commit = target_files + [
            f for f in state.staged if included(f) and not matches(exclude, f)
        ]
        # Excluding either name of a rename leaves the whole rename staged.
        excluded = {p for pair in renames if matches(exclude, *pair) for p in pair}
        commit = [f for f in commit if f not in excluded]
        target_files = [f for f in target_files if f not in excluded]
        renames = [
            pair for pair in renames if included(*pair) and not matches(exclude, *pair)
        ]
    else:
        named = False
        commit = state.staged + target_files

    typed = {from_root(f) for f in commit}
    # `git add` rejects a path that a rename removed from both index and tree.
    stage = [
        f for f in target_files
        if exists(f)
        or not any(covers(f, old) for _, old in renames)
        or any(covers(f, p) for p in state.unstaged)
    ]

    recreated: list[str] = []
    for new, old in renames:
        commit.extend(p for p in (new, old) if from_root(p) not in typed)
        if exists(old) and not any(covers(f, old) for f in target_files):
            recreated.append(f"{old} (renamed to {new})")

    commit = list(dict.fromkeys(commit))
    # Each include pattern must match, or one of several would be dropped unseen.
    if files is None:
        unmatched = [p for p in patterns if not any(matches(p, f) for f in commit)]
    linked = [
        p for p in dict.fromkeys([*commit, *target_files])
        if named and _locate(state.repo_root, state.prefix, p)[1]
    ]
    error = None
    if linked:
        error = (
            "These paths pass through a symlink inside the work tree, so the files "
            f"they mean are not certain: {', '.join(linked)}; nothing was committed"
        )
    elif halved:
        error = (
            f"Excluding {exclude!r} would commit only half of the rename "
            f"{', '.join(halved)}; exclude both names or neither"
        )
    elif recreated:
        error = (
            "Committing the rename would also commit an unnamed new file at: "
            + ", ".join(recreated)
        )
    elif unmatched or (named and not commit):
        what = f"files after exclude {exclude!r}"
        if not files:
            what = f"include pattern {', '.join(map(repr, unmatched or patterns))}"
        error = f"No changed files match {what}; nothing was committed"
    return stage, commit, error


def _generate_message_heuristic(files: list[str]) -> str:
    """Generate a simple commit message from file list."""
    if not files:
        return "update"

    if len(files) == 1:
        return f"update {files[0]}"

    # Group by directory
    dirs = set()
    for f in files:
        parts = f.rsplit("/", 1)
        if len(parts) > 1:
            dirs.add(parts[0])

    if len(dirs) == 1:
        return f"update {next(iter(dirs))}/ ({len(files)} files)"

    return f"update {len(files)} files"
