"""Zone G — what the window shows before a project is open.

Architectural landing screen featuring the official stacked TECTONICA lockup,
a hairline-bordered drop target, primary Open CTA, and recent projects list.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

import customtkinter as ctk

from dwgmagic.gui import theme
from dwgmagic.gui.widgets import BrandMark, Divider, elide_path


class EmptyState(ctk.CTkFrame):
    def __init__(
        self,
        master,
        *,
        on_open: Callable[[], None],
        on_recent: Callable[[str], None],
        dnd_available: bool = True,
        **kwargs,
    ) -> None:
        super().__init__(master, fg_color="transparent", **kwargs)
        self._on_recent = on_recent
        self.grid_rowconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)
        self.grid_columnconfigure(0, weight=1)

        hero = ctk.CTkFrame(
            self,
            fg_color=theme.pair("surface.raised"),
            border_width=1,
            border_color=theme.pair("border"),
            corner_radius=2,
        )
        hero.grid(row=1, column=0, padx=72, pady=24, sticky="ew")
        hero.grid_columnconfigure(0, weight=1)

        # Official stacked lockup with >= cap-height clearspace around it.
        self.brand_mark = BrandMark(
            hero,
            light_asset="lockup-stacked-black.png",
            dark_asset="lockup-stacked-white.png",
            bg_role="surface.raised",
            fallback_text="studio TECTONICA",
        )
        self.brand_mark.grid(row=0, column=0, pady=(36, 18))

        Divider(hero, role="border").grid(row=1, column=0, sticky="ew", padx=56, pady=(0, 20))

        ctk.CTkLabel(
            hero,
            text=(
                "Drop a project folder here"
                if dnd_available
                else "Open a project folder to begin"
            ),
            font=theme.font(16, weight="bold"),
        ).grid(row=2, column=0)

        ctk.CTkLabel(
            hero,
            text="Revit-exported DWGs, an originals/ folder, or an original.zip archive",
            font=theme.font(11),
            text_color=theme.pair("text.muted"),
        ).grid(row=3, column=0, pady=(6, 18))

        ctk.CTkButton(
            hero,
            text="Open Project…",
            width=168,
            height=36,
            corner_radius=2,
            font=theme.font(12, weight="bold"),
            fg_color=theme.pair("accent"),
            hover_color=theme.pair("accent.hover"),
            text_color=theme.pair("accent.text"),
            command=on_open,
        ).grid(row=4, column=0, pady=(0, 24))

        self.recent_frame = ctk.CTkFrame(hero, fg_color="transparent")
        self.recent_frame.grid(row=5, column=0, sticky="ew", padx=56, pady=(0, 28))

    def apply_theme(self) -> None:
        self.brand_mark.apply_theme()

    def set_recent(self, recent: Sequence[str]) -> None:
        for child in self.recent_frame.winfo_children():
            child.destroy()
        if not recent:
            return
        Divider(self.recent_frame, role="border").pack(fill="x", pady=(0, 14))
        ctk.CTkLabel(
            self.recent_frame,
            text="RECENT PROJECTS",
            font=theme.font(10, weight="bold"),
            text_color=theme.pair("text.muted"),
        ).pack(pady=(0, 6))
        for entry in list(recent)[:5]:
            ctk.CTkButton(
                self.recent_frame,
                text=elide_path(Path(entry).name + "   —   " + elide_path(entry, 48), 72),
                command=lambda p=entry: self._on_recent(p),
                height=26,
                corner_radius=2,
                fg_color="transparent",
                text_color=theme.pair("text"),
                hover_color=theme.pair("surface.sunken"),
                font=theme.font(11),
            ).pack(fill="x", padx=12, pady=1)


__all__ = ["EmptyState"]
