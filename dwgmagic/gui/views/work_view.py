"""Zone C — the single work hierarchy.

Replaces the old stage table plus task tree. Those competed: two hierarchies
for one run, and the task tree was rooted at *Merge* with sheets nested under
it, which reads as "merge contains the sheets" — the inverse of the real
dependency. Batch structure, which actually governs execution order, was
invisible entirely.

Here stages are the spine, the AutoCAD stage owns its batches, and each batch
owns its jobs.
"""
from __future__ import annotations

import tkinter as tk
from collections.abc import Callable, Sequence
from pathlib import Path
from tkinter import ttk

import customtkinter as ctk

from dwgmagic.gui import theme
from dwgmagic.gui.widgets import Chip, copy_to_clipboard, open_path

_MAX_OUTPUT_LINES = 2000

_GLYPHS = {
    "pending": "·",
    "queued": "•",
    "running": "▶",
    "completed": "✓",
    "failed": "✗",
    "skipped": "–",
}

_BATCH_TITLES = {"views": "Views", "sheets": "Sheets", "merge": "Merge"}


class WorkView(ctk.CTkFrame):
    def __init__(
        self,
        master,
        *,
        job_log_resolver: Callable[[str], Path | None],
        **kwargs,
    ) -> None:
        super().__init__(master, fg_color="transparent", **kwargs)
        self._job_log_resolver = job_log_resolver

        self._output: dict[str, list[str]] = {}
        self._info: dict[str, dict] = {}
        self._selected: str | None = None
        self._filter = "all"
        self._hidden: dict[str, str] = {}
        self._node_order: dict[str, tuple[str, int]] = {}
        self._autocad_node: str | None = None
        self._batch_counts: dict[str, list[int]] = {}

        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=1)

        # --- filter chips ------------------------------------------------
        chips = ctk.CTkFrame(self, fg_color="transparent")
        chips.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        self._filter_chips: dict[str, Chip] = {}
        for key, label in (("all", "All"), ("running", "Running"), ("failed", "Failed")):
            chip = Chip(chips, label, command=lambda k=key: self.set_filter(k))
            chip.pack(side="left", padx=(0, 6))
            self._filter_chips[key] = chip
        self._refresh_chips()

        # --- tree ----------------------------------------------------------
        paned = tk.PanedWindow(
            self, orient=tk.HORIZONTAL, sashwidth=5, borderwidth=0,
            bg=theme.color("surface"),
        )
        paned.grid(row=1, column=0, columnspan=2, sticky="nsew")
        self._paned = paned

        tree_frame = ctk.CTkFrame(
            paned,
            fg_color=theme.pair("surface.raised"),
            border_width=1,
            border_color=theme.pair("border"),
            corner_radius=2,
        )
        paned.add(tree_frame, minsize=360, width=540)
        # PanedWindow ignores the requested width until it is mapped.
        self.after(120, lambda: self._place_sash(540))

        self.style = ttk.Style()
        try:
            self.style.theme_use("default")
        except tk.TclError:  # pragma: no cover
            pass

        self.tree = ttk.Treeview(
            tree_frame, columns=("status", "info", "time"), show="tree headings", selectmode="browse"
        )
        self.tree.heading("#0", text="Stage / job")
        self.tree.heading("status", text="Status")
        self.tree.heading("info", text="Detail")
        self.tree.heading("time", text="Time")
        self.tree.column("#0", minwidth=180, width=240, stretch=True)
        self.tree.column("status", width=96, anchor="w", stretch=False)
        self.tree.column("info", width=110, anchor="w", stretch=False)
        self.tree.column("time", width=62, anchor="e", stretch=False)

        scroll = ctk.CTkScrollbar(tree_frame, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        # --- detail --------------------------------------------------------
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
            head, text="—", font=theme.font(13, weight="bold"), anchor="w"
        )
        self.detail_title.pack(side="left")
        self.detail_status = ctk.CTkLabel(
            head, text="", font=theme.font(11), text_color=theme.pair("text.muted")
        )
        self.detail_status.pack(side="left", padx=(10, 0))

        self.detail_actions = ctk.CTkFrame(detail, fg_color="transparent")
        self.detail_actions.pack(fill="x", padx=12)
        self.open_log_button = ctk.CTkButton(
            self.detail_actions, text="Open job log", width=110, height=26,
            corner_radius=2,
            font=theme.font(11, weight="bold"),
            fg_color=theme.pair("accent"),
            hover_color=theme.pair("accent.hover"),
            text_color=theme.pair("accent.text"),
            command=self._open_job_log,
        )
        self.copy_button = ctk.CTkButton(
            self.detail_actions, text="Copy output", width=110, height=26,
            corner_radius=2,
            font=theme.font(11),
            fg_color="transparent", border_width=1,
            border_color=theme.pair("border"), text_color=theme.pair("text"),
            hover_color=theme.pair("surface.sunken"),
            command=self._copy_output,
        )

        self.output = ctk.CTkTextbox(detail, wrap="none", font=(theme.MONO_FAMILY, 11))
        self.output.pack(fill="both", expand=True, padx=12, pady=(6, 12))
        self.output.configure(state="disabled")

        self.apply_theme()

    def _place_sash(self, x: int) -> None:
        try:
            if self._paned.winfo_width() > x + 200:
                self._paned.sash_place(0, x, 0)
        except tk.TclError:  # pragma: no cover - not yet mapped
            pass

    # -- theming ----------------------------------------------------------
    def apply_theme(self) -> None:
        self.style.configure(
            "Treeview",
            background=theme.color("tree.background"),
            foreground=theme.color("tree.foreground"),
            fieldbackground=theme.color("tree.background"),
            borderwidth=0,
            rowheight=26,
            font=(theme.FONT_FAMILY, 10),
        )
        self.style.map(
            "Treeview",
            background=[("selected", theme.color("tree.selected"))],
            foreground=[("selected", theme.color("tree.selected_text"))],
        )
        self.style.configure(
            "Treeview.Heading",
            background=theme.color("tree.heading"),
            foreground=theme.color("tree.foreground"),
            relief="flat",
            font=(theme.FONT_FAMILY, 10, "bold"),
            padding=(8, 5),
        )
        for status in theme.STATUS_KEYS:
            self.tree.tag_configure(f"status:{status}", foreground=theme.status_color(status))
        try:
            self._paned.configure(bg=theme.color("surface"))
        except tk.TclError:  # pragma: no cover
            pass

    # -- structure --------------------------------------------------------
    def reset(self, stage_names: Sequence[str]) -> None:
        for row in self.tree.get_children():
            self.tree.delete(row)
        self._output.clear()
        self._info.clear()
        self._hidden.clear()
        self._node_order.clear()
        self._batch_counts.clear()
        self._autocad_node = None
        self._selected = None
        self._show_output(None)

        for name in stage_names:
            node = f"stage:{name}"
            self.tree.insert(
                "", tk.END, iid=node, text=self._humanise(name),
                values=("· Pending", "", ""), tags=("status:pending",),
            )
            self._info[node] = {"title": self._humanise(name), "status": "pending", "kind": "stage"}
            if name == "autocad":
                self._autocad_node = node

    def set_plan(self, batches: Sequence[dict]) -> None:
        """Create batch and job nodes from the up-front plan."""

        parent = self._autocad_node
        if parent is None:
            return
        for batch in batches:
            label = str(batch.get("label") or "")
            jobs = list(batch.get("jobs") or [])
            if not jobs:
                continue
            node = f"batch:{label}"
            title = _BATCH_TITLES.get(label, label.title())
            if not self.tree.exists(node):
                self.tree.insert(
                    parent, tk.END, iid=node, text=title,
                    values=("· Pending", f"0/{len(jobs)}", ""), tags=("status:pending",),
                )
            self._info[node] = {
                "title": title, "status": "pending", "kind": "batch", "label": label
            }
            self._batch_counts[label] = [0, len(jobs), 0]
            for job_name in jobs:
                self._ensure_job(job_name, node)
        self.tree.item(parent, open=True)

    def _ensure_job(self, job_name: str, parent: str | None = None) -> str:
        node = f"job:{job_name}"
        if self.tree.exists(node):
            return node
        if parent is None:
            parent = self._batch_for(job_name) or self._autocad_node or ""
        title = job_name.split(":", 1)[-1]
        order_index = sum(1 for p, _ in self._node_order.values() if p == parent)
        self._node_order[node] = (parent, order_index)
        self.tree.insert(
            parent, tk.END, iid=node, text=title,
            values=("· Pending", "", ""), tags=("status:pending",),
        )
        self._info[node] = {
            "title": title, "status": "pending", "kind": "job", "job": job_name
        }
        self._output.setdefault(node, [])
        return node

    def _batch_for(self, job_name: str) -> str | None:
        prefix = job_name.split(":", 1)[0]
        label = {"view": "views", "sheet": "sheets", "merge": "merge"}.get(prefix)
        node = f"batch:{label}" if label else None
        return node if node and self.tree.exists(node) else None

    # -- status -----------------------------------------------------------
    def set_stage_status(
        self, name: str, status: str, *, duration: float | None = None, detail: str = ""
    ) -> None:
        node = f"stage:{name}"
        if not self.tree.exists(node):
            return
        self._apply_status(node, status, duration=duration, detail=detail)
        if status == "running":
            self.tree.see(node)

    def set_job_status(
        self,
        job_name: str,
        status: str,
        *,
        code: int | None = None,
        duration: float | None = None,
    ) -> None:
        node = self._ensure_job(job_name)
        detail = "" if code is None else f"exit {code}"
        self._apply_status(node, status, duration=duration, detail=detail)
        if status in {"completed", "failed"}:
            self._bump_batch(job_name, failed=(status == "failed"))
        if status == "running":
            self.tree.see(node)
        if node == self._selected:
            self._refresh_detail_header(node)

    def _bump_batch(self, job_name: str, *, failed: bool = False) -> None:
        label = {"view": "views", "sheet": "sheets", "merge": "merge"}.get(
            job_name.split(":", 1)[0]
        )
        counts = self._batch_counts.get(label or "")
        if not counts:
            return
        counts[0] += 1
        if failed:
            counts[2] += 1
        node = f"batch:{label}"
        if not self.tree.exists(node):
            return
        done, total, failed_count = counts
        if done >= total:
            status = "failed" if failed_count > 0 else "completed"
        else:
            status = "running"
        detail = f"{done}/{total} ({failed_count} failed)" if failed_count > 0 else f"{done}/{total}"
        values = list(self.tree.item(node, "values"))
        values[1] = detail
        self.tree.item(node, values=values)
        self._apply_status(node, status, detail=detail)

    def _apply_status(
        self, node: str, status: str, *, duration: float | None = None, detail: str = ""
    ) -> None:
        status = status.lower()
        info = self._info.setdefault(node, {"title": node, "kind": "node"})
        info["status"] = status
        if duration is not None:
            info["duration"] = duration
        if detail:
            info["detail"] = detail
        values = list(self.tree.item(node, "values")) or ["", "", ""]
        values[0] = f"{_GLYPHS.get(status, '·')} {status.capitalize()}"
        if detail:
            values[1] = detail
        values[2] = self._format_duration(info.get("duration"))
        self.tree.item(node, values=values, tags=(f"status:{status}",))
        self._apply_filter_to(node)

    def mark_remaining_skipped(self) -> None:
        """A halted or cancelled pipeline leaves unexecuted nodes stuck otherwise."""

        unfinished = {"pending", "queued", "running"}
        for node, info in list(self._info.items()):
            if info.get("status") not in unfinished:
                continue
            if info.get("kind") == "batch":
                counts = self._batch_counts.get(str(info.get("label") or ""))
                if counts and counts[2] > 0:
                    self._apply_status(node, "failed")
                    continue
            self._apply_status(node, "skipped")

    @staticmethod
    def _format_duration(seconds: float | None) -> str:
        if not seconds:
            return ""
        if seconds >= 60:
            return f"{int(seconds // 60)}m {int(seconds % 60)}s"
        return f"{seconds:.1f}s"

    @staticmethod
    def _humanise(name: str) -> str:
        return name.replace("_", " ").title()

    # -- output -----------------------------------------------------------
    def append_output(self, job_name: str, line: str) -> None:
        node = self._ensure_job(job_name)
        lines = self._output.setdefault(node, [])
        lines.append(line)
        if len(lines) > _MAX_OUTPUT_LINES:
            del lines[: len(lines) - _MAX_OUTPUT_LINES]
        if node == self._selected:
            self.output.configure(state="normal")
            self.output.insert(tk.END, line + "\n")
            # The buffer above was capped but the widget was not: the output
            # of a selected job accumulated in Tk for as long as it ran.
            self._trim_output_widget()
            self.output.see(tk.END)
            self.output.configure(state="disabled")

    def _trim_output_widget(self) -> None:
        try:
            excess = int(self.output.index("end-1c").split(".")[0]) - 1 - _MAX_OUTPUT_LINES
            if excess > 0:
                self.output.delete("1.0", f"{excess + 1}.0")
        except (tk.TclError, ValueError):  # pragma: no cover
            pass

    # -- filtering --------------------------------------------------------
    def set_filter(self, key: str) -> None:
        self._filter = key
        self._refresh_chips()
        for node in list(self._info):
            self._apply_filter_to(node)

    def _refresh_chips(self) -> None:
        for key, chip in self._filter_chips.items():
            chip.restyle(active=key == self._filter)

    def _matches_filter(self, node: str) -> bool:
        if self._filter == "all":
            return True
        info = self._info.get(node, {})
        if info.get("kind") != "job":
            return True
        return info.get("status") == self._filter

    def _apply_filter_to(self, node: str) -> None:
        if not self.tree.exists(node) and node not in self._hidden:
            return
        visible = self._matches_filter(node)
        if visible and node in self._hidden:
            parent = self._hidden.pop(node)
            index = self._reattach_index(parent, node)
            try:
                self.tree.reattach(node, parent, index)
            except tk.TclError:  # pragma: no cover
                pass
        elif not visible and node not in self._hidden:
            try:
                parent = self.tree.parent(node)
                self._hidden[node] = parent
                self.tree.detach(node)
            except tk.TclError:  # pragma: no cover
                self._hidden.pop(node, None)

    def _reattach_index(self, parent: str, node: str) -> int | str:
        order = self._node_order.get(node)
        if order is None:
            return tk.END
        _, target_pos = order
        pos = 0
        for sibling in self.tree.get_children(parent):
            sib_order = self._node_order.get(sibling)
            if sib_order is not None and sib_order[1] < target_pos:
                pos += 1
            elif sib_order is not None and sib_order[1] > target_pos:
                break
        return pos

    def focus_job(self, job_name: str) -> bool:
        """Ensure ``job_name`` is visible (clearing filters if needed) and select it."""

        node = f"job:{job_name}"
        if node in self._hidden:
            self.set_filter("all")
        if not self.tree.exists(node):
            return False
        try:
            parent = self.tree.parent(node)
            while parent:
                self.tree.item(parent, open=True)
                parent = self.tree.parent(parent)
            self.tree.selection_set(node)
            self.tree.see(node)
            self._selected = node
            self._show_output(node)
            return True
        except tk.TclError:  # pragma: no cover
            return False

    # -- selection --------------------------------------------------------
    def _on_select(self, _event=None) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        self._selected = selection[0]
        self._show_output(self._selected)

    def _refresh_detail_header(self, node: str) -> None:
        info = self._info.get(node, {})
        self.detail_title.configure(text=info.get("title", "—"))
        status = str(info.get("status", "")).capitalize()
        duration = self._format_duration(info.get("duration"))
        detail = info.get("detail", "")
        parts = [part for part in (status, detail, duration) if part]
        self.detail_status.configure(
            text="  ·  ".join(parts),
            text_color=theme.status_pair(info.get("status", "pending")),
        )
        failed = info.get("status") == "failed"
        is_job = info.get("kind") == "job"
        self.open_log_button.pack_forget()
        self.copy_button.pack_forget()
        if is_job:
            job_name = info.get("job")
            has_log = bool(job_name) and self._job_log_resolver(job_name) is not None
            if failed or has_log:
                self.open_log_button.pack(side="left", padx=(0, 6), pady=(0, 4))
            if self._output.get(node):
                self.copy_button.pack(side="left", pady=(0, 4))

    def _show_output(self, node: str | None) -> None:
        self.output.configure(state="normal")
        self.output.delete("1.0", tk.END)
        if node is not None:
            self._refresh_detail_header(node)
            for line in self._output.get(node, []):
                self.output.insert(tk.END, line + "\n")
            self.output.see(tk.END)
        else:
            self.detail_title.configure(text="—")
            self.detail_status.configure(text="")
            self.open_log_button.pack_forget()
            self.copy_button.pack_forget()
        self.output.configure(state="disabled")

    def _open_job_log(self) -> None:
        info = self._info.get(self._selected or "", {})
        job = info.get("job")
        if not job:
            return
        path = self._job_log_resolver(job)
        if path is not None and path.exists():
            open_path(path)

    def _copy_output(self) -> None:
        lines = self._output.get(self._selected or "", [])
        if lines:
            copy_to_clipboard(self, "\n".join(lines))


__all__ = ["WorkView"]
