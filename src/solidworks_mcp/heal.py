"""What is wrong with the bodies of a part, and where: faults of faces and edges, openings that keep a skin from being a solid,
edges that hang together only by a tolerance. And mending what an import brought with it, compared with what was there before.

SolidWorks has two ways to mend. Its import diagnosis works on the import itself, sews loose sheets, puts loose edges back on
their faces and closes every gap by itself, without a thought for what the missing face was. So where the edges round the gaps
give the missing faces away (see missing.py), those are made instead and knitted in."""

from __future__ import annotations

import contextlib
import math
from functools import cached_property
from typing import Any, NamedTuple

from . import geometry as g
from . import missing
from .com import SW, const_names, mm, to_mm
from .errors import SwError

MOST = 20  # faults, openings or gaps named of one body
LOOSE = 0.005  # mm: edges whose faces are further apart than this are worth telling
_EDGES = 2500  # edges asked how loose they are, and
_OPEN = 1000  # open edges described, at most: each takes some milliseconds, and some tens of them
_IMPORTS = ("MBimport", "BaseBody", "RefSurface")  # features that hold what a file brought: linked to it, and no longer linked as a solid or a surface
_ROUNDS = 4
_WIDEST = 0.1  # mm: the widest gap that SolidWorks knits

# what SolidWorks' body check finds, by the names of swFaultEntityErrorCode_e
_FAULTS = {
    "swBodyCorrupt": "the data of the body is corrupt", "swBodyInvalidIdentifiers": "the body has invalid or double identifiers",
    "swBodyInsideOut": "the body is inside out", "swBodyRegionsInconsistent": "the regions of the body contradict each other",
    "swEdgeNonPeriodicCurve": "a closed edge lies on an open curve", "swEdgeNonPeriodicNomGeom": "a closed edge lies on an open curve",
    "swEdgeVertexNotLie": "an end of the edge is off its curve", "swEdgeVertexNotLieNomGeom": "an end of the edge is off its curve",
    "swEdgeWrongDir": "the edge runs against its curve", "swEdgeWrongDirNomGeom": "the edge runs against its curve",
    "swEdgeSpcurveOutOfTol": "the edge is off the face it bounds", "swEdgeSpcurveOutOfTolNomGeom": "the edge is off the face it bounds",
    "swEdgeVerticesTouch": "the ends of the edge touch", "swEdgeBadFaceOrder": "the faces round the edge are in the wrong order",
    "swEdgeBadWire": "two edges cross away from their ends", "swFaceBadVertex": "a corner is off the face", "swFaceBadEdge": "an edge is off the face",
    "swFaceBadEdgeOrder": "the edges round the face are in the wrong order", "swFaceNoAccomVertex": "the face has a pole without a corner",
    "swFaceBadLoops": "the outlines of the face contradict each other", "swFaceSelfIntersecting": "the face runs into itself",
    "swFaceBadWireframe": "an edge passes through the face", "swFaceCheckerFailure": "the face could not be checked against the others",
    "swFaceFaceInconsistency": "the face runs into another face", "swGeomStateSelfIntersect": "the surface or curve runs into itself",
    "swGeomDegenerate": "the surface or curve is degenerate", "swRegionBadShells": "the shells of the body contradict each other",
    "swShellBadTopologyGeometry": "a part of the shell lies outside it", "swShellIntersect": "two shells of the body run into each other",
    "swTopolNotG1Continuous": "the surface or curve has a crease", "swTopolSizeBoxViolation": "it reaches beyond the 1000 m that SolidWorks can hold",
    "swTopolStateCheckFail": "it could not be checked", "swTopolStateNoGeometry": "it has no surface or curve", "swEntityStateInvalid": "its state is invalid",
    "swTopolMissingGeometry": "it has no surface or curve", "swEdgeTouchEdge": "two edges touch away from their ends",
}


def _at(kind: str, p: Any) -> str:
    return f"{kind}@" + ",".join(f"{c:.10g}" for c in p)


def said(code: int) -> str:
    """A code of the body check in words."""
    return next((_FAULTS[n] for n in const_names("sw", code) if n in _FAULTS), f"unknown fault {code}")


def place(entity: Any) -> str | None:
    """A reference to the face, edge or corner that a fault is on. None for a body, for one that the fault has swallowed, and for one
    that is so broken that it does not answer."""
    if entity is None:
        return None
    with contextlib.suppress(Exception):
        if (face := SW.try_cast(entity, "IFace2")) is not None:
            return _at("face", g.face_info(face, 0)["point"])
        if (edge := SW.try_cast(entity, "IEdge")) is not None:
            return _at("edge", g.edge_info(edge, 0)["mid"])
        if (vertex := SW.try_cast(entity, "IVertex")) is not None:
            return _at("vertex", [round(to_mm(c), 4) + 0.0 for c in vertex.GetPoint()])
    return None


def faults(body: Any) -> tuple[int, list[int], list[dict]]:
    """How many faults a body has, the codes of the first ones, and those in words with their places."""
    found = SW.cast(body.Check3, "IFaultEntity")
    n = found.Count if found is not None else 0
    codes = [found.ErrorCode(i) for i in range(min(n, MOST))]
    named = []
    for i, code in enumerate(codes):
        where = None
        with contextlib.suppress(Exception):
            where = place(found.Entity2(i))
        named.append({"problem": said(code)} | ({"at": where} if where else {}))
    return n, codes, named


def _size(box: tuple[list[float], list[float]] | None) -> list[float]:
    """The size of an extent (m) in mm."""
    return [round(to_mm(b - a), 4) for a, b in zip(*box)] if box else []


def _gaps(body: Any) -> list[tuple[str, list[Any]]]:
    """The open rims of a surface body, each with the edges that only one face has: its outer rim, holes, and the slits and missing
    faces that keep it from being a solid."""
    found = SW.cast(body.Diagnose(), "IDiagnoseResult")
    return [(body.Name, [SW.cast(SW.cast(c, "ICoEdge").GetEdge(), "IEdge") for c in found.GetCoEdgesAtGap(i) or []]) for i in range(found.GetGapsCount())]


class State:
    """The bodies of a part as they are now."""

    def __init__(self, doc: Any, tolerances: bool = True):
        from .tools_inspect import _extent

        self.solids, self.sheets = g.bodies(doc, hidden=True), g.surface_bodies(doc, hidden=True)
        self.bodies = [*self.solids, *self.sheets]
        self.files = {f.Name for f in imports(doc)}
        self.brought = self._brought()
        self.faulty = {b.Name: faults(b) for b in self.bodies}
        self.gaps = [gap for b in self.sheets for gap in _gaps(b)]
        self.loose, self.unread = self._loose() if tolerances else ([], 0)
        self.volume = round(sum(b.GetMassProperties(1.0)[3] for b in self.solids) * 1e9, 3)
        self.faces = sum(b.GetFaceCount() for b in self.bodies)
        self.size = _size(_extent([(b, None) for b in self.bodies]))

    def _from_file(self, body: Any) -> bool:
        return any((m := f.GetFeature()) is not None and SW.cast(m, "IFeature").Name in self.files for f in SW.cast_all(body.GetFaces(), "IFace2"))

    def _brought(self) -> list[Any]:
        """The surface bodies that a file is behind. Those of one's own beside them, to split a solid for example, are no fault of the import."""
        if not self.files:
            return []
        return [b for b in self.sheets if self._from_file(b)] or ([] if self.solids else self.sheets)  # knitted by a feature of one's own

    @property
    def open_only(self) -> bool:
        """Whether the file brought open surfaces and no solid. A solid of one's own beside them does not count."""
        return bool(self.brought) and not any(self._from_file(b) for b in self.solids)

    def _loose(self) -> tuple[list[dict], int]:
        """The edges that hang together by more than LOOSE, the widest first, and how many were not looked at."""
        found, asked = [], 0
        for b in self.bodies:
            for e in SW.cast_all((b.GetEdges() or ())[:_EDGES - asked], "IEdge"):
                asked += 1
                off, wide = e.IsTolerant()
                if off and to_mm(wide) > LOOSE:
                    found.append((wide, e))
        found.sort(key=lambda x: -x[0])
        return [{"gap_mm": round(to_mm(wide), 4)} | ({"at": at} if (at := place(e)) else {}) for wide, e in found[:MOST]], sum(b.GetEdgeCount() for b in self.bodies) - asked

    @cached_property
    def rims(self) -> list[missing.Rim]:
        """All open rims."""
        return self.described(self.gaps)

    def described(self, gaps: list[tuple[str, list[Any]]]) -> list[missing.Rim]:
        """Open rims with their shape, as far as there are not too many edges and the faces there are sound enough to answer."""
        out, left = [], _OPEN
        for body, edges in gaps:
            if (left := left - len(edges)) >= 0:
                with contextlib.suppress(Exception):
                    out.append(missing.rim(body, edges, mm(0.1)))
        return out

    @cached_property
    def lacking(self) -> tuple[list[missing.Face], list[missing.Rim]]:
        """The missing faces that the rims give away, and the rims that they do not explain. None are known when a face beside a rim is
        too broken to tell how it would go on."""
        with contextlib.suppress(Exception):
            return missing.faces(self.rims)
        return [], self.rims

    @cached_property
    def unsewn(self) -> bool:
        """Whether surface bodies lie edge to edge and are not joined."""
        if len(self.sheets) < 2 or len(self.rims) < len(self.gaps):
            return len(self.sheets) > 1
        middles = [(r.body, run[len(run) // 2]) for r in self.rims for run in r.runs]
        return any(a != b and math.dist(p, q) < missing.ON for i, (a, p) in enumerate(middles) for b, q in middles[:i])

    @property
    def faults(self) -> int:
        return sum(n for n, _, _ in self.faulty.values())

    @property
    def gap(self) -> float:
        """The widest gap that an edge spans, mm."""
        return self.loose[0]["gap_mm"] if self.loose else 0.0

    @property
    def sound(self) -> bool:
        return not (self.faults or self.brought or self.loose)

    def told(self) -> dict:
        """What is compared before and after."""
        return {"solid_bodies": len(self.solids), "surface_bodies": len(self.sheets), "faces": self.faces, "volume_mm3": self.volume, "size_mm": self.size,
                "faults": self.faults, "openings": len(self.gaps), "widest_gap_mm": self.gap}


def imports(doc: Any) -> list[Any]:
    """The features that hold what files brought into the part."""
    return [f for f in g.iter_features(doc) if f.GetTypeName2() in _IMPORTS]


def opening(rim: missing.Rim) -> dict:
    """An open rim in words: its edges, where it is and how large."""
    out = {"edges": [_at("edge", [round(c * 1000, 4) + 0.0 for c in run[len(run) // 2]]) for run in rim.runs[:MOST]]} | _spot(rim.points)
    return out | ({"edge_count": len(rim.edges)} if len(rim.edges) > MOST else {})


def _spot(points: list[list[float]]) -> dict:
    """Where points (m) are, and how far they reach."""
    low, high = ([f(p[i] for p in points) * 1000 for i in range(3)] for f in (min, max))
    return {"center": [round((a + b) / 2, 3) + 0.0 for a, b in zip(low, high)], "size_mm": [round(b - a, 3) + 0.0 for a, b in zip(low, high)]}


def report(doc: Any) -> tuple[list[dict], list[dict], bool, dict]:
    """For check_geometry: a row for each solid body, one for each surface body, whether they are as they should be, and what
    there is to say of an import. A surface body of one's own may well be open, but a file is hardly meant to bring only that."""
    from_file = bool(imports(doc))
    state = State(doc, tolerances=from_file)
    rows: list[dict] = []
    for b in state.bodies:
        n, codes, named = state.faulty[b.Name]
        rows.append({"body": b.Name, "faults": n} | ({} if b.Visible else {"hidden": True}) | ({"codes": codes, "problems": named} if n else {}))
    for row in rows[len(state.solids):]:
        gaps = [gap for gap in state.gaps if gap[0] == row["body"]]
        if on := [opening(r) for r in state.described(gaps[:MOST])]:
            row["openings"] = on
        if len(gaps) > len(on):
            row["opening_count"] = len(gaps)
    out: dict[str, Any] = {}
    if state.loose:
        out["gaps"] = state.loose
    if state.unread:
        out["gaps_unread"] = f"{state.unread} edges were not asked how wide a gap they span."
    if from_file and not state.sound:
        out["hint"] = _advice(state)
    return rows[:len(state.solids)], rows[len(state.solids):], not state.faults and not state.open_only, out


def _advice(state: State) -> str:
    said = []
    if state.faults:
        said.append("faulty faces or edges")
    if state.brought:
        said.append("surfaces that are not closed into a solid")
    if state.loose:
        said.append(f"edges whose faces are up to {state.gap:g} mm apart")
    return f"The import has {', '.join(said)}. import_file(repair=true) mends what it can, best before features of your own stand on it."


# ------------------------------------------------------------------------------------------ mending


def _better(new: State, old: State, size: list[float] | None = None) -> str | None:
    """Why a mended part is no better than it was; None when it is better. `size` is its outside size (mm) with the missing faces, when
    they are known: a piece of a ball reaches further out than its edges."""
    size = size or old.size
    if new.faults > old.faults:
        return f"it left {new.faults} faults where there were {old.faults}"
    if len(new.solids) < len(old.solids):
        return "a solid body fell apart"
    if (len(new.gaps), len(new.sheets), new.faults, len(new.loose)) == (len(old.gaps), len(old.sheets), old.faults, len(old.loose)) and new.gap >= old.gap:
        return "it changed nothing"
    if len(new.gaps) > len(old.gaps):
        return "it opened the skin further"
    reach = old.gap + 0.01
    if any(abs(a - b) > 2 * reach for a, b in zip(new.size, size)):
        return f"the outside size went from {size} to {new.size} mm"
    if old.solids:
        skin = sum(f.GetArea() for b in new.solids for f in SW.cast_all(b.GetFaces(), "IFace2")) * 1e6
        more = new.volume - old.volume
        off = max(0.0, -more) if len(new.solids) > len(old.solids) else abs(more)  # a skin that was closed adds its own
        if off > max(skin * reach, 0.01 * old.volume if old.faults else 0.0):
            return f"the volume went from {old.volume:g} to {new.volume:g} mm3"
    return None


class _Failed(SwError):
    """A way of mending that did not help. The part is as it was."""


class _Kept(NamedTuple):
    """A copy of a body, and what a copy does not have."""

    body: Any
    name: str
    visible: bool
    colour: Any
    face_colours: list[Any]  # None for a face without a colour of its own


def _diagnose(doc: Any, old: State, close: bool) -> tuple[State, list[dict]]:
    """SolidWorks' import diagnosis, taken back when it does not help. It looks at the import only, and nothing it answers tells
    whether it did anything."""
    kept = [_Kept(SW.cast(b.Copy2(False), "IBody2"), b.Name, b.Visible, b.MaterialPropertyValues2, [f.MaterialPropertyValues for f in SW.cast_all(b.GetFaces(), "IFace2")]) for b in old.bodies]
    if any(k.body is None for k in kept):
        raise _Failed("SolidWorks made no copy of a body, so what its import diagnosis does could not be taken back")
    rims = old.rims if close and not old.unsewn else []
    whole = len(rims) == len(old.gaps)  # what is not described may be a hole in one of the others
    flat = [f.rims[0] for f in old.lacking[0] if f.sure and f.surface.kind == "plane" and len(f.loops) == 1 and f.around is None] if rims and whole else []  # not one of two in a rim
    for f in imports(doc):
        if f.Is3DInterconnectFeature:
            f.BreakLink(False, True)
    try:
        SW.part(doc).ImportDiagnosis(close, False, True, 0)
        doc.ClearSelection2(True)
        new = State(doc)
        why = _better(new, old)
    except Exception as e:  # what it left can be too broken to answer
        if SW.session() is None:
            raise
        new, why = None, f"it ended in an error, or left bodies that do not answer: {e}"
    if why is not None:
        if new is None or new.told() != old.told():
            _put_back(doc, kept, old, why)
        raise _Failed(why)
    open_ = [p for r in new.rims for p in r.points]
    closed = []
    for r in rims:
        if not any(math.dist(r.points[0], p) < missing.ON for p in open_):
            closed.append({"with": "a flat face" if r.flat is not None else "a surface that SolidWorks guessed", "sure": any(r is f for f in flat)} | _spot(r.points))
    return new, closed


def _put_back(doc: Any, kept: list[_Kept], old: State, why: str) -> None:
    """The bodies as they were, from copies: SolidWorks' undo does not know what its diagnosis did to a solid."""
    from .tools_features import _discard

    now = imports(doc)
    made = [SW.part(doc).CreateFeatureFromBody3(k.body, k.body.GetType() == SW.C.swSheetBody, 0) for k in kept]
    for f in now:
        _discard(doc, f)
    if (back := State(doc)).told() != old.told():
        raise SwError(f"SolidWorks' import diagnosis made the part worse ({why}), and it could not be put back: {back.told()} is left of {old.told()}. Import the file again.")
    for k, f in zip(kept, made):
        body = SW.cast(SW.cast(SW.cast(f, "IFeature").GetFaces()[0], "IFace2").GetBody(), "IBody2")
        body.Name = k.name
        if k.colour is not None:
            body.MaterialPropertyValues2 = missing.doubles(k.colour)
        for face, colour in zip(SW.cast_all(body.GetFaces(), "IFace2"), k.face_colours):
            if colour is not None:
                face.MaterialPropertyValues = missing.doubles(colour)
        if not k.visible:
            body.HideBody(True)


def _words(f: missing.Face) -> str:
    s = f.surface
    size_of = lambda metres: f"{round(to_mm(metres), 4):.6g} mm"  # noqa: E731 - a circle told from points of a free-form edge is some 0.00003 mm off
    size = {"cylinder": f" of diameter {size_of(2 * s.radius)}", "sphere": f" of radius {size_of(s.radius)}", "torus": f" of radius {size_of(s.size)}"}.get(s.kind, "")
    kind = {"plane": "a flat face", "cylinder": "a cylinder", "cone": "a cone", "sphere": "a ball-shaped face", "torus": "a rounding"}[s.kind]
    holes = len(f.loops) - 1 if s.kind == "plane" else 0
    return kind + size + ("" if not holes else " with a hole in it" if holes == 1 else f" with {holes} holes in it")


def _rebuild(doc: Any, old: State) -> tuple[State, list[dict]]:
    """Make the missing faces that the gaps give away, fill the other gaps, and knit it all into a solid."""
    from .tools_features import LeftBehind, _or_nothing, _patch
    from .tools_inspect import _extent

    part, knit = SW.part(doc), []  # the bodies that each new face joins
    try:
        brought = {b.Name for b in old.brought}
        faces, rest = missing.faces([r for r in old.rims if r.body in brought])
        rest = [r for r in rest if not _stray(r, old)]
        if not faces:
            raise SwError("the edges round the openings do not tell what is missing")
        faces += [missing.Face(r.flat, [r.loop], [r], False) for r in rest if r.flat is not None]
        rest = [r for r in rest if r.flat is None]
        closed = [{"with": _words(f), "sure": f.sure} | _spot(f.points) for f in faces]
        sheets = [missing.sheet(f) for f in faces]
        box = _extent([(b, None) for b in [*old.bodies, *(s for s, f in zip(sheets, faces) if f.sure)]])  # a face that is a guess may make nothing larger
        with _or_nothing(doc):
            for f, sheet in zip(faces, sheets):
                before = {b.Name for b in g.surface_bodies(doc)}
                part.CreateFeatureFromBody3(sheet, True, 0)
                knit.append({r.body for r in f.rims} | {b.Name for b in g.surface_bodies(doc)} - before)
            for r in rest:
                knit.append({r.body, _patch(doc, r.edges)[1].Name})
                closed.append({"with": "a surface that SolidWorks guessed", "sure": False} | _spot(r.points))
            for bodies in _together(knit):
                _close(doc, sorted(bodies), max(0.0025, 2 * old.gap))
            new = State(doc)
            if (why := _better(new, old, _size(box))) is not None:
                raise SwError(why)
    except LeftBehind:  # the part is not as it was, so nothing else may be tried on it
        raise
    except SwError as e:
        raise _Failed(str(e)) from None
    except Exception as e:  # what SolidWorks answers beside a broken face can be anything
        if SW.session() is None:
            raise
        raise _Failed(f"the missing faces could not be made: {e}") from None
    return new, closed


def _close(doc: Any, bodies: list[str], near: float) -> None:
    """Knit surface bodies into a solid. Edges that SolidWorks could only come near when it read the file, such as an ellipse, are
    further off than the others: what does not meet within `near` (mm), or only along some of its edges, is tried with the widest gap
    that it knits."""
    from .tools_features import LeftBehind, _knit, _or_nothing

    for tolerance in (min(near, _WIDEST), _WIDEST):
        try:
            with _or_nothing(doc):
                if not _knit(doc, bodies, True, tolerance)["solid"] and tolerance < _WIDEST:
                    raise SwError("The surfaces were joined, but not along all their edges")
            return
        except LeftBehind:
            raise
        except SwError:
            if tolerance == _WIDEST:
                raise


def _together(sets: list[set[str]]) -> list[set[str]]:
    """The sets that have a body in common made one. SolidWorks knits what it is given into one body or not at all, and an import can have several."""
    out: list[set[str]] = []
    for s in sets:
        out = [o for o in out if not o & s] + [s.union(*(o for o in out if o & s))]
    return out


def _stray(rim: missing.Rim, state: State) -> bool:
    """Whether a rim is the outline of a flat sheet that stands alone: closing it would lay a second face on the first."""
    return rim.lid and next(b for b in state.sheets if b.Name == rim.body).GetFaceCount() == 1


_NOTHING = ("Folder", "Light")  # ends of the types of what stands in the tree and is no feature


def _own(doc: Any) -> list[str]:
    """What stands on the import: the features after it. SolidWorks' diagnosis works on an import that nothing follows."""
    features = [(f.Name, f.GetTypeName2()) for f in g.iter_features(doc)]
    last = max(i for i, (_, kind) in enumerate(features) if kind in _IMPORTS)
    return [n for n, kind in features[last + 1:] if not kind.endswith(_NOTHING)]


def repair(doc: Any) -> dict:
    """Mend the import of a part: what was wrong, what was done, and what is left."""
    from .relink import _annotated

    if not imports(doc):
        raise SwError("repair mends imported geometry, and this part has none. check_geometry names the faults of a part; edit or delete the features they are on.")
    before = state = State(doc)
    if state.sound:
        return {"repaired": False, "note": "Nothing is wrong with this import, so it was left as it is.", "before": before.told()}
    linked, notes_on = [f.Name for f in imports(doc) if f.Is3DInterconnectFeature], _annotated(doc) or {}
    own = stands = _own(doc)
    closed: list[dict] = []
    failed: list[str] = []
    repaired = False
    for _ in range(_ROUNDS):
        if state.sound:
            break
        faces = state.lacking[0] if len(state.rims) == len(state.gaps) and not state.unsewn else []
        simple = all(f.surface.kind == "plane" and len(f.loops) == 1 for f in faces) and len(faces) == len(state.rims)  # each a flat face by itself, which the diagnosis makes as well
        stands = _own(doc)
        ways: list[Any] = [] if stands else [lambda s: _diagnose(doc, s, True)]
        if faces and (stands or not simple):
            ways.insert(0, lambda s: _rebuild(doc, s))
        if faces and not stands and not simple and state.faults:  # the faults first, or they are knitted in
            ways.insert(0, lambda s: _diagnose(doc, s, False))
        for way in ways:
            try:
                state, new = way(state)
            except _Failed as e:
                failed.append(str(e).rstrip("."))
                state = State(doc)  # what was tried in vain and taken back has made new bodies of the old ones
                continue
            repaired = True
            closed += new
            break
        else:
            break
    out: dict[str, Any] = {"repaired": repaired, "before": before.told(), "after": state.told()}
    if closed:
        out["closed"] = closed[:MOST]
        if len(closed) > MOST:
            out["closed_count"] = len(closed)
    notes = []
    if any(not c["sure"] for c in closed):
        notes.append("The openings that are not sure can have had another shape, such as a pocket, a rounding or the tip of a drilled hole: compare them with the supplier's drawing.")
    if gone := sorted(set(linked) - {f.Name for f in imports(doc) if f.Is3DInterconnectFeature}):
        notes.append(f"The link of {', '.join(gone)} to its file is gone, so import_file(replace=...) cannot read a new revision into it.")
    on = _annotated(doc) or {}
    if hung := [a.label for name, a in notes_on.items() if not a.lost and (name not in on or on[name].lost)]:
        notes.append(f"Annotations that lost their face: {g.some(hung)}. Delete them and put them on again.")
    if own and not state.sound:
        notes.append(f"SolidWorks mends an import only while nothing stands on it, and here {g.some(own)} already do. Import the file again with repair=true and build on that.")
    if not state.sound:
        out["left"] = _left(state)
        if not repaired and failed:
            notes.append(f"Nothing could be mended: {failed[-1]}. The bodies are as they were.")
    if notes:
        out["note"] = " ".join(notes)
    return out


def _left(state: State) -> list[str]:
    """What is still wrong, and what to do about it."""
    said = [f"{name}: {named['problem']}" + (f" at {named['at']}" if "at" in named else "") for name, (_, _, all_) in state.faulty.items() for named in all_][:MOST]
    for b in state.brought:
        rims, open_ = [r for r in state.rims if r.body == b.Name], sum(name == b.Name for name, _ in state.gaps)
        area = sum(f.GetArea() for f in SW.cast_all(b.GetFaces(), "IFace2")) * 1e6
        if state.solids and b.GetFaceCount() == 1 and rims and all(r.lid for r in rims):
            said.append(f"body:{b.Name} is a loose flat face of {area:.6g} mm2 beside the solid; delete_body removes it if it is not needed.")
        else:
            said.append(f"body:{b.Name} is open in {open_} places; check_geometry lists the edges round them, for fill_surface or surface(kind='untrim').")
    if state.loose:
        at = f" (at {state.loose[0]['at']})" if "at" in state.loose[0] else ""
        said.append(f"Edges hang together across gaps of up to {state.gap:g} mm{at}. SolidWorks works with them, but a feature on them can fail.")
    return said
