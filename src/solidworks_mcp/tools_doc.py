"""Session, document, file and engineering-data tools."""

from __future__ import annotations

import contextlib
import itertools
import math
import os
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Annotated, Any, Literal

import pywintypes
from pydantic import Field

from . import __version__, heal, pmi, relink
from . import geometry as g
from .com import SW, const_name, const_names, doc_kind, memory_left, mm, rad, to_deg, to_mm
from .errors import SwError
from .mesh import read_mesh
from .registry import DESTRUCTIVE, READ_ONLY, WRITES, _explain, app, plain_path, tool

NATIVE = {".sldprt": 1, ".sldasm": 2, ".slddrw": 3}

# Neutral formats SaveAs3 can write, with the document kinds they apply to.
EXPORTS = {
    ".step": ("part", "assembly"), ".stp": ("part", "assembly"),
    ".igs": ("part", "assembly"), ".iges": ("part", "assembly"),
    ".x_t": ("part", "assembly"), ".x_b": ("part", "assembly"),
    ".sat": ("part", "assembly"), ".stl": ("part", "assembly"), ".3mf": ("part", "assembly"),
    ".wrl": ("part", "assembly"), ".eprt": ("part",), ".easm": ("assembly",), ".edrw": ("drawing",),
    ".pdf": ("part", "assembly", "drawing"), ".dxf": ("drawing", "part"), ".dwg": ("drawing", "part"),
    ".png": ("part", "assembly", "drawing"), ".jpg": ("part", "assembly", "drawing"), ".tif": ("part", "assembly", "drawing"),
}

UNIT_SYSTEMS = {"mmgs": "swUnitSystem_MMGS", "cgs": "swUnitSystem_CGS", "mks": "swUnitSystem_MKS", "ips": "swUnitSystem_IPS"}
STANDARDS = {"ansi": "swDetailingStandardANSI", "asme": "swDetailingStandardANSI", "iso": "swDetailingStandardISO",
             "din": "swDetailingStandardDIN", "bsi": "swDetailingStandardBS", "jis": "swDetailingStandardJIS", "gb": "swDetailingStandardGB",
             "gost": "swDetailingStandardGOST"}
TEMPLATE_PREFS = {"part": "swDefaultTemplatePart", "assembly": "swDefaultTemplateAssembly", "drawing": "swDefaultTemplateDrawing"}
TEMPLATE_SUFFIX = {"part": ".prtdot", "assembly": ".asmdot", "drawing": ".drwdot"}


def doc_summary(doc) -> dict:
    out = {"title": doc.GetTitle(), "kind": doc_kind(doc), "path": doc.GetPathName() or None, "unsaved_changes": bool(doc.GetSaveFlag())}
    return out


def all_docs() -> list:
    out = []
    d = SW.app.GetFirstDocument()
    while d is not None:
        d = SW.cast(d, "IModelDoc2")
        if d.Visible:
            out.append(d)
        d = d.GetNext()
    return out


def same_file(a: str | Path, b: str | Path) -> bool:
    """Whether two paths lead to one file, also when one of them goes through a mapped drive or a junction."""
    a, b = Path(a), Path(b)
    return a.name.lower() == b.name.lower() and (str(a).lower() == str(b).lower() or a.resolve() == b.resolve())


def known_as(path: Path) -> Path:
    """The path to ask SolidWorks for a file by. A document that was opened through a mapped drive or a junction it finds by
    that path only, and it does not open the file a second time by its real one."""
    docs = SW.cast_all(SW.app.GetDocuments() or [], "IModelDoc2")
    return next((Path(p) for d in docs if (p := d.GetPathName()) and same_file(p, path)), path)


def find_doc(name: str):
    """Find an open document by title, path, file name, or (when unambiguous) file name without its extension. A name
    given with its folder or its extension means that file: another one that only shares the rest of it is not taken."""
    docs = all_docs()
    text = name.strip().strip('"').strip()
    key = text.lower()
    given = Path(text)
    in_folder = given.parent != Path(".")
    kind = NATIVE.get(given.suffix.lower())
    if in_folder:
        a = app()
        paths = {os.path.normcase(known_as(Path(os.path.abspath(root / given)))) for root in (a.settings.workspace, a.settings.workspace.resolve())}
    else:
        paths = set()
    for test in (
        lambda d: key in (d.GetTitle().lower(), (d.GetPathName() or "").lower()) or os.path.normcase(d.GetPathName() or "") in paths,
        lambda d: bool(d.GetPathName()) and Path(d.GetPathName()).name.lower() == key,
        # not saved yet: a new document, or an import that is known by the file it came from (its title has an extension)
        lambda d: not d.GetPathName() and not in_folder and d.GetTitle().lower() in [given.stem.lower() + s for s in ("", ".sldprt", ".sldasm")]
        and (d.GetType() == kind or given.suffix.lower() in IMPORTS),
    ):
        hits = [d for d in docs if test(d)]
        if len({(d.GetPathName() or d.GetTitle()).lower() for d in hits}) > 1:
            raise SwError(f"'{name}' matches several open files ({', '.join(d.GetPathName() or d.GetTitle() for d in hits)}); "
                          "give the full path.")
        if hits:
            return hits[0]
    if not in_folder and not kind:
        hits = [d for d in docs if Path(d.GetPathName() or d.GetTitle()).stem.lower() == key]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise SwError(f"'{name}' matches several documents ({[Path(d.GetPathName() or d.GetTitle()).name for d in hits]}); use the file name with its extension.")
    for d in SW.cast_all(SW.app.GetDocuments() or [], "IModelDoc2"):
        path = d.GetPathName() or ""
        if path and not d.Visible and (key in (path.lower(), Path(path).name.lower()) or os.path.normcase(path) in paths):
            raise SwError(f"{path} has no window of its own: it is only loaded for a drawing or assembly that is open. "
                          "open_document shows it.")
    raise SwError(f"No open document named '{name}'. Open documents: {[d.GetTitle() for d in docs]}")


def unit_system(doc) -> str:
    C = SW.C
    v = SW.cast(doc.Extension, "IModelDocExtension").GetUserPreferenceInteger(C.swUnitSystem, 0)
    return {getattr(C, n): k for k, n in UNIT_SYSTEMS.items()}.get(v, "custom")


def marking(doc, configuration: str | None = None) -> str:
    """Export-control marking of a document ('' when absent): that of a configuration (default the active one of a part
    or assembly) where it has its own, otherwise the file's."""
    if configuration is None and doc_kind(doc) != "drawing":
        configuration = doc.ConfigurationManager.ActiveConfiguration.Name
    return next((m for m in _marking_levels(doc, configuration) if m), "")


def _marking_levels(doc, configuration: str | None) -> list[str]:
    """The marking of a configuration and of the file."""
    return [_marking_in(doc.Extension.CustomPropertyManager(c)) for c in ([configuration] if configuration else []) + [""]]


def _marking_in(properties: Any) -> str:
    if properties is None:
        return ""
    # cached: SolidWorks would otherwise go through the configurations to work the value out, and may leave another one active
    r = SW.cast(properties, "ICustomPropertyManager").Get6(app().settings.marking_property, True)
    return (r[2] or r[1] or "").strip()


def load_failure(path: Path) -> str:
    """Why SolidWorks would not load a file: most often another open document has the same file name."""
    for d in SW.app.GetDocuments() or []:
        other = SW.cast(d, "IModelDoc2").GetPathName()
        if other and Path(other).name.lower() == path.name.lower() and Path(other).resolve() != path.resolve():
            return (f"Could not load {path}: a different file with the same name is already open ({other}). SolidWorks "
                    "keeps one document per file name; close it with close_document or rename one of the files.")
    return f"Could not load {path}."


def _drawing_views(doc) -> list:
    """Every view of a model on a drawing, on all sheets."""
    # the first of each sheet is the sheet itself
    return [v for sheet_views in SW.drawing(doc).GetViews() or [] for v in SW.cast_all(list(sheet_views)[1:], "IView")]


def _drawing_models(doc) -> list:
    """The models shown in a drawing's views, once each."""
    seen, out = set(), []
    for v in _drawing_views(doc):
        m = v.ReferencedDocument
        if m is not None:
            m = SW.cast(m, "IModelDoc2")
            key = m.GetPathName() or m.GetTitle()
            if key not in seen:
                seen.add(key)
                out.append(m)
    return out


def _view_markings(doc) -> tuple[dict[str, str], list, list[str]]:
    """The marking of each model a drawing shows ('' when unmarked), the assemblies among them, and the models that are
    not loaded and could not be looked at."""
    shown: dict[str, str] = {}
    assemblies: list = []
    unread: list[str] = []
    for v in _drawing_views(doc):
        m, cfg = v.ReferencedDocument, v.ReferencedConfiguration or ""
        if m is None:
            if name := v.GetReferencedModelName():
                unread.append(Path(name).name)
            continue
        m = SW.cast(m, "IModelDoc2")
        label = _label(m.GetPathName() or m.GetTitle(), m, cfg)
        if label not in shown:
            shown[label] = marking(m, cfg)
            if doc_kind(m) == "assembly":
                assemblies.append(m)
    return shown, assemblies, list(dict.fromkeys(unread))


def missing_files(doc) -> dict[str, list[str]]:
    """The files a document needs that are not there, with the components or views that show them. SolidWorks opens the
    document all the same and treats a component without its file as suppressed, so an export goes out without it."""
    out: dict[str, list[str]] = {}
    assemblies = [doc] if doc_kind(doc) == "assembly" else []
    if doc_kind(doc) == "drawing":
        for v in _drawing_views(doc):
            path = v.GetReferencedModelName() if v.ReferencedDocument is None else None
            if path and not Path(path).exists():
                out.setdefault(path, []).append(v.Name)
        assemblies = [m for m in _drawing_models(doc) if doc_kind(m) == "assembly"]
    for asm in assemblies:
        there: set[str] = set()
        for c in SW.cast_all(SW.assembly(asm).GetComponents(False) or [], "IComponent2"):
            path = c.GetPathName()
            if not path or path in there or c.IsVirtual:
                continue
            if path in out or not Path(path).exists():
                out.setdefault(path, []).append(c.Name2)
            else:
                there.add(path)
    return out


def _missing_note(missing: dict[str, list[str]]) -> str:
    return "; ".join(f"{path} ({', '.join(names[:5])}{f' and {len(names) - 5} more' if len(names) > 5 else ''})" for path, names in missing.items())


def _component_markings(doc) -> tuple[dict[str, str], list[str]]:
    """Marking of each part and sub-assembly in an assembly ('' when unmarked), and the components whose file is not
    there to be read. Suppressed components are left out: they do not go into an export either."""
    out: dict[str, str] = {}
    unread: list[str] = []
    resolve_components(doc)
    for c in SW.cast_all(SW.assembly(doc).GetComponents(False) or [], "IComponent2"):
        if c.GetSuppression2() == SW.C.swComponentSuppressed:  # IsSuppressed says yes to a lightweight one as well
            continue
        m = c.GetModelDoc2()
        if m is None:
            unread.append(c.Name2)
            continue
        m, cfg = SW.cast(m, "IModelDoc2"), c.ReferencedConfiguration or ""
        label = _label(c.GetPathName(), m, cfg)
        if label not in out:
            out[label] = marking(m, cfg)
    return out, unread


def _label(path: str, doc: Any, configuration: str) -> str:
    """A file by its name, with the configuration where that has a marking of its own."""
    own = _marking_levels(doc, configuration)[0] if configuration else ""
    return f"{Path(path).name} ({configuration})" if own else Path(path).name


def resolve_components(doc) -> None:
    """Load the parts of an assembly fully: SolidWorks can hold them lightweight, which leaves their properties, their
    marking among them, out of reach without a word."""
    asm = SW.assembly(doc)
    if not asm.GetLightWeightComponentCount():
        return
    hidden = not doc.Visible
    if hidden:  # loaded for a drawing only: SolidWorks resolves nothing in an assembly without a window
        doc.Visible = True
    try:
        asm.ResolveAllLightWeightComponents(False)  # False: no question to the user
    finally:
        if hidden:
            doc.Visible = False


def _marks(doc, shown: dict[str, str]) -> list[str]:
    """The markings a document goes out under: its own, or for a drawing without one those of the models it shows."""
    own = marking(doc)
    return [own] if own else list(dict.fromkeys(m for m in shown.values() if m))


def effective_marking(doc) -> str:
    """The document's marking; a drawing without its own takes the marking of the model it shows."""
    return ", ".join(_marks(doc, _view_markings(doc)[0] if doc_kind(doc) == "drawing" else {}))


def checked_marking(doc) -> str:
    """The document's export-control marking; raises when the server requires one and it is missing."""
    shown = _view_markings(doc)[0] if doc_kind(doc) == "drawing" else {}
    return ", ".join(_checked(_marks(doc, shown), shown))


def table_marking(doc, configurations: Iterable[str] = ()) -> str:
    """The marking of a table (CSV, XLSX) that is written from a model. With `configurations` the table holds the values of
    all of these, and each has to be marked when the server requires a marking."""
    names = list(configurations)
    if not names:
        return checked_marking(doc)
    marks = {c: marking(doc, c) for c in names}
    if app().settings.require_marking and (bare := [c for c, m in marks.items() if not m]):
        raise SwError(f"Export blocked: the server requires an export-control marking before data leaves SolidWorks, and {', '.join(bare[:10])}{' and others' if len(bare) > 10 else ''} "
                      f"has no '{app().settings.marking_property}' custom property, nor has the file. Set it with custom_properties.")
    return ", ".join(dict.fromkeys(m for m in marks.values() if m))


def _checked(marks: list[str], shown: dict[str, str]) -> list[str]:
    name = app().settings.marking_property
    if app().settings.require_marking:
        if not marks:
            raise SwError(
                f"Export blocked: the document has no '{name}' custom property, and the server requires an "
                "export-control marking before data leaves SolidWorks. Set it with custom_properties."
            )
        if len(marks) > 1:
            raise SwError(f"Export blocked: the drawing has no '{name}' custom property of its own and its models are marked differently "
                          f"({_listed(shown)}). Set the marking that covers them all on the drawing with custom_properties.")
    return marks


def _active_configuration(model: Any) -> str:
    return SW.cast(model.ConfigurationManager.ActiveConfiguration, "IConfiguration").Name


def _parent_configuration(model: Any, name: str) -> str:
    """The configuration that a flat pattern view or a SpeedPak belongs to: SolidWorks derives one of its own for them."""
    cfg = SW.cast(model.GetConfigurationByName(name), "IConfiguration")
    parent = SW.cast(cfg.GetParent(), "IConfiguration") if cfg is not None else None
    if parent is not None and (cfg.Type in (SW.C.swConfiguration_SheetMetal, SW.C.swConfiguration_SpeedPak) or name == f"{parent.Name}SM-FLAT-PATTERN"):
        return parent.Name
    return name


@contextlib.contextmanager
def keeping_configuration(model: Any) -> Iterator[None]:
    """For reading the properties of a configuration that need not be the active one: to work them out SolidWorks can activate
    it, and stay there."""
    was = _active_configuration(model)
    try:
        yield
    finally:
        back = _active_configuration(model) == was or model.ShowConfiguration2(was)
    if not back:
        raise SwError(f"SolidWorks went to configuration {_active_configuration(model)} to read a property, and did not go back to {was}. "
                      f"Activate it with configurations(action='activate', name='{was}').")


def _listed(markings: dict[str, str]) -> str:
    return ", ".join(f"{n}: {m or 'unmarked'}" for n, m in sorted(markings.items()))


def shows_marking(text: str, mark: str) -> bool:
    """Whether a note shows a marking: as whole words (ITAR is not in MILITARY, nor EAR in LINEAR), however it is
    broken into lines."""
    words = [re.escape(w) for w in mark.split()]
    return bool(words) and re.search(r"(?<!\w)" + r"\s+".join(words) + r"(?!\w)", text, re.IGNORECASE) is not None


def _sheets_without(doc, mark: str) -> list[str]:
    """Drawing sheets on which no note (title block fields included) shows the marking text."""
    drw = SW.drawing(doc)
    names = list(drw.GetSheetNames() or [])
    missing = []
    for i, sheet_views in enumerate(drw.GetViews() or []):
        # by annotations: GetFirstNote gives the notes of the active sheet, whichever sheet it is asked of
        found = (a for v in SW.cast_all(list(sheet_views), "IView") for a in SW.cast_all(v.GetAnnotations() or [], "IAnnotation"))
        if not any(a.GetType() == SW.C.swNote and shows_marking(SW.cast(a.GetSpecificAnnotation(), "INote").GetText() or "", mark) for a in found):
            missing.append(names[i] if i < len(names) else f"sheet {i + 1}")
    return missing


IMAGES = (".png", ".jpg", ".tif")


def export_marking(doc, suffix: str, all_sheets: bool = True) -> tuple[str, list[str]]:
    """The marking an export of a document carries, and what is to be said about it. Raises when the server requires a
    marking and the export would go out without it. Pictures of a model are free, they carry no dimensions; a picture
    of a drawing is a drawing."""
    kind, required = doc_kind(doc), app().settings.require_marking
    free = suffix in IMAGES and kind != "drawing"
    warnings: list[str] = []
    others: dict[str, str] = {}  # the files that go out with the document, and their markings
    unread: list[str] = []
    if kind == "drawing":
        others, assemblies, unread = _view_markings(doc)
        marks = _checked(_marks(doc, others), others)
        active = SW.cast(SW.drawing(doc).GetCurrentSheet(), "ISheet").GetName()
        for m in marks:
            if bare := [s for s in _sheets_without(doc, m) if all_sheets or s == active]:
                # a drawing's $PRP reads its own properties; $PRPSHEET reads the model's, where an inherited marking lives
                link = "$PRP" if marking(doc) else "$PRPSHEET"
                msg = (f"The marking '{m}' is not shown on {', '.join(bare)}; put it on the sheet (add_note, or a title block "
                       f"field linked to {link}:\"{app().settings.marking_property}\") so the drawing carries it.")
                if required:
                    raise SwError(f"Export blocked: {msg}")
                warnings.append(msg)
        what = "Models shown that are marked differently from the drawing"
    else:
        marks = _marks(doc, {}) if free else _checked(_marks(doc, {}), {})
        assemblies = [doc] if kind == "assembly" else []
        what = "Components marked differently from the assembly"
        own, file = _marking_levels(doc, doc.ConfigurationManager.ActiveConfiguration.Name)
        if own and file and own != file:
            warnings.append(f"The active configuration is marked {own} and the file {file}; the export goes by the configuration.")
    for asm in assemblies:
        parts, missed = _component_markings(asm)
        others.update(parts)
        unread += missed
    mark = ", ".join(marks)
    if unread:
        msg = f"The marking of {', '.join(unread)} could not be read, because the file is not loaded."
        if required and not free:
            raise SwError(f"Export blocked: {msg} Make the file available, or suppress the component if it does not belong in the export.")
        warnings.append(msg)
    if other := {n: m for n, m in others.items() if m != mark}:
        warnings.append(f"{what}{f' ({mark})' if mark else ''}: {_listed(other)}; the export holds all of them, so check the marking covers each.")
    return mark, warnings


@tool(READ_ONLY)
def sw_info() -> dict:
    """SolidWorks version, server settings and the open documents (the active one first)."""
    a = app()
    sw = SW.app
    docs = [doc_summary(d) for d in all_docs()]
    active = SW.cast(sw.ActiveDoc, "IModelDoc2") if sw.ActiveDoc is not None else None
    info = {
        "solidworks": SW.version_label(),
        "revision": SW.revision(),
        "server": __version__,
        "workspace": str(a.settings.workspace.resolve()),
        "read_only": a.settings.read_only,
        "require_marking": a.settings.require_marking,
        "audit_log": str(a.settings.audit_path) if a.settings.audit_path else None,
        "memory_left_gb": round(left, 1) if (left := memory_left()) is not None else None,
        "active": doc_summary(active) if active is not None else None,
        "documents": docs,
    }
    if active is not None:
        info["active"]["units"] = unit_system(active)
        info["active"]["marking"] = effective_marking(active) or None
    return info


@tool(WRITES)
def new_document(
    kind: Annotated[Literal["part", "assembly", "drawing"], Field(description="Document type.")] = "part",
    units: Annotated[Literal["mmgs", "ips", "cgs", "mks"] | None, Field(description="Unit system shown in SolidWorks: mmgs (mm, g, s) or ips (inch, lb, s); default mmgs for a part or assembly, the template's for a drawing. Tool inputs stay in mm either way.")] = None,
    template: Annotated[str | None, Field(description="Template file (.prtdot, .asmdot or .drwdot) in the workspace, another allowed folder or a document template folder set in SolidWorks (there its name will do); default is the SolidWorks default template for this kind.")] = None,
    sheet: Annotated[str, Field(description="Drawings only: paper size A4, A4V, A3, A2, A1, A0, A, AV, B, C, D or E.")] = "A3",
) -> dict:
    """Create a new part, assembly or drawing and make it active."""
    sw, C = SW.app, SW.C
    tpl = template_file(kind, template)
    if kind == "drawing":
        doc = new_drawing(tpl, sheet)
    else:
        doc = sw.NewDocument(tpl, 0, 0, 0)
    if doc is None:
        raise SwError(f"SolidWorks could not create a {kind} from {tpl}.")
    doc = SW.cast(doc, "IModelDoc2")
    if units is None and kind != "drawing":
        units = "mmgs"
    if units:
        SW.cast(doc.Extension, "IModelDocExtension").SetUserPreferenceInteger(C.swUnitSystem, 0, getattr(C, UNIT_SYSTEMS[units]))
    out = doc_summary(doc)
    out["template"] = tpl
    return out


def template_file(kind: str, template: str | None) -> str:
    """The template for a new document: the one given, which has to be in an allowed folder like every other file or in
    one of the user's template folders, or the default that SolidWorks is set up with, wherever that is."""
    default = SW.app.GetUserPreferenceStringValue(getattr(SW.C, TEMPLATE_PREFS[kind])) or ""
    if template and os.path.normcase(template.strip().strip('"').strip()) != os.path.normcase(default):
        try:
            return str(app().path(template, must_exist=True, suffixes=(TEMPLATE_SUFFIX[kind],)))
        except SwError as e:
            folders = [f.strip() for f in (SW.app.GetUserPreferenceStringValue(SW.C.swFileLocationsDocumentTemplates) or "").split(";") if f.strip()]
            if found := _in_folders(template, folders, TEMPLATE_SUFFIX[kind]):
                return found
            raise SwError(f"{e}" + (f" It is not in SolidWorks' document template folders either ({', '.join(folders)})." if folders else "")) from None
    if not default or not Path(default).exists():
        raise SwError(f"No default {kind} template is configured in SolidWorks (Tools > Options > Default Templates). "
                      f"Pass template=<path to a {TEMPLATE_SUFFIX[kind]} file in an allowed folder>.")
    return default


def _in_folders(path: str, folders: list[str], suffix: str) -> str | None:
    """The file `path` names in or below one of the folders, a relative one looked for in each. Whether it is inside is
    told from the text alone: looking up a network path that is not in the list would contact the server it names."""
    given = Path(plain_path(path.strip().strip('"').strip()))
    roots = [Path(os.path.abspath(f)) for f in folders]
    for p in [given] if given.is_absolute() else [r / given for r in roots]:
        p = Path(os.path.abspath(p))
        upper = [os.path.normcase(q) for q in p.parents]
        if p.suffix.lower() == suffix and any(os.path.normcase(r) in upper for r in roots) and p.is_file():
            return str(p)
    return None


def new_drawing(tpl: str, sheet: str) -> Any:
    """A new drawing document without SolidWorks' interactive prompts: the Sheet Format/Size dialog and the
    model view command would wait for a click that never comes and hang the session."""
    sw, C = SW.app, SW.C
    prompts = (C.swDrawingShowSheetFormatDialog, C.swInsertViewForNewDrawing)
    old = [sw.GetUserPreferenceToggle(t) for t in prompts]
    for t in prompts:
        sw.SetUserPreferenceToggle(t, False)
    try:
        return sw.NewDocument(tpl, paper_size(sheet), 0, 0)
    finally:
        for t, v in zip(prompts, old):
            sw.SetUserPreferenceToggle(t, v)


def paper_size(sheet: str) -> int:
    C = SW.C
    key = sheet.strip().upper().replace(" ", "")
    names = {"A4": "swDwgPaperA4size", "A4V": "swDwgPaperA4sizeVertical", "A3": "swDwgPaperA3size", "A2": "swDwgPaperA2size",
             "A1": "swDwgPaperA1size", "A0": "swDwgPaperA0size", "A": "swDwgPaperAsize", "AV": "swDwgPaperAsizeVertical",
             "B": "swDwgPaperBsize", "C": "swDwgPaperCsize", "D": "swDwgPaperDsize", "E": "swDwgPaperEsize"}
    if key not in names:
        raise SwError(f"Unknown sheet size '{sheet}'. Use one of {', '.join(names)}.")
    return getattr(C, names[key])


@tool(WRITES, changes=lambda a: not a["read_only"])
def open_document(
    path: Annotated[str, Field(description="Path to a .sldprt, .sldasm or .slddrw file (relative paths are inside the workspace).")],
    read_only: Annotated[bool, Field(description="Open without write access (a server in read-only mode opens documents only this way).")] = False,
) -> dict:
    """Open a SolidWorks document and make it active. missing_files names the files of an assembly or a drawing that
    were not found: it opens without them."""
    a = app()
    p = a.path(path, must_exist=True, suffixes=tuple(NATIVE))
    C = SW.C
    # an assembly's parts are loaded fully, also where the user's option is to load them lightweight: most of what the
    # tools read of a part is not there then, and it looks suppressed
    opts = C.swOpenDocOptions_Silent | C.swOpenDocOptions_OverrideDefaultLoadLightweight | (C.swOpenDocOptions_ReadOnly if read_only else 0)
    open_docs = SW.cast_all(SW.app.GetDocuments() or [], "IModelDoc2")
    same = next((d for d in open_docs if d.GetPathName() and same_file(d.GetPathName(), p)), None)
    if same is not None:  # already open (perhaps hidden, as a drawing's or assembly's reference): show it
        doc, err, warn = same, 0, 0
        doc.Visible = True
    else:
        res = SW.app.OpenDoc6(str(p), NATIVE[p.suffix.lower()], opts, "", 0, 0)
        doc, err, warn = (res if isinstance(res, tuple) else (res, 0, 0))
    if doc is None:
        clash = next((d.GetPathName() for d in open_docs if d.GetPathName() and Path(d.GetPathName()).name.lower() == p.name.lower()), None)
        if clash:
            raise SwError(f"Another file named {p.name} is open ({clash}); SolidWorks opens one file per name. "
                          "Close it first (close_document).")
        raise SwError(f"SolidWorks could not open {p} (error code {err}).")
    doc = SW.cast(doc, "IModelDoc2")
    SW.activate(doc)
    out = doc_summary(doc)
    out["read_only"] = bool(doc.IsOpenedReadOnly())
    warnings = []
    if read_only and not out["read_only"]:
        warnings.append("It was already open with write access and keeps it, so changes to it can be saved. "
                        "Close it and open it again to have it read-only.")
    elif out["read_only"] and not read_only:
        warnings.append("It is open read-only: changes can only be saved under another name (save_document path=...).")
    # SolidWorks tells of a missing file when it opens the document (not of one that only a suppressed component needs),
    # and of nothing when the document was open before
    if (err & C.swFileNotFoundError or same is not None) and (missing := missing_files(doc)):
        out["missing_files"] = missing
        warnings.append(f"Files are missing: {_missing_note(missing)}. What they show is left out of the model, of its mass and of every export. "
                        "Put them back where they were and open it again.")
        err &= ~C.swFileNotFoundError
    if warnings:
        out["warning"] = " ".join(warnings)
    if notes := _load_notes(err, warn):
        out["load_notes"] = notes
    if warn:
        out["warnings_code"] = warn
    return out


# what SolidWorks can report of a document that it did open; the rest is given by its name
_LOAD_NOTES = {
    "swFileLoadWarning_IdMismatch": "a file it uses was replaced by another one of the same name",
    "swFileLoadWarning_SharingViolation": "another user or program has the file open",
    "swFileLoadWarning_NeedsRegen": "it needs a rebuild",
    "swFileLoadWarning_BasePartNotLoaded": "the part it is derived from was not loaded",
    "swFileLoadWarning_ViewMissingReferencedConfig": "a view shows a configuration that the model no longer has",
    "swFileLoadWarning_ModelOutOfDate": "the model changed after the drawing was saved",
    "swFileLoadWarning_ComponentMissingReferencedConfig": "a component uses a configuration that its part no longer has",
    "swFileLoadWarning_MissingDesignTable": "its design table is missing",
    "swFileLoadWarning_MissingExternalReferences": "files that it refers to are missing",
    "swFileLoadWarning_AutomaticRepair": "SolidWorks repaired the file while opening it",
    "swFileLoadWarning_CriticalDataRepair": "SolidWorks repaired critical data in the file while opening it",
}


def _load_notes(err: int, warn: int) -> list[str]:
    """What SolidWorks reported while it opened a document all the same."""
    names = [n for n in const_names("swFileLoadWarning_", warn, bitmask=True)
             if n not in ("swFileLoadWarning_ReadOnly", "swFileLoadWarning_AlreadyOpen")]  # said in other words, or no news
    return [f"{_LOAD_NOTES[n]} ({n})" if n in _LOAD_NOTES else n for n in names] + ([f"error code {err}"] if err else [])


# the option SolidWorks takes the unit of a mesh file from; only a 3MF file says what unit its numbers are in
_MESH_UNIT_PREFS = {".stl": "swExportStlUnits", ".3mf": "swExportStlUnits", ".wrl": "swExportVrmlUnits"}
_UNIT_MM = {"micron": 0.001, "millimeter": 1.0, "centimeter": 10.0, "inch": 25.4, "foot": 304.8, "meter": 1000.0}  # as a 3MF file names them
_MESH_UNITS = {"mm": "swMM", "cm": "swCM", "m": "swMETER", "in": "swINCHES", "ft": "swFEET"}
IMPORTS = (".step", ".stp", ".igs", ".iges", ".x_t", ".x_b", ".sat", ".stl", ".3mf")


@tool(WRITES)
def import_file(
    path: Annotated[str | None, Field(description="STEP, IGES, Parasolid (.x_t/.x_b), ACIS (.sat), STL or 3MF file, e.g. a supplier's motor, connector or fastener model. Only repair can do without.")] = None,
    save_as: Annotated[str | None, Field(description="Save the imported model under this name (needed before inserting it into an assembly); the extension, .sldprt or .sldasm, is added when it is missing.")] = None,
    mesh_as: Annotated[Literal["solid", "surface", "graphics"], Field(description=(
        "STL and 3MF: make the mesh a solid body (mass, measurement and mates work), a surface body, or a graphics-only body."))] = "solid",
    mesh_units: Annotated[Literal["mm", "cm", "m", "in", "ft"], Field(description="STL: the unit its numbers are in, which the file does not say.")] = "mm",
    overwrite: Annotated[bool, Field(description="save_as: replace a file that already has this name.")] = False,
    replace: Annotated[str | None, Field(description=(
        "Do not make a new part: read the file (STEP, IGES, SAT) again into an import of the active part, named as list_features shows it, e.g. 'motor.step<1>'. For a "
        "supplier's new revision, saved over the file that was imported (path). Your own holes and features on faces that are still in the same place stay. The part has "
        "to be saved."))] = None,
    keep_broken: Annotated[bool, Field(description=(
        "replace: keep the new geometry even when features (such as fillets on imported edges), datums or tolerances of your own lose their place or reach beyond the edge of their new face. Otherwise the part is put back."))] = False,
    repair: Annotated[bool, Field(description=(
        "Mend what is wrong with the import, before it is saved: missing faces, openings and loose surfaces, faulty faces, edges that do not meet. Without path in the active "
        "part, which was imported before: save it first, because undo does not take a repair back. `repair` in the result compares volume, faces and size before and after, "
        "and says what is left. A sound import stays untouched; any other loses the link to its file, which replace needs, also when nothing could be mended."))] = False,
) -> dict:
    """Import a neutral CAD file as a new SolidWorks part or assembly (bought-in parts, customer data), or with replace read
    its new revision into the part that is there. Look at size_mm: it shows a wrong mesh_units at once. Run check_geometry
    on the result before using it, and repair what it finds: import_file(repair=true). For IGES and SAT files `faces` counts
    the kinds of faces that came in."""
    a = app()
    if path is None:
        if not repair:
            raise SwError("Give the path of the file to import.")
        if given := next((n for n, v in (("save_as", save_as), ("replace", replace), ("keep_broken", keep_broken)) if v), None):
            raise SwError(f"{given} needs the path of a file. Without one, repair mends the import in the active part; save_document saves it.")
        return doc_summary(SW.active("part")) | {"repair": heal.repair(SW.active("part"))}
    p = a.path(path, must_exist=True, suffixes=IMPORTS)
    if repair and (p.suffix.lower() in _MESH_UNIT_PREFS or replace):
        raise SwError("repair does not go with replace: replace first, then import_file(repair=true)." if replace else
                      f"repair mends faces and edges, and a {p.suffix.lower()} file has only triangles.")
    if replace:
        if save_as:
            raise SwError("replace changes the active part and save_as makes a new one: leave one of them out.")
        if p.suffix.lower() not in relink.LINKED:
            raise SwError(f"replace takes {', '.join(relink.LINKED)}: SolidWorks keeps no link to a {p.suffix.lower()} file.")
        return relink.replace_file_of(replace, p, keep_broken)
    if keep_broken:
        raise SwError("keep_broken goes with replace.")
    C = SW.C
    suffix = None
    if save_as:  # looked at before the import: a name that cannot be used would leave the imported model behind
        suffix = a.path(save_as).suffix.lower()
        if suffix not in ("", ".sldprt", ".sldasm"):
            raise SwError(f"save_as={save_as}: an imported model is saved as .sldprt (part) or .sldasm (assembly).")
        a.path(save_as if suffix else save_as.strip().strip('"').strip() + ".sldprt", overwrite=overwrite or not suffix)
    options = {}
    if p.suffix.lower() in (".stl", ".3mf"):  # SolidWorks imports meshes as graphics bodies unless told otherwise
        options = {C.swImportStlVrmlModelType: getattr(C, f"swImportStlVrmlModelType_{mesh_as.capitalize()}"),
                   C.swImportStlVrmlUnits: getattr(C, _MESH_UNITS[mesh_units])}
    neutral = p.suffix.lower() in (".igs", ".iges", ".sat")  # SolidWorks makes free-form faces of planes and cylinders in these unless told otherwise
    with _preferences(ints=options, toggles={C.swImportNeutralAnalyticalConversion: True} if neutral else None):
        res = SW.app.LoadFile4(str(p), "r", None, 0)
    doc, err = (res if isinstance(res, tuple) else (res, 0))
    if doc is None:
        raise SwError(f"SolidWorks could not import {p.name} (error code {err}).")
    doc = SW.cast(doc, "IModelDoc2")
    if not doc.Visible:  # Parasolid imports open without a window, so later tools would find no active document
        doc.Visible = True
    titles = [d.GetTitle().lower() for d in SW.cast_all(SW.app.GetDocuments() or [], "IModelDoc2")]
    if titles.count(doc.GetTitle().lower()) > 1:
        # It was named like a file that is open. Until it is saved SolidWorks goes by its title, and would activate or
        # close that file in its place.
        doc.SetTitle2(next(t for i in itertools.count() if (t := f"{p.stem}-import{i or ''}").lower() not in titles))
    SW.activate(doc)
    out = doc_summary(doc)
    if repair:
        if doc_kind(doc) == "part":
            try:
                out["repair"] = heal.repair(doc)
            except Exception as e:
                if SW.session() is None:
                    raise
                raise SwError(f"{_explain('import_file', e)} The file itself was imported and is open as '{doc.GetTitle()}', not saved.") from None
        else:
            out["repair"] = {"repaired": False, "note": "It came in as an assembly. Open its parts one by one (open_document) and call import_file(repair=true) in each that check_geometry finds fault with."}
    if doc_kind(doc) == "part":
        out["solid_bodies"] = len(SW.part(doc).GetBodies2(0, True) or [])
        out["surface_bodies"] = len(SW.part(doc).GetBodies2(1, True) or [])
        if out["solid_bodies"] or out["surface_bodies"]:
            from .tools_inspect import bounding_box

            out["size_mm"] = bounding_box()["size"]
        elif options:  # a graphics body cannot be measured
            m = read_mesh(p)
            unit = _UNIT_MM.get(m.unit, 1.0) if m.unit else {"mm": 1, "cm": 10, "m": 1000, "in": 25.4, "ft": 304.8}[mesh_units]
            out["size_mm"] = [round(v * unit, 4) for v in m.size]
        hints: list[str] = []
        if neutral and (kinds := _face_kinds(doc)):
            out["faces"] = kinds
            if set(kinds) == {"freeform"}:
                hints.append("Every face came in as a free-form one. Holes are then not listed as cylinders, recognised, mated or removed as a whole: "
                             "ask for a STEP or Parasolid file of this part if you need that.")
            elif n := kinds.get("revolved"):  # those stay as they are, but ACIS knows a cylinder and a cone in them
                hints.append(f"{n} faces came in as surfaces of revolution. The holes among them are not listed as cylinders, recognised, mated or removed as a whole. "
                             f"To get real cylinders and cones: export(path='{p.stem}.sat'), close this import, and import_file the .sat file.")
        if out["surface_bodies"] and not out["solid_bodies"] and not options:
            hints.insert(0, f"It came in as {out['surface_bodies']} open surface bodies and no solid. knit_surfaces(form_solid=true) joins them where their edges meet, fill_surface closes "
                            f"a face that is missing; {'' if repair else 'import_file(repair=true) tries both by itself; '}check_geometry shows where they are open.")
        elif out["surface_bodies"] and not options:
            hints.insert(0, f"Beside {out['solid_bodies']} solid bodies {out['surface_bodies']} open surface bodies came in. Where they should be solid, check_geometry shows the "
                            f"openings{'' if repair else ' and import_file(repair=true) closes them'}.")
        if hints:
            out["hint"] = " ".join(hints)
    if save_as:
        try:
            if suffix and NATIVE[suffix] != doc.GetType():
                raise SwError(f"{p.name} came in as {'an assembly' if doc_kind(doc) == 'assembly' else 'a part'}, which cannot be saved as {suffix}.")
            target = save_target(doc, save_as, overwrite)
            ok, err, _ = doc.Extension.SaveAs3(str(target), 0, SW.C.swSaveAsOptions_Silent, None, None, 0, 0)
            if not ok or not target.exists():
                raise SwError(f"Saving to {target} failed: {_save_errors(err) or 'SolidWorks wrote no file'}.")
        except SwError as e:
            raise SwError(f"{e} The import itself worked and is open as '{doc.GetTitle()}': save it with save_document(path=...) instead of importing it again.") from None
        out["saved"] = doc.GetPathName()
    return out


def _face_kinds(doc: Any) -> dict[str, int]:
    """How many plane, cylindrical, ... and free-form faces a part has."""
    C = SW.C
    kinds = {C.PLANE_TYPE: "plane", C.CYLINDER_TYPE: "cylinder", C.CONE_TYPE: "cone", C.SPHERE_TYPE: "sphere", C.TORUS_TYPE: "torus", C.SREV_TYPE: "revolved"}
    return dict(Counter(kinds.get(SW.cast(f.GetSurface(), "ISurface").Identity(), "freeform") for f in g.faces(doc)))


@tool(WRITES, changes=lambda a: False)
def activate_document(name: Annotated[str, Field(description="Title or path of an open document.")]) -> dict:
    """Make an open document the active one."""
    d = find_doc(name)
    SW.activate(d)
    return doc_summary(d)


# swFileSaveError_e by name, with what to do about the common ones. Their prefixes do not tell them apart: the names
# of save types, warnings and 3DEXPERIENCE errors start in the same way and share their values.
_SAVE_ERRORS = {
    "swGenericSaveError": "", "swReadOnlySaveError": "the document or its file is read-only; save it under another name",
    "swFileNameEmpty": "", "swFileNameContainsAtSign": "the name may not contain @",
    "swFileLockError": "another program has the file open", "swFileSaveFormatNotAvailable": "", "swFileSaveWithRebuildError": "",
    "swFileSaveAsDoNotOverwrite": "", "swFileSaveAsInvalidFileExtension": "", "swFileSaveAsNoSelection": "",
    "swFileSaveAsBadEDrawingsVersion": "", "swFileSaveAsNameExceedsMaxPathLength": "", "swFileSaveAsNotSupported": "",
    "swFileSaveRequiresSavingReferences": "save the documents it uses first", "swFileSaveAsDetachedDrawingsNotSupported": "",
    "swFileSaveDoNotUpgradeError": "", "swFileSaveIncompatibleItemsError": "",
}


def _save_errors(code: int) -> str:
    """What a save reported (bits of swFileSaveError_e), '' when it gave no reason."""
    known = {n: getattr(SW.C, n) for n in _SAVE_ERRORS}
    hits = [f"{n} ({_SAVE_ERRORS[n]})" if _SAVE_ERRORS[n] else n for n, bit in known.items() if code & bit]
    rest = code & ~sum(known.values())
    return ", ".join(hits + ([f"code {rest}"] if rest else []))


def save_in_place(doc: Any) -> tuple[int, str | None]:
    """Save a document over its own file. Returns SolidWorks' warnings code, and a note when the file is outside the
    allowed folders: a document that somebody has open there may be saved, but not without a word."""
    path = doc.GetPathName()
    if app().settings.releases.resolve() in Path(path).resolve().parents:  # also when it was opened through a mapped drive or a junction
        raise SwError(f"{path} is an issued file in the releases folder, which stays as it was issued. Save it under another name with save_document(path=...).")
    ok, err, warn = doc.Save3(SW.C.swSaveAsOptions_Silent, 0, 0)
    if not ok:
        raise SwError(f"Could not save {path}: {_save_errors(err) or 'SolidWorks gave no reason'}.")
    return warn, outside_note(path)


def outside_note(path: str) -> str | None:
    try:
        app().path(path, must_exist=True)
    except SwError:
        return f"{path} is outside the server's allowed folders; it was saved there because the document was open from there."
    return None


def save_target(doc: Any, path: str, overwrite: bool) -> Path:
    """The file to save a document under: with the extension of its kind, and not in place of another file unless asked."""
    a, kind = app(), doc_kind(doc)
    want = next(s for s, k in NATIVE.items() if k == doc.GetType())
    p = a.path(path)
    if p.suffix.lower() != want:
        if p.suffix and p.suffix.lower() not in NATIVE:
            raise SwError(f"A {kind} must be saved as {want}. Use export for other formats.")
        p = p.with_suffix(want)
    own = doc.GetPathName()
    return a.path(str(p), overwrite=overwrite or bool(own and Path(own).resolve() == p))


@tool(WRITES)
def save_document(
    path: Annotated[str | None, Field(description="Save under this name (.sldprt/.sldasm/.slddrw). Omit to save in place; a new document needs a path.")] = None,
    overwrite: Annotated[bool, Field(description="Replace another file that already has this name.")] = False,
) -> dict:
    """Save the active document in SolidWorks format. Use export for STEP, PDF and other formats."""
    doc = SW.active()
    note = None
    if path:
        p = save_target(doc, path, overwrite)
        ext = SW.cast(doc.Extension, "IModelDocExtension")
        ok, err, warn = ext.SaveAs3(str(p), 0, SW.C.swSaveAsOptions_Silent, None, None, 0, 0)
        if not ok or not p.exists():
            raise SwError(f"Save failed: {_save_errors(err) or 'SolidWorks wrote no file'}.")
    else:
        if not doc.GetPathName():
            raise SwError("This document has never been saved; pass path='name.sldprt'.")
        warn, note = save_in_place(doc)
    out = {"saved": doc.GetPathName(), "warnings_code": warn or None}
    if note:
        out["note"] = note
    if left := _left_unfolded(doc):
        out["warning"] = left
    return out


def _left_unfolded(doc: Any) -> str | None:
    """What to tell of sheet metal that is not in its finished shape: shown flat, or unfolded for a cut and not folded back."""
    from .tools_sheetmetal import unfolded_note

    return unfolded_note(doc)


@tool(WRITES)
def export(
    path: Annotated[str, Field(description="Output file; the extension picks the format: .step/.stp, .igs, .x_t, .x_b, .sat, .stl, .3mf, .pdf, .dxf, .dwg, .png, .jpg, .eprt/.easm/.edrw.")],
    step_ap: Annotated[Literal["auto", "203", "214", "242"], Field(description="STEP application protocol. AP242 (needs a SOLIDWORKS MBD licence) carries PMI and custom properties and is the usual aerospace exchange format; 'auto' uses AP242 when available, otherwise AP214.")] = "auto",
    all_sheets: Annotated[bool, Field(description="Drawings to PDF, DXF and DWG: export every sheet instead of the active one. A picture (.png, .jpg, .tif) shows the active sheet.")] = True,
    mesh: Annotated[dict[str, Any] | None, Field(description=(
        "STL and 3MF: how fine the mesh is and where it lies, e.g. {'deviation': 0.02, 'angle': 10}. deviation: largest "
        "distance between facet and true surface in mm; angle: largest angle between neighbouring facets, 0.5 to 30 degrees; "
        "or quality: 'coarse' or 'fine' (SolidWorks' presets). keep_position (default true once mesh is given): leave the mesh where the "
        "model is; an STL can otherwise be moved into positive coordinates. Without mesh the user's SolidWorks options apply."))] = None,
    coordinate_system: Annotated[str | None, Field(description=(
        "STEP, IGES, Parasolid, ACIS, STL, 3MF, VRML: write the model in this coordinate system of the document (its name in the tree), "
        "whose origin and axes are then those of the file: a machine's zero, the datums of a fixture."))] = None,
) -> dict:
    """Export the active document to a neutral or viewing format (a copy; the document itself is unchanged). An
    existing file of that name is replaced, and the result says so (replaced: true). Mesh files (.stl, .3mf) are in mm;
    the result gives the triangles and the size read back from the file, and moved_mm when the mesh does not lie where
    the model is. pmi_warning says that datums and tolerances of the model did not get into a STEP file; an eDrawings
    file (.eprt; an .easm for those of the assembly itself only) shows those that are not hidden (pmi: 'present'). An
    exploded assembly goes into STEP, mesh and other model files as assembled; a warning names sheet metal that goes out
    flat or unfolded, envelopes that are in the file, and hidden components and bodies that are not."""
    if coordinate_system:
        return _export_in_frame(SW.active(), coordinate_system, path, app().path(path).suffix.lower(), step_ap, mesh)
    return _export(path, step_ap, all_sheets, mesh)


def _export(path: str, step_ap: str, all_sheets: bool, mesh: dict[str, Any] | None, framed: bool = False) -> dict:
    """What export does, in the frame that SolidWorks' own option names; `framed` when that is the one asked for."""
    doc = SW.active()
    kind = doc_kind(doc)
    p = app().path(path)
    sfx = p.suffix.lower()
    if sfx not in EXPORTS:
        raise SwError(f"Unsupported export format '{sfx}'. Supported: {', '.join(sorted(EXPORTS))}.")
    if kind not in EXPORTS[sfx]:
        raise SwError(f"A {kind} cannot be exported to {sfx}.")
    fineness = _mesh_options(mesh)
    if fineness and sfx not in (".stl", ".3mf"):
        raise SwError(f"mesh applies to .stl and .3mf, not to {sfx}.")
    if kind == "drawing":  # a picture shows the active sheet, an eDrawing holds them all
        all_sheets = sfx == ".edrw" or (all_sheets and sfx not in IMAGES)
    mark, warnings = export_marking(doc, sfx, all_sheets)
    if missing := missing_files(doc):
        warnings.insert(0, f"Files are missing: {_missing_note(missing)}. " + (
            "The views that show them may be incomplete or out of date." if kind == "drawing" else
            "The export goes out without them: SolidWorks treats a component whose file is missing as suppressed."))
    if sfx not in IMAGES and (left := _left_unfolded(doc)):  # a picture shows what it shows
        warnings.append(left)
    envelopes, notes = _shown_or_not(doc, kind, sfx)
    warnings += notes
    ext = SW.cast(doc.Extension, "IModelDocExtension")
    frame = _users_frame(doc) if sfx in _FRAMED and not framed else None
    doc.ClearSelection2(True)  # a selection would limit some exports to the selected entities
    with _as_assembled(doc, kind, sfx) as exploded, _replacing(p) as old:
        out = _write_export(doc, kind, ext, p, sfx, step_ap, all_sheets, fineness)
    if framed and out.pop("moved_mm", None):  # away from the model's own frame, as asked
        del out["note"]
    if envelopes and sfx == ".wrl":  # its size is that of the model, which is measured without them
        out.pop("size_mm", None)
    if exploded:
        out["note"] = " ".join(filter(None, [out.get("note"), "The assembly is shown exploded; the file has it as assembled. It was collapsed for the export and " + (
            "exploded again, which SolidWorks can count as an unsaved change." if doc.IsExploded() else "SolidWorks did not explode it again; exploded_view(show=true) does.")]))
    out = {"file": str(p), "bytes": p.stat().st_size, **({"replaced": True} if old else {}), **out}
    if frame:
        warnings.append(_frame_note(frame, frame if out.get("step_protocol") != "AP242" else _step_frame(doc, p, frame)))
    if mark:
        out["marking"] = mark
    if warnings:
        out["warning"] = " ".join(warnings)
    return out


def _shown_or_not(doc: Any, kind: str, sfx: str) -> tuple[list[str], list[str]]:
    """The envelopes that a model file will hold, and what to say of them and of what is hidden: SolidWorks writes what is shown, with
    the envelopes, and leaves out what is hidden. Only a Parasolid file of a part has its hidden bodies as well."""
    if sfx not in _FRAMED:
        return [], []
    hidden: list[str] = []
    envelopes: list[str] = []
    if kind == "part":
        hidden = [b.Name for b in g.bodies(doc, hidden=True) if not b.Visible]
        if hidden and sfx in (".x_t", ".x_b"):
            return [], [f"The file also has what is hidden: {g.some(hidden)}. Delete or suppress what is not to go out."]
        way = ""
    else:
        looked: set[tuple[str, str]] = set()
        told: list[str] = []
        for c in sorted(g.components(doc), key=lambda c: c.Name2.count("/")):  # sub-assemblies before what is in them
            name = c.Name2
            if g.is_suppressed(c) or g.belongs(name, told):
                continue
            unseen, envelope = c.IsHidden(False), c.IsEnvelope()
            if unseen or envelope:
                told.append(name)
                if not (unseen and envelope):  # a hidden envelope is out of the file, where it belongs
                    (hidden if unseen else envelopes).append(name)
            elif (key := (c.GetPathName().lower(), c.ReferencedConfiguration)) not in looked:
                looked.add(key)
                hidden += [f"{b.Name} in {name}" for b in SW.cast_all(c.GetBodies2(0), "IBody2") if not b.Visible]
        way = " (edit_component(action='show'))"
    notes = []
    if envelopes:
        notes.append(f"The file also has {g.some(envelopes)}: {'an envelope, a reference shape that is' if len(envelopes) == 1 else 'envelopes, reference shapes that are'} "
                     "no part of the product (mass, size and parts list leave them out). To export without, hide them first with edit_component(action='hide').")
    if hidden:
        notes.append(f"Hidden and so not in the file: {g.some(hidden)}. Show what belongs in it{way} and export again.")
    return envelopes, notes


@contextlib.contextmanager
def _replacing(p: Path) -> Iterator[bool]:
    """Write a file whose name may be taken. The older one is put aside and comes back when the new one fails; a new one that
    failed is not left behind. SolidWorks writes the file's own name into some formats, so the new one is not renamed.
    Gives whether there was an older one."""
    old = p.is_file()
    aside = None
    if old:
        if not os.access(p, os.W_OK):
            raise SwError(f"{p} is read-only; nothing was written. Give another name.")
        aside = Path(tempfile.mkdtemp(prefix="~old-", dir=p.parent)) / p.name
        try:
            os.replace(p, aside)
        except OSError:
            aside.parent.rmdir()
            raise SwError(f"{p} cannot be replaced: it is open in another program. Close it there, or give another name.") from None
    try:
        yield old
    except BaseException:
        with contextlib.suppress(OSError):
            p.unlink(missing_ok=True)
        if aside is not None:
            try:
                os.replace(aside, p)
                aside.parent.rmdir()
            except OSError:
                raise SwError(f"The export failed, and the older {p.name} could not be put back: it is now {aside}.") from None
        raise
    if aside is not None:
        shutil.rmtree(aside.parent, ignore_errors=True)


def _write_export(doc: Any, kind: str, ext: Any, p: Path, sfx: str, step_ap: str, all_sheets: bool, fineness: dict[str, Any]) -> dict:
    """The file of an export, and what is read back from it."""
    sw, C = SW.app, SW.C
    out: dict = {"format": sfx.lstrip(".")}
    if sfx in (".step", ".stp"):
        out.update(_export_step(doc, ext, p, step_ap))
        if not out.get("pmi") and (lost := pmi.left_out(doc, out["step_protocol"])):
            out["pmi_warning"] = lost
    else:
        data, ints, toggles = None, {}, {}
        if kind == "drawing":
            if sfx == ".pdf":
                data = SW.cast(sw.GetExportFileData(C.swExportPdfData), "IExportPdfData")
                data.SetSheets(C.swExportData_ExportAllSheets if all_sheets else C.swExportData_ExportCurrentSheet, None)
            elif sfx in (".dxf", ".dwg"):
                ints[C.swDxfMultiSheetOption] = C.swDxfMultiSheet if all_sheets else C.swDxfActiveSheetOnly
        elif sfx in _MESH_UNIT_PREFS:
            ints[getattr(C, _MESH_UNIT_PREFS[sfx])] = C.swMM
        if sfx in (".stl", ".3mf") and kind == "assembly":
            # an assembly would otherwise go out as one file per component, none of them at this path
            toggles[C.swSTLComponentsIntoOneFile] = True
        if fineness.get("keep_position"):
            toggles[C.swSTLDontTranslateToPositive] = True
        with _preferences(ints, toggles), _fineness(fineness) as used:
            ok, err, _ = ext.SaveAs3(str(p), 0, C.swSaveAsOptions_Silent | C.swSaveAsOptions_Copy, data, None, 0, 0)
        if not ok or not p.exists():
            raise SwError(f"Export to {p.name} failed: {_save_errors(err) or 'SolidWorks wrote no file'}.")
        if sfx in _MESH_UNIT_PREFS:
            from .tools_inspect import bounding_box

            box = bounding_box()
            out["units"] = "mm"
            out["size_mm"] = box["size"]
            if sfx != ".wrl":
                out.update(_read_back(p, box, bool(fineness.get("keep_position"))), **({"mesh": used} if used else {}))
        elif sfx in (".eprt", ".easm"):
            out.update(pmi.shown(doc, p))
    return out


def _written(p: Path) -> tuple[int, int] | None:
    """When a file was written, and its size; None when there is none. An export has made a file when this has changed:
    one of the same name can have been there before."""
    return ((s := p.stat()).st_mtime_ns, s.st_size) if p.exists() else None


_FRAMED = (".step", ".stp", ".igs", ".iges", ".x_t", ".x_b", ".sat", ".stl", ".3mf", ".wrl")  # formats with SolidWorks' output coordinate system


def _users_frame(doc: Any) -> str | None:
    """The coordinate system of this document that the user's own export options name, None when they leave the model's."""
    name = SW.app.GetUserPreferenceStringValue(SW.C.swExportOutputCoordinateSystem)
    f = g.feature_by_name(doc, name) if name else None
    return f.Name if f is not None and f.GetTypeName2() == "CoordSys" else None


def _frame_note(frame: str, written: str | None) -> str:
    """What to say of the output coordinate system in the user's export options, and the frame that the file was `written` in:
    that one, the model's own (''), or None when it is not known."""
    says = f"SolidWorks' own export options name {frame} as the output coordinate system"
    if written:
        return f"{says}, so the file has its origin and axes and not the model's."
    if written is None:
        return f"{says}. Whether AP242 publishing follows that could not be read back from this file: check its origin before it goes out, or use step_ap='214', which does."
    return f"{says}, but AP242 publishing did not follow that: the file has the origin and axes of the model. For those of {frame} use step_ap='214' with coordinate_system='{frame}'."


@contextlib.contextmanager
def model_frame(doc: Any) -> Iterator[None]:
    """For exports that have to lie on the model's own origin and axes, whatever coordinate system the user's export options name."""
    if not _users_frame(doc):
        yield
        return
    sw, option = SW.app, SW.C.swExportOutputCoordinateSystem
    was = sw.GetUserPreferenceStringValue(option)
    try:
        for default in ("", "-- default --"):  # the second is what the list in SolidWorks' options shows
            sw.SetUserPreferenceStringValue(option, default)
            if not _users_frame(doc):
                break
        else:
            raise SwError(f"SolidWorks keeps {was} as the output coordinate system of its export options, so the files would have its origin and axes and not "
                          "the model's. Set it to the default there (Save As, a STEP file, Options), then call again.")
        yield
    finally:
        sw.SetUserPreferenceStringValue(option, was)


@contextlib.contextmanager
def _as_assembled(doc: Any, kind: str, sfx: str) -> Iterator[bool]:
    """An exploded assembly collapsed while a model file is written of it: what reads such a file takes the places of the components
    for the real ones. eDrawings files, pictures and PDFs show it as it is. Gives whether it was exploded."""
    if kind != "assembly" or sfx not in _FRAMED or not doc.IsExploded():
        yield False
        return
    from .tools_assembly import _collapsed

    with _collapsed(doc):
        if doc.IsExploded():
            raise SwError("The assembly is shown exploded and SolidWorks did not collapse it; nothing was written. Collapse it with exploded_view(show=false), then export.")
        yield True


def _export_in_frame(doc: Any, name: str, path: str, sfx: str, step_ap: str, mesh: dict[str, Any] | None) -> dict:
    """An export whose file has the origin and axes of a coordinate system of the document."""
    if sfx not in _FRAMED:
        raise SwError(f"coordinate_system applies to {', '.join(_FRAMED)}, not to {sfx}.")
    if step_ap == "242":
        raise SwError("SolidWorks has no coordinate system setting for publishing STEP AP242, so the file could keep the origin of the model; use step_ap='214' with coordinate_system.")
    if (mesh or {}).get("keep_position") is False:
        raise SwError("keep_position=false moves the mesh away from the origin of its coordinate system; leave one of them out.")
    f = g.feature_by_name(doc, name.removeprefix("coord:"))
    if f is None or f.GetTypeName2() != "CoordSys":
        raise SwError(f"{name} is not a coordinate system of the active document; the coordinate_system tool makes one, list_features shows them.")
    sw, option = SW.app, SW.C.swExportOutputCoordinateSystem
    was = sw.GetUserPreferenceStringValue(option)
    try:
        sw.SetUserPreferenceStringValue(option, f.Name)
        if sw.GetUserPreferenceStringValue(option) != f.Name:
            raise SwError(f"SolidWorks did not take {f.Name} as the coordinate system to export in; nothing was written.")
        out = _export(path, "214" if step_ap == "auto" else step_ap, True, {**(mesh or {}), "keep_position": True} if sfx in (".stl", ".3mf") else mesh, framed=True)
    finally:
        sw.SetUserPreferenceStringValue(option, was)  # the user's own, for what is saved in the SolidWorks window as well
    if sfx == ".wrl":
        del out["size_mm"]  # measured along the model's own axes; that of the others is read from their file
    return {**out, "coordinate_system": f.Name}


def _mesh_options(given: dict[str, Any] | None) -> dict[str, Any]:
    """The mesh argument of export, checked and completed; {} without one."""
    if not given:
        return {}
    names = ("quality", "deviation", "angle", "keep_position")
    if unknown := [k for k in given if k not in names]:
        raise SwError(f"mesh does not take {', '.join(map(str, unknown))}; it takes {', '.join(names)}.")
    out = {"keep_position": True, **{k: v for k, v in given.items() if v is not None}}
    if not isinstance(out["keep_position"], bool):
        raise SwError("mesh: keep_position is true or false.")
    custom = [k for k in ("deviation", "angle") if k in out]
    quality = out.setdefault("quality", "custom" if custom else None)
    if quality not in ("coarse", "fine", "custom", None):
        raise SwError(f"mesh: quality is 'coarse', 'fine' or 'custom', not {quality!r}.")
    if (quality == "custom") != bool(custom):
        raise SwError("mesh: give deviation (mm), angle (degrees) or both with quality 'custom', and neither with a preset.")
    for k, low, high in (("deviation", 0.0001, 1000.0), ("angle", 0.5, 30.0)):
        v = out.get(k, high)  # the one left out does not limit the mesh
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not low <= v <= high:
            raise SwError(f"mesh: {k} is a number from {low:g} to {high:g} ({'mm' if k == 'deviation' else 'degrees'}), not {v!r}.")
        if custom:
            out[k] = float(v)
    return out


@contextlib.contextmanager
def _fineness(options: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Set the mesh quality for one export. Gives what SolidWorks made of it."""
    quality = options.get("quality")
    if not quality:
        yield {}
        return
    sw, C = SW.app, SW.C
    limits = (C.swSTLDeviation, C.swSTLAngleTolerance)
    read = lambda: [sw.GetUserPreferenceDoubleValue(k) for k in limits]

    def custom(values: list[float]) -> None:
        """These numbers switch SolidWorks to custom quality; setting the quality itself to custom does nothing."""
        for k, v in zip(limits, values):
            sw.SetUserPreferenceDoubleValue(k, min(v, 1.0))  # it answers infinity for a deviation that does not limit the mesh

    was, was_quality = read(), sw.GetUserPreferenceIntegerValue(C.swSTLQuality)
    try:
        if quality == "custom":
            custom([mm(options["deviation"]), rad(options["angle"])])
            deviation, angle = read()
            yield {"quality": quality, "deviation_mm": round(to_mm(deviation), 4) if deviation < 1 else None, "angle_deg": round(to_deg(angle), 2)}
        else:
            sw.SetUserPreferenceIntegerValue(C.swSTLQuality, getattr(C, f"swSTLQuality_{quality.capitalize()}"))
            yield {"quality": quality}
    finally:
        if was_quality == C.swSTLQuality_Custom:
            custom(was)
        else:
            sw.SetUserPreferenceIntegerValue(C.swSTLQuality, was_quality)


def _read_back(p: Path, box: dict, kept: bool = False) -> dict[str, Any]:
    """What a mesh file holds, and how far it lies from the model it was made of (the model's bounding box). `kept` when it was
    written with keep_position."""
    m = read_mesh(p)
    if not m.triangles:
        raise SwError(f"SolidWorks wrote {p.name} without a single triangle; check that the model has visible bodies.")
    unit = _UNIT_MM.get(m.unit or "millimeter", 1.0)
    low, size = [v * unit for v in m.low], [round(v * unit, 4) for v in m.size]
    out: dict[str, Any] = {"triangles": m.triangles, "size_mm": size}
    # facets cut off a little of a round shape, on either side
    moved = [round(a - b, 3) if abs(a - b) > abs(full - got) + 0.01 else 0.0 for a, b, full, got in zip(low, box["min"], box["size"], size)]
    if any(moved):
        out["moved_mm"] = moved
        out["note"] = "The mesh does not lie where the model is" + (
            ", although it was to keep its place. The likely reason is the output coordinate system in SolidWorks' own export options; set that to the default." if kept else
            ": SolidWorks' options move an STL into positive coordinates. Pass mesh={'keep_position': true} to keep the model's origin.")
    return out


_STEP_SCHEMAS = {"CONFIG_CONTROL_DESIGN": "AP203", "AUTOMOTIVE_DESIGN": "AP214", "AP242_MANAGED_MODEL_BASED_3D_ENGINEERING": "AP242",
                 "AP203_CONFIGURATION_CONTROLLED_3D_DESIGN_OF_MECHANICAL_PARTS_AND_ASSEMBLY_MIM_LF": "AP203e2"}


def verify_step(p: Path) -> dict:
    """Read back a STEP file: protocol from FILE_SCHEMA, and whether it holds solid geometry."""
    text = p.read_text(encoding="latin-1", errors="replace")
    m = re.search(r"FILE_SCHEMA\s*\(\s*\(\s*'([^']+)'", text)
    schema = m.group(1).split(" ")[0].upper() if m else "UNKNOWN"
    ap = next((v for k, v in _STEP_SCHEMAS.items() if schema.startswith(k)), schema)
    return {"step_protocol": ap, "solids": text.count("MANIFOLD_SOLID_BREP") + text.count("BREP_WITH_VOIDS"), "faces": text.count("ADVANCED_FACE"),
            **({"pmi": "present"} if pmi.in_step(text) else {})}


def _step_frame(doc: Any, p: Path, name: str) -> str | None:
    """The frame that a STEP file of a part was written in, by its corners: '' when they lie where the model has them, `name`
    when they are measured in that coordinate system of the part. None when that cannot be told: in an assembly every part
    has a frame of its own, and a ball or a turned part can be without a corner."""
    from .tools_inspect import _frame

    try:
        text = p.read_text(encoding="latin-1")
        inch, metre = re.search(r"CONVERSION_BASED_UNIT\s*\(\s*'INCH'", text), re.search(r"SI_UNIT\s*\(\s*(\$|\.\w+\.)\s*,\s*\.METRE\.", text)
        unit = 25.4 if inch else {"$": 1000.0, ".CENTI.": 10.0, ".MILLI.": 1.0}.get(metre[1]) if metre else None
        corners = [[to_mm(c) for c in v.GetPoint()[:3]] for v in g.vertices(doc)[:500]] if doc_kind(doc) == "part" else []
        if not corners or unit is None or re.search(r"\b(?:MAPPED_ITEM|ITEM_DEFINED_TRANSFORMATION)\b", text):  # these put the shape elsewhere
            return None
        points = re.findall(r"CARTESIAN_POINT\s*\(\s*'[^']*'\s*,\s*\(([^()]*,[^()]*,[^()]*)\)", text)
        there = {tuple(round(float(c) * unit / 0.02) for c in q.split(",")) for q in points}
        # a corner and its point in the file differ in the last digits, which can round them to neighbouring cells
        held = lambda at: all(any(cell in there for cell in itertools.product(*({math.floor(c / 0.02), math.ceil(c / 0.02)} for c in q))) for q in at)
        if held(corners):
            return ""
        origin, axes = _frame(doc, name)
        return name if held([[sum(a * (c - to_mm(o)) for a, c, o in zip(axis, q, origin)) for axis in axes] for q in corners]) else None
    except (SwError, pywintypes.com_error, AttributeError, ValueError, OSError):  # the file is written; it is only not known then
        return None


@contextlib.contextmanager
def _preferences(ints: dict[int, int] | None = None, toggles: dict[int, bool] | None = None) -> Iterator[None]:
    """Set SolidWorks options for one export or import. They are the user's own and apply to everything done in the
    SolidWorks window as well, so they are put back."""
    sw = SW.app
    was = {k: sw.GetUserPreferenceIntegerValue(k) for k in ints or {}}, {k: sw.GetUserPreferenceToggle(k) for k in toggles or {}}
    try:
        for k, v in (ints or {}).items():
            sw.SetUserPreferenceIntegerValue(k, v)
        for k, v in (toggles or {}).items():
            sw.SetUserPreferenceToggle(k, v)
        yield
    finally:
        for k, v in was[0].items():
            sw.SetUserPreferenceIntegerValue(k, v)
        for k, v in was[1].items():
            sw.SetUserPreferenceToggle(k, v)


def _export_step(doc, ext, p: Path, step_ap: str) -> dict:
    C = SW.C
    note, old = None, _written(p)
    # The user's options can write curves in place of solids, and an assembly as a file for each component with only references in this one.
    whole = {C.swStepExportPreference: C.swAcisOutputAsSolidAndSurface}, {C.swStepExportAtomicSave: False}
    if step_ap in ("auto", "242"):
        data = SW.cast(ext.GetMBDSTEP242Data(), "IMBDSTEP242Data")
        r = None
        target = p if p.suffix.lower() == ".stp" else p.with_name(p.stem + "._ap242_.stp")
        if data is not None:
            data.PublishFileName = str(target)
            data.PublishWithAllCustomProperties = True
            try:
                with _preferences(*whole):
                    r = ext.PublishSTEP242File2(data)
                if r == 0 and target.exists() and target != p:
                    os.replace(target, p)
            finally:
                if target != p:
                    with contextlib.suppress(OSError):
                        target.unlink(missing_ok=True)
        if r == 0 and _written(p) not in (None, old):
            info = verify_step(p)
            info["custom_properties_included"] = True
            return _check_step(doc, info)
        why = const_name("swPublishStep242_", r) if r is not None else "no MBD data object"
        if step_ap == "242":
            raise SwError(f"STEP AP242 publishing failed ({why}). AP242 needs the SOLIDWORKS MBD licence; use step_ap='214' otherwise.")
        note = f"AP242 not available ({why}); exported AP214"
    with _preferences({C.swStepAP: 203 if step_ap == "203" else 214, **whole[0]}, whole[1]):
        ok, err, _ = ext.SaveAs3(str(p), 0, C.swSaveAsOptions_Silent | C.swSaveAsOptions_Copy, None, None, 0, 0)
    if not ok or _written(p) in (None, old):
        raise SwError(f"STEP export failed: {_save_errors(err) or 'SolidWorks wrote no file'}.")
    info = verify_step(p)
    if note:
        info["note"] = note
    return _check_step(doc, info)


def _check_step(doc, info: dict) -> dict:
    if info["solids"] == 0 and _has_solids(doc):
        raise SwError(f"The STEP file was written but holds no solid geometry ({info}). Rebuild the model and export again.")
    return info


def _has_solids(doc) -> bool:
    """Whether a part, or a component of an assembly, shows a solid body, which then belongs in an export."""
    if doc_kind(doc) == "part":
        return bool(SW.part(doc).GetBodies2(0, True))
    resolve_components(doc)
    return any(c.GetBodies2(0) for c in SW.cast_all(SW.assembly(doc).GetComponents(False) or [], "IComponent2") if not c.IsHidden(True))


@tool(DESTRUCTIVE)
def close_document(
    name: Annotated[str | None, Field(description="Title or path of the document; default is the active one.")] = None,
    save: Annotated[bool, Field(description="Save before closing. When false, unsaved changes are discarded, unless an open assembly or drawing still uses the document: SolidWorks then keeps it loaded as it is.")] = False,
) -> dict:
    """Close a document. The result says whether unsaved changes were discarded."""
    doc = find_doc(name) if name else SW.active()
    title, path = doc.GetTitle(), doc.GetPathName()
    discarded = bool(doc.GetSaveFlag()) and not save
    notes = []
    if save:
        if not path:
            raise SwError("This document has never been saved; call save_document(path=...) first.")
        if note := save_in_place(doc)[1]:
            notes.append(note)
    changed = [p for d in _loaded().values() if not d.Visible and (p := d.GetPathName()) and p != path and d.GetSaveFlag()]
    SW.app.CloseDoc(path or title)  # by path: two open files can share a title
    left = _loaded()
    if path and discarded and (still := left.get(path.lower())) is not None:
        discarded = False
        still.SetSaveFlag()  # it can be gone with the window, although nothing was saved: release and the closing of its user go by it
        users = " and ".join(_users(path)) or "another open document"
        notes.append(f"Only its window was closed: {Path(path).name} is still used by {users}, so SolidWorks keeps it loaded with the unsaved changes, which show there and "
                     "in every export. To throw them away close those documents too, without saving; open_document shows it again.")
    if gone := [Path(p).name for p in changed if p.lower() not in left]:
        notes.append(f"{', '.join(gone)}, loaded only for this document, had unsaved changes, which went with it. A rebuild counts as one; if there was more, make it again and "
                     "save it with that file open (open_document, save_document).")
    out = {"closed": title, "discarded_changes": discarded}
    if notes:
        out["note"] = " ".join(notes)
    return out


def _loaded() -> dict[str, Any]:
    """The documents SolidWorks has in memory by their path in lower case, also those without a window."""
    return {(d.GetPathName() or d.GetTitle()).lower(): d for d in SW.cast_all(SW.app.GetDocuments() or [], "IModelDoc2")}


def _users(path: str) -> list[str]:
    """The open documents that use a file."""
    out = []
    for d in all_docs():
        own, kind = d.GetPathName(), doc_kind(d)
        used = uses(own) if own else []
        if kind == "assembly":  # what was put into it since it was saved
            used += [c.GetPathName() for c in SW.cast_all(SW.assembly(d).GetComponents(False) or [], "IComponent2")]
        elif kind == "drawing":
            used += [m.GetPathName() for m in _drawing_models(d)]
        if any(same_file(path, f) for f in used):
            out.append(Path(own or d.GetTitle()).name)
    return out


def uses(path: str | Path, all_levels: bool = True) -> list[Path]:
    """The files that a document file refers to. A component kept inside an assembly is among them, as Part1^Top in a
    temporary folder."""
    found = SW.app.GetDocumentDependencies2(str(path), all_levels, False, False) or ()  # name, path, name, path, ...
    return [Path(f) for f in found[1::2]]


@tool(WRITES, changes=lambda a: bool(a["units"] or a["drafting_standard"]) or a["decimals"] is not None)
def document_settings(
    units: Annotated[Literal["mmgs", "ips", "cgs", "mks"] | None, Field(description="Unit system displayed in SolidWorks.")] = None,
    drafting_standard: Annotated[Literal["asme", "ansi", "iso", "din", "bsi", "jis", "gb", "gost"] | None, Field(description="Overall drafting standard. 'asme'/'ansi' is ASME Y14.5 (US aerospace and defence); 'iso' is ISO GPS.")] = None,
    decimals: Annotated[int | None, Field(ge=0, le=8, description="Decimal places for linear dimensions.")] = None,
) -> dict:
    """Read or change document units, drafting standard and dimension precision."""
    doc = SW.active()
    ext = SW.cast(doc.Extension, "IModelDocExtension")
    C = SW.C
    length = ext.GetUserPreferenceInteger(C.swUnitsLinear, 0)
    if units:
        from .tools_weldment import weld_sections_kept

        with weld_sections_kept(doc) if doc_kind(doc) == "part" else contextlib.nullcontext():
            ext.SetUserPreferenceInteger(C.swUnitSystem, 0, getattr(C, UNIT_SYSTEMS[units]))
    if drafting_standard:
        ext.SetUserPreferenceInteger(C.swDetailingDimensionStandard, 0, getattr(C, STANDARDS[drafting_standard]))
    if decimals is not None:
        ext.SetUserPreferenceInteger(C.swUnitsLinearDecimalPlaces, 0, decimals)
    std = ext.GetUserPreferenceInteger(C.swDetailingDimensionStandard, 0)
    std_name = next((k for k, n in STANDARDS.items() if getattr(C, n) == std and k != "ansi"), str(std))
    out = {
        "units": unit_system(doc),
        "drafting_standard": std_name,
        "decimals": ext.GetUserPreferenceInteger(C.swUnitsLinearDecimalPlaces, 0),
    }
    if ext.GetUserPreferenceInteger(C.swUnitsLinear, 0) != length and (left := pmi.numbers_left(doc)):
        out["warning"] = left
    return out


def write_property(cpm: Any, name: str, value: str) -> None:
    """Set a custom property and see that it took. One of another type (a Date or Number from a company template) keeps
    its type when the value suits it and becomes text otherwise."""
    C = SW.C
    stored = next((n for n in cpm.GetNames() or () if n.lower() == name.lower()), None)
    kind = cpm.GetType2(stored) if stored else C.swCustomInfoText

    def took(code: int) -> bool:
        if code != C.swCustomInfoAddResult_AddedOrChanged:
            return False
        back = cpm.Get6(name, False)[1:3]
        return any(back) if kind == C.swCustomInfoDate else value in back  # a date comes back in the format of the computer

    # In the property's own type: text put in place of a date or a number is accepted, and leaves an empty property or a "No".
    code = cpm.Add3(name, kind, value, C.swCustomPropertyReplaceValue)
    if not took(code) and kind != C.swCustomInfoText:
        kind = C.swCustomInfoText
        code = cpm.Add3(name, kind, value, C.swCustomPropertyDeleteAndAdd)
    if not took(code):
        raise SwError(f"SolidWorks did not take '{value}' for the property {name} ({const_name('swCustomInfoAddResult_', code)}).")


@tool(WRITES, changes=lambda a: bool(a["set"]))
def custom_properties(
    set: Annotated[dict[str, str] | None, Field(description="Properties to add or replace, e.g. {'PartNo': 'BRK-1001', 'Revision': 'A', 'Description': 'Bracket', 'ExportControl': 'EAR99'}. An empty string deletes the property.")] = None,
    configuration: Annotated[str, Field(description="Configuration name; '' for file-level properties (what drawings and BOMs use by default).")] = "",
) -> dict:
    """Read and edit custom properties: part number, revision, description, drawn-by and export-control
    marking. Drawing title blocks pick these up through $PRP links. A configuration's own property goes before the
    file's; 'marking' is the export-control marking an export carries."""
    doc = SW.active()
    if configuration and configuration not in (known := list(doc.GetConfigurationNames() or [])):
        raise SwError(f"No configuration named '{configuration}'. Configurations: {known}")
    cpm = SW.cast(doc.Extension.CustomPropertyManager(configuration), "ICustomPropertyManager")
    done: list[str] = []
    for k, v in (set or {}).items():
        try:
            if v == "":
                cpm.Delete2(k)
            else:
                write_property(cpm, k, str(v))
        except SwError as e:
            raise SwError(f"{e}" + (f" Already set: {', '.join(done)}." if done else "")) from None
        done.append(k)
        doc.SetSaveFlag()  # SolidWorks does not take a property for a change, and would close the document without a word about it
    props = {}
    with keeping_configuration(doc) if configuration else contextlib.nullcontext():
        for name in cpm.GetNames() or ():
            r = cpm.Get6(name, False)
            props[name] = r[2] if r[2] != r[1] else r[1]
            if r[1] != r[2]:
                props[name] = {"value": r[1], "resolved": r[2]}
    mark = marking(doc, configuration) if configuration else effective_marking(doc)  # what an export goes by
    return {"configuration": configuration or "(file)", "properties": props, "marking_property": app().settings.marking_property,
            "marked": bool(mark), "marking": mark or None}


BUNDLED_DB = Path(__file__).parent / "data" / "aerospace materials.sldmat"


def _custom_material_dirs() -> list[Path]:
    pref = SW.app.GetUserPreferenceStringValue(SW.C.swFileLocationsMaterialDatabases) or ""
    return [Path(d.strip()) for d in pref.split(";") if d.strip()]


def _installed_materials() -> Path | None:
    """The copy of the bundled aerospace material database in SolidWorks' own material folders."""
    return next((f for d in _custom_material_dirs() if (f := d / BUNDLED_DB.name).is_file()), None)


def ensure_bundled_materials() -> tuple[Path, bool]:
    """Copy the bundled aerospace material database into the first custom material folder SolidWorks already searches (it
    only reads databases from those folders). SolidWorks settings are not changed. A copy that is there stays as it is:
    somebody may have put tested values in. Gives the copy and whether it differs from the bundled one."""
    global _MATERIALS
    data = BUNDLED_DB.read_bytes()
    if there := _installed_materials():
        return there, there.read_bytes().split() != data.split()  # line ends differ between checkouts
    for d in _custom_material_dirs():
        try:
            d.mkdir(parents=True, exist_ok=True)
            (d / BUNDLED_DB.name).write_bytes(data)
            _MATERIALS = None
            return d / BUNDLED_DB.name, False
        except OSError:
            continue
    raise SwError("Could not install the bundled material database: no writable folder in Tools > Options > File Locations > Material Databases.")


def _material_dbs() -> list[Path]:
    """Built-in databases (install folder), the folders in Tools > Options > File Locations, and the
    bundled aerospace database."""
    sw = SW.app
    dirs: list[Path] = []
    try:
        dirs.append(Path(sw.GetExecutablePath()) / "lang" / (sw.GetCurrentLanguage() or "english") / "sldmaterials")
    except Exception:
        pass
    dirs += _custom_material_dirs()
    out: list[Path] = []
    for d in dirs:
        if d.is_dir():
            out += [f for f in sorted(d.glob("*.sldmat")) if f not in out]
    # the copy of the bundled one that SolidWorks reads, whose values may have been edited; without one that of the package
    return [f for f in out if f.name.lower() != BUNDLED_DB.name.lower()] + [_installed_materials() or BUNDLED_DB]


_MATERIALS: list[dict] | None = None


def materials() -> list[dict]:
    global _MATERIALS
    if _MATERIALS is not None:
        return _MATERIALS
    out = []
    for f in _material_dbs():
        try:
            root = ET.fromstring(f.read_bytes())
        except ET.ParseError:
            continue
        db = f.stem
        for cls in root.iter("classification"):
            for mat in cls.iter("material"):
                rec = {"name": mat.get("name"), "class": cls.get("name"), "database": db}
                phys = mat.find("physicalproperties")
                if phys is not None:
                    for tag, key, scale in (("DENS", "density_kg_m3", 1), ("SIGYLD", "yield_mpa", 1e-6), ("SIGXT", "tensile_mpa", 1e-6), ("EX", "modulus_gpa", 1e-9)):
                        el = phys.find(tag)
                        if el is not None and el.get("value"):
                            try:
                                rec[key] = round(float(el.get("value")) * scale, 3)
                            except ValueError:
                                pass
                out.append(rec)
    _MATERIALS = out
    return out


@tool(READ_ONLY)
def list_materials(
    search: Annotated[str | None, Field(description="Case-insensitive text to match in the material or class name, e.g. '7075', 'titanium', 'CFRP', 'PA12', 'generic'; everyday names such as 'carbon fibre', 'kevlar' or 'fibreglass' also find their technical names.")] = None,
    limit: Annotated[int, Field(ge=1, le=500, description="At most this many rows; count in the result is the number there are.")] = 60,
) -> dict:
    """Materials available in the SolidWorks material databases, with density, yield and tensile strength.
    Includes a bundled 'aerospace materials' database of generic composites and engineering polymers
    (CFRP laminates, aramid, G10/FR4, PA12, PEEK-CF): approximate values for sizing and mass budgets."""
    mats = materials()
    if search:
        terms = _material_terms(search)
        mats = [m for m in mats if any(t in (m["name"] or "").lower() or t in (m["class"] or "").lower() for t in terms)]
    return {"count": len(mats), "materials": mats[:limit]}


# everyday names for what the databases list under trade or technical names
_MATERIAL_SYNONYMS = {
    "carbon fibre": ["cfrp", "carbon cloth"], "carbon fiber": ["cfrp", "carbon cloth"], "carbon composite": ["cfrp"],
    "composite": ["cfrp", "gfrp", "aramid", "glass-epoxy"], "glass fibre": ["gfrp", "glass-epoxy", "fr4"], "glass fiber": ["gfrp", "glass-epoxy", "fr4"],
    "fibreglass": ["gfrp", "glass-epoxy"], "fiberglass": ["gfrp", "glass-epoxy"], "kevlar": ["aramid"],
    "titanium": ["ti-", "titanium"], "aluminium": ["aluminum", "alloy", "6061", "7075", "2024"], "foam": ["foam"],
    "stainless": ["stainless", "aisi 3", "17-4", "15-5"], "nylon": ["pa12", "nylon"], "carbon": ["cfrp", "carbon"],
}


def _material_terms(search: str) -> list[str]:
    s = search.lower().strip()
    return [s] + [t for key, alts in _MATERIAL_SYNONYMS.items() if key == s or key in s for t in alts]


def _material_named(name: str, database: str | None) -> dict:
    """The entry of the material databases with this name, in one of them when that is given. SolidWorks says nothing about a
    database it does not have."""
    global _MATERIALS
    database = database or None
    if database and Path(database).name != database:  # a path: SolidWorks reads the files in its own folders only
        known = _material_dbs()
        if (file := next((f for f in known if f.resolve() == Path(database).resolve()), None)) is None:
            raise SwError(f"{database} is not one of the material databases SolidWorks reads: {', '.join(map(str, known))}. Add its folder in SolidWorks "
                          "under Tools > Options > File Locations > Material Databases.")
        database = file.stem
    for fresh in (False, True):
        if fresh:  # it may have been put into its folder since they were read
            _MATERIALS = None
        found = [m for m in materials() if database is None or m["database"].lower() == database.lower().removesuffix(".sldmat")]
        if hit := next((m for m in found if (m["name"] or "").lower() == name.lower()), None):
            return hit
        # '6061-T6' -> '6061-T6 (SS)': accept a name that matches exactly one entry up to its suffix
        if len(starts := [m for m in found if (m["name"] or "").lower().startswith(name.lower().strip() + " ")]) == 1:
            return starts[0]
    if not found:
        raise SwError(f"No material database '{database}'. There are: {', '.join(sorted({m['database'] for m in materials()}))}.")
    near = [m["name"] for m in found if name.lower()[:4] in (m["name"] or "").lower()][:10]
    raise SwError(f"No material named '{name}'{f' in {database}' if database else ''}. Similar: {near}. Use list_materials(search=...).")


@tool(WRITES)
def set_material(
    name: Annotated[str, Field(description="Exact material name from list_materials, e.g. '7075-T6 (SN)', 'Ti-6Al-4VSolution treated and aged (SS)' or 'CFRP plate quasi-isotropic (generic)'.")] = "",
    database: Annotated[str | None, Field(description="Material database name; found automatically when omitted.")] = None,
    configuration: Annotated[str, Field(description="Configuration; '' for the active one.")] = "",
    material: Annotated[str, Field(description="Same as name (either may be used).")] = "",
) -> dict:
    """Assign a material to the active part (drives mass properties and the drawing material field)."""
    from .tools_weldment import weld_sections_kept

    name = name or material
    if not name:
        raise SwError("Give the material name, e.g. set_material(name='6061-T6 (SS)').")
    doc = SW.active("part")
    requested = name
    hit = _material_named(name, database)
    name, database = hit["name"], hit["database"]
    edited = None
    if database.lower() == BUNDLED_DB.stem.lower():
        copy, differs = ensure_bundled_materials()
        edited = copy if differs else None
    part = SW.part(doc)
    with weld_sections_kept(doc):
        part.SetMaterialPropertyName2(configuration, database, name)
    got = part.GetMaterialPropertyName2(configuration)
    got_name = got[0] if isinstance(got, tuple) else got
    if (got_name or "").lower() != name.lower():
        raise SwError(f"SolidWorks did not apply '{name}' from '{database}'.")
    out = {"material": got_name, "database": database}
    if got_name.lower() != requested.lower():
        out["note"] = f"'{requested}' matched '{got_name}'."
    if edited:
        out["note"] = " ".join(filter(None, [out.get("note"), f"The values are those of {edited}, which differs from the database that comes with this server (it was edited, or belongs to another version)."]))
    return out


def unresolved_equations(equations: list[tuple[str, bool]], properties: Iterable[str] = ()) -> list[str]:
    """The equations, given as (text, is a global variable), that use a name which is no global variable, dimension,
    custom property, SolidWorks property ("SW-Mass") or suppression state: it counts as 0 without complaint."""
    names = {text.partition("=")[0].strip().strip('"').lower() for text, is_global in equations if is_global}
    known = names | {p.lower() for p in properties} | {"suppressed", "unsuppressed"}
    out = []
    for text, _ in equations:
        used = [m[1].lower() for m in re.finditer(r'"([^"]*)"|\'.*', text.partition("=")[2]) if m[1]]  # an apostrophe starts a comment
        if any("@" not in n and not n.startswith("sw-") and n not in known for n in used):
            out.append(text)
    return out


def _driven_dimension(doc: Any, name: str) -> dict:
    """The value of the dimension an equation drives in the units of the other tools, {} when it drives none."""
    d = doc.Parameter(name) if "@" in name else None
    if d is None:
        return {}
    d, C = SW.cast(d, "IDimension"), SW.C
    v = d.GetSystemValue3(C.swThisConfiguration, None)
    v = v[0] if isinstance(v, (tuple, list)) else v
    kind = d.GetType()
    if kind == C.swDimensionParamTypeDoubleAngular:
        return {"dimension_deg": round(to_deg(v), 6)}
    return {"dimension_mm": round(to_mm(v), 6)} if kind == C.swDimensionParamTypeDoubleLinear else {}


@tool(WRITES, changes=lambda a: bool(a["add"] or a["delete"] or a["set"]))
def equations(
    add: Annotated[list[str] | None, Field(description="Equations or global variables to add, in SolidWorks syntax, e.g. '\"WallThk\" = 2.5mm' or '\"D1@Boss-Extrude1\" = \"WallThk\" * 4'.")] = None,
    delete: Annotated[list[int] | None, Field(description="Indices (from the listing) of equations to delete.")] = None,
    set: Annotated[dict[str, str] | None, Field(description=(
        "Set equations by name: {'Length': '150mm', 'D1@Sketch1': '\"Length\"', 'Width': '\"Length\" / 3'}; an existing "
        "equation for the name is replaced, otherwise it is added; an empty expression deletes it. Quotes round the "
        "name are optional."))] = None,
) -> dict:
    """List, add, change or delete equations and global variables, then rebuild."""
    doc = SW.active()
    mgr = SW.cast(doc.GetEquationMgr(), "IEquationMgr")
    if bad := [i for i in delete or [] if not 0 <= i < mgr.GetCount()]:
        raise SwError(f"There is no equation {', '.join(map(str, bad))}; the indices run from 0 to {mgr.GetCount() - 1}.")
    for i in sorted({*(delete or [])}, reverse=True):
        mgr.Delete(i)
    errors = []

    def lhs(i: int) -> str:
        return mgr.Equation(i).split("=", 1)[0].strip().strip('"').lower()

    for name, expr in (set or {}).items():
        key = name.strip().strip('"')
        at = next((i for i in range(mgr.GetCount()) if lhs(i) == key.lower()), None)
        if not str(expr).strip():
            if at is not None:
                mgr.Delete(at)
            continue
        text = f'"{key}" = {expr}'
        if at is None:
            if mgr.Add2(-1, text, True) < 0:
                errors.append(text)
        else:
            mgr.SetEquation(at, text)
            if mgr.Equation(at).replace(" ", "") != text.replace(" ", ""):
                errors.append(text)
    for eq in add or []:
        # Add2 appends for all configurations; Add3 rejects a null configuration list through COM.
        if mgr.Add2(-1, eq, True) < 0:
            errors.append(eq)
    if add or delete or set:
        SW.rebuild(doc)
    rows = []
    units = unit_system(doc)
    for i in range(mgr.GetCount()):
        rows.append({"i": i, "equation": mgr.Equation(i), "value": round(mgr.Value(i), 6), "global": bool(mgr.GlobalVariable(i))})
        if units != "mmgs":
            rows[i].update(_driven_dimension(doc, lhs(i)))
    out = {"equations": rows, "value_units": units}
    if units != "mmgs":
        out["note"] = ("Values here are in the document's own units, and so is a number without a unit in an expression: write 10mm, not 10. "
                       "dimension_mm and dimension_deg are the dimension an equation drives.")
    props = {n for c in ["", *(doc.GetConfigurationNames() or [])]
             for n in SW.cast(doc.Extension.CustomPropertyManager(c), "ICustomPropertyManager").GetNames() or ()}
    if dangling := unresolved_equations([(r["equation"], r["global"]) for r in rows], props):
        out["unresolved"] = dangling
        out["warning"] = "These equations name a global variable that does not exist (they evaluate to 0); set the variable or fix them."
    if errors:
        out["rejected"] = errors
        out["hint"] = "Names go in double quotes and lengths carry units, e.g. '\"Rib\" = 3mm'."
    return out
