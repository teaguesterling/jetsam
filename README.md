# jetsam

[![PyPI](https://img.shields.io/pypi/v/jetsam)](https://pypi.org/project/jetsam/)
[![Docs](https://readthedocs.org/projects/jetsam/badge/?version=latest)](https://jetsam.readthedocs.io)
[![CI](https://github.com/teaguesterling/jetsam/actions/workflows/ci.yml/badge.svg)](https://github.com/teaguesterling/jetsam/actions)

Git workflow accelerator for humans and agents.

Jetsam wraps common multi-step git workflows into single, plannable commands. Every
action generates a preview plan before executing, making it safe for interactive use
and ideal for AI agent integration via MCP.

**[Documentation](https://jetsam-mcp.readthedocs.io)** | **[PyPI](https://pypi.org/project/jetsam-mcp/)** | **[GitHub](https://github.com/teaguesterling/jetsam)**

## Installation

```bash
pip install jetsam-mcp
# or
uv pip install jetsam-mcp
```

## Quick start

```bash
# Initialize in a repo
jetsam init

# Check status
jetsam status

# Stage + commit
jetsam save -m "fix parser bug"

# Full pipeline: stage → commit → push → PR
jetsam ship -m "add dark mode"

# Tag and release
jetsam release v0.1.0 --title "First release"
```

Every command shows a plan and asks for confirmation before executing.
Use `--dry-run` to preview without executing, or `--execute` to skip the prompt.

## Verb reference

| Verb | Alias | Description |
|---|---|---|
| `status` | `s` | Show repository state snapshot |
| `save` | `v` | Stage and commit with smart defaults |
| `sync` | `y` | Fetch, rebase/merge, and push |
| `ship` | `h` | Full pipeline: stage, commit, push, open PR |
| `switch` | `w` | Switch branches with automatic stash/unstash |
| `start` | `b` | Start work on an issue or feature (branch or worktree) |
| `finish` | `f` | Merge PR and clean up branch |
| `tidy` | `t` | Prune merged branches and stale remote refs |
| `release` | `r` | Tag, push tag, and create platform release |
| `log` | `l` | Condensed commit history (paths, ranges, author, grep, since, stat, body) |
| `show` | — | One commit (metadata, stat, `--patch`) or a file at a revision |
| `runs` | — | GitHub Actions runs (`gh run list`) |
| `run-view` | — | One run: jobs, steps, `--log-failed` (`gh run view`) |
| `api-get` | — | GET any GitHub API endpoint; never writes (`gh api` reads) |
| `diff` | `d` | Show diff with smart defaults |
| `pr` | `p` | Pull request operations (view/create/list) |
| `prs` | — | List PRs with check and review status |
| `checks` | `c` | Show CI check status |
| `issues` | `i` | List issues from project tracker |
| `init` | — | Initialize jetsam in a repo |

### Common flags

All workflow verbs (`save`, `sync`, `ship`, `switch`, `start`, `finish`, `tidy`, `release`) support:

- `--dry-run` — show plan without executing
- `--execute` — execute without prompting
- `--json` (global) — output as JSON

### Key verb options

**save** `[-m MESSAGE] [--include GLOB] [--exclude GLOB] [FILES...]`

**ship** `[-m MESSAGE] [--to BRANCH] [--no-pr] [--merge] [--include GLOB] [--exclude GLOB] [FILES...]`

Each name in `FILES...` is a literal path: a file or a directory. A quoted glob
does not expand. To select by pattern, use `--include GLOB`. It repeats, each
pattern must match a changed file, and an empty pattern is refused.
A name through a symlink inside the work tree is refused, and so is a blank name.

**sync** `[--strategy rebase|merge]`

**switch** `BRANCH [-c/--create]`

**start** `TARGET [-w/--worktree] [--base BRANCH] [--prefix PREFIX]`

**finish** `[--strategy squash|merge|rebase] [--no-delete]`

**release** `TAG [--title TITLE] [--notes NOTES] [--draft]`

## MCP integration

Jetsam includes a built-in MCP server for agent integration:

```bash
# Full agent setup: MCP config + routing instructions + warning hooks
jetsam init --mcp --agents claude --hooks claude

# Or just the MCP server config
jetsam init --mcp
```

This creates `.mcp.json` for automatic MCP discovery, `CLAUDE.md` with a routing
table that teaches agents to use jetsam tools instead of raw git/gh, and warning
hooks that alert agents when they bypass jetsam.

The MCP tools mirror CLI verbs with a plan → confirm flow:

1. Call a workflow tool (e.g. `save`, `ship`, `release`) — returns a plan
2. Optionally call `modify_plan` to adjust the plan
3. Call `confirm` to execute, or `cancel` to discard

Additional MCP tools for PR interaction: `pr_comment`, `pr_review`,
`pr_comments`, `issue_close`.

## Shell aliases

Install short aliases for common operations:

```bash
jetsam init --aliases
```

This adds the following aliases to your shell config:

| Alias | Command |
|---|---|
| `jt` | `jetsam` |
| `jts` | `jetsam status` |
| `jtv` | `jetsam save` |
| `jty` | `jetsam sync` |
| `jth` | `jetsam ship` |
| `jtp` | `jetsam ship --pr` |
| `jtw` | `jetsam switch` |
| `jtl` | `jetsam log` |
| `jtd` | `jetsam diff` |

## Worktree support

Jetsam supports git worktrees for parallel development:

```bash
# Start work in a new worktree
jetsam start my-feature --worktree

# Finish and clean up the worktree
jetsam finish
```

### Shared paths

Create a `.git-worktree-shared` file in the repo root to automatically symlink
paths into new worktrees (one path per line):

```
.env
node_modules
.venv
```

Lines starting with `#` are ignored.

### Submodule alternates guard

The rule: before you delete a worktree's git dir, make sure that no other worktree borrows objects from it.

A submodule store in one worktree can borrow objects from the submodule store of another worktree.
The link is a line in `objects/info/alternates`, for example after `git submodule update --reference <other tree>`.
The lending store is in `<common git dir>/worktrees/<name>/modules/`.
`git worktree prune` deletes that directory for a worktree whose folder is gone.
The borrowing submodule then fails with `unable to normalize alternate object path`.

`tidy` and `finish` read every `objects/info/alternates` file under the common git dir when they make the plan.
If a line in another worktree's file points into a worktree that the plan deletes, the first step of the plan refuses.
The plan warnings name each file, so you see them before `confirm()`.

To continue, pass `repoint_alternates=True` (CLI: `--repoint-alternates`). The first step then:
1. Replaces each line with the same path under the common git dir (the primary store).
2. Runs `git fsck --connectivity-only` on each borrowing store.
3. If a check fails, restores every changed file, and the plan stops.

`finish` removes a worktree with `git worktree remove` and no `--force`. Git refuses that for any worktree with submodules (git 2.43), so `finish` cannot break a borrower today. The check is there in case that changes.

Not covered: plain `git worktree remove` and `git worktree prune`, run without jetsam.
Submodule git dirs inside a working tree (not absorbed into the common git dir) are not read.
git-wt has the same guard (its README, "Submodule alternates guard").

## Configuration

Jetsam stores its configuration in `.jetsam/` at the repo root:

| Path | Purpose |
|---|---|
| `.jetsam/` | Config directory (created by `init`) |
| `.jetsam/plans/` | Temporary plan storage (5-minute TTL) |
| `.mcp.json` | MCP server config (created by `init --mcp`) |
| `.git-worktree-shared` | Paths to symlink into worktrees |

## Platform support

Jetsam auto-detects GitHub and GitLab from remote URLs:

- **GitHub** — uses [gh CLI](https://cli.github.com/)
- **GitLab** — uses [glab CLI](https://gitlab.com/gitlab-org/cli)

Read verbs (`log`, `show`, `runs`, `run-view`, `api-get`, `diff`) need no plan and no
confirm. Output is capped at 20,000 bytes by default; pass `--max-bytes` (CLI) or `max_bytes`
(MCP) to raise it. A ref or path that begins with `-` is refused, so it cannot become a
git option.

`show` takes one commit, tag or branch, or `REV:path` for a file at a revision. It does not
take other `git show` options; use `log` for history and ranges, and `diff` for diffs.

`api-get` takes a relative GitHub API path only (no scheme, host or spaces). Its `jq` filter
runs in the local `jq` program with no environment variables and no modules; the result is
`jq`'s text, so `"1.10"` stays `1.10`.

`run-view --log-failed` prints only the failed log. A log over the cap keeps its end.

Git pass-through: any unrecognized command is forwarded to git.

## License

MIT
