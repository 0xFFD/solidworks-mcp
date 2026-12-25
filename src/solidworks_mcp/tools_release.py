"""Release: a file-based revision workflow for when there is no PDM vault.

A release stamps the revision on the model and its drawing, adds the revision row to the drawing, rebuilds and
saves both, exports the neutral and viewing files into releases/<part number>/<revision>/, and records every
file with its SHA-256 checksum in a manifest and in the workspace's release log. A revision is released once:
everything that can be checked is checked before the documents are touched, and a release that fails later takes
back what it did, so it can be repeated.
"""

from __future__ import annotations

import contextlib
import csv
import datetime as dt
import hashlib
import io
import json
import re
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from . import geometry as g
from .com import SW, const_name, doc_kind
from .errors import SwError
from .registry import WRITES, _explain, app, tool
from .tools_doc import (
    _drawing_models,
    _drawing_views,
    checked_marking,
    export,
    export_marking,
    resolve_components,
    save_in_place,
    write_property,
)
from .tools_features import feature_error

_LOG_FIELDS = ["part_no", "revision", "date", "description", "approved_by", "file", "sha256"]
_PART_NO_KEYS = ("PartNo", "PartNumber", "Part Number", "Number")


def _rev_key(rev: str) -> tuple:
    """Order revisions, comparing their runs of letters and digits one after the other: no revision yet (-) first,
    numbers before letters, A < A1 < A2 < A10 < B < ... < Z < AA."""
    return tuple((0, int(run), "") if run.isdigit() else (1, len(run), run) for run in re.findall(r"[A-Z]+|\d+", rev.upper()))


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _prop(doc: Any, names: tuple[str, ...]) -> str:
    cpm = SW.cast(doc.Extension.CustomPropertyManager(""), "ICustomPropertyManager")
    have = {n.lower(): n for n in cpm.GetNames() or ()}
    for n in names:
        if n.lower() in have:
            r = cpm.Get6(have[n.lower()], False)
            if r[2] or r[1]:
                return str(r[2] or r[1])
    return ""


def _same(a: Any, b: Any) -> bool:
    return (a.GetPathName() or a.GetTitle()).lower() == (b.GetPathName() or b.GetTitle()).lower()


def _documents(drawing: str | None) -> tuple[Any, Any]:
    """The model to release and its drawing (None without one): the active part or assembly with the drawing given,
    which has to show it, or the one model of the active drawing."""
    active = SW.active()
    if drawing:
        path = app().path(drawing, must_exist=True, suffixes=(".slddrw",))
        ddoc = SW.app.GetOpenDocumentByName(str(path))
        if ddoc is None:
            raise SwError(f"Open the drawing first (open_document path='{drawing}').")
        ddoc = SW.cast(ddoc, "IModelDoc2")
    else:
        ddoc = active if doc_kind(active) == "drawing" else None
    if ddoc is None:
        return active, None
    name = Path(ddoc.GetPathName()).name or ddoc.GetTitle()
    shown = _drawing_models(ddoc)
    names = ", ".join(Path(m.GetPathName()).name or m.GetTitle() for m in shown)
    if not shown:
        raise SwError(f"{name} shows no model to release.")
    if doc_kind(active) != "drawing":
        if not any(_same(active, m) for m in shown):
            raise SwError(f"{name} does not show the active document, {active.GetTitle()}, but {names}. Activate the model that belongs to the drawing.")
        return active, ddoc
    if len(shown) > 1:
        raise SwError(f"{name} shows several models ({names}). Make the one to release active (open_document with its path), then call release with drawing='{ddoc.GetPathName()}'.")
    return shown[0], ddoc


def _check_writable(doc: Any) -> None:
    """A release stamps and saves the documents, so it must be possible to save them."""
    path = Path(doc.GetPathName())
    if app().settings.releases.resolve() in path.resolve().parents:
        raise SwError(f"{path} is an issued file in the releases folder. Release the original it was made from.")
    if doc.IsOpenedReadOnly() or not path.stat().st_mode & stat.S_IWRITE:
        raise SwError(f"{path.name} is read-only, so the revision cannot be stamped on it. Close it and open it with write access, then release.")


def _stamp(doc: Any, configurations: list[str], values: dict[str, str]) -> Callable[[], None]:
    """Set properties of the file, and of these configurations where they have a property of the same name, which would
    go before the file's in a title block. Returns what puts the old values back."""
    managers = [SW.cast(doc.Extension.CustomPropertyManager(c), "ICustomPropertyManager") for c in ["", *configurations]]
    old: list[tuple[Any, str, tuple[int, str] | None]] = []

    def restore() -> None:
        codes = [cpm.Delete2(name) if was is None else cpm.Add3(name, *was, SW.C.swCustomPropertyDeleteAndAdd) for cpm, name, was in reversed(old)]
        if any(codes):
            raise SwError("not every property took its old value")

    try:
        for i, cpm in enumerate(managers):
            have = {n.lower() for n in cpm.GetNames() or ()}
            for name, value in values.items():
                if name.lower() in have:
                    old.append((cpm, name, (cpm.GetType2(name), cpm.Get6(name, False)[1])))
                elif i == 0:
                    old.append((cpm, name, None))
                else:
                    continue
                write_property(cpm, name, value)
    except Exception:
        restore()
        raise
    return restore


def _whats_wrong(doc: Any) -> list[str]:
    """The errors SolidWorks lists for a document in its What's Wrong window, which include those of single mates."""
    ok, features, codes, warnings = SW.cast(doc.Extension, "IModelDocExtension").GetWhatsWrong()
    return [f"{SW.cast(f, 'IFeature').Name} ({const_name('swFeatureError', code)})"
            for f, code, warning in zip(features or (), codes or (), warnings or ()) if not warning]


def _rebuild_errors(doc: Any) -> list[str]:
    """Rebuild a document and name what fails in it, and in the parts and sub-assemblies of an assembly."""
    if doc_kind(doc) == "assembly":
        resolve_components(doc)
    doc.ForceRebuild3(False)
    found = dict.fromkeys(_whats_wrong(doc))
    if doc_kind(doc) == "drawing":
        return list(found)
    listed = {f.split(" (")[0] for f in found}
    found |= dict.fromkeys(f"{f.Name} ({err})" for f in g.iter_features(doc) if f.Name not in listed and (err := feature_error(f)))
    if doc_kind(doc) == "assembly":
        seen = {doc.GetPathName().lower()}
        for c in SW.cast_all(SW.assembly(doc).GetComponents(False) or [], "IComponent2"):
            path = c.GetPathName()
            if path.lower() in seen:
                continue
            seen.add(path.lower())
            m = c.GetModelDoc2()
            if m is not None:
                found |= dict.fromkeys(f"{Path(path).name}: {e}" for e in _whats_wrong(SW.cast(m, "IModelDoc2")))
            elif not c.IsVirtual and not Path(path).exists():  # SolidWorks suppresses the component and reports nothing
                found[f"{c.Name2} (its file is missing: {path})"] = None
            elif c.GetSuppression2() != SW.C.swComponentSuppressed:
                found[f"{c.Name2} (its file is not loaded: {path})"] = None
    return list(found)


def _folder_name(part_no: str) -> str:
    """The folder a part number is filed under."""
    name = re.sub(r"[^\w.-]+", "_", part_no).strip(".")
    if not name.strip("_-"):
        raise SwError(f"The part number '{part_no}' gives no folder name; set PartNo with custom_properties.")
    return name


def _history(log: Path, part_no: str) -> list[dict]:
    """The log's rows for a part, by the folder it is filed under: part numbers that differ only in punctuation or
    in upper and lower case share one."""
    if not log.exists():
        return []
    key = _folder_name(part_no).casefold()
    with log.open(newline="", encoding="utf-8") as f:
        return [r for r in csv.DictReader(f) if re.sub(r"[^\w.-]+", "_", r.get("part_no") or "").strip(".").casefold() == key]


def _check_revision(rev: str, part_no: str, history: list[dict], after: str | None) -> list[str]:
    """Refuse a revision that is released already or does not follow the last release. Returns those released, in order."""
    if other := next((r["part_no"] for r in history if r["part_no"].casefold() != part_no.casefold()), None):
        raise SwError(f"{part_no} would be filed in the same folder as {other}, which has been released (releases/{_folder_name(part_no)}). "
                      "Give them part numbers that differ in more than punctuation.")
    released = list(dict.fromkeys(r["revision"] for r in history))
    last = released[-1] if released else None
    if rev in released:
        raise SwError(f"{part_no} revision {rev} is already released ({', '.join(released)}); release a new revision.")
    if after is not None and after.strip().upper() != last:
        raise SwError(f"after='{after}' does not name {part_no}'s last release, which is {last or 'none'}.")
    if last and after is None and _rev_key(rev) <= _rev_key(last):
        raise SwError(f"Revision {rev} does not come after {part_no}'s last release {last}. If it does, because the revisions "
                      f"follow a new scheme from here on (such as P1 to A), pass after='{last}'.")
    return released


def _check_folder(folder: Path, part_no: str, rev: str) -> None:
    """A folder with a manifest holds an issued release, also when the log does not know it."""
    manifest = folder / "manifest.json"
    if not manifest.exists():
        return
    try:
        whose = json.loads(manifest.read_text(encoding="utf-8")).get("part_no")
    except (OSError, ValueError, AttributeError):
        whose = None
    raise SwError(f"{folder} already holds an issued release{f' of {whose}' if whose else ''} that the release log does not list for {part_no}. "
                  f"Release another revision than {rev}, or move that folder away if it is no release.")


def _check_log(log: Path) -> None:
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        if log.exists():
            with log.open("r+b"):
                pass
    except OSError as e:
        raise SwError(f"The release log {log} cannot be written ({e.strerror}). Close it if it is open in Excel or another program, then release.") from None


def _write_log(log: Path, records: list[dict]) -> None:
    """Add the records in one piece, so that the log never holds half a release."""
    text = io.StringIO()
    w = csv.DictWriter(text, fieldnames=_LOG_FIELDS)
    size = log.stat().st_size if log.exists() else 0
    if not size:
        w.writeheader()
    w.writerows(records)
    data = text.getvalue().encode("utf-8")
    with log.open("a+b") as f:
        if size:
            f.seek(-1, io.SEEK_END)
            if f.read(1) not in (b"\n", b"\r"):  # edited by hand, without a line end after the last row
                data = b"\r\n" + data
        f.write(data)


def _add_revision_row(doc: Any, rev: str, description: str, approved: str, date: str) -> tuple[str, Callable[[], None]]:
    """Add the revision to the drawing's revision table, creating the table (top right of the active sheet) when there
    is none. A row that has the revision already is filled in instead of being repeated. Returns what was done, and what
    takes it back."""
    from .tools_drawing import _revision_columns, _table_template, drawing_table

    drw = SW.drawing(doc)
    active = SW.cast(drw.GetCurrentSheet(), "ISheet")
    sheets = [active] + [SW.cast(drw.Sheet(n), "ISheet") for n in drw.GetSheetNames() or [] if n != active.GetName()]
    rt = next((t for s in sheets if (t := s.RevisionTable) is not None), None)
    created = rt is None
    if created:
        drawing_table(kind="revision")
        rt = SW.cast(drw.GetCurrentSheet(), "ISheet").RevisionTable
        if rt is None:
            raise SwError(f"Could not add a revision table ({_table_template('standard revision block.sldrevtbt')}).")
    rt = SW.cast(rt, "IRevisionTableAnnotation")
    ta = SW.cast(rt, "ITableAnnotation")

    def remove_table() -> None:
        SW.activate(doc)
        # by its feature: SolidWorks does not select the annotation of a table
        f = SW.cast(SW.cast(rt.RevisionTableFeature, "IRevisionTableFeature").GetFeature(), "IFeature")
        if not (f.Select2(False, 0) and doc.Extension.DeleteSelection2(0)):
            raise SwError("the revision table stayed")

    cols = _revision_columns(ta)
    texts = {cols[k]: v for k, v in (("description", description), ("date", date), ("approved", approved)) if k in cols and v}
    rows = ta.RowCount
    r = next((i for i in reversed(range(rows)) if "rev" in cols and (ta.Text2(i, cols["rev"], True) or "").strip().upper() == rev), None)
    if r is not None:
        was = {c: ta.Text2(r, c, True) for c in texts}

        def undo() -> None:
            for c, v in was.items():
                ta.SetText(r, c, v)

        how = "updated"
    else:
        rid = rt.AddRevision(rev)
        r = rt.GetRowNumberForId(rid)

        def undo() -> None:
            if created:
                return remove_table()
            SW.activate(doc)
            if not rt.DeleteRevision(rid, True) or ta.RowCount != rows:
                raise SwError("the revision row stayed")

        how = "created" if created else "added"
        got = rt.GetRevisionForId(rid) if ta.RowCount == rows + 1 else None
        if got != rev:  # SolidWorks can choose the next letter itself
            if created or got:
                undo()
            raise SwError(f"SolidWorks did not add revision {rev} to the drawing's revision table{f', but {got}' if got else ''}.")
    for c, v in texts.items():
        ta.SetText(r, c, v)
    return how, undo


def _take_back(undo: list[tuple[str, Callable[[], None]]], saved: list[Any], folder: Path, before: set[Path]) -> list[str]:
    """Undo what a failed release did, last step first, save the documents again that it had saved, and delete the
    files it wrote. Returns what stayed."""
    left = []
    for what, take_back in reversed(undo):
        try:
            take_back()
        except Exception:  # noqa: BLE001 - whatever stops one step, the others are still worth taking
            left.append(what)
    for doc in saved:
        try:
            SW.activate(doc)  # a drawing takes in what changed in its model when it becomes active, so before it is saved
            doc.ForceRebuild3(True)
            save_in_place(doc)
        except Exception:  # noqa: BLE001
            left.append(f"{Path(doc.GetPathName()).name} as it was saved with the stamp")
    for p in sorted(folder.iterdir()) if folder.exists() else []:
        if p not in before:
            try:
                p.unlink()
            except OSError:
                left.append(str(p))
    for d in (folder, folder.parent):
        with contextlib.suppress(OSError):  # not empty: it held something before
            d.rmdir()
    return left


@tool(WRITES)
def release(
    revision: Annotated[str, Field(min_length=1, max_length=8, description="The revision being released, e.g. 'A', 'B', '01'; it must come after the last release of the part.")],
    description: Annotated[str, Field(min_length=1, description="What changed (the revision block's description), e.g. 'INITIAL RELEASE' or 'ECO-1042: HOLE 2X Ø6.6 WAS Ø6.4'.")],
    approved_by: Annotated[str, Field(min_length=1, description="Who approved the release (initials or name), for the revision block and the log.")],
    drawing: Annotated[str | None, Field(description="The drawing (.slddrw) to release with the active part or assembly, which it must show; default the active document if it is a drawing (of one model).")] = None,
    exports: Annotated[list[Literal["step", "pdf", "dxf", "x_t", "stl", "flat_dxf"]], Field(description=(
        "Files to issue: step, x_t and stl from the model, pdf and dxf from the drawing, flat_dxf (the flat blank with "
        "bend lines) from a sheet metal part."))] = ["step", "pdf"],  # noqa: B006
    step_ap: Annotated[Literal["auto", "203", "214", "242"], Field(description="STEP protocol for the step export.")] = "auto",
    after: Annotated[str | None, Field(description=(
        "The part's last released revision, to confirm that this one follows it although it does not sort after it: a new "
        "revision scheme, such as A after the preliminary P1. The log's description notes it."))] = None,
) -> dict:
    """Release a part or assembly (and its drawing) at a revision, without a PDM vault: refuses a revision already
    released or not after the last one, and models with rebuild errors (an assembly's components included); stamps
    Revision, ReleaseDate and ApprovedBy on the model and drawing, adds the revision row to the drawing, saves both,
    exports the issue files into releases/<part number>/<revision>/ with a copy of the saved native files, and logs
    every file with its SHA-256 checksum (manifest.json there, and releases/release_log.csv for the history). Issued
    files are read-only, and no other tool writes in the releases folder. The export-control marking rule applies to
    every export. A release that fails is taken back, so it can be repeated. An assembly's components are not copied;
    release them first."""
    a = app()
    active = SW.active()
    model, ddoc = _documents(drawing)
    docs = [d for d in (model, ddoc) if d is not None]
    if not all(d.GetPathName() for d in docs):
        raise SwError("Save the model and drawing first (save_document); a release needs their files.")
    rev = revision.strip().upper()
    if not re.fullmatch(r"[A-Z0-9-]{1,8}", rev):
        raise SwError("A revision is letters, digits or '-', e.g. 'A', 'B', '01'.")
    for d in docs:
        _check_writable(d)
    part_no = _prop(model, _PART_NO_KEYS) or Path(model.GetPathName()).stem
    root = a.settings.releases
    log = root / "release_log.csv"
    safe = _folder_name(part_no)
    folder = root / safe / rev
    released = _check_revision(rev, part_no, _history(log, part_no), after)
    _check_folder(folder, part_no, rev)
    _check_log(log)
    exports = list(dict.fromkeys(exports))
    if "flat_dxf" in exports:
        from .tools_sheetmetal import _sheet_metal_feature

        if doc_kind(model) != "part":
            raise SwError("A flat_dxf export needs a sheet metal part, not an assembly.")
        _sheet_metal_feature(model)
        checked_marking(model)
    if ddoc is None and any(k in ("pdf", "dxf") for k in exports):
        raise SwError("pdf and dxf are made from the drawing; give drawing= (or release from the drawing), or leave them out.")
    for kind in exports:  # what an export would refuse
        if kind != "flat_dxf":
            export_marking(ddoc if kind in ("pdf", "dxf") else model, f".{kind}")
    for d in docs:
        if errs := _rebuild_errors(d):
            raise SwError(f"{Path(d.GetPathName()).name} has rebuild errors in {', '.join(errs)}; fix them before release.")

    date = dt.date.today().isoformat()
    stamp = {"Revision": rev, "ReleaseDate": date, "ApprovedBy": approved_by}
    out: dict[str, Any] = {"part_no": part_no, "revision": rev, "previous": released[-1] if released else None, "date": date}
    warnings: list[str] = []
    undo: list[tuple[str, Callable[[], None]]] = []  # what was done, and how to take it back
    saved: list[Any] = []
    before = set(folder.iterdir()) if folder.exists() else set()

    def save(doc: Any) -> None:
        if note := save_in_place(doc)[1]:
            warnings.append(note)
        saved.append(doc)

    try:
        SW.activate(model)
        used = {SW.cast(model.ConfigurationManager.ActiveConfiguration, "IConfiguration").Name}
        for v in _drawing_views(ddoc) if ddoc is not None else []:
            if v.ReferencedConfiguration and v.ReferencedDocument is not None and _same(SW.cast(v.ReferencedDocument, "IModelDoc2"), model):
                used.add(v.ReferencedConfiguration)
        undo.append((f"the stamp of {Path(model.GetPathName()).name}", _stamp(model, sorted(used), stamp)))
        save(model)
        if ddoc is not None:
            SW.activate(ddoc)
            undo.append((f"the stamp of {Path(ddoc.GetPathName()).name}", _stamp(ddoc, [], stamp)))
            out["revision_table"], take_back = _add_revision_row(ddoc, rev, description, approved_by, date)
            undo.append((f"revision row {rev} on {Path(ddoc.GetPathName()).name}", take_back))
            ddoc.ForceRebuild3(True)
            save(ddoc)
        folder.mkdir(parents=True, exist_ok=True)
        issued: list[Path] = []
        for kind in exports:
            target = folder / (f"{safe}_{rev}_FLAT.dxf" if kind == "flat_dxf" else f"{safe}_{rev}.{kind}")
            with a.releasing():
                if kind == "flat_dxf":
                    from .tools_sheetmetal import flat_pattern

                    SW.activate(model)
                    try:
                        made = flat_pattern(export=str(target))["exported"]
                    except SwError as err:
                        raise SwError(f"No flat blank for {part_no}: {err}") from None
                    got, files = {}, [Path(f["file"]) for f in made.get("files", [made])]  # one for each sheet metal body
                else:
                    SW.activate(ddoc if kind in ("pdf", "dxf") else model)
                    got, files = export(path=str(target), step_ap=step_ap), [target]
            if got.get("warning"):
                warnings.append(f"{target.name}: {got['warning']}")
            issued += files
        # a snapshot of the saved native files, so the release stays as issued when work goes on in the originals
        natives = []
        for d in docs:
            copy = folder / Path(d.GetPathName()).name
            copy.write_bytes(Path(d.GetPathName()).read_bytes())
            natives.append(copy)
        noted = description
        if released and _rev_key(rev) <= _rev_key(released[-1]):
            noted += f" [new revision scheme after {released[-1]}]"
        records = [{"part_no": part_no, "revision": rev, "date": date, "description": noted, "approved_by": approved_by,
                    "file": str(p), "sha256": _sha256(p)} for p in natives + issued]
        manifest = {"part_no": part_no, "revision": rev, "previous": out["previous"], "date": date, "description": noted,
                    "approved_by": approved_by, "files": [{"file": r["file"], "sha256": r["sha256"]} for r in records],
                    "audit": a.audit.head()}  # the audit log up to here: verify-audit --expect shows whether it is still all there
        (folder / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
        _write_log(log, records)
    except Exception as e:
        left = _take_back(undo, saved, folder, before)
        with contextlib.suppress(Exception):
            SW.activate(active)
        raise SwError(f"{_explain('release', e)} Nothing was released. " + (
            f"This could not be taken back: {', '.join(left)}." if left else "The revision stamp was taken back.")) from e
    for p in [*natives, *issued, folder / "manifest.json"]:
        with contextlib.suppress(OSError):
            p.chmod(stat.S_IREAD)
    SW.activate(active)
    out.update(folder=str(folder), files=[{"file": Path(r["file"]).name, "sha256": r["sha256"]} for r in records],
               log=str(log), history=released + [rev])
    if warnings:
        out["warnings"] = warnings
    return out
