"""MCP server for jetsam — exposes git workflow tools to agents."""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from jetsam.mcp.tools import register_tools

mcp = FastMCP("jetsam", instructions=(
    "jetsam is a git workflow accelerator. "
    "Read verbs, no plan or confirm needed, replace raw git/gh reads: "
    "log (git log), show (git show), diff, runs (gh run list), run_view (gh run view), "
    "api_get (gh api GET). Output is capped at 20,000 bytes; raise max_bytes per call. "
    "Use workflow tools (status, save, sync) for common operations. "
    "Mutating tools (save, sync) return plans that must be confirmed with confirm(). "
    "Use the git tool for any git operation not covered by workflow tools. "
    "All errors are returned as {error, message, recoverable} dicts. "
    "Check for the 'error' key to detect failures."
))

register_tools(mcp)


def serve_stdio() -> None:
    """Run the MCP server with stdio transport."""
    mcp.run(transport="stdio")


def serve_sse() -> None:
    """Run the MCP server with SSE transport."""
    mcp.run(transport="sse")
