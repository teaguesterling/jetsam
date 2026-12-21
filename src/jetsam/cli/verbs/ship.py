"""ship verb — stage + commit + push + PR in one go."""

import click

from jetsam.config.manager import load_config
from jetsam.core.executor import execute_plan
from jetsam.core.output import JetsamError, format_json
from jetsam.core.planner import Plan, plan_ship
from jetsam.core.plans import generate_plan_id
from jetsam.core.state import build_state


@click.command()
@click.option("-m", "--message", default=None, help="Commit message and PR title")
@click.option(
    "--include", multiple=True, help="Glob pattern for files to include (repeatable)"
)
@click.option("--exclude", default=None, help="Glob pattern for files to exclude")
@click.option("--to", "target", default=None, help="Target branch for PR (default: main/master)")
@click.option("--no-pr", is_flag=True, help="Skip PR creation")
@click.option("--draft", is_flag=True, help="Create PR as draft")
@click.option("--merge", is_flag=True, help="Also merge the PR after creating it")
@click.option("--force-with-lease", is_flag=True, help="Force push with lease")
@click.option("-f", "--force", is_flag=True, help="Force push")
@click.option("--dry-run", is_flag=True, help="Show plan without executing")
@click.option("--execute", "auto_execute", is_flag=True, help="Execute without prompting")
@click.pass_context
def ship(
    ctx: click.Context,
    message: str | None,
    include: tuple[str, ...],
    exclude: str | None,
    target: str | None,
    no_pr: bool,
    draft: bool,
    merge: bool,
    force_with_lease: bool,
    force: bool,
    dry_run: bool,
    auto_execute: bool,
) -> None:
    """Full pipeline: stage, commit, push, open PR.

    Combines save + push + PR creation in a single command.
    """
    state = build_state()
    config = load_config(state.repo_root)
    plan_id = generate_plan_id()

    plan = plan_ship(
        state,
        plan_id=plan_id,
        message=message,
        include=list(include) or None,
        exclude=exclude,
        to=target,
        open_pr=False if no_pr else None,
        merge=merge or None,
        draft=draft or None,
        config=config,
        force_with_lease=force_with_lease,
        force=force,
    )

    json_mode = ctx.obj.get("json")

    if plan.error:
        error = JetsamError(error="commit_refused", message=plan.error)
        click.echo(format_json(error.to_dict()) if json_mode else error.format_human())
        ctx.exit(1)

    if dry_run:
        if json_mode:
            click.echo(format_json(plan.to_dict()))
        else:
            _show_plan_human(plan)
        return

    if not auto_execute and not json_mode:
        _show_plan_human(plan)
        if plan.warnings:
            for w in plan.warnings:
                click.echo(f"  \u26a0 {w}")

        choice = click.prompt(
            "  [c]onfirm / [a]bort",
            type=click.Choice(["c", "a"]),
            default="c",
        )
        if choice == "a":
            click.echo("  Aborted.")
            return

    if auto_execute or json_mode:  # the prompt path has already shown them
        for w in plan.warnings:
            click.echo(f"  \u26a0 {w}", err=json_mode)

    result = execute_plan(plan)

    if json_mode:
        click.echo(format_json(result.to_dict()))
    else:
        for step_result in result.results:
            symbol = "\u2713" if step_result.ok else "\u2717"
            msg = step_result.step
            if step_result.step == "stage":
                msg = f"Staged {step_result.details.get('files', 0)} files"
            elif step_result.step == "commit":
                sha = step_result.details.get("sha", "")
                msg = f"Committed: {step_result.details.get('message', '')} ({sha})"
            elif step_result.step == "push":
                remote = step_result.details.get("remote", "origin")
                branch = step_result.details.get("branch", "")
                msg = f"Pushed to {remote}/{branch}"
            elif step_result.step == "pr_create":
                url = step_result.details.get("url", "")
                num = step_result.details.get("number", "")
                msg = f"PR #{num} created: {url}"
            elif step_result.step == "pr_update":
                num = step_result.details.get("number", "")
                msg = f"PR #{num} updated via push"
            elif step_result.step == "pr_merge":
                num = step_result.details.get("number", "")
                msg = f"PR #{num} merged"
            if step_result.error:
                msg = f"{step_result.step}: {step_result.error}"
            click.echo(f"  {symbol} {msg}")

        if result.status != "ok":
            ctx.exit(1)


def _show_plan_human(plan: Plan) -> None:
    click.echo(f"\n  Ship: {plan.params.get('message', plan.verb)}")
    click.echo("  " + "\u2500" * 30)
    for step in plan.steps:
        if step.action == "stage":
            files = step.params.get("files", [])
            click.echo(f"  Stage: {', '.join(files)} ({len(files)} files)")
        elif step.action == "commit":
            click.echo(f"  Commit: \"{step.params.get('message', '')}\"")
        elif step.action == "push":
            remote = step.params.get("remote", "origin")
            branch = step.params.get("branch", "")
            click.echo(f"  Push: {remote}/{branch}")
        elif step.action == "pr_create":
            base = step.params.get("base", "main")
            draft_label = " (draft)" if step.params.get("draft") else ""
            click.echo(f"  PR: Create \u2192 {base}{draft_label}")
        elif step.action == "pr_update":
            click.echo(f"  PR: Update #{step.params.get('number', '')}")
        elif step.action == "pr_merge":
            click.echo(f"  PR: Merge \u2192 {step.params.get('base', '')}")
    click.echo()
