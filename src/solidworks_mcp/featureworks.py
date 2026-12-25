"""A feature history for a whole imported part, read out of its shape by FeatureWorks, an add-in of SolidWorks.

FeatureWorks puts features in the place of the import and answers how many, whatever came of them, and undo does not take them
back. So a copy of the body is kept, the part is measured before and after, and where it is not the same shape the copy takes
the place of the features. FeatureWorks wants an import with nothing beside it, and says in a message box what it cannot work
with. A box would keep SolidWorks waiting for somebody at the screen: therefore all of that is looked for here first."""

from __future__ import annotations

import contextlib
import math
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

import pywintypes

from . import geometry as g
from . import pmi
from .com import SW, is_busy, mm, to_mm
from .errors import SwError

_LINKED = "MBimport"  # an import that follows its file (3D Interconnect)
_IMPORTS = ("BaseBody", _LINKED)
_SKETCHES = ("ProfileFeature", "3DProfileFeature")
_EXTRUDES, _REVOLVES, _HOLES, _ROUNDS = 1, 4, 8, 16  # fwAutomaticRecognitionOptions_e; _ROUNDS are fillets and chamfers
_KEEP_FAILED = 2  # fwFeatureCreationOptions_e: without it FeatureWorks stops with a message when a feature has a rebuild error
_ON = 1e-6  # m: how far a point may be off a face to count as on it
_SPREAD = 12  # points that are compared of a free-form face
_A_MINUTE = 190  # faces that FeatureWorks reads and makes in a minute
MOST = 300  # faces of a part that is converted without asking
_PATIENCE = 60.0  # s for the dimensions of all sketches; one takes about a second
_PULLED = 1e-4  # mm: a sketch in which relations move something further than this was not quite straight


# ---------------------------------------------------------------------------------------------- the add-in


def _object() -> Any:
    from win32com.client import dynamic

    found = SW.app.GetAddInObject("FeatureWorks.FeatureWorksApp")
    return None if found is None else dynamic.Dispatch(getattr(found, "_oleobj_", found))


@contextlib.contextmanager
def _loaded() -> Iterator[None]:
    """Unless the user has the add-in loaded it is there for this only: while it is, SolidWorks offers to recognise features each
    time somebody opens a foreign file."""
    C = SW.C
    path = Path(SW.app.GetExecutablePath()) / "fworks" / "fworks.dll"
    if not path.is_file():
        raise SwError(f"FeatureWorks is not installed with this SolidWorks: {path} is missing. It belongs to SolidWorks Professional and Premium.")
    code = SW.app.LoadAddIn(str(path))
    if code == C.swLicenseError:
        raise SwError("There is no licence for FeatureWorks, which belongs to SolidWorks Professional and Premium.")
    if code not in (C.swSuccess, C.swAddinAlreadyLoaded):
        raise SwError(f"SolidWorks could not load FeatureWorks (code {code}). Try Tools > Add-Ins in SolidWorks.")
    try:
        if _object() is None:
            raise SwError("SolidWorks loaded FeatureWorks but gives no access to it, as when its licence is missing.")
        yield
    finally:
        if code == C.swSuccess:
            with contextlib.suppress(pywintypes.com_error):
                SW.app.UnloadAddIn(str(path))


def _recognise() -> int:
    """Let FeatureWorks put features in the place of the import; how many it recognised. The holes and the fillets are taken off
    first: asked for all at once it cuts them with the outline, as circles and arcs in one sketch."""
    works = _object()
    try:
        found = 0
        for _ in range(2):  # the first call after loading only makes it ready, and answers 0 whatever the part is
            if found := works.RecognizeFeatureAutomatic(_HOLES | _ROUNDS):
                break
        found += works.RecognizeFeatureAutomatic(_EXTRUDES | _REVOLVES)  # once: it fails inside when nothing of the body is left
        if found:
            works.CreateFeatures(_KEEP_FAILED)
        return found
    finally:
        works = None  # a reference that outlives the add-in would be released into nothing


# ---------------------------------------------------------------------------------------------- the part


def _own(doc: Any) -> list[Any]:
    """What was put into the tree, in its order: all after the origin that is no folder."""
    from .tools_inspect import _HIDDEN_TYPES

    out, begun = [], False
    for f in g.iter_features(doc):
        kind = f.GetTypeName2()
        if begun and kind not in _HIDDEN_TYPES:
            out.append(f)
        begun = begun or kind == "OriginProfileFeature"  # the default planes come before it, whatever the template calls them
    return out


def _on_import(f: Any) -> list[str]:
    """What the tree shows under the import and not beside it, as a cosmetic thread. One that follows its file has folders there."""
    out, sub = [], SW.cast(f.GetFirstSubFeature(), "IFeature")
    while sub is not None:
        if not sub.GetTypeName2().endswith("Folder"):
            out.append(sub.Name)
        sub = SW.cast(sub.GetNextSubFeature(), "IFeature")
    return out


def _unfit(doc: Any) -> str | None:
    """Why FeatureWorks cannot take the part as it is, None when it can."""
    from .tools_drawing import _dimxpert_part
    from .tools_select import _section_open

    own = _own(doc)
    imports = [f for f in own if f.GetTypeName2() in _IMPORTS]
    solids, sheets = g.bodies(doc, hidden=True), g.surface_bodies(doc, hidden=True)
    if not imports:
        return "there is no import in it" + (", it has its features already." if solids else ".")
    if others := [f.Name for f in own if f.GetTypeName2() not in _IMPORTS]:
        return (f"beside the import it has {g.some(others)}, and FeatureWorks takes an import with nothing beside it. The other kinds of `what` work in this part as it is; "
                "or import the file as a new part, convert that first, and build on it afterwards.")
    if on := _on_import(imports[0]):
        return (f"{g.some(on)} is on the import and would go with it. Delete it and put it on again after the conversion; or export the part as .x_t and import that, "
                "which holds the solid alone.")
    if (scheme := _dimxpert_part(doc, create=False)) is not None and scheme.GetAnnotationCount():
        return "it has a DimXpert scheme, which would lose all its faces. dimxpert(action='clear') takes it off; make it again after the conversion."
    if not solids:
        return "it has no solid body" + ("; knit_surfaces(form_solid=true) joins surfaces into one. Export that as .x_t and import it, then it can be converted." if sheets else ".")
    if len(solids) + len(sheets) > 1:
        return (f"it holds {len(solids)} solid and {len(sheets)} surface bodies, and FeatureWorks is given one solid at a time. Make a part of each first: "
                "delete_body(keep=true) leaves one, export that as .x_t and import it.")
    if not solids[0].Visible:
        return "its body is hidden; show it first."
    fault = SW.cast(solids[0].Check3, "IFaultEntity")
    if fault is not None and fault.Count:
        return f"SolidWorks finds {fault.Count} faults in its body (check_geometry lists them), and FeatureWorks needs a sound one."
    if len(names := doc.GetConfigurationNames() or ()) > 1:
        return f"it has {len(names)} configurations, and features would be made in one of them only. Delete the others first."
    if doc.SketchManager.ActiveSketch is not None:
        return "a sketch is open in it; finish_sketch closes it."
    if _section_open(doc):
        return "it is shown cut open; close the section view in SolidWorks first (View > Display > Section View)."
    if imports[0].IsFrozen() or imports[0].IsRolledBack() or any(imports[0].IsSuppressed2(SW.C.swThisConfiguration, None) or ()):
        return "its import is frozen, rolled back or suppressed; put that right in SolidWorks first."
    return None


def _points(face: Any, most: int = 1) -> list[list[float]]:
    """Points of a face away from its rim (m): the middles of the triangles it is shaded with, the largest one, or `most` spread over it."""
    t = list(face.GetTessTriangles(True) or ())
    corners = [[t[i:i + 3], t[i + 3:i + 6], t[i + 6:i + 9]] for i in range(0, len(t) - 8, 9)]
    corners = corners[::math.ceil(len(corners) / most)] if len(corners) > most > 1 else sorted(corners, key=g._cross_size)[-most:]
    middles = [face.GetClosestPointOn(*[sum(c) / 3 for c in zip(*k)]) for k in corners]
    return [list(q)[:3] for q in middles if q is not None] or [[mm(v) for v in g.face_info(face, 0)["point"]]]


def _reaches(face: Any, p: list[float]) -> bool:
    return (q := face.GetClosestPointOn(*p)) is not None and math.dist(q[:3], p) < _ON


class _Place(NamedTuple):
    """Where a face is."""

    face: Any
    surface: tuple
    points: list[list[float]]


def _places(faces: list[Any]) -> list[_Place]:
    from .tools_features import _surface_of

    return [_Place(f, s, _points(f, _SPREAD if s[0] == "other" else 1)) for f in faces for s in [_surface_of(f)]]


def _gone(places: list[_Place], among: list[_Place]) -> list[float] | None:
    """A point (mm) of the first of these faces that is on none of the others. The surface alone does not tell: both bores of a fork lie
    on one, and of a free-form face its points are all there is to compare. The likely faces are asked first, as each takes a while."""
    from .tools_features import _same_surface

    for p in places:
        apart = [not _same_surface(p.surface, a.surface) for a in among]
        for q in p.points:
            order = sorted(range(len(among)), key=lambda i: (apart[i], among[i].surface[0] != p.surface[0], min(math.dist(q, x) for x in among[i].points)))
            if not any(_reaches(among[i].face, q) for i in order):
                return [round(to_mm(v), 3) + 0.0 for v in q]
    return None


class _Shape(NamedTuple):
    """What tells whether a part is the same shape as before; lengths in mm."""

    volume: float | None
    faces: int
    box: list[float]


def _shape(doc: Any) -> _Shape:
    from .tools_features import _volume
    from .tools_inspect import _extent

    lo, hi = _extent([(b, None) for b in g.bodies(doc)]) or ([0.0] * 3, [0.0] * 3)
    return _Shape(_volume(doc), len(g.faces(doc)), [round(to_mm(v), 4) + 0.0 for v in lo + hi])


def _other(doc: Any, was: _Shape, places: list[_Place]) -> str | None:
    """What makes the part another shape than it `was`, None when it is the same one; `places` are the faces of the copy that was kept
    of the import. The number of faces may differ: a STEP file has a bore in two halves, and a hole has one face. So may their
    kind: in an IGES file the bore is a surface of revolution."""
    now = _shape(doc)
    if now.volume is None or was.volume is None:
        return "its volume could not be read"
    if abs(now.volume - was.volume) > max(0.01, 1e-5 * was.volume):
        return f"its volume would be {now.volume:.7g} mm3 instead of {was.volume:.7g}"
    if any(abs(a - b) > 1e-3 for a, b in zip(now.box, was.box)):
        return "its outside size would change"
    new = _places(g.faces(doc))
    if at := _gone(places, new):
        return f"its face at {at} would not be there any more"
    if at := _gone(new, places):
        return f"it would have a face at {at} that it does not have now"
    return None


# ---------------------------------------------------------------------------------------------- what is on its faces


class _On(NamedTuple):
    """Something that is on a face: a colour, or an annotation by its name. The face is told by its surface and a point on it (m)."""

    what: Any
    label: str
    surface: tuple
    point: list[float]


def _on(face: Any, what: Any, label: str) -> _On:
    from .tools_features import _surface_of

    return _On(what, label, _surface_of(face), _points(face)[0])


def _material(doc: Any) -> str:
    """The material that somebody gave the body itself and not the part."""
    body = g.bodies(doc)[0]  # the only configuration: by its name, and by "", as SolidWorks' help has it for a part with one
    return next((m for c in (doc.GetConfigurationNames()[0], "") if (m := body.GetMaterialPropertyName(c)[0])), "")


def _lost(doc: Any, material: str) -> list[str]:
    """What there is to say when the body that is there now does not have the material of the one before. IBody2.SetMaterialProperty answers
    that it has put one on, and the body has none."""
    if not material or material == (_material(doc) or SW.part(doc).GetMaterialPropertyName2("")[0]):
        return []
    return [f"The body had a material of its own, {material}, which is gone: give the part that material (set_material), or give it to the body again in SolidWorks."]


def _colours(doc: Any) -> tuple[list[float] | None, list[_On]]:
    """The colour of the body, if it is not that of the part, and those of single faces."""
    whole = g.bodies(doc)[0].MaterialPropertyValues2 or _own(doc)[0].GetMaterialPropertyValues2(SW.C.swThisConfiguration, None)
    whole = list(whole) if whole and whole[0] >= 0 else None  # an import without a colour of its own answers -1
    return whole, [_on(f, (list(c), f.GetArea()), "colour") for f in g.faces(doc) if (c := f.MaterialPropertyValues)]


def _annotated(doc: Any) -> list[_On]:
    """The datums, tolerances and finishes that are on one face."""
    out = []
    for a in pmi.annotations(doc):
        on = [e for e in a.GetAttachedEntities3() or [] if e is not None]
        if not a.IsDangling() and len(on) == 1 and (face := SW.try_cast(on[0], "IFace2")) is not None:
            out.append(_on(face, a.GetName(), pmi.label(a)))
    return out


def _put_on(doc: Any, colours: tuple[list[float] | None, list[_On]], notes: list[_On], said: list[str]) -> list[str]:
    """Give the body and the faces that are there now what was on those in their place. Names the annotations of the part that hang,
    and adds to `said` the faces that cannot have their colour."""
    import pythoncom
    from win32com.client import VARIANT

    from .tools_features import _dispatch_array, _same_surface, _surface_of

    whole, single = colours
    faces = [(f, _surface_of(f)) for f in g.faces(doc)] if single or notes else []
    values = lambda c: VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, c)

    def at(o: _On) -> Any:
        return next((f for f, s in faces if ("other" in (s[0], o.surface[0]) or _same_surface(s, o.surface)) and _reaches(f, o.point)), None)

    if whole:
        g.bodies(doc)[0].MaterialPropertyValues2 = values(whole)
    onto: dict[int, tuple[Any, list[_On]]] = {}
    for c in single:
        if (face := at(c)) is not None:
            onto.setdefault(id(face), (face, []))[1].append(c)
    for face, was in onto.values():  # one flat face now can have been several in the import, of other colours or of none
        if all(c.what[0] == was[0].what[0] for c in was) and sum(c.what[1] for c in was) > 0.99 * face.GetArea():
            face.MaterialPropertyValues = values(was[0].what[0])
        else:
            said.append(f"The face at {[round(to_mm(v), 3) + 0.0 for v in was[0].point]} was several in the import that were not all painted alike, and has no colour of its own now.")
    there = {n.what: n for n in notes}
    hang = []
    for a in pmi.annotations(doc):
        if a.IsDangling():
            if (n := there.get(a.GetName())) and (face := at(n)) is not None:
                with contextlib.suppress(pywintypes.com_error):  # then it still hangs, and is named
                    a.SetAttachedEntities(_dispatch_array([face]))
            if a.IsDangling():
                hang.append(pmi.label(a))
    return hang


# ---------------------------------------------------------------------------------------------- the conversion


def _reason(e: Exception) -> str:
    """An error as the reason for something that has been put right since: without the advice to look for what is half done."""
    from .registry import _explain

    if isinstance(e, pywintypes.com_error) and not is_busy(e):
        return f"SolidWorks COM error {e.args[0] & 0xFFFFFFFF:#010x} ({e.args[1]})"
    return _explain("convert_to_features", e).rstrip(".")


def _unlink(doc: Any, f: Any) -> None:
    """FeatureWorks sees no body in an import that follows its file. With the link broken the same body is an import like any other."""
    code = f.BreakLink(False, True)
    if any(x.GetTypeName2() == _LINKED for x in _own(doc)):
        raise SwError(f"SolidWorks did not break the link of the import to its file (code {code}), and FeatureWorks does not read an import that has one. "
                      "Import the file with 3D Interconnect switched off (Tools > Options > System Options > Import), or as .x_t.")


def _put_back(doc: Any, body: Any, name: str) -> None:
    """Take out all features and make the import again from the copy of its body."""
    if doc.SketchManager.ActiveSketch is not None:
        doc.SketchManager.InsertSketch(True)
    ext, C = SW.cast(doc.Extension, "IModelDocExtension"), SW.C
    for n in reversed([f.Name for f in _own(doc)]):
        if (f := g.feature_by_name(doc, n)) is not None:  # a sketch goes with its feature
            doc.ClearSelection2(True)
            f.Select2(False, 0)
            ext.DeleteSelection2(C.swDelete_Absorbed + C.swDelete_Children)
    if left := [f.Name for f in _own(doc)]:
        raise SwError(f"{g.some(left)} cannot be deleted.")
    f = SW.cast(SW.part(doc).CreateFeatureFromBody3(body, False, 0), "IFeature")
    if f is None:
        raise SwError("SolidWorks made no import of the copy that was kept of its body.")
    f.Name = name


class _Lines(NamedTuple):
    """Where the points of a sketch are and how long its lines (m): what relations change in it."""

    points: list[tuple[float, float]]
    lengths: list[float]


class _Drawn(NamedTuple):
    """A sketch: whether it is defined ('free' when not, 'late' when there was no time for it, 'left' when it got no dimensions because
    they change it), and how far (mm) relations pulled something in it."""

    name: str
    state: str
    pulled: float = 0.0


def _sketches(doc: Any) -> list[tuple[str, Any]]:
    """The outlines of the features, then the positions of the holes."""
    from .tools_features import _placement_sketch

    own = _own(doc)
    holes = [_placement_sketch(f) for f in own if f.GetTypeName2() == "HoleWzd"]
    return [(f.Name, SW.cast(f.GetSpecificFeature2(), "ISketch")) for f in own if f.GetTypeName2() == "ProfileFeature"] + [(sub.Name, sketch) for sub, sketch in holes]


def _lines(sketch: Any) -> _Lines:
    return _Lines([(p.X, p.Y) for p in SW.cast_all(sketch.GetSketchPoints2() or [], "ISketchPoint")],
                  [s.GetLength() for s in SW.cast_all(sketch.GetSketchSegments() or [], "ISketchSegment")])


def _moved(was: _Lines, now: _Lines) -> float:
    """How far (mm) something in a sketch is from where it was."""
    if (len(was.points), len(was.lengths)) != (len(now.points), len(now.lengths)):
        return math.inf
    return to_mm(max([0.0, *(math.dist(a, b) for a, b in zip(was.points, now.points)), *(abs(a - b) for a, b in zip(was.lengths, now.lengths))]))


def _loosen(sketch: Any, was: _Lines) -> None:
    """Take relations and dimensions out of the open sketch, and put its points back to where they were."""
    SW.cast(sketch.RelationManager, "ISketchRelationManager").DeleteAllRelations()
    for _ in range(3):  # the ends of an arc go along with each other
        for p, at in zip(SW.cast_all(sketch.GetSketchPoints2() or [], "ISketchPoint"), was.points):
            if math.dist((p.X, p.Y), at) > 1e-10:
                p.SetCoords(*at, 0.0)
        for s, length in zip(SW.cast_all(sketch.GetSketchSegments() or [], "ISketchSegment"), was.lengths):  # no point of a full circle tells its radius
            if abs(s.GetLength() - length) > 1e-10 and s.GetType() == SW.C.swSketchARC and (arc := SW.cast(s, "ISketchArc")).IsCircle() == 1:
                arc.SetRadius(length / math.tau)
        if _moved(was, _lines(sketch)) < _PULLED:
            break


def _dimension(doc: Any, made: list[_Lines], define: bool = True) -> list[_Drawn]:
    """Give the sketches relations and dimensions, which FeatureWorks makes without any. A sketch that they change is `made` again as
    it was, without them, and with define=False all are: relations of FeatureWorks itself can pull at the next rebuild."""
    from .tools_sketch import _fully_define, active_sketch, edit_sketch, sketch_status

    until = time.monotonic() + _PATIENCE
    out = []
    for (name, sketch), was in zip(_sketches(doc), made):
        if sketch.Is3D():  # the position of a hole in a round face cannot be defined in this way
            out.append(_Drawn(name, "free"))
            continue
        if define and time.monotonic() > until:
            out.append(_Drawn(name, "late"))
            continue
        edit_sketch(name)
        sketch = active_sketch(doc)
        if define:
            _fully_define(doc)
        pulled = _moved(was, _lines(sketch))
        if not define or pulled > _PULLED:
            _loosen(sketch, was)
            out.append(_Drawn(name, "left", pulled))
        else:
            out.append(_Drawn(name, "defined" if sketch_status(sketch) == "fully_defined" else "free"))
        doc.SketchManager.InsertSketch(False)  # the features are built again once, after the last one: finish_sketch takes three times as long
    # Only a forced rebuild sees what a sketch closed in this way has changed. After any other SolidWorks says that nothing is left
    # to rebuild, and the part still has the shape from before the relations.
    doc.ForceRebuild3(False)
    return out


def _defined(doc: Any, was: _Shape, places: list[_Place]) -> tuple[list[_Drawn], list[str]]:
    """Give the sketches dimensions as far as the part stays the same shape, and what there is to say of the others."""
    made = [_lines(sketch) for _, sketch in _sketches(doc)]  # nothing has solved them yet
    try:
        sketches, other = _dimension(doc, made), _other(doc, was, places)
        why = f"with them the part would be another shape, as {other}" if other else None
    except (SwError, pywintypes.com_error) as e:
        if SW.session() is None:
            raise
        why = _reason(e)
    if why:
        sketches = _dimension(doc, made, define=False)
        if other := _other(doc, was, places):
            raise SwError(f"with its features the part would be another shape after the next rebuild: {other}")
    of = lambda state: [s for s in sketches if s.state == state]  # noqa: E731
    names = lambda state: g.some([s.name for s in of(state)])  # noqa: E731
    said = []
    if left := of("left"):
        far = max(s.pulled for s in left)
        why = why or f"relations would {f'pull straight what is up to {far:.2g} mm off' if math.isfinite(far) else 'change what is drawn'}, and the part would be another shape"
        said.append(f"{names('left')} {'has' if len(left) == 1 else 'have'} no dimensions: {why}.")
    if of("late"):
        said.append(f"There was no time to give {names('late')} dimensions, so it is not known whether relations would change the shape. Save the part, then edit_sketch and "
                    "finish_sketch(fully_define=true), one sketch at a time: when volume_mm3 is not that of `after` any more, or list_sketch(sketch=...) gives a point "
                    "another place than before (a hole that moves keeps the volume), relations pulled straight what is slightly off. Go back to the saved file then, and leave that sketch as it is.")
    if of("free"):
        said.append(f"Not all of {names('free')} is defined: list_sketch shows what is free, modify_sketch adds relations and dimensions.")
    return sketches, said


def _name_holes(doc: Any) -> None:
    """Name the holes after their size, as the hole tool does with sizes of one's own: FeatureWorks takes the screw that is nearest
    in the tables, and calls a hole of 6 mm '#10 Clearance Hole1'."""
    from .tools_features import _hole_data, _hole_measure

    for f in [f for f in _own(doc) if f.GetTypeName2() == "HoleWzd"]:
        data = _hole_data(f)
        bore, wide, deep, sunk = (_hole_measure(data, n) for n in (("HoleDiameter", "ThruHoleDiameter", "Diameter"), ("CounterBoreDiameter",), ("CounterBoreDepth",), ("CounterSinkDiameter",)))
        if bore is None:
            continue
        name = (f"Counterbore {bore:g} x {wide:g} x {deep or 0:g}" if wide else f"Countersink {bore:g} x {sunk:g}" if sunk else f"Ø{bore:g}") + " Hole"
        f.Name = next(n for i in range(1, 10000) if g.feature_by_name(doc, n := f"{name}{i}") is None)


def _rows(doc: Any) -> tuple[list[dict], dict | None]:
    """The features with the dimensions that change them, and what is left of the import."""
    from .tools_convert import _dimensions
    from .tools_features import _hole_data, _surface_of, feature_error

    rows, left = [], None
    for f in _own(doc):
        if (kind := f.GetTypeName2()) in _SKETCHES:  # their dimensions are listed with the feature they belong to
            continue
        if kind in _IMPORTS:
            surfaces = [_surface_of(SW.cast(x, "IFace2"))[0] for x in f.GetFaces() or ()]
            left = {"feature": f.Name, "faces": len(surfaces), "surfaces": {("free-form" if s == "other" else s): surfaces.count(s) for s in dict.fromkeys(surfaces)}}
            continue
        row: dict[str, Any] = {"feature": f.Name, "type": kind}
        if kind == "HoleWzd":
            row["count"] = _hole_data(f).GetSketchPointCount()
        row["dimensions"] = {d["name"].rsplit("@", 1)[0]: round(float(d["value"]), 4) + 0.0 for d in _dimensions(f)}
        if err := feature_error(f):
            row["rebuild"] = err
        rows.append(row)
    return rows, left


def _features(doc: Any, was: _Shape, places: list[_Place]) -> None:
    found = _recognise()
    if not found:
        raise SwError("it recognised no feature in this part")
    if all(f.GetTypeName2() in _IMPORTS for f in _own(doc)):
        raise SwError(f"it recognised {found} features and made none of them")
    if why := _other(doc, was, places):
        raise SwError(f"with its features the part would be another shape: {why}")


def convert(doc: Any, break_references: bool, max_faces: int) -> dict:
    """Put features in the place of the import that a part consists of."""
    from .registry import _explain
    from .tools_doc import _preferences, _users

    if why := _unfit(doc):
        raise SwError(f"FeatureWorks cannot take this part: {why}")
    if (n := len(g.faces(doc))) > max_faces:
        raise SwError(f"The part has {n} faces. FeatureWorks took a minute for {_A_MINUTE}, and the time grows with the square of their number: this would be about "
                      f"{max(1, round((n / _A_MINUTE) ** 2))} min, in which SolidWorks does not answer. Give max_faces={n} to convert it all the same, or convert single things by their faces.")
    path = doc.GetPathName()
    users = _users(path) if path else []
    if users and not break_references:
        raise SwError(f"{g.some(users)} {'uses' if len(users) == 1 else 'use'} this part, and every face of it will be a new one: mates on them break and dimensions in drawings hang. "
                      "Nothing was changed. Convert a copy of the file, or give break_references=true and put those mates and dimensions right afterwards.")
    notes: list[str] = []
    with _loaded(), _preferences(toggles={SW.C.swFullyConstrainedSketchMode: False}):  # with it on FeatureWorks refuses, in a box
        # an error in here changes nothing: the link of the import to its file is still there
        was = _shape(doc)
        colours, annotated, material = _colours(doc), _annotated(doc), _material(doc)
        body = SW.cast(g.bodies(doc)[0].Copy(), "IBody2")
        places = _places(SW.cast_all(body.GetFaces(), "IFace2"))
        f = _own(doc)[0]
        name = f.Name
        if f.GetTypeName2() == _LINKED:
            _unlink(doc, f)
            notes.append(f"The import no longer follows its file ({name}): FeatureWorks does not read one that does, and SolidWorks cannot link it again.")
            try:
                why = _unfit(doc)
                if others := [x.Name for x in _own(doc) if x.GetTypeName2() not in _IMPORTS]:  # planes, axes and curves of the file, which were inside the import
                    why = f"{g.some(others)} came with the file and {'stands' if len(others) == 1 else 'stand'} beside the import now. Delete that (feature_action) and call again."
                name = _own(doc)[0].Name
            except Exception as e:
                if SW.session() is None:
                    raise
                raise SwError(f"Nothing was converted: {_reason(e)}. {notes[0]}") from e
            if why:
                raise SwError(f"FeatureWorks cannot take this part: {why} {notes[0]}")
        try:
            _features(doc, was, places)
            sketches, said = _defined(doc, was, places)
            _name_holes(doc)
            hang = _put_on(doc, colours, annotated, said)
            rows, left = _rows(doc)
            now = _shape(doc)
            said += _lost(doc, material)
        except BaseException as e:
            if SW.session() is None:
                raise
            hang, bare = [], None
            try:
                if [x.Name for x in _own(doc)] != [name]:
                    _put_back(doc, body, name)
            except Exception as stuck:
                raise SwError(f"FeatureWorks failed ({_reason(e) if isinstance(e, Exception) else 'it was interrupted'}), and the import could not be put back: "
                              f"{_explain('convert_to_features', stuck).rstrip('.')}. Close the part without saving it, or import the file again.") from e
            try:
                hang = _put_on(doc, colours, annotated, notes)
            except Exception as lost:  # the import is back all the same
                if SW.session() is None:
                    raise
                bare = _reason(lost)
            with contextlib.suppress(Exception):  # said also when the rest did not go on
                notes += _lost(doc, material)
            if not isinstance(e, Exception):
                raise
            told = [f"Nothing was converted, the part has its import back. FeatureWorks: {_reason(e)}.", *notes]
            if bare:
                told.append(f"Its colours, datums and tolerances could not all be put on it again ({bare}): look them over.")
            if hang:
                told.append(f"What hangs without its face now: {g.some(hang)}.")
            raise SwError(" ".join(told) + " Single holes, fillets and pockets can still be converted by their faces (recognize_features, then what='holes').") from e
    show = lambda s: {"volume_mm3": s.volume, "faces": s.faces, "size_mm": [round(b - a, 3) for a, b in zip(s.box, s.box[3:])]}
    out: dict[str, Any] = {"converted": rows, "before": show(was), "after": show(now)}
    if left:
        out["left_as_import"] = left
        notes.append(f"{left['feature']} is what FeatureWorks did not recognise: it has no dimensions; move_faces and delete_faces change it.")
    if open_ := [s.name for s in sketches if s.state != "defined"]:
        out["not_fully_defined"] = open_
    notes += said
    if hang:
        out["dangling"] = hang
        notes.append("What is under `dangling` lost its face; delete it and make it again.")
    if users:
        notes.append(f"Check the mates and dimensions in {g.some(users)}: those on faces of this part are broken.")
    elif path:
        notes.append("Files that use this part and are not open lose their mates and dimensions on its faces once it is saved: release_status(where_used=...) names them.")
    if notes:
        out["note"] = " ".join(notes)
    return out
