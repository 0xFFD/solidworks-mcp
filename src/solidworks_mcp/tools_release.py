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
import shutil
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from . import geometry as g
from .com import SW, const_name, doc_kind
from .errors import SwError
from .registry import READ_ONLY, WRITES, _explain, app, tool
from .tools_doc import (
    _drawing_models,
    _drawing_views,
    _export_step,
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
_PACK = "assembly_files"  # the folder in a release for an assembly with every file it uses; not a name a revision can have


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


def _check_saved(docs: list[Any]) -> None:
    if not all(d.GetPathName() for d in docs):
        raise SwError("Save the model and drawing first (save_document); a release needs their files.")


def _check_exports(model: Any, drawing: Any, exports: list[str], pack: bool = False) -> list[str]:
    """Refuse what an export would refuse. Returns what the exports will warn of."""
    if "flat_dxf" in exports:
        from .tools_sheetmetal import _sheet_metal_feature

        if doc_kind(model) != "part":
            raise SwError("A flat_dxf export needs a sheet metal part, not an assembly.")
        _sheet_metal_feature(model)
        checked_marking(model)
    if drawing is None and any(k in ("pdf", "dxf") for k in exports):
        raise SwError("pdf and dxf are made from the drawing; give drawing= (or release from the drawing), or leave them out.")
    kinds = [k for k in exports if k != "flat_dxf"] + (["sldasm"] if pack else [])  # the files of an assembly go out with it like a STEP of it
    said = [export_marking(drawing if k in ("pdf", "dxf") else model, f".{k}")[1] for k in kinds]
    return list(dict.fromkeys(note for notes in said for note in notes))


def _check_rebuild(doc: Any, rebuild: bool) -> None:
    if errs := _rebuild_errors(doc, rebuild):
        raise SwError(f"{Path(doc.GetPathName() or doc.GetTitle()).name} has rebuild errors in {', '.join(errs)}; fix them before release.")


def _check_ap242(model: Any) -> None:
    """Whether STEP AP242 can be published here. SolidWorks tells only when it is done, so it is, into a folder that is
    deleted at once."""
    with tempfile.TemporaryDirectory(prefix="solidworks-mcp-", ignore_cleanup_errors=True) as folder:
        _export_step(model, SW.cast(model.Extension, "IModelDocExtension"), Path(folder) / "check.step", "242")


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


def _rebuild_errors(doc: Any, rebuild: bool = True) -> list[str]:
    """Rebuild a document and name what fails in it, and in the parts and sub-assemblies of an assembly. Without
    `rebuild` it is taken as it is: a rebuild leaves the document and all its components with unsaved changes."""
    if doc_kind(doc) == "assembly":
        resolve_components(doc)
    if rebuild:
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


def _filed_as(part_no: str | None) -> str:
    return re.sub(r"[^\w.-]+", "_", part_no or "").strip(".")


def _folder_name(part_no: str) -> str:
    """The folder a part number is filed under."""
    name = _filed_as(part_no)
    if not name.strip("_-"):
        raise SwError(f"The part number '{part_no}' gives no folder name; set PartNo with custom_properties.")
    return name


def _log_rows(log: Path) -> list[dict]:
    if not log.exists():
        return []
    with log.open(newline="", encoding="utf-8-sig") as f:  # -sig: Excel puts a byte order mark in front
        return list(csv.DictReader(f))


def _history(log: Path, part_no: str) -> list[dict]:
    """The log's rows for a part, by the folder it is filed under: part numbers that differ only in punctuation or
    in upper and lower case share one."""
    key = _folder_name(part_no).casefold()
    return [r for r in _log_rows(log) if _filed_as(r.get("part_no")).casefold() == key]


def _issued_file(root: Path, row: dict) -> Path:
    """Where a file of the log is in the releases folder: the log has the full path of the day, which no longer fits
    once the workspace was moved or copied."""
    parts, safe = Path(row.get("file") or "").parts, _filed_as(row.get("part_no")) or "_"
    at = next((i for i in range(len(parts) - 1) if (parts[i].casefold(), parts[i + 1].casefold()) == ("releases", safe.casefold())), None)
    if at is None or ".." in parts:
        return root / safe / (row.get("revision") or "_") / (parts[-1] if parts else "_")
    return root.joinpath(*parts[at + 1:])


def _manifest(path: Path) -> dict:
    """The manifest of a release, {} when it cannot be read."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _check_release(root: Path, rows: list[dict]) -> dict:
    """Compare the files of one release with the checksums that its log rows and its manifest hold."""
    first = rows[0]
    folder = root.joinpath(*_issued_file(root, first).relative_to(root).parts[:2])
    names = [_issued_file(root, r).relative_to(folder).as_posix() for r in rows]
    files = {n: "missing" if not (p := folder / n).is_file() else "ok" if _sha256(p) == r.get("sha256") else "changed" for n, r in zip(names, rows)}
    manifest = folder / "manifest.json"
    if not manifest.is_file():
        files["manifest.json"] = "missing"
    else:
        listed = sorted((Path(f.get("file", "")).name, f.get("sha256")) for f in _manifest(manifest).get("files") or [])
        files["manifest.json"] = "ok" if listed == sorted((Path(n).name, r.get("sha256")) for n, r in zip(names, rows)) else "changed"
    known = {n.casefold() for n in files}
    extra = [n for p in sorted(folder.rglob("*")) if p.is_file() and (n := p.relative_to(folder).as_posix()).casefold() not in known
             and not p.name.startswith("~$") and p.name.lower() not in ("thumbs.db", "desktop.ini")]  # left by SolidWorks and Windows
    out = {k: first.get(k) for k in ("part_no", "revision", "date", "approved_by", "description")}
    out.update(ok=not extra and set(files.values()) == {"ok"}, folder=str(folder), files=files)
    if extra:
        out["unlogged"] = extra
    return out


def check_releases(root: Path, part_no: str | None = None, revision: str | None = None) -> list[dict]:
    """Compare issued files with the release log: those of every release, of one part, or of one revision of it."""
    log = root / "release_log.csv"
    rows = _history(log, part_no) if part_no else _log_rows(log)
    if not rows:
        known = list(dict.fromkeys(r.get("part_no") for r in _log_rows(log)))
        raise SwError(f"{log} lists no release{f' of {part_no}' if part_no else ''}." + (f" Released parts: {', '.join(map(str, known[-50:]))}." if known else ""))
    found: dict[tuple, list[dict]] = {}
    for r in rows:
        found.setdefault((_filed_as(r.get("part_no")).casefold(), r.get("revision")), []).append(r)
    if revision is not None:
        have = [rev for _, rev in found]
        found = {k: v for k, v in found.items() if (k[1] or "").upper() == revision.strip().upper()}
        if not found:
            raise SwError(f"{part_no} has no release {revision}; released: {', '.join(map(str, have))}.")
    return [_check_release(root, r) for r in found.values()]


def _manifests(root: Path) -> list[Path]:
    return sorted(root.glob("*/*/manifest.json"))


def unlisted_releases(root: Path) -> list[str]:
    """Release folders that the log does not know, as part/revision: rows were taken out of it, or the folder was put there."""
    logged = {tuple(p.casefold() for p in _issued_file(root, r).relative_to(root).parts[:2]) for r in _log_rows(root / "release_log.csv")}
    return [f"{m.parent.parent.name}/{m.parent.name}" for m in _manifests(root) if (m.parent.parent.name.casefold(), m.parent.name.casefold()) not in logged]


def audit_heads(root: Path) -> tuple[dict[str, dict], list[str]]:
    """The audit log's last record at the time of each release, by the release, and the manifests that cannot be read.
    A release made without an audit log has noted none."""
    heads, unread = {}, []
    for m in _manifests(root):
        name, data = f"{m.parent.parent.name}/{m.parent.name}", _manifest(m)
        if not data:
            unread.append(name)
        elif isinstance(data.get("audit"), dict):
            heads[name] = data["audit"]
    return heads, unread


def _released_as(digest: str, part_no: str, rows: list[dict]) -> dict:
    """What the release log says of a file with this checksum: released as it is, changed since its part was released,
    or never released."""
    # a copy that went out with an assembly is no release of the part itself
    rows = [r for r in rows if Path(r.get("file") or "").parent.name != _PACK]
    of = lambda r: [x["revision"] for x in rows if _filed_as(x.get("part_no")).casefold() == _filed_as(r.get("part_no")).casefold()]
    same = next((r for r in reversed(rows) if r.get("sha256") == digest), None)
    if same:
        out = {"state": "as released", "part_no": same["part_no"], "revision": same["revision"]}
        if (last := of(same)[-1]) != same["revision"]:
            out["latest_revision"] = last
        return out
    if revisions := of({"part_no": part_no}):
        return {"state": "changed since its release", "part_no": part_no, "revision": revisions[-1]}
    return {"state": "not released", "part_no": part_no}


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


def _check_log(log: Path, make_folder: bool = True) -> None:
    try:
        if make_folder:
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
    for p in sorted(folder.rglob("*"), reverse=True):  # what is in a folder before the folder
        if p not in before:
            try:
                if p.is_dir():
                    p.rmdir()
                else:
                    p.chmod(stat.S_IWRITE)  # Windows does not delete a read-only file
                    p.unlink()
            except OSError:
                left.append(str(p))
    for d in (folder, folder.parent):
        with contextlib.suppress(OSError):  # not empty: it held something before
            d.rmdir()
    return left


def _active_document() -> Any:
    """The active document, None without one: SolidWorks is not started to look for it."""
    launch, SW.launch = SW.launch, False
    try:
        return SW.cast(SW.app.ActiveDoc, "IModelDoc2")
    except SwError:
        return None
    finally:
        SW.launch = launch


def _part_number(doc: Any) -> str:
    """The number a document is released under; that of the model for a drawing."""
    if doc_kind(doc) == "drawing" and len(shown := _drawing_models(doc)) == 1:
        doc = shown[0]
    return _prop(doc, _PART_NO_KEYS) or Path(doc.GetPathName() or doc.GetTitle()).stem


@tool(READ_ONLY)
def release_status(
    part_no: Annotated[str | None, Field(description="Part number whose issued files are checked, or '*' for every release.")] = None,
    revision: Annotated[str | None, Field(description="Only this revision, e.g. 'B' (of the active document's part when part_no is omitted).")] = None,
) -> dict:
    """What has been released, and whether the issued files are still what was issued. Without arguments: each part's
    latest revision from the release log, and whether the active document's file is the released one ('as released',
    with the revision), was saved since ('changed since its release') or was never released. With a part: its issued
    files are compared with the SHA-256 checksums in the release log and the manifest: 'ok', 'changed' or 'missing';
    'unlogged' names files that were put into the folder later."""
    root = app().settings.releases
    rows = _log_rows(root / "release_log.csv")
    if revision and not part_no:
        doc = _active_document()
        if doc is None:
            raise SwError("Give the part number with the revision; no document is open to take it from.")
        part_no = _part_number(doc)
    if part_no:
        checked = check_releases(root, None if part_no.strip() == "*" else part_no, revision)
        out: dict[str, Any] = {"ok": all(r["ok"] for r in checked), "releases": checked}
        if part_no.strip() == "*" and (unlisted := unlisted_releases(root)):
            out.update(ok=False, not_in_log=unlisted)
        return out
    parts: dict[str, dict] = {}
    for r in rows:
        was = parts.pop(_filed_as(r.get("part_no")).casefold(), {"revisions": []})  # taken out: the last one released comes last
        revisions = was["revisions"] if r["revision"] in was["revisions"] else [*was["revisions"], r["revision"]]
        parts[_filed_as(r.get("part_no")).casefold()] = {k: r.get(k) for k in ("part_no", "revision", "date", "approved_by", "description")} | {"revisions": revisions}
    out = {"log": str(root / "release_log.csv"), "parts": list(parts.values())}
    if unlisted := unlisted_releases(root):
        out["not_in_log"] = unlisted
    doc = _active_document()
    if doc is not None:
        path = doc.GetPathName()
        out["active"] = {"document": path or doc.GetTitle(), **(_released_as(_sha256(Path(path)), _part_number(doc), rows) if path else {"state": "never saved"})}
        if path and doc.GetSaveFlag():
            out["active"]["unsaved_changes"] = True
    return out


def _uses(path: str | Path, all_levels: bool = True) -> list[Path]:
    """The files that a document file refers to. A component kept inside an assembly is among them, as Part1^Top in a
    temporary folder."""
    found = SW.app.GetDocumentDependencies2(str(path), all_levels, False, False) or ()  # name, path, name, path, ...
    return [Path(f) for f in found[1::2]]


def _files_used(documents: list[str]) -> list[Path]:
    """The documents and every file they use, once each, provided that they can be issued as a set."""
    out: dict[str, Path] = {}
    for f in [Path(d) for d in documents] + [f for d in documents for f in _uses(d)]:
        if "^" in f.name:
            if f.suffix.lower() == ".sldasm":  # what it says about its parts cannot be changed from outside: they would be opened from where they are now
                raise SwError(f"The sub-assembly {f.stem.partition('^')[0]} is kept inside {f.stem.partition('^')[2]}, so its parts cannot be issued as a set. "
                              "Save it to its own file first (subassembly action='save_out').")
        elif (other := out.setdefault(f.name.lower(), f)) != f:
            raise SwError(f"{other} and {f} have the same name, so they cannot be issued in one folder; rename one of them.")
    if gone := [str(f) for f in out.values() if not f.is_file()]:
        raise SwError(f"The set would not be complete: {', '.join(gone)} cannot be found.")
    return list(out.values())


def _pack(documents: list[str], folder: Path) -> list[Path]:
    """Copy documents with every file they use into a folder and make the copies refer to each other, so that the set
    opens without the originals. (SolidWorks gives no access to its own Pack and Go from another process.)"""
    folder.mkdir()
    copies = [Path(shutil.copyfile(f, folder / f.name)) for f in _files_used(documents)]
    refs = lambda copy: [f for f in _uses(copy, all_levels=False) if "^" not in f.name and f.parent != folder]
    left = {f for copy in copies for f in refs(copy) if not SW.app.ReplaceReferencedDocument(str(copy), str(f), str(folder / f.name))}
    # Read back what can be: for a file that is loaded SolidWorks answers with the loaded one, whatever the copy says.
    left |= {f for copy in copies for f in refs(copy) if SW.app.GetOpenDocumentByName(str(f)) is None}
    if left:
        raise SwError(f"The copies in {folder.name} would still use {', '.join(sorted(map(str, left)))}. Release with components='check' or 'ignore' instead.")
    return copies


def _component_status(asm: Any, rows: list[dict]) -> list[dict]:
    """What the release log says of the file of every part and sub-assembly in an assembly, with its checksum."""
    resolve_components(asm)
    out: dict[str, dict] = {}
    for c in SW.cast_all(SW.assembly(asm).GetComponents(False) or [], "IComponent2"):
        path = c.GetPathName()
        # one that is suppressed does not go out, one without its file is reported with the rebuild errors
        if c.IsVirtual or path.lower() in out or c.GetSuppression2() == SW.C.swComponentSuppressed or not Path(path).is_file():
            continue
        m, digest = SW.cast(c.GetModelDoc2(), "IModelDoc2"), _sha256(Path(path))
        row = {"file": path, **_released_as(digest, _part_number(m) if m is not None else Path(path).stem, rows), "sha256": digest}
        if m is not None and m.GetSaveFlag():
            row["unsaved_changes"] = True
        out[path.lower()] = row
    return sorted(out.values(), key=lambda r: r["file"].lower())


def _component_list(parts: list[dict]) -> dict[str, str]:
    """The components for the result, a line each: {'plate.sldprt': 'PLT-1 B', 'bolt.sldprt': 'not released'}."""
    said = {"as released": "{part_no} {revision}", "not released": "not released"}
    names = [Path(p["file"]).name.lower() for p in parts]
    return {Path(p["file"]).name if names.count(Path(p["file"]).name.lower()) == 1 else p["file"]:
            said.get(p["state"], "changed since {part_no} {revision}").format(**p) for p in parts}


def _check_components(parts: list[dict]) -> None:
    wrong = [f"{Path(p['file']).name} ({p['part_no']}) " + (f"was saved again after its release {p['revision']}" if p["state"].startswith("changed") else "is not released")
             for p in parts if p["state"] != "as released"]
    if wrong:
        raise SwError(f"Not every component is as it was released: {'; '.join(wrong)}. Release them first, or use components='pack' "
                      "to issue the files as they are with the assembly.")


def _component_notes(parts: list[dict]) -> list[str]:
    notes = [f"{Path(p['file']).name} is at revision {p['revision']}, but {p['latest_revision']} has been released since." for p in parts if p.get("latest_revision")]
    if unsaved := [Path(p["file"]).name for p in parts if p.get("unsaved_changes")]:
        notes.append(f"SolidWorks holds unsaved changes of {', '.join(unsaved)} (a rebuild alone counts as one). The exports show the components as "
                     "they are in SolidWorks, and the checksums belong to the files: save them, or close and reopen them, if it was more than a rebuild.")
    return notes


@tool(WRITES, changes=lambda a: not a["dry_run"])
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
    components: Annotated[Literal["ignore", "check", "pack"], Field(description=(
        "The files an assembly is made of. check: refuse unless every part and sub-assembly file is exactly as it was last "
        "released (by checksum), and record their revisions in the manifest. pack: record them as they are, and issue a set in "
        f"{_PACK}/ that opens by itself: copies of the model, the drawing and every file they use, which refer to each other."))] = "ignore",
    dry_run: Annotated[bool, Field(description="Only check: change and write nothing, and list everything that stands in the way of this release.")] = False,
) -> dict:
    """Release a part or assembly (and its drawing) at a revision, without a PDM vault: refuses a revision already
    released or not after the last one, and models with rebuild errors (an assembly's components included); stamps
    Revision, ReleaseDate and ApprovedBy on the model and drawing, adds the revision row to the drawing, saves both,
    exports the issue files into releases/<part number>/<revision>/ with a copy of the saved native files, and logs
    every file with its SHA-256 checksum (manifest.json there, and releases/release_log.csv for the history). Issued
    files are read-only, and no other tool writes in the releases folder. The export-control marking rule applies to
    every export. A release that fails is taken back, so it can be repeated. For an assembly release the components
    first and pass components='check'. dry_run=true returns {ready, problems: [...]} without touching anything."""
    a = app()
    active = SW.active()
    model, ddoc = _documents(drawing)
    docs = [d for d in (model, ddoc) if d is not None]
    rev = revision.strip().upper()
    if not re.fullmatch(r"[A-Z0-9-]{1,8}", rev):
        raise SwError("A revision is letters, digits or '-', e.g. 'A', 'B', '01'.")
    problems: list[str] = []

    def need(check: Callable[..., Any], *args: Any) -> Any:
        """Make a check: what it finds stops the release, or is noted in a dry run."""
        try:
            return check(*args)
        except SwError as e:
            if not dry_run:
                raise
            problems.append(str(e))
            return None

    need(_check_saved, docs)
    for d in docs:
        if d.GetPathName():
            need(_check_writable, d)
    part_no = _prop(model, _PART_NO_KEYS) or Path(model.GetPathName() or model.GetTitle()).stem
    root = a.settings.releases
    log = root / "release_log.csv"
    released: list[str] = []
    if safe := need(_folder_name, part_no):
        folder = root / safe / rev
        released = need(_check_revision, rev, part_no, _history(log, part_no), after) or []
        need(_check_folder, folder, part_no, rev)
    need(_check_log, log, not dry_run)
    exports = list(dict.fromkeys(exports))
    marked = need(_check_exports, model, ddoc, exports, components == "pack")
    parts = _component_status(model, _log_rows(log)) if components != "ignore" and doc_kind(model) == "assembly" else []
    if components == "check":
        need(_check_components, parts)
    elif components == "pack" and all(d.GetPathName() for d in docs):
        need(_files_used, [d.GetPathName() for d in docs])
    for d in docs:
        need(_check_rebuild, d, not dry_run)
    if dry_run:
        notes = [*(marked or []), *_component_notes(parts)]
        if stale := [Path(d.GetPathName() or d.GetTitle()).name for d in docs if SW.cast(d.Extension, "IModelDocExtension").NeedsRebuild2]:
            notes.append(f"{', '.join(stale)} needs a rebuild, which a release makes: call rebuild first, because errors may show only then.")
        if step_ap == "242" and "step" in exports and marked is not None:
            if a.settings.read_only:
                notes.append("Whether STEP AP242 can be published was not tried: the server runs in read-only mode.")
            else:
                SW.activate(model)
                need(_check_ap242, model)
                SW.activate(active)
        out = {"ready": not problems, "problems": list(dict.fromkeys(problems)), "part_no": part_no, "revision": rev, "previous": released[-1] if released else None}
        if parts:
            out["components"] = _component_list(parts)
        if notes:
            out["warnings"] = notes
        return out

    date = dt.date.today().isoformat()
    stamp = {"Revision": rev, "ReleaseDate": date, "ApprovedBy": approved_by}
    out: dict[str, Any] = {"part_no": part_no, "revision": rev, "previous": released[-1] if released else None, "date": date}
    warnings: list[str] = _component_notes(parts)
    undo: list[tuple[str, Callable[[], None]]] = []  # what was done, and how to take it back
    saved: list[Any] = []
    before = set(folder.rglob("*"))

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
        packed = _pack([d.GetPathName() for d in docs], folder / _PACK) if components == "pack" else []
        noted = description
        if released and _rev_key(rev) <= _rev_key(released[-1]):
            noted += f" [new revision scheme after {released[-1]}]"
        records = [{"part_no": part_no, "revision": rev, "date": date, "description": noted, "approved_by": approved_by,
                    "file": str(p), "sha256": _sha256(p)} for p in natives + issued + packed]
        manifest = {"part_no": part_no, "revision": rev, "previous": out["previous"], "date": date, "description": noted,
                    "approved_by": approved_by, "files": [{"file": r["file"], "sha256": r["sha256"]} for r in records],
                    **({"components": parts} if parts else {}),
                    "audit": a.audit.head()}  # the audit log up to here: verify-audit shows whether it is still all there
        (folder / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
        _write_log(log, records)
    except Exception as e:
        left = _take_back(undo, saved, folder, before)
        with contextlib.suppress(Exception):
            SW.activate(active)
        raise SwError(f"{_explain('release', e)} Nothing was released. " + (
            f"This could not be taken back: {', '.join(left)}." if left else "The revision stamp was taken back.")) from e
    for p in [*natives, *issued, *packed, folder / "manifest.json"]:
        with contextlib.suppress(OSError):
            p.chmod(stat.S_IREAD)
    SW.activate(active)
    out.update(folder=str(folder), files=[{"file": Path(r["file"]).name, "sha256": r["sha256"]} for r in records[:len(natives + issued)]],
               log=str(log), history=released + [rev])
    if packed:  # their checksums are in the log and the manifest
        out[_PACK] = sorted(p.name for p in packed)
    if parts:
        out["components"] = _component_list(parts)
    warnings += [note for note in marked if not any(note in w for w in warnings)]  # of the packed files, when no export has said it
    if warnings:
        out["warnings"] = warnings
    return out
