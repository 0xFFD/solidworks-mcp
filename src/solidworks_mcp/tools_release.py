"""Release: a file-based revision workflow for when there is no PDM vault.

A release stamps the revision on the model and its drawing, adds the revision row to the drawing, exports the
neutral and viewing files into releases/<part number>/<revision>/, saves both documents, and records every file with
its SHA-256 checksum in a manifest and in the workspace's release log. A revision is released once: everything that
can be checked is checked before the documents are touched, they are not saved before the exports have succeeded, and
a release that fails later takes back what it did, so it can be repeated.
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
from collections.abc import Callable, Iterable, Iterator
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
    _listed,
    _loaded,
    _marking_levels,
    export,
    export_marking,
    marking,
    resolve_components,
    save_in_place,
    uses,
    write_property,
)
from .tools_features import feature_error

_LOG_FIELDS = ["part_no", "revision", "date", "description", "approved_by", "file", "sha256"]
_PART_NO_KEYS = ("PartNo", "PartNumber", "Part Number", "Number")
Undo = list[tuple[str, Callable[[], None]]]  # what a release has done, and how to take it back; noted before the step is made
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


def _prop(doc: Any, names: tuple[str, ...], configuration: str = "") -> str:
    """The first of these custom properties that has a value: one of the configuration's own, else one of the file's."""
    for level in dict.fromkeys((configuration, "")):
        cpm = SW.cast(doc.Extension.CustomPropertyManager(level), "ICustomPropertyManager")
        have = {n.lower(): n for n in cpm.GetNames() or ()} if cpm is not None else {}
        for n in names:
            if n.lower() in have:
                # a configuration's cached: working it out could leave that configuration active
                r = cpm.Get6(have[n.lower()], bool(level))
                if r[2] or r[1]:
                    return str(r[2] or r[1])
    return ""


def _same(a: Any, b: Any) -> bool:
    return (a.GetPathName() or a.GetTitle()).lower() == (b.GetPathName() or b.GetTitle()).lower()


def _name(doc: Any) -> str:
    return Path(doc.GetPathName() or doc.GetTitle()).name


def _active_configuration(model: Any) -> str:
    return SW.cast(model.ConfigurationManager.ActiveConfiguration, "IConfiguration").Name


def _parent_configuration(model: Any, name: str) -> str:
    """The configuration that a flat pattern view or a SpeedPak belongs to: SolidWorks derives one of its own for them."""
    cfg = SW.cast(model.GetConfigurationByName(name), "IConfiguration")
    parent = SW.cast(cfg.GetParent(), "IConfiguration") if cfg is not None else None
    if parent is not None and (cfg.Type in (SW.C.swConfiguration_SheetMetal, SW.C.swConfiguration_SpeedPak) or name == f"{parent.Name}SM-FLAT-PATTERN"):
        return parent.Name
    return name


def _views_show(ddoc: Any, model: Any) -> list[str]:
    """The configurations in which a drawing shows a model."""
    return list(dict.fromkeys(v.ReferencedConfiguration for v in _drawing_views(ddoc) if v.ReferencedConfiguration
                              and v.ReferencedDocument is not None and _same(SW.cast(v.ReferencedDocument, "IModelDoc2"), model)))


def _configuration_to_issue(model: Any, ddoc: Any) -> str:
    """The configuration whose files belong to the drawing: the one it shows. Of several it is the active one."""
    active = _parent_configuration(model, _active_configuration(model))
    shown = list(dict.fromkeys(_parent_configuration(model, c) for c in _views_show(ddoc, model))) if ddoc is not None else []
    if len(shown) == 1:
        return shown[0]
    if shown and active not in shown:
        raise SwError(f"{_name(ddoc)} shows the configurations {', '.join(shown)} of {_name(model)}, but {active} is active. Activate the one "
                      "whose files are to be issued (configurations action='activate' in the model), then release.")
    return active


@contextlib.contextmanager
def _showing(model: Any, configuration: str) -> Iterator[Callable[[], None]]:
    """The model with this configuration active, because the exports and most checks are made of the active one. Gives
    what puts the one back that was active, which is done at the end if not before."""
    was = _active_configuration(model)

    def show(name: str) -> None:
        if _active_configuration(model) != name and not model.ShowConfiguration2(name):
            raise SwError(f"SolidWorks did not switch {_name(model)} to configuration {name}.")

    try:
        show(configuration)
        yield lambda: show(was)
    except BaseException:
        with contextlib.suppress(Exception):
            show(was)
        raise
    show(was)


def _part_number(doc: Any, configuration: str | None = None) -> str:
    """The number a document is released under: of a part or assembly that of the configuration (default the active one)
    where it has its own, as in a family of dash numbers, else the file's; of a drawing that of the model it shows."""
    if doc_kind(doc) == "drawing":
        numbers = _numbers_shown(doc)
        if len(numbers) == 1:
            return numbers[0]
        configuration = ""
    elif configuration is None:
        configuration = _active_configuration(doc)
    return _prop(doc, _PART_NO_KEYS, configuration) or Path(doc.GetPathName() or doc.GetTitle()).stem


def _numbers_shown(ddoc: Any) -> list[str]:
    """The part numbers of the models, in the configurations, that a drawing shows."""
    return list(dict.fromkeys(_part_number(m, _parent_configuration(m, c)) for m in _drawing_models(ddoc) for c in _views_show(ddoc, m) or [_active_configuration(m)]))


def _family(doc: Any, part_no: str) -> list[str]:
    """The other part numbers in a file: those of configurations that have a number of their own."""
    if doc_kind(doc) == "drawing":
        return []
    numbers = {c: _part_number(doc, c) for c in doc.GetConfigurationNames() or ()}
    files = _part_number(doc, "")
    other = {n: None for n in numbers.values() if n not in (part_no, files)}
    # the file's number belongs to somebody when a configuration has none of its own, other than one derived for a flat pattern
    if files != part_no and any(n == files and _parent_configuration(doc, c) == c for c, n in numbers.items()):
        other[files] = None
    return list(other)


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


def _check_flat(model: Any) -> None:
    from .tools_sheetmetal import _sheet_metal_feature

    if doc_kind(model) != "part":
        raise SwError("A flat_dxf export needs a sheet metal part, not an assembly.")
    _sheet_metal_feature(model)


def _check_drawing_given(ddoc: Any) -> None:
    if ddoc is None:
        raise SwError("pdf and dxf are made from the drawing; give drawing= (or release from the drawing), or leave them out.")


def _native_markings(files: list[Path], model: Any) -> list[str]:
    """What is to be said of the markings of native files that are issued. No export shows all that is in them: a model
    file holds every configuration, and the files of a set include suppressed components, the base of a derived part and
    the other models of a drawing."""
    mark = marking(model)
    loaded = _loaded()
    other, unread = {}, []
    for f in files:
        doc = loaded.get(str(f).lower())
        if doc is None:
            unread.append(f.name)
        elif doc_kind(doc) != "drawing":  # which is judged by what its sheets show
            marks = {next((m for m in _marking_levels(doc, c) if m), "") for c in doc.GetConfigurationNames() or [None]}
            if marks - {mark}:
                other[f.name] = " and ".join(sorted(m or "unmarked" for m in marks))
    notes = []
    if unread:
        msg = f"The marking of {', '.join(unread)} could not be read, because the file is not loaded."
        if app().settings.require_marking:
            raise SwError(f"Export blocked: {msg} Open it with open_document, or take it out of the model: a suppressed component is issued with the others.")
        if mark or other:
            notes.append(msg)
    if other:
        notes.append(f"Native files are issued with markings that differ from {mark or 'the unmarked model'}: {_listed(other)}; "
                     "they hold all their configurations, so check the marking covers each.")
    return notes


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
    if not path.is_file():
        raise SwError(f"{path} is not there any more: it was moved, renamed or deleted while it was open. Put it back, or save the document where it belongs (save_document path=...), then release.")
    if doc.IsOpenedReadOnly() or not path.stat().st_mode & stat.S_IWRITE:
        raise SwError(f"{path.name} is read-only, so the revision cannot be stamped on it. Close it and open it with write access, then release.")


def _stamp(doc: Any, home: str, configurations: list[str], values: dict[str, str], undo: Undo) -> None:
    """Set properties of the file (home '') or of the configuration that has the part number, and of these configurations
    where they have a property of the same name, which would go before the file's in a title block."""
    manager = lambda level: SW.cast(doc.Extension.CustomPropertyManager(level), "ICustomPropertyManager")
    old: list[tuple[str, str, tuple[int, str] | None]] = []

    def restore() -> None:
        C, stayed = SW.C, []
        for level, name, was in reversed(old):
            if was is None:  # it is not there either when it could not be written
                ok = manager(level).Delete2(name) in (C.swCustomInfoDeleteResult_OK, C.swCustomInfoDeleteResult_NotPresent)
            else:
                ok = manager(level).Add3(name, *was, C.swCustomPropertyDeleteAndAdd) == C.swCustomInfoAddResult_AddedOrChanged
            if not ok:
                stayed.append(name)
        if stayed:
            raise SwError(f"{', '.join(stayed)} did not take the old value")

    undo.append((f"the stamp of {_name(doc)}", restore))
    for level in dict.fromkeys([home, *configurations]):
        cpm = manager(level)
        have = {n.lower() for n in cpm.GetNames() or ()}
        for name, value in values.items():
            if name.lower() in have:
                old.append((level, name, (cpm.GetType2(name), cpm.Get6(name, False)[1])))
            elif level == home:
                old.append((level, name, None))
            else:
                continue
            write_property(cpm, name, value)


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
    """The rows of the release log. A log that another program has saved in another form is refused: the rows that cannot
    be read would count as revisions that were never released."""
    if not log.exists():
        return []
    try:
        with log.open(newline="", encoding="utf-8-sig") as f:  # -sig: Excel puts a byte order mark in front
            reader = csv.DictReader(f)
            rows = [(reader.line_num, r) for r in reader if any(r.values())]
            names = reader.fieldnames
    except OSError as e:
        raise SwError(f"The release log {log} cannot be read ({e.strerror}). Close it if it is open in another program.") from None
    except UnicodeDecodeError:
        names, rows, wrong = [], [], "it is not saved as UTF-8"
    except csv.Error as e:
        names, rows, wrong = [], [], str(e)
    else:
        wrong = ""
        if names and (gone := [n for n in _LOG_FIELDS if n not in names]):
            wrong = f"line 1 does not name the column{'s' if len(gone) > 1 else ''} {', '.join(gone)}"
        elif cut := next((line for line, r in rows if None in r or not all(r[k] for k in ("part_no", "revision", "file", "sha256"))), None):
            wrong = f"line {cut} does not have the {len(names)} cells of line 1"
    if wrong:
        raise SwError(f"The release log {log} cannot be used: {wrong}. Another program, such as Excel, has saved it in another form. Put back "
                      "a copy as release wrote it: comma separated, in UTF-8. The manifest.json in each release's folder holds the same data.")
    return [r for _, r in rows]


def _rows_of(rows: list[dict], part_no: str) -> list[dict]:
    """The rows for a part, by the folder it is filed under: part numbers that differ only in punctuation or in upper
    and lower case share one."""
    key = _filed_as(part_no).casefold()
    return [r for r in rows if _filed_as(r.get("part_no")).casefold() == key]


def _history(log: Path, part_no: str) -> list[dict]:
    _folder_name(part_no)  # refuses a number that has no folder
    return _rows_of(_log_rows(log), part_no)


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


def _log_differs(rows: list[dict], manifest: dict) -> list[str]:
    """The columns of the log that do not say of a release what its manifest says."""
    def same(k: str, logged: str, noted: Any) -> bool:
        if k == "revision":
            return _rev_key(logged) == _rev_key(str(noted))  # Excel makes 1 of 01
        if k == "date" and not re.fullmatch(r"\d{4}-\d\d-\d\d", logged):
            return True  # and writes a date as the computer does
        return logged == noted

    return [k for k in _LOG_FIELDS[:5] if k in manifest and not all(same(k, r.get(k) or "", manifest[k]) for r in rows)]


def _check_release(root: Path, rows: list[dict]) -> dict:
    """Compare the files of one release with the checksums that its log rows and its manifest hold."""
    first = rows[0]
    folder = root.joinpath(*_issued_file(root, first).relative_to(root).parts[:2])
    names = [_issued_file(root, r).relative_to(folder).as_posix() for r in rows]
    files = {n: "missing" if not (p := folder / n).is_file() else "ok" if _sha256(p) == r.get("sha256") else "changed" for n, r in zip(names, rows)}
    manifest = _manifest(folder / "manifest.json")
    listed = sorted((Path(f.get("file", "")).name, f.get("sha256")) for f in manifest.get("files") or [])
    differs = _log_differs(rows, manifest)
    if listed != sorted((Path(n).name, r.get("sha256")) for n, r in zip(names, rows) if n != "manifest.json"):
        differs.append("file")
    if "manifest.json" not in files:  # an older release, whose log has no checksum of it: what differs was changed in one of the two
        files["manifest.json"] = "missing" if not (folder / "manifest.json").is_file() else "changed" if differs else "ok"
    known = {n.casefold() for n in files}
    extra = [n for p in _in_folder(folder) if p.is_file() and (n := p.relative_to(folder).as_posix()).casefold() not in known]
    out = {k: first.get(k) for k in ("part_no", "revision", "date", "approved_by", "description")}
    out.update(ok=not extra and not differs and set(files.values()) == {"ok"}, folder=str(folder), files=files)
    if extra:
        out["unlogged"] = extra
    if differs and files["manifest.json"] == "ok":
        out["log_differs"] = differs
    return out


def _in_folder(folder: Path) -> list[Path]:
    """What is in a release folder, without what SolidWorks and Windows leave there."""
    return [p for p in sorted(folder.rglob("*")) if not p.name.startswith("~$") and p.name.lower() not in ("thumbs.db", "desktop.ini")]


def check_releases(root: Path, part_no: str | None = None, revision: str | None = None) -> list[dict]:
    """Compare issued files with the release log: those of every release, of one part, or of one revision of it."""
    log = root / "release_log.csv"
    rows = _history(log, part_no) if part_no else _log_rows(log)
    if not rows:
        known = list(dict.fromkeys(r["part_no"] for r in _log_rows(log)))
        unlisted = [n for n in unlisted_releases(root) if not part_no or n.split("/")[0].casefold() == _filed_as(part_no).casefold()]
        raise SwError(f"{log} lists no release{f' of {part_no}' if part_no else ''}." + (f" Released parts: {', '.join(known[-50:])}." if known else "")
                      + (f" These folders look like releases, but the log does not list them: {', '.join(unlisted[-50:])}." if unlisted else ""))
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


def _released_as(digest: str, part_no: str, rows: list[dict], family: Callable[[], Iterable[str]] = tuple, file: str = "", shown: Iterable[str] = ()) -> dict:
    """What the release log says of a file with this checksum: released as it is, changed since its part was released,
    or never released. `family` looks up the other part numbers in the file: when it was released last under one of them,
    that says nothing of this one, and is told as file_released_as. `shown` are the part numbers on a drawing of several,
    which was released under one of them; its rows are known by its name `file`."""
    key = lambda n: _filed_as(n).casefold()
    # a copy that went out with an assembly is no release of the part itself
    rows = [r for r in rows if Path(r.get("file") or "").parent.name != _PACK]
    same = next((r for r in reversed([*rows, *_rows_of(rows, part_no)]) if r.get("sha256") == digest), None)  # its own rows are looked at first
    if same and (key(same["part_no"]) == key(part_no) or key(same["part_no"]) not in map(key, family())):
        out = {"state": "as released", "part_no": same["part_no"], "revision": same["revision"]}
        if (last := _rows_of(rows, same["part_no"])[-1]["revision"]) != same["revision"]:
            out["latest_revision"] = last
        return out
    numbers = set(map(key, shown))
    if last := next((r for r in reversed(rows) if key(r.get("part_no")) in numbers and Path(r.get("file") or "").name.casefold() == file.casefold()), None):
        part_no = last["part_no"]
    if released := _rows_of(rows, part_no):
        out = {"state": "changed since its release", "part_no": part_no, "revision": (last or released[-1])["revision"]}
    else:
        out = {"state": "not released", "part_no": part_no}
    if same:
        out["file_released_as"] = f"{same['part_no']} {same['revision']}"
    return out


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
    """A folder with a manifest holds an issued release, also when the log does not know it. Without one its files are
    what an interrupted release has left, and would be taken for part of the new one."""
    manifest = folder / "manifest.json"
    if not manifest.exists():
        if left := [p.relative_to(folder).as_posix() for p in _in_folder(folder)]:
            raise SwError(f"{folder} is not empty, although {part_no} {rev} is not released: it holds {', '.join(left[:10])}{' and more' if len(left) > 10 else ''}, "
                          "probably from a release that was interrupted. Move that folder away or delete it, then release.")
        return
    whose = _manifest(manifest).get("part_no")
    raise SwError(f"{folder} already holds an issued release{f' of {whose}' if whose else ''} that the release log does not list for {part_no}. "
                  "Put back the log that lists it, or move that folder away if it is no release.")


def _check_listed(root: Path, folder: Path, part_no: str) -> None:
    """Refuse a release after ones that the log does not know (any more): the order of the revisions cannot be checked."""
    other = [n for n in unlisted_releases(root) if (at := n.casefold().split("/"))[0] == folder.parent.name.casefold() and at[1] != folder.name.casefold()]
    if other:
        raise SwError(f"{root / 'release_log.csv'} does not list {', '.join(other)}, which look like releases of {part_no}, so it cannot be checked that this "
                      "revision follows them. Put back the log that lists them, or move these folders out of the releases folder if they are no releases.")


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


def _add_revision_row(doc: Any, rev: str, description: str, approved: str, date: str, undo: Undo) -> str:
    """Add the revision to the drawing's revision table, creating the table (top right of the active sheet) when there
    is none. A row that has the revision already is filled in instead of being repeated. Returns what was done."""
    from .tools_drawing import _add_revision, _revision_columns, _revision_feature, _table_template, drawing_table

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
        if not (_revision_feature(rt).Select2(False, 0) and doc.Extension.DeleteSelection2(0)):
            raise SwError("the revision table stayed")

    what = f"revision row {rev} on {_name(doc)}"
    if created:
        undo.append((what, remove_table))
    cols = _revision_columns(ta)
    texts = {cols[k]: v for k, v in (("description", description), ("date", date), ("approved", approved)) if k in cols and v}
    rows = ta.RowCount
    r = next((i for i in reversed(range(rows)) if "rev" in cols and (ta.Text2(i, cols["rev"], True) or "").strip().upper() == rev), None)
    if r is not None:
        was = {c: ta.Text2(r, c, True) for c in texts}

        def put_back() -> None:
            for c, v in was.items():
                ta.SetText(r, c, v)

        how = "updated"
    else:
        rid, r = _add_revision(rt, rev)

        def put_back() -> None:
            SW.activate(doc)
            if not rt.DeleteRevision(rid, True) or ta.RowCount != rows:
                raise SwError("the revision row stayed")

        how = "created" if created else "added"
    if not created:  # a new table goes with its rows
        undo.append((what, put_back))
    for c, v in texts.items():
        ta.SetText(r, c, v)
    return how


def _take_back(undo: Undo, saved: list[tuple[Any, str]], folder: Path, before: set[Path], running: Callable[[], bool]) -> list[str]:
    """Undo what a failed release did, last step first, save the documents again that it had saved, and delete the
    files it wrote, whatever has become of SolidWorks. Returns what stayed."""
    left = []
    for what, take_back in reversed(undo):
        if not running():  # what was not saved is gone with it; asking for a document would start a new SolidWorks
            break
        try:
            take_back()
        except Exception:  # noqa: BLE001 - whatever stops one step, the others are still worth taking
            left.append(what)
    if not running():
        left = []
    for doc, name in saved:
        try:
            if not running():
                raise SwError("SolidWorks is gone")
            SW.activate(doc)  # a drawing takes in what changed in its model when it becomes active, so before it is saved
            doc.ForceRebuild3(True)
            save_in_place(doc)
        except Exception:  # noqa: BLE001
            left.append(f"{name} as it was saved with the stamp")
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


def _document_status(doc: Any, rows: list[dict]) -> dict:
    """What the release log says of the file of an open document."""
    path, part_no = Path(doc.GetPathName()), _part_number(doc)
    if not doc.GetPathName():
        return {"state": "never saved"}
    if not path.is_file():
        return {"state": "its file is missing", "part_no": part_no}
    shown = _numbers_shown(doc) if doc_kind(doc) == "drawing" else []
    return _released_as(_sha256(path), part_no, rows, lambda: _family(doc, part_no), path.name, shown)


@tool(READ_ONLY)
def release_status(
    part_no: Annotated[str | None, Field(description="Part number whose issued files are checked, or '*' for every release.")] = None,
    revision: Annotated[str | None, Field(description="Only this revision, e.g. 'B' (of the active document's part when part_no is omitted).")] = None,
) -> dict:
    """What has been released, and whether the issued files are still what was issued. Without arguments: each part's
    latest revision from the release log, and whether the active document's file is the released one ('as released',
    with the revision), was saved since ('changed since its release'; file_released_as when that was the release of
    another dash number in the file) or was never released. With a part: its issued files are compared with the SHA-256
    checksums in the release log and the manifest: 'ok', 'changed' or 'missing'; 'unlogged' names files that were put
    into the folder later, 'log_differs' columns of the log that no longer say what the manifest says."""
    root = app().settings.releases
    rows = _log_rows(root / "release_log.csv")
    if revision and not part_no:
        doc = _active_document()
        if doc is None:
            raise SwError("Give the part number with the revision; no document is open to take it from.")
        part_no = _document_status(doc, rows).get("part_no") or _part_number(doc)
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
        out["active"] = {"document": path or doc.GetTitle(), **_document_status(doc, rows)}
        if path and doc.GetSaveFlag():
            out["active"]["unsaved_changes"] = True
    return out


def _files_used(documents: list[str]) -> list[Path]:
    """The documents and every file they use, once each, provided that they can be issued as a set."""
    out: dict[str, Path] = {}
    for f in [Path(d) for d in documents] + [f for d in documents for f in uses(d)]:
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
    refs = lambda copy: [f for f in uses(copy, all_levels=False) if "^" not in f.name and f.parent != folder]
    left = {f for copy in copies for f in refs(copy) if not SW.app.ReplaceReferencedDocument(str(copy), str(f), str(folder / f.name))}
    # Read back what can be: for a file that is loaded SolidWorks answers with the loaded one, whatever the copy says.
    left |= {f for copy in copies for f in refs(copy) if SW.app.GetOpenDocumentByName(str(f)) is None}
    if left:
        raise SwError(f"The copies in {folder.name} would still use {', '.join(sorted(map(str, left)))}. Release with components='check' or 'ignore' instead.")
    return copies


def _component_status(asm: Any, rows: list[dict]) -> list[dict]:
    """What the release log says of the file of every part and sub-assembly in an assembly, with its checksum. A file of
    which several dash numbers are used has a row for each."""
    resolve_components(asm)
    out: dict[tuple[str, str], dict] = {}
    digests: dict[str, str] = {}
    seen: set[tuple[str, str]] = set()
    for c in SW.cast_all(SW.assembly(asm).GetComponents(False) or [], "IComponent2"):
        path, cfg = c.GetPathName(), c.ReferencedConfiguration or ""
        key = path.lower()
        # one that is suppressed does not go out, one without its file is reported with the rebuild errors
        if c.IsVirtual or (key, cfg) in seen or c.GetSuppression2() == SW.C.swComponentSuppressed or not Path(path).is_file():
            continue
        seen.add((key, cfg))
        m = SW.cast(c.GetModelDoc2(), "IModelDoc2")
        part_no = _part_number(m, _parent_configuration(m, cfg)) if m is not None else Path(path).stem
        if (key, part_no) in out:
            continue
        if key not in digests:
            digests[key] = _sha256(Path(path))
        own = m is not None and part_no != _part_number(m, "")
        family = lambda m=m, part_no=part_no: _family(m, part_no) if m is not None else []
        row = {"file": path, **({"configuration": cfg} if own else {}), **_released_as(digests[key], part_no, rows, family), "sha256": digests[key]}
        if m is not None and m.GetSaveFlag():
            row["unsaved_changes"] = True
        out[key, part_no] = row
    return sorted(out.values(), key=lambda r: r["file"].lower())


def _component_list(parts: list[dict]) -> dict[str, str]:
    """The components for the result, a line each: {'plate.sldprt': 'PLT-1 B', 'bolt.sldprt': 'not released'}."""
    said = {"as released": "{part_no} {revision}", "not released": "not released"}
    files = {p["file"].lower() for p in parts}
    names = [Path(f).name for f in files]
    paths = [p["file"].lower() for p in parts]

    def label(p: dict) -> str:
        text = Path(p["file"]).name if names.count(Path(p["file"]).name.lower()) == 1 else p["file"]
        return f"{text} ({p.get('configuration') or p['part_no']})" if paths.count(p["file"].lower()) > 1 else text

    return {label(p): said.get(p["state"], "changed since {part_no} {revision}").format(**p) + (
        f" (the file was released as {p['file_released_as']})" if p.get("file_released_as") else "") for p in parts}


def _check_components(parts: list[dict]) -> None:
    """A file that was released last under another of its dash numbers is an issued file too: to refuse it would leave no
    way to release an assembly that uses two of them. _component_notes tells it."""
    wrong = [f"{Path(p['file']).name} ({p['part_no']}) " + (f"was saved again after its release {p['revision']}" if p["state"].startswith("changed") else "is not released")
             for p in parts if p["state"] != "as released" and not (p["state"].startswith("changed") and p.get("file_released_as"))]
    if wrong:
        raise SwError(f"Not every component is as it was released: {'; '.join(wrong)}. Release them first, or use components='pack' "
                      "to issue the files as they are with the assembly.")


def _component_notes(parts: list[dict]) -> list[str]:
    notes = [f"{Path(p['file']).name} is at revision {p['revision']}, but {p['latest_revision']} has been released since." for p in parts if p.get("latest_revision")]
    notes += [f"{Path(p['file']).name} was released again as {p['file_released_as']} after {p['part_no']} {p['revision']}. Whether that changed {p['part_no']} "
              "as well the checksum of the file cannot show: compare it with the issued files if in doubt."
              for p in parts if p.get("file_released_as") and p["state"].startswith("changed")]
    if unsaved := [Path(p["file"]).name for p in parts if p.get("unsaved_changes")]:
        notes.append(f"SolidWorks holds unsaved changes of {', '.join(dict.fromkeys(unsaved))} (a rebuild alone counts as one). The exports show the components as "
                     "they are in SolidWorks, and the checksums belong to the files. If it was more than a rebuild, save them, or throw the changes away by closing "
                     "every document that uses them (this assembly and its drawing too) without saving and opening them again.")
    return notes


@tool(WRITES, changes=lambda a: not a["dry_run"])
def release(
    revision: Annotated[str, Field(min_length=1, max_length=8, description="The revision being released, e.g. 'A', 'B', '01'; it must come after the last release of the part.")],
    description: Annotated[str, Field(min_length=1, description="What changed (the revision block's description), e.g. 'INITIAL RELEASE' or 'ECO-1042: HOLE 2X Ø6.6 WAS Ø6.4'.")],
    approved_by: Annotated[str, Field(min_length=1, description="Who approved the release (initials or name), for the revision block and the log.")],
    drawing: Annotated[str | None, Field(description="The drawing (.slddrw) to release with the active part or assembly, which it must show; default the active document if it is a drawing (of one model).")] = None,
    exports: Annotated[list[Literal["step", "pdf", "dxf", "x_t", "stl", "flat_dxf"]], Field(description=(
        "Files to issue: step, x_t and stl from the model (in the configuration the drawing shows), pdf and dxf from the "
        "drawing, flat_dxf (the flat blank with bend lines) from a sheet metal part."))] = ["step", "pdf"],  # noqa: B006
    step_ap: Annotated[Literal["auto", "203", "214", "242"], Field(description="STEP protocol for the step export.")] = "auto",
    after: Annotated[str | None, Field(description=(
        "The part's last released revision, to confirm that this one follows it although it does not sort after it: a new "
        "revision scheme, such as A after the preliminary P1. The log's description notes it."))] = None,
    components: Annotated[Literal["ignore", "check", "pack"], Field(description=(
        "The files an assembly is made of. check: refuse unless every part and sub-assembly file is exactly as it was released "
        "at some revision (by checksum; one that is no longer the latest is named in warnings), and record their revisions in "
        f"the manifest. pack: record them as they are, and issue a set in {_PACK}/ that opens by itself: copies of the model, "
        "the drawing and every file they use, suppressed components included, which refer to each other."))] = "ignore",
    dry_run: Annotated[bool, Field(description="Only check: change and write nothing, and list everything that stands in the way of this release.")] = False,
) -> dict:
    """Release a part or assembly (and its drawing) at a revision, without a PDM vault: refuses a revision already
    released or not after the last one, and models with rebuild errors (an assembly's components included); stamps
    Revision, ReleaseDate and ApprovedBy on the model and drawing, adds the revision row to the drawing, exports the
    issue files into releases/<part number>/<revision>/, saves both documents and adds a copy of these native files, and
    logs every file with its SHA-256 checksum (manifest.json there, and releases/release_log.csv for the history). Issued
    files are read-only, and no other tool writes in the releases folder. The model files are those of the configuration
    the drawing shows (the active one without a drawing, or when it shows several), and a dash number is released under
    the PartNo of its configuration, which then carries the stamp. The export-control marking rule applies to every file.
    A release that fails is taken back, so it can be repeated. For an assembly release the components
    first and pass components='check'. dry_run=true returns {ready, problems: [...]} without touching anything."""
    model, ddoc = _documents(drawing)
    rev = revision.strip().upper()
    if not re.fullmatch(r"[A-Z0-9-]{1,8}", rev):
        raise SwError("A revision is letters, digits or '-', e.g. 'A', 'B', '01'.")
    problems: list[str] = []
    try:
        configuration = _configuration_to_issue(model, ddoc)
    except SwError as e:
        if not dry_run:
            raise
        problems.append(str(e))
        configuration = _active_configuration(model)
    with _showing(model, configuration) as put_back:
        return _release(model, ddoc, configuration, put_back, problems, rev, description, approved_by, list(dict.fromkeys(exports)), step_ap, after,
                        components, dry_run)


def _release(model: Any, ddoc: Any, configuration: str, put_back: Callable[[], None], problems: list[str], rev: str, description: str, approved_by: str,
             exports: list[str], step_ap: str, after: str | None, components: str, dry_run: bool) -> dict:
    """The release, or its dry run, with the configuration to issue active in the model until `put_back` is called."""
    a = app()
    active = SW.active()
    docs = [d for d in (model, ddoc) if d is not None]
    unchanged = [_name(d) for d in docs if not d.GetSaveFlag()]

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
    have_files = all(d.GetPathName() for d in docs)
    part_no = _part_number(model, configuration)
    root = a.settings.releases
    log = root / "release_log.csv"
    released: list[str] = []
    safe, rows = need(_folder_name, part_no), need(_log_rows, log)
    if safe:
        folder = root / safe / rev
        history = _rows_of(rows or [], part_no)
        if rows is not None:
            released = need(_check_revision, rev, part_no, history, after) or []
            need(_check_listed, root, folder, part_no)
        if rev not in {r["revision"] for r in history}:
            need(_check_folder, folder, part_no, rev)
    need(_check_log, log, not dry_run)
    asked = len(problems)
    if "flat_dxf" in exports:
        need(_check_flat, model)
    if {"pdf", "dxf"} & {*exports}:
        need(_check_drawing_given, ddoc)
    # The native files are issued whatever the exports are, and what holds for them holds for every export of the document.
    marked = [note for d in docs for note in (need(export_marking, d, Path(d.GetPathName()).suffix.lower()) or ("", []))[1]]
    files = (need(_files_used, [d.GetPathName() for d in docs]) or [] if components == "pack" else [Path(model.GetPathName())]) if have_files else []
    marked += need(_native_markings, files, model) or []
    exportable = len(problems) == asked
    parts = _component_status(model, rows) if components != "ignore" and doc_kind(model) == "assembly" and rows is not None else []
    if components == "check":
        need(_check_components, parts)
    for d in docs:
        need(_check_rebuild, d, not dry_run)
    notes = [*_renumbered(model, part_no, rows or []), *_component_notes(parts)]
    if dry_run:
        notes = [*marked, *notes]
        if stale := [_name(d) for d in docs if SW.cast(d.Extension, "IModelDocExtension").NeedsRebuild2]:
            notes.append(f"{', '.join(stale)} needs a rebuild, which a release makes: call rebuild first, because errors may show only then.")
        if step_ap == "242" and "step" in exports and exportable:
            if a.settings.read_only:
                notes.append("Whether STEP AP242 can be published was not tried: the server runs in read-only mode.")
            else:
                SW.activate(model)
                need(_check_ap242, model)
                SW.activate(active)
        out = {"ready": not problems, "problems": list(dict.fromkeys(problems)), "part_no": part_no, "configuration": configuration, "revision": rev,
               "previous": released[-1] if released else None}
        if parts:
            out["components"] = _component_list(parts)
        if notes:
            out["warnings"] = notes
        return out

    date = dt.date.today().isoformat()
    stamp = {"Revision": rev, "ReleaseDate": date, "ApprovedBy": approved_by}
    out: dict[str, Any] = {"part_no": part_no, "configuration": configuration, "revision": rev, "previous": released[-1] if released else None, "date": date}
    warnings: list[str] = notes
    # All that taking the release back needs is looked up now: when SolidWorks closes, its documents do not answer any more.
    session, paths = SW.session(), [Path(d.GetPathName()) for d in docs]
    undo: Undo = []
    saved: list[tuple[Any, str]] = []
    before = set(folder.rglob("*"))
    running = lambda: SW.session() is session

    try:
        SW.activate(model)
        # With several dash numbers in the file the stamp goes to the one that is released, or it would show on the others.
        home = configuration if part_no != _part_number(model, "") and _family(model, part_no) else ""
        shown = [c for c in dict.fromkeys([configuration, *(_views_show(ddoc, model) if ddoc is not None else [])]) if _part_number(model, c) == part_no]
        _stamp(model, home, shown, stamp, undo)
        if ddoc is not None:
            SW.activate(ddoc)
            _stamp(ddoc, "", [], stamp, undo)
            out["revision_table"] = _add_revision_row(ddoc, rev, description, approved_by, date, undo)
            ddoc.ForceRebuild3(True)
        # The exports are made of the documents as they are in SolidWorks, before these are saved: when one fails, the files are untouched.
        folder.mkdir(parents=True, exist_ok=True)
        issued: list[Path] = []
        about: dict[Path, dict] = {}  # what is to be known of an issued file besides its checksum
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
                    got, made_files = {}, [Path(f["file"]) for f in made.get("files", [made])]  # one for each sheet metal body
                else:
                    SW.activate(ddoc if kind in ("pdf", "dxf") else model)
                    # an STL stays on the model's origin, whatever the user's option is
                    got, made_files = export(path=str(target), step_ap=step_ap, mesh={"keep_position": True} if kind == "stl" else None), [target]
            warnings += [f"{target.name}: {got[k]}" for k in ("warning", "note") if got.get(k)]
            about[target] = {k: got[k] for k in ("step_protocol", "solids") if k in got}
            issued += made_files
        put_back()
        for d, path in zip(docs, paths):
            SW.activate(d)
            if note := save_in_place(d)[1]:
                warnings.append(note)
            saved.append((d, path.name))
        # a snapshot of the saved native files, so the release stays as issued when work goes on in the originals
        natives = []
        for path in paths:
            copy = folder / path.name
            copy.write_bytes(path.read_bytes())
            natives.append(copy)
        packed = _pack([str(p) for p in paths], folder / _PACK) if components == "pack" else []
        noted = description
        if released and _rev_key(rev) <= _rev_key(released[-1]):
            noted += f" [new revision scheme after {released[-1]}]"
        row = {"part_no": part_no, "revision": rev, "date": date, "description": noted, "approved_by": approved_by}
        records = [{**row, "file": str(p), "sha256": _sha256(p)} for p in natives + issued + packed]
        manifest = {"part_no": part_no, "configuration": configuration, "revision": rev, "previous": out["previous"], "date": date, "description": noted,
                    "approved_by": approved_by, "files": [{"file": r["file"], "sha256": r["sha256"], **about.get(Path(r["file"]), {})} for r in records],
                    **({"components": parts} if parts else {}),
                    "audit": a.audit.head()}  # the audit log up to here: verify-audit shows whether it is still all there
        listed = folder / "manifest.json"
        listed.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
        _write_log(log, [*records, {**row, "file": str(listed), "sha256": _sha256(listed)}])
    except Exception as e:
        what = _explain("release", e, running())
        left = _take_back(undo, saved, folder, before, running)
        if alive := running():
            with contextlib.suppress(Exception):
                put_back()
                SW.activate(active)
        said = [what, "Nothing was released."]
        if left:
            said.append(f"This could not be taken back: {', '.join(left)}.")
        elif alive:
            said.append("The revision stamp was taken back.")
        if not saved:
            said.append("The files of the documents had not been saved yet, so they are as they were.")
            if alive and unchanged:
                said.append(f"If SolidWorks now shows unsaved changes of {' and '.join(unchanged)}, that is the rebuild and the stamp that was taken back.")
        elif left:
            said.append("A release of the same revision stamps the documents anew, so it can be repeated.")
        else:
            said.append(f"{' and '.join(n for _, n in saved)} had been saved with the stamp and saved again without it, which gives a new checksum.")
        raise SwError(" ".join(said)) from e
    for p in [*natives, *issued, *packed, listed]:
        with contextlib.suppress(OSError):
            p.chmod(stat.S_IREAD)
    with contextlib.suppress(Exception):  # it is released: an error from here on would say otherwise
        SW.activate(active)
    out.update(folder=str(folder), files=[{k: Path(v).name if k == "file" else v for k, v in f.items()} for f in manifest["files"][:len(natives + issued)]],
               log=str(log), history=released + [rev])
    if packed:  # their checksums are in the log and the manifest
        out[_PACK] = sorted(p.name for p in packed)
    if parts:
        out["components"] = _component_list(parts)
    warnings += [note for note in marked if not any(note in w for w in warnings)]  # of the files, when no export has said it
    if warnings:
        out["warnings"] = warnings
    return out


def _renumbered(model: Any, part_no: str, rows: list[dict]) -> list[str]:
    """A part that was released under the number of its file before its configurations had numbers starts a new history."""
    was = _part_number(model, "")
    before = [r for r in _rows_of(rows, was) if Path(r["file"]).name.casefold() == _name(model).casefold()]
    if was == part_no or not before or _rows_of(rows, part_no):
        return []
    return [f"{_name(model)} has been released as {was} ({', '.join(dict.fromkeys(r['revision'] for r in before))}). {part_no}, the number of the configuration "
            "that is released now, starts a history of its own."]
