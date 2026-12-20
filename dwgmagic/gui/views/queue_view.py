"""Queue tab — multi-project sequential batch processing."""
from __future__ import annotations

import tkinter as tk
from collections.abc import Callable, Sequence
from pathlib import Path
from tkinter import ttk

import customtkinter as ctk

from dwgmagic.gui import theme


class QueueView(ctk.CTkFrame):
    """Manages a list of project folders to process sequentially."""

    def __init__(
        self,
        master,
        *,
        on_add: Callable[[], None],
        on_run_queue: Callable[[], None],
        on_stop_queue: Callable[[], None],
        on_open_project: Callable[[Path], None],
        **kwargs,
    ) -> None:
        super().__init__(master, fg_color="transparent", **kwargs)
        self._on_open_project = on_open_project
        self._items: list[Path] = []
        self._statuses: dict[str, str] = {}

        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=1)

        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 6))

        self.add_button = ctk.CTkButton(
            bar,
            text="+ Add folder…",
            width=110,
            height=28,
            corner_radius=2,
            font=theme.font(11),
            fg_color="transparent",
            border_width=1,
            border_color=theme.pair("border"),
            text_color=theme.pair("text"),
            hover_color=theme.pair("surface.sunken"),
            command=on_add,
        )
        self.add_button.pack(side="left", padx=(0, 6))

        self.remove_button = ctk.CTkButton(
            bar,
            text="Remove",
            width=80,
            height=28,
            corner_radius=2,
            font=theme.font(11),
            fg_color="transparent",
            border_width=1,
            border_color=theme.pair("border"),
            text_color=theme.pair("text"),
            hover_color=theme.pair("surface.sunken"),
            command=self._remove_selected,
        )
        self.remove_button.pack(side="left", padx=(0, 6))

        self.clear_button = ctk.CTkButton(
            bar,
            text="Clear",
            width=70,
            height=28,
            corner_radius=2,
            font=theme.font(11),
            fg_color="transparent",
            border_width=1,
            border_color=theme.pair("border"),
            text_color=theme.pair("text"),
            hover_color=theme.pair("surface.sunken"),
            command=self.clear,
        )
        self.clear_button.pack(side="left", padx=(0, 12))

        self.summary_label = ctk.CTkLabel(
            bar,
            text="Drop multiple folders or click + Add folder… to build a batch queue",
            font=theme.font(11),
            text_color=theme.pair("text.muted"),
            anchor="w",
        )
        self.summary_label.pack(side="left", fill="x", expand=True)

        self.stop_button = ctk.CTkButton(
            bar,
            text="Stop queue",
            width=100,
            height=28,
            corner_radius=2,
            font=theme.font(11, weight="bold"),
            fg_color=theme.pair("danger"),
            hover_color=theme.pair("danger.hover"),
            text_color=("#FFFFFF", "#FFFFFF"),
            command=on_stop_queue,
        )
        self.run_button = ctk.CTkButton(
            bar,
            text="▶  Run Queue",
            width=120,
            height=28,
            corner_radius=2,
            font=theme.font(12, weight="bold"),
            fg_color=theme.pair("success"),
            hover_color=theme.pair("success.hover"),
            text_color=("#FFFFFF", "#FFFFFF"),
            command=on_run_queue,
        )
        self.run_button.pack(side="right")

        tree_frame = ctk.CTkFrame(
            self,
            fg_color=theme.pair("surface.raised"),
            border_width=1,
            border_color=theme.pair("border"),
            corner_radius=2,
        )
        tree_frame.grid(row=1, column=0, sticky="nsew")

        self.tree = ttk.Treeview(
            tree_frame,
            columns=("path", "status", "detail"),
            show="tree headings",
            selectmode="extended",
        )
        self.tree.heading("#0", text="Project")
        self.tree.heading("path", text="Folder")
        self.tree.heading("status", text="Status")
        self.tree.heading("detail", text="Summary")
        self.tree.column("#0", minwidth=140, width=180, stretch=False)
        self.tree.column("path", minwidth=240, width=360, stretch=True)
        self.tree.column("status", width=110, anchor="w", stretch=False)
        self.tree.column("detail", width=220, anchor="w", stretch=True)

        scroll = ctk.CTkScrollbar(tree_frame, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<Double-1>", self._on_double_click)

        self.apply_theme()

    def apply_theme(self) -> None:
        for status in theme.STATUS_KEYS:
            self.tree.tag_configure(f"status:{status}", foreground=theme.status_color(status))

    def add_projects(self, paths: Sequence[Path]) -> int:
        added = 0
        for raw in paths:
            path = Path(raw).resolve()
            if path in self._items:
                continue
            self._items.append(path)
            key = str(path)
            self._statuses[key] = "pending"
            self.tree.insert(
                "",
                tk.END,
                iid=key,
                text=path.name,
                values=(str(path), "· Pending", ""),
                tags=("status:pending",),
            )
            added += 1
        self._refresh_summary()
        return added

    def pending_projects(self) -> list[Path]:
        return [p for p in self._items if self._statuses.get(str(p)) == "pending"]

    def all_projects(self) -> list[Path]:
        return list(self._items)

    def reset_statuses(self) -> None:
        for path in self._items:
            self.set_status(path, "pending", "")

    def set_status(self, path: Path, status: str, detail: str = "") -> None:
        key = str(path.resolve())
        if not self.tree.exists(key):
            return
        status = status.lower()
        self._statuses[key] = status
        glyph = {
            "pending": "·",
            "running": "▶",
            "completed": "✓",
            "failed": "✗",
            "skipped": "–",
        }.get(status, "·")
        self.tree.item(
            key,
            values=(key, f"{glyph} {status.capitalize()}", detail),
            tags=(f"status:{status}",),
        )
        self._refresh_summary()

    def set_running(self, running: bool) -> None:
        state = "disabled" if running else "normal"
        self.add_button.configure(state=state)
        self.remove_button.configure(state=state)
        self.clear_button.configure(state=state)
        if running:
            self.run_button.pack_forget()
            self.stop_button.pack(side="right")
        else:
            self.stop_button.pack_forget()
            self.run_button.pack(side="right")

    def clear(self) -> None:
        for row in self.tree.get_children():
            self.tree.delete(row)
        self._items.clear()
        self._statuses.clear()
        self._refresh_summary()

    def _remove_selected(self) -> None:
        for iid in self.tree.selection():
            self.tree.delete(iid)
            self._statuses.pop(iid, None)
            self._items = [p for p in self._items if str(p) != iid]
        self._refresh_summary()

    def _on_double_click(self, _event=None) -> None:
        sel = self.tree.selection()
        if sel:
            self._on_open_project(Path(sel[0]))

    def _refresh_summary(self) -> None:
        total = len(self._items)
        if not total:
            self.summary_label.configure(
                text="Drop multiple folders or click + Add folder… to build a batch queue"
            )
            return
        done = sum(1 for s in self._statuses.values() if s == "completed")
        failed = sum(1 for s in self._statuses.values() if s == "failed")
        parts = [f"{total} project(s)"]
        if done:
            parts.append(f"{done} completed")
        if failed:
            parts.append(f"{failed} failed")
        self.summary_label.configure(text=" · ".join(parts))


__all__ = ["QueueView"]
