"""Command-line entrypoint for the DWGMAGIC pipeline.

By default DWGMAGIC opens the GUI (optionally preloaded with a project path);
pass ``--cli`` for the headless console pipeline, which returns a non-zero
exit code when the run fails.
"""
from __future__ import annotations

import argparse
import io
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

from jinja2 import ChoiceLoader, Environment, FileSystemLoader, PackageLoader
from rich.console import Console

import dwgmagic
from dwgmagic.classify import classify_dwg_files
from dwgmagic.core.context import ProjectConfig, ProjectContext
from dwgmagic.core.pipeline import CANCEL_EVENT_KEY, PipelineRunner
from dwgmagic.core.stages import (
    build_default_stages,
    build_manual_merge_stages,
    build_retry_stages,
    can_manual_merge,
)
from dwgmagic.integrations.autocad import AutoCadCoordinator, AutoCadRunner
from dwgmagic.logger import LoggerFactory
from dwgmagic.manifest import (
    build_summary_lines,
    failed_job_names,
    load_latest_manifest,
    write_manifest,
)
from dwgmagic.miscutil import PREVIOUS_ARCHIVE_NAME, inspect_project, plan_run
from dwgmagic.settings import APP_ROOT, Settings, load_settings
from dwgmagic.trusted_folder import TrustedFolderChecker
from dwgmagic.ui.progress import ConsoleProgressListener


def _make_console() -> Console:
    """Console that never crashes on legacy (non-UTF) Windows encodings."""

    try:
        encoding = getattr(sys.stdout, "encoding", None) or ""
        if "utf" not in encoding.lower() and hasattr(sys.stdout, "buffer"):
            wrapped = io.TextIOWrapper(
                sys.stdout.buffer,
                encoding=encoding or "ascii",
                errors="replace",
                line_buffering=True,
            )
            return Console(file=wrapped)
    except Exception:  # noqa: BLE001 - fall back to the default console
        pass
    return Console()


console = _make_console()


def build_environment(settings: Settings) -> Environment:
    """Construct a Jinja environment with resilient template discovery."""

    seen = set()
    search_paths = []

    def _add_path(path: Path) -> None:
        path_str = str(path)
        if path_str not in seen:
            seen.add(path_str)
            search_paths.append(path_str)

    for root in settings.resolve_template_roots():
        _add_path(root)
        _add_path(root / "templates")

    # Always include the templates bundled with the package as a fallback.
    bundled_templates = Path(dwgmagic.__file__).resolve().parent / "templates"
    _add_path(bundled_templates.parent)
    _add_path(bundled_templates)

    loaders = []
    if search_paths:
        loaders.append(FileSystemLoader(search_paths))

    try:  # pragma: no cover - exercised indirectly when package data is available
        loaders.append(PackageLoader("dwgmagic", "templates"))
    except Exception:
        pass

    if not loaders:
        raise RuntimeError("No template loaders could be configured")

    loader = loaders[0] if len(loaders) == 1 else ChoiceLoader(loaders)
    return Environment(loader=loader, trim_blocks=True, lstrip_blocks=True)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="dwgmagic", description="DWGMAGIC Toolset"
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="Path(s) to one or more project directories",
    )
    parser.add_argument(
        "--batch-file",
        type=Path,
        default=None,
        help="Text file listing project directories (one per line, # comments allowed)",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable verbose output")
    parser.add_argument("--config", type=Path, help="Optional configuration file", default=None)
    parser.add_argument(
        "--template-root",
        action="append",
        type=Path,
        dest="template_roots",
        help="Additional template search path (can be specified multiple times)",
    )
    parser.add_argument("--autocad-path", type=Path, help="Explicit path to accoreconsole.exe")
    parser.add_argument(
        "--fix-spot-elevations",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Run FixSpotElevations.lsp (MCPFIXSPOT) on each sheet before merge",
    )
    parser.add_argument(
        "--xref-explode",
        action=argparse.BooleanOptionalAction,
        default=None,
        dest="xref_xplode_toggle",
        help="Explode bound xrefs with tecBXT (default: enabled)",
    )
    parser.add_argument(
        "--continue-on-error",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Keep running remaining jobs/stages when an AutoCAD job fails",
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=None,
        help="Maximum simultaneous accoreconsole processes",
    )
    parser.add_argument(
        "--job-timeout",
        type=float,
        default=None,
        help="Per-job timeout in seconds",
    )
    parser.add_argument(
        "--insunits",
        type=int,
        default=None,
        help="AutoCAD INSUNITS value for merge drawing (default: 5 = cm)",
    )
    parser.add_argument(
        "--mxr-dwg-version",
        type=str,
        default=None,
        help="DWG saveas version for <project>_MXR.dwg (default: 2007)",
    )
    parser.add_argument(
        "--mm-dwg-version",
        type=str,
        default=None,
        help="DWG saveas version for <project>_MM.dwg and _MMM.dwg (default: 2004)",
    )
    parser.add_argument(
        "--spot-elevation-marker",
        type=str,
        default=None,
        help="Spot-elevation marker text for FixSpotElevations.lsp (default: г.р.н.)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect project and print run plan without modifying disk",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify AutoCAD, tectonica.dll, and trusted folder configuration",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON for --dry-run or --check",
    )
    parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="Re-run only failed jobs from the latest run manifest, then merge",
    )
    parser.add_argument(
        "--manual-merge",
        action="store_true",
        help="Run scripts/MMM.scr on <project>_MXR.dwg to produce <project>_MMM.dwg",
    )
    parser.add_argument(
        "--cli",
        action="store_true",
        help="Run the pipeline headless in the console (requires a project path)",
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help=argparse.SUPPRESS,  # legacy flag; the GUI is now the default
    )
    parser.add_argument(
        "--autorun",
        action="store_true",
        help="Start the pipeline automatically after the GUI loads the project",
    )
    parser.add_argument(
        "--no-update-check",
        action="store_true",
        help="Skip the GitHub release update check on GUI startup",
    )
    parser.add_argument(
        "--version", action="version", version=f"dwgmagic {dwgmagic.__version__}"
    )
    args = parser.parse_args(argv)
    # Backward-compatible attribute for callers expecting args.path
    args.path = args.paths[0] if args.paths else None
    return args


def display_title_bar() -> None:
    version = f"v{dwgmagic.__version__}"
    console.print("╭──────────────────────────────────────────────╮", style="cyan")
    console.print(f"│              [bold magenta]DWGMAGIC[/bold magenta] [dim]{version:<8}[/dim]              │")
    console.print("├──────────────────────────────────────────────┤", style="cyan")
    console.print("│        [italic]TECTONICA - Dimitar Baldzhiev[/italic]         │")
    console.print("╰──────────────────────────────────────────────╯", style="cyan")


def _make_settings_loader(args: argparse.Namespace):
    def _load(root: Path) -> Settings:
        return load_settings(
            root,
            verbose=args.verbose,
            config_file=args.config,
            template_roots=args.template_roots,
            autocad_path=args.autocad_path,
            fix_spot_elevations=args.fix_spot_elevations,
            xref_xplode_toggle=args.xref_xplode_toggle,
            continue_on_error=args.continue_on_error,
            max_workers=args.max_workers,
            job_timeout=args.job_timeout,
            insunits=getattr(args, "insunits", None),
            mxr_dwg_version=getattr(args, "mxr_dwg_version", None),
            mm_dwg_version=getattr(args, "mm_dwg_version", None),
            spot_elevation_marker=getattr(args, "spot_elevation_marker", None),
        )

    return _load


def _resolve_batch_paths(args: argparse.Namespace) -> list[Path]:
    paths: list[Path] = [Path(p).resolve() for p in (getattr(args, "paths", None) or [])]
    batch_file: Path | None = getattr(args, "batch_file", None)
    if batch_file is not None:
        if not batch_file.is_file():
            raise FileNotFoundError(f"Batch file not found: {batch_file}")
        for raw_line in batch_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            resolved = Path(line).expanduser().resolve()
            if resolved not in paths:
                paths.append(resolved)
    return paths


def run_dry_run(args: argparse.Namespace, project_root: Path) -> int:
    """Inspect a project and print the run plan without modifying disk."""

    try:
        settings = _make_settings_loader(args)(project_root)
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        return 2

    inspection = inspect_project(project_root)
    classified = classify_dwg_files(inspection.dwg_names)
    plan = plan_run(project_root, settings.log_dir)
    payload = {
        "project": str(project_root),
        "valid": inspection.is_project and bool(classified.sheets),
        "mode": inspection.mode,
        "replaces_previous": inspection.replaces_previous,
        "can_manual_merge": can_manual_merge(project_root),
        "sheets": classified.sheets,
        "views": classified.views,
        "ignored": classified.ignored,
        "orphan_views": classified.orphan_views,
        "deletes": [str(p) for p in plan.deletes],
        "unexpected_deletes": [str(p) for p in plan.unexpected_deletes],
        "produces": [str(p) for p in plan.produces],
        "settings": {
            "max_workers": settings.max_workers,
            "job_timeout": settings.job_timeout,
            "fix_spot_elevations": settings.fix_spot_elevations,
            "xref_xplode_toggle": settings.xref_xplode_toggle,
            "continue_on_error": settings.continue_on_error,
            "insunits": settings.insunits,
            "mxr_dwg_version": settings.mxr_dwg_version,
            "mm_dwg_version": settings.mm_dwg_version,
            "spot_elevation_marker": settings.spot_elevation_marker,
        },
    }
    if getattr(args, "json_output", False):
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        console.print(f"[bold]Dry-run:[/bold] {project_root}")
        console.print(f"  Mode: {inspection.mode} ({inspection.describe()})")
        console.print(f"  Classification: {classified.summary()}")
        if plan.deletes:
            console.print(f"  Will delete ({len(plan.deletes)}): " + ", ".join(p.name for p in plan.deletes))
        else:
            console.print("  Will delete: nothing")
        console.print(f"  Will produce ({len(plan.produces)}): " + ", ".join(p.name for p in plan.produces))
    return 0 if payload["valid"] else 1


def run_check(args: argparse.Namespace, project_root: Path | None = None) -> int:
    """Verify AutoCAD, tectonica.dll, FixSpotElevations.lsp, and trusted folder."""

    root = project_root or APP_ROOT
    try:
        settings = _make_settings_loader(args)(root)
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        return 2

    checks: dict[str, dict[str, object]] = {}
    runner = AutoCadRunner(settings)
    try:
        exe = runner.discover()
        checks["autocad"] = {"ok": True, "detail": str(exe)}
    except Exception as exc:
        checks["autocad"] = {"ok": False, "detail": str(exc)}

    dll = settings.tectonica_path / "tectonica.dll"
    checks["plugin"] = {"ok": dll.is_file(), "detail": str(dll)}

    if settings.fix_spot_elevations:
        lsp = settings.tectonica_path / "FixSpotElevations.lsp"
        checks["fix_spot_elevations_lsp"] = {"ok": lsp.is_file(), "detail": str(lsp)}

    if checks["autocad"]["ok"] and checks["plugin"]["ok"]:
        try:
            TrustedFolderChecker(runner).check(settings, logging.getLogger("Check"))
            checks["trusted_folder"] = {"ok": True, "detail": str(settings.tectonica_path)}
        except Exception as exc:
            checks["trusted_folder"] = {"ok": False, "detail": str(exc)}
    else:
        checks["trusted_folder"] = {"ok": False, "detail": "Skipped (AutoCAD or plugin missing)"}

    all_ok = all(bool(entry["ok"]) for entry in checks.values())
    if getattr(args, "json_output", False):
        print(json.dumps({"ok": all_ok, "checks": checks}, indent=2, ensure_ascii=False))
    else:
        for name, entry in checks.items():
            mark = "[green]✓[/green]" if entry["ok"] else "[red]✗[/red]"
            console.print(f"  {mark} {name}: {entry['detail']}")
    return 0 if all_ok else 1


def run_console(args: argparse.Namespace, project_root: Path) -> int:
    """Run the pipeline headless; returns the process exit code."""

    try:
        settings = _make_settings_loader(args)(project_root)
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        return 2
    environment = build_environment(settings)

    logger_factory = LoggerFactory(settings)
    runner = AutoCadRunner(settings)
    coordinator = AutoCadCoordinator(runner)

    display_title_bar()

    if settings.verbose:
        console_handler = logging.StreamHandler()
        console_handler.setLevel(getattr(logging, settings.log_level))
        console_handler.setFormatter(
            logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
        )
        logger_factory = logger_factory.with_handlers(console_handler)

    if getattr(args, "manual_merge", False):
        stages = build_manual_merge_stages(logger_factory, runner, coordinator)
    elif getattr(args, "retry_failed", False):
        latest = load_latest_manifest(project_root, settings.log_dir)
        if latest is None:
            console.print("[red]Retry failed:[/red] no previous run manifest found in logs/.")
            logger_factory.close()
            return 2
        _, manifest_data = latest
        failed = failed_job_names(manifest_data)
        if not failed:
            console.print("[green]No failed jobs in the latest run manifest — nothing to retry.[/green]")
            logger_factory.close()
            return 0
        console.print(f"[yellow]Retrying {len(failed)} failed job(s) + merge:[/yellow] {', '.join(failed)}")
        stages = build_retry_stages(
            environment,
            logger_factory,
            runner,
            coordinator,
            failed,
            manifest_dwg_files=manifest_data.get("dwg_files") or (),
        )
    else:
        stages = build_default_stages(environment, logger_factory, runner, coordinator)

    config = ProjectConfig(settings=settings, stages=[stage.name for stage in stages])
    context = ProjectContext(config=config, environment=environment)

    listener = ConsoleProgressListener(console)
    context.set("autocad_listener", listener)
    cancel_event = threading.Event()
    context.set(CANCEL_EVENT_KEY, cancel_event)

    if not getattr(args, "manual_merge", False) and not getattr(args, "retry_failed", False):
        _print_plan_warnings(project_root, settings)

    pipeline = PipelineRunner.from_iterable(stages)
    try:
        results, cancelled = _run_cancellable(pipeline, context, listener, cancel_event)
    finally:
        logger_factory.close()

    write_manifest(context, results, run_id=logger_factory.run_id)

    console.print()
    console.rule("[bold]Run summary")
    for line in build_summary_lines(context, results):
        console.print(line)

    if cancelled:
        console.print("[yellow]Run cancelled by user[/yellow]")
        return 130
    succeeded = bool(results) and all(result.succeeded for result in results)
    return 0 if succeeded else 1


def _print_plan_warnings(project_root: Path, settings: Settings) -> None:
    """Say what the run is about to delete; the CLI has no plan panel."""

    plan = plan_run(project_root, settings.log_dir)
    if plan.replaces_previous:
        console.print(
            "[yellow]New export detected:[/yellow] it replaces the previous sources, "
            f"which are kept in {PREVIOUS_ARCHIVE_NAME}."
        )
    if plan.unexpected_deletes:
        names = ", ".join(path.name for path in plan.unexpected_deletes)
        console.print(f"[yellow]This run removes files DWGMAGIC did not create:[/yellow] {names}")


def _run_cancellable(pipeline, context, listener, cancel_event):
    """Run the pipeline on a worker thread so Ctrl+C can actually cancel it.

    On the main thread, KeyboardInterrupt is raised inside the job pool's
    wait; the pool's ``__exit__`` then ran every queued job to completion
    before the cancel flag was ever set. Here Ctrl+C sets the flag, the runner
    kills the AutoCAD process trees and skips queued jobs, and the partial
    results still reach the manifest. Returns ``(results, cancelled)``.
    """

    outcome: dict = {}
    done = threading.Event()

    def _work() -> None:
        try:
            outcome["results"] = pipeline.run(context, listener=listener)
        except BaseException as exc:  # noqa: BLE001 - re-raised on the main thread
            outcome["error"] = exc
        finally:
            done.set()

    worker = threading.Thread(target=_work, name="dwgmagic-pipeline", daemon=True)
    worker.start()
    cancelled = False
    # Poll with sleep rather than Thread.join: a KeyboardInterrupt landing
    # inside join() can leave the thread looking finished while it still runs.
    while not done.is_set():
        try:
            time.sleep(0.1)
        except KeyboardInterrupt:
            if not cancelled:
                cancelled = True
                cancel_event.set()
                console.print(
                    "[yellow]Cancelling — stopping AutoCAD jobs and waiting "
                    "for them to exit…[/yellow]"
                )
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("results", []), cancelled


def run(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        project_roots = _resolve_batch_paths(args)
    except FileNotFoundError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        return 2

    if getattr(args, "check", False):
        return run_check(args, project_roots[0] if project_roots else None)

    if getattr(args, "dry_run", False):
        if not project_roots:
            console.print("[red]Error:[/red] --dry-run requires at least one project directory path.")
            return 2
        rc = 0
        for root in project_roots:
            code = run_dry_run(args, root)
            if code != 0 and rc == 0:
                rc = code
        return rc

    if args.cli or getattr(args, "retry_failed", False) or getattr(args, "manual_merge", False):
        if not project_roots:
            console.print("[red]Error:[/red] --cli requires at least one project directory path.")
            return 2
        if len(project_roots) == 1:
            return run_console(args, project_roots[0])
        outcomes: list[tuple[Path, int]] = []
        for idx, root in enumerate(project_roots, start=1):
            console.rule(f"[bold]Batch {idx}/{len(project_roots)}: {root.name}")
            code = run_console(args, root)
            outcomes.append((root, code))
            if code == 130:
                break
        console.print()
        console.rule("[bold]Batch summary")
        for root, code in outcomes:
            status = "[green]✓ OK[/green]" if code == 0 else f"[red]✗ FAILED (exit {code})[/red]"
            console.print(f"  {status}  {root}")
        return 0 if all(code == 0 for _, code in outcomes) else 1

    # GUI is the default front-end.
    from dwgmagic.gui.app import run_gui

    enable_update_check = not args.no_update_check and os.environ.get(
        "DWGMAGIC_CHECK_UPDATES", "1"
    ).lower() not in {"0", "false", "no", "off"}

    run_gui(
        settings_loader=_make_settings_loader(args),
        environment_builder=build_environment,
        runner_factory=lambda settings: AutoCadRunner(settings),
        coordinator_factory=lambda runner: AutoCadCoordinator(runner),
        logger_factory_builder=lambda settings: LoggerFactory(settings),
        initial_project=project_roots[0] if project_roots else None,
        initial_queue=project_roots if len(project_roots) > 1 else None,
        autorun=args.autorun,
        enable_update_check=enable_update_check,
    )
    return 0


def main(argv: list[str] | None = None) -> None:
    raise SystemExit(run(argv))


__all__ = [
    "main",
    "run",
    "run_console",
    "run_dry_run",
    "run_check",
    "build_environment",
    "parse_args",
]
