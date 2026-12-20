"""History tab — browse past run manifests for the active project."""
from __future__ import annotations

import json
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from typing import Any

import customtkinter as ctk

from dwgmagic.gui import theme
from dwgmagic.gui.widgets import copy_to_clipboard, open_path
from dwgmagic.manifest import list_run_manifests


def _format_size(size: int | None) -> str:
    if size is None:
        return "missing"
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size} B"


def _format_duration(seconds: float) -> str:
    if seconds >= 60:
        return f"{int(seconds // 60)}m {int(seconds % 60)}s"
    return f"{seconds:.1f}s"


class HistoryView(ctk.CTkFrame):
    """Displays past ``logs/run_*.json`` manifests and their details."""

    def __init__(self, master, **kwargs) -> None:
        super().__init__(master, fg_color="transparent", **kwargs)
        self._records: dict[str, tuple[Path, dict[str, Any]]] = {}
        self._selected_id: str | None = None

        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=1)

        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        self.summary_label = ctk.CTkLabel(
            bar,
            text="No run history yet",
            font=theme.font(11),
            text_color=theme.pair("text.muted"),
            anchor="w",
        )
        self.summary_label.pack(side="left")

        paned = tk.PanedWindow(
            self,
            orient=tk.HORIZONTAL,
            sashwidth=5,
            borderwidth=0,
            bg=theme.color("surface"),
        )
        paned.grid(row=1, column=0, sticky="nsew")
        self._paned = paned

        tree_frame = ctk.CTkFrame(
            paned,
            fg_color=theme.pair("surface.raised"),
            border_width=1,
            border_color=theme.pair("border"),
            corner_radius=2,
        )
        paned.add(tree_frame, minsize=340, width=480)

        self.tree = ttk.Treeview(
            tree_frame,
            columns=("status", "version", "jobs", "duration"),
            show="tree headings",
            selectmode="browse",
        )
        self.tree.heading("#0", text="Run")
        self.tree.heading("status", text="Result")
        self.tree.heading("version", text="Version")
        self.tree.heading("jobs", text="Jobs")
        self.tree.heading("duration", text="Time")
        self.tree.column("#0", minwidth=140, width=170, stretch=True)
        self.tree.column("status", width=86, anchor="w", stretch=False)
        self.tree.column("version", width=62, anchor="w", stretch=False)
        self.tree.column("jobs", width=80, anchor="w", stretch=False)
        self.tree.column("duration", width=68, anchor="e", stretch=False)

        scroll = ctk.CTkScrollbar(tree_frame, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        detail = ctk.CTkFrame(
            paned,
            fg_color=theme.pair("surface.raised"),
            border_width=1,
            border_color=theme.pair("border"),
            corner_radius=2,
        )
        paned.add(detail, minsize=260)

        head = ctk.CTkFrame(detail, fg_color="transparent")
        head.pack(fill="x", padx=12, pady=(10, 4))
        self.detail_title = ctk.CTkLabel(
            head, text="Select a run", font=theme.font(13, weight="bold"), anchor="w"
        )
        self.detail_title.pack(side="left")

        actions = ctk.CTkFrame(detail, fg_color="transparent")
        actions.pack(fill="x", padx=12, pady=(0, 6))
        self.open_manifest_btn = ctk.CTkButton(
            actions,
            text="Open manifest",
            width=110,
            height=26,
            corner_radius=2,
            font=theme.font(11),
            fg_color="transparent",
            border_width=1,
            border_color=theme.pair("border"),
            text_color=theme.pair("text"),
            hover_color=theme.pair("surface.sunken"),
            command=self._open_manifest,
        )
        self.open_log_btn = ctk.CTkButton(
            actions,
            text="Open run log",
            width=100,
            height=26,
            corner_radius=2,
            font=theme.font(11),
            fg_color="transparent",
            border_width=1,
            border_color=theme.pair("border"),
            text_color=theme.pair("text"),
            hover_color=theme.pair("surface.sunken"),
            command=self._open_log,
        )
        self.copy_btn = ctk.CTkButton(
            actions,
            text="Copy JSON",
            width=90,
            height=26,
            corner_radius=2,
            font=theme.font(11),
            fg_color="transparent",
            border_width=1,
            border_color=theme.pair("border"),
            text_color=theme.pair("text"),
            hover_color=theme.pair("surface.sunken"),
            command=self._copy_json,
        )

        self.detail_text = ctk.CTkTextbox(detail, wrap="word", font=(theme.MONO_FAMILY, 11))
        self.detail_text.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        self.detail_text.configure(state="disabled")

        self.apply_theme()

    def apply_theme(self) -> None:
        for status in ("completed", "failed"):
            self.tree.tag_configure(f"status:{status}", foreground=theme.status_color(status))
        try:
            self._paned.configure(bg=theme.color("surface"))
        except tk.TclError:  # pragma: no cover
            pass

    def load_project(self, project_root: Path | None, log_dir: Path = Path("logs")) -> None:
        for row in self.tree.get_children():
            self.tree.delete(row)
        self._records.clear()
        self._selected_id = None
        self._clear_detail()

        if project_root is None:
            self.summary_label.configure(text="No project open")
            return

        entries = list_run_manifests(project_root, log_dir)
        if not entries:
            self.summary_label.configure(text="No previous runs recorded for this project")
            return

        self.summary_label.configure(text=f"{len(entries)} recorded run(s)")
        for idx, (path, manifest) in enumerate(entries):
            iid = f"run:{idx}"
            self._records[iid] = (path, manifest)
            when = str(manifest.get("generated_at") or path.stem.removeprefix("run_"))
            when = when.replace("T", " ")
            succeeded = bool(manifest.get("succeeded"))
            status_text = "✓ Passed" if succeeded else "✗ Failed"
            version = f"v{manifest.get('version', '?')}"
            jobs = manifest.get("jobs") or []
            failed_count = sum(1 for j in jobs if isinstance(j, dict) and not j.get("succeeded"))
            jobs_text = (
                f"{len(jobs) - failed_count}/{len(jobs)}" if jobs else "—"
            )
            stages = manifest.get("stages") or []
            total_dur = sum(
                float(s.get("duration_s") or 0.0) for s in stages if isinstance(s, dict)
            )
            tag = "status:completed" if succeeded else "status:failed"
            self.tree.insert(
                "",
                tk.END,
                iid=iid,
                text=when,
                values=(status_text, version, jobs_text, _format_duration(total_dur)),
                tags=(tag,),
            )

        first = self.tree.get_children()
        if first:
            self.tree.selection_set(first[0])
            self._show_record(first[0])

    def _clear_detail(self) -> None:
        self.detail_title.configure(text="Select a run")
        self.open_manifest_btn.pack_forget()
        self.open_log_btn.pack_forget()
        self.copy_btn.pack_forget()
        self.detail_text.configure(state="normal")
        self.detail_text.delete("1.0", tk.END)
        self.detail_text.configure(state="disabled")

    def _on_select(self, _event=None) -> None:
        sel = self.tree.selection()
        if sel:
            self._show_record(sel[0])

    def _show_record(self, iid: str) -> None:
        record = self._records.get(iid)
        if not record:
            self._clear_detail()
            return
        self._selected_id = iid
        path, manifest = record
        when = str(manifest.get("generated_at") or path.stem).replace("T", " ")
        succeeded = bool(manifest.get("succeeded"))
        self.detail_title.configure(text=f"{'✓' if succeeded else '✗'}  {when}")

        self.open_manifest_btn.pack(side="left", padx=(0, 6))
        log_file = path.with_suffix(".log")
        if log_file.is_file():
            self.open_log_btn.pack(side="left", padx=(0, 6))
        else:
            self.open_log_btn.pack_forget()
        self.copy_btn.pack(side="left")

        lines: list[str] = [
            f"Project:  {manifest.get('project', '?')}",
            f"Version:  v{manifest.get('version', '?')}",
            f"Result:   {'Succeeded' if succeeded else 'Failed'}",
            f"DWGs:     {len(manifest.get('dwg_files') or [])}",
            "",
            "Stages:",
        ]
        for stage in manifest.get("stages") or []:
            mark = "✓" if stage.get("succeeded") else "✗"
            dur = _format_duration(float(stage.get("duration_s") or 0.0))
            detail = f" — {stage['details']}" if stage.get("details") else ""
            lines.append(f"  {mark} {stage.get('name')} ({dur}){detail}")

        deliverables = manifest.get("deliverables") or []
        if deliverables:
            lines.extend(["", "Deliverables:"])
            for item in deliverables:
                mark = "✓" if item.get("exists") else "✗"
                name = Path(str(item.get("path", ""))).name
                lines.append(f"  {mark} {name} ({_format_size(item.get('size_bytes'))})")

        jobs = manifest.get("jobs") or []
        failed_jobs = [j for j in jobs if isinstance(j, dict) and not j.get("succeeded")]
        if failed_jobs:
            lines.extend(["", f"Failed jobs ({len(failed_jobs)}):"])
            for job in failed_jobs:
                reason = job.get("failure_reason") or f"exit {job.get('returncode')}"
                lines.append(f"  ✗ {job.get('name')}: {reason}")

        settings = manifest.get("settings") or {}
        if settings:
            lines.extend(["", "Settings:"])
            for key in (
                "max_workers",
                "job_timeout",
                "fix_spot_elevations",
                "xref_xplode_toggle",
                "continue_on_error",
                "insunits",
                "mxr_dwg_version",
                "mm_dwg_version",
                "spot_elevation_marker",
            ):
                if key in settings:
                    lines.append(f"  {key}: {settings[key]}")

        self.detail_text.configure(state="normal")
        self.detail_text.delete("1.0", tk.END)
        self.detail_text.insert("1.0", "\n".join(lines))
        self.detail_text.configure(state="disabled")

    def _open_manifest(self) -> None:
        if self._selected_id and self._selected_id in self._records:
            open_path(self._records[self._selected_id][0])

    def _open_log(self) -> None:
        if self._selected_id and self._selected_id in self._records:
            log_file = self._records[self._selected_id][0].with_suffix(".log")
            if log_file.is_file():
                open_path(log_file)

    def _copy_json(self) -> None:
        if self._selected_id and self._selected_id in self._records:
            _, manifest = self._records[self._selected_id]
            copy_to_clipboard(self, json.dumps(manifest, indent=2, ensure_ascii=False, default=str))


__all__ = ["HistoryView"]
