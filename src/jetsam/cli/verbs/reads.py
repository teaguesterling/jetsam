"""Read verbs for the CLI: show, runs, run-view, api-get.

Same functions as the MCP tools (`jetsam.core.reads`). Default output is plain text, no envelope
(`--json` before the verb gives the MCP tool's dict as compact JSON); `run-view` is JSON.
`jetsam show` replaces the old pass-through to `git show`; use
`jetsam show REV --patch` for the diff text.
"""

import json
import os
from typing import Any

import click

from jetsam.core import reads


def _json(data: Any) -> str:
    return json.dumps(data, separators=(",", ":"), default=str, ensure_ascii=False)


def _notice(result: dict[str, Any]) -> str:
    if not result.get("truncated"):
        return ""
    return f"[truncated: output cut, full size {result.get('total_bytes', result.get('total'))};" \
           " raise --max-bytes]\n"


def _emit(ctx: click.Context, result: dict[str, Any], text: str | None = None) -> None:
    """Print `text` (plain, no envelope) or, with --json, the whole result."""
    if "error" in result:
        click.echo(f"  \u2717 {result['message']}", err=True)
        ctx.exit(1)
        return
    if text is None or ctx.obj.get("json"):
        click.echo(_json(result))
        return
    notice = _notice(result)
    if notice and not text.endswith("\n"):
        notice = "\n" + notice
    click.echo(text + notice, nl=False)


_MAX = click.option(
    "--max-bytes", default=reads.DEFAULT_MAX_BYTES, show_default=True,
    help="Cap on output bytes",
)


@click.command()
@click.argument("rev", default="HEAD")
@click.option("--path", default=None, help="Show this file as it was at REV")
@click.option("--patch", is_flag=True, help="Include the diff text")
@click.option("--no-stat", is_flag=True, help="Leave out per-file counts")
@_MAX
@click.pass_context
def show(
    ctx: click.Context, rev: str, path: str | None, patch: bool, no_stat: bool, max_bytes: int
) -> None:
    """Show one commit (metadata, stat, --patch) or one file at a revision."""
    r = reads.show(os.getcwd(), rev, path, not no_stat, patch, max_bytes)
    if "error" in r or "content" in r:
        _emit(ctx, r, r.get("content"))
        return
    text = f"{r['sha'][:7]} {r['date']} {r['author']}\n{r['subject']}\n"
    if r.get("body"):
        text += f"\n{r['body']}\n"
    if r.get("files"):
        text += "\n" + "".join(
            f"{f['added'] if f['added'] is not None else '-'}\t"
            f"{f['deleted'] if f['deleted'] is not None else '-'}\t{f['path']}\n"
            for f in r["files"]
        )
    if "patch" in r:
        text += "\n" + r["patch"]
    _emit(ctx, r, text)


@click.command()
@click.option("--branch", default=None)
@click.option("--workflow", default=None)
@click.option("--status", default=None)
@click.option("--limit", default=20, show_default=True)
@_MAX
@click.pass_context
def runs(
    ctx: click.Context, branch: str | None, workflow: str | None, status: str | None,
    limit: int, max_bytes: int,
) -> None:
    """List GitHub Actions runs (replaces gh run list)."""
    r = reads.runs(os.getcwd(), branch, workflow, status, limit, max_bytes)
    text = "".join(
        f"{x.get('databaseId')} {x.get('conclusion') or x.get('status')} {x.get('headBranch')} "
        f"{(x.get('headSha') or '')[:7]} {x.get('name')} {x.get('createdAt')}\n"
        for x in r.get("runs", [])
    )
    _emit(ctx, r, text)


@click.command("run-view")
@click.argument("run_id", type=int)
@click.option("--log-failed", is_flag=True, help="Include the failed-step log")
@_MAX
@click.pass_context
def run_view(ctx: click.Context, run_id: int, log_failed: bool, max_bytes: int) -> None:
    """Show one Actions run: jobs, steps, optional failed log (replaces gh run view)."""
    _emit(ctx, reads.run_view(os.getcwd(), run_id, log_failed, max_bytes))  # JSON only


@click.command("api-get")
@click.argument("endpoint")
@click.option("--jq", default=None, help="jq filter applied by gh")
@click.option("--paginate", is_flag=True)
@_MAX
@click.pass_context
def api_get(
    ctx: click.Context, endpoint: str, jq: str | None, paginate: bool, max_bytes: int
) -> None:
    """GET a GitHub API endpoint; never writes (replaces gh api reads)."""
    r = reads.api_get(os.getcwd(), endpoint, jq, paginate, max_bytes)
    if "error" in r:
        _emit(ctx, r)
        return
    if "text" in r:
        text = r["text"]
    else:
        data = r.get("data")
        text = data if isinstance(data, str) else _json(data)
    _emit(ctx, r, text)
