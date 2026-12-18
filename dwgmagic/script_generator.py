"""Script generation utilities backed by injected Jinja environment."""
from __future__ import annotations

import hashlib
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from jinja2 import Environment, TemplateNotFound

from dwgmagic.classify import classify_dwg_files
from dwgmagic.core.context import ProjectContext
from dwgmagic.errors import ScriptGenerationError


def execution_scripts_dir(project_root: Path) -> Path:
    """Local directory the .scr files are actually run from.

    AutoCAD refuses to load a script file from a network location — the job
    reports ``File load canceled`` and exits 0 having done nothing. The
    drawings themselves are fine on a share; only the script must be local.
    Verified: a script in an *untrusted* local temp dir runs, the same script
    on a UNC path does not.

    Scripts are always staged locally, not just for remote projects, so mapped
    network drives (which resolve to UNC too) take the same path.
    """

    digest = hashlib.sha1(str(project_root).encode("utf-8")).hexdigest()[:10]
    return Path(tempfile.gettempdir()) / "dwgmagic2" / f"{project_root.name}_{digest}"


def _short_path(path: Path) -> str | None:
    """Windows 8.3 short form of an existing path, or None when unavailable."""

    try:
        import ctypes

        get_short = ctypes.windll.kernel32.GetShortPathNameW  # type: ignore[attr-defined]
    except (ImportError, AttributeError):
        return None
    size = get_short(str(path), None, 0)
    if not size:
        return None
    buffer = ctypes.create_unicode_buffer(size)
    if not get_short(str(path), buffer, size):
        return None
    return buffer.value


def script_path_text(path: Path, encoding: str, *, posix: bool = True) -> str:
    """``path`` as it must be written into a script in ``encoding``.

    AutoCAD scripts are written in a legacy codepage (cp1251 by default). The
    app lives under the Windows user profile, so a user name with characters
    outside that codepage (Greek, Chinese, ...) could not be expressed; the
    trusted-folder check wrote ``?`` in their place and the NETLOAD failed
    with no clue why. The 8.3 short path is pure ASCII and names the same
    folder. When neither form is representable, the original is returned and
    writing the script raises a clear encoding error.
    """

    text = path.as_posix() if posix else str(path)
    try:
        text.encode(encoding)
        return text
    except UnicodeEncodeError:
        pass
    short = _short_path(path)
    if short:
        short_text = short.replace("\\", "/") if posix else short
        try:
            short_text.encode(encoding)
            return short_text
        except UnicodeEncodeError:
            pass
    return text


def mtext_escape(text: str) -> str:
    """Encode ``text`` as an AutoLISP string literal matching AutoCAD MTEXT content.

    AutoCAD stores non-ASCII characters inside MTEXT DXF group 1/3 strings as
    ``\\U+XXXX``; inside an AutoLISP string literal the backslash must be doubled
    (``\\\\U+XXXX``).
    """

    parts: list[str] = []
    for ch in text:
        code = ord(ch)
        if code > 127:
            parts.append(f"\\\\U+{code:04X}")
        elif ch == "\\":
            parts.append("\\\\")
        elif ch == '"':
            parts.append('\\"')
        else:
            parts.append(ch)
    return "".join(parts)


@dataclass(slots=True)
class ScriptGenerator:
    environment: Environment

    def generate_all(self, context: ProjectContext, logger) -> dict[str, Path]:
        project_root = context.project_root
        scripts_dir = project_root / "scripts"
        scripts_dir.mkdir(exist_ok=True)

        classified = classify_dwg_files(context.get("dwg_files", []))
        view_files = classified.views
        sheet_files = classified.sheets
        sheet_views_lookup = classified.sheet_views_lookup
        structured_sheets = classified.structured_sheets

        context.set("structured_sheets", structured_sheets)
        context.set("sheet_views_lookup", sheet_views_lookup)

        if context.settings.fix_spot_elevations and sheet_files:
            lisp_path = context.settings.tectonica_path / "FixSpotElevations.lsp"
            if not lisp_path.is_file():
                raise ScriptGenerationError(
                    f"FixSpotElevations.lsp not found at {lisp_path}",
                    hint=(
                        "Ensure FixSpotElevations.lsp is placed alongside tectonica.dll, "
                        "or disable fix_spot_elevations."
                    ),
                )

        artifacts: dict[str, Path] = {}
        artifacts["project_script"] = self._render(
            "templates/project_script_template.tmpl",
            scripts_dir / "DWGMAGIC.scr",
            context,
            logger,
            sheetNamesList=sheet_files,
            sheets=structured_sheets,
        )
        artifacts["merge_script"] = self._render(
            "templates/mmm_script_template.tmpl",
            scripts_dir / "MMM.scr",
            context,
            logger,
            sheets=structured_sheets,
        )
        artifacts["merge_bat"] = self._render(
            "templates/manual_merge_bat_template.tmpl",
            project_root / "MANUALMERGE.bat",
            context,
            logger,
            acc=self._autocad_path(context),
        )

        for view in view_files:
            name = Path(view).stem
            artifacts[f"view:{name}"] = self._render(
                "templates/view_script_template.tmpl",
                scripts_dir / f"{name.upper()}.scr",
                context,
                logger,
                viewName=name,
            )

        for sheet in sheet_files:
            name = Path(sheet).stem
            views_on_sheet = sheet_views_lookup.get(name, [])
            artifacts[f"sheet:{name}"] = self._render(
                "templates/sheet_script_template.tmpl",
                scripts_dir / f"{name.upper()}_SHEET.scr",
                context,
                logger,
                sheetName=name,
                viewsOnSheet=views_on_sheet,
                fixSpotElevations=context.settings.fix_spot_elevations,
            )

        return artifacts

    @staticmethod
    def _stage_locally(destination: Path, context: ProjectContext) -> None:
        """Mirror a generated .scr into the local execution directory.

        The copy in the project stays for inspection and for MANUALMERGE.bat;
        the local copy is what accoreconsole is pointed at.
        """

        if destination.suffix.lower() != ".scr":
            return
        staged = execution_scripts_dir(context.project_root) / destination.name
        try:
            staged.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(destination, staged)
        except OSError as exc:  # pragma: no cover - disk/AV specific
            raise ScriptGenerationError(
                f"Could not stage {destination.name} for execution: {exc}",
                hint=(
                    "AutoCAD cannot run scripts from a network location, so they "
                    "are copied to the local temp folder first."
                ),
            ) from exc

    @staticmethod
    def _autocad_path(context: ProjectContext) -> str:
        """Best-effort accoreconsole path for the manual merge batch file."""

        from dwgmagic.integrations.autocad import discover_autocad

        try:
            return str(
                discover_autocad(
                    context.settings.autocad_executable,
                    context.settings.autocad_candidates,
                )
            )
        except Exception:
            # Fall back to relying on PATH so the generated bat stays usable.
            return "accoreconsole.exe"

    def _render(self, template_name: str, destination: Path, context: ProjectContext, logger, **kwargs) -> Path:
        try:
            template = self.environment.get_template(template_name)
        except TemplateNotFound:
            try:
                template = self.environment.get_template(Path(template_name).name)
            except TemplateNotFound as exc:
                raise ScriptGenerationError(
                    f"Template {template_name} not found in any search path",
                    hint="Check --template-root / template_roots configuration.",
                ) from exc
        rendered = template.render(
            tectonica_path=script_path_text(
                context.settings.tectonica_path, context.settings.script_encoding
            ),
            project_name=context.project_root.name,
            # Scripts address their outputs absolutely. Windows cannot give a
            # process a UNC working directory, so a relative path in a script
            # silently resolves outside a project that lives on a network share.
            project_path=script_path_text(
                context.project_root, context.settings.script_encoding, posix=False
            ),
            xrefXplodeToggle=context.settings.xref_xplode_toggle,
            insunits=context.settings.insunits,
            mxr_dwg_version=context.settings.mxr_dwg_version,
            mm_dwg_version=context.settings.mm_dwg_version,
            spot_elevation_marker_mtext=mtext_escape(context.settings.spot_elevation_marker),
            **kwargs,
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        encoding = context.settings.script_encoding
        try:
            destination.write_text(rendered, encoding=encoding)
            self._stage_locally(destination, context)
        except UnicodeEncodeError as exc:
            raise ScriptGenerationError(
                f"Cannot write {destination.name}: content is not representable "
                f"in the configured script encoding {encoding!r} ({exc})",
                hint=(
                    "Rename the project/DWG files to characters supported by the "
                    "encoding, or set script_encoding in the configuration."
                ),
            ) from exc
        logger.info("Generated %s", destination)
        return destination


__all__ = ["ScriptGenerator", "execution_scripts_dir", "mtext_escape", "script_path_text"]
