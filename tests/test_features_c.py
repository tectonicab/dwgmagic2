"""Tests for C1-C7 features (v1.6.0)."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from dwgmagic.cli import build_environment, parse_args, run, run_check, run_dry_run
from dwgmagic.core.context import ProjectConfig, ProjectContext
from dwgmagic.core.stages import (
    AutoCadStage,
    ManualMergeStage,
    RetryPrepareStage,
    can_manual_merge,
)
from dwgmagic.gui.state import GuiState
from dwgmagic.integrations.autocad import AutoCadResult
from dwgmagic.logger import LoggerFactory
from dwgmagic.manifest import (
    expected_deliverables,
    failed_job_names,
    list_run_manifests,
    load_latest_manifest,
)
from dwgmagic.script_generator import ScriptGenerator, mtext_escape
from dwgmagic.settings import Settings, load_settings


def test_c3_project_dwgmagic_toml_auto_discovery(tmp_path: Path):
    (tmp_path / "dwgmagic.toml").write_text(
        'fix_spot_elevations = true\nxref_xplode_toggle = false\ninsunits = 4\n',
        encoding="utf-8",
    )
    settings = load_settings(tmp_path, env={})
    assert settings.fix_spot_elevations is True
    assert settings.xref_xplode_toggle is False
    assert settings.insunits == 4

    # Explicit config_file overrides auto-discovery
    explicit = tmp_path / "custom.toml"
    explicit.write_text("fix_spot_elevations = false\ninsunits = 6\n", encoding="utf-8")
    settings2 = load_settings(tmp_path, config_file=explicit, env={})
    assert settings2.fix_spot_elevations is False
    assert settings2.insunits == 6


def test_c6_configurable_dwg_format_and_spot_marker(tmp_path: Path):
    lsp = tmp_path / "FixSpotElevations.lsp"
    lsp.write_text("; dummy", encoding="utf-8")
    settings = load_settings(
        tmp_path,
        env={
            "DWGMAGIC_TECTONICA_PATH": str(tmp_path),
            "DWGMAGIC_FIX_SPOT_ELEVATIONS": "true",
            "DWGMAGIC_INSUNITS": "4",
            "DWGMAGIC_MXR_DWG_VERSION": "2018",
            "DWGMAGIC_MM_DWG_VERSION": "2013",
            "DWGMAGIC_SPOT_ELEVATION_MARKER": "FFL:",
        },
    )
    assert settings.insunits == 4
    assert settings.mxr_dwg_version == "2018"
    assert settings.mm_dwg_version == "2013"
    assert settings.spot_elevation_marker == "FFL:"
    assert mtext_escape("г.р.н.") == r"\\U+0433.\\U+0440.\\U+043D."

    env = build_environment(settings)
    context = ProjectContext(
        config=ProjectConfig(settings=settings, stages=("generate_scripts",)),
        environment=env,
    )
    context.set("dwg_files", ["A101.dwg"])
    logger = SimpleNamespace(info=lambda *a, **k: None)
    artifacts = ScriptGenerator(env).generate_all(context, logger)

    proj_scr = artifacts["project_script"].read_text(encoding=settings.script_encoding)
    assert "INSUNITS 4" in proj_scr
    assert "saveas\n2018\n" in proj_scr
    assert "saveas\n2013\n" in proj_scr

    mmm_scr = artifacts["merge_script"].read_text(encoding=settings.script_encoding)
    assert "saveas\n2013\n" in mmm_scr

    sheet_scr = artifacts["sheet:A101"].read_text(encoding=settings.script_encoding)
    assert '(setq *dwgmagic-spot-marker* "FFL:")' in sheet_scr
    assert "MCPFIXSPOT" in sheet_scr


def test_c6_gui_state_persists_dwg_format_options(monkeypatch, tmp_path: Path):
    state_file = tmp_path / "gui.json"
    monkeypatch.setattr("dwgmagic.gui.state._state_path", lambda: state_file)
    GuiState(
        insunits=6,
        mxr_dwg_version="2018",
        mm_dwg_version="2013",
        spot_elevation_marker="EL.",
    ).save()
    loaded = GuiState.load()
    assert loaded.insunits == 6
    assert loaded.mxr_dwg_version == "2018"
    assert loaded.mm_dwg_version == "2013"
    assert loaded.spot_elevation_marker == "EL."


def test_c4_dry_run_and_check_json(monkeypatch, tmp_path: Path, capsys):
    (tmp_path / "A101.dwg").write_bytes(b"dwg")
    (tmp_path / "A101-View-1.dwg").write_bytes(b"dwg")
    (tmp_path / "Orphan-View-1.dwg").write_bytes(b"dwg")

    args = parse_args([str(tmp_path), "--dry-run", "--json"])
    code = run_dry_run(args, tmp_path)
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["valid"] is True
    assert payload["sheets"] == ["A101.dwg"]
    assert payload["orphan_views"] == ["Orphan-View-1.dwg"]
    assert not (tmp_path / "derevitized").exists()

    # --check with missing AutoCAD returns 1 and valid JSON
    missing_exe = tmp_path / "no_accoreconsole.exe"
    check_args = parse_args(["--check", "--json", "--autocad-path", str(missing_exe)])
    check_code = run_check(check_args, tmp_path)
    assert check_code == 1
    check_payload = json.loads(capsys.readouterr().out)
    assert check_payload["ok"] is False
    assert check_payload["checks"]["autocad"]["ok"] is False


def test_c5_list_and_load_run_manifests(tmp_path: Path):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "run_20260101_100000.json").write_text(
        json.dumps({"succeeded": True, "jobs": []}), encoding="utf-8"
    )
    (logs / "run_20260102_100000.json").write_text(
        json.dumps(
            {
                "succeeded": False,
                "jobs": [
                    {"name": "sheet:A101", "succeeded": True},
                    {"name": "sheet:A102", "succeeded": False},
                ],
            }
        ),
        encoding="utf-8",
    )
    (logs / "run_20260103_corrupt.json").write_text("{bad json", encoding="utf-8")

    entries = list_run_manifests(tmp_path)
    assert len(entries) == 2
    assert entries[0][0].name == "run_20260102_100000.json"

    latest = load_latest_manifest(tmp_path)
    assert latest is not None
    assert failed_job_names(latest[1]) == ["sheet:A102"]


def test_c1_retry_prepare_and_filtered_autocad_stage(tmp_path: Path):
    originals = tmp_path / "originals"
    derevitized = tmp_path / "derevitized"
    originals.mkdir()
    derevitized.mkdir()
    (originals / "A101.dwg").write_bytes(b"orig-a101")
    (originals / "A102.dwg").write_bytes(b"orig-a102")
    (derevitized / "A101.dwg").write_bytes(b"processed-a101")
    (derevitized / "A101_xrefed.dwg").write_bytes(b"passing-xrefed")
    (derevitized / "A102.dwg").write_bytes(b"dirty-a102")

    settings = Settings(project_root=tmp_path)
    env = build_environment(settings)
    context = ProjectContext(
        config=ProjectConfig(settings=settings, stages=("retry_prepare", "autocad")),
        environment=env,
    )
    factory = LoggerFactory(settings)

    prep = RetryPrepareStage(("sheet:A102",), factory, manifest_dwg_files=("A101.dwg", "A102.dwg"))
    prep_res = prep.run(context)
    assert prep_res.succeeded is True
    # Only A102 was refreshed; A101 and A101_xrefed.dwg stayed intact
    assert (derevitized / "A102.dwg").read_bytes() == b"orig-a102"
    assert (derevitized / "A101.dwg").read_bytes() == b"processed-a101"
    assert (derevitized / "A101_xrefed.dwg").exists()

    executed: list[str] = []

    class _FakeCoordinator:
        def execute(self, jobs, logger, *, listener=None, cancel_event=None):
            results = []
            for job in jobs:
                executed.append(job.name)
                for out in job.expected_outputs:
                    out.write_bytes(b"ok")
                results.append(AutoCadResult(job.name, 0, "", "", ()))
            return results

    stage = AutoCadStage(_FakeCoordinator(), factory, only_jobs=("sheet:A102",))
    res = stage.run(context)
    factory.close()

    assert res.succeeded is True
    assert executed == ["sheet:A102", "merge"]


def test_c2_manual_merge_stage(tmp_path: Path):
    mxr = tmp_path / f"{tmp_path.name}_MXR.dwg"
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    mmm_scr = scripts / "MMM.scr"

    assert can_manual_merge(tmp_path) is False
    mxr.write_bytes(b"mxr")
    mmm_scr.write_text("qsave\n", encoding="utf-8")
    assert can_manual_merge(tmp_path) is True

    settings = Settings(project_root=tmp_path)
    context = ProjectContext(
        config=ProjectConfig(settings=settings, stages=("manual_merge",)),
        environment=build_environment(settings),
    )
    assert expected_deliverables(context) == [tmp_path / f"{tmp_path.name}_MMM.dwg"]

    class _FakeCoordinator:
        def execute(self, jobs, logger, *, listener=None, cancel_event=None):
            assert len(jobs) == 1
            assert jobs[0].name == "manual_merge"
            assert jobs[0].input_path == mxr
            for out in jobs[0].expected_outputs:
                out.write_bytes(b"mmm")
            return [AutoCadResult("manual_merge", 0, "", "", ())]

    factory = LoggerFactory(settings)
    res = ManualMergeStage(_FakeCoordinator(), factory).run(context)
    factory.close()
    assert res.succeeded is True
    assert (tmp_path / f"{tmp_path.name}_MMM.dwg").is_file()


def test_c7_batch_file_and_multi_project_cli(monkeypatch, tmp_path: Path):
    p1 = tmp_path / "Arch"
    p2 = tmp_path / "Struct"
    p1.mkdir()
    p2.mkdir()
    batch_file = tmp_path / "projects.txt"
    batch_file.write_text(f"# disciplines\n{p1}\n\n{p2}\n", encoding="utf-8")

    seen: list[Path] = []
    monkeypatch.setattr("dwgmagic.cli.run_console", lambda args, root: seen.append(root) or 0)

    rc = run(["--cli", "--batch-file", str(batch_file)])
    assert rc == 0
    assert seen == [p1.resolve(), p2.resolve()]
