"""Read verbs: `log` (extended), `show`, `runs`, `run_view`, `api_get`.

Shared by the MCP tools and the CLI. Each function takes the repository root
and returns a dict (or a list for `log`), or a JetsamError dict. None of them
calls `build_state`: the repo and platform come from two git subprocesses.

Two rules hold for every verb here:

* A ref or rev that begins with `-` is refused, and paths come after `--`.
  Otherwise git would read the value as an option (`--output=/x`). An API
  endpoint must be a relative path, so it cannot name another host.
* Output is capped at `max_bytes` (default 20,000) bytes of UTF-8, shared by
  the variable-size parts of a result. Lists lose whole trailing entries; text
  is cut at the byte count. Either way the result says `truncated: true` and
  gives the full size.
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import subprocess
from typing import Any

from jetsam.core.output import JetsamError
from jetsam.git.parsers import parse_log, parse_remote_url
from jetsam.git.wrapper import run_git_sync

DEFAULT_MAX_BYTES = 20_000
READ_TIMEOUT = 30.0

_REC = "\x1e"

# A relative GitHub API path: an optional "/", a first segment that cannot be a
# host name or a scheme (no "." or ":"), then printable ASCII without spaces,
# "\" or "#". gh sends a value with "://" to whatever URL it names.
_ENDPOINT = re.compile(
    r"/?[A-Za-z0-9_][A-Za-z0-9_-]*"
    r"(?:/[!\"$->@-\[\]-~]*)?"
    r"(?:\?[!\"$-\[\]-~]*)?"
)
# jq's module keywords read files; `.include` and {include: 1} are plain data.
_JQ_STRING = re.compile(r'"(?:\\.|[^"\\])*"', re.DOTALL)
_JQ_MODULES = re.compile(r'(?<![.$\w"])(?:import|include)(?![\w:])|modulemeta')
# "REV:path", where a ":" inside braces (a reflog date) belongs to REV.
_REV_PATH = re.compile(r"((?:[^:{]|\{[^}]*\})+):(.*)", re.DOTALL)


def _refused(message: str, action: str) -> dict[str, Any]:
    return JetsamError(
        error="bad_argument", message=message, suggested_action=action, recoverable=True
    ).to_dict()


def bad_argument(name: str, value: str) -> dict[str, Any]:
    return _refused(
        f"{name} {value!r} begins with '-', so git would read it as an option.",
        "Pass a value that does not begin with '-'. Options are separate parameters.",
    )


def check_refs(**named: str | None) -> dict[str, Any] | None:
    """Return a bad_argument error for the first value that begins with '-'."""
    for name, value in named.items():
        if value is not None and value.startswith("-"):
            return bad_argument(name, value)
    return None


def _git_error(stderr: str, action: str | None = None) -> dict[str, Any]:
    message, _, _ = cap_text(stderr.strip(), DEFAULT_MAX_BYTES)
    return JetsamError(
        error="git_error", message=message, suggested_action=action, recoverable=True
    ).to_dict()


def cap_text(text: str, max_bytes: int) -> tuple[str, bool, int]:
    """Cut text at max_bytes of UTF-8. Returns (text, truncated, total_bytes)."""
    data = text.encode()
    total = len(data)
    if total <= max_bytes:
        return text, False, total
    return data[:max_bytes].decode(errors="ignore"), True, total


def _size(value: Any) -> int:
    """UTF-8 bytes of a value as compact JSON."""
    text = json.dumps(value, default=str, ensure_ascii=False, separators=(",", ":"))
    return len(text.encode())


def _has_modules(filter_: str) -> bool:
    """True if a jq filter may load a module file.

    Words inside string literals are data. A "#" starts a comment, which can
    hide a quote, so such a filter is checked as it stands.
    """
    if "modulemeta" in filter_:  # also works inside "\\(...)"
        return True
    code = filter_ if "#" in filter_ else _JQ_STRING.sub(" ", filter_)
    return _JQ_MODULES.search(code) is not None


def cap_tail(text: str, max_bytes: int) -> tuple[str, bool, int]:
    """Like cap_text, but keep the end (a log's error is there) and say so."""
    data = text.encode()
    total = len(data)
    if total <= max_bytes:
        return text, False, total
    note = "[start of log cut]\n"
    tail = data[total - max(max_bytes - len(note), 0):]
    return note + tail.decode(errors="ignore"), True, total


def cap_list(items: list[Any], max_bytes: int) -> tuple[list[Any], bool]:
    """Drop whole trailing entries until the JSON size fits max_bytes."""
    size = 2  # the brackets
    count = 0
    for item in items:
        size += _size(item) + (1 if count else 0)  # and the comma
        if size > max_bytes:
            break
        count += 1
    return items[:count], count < len(items)


def cap_entries(items: list[Any], max_bytes: int) -> tuple[list[Any], bool]:
    """cap_list, but a first entry over the cap gives a cut prefix of it."""
    kept, cut = cap_list(items, max_bytes)
    if cut and not kept:
        text = json.dumps(items[0], default=str, ensure_ascii=False, separators=(",", ":"))
        keep = max_bytes
        while True:  # escaping and framing must fit under the cap too
            kept = [{"text": cap_text(text, keep)[0], "truncated": True}]
            over = _size(kept) - max_bytes
            if over <= 0 or keep <= 0:
                break
            keep = max(keep - over, 0)
    return kept, cut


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

    kept, cut = cap_entries(entries, max_bytes)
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
    """One commit (metadata, stat, optional patch) or one file at a revision.

    `rev` may be "REV:path", which is the same as rev=REV with path=path.
    """
    if (err := check_refs(rev=rev)) is not None:
        return err
    if path is None and (spec := _REV_PATH.fullmatch(rev)):
        rev, path = spec.group(1), spec.group(2)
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

    # Resolve first: `git show <annotated tag>` prints the tag before the commit.
    found = run_git_sync(
        ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}"],
        cwd=root, timeout=READ_TIMEOUT,
    )
    if not found.ok:
        return _git_error(
            f"{rev!r} is not one commit.",
            "Pass one commit, tag or branch, or REV:path for a file. "
            "For a range use log (jetsam log --rev A..B) or diff.",
        )
    sha = found.stdout.strip()

    fmt = "%H%x00%an%x00%aI%x00%s%x00%b"
    meta = run_git_sync(
        ["show", "--no-patch", f"--format={fmt}", sha, "--"], cwd=root, timeout=READ_TIMEOUT
    )
    if not meta.ok:
        return _git_error(meta.stderr)
    full_sha, author, date, subject, message = meta.stdout.rstrip("\n").split("\x00", 4)

    budget = max_bytes
    total = 0
    cut = False

    def take(text: str) -> str:
        """Cut one text part to what is left of the shared budget."""
        nonlocal budget, total, cut
        kept, was_cut, size = cap_text(text, budget)
        budget -= len(kept.encode())
        total += size
        cut = cut or was_cut
        return kept

    out: dict[str, Any] = {"repo_root": repo_root, "sha": full_sha}
    out.update({"author": take(author), "date": date, "subject": take(subject)})
    if message.strip():
        out["body"] = take(message.strip())
    if stat:
        ns = run_git_sync(
            ["show", "--numstat", "--format=", sha, "--"], cwd=root, timeout=READ_TIMEOUT
        )
        files = parse_numstat(ns.stdout) if ns.ok else []
        out["files"], files_cut = cap_list(files, budget)
        if out["files"]:
            budget -= _size(out["files"])
        total += _size(files)
        cut = cut or files_cut
    if patch:
        pt = run_git_sync(["show", "--format=", sha, "--"], cwd=root, timeout=READ_TIMEOUT)
        if not pt.ok:
            return _git_error(pt.stderr)
        out["patch"] = take(pt.stdout)
    out.update(_cut_notice(cut, total))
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
    kept, cut = cap_entries(data, max_bytes)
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
    if run_id < 1:
        return _refused(
            f"run_id {run_id} is not a run id.", "Pass the databaseId that runs returns."
        )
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
    # With a log to show, the jobs get at most half of the cap.
    kept, cut = cap_entries(jobs, max_bytes // 2 if log_failed else max_bytes)
    total = _size(jobs) if jobs else 0
    out.update({"repo_root": repo_root, "jobs": kept})
    if log_failed:
        okl, so, se = platform._run_gh(
            ["run", "view", str(run_id), "--log-failed"], timeout=READ_TIMEOUT
        )
        if not okl:
            return _gh_error(se)
        text, log_cut, log_total = cap_tail(so, max_bytes - (_size(kept) if kept else 0))
        out["log_failed"] = text
        cut = cut or log_cut
        total += log_total
    out.update(_cut_notice(cut, total))
    return out


def _run_jq(filter_: str, text: str) -> tuple[bool, str]:
    """Run jq on `text` with an empty environment. Returns (ok, output or error).

    The leading space keeps a filter from being read as a jq option.
    """
    exe = shutil.which("jq")
    if exe is None:
        return False, "the jq parameter needs the jq program; it is not on PATH"
    try:
        proc = subprocess.run(
            [exe, "-r", "-c", f" {filter_}"], input=text, capture_output=True,
            encoding="utf-8", errors="replace", env={}, timeout=READ_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return False, f"jq timed out after {READ_TIMEOUT}s"
    return (True, proc.stdout) if proc.returncode == 0 else (False, proc.stderr)


def api_get(
    root: str,
    endpoint: str,
    jq: str | None = None,
    paginate: bool = False,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> dict[str, Any]:
    """GET any GitHub API endpoint. Never sends a body or a method.

    `jq` runs here, not in gh, so that the filter cannot read the environment.
    """
    if "://" in endpoint or not _ENDPOINT.fullmatch(endpoint):
        return _refused(
            f"endpoint {endpoint!r} is not a relative GitHub API path.",
            "Pass a path such as repos/{owner}/{repo}/pulls: no scheme, host, "
            "spaces or leading '-'. Percent-encode other characters.",
        )
    if jq and (_has_modules(jq) or "\x00" in jq):
        return _refused(
            "jq filters cannot use import, include or modulemeta.",
            "Write the filter without modules. In a filter with a '#' comment, these "
            "words are refused even inside strings: remove the comment.",
        )
    gh = _github(root)
    if isinstance(gh, dict):
        return gh
    repo_root, platform = gh
    # No -X/-f/-F/--input is ever added, and the grammar refuses a leading '-'.
    args = ["api", endpoint]
    if paginate:
        args.append("--paginate")
    ok, stdout, stderr = platform._run_gh(args, timeout=READ_TIMEOUT)
    if not ok:
        return _gh_error(stderr)
    if jq:
        ok, stdout = _run_jq(jq, stdout)
        if not ok:
            message, _, _ = cap_text(stdout.strip(), DEFAULT_MAX_BYTES)
            return JetsamError(error="jq_error", message=message, recoverable=True).to_dict()
    data: Any = stdout  # jq's text as is: parsing it would change "1.10" or "true"
    if not jq:
        with contextlib.suppress(json.JSONDecodeError):
            data = json.loads(stdout)
    total = len(stdout.encode())
    out: dict[str, Any] = {"repo_root": repo_root}
    if total <= max_bytes:
        out["data"] = data
        return out
    if isinstance(data, list) and (kept := cap_list(data, max_bytes)[0]):
        out["data"] = kept
    else:  # one object, plain text, or a first entry that is over the cap
        out["text"] = cap_text(stdout, max_bytes)[0]
    out.update({"truncated": True, "total_bytes": total})
    return out


def _gh_error(message: Any) -> dict[str, Any]:
    text, _, _ = cap_text(str(message).strip(), DEFAULT_MAX_BYTES)
    return JetsamError(error="gh_error", message=text, recoverable=True).to_dict()
