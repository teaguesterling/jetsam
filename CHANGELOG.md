# Changelog

## Unreleased

### Changed — publishing starts from a published release, not a tag

`publish.yml` now runs on a published GitHub release for a `v*` tag. A pushed tag
alone publishes nothing. `jetsam release` creates the release, so it still
publishes. Lint and test still gate the build. Only the last job, `publish`, has
`id-token: write`, and it runs no repository code. It needs a GitHub environment
named `pypi`. All actions are pinned to a commit SHA.

## v2.1.0

### Added — read verbs: `show`, `runs`, `run-view`, `api-get`, and a fuller `log` (#39)

Reads that needed the `git` or `gh` passthrough now have verbs. They need no
plan and no `confirm()`.

- `show` prints one commit (metadata, stat, `--patch`) or a file at a revision
  (`REV:path`).
- `runs` lists GitHub Actions runs. `run-view` shows one run, with `--log-failed`
  for only the failed log.
- `api-get` does a GET on a relative GitHub API path, with an optional `jq`
  filter. It never writes.
- `log` takes paths, ranges, author, grep, since, stat and body.
- Output is capped at 20,000 bytes by default. `--max-bytes` (CLI) or
  `max_bytes` (MCP) raises the cap.
- A ref or path that begins with `-` is refused, so it cannot become a git
  option.

### Fixed — `save` and `ship` commit exactly the named files, and fail loudly

- With `files` or `include`, other staged changes are no longer committed; they
  stay staged.
- A repeated `--include` on `save` and `ship` adds each pattern (the MCP tools
  take a list). Each pattern must match a changed file. Before, only the last one
  applied.
- An empty `include` (an empty string or list) is refused. Before, it meant no
  filter.
- An `include` pattern that matches no changed file is an error (exit 1, or a
  `commit_refused` result over MCP).
- `save`, `ship` and `sync` print plan warnings when they execute without the
  prompt (on stderr with `--json`).
- A staged rename is committed whole, also when only one of its names is given
  (#38). If a new file sits at the old name, the commit is refused. An
  `exclude` that matches only one of the two names is refused.
- A named file is a literal path. A quoted glob given as a file name
  (`jetsam save 'src/*.py'`) no longer expands: use `--include 'src/*.py'`.
- `modify_plan` refuses an `exclude` that a directory in the plan still covers.
- `save` and `ship` refuse, and commit nothing, when the request is not certain:
  an empty or blank file name; `files` or `include` that pass through a symlink
  inside the work tree, or touch a rename whose old directory is now a symlink;
  `files` or `include` while `GIT_LITERAL_PATHSPECS`, `GIT_GLOB_PATHSPECS`,
  `GIT_NOGLOB_PATHSPECS` or `GIT_ICASE_PATHSPECS` is set.

### Added — `tidy` and `finish` refuse to delete a lender submodule store

`git worktree prune` deletes `<common>/worktrees/<name>/` for a worktree whose
folder is gone, and with it any submodule store that other worktrees borrow
from through `objects/info/alternates`. Measured on v2.0.0 (git 2.43): `tidy`
ran its `worktree_prune` step with status `ok`, and the borrower then failed
`git fsck` with `unable to normalize alternate object path`. Two live trees in
another repo broke this way on 2026-11-26.

`tidy` and `finish` plans now start with an `alternates_refuse` step, and name
each borrowing file in `warnings`, when a worktree they delete is a lender.
`repoint_alternates=True` (CLI `--repoint-alternates`) plans an
`alternates_repoint` step instead: it points the borrowers at the primary store,
checks them with `fsck --connectivity-only`, and restores the files on failure.
`worktree_prune` also re-checks at execution, for the plan TTL.

## v2.0.0

### Changed (breaking) — every workspace tool names its repository, or is refused

The MCP tools resolved their repository from the server's own process cwd when
`cwd=` was omitted. That directory is a real repository often enough that the
answer looked right, so a wrong-repo answer was indistinguishable from a
correct one.

Measured 2026-11-03 against `origin/main`, from a server whose cwd was
`~/.dotfiles/duckeye`, with `active_root` set to `~/Projects/jetsam`:

| tool | answered for | correct? |
|---|---|---|
| `status()` | `.../Projects/jetsam`, head `c32ca60` | yes |
| `log(n=2)` | duckeye's `4300dee`, `ca0b836` | no |
| `diff()` | `files_changed: 0` (jetsam had two unstaged) | no |

`log` and `diff` accept `cwd` but passed it straight to `run_git_sync`, so only
`build_state` applied the documented `cwd` → `active_root` order. Two verbs
disagreed about which repository the session was about.

The resolution order is now the same everywhere, and has no third step:

1. the `cwd=` argument,
2. the session's `active_root`,
3. otherwise the call returns `{"error": "no_root", ...}`.

**This breaks bare calls.** A tool invoked with no `cwd` from a session that
has not set `active_root` now returns `no_root` instead of answering about the
server's directory. Pass `cwd=`, or set the root once with
`config(set={"active_root": "/path/to/repo"})`, or seed `JETSAM_ACTIVE_ROOT` in
the launch environment.

Argument validation still runs first, so an invalid `state`, `strategy`,
`event` or `reason` is still rejected by the allowlists from #19 and still
reports `invalid_argument` — the root check never masks them.

Exempt, because they touch no workspace: `show_plan`, `modify_plan`, `confirm`,
`cancel` and `config`. The plan store has been a fixed per-user directory since
#17, and `confirm` executes with the repo root recorded in the plan.

### Added — a root that is not a directory is reported as that

`run_git_sync` catches `FileNotFoundError` and reports `git: command not found`
with returncode 127. That handler cannot tell a missing `git` from a missing
`cwd`, so a bad root sent the reader after the wrong cause.

This matters most through the launch environment. An `.mcp.json` env value that
does not expand arrives in `active_root` verbatim, so `JETSAM_ACTIVE_ROOT` set
to `${CLAUDE_PROJECT_DIR}` on a host that does not expand it would have made
every call report a missing git binary. Such a root now returns
`{"error": "bad_root", ...}`, naming the path and whether it came from `cwd=`
or from `active_root`.

### Added — `git` passthrough takes `cwd`

`git(args)` had no `cwd` parameter, so every call had to begin
`["-C", "<repo path>", ...]` by hand or run against the server's directory. It
now takes `cwd` with the same contract as the other verbs.

### Added — a `tag` verb (#26)

Tags needed the `git` passthrough, so a tag operation carried no plan and no
confirmation step. `jetsam tag` now covers four actions: `list`, `create`,
`delete` and `push`.

`list` returns the entries directly: name, short sha, ISO date and subject. The
other three actions return a plan, and `confirm()` executes it. An annotated tag
is the default, and `--no-annotate` makes a lightweight tag. `--target` tags a
commit other than `HEAD`. The MCP tool is `tag(action=...)`, with the same four
actions.

### Added — `sync` and `ship` can force push (#27)

A force push needed the `git` passthrough too. `sync` and `ship` now take
`--force-with-lease` and `--force`, on the CLI and through MCP.

The plan carries a warning for each flag. It carries a third warning when the
branch is the default branch. Read the plan before you confirm it.

## v1.2.1

### Fixed — the 1.2.0 TypedDicts broke Python 3.10 and 3.11

pydantic refuses to build a schema from `typing.TypedDict` below 3.12, so the
annotations added in 1.2.0 raised on import for every supported interpreter
under 3.12. `requires-python` is `>=3.10`.

1.2.0 never reached PyPI — the publish workflow gates on the test matrix and
the 3.10 job failed, which is the gate working. This release carries the same
changes with the import fixed.

Now imported from `typing_extensions` below 3.12, with the backport declared as
a conditional dependency. Verified on a real 3.11 interpreter: 506 tests pass.

## v1.2.0 (never published — see 1.2.1)

### Fixed — `jetsam serve` did not start on a fresh install

The `mcp>=1.0` dependency was unbounded, so a new install resolved to mcp 2.x,
which removed `mcp.server.fastmcp`. Both `jetsam/mcp/server.py` and
`jetsam/mcp/tools.py` import it at module scope, so the server exited with
`ModuleNotFoundError` before answering a single request. Now pinned to
`mcp>=1.0,<2`; lifting that bound means porting to the standalone `fastmcp`
distribution.

### Added — MCP tools publish the names of the keys they return (#25)

FastMCP derives `outputSchema` from the return annotation, so `dict[str, Any]`
published `{"additionalProperties": true}` — an object with no key names, which
leaves a programmatic caller guessing. Measured across four local models:
**0/24 correct while 17/24 called the right tool**. `log` was already annotated
and was the single cleanly traceable fix in the reporter's prototype: a program
that had been failing with `'list' object has no attribute 'split'` iterated it
correctly once the shape was published.

These shapes carry jetsam's central invariant, which is why they matter more
than most. The planning verbs return a **plan** and commit nothing; `confirm`
executes it. A caller that cannot see `plan_id` in the response has no reason
to suspect a second call is required — which is the reported failure exactly, a
model calling `save` and stopping, 4/4 trials.

13 tools annotated, with keys taken from `Plan.to_dict()` and
`ExecutionResult.to_dict()`. The planning verbs and `confirm` return a union
with the error shape, since almost any of them can return `JetsamError`
instead.


## v1.1.7

### Security
- **Merge `strategy` / review `event` allowlisted on the MCP path.** Both were interpolated into a `gh` argv as `--<value>`; the CLI constrained them via `click.Choice` but the MCP path did not, so `strategy="admin"` produced `gh pr merge --admin` (branch-protection bypass). Both now validate against canonical sets (`platforms.base.MERGE_STRATEGIES` / `REVIEW_EVENTS`) that the CLI also references, at plan-build time and again at the platform boundary. (GHSA-w893-5jfc-rwq9, #19)
- **Follow-up allowlist audit: every fixed-value-set MCP param is validated before subprocess argv.** `pr_list`/`issues` `state` filters, `issue_close` `reason`, and the sync `strategy` (previously an out-of-set sync strategy silently coerced to "merge") are now rejected with the standard `{error, message, recoverable}` dict on the MCP path and `ValueError` at the platform layer (GitHub and GitLab adapters). Free-form params (titles, bodies, messages, branch names) are deliberately not restricted. (#19)

### Bug fixes
- **`save`/`ship` commit exactly the plan's file list.** `_exec_commit` ran `git commit -m` with no pathspec, committing the whole index — an unrelated already-staged file (or one removed via `modify_plan(exclude=…)`, which only filtered the stage step) still landed in the commit. The commit step now carries the plan's explicit pathspec (`git commit -m <msg> -- <files>`); plans without a file list keep the bare-commit behavior. `modify_plan(exclude=…)` filters the commit pathspec too. (#19)
- **`issue_close(reason="not-planned")` works now.** The documented hyphenated spelling was passed to gh verbatim, which rejects it; it is normalized to the `"not planned"` form gh accepts.
- **Platform API-response models tolerate unknown fields** instead of crashing on `unexpected keyword argument` when gh/glab JSON grows a field or adapter/model modules skew across an editable-install upgrade. (#24)

### Changed
- **Removed the dead `auto_confirm_safe_verbs` runtime-config knob.** It was settable, validated, and documented but consumed nowhere. Wiring it up would have added an auto-confirm bypass of the plan→confirm gate, so it was removed rather than activated. (#19)
- **Truthful stash warnings on `switch`/`start`.** Both warned "Dirty changes will be stashed" even when the only dirt was untracked files — which `git stash push` (as jetsam invokes it, without `-u`) does not capture. Untracked-only trees now plan no stash steps and get an informational "untracked files are not stashed; they stay in place" note; trees with tracked dirt get a warning that says *tracked* changes are stashed. (#19)

## v1.1.6

### Bug fixes
- **`jetsam --version` reports the real version.** `__version__` was a hardcoded string (`1.1.2`, stale since v1.1.3) that misreported the release. It's now derived from the installed package metadata (`importlib.metadata`), single-sourced from `pyproject.toml`, so it can't drift from the release again.

## v1.1.5

### Bug fixes
- **`finish` actually merges the PR now.** `build_state()` never populates `state.pr` (the lookup costs a platform round-trip), so `plan_finish`'s `if state.pr:` never fired — from both the MCP tool and the CLI verb, `finish` silently planned only `checkout + fetch + branch_delete` and left the PR open, while reading as if it had shipped. Both entry points now call the new `attach_open_pr()` (open PRs only — `pr_for_branch` also returns merged/closed ones, which must never be re-merged), and `plan_finish` warns explicitly when there is no open PR instead of silently degrading to local cleanup.
- **`ssh://` remotes are recognized.** `parse_remote_url` only matched scp-style (`git@host:path`) and `https://` URLs, so a repo cloned with the explicit `ssh://git@github.com/owner/repo.git` spelling got platform "unknown" and every platform op failed with "No platform configured" — jetsam's own origin uses this form. Now matched (including optional user@ and :port).
- **`ship` pushes fresh branches.** The push step was gated on `has_something_to_commit or ahead > 0`, but a branch with no upstream always reports `ahead=0` — so `ship(files=[])` on a just-created branch planned `pr_create` against a branch the remote had never seen. No upstream now implies a push (with `set_upstream`).
- **`mergeable` is real data now.** The GitHub adapter never requested the `mergeable` field from `gh`, so `pr_view`/`pr_list`/`pr_for_branch` reported `mergeable: false` for every PR regardless of actual state. The field is now requested and mapped; a new `mergeable_state` ("mergeable" / "conflicting" / "unknown") preserves gh's tri-state so callers can tell a real conflict from GitHub still computing.
- **`plan_not_found` on immediate confirm — plan store is no longer repo/cwd-pinned.** The MCP plan store was a process-global singleton pinned to whichever repo the server first touched (and `PlanStore("")` rooted at the process cwd), so a plan saved for one repo could be invisible to `confirm` seconds later. Plans now live in a stable per-user dir (`~/.local/state/jetsam/plans/`, XDG-aware) keyed by `plan_id`; `confirm` still executes in the plan's own repo. Also validates plan ids (`^p_[0-9a-f]+$`) and reports the searched dir on `plan_not_found`. Closes #17 (and the #19 id-validation item).

## v1.1.4

### Bug fixes
- **`save`/`ship` no longer collapse `files=[]` into `files=None`.** `_resolve_files` gated on `if files:`, so an explicit empty list ("stage nothing") fell through to auto-detect and swept all modified tracked files. Now `files is not None` is honored: `ship(files=[])` on an already-committed branch yields exactly `[push, pr_create]` — no spurious commit.

### Features
- **`noise_paths` config** — auto-stage (`files=None`) never sweeps these globs/dirs (default: `.jetsam`, `.kibitzer`, `.bird`, `.riggs`, `*.sqlite*`), so agent/tool runtime churn stays out of commits. Naming a path explicitly via `files=` still stages it.

## v1.1.3

### Bug fixes
- **Fix `stale_plan` on cross-repo `confirm()`** in multi-repo sessions. A plan from `save`/`sync`/etc. recorded its `state_hash` for the repo at `cwd`, but `confirm()` re-validated and executed against the MCP server's default `active_root` — so any session touching more than one repo failed `stale_plan` on every cross-repo `confirm()`. Plans now persist their `repo_root`, and `confirm` validates and executes in the plan's own repo. (Sequel to the v1.1.1 `.jetsam/` hash fix — same lineage, different cause.)

## v1.1.1

### Bug fixes
- **Fix `stale_plan` on every `confirm()` for `sync`/`release`/`tidy`** (#12). jetsam's own `.jetsam/` plan-storage directory is untracked, and the unscoped state hash counted untracked files — so writing a plan invalidated it before it could be confirmed. `build_state` now excludes jetsam's own `.jetsam/` paths from the snapshot, so the repo state and its hash never depend on jetsam's internals.
- `release` and `tidy` plans now set `exclude_remote_tracking=True` like `sync`/`finish`, so a background `git fetch` shifting ahead/behind between plan and confirm no longer triggers `stale_plan`.

## v1.1.0

### New features
- `jetsam config` verb — view, get, and set configuration from the CLI (P7-003)
- `jetsam ship --draft` flag — create draft PRs from the command line (P7-001)

### Quality improvements
- Fix SHA extraction in executor — uses `git rev-parse` instead of fragile output parsing (P5-001)
- Consolidate `PlatformError` into `platforms/base.py` — single import for all adapters (P5-002)
- Add `py.typed` marker for PEP 561 type checking support (P5-003)
- Add test coverage measurement with `pytest-cov` — 63% baseline (P5-004)
- Trigger expired plan cleanup on MCP server start (P5-005)

## v1.0.0

### API stability
- All MCP tool error responses standardized to `{error, message, recoverable}` format (P6-002)
- `Plan.to_dict()` includes `params`, `scope`, and `state_hash` (P6-003)
- 9 configuration options wired into planners (P6-001): `auto_push`, `pr_draft`,
  `ship_default`, `merge_strategy`, `branch_prefix`, `delete_on_merge`, `worktree`
- 363 tests, 0 mypy strict errors, 0 lint errors

### Platform support
- GitHub: fully supported via `gh` CLI
- GitLab: core operations supported via `glab` CLI; PR comment/review/close
  operations raise `NotImplementedError` (planned for v1.1.0)

## v0.3.0

Rollup release consolidating agent adoption improvements and bug fixes.
See v0.2.0 and v0.2.1 entries below for details.

## v0.2.1

### Bug fixes
- `ship` with explicit `files` parameter now scopes staging exclusively (#4)
- `ship` skips commit step when nothing to commit, proceeds to push/PR (#7)
- `save` returns empty plan with warning when nothing to save (#7)
- `_resolve_files` applies `exclude` filter to explicit file lists (#4)

### New
- MCP `ship()` tool accepts `files` parameter for scoped staging

## v0.2.0

### New MCP tools
- **pr_comment** — post a comment on a pull request
- **pr_review** — submit a PR review (approve, request-changes, comment)
- **pr_comments** — read comments and reviews on a PR
- **issue_close** — close an issue with optional comment and reason

### Agent adoption improvements
- `init --agents claude|gemini|agents|none|<path>` — generate agent instruction
  files (CLAUDE.md, GEMINI.md, etc.) with JetSam routing table
- `init --hooks claude|none` — generate Claude Code warning hooks that alert
  agents when they use raw git/gh commands instead of JetSam tools

### Bug fixes
- Fix stash_pop failure when nothing was stashed (#5)
- Fix stale plan error when fetch changes repo state (#2)
- Simplify sync plan on default branch — fast path for push-only (#3)

### Developer experience
- Resolve all mypy strict errors (14 → 0)
- Type `_get_platform` return as `Platform | None` instead of `Any`

## v0.1.1

- Document `auto_push` and `commit_message` configuration options
- Fix `init --mcp` to merge into existing `.mcp.json` instead of overwriting
- Add Sphinx documentation for ReadTheDocs

## v0.1.0

Initial release.

### Core workflow verbs
- **status** — repository state snapshot
- **save** — stage and commit with smart defaults
- **sync** — fetch, rebase/merge, and push
- **ship** — full pipeline: stage, commit, push, open PR

### Navigation verbs
- **switch** — stash-aware branch switching
- **start** — begin work on an issue or feature (branch or worktree)
- **finish** — merge PR and clean up branch/worktree
- **tidy** — prune merged branches and stale remote refs

### Inspection verbs
- **log** — condensed commit history
- **diff** — diff with smart defaults
- **pr** — PR operations (view/create/list)
- **prs** — list PRs with check and review status
- **checks** — CI check status
- **issues** — list issues from project tracker

### Release
- **release** — tag, push tag, and create platform release

### Platform support
- GitHub (via `gh` CLI)
- GitLab (via `glab` CLI)

### Agent integration
- Built-in MCP server with plan → confirm flow
- `init --mcp` generates `.mcp.json` for Claude Code discovery

### Developer experience
- Shell alias installation (`init --aliases`)
- Shell completions for bash, zsh, fish
- Worktree shared paths (`.git-worktree-shared`)
- Error recovery suggestions on common failures
- Git pass-through for unrecognized commands
