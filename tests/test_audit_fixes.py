"""Regression tests for audit fixes (A1-A15, B1-B8)."""
from __future__ import annotations

import subprocess
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from jinja2 import DictLoader, Environment

from dwgmagic.classify import classify_dwg_files
from dwgmagic.core.context import ProjectConfig, ProjectContext, StageResult
from dwgmagic.core.stages import AutoCadStage
from dwgmagic.errors import ArchiveError, AutoCadNotFoundError, ScriptGenerationError
from dwgmagic.gui import theme
from dwgmagic.gui.state import GuiState
from dwgmagic.integrations.autocad import (
    AutoCadRunner,
    _scan_for_failure,
    discover_autocad,
)
from dwgmagic.logger import LoggerFactory
from dwgmagic.manifest import build_manifest, write_manifest
from dwgmagic.miscutil import ARCHIVE_NAME, Preprocessor
from dwgmagic.script_generator import ScriptGenerator, script_path_text
from dwgmagic.settings import Settings


def test_a1_autocad_stage_fails_fast_with_zero_sheets(tmp_path: Path):
    settings = Settings(project_root=tmp_path)
    config = ProjectConfig(settings=settings, stages=("autocad",))
    context = ProjectContext(config=config, environment=Environment(loader=DictLoader({})))
    context.set("dwg_files", ["A101-View-1.dwg", "Link-rvt-Model.dwg"])

    class _NeverRunCoordinator:
        def execute(self, *args, **kwargs):
            raise AssertionError("Coordinator must not run when there are 0 sheets")

    stage = AutoCadStage(_NeverRunCoordinator(), LoggerFactory(settings))
    result = stage.run(context)

    assert result.succeeded is False
    assert "No sheet DWG files found" in (result.details or "")


def test_a2_script_path_text_preserves_native_and_falls_back_to_short(monkeypatch, tmp_path: Path):
    unc = Path(r"\\server\share\Project")
    assert script_path_text(unc, "cp1251", posix=False) == r"\\server\share\Project"

    greek = Path(r"C:\Projects\Ελληνικά")
    monkeypatch.setattr("dwgmagic.script_generator._short_path", lambda p: r"C:\Projects\ELLINI~1")
    assert script_path_text(greek, "cp1251", posix=False) == r"C:\Projects\ELLINI~1"
    assert script_path_text(greek, "cp1251", posix=True) == "C:/Projects/ELLINI~1"


def test_a3_discover_autocad_explicit_invalid_does_not_fallback(tmp_path: Path):
    fallback = tmp_path / "accoreconsole.exe"
    fallback.write_text("fake", encoding="utf-8")
    missing = tmp_path / "missing_accoreconsole.exe"

    with pytest.raises(AutoCadNotFoundError) as exc_info:
        discover_autocad(explicit=missing, candidates=(fallback,))
    assert str(missing) in str(exc_info.value)


def test_a4_classify_dwg_files_case_insensitive():
    files = [
        "A101.dwg",
        "a101-view-1.DWG",
        "A101-VIEW-2.dwg",
        "Model-RVT-Link.dwg",
        "Orphan-view-9.dwg",
    ]
    classified = classify_dwg_files(files)

    assert classified.sheets == ["A101.dwg"]
    assert classified.views == ["a101-view-1.DWG", "A101-VIEW-2.dwg", "Orphan-view-9.dwg"]
    assert classified.ignored == ["Model-RVT-Link.dwg"]
    assert classified.orphan_views == ["Orphan-view-9.dwg"]
    assert classified.sheet_views_lookup == {"A101": ["a101-view-1.DWG", "A101-VIEW-2.dwg"]}
    assert classified.structured_sheets == [
        {
            "sheetName": "A101",
            "viewsOnSheet": [
                {"viewIndx": "1", "name": "a101-view-1"},
                {"viewIndx": "2", "name": "A101-VIEW-2"},
            ],
        }
    ]


def test_a5_restore_from_archive_keeps_originals_when_deliverable_locked(
    monkeypatch, tmp_path: Path
):
    archive = tmp_path / ARCHIVE_NAME
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("Sheet1.dwg", b"dwg")

    originals = tmp_path / "originals"
    originals.mkdir()
    (originals / "Sheet1.dwg").write_bytes(b"orig")

    deliverable = tmp_path / f"{tmp_path.name}_MXR.dwg"
    deliverable.write_bytes(b"locked")

    real_unlink = Path.unlink

    def _fail_on_deliverable(self: Path, *args, **kwargs):
        if self == deliverable:
            raise PermissionError("file in use")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _fail_on_deliverable)

    logger = SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None)
    with pytest.raises(ArchiveError, match=deliverable.name):
        Preprocessor()._restore_from_archive(tmp_path, Path("logs"), logger)

    # originals/ must still be intact because the locked deliverable aborted first
    assert (originals / "Sheet1.dwg").exists()


def test_a6_fix_spot_elevations_missing_lisp_and_failure_markers(tmp_path: Path):
    settings = Settings(
        project_root=tmp_path,
        tectonica_path=tmp_path,
        fix_spot_elevations=True,
    )
    config = ProjectConfig(settings=settings, stages=("generate_scripts",))
    env = Environment(loader=DictLoader({"project_script_template.tmpl": ""}))
    context = ProjectContext(config=config, environment=env)
    context.set("dwg_files", ["Sheet1.dwg"])

    logger = SimpleNamespace(info=lambda *a, **k: None)
    with pytest.raises(ScriptGenerationError, match="FixSpotElevations.lsp"):
        ScriptGenerator(env).generate_all(context, logger)

    assert _scan_for_failure("; error: LOAD failed: \"FixSpotElevations.lsp\"") is not None
    assert _scan_for_failure('Unknown command "MCPFIXSPOT".  Press F1 for help.') is not None


def test_a10_theme_status_pair():
    for status in theme.STATUS_KEYS:
        light, dark = theme.status_pair(status)
        assert light.startswith("#")
        assert dark.startswith("#")


def test_b1_gui_state_persists_all_options(monkeypatch, tmp_path: Path):
    state_file = tmp_path / "gui.json"
    monkeypatch.setattr("dwgmagic.gui.state._state_path", lambda: state_file)

    state = GuiState(
        max_workers=3,
        fix_spot_elevations=True,
        xref_xplode_toggle=False,
        continue_on_error=True,
        job_timeout=900.0,
        autocad_executable=r"C:\AutoCAD\accoreconsole.exe",
    )
    state.save()

    loaded = GuiState.load()
    assert loaded.max_workers == 3
    assert loaded.fix_spot_elevations is True
    assert loaded.xref_xplode_toggle is False
    assert loaded.continue_on_error is True
    assert loaded.job_timeout == 900.0
    assert loaded.autocad_executable == r"C:\AutoCAD\accoreconsole.exe"


def test_b4_runner_unc_cwd_and_bom_stripping(monkeypatch, tmp_path: Path):
    captured = {}

    class _FakeStream:
        def __init__(self, lines):
            self._iter = iter(lines)

        def readline(self):
            return next(self._iter, "")

        def close(self):
            pass

    class _FakePopen:
        def __init__(self, cmd, **kwargs):
            captured["cwd"] = kwargs.get("cwd")
            self.stdout = _FakeStream(["\ufeffFirst line\n", "Second line\n"])
            self.stderr = _FakeStream([])
            self.returncode = 0
            self.pid = 12345

        def poll(self):
            return 0

        def wait(self):
            return 0

    fake_exe = tmp_path / "accoreconsole.exe"
    fake_exe.write_text("", encoding="utf-8")
    script = tmp_path / "test.scr"
    script.write_text("", encoding="utf-8")

    settings = Settings(
        project_root=Path(r"\\fileserver\projects\Demo"),
        autocad_executable=fake_exe,
    )
    runner = AutoCadRunner(settings)
    monkeypatch.setattr(subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(runner, "_dump_job_output", lambda res, log: None)

    logger = SimpleNamespace(
        info=lambda *a, **k: None,
        debug=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
    )
    result = runner.run_script(script_path=script, logger=logger)

    assert captured["cwd"] == tempfile.gettempdir()
    assert result.stdout == "First line\nSecond line"
    assert not result.stdout.startswith("\ufeff")


def test_b5_write_manifest_reuses_prebuilt_manifest(monkeypatch, tmp_path: Path):
    settings = Settings(project_root=tmp_path)
    config = ProjectConfig(settings=settings, stages=("preprocess",))
    context = ProjectContext(config=config, environment=Environment(loader=DictLoader({})))
    results = [StageResult("preprocess", True)]

    prebuilt = build_manifest(context, results)
    monkeypatch.setattr(
        "dwgmagic.manifest.build_manifest",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("build_manifest called twice")),
    )

    path = write_manifest(context, results, run_id="20261217_200000", manifest=prebuilt)
    assert path is not None and path.exists()


def test_b9_cli_flags_override_settings(tmp_path: Path):
    from dwgmagic.cli import _make_settings_loader, parse_args

    args = parse_args(
        [
            str(tmp_path),
            "--cli",
            "--fix-spot-elevations",
            "--no-xref-explode",
            "--continue-on-error",
            "--max-workers",
            "2",
            "--job-timeout",
            "600",
        ]
    )
    settings = _make_settings_loader(args)(tmp_path)
    assert settings.fix_spot_elevations is True
    assert settings.xref_xplode_toggle is False
    assert settings.continue_on_error is True
    assert settings.max_workers == 2
    assert settings.job_timeout == 600.0


def test_a16_a17_lisp_and_mmm_template_guards():
    repo_root = Path(__file__).resolve().parent.parent
    lisp = (repo_root / "FixSpotElevations.lsp").read_text(encoding="utf-8")
    assert "(vl-load-com)" in lisp
    assert "(= code 3)" in lisp

    mmm = (repo_root / "dwgmagic" / "templates" / "mmm_script_template.tmpl").read_text(
        encoding="utf-8"
    )
    assert "filedia 0" in mmm

