"""Persisted GUI state (window geometry, appearance, recent projects)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

_MAX_RECENT = 8


def _state_path() -> Path:
    base = os.environ.get("APPDATA")
    root = Path(base) if base else Path.home() / ".config"
    return root / "dwgmagic2" / "gui.json"


@dataclass
class GuiState:
    geometry: str = "1400x900"
    appearance: str = "System"
    recent_projects: list[str] = field(default_factory=list)
    #: None means "use the configured default"; an explicit value overrides it.
    max_workers: int | None = None
    fix_spot_elevations: bool | None = None
    xref_xplode_toggle: bool | None = None
    continue_on_error: bool | None = None
    job_timeout: float | None = None
    autocad_executable: str | None = None
    insunits: int | None = None
    mxr_dwg_version: str | None = None
    mm_dwg_version: str | None = None
    spot_elevation_marker: str | None = None

    def remember_project(self, project: Path) -> None:
        entry = str(project)
        if entry in self.recent_projects:
            self.recent_projects.remove(entry)
        self.recent_projects.insert(0, entry)
        del self.recent_projects[_MAX_RECENT:]

    @classmethod
    def load(cls) -> GuiState:
        path = _state_path()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        state = cls()
        if isinstance(data.get("geometry"), str):
            state.geometry = data["geometry"]
        if data.get("appearance") in {"System", "Light", "Dark"}:
            state.appearance = data["appearance"]
        recents = data.get("recent_projects")
        if isinstance(recents, list):
            state.recent_projects = [str(item) for item in recents][:_MAX_RECENT]
        workers = data.get("max_workers")
        if isinstance(workers, int) and not isinstance(workers, bool) and workers >= 1:
            state.max_workers = workers
        for bool_field in ("fix_spot_elevations", "xref_xplode_toggle", "continue_on_error"):
            val = data.get(bool_field)
            if isinstance(val, bool):
                setattr(state, bool_field, val)
        timeout = data.get("job_timeout")
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0:
            state.job_timeout = float(timeout)
        autocad_exe = data.get("autocad_executable")
        if isinstance(autocad_exe, str) and autocad_exe.strip():
            state.autocad_executable = autocad_exe.strip()
        insunits = data.get("insunits")
        if isinstance(insunits, int) and not isinstance(insunits, bool) and insunits >= 0:
            state.insunits = insunits
        for str_field in ("mxr_dwg_version", "mm_dwg_version", "spot_elevation_marker"):
            val = data.get(str_field)
            if isinstance(val, str) and val.strip():
                setattr(state, str_field, val.strip() if str_field != "spot_elevation_marker" else val)
        return state

    def save(self) -> None:
        path = _state_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        "geometry": self.geometry,
                        "appearance": self.appearance,
                        "recent_projects": self.recent_projects,
                        "max_workers": self.max_workers,
                        "fix_spot_elevations": self.fix_spot_elevations,
                        "xref_xplode_toggle": self.xref_xplode_toggle,
                        "continue_on_error": self.continue_on_error,
                        "job_timeout": self.job_timeout,
                        "autocad_executable": self.autocad_executable,
                        "insunits": self.insunits,
                        "mxr_dwg_version": self.mxr_dwg_version,
                        "mm_dwg_version": self.mm_dwg_version,
                        "spot_elevation_marker": self.spot_elevation_marker,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        except OSError:
            pass  # UI state is best-effort; never break the app over it


__all__ = ["GuiState"]
