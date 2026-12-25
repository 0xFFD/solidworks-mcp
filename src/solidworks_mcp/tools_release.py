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
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from itertools import groupby
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from . import geometry as g
from . import pmi, whereused
from .com import SW, const_name, doc_kind
from .errors import SwError
from .registry import READ_ONLY, WRITES, _explain, app, tool
from .tools_doc import (
    _active_configuration,
    _drawing_models,
    _drawing_views,
    _export_step,
    _listed,
    _loaded,
    _missing_note,
    _parent_configuration,
    export,
    export_marking,
    marking,
    model_frame,
    open_document,
    outside_note,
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


_REV_LETTERS = "ABCDEFGHJKLMNPRTUVWY"  # ASME Y14.35 leaves out I, O, Q, S, X and Z, which are read as other characters


def _next_rev(rev: str) -> str | None:
    """The revision that would follow this one: its last run of digits counts up and keeps its width (09, 10), its last
    letters go on by ASME Y14.35 (H, J; Y, AA). None when that cannot be told."""
    m = re.fullmatch(r"(.*?)([A-Z]+|\d+)", rev.upper())
    if m is None:
        return "A" if rev == "-" else None
    head, run = m.groups()
    if run.isdigit():
        out = head + str(int(run) + 1).zfill(len(run))
    else:
        letters = list(run)
        for i in reversed(range(len(letters))):
            after = next((c for c in _REV_LETTERS if c > letters[i]), None)
            letters[i] = after or "A"
            if after:
                break
        else:
            letters.insert(0, "A")
        out = head + "".join(letters)
    return out if len(out) <= 8 else None


def _first_rev(like: str) -> str:
    """The first revision in the scheme of another one: A, 1, 01, P1."""
    m = re.fullmatch(r"([A-Z]*)(\d+)", like)
    return m[1] + "1".zfill(len(m[2])) if m else "A"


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


def _show(model: Any, configuration: str) -> None:
    if _active_configuration(model) != configuration and not model.ShowConfiguration2(configuration):
        raise SwError(f"SolidWorks did not switch {_name(model)} to configuration {configuration}.")


@contextlib.contextmanager
def _showing(model: Any, configuration: str) -> Iterator[Callable[[], None]]:
    """The model with this configuration active, because the exports and most checks are made of the active one. Gives
    what puts the one back that was active, which is done at the end if not before."""
    was = _active_configuration(model)
    try:
        _show(model, configuration)
        yield lambda: _show(model, was)
    except BaseException:
        with contextlib.suppress(Exception):
            _show(model, was)
        raise
    _show(model, was)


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
        ddoc = _loaded_file(app().path(drawing, must_exist=True, suffixes=(".slddrw",)))
        if ddoc is None:
            raise SwError(f"Open the drawing first (open_document path='{drawing}').")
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


def _loaded_files(disk: whereused.Disk) -> dict[str, Any]:
    """The loaded documents by the file (see whereused.key) that they are of. SolidWorks knows a document only by the path it
    was opened with: one that came through a mapped drive or a junction it neither finds nor closes by the file's real path."""
    return {whereused.key(disk.real(p)): d for p, d in _loaded().items()}


def _loaded_file(path: str | Path) -> Any:
    """The loaded document of a file, None when there is none."""
    disk = _disk()
    return _loaded_files(disk).get(whereused.key(disk.real(path)))


def _check_saved(docs: list[Any]) -> None:
    if not all(d.GetPathName() for d in docs):
        raise SwError("Save the model and drawing first (save_document); a release needs their files.")


def _check_flat(model: Any) -> None:
    from .tools_sheetmetal import _sheet_metal_feature

    if doc_kind(model) != "part":
        raise SwError("A flat_dxf export needs a sheet metal part, not an assembly.")
    _sheet_metal_feature(model)


def _check_folded(model: Any) -> None:
    from .tools_sheetmetal import unfolded_note

    if left := unfolded_note(model):
        raise SwError(left)


def _check_drawing_given(ddoc: Any, known: str | None) -> None:
    if ddoc is None:
        raise SwError("pdf and dxf are made from the drawing; give drawing= (or release from the drawing), or leave them out." + (f" {known}" if known else ""))


def _drawing_known(model: Any, part_no: str, rows: list[dict]) -> str | None:
    """What to say of the drawing of a model that is released without one: that beside it, one that is open and shows nothing
    else, or the one its last release has. None when there is none of them."""
    if not (path := model.GetPathName()):
        return None
    name = _name(model)
    then = f"make {name} active again and pass drawing="
    if beside := _drawings_beside(path, part_no)[0]:
        return f"{beside[0].name} beside {name} shows it: open it (open_document), {then}'{beside[0]}'."
    for file, d in _loaded().items():
        if doc_kind(d) == "drawing" and Path(file).is_file() and len(shown := _drawing_models(d)) == 1 and _same(shown[0], model):  # one of several models can be that of a larger assembly
            return f"{_name(d)} is open and shows {name}: {then}'{d.GetPathName()}'."
    if issued := _drawing_issued(rows, part_no):
        return (f"{part_no} {_rows_of(rows, part_no)[-1]['revision']} was issued with {issued}: open it (open_document), {then} its path. If {name} has no drawing any more, "
                "release it without pdf and dxf; parts that go out with it and have a drawing are then released by themselves first, each with its drawing=.")
    return None


def _drawing_issued(rows: list[dict], part_no: str) -> str | None:
    """The name of the drawing that the last release of a part number has."""
    if not (own := _rows_of(rows, part_no)):
        return None
    return next((p.name for r in own if r["revision"] == own[-1]["revision"] and (p := Path(r["file"])).suffix.lower() == ".slddrw" and p.parent.name != _PACK), None)


def _native_markings(files: list[Path], model: Any) -> list[str]:
    """What is to be said of the markings of native files that are issued. No export shows all that is in them: a model
    file holds every configuration, and the files of a set include suppressed components, the base of a derived part and
    the other models of a drawing."""
    mark, disk = marking(model), _disk()
    loaded = _loaded_files(disk)
    other, unread, bare = {}, [], []
    for f in files:
        doc = loaded.get(whereused.key(disk.real(f)))
        if doc is None:
            unread.append(f.name)
        elif doc_kind(doc) != "drawing":  # which is judged by what its sheets show
            # nobody marks what SolidWorks derives for a flat pattern or a SpeedPak: it goes by the configuration it belongs to
            own = dict.fromkeys(_parent_configuration(doc, c) for c in doc.GetConfigurationNames() or ())
            of = {c: marking(doc, c) for c in own or [None]}
            if {*of.values()} - {mark}:
                other[f.name] = " and ".join(sorted({m or "unmarked" for m in of.values()}))
            if without := [c for c, m in of.items() if not m]:
                if mark or not _same(doc, model):  # that the model itself has none at all is said already
                    bare.append(f.name if len(without) == len(of) else f"{f.name} ({', '.join(without)})")
    notes = []
    unknown = f"The marking of {', '.join(unread)} could not be read, because the file is not loaded." if unread else ""
    if app().settings.require_marking and (unread or bare):
        say = [f"{unknown} Open it with open_document, or take it out of the model: a suppressed component is issued with the others."] if unread else []
        if bare:
            say.append(f"{', '.join(bare)} would be issued without a '{app().settings.marking_property}' custom property. Set it with custom_properties, in the file or in each of its configurations.")
        raise SwError(f"Export blocked: {' '.join(say)}")
    if unknown and (mark or other):
        notes.append(unknown)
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
    found |= dict.fromkeys(f"{f.Name} ({err})" for f in g.tree_features(doc) if f.Name not in listed and (err := feature_error(f)))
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


def _releases_of_drawing(name: str, rows: list[dict]) -> list[dict]:
    """The rows of the log for a drawing file, whichever part number it was released with."""
    return [r for r in rows if Path(r["file"]).name.casefold() == name.casefold() and Path(r["file"]).parent.name != _PACK]


def _releases_of_shown(ddoc: Any, rows: list[dict]) -> list[dict]:
    """The rows of the log for an open drawing, with the part numbers that it shows: a drawing in another folder can have the same name."""
    named = _releases_of_drawing(_name(ddoc), rows)
    shown = {_filed_as(n).casefold() for n in _numbers_shown(ddoc)} if named else set()
    return [r for r in named if _filed_as(r["part_no"]).casefold() in shown]


def _check_on_drawing(ddoc: Any, part_no: str, rev: str, description: str, approved_by: str, date: str, rows: list[dict], after: str | None) -> list[str]:
    """A drawing has one revision block for every part number on it. Refuse a revision that would set it back behind the one
    it went out with under another number, or write over a row that was issued. The same revision with the same description
    is its row once more: that of the next dash number in one go, or of a release that is repeated. Returns what is to be
    said of the block all the same."""
    key, name = lambda n: _filed_as(n).casefold(), _name(ddoc)
    if issued := _releases_of_shown(ddoc, rows):
        last = issued[-1]
        if key(last["part_no"]) != key(part_no):
            at, text = last["revision"], re.sub(r" \[new revision scheme after [^]]*\]$", "", last.get("description") or "")
            following = f" ('{n}')" if (n := _next_rev(at)) else ""
            if after is None and _rev_key(rev) < _rev_key(at) or rev != at and rev in {r["revision"] for r in issued}:
                raise SwError(f"{name} went out with {last['part_no']} {at}, and has one revision block for all its part numbers: with {part_no} {rev} it would go back. "
                              f"Release {part_no} at a revision after {at}{following}.")
            if rev == at and text != description:
                raise SwError(f"{name} went out with {last['part_no']} {at}, '{text}'. With {part_no} {rev} that row of its revision block would be written over. "
                              f"Give {part_no} the next revision{following}, or the same description if nothing else changed on the drawing.")
    rt = _revision_block(SW.drawing(ddoc))[1]
    if rt is None:
        return []
    from .tools_drawing import _revision_columns

    r = _row_to_fill(name, rt, rev)
    if r is None:
        if after is None and (at := _last_in_block(rt)) and _rev_key(rev) < _rev_key(at):
            following = f" ('{n}')" if (n := _next_rev(at)) else ""
            return [f"With {part_no} {rev} the revision block of {name} goes back from {at} to {rev}, and so does the drawing's Revision. "
                    f"Release a revision after {at}{following} instead, unless {rev} begins a new revision scheme."]
        return []
    if was := next((i for i in issued if i["revision"] == rev and key(i["part_no"]) != key(part_no)), None):
        ta = SW.cast(rt, "ITableAnnotation")
        cols = _revision_columns(ta)
        there = [(v.strip(), (ta.Text2(r, cols[k], False) or "").strip()) for k, v in (("date", date), ("approved", approved_by)) if k in cols]
        if kept := [text for v, text in there if text and text != v]:
            return [f"Row {rev} of the revision block of {name} keeps {', '.join(kept)}, of {was['part_no']} {rev}. The drawing's properties ReleaseDate and ApprovedBy become "
                    f"those of {part_no}, so a title block that shows them differs from the row."]
    return []


def _revisions_in_block(rt: Any) -> list[tuple[int, str]]:
    """The rows of a revision table with the revision that each names, in the order in which they were added."""
    from .tools_drawing import _revision_columns

    ta = SW.cast(rt, "ITableAnnotation")
    cols = _revision_columns(ta)
    if "rev" not in cols:
        return []
    # The ids count up in the order in which the revisions were added, wherever their rows stand: a block can grow upwards. The title and the
    # headers have none (0). CurrentRevision is no help: it counts letters by the number of rows, whatever these say.
    added = [i for n, i in sorted((rt.GetIdForRowNumber(i), i) for i in range(ta.RowCount)) if n]
    return [(i, (ta.Text2(i, cols["rev"], False) or "").strip()) for i in added]  # hidden rows and columns count nowhere else either


def _last_in_block(rt: Any) -> str | None:
    """The last revision in a revision table, None without one. A row that no release could be called, or that holds a word
    (DRAFT, INITIAL) in place of a revision, is passed over."""
    said = [text.upper() for _, text in _revisions_in_block(rt)]
    return next((r for r in reversed(said) if re.fullmatch(r"[A-Z0-9-]{1,8}", r) and not re.search("[A-Z]{3}", r)), None)


def _row_to_fill(name: str, rt: Any, rev: str) -> int | None:
    """The row that a revision has in a drawing's revision table already, which a release fills in, None without one. Only the
    last revision's: the rows before it were issued with the revisions that they name."""
    added = _revisions_in_block(rt)
    r = next((i for i, text in reversed(added) if text.upper() == rev), None)
    if r is not None and r != added[-1][0]:
        last = added[-1][1]
        raise SwError(f"The revision block of {name} has {last} as its last revision, and a row for {rev} before it, which a release of {rev} would write over. "
                      f"Release a revision after {last}, or take the rows out of the block that were never issued.")
    return r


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


def _revision_block(drw: Any) -> tuple[Any, Any]:
    """(sheet, revision table) of a drawing, the active sheet's before those of the others; (active sheet, None) without one."""
    active = SW.cast(drw.GetCurrentSheet(), "ISheet")
    sheets = [active] + [SW.cast(drw.Sheet(n), "ISheet") for n in drw.GetSheetNames() or [] if n != active.GetName()]
    return next(((s, SW.cast(t, "IRevisionTableAnnotation")) for s in sheets if (t := s.RevisionTable) is not None), (active, None))


def _revision_notes(doc: Any, added: bool) -> list[str]:
    """What is to be said of the revision block of a drawing, as drawing_table does: what it has no column for and, when a row
    has been `added`, what the block covers now."""
    from .tools_drawing import _fixed_things, _not_in_block, _overlap, _table_box, _view_things

    drw = SW.drawing(doc)
    sheet, rt = _revision_block(drw)
    if rt is None:  # the one that a release makes has them all
        return []
    ta = SW.cast(rt, "ITableAnnotation")
    notes = _not_in_block(ta, ("rev", "description", "date", "approved"), f"The revision block of {_name(doc)}")
    if added:
        on, active = sheet.GetName(), SW.cast(drw.GetCurrentSheet(), "ISheet").GetName()
        try:
            if on != active:  # views, notes and tables are those of the active sheet
                drw.ActivateSheet(on)
            box = _table_box(ta)
            if box and (hit := [n for n, b in _view_things(drw) + _fixed_things(drw, table=ta) if _overlap(box, b)]):
                notes.append(f"With the new row the revision block of {_name(doc)} overlaps {', '.join(dict.fromkeys(hit))}; move the view with edit_view.")
        except Exception:  # noqa: BLE001 - no reason to stop a release; whatever comes next fails by itself when SolidWorks is gone
            notes.append(f"Whether the revision block of {_name(doc)} covers something could not be checked; look at the drawing.")
        finally:
            if on != active:
                drw.ActivateSheet(active)
    return notes


def _add_revision_row(doc: Any, rev: str, description: str, approved: str, date: str, undo: Undo, issued: bool = False) -> str:
    """Add the revision to the drawing's revision table, creating the table (top right of the active sheet) when there
    is none. A row that has the revision already is filled in instead of being repeated; of one that was `issued` with
    another part number only the empty cells are. Returns what was done."""
    from .tools_drawing import _add_revision, _revision_columns, _revision_feature, _table_template, drawing_table

    drw = SW.drawing(doc)
    rt = _revision_block(drw)[1]
    created = rt is None
    if created:
        drawing_table(kind="revision")
        rt = _revision_block(drw)[1]
        if rt is None:
            raise SwError(f"Could not add a revision table ({_table_template('standard revision block.sldrevtbt')}).")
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
    rows, r = ta.RowCount, _row_to_fill(_name(doc), rt, rev)
    if r is not None:
        was = {c: ta.Text2(r, c, False) for c in texts}
        if issued:
            texts = {c: v for c, v in texts.items() if not (was[c] or "").strip()}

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
    where_used: Annotated[str | None, Field(description=(
        "Instead of all that: where a part, assembly or drawing file is used, before it is changed. Its path, file name or part number, e.g. 'BRK-1001.SLDPRT'."))] = None,
) -> dict:
    """What has been released, and whether the issued files are still what was issued. Without arguments: each part's
    latest revision from the release log, and whether the active document's file is the released one ('as released',
    with the revision), was saved since ('changed since its release'; file_released_as when that was the release of
    another dash number in the file) or was never released. With a part: its issued files are compared with the SHA-256
    checksums in the release log and the manifest: 'ok', 'changed' or 'missing'; 'unlogged' names files that were put
    into the folder later, 'log_differs' columns of the log that no longer say what the manifest says.
    where_used lists the assemblies, drawings and derived parts in the allowed folders that use a file (used_in, directly
    or through others), and the released assemblies that hold a revision of it (released_in). Files are read as they were
    saved, without opening them; what could not be told is said. by_name: the file it names is gone and one of the same
    name lies beside it. ambiguous: both are there, as in a copied folder."""
    root = app().settings.releases
    rows = _log_rows(root / "release_log.csv")
    if where_used:
        if part_no or revision:
            raise SwError("where_used goes alone, without part_no and revision.")
        return _where_used(where_used, rows)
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


_REFERENCES: whereused.Cache = {}  # what was read of the files, while they do not change
_MOST = 3000  # files read in one call, at about 4 ms each


def _disk() -> whereused.Disk:
    s = app().settings
    return whereused.Disk([*s.roots, s.workspace, *s.extra_roots])


def _references(path: Path, docs: dict[str, Any]) -> whereused.References | None:
    """The files that a document file refers to, None when SolidWorks lists none for an assembly or a drawing: it is
    empty, or cannot be read. The list does not say what a sub-assembly kept inside the file uses; that is looked for in
    the list of all levels, and in the tree when the assembly is open. `docs` are the loaded documents by their file."""
    files = [f for f in uses(path, all_levels=False)]
    doc = docs.get(whereused.key(path))
    if doc is not None:  # it uses what is loaded, and SolidWorks holds one document of a file name
        here = {Path(p).name.casefold(): Path(p) for d in docs.values() if (p := d.GetPathName())}
        files = [here.get(f.name.casefold(), f) for f in files]
    kept = [f for f in files if "^" in f.name and f.suffix.lower() == ".sldasm"]
    own = tuple(f for f in files if "^" not in f.name)
    if not files:
        return whereused.References() if path.suffix.lower() == ".sldprt" else None
    if not kept:
        return whereused.References(own)
    names = tuple(f.stem.partition("^")[0] for f in kept)
    if doc is not None:
        tree = SW.cast_all(SW.assembly(doc).GetComponents(False) or [], "IComponent2")
        inside = {Path(c.GetPathName()) for c in tree if not c.IsVirtual and "^" in c.Name2.rpartition("/")[0]}
        return whereused.References(own, tuple(sorted(inside)), names)
    known = {whereused.key(f) for f in own} | {whereused.key(f) for part in own for f in uses(part)}
    inside = [f for f in uses(path) if "^" not in f.name and whereused.key(f) not in known]
    return whereused.References(own, tuple(inside), names, told=bool(inside))


def _where_used(what: str, rows: list[dict]) -> dict:
    a, disk = app(), _disk()
    issued = a.settings.releases.resolve()
    # a folder that is there twice, by a link inside the workspace, is looked at once
    files = list({whereused.key(p): p for p in map(disk.real, whereused.find(a.settings.roots, skip=[issued]))}.values())
    docs = _loaded_files(disk)
    target, numbers = _file_meant(what, files, rows, docs)
    known, left = whereused.read(files, lambda f: _references(f, docs), _REFERENCES, docs, _MOST)
    here = a.settings.workspace.resolve()
    short = lambda p: str(p.relative_to(here)) if here in p.parents else str(p)
    out: dict[str, Any] = {"file": short(target), "used_in": [{**u, "file": short(u["file"])} for u in whereused.users(target, known, disk, docs)],
                           "released_in": _released_in(target, numbers, rows, disk), "scanned": len(known)}
    if silent := [short(f) for f, refs in known.items() if refs is None]:
        out["without_references"] = silent
    if unsure := {short(f): list(refs.kept) for f, refs in known.items() if refs is not None and not refs.told}:
        out["not_looked_into"] = unsure
    if left:
        out["left_out"] = left
    if other := _without_list(issued):
        out["released_without_component_list"] = other
    notes = []
    if any(u.get("ambiguous") for u in out["used_in"]):
        notes.append("ambiguous: these name a file elsewhere, while their own folder has one of the same name, as after a folder was copied. Which of the two SolidWorks takes "
                     "depends on how they are opened. Open them (open_document) and ask again: of what is open it is known.")
    if silent:
        notes.append("without_references: assemblies and drawings for which SolidWorks lists no file. They are empty or cannot be read, so whether they use this file is not known.")
    if unsure:
        notes.append("not_looked_into: these assemblies keep sub-assemblies inside the file, and SolidWorks does not list what those use. Open the assembly (open_document) and "
                     "ask again, or save the sub-assembly to its own file (subassembly action='save_out').")
    if left:
        notes.append(f"{left} files were not read in this call. Ask again to go on: what was read is remembered.")
    if other:
        notes.append("released_without_component_list: these assemblies were released without components='check', 'pack' or 'release', so what they hold is not recorded.")
    notes.append(f"Only files in the allowed folders were looked at ({', '.join(map(str, a.settings.roots))}), as they were last saved.")
    return {**out, "notes": notes}


def _file_meant(what: str, files: list[Path], rows: list[dict], docs: dict[str, Any]) -> tuple[Path, set[str]]:
    """The file that a path, a file name or a part number means, and the part numbers it was released under. `docs` are the
    loaded documents by their file."""
    text = what.strip().strip('"').strip()
    given = Path(text)
    names = lambda f: {_filed_as(r["part_no"]).casefold() for r in rows if Path(r["file"]).name.casefold() == f.name.casefold() and Path(r["file"]).parent.name != _PACK}
    if given.suffix.lower() in whereused.KINDS:
        hits = [f for f in files if f.name.casefold() == given.name.casefold()]
        if given.parent != Path(".") or not hits:
            path = app().path(text, must_exist=True)
            return path, names(path)
    else:
        key = _filed_as(text).casefold()
        # the copies in a packed set are filed under the number of the assembly
        issued = {p.name.casefold() for r in _rows_of(rows, text) if (p := Path(r["file"])).suffix.lower() in (".sldprt", ".sldasm") and p.parent.name != _PACK}
        numbered = {k for k, d in docs.items() if d.GetPathName() and doc_kind(d) != "drawing" and _filed_as(_part_number(d)).casefold() == key}
        hits = [f for f in files if f.name.casefold() in issued or whereused.key(f) in numbered] or [
            f for f in files if f.suffix.lower() != ".slddrw" and _filed_as(f.stem).casefold() == key]
        if not hits:
            raise SwError(f"No file for '{text}' was found: it is not in the release log, no open document has that part number, and no model in the allowed folders has "
                          "that name. Give the file, e.g. where_used='bracket.sldprt'.")
    if len(hits) > 1:
        raise SwError(f"'{text}' means several files: {', '.join(map(str, hits[:10]))}. Give the path of one.")
    return hits[0], names(hits[0]) | ({_filed_as(text).casefold()} if given.suffix.lower() not in whereused.KINDS else set())


def _released_in(target: Path, numbers: set[str], rows: list[dict], disk: whereused.Disk) -> list[dict]:
    """The released assemblies whose manifest names a file, by one of its part numbers (its name may have changed since) or
    by its place: the last release of each that holds it, and the earlier ones. One that holds several dash numbers of the
    file has a row for each. A drawing is filed under the number of its part too, but no assembly holds it."""
    out: dict[tuple[str, str], dict] = {}
    last = lambda part_no: next((r["revision"] for r in reversed(_rows_of(rows, part_no))), None)
    for data in sorted(map(_manifest, _manifests(app().settings.releases)), key=lambda m: _released_at(m, rows)):
        for c in data.get("components") or []:
            if not isinstance(c, dict) or Path(c.get("file") or "").suffix.lower() != target.suffix.lower():
                continue
            held, part_no, rev = _filed_as(c.get("part_no")).casefold(), data.get("part_no") or "", data.get("revision")
            if held not in numbers and whereused.key(disk.real(c["file"])) != whereused.key(target):
                continue
            row = {"part_no": part_no, "revision": rev, "holds": " ".join(filter(None, (c.get("part_no"), c.get("revision"))))}
            if c.get("state") != "as released":
                row["state"] = c.get("state")
            if c.get("revision") and (newer := last(c["part_no"])) != c["revision"]:
                row["now_at"] = newer
            if (after := last(part_no)) != rev:  # a later release of the assembly does not hold it, or does not say so
                row["last_release"] = after
            name = _filed_as(part_no).casefold(), held
            was = out.pop(name, {})
            if earlier := was.get("earlier", []) + ([was["revision"]] if was else []):
                row["earlier"] = earlier
            out[name] = {k: v for k, v in row.items() if v is not None}
    return list(out.values())


def _released_at(manifest: dict, rows: list[dict]) -> int:
    """Where a release stands in the log, which is written in the order of the releases."""
    part, rev = _filed_as(manifest.get("part_no")).casefold(), manifest.get("revision")
    return next((i for i, r in enumerate(rows) if r["revision"] == rev and _filed_as(r["part_no"]).casefold() == part), -1)


def _without_list(root: Path) -> list[str]:
    """Released assemblies whose manifest does not say what they are made of."""
    out = []
    for p in _manifests(root):
        data = _manifest(p)
        if not data.get("components") and any(Path(f.get("file") or "").suffix.lower() == ".sldasm" for f in data.get("files") or []):
            out.append(f"{data.get('part_no')} {data.get('revision')}")
    return out


def _files_used(documents: list[str]) -> list[Path]:
    """The documents and every file they use, once each, provided that they can be issued as a set."""
    out: dict[str, Path] = {}
    disk = _disk()
    for f in [Path(d) for d in documents] + [f for d in documents for f in uses(d)]:
        if "^" in f.name:
            if f.suffix.lower() == ".sldasm":  # what it says about its parts cannot be changed from outside: they would be opened from where they are now
                name, _, parent = f.stem.partition("^")
                raise SwError(f"The sub-assembly {name} is kept inside {parent}, so its parts cannot be issued as a set. "
                              f"Save it to its own file first with subassembly(action='save_out', name='{name}').")
        elif (other := out.setdefault(f.name.lower(), f)) != f and disk.real(other) != disk.real(f):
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


@dataclass
class _Used:
    """A part or sub-assembly file of an assembly, under one of the part numbers it is used with."""
    path: str
    part_no: str
    model: Any
    configuration: str  # the first one the assembly uses it in
    level: int = 0  # how many sub-assemblies deep it sits, at most


def _components_used(asm: Any) -> dict[tuple[str, str], _Used]:
    """The files of an assembly that go out with it, by path in lower case and part number. A file of which several dash
    numbers are used is there for each."""
    resolve_components(asm)
    out: dict[tuple[str, str], _Used] = {}
    seen: dict[tuple[str, str], _Used] = {}
    for c in SW.cast_all(SW.assembly(asm).GetComponents(False) or [], "IComponent2"):
        path, cfg, level = c.GetPathName(), c.ReferencedConfiguration or "", c.Name2.count("/")
        key = path.lower()
        used = seen.get((key, cfg))
        if used is None:
            # one that is suppressed does not go out; of one without its file _files_gone tells, or the rebuild errors when it is not loaded
            if c.IsVirtual or c.GetSuppression2() == SW.C.swComponentSuppressed or not Path(path).is_file():
                continue
            m = SW.cast(c.GetModelDoc2(), "IModelDoc2")
            part_no = _part_number(m, _parent_configuration(m, cfg)) if m is not None else Path(path).stem
            used = seen[key, cfg] = out.setdefault((key, part_no), _Used(path, part_no, m, cfg))
        used.level = max(used.level, level)
    return out


def _files_gone(asm: Any) -> str | None:
    """What to say of components that SolidWorks still has in memory although their file was moved, renamed or deleted
    meanwhile: nothing can be compared with what was released. One that is not loaded counts as a rebuild error."""
    gone: dict[str, list[str]] = {}
    for c in SW.cast_all(SW.assembly(asm).GetComponents(False) or [], "IComponent2"):
        path = c.GetPathName()
        if not c.IsVirtual and c.GetSuppression2() != SW.C.swComponentSuppressed and (path in gone or not Path(path).is_file() and c.GetModelDoc2() is not None):
            gone.setdefault(path, []).append(c.Name2)
    if not gone:
        return None
    return (f"{_missing_note(gone)}: the file is not there any more; it was moved, renamed or deleted while SolidWorks had it loaded. Put it back, or give a component "
            "whose file was renamed the new one with edit_component(action='replace').")


def _component_status(asm: Any, rows: list[dict], standard: Iterable[str] = (), unsaved: Collection[str] | None = None) -> list[dict]:
    """What the release log says of the file of every part and sub-assembly in an assembly, with its checksum. A file of
    which several dash numbers are used has a row for each. `standard` are patterns for bought-in parts, which have no
    release. `unsaved` are the files (in lower case) whose unsaved changes count, when a rebuild has just marked them all."""
    out: list[dict] = []
    digests: dict[str, str] = {}
    for (key, part_no), u in _components_used(asm).items():
        if key not in digests:
            digests[key] = _sha256(Path(u.path))
        m = u.model
        own = m is not None and part_no != _part_number(m, "")
        family = lambda m=m, part_no=part_no: _family(m, part_no) if m is not None else []
        row = {"file": u.path, **({"configuration": u.configuration} if own else {}), **_released_as(digests[key], part_no, rows, family), "sha256": digests[key]}
        if row["state"] == "not released" and _is_standard(u, standard):
            row["state"] = _STANDARD
        if m is not None and m.GetSaveFlag() and (unsaved is None or key in unsaved):
            row["unsaved_changes"] = True
        out.append(row)
    return sorted(out, key=lambda r: r["file"].lower())


_STANDARD = "standard part"


def _is_standard(used: _Used, patterns: Iterable[str]) -> bool:
    """Whether a file is named by one of these patterns: by its name, with or without the extension, or its part number."""
    names = [n.casefold() for n in (Path(used.path).name, Path(used.path).stem, used.part_no)]
    return any(fnmatchcase(n, p.strip().casefold()) for p in patterns for n in names)


def _component_list(parts: list[dict]) -> dict[str, str]:
    """The components for the result, a line each: {'plate.sldprt': 'PLT-1 B', 'bolt.sldprt': 'not released'}."""
    said = {"as released": "{part_no} {revision}", "not released": "not released", _STANDARD: _STANDARD}
    files = {p["file"].lower() for p in parts}
    names = [Path(f).name for f in files]
    paths = [p["file"].lower() for p in parts]

    def label(p: dict) -> str:
        text = Path(p["file"]).name if names.count(Path(p["file"]).name.lower()) == 1 else p["file"]
        return f"{text} ({p.get('configuration') or p['part_no']})" if paths.count(p["file"].lower()) > 1 else text

    return {label(p): said.get(p["state"], "changed since {part_no} {revision}").format(**p) + (
        f" (the file was released as {p['file_released_as']})" if p.get("file_released_as") else "") for p in parts}


def _is_settled(part: dict) -> bool:
    """Whether a component can go out as it is: released like that, or a standard part. A file that was released last under
    another of its dash numbers is an issued file too: to refuse it would leave no way to release an assembly that uses
    two of them. _component_notes tells it."""
    return part["state"] in ("as released", _STANDARD) or part["state"].startswith("changed") and bool(part.get("file_released_as"))


def _check_components(parts: list[dict], gone: str | None) -> None:
    wrong = [f"{Path(p['file']).name} ({p['part_no']}) " + (f"was saved again after its release {p['revision']}" if p["state"].startswith("changed") else "is not released")
             for p in parts if not _is_settled(p)]
    said = [gone] if gone else []
    if wrong:
        said.append(f"Not every component is as it was released: {'; '.join(wrong)}. Release them first, or use components='pack' "
                    "to issue the files as they are with the assembly.")
    if said:
        raise SwError(" ".join(said))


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
    exports: Annotated[list[Literal["step", "pdf", "dxf", "x_t", "stl", "flat_dxf", "eprt"]], Field(description=(
        "Files to issue: step, x_t and stl from the model (in the configuration the drawing shows), pdf and dxf from the "
        "drawing, flat_dxf (the flat blank with bend lines) from a sheet metal part, eprt (eDrawings, .easm for an assembly) to "
        "show the model with its datums and tolerances, which step does not carry."))] = ["step", "pdf"],  # noqa: B006
    step_ap: Annotated[Literal["auto", "203", "214", "242"], Field(description="STEP protocol for the step export.")] = "auto",
    after: Annotated[str | None, Field(description=(
        "The part's last released revision, to confirm that this one follows it although it does not sort after it: a new "
        "revision scheme, such as A after the preliminary P1. The log's description notes it."))] = None,
    components: Annotated[Literal["ignore", "check", "pack", "release"], Field(description=(
        "The files an assembly is made of. check: refuse unless every part and sub-assembly file is exactly as it was released "
        "at some revision (by checksum; one that is no longer the latest is named in warnings), and record their revisions in "
        f"the manifest. pack: record them as they are, and issue a set in {_PACK}/ that opens by itself: copies of the model, "
        "the drawing and every file they use, suppressed components included, which refer to each other. release: first release "
        "every part and sub-assembly that is new or changed since its release, the parts before what they go into, then the "
        "assembly as with check."))] = "ignore",
    component_revisions: Annotated[dict[str, str] | None, Field(description=(
        "components='release': the revision of each part and sub-assembly to release, by part number or file name, e.g. "
        "{'BRK-1001': 'C', 'PIN-7': 'A'}. A dry run suggests them (suggested_revisions); one named here is released again even if it is unchanged."))] = None,
    standard_parts: Annotated[list[str] | None, Field(description=(
        "components='check' or 'release': bought-in parts that need no release, as patterns of the file name or part number, e.g. "
        "['ISO*', '*screw*']. They are listed in the manifest with their checksum; one that has been released before does not count as such."))] = None,
    dry_run: Annotated[bool, Field(description="Only check: change and write nothing, and list everything that stands in the way of this release.")] = False,
) -> dict:
    """Release a part or assembly (and its drawing) at a revision, without a PDM vault: refuses a revision already
    released or not after the last one, models with rebuild errors and sheet metal that is shown flat or left unfolded
    (an assembly's components included); stamps
    Revision, ReleaseDate and ApprovedBy on the model and drawing, adds the revision row to the drawing, exports the
    issue files into releases/<part number>/<revision>/, saves both documents and adds a copy of these native files, and
    logs every file with its SHA-256 checksum (manifest.json there, and releases/release_log.csv for the history). Issued
    files are read-only, and no other tool writes in the releases folder. The model files are those of the configuration
    the drawing shows (the active one without a drawing, or when it shows several), and a dash number is released under
    the PartNo of its configuration, which then carries the stamp. The export-control marking rule applies to every file.
    A release that fails is taken back, so it can be repeated. dry_run=true returns {ready, problems: [...]} without
    touching anything. An assembly with its parts: components='release' with dry_run=true lists the plan (for each file its state, drawing,
    exports and problems); then call it with component_revisions. Every one gets the description and approver given here, the exports
    asked for that suit it (pdf and dxf from the drawing beside it that has its part number or file name, or that it was last issued with), and
    flat_dxf if it is sheet metal; an assembly that has no drawing goes out without pdf and dxf then. A drawing can show several part
    numbers: it has one revision block for all of them, so each goes out at a revision after the last one of the others, or at the same
    one with the same description, whose row then keeps its date and approver. Everything is checked before the first release; when one
    still fails, those before it stay released and repeating the call goes on from there."""
    if component_revisions and components != "release":
        raise SwError("component_revisions goes with components='release'.")
    if standard_parts and components not in ("check", "release"):
        raise SwError("standard_parts goes with components='check' or 'release'.")
    model, ddoc = _documents(drawing)
    if components == "release" and doc_kind(model) != "assembly":
        raise SwError(f"components='release' releases an assembly with its parts, but {_name(model)} is a part. Leave components out.")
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
    what = {"description": description, "approved_by": approved_by, "exports": list(dict.fromkeys(exports)), "step_ap": step_ap}
    with _showing(model, configuration) as put_back:
        if components == "release":
            return _release_with_parts(model, ddoc, configuration, put_back, problems, rev, what, after, component_revisions or {}, standard_parts or [], dry_run)
        return _release(model, ddoc, configuration, put_back, problems, rev, **what, after=after, components=components, dry_run=dry_run, standard=standard_parts or ())


def _release(model: Any, ddoc: Any, configuration: str, put_back: Callable[[], None], problems: list[str], rev: str, description: str, approved_by: str,
             exports: list[str], step_ap: str, after: str | None, components: str, dry_run: bool, standard: Iterable[str] = (),
             coming: Collection[tuple[str, str]] = (), unsaved: Collection[str] | None = None, together: str | None = None) -> dict:
    """The release, or its dry run, with the configuration to issue active in the model until `put_back` is called. For an
    assembly that is released with its parts `coming` are the ones (see _key) that go before it, for a dry run; `unsaved`
    see _component_status; `together` names the call that releases a component with its assembly."""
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
    date = dt.date.today().isoformat()
    released: list[str] = []
    on_drawing: list[str] = []
    safe, rows = need(_folder_name, part_no), need(_log_rows, log)
    if safe:
        folder = root / safe / rev
        history = _rows_of(rows or [], part_no)
        if rows is not None:
            released = need(_check_revision, rev, part_no, history, after) or []
            need(_check_listed, root, folder, part_no)
            if ddoc is not None:
                on_drawing = need(_check_on_drawing, ddoc, part_no, rev, description, approved_by, date, rows, after) or []
        if rev not in {r["revision"] for r in history}:
            need(_check_folder, folder, part_no, rev)
    need(_check_log, log, not dry_run)
    asked = len(problems)
    if "flat_dxf" in exports:
        need(_check_flat, model)
    if {"pdf", "dxf"} & {*exports}:
        need(_check_drawing_given, ddoc, _drawing_known(model, part_no, rows or []) if ddoc is None else None)
    # The native files are issued whatever the exports are, and what holds for them holds for every export of the document.
    marked = [note for d in docs for note in (need(export_marking, d, Path(d.GetPathName()).suffix.lower()) or ("", []))[1]]
    files = (need(_files_used, [d.GetPathName() for d in docs]) or [] if components == "pack" else [Path(model.GetPathName())]) if have_files else []
    marked += need(_native_markings, files, model) or []
    exportable = len(problems) == asked
    parts = _component_status(model, rows, standard, unsaved) if components != "ignore" and doc_kind(model) == "assembly" and rows is not None else []
    gone = _files_gone(model) if doc_kind(model) == "assembly" and components != "pack" else None  # a set that is not complete is refused above
    if components in ("check", "release"):
        need(_check_components, [p for p in parts if _key(p["file"], p["part_no"]) not in coming], gone)
    for d in docs:
        need(_check_rebuild, d, not dry_run)
    need(_check_folded, model)
    notes = [*_renumbered(model, part_no, rows or []), *on_drawing, *_component_notes(parts)]
    if components == "check":
        notes += _outdated(parts, [], rows or [])
    if components == "ignore" and gone:
        notes.append(gone)
    if dry_run:
        notes = [*marked, *notes, *(_revision_notes(ddoc, added=False) if ddoc is not None else [])]
        if stale := [_name(d) for d in docs if SW.cast(d.Extension, "IModelDocExtension").NeedsRebuild2]:
            notes.append(f"{', '.join(stale)} needs a rebuild, which a release makes: call rebuild first, because errors may show only then.")
        notes += [f"{p} is outside the server's allowed folders; a release stamps it and saves it there, because it is open from there."
                  for d in docs if (p := d.GetPathName()) and Path(p).is_file() and outside_note(p)]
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
            issued_row = any(r["revision"] == rev for r in _releases_of_shown(ddoc, rows))
            out["revision_table"] = _add_revision_row(ddoc, rev, description, approved_by, date, undo, issued_row)
            ddoc.ForceRebuild3(True)
            warnings += _revision_notes(ddoc, added=True)  # the table has its size after the rebuild
        # The exports are made of the documents as they are in SolidWorks, before these are saved: when one fails, the files are untouched.
        folder.mkdir(parents=True, exist_ok=True)
        issued: list[Path] = []
        about: dict[Path, dict] = {}  # what is to be known of an issued file besides its checksum
        for kind in exports:
            suffix = "easm" if kind == "eprt" and doc_kind(model) == "assembly" else kind
            target = folder / (f"{safe}_{rev}_FLAT.dxf" if kind == "flat_dxf" else f"{safe}_{rev}.{suffix}")
            _show(model, configuration)  # to read a property of another one for the stamp can have left that one active
            with a.releasing(), model_frame(model):
                if kind == "flat_dxf":
                    from .tools_sheetmetal import flat_pattern

                    SW.activate(model)
                    try:
                        blank = flat_pattern(export=str(target))
                    except SwError as err:
                        raise SwError(f"No flat blank for {part_no}: {err}") from None
                    made = blank["exported"]
                    blanks = made.get("files", [made])  # one for each sheet metal body
                    got, made_files = {k: blank[k] for k in ("warning", "note") if k in blank}, [Path(f["file"]) for f in blanks]
                    warnings += [f"{Path(f['file']).name}: {f['note']}" for f in blanks if f.get("note")]  # lines of cross breaks that are not in the file
                else:
                    SW.activate(ddoc if kind in ("pdf", "dxf") else model)
                    # an STL is not moved into positive coordinates, whatever the user's option is
                    got, made_files = export(path=str(target), step_ap=step_ap, mesh={"keep_position": True} if kind == "stl" else None), [target]
            lost = _tolerances_lost(got["pmi_warning"], exports, model, ddoc, parts, components) if got.get("pmi_warning") else None
            of_parts = _parts_not_shown(got["pmi_parts"], model, parts, components) if got.get("pmi_parts") else None
            warnings += [f"{target.name}: {note}" for note in (*(got.get(k) for k in ("warning", "note", "pmi_note")), of_parts, lost) if note]
            about[target] = {k: got[k] for k in ("step_protocol", "solids", "pmi") if k in got}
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
                    **({"components": parts} if parts else {}), **({"released_with": together} if together else {}),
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


def _without_release(model: Any, parts: list[dict]) -> dict[str, int]:
    """The annotations (see pmi.carried) of what an assembly has in it that has no release of its own: standard parts, and those that
    are kept inside its file. All others are in `parts` and belong to their own release, whatever files went out with that."""
    released = {Path(p["file"]).name.casefold() for p in parts if p["state"] != _STANDARD} | {pmi._file_of(model).casefold()}
    return {name: n for name, n in pmi.carried(model).items() if name.casefold() not in released}


def _tolerances_lost(said: str, exports: list[str], model: Any, ddoc: Any, parts: list[dict], components: str) -> str | None:
    """What is left to say of the tolerances that a STEP file does not have, when other files go out with it."""
    if "eprt" in exports:  # which says itself whether it has them
        return None
    if not {"pdf", "dxf"} & {*exports}:
        return said
    try:
        if pmi.on_drawing(ddoc):
            return None
        own = doc_kind(model) != "assembly" or bool(pmi.annotations(model))  # an .easm has no others
        if not own and components in ("check", "release") and not _without_release(model, parts):
            return None
    except Exception:  # noqa: BLE001 - the file is written; a look at the drawing that fails does not change that
        return f"{said} Whether the drawing shows them could not be read."
    also = ", or add 'eprt' to exports" if own else ""
    return f"{said} The drawing that goes out shows no datum, tolerance or finish: put them on it{also}."


def _parts_not_shown(said: str, model: Any, parts: list[dict], components: str) -> str | None:
    """What is left to say of the tolerances of its parts that the eDrawings file of an assembly does not have."""
    if components not in ("check", "release"):
        return said
    try:
        have = _without_release(model, parts)
    except Exception:  # noqa: BLE001 - the file is written
        return said
    return pmi.of_parts(have) if have else None


def _key(path: str, part_no: str) -> tuple[str, str]:
    """A file under one of its part numbers."""
    return path.lower(), _filed_as(part_no).casefold()


@dataclass
class _Step:
    """A part or sub-assembly that is released with its assembly."""
    used: _Used
    state: str
    previous: str | None
    revision: str | None  # as given, None until it is
    suggested: str | None
    drawing: Path | None = None
    others: list[Path] = field(default_factory=list)  # drawings to look at when that one shows another dash number
    issued_with: str | None = None  # the drawing that its last release has
    outside: bool = False  # not a file that this server may change
    exports: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        return Path(self.used.path).name

    def row(self) -> dict:
        out = {"file": self.name, "part_no": self.used.part_no, "state": self.state, "previous": self.previous, "revision": self.revision,
               "drawing": self.drawing.name if self.drawing else None, "exports": self.exports}
        return {k: v for k, v in out.items() if v is not None} | ({"problems": self.problems} if self.problems else {})


def _release_with_parts(model: Any, ddoc: Any, configuration: str, put_back: Callable[[], None], problems: list[str], rev: str, what: dict, after: str | None,
                        revisions: dict[str, str], standard: list[str], dry_run: bool) -> dict:
    """Release an assembly after every part and sub-assembly that is not as it was released, or the dry run of that."""
    active = SW.active()
    rows = _log_rows(app().settings.releases / "release_log.csv")
    parts = _components_used(model)
    # A rebuild marks every component as changed. What was marked before it may be a change that somebody forgot to save.
    unsaved = {key for (key, _), u in parts.items() if u.model is not None and u.model.GetSaveFlag()}
    steps, settled, notes = _component_plan(model, parts, rows, rev, revisions, standard, what["exports"])
    if not dry_run:
        for d in (model, ddoc):
            if d is not None:
                try:
                    _check_rebuild(d, True)
                except SwError as e:
                    problems.append(str(e))
    inside = [c for c in SW.cast_all(SW.assembly(model).GetComponents(False) or [], "IComponent2") if c.IsVirtual and c.GetSuppression2() != SW.C.swComponentSuppressed]
    for name, parent, kind in dict.fromkeys((*_kept_inside(c.Name2), Path(c.GetPathName()).suffix.lower()) for c in inside):
        way = f"subassembly(action='save_out', name='{name}')"
        if kind == ".sldasm":
            problems.append(f"The sub-assembly {name} is kept inside {parent}, so it cannot be released. Save it to its own file first with {way}.")
        else:
            notes.append(f"{name} is kept inside {parent} and goes out with it; it has no release of its own. {way} gives it a file.")
    coming: set[tuple[str, str]] = set()
    on: dict[Path, _Step] = {}  # the last step that each drawing goes out with
    for s in steps:
        _check_step(s, what, coming, standard, unsaved, rows)
        if s.drawing is not None:
            if before := on.get(s.drawing):
                _after_on_drawing(s, before)
            on[s.drawing] = s
        _ask_revision(s)
        coming.add(_key(s.used.path, s.used.part_no))
    notes += [*_outdated(settled, steps, rows), *_shared_drawings(steps, settled, rows)]
    SW.activate(active)
    # an assembly has no flat blank, and its parts have theirs
    own = what | {"exports": [k for k in what["exports"] if k != "flat_dxf"]}
    if "flat_dxf" in what["exports"] and not any("flat_dxf" in s.exports for s in steps):
        notes.append("There is no flat_dxf: none of the parts that are released is sheet metal.")
    drawn = {"pdf", "dxf"} & {*what["exports"]}
    if drawn and ddoc is None and any(drawn & {*s.exports} for s in steps):
        number = _part_number(model, configuration)
        if not _drawing_known(model, number, rows):
            said = _drawings_beside(model.GetPathName(), number)[1] if model.GetPathName() else []
            own["exports"] = [k for k in own["exports"] if k not in drawn]
            notes.append(f"{_name(model)}: {' '.join(said) or 'it has no drawing beside it.'} The parts that have a drawing go out with {' and '.join(sorted(drawn))}, the assembly without.")
    whole = _release(model, ddoc, configuration, put_back, problems, rev, **own, after=after, components="release", dry_run=True, standard=standard,
                     coming=coming, unsaved=unsaved)
    found = list(dict.fromkeys([*(f"{s.name} ({s.used.part_no}): {p}" for s in steps for p in s.problems), *whole["problems"]]))
    notes += [f"{s.name}: {n}" for s in steps for n in s.notes]
    if dry_run:
        out = {**whole, "ready": not found, "problems": found, "plan": [s.row() for s in steps]}
        if missing := {s.used.part_no: s.suggested for s in steps if s.revision is None}:
            out["suggested_revisions"] = missing
        if notes := [*notes, *whole.get("warnings", [])]:
            out["warnings"] = list(dict.fromkeys(notes))
        return out
    if found:
        raise SwError(f"Nothing was released, because {len(found)} thing{'s' if len(found) > 1 else ''} stand{'' if len(found) > 1 else 's'} in the way: "
                      + " | ".join(found))
    done: list[dict] = []
    # in the manifest of each, so that it is known later what went out in one go; a repeated call has another time
    together = f"{whole['part_no']} {rev}, {dt.datetime.now().isoformat(timespec='seconds')}"

    def stopped(name: str, e: Exception) -> SwError:
        said = f"{name} was not released: {str(e).replace(' Nothing was released.', '')}"
        if done:
            before = ", ".join(f"{d['part_no']} {d['revision']}" for d in done)
            said += f" Released before it, and they stay released: {before}. Put this right and repeat the call: what is as it was released is left alone."
            if (gone := {*what["exports"]} & drawn - {*own["exports"]}) and not any(gone & {*s.exports} for s in steps[len(done):]):
                said += f" Take {' and '.join(sorted(gone))} out of exports: the parts that have a drawing are out."
        return SwError(said)

    for s in steps:
        try:
            out = _release_step(s, what, standard, unsaved, together)
        except Exception as e:  # noqa: BLE001 - whatever stops one, the ones before it are to be named
            with contextlib.suppress(Exception):
                if SW.session() is not None:
                    SW.activate(active)
            raise stopped(f"{s.name} ({s.used.part_no} {s.revision})", e if isinstance(e, SwError) else SwError(_explain("release", e))) from e
        done.append({"file": s.name, **{k: out[k] for k in ("part_no", "revision", "previous", "folder")}, "files": [f["file"] for f in out["files"]]})
        notes += [f"{s.name}: {n}" for n in out.get("warnings", [])]
        unsaved.discard(s.used.path.lower())
    try:
        SW.activate(active)
        out = _release(model, ddoc, configuration, put_back, [], rev, **own, after=after, components="release", dry_run=False, standard=standard, unsaved=unsaved)
    except Exception as e:  # noqa: BLE001
        raise stopped(f"The assembly {_name(model)}", e if isinstance(e, SwError) else SwError(_explain("release", e))) from e
    out["released"] = done
    if settled:
        out["skipped"] = _component_list(settled)
    if notes := [*notes, *out.get("warnings", [])]:
        out["warnings"] = list(dict.fromkeys(notes))
    return out


def _kept_inside(component: str) -> tuple[str, str]:
    """The name and the parent of a component that has no file, KIT^Top-1 or Sub-1/KIT^Sub-1."""
    name, _, parent = component.rpartition("/")[2].partition("^")
    return name, re.sub(r"-\d+$", "", parent) or "the assembly"


def _component_plan(asm: Any, parts: dict[tuple[str, str], _Used], rows: list[dict], rev: str, revisions: dict[str, str], standard: list[str],
                    exports: list[str]) -> tuple[list[_Step], list[dict], list[str]]:
    """What has to be released before an assembly, every file after the ones it is made of, what does not, and what is to
    be said of them. Raises when a revision is given for something that is not there."""
    given = {k.strip().casefold(): (k, v.strip().upper()) for k, v in revisions.items()}
    wrong = [f"{k}: '{v}'" for k, v in given.values() if not re.fullmatch(r"[A-Z0-9-]{1,8}", v)]
    if wrong:
        raise SwError(f"component_revisions: a revision is letters, digits or '-', e.g. 'B', not {', '.join(wrong)}.")
    depth: dict[str, int] = {}
    for (key, _), u in parts.items():
        depth[key] = max(depth.get(key, 0), u.level)
    steps, settled, notes, used_names = [], [], [], set()
    elsewhere: dict[str, str] = {}  # what stays as it was released with a drawing that is not beside it
    status = {_key(r["file"], r["part_no"]): r for r in _component_status(asm, rows, standard)}
    for (key, part_no), u in sorted(parts.items(), key=lambda i: (-depth[i[0][0]], i[0])):  # what sits in a sub-assembly sits deeper than it does
        # its row can have the number of another part whose file is the same, byte for byte
        row = status.get(_key(u.path, part_no)) or next((r for r in status.values() if r["file"].lower() == key), None)
        names = [n.casefold() for n in (part_no, _filed_as(part_no), Path(u.path).name, Path(u.path).stem)]
        ask = next((given[n] for n in names if n in given), None)
        used_names |= {n for n in names if n in given}
        if row is None:
            continue
        history = list(dict.fromkeys(r["revision"] for r in _rows_of(rows, part_no)))
        last = history[-1] if history else None
        issued = _drawing_issued(rows, part_no)
        # nobody here releases the drawings of what is bought in
        drawings, said = _drawings_beside(u.path, part_no, issued) if row["state"] != _STANDARD or ask else ([], [])
        changed, news = _drawing_news(u, drawings, rows)
        if _is_settled(row) and changed is None and (ask is None or ask[1] == row.get("revision")):
            settled.append(row)
            if not drawings and issued and not (Path(u.path).parent / issued).exists():
                elsewhere[f"{part_no} {last}"] = issued
            notes += [f"{Path(u.path).name}: {n}" for n in said + news]
            continue
        state = "its drawing changed since its release" if _is_settled(row) and changed else row["state"]
        drawings.sort(key=lambda d: d != changed)
        drawing = drawings[0] if drawings else None
        suggested = _next_rev(last) if last else _first_rev(rev)
        s = _Step(u, state, last, ask[1] if ask else None, suggested, drawing, drawings[1:], issued, notes=said)
        if u.model is None:
            s.problems.append("SolidWorks has not loaded it; open it with open_document, then call again.")
        elif s.revision is None:
            pass  # _ask_revision tells it, when it is known what the drawing suggests
        elif s.revision in history:
            s.problems.append(f"revision {s.revision} is already released ({', '.join(history)}); give it a new one.")
        elif last and _rev_key(s.revision) <= _rev_key(last):
            s.problems.append(f"revision {s.revision} does not come after its last release {last}. For a new revision scheme release it by itself, with after='{last}'.")
        try:
            app().path(u.path, must_exist=True)
        except SwError as refused:
            if u.model is None or not u.model.Visible:  # what somebody has opened may be changed where it is, what an assembly brings along may not
                s.outside = True
                s.problems.append(f"{refused} A part whose revisions are kept elsewhere is named in standard_parts instead.")
        s.exports = [k for k in exports if k != "flat_dxf" and (drawing is not None or k not in ("pdf", "dxf"))]
        if u.model is not None and doc_kind(u.model) == "part" and not _refused(_check_flat, u.model):
            s.exports.append("flat_dxf")
        if drawing is None and s.issued_with:
            s.problems.append(_drawing_missed(s))
        steps.append(s)
    if unknown := [given[k][0] for k in given if k not in used_names]:
        raise SwError(f"component_revisions names {', '.join(unknown)}, which {_name(asm)} does not use. It uses {', '.join(sorted({u.part_no for u in parts.values()})) or 'no files'}.")
    # a drawing goes out with one dash number after the other, and its revision block does not go back
    steps = [s for _, same in groupby(steps, key=lambda s: s.used.path.lower()) for s in sorted(same, key=lambda s: _rev_key(s.revision or s.suggested or ""))]
    owners: dict[str, list[str]] = {_filed_as(_part_number(asm)).casefold(): [asm.GetPathName()]}
    for u in parts.values():
        owners.setdefault(_filed_as(u.part_no).casefold(), []).append(u.path)
    for s in steps:
        if other := [Path(p).name for p in owners[_filed_as(s.used.part_no).casefold()] if p.lower() != s.used.path.lower()]:
            s.problems.append(f"its part number {s.used.part_no} is that of {', '.join(dict.fromkeys(other))} as well; give each its own (custom_properties).")
    if elsewhere:
        notes.append(f"Whether the drawing changed since the release was not looked at for {', '.join(f'{p} ({d})' for p, d in elsewhere.items())}, because it is not beside the part.")
    return _originals_first(steps), settled, notes


def _follow_drawing(s: _Step, ddoc: Any, rows: list[dict]) -> None:
    """Suggest a revision that the one revision block of the drawing takes: after the last release of the drawing with another
    of its part numbers, and not before the last row of the block, which can be older than the log."""
    issued, rt = _releases_of_shown(ddoc, rows), _revision_block(SW.drawing(ddoc))[1]
    if issued and _filed_as(issued[-1]["part_no"]).casefold() != _filed_as(s.used.part_no).casefold():
        at = issued[-1]["revision"]
        if s.suggested is None or _rev_key(s.suggested) <= _rev_key(at):
            s.suggested = _next_rev(at)
    if s.suggested and rt is not None and (at := _last_in_block(rt)) and _rev_key(s.suggested) < _rev_key(at):
        s.suggested = _next_rev(at)


def _after_on_drawing(s: _Step, before: _Step) -> None:
    """A drawing goes out with one part after the other, and its revision block does not go back. The dash numbers of one file
    are in that order already, two files need not be."""
    at = before.revision or before.suggested
    if s.revision is None:
        if s.suggested and at and _rev_key(s.suggested) < _rev_key(at):
            s.suggested = at
    elif before.revision and _rev_key(s.revision) < _rev_key(before.revision):
        s.problems.append(f"{s.drawing.name} goes out with {before.used.part_no} {at} before it, and has one revision block for all its part numbers: with {s.used.part_no} "
                          f"{s.revision} it would go back. Give {s.used.part_no} the same revision or a later one.")


def _ask_revision(s: _Step) -> None:
    if s.revision is None and s.used.model is not None:
        next_one = f" ('{s.suggested}' would be next)" if s.suggested else ""
        s.problems.insert(0, f"it is {s.state}; give its revision in component_revisions{next_one}, or name it in standard_parts if it is bought in." if s.previous is None else
                          f"{s.state} {s.previous}; give its revision in component_revisions{next_one}.")


def _drawing_missed(s: _Step) -> str:
    return (f"{s.used.part_no} {s.previous} was issued with {s.issued_with}, and no drawing beside the part shows {s.used.part_no}. Release it by itself, with drawing=, "
            "or without if it has no drawing any more.")


def _originals_first(steps: list[_Step]) -> list[_Step]:
    """The same order, but a part after the parts it refers to, such as the original of a mirrored one: released, and saved
    with its new revision, after what was made from it, the original would look like changed since."""
    disk, out, done = _disk(), [], set()
    at: dict[str, list[_Step]] = {}
    for s in steps:
        at.setdefault(whereused.key(disk.real(s.used.path)), []).append(s)

    def put(s: _Step) -> None:
        if id(s) not in done:
            done.add(id(s))
            for f in _parts_referred_to(s.used.path):
                for original in at.get(whereused.key(disk.real(f)), ()):
                    put(original)
            out.append(s)

    for s in steps:
        put(s)
    return out


def _parts_referred_to(path: str) -> list[Path]:
    """The part files that a part refers to: the original of a mirrored or derived one, and those it was drawn to in an assembly."""
    if Path(path).suffix.lower() != ".sldprt":
        return []
    return [f for f in uses(path, all_levels=False) if f.suffix.lower() == ".sldprt" and "^" not in f.name and whereused.key(f) != whereused.key(path)]


def _refused(check: Callable[[Any], Any], doc: Any) -> bool:
    try:
        check(doc)
    except SwError:
        return True
    return False


def _outdated(settled: list[dict], steps: list[_Step], rows: list[dict]) -> list[str]:
    """What stays as it was released, although something it is made of has moved on since: a sub-assembly whose issued files show
    older parts, and a part that refers to another one."""
    disk, number = _disk(), lambda n: _filed_as(n).casefold()
    now = {number(r["part_no"]): r["revision"] for r in rows} | {number(s.used.part_no): s.revision or s.suggested or "a new revision" for s in steps}
    coming = {whereused.key(disk.real(s.used.path)): f"{s.used.part_no} {now[number(s.used.part_no)]}" for s in steps}
    stands = {(number(r["part_no"]), r["revision"]): i for i, r in enumerate(rows)}  # where in the log, which is in the order of the releases
    of_file: dict[str, list[tuple[int, dict]]] = {}
    for i, r in enumerate(rows):
        if Path(r["file"]).parent.name != _PACK:
            of_file.setdefault(Path(r["file"]).name.casefold(), []).append((i, r))
    last = {name: at[-1] for name, at in of_file.items()}
    call = lambda r: _manifest(_issued_file(app().settings.releases, r).parent / "manifest.json").get("released_with")

    def newer(f: Path, than: int) -> str | None:
        """What a file is at now, if it was released with a new revision later than that or is about to be. A first release that
        came later, and one in the same call as that (two parts can refer to each other), show nothing newer."""
        if soon := coming.get(whereused.key(disk.real(f))):
            return soon
        by_number: dict[str, list[tuple[int, dict]]] = {}
        for i, r in of_file.get(f.name.casefold(), ()):
            by_number.setdefault(number(r["part_no"]), []).append((i, r))
        out = []
        for at in by_number.values():
            base = next((r for i, r in reversed(at) if i < than), at[0][1])
            if at[-1][1]["revision"] != base["revision"] and not (than < len(rows) and (one := call(rows[than])) and one == call(at[-1][1])):
                out.append(at[-1])
        return "{part_no} {revision}".format(**max(out, key=lambda x: x[0])[1]) if out else None

    out = []
    for r in settled:
        if not r.get("revision"):
            continue
        at, issued = stands.get((number(r["part_no"]), r["revision"]), len(rows)), f"{r['part_no']} {r['revision']}"
        if r["file"].lower().endswith(".sldasm"):
            noted = _manifest(app().settings.releases / _filed_as(r["part_no"]) / r["revision"] / "manifest.json").get("components")
            stays = "Its own file is unchanged and it is not released again unless component_revisions names it."
            if noted:
                if old := [f"{c['part_no']} {c['revision']} (now {now[k]})" for c in noted if c.get("revision") and (k := number(c.get("part_no"))) in now and now[k] != c["revision"]]:
                    out.append(f"{issued} was issued with {', '.join(old)}, so its issued files show the older part. {stays}")
            elif old := {f.name: n for f in uses(r["file"]) if "^" not in f.name and (n := newer(f, at))}:
                out.append(f"{issued} may show an older part in its issued files: its release does not record what it holds, and it uses "
                           f"{', '.join(f'{name} (now {n})' for name, n in old.items())}. {stays}")
            continue
        old = {}
        for f in _parts_referred_to(r["file"]):
            if n := newer(f, at):
                old[f.name] = f"{f.name} (now {n})"
            elif (was := last.get(f.name.casefold())) and disk.there(f) and _sha256(f) != was[1]["sha256"]:
                old[f.name] = f"{f.name} (saved again after its release {was[1]['part_no']} {was[1]['revision']})"
        if old:
            out.append(f"{issued} refers to {', '.join(old.values())}. If its shape comes from there, as that of a mirrored or derived part does, its issued files show the older "
                       "one: open it, rebuild it, check it, and name it in component_revisions. A reference that is locked or broken changes nothing.")
    return out


def _drawings_beside(path: str, part_no: str, issued: str | None = None) -> tuple[list[Path], list[str]]:
    """The drawings of a component: that of its part number, that of its name and the one it was `issued` with, in its folder,
    provided that they refer to it. The one of the number goes first: the others can show another dash number of the file."""
    file, disk, found, said = Path(path), _disk(), [], []
    at = whereused.key(disk.real(file))
    for name in dict.fromkeys((part_no.lower(), file.stem.lower(), *([Path(issued).stem.lower()] if issued else []))):
        for d in (f for f in file.parent.glob("*.slddrw") if f.stem.lower() == name):
            if any(whereused.key(where) == at for f in uses(d, all_levels=False) for where, _ in whereused.located(d, f, disk)):
                found.append(d)
            else:
                said.append(f"{d.name} beside it does not show it and is left out.")
    return found, [] if found else said


def _drawing_releases(drawing: Path, part_no: str, rows: list[dict]) -> list[dict]:
    """The rows of the log for a drawing from its last release with this part number on, [] when it had none. One that shows
    several dash numbers is released with each of them, and gets another checksum every time. One that was only renamed is
    known by its checksum."""
    named, digest = _releases_of_drawing(drawing.name, rows), _sha256(drawing)
    own = [i for i, r in enumerate(named) if _filed_as(r["part_no"]).casefold() == _filed_as(part_no).casefold()]
    return named[own[-1]:] if own else [r for r in _rows_of(rows, part_no) if r["sha256"] == digest][-1:]


def _drawing_news(used: _Used, drawings: list[Path], rows: list[dict]) -> tuple[Path | None, list[str]]:
    """The drawing that was released with a part and has been saved since, and what is to be said of the others."""
    said = []
    for d in drawings:
        since, digest = _drawing_releases(d, used.part_no, rows), _sha256(d)
        this = next((r for r in since if r["sha256"] == digest), None)
        if since and this is None:
            return d, []
        # in one go they get the same revision on the same day
        if this is not None and (this["revision"], this["date"]) != (since[0]["revision"], since[0]["date"]):
            said.append(f"{d.name} was released again with {this['part_no']} {this['revision']} after {since[0]['part_no']} {since[0]['revision']}. Whether that changed what it "
                        f"shows of {used.part_no} the checksum of the file cannot show: compare it with the issued drawing if in doubt.")
    if drawings and not _releases_of_drawing(drawings[0].name, rows) and not _drawing_releases(drawings[0], used.part_no, rows):
        name, issued = drawings[0].name, _drawing_issued(rows, used.part_no)
        if issued and not (drawings[0].parent / issued).exists():
            said.append(f"{used.part_no} {_rows_of(rows, used.part_no)[-1]['revision']} was issued with {issued}, which is not here any more. If {name} is that drawing under a new name, "
                        f"compare it with the issued one, and name {used.part_no} in component_revisions if it changed.")
        else:
            several = used.model is not None and _family(used.model, used.part_no)
            said.append(f"{name} beside it has not been released. {f'If it shows {used.part_no}, name' if several else 'Name'} {used.part_no} in component_revisions to issue it.")
    return None, said


def _shared_drawings(steps: list[_Step], settled: list[dict], rows: list[dict]) -> list[str]:
    """Drawings of several dash numbers that would not be at one revision, while they have one revision block for all."""
    out = []
    for d in dict.fromkeys(s.drawing for s in steps if s.drawing is not None):
        with_it = [s for s in steps if s.drawing == d]
        at = {r["part_no"]: r["revision"] for r in settled if r.get("revision") and r["file"].lower() == with_it[0].used.path.lower() and _drawing_releases(d, r["part_no"], rows)}
        at |= {s.used.part_no: s.revision or s.suggested for s in with_it}
        if None not in at.values() and len(set(at.values())) > 1:
            out.append(f"{d.name} belongs to {', '.join(f'{n} {rev}' for n, rev in at.items())}, but a drawing has one Revision property and one revision block, which will say "
                       f"{at[with_it[-1].used.part_no]}. Release them at the same revision if it is to be right for each.")
    return out


@contextlib.contextmanager
def _window(path: str) -> Iterator[Any]:
    """A document with a window, without which SolidWorks does not make it active. One that had none loses it again: a
    component is loaded without one, and a drawing that nobody has open is not loaded."""
    doc = _loaded_file(path)
    had = doc is not None and bool(doc.Visible)
    if doc is None:
        open_document(path)
        doc = SW.active()
    elif not had:
        doc.Visible = True
    try:
        yield doc
    finally:
        if not had:
            with contextlib.suppress(Exception):
                if SW.session() is not None:
                    changed = bool(doc.GetSaveFlag())
                    SW.app.CloseDoc(doc.GetPathName())
                    if changed and (still := _loaded_file(path)) is not None:
                        still.SetSaveFlag()  # the mark can go with the window, and the changes are still there


class _OtherNumber(SwError):
    """A drawing shows another dash number of the part, or another file."""


def _with_documents(s: _Step, do: Callable[[Any, Any, str, Callable[[], None]], dict]) -> dict:
    """Do something with a component and its drawing open, and the configuration active that is to be issued: the one with its
    part number that the drawing shows, or without a drawing the one that the assembly uses."""
    with _window(s.used.path) as model, contextlib.nullcontext() if s.drawing is None else _window(str(s.drawing)) as ddoc:
        active = _parent_configuration(model, _active_configuration(model))
        configuration = _parent_configuration(model, s.used.configuration or active)
        if ddoc is not None:
            files = _drawing_models(ddoc)
            if not any(_same(m, model) for m in files):  # it was found by the file it names, and SolidWorks can take another one of that name
                raise _OtherNumber(f"{s.drawing.name} shows {', '.join(m.GetPathName() for m in files) or 'no model'} and not {s.used.path}")
            shown = [_parent_configuration(model, c) for c in _views_show(ddoc, model) or [active]]
            shown = [c for c in shown if _part_number(model, c) == s.used.part_no]
            if not shown:
                raise _OtherNumber(f"{s.drawing.name} shows {', '.join(_numbers_shown(ddoc))} and not {s.used.part_no}")
            configuration = next((c for c in (active, configuration) if c in shown), shown[0])
        with _showing(model, configuration) as put_back:
            SW.activate(model)
            return do(model, ddoc, configuration, put_back)


def _check_step(s: _Step, what: dict, coming: Collection[tuple[str, str]], standard: list[str], unsaved: Collection[str], rows: list[dict]) -> None:
    """The dry run of a component's release; what it finds goes into the step."""
    if s.used.model is None or s.outside:
        return

    def check(model: Any, ddoc: Any, configuration: str, put_back: Callable[[], None]) -> dict:
        if ddoc is not None:
            _follow_drawing(s, ddoc, rows)
        return _release(model, ddoc, configuration, put_back, [], s.revision or s.suggested or "A", **(what | {"exports": s.exports}), after=None, components="release",
                        dry_run=True, standard=standard, coming=coming, unsaved=unsaved)

    try:
        out = _with_documents(s, check)
    except _OtherNumber as e:
        s.drawing = s.others.pop(0) if s.others else None
        if s.drawing is None:
            s.notes.append(f"{e}, which goes out without a drawing.")
            s.exports = [k for k in s.exports if k not in ("pdf", "dxf")]
            if s.issued_with:
                s.problems.append(_drawing_missed(s))
        return _check_step(s, what, coming, standard, unsaved, rows)
    except SwError as e:
        s.problems.append(str(e))
        return
    s.problems += [p for p in out["problems"] if "does not come after" not in p and "is already released" not in p]  # the plan has told these
    s.notes += out.get("warnings", [])


def _release_step(s: _Step, what: dict, standard: list[str], unsaved: Collection[str], together: str) -> dict:
    return _with_documents(s, lambda model, ddoc, configuration, put_back: _release(
        model, ddoc, configuration, put_back, [], s.revision, **(what | {"exports": s.exports}), after=None, components="release", dry_run=False,
        standard=standard, unsaved=unsaved, together=together))


def _renumbered(model: Any, part_no: str, rows: list[dict]) -> list[str]:
    """A part that was released under the number of its file before its configurations had numbers starts a new history."""
    was = _part_number(model, "")
    before = [r for r in _rows_of(rows, was) if Path(r["file"]).name.casefold() == _name(model).casefold()]
    if was == part_no or not before or _rows_of(rows, part_no):
        return []
    return [f"{_name(model)} has been released as {was} ({', '.join(dict.fromkeys(r['revision'] for r in before))}). {part_no}, the number of the configuration "
            "that is released now, starts a history of its own."]
