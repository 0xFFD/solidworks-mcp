"""A new revision of a supplier's file in an import that a part already holds, so that the features built on it stay.

SolidWorks keeps the file of a STEP, IGES or ACIS import as a link (3D Interconnect), and reads it again when it has
changed. The link stays with that file: for an import of these formats SolidWorks takes no other one. All faces are new
ones afterwards, even when the file says the same as before, and every sketch, datum and tolerance on them hangs where it
was. So each is put on the face that is in the place of its old one. Where the new revision has none, what hangs or fails
is named, and unless it is asked to stay the part is opened again as it was saved."""

from __future__ import annotations

import contextlib
import math
from pathlib import Path
from typing import Any, NamedTuple

import pywintypes

from . import geometry as g
from . import pmi
from .com import SW, doc_kind, mm
from .errors import SwError

LINKED = (".step", ".stp", ".igs", ".iges", ".sat")  # of the formats import_file reads, those that come with a link
_HANGS = "warning: Unknown"  # how SolidWorks marks a sketch that lost its face, and the feature made of it


class _Note(NamedTuple):
    """A datum, tolerance or finish: what it is, whether it hangs, and the face it is on, if that is a single one."""

    label: str
    lost: bool
    face: dict | None


class _OnFace(NamedTuple):
    """A sketch on a face of the import: the feature it belongs to, the face, and how far its points are from that face. They
    are off it where the feature has cut the face away, or where the sketch goes past its rim."""

    owner: str
    face: dict
    points: list[list[float]]
    off: list[float]


def _links(doc: Any) -> list[Any]:
    try:
        return [f for f in g.iter_features(doc) if f.Is3DInterconnectFeature]
    except AttributeError:
        raise SwError("This version of SolidWorks does not say which imports are linked to their file.") from None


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


def _annotated(doc: Any) -> dict[str, _Note] | None:
    """The datums, tolerances and finishes of the part by name. The tree need not show that one hangs. None when they
    cannot be read."""
    try:
        return {a.GetName(): _Note(pmi.label(a), bool(a.IsDangling()), _face_of(a)) for a in pmi.annotations(doc)}
    except (pywintypes.com_error, AttributeError):
        return None


def _face_of(annotation: Any) -> dict | None:
    on = [e for e in annotation.GetAttachedEntities3() or [] if e is not None]
    face = SW.try_cast(on[0], "IFace2") if len(on) == 1 else None
    return None if face is None else g.face_info(face, 0)


def _alike(a: dict, b: dict) -> bool:
    """Whether two descriptions are of the same kind of face: a plane that looks the same way, a bore of the same size."""
    if (a["type"], a.get("hole")) != (b["type"], b.get("hole")):
        return False
    if any(abs(a.get(k, 0.0) - b.get(k, 0.0)) > 1e-3 for k in ("radius", "half_angle_deg")):
        return False
    along = [abs(sum(x * y for x, y in zip(a[k], b[k]))) for k in ("axis",) if k in a and k in b]
    return all(c > 1 - 1e-9 for c in along) and math.dist(a.get("normal", ()), b.get("normal", ())) < 1e-5


def _like(doc: Any, name: str, old: dict) -> list[tuple[dict, Any]]:
    """The faces of the import that are like this one, described. A supplier's part can have thousands of faces, so only
    those that may be meant are looked at closely."""
    out, flat = [], old["type"] == "plane"
    for f in g.faces(doc):
        if SW.cast(f.GetSurface(), "ISurface").IsPlane() == flat and not (flat and math.dist(f.Normal, old["normal"]) > 1e-4):
            info = g.face_info(f, 0)
            if info.get("feature") == name and _alike(old, info):
                out.append((info, f))
    return out


def _off(face: Any, point: list[float]) -> float:
    """How far a point is from a face; both in metres."""
    return math.dist(point, list(face.GetClosestPointOn(*point))[:3])


def _sketches(doc: Any) -> dict[str, tuple[str, Any]]:
    """The flat sketches by name, each with the feature it belongs to: the position of a hole is a sketch below the hole."""
    out = {}
    for f in g.iter_features(doc):
        own, sub = [f], f.GetFirstSubFeature()
        while sub is not None:
            own.append(SW.cast(sub, "IFeature"))
            sub = own[-1].GetNextSubFeature()
        out |= {s.Name: (f.Name, s) for s in own if s.GetTypeName2() == "ProfileFeature"}  # one that a feature uses comes twice
    return out


def _on_faces(doc: Any, name: str) -> dict[str, _OnFace]:
    """The sketches on faces that the import brought."""
    from .tools_sketch import SketchFrame

    out = {}
    for n, (owner, s) in _sketches(doc).items():
        sketch = SW.cast(s.GetSpecificFeature2(), "ISketch")
        on, kind = sketch.GetReferenceEntity(0)
        if on is None or kind != SW.C.swSelFACES:
            continue
        face = SW.cast(on, "IFace2")
        if (info := g.face_info(face, 0)).get("feature") == name:
            points = [SketchFrame(sketch).to_model([p.X, p.Y, p.Z]) for p in SW.cast_all(sketch.GetSketchPoints2() or [], "ISketchPoint")]
            out[n] = _OnFace(owner, info, points, [_off(face, p) for p in points])
    return out


def _put_back(doc: Any, name: str, sketches: dict[str, _OnFace], notes: dict[str, _Note]) -> list[str]:
    """Put what hangs on the faces that are now where the old ones were, and name it. A face counts only when it is of the
    same kind and reaches as far below the sketch as the old one did: otherwise a boss could end up beside the part."""
    from .tools_features import _dispatch_array
    from .tools_sketch import SketchFrame

    done, ext = [], SW.cast(doc.Extension, "IModelDocExtension")
    sketch = lambda feature: SW.cast(feature.GetSpecificFeature2(), "ISketch")  # noqa: E731
    for n, was in sketches.items():
        s = _sketches(doc).get(n, ("", None))[1]
        if s is None or sketch(s).GetReferenceEntity(0)[0] is not None:
            continue
        here = [f for i, f in _like(doc, name, was.face) if abs(sum(k * (a - b) for k, a, b in zip(i["normal"], i["point"], was.face["point"]))) < 1e-3
                and all(_off(f, p) < d + 1e-6 for p, d in zip(was.points, was.off))]
        if len(here) != 1:
            continue
        place = SketchFrame(sketch(s))
        doc.ClearSelection2(True)
        if not (s.Select2(False, 0) and SW.cast(here[0], "IEntity").Select4(True, None) and ext.ChangeSketchPlane(SW.C.swThisConfiguration, None)):
            continue
        SW.rebuild(doc)  # which makes the faces anew
        now = SketchFrame(sketch(_sketches(doc)[n][1]))
        if math.dist(sum(now.R, now.T), sum(place.R, place.T)) > 1e-6:
            raise SwError(f"{n} of {was.owner} moved when it was put on the new face: its origin went from {place.describe()['origin_mm']} to {now.describe()['origin_mm']}.")
        done.append(was.owner)
    doc.ClearSelection2(True)
    for a in pmi.annotations(doc) if notes else ():
        note = notes.get(a.GetName())
        if note is None or note.face is None or not a.IsDangling():
            continue
        here = [f for _, f in _like(doc, name, note.face) if _off(f, [mm(c) for c in note.face["point"]]) < 1e-6]
        if len(here) == 1 and a.SetAttachedEntities(_dispatch_array(here)) and not a.IsDangling():
            done.append(note.label)
    return list(dict.fromkeys(done))


def _linked_to(own: str, feature: str, path: Path) -> None:
    """Refuse a file that the part is not linked to: SolidWorks answers that the parameters are not available, and nothing changes."""
    from .tools_doc import uses

    linked = [f for f in uses(own, all_levels=False) if f.suffix.lower() in LINKED]
    if not linked:
        raise SwError(f"SolidWorks does not say which file '{feature}' is linked to. Import the new file as a new part.")
    if path.resolve() not in {f.resolve() for f in linked}:
        raise SwError(f"'{feature}' is linked to {' or '.join(map(str, linked))}, and SolidWorks takes no other file for it. Save {path.name} over that file (keep the old "
                      f"revision under another name), then call import_file(path='{linked[0]}', replace='{feature}').")


def _read_again(doc: Any, name: str) -> None:
    """Have the import read its file again, and see that it did: the update answers True for a file that it cannot read, too."""
    read = _import(doc, name).Update3DInterconnectModel()
    SW.rebuild(doc)
    if not read or _import(doc, name).Is3DInterconnectUpdateAvailable:
        raise SwError("SolidWorks could not read it.")


def replace_file_of(name: str, path: Path, keep_broken: bool) -> dict:
    """Have an import of the active part read its file again. Works on a part that is saved and that no other open document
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
    _linked_to(own, feature.Name, path)
    C = SW.C
    toggles = {C.swMultiCAD_Enable3DInterconnect: True, C.swImportNeutralAnalyticalConversion: True}
    volume, wrong, annotated, sketches = _volume(doc), _wrong(doc), _annotated(doc), _on_faces(doc, feature.Name)

    def take_back(why: str) -> SwError:
        said = "The part was opened again as it was saved."
        try:
            SW.app.CloseDoc(own)
            open_document(own)
            if _volume(SW.active()) != volume:
                said = "The part was opened again, but its volume is not what it was: compare it with a copy before you go on."
        except Exception as e:  # noqa: BLE001 - whatever it is, the user has to know how things stand
            said = f"Close the part without saving and open it again; its file is unchanged. (Doing that here failed: {e})"
        return SwError(f"The new {path.name} was not taken into '{name}': {why} {said} On disk {path.name} is still the new one.")

    failed = None
    with _preferences(toggles=toggles):
        if not feature.Is3DInterconnectUpdateAvailable:
            raise SwError(f"{path.name} has not changed since '{feature.Name}' was read from it. Save the new revision over {path} (keep the old one under another name), then call this again.")
        try:
            _read_again(doc, name)
            again = _put_back(doc, _import(doc, name).Name, sketches, annotated or {})
        except (SwError, pywintypes.com_error) as e:
            failed = str(e)
    if failed:
        raise take_back(failed)
    broken = [f"{n} ({'hangs where it was' if e == _HANGS else e})" for n, e in _wrong(doc).items() if wrong.get(n) != e]
    now = _annotated(doc)
    looked = annotated is not None and now is not None
    loose = [a.label for n, a in now.items() if a.lost and n in annotated and not annotated[n].lost] if looked else []
    if (broken or loose) and not keep_broken:
        why = [f"these features have no face there any more, or fail: {', '.join(broken)}"] if broken else []
        why += [f"these annotations lose the face they were put on: {', '.join(loose)}"] if loose else []
        raise take_back(f"{', and '.join(why)}. keep_broken=true keeps the new geometry, for them to be repaired.")
    after = _volume(doc)
    out: dict[str, Any] = {"feature": _import(doc, name).Name, "file": str(path), "volume_before_mm3": volume, "volume_after_mm3": after}
    with contextlib.suppress(SwError):
        out["size_mm"] = bounding_box()["size"]
    if again:
        out["reattached"] = again
    if broken or loose:
        out["broken"] = broken + [f"{what}: lost its face" for what in loose]
    notes = ["The part is not saved yet. Look at it, then save it, or close it without saving to go back."]
    if again:
        notes.insert(0, "What stands under reattached was put on the new face in the same place, with the same position as before: whether that still suits the new revision, "
                        "such as the hole pattern beside it, is for you to check.")
    if broken:
        notes.append("What hangs stays where it was and does not follow the new shape: Edit Sketch Plane in SolidWorks puts its sketch on another face. A feature with an error, "
                     "such as a fillet whose edge is a new one, adds nothing to the part: delete it and make it again.")
    if not looked:
        notes.append("Whether its datums and tolerances still have their faces could not be read: look at each.")
    elif gone := [a.label for n, a in annotated.items() if n not in now]:  # no fault by itself: a file can bring annotations of its own, and its next revision others
        notes.append(f"No longer in the part: {', '.join(gone)}. Put those that were yours on their faces again (add_datum, add_geometric_tolerance, add_surface_finish).")
    if after == volume:
        notes.insert(0, "The volume is the same as before, so check that the new revision differs at all.")
    if len(names := doc.GetConfigurationNames() or ()) > 1:
        notes.append(f"Only the active configuration was looked at, not the other {len(names) - 1}.")
    notes.append("Mates of assemblies that use the part were not looked at: release_status(where_used=...) names these, open and rebuild them.")
    return {**out, "note": " ".join(notes)}
