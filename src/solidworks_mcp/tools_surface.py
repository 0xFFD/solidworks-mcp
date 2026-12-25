"""Tools for what comes out of a mould and what goes into a tank: draft and undercuts for a pull direction, the parting
line of a part, volumes up to a level, curves, and replacing faces by surfaces."""

from __future__ import annotations

import contextlib
import itertools
import math
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import Field

from . import geometry as g
from .com import SW, const_name, doc_kind, mm, to_mm
from .errors import SwError
from .registry import READ_ONLY, WRITES, app, tool
from .tools_sketch import SketchFrame, _dispatches, _doubles

Vec = list[float]


@contextlib.contextmanager
def _one_feature(doc: Any) -> Iterator[None]:
    """For a command that makes one feature from sketches and curves that are there already: when something inside fails,
    the feature is deleted again and they stay."""
    from .tools_features import LeftBehind, _discard_keeping_sketch, _last_feature

    last = _last_feature(doc).Name
    try:
        yield
    except Exception as e:
        left = None
        try:
            if (f := _last_feature(doc)) is not None and f.Name != last:
                left = f.Name
                _discard_keeping_sketch(doc, f)
                left = None
        except Exception:
            if SW.session() is None:  # gone, and the tree with it
                left = None
        if left:
            raise LeftBehind(e, left) from e
        raise


# ------------------------------------------------------------------------------------------ vectors


def _dot(a: Vec, b: Vec) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a: Vec, b: Vec) -> Vec:
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _unit(v: Vec) -> Vec:
    n = math.hypot(*v)
    return [c / n + 0.0 for c in v]


def _on(p: Vec, d: Vec, t: float) -> Vec:
    return [a + b * t for a, b in zip(p, d)]


_AXES = {"x": [1.0, 0.0, 0.0], "y": [0.0, 1.0, 0.0], "z": [0.0, 0.0, 1.0]}


def _axis(name: str) -> Vec | None:
    """'x', '+y', '-z' as a direction."""
    v = _AXES.get(name.strip().lower().lstrip("+-"))
    return [-c + 0.0 for c in v] if v and name.strip().startswith("-") else v


def _direction(doc: Any, ref: str) -> Vec:
    """A direction given as an axis letter, a plane or flat face (its normal), a cylinder, a straight edge or an axis."""
    if v := _axis(ref):
        return v
    r = g.resolve(doc, ref)
    if r.kind == "feature":
        obj = r.obj.GetSpecificFeature2()
        if (plane := SW.try_cast(obj, "IRefPlane")) is not None:
            return _unit(list(SW.cast(plane.Transform, "IMathTransform").ArrayData)[6:9])
        if (axis := SW.try_cast(obj, "IRefAxis")) is not None:
            p = list(axis.GetRefAxisParams())
            return _unit([b - a for a, b in zip(p[:3], p[3:6])])
    elif r.kind == "face":
        surf = SW.cast(r.obj.GetSurface(), "ISurface")
        if surf.IsPlane():
            return _unit(list(r.obj.Normal)[:3])
        if surf.IsCylinder():
            return _unit(list(surf.CylinderParams)[3:6])
    elif r.kind == "edge":
        info = g.edge_info(r.obj, 0)
        if info["type"] == "line":
            return _unit([b - a for a, b in zip(info["start"], info["end"])])
    raise SwError(f"{ref} gives no direction. Use 'x', 'y' or 'z', a plane, a flat or cylindrical face, a straight edge or an axis.")


# ------------------------------------------------------------------------------------------ which half forms what
#
# The model's faces are looked at in spots, the triangles of SolidWorks' display mesh cut down to a size. From each spot
# a ray goes out along the pull and one against it. A spot that sees open space one way can be formed by the mould half
# that leaves that way; one that sees none is an undercut. The normal alone does not tell: a step wall square to the
# parting plane has no draft, yet only one half reaches it.

_LIFT = 1e-5  # m: a ray starts this far off its face, so that it does not meet the face itself
_FLAT = 1e-4  # sine of the draft below which a wall counts as parallel to the pull (0.006 degrees)
_SPOTS = 3000  # about how many spots a body is looked at in
_RAYS = 5000  # rays per call to SolidWorks


@dataclass
class Spot:
    face: int  # which of the faces it was made from
    at: Vec  # on the exact face, metres
    normal: Vec  # out of the material
    area: float  # m2


def _pieces(tri: list[Vec], size: float) -> Iterator[list[Vec]]:
    """A triangle cut in two across its longest side until no side is longer than `size`."""
    todo = [tri]
    while todo:
        t = todo.pop()
        sides = [math.dist(t[i], t[(i + 1) % 3]) for i in range(3)]
        i = sides.index(max(sides))
        if sides[i] <= size:
            yield t
            continue
        a, b, c = t[i], t[(i + 1) % 3], t[(i + 2) % 3]
        m = [(p + q) / 2 for p, q in zip(a, b)]
        todo += [[a, m, c], [m, b, c]]


def _area(t: list[Vec]) -> float:
    a, b = ([p - q for p, q in zip(t[k], t[0])] for k in (1, 2))
    return math.hypot(*_cross(a, b)) / 2


def _spot_size(triangles: list[list[Vec]]) -> float:
    """The side of the pieces that gives about _SPOTS of them. Cutting in half gives sides between 0.7 and 1 of it."""
    return math.sqrt(sum(_area(t) for t in triangles) / _SPOTS / 0.15) if triangles else 1.0


def _onto_cylinder(p: Vec, axis: list[float]) -> tuple[Vec, Vec]:
    """The point of a cylinder (axis point, direction, radius) next to p, and the direction away from the axis there."""
    o, d, r = axis[:3], axis[3:6], axis[6]
    foot = _on(o, d, _dot([a - b for a, b in zip(p, o)], d))
    n = _unit([a - b for a, b in zip(p, foot)])
    return _on(foot, n, r), n


def _spots(faces: list[Any]) -> list[Spot]:
    """Points spread over faces, with the exact normal there."""
    meshes = []
    for f in faces:
        t = list(f.GetTessTriangles(True) or ())
        meshes.append([[t[i:i + 3], t[i + 3:i + 6], t[i + 6:i + 9]] for i in range(0, len(t) - 8, 9)])
    size = _spot_size([t for m in meshes for t in m])
    cut = [[p for t in m for p in _pieces(t, size) if _area(p) > 0] for m in meshes]
    every = max(1, sum(map(len, cut)) // _SPOTS)  # a finely shaded part has more triangles than need looking at
    out = []
    for i, (f, pieces) in enumerate(zip(faces, cut)):
        surf = SW.cast(f.GetSurface(), "ISurface")
        flip = -1.0 if f.FaceInSurfaceSense() else 1.0
        flat = list(f.Normal)[:3] if surf.IsPlane() else None
        axis = list(surf.CylinderParams) if surf.IsCylinder() else None

        def spot(p: Vec, area: float, i=i, f=f, surf=surf, flip=flip, flat=flat, axis=axis) -> Spot:
            if flat:
                return Spot(i, p, flat, area)
            # the mesh cuts corners: go to the face itself, or a ray would start inside the material
            if axis:
                at, n = _onto_cylinder(p, axis)
            else:
                at = list(f.GetClosestPointOn(*p))[:3]
                n = list(surf.EvaluateAtPoint(*at))[:3]
            return Spot(i, at, [flip * c for c in n], area)

        whole = f.GetArea()
        mine = [spot([sum(c) / 3 for c in zip(*p)], _area(p)) for p in pieces[::min(every, max(1, len(pieces) // 8))]]
        if not mine:  # a face too small to be drawn
            box = _box(f)
            mine = [spot(list(f.GetClosestPointOn(*[(box[k] + box[k + 3]) / 2 for k in range(3)]))[:3], whole)]
        scale = whole / sum(x.area for x in mine)
        for x in mine:
            x.area *= scale
        out += mine
    return out


def _box(face: Any) -> list[float]:
    box = face.GetBox
    return list(box() if callable(box) else box)


def _hits(doc: Any, bodies: list[Any], base: list[Vec], ways: list[Vec]) -> Iterator[tuple[int, Vec]]:
    """Every place where a ray goes into one of the bodies or comes out of it: (which ray, the point in metres), in no order."""
    for k in range(0, len(base), _RAYS):
        part, way = base[k:k + _RAYS], ways[k:k + _RAYS]
        doc.Extension.RayIntersections(_dispatches(bodies), _doubles([c for p in part for c in p]), _doubles([c for w in way for c in w]), 0, 0.0, 0.0, True)
        hits = doc.GetRayIntersectionsPoints() or ()
        for i in range(1, len(hits), 6):  # body, ray, kind of hit, x, y, z
            yield k + int(hits[i]), list(hits[i + 2:i + 5])


def _blocked(doc: Any, bodies: list[Any], base: list[Vec], ways: list[Vec]) -> list[bool]:
    """Which of the rays meet one of the bodies."""
    out = [False] * len(base)
    for n, _ in _hits(doc, bodies, base, ways):
        out[n] = True
    return out


def _side(slope: float, up_free: bool, down_free: bool) -> str:
    """Which half can form a spot whose normal rises by `slope` (its sine) along the pull: '+' the one that leaves along
    the pull, '-' the other, '0' either, 'x' none (an undercut)."""
    up, down = up_free and slope > -_FLAT, down_free and slope < _FLAT
    return "0" if up and down else "+" if up else "-" if down else "x"


def _sides(doc: Any, body: Any, spots: list[Spot], pull: Vec) -> list[str]:
    back = [-c for c in pull]
    slopes = [_dot(s.normal, pull) for s in spots]
    ask = [(i, w) for i, v in enumerate(slopes) for w, open_ in ((pull, v > -_FLAT), (back, v < _FLAT)) if open_]
    free = {True: set(), False: set()}
    for (i, w), hit in zip(ask, _blocked(doc, [body], [_on(spots[i].at, spots[i].normal, _LIFT) for i, _ in ask], [w for _, w in ask])):
        if not hit:
            free[w is pull].add(i)
    return [_side(v, i in free[True], i in free[False]) for i, v in enumerate(slopes)]


def _draft(slope: float) -> float:
    return math.degrees(math.asin(min(1.0, abs(slope))))


def _at(p: Vec) -> str:
    return "face@" + ",".join(f"{round(to_mm(c), 4) + 0.0:g}" for c in p)


def _on_face(spots: list[Spot]) -> Vec:
    """A point that names the face of these spots."""
    return max(spots, key=lambda s: s.area).at


def _where(spots: list[Spot]) -> str:
    """The face of these spots as a reference."""
    return _at(_on_face(spots))


_MINOR = 0.05  # part of a face that may fall short before it is listed: a fillet always starts without draft
_ROWS = 40  # faces per list of the result


def _draft_report(spots: list[Spot], sides: list[str], slopes: list[float], min_draft: float) -> dict:
    """The faces a pull direction has trouble with. `ok` when there are none."""
    of: dict[int, list[int]] = {}
    for k, s in enumerate(spots):
        of.setdefault(s.face, []).append(k)
    minor = 0.0
    lists: dict[str, list[dict]] = {"undercuts": [], "no_draft": [], "low_draft": [], "both_halves": []}
    for mine in of.values():
        whole = sum(spots[k].area for k in mine)
        size = lambda ks: round(sum(spots[k].area for k in ks) * 1e6, 3)  # noqa: E731
        hidden = [k for k in mine if sides[k] == "x"]
        if hidden:
            lists["undercuts"].append({"face": _where([spots[k] for k in hidden]), "area_mm2": size(hidden)})
        seen = [k for k in mine if sides[k] != "x"]
        if {"+", "-"} <= {sides[k] for k in seen}:
            lists["both_halves"].append({"face": _where([spots[k] for k in seen]), "area_mm2": size(mine)})
        low = [k for k in seen if _draft(slopes[k]) < min_draft - 1e-3]
        if (short := sum(spots[k].area for k in low)) <= _MINOR * whole:
            minor += short
            continue
        row = {"face": _where([spots[k] for k in low]), "area_mm2": size(low)}
        if min(abs(slopes[k]) for k in low) < _FLAT:
            lists["no_draft"].append(row)
        else:
            lists["low_draft"].append({**row, "draft_deg": round(min(_draft(slopes[k]) for k in low), 3)})
    out: dict[str, Any] = {"ok": not (lists["undercuts"] or lists["no_draft"] or lists["low_draft"])}
    for name, rows in lists.items():
        rows.sort(key=lambda r: -r["area_mm2"])
        out[name] = rows[:_ROWS]
        if len(rows) > _ROWS:
            out[f"{name}_not_shown"] = len(rows) - _ROWS
    if minor:
        out["minor_low_draft_mm2"] = round(minor * 1e6, 3)
    return out


def _one_body(doc: Any, body: str | None) -> Any:
    if body:
        found = g.resolve(doc, body if body.lower().startswith("body:") else f"body:{body}").obj
        if found.GetType() != SW.C.swSolidBody:
            raise SwError(f"{body} is a surface; give a solid body.")
        return found
    solids = g.bodies(doc)
    if len(solids) != 1:
        raise SwError("The part has no solid body." if not solids else
                      f"The part has several bodies; name one with body=: {', '.join(b.Name for b in solids)}.")
    return solids[0]


@tool(READ_ONLY)
def draft_check(
    pull: Annotated[str | None, Field(description=(
        "Direction the part leaves the mould: 'plane:Top' or a flat face (its normal), 'x', 'y', 'z', an axis or straight edge. "
        "Left out, X, Y and Z are compared and the best one is reported."))] = None,
    min_draft: Annotated[float, Field(gt=0, lt=45, description="Draft every wall should have, degrees.")] = 1.0,
    body: Annotated[str | None, Field(description="Solid body ('body:Name'); default the only one.")] = None,
) -> dict:
    """Whether a cast or moulded part comes out of a two-part mould that is parted where the part is widest: undercuts (faces no
    half can form: they need a slide or another shape), no_draft and low_draft (walls with less than min_draft; add it with
    draft), and both_halves (faces the parting line has to cross). A wall is listed when more than 5 % of its face falls short;
    minor_low_draft_mm2 adds up the rest. mould_split(parting='auto') then makes the halves. Read-only."""
    doc = SW.active("part")
    part = _one_body(doc, body)
    faces = SW.cast_all(part.GetFaces(), "IFace2")
    spots = _spots(faces)
    tried = []
    for d in [_direction(doc, pull)] if pull else list(_AXES.values()):
        sides, slopes = _sides(doc, part, spots, d), [_dot(s.normal, d) for s in spots]
        flat = sum(s.area for s, side, v in zip(spots, sides, slopes) if side != "x" and abs(v) < _FLAT)
        hidden = sum(s.area for s, side in zip(spots, sides) if side == "x")
        tried.append((hidden, flat, d, sides, slopes))
    hidden, flat, d, sides, slopes = min(tried, key=lambda t: (round(t[0] * 1e6, 3), round(t[1] * 1e6, 3)))
    out = {"pull": [round(c, 6) + 0.0 for c in d], **_draft_report(spots, sides, slopes, min_draft)}
    if not pull:
        out["directions"] = [{"pull": t[2], "undercut_area_mm2": round(t[0] * 1e6, 3), "no_draft_area_mm2": round(t[1] * 1e6, 3)} for t in tried]
    out["note"] = (f"Looked at in {len(spots)} spots of {len(faces)} faces, each standing for about {_mm2(sum(s.area for s in spots) / len(spots))} mm2: "
                   "a smaller undercut can be missed. Areas of partly affected faces are estimates.")
    if "minor_low_draft_mm2" in out:
        out["note"] += (f" A fillet always starts without draft, so faces with less than {min_draft:g} degrees on up to {_MINOR:.0%} of their area are not "
                        "listed and count as ok; minor_low_draft_mm2 is what they come to.")
    return out


def _mm2(area: float) -> str:
    return f"{area * 1e6:.2g}"


# ------------------------------------------------------------------------------------------ parting line and surface


def _loops(ends: list[tuple | None]) -> list[list[int]]:
    """Chains of edges, given by the points at their two ends (None for an edge that closes on itself), as closed loops."""
    out = [[i] for i, e in enumerate(ends) if e is None]
    at: dict[tuple, list[int]] = {}
    for i, e in enumerate(ends):
        for p in e or ():
            at.setdefault(tuple(p), []).append(i)
    if any(len(v) != 2 for v in at.values()):
        raise SwError("The parting line does not run in simple closed loops; make the parting surface yourself and pass it as parting_surface.")
    left = {i for i, e in enumerate(ends) if e is not None}
    while left:
        loop, tip = [i := min(left)], ends[i][1]
        left.remove(i)
        while (n := next((j for j in at[tuple(tip)] if j in left), None)) is not None:
            loop.append(n)
            left.remove(n)
            a, b = ends[n]
            tip = b if tuple(a) == tuple(tip) else a
        out.append(loop)
    return out


def _span(edge: Any) -> tuple[float, float]:
    """The parameters an edge lies between, for its own Evaluate2. The curve under it can count them the other way round or from
    another start, and then answers with points beside the edge."""
    prm = SW.cast(edge.GetCurveParams3(), "ICurveParamData")
    return prm.UMinValue, prm.UMaxValue


def _edge_points(edge: Any) -> list[Vec]:
    """Points along an edge, metres: enough to say how far it spreads."""
    if edge.GetStartVertex() is None:  # closed: the edge is its whole curve
        a, b = _span(edge)
        return [list(edge.Evaluate2(a + (b - a) * k / 16, 0))[:3] for k in range(16)]
    info = g.edge_info(edge, 0)
    return [[mm(c) for c in info[k]] for k in ("start", "mid", "end")]


def _edge_key(edge: Any) -> tuple:
    """What an edge is known by after a feature has replaced the object."""
    return tuple(round(c * 1e6) for p in _edge_points(edge)[:3] for c in p)


def _half(sides: set[str], walls: str) -> str:
    """The half that forms a face, from what its spots say: a wall either could form goes to `walls`."""
    return "+" if "+" in sides else "-" if "-" in sides else walls


def _faces_of(spots: list[Spot], sides: list[str], wanted: Any) -> list[Vec]:
    """A point on each of the faces that have a spot like that."""
    of: dict[int, list[Spot]] = {}
    for s, side in zip(spots, sides):
        if wanted(s, side):
            of.setdefault(s.face, []).append(s)
    return [_on_face(v) for v in of.values()]


@dataclass
class Shape:
    """A body seen along the pull: its faces with the halves that can form them, and its edges with the faces they join."""

    name: str
    faces: list[Any]
    kinds: list[set[str]]
    spots: list[Spot]
    sides: list[str]
    edges: list[tuple[Any, set[int], tuple | None]]  # the edge, its faces, and where its two ends are (None for a closed one)

    def sign(self, i: int) -> str:
        """'+' or '-' for a face one half forms, '0' for a wall either could, 'x' for one that takes both."""
        return "x" if {"+", "-"} <= self.kinds[i] else _half(self.kinds[i], "0")


def _face_key(face: Any) -> tuple:
    """What a face is known by: every question to SolidWorks gives a new object for it."""
    return (face.GetArea(), *_box(face))


def _shape(doc: Any, name: str, pull: Vec) -> Shape:
    body = g.resolve(doc, f"body:{name}").obj
    faces = SW.cast_all(body.GetFaces(), "IFace2")
    spots = _spots(faces)
    sides = _sides(doc, body, spots, pull)
    kinds: list[set[str]] = [set() for _ in faces]
    for s, side in zip(spots, sides):
        kinds[s.face].add(side)
    at = {_face_key(f): i for i, f in enumerate(faces)}
    edges = []
    for e in SW.cast_all(body.GetEdges(), "IEdge"):
        ends = [v for v in (e.GetStartVertex(), e.GetEndVertex()) if v is not None]
        edges.append((e, {at[_face_key(f)] for f in SW.cast_all(e.GetTwoAdjacentFaces2(), "IFace2")},
                      tuple(tuple(list(SW.cast(v, "IVertex").GetPoint())[:3]) for v in ends) if ends else None))
    return Shape(name, faces, kinds, spots, sides, edges)


def _new_name(doc: Any, before: set[str], what: str) -> str:
    new = [b.Name for b in g.bodies(doc) if b.Name not in before]
    if len(new) != 1:
        raise SwError(f"SolidWorks could not {what}.")
    return new[0]


def _names(bodies: list[Any]) -> set[str]:
    return {b.Name for b in bodies}


def _face_count(doc: Any, name: str) -> int:
    return g.resolve(doc, f"body:{name}").obj.GetFaceCount()


def _split_at_silhouettes(doc: Any, name: str, plane: g.Ref, faces: list[Any]) -> str:
    """Divide faces that both halves would form (a cylinder lying across the pull) where they turn away from the pull.
    Returns the body's new name."""
    others, count = _names(g.bodies(doc)) - {name}, _face_count(doc, name)
    doc.ClearSelection2(True)
    plane.select(doc, mark=2)
    for f in faces:
        g.Ref(f, "face", "the face the parting line crosses").select(doc, mark=1)
    doc.InsertSplitLineSil()
    doc.ClearSelection2(True)
    now = _new_name(doc, others, "split the faces the parting line crosses")
    if _face_count(doc, now) <= count:
        raise SwError("SolidWorks could not split the faces the parting line crosses; make the parting surface yourself and pass it as parting_surface.")
    return now


def _upright(face: Any, pull: Vec) -> bool:
    return SW.cast(face.GetSurface(), "ISurface").IsPlane() and abs(_dot(list(face.Normal)[:3], pull)) < _FLAT


def _wall_cuts(shape: Shape, pull: Vec, walls: str) -> list[tuple[int, list[tuple[Vec, Vec]]]]:
    """Where the parting line has to run across flat walls: (face, lines). It reaches them at the sides of a round boss, for
    example: straight across the boss's end face, and along the wall the boss stands on, away from the half that gets the walls."""
    ends = {p for _, faces, at in shape.edges if {shape.sign(i) for i in faces} == {"+", "-"} for p in at or ()}
    long = 2 * math.dist(*[[pick(c) for c in zip(*(s.at for s in shape.spots))] for pick in (min, max)])
    out = []
    for i, face in enumerate(shape.faces):
        if shape.sign(i) not in ("0", "x") or not _upright(face, pull):
            continue
        here = sorted({p for _, faces, at in shape.edges if i in faces for p in at or ()} & ends)
        if shape.sign(i) == "x" and here:
            way = [-c for c in pull] if walls == "+" else pull
            out.append((i, [(list(p), _on(p, way, long)) for p in here]))
        elif shape.sign(i) == "0" and len(here) == 2:
            a, b = here
            d = _unit([q - p for p, q in zip(a, b)])
            out.append((i, [(_on(a, d, -_LIFT), _on(b, d, _LIFT))]))
    return out


def _divide(doc: Any, name: str, key: tuple, lines: list[tuple[Vec, Vec]]) -> str:
    """Divide a flat face of a body along straight lines. Returns the body's new name."""
    from .tools_sketch import finish_sketch, sketch

    def face() -> g.Ref:
        return g.Ref(next(f for f in SW.cast_all(g.resolve(doc, f"body:{name}").obj.GetFaces(), "IFace2") if _face_key(f) == key), "face", "a wall of the part")

    others, count = _names(g.bodies(doc)) - {name}, _face_count(doc, name)
    face().select(doc, append=False)
    doc.SketchManager.InsertSketch(True)
    frame = SketchFrame(SW.cast(doc.SketchManager.ActiveSketch, "ISketch"))
    flat = lambda p: [to_mm(c) for c in frame.to_sketch(p)[:2]]  # noqa: E731
    sketch(entities=[{"type": "line", "from": flat(a), "to": flat(b)} for a, b in lines])
    drawn = finish_sketch()["sketch"]
    doc.ClearSelection2(True)
    g.select(doc, f"sketch:{drawn}", mark=4)
    face().select(doc, mark=1)
    doc.InsertSplitLineProject(False, False)
    doc.ClearSelection2(True)
    now = _new_name(doc, others, "run the parting line across a wall of the part")
    if _face_count(doc, now) <= count:
        raise SwError("SolidWorks could not run the parting line across a wall of the part; make the parting surface yourself and pass it as parting_surface.")
    return now


def _halves_of(shape: Shape, walls: str, cut: list[tuple[Vec, Vec]]) -> list[str]:
    """The half that forms each face. The pieces of a wall the parting line was run across (in the planes `cut`: a point and
    the normal) go with the half above or below them."""
    out = [_half(k, walls) for k in shape.kinds]
    for i in [i for i in range(len(out)) if shape.sign(i) == "0"]:
        spot = next(s for s in shape.spots if s.face == i)
        if not any(abs(_dot(spot.normal, n)) > 1 - 1e-9 and abs(_dot([a - b for a, b in zip(spot.at, p)], n)) < 1e-7 for p, n in cut):
            continue
        beside = {shape.sign(j) for _, faces, _ in shape.edges if i in faces for j in faces} & {"+", "-"}
        if len(beside) == 1:
            out[i] = beside.pop()
    return out


def _parting(doc: Any, name: str, plane: g.Ref, frame: Any, corners: list[Vec], walls: str, as_was: Callable[[Vec], Vec]) -> dict:
    """The surfaces that part a mould round the body `name`: one out from its parting line past the block's `corners` (on
    the plane, metres), and one across each opening through it. Returns the body's name as it is then, and theirs.
    `as_was` is as in auto_halves."""
    pull = _normal(frame)
    refs = lambda points: ", ".join(_at(as_was(p)) for p in points[:12])  # noqa: E731
    shape = _shape(doc, name, pull)
    if hidden := _faces_of(shape.spots, shape.sides, lambda s, side: side == "x"):
        raise SwError(f"No half can form {len(hidden)} of the part's faces when the mould opens square to this plane (undercuts): {refs(hidden)}. "
                      "Change the shape, choose another plane (draft_check compares the directions), or leave them to slides and split the mould "
                      "with your own parting_surface.")
    if crossed := [f for i, f in enumerate(shape.faces) if shape.sign(i) == "x" and not _upright(f, pull)]:
        shape = _shape(doc, _split_at_silhouettes(doc, name, plane, crossed), pull)
    cut = []
    if cuts := [(_face_key(shape.faces[i]), i, lines) for i, lines in _wall_cuts(shape, pull, walls)]:
        name = shape.name
        for key, i, lines in cuts:
            cut.append((lines[0][0], next(s.normal for s in shape.spots if s.face == i)))
            name = _divide(doc, name, key, lines)
        shape = _shape(doc, name, pull)
    if left := [i for i in range(len(shape.faces)) if shape.sign(i) == "x"]:
        raise SwError(f"The parting line runs across {refs(_faces_of(shape.spots, shape.sides, lambda s, side: s.face in left))}, where the part gives it no edge. "
                      "Divide the face there, or make the parting surface yourself and pass it as parting_surface.")
    half = _halves_of(shape, walls, cut)
    line = [(e, ends) for e, faces, ends in shape.edges if len({half[i] for i in faces}) == 2]
    if not line:
        raise SwError("No parting line was found on the part.")
    plan = [[frame.to_sketch(p)[:2] for p in _edge_points(e)] for e, _ in line]  # on the parting plane
    loops = sorted(_loops([ends for _, ends in line]), key=lambda loop: _spread([p for i in loop for p in plan[i]]), reverse=True)
    openings = [[_edge_key(line[i][0]) for i in loop] for loop in loops[1:]]
    outer = [p for i in loops[0] for p in plan[i]]
    ring = _radiate(doc, plane, [line[i][0] for i in loops[0]], frame, corners, 1.1 * max(min(math.dist(c, p) for p in outer) for c in corners))
    patches = []
    for keys in openings:
        edges = {_edge_key(e): e for e in SW.cast_all(g.resolve(doc, f"body:{shape.name}").obj.GetEdges(), "IEdge")}  # the last feature replaced them
        patches.append(_shut_off(doc, [edges[k] for k in keys]))
    return {"body": shape.name, "surface": ring, "shut_offs": patches, "edges": len(loops[0])}


def _flat(points: list[Vec]) -> bool:
    """Whether points lie in one plane, and not just on a line."""
    rays = [[a - b for a, b in zip(p, points[0])] for p in points[1:]]
    far = max(rays, key=lambda v: math.hypot(*v))
    n = max((_cross(far, v) for v in rays), key=lambda v: math.hypot(*v))
    return (size := math.hypot(*n)) > 1e-12 and all(abs(_dot(v, n)) < 1e-7 * size for v in rays)


def _shut_off(doc: Any, edges: list[Any]) -> str:
    """A surface across an opening of the part, in the plane of its edges where they have one. Returns its name."""
    from .tools_features import _patch

    if _flat([p for e in edges for p in _edge_points(e)]):
        before = _names(g.surface_bodies(doc))
        doc.ClearSelection2(True)
        for e in edges:
            g.Ref(e, "edge", "the rim of an opening").select(doc, mark=1)
        doc.InsertPlanarRefSurface()
        doc.ClearSelection2(True)
        if new := [b.Name for b in g.surface_bodies(doc) if b.Name not in before]:
            return new[0]
    return _patch(doc, edges)[1].Name


def _normal(frame: Any) -> Vec:
    o = frame.to_model([0.0, 0.0, 0.0])
    return _unit([a - b for a, b in zip(frame.to_model([0.0, 0.0, 1.0]), o)])


def _spread(points: list[Vec]) -> float:
    return math.dist([min(c) for c in zip(*points)], [max(c) for c in zip(*points)])


def _radiate(doc: Any, plane: g.Ref, edges: list[Any], frame: Any, corners: list[Vec], distance: float) -> str:
    """A surface from the edges outwards, parallel to the plane, that reaches past the corners. Returns its name."""
    from .tools_features import _discard, _last_feature

    before, last = _names(g.surface_bodies(doc)), _last_feature(doc).Name
    for inward in (False, True):  # SolidWorks calls one of them outwards, and is not always right
        doc.ClearSelection2(True)
        plane.select(doc, mark=1)
        for e in edges:
            g.Ref(e, "edge", "the parting line").select(doc, mark=2)
        doc.InsertRadiateSurface(distance, inward, False)
        doc.ClearSelection2(True)
        made = [b for b in g.surface_bodies(doc) if b.Name not in before]
        if len(made) == 1 and all(_reaches(made[0], frame, corners)):
            return made[0].Name
        if (f := _last_feature(doc)).Name != last:
            _discard(doc, f)
    raise SwError("SolidWorks could not run a parting surface out from the parting line to the edge of the block. Give more or less margin, or make "
                  "the surface yourself and pass it as parting_surface.")


def _reaches(body: Any, frame: Any, corners: list[Vec]) -> Iterator[bool]:
    """Whether a body goes past the corners on each side, seen on the parting plane."""
    o = frame.to_model([0.0, 0.0, 0.0])
    for i in range(2):
        for sign in (1.0, -1.0):
            way = [sign * (a - b) for a, b in zip(frame.to_model([1.0 - i, float(i), 0.0]), o)]
            found, *p = body.GetExtremePoint(*way)
            yield bool(found) and sign * frame.to_sketch(p)[i] > max(sign * c[i] for c in corners) - 1e-9


def _stuck(doc: Any, mover: Any, others: list[Any], way: Vec) -> tuple[list[Vec], int]:
    """Where a body runs into the others when it leaves along `way` (a point on each face that does), and the number of
    spots that were tried."""
    spots = _spots(SW.cast_all(mover.GetFaces(), "IFace2"))
    # from just inside the body, so that what it only touches along the way does not count
    hit = _blocked(doc, others, [_on(s.at, s.normal, -_LIFT) for s in spots], [way] * len(spots))
    return _faces_of(spots, ["x" if h else "0" for h in hit], lambda s, side: side == "x"), len(spots)


def opening(doc: Any, cavity: Any, core: Any, part: str, pull: Vec) -> tuple[dict[str, list[Vec]], str]:
    """What happens when a mould opens along `pull`: where each half that does not come away catches on the other or on the
    part, and the words for the result when none does."""
    out, tried = {}, 0
    for side, half, other, way in (("cavity", cavity, core, pull), ("core", core, cavity, [-c for c in pull])):
        hit, n = _stuck(doc, half, [other, g.resolve(doc, f"body:{part}").obj], way)
        tried += n
        if hit:
            out[side] = hit
    return out, f"yes, tried at {tried} spots of the halves"


def opening_facts(doc: Any, cavity: str, core: str, part: str, frame: Any) -> dict[str, Any]:
    """The same, for the result of a mould (bodies by name) that was parted where the caller wanted, on the plane of `frame`.
    One that catches is made all the same, with a warning: slides may be meant for these places, or a layup that bends."""
    caught, opens = opening(doc, *(g.resolve(doc, f"body:{b}").obj for b in (cavity, core)), part, _normal(frame))
    if not caught:
        return {"parting": {"opens": opens}}
    where = " and ".join(f"the {side} catches at {', '.join(map(_at, points[:8]))}" for side, points in caught.items())
    return {"parting": {"opens": "no"}, "warning": (
        f"The mould does not open square to the plane: {where}. Put the parting line where the part is widest (draft_check lists the faces it has "
        "to cross as both_halves, and undercuts that no parting line helps), or let parting='auto' find it. Keep these halves only if slides or a "
        "part that bends are meant for these places.")}


def auto_halves(doc: Any, part: str, plane: str, frame: Any, corners: list[Vec], block_sketch: str, above: float, below: float, walls: str,
                as_was: Callable[[Vec], Vec]) -> dict:
    """mould_split(parting='auto'): the two halves of a mould round the part, parted along a line found on it. `as_was` gives
    for a point of the part where it was before the shrinkage: a refusal leaves the part unscaled, and names its faces there."""
    from .tools_features import _reach, combine, extrude, move_body

    before = _names(g.bodies(doc))
    move_body(bodies=[f"body:{part}"], copy=True)
    copy = _new_name(doc, before, "copy the part")
    made = _parting(doc, copy, _plane_ref(doc, plane), frame, corners, "-" if walls == "core" else "+", as_was)
    before = _names(g.bodies(doc))
    extrude(depth=above, depth2=below, merge=False, sketch=block_sketch)
    block = _new_name(doc, before, "build the mould block")
    whole = _volume_of(doc, block)
    before = _names(g.bodies(doc))
    combine(operation="subtract", main=f"body:{block}", tools=[f"body:{made['body']}"])
    block = _new_name(doc, before, "cut the part out of the mould block")
    volume = _volume_of(doc, part)
    pieces, part = _split_block(doc, block, part, [made["surface"], *made["shut_offs"]], frame)
    volumes = {b.Name: b.GetMassProperties(1.0)[3] for b in pieces}
    if len(pieces) != 2:
        raise SwError(f"The parting surface cut the block into {len(pieces)} pieces ({', '.join(f'{v * 1e9:.1f} mm3' for v in volumes.values())}) instead of two. "
                      "Make the parting surface yourself and pass it as parting_surface.")
    if abs(sum(volumes.values()) + volume - whole) > 1e-5 * whole or abs(_volume_of(doc, part) - volume) > 1e-9 * volume:
        raise SwError("The mould halves and the part do not add up to the block; check the part lies within the block.")
    core, cavity = sorted(pieces, key=lambda b: _reach(b, frame)[0])
    caught, opens = opening(doc, cavity, core, part, _normal(frame))
    if caught:
        where = ", ".join(_at(as_was(p)) for points in caught.values() for p in points[:8])
        raise SwError(f"The halves would not come apart: they catch at {where}. Make the parting surface yourself and pass it as parting_surface.")
    say = lambda b: {"body": b.Name, "volume_mm3": round(volumes[b.Name] * 1e9, 3)}  # noqa: E731
    return {"part": part, "cavity": say(cavity), "core": say(core), "block_mm3": round(whole * 1e9, 3),
            "parting": {"surface": f"body:{made['surface']}", "edges": made["edges"], "shut_offs": [f"body:{n}" for n in made["shut_offs"]],
                        "walls": walls, "opens": opens}}


def _split_block(doc: Any, block: str, part: str, tools: list[str], frame: Any) -> tuple[list[Any], str]:
    """Divide the mould block with surfaces. Returns its pieces and the name the part has then. SolidWorks runs a split through
    every body the surfaces touch, the part among them. So only the pieces of the block are marked for it, and if that does
    not spare the part, the split is taken back and made again with the part moved out of the way for the moment."""
    from .tools_features import _discard_after, _tree_end

    body, o = g.resolve(doc, f"body:{block}").obj, frame.to_model([0.0, 0.0, 0.0])
    sides = [[sign * (a - b) for a, b in zip(frame.to_model(p), o)] for p in ([1.0, 0.0, 0.0], [0.0, 1.0, 0.0]) for sign in (1.0, -1.0)]
    reach = [_along(body, w) for w in sides]
    of_block = lambda b: all(abs(_along(b, w) - r) < 1e-7 for w, r in zip(sides, reach))  # noqa: E731  # a half reaches all four sides
    rest = lambda: [_mass(b) for b in g.bodies(doc) if not of_block(b)]  # noqa: E731
    there, at, start = rest(), _mass(g.resolve(doc, f"body:{part}").obj), _tree_end(doc)
    away = [10 * (reach[0] + reach[1]) * c for c in sides[0]]
    for aside in (False, True):
        if aside:
            _move(doc, at, away)
        _split_with(doc, tools, None if aside else of_block)
        if aside:
            _move(doc, [*_on(at[:3], away, 1.0), at[3]], [-c for c in away])
        if _same_bodies(there, rest()):
            return [b for b in g.bodies(doc) if of_block(b)], _body_at(doc, at)
        if left := _discard_after(doc, start):
            raise SwError(f"The parting surface also cuts bodies beside the block, and {left} could not be taken back; delete it with feature_action.")
    raise SwError("The parting surface also cuts other bodies of the part. Hide them or give a smaller margin.")


def _split_with(doc: Any, tools: list[str], wanted: Callable[[Any], bool] | None) -> None:
    """A split by surface bodies, of all solids or of those whose pieces are `wanted`."""
    import pythoncom
    from win32com.client import VARIANT

    from .tools_features import _last_feature, created_since

    doc.ClearSelection2(True)
    for t in tools:
        g.select(doc, f"body:{t}")
    fm = doc.FeatureManager
    before, count = _last_feature(doc).Name, len(g.bodies(doc))
    pieces = [b for b in SW.cast_all(fm.PreSplitBody2() or (), "IBody2") if b.GetType() == SW.C.swSolidBody]
    if len(pieces) <= count:
        doc.ClearSelection2(True)
        raise SwError("The parting surface does not cut the mould block in two; make it yourself and pass it as parting_surface.")
    marked = [b for b in pieces if wanted is None or wanted(b)] or pieces
    nowhere, unnamed = VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, [None] * len(marked)), VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_BSTR, [""] * len(marked))
    fm.PostSplitBody2(_dispatches(marked), False, nowhere, unnamed, "")
    created_since(doc, before, "split of the mould block")


def _mass(body: Any) -> list[float]:
    """Centroid and volume: what a body is known by when features rename it."""
    return list(body.GetMassProperties(1.0))[:4]


def _same_bodies(was: list[list[float]], now: list[list[float]]) -> bool:
    """Whether bodies, given by centroid and volume, are the same ones in the same places."""
    left = list(now)
    for b in was:
        i = next((i for i, c in enumerate(left) if math.dist(b[:3], c[:3]) < 1e-7 and abs(b[3] - c[3]) <= 1e-9 * b[3]), None)
        if i is None:
            return False
        del left[i]
    return not left


def _body_at(doc: Any, mass: list[float]) -> str:
    """Name of the solid with this centroid and volume. A block round a part can have the same centroid as the part."""
    return min(g.bodies(doc), key=lambda b: math.dist(_mass(b), mass)).Name


def _move(doc: Any, mass: list[float], by: Vec) -> None:
    from .tools_features import move_body

    move_body(bodies=[f"body:{_body_at(doc, mass)}"], translate=[to_mm(c) for c in by])


def _volume_of(doc: Any, name: str) -> float:
    return g.resolve(doc, f"body:{name}").obj.GetMassProperties(1.0)[3]


def _plane_ref(doc: Any, plane: str) -> g.Ref:
    """The parting plane. A flat face is taken by its point: the copy of the part has the same face in the same place."""
    try:
        return g.resolve(doc, plane)
    except SwError:
        p = [mm(float(c)) for c in plane.partition("@")[2].split(",")] if plane.lower().startswith("face@") else []
        if len(p) != 3:
            raise
        faces = g.faces(doc)
        return g.Ref(faces[g._nearest(faces, tuple(p))[0]], "face", plane)


# ------------------------------------------------------------------------------------------ what a tank holds
#
# Worked out on temporary bodies, so the model is not touched: a box round the tank up to the level, less the tank's own
# bodies, falls into the space around the tank and the spaces inside that the level closes off.

_MARGIN = 0.01  # m of box round the tank
_SPILL = 1e-6  # m to which the height where a tank runs over is found
_DROP = 1e-11  # m3 (0.01 mm3) that is no more than rounding
_LITTLE = 1e-3  # part of the liquid below which a pool that runs out lower down (the socket of a screw) is not worth a word
_STEPS = 24  # heights tried whatever the shape
_TRIES = 200  # heights of the shape's own that are tried at most: each takes SolidWorks a boolean operation
_EDGES = 5000  # edges looked at for these heights


def _along(body: Any, way: Vec) -> float:
    """How far a body reaches along a direction, metres."""
    found, *p = body.GetExtremePoint(*way)
    if not found:
        raise SwError("SolidWorks could not measure the body.")
    return _dot(p, way)


def _boolean(body: Any, other: Any, operation: int) -> list[Any]:
    """What is left of a temporary body without another one (SWBODYCUT), or inside it (SWBODYINTERSECT). Uses up `other`."""
    made, error = _copy_of(body).Operations2(operation, other)
    if error in (SW.C.swBodyOperationNoIntersect, SW.C.swBodyOperationDisjointBodies):
        return [body] if operation == SW.C.SWBODYCUT else []
    if error:
        raise SwError(f"SolidWorks could not work out the space inside ({const_name('swBodyOperation', error)}); check_geometry may show why.")
    return SW.cast_all(made or (), "IBody2")


def _copy_of(body: Any) -> Any:
    return SW.cast(body.Copy2(False), "IBody2")


def _outlet(volume: Callable[[float], float], low: float, high: float, turns: Sequence[float] = (), area: float = math.inf,
            little: float = _DROP) -> tuple[float, bool]:
    """The height up to which the most is held: it grows with the height until an opening is reached, then drops. An opening
    starts where the shape turns (`turns`), so what is held is looked at just below these heights as well as at even steps.
    `area` is how wide the space is at most, and less than `little` is not looked for. The other value says whether no
    height had to be left out for lack of time."""
    held = {low: 0.0, **{h: volume(h) for h in (low + (high - low) * k / _STEPS for k in range(1, _STEPS + 1))}}
    best = max(held.values())

    def at_most(h: float) -> float:
        """What is held up to a height is held in a layer above a lower height, and up to that one."""
        return held[under := max(k for k in held if k <= h)] + area * (h - under)

    likely: list[float] = []
    for h in sorted(h - _SPILL for h in turns if low + 2 * _SPILL < h < high):
        if not likely or h - likely[-1] > 1e-5:
            likely.append(h)
    tries, whole = 0, True
    for h in (h for step in (64, 16, 4, 1) for h in likely[::step]):  # all over first: much held somewhere rules out most of the rest
        if h not in held and at_most(h) > max(best, little):
            if tries == _TRIES:
                whole = False
                break
            tries, held[h] = tries + 1, volume(h)
            best = max(best, held[h])
    heights = sorted(held)
    k = max(range(len(heights)), key=lambda i: held[heights[i]])
    if best <= _DROP or k == len(heights) - 1:
        return heights[k], whole
    a, b = heights[k], heights[k + 1]
    while b - a > _SPILL:
        m = (a + b) / 2
        if (v := volume(m)) >= best:
            a, best = m, v
        else:
            b = m
    for digits in (3, 4, 5):  # the opening usually starts at a round height, where a rim can still be level with the liquid
        if a - _SPILL <= (h := round(b, digits)) <= b + _SPILL and volume(h) >= best:
            return h, whole
    return a, whole


def _turns_of(bodies: list[Any], up: Vec) -> tuple[list[float], bool]:
    """The heights along `up` where the shape of bodies turns: their corners, the highest and lowest points of curved edges,
    and those of round faces (a rounded rim). The other value says whether these are all: a freeform face can turn anywhere,
    and the edges of a large assembly are too many to look at."""
    out, whole, left = [_along(b, up) for b in bodies], True, _EDGES
    size = lambda b: math.dist((box := list(b.GetBodyBox()))[:3], box[3:6])  # noqa: E731
    for b in sorted(bodies, key=size, reverse=True):  # the tank before its screws
        if (n := b.GetEdgeCount()) > left:
            whole = False
            continue
        left -= n
        out += [_dot(list(v.GetPoint())[:3], up) for v in SW.cast_all(b.GetVertices(), "IVertex")]
        for e in SW.cast_all(b.GetEdges(), "IEdge"):
            curve = SW.cast(e.GetCurve(), "ICurve")
            if curve.IsCircle():
                prm = list(curve.CircleParams)
                out += _round_heights(prm[:3], prm[3:6], prm[6], 0.0, up)
            elif not curve.IsLine():
                out += _curve_heights(e, up)
        for f in SW.cast_all(b.GetFaces(), "IFace2"):
            surf = SW.cast(f.GetSurface(), "ISurface")
            if surf.IsCylinder():
                prm = list(surf.CylinderParams)
                if abs(_dot(prm[3:6], up)) < 1e-9:  # one that slopes is highest at an edge
                    out += [_dot(prm[:3], up) + s * prm[6] for s in (1.0, -1.0)]
            elif surf.IsSphere():
                prm = list(surf.SphereParams)
                out += [_dot(prm[:3], up) + s * prm[3] for s in (1.0, -1.0)]
            elif surf.IsTorus():
                prm = list(surf.TorusParams)
                out += _round_heights(prm[:3], prm[3:6], prm[6], prm[7], up)
            elif not (surf.IsPlane() or surf.IsCone()):
                whole = False
    return out, whole


def _round_heights(centre: Vec, axis: Vec, radius: float, thick: float, up: Vec) -> list[float]:
    """Where a circle, or a ring that is `thick` (a radius), is level."""
    reach = radius * math.sqrt(max(0.0, 1 - _dot(axis, up) ** 2))
    return [_dot(centre, up) + s * reach + t for s in (1.0, -1.0) for t in ((thick, -thick) if thick else (0.0,))]


def _curve_heights(edge: Any, up: Vec) -> list[float]:
    """Where a curved edge is level (the rim of a hole in a round wall)."""
    a, b = _span(edge)
    closed, n = edge.GetStartVertex() is None, 24
    high = lambda t: _dot(list(edge.Evaluate2(a + (b - a) * (t % 1.0 if closed else min(max(t, 0.0), 1.0)), 0))[:3], up)  # noqa: E731
    seen = [high(k / n) for k in range(n if closed else n + 1)]
    out = []
    for k in range(n) if closed else range(1, n):
        before, here, after = seen[k - 1], seen[k], seen[(k + 1) % len(seen)]
        if not (here >= max(before, after) or here <= min(before, after)) or before == here == after:
            continue
        t, step = k / n, 1 / n
        for _ in range(3):  # the turning point of a parabola through three points, each time closer together
            if bend := before - 2 * here + after:
                t += step * max(-1.0, min(1.0, (before - after) / 2 / bend))
            step /= 16
            before, here, after = high(t - step), high(t), high(t + step)
        out.append(here)
    return out


class _Inside:
    """The space in and around bodies, cut off at any height along `up`."""

    def __init__(self, bodies: list[Any], up: Vec):
        self.up, self.modeler = up, SW.cast(SW.app.GetModeler(), "IModeler")
        boxes = [list(b.GetBodyBox()) for b in bodies]
        lo, hi = [min(b[k] for b in boxes) for k in range(3)], [max(b[k + 3] for b in boxes) for k in range(3)]
        self.middle, self.across = [(a + b) / 2 for a, b in zip(lo, hi)], math.dist(lo, hi) + 2 * _MARGIN
        self.low, self.high = min(-_along(b, [-c for c in up]) for b in bodies), max(_along(b, up) for b in bodies)
        side = _unit(_cross(up, min(_AXES.values(), key=lambda a: abs(_dot(a, up)))))
        self.area = math.prod(sum(abs(c) * (q - p) for c, p, q in zip(d, lo, hi)) for d in (side, _cross(up, side)))  # the box seen from above
        self.turns, self.whole = _turns_of(bodies, up)
        space = [self.up_to(self.high + _MARGIN)]
        for b in bodies:
            space = [piece for s in space for piece in _boolean(s, _copy_of(b), SW.C.SWBODYCUT)]
        self.space = space

    def up_to(self, height: float) -> Any:
        """A box wider than everything, from below it up to a height."""
        floor = self.low - _MARGIN
        centre = _on(self.middle, self.up, floor - _dot(self.middle, self.up))
        return SW.cast(self.modeler.CreateBodyFromBox3(_doubles([*centre, *self.up, self.across, self.across, height - floor])), "IBody2")

    def parts(self, height: float, space: list[Any] | None = None) -> tuple[list[Any], list[Any]]:
        """The space (or that part of it) below a height: the pieces that are closed off, largest first, and those that are
        open to the outside."""
        if height <= self.low:
            return [], []
        closed, open_ = [], []
        for s in self.space if space is None else space:
            for p in _boolean(s, self.up_to(height), SW.C.SWBODYINTERSECT):
                (closed if -_along(p, [-c for c in self.up]) > self.low - _MARGIN / 2 else open_).append(p)
        return sorted(closed, key=_volume_in, reverse=True), open_

    def volume(self, height: float, space: list[Any] | None = None) -> float:
        return sum(map(_volume_in, self.parts(height, space)[0]))

    def looked(self, whole: bool, high: float) -> str:
        """How closely openings were looked for, when not everywhere they can start."""
        if whole and self.whole:
            return ""
        return (f" Openings were looked for every {to_mm(high - self.low) / _STEPS:.3g} mm at least, but not at every height where one can start "
                "(there are freeform faces or very many edges): a compartment that is shallower than that can be missed.")


def _volume_in(body: Any) -> float:
    return body.GetMassProperties(1.0)[3]


def _tank_bodies(doc: Any, bodies: list[str] | None) -> list[Any]:
    """Temporary copies of the solids that hold the liquid, in the coordinates of the open document."""
    if doc_kind(doc) == "assembly":
        if bodies:
            raise SwError("bodies names bodies of a part; in an assembly every visible component counts. Hide those that should not.")
        out, hidden = [], []
        for c in sorted(g.components(doc), key=lambda c: c.Name2.count("/")):  # parents first: their parts are hidden with them
            if g.is_suppressed(c):
                continue
            if c.IsHidden(False) or any(c.Name2.startswith(h + "/") for h in hidden):
                hidden.append(c.Name2)
                continue
            for b in SW.cast_all(c.GetBodies2(0), "IBody2"):
                if not b.Visible:
                    continue
                out.append(_copy_of(b))
                if not out[-1].ApplyTransform(SW.cast(c.GetSpecificTransform(True), "IMathTransform")):  # where it is when an exploded view is collapsed
                    raise SwError(f"SolidWorks could not place {c.Name2}.")
        return out
    return [_copy_of(_one_body(doc, b)) for b in bodies] if bodies else [_copy_of(b) for b in g.bodies(doc)]


def _surface_at(doc: Any, level: float | str, up: Vec) -> tuple[float, Vec]:
    """The liquid's surface: its height along its own normal, and that normal, on the side of `up`."""
    if isinstance(level, str) and not _is_number(level):
        r = g.resolve(doc, level)
        n = _direction(doc, level)
        if r.kind == "face" and SW.cast(r.obj.GetSurface(), "ISurface").IsPlane():
            at = list(r.obj.GetClosestPointOn(0.0, 0.0, 0.0))[:3]
        elif r.kind == "feature" and (plane := SW.try_cast(r.obj.GetSpecificFeature2(), "IRefPlane")) is not None:
            at = list(SW.cast(plane.Transform, "IMathTransform").ArrayData)[9:12]
        else:
            raise SwError(f"{level} is not a plane or a flat face; give one, or a height in mm along up.")
        if comp := g.component_of(level):  # its face is in the component's own coordinates
            put = g.Placement(g.find_component(doc, comp), assembled=True)
            at, n = put.point(at), put.direction(n)
        if abs(_dot(n, up)) < 1e-6:
            raise SwError(f"{level} stands upright, so it cannot be a liquid's surface. Name the direction that is up with up=.")
        if _dot(n, up) < 0:
            n = [-c for c in n]
        return _dot(at, n), n
    return mm(float(level)), up


@tool(WRITES, changes=lambda a: bool(a["create"]))
def cavity_volume(
    level: Annotated[float | str | None, Field(description=(
        "Surface of the liquid: a height in mm along `up`, measured from the origin, or a plane or flat face (tilted for a tank that is not level). "
        "Left out: brim-full, the height at which it holds most (all of a closed tank)."))] = None,
    up: Annotated[Literal["x", "y", "z", "-x", "-y", "-z"], Field(description="Direction that is up.")] = "y",
    density: Annotated[float | None, Field(gt=0, description="Density of the liquid in kg/m3 (water 1000, kerosene 800), for its mass.")] = None,
    bodies: Annotated[list[str] | None, Field(description="Solid bodies that hold it ('body:Name'); default all visible ones, in an assembly all visible components.")] = None,
    create: Annotated[bool, Field(description="Part only: also make the liquid solid bodies, for mass studies or mould cores. They do not follow later changes of the tank.")] = False,
) -> dict:
    """What a tank, sump or housing holds up to a level: volume, litres, centroid and mass of the liquid, with everything inside
    (baffles, fittings) taken off. Works on the open part or assembly without changing it (unless create); an exploded assembly
    is measured as assembled."""
    doc = SW.active()
    if doc_kind(doc) not in ("part", "assembly") or create and doc_kind(doc) != "part":
        raise SwError("create needs a part." if create else "This needs a part or an assembly.")
    solids = _tank_bodies(doc, bodies)
    if not solids:
        raise SwError("There is no visible solid body.")
    height, way = _surface_at(doc, level, _axis(up)) if level is not None else (None, _axis(up))
    inside = _Inside(solids, way)
    notes, whole = [], True
    brim = height is None
    if brim:
        height, whole = _outlet(inside.volume, inside.low, inside.high, inside.turns, inside.area)
    held, open_ = inside.parts(height)
    masses = [list(b.GetMassProperties(1.0)) for b in held]
    total = sum(m[3] for m in masses)
    if brim and not held:
        raise SwError("Nothing in it is closed off at any height: no part of it would hold a liquid with this direction up." + inside.looked(whole, inside.high))
    if brim and inside.volume(inside.high + _MARGIN / 2) >= total - 1e-15:
        height = min(height, max(_along(b, way) for b in held))
        notes.append("Closed all round, so filled completely.")
    elif brim:
        notes.append("Filled to the height at which it holds most: any higher and it runs over.")
    # what is held lower down, but runs out before the level is reached
    top = min(height, inside.high)
    below, most, little = top, 0.0, max(_DROP, _LITTLE * total)
    if top > inside.low:
        below, all_ = _outlet(lambda h: inside.volume(h, open_), inside.low, top, inside.turns, inside.area, little)
        most, whole = inside.volume(below, open_), whole and all_
    runs = f"it holds {most * 1e9:.1f} mm3 up to {to_mm(below):.6g} mm, where it runs out through an opening"
    if not held:
        raise SwError(f"The liquid cannot stand at {to_mm(height):.6g} mm: " + (
            f"{runs}." if most > _DROP else "nothing below that is closed off, or the level lies outside the tank." + inside.looked(whole, top)))
    if most > little:
        notes.append(f"Part of the tank is open below this level and is not counted: {runs}.")
    if looked := inside.looked(whole, inside.high if brim else top).strip():
        notes.append(looked)
    out: dict[str, Any] = {"level_mm": round(to_mm(height), 3), **({"note": " ".join(notes)} if notes else {})}
    say = lambda c, v: {"volume_mm3": round(v * 1e9, 3), "litres": round(v * 1e3, 6), "centroid_mm": [round(to_mm(x), 4) + 0.0 for x in c],  # noqa: E731
                        **({"mass_kg": round(v * density, 6)} if density else {})}
    out = {**say([sum(m[k] * m[3] for m in masses) / total for k in range(3)], total), **out}
    if len(held) > 1:
        out["regions"] = [say(m[:3], m[3]) for m in masses[:_ROWS]]
        if len(held) > _ROWS:
            out["regions_not_shown"] = len(held) - _ROWS
    if create:
        out["bodies"] = _solids_from(doc, held)
    return out


def _is_number(text: str) -> bool:
    from .tools_features import _is_number as number

    return number(text)


def _solids_from(doc: Any, temporary: list[Any]) -> list[str]:
    """Bodies of the part made from temporary ones."""
    from .tools_features import _or_nothing

    made = []
    with _or_nothing(doc):
        for b in temporary:
            before, volume = _names(g.bodies(doc)), _volume_in(b)
            f = SW.part(doc).CreateFeatureFromBody3(b, False, SW.C.swCreateFeatureBodyCheck)
            new = [x for x in g.bodies(doc) if x.Name not in before]
            if f is None or len(new) != 1 or abs(_volume_in(new[0]) - volume) > 1e-6 * volume:
                raise SwError("SolidWorks could not make the liquid a body.")
            made.append(f"body:{new[0].Name}")
    return made


# ------------------------------------------------------------------------------------------ curves


def _curve_facts(feat: Any, hint: str) -> dict[str, Any]:
    """Length and ends of a curve feature, read back from its pieces."""
    curve = SW.try_cast(feat.GetSpecificFeature2(), "IReferenceCurve")
    pieces = [g.edge_info(e, 0) for e in SW.cast_all(curve.GetSegments() or (), "IEdge")] if curve is not None else []
    if not pieces:
        raise SwError(f"SolidWorks could not make the curve. {hint}")
    out: dict[str, Any] = {"length_mm": round(sum(p["length"] for p in pieces), 4), "pieces": len(pieces)}
    ends = [p[k] for p in pieces for k in ("start", "end") if k in p]
    free = [p for p in ends if sum(math.dist(p, q) < 1e-3 for q in ends) == 1]
    if len(free) == 2:
        out["start_mm"], out["end_mm"] = free
    else:
        out["closed"] = not free
    return out


def _points_from(path: str) -> list[list[float]]:
    """Points from a text file: x, y, z in mm on each line, apart by commas, semicolons, blanks or tabs."""
    out = []
    for n, line in enumerate(app().path(path, must_exist=True, suffixes=(".txt", ".csv", ".sldcrv", ".xyz")).read_text(encoding="utf-8-sig").splitlines(), 1):
        words = re.split(r"[\s,;]+", line.strip().strip(",;"))
        if words == [""] or line.lstrip().startswith("#"):
            continue
        try:
            out.append([float(w.removesuffix("mm")) for w in words])
        except ValueError:
            if out:
                raise SwError(f"Line {n} of {path} is not x, y, z: {line.strip()[:80]}") from None
            continue  # a heading
        if len(out[-1]) != 3:
            raise SwError(f"Line {n} of {path} has {len(out[-1])} numbers; each line needs x, y, z in mm.")
    return out


@tool(WRITES)
def curve(
    kind: Annotated[Literal["points", "projected", "composite"], Field(description=(
        "points: a smooth curve through points; projected: a sketch projected square to its plane onto faces (seal and oil grooves on a "
        "cylinder, trim lines on a skin), or onto a second sketch; composite: joined edges, sketches and curves that meet end to end."))],
    points: Annotated[list[list[float]] | None, Field(description="points: [[x, y, z], ...] in model mm, in order; the first one again at the end closes the curve.")] = None,
    file: Annotated[str | None, Field(description="points: a text file instead, with x, y, z in mm on each line.")] = None,
    sketch: Annotated[str | None, Field(description="projected: the sketch; default is the latest.")] = None,
    faces: Annotated[list[str] | None, Field(description="projected: the faces it lands on ('face@x,y,z').")] = None,
    refs: Annotated[list[str] | None, Field(description="composite: what to join ('edge@x,y,z', 'sketch:Name', 'feature:Curve1'); projected without faces: the second sketch.")] = None,
    reverse: Annotated[bool, Field(description="projected: land on the other side of a face that goes round the sketch.")] = False,
) -> dict:
    """A curve in space, for sweep paths, loft guides and patterns along a curve: pass its use_as value there.
    Example: curve(kind='projected', sketch='Sketch2', faces=['face@0,30,20']), then sweep(path='feature:Curve1',
    circular_diameter=3, cut=True)."""
    given = {"points": points, "file": file, "sketch": sketch, "faces": faces, "refs": refs, "reverse": reverse}
    takes = {"points": {"points", "file"}, "projected": {"sketch", "faces", "refs", "reverse"}, "composite": {"refs"}}[kind]
    if wrong := [k for k, v in given.items() if v and k not in takes]:
        raise SwError(f"{wrong[0]} does not apply to kind='{kind}'; leave it out.")
    if kind == "points":
        if bool(points) == bool(file):
            raise SwError("Give points or a file.")
        points = points or _points_from(file)
        if any(len(p) != 3 for p in points):
            raise SwError("Each point is [x, y, z] in mm.")
        if len(points) < 2:
            raise SwError("A curve needs at least two points.")
        if (twice := next((i for i, (p, q) in enumerate(zip(points, points[1:]), 1) if math.dist(p, q) < 1e-3), None)) is not None:
            raise SwError(f"Points {twice} and {twice + 1} are the same.")
    elif kind == "projected" and bool(faces) == bool(refs) or refs and kind == "projected" and len(refs) != 1:
        raise SwError("Give the faces the sketch lands on, or one second sketch in refs.")
    elif kind == "composite" and len(refs or []) < 2:
        raise SwError("A composite curve joins two or more edges, sketches or curves; name them in refs.")
    from .tools_features import _curve_ref, _last_feature, _select_sketch, created_since

    doc = SW.active("part")
    if doc.SketchManager.ActiveSketch is not None:
        doc.SketchManager.InsertSketch(True)
    before = _last_feature(doc).Name
    hint = ""
    with _one_feature(doc):
        if kind == "points":
            doc.InsertCurveFileBegin()
            taken = [doc.InsertCurveFilePoint(*map(mm, p)) for p in points]
            if not doc.InsertCurveFileEnd() or not all(taken):
                raise SwError("SolidWorks could not run a curve through these points.")
        elif kind == "projected":
            _select_sketch(doc, sketch, mark=0 if faces else 1)
            for f in faces or []:
                g.select(doc, f)
            for r in refs or []:
                g.select(doc, _curve_ref(r), mark=1)
            doc.InsertProjectedSketch2(int(reverse))
            hint = "The sketch must land on the faces when it moves square to its own plane." if faces else "Seen along each other's plane, the two sketches must be as long as each other."
        else:
            doc.ClearSelection2(True)
            for r in refs:
                g.select(doc, _curve_ref(r), mark=1)
            doc.InsertCompositeCurve()
            hint = "The pieces must meet end to end."
        out = created_since(doc, before, "curve", hint)
        out.pop("volume_mm3", None)
        out |= _curve_facts(g.feature_by_name(doc, out["feature"]), hint)
    out["use_as"] = f"feature:{out['feature']}"
    return out


# ------------------------------------------------------------------------------------------ surfaces


_NET = 8192  # selection mark of the n-th curve of a boundary surface: n times this, plus the direction (1 or 2)


def _one_way(doc: Any, refs: list[str], direction: int) -> None:
    from .tools_features import _curve_ref

    for i, r in enumerate(refs):
        g.select(doc, _curve_ref(r), mark=_NET * (i + 1) + direction)


def _boundary(doc: Any, one: list[str], two: list[str]) -> None:
    """A boundary surface through the curves `one`, and across them `two`."""
    fm = doc.FeatureManager
    doc.ClearSelection2(True)
    _one_way(doc, one, 1)
    _one_way(doc, two, 2)
    for way, refs in enumerate((one, two)):
        for i in range(len(refs)):
            fm.SetNetBlendCurveData(way, i, 0, 0.0, 1.0, True)  # SolidWorks takes a tangency here, but makes the same surface
        fm.SetNetBlendDirectionData(way, 32, 0, False, False)
    fm.InsertNetBlend2(2, len(one), len(two), False, 0.0001, False, True, True, True, False, -1.0, -1.0, False, -1, False, False, -1.0, False, -1.0, True, False)


def _sheet_edges(doc: Any, refs: list[str], what: str) -> list[g.Ref]:
    """Open edges of surface bodies."""
    out = []
    for r in refs:
        ref = g.resolve(doc, r)
        if ref.kind != "edge":
            raise SwError(f"{r} is not an edge.")
        if SW.cast(ref.obj.GetBody(), "IBody2").GetType() != SW.C.swSheetBody:
            raise SwError(f"{r} belongs to a solid; {what} works on the open edges of a surface body." + (" delete_faces takes holes out of a solid." if what == "untrim" else ""))
        if len([f for f in ref.obj.GetTwoAdjacentFaces2() or () if f is not None]) != 1:
            raise SwError(f"{r} lies inside the surface, not on its rim.")
        out.append(ref)
    return out


def _areas(doc: Any) -> dict[str, float]:
    from .tools_features import _area_mm2

    return {b.Name: _area_mm2(b) for b in g.surface_bodies(doc)}


def _ruled(doc: Any, edges: list[str], distance: float, direction: str, reverse: bool) -> None:
    """A strip from edges. Along a plane SolidWorks may lay it back over the body it starts from: then the other way is taken."""
    from .tools_features import _discard_keeping_sketch, _last_feature

    kind = {"tangent": 0, "normal": 1}.get(direction, 3)
    before = _last_feature(doc).Name
    for flip in (False, True) if kind == 3 else (reverse,):
        plane = g.resolve(doc, direction) if kind == 3 else None
        start = [g.resolve(doc, e) for e in edges]
        if wrong := next((e for e, r in zip(edges, start) if r.kind != "edge"), None):
            raise SwError(f"{wrong} is not an edge.")
        old = [f for r in start for f in SW.cast_all([f for f in r.obj.GetTwoAdjacentFaces2() or () if f is not None], "IFace2")]
        sheets = _names(g.surface_bodies(doc))
        doc.ClearSelection2(True)
        for r in start:
            r.select(doc, mark=4)
        if plane:
            plane.select(doc, mark=1)
        doc.FeatureManager.InsertRuledSurfaceFromEdge2(kind, mm(distance), flip, flip, False, 0.0, False, 0.0, 0.0, 0.0, True)
        doc.ClearSelection2(True)
        made = [f for b in g.surface_bodies(doc) if b.Name not in sheets for f in SW.cast_all(b.GetFaces(), "IFace2")]
        if kind != 3 or not made or flip:
            return
        if all(min(_to(f, s.at) for f in old) < 1e-7 for s in _spots(made[:1])[::200]) == reverse:
            return
        _discard_keeping_sketch(doc, _last_feature(doc))
        if _last_feature(doc).Name != before:
            raise SwError("SolidWorks could not turn the strip to the other side.")


def more_surface(doc: Any, kind: str, profiles: list[str], distance: float, reverse: bool, edges: list[str] | None, body: str | None, path: str | None,
                 profiles2: list[str] | None, direction: str | None) -> dict:
    """The kinds of surface() that work on edges, nets of curves and other surfaces."""
    from .tools_features import _body, _curve_ref, _last_feature, created_since

    if kind in ("ruled", "extend") and (not edges or distance <= 0):
        raise SwError(f"{kind} needs edges and a distance in mm above 0.")
    if kind == "extend" and direction not in (None, "tangent", "curved"):
        raise SwError("direction is 'tangent' or 'curved' when a surface is extended.")
    if kind == "boundary" and (len(profiles) < 2 or len(profiles2 or []) == 1):
        raise SwError("A boundary surface needs two or more curves in profiles, and two or more in profiles2 if any.")
    if kind == "sweep" and (len(profiles) != 1 or not path):
        raise SwError("A swept surface needs one profile and a path.")
    if kind == "untrim" and bool(body) == bool(edges):
        raise SwError("untrim needs the surface body as body='body:Name' to close all its holes, or one edge of each hole to close as edges=['edge@x,y,z'], and not both.")
    fm = doc.FeatureManager
    areas, before = _areas(doc), _last_feature(doc).Name
    with _one_feature(doc):
        if kind == "extend":
            rim = _sheet_edges(doc, edges, "extend")
            doc.ClearSelection2(True)
            for r in rim:
                r.select(doc, mark=1)
            doc.InsertExtendSurface(direction != "curved", 0, mm(distance))
            hint = "The surface may not go on that far without running into itself."
        elif kind == "untrim" and edges:
            rim = _sheet_edges(doc, edges, "untrim")
            if len({SW.cast(r.obj.GetBody(), "IBody2").Name for r in rim}) > 1:
                raise SwError("The edges belong to several surface bodies; close the holes of one body at a time.")
            at = [_marks(r.obj)[1][0] for r in rim]
            doc.ClearSelection2(True)
            for r in rim:
                r.select(doc)
            fm.InsertDeleteHoleForSurface()
            hint = "The edges must be on the rim of a hole, not on the outer rim of the surface; fill_surface closes openings that SolidWorks does not take for a hole."
        elif kind == "untrim":
            sheet = _body(doc, body)
            if sheet.GetType() != SW.C.swSheetBody:
                raise SwError(f"{body} is not a surface body.")
            doc.ClearSelection2(True)
            for f in SW.cast_all(sheet.GetFaces(), "IFace2"):
                g.Ref(f, "face", body).select(doc)
            fm.InsertUntrimSurface2(1, 0, 0.0, True, False)
            hint = "It must have holes inside its faces; openings that run across several faces are closed with fill_surface."
        elif kind == "ruled":
            _ruled(doc, edges, distance, direction or "normal", reverse)
            hint = "direction may not suit the edges: try 'normal', 'tangent' or a plane."
        elif kind == "boundary":
            _boundary(doc, profiles, profiles2 or [])
            hint = "The curves of one direction must not cross each other, and each must meet every curve of the other direction."
        else:
            doc.ClearSelection2(True)
            g.select(doc, _curve_ref(profiles[0]), mark=1)
            g.select(doc, _curve_ref(path), mark=4)
            fm.InsertSweepSurface3(False, 0, False, False, 0, 0, 0, True, True, 0.0, True, False, 0.0, 0)
            hint = "The path must start in the plane of the profile and not turn tighter than the profile is wide."
        out = created_since(doc, before, f"{kind} surface", hint)
        out.pop("volume_mm3", None)
        now = _areas(doc)
        changed = [n for n, a in now.items() if abs(a - areas.get(n, 0.0)) > 1e-3]
        if len(changed) != 1:
            raise SwError(f"The {kind} surface did not come out as one body." if changed else f"The {kind} surface changed nothing. {hint}")
        if kind == "untrim" and edges:  # an edge of the outer rim beside one of a hole is passed over without a word
            left = SW.cast_all(next(b for b in g.surface_bodies(doc) if b.Name == changed[0]).GetEdges() or (), "IEdge")
            if still := next((e for e, p in zip(edges, at) if any(_to(x, p) < 1e-7 for x in left)), None):
                raise SwError(f"{still} is still an edge of the surface, so nothing was changed. {hint}")
        out.update(body=f"body:{changed[0]}", area_mm2=now[changed[0]], surfaces=list(now))
    return out


@tool(WRITES)
def replace_face(
    faces: Annotated[list[str], Field(min_length=1, description="Faces of a solid body to replace ('face@x,y,z'); several must touch each other.")],
    surface: Annotated[str, Field(description="Surface body that takes their place ('body:Name'). It should reach past their outline on all sides; where it does not, SolidWorks carries it on in its own shape if it can.")],
) -> dict:
    """Put a face of a solid on a surface: the neighbouring walls are extended or cut back to meet it (give a block the shape of a
    skin, refit a tool to a changed surface). The surface body stays. Example: replace_face(faces=['face@0,20,0'],
    surface='body:Surface-Loft1')."""
    from .tools_features import _body, _last_feature, _or_nothing, _volume, created_since

    doc = SW.active("part")
    picked = []
    for f in faces:
        ref = g.resolve(doc, f)
        if ref.kind != "face" or SW.cast(ref.obj.GetBody(), "IBody2").GetType() != SW.C.swSolidBody:
            raise SwError(f"{f} is not a face of a solid body.")
        picked.append(ref)
    sheet = _body(doc, surface)
    if sheet.GetType() != SW.C.swSheetBody:
        raise SwError(f"{surface} is not a surface body.")
    volume, before = _volume(doc), _last_feature(doc).Name
    doc.ClearSelection2(True)
    with _or_nothing(doc):
        for r in picked:
            r.select(doc, mark=1)
        g.Ref(sheet, "body", surface).select(doc, mark=2)
        doc.InsertFeatureReplaceFace()
        hint = "It should reach past the outline of the faces on every side (surface(kind='extend') lengthens it), and every neighbouring wall must be able to meet it."
        out = created_since(doc, before, "replaced face", hint)
        if out.get("rebuild") or out.get("volume_mm3") == volume:
            raise SwError(f"The face could not be put on {surface}. {hint}")
    if volume is not None and "volume_mm3" in out:
        out["volume_change_mm3"] = round(out["volume_mm3"] - volume, 3)
    return out


# ------------------------------------------------------------------------------------------ smooth ends
#
# SolidWorks takes the wish for a tangent end and may still make something else, or run off the wrong way. So the new faces
# are looked at where they start: their tangent plane has to hold the direction in which the old ones would go on.

ENDING = {"free": "swTangencyNone", "normal": "swTangencyNormalToProfile", "tangent": "swTangencyAllFaces"}
Way = tuple[Vec, Vec]  # a point and the direction on from it
_STEP = 1e-5  # m
_GAP = 5e-6  # m: new faces meet the old edge to a tolerance only (a circle becomes a spline)
_KINK = 1.0  # degrees that still count as smooth


def _to(face: Any, p: Vec) -> float:
    """How far a point is from a face or an edge, metres."""
    q = face.GetClosestPointOn(*p)
    return math.inf if q is None else math.dist(p, list(q)[:3])


def _marks(edge: Any) -> list[tuple[Vec, Vec]]:
    """Three points inside an edge, with its direction there."""
    a, b = _span(edge)
    at = [list(edge.Evaluate2(a + (b - a) * k / 4, 1)) for k in (1, 2, 3)]
    return [(v[:3], v[3:6]) for v in at]


def _way_on(face: Any, p: Vec, along: Vec) -> Way:
    """The direction in which a face would go on past its edge at p."""
    w = _unit(_cross(list(SW.cast(face.GetSurface(), "ISurface").EvaluateAtPoint(*p))[:3], along))
    return p, [-c for c in w] if _to(face, _on(p, w, _STEP)) < _to(face, _on(p, w, -_STEP)) else w


def ways_on(edges: list[Any], but: Any = None) -> list[list[Way]]:
    """For points on edges, how each of the faces there would go on, without the face `but`. Taken down before the new
    surface is made, because a feature replaces the edges."""
    out = []
    for e in edges:
        faces = [f for f in SW.cast_all([f for f in e.GetTwoAdjacentFaces2() or () if f is not None], "IFace2") if but is None or SW.app.IsSame(f, but) != 1]
        out += [[_way_on(f, p, along) for f in faces] for p, along in _marks(e) if faces]
    return out


@dataclass
class End:
    """What a loft has to leave a profile in line with: directions on from its neighbours, or square to the profile's plane."""

    which: str
    ways: list[list[Way]]
    plane: tuple[Vec, Vec] | None = None


def end_of(doc: Any, ref: str, how: str, which: str) -> End | None:
    from .tools_features import _curve_ref

    if how == "free":
        return None
    r = g.resolve(doc, _curve_ref(ref))
    if how == "tangent":
        if r.kind not in ("face", "edge"):
            raise SwError(f"{which}='tangent' goes on from the walls round a face or edge, but {ref} is a sketch. Give the face or edge it lies on as the profile, or use 'normal'.")
        ways = ways_on(SW.cast_all(r.obj.GetEdges(), "IEdge"), r.obj) if r.kind == "face" else ways_on([r.obj])
        if not ways:
            raise SwError(f"{which}='tangent': {ref} has no neighbouring face to go on from.")
        return End(which, ways)
    if r.kind == "face" and SW.cast(r.obj.GetSurface(), "ISurface").IsPlane():
        return End(which, [], (list(r.obj.GetClosestPointOn(0.0, 0.0, 0.0))[:3], _unit(list(r.obj.Normal)[:3])))
    sk = SW.try_cast(r.obj.GetSpecificFeature2(), "ISketch") if r.kind == "feature" else None
    if sk is None or sk.Is3D():
        raise SwError(f"{which}='normal' needs a flat profile: a 2D sketch or a flat face.")
    frame = SketchFrame(sk)
    return End(which, [], (frame.to_model([0.0, 0.0, 0.0]), _normal(frame)))


def _square_to(faces: list[Any], at: Vec, n: Vec) -> list[list[Way]]:
    """Points where faces start from a plane, with the direction square to it towards the faces."""
    tips = [p for f in faces for s in [list(f.GetTessTriangles(True) or ())] for p in zip(s[::3], s[1::3], s[2::3])]
    high = lambda p: _dot([a - b for a, b in zip(p, at)], n)  # noqa: E731
    side = 1.0 if sum(map(high, tips)) >= 0 else -1.0
    out = []
    for f in faces:
        if SW.cast(f.GetSurface(), "ISurface").IsPlane() and abs(_dot(list(f.Normal)[:3], n)) > 1 - 1e-9:
            continue  # the flat end itself
        for marks in map(_marks, SW.cast_all(f.GetEdges() or (), "IEdge")):
            if all(abs(high(p)) < _GAP for p, _ in marks):
                out += [[(p, [side * c for c in n])] for p, _ in marks]
    return out


def _bend(faces: list[Any], p: Vec, w: Vec) -> float | None:
    """The angle between a direction and the faces that go on from p, degrees: 90 when they run the other way."""
    near = [f for f in faces if _to(f, p) < _GAP]
    if not near:
        return None
    face = min(near, key=lambda f: _to(f, _on(p, w, _STEP)))
    ahead = _dot([a - b for a, b in zip(list(face.GetClosestPointOn(*_on(p, w, _STEP)))[:3], p)], w) / _STEP
    if ahead < 0.5:
        return math.degrees(math.acos(math.sqrt(max(ahead, 0.0))))
    n = list(SW.cast(face.GetSurface(), "ISurface").EvaluateAtPoint(*list(face.GetClosestPointOn(*p))[:3]))[:3]
    return math.degrees(math.asin(min(1.0, abs(_dot(n, w)))))


def kink(faces: list[Any], ways: list[list[Way]]) -> float | None:
    """The largest angle between how faces should go on and how they do, degrees. Where two old faces meet, either will do.
    None when the faces do not start there."""
    worst = None
    for choice in ways:
        found = [a for p, w in choice if (a := _bend(faces, p, w)) is not None]
        if not found:
            return None
        worst = max(worst or 0.0, min(found))
    return worst


def smooth_loft(doc: Any, kind: Literal["loft", "lofted cut", "lofted surface"], profiles: list[str], guides: list[str], hows: tuple[str, str],
                lengths: tuple[float, float]) -> tuple[Any, dict[str, float]]:
    """A loft that leaves its first and last profile as `hows` says. What SolidWorks makes is measured there, and made again
    with the direction turned round where it runs back into its neighbour. Returns the feature and the angles left."""
    from .tools_features import _curve_ref, _discard_keeping_sketch, _last_feature, _redefine

    types = [getattr(SW.C, ENDING[h]) for h in hows]
    fm = doc.FeatureManager

    def make(turned: tuple[bool, ...]) -> Any:
        doc.ClearSelection2(True)
        for mark, refs in ((1, profiles), (2, guides)):
            for r in refs:
                g.select(doc, _curve_ref(r), mark=mark)
        before = _last_feature(doc).Name
        if kind == "loft":  # away from the profile and into the loft is what SolidWorks calls the reversed direction
            fm.InsertProtrusionBlend2(False, True, False, 1.0, *types, *lengths, *[not t for t in turned], False, 0.0, 0.0, 0, True, True, True, 0)
        elif kind == "lofted cut":
            fm.InsertCutBlend(False, True, False, 1.0, *types, False, 0.0, 0.0, 0, True, True)
        else:
            doc.InsertLoftRefSurface2(False, True, False, 1.0, *types)
        doc.ClearSelection2(True)
        if (feat := _last_feature(doc)).Name == before:
            return None
        if kind == "lofted cut":  # the call for a cut has no place for these
            data = SW.cast(feat.GetDefinition(), "ILoftFeatureData")
            data.AccessSelections(doc, None)
            if ends[0]:
                data.StartTangentLength, data.ReverseStartTangentDirection = lengths[0], turned[0]
            if ends[1]:
                data.EndTangentLength, data.ReverseEndTangentDirection = lengths[1], turned[1]
            try:
                _redefine(doc, feat, data, "")
            except SwError:  # it may still take the other direction
                _discard_keeping_sketch(doc, feat)
                return None
        return feat

    ends = [end_of(doc, r, how, which) for r, how, which in zip((profiles[0], profiles[-1]), hows, ("start", "end"))]
    wrong: list[set[bool]] = [set(), set()]
    said = f"SolidWorks made no {kind} with these ends."
    with _one_feature(doc):
        for turned in itertools.product(*[(False, True) if e and kind != "lofted surface" else (False,) for e in ends]):
            if any(t in w for t, w in zip(turned, wrong)) or (feat := make(turned)) is None:
                continue
            faces, out = SW.cast_all(feat.GetFaces() or (), "IFace2"), {}
            for i, e in enumerate(ends):
                if e is None:
                    continue
                angle = kink(faces, _square_to(faces, *e.plane) if e.plane else e.ways)
                if angle is None:
                    said = f"The {kind} does not reach its {e.which} profile, so its direction there could not be checked."
                elif angle > _KINK:
                    wrong[i].add(turned[i])
                    said = f"SolidWorks makes the {kind} with a kink of {angle:.1f} degrees at the {e.which} instead of smoothly."
                else:
                    out[f"{e.which}_angle_deg"] = round(angle, 3)
            if len(out) == sum(e is not None for e in ends):
                return feat, out
            _discard_keeping_sketch(doc, feat)
    raise SwError(f"{said} Try the other kind of end, a shorter length of it, or profiles further apart.")
