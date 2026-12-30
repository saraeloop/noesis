from __future__ import annotations

from argparse import Namespace
from pathlib import Path
from typing import Iterator, Optional
from collections.abc import Collection
import io
import json
import os
import re
import stat
import sys
from contextlib import contextmanager, redirect_stdout, redirect_stderr

import click
import typer

from noesis.cli.context import GlobalOptions, ListedRun, build_context
from noesis.cli.errors import EXIT_USAGE
from noesis.cli.registry import HELP_COMMANDS, QUICK_START
from noesis.cli.render.plain import PlainRenderer
from noesis.cli.render.richy import RichRenderer
from noesis.cli.theme import build_theme_tokens, outcome_badge, normalize_outcome
from noesis.cli.verification_input import parse_verify_args
from noesis.cli.view_models import (
    build_episode_dashboard,
    build_episode_dashboard_from_payloads,
)
from noesis.cli.formatters import format_duration
from noesis.cli.query import (
    ViewSource, episode_events, iter_events, read_summary, remote_events, remote_summary, view_source,
)
from noesis.io import _check_artifact, _check_directory
from noesis.cli.terminal import display_row
from noesis.cli.content.home import build_home_screen, RecentEpisode, LastEpisodeInfo
from noesis.trace.schema import SUMMARY_SCHEMA_VERSION
from noesis.runtime.paths import resolve_noesis_paths
from noesis.infrastructure.layout_migration import migrate_layout
from noesis.usecases.process_registry import ProcessRegistryService


try:  # pragma: no cover - optional Rich import
    from rich.console import Console
    from rich.theme import Theme
    _HAS_RICH = True
except Exception:  # noqa: BLE001
    Console = None  # type: ignore[assignment]
    Theme = None  # type: ignore[assignment]
    _HAS_RICH = False


app = typer.Typer(
    name="noesis",
    help=f"Noesis CLI — run, verify, and inspect episodes. Start with {QUICK_START}",
    add_completion=False,
    context_settings={"help_option_names": ["-h", "--help"]},
)

# Newer Typer bundles Click. Its usage errors no longer subclass click.UsageError.
_UsageError = getattr(typer, "_click", click).exceptions.UsageError

_CLI_SCHEMA_VERSION = "cli/1.1"
_CLI_COMPAT_MIN = "cli/1.0"
_CLI_COMPAT_MAX = "cli/1.x"
_CLI_VERSION_RE = re.compile(r"^cli/(?P<major>\d+)\.(?P<minor>\d+|x)$")
_LAST_ARGV: list[str] | None = None

# Valid outcome values per ADR-010 (verification layer)
_VALID_OUTCOMES = frozenset({"success", "success_unverified", "goal_not_achieved", "error"})


def _select_renderer(ctx, *, json_output: bool, quiet: bool, force_rich: bool):
    if json_output or quiet or os.environ.get("NO_COLOR"):
        return PlainRenderer(quiet=quiet)
    if not _HAS_RICH:
        return PlainRenderer(quiet=quiet)
    if not ctx.isatty and not force_rich:
        return PlainRenderer(quiet=quiet)
    theme_tokens = build_theme_tokens()
    console = Console(
        theme=Theme(theme_tokens.styles),
        force_terminal=force_rich,
        soft_wrap=True,
    )
    return RichRenderer(console, quiet=quiet)


def _fetch_recent_episodes(ctx, *, limit: int = 5) -> list[tuple[Path, os.stat_result, RecentEpisode]]:
    try:
        rows = ctx.listed_runs(limit)
    except Exception:  # noqa: BLE001
        return []

    episodes: list[tuple[Path, os.stat_result, RecentEpisode]] = []
    for root, identity, raw in rows:
        try:
            row = display_row(root, identity, raw)
            success_val = row.get("success")
            success = None
            if isinstance(success_val, bool):
                success = success_val
            elif isinstance(success_val, int):
                success = bool(success_val)
            started_at = row.get("started_at") or ""
            time_str = started_at[11:16] if len(started_at) >= 16 else "--:--"
            episode_id = row.get("episode_id", "") or ""
            task = row.get("task", "") or ""
            outcome = normalize_outcome(
                row.get("outcome"),
                status=row.get("status"),
                success=row.get("success"),
            )
            status_label = outcome_badge(outcome).label
            episode = RecentEpisode(
                time_str=time_str or "--:--",
                episode_short=episode_id[:12] if len(episode_id) > 12 else (episode_id or "—"),
                episode_id=episode_id,
                status=status_label,
                task=(task[:50] + "…" if len(task) > 50 else task) or "(no task)",
                duration=format_duration(row.get("duration_sec")) or "—",
                outcome=outcome,
                success=success,
            )
            episodes.append((root, identity, episode))
        except Exception:  # noqa: BLE001
            continue
    return episodes


def _fetch_last_episode_info(recent: list[tuple[Path, os.stat_result, RecentEpisode]]) -> LastEpisodeInfo | None:
    if not recent:
        return None
    root, identity, last = recent[0]
    rule_id = None
    score = None
    message = None
    try:
        events = list(iter_events(root, identity=identity)) if root.name == last.episode_id else []
        for evt in reversed(events):
            if evt.get("event_type") == "run.resume":
                break
            payload = evt.get("payload", {}) if isinstance(evt, dict) else {}
            # Governance decisions carry veto metadata
            if evt.get("phase") == "governance":
                rule_id = payload.get("rule_id") or payload.get("details", {}).get("rule_id")
                score = payload.get("score")
                message = payload.get("message") or payload.get("details", {}).get("reason")
                break
    except Exception:  # noqa: BLE001
        pass
    return LastEpisodeInfo(
        episode_id=last.episode_id,
        status=last.status,
        duration=last.duration,
        task=last.task,
        outcome=last.outcome,
        success=last.success,
        rule_id=rule_id,
        score=score,
        message=message,
    )


def _render_home(
    renderer,
    ctx,
    *,
    show_details: bool = True,
    prompt_for_details: bool = False,
) -> None:
    sources = _fetch_recent_episodes(ctx)
    recent = [episode for _, _, episode in sources]
    last_episode_id = recent[0].episode_id if recent else None
    last_episode_info = _fetch_last_episode_info(sources)
    config_mapping = ctx.config_snapshot.to_mapping() if hasattr(ctx.config_snapshot, "to_mapping") else {}
    screen = build_home_screen(
        ctx.version,
        config_snapshot=config_mapping,
        recent_episodes=recent,
        last_episode_id=last_episode_id,
        last_episode_info=last_episode_info,
    )
    renderer.print_home(screen)

    if show_details:
        renderer.print_home_details(screen)


def _normalize_cli_version(requested: str | None) -> tuple[str | None, int | None, str | None]:
    if requested is None:
        return _CLI_SCHEMA_VERSION, None, None
    match = _CLI_VERSION_RE.match(requested.strip())
    if not match:
        return None, 2, "invalid cli version (expected cli/MAJOR.MINOR)"
    major = int(match.group("major"))
    if major != 1:
        return None, 3, "unsupported cli version"
    return _CLI_SCHEMA_VERSION, None, None


class _ReportError(Exception):
    """Only bounded, caller-safe reasons may be included in the diagnostic."""


def _run_artifacts(root: Path, identity: os.stat_result) -> dict[str, tuple[int, ...]]:
    artifacts = {}
    for name in ("summary.json", "events.jsonl", "state.json", "manifest.json"):
        path = _check_artifact(root, name, identity=identity)
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            raise _ReportError("unsafe artifact")
        # Reading the summary can update access time. Compare only identity and change metadata.
        artifacts[name] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return artifacts


def _run_summary(
    root: Path, identity: os.stat_result, episode_id: str, artifacts: Collection[str], *, nonterminal: bool,
) -> dict:
    if nonterminal:
        # A later continuation must not supply this attempt's outcome.
        return {}
    if "manifest.json" not in artifacts:
        raise _ReportError("manifest unavailable")
    if "summary.json" not in artifacts:
        raise _ReportError("summary unavailable")
    summary = read_summary(root, identity=identity)
    if not isinstance(summary, dict):
        raise _ReportError("summary unavailable")
    if summary.get("episode_id") != episode_id:
        raise _ReportError("summary ID mismatch")
    outcome = summary.get("outcome")
    if not isinstance(outcome, str) or not outcome.strip():
        raise _ReportError("outcome unavailable")
    return summary


def _build_run_envelope(
    *,
    episode_id: str,
    episode_dir: Path,
    artifacts: dict[str, str],
    summary: dict,
    workspace: Path | None,
    verify_provided: bool,
    argv: list[str],
) -> dict[str, object]:
    """Build the cli/1.0 RunResult envelope per ADR-011.

    The Go UI MUST use this envelope for artifact paths.
    Scanning the filesystem is forbidden for run boundary integration.

    Required fields: cli, episode_id, episode_dir, artifacts, outcome, adapter_result, capabilities
    Optional fields: verification, invocation
    """
    # Validate outcome against ADR-010 (defense-in-depth)
    outcome = summary.get("outcome")
    if outcome and outcome not in _VALID_OUTCOMES:
        sys.stderr.write(f"warning: unexpected outcome '{outcome}' in summary\n")

    verification = summary.get("verification") if isinstance(summary.get("verification"), dict) else {}
    capabilities: list[str] = ["execution_map"]
    if isinstance(verification, dict):
        capabilities.append("verification")
        if verification.get("workspace_diff") is not None:
            capabilities.append("workspace_diff")
        if verification.get("snapshots") is not None:
            capabilities.append("snapshots")

    invocation: dict[str, object] = {
        "argv": argv,
        "verify_provided": verify_provided,
    }
    if workspace is not None:
        invocation["workspace"] = str(workspace)

    envelope = {
        "cli": {
            "schema_version": _CLI_SCHEMA_VERSION,
            "compat_min": _CLI_COMPAT_MIN,
            "compat_max": _CLI_COMPAT_MAX,
        },
        "episode_id": episode_id,
        "episode_dir": str(episode_dir),
        "artifacts": artifacts,
        "summary_schema_version": summary.get("schema_version", SUMMARY_SCHEMA_VERSION),
        "outcome": outcome,
        "adapter_result": summary.get("adapter_result"),
        "verification": {
            "provided": verification.get("provided"),
            "passed": verification.get("passed"),
            "error": verification.get("error"),
        },
        "capabilities": sorted(set(capabilities)),
        "invocation": invocation,
    }
    process_block = summary.get("process")
    if isinstance(process_block, dict):
        envelope["process"] = process_block
    return envelope


def _build_view_envelope(
    *,
    episode_id: str,
    source: ViewSource | None,
    dashboard: dict,
) -> dict[str, object]:
    """Build the cli/1.1 ViewResult envelope per ADR-012."""
    artifacts: dict[str, str] = {}
    episode_dir_str: str | None = None
    if source is not None:
        episode_dir_str = str(source.display_path)
        for name in ("summary.json", "events.jsonl", "state.json", "final.json", "manifest.json"):
            try:
                path = _check_artifact(source.root, name, identity=source.identity)
            except OSError:
                continue
            if path.exists():
                key = name.split(".")[0]
                artifacts[key] = name
    return {
        "cli": {
            "schema_version": _CLI_SCHEMA_VERSION,
            "compat_min": _CLI_COMPAT_MIN,
            "compat_max": _CLI_COMPAT_MAX,
        },
        "episode_id": episode_id,
        "episode_dir": episode_dir_str,
        "artifacts": artifacts,
        "dashboard": dashboard,
    }


def _build_ps_envelope(
    *,
    episodes: list[dict],
    limit: int,
    offset: int = 0,
) -> dict[str, object]:
    """Build the cli/1.1 PsResult envelope."""
    return {
        "cli": {
            "schema_version": _CLI_SCHEMA_VERSION,
            "compat_min": _CLI_COMPAT_MIN,
            "compat_max": _CLI_COMPAT_MAX,
        },
        "episodes": episodes,
        "total_count": len(episodes),
        "limit": limit,
        "offset": offset,
    }


def _build_processes_envelope(
    *,
    processes: list[dict],
    limit: int,
    offset: int = 0,
) -> dict[str, object]:
    """Build the cli/1.1 ProcessesResult envelope."""
    return {
        "cli": {
            "schema_version": _CLI_SCHEMA_VERSION,
            "compat_min": _CLI_COMPAT_MIN,
            "compat_max": _CLI_COMPAT_MAX,
        },
        "processes": processes,
        "total_count": len(processes),
        "limit": limit,
        "offset": offset,
    }


def _filter_runs_by_process(rows: list[ListedRun], process: str | None) -> list[ListedRun]:
    """Return rows whose process id or name matches the requested process."""
    if not process:
        return rows
    target = process.strip()
    if not target:
        return rows
    filtered = []
    for source in rows:
        row = source[2]
        proc = row.get("process") if isinstance(row, dict) else None
        if not isinstance(proc, dict):
            continue
        pid = str(proc.get("id") or "")
        pname = str(proc.get("name") or proc.get("process_name") or "")
        if target in {pid, pname}:
            filtered.append(source)
    return filtered


def _build_events_envelope(
    *,
    episode_id: str,
    events: list[dict],
    phase_filter: str | None = None,
) -> dict[str, object]:
    """Build the cli/1.1 EventsResult envelope per ADR-012."""
    return {
        "cli": {
            "schema_version": _CLI_SCHEMA_VERSION,
            "compat_min": _CLI_COMPAT_MIN,
            "compat_max": _CLI_COMPAT_MAX,
        },
        "episode_id": episode_id,
        "events": events,
        "filters": {"phase": phase_filter},
        "event_count": len(events),
    }


@contextmanager
def _reader_errors() -> Iterator[None]:
    """Keep selection failures visible in commands without a dedicated error envelope."""
    from noesis.trace.events import EventLogIntegrityError

    try:
        yield
    except (OSError, ValueError, EventLogIntegrityError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from exc


def _reader_ports(ctx: typer.Context, local: list[str] | None) -> list[str]:
    return [*(ctx.find_root().params.get("port") or []), *(local or [])]


def _show_version(value: bool) -> None:
    if value:
        from noesis import __version__

        typer.echo(f"Noesis {__version__}")
        raise typer.Exit()


@app.callback(invoke_without_command=True)
def home(
    typer_ctx: typer.Context,
    version: bool = typer.Option(
        False, "--version", callback=_show_version, is_eager=True, help="Print the installed version and exit.",
    ),
    compact: bool = typer.Option(False, "--compact", hidden=True),
    debug: bool = typer.Option(False, "--debug", hidden=True),
    verbose: bool = typer.Option(False, "--verbose", help="Verbose output"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Minimal output"),
    json_output: bool = typer.Option(False, "--json", "-j", help="JSON output"),
    force_rich: bool = typer.Option(False, "--force-rich", help="Force Rich output"),
    port: Optional[list[str]] = typer.Option(None, "--port", help="Register runtime port (NAME=SPEC)"),
    full: bool = typer.Option(False, "--full", help="Show the full home dashboard"),
) -> None:
    if typer_ctx.invoked_subcommand:
        return
    options = GlobalOptions(verbose=verbose, quiet=quiet, json=json_output, force_rich=force_rich)
    options.normalize()
    ctx = build_context(options, port_specs=port or [])
    renderer = _select_renderer(ctx, json_output=json_output, quiet=quiet, force_rich=force_rich)
    # Only show detailed home when explicitly requested via --full
    show_details = bool(full)
    _render_home(renderer, ctx, show_details=show_details, prompt_for_details=False)


# These commands have their own 1.0 argument and output contracts. Let the
# existing parsers handle their flags, including help, without re-parsing tasks.
_COMPAT_COMMANDS = {
    "list": "List recent episodes (ps with 1.0 output).",
    "show": "Show an episode summary (1.0 output).",
    "solve": "Run an episode using an adapter or flow.",
    "new": "Report experimental scaffolding status (1.0 compatibility).",
    "migrate": "Rewrite deprecated Python imports with the optional migrate extra.",
}


def _compat_command(typer_ctx: typer.Context) -> None:
    from argparse import RawTextHelpFormatter

    from noesis.cli.errors import EXIT_ERROR, EXIT_USAGE, EXIT_VETO
    from noesis.cli.parser import build_command_parser
    from noesis.cli.registry import COMMANDS
    from noesis.exceptions import NoesisVeto

    name = typer_ctx.info_name
    parser = build_command_parser(name, RawTextHelpFormatter)
    if parser is None:
        raise typer.Exit(code=EXIT_USAGE)
    try:
        args = parser.parse_args(typer_ctx.args)
    except SystemExit as exc:
        raise typer.Exit(code=int(exc.code or 0)) from exc

    parent = typer_ctx.parent.params if typer_ctx.parent else {}
    args.json = args.json or parent.get("json_output", False)
    args.quiet = getattr(args, "quiet", False) or parent.get("quiet", False)
    options = GlobalOptions(
        compact=args.compact or parent.get("compact"),
        verbose=args.verbose or parent.get("verbose", False),
        debug=args.debug or parent.get("debug", False),
        json=args.json,
        quiet=args.quiet,
        force_rich=args.force_rich or parent.get("force_rich", False),
    )
    options.normalize()
    try:
        ctx = build_context(options, port_specs=[*(parent.get("port") or []), *args.port])
        renderer = _select_renderer(
            ctx, json_output=options.json, quiet=options.quiet, force_rich=options.force_rich,
        )
        with ctx.ns.session_provider().use(ctx.session):
            code = COMMANDS[name].run(args, ctx, renderer)
    except NoesisVeto as exc:
        typer.echo(exc.advice or "Vetoed by policy", err=True)
        raise typer.Exit(code=EXIT_VETO) from exc
    except Exception as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=EXIT_USAGE if isinstance(exc, ValueError) else EXIT_ERROR) from exc
    if code:
        raise typer.Exit(code=code)


for _name, _description in _COMPAT_COMMANDS.items():
    app.command(
        _name,
        help=_description,
        hidden=_name not in HELP_COMMANDS,
        context_settings={
            "allow_extra_args": True,
            "ignore_unknown_options": True,
            "allow_interspersed_args": False,
            "help_option_names": [],
        },
    )(_compat_command)


@app.command(help=HELP_COMMANDS["run"].one_liner)
def run(
    task: str = typer.Argument(..., help="Task prompt"),
    workspace: Optional[Path] = typer.Option(None, "--workspace", help="Workspace root for verification"),
    process: Optional[str] = typer.Option(None, "--process", help="Process label for grouping runs"),
    verify_file: Optional[Path] = typer.Option(None, "--verify-file", help="JSON file of verification specs"),
    verify_file_exists: Optional[list[str]] = typer.Option(None, "--verify-file-exists", help="Require file exists"),
    verify_file_contains: Optional[list[str]] = typer.Option(None, "--verify-file-contains", help="Require file contains text"),
    text: Optional[list[str]] = typer.Option(None, "--text", help="Text for --verify-file-contains"),
    verify_only_modified: Optional[list[str]] = typer.Option(None, "--verify-only-modified", help="Only modified paths"),
    verify_no_modifications: bool = typer.Option(False, "--verify-no-modifications", help="Require no modifications"),
    planner: Optional[str] = typer.Option(None, "--planner", help="Planner mode override (minimal|meta)"),
    cli_version: Optional[str] = typer.Option(None, "--cli-version", help="CLI envelope version (cli/1.0)"),
    verbose: bool = typer.Option(False, "--verbose", help="Verbose output"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Minimal output"),
    json_output: bool = typer.Option(False, "--json", "-j", help="JSON output"),
    force_rich: bool = typer.Option(False, "--force-rich", help="Force Rich output"),
    port: Optional[list[str]] = typer.Option(None, "--port", help="Register runtime port (NAME=SPEC)"),
) -> None:
    options = GlobalOptions(verbose=verbose, quiet=quiet, json=json_output, force_rich=force_rich)
    options.normalize()
    ctx = build_context(options, port_specs=port or [])
    renderer = _select_renderer(ctx, json_output=json_output, quiet=quiet, force_rich=force_rich)

    try:
        verify = parse_verify_args(
            verify_file=str(verify_file) if verify_file else None,
            verify_file_exists=verify_file_exists,
            verify_file_contains=verify_file_contains,
            verify_texts=text,
            verify_only_modified=verify_only_modified,
            verify_no_modifications=verify_no_modifications,
        )
    except ValueError as exc:
        sys.stderr.write(f"usage error: {exc}\n")
        raise typer.Exit(code=2)
    if json_output:
        try:
            import click

            click_ctx = click.get_current_context(silent=True)
            if click_ctx is not None and cli_version is None:
                cli_version = click_ctx.params.get("cli_version")
        except Exception:  # noqa: BLE001
            pass
        _version, error_code, version_error = _normalize_cli_version(cli_version)
        if version_error:
            sys.stderr.write(f"{version_error}\n")
            raise typer.Exit(code=error_code or 3)

    prior_planner = None
    planner_changed = False
    if planner:
        prior_planner = getattr(getattr(ctx, "config_snapshot", None), "planner_mode", None)
        if hasattr(prior_planner, "value"):
            prior_planner = prior_planner.value
        ctx.ns.set(context=ctx.runtime_context, planner_mode=planner)
        planner_changed = True
    try:
        from noesis import _validate_task
        from noesis.core import _run_impl

        _validate_task(task)
        run_context = _run_impl(
            task=task, seed=0, intuition=True, tags=None, using=None,
            context=ctx.runtime_context, workspace=workspace, process_name=process,
            verify=verify, determinism=None, capture_identity=True,
        )
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"runner error: {exc}\n")
        raise typer.Exit(code=3)
    finally:
        if planner_changed:
            ctx.ns.set(context=ctx.runtime_context, planner_mode=prior_planner)
    episode_id = run_context.episode_id
    root = run_context.run_dir
    identity = run_context.directory_identity
    try:
        if identity is None:
            raise _ReportError("directory identity unavailable")
        inventory = _run_artifacts(root, identity)
        summary = _run_summary(
            root, identity, episode_id, inventory, nonterminal=run_context.nonterminal,
        )
        # Finish validation and rendering before emitting even a partial report.
        output = io.StringIO()
        warnings = io.StringIO()
        if json_output:
            with redirect_stderr(warnings):
                envelope = _build_run_envelope(
                    episode_id=episode_id,
                    episode_dir=root,
                    artifacts={Path(name).stem: name for name in inventory},
                    summary=summary,
                    workspace=workspace.expanduser().resolve() if workspace else None,
                    verify_provided=bool(verify),
                    argv=["noesis", "run", task],
                )
            output.write(json.dumps(envelope, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n")
        else:
            with redirect_stdout(output):
                renderer.print_run_summary(episode_id, task, summary)
        if _run_artifacts(root, identity) != inventory:
            raise _ReportError("artifacts changed")
        _check_directory(root, identity)
        sys.stdout.write(output.getvalue())
    except Exception as exc:
        reason = str(exc) if isinstance(exc, _ReportError) else "episode evidence unavailable"
        sys.stderr.write(
            f"cannot report run {episode_id} ({reason}). Execution may already have occurred. "
            "Check the original store before retrying.\n"
        )
        raise typer.Exit(code=3) from None

    if warnings.tell():
        sys.stderr.write(warnings.getvalue())
    if json_output and summary.get("outcome") not in {"success", "success_unverified"}:
        raise typer.Exit(code=1)


@app.command()
def view(
    typer_ctx: typer.Context,
    episode_id: str = typer.Argument(..., help="Episode ID or run directory"),
    fail_on_invalid: bool = typer.Option(
        False, "--fail-on-invalid", help="Validate summary and events, exiting 1 on errors"
    ),
    verbose: bool = typer.Option(False, "--verbose", help="Show KPIs, phases, and timeline"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Minimal output"),
    json_output: bool = typer.Option(False, "--json", "-j", help="JSON output"),
    force_rich: bool = typer.Option(False, "--force-rich", help="Force Rich output"),
    port: Optional[list[str]] = typer.Option(None, "--port", help="Register runtime port (NAME=SPEC)"),
) -> None:
    options = GlobalOptions(verbose=verbose, quiet=quiet, json=json_output, force_rich=force_rich)
    options.normalize()
    ctx = build_context(options, port_specs=_reader_ports(typer_ctx, port))
    renderer = _select_renderer(ctx, json_output=json_output, quiet=quiet, force_rich=force_rich)

    from noesis.trace.events import EventLogIntegrityError

    source = None
    try:
        source = view_source(episode_id, ctx)
        if source is not None:
            vm = build_episode_dashboard(source.root, identity=source.identity, validate=fail_on_invalid)
        else:
            summary = remote_summary(ctx.ns, ctx.runtime_context, episode_id)
            events = list(remote_events(ctx.ns, ctx.runtime_context, episode_id))
            vm = build_episode_dashboard_from_payloads(
                summary=summary, events=events, episode_id=episode_id, validate=fail_on_invalid,
            )
    except (EventLogIntegrityError, OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
        issue = f"Cannot read episode {episode_id}: {exc}"
        if json_output:
            envelope = _build_view_envelope(
                episode_id=episode_id, source=source,
                dashboard={"validation_issues": [issue]},
            )
            sys.stdout.write(json.dumps(envelope) + "\n")
        elif not quiet:
            typer.echo(issue, err=True)
        raise typer.Exit(code=1) from exc
    if json_output:
        envelope = _build_view_envelope(
            episode_id=vm.header.episode_id if vm.header else episode_id,
            source=source,
            dashboard=vm.to_dict(),
        )
        sys.stdout.write(json.dumps(envelope) + "\n")
    else:
        renderer.print_view_compact(vm)
        if verbose:
            renderer.print_view_verbose(vm)
    if fail_on_invalid and vm.validation_issues:
        if not json_output and not quiet:
            for issue in vm.validation_issues:
                typer.echo(issue, err=True)
        raise typer.Exit(code=1)


@app.command(help=HELP_COMMANDS["ps"].one_liner)
def ps(
    typer_ctx: typer.Context,
    limit: int = typer.Option(20, "--limit", help="Number of episodes to show"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Minimal output"),
    json_output: bool = typer.Option(False, "--json", "-j", help="JSON output"),
    force_rich: bool = typer.Option(False, "--force-rich", help="Force Rich output"),
    port: Optional[list[str]] = typer.Option(None, "--port", help="Register runtime port (NAME=SPEC)"),
    process: Optional[str] = typer.Option(None, "--process", help="Filter episodes by process id or name"),
) -> None:
    options = GlobalOptions(quiet=quiet, json=json_output, force_rich=force_rich)
    ctx = build_context(options, port_specs=_reader_ports(typer_ctx, port))
    renderer = _select_renderer(ctx, json_output=json_output, quiet=quiet, force_rich=force_rich)
    with _reader_errors():
        rows = ctx.listed_runs(None if process else limit)
        selected = _filter_runs_by_process(rows, process)[:limit]
        episodes = [display_row(*source) for source in selected]
    if json_output:
        envelope = _build_ps_envelope(episodes=episodes, limit=limit)
        sys.stdout.write(json.dumps(envelope) + "\n")
        return
    renderer.print_list(episodes, quiet=quiet)


@app.command(help=HELP_COMMANDS["processes"].one_liner)
def processes(
    limit: int = typer.Option(20, "--limit", help="Number of processes to show"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Minimal output"),
    json_output: bool = typer.Option(False, "--json", "-j", help="JSON output"),
    force_rich: bool = typer.Option(False, "--force-rich", help="Force Rich output"),
    port: Optional[list[str]] = typer.Option(None, "--port", help="Register runtime port (NAME=SPEC)"),
    process: Optional[str] = typer.Option(None, "--process", help="Filter processes by id or name"),
) -> None:
    options = GlobalOptions(quiet=quiet, json=json_output, force_rich=force_rich)
    ctx = build_context(options, port_specs=port or [])
    renderer = _select_renderer(ctx, json_output=json_output, quiet=quiet, force_rich=force_rich)
    layout = resolve_noesis_paths(workspace=None, runs_dir=ctx.config_snapshot.runs_dir)
    factory = ctx.runtime_context.require("process_registry_factory", "process_registry_factory/1.0")
    registry = factory.create(layout)
    process_service = ProcessRegistryService(registry)
    records = registry.list()
    if process:
        target = process.strip()
        records = [
            item for item in records if item.process_id == target or item.process_name == target
        ]
    records = sorted(records, key=lambda item: item.last_seen_at, reverse=True)[:limit]
    process_rows: list[dict[str, object]] = []
    for record in records:
        status = process_service.liveness_status(record)
        payload = record.to_dict()
        payload["status"] = status
        process_rows.append(
            {
                "process_id": payload["process_id"],
                "process_name": payload["process_name"],
                "kind": payload["kind"],
                "status": payload["status"],
                "last_seen_at": payload["last_seen_at"],
                "last_heartbeat_at": payload["last_heartbeat_at"],
                "active_run_id": payload["active_run_id"],
                "last_run_outcome": payload["last_run_outcome"],
                "next_run_index": payload["next_run_index"],
            }
        )
    if json_output:
        envelope = _build_processes_envelope(processes=process_rows, limit=limit)
        sys.stdout.write(json.dumps(envelope) + "\n")
        return
    renderer.print_ps(process_rows, quiet=quiet)


@app.command(help=HELP_COMMANDS["runs"].one_liner)
def runs(
    typer_ctx: typer.Context,
    process: str = typer.Option(..., "--process", help="Process name or id"),
    limit: int = typer.Option(20, "--limit", help="Number of runs to show"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Minimal output"),
    json_output: bool = typer.Option(False, "--json", "-j", help="JSON output"),
    force_rich: bool = typer.Option(False, "--force-rich", help="Force Rich output"),
    port: Optional[list[str]] = typer.Option(None, "--port", help="Register runtime port (NAME=SPEC)"),
) -> None:
    options = GlobalOptions(quiet=quiet, json=json_output, force_rich=force_rich)
    ctx = build_context(options, port_specs=_reader_ports(typer_ctx, port))
    renderer = _select_renderer(ctx, json_output=json_output, quiet=quiet, force_rich=force_rich)
    with _reader_errors():
        rows = ctx.listed_runs(None)
    filtered = [row for _, _, row in _filter_runs_by_process(rows, process)]
    if limit is not None:
        filtered = filtered[:limit]
    if json_output:
        sys.stdout.write(json.dumps(filtered) + "\n")
        return
    renderer.print_list(filtered, quiet=quiet)


@app.command()
def browse(
    typer_ctx: typer.Context,
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Minimal output"),
    json_output: bool = typer.Option(False, "--json", "-j", help="JSON output"),
    force_rich: bool = typer.Option(False, "--force-rich", help="Force Rich output"),
    port: Optional[list[str]] = typer.Option(None, "--port", help="Register runtime port (NAME=SPEC)"),
) -> None:
    options = GlobalOptions(quiet=quiet, json=json_output, force_rich=force_rich)
    ctx = build_context(options, port_specs=_reader_ports(typer_ctx, port))
    renderer = _select_renderer(ctx, json_output=json_output, quiet=quiet, force_rich=force_rich)
    try:
        from noesis.cli.tui.browse import run_browse
    except Exception as exc:  # noqa: BLE001
        renderer.echo(f"Textual not available: {exc}")
        raise typer.Exit(code=1)
    with _reader_errors():
        rows = ctx.listed_runs(50)
    run_browse(rows)


@app.command()
def events(
    typer_ctx: typer.Context,
    episode_id: str = typer.Argument(..., help="Episode identifier"),
    phase: Optional[str] = typer.Option(
        None,
        "--phase",
        help="Filter by phase (start/observe/plan/act/reflect/insight/terminate/error)",
    ),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Suppress banner"),
    json_output: bool = typer.Option(False, "--json", "-j", help="JSON output (JSONL streaming)"),
    envelope: bool = typer.Option(False, "--envelope", help="JSON envelope output (single object, per ADR-012)"),
    force_rich: bool = typer.Option(False, "--force-rich", help="Force Rich output"),
    port: Optional[list[str]] = typer.Option(None, "--port", help="Register runtime port (NAME=SPEC)"),
) -> None:
    options = GlobalOptions(quiet=quiet, json=json_output or envelope, force_rich=force_rich)
    ctx = build_context(options, port_specs=_reader_ports(typer_ctx, port))

    # Read events (shared by envelope and JSONL modes)
    try:
        all_events = list(episode_events(ctx, episode_id))
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"error: {exc}\n")
        raise typer.Exit(code=1)

    # Apply phase filter if specified
    if phase:
        all_events = [e for e in all_events if e.get("phase") == phase]

    # Envelope mode: single JSON envelope per ADR-012
    if envelope:
        result = _build_events_envelope(
            episode_id=episode_id,
            events=all_events,
            phase_filter=phase,
        )
        sys.stdout.write(json.dumps(result) + "\n")
        return

    # JSONL streaming mode: one compact JSON line per event (backward compat)
    if json_output:
        for event in all_events:
            sys.stdout.write(json.dumps(event, separators=(",", ":")) + "\n")
        return

    # Human-readable output: delegate to argparse command
    from argparse import Namespace
    from noesis.cli.commands.events import COMMAND as EVENTS

    renderer = _select_renderer(ctx, json_output=False, quiet=quiet, force_rich=force_rich)
    args = Namespace(episode_id=episode_id, phase=phase, quiet=quiet, json=False)
    exit_code = EVENTS.render(args, all_events, renderer)
    if exit_code:
        raise typer.Exit(code=exit_code)


@app.command()
def insight(
    typer_ctx: typer.Context,
    episode_id: str = typer.Argument(..., help="Episode identifier"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Suppress banner"),
    json_output: bool = typer.Option(False, "--json", "-j", help="JSON output"),
    force_rich: bool = typer.Option(False, "--force-rich", help="Force Rich output"),
    port: Optional[list[str]] = typer.Option(None, "--port", help="Register runtime port (NAME=SPEC)"),
) -> None:
    from argparse import Namespace
    from noesis.cli.commands.insight import COMMAND as INSIGHT

    options = GlobalOptions(quiet=quiet, json=json_output, force_rich=force_rich)
    ctx = build_context(options, port_specs=_reader_ports(typer_ctx, port))
    renderer = _select_renderer(ctx, json_output=json_output, quiet=quiet, force_rich=force_rich)
    args = Namespace(episode_id=episode_id, phase="insight", quiet=quiet, json=json_output)
    with _reader_errors():
        exit_code = INSIGHT.run(args, ctx, renderer)
    if exit_code:
        raise typer.Exit(code=exit_code)


@app.command("validate-ports")
def validate_ports(
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Suppress output"),
    json_output: bool = typer.Option(False, "--json", "-j", help="JSON output"),
    force_rich: bool = typer.Option(False, "--force-rich", help="Force Rich output"),
    port: Optional[list[str]] = typer.Option(None, "--port", help="Register runtime port (NAME=SPEC)"),
) -> None:
    from argparse import Namespace
    from noesis.cli.commands.validate_ports import COMMAND as VALIDATE

    options = GlobalOptions(quiet=quiet, json=json_output, force_rich=force_rich)
    ctx = build_context(options, port_specs=port or [])
    renderer = _select_renderer(ctx, json_output=json_output, quiet=quiet, force_rich=force_rich)
    args = Namespace(quiet=quiet, json=json_output)
    exit_code = VALIDATE.run(args, ctx, renderer)
    if exit_code:
        raise typer.Exit(code=exit_code)


@app.command()
def diagnostics(
    mode: Optional[str] = typer.Argument(None, help="Optional subcommand: replay"),
    run_a: Optional[Path] = typer.Argument(None, help="First run directory"),
    run_b: Optional[Path] = typer.Argument(None, help="Second run directory"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Suppress output"),
    json_output: bool = typer.Option(False, "--json", "-j", help="JSON output"),
    strict: bool = typer.Option(False, "--strict", help="Exit non-zero on warnings"),
    checks: Optional[str] = typer.Option(None, "--checks", help="Comma-separated list of checks"),
    force_rich: bool = typer.Option(False, "--force-rich", help="Force Rich output"),
    port: Optional[list[str]] = typer.Option(None, "--port", help="Register runtime port (NAME=SPEC)"),
) -> None:
    from argparse import Namespace
    import click
    from noesis.cli.commands.diagnostics import COMMAND as DIAGNOSTICS

    if _LAST_ARGV is not None and "--strict" in _LAST_ARGV:
        strict = True
    if mode == "--strict":
        mode = None
        strict = True

    options = GlobalOptions(quiet=quiet, json=json_output, force_rich=force_rich)
    ctx = build_context(options, port_specs=port or [])
    try:
        config_port = ctx.runtime_context.require(
            "config",
            getattr(ctx.runtime_context.config_port, "__api_version__", "config/1.0-rc1"),
        )
        ctx.config_snapshot = config_port.get()
    except Exception:  # noqa: BLE001
        pass
    renderer = _select_renderer(ctx, json_output=json_output, quiet=quiet, force_rich=force_rich)
    click_ctx = click.get_current_context(silent=True)
    if click_ctx is not None:
        if "strict" in click_ctx.params:
            strict_param = click_ctx.params.get("strict")
            if strict_param is not None:
                strict = bool(strict_param) or strict
    if not strict and _LAST_ARGV is not None and "--strict" in _LAST_ARGV:
        strict = True
    args = Namespace(
        mode=mode,
        run_a=str(run_a) if run_a else None,
        run_b=str(run_b) if run_b else None,
        quiet=quiet,
        json=json_output,
        strict=strict,
        checks=checks,
    )
    exit_code = DIAGNOSTICS.run(args, ctx, renderer)
    if exit_code:
        raise typer.Exit(code=exit_code)


@app.command("migrate-layout", help=HELP_COMMANDS["migrate-layout"].one_liner)
def migrate_layout_cmd(
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Minimal output"),
    json_output: bool = typer.Option(False, "--json", "-j", help="JSON output"),
    force_rich: bool = typer.Option(False, "--force-rich", help="Force Rich output"),
    port: Optional[list[str]] = typer.Option(None, "--port", help="Register runtime port (NAME=SPEC)"),
) -> None:
    options = GlobalOptions(quiet=quiet, json=json_output, force_rich=force_rich)
    ctx = build_context(options, port_specs=port or [])
    renderer = _select_renderer(ctx, json_output=json_output, quiet=quiet, force_rich=force_rich)
    layout = resolve_noesis_paths(workspace=None, runs_dir=ctx.config_snapshot.runs_dir)
    result = migrate_layout(layout)
    if json_output:
        renderer.json(result.to_dict())
        return
    renderer.banner("Noesis layout migration")
    renderer.echo(f"root      : {layout.root}")
    renderer.echo(f"episodes  : {result.episodes_copied}")
    renderer.echo(f"processes : {result.processes_copied}")
    if result.warnings:
        renderer.echo("warnings  :")
        for warning in result.warnings:
            renderer.echo(f"  - {warning}")


@app.command()
def explain(
    typer_ctx: typer.Context,
    episode_id: str = typer.Argument(..., help="Episode identifier"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Suppress output"),
    json_output: bool = typer.Option(False, "--json", "-j", help="JSON output"),
    force_rich: bool = typer.Option(False, "--force-rich", help="Force Rich output"),
    port: Optional[list[str]] = typer.Option(None, "--port", help="Register runtime port (NAME=SPEC)"),
) -> None:
    from argparse import Namespace
    from noesis.cli.commands.explain import COMMAND as EXPLAIN

    options = GlobalOptions(quiet=quiet, json=json_output, force_rich=force_rich)
    ctx = build_context(options, port_specs=_reader_ports(typer_ctx, port))
    renderer = _select_renderer(ctx, json_output=json_output, quiet=quiet, force_rich=force_rich)
    args = Namespace(episode_id=episode_id, quiet=quiet, json=json_output)
    with _reader_errors():
        exit_code = EXPLAIN.run(args, ctx, renderer)
    if exit_code:
        raise typer.Exit(code=exit_code)


artifacts_app = typer.Typer(help="Artifact manifest utilities.", no_args_is_help=True)
app.add_typer(artifacts_app, name="artifacts")


@app.command()
def version(
    json_output: bool = typer.Option(False, "--json", "-j", help="JSON output"),
) -> None:
    """Print CLI and core versions."""
    from noesis.cli.commands.version import COMMAND

    ctx = build_context(GlobalOptions(), port_specs=[])
    renderer = _select_renderer(ctx, json_output=json_output, quiet=False, force_rich=False)
    COMMAND.run(Namespace(json=json_output), ctx, renderer)


@artifacts_app.command()
def verify(
    typer_ctx: typer.Context,
    target: str = typer.Argument(..., help="Episode ID, run directory, or manifest path"),
    strict: bool = typer.Option(False, "--strict", help="Fail on unexpected files"),
    json_output: bool = typer.Option(False, "--json", "-j", help="JSON output"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Suppress text output"),
) -> None:
    """Verify an episode manifest."""
    from noesis.cli.commands.artifacts import COMMAND

    ctx = build_context(GlobalOptions(), port_specs=_reader_ports(typer_ctx, None))
    renderer = _select_renderer(ctx, json_output=json_output, quiet=quiet, force_rich=False)
    code = COMMAND.run(
        Namespace(artifacts_action="verify", target=target, strict=strict, json=json_output, quiet=quiet),
        ctx,
        renderer,
    )
    if code:
        raise typer.Exit(code=code)

@app.command()
def help(
    command: Optional[str] = typer.Argument(None, help="Command to show help for"),
) -> None:
    from noesis.cli.content.help import build_help_screen
    from typer.main import get_command as get_typer_command

    options = GlobalOptions()
    ctx = build_context(options, port_specs=[])
    if command in _COMPAT_COMMANDS:
        from argparse import RawTextHelpFormatter
        from noesis.cli.parser import build_command_parser

        parser = build_command_parser(command, RawTextHelpFormatter)
        if parser is not None:
            parser.print_help()
            return
    if command:
        # Build a minimal help text without invoking Click directly.
        group = get_typer_command(app)
        cmd = group.commands.get(command) if group else None
        if cmd is None:
            renderer = _select_renderer(ctx, json_output=False, quiet=False, force_rich=False)
            renderer.print_help(build_help_screen(ctx.version))
            renderer.echo(f"Unknown command: {command}")
            raise typer.Exit(code=1)

        lines: list[str] = [f"usage: noesis {command}"]
        for param in getattr(cmd, "params", []):
            opts = getattr(param, "opts", None) or []
            if opts:
                opt_str = ", ".join(opts)
                help_text = getattr(param, "help", "") or getattr(param, "description", "") or ""
                lines.append(f"{opt_str}  {help_text}".rstrip())
        sys.stdout.write("\n".join(lines) + "\n")
        return
    renderer = _select_renderer(ctx, json_output=False, quiet=False, force_rich=False)
    renderer.print_help(build_help_screen(ctx.version))


def _command_error(message: str, args: list[str]) -> str:
    """Suggest only visible commands, even when Typer and Click both add hints."""
    from difflib import get_close_matches

    for name in args:
        prefix = f"No such command {name!r}."
        if message.startswith(prefix):
            matches = get_close_matches(name, HELP_COMMANDS)
            if not matches:
                return prefix
            return prefix + " Did you mean " + ", ".join(map(repr, matches)) + "?"
    return message


def main(argv: Optional[list[str]] = None) -> int:
    global _LAST_ARGV
    _LAST_ARGV = list(argv) if argv is not None else None
    if argv:
        args = list(argv)
        if args and args[0] == "run" and "--json" in args:
            raw_version = None
            for token in args:
                if token.startswith("--cli-version="):
                    raw_version = token.split("=", 1)[1]
                    break
            if raw_version is None and "--cli-version" in args:
                idx = args.index("--cli-version")
                if idx + 1 < len(args):
                    raw_version = args[idx + 1]
                else:
                    sys.stderr.write("invalid cli version (expected cli/MAJOR.MINOR)\n")
                    return 2
            if raw_version is not None:
                _version, error_code, version_error = _normalize_cli_version(raw_version)
                if version_error:
                    sys.stderr.write(f"{version_error}\n")
                    return error_code or 3
    try:
        result = app(standalone_mode=False, prog_name="noesis", args=argv)
        if result is not None:
            return result
    except typer.Exit as exc:
        return exc.exit_code
    except _UsageError as exc:
        ctx = exc.ctx
        # An unknown root option can fail before Click populates params.
        # Only accept an unparsed --debug in first position, never as task data.
        args = sys.argv[1:] if argv is None else argv
        if args[:1] == ["--debug"] or (ctx is not None and ctx.find_root().params.get("debug")):
            import traceback

            traceback.print_exc()
        message = exc.format_message()
        if ctx is not None and ctx.parent is None and message.startswith("No such command "):
            message = _command_error(message, args)
        command = ctx.command_path if ctx is not None else "noesis"
        if message:
            typer.echo(f"Error: {message}", err=True)
        typer.echo(f"Try '{command} --help' for help.", err=True)
        return EXIT_USAGE
    return 0


if __name__ == "__main__":  # pragma: no cover - script entry
    raise SystemExit(main())
