"""Classification of project DWG files into views, sheets, and unmatched files.

The naming convention (Revit DWG export) is:
  - ``<Sheet>-View-<n>.dwg`` — a model-space view placed on a sheet.
  - ``<Sheet>.dwg``          — a sheet drawing.
  - files containing ``-rvt-`` are Revit link exports and are ignored.

This module is the single source of truth for that convention; the stages and
the script generator both consume it so the rules cannot drift apart.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

VIEW_MARKER = "-View-"
RVT_MARKER = "-rvt-"
_VIEW_MARKER_RE = re.compile(re.escape(VIEW_MARKER), re.IGNORECASE)


@dataclass(slots=True)
class ProjectFiles:
    """Result of classifying a project's DWG file names."""

    views: list[str] = field(default_factory=list)
    sheets: list[str] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    #: Views whose name does not begin with any known sheet name.
    orphan_views: list[str] = field(default_factory=list)

    @property
    def sheet_views_lookup(self) -> dict[str, list[str]]:
        lookup: dict[str, list[str]] = {}
        marker_lower = VIEW_MARKER.lower()
        for sheet in self.sheets:
            stem = Path(sheet).stem
            prefix = f"{stem.lower()}{marker_lower}"
            lookup[stem] = [
                view for view in self.views if view.lower().startswith(prefix)
            ]
        return lookup

    @property
    def structured_sheets(self) -> list[dict[str, object]]:
        structured: list[dict[str, object]] = []
        for sheet_stem, views in self.sheet_views_lookup.items():
            structured.append(
                {
                    "sheetName": sheet_stem,
                    "viewsOnSheet": [
                        {
                            "viewIndx": _VIEW_MARKER_RE.split(Path(view).stem)[-1],
                            "name": Path(view).stem,
                        }
                        for view in views
                    ],
                }
            )
        return structured

    def summary(self) -> str:
        parts = [f"{len(self.sheets)} sheet(s)", f"{len(self.views)} view(s)"]
        if self.ignored:
            parts.append(f"{len(self.ignored)} ignored")
        if self.orphan_views:
            parts.append(f"{len(self.orphan_views)} orphan view(s)")
        return ", ".join(parts)


def classify_dwg_files(dwg_files: Sequence[str]) -> ProjectFiles:
    """Split DWG file names into views, sheets, and ignored files."""

    result = ProjectFiles()
    rvt_lower = RVT_MARKER.lower()
    view_lower = VIEW_MARKER.lower()
    for name in dwg_files:
        lower = name.lower()
        if not lower.endswith(".dwg"):
            result.ignored.append(name)
            continue
        if rvt_lower in lower:
            result.ignored.append(name)
            continue
        if view_lower in lower:
            result.views.append(name)
        else:
            result.sheets.append(name)

    sheet_prefixes = [f"{Path(sheet).stem.lower()}{view_lower}" for sheet in result.sheets]
    for view in result.views:
        view_name_lower = view.lower()
        if not any(view_name_lower.startswith(prefix) for prefix in sheet_prefixes):
            result.orphan_views.append(view)
    return result


__all__ = ["ProjectFiles", "classify_dwg_files", "VIEW_MARKER", "RVT_MARKER"]
