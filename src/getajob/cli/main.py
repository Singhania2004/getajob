"""Command-line interface. `getajob open` is the one most people need."""

from __future__ import annotations

import json
import logging
from enum import StrEnum

import typer

from getajob.config import ConfigError, get_settings
from getajob.core import schedule, shortlist
from getajob.core.db import migrate
from getajob.core.health import check_health
from getajob.core.jobs import service as jobs
from getajob.core.profile import ingest, store
from getajob.core.search.questions import review
from getajob.core.search.store import SearchError, load_searches
from getajob.logging_setup import configure_logging

app = typer.Typer(help="Personal AI job-search agent.", no_args_is_help=True)
profile_app = typer.Typer(help="Candidate profile.", no_args_is_help=True)
app.add_typer(profile_app, name="profile")


def _settings():
    try:
        return get_settings()
    except ConfigError as exc:
        typer.secho(f"Config error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc


@app.command()
def init() -> None:
    """Create the data directory and upgrade the database schema."""
    settings = _settings()
    configure_logging(settings)
    migrate(settings)
    typer.echo(f"Database ready at {settings.db_path}")


@app.command()
def health() -> None:
    """Print a JSON health report. Exit code 1 unless status is ok."""
    report = check_health(_settings())
    typer.echo(json.dumps(report, indent=2))
    if report["status"] != "ok":
        raise typer.Exit(code=1)


@profile_app.command("ingest")
def profile_ingest() -> None:
    """Refresh the resume, GitHub and portfolio text used as evidence."""
    settings = _settings()
    configure_logging(settings)
    failed = False
    for reader in (ingest.ingest_resume, ingest.ingest_github, ingest.ingest_portfolio):
        try:
            result = reader(settings)
            typer.echo(f"{result['source']}: {result['chars']} chars from {result['origin']}")
        except ingest.IngestError as exc:
            failed = True
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
    if failed:
        raise typer.Exit(code=1)


@profile_app.command("check")
def profile_check() -> None:
    """Validate profile.yaml after editing it by hand, and record the edit."""
    settings = _settings()
    configure_logging(settings)
    migrate(settings)
    try:
        profile, version = store.load_profile(settings)
    except store.ProfileError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    if profile is None:
        typer.echo("No profile yet. Ask Claude to build it.")
        raise typer.Exit(code=1)
    typer.echo(
        f"OK, version {version}: {len(profile.skills)} skills, {len(profile.experience)} jobs, "
        f"{len(profile.projects)} projects ({settings.profile_path})"
    )


@app.command("searches")
def searches_cmd() -> None:
    """List saved job searches, validating searches.yaml."""
    settings = _settings()
    try:
        searches = load_searches(settings)
    except SearchError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    if not searches:
        typer.echo("No searches yet. Tell Claude what kind of job you want.")
    for s in searches:
        missing = [f for q in review(s)["ask_now"] for f in q["fields"]]
        state = "paused" if not s.active else f"missing {missing}" if missing else "ready"
        typer.echo(f"{s.id}: {', '.join(s.roles)} ({state})")


@app.command()
def discover(
    search: str | None = typer.Option(None, help="Search id. Default: all active searches."),
    source: list[str] | None = typer.Option(None, help="Only this source; repeatable."),
) -> None:
    """Fetch new jobs. Suitable for a scheduler: needs no Claude."""
    settings = _settings()
    configure_logging(settings)
    migrate(settings)
    try:
        report = jobs.discover(settings, search, source or None)
    except (SearchError, ConfigError) as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(json.dumps(report, indent=2, ensure_ascii=False))


@app.command()
def daily() -> None:
    """The search your computer starts by itself. Slower than `discover`; never uses the AI."""
    settings = _settings()
    configure_logging(settings)
    migrate(settings)
    from getajob.core.jobs.daily import run

    result = run(settings, schedule.notify)
    logging.getLogger("getajob.daily").info(result)
    typer.echo(result)


class Switch(StrEnum):
    on = "on"
    off = "off"
    status = "status"


@app.command("schedule")
def schedule_cmd(
    switch: Switch = typer.Argument(Switch.status),  # noqa: B008
    at: str = typer.Option(schedule.DEFAULT_TIME, help="Time of day, for example 09:00."),
) -> None:
    """Turn the daily search on or off, or see whether it is on."""
    settings = _settings()
    configure_logging(settings)
    migrate(settings)
    try:
        if switch is Switch.on:
            schedule.turn_on(settings, at)
        elif switch is Switch.off:
            schedule.turn_off(settings)
    except schedule.ScheduleError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    now = schedule.status()
    typer.echo(f"The daily search is on, at {now}." if now else "The daily search is off.")


@app.command()
def descriptions() -> None:
    """Fetch missing job descriptions, a few per run. LIVE requests to job sites."""
    settings = _settings()
    configure_logging(settings)
    migrate(settings)
    typer.echo(json.dumps(jobs.fetch_descriptions(settings), indent=2))


@app.command("jobs")
def jobs_cmd(
    search: str | None = typer.Option(None, help="Search id."),
    query: str | None = typer.Option(None, help="Job title to look for."),
    company: str | None = typer.Option(None),
    limit: int = typer.Option(20),
) -> None:
    """List stored open jobs."""
    settings = _settings()
    configure_logging(settings)
    migrate(settings)
    try:
        found = jobs.list_jobs(settings, search, query=query, company=company, limit=limit)
    except SearchError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"{found['total']} jobs")
    for j in found["jobs"]:
        place = "; ".join(j.get("locations", [])) or "?"
        extra = " | ".join(j[k] for k in ("work_mode", "experience", "salary") if k in j)
        typer.echo(f"{j['id']:>5}  {j['title']} - {j['company']} ({place}) {extra}")
        for url in j.get("urls", {}).values():
            typer.echo(f"       {url}")


@app.command("open")
def open_cmd(
    port: int = typer.Option(8765, help="Local port."),
    browser: bool = typer.Option(True, help="Open the page in your browser."),
) -> None:
    """Open your shortlist in the browser. Runs only on this computer; Ctrl+C stops it."""
    settings = _settings()
    configure_logging(settings)
    migrate(settings)
    from getajob.web.app import serve

    serve(settings, port, browser)


@app.command()
def prune(
    apply: bool = typer.Option(False, "--apply", help="Remove them. A backup is made first."),
) -> None:
    """Show, and with --apply remove, stored jobs unrelated to every saved search."""
    settings = _settings()
    configure_logging(settings)
    migrate(settings)
    try:
        report = shortlist.prune(settings, apply)
    except SearchError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(json.dumps(report, indent=2, ensure_ascii=False))


@app.command()
def reset(yes: bool = typer.Option(False, "--yes", help="Do not ask first.")) -> None:
    """Start over: move the profile, searches, jobs and applications into a backup folder."""
    settings = _settings()
    if not yes:
        typer.confirm("Empty getajob and start over? Your data is kept in a backup.", abort=True)
    from getajob.core.reset import ResetError, start_over

    try:
        folder = start_over(settings)
    except ResetError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"Done. Your old data is in {folder}" if folder else "There was nothing to reset.")


@app.command("mcp")
def mcp_cmd() -> None:
    """Run the MCP server over stdio (launched by Claude Desktop / Claude Code)."""
    _settings()
    from getajob.mcp.server import run

    run()
