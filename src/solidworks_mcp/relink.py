"""A new revision of a supplier's file behind an import that a part already holds, so that the features built on it stay.

SolidWorks keeps the file of a STEP, IGES or ACIS import as a link (3D Interconnect), and the link can be given another
file. What was built on faces that the new file does not have loses its reference: that is looked for, and unless it is
asked to stay the part is opened again as it was saved."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

import pywintypes

from . import geometry as g
from . import pmi, vtable
from .com import SW, doc_kind
from .errors import SwError

LINKED = (".step", ".stp", ".igs", ".iges", ".sat")  # of the formats import_file reads, those that come with a link
_WHY = {1: "3D Interconnect is switched off", 2: "the new file is of another type than the old one", 3: "the document is not saved", 5: "only an import at the top level of the tree can be changed",
        6: "SolidWorks wants a transfer option for this file"}  # sw3DInterconnectImportErrors_e


def _links(doc: Any) -> list[Any]:
    try:
        return [f for f in g.iter_features(doc) if f.Is3DInterconnectFeature]
    except AttributeError:
        raise SwError("This version of SolidWorks does not say which imports are linked to their file.") from None


def _data(feature: Any) -> Any:
    data, code = vtable.Interface(feature, "IFeature").handed_over("GetImportedFeatureParameters")  # through IDispatch it brings SolidWorks down
    if code or data is None:
        raise SwError(f"SolidWorks does not give the file of {feature.Name}: {_WHY.get(code, f'code {code}')}.")
    return SW.cast(data, "IImport3DInterconnectData")


def _import(doc: Any, name: str) -> Any:
    """The import feature of that name, which has to be linked to its file."""
    links = _links(doc)
    f = next((f for f in links if f.Name.casefold() == name.strip().casefold()), None)
    if f is not None:
        return f
    there = f"Linked imports in this part: {', '.join(repr(f.Name) for f in links)}." if links else (
        "This part has none: it was imported without a link (3D Interconnect was off, or the file was Parasolid or a mesh), or its link was broken. Import the new file as a new part.")
    raise SwError(f"replace: '{name}' is not an import that is linked to its file. {there}")


def _wrong(doc: Any) -> dict[str, str]:
    """What the tree shows as failed or dangling, warnings included: a sketch that lost its face still rebuilds."""
    from .tools_features import feature_error

    return {f.Name: e for f in g.iter_features(doc) if (e := feature_error(f))}


def _annotated(doc: Any) -> dict[str, tuple[str, bool]] | None:
    """The datums, tolerances and finishes of the part by name: what each is, and whether it has lost what it was put on,
    which the tree need not show. None when they cannot be read."""
    try:
        return {a.GetName(): (pmi.label(a), bool(a.IsDangling())) for a in pmi.annotations(doc)}
    except (pywintypes.com_error, AttributeError):
        return None


def _exchange(doc: Any, feature: Any, path: Path) -> Any:
    """Give the import another file and read it. Returns the import, which can have a new name then."""
    data, number = _data(feature), feature.GetID()
    data.SetReferencedFileName(str(path))
    if code := feature.SetImportedFeatureParameters(data):
        raise SwError(f"SolidWorks did not take {path.name}: {_WHY.get(code, f'code {code}')}.")
    links = _links(doc)
    feature = next((f for f in links if f.GetID() == number), links[0] if len(links) == 1 else None)
    if feature is None:
        raise SwError("the import is not in the tree any more.")
    if feature.Is3DInterconnectUpdateAvailable and not feature.Update3DInterconnectModel():
        raise SwError(f"SolidWorks could not read {path.name}.")
    SW.rebuild(doc)
    if (now := Path(_data(feature).GetReferencedFileName())).name.casefold() != path.name.casefold() or feature.Is3DInterconnectUpdateAvailable:
        raise SwError(f"after the update the import still goes by {now.name}." if now.name.casefold() != path.name.casefold() else f"SolidWorks did not finish reading {path.name}.")
    return feature


def replace_file_of(name: str, path: Path, keep_broken: bool) -> dict:
    """Put another file behind an import of the active part. Works on a part that is saved and that no other open document
    uses, because then closing it takes everything back."""
    from .tools_doc import _preferences, _users, open_document
    from .tools_features import _volume
    from .tools_inspect import bounding_box

    doc = SW.active()
    if doc_kind(doc) != "part":
        raise SwError("replace works on the import of a part; make the part the active document (open_document).")
    own = doc.GetPathName()
    feature = _import(doc, name)
    if not own or doc.GetSaveFlag():
        raise SwError("Save the part first (save_document): the way back from a file that does not fit is to open the part again as it was saved.")
    if users := _users(own):
        raise SwError(f"{' and '.join(users)} uses this part and is open. Close it first (close_document): the part has to be closed and opened again when the new file does not fit.")
    C = SW.C
    toggles = {C.swMultiCAD_Enable3DInterconnect: True, C.swImportNeutralAnalyticalConversion: True}
    volume, wrong, annotated = _volume(doc), _wrong(doc), _annotated(doc)

    def take_back(why: str) -> SwError:
        said = "The part was opened again as it was saved."
        try:
            SW.app.CloseDoc(own)
            open_document(own)
            if _volume(SW.active()) != volume:
                said = "The part was opened again, but its volume is not what it was: compare it with a copy before you go on."
        except Exception as e:  # noqa: BLE001 - whatever it is, the user has to know how things stand
            said = f"Close the part without saving and open it again; its file is unchanged. (Doing that here failed: {e})"
        return SwError(f"{path.name} was not put behind '{name}': {why} {said}")

    failed = None
    with _preferences(toggles=toggles):
        was = Path(_data(feature).GetReferencedFileName())
        try:
            feature = _exchange(doc, feature, path)
        except (SwError, pywintypes.com_error) as e:
            failed = str(e)
    if failed:
        raise take_back(failed)
    broken = [f"{n} ({e})" for n, e in _wrong(doc).items() if wrong.get(n) != e]
    now = _annotated(doc)
    looked = annotated is not None and now is not None
    loose = [what for n, (what, lost) in now.items() if lost and n in annotated and not annotated[n][1]] if looked else []
    if (broken or loose) and not keep_broken:
        why = [f"these features lose what they were built on, or fail: {', '.join(broken)}."] if broken else []
        why += [f"these annotations lose the face they were put on: {', '.join(loose)}."] if loose else []
        raise take_back(f"{' '.join(why)} keep_broken=true leaves the new file in place, for them to be repaired.")
    after = _volume(doc)
    out: dict[str, Any] = {"feature": feature.Name, "was_file": str(was), "file": str(path), "volume_before_mm3": volume, "volume_after_mm3": after}
    with contextlib.suppress(SwError):
        out["size_mm"] = bounding_box()["size"]
    if broken or loose:
        out["broken"] = broken + [f"{what}: lost its face" for what in loose]
    notes = ["The part is not saved yet. Features, datums and tolerances that found their faces again can still sit elsewhere than meant: look at it, then save it, or close it "
             "without saving to go back."]
    if not looked:
        notes.append("Whether its datums and tolerances still have their faces could not be read: look at each.")
    elif gone := [what for n, (what, _) in annotated.items() if n not in now]:  # no fault by itself: a file can bring annotations of its own, and its next revision others
        notes.append(f"No longer in the part: {', '.join(gone)}. Put those that were yours on their faces again (add_datum, add_geometric_tolerance, add_surface_finish).")
    if after == volume:
        notes.insert(0, "The volume is the same as before, so check that the new file differs at all.")
    if len(names := doc.GetConfigurationNames() or ()) > 1:
        notes.append(f"Only the active configuration was looked at, not the other {len(names) - 1}.")
    notes.append("Mates of assemblies that use the part were not looked at: release_status(where_used=...) names these, open and rebuild them.")
    return {**out, "note": " ".join(notes)}
