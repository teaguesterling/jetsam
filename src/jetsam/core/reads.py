"""Read verbs: `log` (extended), `show`, `runs`, `run_view`, `api_get`.

Shared by the MCP tools and the CLI. Each function takes the repository root
and returns a dict (or a list for `log`), or a JetsamError dict. None of them
calls `build_state`: the repo and platform come from two git subprocesses.

Two rules hold for every verb here:

* A ref, rev or endpoint that begins with `-` is refused, and paths come after
  `--`. Otherwise git would read the value as an option (`--output=/x`).
* Output is capped at `max_bytes` (default 20,000). Structured lists lose
  whole trailing entries; text fields are cut at the byte count. Either way
  the result says `truncated: true` and gives the full size.
"""

from __future__ import annotations

import json
from typing import Any

from jetsam.core.output import JetsamError
from jetsam.git.parsers import parse_log, parse_remote_url
from jetsam.git.wrapper import run_git_sync

DEFAULT_MAX_BYTES = 20_000
READ_TIMEOUT = 30.0

_REC = "\x1e"


def bad_argument(name: str, value: str) -> dict[str, Any]:
    return JetsamError(
        error="bad_argument",
        message=f"{name} {value!r} begins with '-', so git would read it as an option.",
        suggested_action="Pass a ref, path or endpoint that does not begin with '-'.",
        recoverable=True,
    ).to_dict()


def check_refs(**named: str | None) -> dict[str, Any] | None:
    """Return a bad_argument error for the first value that begins with '-'."""
    for name, value in named.items():
        if value is not None and value.startswith("-"):
            return bad_argument(name, value)
    return None


def _git_error(stderr: str) -> dict[str, Any]:
    return JetsamError(error="git_error", message=stderr.strip(), recoverable=True).to_dict()


def cap_text(text: str, max_bytes: int) -> tuple[str, bool, int]:
    """Cut text at max_bytes of UTF-8. Returns (text, truncated, total_bytes)."""
    data = text.encode()
    total = len(data)
    if total <= max_bytes:
        return text, False, total
    return data[:max_bytes].decode(errors="ignore"), True, total


def cap_list(items: list[Any], max_bytes: int) -> tuple[list[Any], bool]:
    """Drop whole trailing entries until the JSON size fits max_bytes."""
    kept = list(items)
    while kept and len(json.dumps(kept, default=str).encode()) > max_bytes:
        kept.pop()
    return kept, len(kept) < len(items)


def _cut_notice(cut: bool, total: int) -> dict[str, Any]:
    """Envelope fields are present only when the output was cut."""
    return {"truncated": True, "total_bytes": total} if cut else {}


def repo_and_platform(root: str) -> tuple[str, str] | dict[str, Any]:
    """Return (repo_root, platform) from two git calls, or an error dict."""
    top = run_git_sync(["rev-parse", "--show-toplevel"], cwd=root, timeout=READ_TIMEOUT)
    if not top.ok:
        return _git_error(top.stderr)
    remote = run_git_sync(["remote", "get-url", "origin"], cwd=root, timeout=READ_TIMEOUT)
    platform = parse_remote_url(remote.stdout.strip())[0] if remote.ok else "unknown"
    return top.stdout.strip(), platform


# ── log ──────────────────────────────────────────────────────────────


def log_commits(
    root: str,
    n: int = 10,
    rev: str | None = None,
    paths: list[str] | None = None,
    author: str | None = None,
    grep: str | None = None,
    since: str | None = None,
    all_refs: bool = False,
    stat: bool = False,
    body: bool = False,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> list[dict[str, Any]] | dict[str, Any]:
    """Condensed history. Without stat/body the entry shape is the original one."""
    if (err := check_refs(rev=rev)) is not None:
        return err
    fields = "%H%x00%h%x00%an%x00%aI%x00%s"
    extended = stat or body
    if extended:
        fields += "%x00%b%x00"
    args = ["log", f"--format={_REC}{fields}" if extended else f"--format={fields}", f"-{n}"]
    if stat:
        args.append("--numstat")
    if author:
        args.append(f"--author={author}")
    if grep:
        args.append(f"--grep={grep}")
    if since:
        args.append(f"--since={since}")
    if all_refs:
        args.append("--all")
    if rev:
        args.append(rev)
    if paths:
        args.extend(["--", *paths])

    result = run_git_sync(args, cwd=root, timeout=READ_TIMEOUT)
    if not result.ok:
        return _git_error(result.stderr)

    if not extended:
        entries = [_entry(e) for e in parse_log(result.stdout)]
    else:
        entries = []
        for chunk in result.stdout.split(_REC)[1:]:
            parts = chunk.split("\x00")
            if len(parts) < 5:
                continue
            e: dict[str, Any] = {
                "sha": parts[0], "short_sha": parts[1], "author": parts[2],
                "date": parts[3], "message": parts[4],
            }
            if body:
                e["body"] = parts[5].strip() if len(parts) > 5 else ""
            if stat:
                e["files"] = parse_numstat(parts[6] if len(parts) > 6 else "")
            entries.append(e)

    kept, cut = cap_list(entries, max_bytes)
    if cut:
        kept.append({"truncated": True, "total": len(entries), "returned": len(kept)})
    return kept


def _entry(e: Any) -> dict[str, Any]:
    return {
        "sha": e.sha, "short_sha": e.short_sha, "author": e.author,
        "date": e.date, "message": e.message,
    }


def parse_numstat(text: str) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    for line in text.strip().splitlines():
        cols = line.split("\t", 2)
        if len(cols) != 3:
            continue
        added, deleted, path = cols
        files.append({
            "path": path,
            "added": int(added) if added.isdigit() else None,  # None = binary
            "deleted": int(deleted) if deleted.isdigit() else None,
        })
    return files


# ── show ─────────────────────────────────────────────────────────────


def show(
    root: str,
    rev: str = "HEAD",
    path: str | None = None,
    stat: bool = True,
    patch: bool = False,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> dict[str, Any]:
    """One commit (metadata, stat, optional patch) or one file at a revision."""
    if (err := check_refs(rev=rev)) is not None:
        return err
    base = repo_and_platform(root)
    if isinstance(base, dict):
        return base
    repo_root = base[0]

    if path is not None:
        # `rev:path` is one argument that starts with the validated rev.
        res = run_git_sync(["show", f"{rev}:{path}"], cwd=root, timeout=READ_TIMEOUT)
        if not res.ok:
            return _git_error(res.stderr)
        content, cut, total = cap_text(res.stdout, max_bytes)
        return {
            "repo_root": repo_root, "path": path, "content": content,
            **_cut_notice(cut, total),
        }

    fmt = "%H%x00%an%x00%aI%x00%s%x00%b"
    meta = run_git_sync(
        ["show", "--no-patch", f"--format={fmt}", rev, "--"], cwd=root, timeout=READ_TIMEOUT
    )
    if not meta.ok:
        return _git_error(meta.stderr)
    parts = meta.stdout.rstrip("\n").split("\x00", 4)
    if len(parts) < 4:
        return _git_error(f"{rev} is not a commit")
    out: dict[str, Any] = {
        "repo_root": repo_root, "sha": parts[0], "author": parts[1],
        "date": parts[2], "subject": parts[3],
    }
    if len(parts) > 4 and parts[4].strip():
        out["body"] = parts[4].strip()
    if stat:
        ns = run_git_sync(
            ["show", "--numstat", "--format=", rev, "--"], cwd=root, timeout=READ_TIMEOUT
        )
        out["files"] = parse_numstat(ns.stdout) if ns.ok else []
    if patch:
        pt = run_git_sync(["show", "--format=", rev, "--"], cwd=root, timeout=READ_TIMEOUT)
        if not pt.ok:
            return _git_error(pt.stderr)
        text, cut, total = cap_text(pt.stdout, max_bytes)
        out.update({"patch": text, **_cut_notice(cut, total)})
    return out


# ── gh verbs ─────────────────────────────────────────────────────────

_RUN_FIELDS = "databaseId,name,status,conclusion,headBranch,headSha,createdAt"
_RUN_VIEW_FIELDS = "databaseId,name,status,conclusion,headBranch,headSha,createdAt,url,jobs"


def _github(root: str) -> tuple[str, Any] | dict[str, Any]:
    """Return (repo_root, GitHubPlatform), or an error dict (GitLab, no remote)."""
    base = repo_and_platform(root)
    if isinstance(base, dict):
        return base
    repo_root, platform = base
    if platform != "github":
        return JetsamError(
            error="unsupported_platform",
            message=f"This verb supports GitHub only; the remote is {platform}.",
            recoverable=False,
        ).to_dict()
    from jetsam.platforms.github import GitHubPlatform

    return repo_root, GitHubPlatform(cwd=root)


def runs(
    root: str,
    branch: str | None = None,
    workflow: str | None = None,
    status: str | None = None,
    limit: int = 20,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> dict[str, Any]:
    """Workflow runs (gh run list)."""
    if (err := check_refs(branch=branch, workflow=workflow, status=status)) is not None:
        return err
    gh = _github(root)
    if isinstance(gh, dict):
        return gh
    repo_root, platform = gh
    args = ["run", "list", "--limit", str(limit), "--json", _RUN_FIELDS]
    for flag, value in (("--branch", branch), ("--workflow", workflow), ("--status", status)):
        if value:
            args.extend([flag, value])
    ok, data = platform._run_gh_json(args, timeout=READ_TIMEOUT)
    if not ok:
        return _gh_error(data)
    kept, cut = cap_list(data, max_bytes)
    out: dict[str, Any] = {"repo_root": repo_root, "runs": kept}
    if cut:
        out.update({"truncated": True, "total": len(data)})
    return out


def run_view(
    root: str,
    run_id: int,
    log_failed: bool = False,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> dict[str, Any]:
    """One run: jobs and steps; with log_failed, the failed-step log (capped)."""
    gh = _github(root)
    if isinstance(gh, dict):
        return gh
    repo_root, platform = gh
    ok, data = platform._run_gh_json(
        ["run", "view", str(run_id), "--json", _RUN_VIEW_FIELDS], timeout=READ_TIMEOUT
    )
    if not ok:
        return _gh_error(data)
    jobs = []
    for job in data.get("jobs", []):
        entry: dict[str, Any] = {k: job.get(k) for k in ("name", "status", "conclusion")}
        steps = job.get("steps", [])
        if job.get("conclusion") == "success":
            entry["steps_total"] = len(steps)  # successful jobs: count only
        else:
            entry["steps"] = [{"name": s.get("name"), "conclusion": s.get("conclusion")}
                              for s in steps]
        jobs.append(entry)
    out: dict[str, Any] = {k: v for k, v in data.items() if k != "jobs"}
    out.update({"repo_root": repo_root, "jobs": jobs})
    if log_failed:
        okl, so, se = platform._run_gh(
            ["run", "view", str(run_id), "--log-failed"], timeout=READ_TIMEOUT
        )
        if not okl:
            return _gh_error(se)
        text, cut, total = cap_text(so, max_bytes)
        out.update({"log_failed": text, **_cut_notice(cut, total)})
    return out


def api_get(
    root: str,
    endpoint: str,
    jq: str | None = None,
    paginate: bool = False,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> dict[str, Any]:
    """GET any GitHub API endpoint. Never sends a body or a method."""
    if (err := check_refs(endpoint=endpoint)) is not None:
        return err
    gh = _github(root)
    if isinstance(gh, dict):
        return gh
    repo_root, platform = gh
    # No -X/-f/-F/--input is ever added; a leading '-' endpoint is refused above.
    args = ["api", endpoint]
    if paginate:
        args.append("--paginate")
    if jq:
        args.append(f"--jq={jq}")
    ok, stdout, stderr = platform._run_gh(args, timeout=READ_TIMEOUT)
    if not ok:
        return _gh_error(stderr)
    try:
        data: Any = json.loads(stdout)
    except json.JSONDecodeError:
        data = stdout  # --jq can print plain text
    total = len(stdout.encode())
    out: dict[str, Any] = {"repo_root": repo_root}
    if total <= max_bytes:
        out["data"] = data
    elif isinstance(data, list):
        out["data"], _ = cap_list(data, max_bytes)
        out.update({"truncated": True, "total_bytes": total})
    else:
        text, _, _ = cap_text(stdout, max_bytes)
        out.update({"text": text, "truncated": True, "total_bytes": total})
    return out


def _gh_error(message: Any) -> dict[str, Any]:
    return JetsamError(error="gh_error", message=str(message).strip(), recoverable=True).to_dict()
