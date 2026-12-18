"""Concrete pipeline stages for DWGMAGIC."""
from __future__ import annotations

import shutil
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from jinja2 import Environment

from dwgmagic.classify import classify_dwg_files
from dwgmagic.core.pipeline import CANCEL_EVENT_KEY, PipelineStage
from dwgmagic.errors import DwgmagicError, PipelineCancelledError
from dwgmagic.integrations.autocad import (
    AutoCadCoordinator,
    AutoCadJob,
    AutoCadResult,
    AutoCadRunner,
    PlannedBatch,
    notify_listener,
)
from dwgmagic.logger import LoggerFactory
from dwgmagic.miscutil import Preprocessor, source_dwgs
from dwgmagic.script_generator import ScriptGenerator, execution_scripts_dir
from dwgmagic.trusted_folder import TrustedFolderChecker

from .context import ProjectContext, StageResult


def _error_details(exc: Exception) -> str:
    if isinstance(exc, DwgmagicError):
        return exc.user_message()
    return str(exc)


@dataclass(slots=True)
class TrustedFolderCheckStage(PipelineStage):
    """Ensures the AutoCAD trusted folder is configured."""

    checker: TrustedFolderChecker
    logger_factory: LoggerFactory

    name: str = "trusted_folder_check"

    def run(self, context: ProjectContext) -> StageResult:
        logger = self.logger_factory.create("CHECKS")
        try:
            self.checker.check(context.settings, logger)
            return StageResult(self.name, True)
        except Exception as exc:
            logger.error("Trusted folder check failed: %s", exc)
            return StageResult(self.name, False, _error_details(exc))


@dataclass(slots=True)
class PreprocessorStage(PipelineStage):
    """Cleans and prepares the project workspace."""

    preprocessor: Preprocessor
    logger_factory: LoggerFactory

    name: str = "preprocess"

    def run(self, context: ProjectContext) -> StageResult:
        logger = self.logger_factory.create("PREPROCESS")
        try:
            dwg_files = self.preprocessor.preprocess(context, logger)
            context.set("dwg_files", dwg_files)
            classified = classify_dwg_files(dwg_files)
            if classified.ignored:
                logger.warning(
                    "Ignoring %d file(s) that match no convention: %s",
                    len(classified.ignored),
                    ", ".join(classified.ignored),
                )
            if classified.orphan_views:
                logger.warning(
                    "%d view file(s) match no sheet and will not be merged: %s",
                    len(classified.orphan_views),
                    ", ".join(classified.orphan_views),
                )
            logger.info("Classified project files: %s", classified.summary())
            return StageResult(
                self.name,
                True,
                data={
                    "dwg_files": dwg_files,
                    "classification": classified.summary(),
                    "ignored": classified.ignored,
                    "orphan_views": classified.orphan_views,
                },
            )
        except Exception as exc:
            logger.error("Preprocessing failed: %s", exc)
            return StageResult(self.name, False, _error_details(exc))


@dataclass(slots=True)
class ScriptGenerationStage(PipelineStage):
    """Generates AutoCAD scripts and batch files."""

    generator: ScriptGenerator
    logger_factory: LoggerFactory

    name: str = "generate_scripts"

    def run(self, context: ProjectContext) -> StageResult:
        logger = self.logger_factory.create("SCRIPT_GENERATOR")
        try:
            artifacts = self.generator.generate_all(context, logger)
            context.set("scripts", artifacts)
            structured_sheets = context.get("structured_sheets", [])
            sheet_views_lookup = context.get("sheet_views_lookup", {})
            return StageResult(
                self.name,
                True,
                data={
                    "artifacts": artifacts,
                    "sheets": structured_sheets,
                    "sheet_views_lookup": sheet_views_lookup,
                },
            )
        except Exception as exc:
            logger.error("Script generation failed: %s", exc)
            return StageResult(self.name, False, _error_details(exc))


@dataclass(slots=True)
class AutoCadStage(PipelineStage):
    """Runs AutoCAD console jobs for views, sheets, and merge."""

    coordinator: AutoCadCoordinator
    logger_factory: LoggerFactory
    #: Optional subset of job names to execute (used by ``--retry-failed``).
    only_jobs: tuple[str, ...] | None = None

    name: str = "autocad"

    def run(self, context: ProjectContext) -> StageResult:
        logger = self.logger_factory.create("AUTOCAD")
        settings = context.settings
        continue_on_error = settings.continue_on_error
        results: list[AutoCadResult] = []
        # Publish incrementally so manifests/summaries see the jobs that ran
        # even when the stage aborts partway through.
        context.set("autocad_results", results)
        try:
            state = self._build_jobs(context)
            listener = context.get("autocad_listener")
            cancel_event: threading.Event | None = context.get(CANCEL_EVENT_KEY)

            # Every job is known here, before any batch runs. Publishing the
            # whole plan up front is what lets a front-end show a total that
            # never moves — queuing batch-by-batch made the denominator grow
            # mid-run, so progress went backwards between batches.
            batches = (
                PlannedBatch("views", tuple(job.name for job in state.view_jobs)),
                PlannedBatch("sheets", tuple(job.name for job in state.sheet_jobs)),
                PlannedBatch("merge", tuple(job.name for job in state.merge_jobs)),
            )
            notify_listener(listener, "on_jobs_planned", batches)

            def _check_cancelled() -> None:
                if cancel_event is not None and cancel_event.is_set():
                    raise PipelineCancelledError()

            def _run_batch(batch: Sequence[AutoCadJob], label: str) -> list[AutoCadResult]:
                if not batch:
                    return []
                _check_cancelled()
                self._clear_expected_outputs(batch)
                logger.info("Running %s batch (%d job(s))", label, len(batch))
                batch_results = list(
                    self.coordinator.execute(
                        batch, logger, listener=listener, cancel_event=cancel_event
                    )
                )
                results.extend(batch_results)
                _check_cancelled()

                failed = [r for r in batch_results if not r.succeeded]
                if failed:
                    summary = self._failure_summary(failed)
                    if continue_on_error:
                        logger.warning(
                            "%s batch had failures (continuing): %s", label, summary
                        )
                    else:
                        raise DwgmagicError(
                            f"{label} batch failed: {summary}",
                            hint=(
                                "See logs/jobs/*.out.txt for the AutoCAD console "
                                "output of each failed job."
                            ),
                        )

                # Failed jobs were reported above; only a job that claims
                # success yet produced nothing is a new finding.
                failed_names = {r.name for r in failed}
                missing = self._missing_outputs(
                    [job for job in batch if job.name not in failed_names]
                )
                if missing:
                    missing_list = ", ".join(str(path) for path in missing)
                    if continue_on_error:
                        logger.warning(
                            "%s batch did not produce expected outputs (continuing): %s",
                            label,
                            missing_list,
                        )
                    else:
                        raise DwgmagicError(
                            f"{label} batch did not produce expected outputs: {missing_list}",
                            hint="The corresponding AutoCAD jobs likely failed silently; check logs/jobs/.",
                        )
                return batch_results

            _run_batch(state.view_jobs, "view")
            _run_batch(state.sheet_jobs, "sheet")
            _run_batch(state.merge_jobs, "merge")

            context.set("autocad_results", results)
            failed_total = [r for r in results if not r.succeeded]
            details = None
            if failed_total:
                details = f"Completed with {len(failed_total)} failed job(s) (continue-on-error)"
            return StageResult(
                self.name,
                True,
                details,
                data={
                    "results": results,
                    "failed_jobs": [r.name for r in failed_total],
                },
            )
        except Exception as exc:
            if not isinstance(exc, PipelineCancelledError):
                logger.error("AutoCAD execution failed: %s", exc)
            else:
                logger.warning("AutoCAD execution cancelled")
            return StageResult(self.name, False, _error_details(exc))

    @staticmethod
    def _failure_summary(failed: Sequence[AutoCadResult]) -> str:
        parts = []
        for result in failed:
            reason = result.failure_reason or f"exit code {result.returncode}"
            parts.append(f"{result.name} ({reason})")
        return ", ".join(parts)

    @staticmethod
    def _clear_expected_outputs(batch: Sequence[AutoCadJob]) -> None:
        """Remove last run's outputs so only this run can satisfy the check."""

        for job in batch:
            for output in job.expected_outputs:
                try:
                    output.unlink(missing_ok=True)
                except OSError as exc:
                    raise DwgmagicError(
                        f"Could not remove the previous {output.name}: {exc}",
                        hint="Close the drawing in AutoCAD (or any viewer) and retry.",
                    ) from exc

    @staticmethod
    def _missing_outputs(batch: Sequence[AutoCadJob]) -> list[Path]:
        missing: list[Path] = []
        for job in batch:
            for output in job.expected_outputs:
                if not output.exists():
                    missing.append(output)
        return missing

    @dataclass(slots=True)
    class StageJobs:
        view_jobs: tuple[AutoCadJob, ...]
        sheet_jobs: tuple[AutoCadJob, ...]
        merge_jobs: tuple[AutoCadJob, ...]

    def _build_jobs(self, context: ProjectContext) -> AutoCadStage.StageJobs:
        project_root = context.project_root
        derevitized = project_root / "derevitized"
        # Run the staged local copies: AutoCAD will not load a script from a
        # network path. The drawings stay where the project is.
        scripts_dir = execution_scripts_dir(project_root)

        classified = classify_dwg_files(context.get("dwg_files", []))
        view_files = classified.views
        sheet_files = classified.sheets
        context.set("view_files", view_files)
        context.set("sheet_files", sheet_files)

        if not sheet_files:
            raise DwgmagicError(
                f"No sheet DWG files found to process ({classified.summary()})",
                hint=(
                    "A project must contain at least one sheet DWG (not just -View- or -rvt- files). "
                    "Check the exported filenames in the project folder."
                ),
            )

        view_jobs = tuple(
            AutoCadJob(
                name=f"view:{Path(view).stem}",
                script_path=scripts_dir / f"{Path(view).stem.upper()}.scr",
                input_path=derevitized / view,
            )
            for view in view_files
        )

        sheet_jobs = tuple(
            AutoCadJob(
                name=f"sheet:{Path(sheet).stem}",
                script_path=scripts_dir / f"{Path(sheet).stem.upper()}_SHEET.scr",
                input_path=derevitized / sheet,
                expected_outputs=(derevitized / f"{Path(sheet).stem}_xrefed.dwg",),
            )
            for sheet in sheet_files
        )

        project_name = project_root.name
        merge_jobs = (
            AutoCadJob(
                name="merge",
                script_path=scripts_dir / "DWGMAGIC.scr",
                input_path=None,
                expected_outputs=(
                    project_root / f"{project_name}_MXR.dwg",
                    project_root / f"{project_name}_MM.dwg",
                ),
            ),
        )

        if self.only_jobs is not None:
            allowed = set(self.only_jobs)
            view_jobs = tuple(job for job in view_jobs if job.name in allowed)
            sheet_jobs = tuple(job for job in sheet_jobs if job.name in allowed)
            if not (view_jobs or sheet_jobs or "merge" in allowed):
                raise DwgmagicError(
                    "No matching failed jobs found to retry.",
                    hint="Run the full pipeline instead.",
                )

        return AutoCadStage.StageJobs(view_jobs, sheet_jobs, merge_jobs)


@dataclass(slots=True)
class RetryPrepareStage(PipelineStage):
    """Prepares workspace for retrying only failed jobs without wiping passing outputs."""

    failed_jobs: tuple[str, ...]
    logger_factory: LoggerFactory
    manifest_dwg_files: tuple[str, ...] = ()

    name: str = "retry_prepare"

    def run(self, context: ProjectContext) -> StageResult:
        logger = self.logger_factory.create("RETRY")
        try:
            project_root = context.project_root
            derevitized = project_root / "derevitized"
            originals = project_root / "originals"
            if not derevitized.is_dir():
                raise DwgmagicError(
                    "Cannot retry failed jobs: derevitized/ folder is missing.",
                    hint="Run the full pipeline once before retrying failed jobs.",
                )

            dwg_files = list(self.manifest_dwg_files)
            if not dwg_files:
                dwg_files = [p.name for p in source_dwgs(originals, project_root)]
            if not dwg_files:
                dwg_files = [
                    p.name
                    for p in source_dwgs(derevitized, project_root)
                    if not p.stem.lower().endswith("_xrefed")
                ]
            if not dwg_files:
                raise DwgmagicError(
                    "No source DWG files found to retry.",
                    hint="Run the full pipeline from scratch.",
                )

            # Refresh only the failed views/sheets from originals/ so they start clean.
            failed_stems = {
                job.split(":", 1)[1].lower()
                for job in self.failed_jobs
                if ":" in job
            }
            restored = 0
            if originals.is_dir() and failed_stems:
                for name in dwg_files:
                    if Path(name).stem.lower() in failed_stems:
                        src = originals / name
                        if src.is_file():
                            shutil.copy2(src, derevitized / name)
                            restored += 1

            context.set("dwg_files", dwg_files)
            logger.info(
                "Prepared retry for %d failed job(s) (refreshed %d DWG(s) from originals/)",
                len(self.failed_jobs),
                restored,
            )
            return StageResult(
                self.name,
                True,
                data={"dwg_files": dwg_files, "retried_jobs": list(self.failed_jobs)},
            )
        except Exception as exc:
            logger.error("Retry preparation failed: %s", exc)
            return StageResult(self.name, False, _error_details(exc))


def can_manual_merge(project_root: Path) -> bool:
    """True when ``<project>_MXR.dwg`` and ``scripts/MMM.scr`` exist."""

    mxr = project_root / f"{project_root.name}_MXR.dwg"
    mmm_script = project_root / "scripts" / "MMM.scr"
    return mxr.is_file() and mmm_script.is_file()


@dataclass(slots=True)
class ManualMergeStage(PipelineStage):
    """Runs ``scripts/MMM.scr`` on ``<project>_MXR.dwg`` to produce ``<project>_MMM.dwg``."""

    coordinator: AutoCadCoordinator
    logger_factory: LoggerFactory

    name: str = "manual_merge"

    def run(self, context: ProjectContext) -> StageResult:
        logger = self.logger_factory.create("MANUAL_MERGE")
        project_root = context.project_root
        project_name = project_root.name
        mxr_path = project_root / f"{project_name}_MXR.dwg"
        mmm_script = project_root / "scripts" / "MMM.scr"
        mmm_output = project_root / f"{project_name}_MMM.dwg"
        results: list[AutoCadResult] = []
        context.set("autocad_results", results)
        try:
            if not mxr_path.is_file():
                raise DwgmagicError(
                    f"Missing {mxr_path.name} — run the main pipeline before Manual Merge.",
                    hint="Manual Merge binds and explodes the edited _MXR.dwg file.",
                )
            if not mmm_script.is_file():
                raise DwgmagicError(
                    "Missing scripts/MMM.scr — run the main pipeline first.",
                    hint="scripts/MMM.scr is generated during a normal pipeline run.",
                )

            staged = execution_scripts_dir(project_root) / mmm_script.name
            staged.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(mmm_script, staged)

            job = AutoCadJob(
                name="manual_merge",
                script_path=staged,
                input_path=mxr_path,
                expected_outputs=(mmm_output,),
            )
            listener = context.get("autocad_listener")
            cancel_event: threading.Event | None = context.get(CANCEL_EVENT_KEY)
            notify_listener(
                listener,
                "on_jobs_planned",
                (PlannedBatch("merge", (job.name,)),),
            )
            AutoCadStage._clear_expected_outputs((job,))
            batch_results = list(
                self.coordinator.execute(
                    (job,), logger, listener=listener, cancel_event=cancel_event
                )
            )
            results.extend(batch_results)
            if cancel_event is not None and cancel_event.is_set():
                raise PipelineCancelledError()
            failed = [r for r in batch_results if not r.succeeded]
            if failed:
                raise DwgmagicError(
                    f"Manual merge failed: {AutoCadStage._failure_summary(failed)}",
                    hint="See logs/jobs/MMM.out.txt for AutoCAD console output.",
                )
            if not mmm_output.is_file():
                raise DwgmagicError(
                    f"Manual merge did not produce {mmm_output.name}",
                    hint="Check logs/jobs/MMM.out.txt for AutoCAD errors.",
                )
            return StageResult(
                self.name,
                True,
                data={"results": results, "output": str(mmm_output)},
            )
        except Exception as exc:
            if not isinstance(exc, PipelineCancelledError):
                logger.error("Manual merge failed: %s", exc)
            else:
                logger.warning("Manual merge cancelled")
            return StageResult(self.name, False, _error_details(exc))


def build_default_stages(
    environment: Environment,
    logger_factory: LoggerFactory,
    runner: AutoCadRunner,
    coordinator: AutoCadCoordinator,
) -> tuple[PipelineStage, ...]:
    """Construct the default pipeline stages used by both CLI and GUI."""

    return (
        TrustedFolderCheckStage(TrustedFolderChecker(runner), logger_factory),
        PreprocessorStage(Preprocessor(), logger_factory),
        ScriptGenerationStage(ScriptGenerator(environment), logger_factory),
        AutoCadStage(coordinator, logger_factory),
    )


def build_retry_stages(
    environment: Environment,
    logger_factory: LoggerFactory,
    runner: AutoCadRunner,
    coordinator: AutoCadCoordinator,
    failed_jobs: Sequence[str],
    *,
    manifest_dwg_files: Sequence[str] = (),
) -> tuple[PipelineStage, ...]:
    """Construct pipeline stages to retry only failed jobs + merge."""

    failed_tuple = tuple(failed_jobs)
    return (
        TrustedFolderCheckStage(TrustedFolderChecker(runner), logger_factory),
        RetryPrepareStage(
            failed_tuple, logger_factory, manifest_dwg_files=tuple(manifest_dwg_files)
        ),
        ScriptGenerationStage(ScriptGenerator(environment), logger_factory),
        AutoCadStage(coordinator, logger_factory, only_jobs=failed_tuple),
    )


def build_manual_merge_stages(
    logger_factory: LoggerFactory,
    runner: AutoCadRunner,
    coordinator: AutoCadCoordinator,
) -> tuple[PipelineStage, ...]:
    """Construct pipeline stages for running Manual Merge (_MMM.dwg)."""

    return (
        TrustedFolderCheckStage(TrustedFolderChecker(runner), logger_factory),
        ManualMergeStage(coordinator, logger_factory),
    )
