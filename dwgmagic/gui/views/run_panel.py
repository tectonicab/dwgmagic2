"""Zone B — the run plan before the click, the live header during the run.

Pressing Run is destructive: on a rerun it removes everything in the project
root that is not ``originals/``, the archives, ``logs/`` or a config file.
Here it is on screen, before the click, styled in the TECTONICA system.
"""
from __future__ import annotations

import time
from collections.abc import Callable

import customtkinter as ctk

from dwgmagic.gui import theme
from dwgmagic.miscutil import RunPlan

_MODE_LABELS = {
    "fresh": "First run — DWGs in the folder",
    "rerun": "Re-run — restoring from originals/",
    "archive": "Re-run — restoring from original.zip",
    "invalid": "Not a DWGMAGIC project",
}


class RunPanel(ctk.CTkFrame):
    def __init__(
        self,
        master,
        *,
        on_run: Callable[[], None],
        on_cancel: Callable[[], None],
        on_options: Callable[[], None],
        on_manual_merge: Callable[[], None] | None = None,
        **kwargs,
    ) -> None:
        super().__init__(
            master,
            corner_radius=2,
            border_width=1,
            border_color=theme.pair("border"),
            fg_color=theme.pair("surface.raised"),
            **kwargs,
        )
        self._on_run = on_run
        self._manual_merge_available = False
        self._started: float | None = None
        self._durations: list[float] = []
        self._total_jobs = 0
        self._done_jobs = 0
        self._workers = 1
        self._detail = ""

        self.grid_columnconfigure(0, weight=1)

        # Header line: phase/status on the left, actions on the right.
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=16, pady=(12, 8))
        header.grid_columnconfigure(1, weight=1)

        self.phase_label = ctk.CTkLabel(
            header, text="Ready", font=theme.font(14, weight="bold"), anchor="w"
        )
        self.phase_label.grid(row=0, column=0, sticky="w")

        self.timing_label = ctk.CTkLabel(
            header,
            text="",
            font=theme.font(11),
            text_color=theme.pair("text.muted"),
            anchor="w",
        )
        self.timing_label.grid(row=0, column=1, sticky="w", padx=(14, 0))

        buttons = ctk.CTkFrame(header, fg_color="transparent")
        buttons.grid(row=0, column=2, sticky="e")
        self.options_button = ctk.CTkButton(
            buttons,
            text="Options",
            width=82,
            height=32,
            corner_radius=2,
            font=theme.font(11),
            fg_color="transparent",
            border_width=1,
            border_color=theme.pair("border"),
            text_color=theme.pair("text"),
            hover_color=theme.pair("surface.sunken"),
            command=on_options,
        )
        self.options_button.pack(side="left", padx=(0, 8))
        self.manual_merge_button = ctk.CTkButton(
            buttons,
            text="Manual Merge",
            width=116,
            height=32,
            corner_radius=2,
            font=theme.font(11, weight="bold"),
            fg_color="transparent",
            border_width=1,
            border_color=theme.pair("info"),
            text_color=theme.pair("info"),
            hover_color=theme.pair("surface.sunken"),
            command=on_manual_merge,
        )
        self.run_button = ctk.CTkButton(
            buttons,
            text="▶  Run",
            width=118,
            height=34,
            corner_radius=2,
            font=theme.font(13, weight="bold"),
            fg_color=theme.pair("success"),
            hover_color=theme.pair("success.hover"),
            text_color=("#FFFFFF", "#FFFFFF"),
            command=self._on_run,
        )
        self.run_button.pack(side="left")
        self.cancel_button = ctk.CTkButton(
            buttons,
            text="■  Cancel",
            width=110,
            height=34,
            corner_radius=2,
            font=theme.font(12, weight="bold"),
            fg_color=theme.pair("danger"),
            hover_color=theme.pair("danger.hover"),
            text_color=("#FFFFFF", "#FFFFFF"),
            command=on_cancel,
        )

        # Progress bar, shown only while running — sleek architectural rule.
        self.progress = ctk.CTkProgressBar(self, height=4, corner_radius=0)
        self.progress.set(0)

        # The plan / reason surface.
        self.body = ctk.CTkFrame(self, fg_color="transparent")
        self.body.grid(row=2, column=0, sticky="ew", padx=16, pady=(0, 12))
        self.body.grid_columnconfigure(0, weight=1)
        self.body.grid_columnconfigure(1, weight=1)

        self.produces_label = ctk.CTkLabel(
            self.body, text="", font=theme.font(11), anchor="nw", justify="left"
        )
        self.produces_label.grid(row=0, column=0, sticky="nw", padx=(0, 16))
        self.deletes_label = ctk.CTkLabel(
            self.body, text="", font=theme.font(11), anchor="nw", justify="left"
        )
        self.deletes_label.grid(row=0, column=1, sticky="nw")

        self.set_enabled(False, reason="Open a project to begin.")

    # -- idle state -------------------------------------------------------
    def show_plan(self, plan: RunPlan) -> None:
        """Render what a run would produce and destroy."""

        label = _MODE_LABELS.get(plan.mode, plan.mode)
        if plan.mode == "fresh" and plan.replaces_previous:
            label = "New export — replaces the previous sources (kept in original.previous.zip)"
        self.phase_label.configure(text=label)
        if not plan.dwg_count:
            self.timing_label.configure(text="")
        else:
            self.timing_label.configure(text=f"{plan.dwg_count} DWG file(s)")

        shown_produces = [path.name for path in plan.produces[:10]]
        extra_produces = len(plan.produces) - len(shown_produces)
        if extra_produces > 0:
            shown_produces.append(f"…and {extra_produces} more")
        produces = "\n".join(f"    {name}" for name in shown_produces)
        self.produces_label.configure(
            text=f"WILL CREATE / OVERWRITE\n{produces}" if produces else "",
            text_color=theme.pair("text.muted"),
        )

        if plan.deletes:
            shown = [path.name for path in plan.deletes[:6]]
            extra = len(plan.deletes) - len(shown)
            if extra > 0:
                shown.append(f"…and {extra} more")
            listing = "\n".join(f"    {name}" for name in shown)
            self.deletes_label.configure(
                text=f"WILL DELETE FIRST\n{listing}", text_color=theme.pair("status.failed")
            )
        else:
            self.deletes_label.configure(
                text="WILL DELETE: nothing", text_color=theme.pair("text.muted")
            )

    def set_enabled(self, enabled: bool, *, reason: str = "") -> None:
        self.run_button.configure(state="normal" if enabled else "disabled")
        if not enabled and reason:
            self.phase_label.configure(text=reason)
            self.produces_label.configure(text="")
            self.deletes_label.configure(text="")

    def set_manual_merge_available(self, available: bool) -> None:
        self._manual_merge_available = available
        if available and self._started is None:
            self.manual_merge_button.pack(side="left", padx=(0, 8), before=self.run_button)
        else:
            self.manual_merge_button.pack_forget()

    # -- running state ----------------------------------------------------
    def begin_run(self, workers: int = 1) -> None:
        self._started = time.monotonic()
        self._durations = []
        self._total_jobs = 0
        self._done_jobs = 0
        self._workers = max(1, workers)
        self._detail = ""
        self.manual_merge_button.pack_forget()
        self.run_button.pack_forget()
        self.cancel_button.configure(state="normal", text="■  Cancel")
        self.cancel_button.pack(side="left")
        self.options_button.configure(state="disabled")
        self.progress.set(0)
        self.progress.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 10))
        self.produces_label.configure(text="")
        self.deletes_label.configure(text="")
        self.set_phase("Starting…")

    def end_run(self) -> None:
        self._started = None
        self.cancel_button.pack_forget()
        if self._manual_merge_available:
            self.manual_merge_button.pack(side="left", padx=(0, 8))
        self.run_button.pack(side="left")
        self.options_button.configure(state="normal")
        self.progress.grid_forget()

    def set_cancelling(self, text: str = "Stopping AutoCAD jobs…") -> None:
        self.cancel_button.configure(state="disabled", text="Stopping…")
        self.set_phase(text)

    def set_phase(self, text: str) -> None:
        self.phase_label.configure(text=text)

    def set_plan_total(self, total: int) -> None:
        self._total_jobs = total

    def record_job(self, duration: float | None) -> None:
        """Feed a completed job's duration so the ETA can be estimated."""

        self._done_jobs += 1
        if duration:
            self._durations.append(duration)

    def set_progress(self, fraction: float, detail: str = "") -> None:
        self.progress.set(max(0.0, min(1.0, fraction)))
        # Kept so the once-a-second tick does not wipe the job counter.
        self._detail = detail
        self._refresh_timing()

    def tick(self) -> None:
        self._refresh_timing()

    def _refresh_timing(self) -> None:
        detail = self._detail
        parts = []
        if self._started is not None:
            elapsed = int(time.monotonic() - self._started)
            parts.append(f"{elapsed // 60}:{elapsed % 60:02d}")
        eta = self._estimate_remaining()
        if eta is not None:
            parts.append(f"ETA ~{int(eta) // 60}:{int(eta) % 60:02d}")
        if detail:
            parts.append(detail)
        if parts:
            self.timing_label.configure(text="  ·  ".join(parts))

    def _estimate_remaining(self) -> float | None:
        """Mean completed-job duration projected over what is left."""

        if not self._durations or self._total_jobs <= 0:
            return None
        remaining = self._total_jobs - self._done_jobs
        if remaining <= 0:
            return None
        mean = sum(self._durations) / len(self._durations)
        rounds = -(-remaining // self._workers)  # ceil
        return mean * rounds


__all__ = ["RunPanel"]
