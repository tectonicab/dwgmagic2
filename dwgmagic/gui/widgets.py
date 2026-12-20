"""Small shared widgets and helpers used across the GUI views."""
from __future__ import annotations

import os
import subprocess
import tkinter as tk
from collections.abc import Callable
from pathlib import Path

import customtkinter as ctk

from dwgmagic.gui import theme


def elide_path(path: Path | str, limit: int = 64) -> str:
    """Shorten a path in the middle, keeping the drive and the leaf readable."""

    text = str(path)
    if len(text) <= limit:
        return text
    parts = Path(text).parts
    if len(parts) <= 2:
        return text[: limit - 1] + "…"
    head, tail = parts[0], parts[-1]
    middle = "…"
    candidate = os.path.join(head, middle, tail)
    # Grow back towards the front while it still fits.
    for index in range(len(parts) - 2, 0, -1):
        longer = os.path.join(head, middle, *parts[index:])
        if len(longer) > limit:
            break
        candidate = longer
    return candidate


def open_path(path: Path) -> None:
    """Open a file or folder with the shell's default handler."""

    try:
        os.startfile(str(path))  # noqa: S606 - Windows shell open, user-initiated
    except (OSError, AttributeError):
        pass


def reveal_path(path: Path) -> None:
    """Show a file in Explorer with it selected, or open the folder itself."""

    try:
        if path.is_dir():
            open_path(path)
            return
        subprocess.Popen(  # noqa: S603 - fixed argv
            ["explorer", "/select,", str(path)],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, ValueError):
        open_path(path.parent)


def copy_to_clipboard(widget: tk.Misc, text: str) -> None:
    try:
        widget.clipboard_clear()
        widget.clipboard_append(text)
    except tk.TclError:  # pragma: no cover - clipboard can be locked
        pass


class Divider(ctk.CTkFrame):
    """Crisp 1px architectural hairline rule."""

    def __init__(
        self,
        master,
        *,
        orientation: str = "horizontal",
        role: str = "border",
        thickness: int = 1,
        **kwargs,
    ) -> None:
        if orientation == "vertical":
            kwargs.setdefault("width", thickness)
        else:
            kwargs.setdefault("height", thickness)
        super().__init__(
            master,
            corner_radius=0,
            fg_color=theme.pair(role),
            **kwargs,
        )


class BrandMark(tk.Label):
    """Displays an official TECTONICA rasterised vector lockup.

    Automatically swaps between black (Light mode) and white (Dark mode)
    PNGs when :meth:`apply_theme` is called, using native ``tk.PhotoImage``
    so no Pillow dependency is required at runtime.
    """

    def __init__(
        self,
        master,
        *,
        light_asset: str,
        dark_asset: str,
        bg_role: str = "surface.raised",
        fallback_text: str = "TECTONICA",
        **kwargs,
    ) -> None:
        self._bg_role = bg_role
        self._light_img = self._load_image(light_asset)
        self._dark_img = self._load_image(dark_asset)
        self._fallback_text = fallback_text
        super().__init__(
            master,
            borderwidth=0,
            highlightthickness=0,
            padx=0,
            pady=0,
            **kwargs,
        )
        self.apply_theme()

    @staticmethod
    def _load_image(filename: str) -> tk.PhotoImage | None:
        path = theme.asset_path(filename)
        if not path.is_file():
            return None
        try:
            return tk.PhotoImage(file=str(path))
        except tk.TclError:  # pragma: no cover
            return None

    def apply_theme(self) -> None:
        bg = theme.color(self._bg_role)
        img = self._dark_img if theme.is_dark() else self._light_img
        if img is not None:
            self.configure(image=img, text="", background=bg)
            self._current_img = img  # prevent garbage collection
        else:
            self.configure(
                image="",
                text=self._fallback_text,
                foreground=theme.color("text"),
                background=bg,
                font=(theme.FONT_FAMILY, 11, "bold"),
            )


class Tooltip:
    """Minimal hover tooltip; Tk has none built in."""

    def __init__(self, widget: tk.Misc, text: str = "") -> None:
        self.widget = widget
        self.text = text
        self._window: tk.Toplevel | None = None
        widget.bind("<Enter>", self._show, add="+")
        widget.bind("<Leave>", self._hide, add="+")

    def set_text(self, text: str) -> None:
        self.text = text

    def _show(self, _event=None) -> None:
        if self._window is not None or not self.text:
            return
        try:
            x = self.widget.winfo_rootx() + 12
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
            window = tk.Toplevel(self.widget)
            window.wm_overrideredirect(True)
            window.wm_geometry(f"+{x}+{y}")
            label = tk.Label(
                window,
                text=self.text,
                justify="left",
                background=theme.color("surface.raised"),
                foreground=theme.color("text"),
                relief="solid",
                borderwidth=1,
                font=(theme.FONT_FAMILY, 9),
                padx=8,
                pady=4,
            )
            label.pack()
            self._window = window
        except tk.TclError:  # pragma: no cover
            self._window = None

    def _hide(self, _event=None) -> None:
        if self._window is not None:
            try:
                self._window.destroy()
            except tk.TclError:  # pragma: no cover
                pass
            self._window = None


class Chip(ctk.CTkButton):
    """A compact, low-emphasis architectural tag used for counts and filters."""

    def __init__(
        self,
        master,
        text: str,
        *,
        command: Callable[[], None] | None = None,
        role: str = "text.muted",
        **kwargs,
    ) -> None:
        super().__init__(
            master,
            text=text,
            command=command,
            height=24,
            # CTkButton defaults to 140px; a chip must hug its label.
            width=max(52, 8 * len(text) + 20),
            corner_radius=2,
            border_width=1,
            fg_color="transparent",
            border_color=theme.pair("border"),
            text_color=theme.pair(role),
            hover_color=theme.pair("surface.sunken"),
            font=theme.font(11),
            **kwargs,
        )
        self._role = role

    def restyle(self, *, role: str | None = None, active: bool = False) -> None:
        if role is not None:
            self._role = role
        self.configure(
            border_color=theme.pair("accent") if active else theme.pair("border"),
            text_color=theme.pair("accent.text") if active else theme.pair(self._role),
            fg_color=theme.pair("accent") if active else "transparent",
            hover_color=theme.pair("accent.hover") if active else theme.pair("surface.sunken"),
        )


__all__ = [
    "BrandMark",
    "Chip",
    "Divider",
    "Tooltip",
    "copy_to_clipboard",
    "elide_path",
    "open_path",
    "reveal_path",
]
