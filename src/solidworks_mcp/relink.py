"""A new revision of a supplier's file in an import that a part already holds, so that the features built on it stay.

SolidWorks keeps the file of a STEP, IGES or ACIS import as a link (3D Interconnect), and reads it again when it has
changed. The link stays with that file: for an import of these formats SolidWorks takes no other one. All faces are new
ones afterwards, even when the file says the same as before, and every sketch, datum and tolerance on them hangs where it
was. So each is put on the face that is in the place of its old one. Where the new revision has none, what hangs or fails
is named, and unless it is asked to stay the part is opened again as it was saved."""

from __future__ import annotations

import contextlib
import itertools
import math
import re
from pathlib import Path
from typing import Any, NamedTuple

import pywintypes

from . import geometry as g
from . import pmi
from .com import SW, doc_kind, mm, to_mm
from .errors import SwError
from .registry import app

LINKED = (".step", ".stp", ".igs", ".iges", ".sat")  # of the formats import_file reads, those that come with a link
_HANGS = "warning: Unknown"  # how SolidWorks marks a sketch that lost its face, and the feature made of it
_HUNG = "hangs where it was"
_ON, _NEAR = 1e-7, 5e-6  # m: how far a point may be off the old face to count as on it; off the new one, or from where it was


class _Note(NamedTuple):
    """A datum, tolerance or finish: what it is, whether it hangs, and the face it is on, if that is a single one."""

    label: str
    lost: bool
    face: dict | None


class _OnFace(NamedTuple):
    """A sketch on a face of the import: the feature it belongs to and whether that is suppressed, the face, its points and how it is
    turned, and what tells whether the new face reaches as far (see _held)."""

    owner: str
    suppressed: bool
    face: dict
    points: list[list[float]]
    turn: list[float]
    held: list[list[list[float]]]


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
    return None if face is None else _noted(face)


def _info(face: Any) -> dict:
    """The description of a face, with a normal that is not rounded: a long way along the face its fifth place counts."""
    info = g.face_info(face, 0)
    return info | {"normal": list(face.Normal)} if info["type"] == "plane" else info


def _noted(face: Any) -> dict:
    """An old face, to find it again: its description, and points on it (m). A flat one has several, spread over its larger
    shading triangles, because the new revision can have a hole in any of them."""
    info = _info(face)
    spots = [[mm(c) for c in info["point"]]]
    if info["type"] == "plane":
        t = list(face.GetTessTriangles(True) or ())
        corners = sorted(([t[i:i + 3], t[i + 3:i + 6], t[i + 6:i + 9]] for i in range(0, len(t) - 8, 9)), key=g._cross_size, reverse=True)
        spots += [[(u * a + v * b + w * c) / (u + v + w) for a, b, c in zip(*k)] for k in corners[:6] for u, v, w in ((1, 1, 1), (4, 1, 1), (1, 4, 1), (1, 1, 4))]
    return info | {"spots": spots}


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
            info = _info(f)
            if info.get("feature") == name and _alike(old, info):
                out.append((info, f))
    return out


def _off(faces: list[Any], point: list[float]) -> float:
    """How far a point is from the nearest of these faces; both in metres."""
    on = [f.GetClosestPointOn(*point) for f in faces]
    return min((math.dist(point, list(q)[:3]) for q in on if q is not None), default=math.inf)


def _in_place(doc: Any, name: str, old: dict, points: list[list[float]]) -> tuple[list[Any], list[Any]]:
    """The faces like the old one, of flat ones those in its plane, and which of them most of these points lie on. That is none when
    no point lies on any: a pad beside it in the same plane is no substitute."""
    level = []
    for info, f in _like(doc, name, old):
        middle = [mm(c) for c in info["point"]]
        if "normal" not in info or any(abs(sum(n * (a - b) for n, a, b in zip(info["normal"], p, middle))) < _NEAR for p in points):
            level.append(f)
    on = [sum(_off([f], p) < _NEAR for p in points) for f in level]
    return level, [f for f, n in zip(level, on) if n and n == max(on)]


def _sketches(doc: Any) -> dict[str, tuple[Any, Any]]:
    """The flat sketches by name, each with the feature it belongs to: the position of a hole is a sketch below the hole."""
    out = {}
    for f in g.iter_features(doc):
        own, sub = [f], f.GetFirstSubFeature()
        while sub is not None:
            own.append(SW.cast(sub, "IFeature"))
            sub = own[-1].GetNextSubFeature()
        out |= {s.Name: (f, s) for s in own if s.GetTypeName2() == "ProfileFeature"}  # one that a feature uses comes twice
    return out


def _points(sketch: Any) -> tuple[Any, list[list[float]]]:
    """The frame of a sketch, and its points in that (m)."""
    from .tools_sketch import SketchFrame

    return SketchFrame(sketch), [[p.X, p.Y, p.Z] for p in SW.cast_all(sketch.GetSketchPoints2() or [], "ISketchPoint")]


def _aids(sketch: Any) -> list[list[float]]:
    """The points of a sketch that say nothing of its shape: the ends of construction lines and the centres of arcs."""
    from .tools_sketch import _item_points

    aids, shape = [], []
    for s in SW.cast_all(sketch.GetSketchSegments() or [], "ISketchSegment"):
        points = _item_points(s)  # of an arc the centre comes first, of a circle it is the only one
        arc = s.GetType() == SW.C.swSketchARC and len(points) > 1
        n = len(points) if s.ConstructionGeometry else 1 if arc else 0
        aids += points[:n]
        shape += points[n:]
    return [p for p in aids if all(math.dist(p, q) > 1e-9 for q in shape)]


def _held(level: list[Any], own: list[Any], frame: Any, points: list[list[float]], aids: list[list[float]]) -> list[list[list[float]]]:
    """What has to lie on the new face because it lay on the old one, or on one beside that in its plane: points of the shape, and where
    a feature of the part's own has cut the face away or covers it, a ring round there. Each is a stretch of points of which some may be
    gone at the ends: of a ring that already ran over the edge, a shorter plate leaves less. A ring round a point past the edge, such
    as an outer corner of an open slot, only touches the face and says nothing, and a bore of the import may change."""
    out = []
    for at in points:
        p = frame.to_model(at)
        if (d := _off(level, p)) < _ON:
            out += [] if any(math.dist(at, a) < 1e-9 for a in aids) else [[p]]
        elif d < math.inf:
            turns = [math.pi / 12 * (k + 0.5) for k in range(24)]  # between the angles that drawings have
            ring = [frame.to_model([at[0] + d * math.cos(t), at[1] + d * math.sin(t), at[2]]) for t in turns]
            on = [_off(level, q) < _ON for q in ring]
            first = on.index(False) if False in on else 0
            runs = [[ring[k % 24] for k in run] for there, run in itertools.groupby(range(first, first + 24), key=lambda k: on[k % 24]) if there]
            for run in runs:
                if len(run) > 1 and _off(own, run[0]) < _ON:
                    out += [[q] for q in run] if len(run) == 24 else [run]
    return out


def _on_faces(doc: Any, name: str) -> tuple[dict[str, _OnFace], list[str]]:
    """The sketches on faces that the import brought, and the suppressed features of which SolidWorks does not say where their sketch is."""
    out, unknown = {}, []
    own = [f for f in g.faces(doc) if (by := f.GetFeature()) is not None and SW.cast(by, "IFeature").Name != name]
    for n, (owner, s) in _sketches(doc).items():
        sketch = SW.cast(s.GetSpecificFeature2(), "ISketch")
        on, kind = sketch.GetReferenceEntity(0)
        if on is None and owner.IsSuppressed():
            unknown.append(owner.Name)
        if on is None or kind != SW.C.swSelFACES:
            continue
        face = SW.cast(on, "IFace2")
        if (old := _noted(face)).get("feature") == name:
            frame, points = _points(sketch)
            suppressed = bool(owner.IsSuppressed())  # then nothing is cut round a hole, whose middle can be the end of a construction line
            held = _held(_in_place(doc, name, old, old["spots"])[0], own, frame, points, [] if suppressed else _aids(sketch))
            out[n] = _OnFace(owner.Name, suppressed, old, [frame.to_model(p) for p in points], sum(frame.R, []), held)
    return out, [n for n in dict.fromkeys(unknown) if n not in {s.owner for s in out.values()}]


def _put_back(doc: Any, name: str, sketches: dict[str, _OnFace], notes: dict[str, _Note]) -> tuple[list[str], dict[str, str]]:
    """Put what hangs on the faces that are now where the old ones were: what was put back, and what is wrong with the features for
    which that did not come out."""
    from .tools_features import _dispatch_array

    done, wrong, ext = [], {}, SW.cast(doc.Extension, "IModelDocExtension")
    sketch = lambda feature: SW.cast(feature.GetSpecificFeature2(), "ISketch")  # noqa: E731
    for n, was in sketches.items():
        s = _sketches(doc)[n][1]
        if sketch(s).GetReferenceEntity(0)[0] is not None:
            continue
        level, best = _in_place(doc, name, was.face, sum(was.held, []) or was.face["spots"])
        if not best or len(best) > 1 and not was.held:  # with holes on both sides of a new groove either half will do
            wrong[n] = _HUNG
            continue
        beyond = any(len("".join(" x"[_off(level, p) < _NEAR] for p in run).split()) != 1 for run in was.held)  # one unbroken stretch has to be left of each
        doc.ClearSelection2(True)
        try:
            put = s.Select2(False, 0) and SW.cast(best[0], "IEntity").Select4(True, None) and ext.ChangeSketchPlane(SW.C.swThisConfiguration, None)
        except pywintypes.com_error:
            put = False
        if not put:
            wrong[n] = f"{_HUNG}: SolidWorks did not put it on the new face"
            continue
        SW.rebuild(doc)  # which makes the faces anew
        frame, points = _points(sketch(_sketches(doc)[n][1]))
        moved = max((math.dist(p, frame.to_model(q)) for p, q in zip(was.points, points)), default=0.0)
        if moved > _NEAR:
            wrong[n] = f"moved {to_mm(moved):.3g} mm on its new face"
        elif math.dist(was.turn, sum(frame.R, [])) > 2e-5:  # _alike takes a face for the old one up to 1e-5 off
            wrong[n] = "turned on its new face"
        elif beyond:
            wrong[n] = "reaches beyond the edge of its new face"
        else:
            done.append(was.owner)
    doc.ClearSelection2(True)
    for a in pmi.annotations(doc) if notes else ():
        note = notes.get(a.GetName())
        if note is None or note.face is None or not a.IsDangling():
            continue
        best = _in_place(doc, name, note.face, note.face["spots"])[1]
        with contextlib.suppress(pywintypes.com_error):  # then it still hangs, and is told as such
            if len(best) == 1 and a.SetAttachedEntities(_dispatch_array(best)) and not a.IsDangling():
                done.append(note.label)
    wrong = {sketches[n].owner: ("suppressed, " if sketches[n].suppressed else "") + why for n, why in wrong.items()}
    return [n for n in dict.fromkeys(done) if n not in wrong], wrong


def _linked_to(own: str, feature: str, path: Path) -> str:
    """Refuse a file that the part is not linked to: SolidWorks answers that the parameters are not available, and nothing changes.
    Of several imports each has the name of its file; when none is named so, the answer is what the user has to be told."""
    from .tools_doc import uses

    linked = [f for f in dict.fromkeys(uses(own, all_levels=False)) if f.suffix.lower() in LINKED]
    linked = [f for f in linked if f.name.casefold() == re.sub(r"<\d+>$", "", feature).casefold()] or linked
    if not linked:
        raise SwError(f"SolidWorks does not say which file '{feature}' is linked to. Import the new file as a new part.")
    if path.resolve() not in {f.resolve() for f in linked}:
        that = f"'{linked[0]}'" if len(linked) == 1 else "<that file>"
        raise SwError(f"'{feature}' is linked to {' or '.join(map(str, linked))}, and SolidWorks takes no other file for it. Save {path.name} over that file (keep the old "
                      f"revision under another name), then call import_file(path={that}, replace='{feature}').")
    return "" if len(linked) == 1 else f"The part is linked to {' and '.join(map(str, linked))}, and SolidWorks does not say which of them '{feature}' is read from."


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
    app().path(own, must_exist=True)  # a part that was opened by hand can be where open_document may not go, and once closed it would stay closed
    doubt = _linked_to(own, feature.Name, path)
    C = SW.C
    toggles = {C.swMultiCAD_Enable3DInterconnect: True, C.swImportNeutralAnalyticalConversion: True}
    volume, wrong, annotated, (sketches, unknown) = _volume(doc), _wrong(doc), _annotated(doc), _on_faces(doc, feature.Name)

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

    def read() -> dict:
        _read_again(doc, name)
        again, unfit = _put_back(doc, _import(doc, name).Name, sketches, annotated or {})
        failing = {n: _HUNG if e == _HANGS else e for n, e in _wrong(doc).items() if wrong.get(n) != e}
        failing |= {n: why for n, why in unfit.items() if failing.get(n, _HUNG) == _HUNG}  # the tree shows nothing new on what is suppressed or had a warning before
        broken = [f"{n} ({why})" for n, why in failing.items()]
        now = _annotated(doc)
        looked = annotated is not None and now is not None
        loose = [a.label for n, a in now.items() if a.lost and n in annotated and not annotated[n].lost] if looked else []
        if (broken or loose) and not keep_broken:
            why = [f"these features lose their place or fail: {', '.join(broken)}"] if broken else []
            why += [f"these annotations lose the face they were put on: {', '.join(loose)}"] if loose else []
            raise SwError(f"{', and '.join(why)}. keep_broken=true keeps the new geometry, for them to be repaired.")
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
            notes.append("What hangs stays where it was and does not follow the new shape: Edit Sketch Plane in SolidWorks puts its sketch on another face. What reaches beyond its new "
                         "face, moved or turned is on that face now: change its sketch. A feature with an error, such as a fillet whose edge is a new one, adds nothing to the part: "
                         "delete it and make it again.")
        if unknown:
            notes.append(f"Suppressed, and SolidWorks did not say before which face they are on: {', '.join(unknown)}. Look at each when you unsuppress it.")
        if not looked:
            notes.append("Whether its datums and tolerances still have their faces could not be read: look at each.")
        elif gone := [a.label for n, a in annotated.items() if n not in now]:  # no fault by itself: a file can bring annotations of its own, and its next revision others
            notes.append(f"No longer in the part: {', '.join(gone)}. Put those that were yours on their faces again (add_datum, add_geometric_tolerance, add_surface_finish).")
        if after == volume:
            notes.insert(0, "The volume is the same as before, so check that the new revision differs at all.")
        if len(names := doc.GetConfigurationNames() or ()) > 1:
            notes.append(f"Only the active configuration was looked at, not the other {len(names) - 1}.")
        if doubt:
            notes.append(doubt)
        notes.append("Mates of assemblies that use the part were not looked at: release_status(where_used=...) names these, open and rebuild them.")
        return {**out, "note": " ".join(notes)}

    with _preferences(toggles=toggles):
        if not feature.Is3DInterconnectUpdateAvailable:
            raise SwError(f"{path.name} has not changed since '{feature.Name}' was read from it. Save the new revision over {path} (keep the old one under another name), then call this again. {doubt}".strip())
        try:
            return read()
        except Exception as e:  # noqa: BLE001 - whatever it is, the part holds the new file by now and what is on it hangs
            failed = str(e) if isinstance(e, SwError) else f"{type(e).__name__}: {e}."
    raise take_back(failed)
