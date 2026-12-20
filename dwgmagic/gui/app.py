"""The DWGMAGIC window: layout, wiring, and pipeline event dispatch.

Organised around the run lifecycle rather than by widget type — a project bar,
a run panel, one work hierarchy, and a result panel — with each zone owning its
own module under :mod:`dwgmagic.gui.views`. This file keeps only the window,
the wiring between those views and the pipeline, and the event pump.
"""
from __future__ import annotations

import dataclasses
import logging
import os
import queue
import threading
import time
import tkinter as tk
import webbrowser
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk

try:  # Drag & drop is optional; the GUI must still work without the tkdnd binary.
    from tkinterdnd2 import DND_FILES, TkinterDnD

    _DND_AVAILABLE = True
except Exception:  # pragma: no cover - depends on native library presence
    _DND_AVAILABLE = False

from jinja2 import Environment

import dwgmagic
from dwgmagic.classify import classify_dwg_files
from dwgmagic.core.context import ProjectConfig, ProjectContext
from dwgmagic.core.pipeline import CANCEL_EVENT_KEY, PipelineRunner, PipelineStage
from dwgmagic.core.stages import (
    build_default_stages,
    build_manual_merge_stages,
    build_retry_stages,
    can_manual_merge,
)
from dwgmagic.gui import theme
from dwgmagic.gui.state import GuiState
from dwgmagic.gui.views.empty_state import EmptyState
from dwgmagic.gui.views.history_view import HistoryView
from dwgmagic.gui.views.logs_view import LogsView
from dwgmagic.gui.views.project_bar import ProjectBar
from dwgmagic.gui.views.queue_view import QueueView
from dwgmagic.gui.views.result_panel import ResultPanel
from dwgmagic.gui.views.run_panel import RunPanel
from dwgmagic.gui.views.work_view import WorkView
from dwgmagic.gui.widgets import BrandMark, Divider, copy_to_clipboard
from dwgmagic.integrations.autocad import AutoCadCoordinator, AutoCadRunner
from dwgmagic.logger import LoggerFactory
from dwgmagic.manifest import (
    build_manifest,
    build_summary_lines,
    failed_job_names,
    load_latest_manifest,
    write_manifest,
)
from dwgmagic.miscutil import inspect_project, plan_run
from dwgmagic.settings import APP_ROOT, Settings, default_max_workers
from dwgmagic.trusted_folder import (
    TrustedFolderChecker,
    add_trusted_path,
    clear_verified_cache,
)
from dwgmagic.ui.progress import ProgressEvent, QueueProgressListener
from dwgmagic.update import check_for_update, launch_updater

theme.apply_ctk_theme()

#: Share of the progress bar owned by the AutoCAD stage. It is ~95% of a real
#: run's wall clock; weighting it as one stage of four made the bar meaningless.
_AUTOCAD_WEIGHT = 0.85


class QueueLogHandler(logging.Handler):
    """Logging handler that forwards formatted records to the GUI queue."""

    def __init__(self, event_queue: queue.Queue[ProgressEvent]) -> None:
        super().__init__()
        self.event_queue = event_queue

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
        except Exception:
            message = record.getMessage()
        self.event_queue.put(
            ProgressEvent(
                "log",
                {"name": record.name, "level": record.levelname, "message": message},
            )
        )


if _DND_AVAILABLE:

    class _RootWindow(ctk.CTk, TkinterDnD.DnDWrapper):
        """CustomTkinter root window with Drag & Drop support."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.TkdndVersion = TkinterDnD._require(self)

else:  # pragma: no cover - depends on native library presence

    class _RootWindow(ctk.CTk):
        """CustomTkinter root window (drag & drop unavailable)."""


class GuiApplication(_RootWindow):
    """The application window."""

    #: Events drained per tick. A burst from N parallel consoles must not hold
    #: the main loop for the length of the burst.
    _MAX_EVENTS_PER_TICK = 200

    #: How long to wait for AutoCAD jobs to die before closing anyway.
    _SHUTDOWN_GRACE_SECONDS = 30.0

    def __init__(
        self,
        *,
        settings_loader: Callable[[Path], Settings],
        environment_builder: Callable[[Settings], Environment],
        runner_factory: Callable[[Settings], AutoCadRunner],
        coordinator_factory: Callable[[AutoCadRunner], AutoCadCoordinator],
        logger_factory_builder: Callable[[Settings], LoggerFactory],
        initial_project: Path | None = None,
        initial_queue: Sequence[Path] | None = None,
        autorun: bool = False,
        enable_update_check: bool = True,
    ) -> None:
        super().__init__()

        self.settings_loader = settings_loader
        self.environment_builder = environment_builder
        self.runner_factory = runner_factory
        self.coordinator_factory = coordinator_factory
        self.logger_factory_builder = logger_factory_builder

        self.current_settings: Settings | None = None
        self.environment: Environment | None = None
        self.runner: AutoCadRunner | None = None
        self.coordinator: AutoCadCoordinator | None = None
        self.logger_factory: LoggerFactory | None = None
        self.pipeline: PipelineRunner | None = None
        self.stages: Sequence[PipelineStage] = ()
        self.stage_names: list[str] = []
        self.project_root: Path | None = None

        self.gui_state = GuiState.load()
        ctk.set_appearance_mode(self.gui_state.appearance)

        self.event_queue: queue.Queue[ProgressEvent] = queue.Queue()
        self.log_handler = QueueLogHandler(self.event_queue)
        self.log_handler.setLevel(logging.DEBUG)
        self.log_handler.setFormatter(
            logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
        )
        self.listener = QueueProgressListener(self.event_queue)

        # Run state
        self.context: ProjectContext | None = None
        self._running = False
        self._cancel_event: threading.Event | None = None
        self._pipeline_thread: threading.Thread | None = None
        self._shutting_down = False
        self._shutdown_deadline: float | None = None
        self._autorun_pending = autorun and initial_project is not None
        self._run_started: float | None = None
        self._update_info = None
        self._update_check_enabled = enable_update_check
        self._completed_stages = 0
        self._job_total = 0
        self._job_completed = 0
        self._job_total_is_final = False
        #: Console dump of each job this run, as reported by the runner.
        self._job_logs: dict[str, Path] = {}
        self._last_plan_refresh = 0.0
        self._shown_plan_signature: tuple = ()
        self._queue_running = False
        self._queue_stop_requested = False
        self._active_queue_project: Path | None = None

        # Preflight
        self._preflight_cache: dict[tuple, dict] = {}
        self._trusted_fix_target: Path = APP_ROOT
        self.cpu_count = os.cpu_count() or 4
        self._options_window: ctk.CTkToplevel | None = None

        self.title(f"DWGMAGIC v{dwgmagic.__version__} — TECTONICA")
        self.geometry(self.gui_state.geometry)
        self.minsize(1040, 720)
        self._apply_window_icon()

        # Layout first: the menu's recent list refreshes the views it feeds.
        self._build_layout()
        self._build_menu()
        self._bind_shortcuts()

        self.after(100, self._process_events)
        self.after(400, self._run_startup_checks)
        self.after(1500, self._run_update_check)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        if _DND_AVAILABLE:
            try:
                self.drop_target_register(DND_FILES)
                self.dnd_bind("<<Drop>>", self._on_drop)
            except Exception:  # pragma: no cover - depends on tkdnd binary
                pass

        if initial_queue:
            self.queue_view.add_projects(initial_queue)
            if not initial_project:
                initial_project = Path(initial_queue[0])

        if initial_project:
            try:
                self._load_project(initial_project)
                if initial_queue and len(initial_queue) > 1:
                    self.tabview.set("Queue")
            except Exception as exc:
                self._autorun_pending = False
                messagebox.showerror("Project Load Failed", str(exc))

    # -- construction ------------------------------------------------------
    def _build_menu(self) -> None:
        menubar = tk.Menu(self)

        file_menu = tk.Menu(menubar, tearoff=0)
        file_menu.add_command(label="Open Project…", accelerator="Ctrl+O", command=self._choose_project)
        self.recent_menu = tk.Menu(file_menu, tearoff=0)
        file_menu.add_cascade(label="Recent Projects", menu=self.recent_menu)
        file_menu.add_separator()
        file_menu.add_command(label="Open Project Folder", command=self._open_project_folder)
        file_menu.add_command(label="Open Logs Folder", command=self._open_logs_folder)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self._on_close)
        menubar.add_cascade(label="File", menu=file_menu)

        run_menu = tk.Menu(menubar, tearoff=0)
        run_menu.add_command(label="Run", accelerator="F5", command=self._start_pipeline)
        run_menu.add_command(label="Cancel", accelerator="Esc", command=self._cancel_pipeline)
        run_menu.add_separator()
        run_menu.add_command(label="Re-check environment", command=self._recheck_preflight)
        menubar.add_cascade(label="Run", menu=run_menu)

        help_menu = tk.Menu(menubar, tearoff=0)
        help_menu.add_command(label="About", command=self._show_about)
        help_menu.add_command(label="Open crash log", command=self._open_crash_log)
        help_menu.add_command(
            label="Project on GitHub",
            command=lambda: webbrowser.open("https://github.com/tectonicab/dwgmagic2"),
        )
        menubar.add_cascade(label="Help", menu=help_menu)

        try:
            self.configure(menu=menubar)
        except tk.TclError:  # pragma: no cover
            pass
        self._refresh_recent_menu()

    def _build_layout(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(3, weight=1)

        self.project_bar = ProjectBar(
            self,
            on_open=self._choose_project,
            on_recent=self._open_recent,
            on_recheck=self._recheck_preflight,
            on_fix_trusted=self._apply_trusted_fix,
            on_reveal=self._open_project_folder,
        )
        self.project_bar.grid(row=0, column=0, sticky="ew")

        self.run_panel = RunPanel(
            self,
            on_run=self._start_pipeline,
            on_cancel=self._cancel_pipeline,
            on_options=self._show_options,
            on_manual_merge=self._start_manual_merge,
        )

        self.result_panel = ResultPanel(
            self,
            on_show_job=self._focus_job,
            on_retry_failed=self._retry_failed_pipeline,
            on_manual_merge=self._start_manual_merge,
        )

        self.tabview = ctk.CTkTabview(
            self,
            corner_radius=2,
            border_width=1,
            border_color=theme.pair("border"),
            fg_color=theme.pair("surface.raised"),
        )
        for tab in ("Work", "Logs", "History", "Queue"):
            self.tabview.add(tab)
            self.tabview.tab(tab).grid_columnconfigure(0, weight=1)
            self.tabview.tab(tab).grid_rowconfigure(0, weight=1)

        self.work_view = WorkView(
            self.tabview.tab("Work"), job_log_resolver=self._job_log_path
        )
        self.work_view.grid(row=0, column=0, sticky="nsew", padx=8, pady=8)

        self.logs_view = LogsView(
            self.tabview.tab("Logs"), run_log_resolver=self._run_log_path
        )
        self.logs_view.grid(row=0, column=0, sticky="nsew", padx=8, pady=8)

        self.history_view = HistoryView(self.tabview.tab("History"))
        self.history_view.grid(row=0, column=0, sticky="nsew", padx=8, pady=8)

        self.queue_view = QueueView(
            self.tabview.tab("Queue"),
            on_add=self._add_to_queue,
            on_run_queue=self._start_queue,
            on_stop_queue=self._stop_queue,
            on_open_project=self._open_from_queue,
        )
        self.queue_view.grid(row=0, column=0, sticky="nsew", padx=8, pady=8)

        self.empty_state = EmptyState(
            self,
            on_open=self._choose_project,
            on_recent=self._open_recent,
            dnd_available=_DND_AVAILABLE,
        )
        self.empty_state.set_recent(self.gui_state.recent_projects)

        # Branded footer strip (letterhead-inspired: hairline rule, wordmark + domain left, controls right).
        Divider(self, role="border").grid(row=4, column=0, sticky="ew")
        footer = ctk.CTkFrame(self, corner_radius=0, fg_color=theme.pair("surface.raised"))
        footer.grid(row=5, column=0, sticky="ew")
        footer.grid_columnconfigure(1, weight=1)

        footer_left = ctk.CTkFrame(footer, fg_color="transparent")
        footer_left.grid(row=0, column=0, sticky="w", padx=18, pady=8)
        self.footer_brand = BrandMark(
            footer_left,
            light_asset="wordmark-black.png",
            dark_asset="wordmark-white.png",
            bg_role="surface.raised",
            fallback_text="TECTONICA",
        )
        self.footer_brand.pack(side="left")
        footer_link = ctk.CTkLabel(
            footer_left,
            text="tectonica-b.com",
            font=theme.font(10),
            text_color=theme.pair("text.muted"),
            cursor="hand2",
        )
        footer_link.pack(side="left", padx=(10, 0))
        footer_link.bind("<Button-1>", lambda _e: webbrowser.open("https://tectonica-b.com"))

        footer_right = ctk.CTkFrame(footer, fg_color="transparent")
        footer_right.grid(row=0, column=2, sticky="e", padx=18, pady=6)
        self.update_button = ctk.CTkButton(
            footer_right,
            text="Update available",
            width=140,
            height=26,
            corner_radius=2,
            font=theme.font(11, weight="bold"),
            fg_color=theme.pair("warning"),
            hover_color=theme.pair("warning.hover"),
            text_color=("#FFFFFF", "#FFFFFF"),
            command=self._show_update_dialog,
        )
        self.appearance_menu = ctk.CTkOptionMenu(
            footer_right,
            values=["System", "Light", "Dark"],
            width=104,
            height=26,
            corner_radius=2,
            font=theme.font(11),
            command=self._change_appearance_mode,
        )
        self.appearance_menu.set(self.gui_state.appearance)
        self.appearance_menu.grid(row=0, column=1, sticky="e")

        self._show_empty_state(True)

    def _apply_window_icon(self) -> None:
        icon_path = theme.asset_path("monogram-black.png")
        if not icon_path.is_file():
            return
        try:
            self._icon_image = tk.PhotoImage(file=str(icon_path))
            self.iconphoto(True, self._icon_image)
        except tk.TclError:  # pragma: no cover
            pass

    def _bind_shortcuts(self) -> None:
        self.bind("<Control-o>", lambda _e: self._choose_project())
        self.bind("<F5>", lambda _e: self._start_pipeline())
        self.bind("<Escape>", lambda _e: self._confirm_cancel_pipeline())
        # The plan panel describes the folder as it was when loaded; a re-export
        # made while the window sat in the background left it describing the
        # old contents right up to the click.
        self.bind("<FocusIn>", self._on_focus_in, add="+")

    def _on_focus_in(self, event) -> None:
        if event.widget is not self or self._running or self.project_root is None:
            return
        now = time.monotonic()
        if now - self._last_plan_refresh < 2.0:
            return
        self._last_plan_refresh = now
        try:
            # Only when the folder changed: a redraw would also replace the
            # "Run completed / failed" line the user came back to read.
            if self._plan_signature() != self._shown_plan_signature:
                self._refresh_plan()
        except Exception:  # noqa: BLE001 - a stale panel beats a broken focus event
            pass

    def _plan_signature(self) -> tuple:
        if self.project_root is None:
            return ()
        log_dir = self.current_settings.log_dir if self.current_settings else Path("logs")
        return self._signature_of(plan_run(self.project_root, log_dir))

    @staticmethod
    def _signature_of(plan) -> tuple:
        return (
            plan.mode,
            plan.dwg_count,
            plan.replaces_previous,
            tuple(str(path) for path in plan.deletes),
        )

    def _show_empty_state(self, empty: bool) -> None:
        if empty:
            self.run_panel.grid_forget()
            self.result_panel.grid_forget()
            self.tabview.grid_forget()
            self.empty_state.grid(row=3, column=0, sticky="nsew", padx=14, pady=10)
        else:
            self.empty_state.grid_forget()
            self.run_panel.grid(row=1, column=0, sticky="ew", padx=14, pady=(10, 8))
            self.tabview.grid(row=3, column=0, sticky="nsew", padx=14, pady=(0, 8))

    # -- appearance --------------------------------------------------------
    def _change_appearance_mode(self, mode: str) -> None:
        ctk.set_appearance_mode(mode)
        self.gui_state.appearance = mode
        self.gui_state.save()
        # get_appearance_mode() resolves "System"; restyle after the switch.
        self.after(50, self._apply_non_ctk_theme)

    def _apply_non_ctk_theme(self) -> None:
        self.project_bar.apply_theme()
        self.empty_state.apply_theme()
        self.footer_brand.apply_theme()
        self.work_view.apply_theme()
        self.logs_view.apply_theme()
        self.history_view.apply_theme()
        self.queue_view.apply_theme()

    # -- project loading ---------------------------------------------------
    def _choose_project(self) -> None:
        if self._guard_running():
            return
        path = filedialog.askdirectory(title="Select DWGMAGIC Project")
        if not path:
            return
        try:
            self._load_project(Path(path).resolve())
        except Exception as exc:  # pragma: no cover - surfaced via GUI
            messagebox.showerror("Project Load Failed", str(exc))

    def _open_recent(self, value: str) -> None:
        if self._guard_running():
            return
        path = Path(value)
        if not path.exists():
            messagebox.showerror("Not Found", f"{path} no longer exists.")
            self.gui_state.recent_projects = [
                item for item in self.gui_state.recent_projects if item != value
            ]
            self.gui_state.save()
            self._refresh_recent_menu()
            return
        try:
            self._load_project(path)
        except Exception as exc:
            messagebox.showerror("Project Load Failed", str(exc))

    def _guard_running(self) -> bool:
        if self._running:
            messagebox.showwarning(
                "Pipeline Running",
                "Wait for the current run to finish before switching projects.",
            )
            return True
        return False

    def _apply_gui_overrides(self, settings: Settings) -> Settings:
        """Apply persisted GUI option overrides onto a loaded Settings object."""

        updates: dict[str, object] = {}
        state = self.gui_state
        if state.max_workers is not None:
            updates["max_workers"] = max(1, min(state.max_workers, self.cpu_count))
        if state.fix_spot_elevations is not None:
            updates["fix_spot_elevations"] = state.fix_spot_elevations
        if state.xref_xplode_toggle is not None:
            updates["xref_xplode_toggle"] = state.xref_xplode_toggle
        if state.continue_on_error is not None:
            updates["continue_on_error"] = state.continue_on_error
        if state.job_timeout is not None:
            updates["job_timeout"] = state.job_timeout
        if state.autocad_executable is not None:
            updates["autocad_executable"] = Path(state.autocad_executable)
        if state.insunits is not None:
            updates["insunits"] = state.insunits
        if state.mxr_dwg_version is not None:
            updates["mxr_dwg_version"] = state.mxr_dwg_version
        if state.mm_dwg_version is not None:
            updates["mm_dwg_version"] = state.mm_dwg_version
        if state.spot_elevation_marker is not None:
            updates["spot_elevation_marker"] = state.spot_elevation_marker
        return dataclasses.replace(settings, **updates) if updates else settings

    def _load_project(self, project_root: Path) -> None:
        if not project_root.exists():
            raise FileNotFoundError(project_root)

        base_settings = self.settings_loader(project_root)
        settings = self._apply_gui_overrides(base_settings)
        environment = self.environment_builder(settings)
        logger_factory = self.logger_factory_builder(settings).with_handlers(self.log_handler)
        runner = self.runner_factory(settings)
        coordinator = self.coordinator_factory(runner)

        if self.logger_factory is not None:
            self.logger_factory.close()

        self._base_settings = base_settings
        self.current_settings = settings
        self.environment = environment
        self.logger_factory = logger_factory
        self.runner = runner
        self.coordinator = coordinator
        self.context = None
        self.project_root = project_root

        self.stages = build_default_stages(environment, logger_factory, runner, coordinator)
        self.stage_names = [stage.name for stage in self.stages]
        self.pipeline = PipelineRunner.from_iterable(self.stages)

        self.title(f"DWGMAGIC v{dwgmagic.__version__} — {project_root.name}")
        self._show_empty_state(False)
        self.result_panel.grid_forget()
        self.project_bar.set_project(project_root)
        self.work_view.reset(self.stage_names)
        self._append_log(f"Loaded project at {project_root}")

        self._refresh_plan()
        self.history_view.load_project(project_root, settings.log_dir)
        self.gui_state.remember_project(project_root)
        self.gui_state.save()
        self._refresh_recent_menu()
        self._run_project_checks(settings)

        if self._autorun_pending:
            self._autorun_pending = False
            self._append_log("Autorun requested — starting pipeline")
            self.after(700, self._start_autorun)

    def _start_autorun(self) -> None:
        """Start an unattended run, unless it would delete the user's own files.

        Autorun comes from the folder context menu, so nobody has looked at the
        plan panel yet. Regenerated artifacts are fine to replace; anything
        else needs an explicit yes.
        """

        if self.project_root is None:
            return
        log_dir = self.current_settings.log_dir if self.current_settings else Path("logs")
        unexpected = plan_run(self.project_root, log_dir).unexpected_deletes
        if unexpected:
            shown = "\n".join(f"  • {path.name}" for path in unexpected[:10])
            if len(unexpected) > 10:
                shown += f"\n  …and {len(unexpected) - 10} more"
            if not messagebox.askyesno(
                "Confirm run",
                "This run will delete files DWGMAGIC did not create:\n\n"
                f"{shown}\n\nRun anyway?",
                icon="warning",
            ):
                self._append_log("Autorun cancelled: the run would delete user files", level="warning")
                return
        self._start_pipeline()

    def _refresh_plan(self) -> None:
        """Show what a run would create and destroy, before the click."""

        if self.project_root is None:
            return
        log_dir = self.current_settings.log_dir if self.current_settings else Path("logs")
        plan = plan_run(self.project_root, log_dir)
        self._shown_plan_signature = self._signature_of(plan)
        inspection = inspect_project(self.project_root)
        classified = classify_dwg_files(inspection.dwg_names)
        self.project_bar.set_content(
            dwg=len(inspection.dwg_names),
            sheets=len(classified.sheets),
            views=len(classified.views),
            ignored=classified.ignored,
            orphans=classified.orphan_views,
            mode=inspection.mode,
        )
        self.run_panel.show_plan(plan)
        self.run_panel.set_manual_merge_available(can_manual_merge(self.project_root))
        if not inspection.is_project:
            self.run_panel.set_enabled(
                False,
                reason=f"Not a DWGMAGIC project — {inspection.describe()}",
            )
        else:
            self.run_panel.set_enabled(True)

    def _refresh_recent_menu(self) -> None:
        self.project_bar.set_recent(self.gui_state.recent_projects)
        self.empty_state.set_recent(self.gui_state.recent_projects)
        try:
            self.recent_menu.delete(0, tk.END)
            if not self.gui_state.recent_projects:
                self.recent_menu.add_command(label="(none)", state="disabled")
            for entry in self.gui_state.recent_projects:
                self.recent_menu.add_command(
                    label=entry, command=lambda p=entry: self._open_recent(p)
                )
        except tk.TclError:  # pragma: no cover
            pass

    # -- preflight ---------------------------------------------------------
    def _settings_fingerprint(self, settings: Settings) -> tuple:
        return (str(settings.autocad_executable), str(settings.tectonica_path))

    def _run_startup_checks(self) -> None:
        """Preflight before any project is open.

        Routed through ``settings_loader`` so environment and config overrides
        (``DWGMAGIC_AUTOCAD_PATH``, ``DWGMAGIC_TECTONICA_PATH``) are honoured —
        constructing a bare Settings here made preflight disagree with the run.
        """

        try:
            settings = self._apply_gui_overrides(self.settings_loader(APP_ROOT))
        except Exception:  # noqa: BLE001 - fall back rather than block startup
            settings = self._apply_gui_overrides(Settings(project_root=APP_ROOT))
        self._run_preflight(settings)

    def _run_project_checks(self, settings: Settings) -> None:
        self._run_preflight(settings)

    def _recheck_preflight(self) -> None:
        self._preflight_cache.clear()
        clear_verified_cache()
        settings = self.current_settings
        if settings is None:
            self._run_startup_checks()
        else:
            self._run_preflight(settings)

    def _run_preflight(self, settings: Settings) -> None:
        """Check the environment, reusing a cached result for the same config.

        Each of startup, project load and stage 1 used to launch accoreconsole
        — a multi-second cold start — to prove the same fact.
        """

        fingerprint = self._settings_fingerprint(settings)
        cached = self._preflight_cache.get(fingerprint)
        if cached is not None:
            for check, payload in cached.items():
                self.project_bar.set_check(check, **payload)
            return

        for check in ("autocad", "plugin", "trusted"):
            self.project_bar.set_check(check, "Checking…", None)

        def _check() -> None:
            results: dict[str, dict] = {}

            runner = self.runner_factory(settings)
            try:
                exe = runner.discover()
                results["autocad"] = {"status": f"Found: {exe}", "ok": True}
            except Exception:
                results["autocad"] = {
                    "status": "Not found (install AutoCAD or set --autocad-path)",
                    "ok": False,
                }

            dll = settings.tectonica_path / "tectonica.dll"
            results["plugin"] = {
                "status": "Present" if dll.exists() else f"Missing: {dll}",
                "ok": dll.exists(),
            }

            if results["autocad"]["ok"] and dll.exists():
                try:
                    TrustedFolderChecker(runner).check(settings, logging.getLogger("Preflight"))
                    results["trusted"] = {
                        "status": f"OK — {settings.tectonica_path}", "ok": True
                    }
                except Exception:
                    results["trusted"] = {
                        "status": f"AutoCAD does not trust {settings.tectonica_path}",
                        "ok": False,
                        "fixable": True,
                        "target": str(settings.tectonica_path),
                    }
            else:
                results["trusted"] = {"status": "Skipped (see above)", "ok": None}

            self.event_queue.put(
                ProgressEvent("preflight_done", {"fingerprint": fingerprint, "results": results})
            )

        threading.Thread(target=_check, daemon=True).start()

    def _apply_trusted_fix(self) -> None:
        target = self._trusted_fix_target
        self.project_bar.fix_button.configure(state="disabled", text="Fixing…")

        def _fix() -> None:
            try:
                modified = add_trusted_path(target)
                message = (
                    f"Added {target} to TRUSTEDPATHS of {len(modified)} AutoCAD profile(s)"
                    if modified
                    else f"{target} was already trusted by every profile"
                )
                self.event_queue.put(
                    ProgressEvent("log", {"name": "Preflight", "level": "INFO", "message": message})
                )
            except Exception as exc:
                self.event_queue.put(
                    ProgressEvent(
                        "log",
                        {"name": "Preflight", "level": "ERROR", "message": f"Fix failed: {exc}"},
                    )
                )
            self.event_queue.put(ProgressEvent("trusted_fix_done", {}))

        threading.Thread(target=_fix, daemon=True).start()

    # -- run control -------------------------------------------------------
    def _start_pipeline(self) -> None:
        if self._running or self.current_settings is None or self.environment is None:
            return
        if self.logger_factory is None or self.runner is None or self.coordinator is None:
            return
        project_root = self.current_settings.project_root
        inspection = inspect_project(project_root)
        if not inspection.is_project:
            self._append_log(f"Cannot run: {inspection.describe()}", level="error")
            return
        if inspection.first_run:
            self._append_log(f"First run in {project_root} — {inspection.describe()}")

        stages = build_default_stages(
            self.environment, self.logger_factory, self.runner, self.coordinator
        )
        self._launch_stages(stages, "pipeline")

    def _retry_failed_pipeline(self) -> None:
        if self._running or self.current_settings is None or self.environment is None:
            return
        if self.logger_factory is None or self.runner is None or self.coordinator is None:
            return
        latest = load_latest_manifest(
            self.current_settings.project_root, self.current_settings.log_dir
        )
        if latest is None:
            messagebox.showinfo("Retry failed", "No previous run manifest found.")
            return
        _, manifest_data = latest
        failed = failed_job_names(manifest_data)
        if not failed:
            messagebox.showinfo("Retry failed", "No failed jobs in the latest run.")
            return
        stages = build_retry_stages(
            self.environment,
            self.logger_factory,
            self.runner,
            self.coordinator,
            failed,
            manifest_dwg_files=manifest_data.get("dwg_files") or (),
        )
        self._append_log(f"Retrying {len(failed)} failed job(s) + merge: {', '.join(failed)}")
        self._launch_stages(stages, "retry")

    def _start_manual_merge(self) -> None:
        if self._running or self.current_settings is None:
            return
        if self.logger_factory is None or self.runner is None or self.coordinator is None:
            return
        if not can_manual_merge(self.current_settings.project_root):
            messagebox.showinfo(
                "Manual Merge",
                "Run the main pipeline first so <project>_MXR.dwg and scripts/MMM.scr exist.",
            )
            return
        stages = build_manual_merge_stages(self.logger_factory, self.runner, self.coordinator)
        self._launch_stages(stages, "manual merge")

    def _launch_stages(self, stages: Sequence[PipelineStage], label: str) -> None:
        self.stages = tuple(stages)
        self.stage_names = [stage.name for stage in self.stages]
        self.pipeline = PipelineRunner.from_iterable(self.stages)

        self._running = True
        self._completed_stages = 0
        self._job_total = 0
        self._job_completed = 0
        self._job_total_is_final = False
        self._job_logs = {}
        self._run_started = time.monotonic()

        workers = self._effective_workers()

        self.result_panel.grid_forget()
        self.work_view.reset(self.stage_names)
        self.work_view.set_filter("all")
        self.run_panel.begin_run(workers)
        self.project_bar.open_button.configure(state="disabled")
        self.tabview.set("Work")

        if self.coordinator is not None:
            self.coordinator.max_workers = workers
        if self.logger_factory is not None:
            # A fresh run_<timestamp>.log per run, not one per project load.
            self.logger_factory.start_new_run()
        self._append_log(f"Starting {label} run ({workers} parallel AutoCAD job(s))…")

        self._cancel_event = threading.Event()
        self.context = self._new_context()
        self.context.set("autocad_listener", self.listener)
        self.context.set(CANCEL_EVENT_KEY, self._cancel_event)

        self._pipeline_thread = threading.Thread(target=self._run_pipeline_thread, daemon=True)
        self._pipeline_thread.start()
        self.after(1000, self._tick)

    def _default_workers(self) -> int:
        """Configured parallelism (config/env), else the machine default."""

        base = getattr(self, "_base_settings", None) or self.current_settings
        if base is not None:
            return base.max_workers
        return default_max_workers()

    def _effective_workers(self) -> int:
        """The GUI's saved choice wins; otherwise the configured value."""

        workers = self.gui_state.max_workers or self._default_workers()
        return max(1, min(workers, self.cpu_count))

    def _new_context(self) -> ProjectContext:
        if not self.current_settings or not self.environment:
            raise RuntimeError("Project configuration has not been loaded")
        config = ProjectConfig(settings=self.current_settings, stages=self.stage_names)
        return ProjectContext(config=config, environment=self.environment)

    def _confirm_cancel_pipeline(self) -> None:
        """Esc is bound window-wide, so it also fires while typing elsewhere
        (the log search box). Killing every AutoCAD job needs a yes first."""

        if not self._running or self._cancel_event is None or self._cancel_event.is_set():
            return
        if messagebox.askyesno(
            "Cancel run", "Stop the run and kill the running AutoCAD jobs?", icon="warning"
        ):
            self._cancel_pipeline()

    def _cancel_pipeline(self) -> None:
        if not self._running or self._cancel_event is None:
            return
        self._cancel_event.set()
        self.run_panel.set_cancelling("Cancelling — waiting for AutoCAD jobs to stop…")
        self._append_log("Cancellation requested", level="warning")

    def _run_pipeline_thread(self) -> None:
        results = None
        manifest_path = None
        try:
            results = self.pipeline.run(self.context, listener=self.listener)
        except Exception as exc:  # pragma: no cover - surfaced via GUI
            self.event_queue.put(ProgressEvent("pipeline_error", {"error": str(exc)}))
        finally:
            if self.logger_factory is not None:
                self.logger_factory.close()
            manifest = None
            if results is not None:
                try:
                    run_id = self.logger_factory.run_id if self.logger_factory else None
                    manifest = build_manifest(self.context, results)
                    manifest_path = write_manifest(
                        self.context, results, run_id=run_id, manifest=manifest
                    )
                except Exception:  # noqa: BLE001 - a bad summary must not mask the run
                    manifest = None
                for line in self._safe_summary(results):
                    self.event_queue.put(
                        ProgressEvent("log", {"level": "INFO", "message": line, "name": "SUMMARY"})
                    )
            self.event_queue.put(
                ProgressEvent(
                    "pipeline_thread_complete",
                    {
                        "manifest": manifest,
                        "manifest_path": str(manifest_path) if manifest_path else None,
                    },
                )
            )

    def _safe_summary(self, results) -> list[str]:
        try:
            return build_summary_lines(self.context, results)
        except Exception:  # noqa: BLE001
            return []

    def _tick(self) -> None:
        if not self._running:
            return
        self.run_panel.tick()
        self.after(1000, self._tick)

    # -- event pump --------------------------------------------------------
    def _process_events(self) -> None:
        """Drain queued events.

        Rearming happens in ``finally``: a handler that raises must never be
        able to stop the pump, or the window stays alive and responsive while
        silently never updating again.
        """

        try:
            for _ in range(self._MAX_EVENTS_PER_TICK):
                try:
                    event = self.event_queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._handle_event(event)
                except Exception as exc:  # noqa: BLE001 - one bad event, not the pump
                    self._report_event_error(event, exc)
        finally:
            self.after(100, self._process_events)

    def _report_event_error(self, event: ProgressEvent, exc: Exception) -> None:
        """Surface a handler failure instead of losing it."""

        try:
            self._append_log(
                f"Internal error handling {event.kind!r} event: {exc!r}", level="error"
            )
        except Exception:  # noqa: BLE001 - the log widget itself may be the failure
            pass

    def _handle_event(self, event: ProgressEvent) -> None:
        kind = event.kind
        payload = event.payload

        if kind == "stage_started":
            self.work_view.set_stage_status(payload["name"], "running")
            self.run_panel.set_phase(f"Running {payload['name'].replace('_', ' ')}")
        elif kind == "stage_completed":
            name = payload["name"]
            succeeded = bool(payload.get("succeeded"))
            self._completed_stages += 1
            self.work_view.set_stage_status(
                name,
                "completed" if succeeded else "failed",
                duration=payload.get("duration"),
                detail="" if succeeded else str(payload.get("details") or "")[:60],
            )
            if succeeded and payload.get("data"):
                self._handle_stage_data(name, payload["data"])
            if not succeeded and payload.get("details"):
                self._append_log(f"Stage {name} failed: {payload['details']}", level="error")
            self._update_progress()
        elif kind == "jobs_planned":
            self._job_total = int(payload.get("total") or 0)
            self._job_total_is_final = self._job_total > 0
            self.work_view.set_plan(payload.get("batches") or [])
            self.run_panel.set_plan_total(self._job_total)
            summary = ", ".join(
                f"{len(b.get('jobs') or [])} {b.get('label')}"
                for b in payload.get("batches") or []
                if b.get("jobs")
            )
            self._append_log(f"Planned {self._job_total} AutoCAD job(s): {summary}")
            self._update_progress()
        elif kind == "job_queued":
            if not self._job_total_is_final:
                self._job_total += 1
            self.work_view.set_job_status(payload["name"], "queued")
        elif kind == "job_started":
            self.work_view.set_job_status(payload["name"], "running")
        elif kind == "job_output":
            line = payload.get("line", "")
            if line.strip():
                self.work_view.append_output(payload["name"], line)
        elif kind == "job_completed":
            name = payload["name"]
            succeeded = bool(payload.get("succeeded"))
            duration = payload.get("duration")
            if payload.get("log_path"):
                self._job_logs[name] = Path(str(payload["log_path"]))
            self.work_view.set_job_status(
                name,
                "completed" if succeeded else "failed",
                code=payload.get("returncode"),
                duration=duration,
            )
            self._job_completed = min(self._job_total or self._job_completed + 1, self._job_completed + 1)
            self.run_panel.record_job(duration)
            reason = payload.get("failure_reason")
            message = (
                f"Job {name} {'succeeded' if succeeded else 'failed'} "
                f"with code {payload.get('returncode')}"
                + (f" ({reason})" if reason else "")
            )
            self._append_log(message, level="info" if succeeded else "error")
            stderr = (payload.get("stderr") or "").strip()
            if stderr:
                self.work_view.append_output(name, stderr)
            self._update_progress()
        elif kind == "job_failed":
            self.work_view.set_job_status(payload["name"], "failed")
            self._job_completed += 1
            self._append_log(
                f"Job {payload['name']} failed: {payload.get('error', '')}", level="error"
            )
            self._update_progress()
        elif kind == "pipeline_completed":
            pass  # the result panel is driven by the manifest on thread completion
        elif kind == "pipeline_error":
            self._append_log(f"Pipeline crashed: {payload['error']}", level="error")
        elif kind == "pipeline_thread_complete":
            self._finish_run(payload)
        elif kind == "log":
            level = str(payload.get("level", "INFO")).upper()
            display = (
                "error" if level in {"ERROR", "CRITICAL"}
                else "warning" if level == "WARNING"
                else "info"
            )
            self._append_log(payload.get("message", ""), level=display)
        elif kind == "preflight_done":
            self._preflight_cache[tuple(payload["fingerprint"])] = payload["results"]
            for check, result in payload["results"].items():
                self.project_bar.set_check(check, **result)
            trusted = payload["results"].get("trusted", {})
            if trusted.get("fixable"):
                self._trusted_fix_target = Path(trusted.get("target") or APP_ROOT)
                # An inline banner in the expanded detail, not a modal fired
                # over whatever the user is doing seconds after launch.
                self.project_bar.expand_detail()
        elif kind == "trusted_fix_done":
            self.project_bar.fix_button.configure(state="normal", text="Fix trusted path")
            self._recheck_preflight()
        elif kind == "update_available":
            self._update_info = payload
            self.update_button.configure(text=f"Update to v{payload.get('latest', '?')}")
            self.update_button.grid(row=0, column=0, sticky="e", padx=(0, 8))
            self._append_log(
                f"Update available: v{payload.get('current')} → v{payload.get('latest')}"
            )

    def _handle_stage_data(self, stage_name: str, data: Mapping[str, object]) -> None:
        if stage_name == "preprocess":
            for key, label in (
                ("ignored", "Ignored files (no matching convention)"),
                ("orphan_views", "Views without a matching sheet"),
            ):
                values = data.get(key) or []
                if values and isinstance(values, Iterable):
                    self._append_log(
                        f"{label}: {', '.join(map(str, values))}", level="warning"
                    )

    def _finish_run(self, payload: Mapping[str, object]) -> None:
        self._running = False
        cancelled = self._cancel_event is not None and self._cancel_event.is_set()
        self._cancel_event = None
        self.run_panel.end_run()
        self.project_bar.open_button.configure(state="normal")
        self.work_view.mark_remaining_skipped()

        if not self._shutting_down:
            # The run changed the folder (a first run turns it into an archive
            # project); the plan panel must describe the *next* click. Done
            # before the outcome is written so the phase line keeps the result.
            try:
                self._refresh_plan()
            except Exception as exc:  # noqa: BLE001 - a stale panel must not mask the result
                self._append_log(f"Could not refresh the run plan: {exc}", level="warning")
            if self.project_root is not None:
                log_dir = self.current_settings.log_dir if self.current_settings else Path("logs")
                self.history_view.load_project(self.project_root, log_dir)

        elapsed = time.monotonic() - self._run_started if self._run_started else None
        manifest = payload.get("manifest")
        if isinstance(manifest, dict):
            manifest_path = payload.get("manifest_path")
            can_retry = self.project_root is not None and (self.project_root / "derevitized").is_dir()
            can_mm = self.project_root is not None and can_manual_merge(self.project_root)
            self.result_panel.show(
                manifest,
                elapsed=elapsed,
                cancelled=cancelled,
                manifest_path=Path(str(manifest_path)) if manifest_path else None,
                logs_dir=self._logs_dir(),
                can_retry=can_retry,
                can_manual_merge=can_mm,
            )
            self.result_panel.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 8))
            succeeded = bool(manifest.get("succeeded")) and not cancelled
        else:
            succeeded = False

        if cancelled:
            self.run_panel.set_phase("Run cancelled")
        elif succeeded:
            self.run_panel.set_phase("Run completed")
        else:
            self.run_panel.set_phase("Run failed")

        if self._shutting_down:
            self._save_state_and_destroy()
            return

        if self._queue_running and self._active_queue_project is not None:
            q_status = "skipped" if cancelled else ("completed" if succeeded else "failed")
            dur_str = f"{elapsed:.1f}s" if elapsed else ""
            self.queue_view.set_status(self._active_queue_project, q_status, dur_str)
            self._active_queue_project = None
            if cancelled or self._queue_stop_requested:
                self._finish_queue("Queue stopped")
            else:
                self.after(200, self._advance_queue)

    def _update_progress(self) -> None:
        """Weight the AutoCAD stage by its real share of the run."""

        stages = len(self.stage_names) or 1
        other_stages = max(1, stages - 1)
        non_autocad_share = (1.0 - _AUTOCAD_WEIGHT) / other_stages
        completed_non_autocad = min(self._completed_stages, other_stages)
        fraction = completed_non_autocad * non_autocad_share
        if self._job_total:
            fraction += _AUTOCAD_WEIGHT * (self._job_completed / self._job_total)
        detail = f"{self._job_completed}/{self._job_total} jobs" if self._job_total else ""
        self.run_panel.set_progress(min(1.0, fraction), detail)

    # -- helpers -----------------------------------------------------------
    def _logs_dir(self) -> Path | None:
        if self.current_settings is None:
            return None
        return self.current_settings.project_root / self.current_settings.log_dir

    def _job_log_path(self, job_name: str) -> Path | None:
        reported = self._job_logs.get(job_name)
        if reported is not None and reported.exists():
            return reported
        logs = self._logs_dir()
        if logs is None:
            return None
        # Dumps are named by script stem, which drops the job's "view:"/"sheet:" prefix.
        stem = job_name.split(":", 1)[-1]
        for candidate in (stem, stem.upper(), f"{stem.upper()}_SHEET", f"{stem.upper()}-VIEW"):
            path = logs / "jobs" / f"{candidate}.out.txt"
            if path.exists():
                return path
        matches = sorted((logs / "jobs").glob(f"*{stem}*.out.txt")) if (logs / "jobs").exists() else []
        return matches[0] if matches else None

    def _run_log_path(self) -> Path | None:
        logs = self._logs_dir()
        if logs is None or not logs.exists():
            return None
        candidates = sorted(logs.glob("run_*.log"), reverse=True)
        return candidates[0] if candidates else None

    def _open_project_folder(self) -> None:
        from dwgmagic.gui.widgets import open_path

        if self.project_root is not None:
            open_path(self.project_root)

    def _open_logs_folder(self) -> None:
        from dwgmagic.gui.widgets import open_path

        logs = self._logs_dir()
        if logs is not None and logs.exists():
            open_path(logs)

    def _open_crash_log(self) -> None:
        from dwgmagic.crashlog import crash_log_path
        from dwgmagic.gui.widgets import open_path

        path = crash_log_path()
        if path.exists():
            open_path(path)
        else:
            messagebox.showinfo("Crash log", f"No crash log yet.\n\nIt would be written to:\n{path}")

    def _show_about(self) -> None:
        dialog = ctk.CTkToplevel(self)
        dialog.title("About DWGMAGIC")
        dialog.geometry("440x310")
        dialog.resizable(False, False)
        dialog.transient(self)
        dialog.grab_set()

        card = ctk.CTkFrame(
            dialog,
            fg_color=theme.pair("surface.raised"),
            border_width=1,
            border_color=theme.pair("border"),
            corner_radius=2,
        )
        card.pack(fill="both", expand=True, padx=16, pady=16)

        mark = BrandMark(
            card,
            light_asset="lockup-stacked-black.png",
            dark_asset="lockup-stacked-white.png",
            bg_role="surface.raised",
            fallback_text="studio TECTONICA",
        )
        mark.pack(anchor="w", padx=20, pady=(20, 12))

        Divider(card, role="border").pack(fill="x", padx=20, pady=(0, 12))

        ctk.CTkLabel(
            card,
            text=f"DWGMAGIC  v{dwgmagic.__version__}",
            font=theme.font(14, weight="bold"),
            anchor="w",
        ).pack(fill="x", padx=20)
        ctk.CTkLabel(
            card,
            text="„Тектоника–Б“ ЕООД · арх. Димитър Балджиев",
            font=theme.font(11),
            text_color=theme.pair("text.muted"),
            anchor="w",
        ).pack(fill="x", padx=20, pady=(2, 8))

        site_link = ctk.CTkLabel(
            card,
            text="tectonica-b.com  ·  contact@tectonica-b.com",
            font=theme.font(11),
            text_color=theme.pair("info"),
            anchor="w",
            cursor="hand2",
        )
        site_link.pack(fill="x", padx=20, pady=(0, 12))
        site_link.bind("<Button-1>", lambda _e: webbrowser.open("https://tectonica-b.com"))

        ctk.CTkLabel(
            card,
            text="APPLICATION FOLDER",
            font=theme.font(9, weight="bold"),
            text_color=theme.pair("text.muted"),
            anchor="w",
        ).pack(fill="x", padx=20)
        ctk.CTkLabel(
            card,
            text=str(APP_ROOT),
            font=(theme.MONO_FAMILY, 10),
            text_color=theme.pair("text.muted"),
            anchor="w",
            wraplength=360,
            justify="left",
        ).pack(fill="x", padx=20, pady=(2, 14))

        footer = ctk.CTkFrame(card, fg_color="transparent")
        footer.pack(fill="x", padx=20, pady=(0, 16))
        ctk.CTkButton(
            footer,
            text="Copy path",
            width=90,
            height=28,
            corner_radius=2,
            font=theme.font(11),
            fg_color="transparent",
            border_width=1,
            border_color=theme.pair("border"),
            text_color=theme.pair("text"),
            hover_color=theme.pair("surface.sunken"),
            command=lambda: copy_to_clipboard(dialog, str(APP_ROOT)),
        ).pack(side="left")
        ctk.CTkButton(
            footer,
            text="Close",
            width=84,
            height=28,
            corner_radius=2,
            font=theme.font(11, weight="bold"),
            fg_color=theme.pair("accent"),
            hover_color=theme.pair("accent.hover"),
            text_color=theme.pair("accent.text"),
            command=dialog.destroy,
        ).pack(side="right")

    def _show_options(self) -> None:
        """Per-run options. Persisted per machine in GuiState."""

        if self._options_window is not None and self._options_window.winfo_exists():
            self._options_window.lift()
            self._options_window.focus_set()
            return

        base = getattr(self, "_base_settings", None) or self.current_settings or Settings(project_root=APP_ROOT)
        effective = self.current_settings or self._apply_gui_overrides(base)

        window = ctk.CTkToplevel(self)
        window.title("Options")
        window.geometry("490x570")
        window.resizable(False, False)
        window.transient(self)
        window.grab_set()
        self._options_window = window

        def _close() -> None:
            self._options_window = None
            window.destroy()

        window.protocol("WM_DELETE_WINDOW", _close)

        body = ctk.CTkFrame(window, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=18, pady=14)
        body.grid_columnconfigure(0, weight=1)

        # Parallel workers
        ctk.CTkLabel(
            body, text="PARALLEL AUTOCAD JOBS", font=theme.font(10, weight="bold"),
            text_color=theme.pair("text.muted"),
        ).pack(anchor="w", pady=(0, 4))
        worker_row = ctk.CTkFrame(body, fg_color="transparent")
        worker_row.pack(fill="x", pady=(0, 10))
        menu = ctk.CTkOptionMenu(
            worker_row, values=[str(i) for i in range(1, self.cpu_count + 1)], width=100,
            corner_radius=2, font=theme.font(11),
        )
        default_workers = max(1, min(self._default_workers(), self.cpu_count))
        menu.set(str(self._effective_workers()))
        menu.pack(side="left")
        ctk.CTkLabel(
            worker_row,
            text=f"{self.cpu_count} CPUs available · default {default_workers}",
            font=theme.font(11),
            text_color=theme.pair("text.muted"),
        ).pack(side="left", padx=(10, 0))

        # Toggles
        fix_spot_var = tk.BooleanVar(value=effective.fix_spot_elevations)
        ctk.CTkCheckBox(
            body,
            text="Fix spot elevations (FixSpotElevations.lsp)",
            variable=fix_spot_var,
            font=theme.font(11),
        ).pack(anchor="w", pady=4)

        xref_xplode_var = tk.BooleanVar(value=effective.xref_xplode_toggle)
        ctk.CTkCheckBox(
            body,
            text="Explode bound xrefs with tecBXT",
            variable=xref_xplode_var,
            font=theme.font(11),
        ).pack(anchor="w", pady=4)

        continue_var = tk.BooleanVar(value=effective.continue_on_error)
        ctk.CTkCheckBox(
            body,
            text="Continue on error (keep running remaining jobs)",
            variable=continue_var,
            font=theme.font(11),
        ).pack(anchor="w", pady=(4, 12))

        Divider(body, role="border").pack(fill="x", pady=(0, 10))

        # Job timeout
        ctk.CTkLabel(
            body, text="PER-JOB TIMEOUT (SECONDS)", font=theme.font(10, weight="bold"),
            text_color=theme.pair("text.muted"),
        ).pack(anchor="w", pady=(0, 4))
        timeout_entry = ctk.CTkEntry(body, width=140, corner_radius=2, font=theme.font(11))
        timeout_entry.insert(0, str(int(effective.job_timeout)))
        timeout_entry.pack(anchor="w", pady=(0, 12))

        # Custom AutoCAD path
        ctk.CTkLabel(
            body,
            text="AUTOCAD CONSOLE OVERRIDE (OPTIONAL)",
            font=theme.font(10, weight="bold"),
            text_color=theme.pair("text.muted"),
        ).pack(anchor="w", pady=(0, 4))
        acad_row = ctk.CTkFrame(body, fg_color="transparent")
        acad_row.pack(fill="x", pady=(0, 4))
        acad_entry = ctk.CTkEntry(
            acad_row, placeholder_text="Auto-detect accoreconsole.exe",
            corner_radius=2, font=theme.font(11),
        )
        if effective.autocad_executable:
            acad_entry.insert(0, str(effective.autocad_executable))
        acad_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))

        def _browse_acad() -> None:
            chosen = filedialog.askopenfilename(
                parent=window,
                title="Select accoreconsole.exe",
                filetypes=[("AutoCAD Console", "accoreconsole.exe"), ("Executables", "*.exe"), ("All files", "*.*")],
            )
            if chosen:
                acad_entry.delete(0, tk.END)
                acad_entry.insert(0, chosen)

        ctk.CTkButton(
            acad_row, text="Browse…", width=80, corner_radius=2, font=theme.font(11),
            fg_color="transparent", border_width=1, border_color=theme.pair("border"),
            text_color=theme.pair("text"), hover_color=theme.pair("surface.sunken"),
            command=_browse_acad,
        ).pack(side="left")

        Divider(body, role="border").pack(fill="x", pady=(10, 10))

        # Post-merge DWG format & spot-elevation marker (C6)
        ctk.CTkLabel(
            body,
            text="DWG OUTPUT FORMAT & SPOT-ELEVATION MARKER",
            font=theme.font(10, weight="bold"),
            text_color=theme.pair("text.muted"),
        ).pack(anchor="w", pady=(0, 4))
        fmt_grid = ctk.CTkFrame(body, fg_color="transparent")
        fmt_grid.pack(fill="x", pady=(0, 8))
        fmt_grid.grid_columnconfigure(1, weight=1)
        fmt_grid.grid_columnconfigure(3, weight=1)

        ctk.CTkLabel(fmt_grid, text="INSUNITS:", font=ctk.CTkFont(size=11)).grid(
            row=0, column=0, sticky="w", padx=(0, 6), pady=3
        )
        insunits_entry = ctk.CTkEntry(fmt_grid, width=80)
        insunits_entry.insert(0, str(effective.insunits))
        insunits_entry.grid(row=0, column=1, sticky="w", padx=(0, 14), pady=3)

        ctk.CTkLabel(fmt_grid, text="Spot marker:", font=ctk.CTkFont(size=11)).grid(
            row=0, column=2, sticky="w", padx=(0, 6), pady=3
        )
        marker_entry = ctk.CTkEntry(fmt_grid, width=120)
        marker_entry.insert(0, effective.spot_elevation_marker)
        marker_entry.grid(row=0, column=3, sticky="w", pady=3)

        ctk.CTkLabel(fmt_grid, text="MXR version:", font=ctk.CTkFont(size=11)).grid(
            row=1, column=0, sticky="w", padx=(0, 6), pady=3
        )
        mxr_ver_entry = ctk.CTkEntry(fmt_grid, width=80)
        mxr_ver_entry.insert(0, effective.mxr_dwg_version)
        mxr_ver_entry.grid(row=1, column=1, sticky="w", padx=(0, 14), pady=3)

        ctk.CTkLabel(fmt_grid, text="MM / MMM ver:", font=ctk.CTkFont(size=11)).grid(
            row=1, column=2, sticky="w", padx=(0, 6), pady=3
        )
        mm_ver_entry = ctk.CTkEntry(fmt_grid, width=120)
        mm_ver_entry.insert(0, effective.mm_dwg_version)
        mm_ver_entry.grid(row=1, column=3, sticky="w", pady=3)

        def _reset_defaults() -> None:
            menu.set(str(default_workers))
            fix_spot_var.set(base.fix_spot_elevations)
            xref_xplode_var.set(base.xref_xplode_toggle)
            continue_var.set(base.continue_on_error)
            timeout_entry.delete(0, tk.END)
            timeout_entry.insert(0, str(int(base.job_timeout)))
            acad_entry.delete(0, tk.END)
            if base.autocad_executable:
                acad_entry.insert(0, str(base.autocad_executable))
            insunits_entry.delete(0, tk.END)
            insunits_entry.insert(0, str(base.insunits))
            mxr_ver_entry.delete(0, tk.END)
            mxr_ver_entry.insert(0, base.mxr_dwg_version)
            mm_ver_entry.delete(0, tk.END)
            mm_ver_entry.insert(0, base.mm_dwg_version)
            marker_entry.delete(0, tk.END)
            marker_entry.insert(0, base.spot_elevation_marker)

        def _save() -> None:
            try:
                workers = max(1, min(int(menu.get()), self.cpu_count))
            except ValueError:
                workers = default_workers
            try:
                timeout_val = float(timeout_entry.get().strip())
                if timeout_val <= 0:
                    raise ValueError
            except ValueError:
                messagebox.showerror(
                    "Invalid timeout",
                    "Per-job timeout must be a positive number of seconds.",
                    parent=window,
                )
                return
            try:
                insunits_val = int(insunits_entry.get().strip())
                if insunits_val < 0:
                    raise ValueError
            except ValueError:
                messagebox.showerror(
                    "Invalid INSUNITS",
                    "INSUNITS must be a non-negative integer (e.g. 4=mm, 5=cm, 6=m).",
                    parent=window,
                )
                return

            acad_text = acad_entry.get().strip()
            base_acad = str(base.autocad_executable) if base.autocad_executable else ""
            mxr_ver = mxr_ver_entry.get().strip() or base.mxr_dwg_version
            mm_ver = mm_ver_entry.get().strip() or base.mm_dwg_version
            marker_text = marker_entry.get() or base.spot_elevation_marker

            self.gui_state.max_workers = None if workers == default_workers else workers
            self.gui_state.fix_spot_elevations = (
                None if fix_spot_var.get() == base.fix_spot_elevations else fix_spot_var.get()
            )
            self.gui_state.xref_xplode_toggle = (
                None if xref_xplode_var.get() == base.xref_xplode_toggle else xref_xplode_var.get()
            )
            self.gui_state.continue_on_error = (
                None if continue_var.get() == base.continue_on_error else continue_var.get()
            )
            self.gui_state.job_timeout = (
                None if timeout_val == float(base.job_timeout) else timeout_val
            )
            self.gui_state.autocad_executable = (
                None if acad_text == base_acad else (acad_text or None)
            )
            self.gui_state.insunits = None if insunits_val == base.insunits else insunits_val
            self.gui_state.mxr_dwg_version = None if mxr_ver == base.mxr_dwg_version else mxr_ver
            self.gui_state.mm_dwg_version = None if mm_ver == base.mm_dwg_version else mm_ver
            self.gui_state.spot_elevation_marker = (
                None if marker_text == base.spot_elevation_marker else marker_text
            )
            self.gui_state.save()
            self._reapply_current_settings()
            _close()

        footer = ctk.CTkFrame(window, fg_color="transparent")
        footer.pack(fill="x", padx=18, pady=(0, 14))
        ctk.CTkButton(
            footer,
            text="Reset defaults",
            width=110,
            corner_radius=2,
            font=theme.font(11),
            fg_color="transparent",
            border_width=1,
            border_color=theme.pair("border"),
            text_color=theme.pair("text"),
            hover_color=theme.pair("surface.sunken"),
            command=_reset_defaults,
        ).pack(side="left")
        ctk.CTkButton(
            footer,
            text="Save",
            command=_save,
            width=90,
            corner_radius=2,
            font=theme.font(11, weight="bold"),
            fg_color=theme.pair("accent"),
            hover_color=theme.pair("accent.hover"),
            text_color=theme.pair("accent.text"),
        ).pack(side="right")
        ctk.CTkButton(
            footer,
            text="Cancel",
            width=80,
            corner_radius=2,
            font=theme.font(11),
            fg_color="transparent",
            border_width=1,
            border_color=theme.pair("border"),
            text_color=theme.pair("text"),
            hover_color=theme.pair("surface.sunken"),
            command=_close,
        ).pack(side="right", padx=(0, 8))

    def _reapply_current_settings(self) -> None:
        """Rebuild runner/stages when GUI options change for the open project."""

        if self.current_settings is None or self.project_root is None:
            self._recheck_preflight()
            return
        old_fp = self._settings_fingerprint(self.current_settings)
        base = getattr(self, "_base_settings", None) or self.current_settings
        settings = self._apply_gui_overrides(base)
        self.current_settings = settings
        if self.environment is not None and self.logger_factory is not None:
            self.runner = self.runner_factory(settings)
            self.coordinator = self.coordinator_factory(self.runner)
            self.stages = build_default_stages(
                self.environment, self.logger_factory, self.runner, self.coordinator
            )
            self.stage_names = [stage.name for stage in self.stages]
            self.pipeline = PipelineRunner.from_iterable(self.stages)
        if self._settings_fingerprint(settings) != old_fp:
            self._recheck_preflight()

    def _focus_job(self, job_name: str) -> None:
        self.tabview.set("Work")
        self.work_view.focus_job(job_name)

    def _append_log(self, message: str, *, level: str = "info", error: bool = False) -> None:
        if error:
            level = "error"
        self.logs_view.append(message, level)

    # -- drag & drop + batch queue -----------------------------------------
    def _on_drop(self, event) -> None:
        if self._guard_running():
            return
        raw_paths = self.tk.splitlist(event.data)
        dirs = [Path(p).resolve() for p in raw_paths if Path(p).is_dir()]
        if not dirs:
            messagebox.showinfo("Drop Folder", "Please drop one or more project folders, not files.")
            return
        if len(dirs) > 1:
            self.queue_view.add_projects(dirs)
            if self.project_root is None:
                try:
                    self._load_project(dirs[0])
                except Exception as exc:
                    messagebox.showerror("Project Load Failed", str(exc))
                    return
            self.tabview.set("Queue")
            self._append_log(f"Added {len(dirs)} folder(s) to batch queue")
            return
        try:
            self._load_project(dirs[0])
        except Exception as exc:
            messagebox.showerror("Project Load Failed", str(exc))

    def _add_to_queue(self) -> None:
        path = filedialog.askdirectory(title="Add Project Folder to Queue")
        if path:
            self.queue_view.add_projects([Path(path).resolve()])
            if self.project_root is None:
                try:
                    self._load_project(Path(path).resolve())
                    self.tabview.set("Queue")
                except Exception as exc:
                    messagebox.showerror("Project Load Failed", str(exc))

    def _open_from_queue(self, path: Path) -> None:
        if self._guard_running():
            return
        try:
            self._load_project(path)
        except Exception as exc:
            messagebox.showerror("Project Load Failed", str(exc))

    def _start_queue(self) -> None:
        if self._running or self._queue_running:
            return
        pending = self.queue_view.pending_projects()
        if not pending:
            all_items = self.queue_view.all_projects()
            if not all_items:
                messagebox.showinfo("Batch Queue", "Add at least one project folder to the queue first.")
                return
            self.queue_view.reset_statuses()
        self._queue_running = True
        self._queue_stop_requested = False
        self.queue_view.set_running(True)
        self._advance_queue()

    def _stop_queue(self) -> None:
        self._queue_stop_requested = True
        if self._running:
            self._cancel_pipeline()
        else:
            self._finish_queue("Queue stopped")

    def _advance_queue(self) -> None:
        if not self._queue_running or self._queue_stop_requested:
            self._finish_queue("Queue stopped")
            return
        pending = self.queue_view.pending_projects()
        if not pending:
            self._finish_queue("Batch queue completed")
            return
        next_project = pending[0]
        self._active_queue_project = next_project
        self.queue_view.set_status(next_project, "running", "Running…")
        try:
            self._load_project(next_project)
        except Exception as exc:
            self.queue_view.set_status(next_project, "failed", str(exc)[:60])
            self._active_queue_project = None
            self.after(100, self._advance_queue)
            return
        inspection = inspect_project(next_project)
        if not inspection.is_project:
            self.queue_view.set_status(next_project, "failed", "Not a valid project")
            self._active_queue_project = None
            self.after(100, self._advance_queue)
            return
        self._start_pipeline()

    def _finish_queue(self, message: str) -> None:
        self._queue_running = False
        self._queue_stop_requested = False
        self._active_queue_project = None
        self.queue_view.set_running(False)
        self._append_log(message)
        self.tabview.set("Queue")

    # -- updates -----------------------------------------------------------
    def _update_checks_enabled(self) -> bool:
        """CLI flag / env gate, plus the loaded project's ``check_updates``."""

        if not self._update_check_enabled:
            return False
        settings = self.current_settings
        return True if settings is None else bool(settings.check_updates)

    def _run_update_check(self) -> None:
        if not self._update_checks_enabled():
            return

        def _check() -> None:
            info = check_for_update()
            if info is not None:
                self.event_queue.put(
                    ProgressEvent(
                        "update_available",
                        {
                            "latest": info.latest,
                            "current": info.current,
                            "url": info.url,
                            "notes": info.notes,
                            "package_url": info.package_url,
                            "package_sha256": info.package_sha256,
                        },
                    )
                )

        threading.Thread(target=_check, daemon=True).start()

    def _show_update_dialog(self) -> None:
        """Show version diff and release notes before launching the updater."""

        if self._running:
            messagebox.showwarning(
                "Pipeline Running", "Finish or cancel the current run before updating."
            )
            return
        info = self._update_info or {}
        latest = info.get("latest", "?")
        current = info.get("current", dwgmagic.__version__)
        notes = str(info.get("notes") or "").strip() or "No release notes provided."
        package_url = info.get("package_url")
        release_url = info.get("url", "https://github.com/tectonicab/dwgmagic2/releases")

        dialog = ctk.CTkToplevel(self)
        dialog.title(f"Update to v{latest}")
        dialog.geometry("500x380")
        dialog.transient(self)
        dialog.grab_set()

        ctk.CTkLabel(
            dialog,
            text=f"DWGMAGIC v{current} → v{latest}",
            font=theme.font(15, weight="bold"),
            anchor="w",
        ).pack(fill="x", padx=18, pady=(16, 4))
        ctk.CTkLabel(
            dialog,
            text="RELEASE NOTES",
            font=theme.font(10, weight="bold"),
            text_color=theme.pair("text.muted"),
            anchor="w",
        ).pack(fill="x", padx=18, pady=(0, 6))

        box = ctk.CTkTextbox(dialog, wrap="word", font=theme.font(11))
        box.pack(fill="both", expand=True, padx=18, pady=(0, 12))
        box.insert("1.0", notes)
        box.configure(state="disabled")

        def _confirm() -> None:
            dialog.destroy()
            self._apply_update()

        footer = ctk.CTkFrame(dialog, fg_color="transparent")
        footer.pack(fill="x", padx=18, pady=(0, 14))
        ctk.CTkButton(
            footer,
            text="View on GitHub",
            width=120,
            corner_radius=2,
            font=theme.font(11),
            fg_color="transparent",
            border_width=1,
            border_color=theme.pair("border"),
            text_color=theme.pair("text"),
            hover_color=theme.pair("surface.sunken"),
            command=lambda: webbrowser.open(release_url),
        ).pack(side="left")
        ctk.CTkButton(
            footer,
            text="Install update" if package_url else "Open download",
            width=120,
            corner_radius=2,
            font=theme.font(11, weight="bold"),
            fg_color=theme.pair("success"),
            hover_color=theme.pair("success.hover"),
            text_color=("#FFFFFF", "#FFFFFF"),
            command=_confirm,
        ).pack(side="right")
        ctk.CTkButton(
            footer,
            text="Cancel",
            width=80,
            corner_radius=2,
            font=theme.font(11),
            fg_color="transparent",
            border_width=1,
            border_color=theme.pair("border"),
            text_color=theme.pair("text"),
            hover_color=theme.pair("surface.sunken"),
            command=dialog.destroy,
        ).pack(side="right", padx=(0, 8))

    def _apply_update(self) -> None:
        if self._running:
            messagebox.showwarning(
                "Pipeline Running", "Finish or cancel the current run before updating."
            )
            return
        info = self._update_info or {}
        package_url = info.get("package_url")
        if package_url and launch_updater(
            package_url,
            relaunch_gui=True,
            version=info.get("latest"),
            sha256=info.get("package_sha256"),
        ):
            messagebox.showinfo(
                "Updating",
                "The updater has been started. DWGMAGIC will close now and "
                "reopen once the update finishes.",
            )
            self._on_close()
        else:
            webbrowser.open(
                info.get("url", "https://github.com/tectonicab/dwgmagic2/releases")
            )

    # -- shutdown ----------------------------------------------------------
    def _on_close(self) -> None:
        if self._running and not self._shutting_down:
            proceed = messagebox.askyesno(
                "Pipeline Running",
                "A pipeline run is still in progress. Cancel it and exit?",
            )
            if not proceed:
                return
            self._begin_shutdown()
            return
        self._save_state_and_destroy()

    def _begin_shutdown(self) -> None:
        """Cancel the run and wait for AutoCAD to exit before destroying.

        The pipeline thread is a daemon, so destroying the window immediately
        kills it before the runner can reap its children — leaving orphaned
        accoreconsole processes holding locks on the project's DWG files.
        """

        self._shutting_down = True
        if self._cancel_event is not None:
            self._cancel_event.set()
        self.run_panel.set_cancelling()
        self._shutdown_deadline = time.monotonic() + self._SHUTDOWN_GRACE_SECONDS
        self._await_shutdown()

    def _await_shutdown(self) -> None:
        """Poll for the pipeline thread to finish; never block the main loop."""

        thread = self._pipeline_thread
        finished = thread is None or not thread.is_alive()
        expired = time.monotonic() >= (self._shutdown_deadline or 0.0)
        if finished or expired:
            if expired and not finished:
                self._append_log(
                    "AutoCAD jobs did not stop within "
                    f"{self._SHUTDOWN_GRACE_SECONDS:.0f}s; closing anyway.",
                    level="warning",
                )
            self._save_state_and_destroy()
            return
        self.after(200, self._await_shutdown)

    def _save_state_and_destroy(self) -> None:
        try:
            self.gui_state.geometry = self.geometry()
            self.gui_state.save()
        finally:
            self.destroy()

    def run(self) -> None:
        self.mainloop()


def run_gui(
    *,
    settings_loader: Callable[[Path], Settings],
    environment_builder: Callable[[Settings], Environment],
    runner_factory: Callable[[Settings], AutoCadRunner],
    coordinator_factory: Callable[[AutoCadRunner], AutoCadCoordinator],
    logger_factory_builder: Callable[[Settings], LoggerFactory],
    initial_project: Path | None = None,
    initial_queue: Sequence[Path] | None = None,
    autorun: bool = False,
    enable_update_check: bool = True,
) -> None:
    """Entry point used by the CLI to launch the GUI."""

    app = GuiApplication(
        settings_loader=settings_loader,
        environment_builder=environment_builder,
        runner_factory=runner_factory,
        coordinator_factory=coordinator_factory,
        logger_factory_builder=logger_factory_builder,
        initial_project=initial_project,
        initial_queue=initial_queue,
        autorun=autorun,
        enable_update_check=enable_update_check,
    )
    app.run()


__all__ = ["run_gui", "GuiApplication"]
