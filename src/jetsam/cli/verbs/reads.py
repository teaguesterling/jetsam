"""Read verbs for the CLI: show, runs, run-view, api-get.

Same functions as the MCP tools (`jetsam.core.reads`). Output is compact JSON,
the same dict the MCP tool returns.
`jetsam show` replaces the old pass-through to `git show`; use
`jetsam show REV --patch` for the diff text.
"""

import json
import os
from typing import Any

import click

from jetsam.core import reads


def _emit(ctx: click.Context, result: dict[str, Any]) -> None:
    if "error" in result:
        click.echo(f"  \u2717 {result['message']}", err=True)
        ctx.exit(1)
        return
    click.echo(json.dumps(result, separators=(",", ":"), default=str))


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
    _emit(ctx, reads.show(os.getcwd(), rev, path, not no_stat, patch, max_bytes))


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
    _emit(ctx, reads.runs(os.getcwd(), branch, workflow, status, limit, max_bytes))


@click.command("run-view")
@click.argument("run_id", type=int)
@click.option("--log-failed", is_flag=True, help="Include the failed-step log")
@_MAX
@click.pass_context
def run_view(ctx: click.Context, run_id: int, log_failed: bool, max_bytes: int) -> None:
    """Show one Actions run: jobs, steps, optional failed log (replaces gh run view)."""
    _emit(ctx, reads.run_view(os.getcwd(), run_id, log_failed, max_bytes))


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
    _emit(ctx, reads.api_get(os.getcwd(), endpoint, jq, paginate, max_bytes))
