"""TECTONICA brand colour tokens, typography, and asset helpers for the GUI.

Tokens derive directly from the TECTONICA brand system (``tectonica-brand-design``):
Ink ``#171717``, White ``#FFFFFF``, Stone ``#57534E``, Line ``#D8D5D1``,
Bar ``#404040``, table hairline ``#B0ABA2``, and dark-ground Stone ``#B9B4AC``.

Everything resolves against the *current* appearance mode, so callers ask
for a semantic role (``status.failed``, ``surface.raised``) rather than a
hardcoded hex value, and re-resolve when the mode changes.
"""
from __future__ import annotations

from pathlib import Path

import customtkinter as ctk

# ---------------------------------------------------------------------------
# Brand primitives (from tectonica-brand-design/tools/brand_tokens.py)
# ---------------------------------------------------------------------------
INK = "#171717"
WHITE = "#FFFFFF"
STONE = "#57534E"
LINE = "#D8D5D1"
BAR = "#404040"
HAIRLINE = "#B0ABA2"
DARK_STONE = "#B9B4AC"

FONT_FAMILY = "Arial"
MONO_FAMILY = "Consolas"

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
THEME_PATH = ASSETS_DIR / "tectonica.json"

#: role -> (light, dark)
_TOKENS: dict[str, tuple[str, str]] = {
    # Surfaces — architectural paper in Light, exact Ink (#171717) in Dark.
    "surface": ("#F7F6F4", INK),
    "surface.raised": (WHITE, "#20201F"),
    "surface.sunken": ("#EFECE8", "#121211"),
    "border": (LINE, "#333230"),
    "border.strong": (INK, DARK_STONE),
    "hairline": (HAIRLINE, "#3D3B38"),
    # Text
    "text": (INK, WHITE),
    "text.muted": (STONE, DARK_STONE),
    "text.inverted": (WHITE, INK),
    # Status — purposeful, restrained semantic tones with crisp contrast.
    "status.pending": (STONE, "#8A857E"),
    "status.queued": (STONE, "#8A857E"),
    "status.running": ("#A66A00", "#E0A53D"),
    "status.completed": ("#1E6B45", "#4CC38A"),
    "status.failed": ("#B3261E", "#F2827A"),
    "status.skipped": ("#8A857E", "#6B6762"),
    # Primary monochrome brand chrome (Ink on White / White on Ink).
    "accent": (INK, WHITE),
    "accent.hover": (BAR, LINE),
    "accent.text": (WHITE, INK),
    # Frugal semantic accents (used only for go / stop / caution / special actions).
    "info": ("#2B5B84", "#5B9BD5"),
    "info.hover": ("#1F4566", "#4682B4"),
    "success": ("#1E6B45", "#2D8A5E"),
    "success.hover": ("#165234", "#236F4B"),
    "warning": ("#A66A00", "#C48A18"),
    "warning.hover": ("#805100", "#9E6E10"),
    "danger": ("#B3261E", "#C4453D"),
    "danger.hover": ("#8C1D17", "#9E352E"),
    # Treeview
    "tree.background": (WHITE, "#20201F"),
    "tree.foreground": (INK, WHITE),
    "tree.heading": ("#EFECE8", "#282725"),
    "tree.selected": (INK, "#404040"),
    "tree.selected_text": (WHITE, WHITE),
}

#: Status keys the work view and stage rows use, in lifecycle order.
STATUS_KEYS = ("pending", "queued", "running", "completed", "failed", "skipped")


def apply_ctk_theme() -> None:
    """Register the bundled TECTONICA CustomTkinter theme."""

    if THEME_PATH.is_file():
        ctk.set_default_color_theme(str(THEME_PATH))


def is_dark() -> bool:
    return ctk.get_appearance_mode() == "Dark"


def color(role: str) -> str:
    """Resolve a role to a concrete colour for the current appearance mode."""

    try:
        light, dark = _TOKENS[role]
    except KeyError:  # pragma: no cover - programming error, but never crash the UI
        return "#ff00ff"
    return dark if is_dark() else light


def pair(role: str) -> tuple[str, str]:
    """The raw ``(light, dark)`` tuple, for widgets that accept one directly."""

    return _TOKENS.get(role, ("#ff00ff", "#ff00ff"))


def status_color(status: str) -> str:
    return color(f"status.{status.lower()}")


def status_pair(status: str) -> tuple[str, str]:
    return pair(f"status.{status.lower()}")


def asset_path(filename: str) -> Path:
    """Return the path to a bundled GUI brand asset."""

    return ASSETS_DIR / filename


def font(size: int = 12, *, weight: str = "normal", mono: bool = False) -> ctk.CTkFont:
    """Create a CTkFont using the TECTONICA typeface family (Arial / Consolas)."""

    return ctk.CTkFont(
        family=MONO_FAMILY if mono else FONT_FAMILY,
        size=size,
        weight=weight,
    )


__all__ = [
    "ASSETS_DIR",
    "BAR",
    "DARK_STONE",
    "FONT_FAMILY",
    "HAIRLINE",
    "INK",
    "LINE",
    "MONO_FAMILY",
    "STATUS_KEYS",
    "STONE",
    "THEME_PATH",
    "WHITE",
    "apply_ctk_theme",
    "asset_path",
    "color",
    "font",
    "is_dark",
    "pair",
    "status_color",
    "status_pair",
]
