"""log verb — condensed commit history."""

import json

import click

from jetsam.core import reads
from jetsam.core.output import format_human_log, format_json

LOG_FORMAT = "%H%x00%h%x00%an%x00%aI%x00%s"


@click.command()
@click.option("-n", "--count", default=10, help="Number of commits to show")
@click.option("--branch", "--rev", "branch", default=None, help="Branch, ref or A..B")
@click.option("--path", "paths", multiple=True, help="Only commits touching this path")
@click.option("--author", default=None)
@click.option("--grep", default=None, help="Only commits whose message matches")
@click.option("--since", default=None, help='e.g. "2 weeks ago"')
@click.option("--all", "all_refs", is_flag=True, help="Every ref")
@click.option("--stat", is_flag=True, help="Per-file counts (JSON output)")
@click.option("--body", is_flag=True, help="Message body (JSON output)")
@click.option(
    "--max-bytes", default=reads.DEFAULT_MAX_BYTES, show_default=True,
    help="Cap on output bytes",
)
@click.pass_context
def log(
    ctx: click.Context, count: int, branch: str | None, paths: tuple[str, ...],
    author: str | None, grep: str | None, since: str | None, all_refs: bool,
    stat: bool, body: bool, max_bytes: int,
) -> None:
    """Show condensed commit history (paths, ranges, author, grep, since, stat, body)."""
    result = reads.log_commits(
        ".", n=count, rev=branch, paths=list(paths) or None, author=author, grep=grep,
        since=since, all_refs=all_refs, stat=stat, body=body, max_bytes=max_bytes,
    )
    if isinstance(result, dict):
        click.echo(f"  \u2717 {result['message']}", err=True)
        ctx.exit(1)
        return

    cut = bool(result) and bool(result[-1].get("truncated"))
    if stat or body or (cut and ctx.obj.get("json")):
        # Compact for the new shapes, and for a cut list so that it stays near the cap.
        click.echo(json.dumps(result, separators=(",", ":"), default=str, ensure_ascii=False))
    elif ctx.obj.get("json"):
        click.echo(format_json(result))
    else:
        click.echo(format_human_log(result))
