"""Manufacturability checks: a part measured against shop limits for sheet metal, machining, 3D printing or moulding.

What is measured follows from the faces and edges of the body alone. The first half reads them from SolidWorks into plain
data (millimetres), the second half works on that data only. Wall thickness and what a tool reaches are looked at by rays
from points spread over the faces, as draft_check looks at undercuts.
"""

from __future__ import annotations

import itertools
import math
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import Field

from . import geometry as g
from . import shapes
from .com import SW, to_mm
from .errors import SwError
from .registry import WRITES, tool
from .tools_sheetmetal import (
    _cross,
    _dot,
    _flat_patterns,
    _gauge,
    _in_plane,
    _is_flat,
    _sheet_bodies,
    _sheet_metal_feature,
    _span,
    _unit,
    flat_pattern,
    unfolded_note,
)
from .tools_sketch import _doubles
from .tools_surface import _FLAT, _LIFT, _MINOR, Spot, _blocked, _box, _hits, _onto_cylinder, _spots, draft_check

Vec = list[float]

_NEAR = 2e-3  # mm: faces and points closer than this belong together
_FINE = 2.5e-3  # mm: how far a measured value may be off, because arcs are followed to 0.002
_ROWS = 40  # findings listed for each rule


@dataclass(frozen=True)
class Rule:
    limit: float | None  # default; None when it depends on the part
    source: str
    unit: str
    advice: str
    most: bool = False  # the value may be this at most, instead of at least


_GUIDE = "design_guide('{}'), a rule of thumb"
_THIN = "Make the wall thicker, or support it with a rib: a thin one {}."
RULES: dict[str, dict[str, Rule]] = {
    "sheet_metal": {
        "hole_to_bend_t": Rule(2.5, _GUIDE.format("sheet_metal"), "mm", "Move the hole away from the bend, or cut it after bending: next to a bend it is pulled out of shape."),
        "hole_diameter_t": Rule(1.0, _GUIDE.format("sheet_metal"), "mm", "Make the hole or slot wider, or have it drilled or laser cut: a punch thinner than the sheet breaks."),
        "hole_to_edge_t": Rule(2.0, "rule of thumb for punching", "mm", "Move the hole in from the edge of the sheet, or make a notch of it: the strip left over tears or bulges."),
        "edge_distance_d": Rule(2.0, _GUIDE.format("fasteners"), "mm", "For a hole that carries a fastener: move it in from the edge, or check the bearing and tear-out strength."),
        "web_t": Rule(2.0, "design_guide('structures') for plates, a rule of thumb", "mm", "Move the openings apart, or join them into one."),
        "flange_t": Rule(4.0, _GUIDE.format("sheet_metal"), "mm", "Make the flange longer, or bend it long and trim it: it does not reach across the die of a press brake."),
        "bend_radius_t": Rule(None, _GUIDE.format("sheet_metal"), "mm", "Take a larger bend radius, bend a softer temper and heat treat afterwards, or bend across the rolling direction."),
    },
    "machined": {
        "corner_depth_r": Rule(6.0, _GUIDE.format("structures"), "mm", "Give the inside corner a larger radius (or relieve it with a drilled hole): the cutter has to be long and thin otherwise. "
                               "A sharp one takes spark erosion or broaching."),
        "hole_depth_d": Rule(5.0, "rule of thumb for twist drills; deeper holes take pecking, gun drilling or boring", "x diameter",
                             "Make the hole wider or shallower, step it, or drill it from both sides.", most=True),
        "wall": Rule(None, "no default", "mm", _THIN.format("bends away from the cutter and chatters")),
    },
    "printed": {
        "overhang_deg": Rule(45.0, _GUIDE.format("structures") + " for FDM, resin and metal powder bed (LPBF); not for SLS and MJF", "degrees from horizontal",
                             "Turn the part (up=), give the face a chamfer of 45 degrees, or allow for supports there."),
        "wall": Rule(None, "no default", "mm", _THIN.format("comes out with gaps, warps or breaks when the supports are taken off")),
    },
    "moulded": {
        "draft_deg": Rule(1.0, "rule of thumb for injection moulding; a textured face takes more", "degrees", "Give the wall draft with draft(), or let the parting line run elsewhere (pull=)."),
        "wall": Rule(None, "no default", "mm", _THIN.format("does not fill")),
        "wall_ratio": Rule(1.25, "rule of thumb for injection moulding: walls within about 25 % of each other", "x the usual wall",
                           "Core the thick place out and stiffen it with ribs: it cools last, sinks in and warps the part.", most=True),
    },
}

# ------------------------------------------------------------------------------------------ faces and edges as plain data


@dataclass(eq=False)
class Edge:
    kind: str  # line, circle (or an arc of one), other
    points: list[Vec]  # along it; a closed one comes back to its first point
    centre: Vec | None = None  # of a circle or arc
    radius: float = 0.0
    sides: list[int] = field(default_factory=list)  # the faces that meet there

    def middle(self) -> Vec:
        if self.kind == "line":
            return [(a + b) / 2 for a, b in zip(self.points[0], self.points[-1])]
        return self.points[len(self.points) // 2]

    def beside(self, face: int) -> int | None:
        return next((s for s in self.sides if s != face), None)


@dataclass(eq=False)
class Loop:
    outer: bool
    edges: list[Edge]

    def ring(self) -> tuple[Vec, float] | None:
        """Centre and radius of a loop that is one full circle, in one piece or in arcs (imports have round walls in halves)."""
        c, r = (self.edges[0].centre, self.edges[0].radius) if self.edges else (None, 0.0)
        whole = c is not None and all(e.centre is not None and abs(e.radius - r) < _NEAR and math.dist(e.centre, c) < _NEAR for e in self.edges)
        return (c, r) if whole else None


@dataclass(eq=False)
class Face:
    kind: str  # plane, cylinder, cone, other; gusset for all faces of a gusset pressed into a bend
    loops: list[Loop]
    point: Vec = field(default_factory=lambda: [0.0, 0.0, 0.0])  # on the plane, or on the axis
    way: Vec = field(default_factory=lambda: [0.0, 0.0, 1.0])  # outward normal of a plane, axis of a cylinder or cone
    radius: float = 0.0  # of a cylinder
    hollow: bool = False  # the material is outside the cylinder or cone: a hole or an inside corner
    com: Any = None
    gusset: str = ""  # the feature it belongs to, when it is one of a gusset

    def edges(self) -> Iterator[Edge]:
        for loop in self.loops:
            yield from loop.edges


def _mm(p: Any) -> Vec:
    return [c * 1000 for c in list(p)[:3]]


def _read(body: Any) -> list[Face]:
    out: list[Face] = []
    seen: dict[tuple, Edge] = {}
    for i, f in enumerate(SW.cast_all(body.GetFaces(), "IFace2")):
        surf = SW.cast(f.GetSurface(), "ISurface")
        face = Face("other", [], com=f)
        if surf.IsPlane():
            face.kind, face.way, face.point = "plane", _unit(list(f.Normal)), _mm(list(surf.PlaneParams)[3:6])
        elif surf.IsCylinder():
            p = list(surf.CylinderParams)
            face.kind, face.way, face.point, face.radius, face.hollow = "cylinder", _unit(p[3:6]), _mm(p), p[6] * 1000, bool(f.FaceInSurfaceSense())
        elif surf.IsCone():
            p = list(surf.ConeParams)
            face.kind, face.way, face.point, face.hollow = "cone", _unit(p[3:6]), _mm(p), bool(f.FaceInSurfaceSense())
        for loop in SW.cast_all(f.GetLoops() or [], "ILoop2"):
            edges = [_edge(e, seen) for e in SW.cast_all(loop.GetEdges() or [], "IEdge")]
            for e in edges:
                e.sides.append(i)
            face.loops.append(Loop(bool(loop.IsOuter()), edges))
        out.append(face)
    return out


def _edge(edge: Any, seen: dict[tuple, Edge]) -> Edge:
    """An edge, the same object from both of its faces: SolidWorks gives a new one each time, with the same curve."""
    curve = SW.cast(edge.GetCurve(), "ICurve")  # has to come before the parameters
    prm = list(edge.GetCurveParams2())[:8]  # start, end, and the curve's parameter at both
    line = bool(curve.IsLine())
    circle = None if line or not curve.IsCircle() else list(curve.CircleParams)
    key = (line, *(circle or ()), *prm)
    if key in seen:
        return seen[key]
    a, b = _mm(prm), _mm(prm[3:6])
    if line:
        out = Edge("line", [a, b])
    elif circle and math.dist(a, b) < 1e-6:
        c, r = _mm(circle), circle[6] * 1000
        u = _sub(a, c)
        v = _cross(circle[3:6], u)
        out = Edge("circle", [[p + x * math.cos(t) + y * math.sin(t) for p, x, y in zip(c, u, v)] for t in (math.pi * k / 36 for k in range(73))], c, r)
    else:
        t = list(curve.GetTessPts(2e-6, 0.0, _doubles(prm[:3]), _doubles(prm[3:6])) or [])
        out = Edge("circle" if circle else "other", [_mm(t[k:k + 3]) for k in range(0, len(t) - 2, 3)] or [a, b])
        if circle:
            out.centre, out.radius = _mm(circle), circle[6] * 1000
    seen[key] = out
    return out


# ------------------------------------------------------------------------------------------ geometry on that data


def _sub(a: Vec, b: Vec) -> Vec:
    return [x - y for x, y in zip(a, b)]


def _on(p: Vec, d: Vec, t: float) -> Vec:
    return [x + t * y for x, y in zip(p, d)]


def _outline(edges: list[Edge]) -> list[Vec]:
    """The points of a loop in order, all the way round."""
    if len(edges) == 1:
        return list(edges[0].points)
    ends = [(tuple(e.points[0]), tuple(e.points[-1])) for e in edges]
    touch = lambda i, j: min(math.dist(p, q) for p in ends[i] for q in ends[j]) < _NEAR
    order = [(i, False) for i in range(len(edges))]
    if not all(touch(i, (i + 1) % len(edges)) for i in range(len(edges))):
        order = shapes.order_chain(ends, tol=_NEAR)
    first = [list(p) for p in edges[order[0][0]].points]
    if min(math.dist(first[-1], q) for q in ends[order[1][0]]) > min(math.dist(first[0], q) for q in ends[order[1][0]]):
        first.reverse()
    out = first
    for i, _ in order[1:]:
        pts = edges[i].points
        out += (pts if math.dist(out[-1], pts[0]) <= math.dist(out[-1], pts[-1]) else pts[::-1])[1:]
    return out


def _area(flat: list[tuple[float, float]]) -> float:
    return sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(flat, flat[1:] + flat[:1])) / 2


Shape = tuple[tuple[tuple[float, float], float] | None, list[tuple[float, float]]]  # a full circle, or None; its points


def _apart(a: Shape, b: Shape) -> float:
    """Clearance between two outlines, or an outline and a line, that do not cross. Exact for lines and circles; arcs are
    followed to 0.002 mm."""
    (ca, pa), (cb, pb) = a, b
    if ca and cb:
        return math.dist(ca[0], cb[0]) - ca[1] - cb[1]
    if ca or cb:
        (c, r), pts = (ca, pb) if ca else (cb, pa)
        return shapes.dist_to_polyline(c, pts) - r
    return min(min(shapes.dist_to_polyline(p, pb) for p in pa), min(shapes.dist_to_polyline(q, pa) for q in pb))


def _narrowest(pts: list[tuple[float, float]]) -> float:
    """Width of an opening at its narrowest place: straight across it from each side to one that faces it, give or take 30
    degrees, and from or between corners that stand out into it."""
    hand = 1 if _area(pts) > 0 else -1
    walls = []  # start, end, length, direction into the opening
    for a, b in zip(pts, pts[1:] + pts[:1]):
        if (n := math.dist(a, b)) > 1e-6:
            walls.append((a, b, n, (hand * (a[1] - b[1]) / n, hand * (b[0] - a[0]) / n)))
    teeth = []  # corners that stand out, with the directions into the opening of the walls that meet there
    for (_, p, _, m), (_, _, _, k) in zip(walls, walls[1:] + walls[:1]):
        if hand * (m[0] * k[1] - m[1] * k[0]) < -1e-9:
            teeth.append((p, m, k))
    ahead = lambda d, m, k: hand * (m[0] * d[1] - m[1] * d[0]) <= 1e-9 and hand * (d[0] * k[1] - d[1] * k[0]) <= 1e-9
    best = math.inf

    def free(p: tuple[float, float], d: tuple[float, float], to: float) -> bool:
        return not any((h := _hit(p, d, a, b)) is not None and 1e-6 < h < to - 1e-6 for a, b, _, _ in walls)

    for a, b, n, m in walls:
        facing = [(q, r) for q, r, _, k in walls if m[0] * k[0] + m[1] * k[1] < -0.866]
        inset = min(1e-3, n / 4)
        for x in (inset / n, 1 - inset / n):
            p = (a[0] + (b[0] - a[0]) * x, a[1] + (b[1] - a[1]) * x)
            for q, r in facing:
                if (h := _hit(p, m, q, r)) is not None and 1e-9 < h < best and free(p, m, h):
                    best = h
        for p, i, j in teeth:
            back = (-m[0], -m[1])
            if ahead(back, i, j) and (h := _hit(p, back, a, b)) is not None and 1e-6 < h < best and free(p, back, h):
                best = h
    for (p, i, j), (q, k, o) in itertools.combinations(teeth, 2):
        if 1e-6 < (n := math.dist(p, q)) < best:
            d = ((q[0] - p[0]) / n, (q[1] - p[1]) / n)
            if ahead(d, i, j) and ahead((-d[0], -d[1]), k, o) and free(p, d, n):
                best = n
    return best


def _centroid(pts: list[tuple[float, float]]) -> tuple[float, float]:
    """Middle of the area of an outline: the same wherever the outline starts and however its arcs are divided."""
    x0, y0 = pts[0]
    a, qx, qy, *_ = shapes._polygon_moments([(x - x0, y - y0) for x, y in pts])
    return (x0 + qy / a, y0 + qx / a) if abs(a) > 1e-9 else (x0, y0)


def _coaxial(a: Face, b: Face) -> bool:
    return abs(_dot(a.way, b.way)) > 1 - 1e-9 and math.hypot(*_cross(_sub(b.point, a.point), a.way)) < _NEAR


def _across(p: Vec, face: Face) -> Vec:
    """From the axis of a cylinder or cone square across to a point."""
    d = _sub(p, face.point)
    return _on(d, face.way, -_dot(d, face.way))


def _side(face: Face) -> tuple[Vec, float] | None:
    """Where a round face lies about its axis: the direction to its middle, and the cosine of the angle from there to its ends.
    None when it goes all the way round."""
    spokes = [_unit(q) for e in face.edges() for p in e.points if math.hypot(*(q := _across(p, face))) > _NEAR]
    mean = [sum(c) / len(spokes) for c in zip(*spokes)] if spokes else [0.0]
    if math.hypot(*mean) < 0.1:
        return None
    mid = _unit(mean)
    return mid, min(_dot(q, mid) for q in spokes)


def _reach(face: Face, along: Vec) -> tuple[float, float]:
    at = [_dot(p, along) for e in face.edges() for p in e.points]
    return (min(at), max(at)) if at else (0.0, 0.0)


@dataclass
class Reading:
    """One thing measured: which rule, what came out, and where. Both sides of a sheet, or both ends of a pocket, can give the
    same one: `at` is a point they share."""

    rule: str
    value: float
    limit: float
    at: Vec
    ref: Face | Edge
    what: str
    severity: str = "fail"
    warn: float | None = None  # within the limit, but on the wrong side of this: a warning
    area: float | None = None  # mm2 concerned


def _cells(p: Vec, slack: float) -> Iterator[tuple]:
    """The cubes of 1 mm that a point, give or take the slack, lies in."""
    return itertools.product(*({math.floor(c - slack), math.floor(c + slack)} for c in p))


def _worst(found: list[Reading], rules: dict[str, Rule]) -> list[Reading]:
    """One reading for each thing measured, the worst where it was measured more than once."""
    out: list[Reading] = []
    at: dict[tuple, list[int]] = {}
    for r in found:
        room = lambda x: x.limit - x.value if rules[x.rule].most else x.value - x.limit
        twin = next((i for i in at.get((r.rule, *(math.floor(c) for c in r.at)), ()) if math.dist(out[i].at, r.at) < 0.02), None)
        if twin is None:
            for cell in _cells(r.at, 0.02):
                at.setdefault((r.rule, *cell), []).append(len(out))
            out.append(r)
        elif r.limit < out[twin].limit if r.rule == "edge_distance_d" else room(r) < room(out[twin]):  # from one centre: the fastener fits the narrow end
            out[twin] = r
    return out


# ------------------------------------------------------------------------------------------ sheet metal


@dataclass(eq=False)
class Bend:
    inner: Face
    outer: Face
    flats: set[int]
    angle: float | None  # how far it turns the sheet, degrees
    whole: int = 0  # the number of the bend it is a piece of: gussets divide bends


def _tangent(faces: list[Face], i: int) -> list[tuple[int, Edge]]:
    """The flat faces that run smoothly into a cylinder, with the straight edge between them."""
    c, out = faces[i], []
    for e in c.edges():
        j = e.beside(i)
        if e.kind == "line" and j is not None and faces[j].kind == "plane":
            p = faces[j]
            if abs(_dot(p.way, c.way)) < 1e-6 and abs(abs(_dot(_sub(c.point, p.point), p.way)) - c.radius) < _NEAR:
                out.append((j, e))
    return out


def _bends(faces: list[Face], t: float) -> list[Bend]:
    """Bends are two cylinders about one axis, the sheet's thickness apart, that run smoothly into flat faces. The end of a slot
    beside a rounded end of the sheet looks like that too: it is as long as the sheet is thick, and what it runs into are cut
    edges, smaller than the flat faces its arcs lie on."""
    round_ = [(i, f, near) for i, f in enumerate(faces) if f.kind == "cylinder" and (near := _tangent(faces, i))]
    out = []
    for i, a, na in round_:
        for j, b, nb in round_:
            if a.hollow and not b.hollow and abs(b.radius - a.radius - t) < 5 * _NEAR and _coaxial(a, b):
                (lo, hi), (lo2, hi2) = _reach(a, a.way), _reach(b, a.way)
                long, flats = min(hi, hi2) - max(lo, lo2), {k for k, _ in na + nb}
                if long < _NEAR or not any(_dot(faces[k].way, faces[n].way) < -1 + 1e-6 for k, _ in na for n, _ in nb):
                    continue
                if abs(long - t) < 5 * _NEAR:
                    sides = {n for k, c in ((i, a), (j, b)) for e in c.edges() if e.kind == "circle" and (n := e.beside(k)) is not None and faces[n].kind == "plane"}
                    if max((_size(faces[k]) for k in sides), default=0.0) > max(_size(faces[k]) for k in flats):
                        continue
                ways: list[Vec] = []  # a slit can part the flat on one side
                for k, _ in nb:
                    ways += [faces[k].way] if all(_dot(faces[k].way, w) < 1 - 1e-6 for w in ways) else []
                angle = math.degrees(math.acos(max(-1.0, min(1.0, _dot(*ways))))) if len(ways) == 2 else None
                out.append(Bend(a, b, flats, angle))
    for b, n in zip(out, _whole_bends(faces, out)):
        b.whole = n
    return out


def _mark_gussets(faces: list[Face]) -> None:
    """Give the faces of gussets that are pressed into a bend a kind of their own: they divide the bend, inside by the rib and outside by
    its groove, and are neither a bend (the round back of one and its groove look like that) nor what is left of a cut-out."""
    rounds: set[int] = set()
    for i, f in enumerate(faces):
        made = SW.cast(f.com.GetFeature(), "IFeature")
        kind = made.GetTypeName2() if made is not None else ""
        if "Pattern" in kind or "Mirror" in kind:  # a copy: what it is a copy of
            made = SW.cast(f.com.GetPatternSeedFeature(), "IFeature")
            kind = made.GetTypeName2() if made is not None else ""
        if kind == "SMGusset":
            f.kind, f.gusset = "gusset", made.Name
        elif "Fillet" in kind or kind == "Chamfer":
            rounds.add(i)
    todo = [i for i, f in enumerate(faces) if f.gusset]
    while todo:  # the rounds and chamfers of its edges are part of it
        i = todo.pop()
        for k in {e.beside(i) for e in faces[i].edges()} & rounds:
            faces[k].kind, faces[k].gusset = "gusset", faces[i].gusset
            rounds.discard(k)
            todo.append(k)


def _whole_bends(faces: list[Face], bends: list[Bend]) -> list[int]:
    """For each bend the number of the first one that it is one bend with. Gussets divide a bend into pieces, which belong together when
    the same gusset touches them: not by its name, for a slot can go right through one, and copies in a pattern share theirs."""
    ribs: dict[int, int] = {}  # faces of gussets that hang together have the same number
    for i, f in enumerate(faces):
        todo = [i] if f.gusset and i not in ribs else []
        while todo:
            j = todo.pop()
            ribs[j] = i
            todo += [k for e in faces[j].edges() if (k := e.beside(j)) is not None and faces[k].gusset and k not in ribs]
    index = {id(f): i for i, f in enumerate(faces)}
    beside = [{ribs[k] for f in (b.inner, b.outer) for e in f.edges() if (k := e.beside(index[id(f)])) in ribs} for b in bends]
    whole = list(range(len(bends)))
    for n, b in enumerate(bends):
        for m in range(n):
            if beside[n] & beside[m] and _coaxial(b.outer, bends[m].outer):
                whole = [whole[m] if w == whole[n] else w for w in whole]
    return whole


def _skins(faces: list[Face], bends: list[Bend], t: float) -> list[int]:
    """The faces of the sheet itself: those that run into bends, or the two sides of a blank without any."""
    if bends:
        return sorted(set().union(*(b.flats for b in bends)))
    flat = sorted((i for i, f in enumerate(faces) if f.kind == "plane"), key=lambda i: -_size(faces[i]))
    big = faces[flat[0]] if flat else None
    back = (j for j in flat[1:] if _dot(big.way, faces[j].way) < -1 + 1e-6 and abs(_dot(_sub(big.point, faces[j].point), big.way) - t) < 5 * _NEAR)
    return [flat[0], j] if (j := next(back, None)) is not None else []


def _size(face: Face) -> float:
    u, v = _in_plane(face.way)
    return max((abs(_area([(_dot(p, u), _dot(p, v)) for p in _outline(loop.edges)])) for loop in face.loops if loop.edges), default=0.0)


class _Sheet:
    """One flat side of the sheet, seen in its own plane."""

    def __init__(self, faces: list[Face], i: int, bends: list[Bend], t: float):
        self.faces, self.i, self.face, self.bends, self.t = faces, i, faces[i], bends, t
        self.u, self.v = _in_plane(self.face.way)
        self.level = _dot(self.face.point, self.face.way)
        of = {id(f): n for n, b in enumerate(bends) for f in (b.inner, b.outer)}
        self.bend_of = {j: of[id(f)] for j, f in enumerate(faces) if id(f) in of}
        self.free: list[Shape] = []  # edges of the outline that are edges of the sheet
        self.rim: tuple[tuple[float, float], float] | None = None  # the outline of a round sheet: centre and radius
        self.lines: list[tuple[int, Edge, Shape]] = []  # lines where bends begin
        self.openings: list[tuple[Loop, Shape, Vec]] = []  # with the middle of each
        self.outline: list[tuple[float, float]] = []
        for loop in self.face.loops:
            if not loop.edges:
                continue
            for e in loop.edges:
                bend = self.bend_of.get(e.beside(i))
                if bend is not None:
                    self.lines.append((bend, e, (None, [self.flat(p) for p in e.points])))
                elif loop.outer and ((k := e.beside(i)) is None or not faces[k].gusset):
                    self.free.append((None, [self.flat(p) for p in e.points]))
            pts = [self.flat(p) for p in _outline(loop.edges)]
            ring = (self.flat(whole[0]), whole[1]) if (whole := loop.ring()) else None
            if loop.outer:
                self.outline, self.rim = pts, ring
            else:
                x, y = ring[0] if ring else _centroid(pts)
                self.openings.append((loop, (ring, pts), [x * a + y * b + self.level * c for a, b, c in zip(self.u, self.v, self.face.way)]))

    def flat(self, p: Vec) -> tuple[float, float]:
        return _dot(p, self.u), _dot(p, self.v)

    def feet(self) -> list[Shape]:
        """Where bends begin under the gussets pressed into them: between the pieces of each bend."""
        out: list[Shape] = []
        for whole in {self.bends[n].whole for n, _, _ in self.lines}:
            lines = [(n, line) for n, _, (_, line) in self.lines if self.bends[n].whole == whole]
            (x, y), (x2, y2) = lines[0][1][0], lines[0][1][-1]
            pieces = sorted((*sorted(((p[0] - x) * (x2 - x) + (p[1] - y) * (y2 - y), p) for p in (line[0], line[-1])), n) for n, line in lines)
            out += [(None, [p, q]) for (_, (_, p), n), ((_, q), _, m) in zip(pieces, pieces[1:]) if m != n]
        return out

    def inside(self, p: Vec) -> Vec:
        """The point half a thickness into the sheet, which the other side gives as well."""
        return _on(p, self.face.way, -self.t / 2)

    def to_edge(self, shape: Shape) -> float:
        """From an opening to the edge of the sheet. The edge of a round sheet lies around the opening, not beside it."""
        ring, pts = shape
        if self.rim:
            c, r = self.rim
            return r - (math.dist(c, ring[0]) + ring[1] if ring else max(math.dist(c, p) for p in pts))
        return min(_apart(shape, x) for x in self.free)

    def within(self, j: int) -> bool:
        """Whether a face lies between the two sides of the sheet. A curved one whose edges are all at one height (a dome) does not."""
        lo, hi = _reach(self.faces[j], self.face.way)
        return lo > self.level - self.t - 5 * _NEAR and hi < self.level + 5 * _NEAR and (self.faces[j].kind == "plane" or hi - lo > _NEAR)

    def side(self, j: int) -> bool:
        """Whether a face is a side of the sheet: the other one, or a further part of this one."""
        f = self.faces[j]
        depth = self.level - _dot(f.point, self.face.way)
        return f.kind == "plane" and abs(_dot(f.way, self.face.way)) > 1 - 1e-6 and min(abs(depth), abs(depth - self.t)) < 5 * _NEAR

    def walls(self, loop: Loop) -> set[int] | None:
        """The faces of an opening that is cut through the sheet, down to the other side: straight walls, countersinks, the steps of
        a counterbore. None when they leave its thickness: the opening is formed out of it then."""
        out: set[int] = set()
        todo = [e.beside(self.i) for e in loop.edges]
        while todo:
            if (j := todo.pop()) in out:
                continue
            if j is None or not self.within(j):
                return None
            out.add(j)
            todo += [k for e in self.faces[j].edges() if (k := e.beside(j)) is not None and not self.side(k)]
        return out

    def cut_edges(self) -> set[int]:
        """The faces of all its cut edges: the walls of its openings, and around the outline what is square to the sheet or lies within
        its thickness (chamfers, roundings)."""
        out: set[int] = set()
        for loop in self.face.loops:
            walls = set() if loop.outer else self.walls(loop) or set()
            out |= walls
            todo = [] if walls else [j for e in loop.edges if (j := e.beside(self.i)) is not None and j not in self.bend_of and not self.faces[j].gusset]
            while todo:
                f = self.faces[j := todo.pop()]
                along = abs(_dot(f.way, self.face.way))
                square = f.kind == "plane" and along < 1e-6 or f.kind == "cylinder" and along > 1 - 1e-6
                inside = self.within(j)
                if j in out or not (square or inside if loop.outer else square and inside):  # a form has square walls as well, but beyond the thickness
                    continue
                out.add(j)
                if inside and loop.outer:
                    todo += [k for e in f.edges() if (k := e.beside(j)) is not None and not self.side(k) and self.within(k)]
        return out

    def hangs(self) -> bool:
        """Whether all its bends lie on one line, as those of a flange do, slit or not. A flat between two bends has no height."""
        if not self.lines:
            return False
        (x, y), (x2, y2) = max(((line[0], line[-1]) for _, _, (_, line) in self.lines), key=lambda ab: math.dist(*ab))
        n = math.hypot(x2 - x, y2 - y)
        return all(abs((q - x) * (y2 - y) - (r - y) * (x2 - x)) / n < 0.01 for _, _, (_, line) in self.lines for q, r in (line[0], line[-1]))


def _hole_readings(s: _Sheet, limits: dict[str, float]) -> Iterator[Reading]:
    t, feet = s.t, s.feet()
    for loop, shape, middle in s.openings:
        ref, at = loop.edges[0], s.inside(middle)
        own = {id(e) for e in loop.edges}
        cut = s.walls(loop) is not None
        name = (f"hole of {2 * shape[0][1]:.4g} mm" if shape[0] else "opening") if cut else "formed opening"
        lines = feet + [line for _, e, line in s.lines if id(e) not in own]
        if lines:
            gap = min(_apart(shape, x) for x in lines)
            yield Reading("hole_to_bend_t", gap, limits["hole_to_bend_t"] * t, at, ref, f"{name}, from its edge to where the bend begins")
        if s.free:
            gap = s.to_edge(shape)
            yield Reading("hole_to_edge_t", gap, limits["hole_to_edge_t"] * t, at, ref, f"{name}, from its edge to the edge of the sheet")
            if cut and shape[0]:
                yield Reading("edge_distance_d", gap + shape[0][1], limits["edge_distance_d"] * 2 * shape[0][1], at, ref,
                              f"{name}, from its centre to the edge of the sheet", "warn")
        if cut:
            width = 2 * shape[0][1] if shape[0] else _narrowest(shape[1])
            yield Reading("hole_diameter_t", width, limits["hole_diameter_t"] * t, at, ref, name if shape[0] else f"{name}, at its narrowest")
    yield from _web_readings(s, limits["web_t"] * t)


def _web_readings(s: _Sheet, limit: float) -> Iterator[Reading]:
    """What is left between openings: of each pair closer than the limit, and of the closest one."""
    size = [(s.flat(m), max(math.dist(s.flat(m), p) for p in shape[1])) for _, shape, m in s.openings]
    best: Reading | None = None
    for j, (cj, rj) in enumerate(size):
        for i, (ci, ri) in enumerate(size[:j]):
            if best and math.dist(ci, cj) - ri - rj >= max(limit, best.value):  # the circles round them are no further apart than they are
                continue
            mid = [(a + b) / 2 for a, b in zip(s.openings[i][2], s.openings[j][2])]
            r = Reading("web_t", _apart(s.openings[i][1], s.openings[j][1]), limit, s.inside(mid), s.openings[j][0].edges[0], "strip between two openings")
            if r.value < limit:
                yield r
            if best is None or r.value < best.value:
                best = r
    if best and best.value >= limit:
        yield best


def _flange_reading(s: _Sheet, limit: float) -> Reading | None:
    """Height of a flat that hangs on one bend line, measured outside: from the outer corner of the bend, or the outside of a hem,
    to the free edge. None when the flat alone is too low and its bend has no angle to find the corner by."""
    bends = [s.bends[n] for n in {n for n, _, _ in s.lines}]
    lines = [line for _, _, (_, line) in s.lines]
    (x, y), (x2, y2) = lines[0][0], lines[0][-1]
    n = math.hypot(x2 - x, y2 - y)
    m = (-(y2 - y) / n, (x2 - x) / n)
    high = [(p[0] - x) * m[0] + (p[1] - y) * m[1] for p in s.outline]
    if abs(min(high)) > max(high):
        m, high = (-m[0], -m[1]), [-h for h in high]
    angles = [b.angle for b in bends if b.angle is not None]
    known = len(angles) == len(bends)
    if not known and max(high) < limit:
        return None
    corner = min(b.outer.radius * math.tan(math.radians(min(b.angle, 90.0)) / 2) for b in bends) if known else 0.0
    local = []
    for a, b in ((line[0], line[-1]) for line in lines):
        for k in range(1, 20):
            p = (a[0] + (b[0] - a[0]) * k / 20, a[1] + (b[1] - a[1]) * k / 20)
            hits = [h for q, r in zip(s.outline, s.outline[1:] + s.outline[:1]) if (h := _hit(p, m, q, r)) is not None and h > _NEAR]
            local += [min(hits)] if hits else []
    middles = [e.middle() for _, e, _ in s.lines]
    at = s.inside([sum(c) / len(middles) for c in zip(*middles)])
    tall, low = max(high) + corner, min(local, default=max(high)) + corner
    what = f"flange, {tall:.4g} mm high outside"
    if not known or max(angles) > 150:
        what = f"flat beside a {'hem' if known else 'rolled edge'}, {tall:.4g} mm long {'outside' if known else 'without it'}"
    if tall >= limit > low:
        return Reading("flange_t", low, limit, at, s.face, what + ", at its lowest place along the bend", "warn")
    return Reading("flange_t", tall, limit, at, s.face, what)


def _hit(p: tuple[float, float], d: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float | None:
    """How far from p along d the segment a-b is met."""
    e = (b[0] - a[0], b[1] - a[1])
    den = d[0] * e[1] - d[1] * e[0]
    if abs(den) < 1e-12:
        return None
    w = (a[0] - p[0], a[1] - p[1])
    k = (w[0] * d[1] - w[1] * d[0]) / den
    return (w[0] * e[1] - w[1] * e[0]) / den if -1e-9 <= k <= 1 + 1e-9 else None


def _bend_openings(faces: list[Face], bends: list[Bend], limit: float) -> Iterator[Reading]:
    """Holes in a bend, and cut-outs that run into or across one."""
    index = {id(f): i for i, f in enumerate(faces)}
    for n, b in enumerate(bends):
        i = index[id(b.outer)]
        flat_at = {id(e): faces[j].way for j, e in _tangent(faces, i)}  # which of its two straight sides an edge is on
        two = any(_dot(x, y) < 1 - 1e-6 for x in flat_at.values() for y in flat_at.values())
        for loop in b.outer.loops:
            if not loop.edges:
                continue
            marks = [flat_at.get(id(e)) for e in loop.edges]
            if not any(m is not None for m in marks):  # nowhere on the straight sides: closed in the bend itself
                pts = [p for e in loop.edges for p in e.points]
                yield Reading("hole_to_bend_t", 0.0, limit, [sum(c) / len(pts) for c in zip(*pts)], loop.edges[0], "hole in the bend itself")
                continue
            start = next(k for k, m in enumerate(marks) if m is not None)
            run: list[Edge] = []
            last = marks[start]
            for k in range(start + 1, start + len(marks) + 1):
                e, m = loop.edges[k % len(marks)], marks[k % len(marks)]
                if m is None:
                    run.append(e)
                    continue
                if run and two and _dot(m, last) > 1 - 1e-6:
                    yield Reading("hole_to_bend_t", 0.0, limit, run[len(run) // 2].middle(), run[len(run) // 2], "cut-out that runs into the bend", "warn")
                run, last = [], m
        # the sheet goes on at both sides of a gap
        line = {m: _reach(o.outer, b.outer.way) for m, o in enumerate(bends) if m == n or len(b.flats & o.flats) >= 4 and _coaxial(b.outer, o.outer)}
        for m in line:
            (_, hi), (lo, _) = sorted((line[n], line[m]))
            if m > n and bends[m].whole != b.whole and not any(hi - _NEAR < sum(line[k]) / 2 < lo + _NEAR for k in line if k not in (n, m)):  # with no piece between them
                yield Reading("hole_to_bend_t", 0.0, limit, _on(b.outer.point, b.outer.way, (hi + lo) / 2 - _dot(b.outer.point, b.outer.way)), b.outer,
                              "cut-out that runs right across the bend", "warn")


# what design_guide('sheet_metal') gives as the smallest inside radius, in thicknesses: tight, and comfortable
_ALLOYS = [(r"\b5052-H32\b", 0.5, 1.0), (r"\b6061-T6\b", 1.5, 3.0), (r"\b2024-T3\b", 2.5, 4.0), (r"\b7075-T6\b", 5.0, 9.0),
           (r"\bAISI (?:Type )?3\d\d[A-Z]?\b", 0.5, 1.0), (r"\bTi-6Al-4V\b.*anneal", 3.0, 5.0)]


def _alloy(material: str | None) -> tuple[float, float] | None:
    return next(((low, good) for pattern, low, good in _ALLOYS if re.search(pattern, material or "", re.I)), None)


def _sheet_readings(faces: list[Face], t: float, limits: dict[str, float | None], radius_warn: float | None) -> tuple[list[Reading], dict[str, Any]]:
    """Everything measured on one sheet metal body, and what was found there."""
    bends = _bends(faces, t)
    skins = _skins(faces, bends, t)
    found = list(_bend_openings(faces, bends, limits["hole_to_bend_t"] * t))
    round_ = {id(f) for b in bends for f in (b.inner, b.outer)}
    gussets = sorted({f.gusset for f in faces if f.gusset})
    known = {i for i, f in enumerate(faces) if id(f) in round_ or f.gusset} | set(skins)
    known |= {k for i, f in enumerate(faces) if id(f) in round_ for e in f.edges() if (k := e.beside(i)) is not None}  # cut edges of the bends
    low: list[Face] = []  # flats whose height is not known
    formed: list[int] = []
    for i in skins:
        s = _Sheet(faces, i, bends, t)
        found += _hole_readings(s, limits)
        if s.hangs():
            flange = _flange_reading(s, limits["flange_t"] * t)
            found += [flange] if flange else []
            low += [] if flange else [s.face]
        known |= s.cut_edges()
        formed += [j for loop, _, _ in s.openings for e in loop.edges if (j := e.beside(i)) is not None]
    forms: set[int] = set()
    while formed:
        if (j := formed.pop()) not in known | forms:
            forms.add(j)
            formed += [k for e in faces[j].edges() if (k := e.beside(j)) is not None]
    ones = [b for n, b in enumerate(bends) if n == b.whole]
    if limits["bend_radius_t"] is not None:
        for b in ones:
            found.append(Reading("bend_radius_t", b.inner.radius, limits["bend_radius_t"] * t, next(b.inner.edges()).middle(), b.inner, "inside radius of a bend",
                                 warn=radius_warn * t if radius_warn else None))
    return found, {"bends": ones, "radii": sorted({round(b.inner.radius, 3) for b in bends}), "flats": len(skins) // 2, "low": low,
                   "forms": len(forms), "gussets": gussets, "rest": [f for i, f in enumerate(faces) if i not in known | forms]}


# ------------------------------------------------------------------------------------------ machined


Missed = list[tuple["Face | Edge", str]]  # what a rule is for but could not be applied to: the place, and the rule


def _round_wall(faces: list[Face], i: int, e: Edge, way: Vec) -> tuple[Face, float, float] | None:
    """The round wall under an arc of a pocket's rim, upright or with draft, past a chamfer or rounding of the rim: (its face, its
    smallest radius, its lowest place)."""
    wall: tuple[Face, float, float] | None = None
    seen = {i}
    while (j := e.beside(i)) is not None and j not in seen:
        seen.add(j)
        c = faces[j]
        arcs = [x for x in c.edges() if x.centre and math.hypot(*_cross(_sub(x.centre, e.centre), way)) < _NEAR]
        low = min(arcs, key=lambda x: _dot(x.centre, way))
        drop = _dot(e.centre, way) - _dot(low.centre, way)
        if c.hollow and (c.kind == "cylinder" and abs(_dot(c.way, way)) > 1 - 1e-6 or c.kind == "cone" and drop > 1.01 * abs(e.radius - low.radius)):
            r, lo = min(c.radius or e.radius, e.radius, low.radius), _reach(c, way)[0]
            wall = (c, min(r, wall[1]), min(lo, wall[2])) if wall else (c, r, lo)
        if drop < _NEAR:
            break
        i, e = j, low
    return wall


def _corner_readings(faces: list[Face], depth_r: float, missed: Missed | None = None) -> Iterator[Reading]:
    """Inside corners of pockets and windows that are closed all round in a flat face: the cutter has to come in through the
    opening, so it cannot make a corner tighter than itself. Corners that cannot be read go to `missed`."""
    missed = [] if missed is None else missed
    lines: dict[tuple, list[tuple[Edge, Vec, Vec]]] = {}  # by the place of an end
    for e in {id(e): e for f in faces for e in f.edges()}.values():
        if e.kind == "line":
            for a, b in ((e.points[0], e.points[-1]), (e.points[-1], e.points[0])):
                for cell in _cells(a, _NEAR):
                    lines.setdefault(cell, []).append((e, a, b))
    for i, f in enumerate(faces):
        if f.kind != "plane":
            continue
        u, v = _in_plane(f.way)
        level = _dot(f.point, f.way)
        deep = lambda j, f=f, level=level: j is not None and _reach(faces[j], f.way)[0] < level - _NEAR
        for loop in f.loops:
            if loop.outer or loop.ring() or not any(deep(e.beside(i)) for e in loop.edges):  # a round hole, or a boss
                continue
            pts = _outline(loop.edges)[:-1]
            around = [(_dot(p, u), _dot(p, v)) for p in pts]
            hand = 1 if _area(around) > 0 else -1
            for e in loop.edges:  # corners with a radius
                if e.kind == "line" or not deep(e.beside(i)):
                    continue
                c = faces[e.beside(i)]
                if c.kind == "cylinder" and c.hollow and 0.8 < abs(_dot(c.way, f.way)) <= 1 - 1e-6:  # rounded along a corner between leaning walls
                    lo = _reach(c, f.way)[0]
                    yield Reading("corner_depth_r", c.radius, (level - lo) / depth_r, _on(c.point, c.way, sum(_reach(c, c.way)) / 2 - _dot(c.point, c.way)), c,
                                  f"radius of an inside corner {level - lo:.4g} mm deep")
                    continue
                if e.centre:
                    k = pts.index(e.middle()) if e.middle() in pts else 0
                    p, a, b, c = around[k], around[k - 1], around[(k + 1) % len(pts)], (_dot(e.centre, u), _dot(e.centre, v))
                    if hand * ((b[0] - a[0]) * (c[1] - p[1]) - (b[1] - a[1]) * (c[0] - p[0])) < 0:
                        continue  # a corner of the material that stands out
                    if wall := _round_wall(faces, i, e, f.way):
                        c, r, lo = wall
                        at = _on(c.point, f.way, sum(_reach(c, f.way)) / 2 - _dot(c.point, f.way))
                        yield Reading("corner_depth_r", r, (level - lo) / depth_r, at, c, f"radius of an inside corner {level - lo:.4g} mm deep")
                        continue
                missed.append((e, "corner_depth_r"))
            ends = {tuple(p) for e in loop.edges for p in (e.points[0], e.points[-1])}
            for k, p in enumerate(around):
                a, b = around[k - 1], around[(k + 1) % len(around)]
                d, e2 = (p[0] - a[0], p[1] - a[1]), (b[0] - p[0], b[1] - p[1])
                turn = math.atan2(hand * (d[0] * e2[1] - d[1] * e2[0]), d[0] * e2[0] + d[1] * e2[1])
                if turn < math.radians(10) or tuple(pts[k]) not in ends:  # smooth, or a corner of the material that stands out
                    continue
                down: list[Edge] = []  # the edges from there to the bottom: past a chamfer there are two
                low = pts[k]
                while len(down) < 4:
                    there = [(e, end) for e, top, end in lines.get(tuple(math.floor(c) for c in low), []) if math.dist(top, low) < _NEAR]
                    steep = [(e, end) for e, end in there if _dot(_sub(low, end), f.way) > max(_NEAR, 0.5 * math.dist(low, end))]
                    if not steep:
                        break
                    e, low = min(steep, key=lambda x: _dot(x[1], f.way))
                    down.append(e)
                if down:
                    depth = level - _dot(low, f.way)
                    e = max(down, key=lambda e: math.dist(e.points[0], e.points[-1]))
                    yield Reading("corner_depth_r", 0.0, depth / depth_r, e.middle(), e, f"sharp inside corner {depth:.4g} mm deep")
                else:
                    missed.append((next(e for e in loop.edges if tuple(pts[k]) in (tuple(e.points[0]), tuple(e.points[-1]))), "corner_depth_r"))


def _shut_in(faces: list[Face], read: list[Face | Edge], depth_r: float) -> Missed:
    """Inside corners that were not read although walls stand before them on every side, so that a cutter can only come in along
    them or not at all: pockets in a curved face, slots that are open at an end, undercuts. The corner of a step or the fillet
    round a floor is none of them: a cutter gets there straight off the floor. Walls are looked for among flat and round faces."""
    flats, rounds = [], []
    for i, f in enumerate(faces):
        if f.kind == "cylinder" and f.hollow:
            rounds.append((f, *_reach(f, f.way), _side(f)))
        if f.kind == "plane":
            u, v = _in_plane(f.way)
            flats.append((i, f, u, v, [[(_dot(p, u), _dot(p, v)) for p in e.points] for e in f.edges()]))
    flat_of = {x[0]: x for x in flats}

    def on(flat: tuple, p: Vec) -> bool:
        """Whether a point in the plane of a flat face lies on the face: a line from it crosses the outlines an odd number of times."""
        _, _, u, v, edges = flat
        x, y, inside = _dot(p, u), _dot(p, v), False
        for pts in edges:
            for (ax, ay), (bx, by) in zip(pts, pts[1:]):
                if (ay > y) != (by > y) and x < ax + (y - ay) * (bx - ax) / (by - ay):
                    inside = not inside
        return inside

    def bent(wall: tuple, p: Vec, d: Vec) -> bool:
        """Whether a line from p meets the inside of a round wall."""
        f, lo, hi, side = wall
        w, e = _across(p, f), _sub(d, [c * _dot(d, f.way) for c in f.way])
        a, b, c = _dot(e, e), _dot(w, e), _dot(w, w) - f.radius**2
        if a < 1e-9 or b * b < a * c or (h := (math.sqrt(b * b - a * c) - b) / a) < _NEAR:  # the far side: that is the one with its inside to p
            return False
        q = _on(p, d, h)
        return lo - _NEAR < _dot(q, f.way) < hi + _NEAR and (side is None or _dot(_unit(_across(q, f)), side[0]) > side[1] - 1e-6)

    def shut(p: Vec, ways: list[Vec]) -> bool:
        flat = lambda x, d: (k := _dot(d, x[1].way)) < -1e-6 and (h := _dot(_sub(x[1].point, p), x[1].way) / k) > _NEAR and on(x, _on(p, d, h))
        return all(any(flat(x, d) for x in flats) or any(bent(x, p, d) for x in rounds) for d in ways)

    done = {id(x) for x in read}
    axes = [x for x in read if isinstance(x, Face)]
    out: Missed = []
    for i, f in enumerate(faces):
        if f.kind not in ("cylinder", "cone") or not f.hollow or id(f) in done or any(_coaxial(x, f) for x in axes):
            continue  # what is coaxial belongs to a hole or corner that was read: its other half, a countersink, the point of the drill
        (lo, hi), side = _reach(f, f.way), _side(f)
        if side is None:
            continue  # a hole
        if hi - lo <= depth_r * (f.radius or min((e.radius for e in f.edges() if e.centre), default=0.0)):
            continue  # within the limit even if the cutter has to come in along it
        p = _on(f.point, f.way, (lo + hi) / 2 - _dot(f.point, f.way))
        ways = [faces[j].way for e in f.edges() if e.kind == "line" and (j := e.beside(i)) in flat_of]
        if shut(p, [*ways, [-c for c in side[0]]]):
            out.append((f, "corner_depth_r"))
    for e in {id(e): e for f in faces for e in f.edges()}.values():
        two = [flat_of[j] for j in dict.fromkeys(e.sides) if j in flat_of]
        if e.kind != "line" or len(two) != 2 or id(e) in done:
            continue
        a, b = (x[1].way for x in two)
        across = _unit(_cross(a, _sub(e.points[-1], e.points[0])))
        if not on(two[0], _on(e.middle(), across, 0.01)):
            across = [-c for c in across]
        if _dot(across, b) > 0.01 and shut(_on(_on(e.middle(), a, 0.01), b, 0.01), [a, b]):  # the one face rises before the other
            out.append((e, "corner_depth_r"))
    return out


def _drill_readings(faces: list[Face], areas: Callable[[Face], float], limit: float, missed: Missed | None = None) -> Iterator[Reading]:
    """Round holes: how deep they are for their diameter, counterbore and pilot hole each for itself. A deep one that is open along
    its side for a quarter or more, or tapered, goes to `missed`."""
    groups: list[list[Face]] = []
    for f in faces:
        if f.kind == "cylinder" and f.hollow:
            group = next((x for x in groups if abs(x[0].radius - f.radius) < _NEAR and _coaxial(x[0], f)), None)
            if group is None:
                groups.append(group := [])
            group.append(f)
    for group in groups:
        r, way = group[0].radius, group[0].way
        spans = sorted((*_reach(f, way), n) for n, f in enumerate(group))
        runs: list[tuple[float, float, list[int]]] = []
        for lo, hi, n in spans:  # the halves of one hole belong together, two lugs in line do not
            if runs and lo < runs[-1][1] + _NEAR:
                runs[-1] = (runs[-1][0], max(hi, runs[-1][1]), [*runs[-1][2], n])
            else:
                runs.append((lo, hi, [n]))
        for lo, hi, members in runs:
            depth, f = hi - lo, group[members[0]]
            share = sum(areas(group[n]) for n in members) / (2 * math.pi * r * depth) if depth > _NEAR else 0.0
            if 0.55 < share <= 0.75 and depth / (2 * r) > limit and missed is not None:
                missed.append((f, "hole_depth_d"))
            if share > 0.75:  # less is a slot end or a fillet
                yield Reading("hole_depth_d", depth / (2 * r), limit, _on(f.point, way, (lo + hi) / 2 - _dot(f.point, way)), f,
                              f"hole of {2 * r:.4g} mm, {depth:.4g} mm deep")
    for f in faces if missed is not None else []:
        if f.kind == "cone" and f.hollow and ((side := _side(f)) is None or side[1] < 0.01):  # at least half way round; not a countersink or the point of a drill
            (lo, hi), wide = _reach(f, f.way), max((e.radius for e in f.edges() if e.centre), default=math.inf)
            if hi - lo > limit * 2 * wide:
                missed.append((f, "hole_depth_d"))


# ------------------------------------------------------------------------------------------ printed


def _steep(normal: Vec, up: Vec) -> float:
    """Angle of a surface that faces down from the horizontal, degrees: 0 for a ceiling, 90 for a wall; 180 when it faces up."""
    return math.degrees(math.acos(max(-1.0, min(1.0, -_dot(normal, up)))))


def _overhang(triangles: list[tuple[list[Vec], Vec]], up: Vec, limit: float) -> tuple[float, float, Vec] | None:
    """(smallest angle, share of the area, middle of the largest triangle) of the part of a curved face that overhangs."""
    whole, low, share, big = 0.0, 180.0, 0.0, (0.0, [0.0, 0.0, 0.0])
    for corners, normal in triangles:
        area = math.hypot(*_cross(_sub(corners[1], corners[0]), _sub(corners[2], corners[0]))) / 2
        whole += area
        a = _steep(normal, up)
        if a < limit - 0.01:
            share += area
            low = min(low, a)
            if area > big[0]:
                big = (area, [sum(c) / 3 for c in zip(*corners)])
    return (low, share / whole, big[1]) if share else None


def _triangles(face: Any) -> list[tuple[list[Vec], Vec]]:
    t, n = list(face.GetTessTriangles(True) or []), list(face.GetTessNorms() or [])
    out = []
    for k in range(0, min(len(t), len(n)) - 8, 9):
        normal = [sum(n[k + c + 3 * i] for i in range(3)) for c in range(3)]
        out.append(([_mm(t[k + 3 * i:k + 3 * i + 3]) for i in range(3)], _unit(normal)))
    return out


def _print_readings(body: Any, up: Vec, limit: float) -> tuple[list[Reading], float, int]:
    """Faces that overhang, the area the part stands on, and how many curved faces SolidWorks gave no triangles for."""
    floor = _span(body, up)[0] * 1000
    found, stands, unseen = [], 0.0, 0
    for f in SW.cast_all(body.GetFaces(), "IFace2"):
        surf = SW.cast(f.GetSurface(), "ISurface")
        area = f.GetArea() * 1e6
        if surf.IsPlane():
            a = _steep(_unit(list(f.Normal)), up)
            if a < 0.01 and abs(_dot(_mm(list(surf.PlaneParams)[3:6]), up) - floor) < _NEAR:
                stands += area
                continue
            if a < limit - 0.01:
                where = _mm([c / 1000 for c in g.face_info(f, 0)["point"]])
                found.append(Reading("overhang_deg", a, limit, where, Face("plane", [], point=where), "flat face that overhangs", area=area))
        elif not (triangles := _triangles(f)):
            unseen += 1
        elif hit := _overhang(triangles, up, limit):
            where = _mm(f.GetClosestPointOn(*[c / 1000 for c in hit[2]]))
            found.append(Reading("overhang_deg", hit[0], limit, where, Face("other", [], point=where), "curved face that overhangs in part or whole", area=area * hit[1]))
    return found, stands, unseen


# ------------------------------------------------------------------------------------------ walls and reach, by rays

_MOST_RAYS = 20000  # in one check: SolidWorks takes about half a millisecond for each
_FACING = math.cos(math.radians(30))  # how squarely the far side of a wall has to look back; less is an edge or a corner
_AHEAD = math.cos(math.radians(60))  # the same, seen from the bottom of a groove; less is where the groove runs out over an outer edge
_SAME = 1 - 1e-6  # cosine: one direction
_BESIDE = 2e-6  # m: how far beside the axis of a hole; what a ray measures there to the point of another one is no more than that too long
_TOUCH = 0.02  # mm: a ray starts _LIFT into the material and needs some more to tell anything


class _Skin:
    """The faces of a body, for telling on which of them a ray came out. In metres, as the spots are."""

    def __init__(self, faces: list[Any]):
        self.rows = []
        for f in faces:
            surf = SW.cast(f.GetSurface(), "ISurface")
            plane = (list(f.Normal)[:3], list(surf.PlaneParams)[3:6]) if surf.IsPlane() else None
            box = _box(f)
            self.rows.append((f, surf, [c - 1e-6 for c in box[:3]] + [c + 1e-6 for c in box[3:6]], plane, list(surf.CylinderParams) if surf.IsCylinder() else None))

    def at(self, p: Vec, way: Vec) -> tuple[int, Vec] | None:
        """The face through which a ray along `way` leaves the material at p, and the outward normal there."""
        x, y, z = p
        for i, (f, surf, b, plane, axis) in enumerate(self.rows):
            if x < b[0] or y < b[1] or z < b[2] or x > b[3] or y > b[4] or z > b[5]:
                continue
            if plane:
                n, q = plane[0], _on(p, plane[0], _dot(_sub(plane[1], p), plane[0]))
            else:
                q, n = _onto_cylinder(p, axis) if axis else (list(f.GetClosestPointOn(*p))[:3], None)
            if math.dist(p, q) > 2e-6:
                continue
            if not plane:
                n = [(-c if f.FaceInSurfaceSense() else c) for c in n or list(surf.EvaluateAtPoint(*q) or [0.0] * 3)[:3]]  # none at the tip of a cone
            if _dot(n, way) > 0:  # not a face in the same plane that looks the other way
                return i, n
        return None

    def normal(self, i: int, p: Vec) -> Vec:
        """The outward normal of a face at a point on it."""
        f, surf, _, plane, _ = self.rows[i]
        return plane[0] if plane else [(-c if f.FaceInSurfaceSense() else c) for c in list(surf.EvaluateAtPoint(*p) or [0.0] * 3)[:3]]

    def into(self, i: int, p: Vec, along: Vec) -> Vec | None:
        """The direction from a point of an edge into a face beside it, square to the edge; None when that cannot be told."""
        d = _unit(_cross(self.normal(i, p), along))
        lies = [math.dist(q := _on(p, d, s), list(self.rows[i][0].GetClosestPointOn(*q))[:3]) < 2e-6 for s in (1e-5, -1e-5)]
        return None if lies[0] == lies[1] else d if lies[0] else [-c for c in d]


@dataclass
class Root:
    """A place where the outside reaches furthest into the material, which the spots beside it miss: the point of a drilled hole, or
    one along an inside edge (the bottom of a groove, the corner of a pocket)."""

    of: int  # which point or edge
    at: Vec  # metres
    way: Vec  # on into the material
    flanks: dict[int, Vec]  # the faces that meet there and their normals; none is told for the cone of a drill
    ref: Face | Edge
    what: str


@dataclass
class Wall:
    """The material straight behind one spot, up to a face that looks away from it."""

    thick: float  # mm
    spot: Spot
    far: int  # the face on the other side
    out: Vec  # where the ray came out, metres
    root: Root | None = None  # it was measured from there
    across: tuple[Edge, Edge] | None = None  # or between these two inside edges


def _first(doc: Any, body: Any, base: list[Vec], ways: list[Vec]) -> dict[int, tuple[float, Vec]]:
    """Where rays into the material come out of it first: how far on (m), and the point."""
    first: dict[int, tuple[float, Vec]] = {}
    for n, p in _hits(doc, [body], [_on(b, w, _LIFT) for b, w in zip(base, ways)], ways):
        t = _dot(_sub(p, base[n]), ways[n])
        if t > _LIFT and (n not in first or t < first[n][0]):
            first[n] = t, p
    return dict(sorted(first.items()))


def _exits(doc: Any, body: Any, skin: _Skin, base: list[Vec], ways: list[Vec]) -> dict[int, tuple[float, Vec, int, Vec]]:
    """The same with the face where the ray comes out and its normal there, for those where these can be told."""
    return {n: (t, p, *there) for n, (t, p) in _first(doc, body, base, ways).items() if (there := skin.at(p, ways[n]))}


def _behind(doc: Any, body: Any, skin: _Skin, spots: list[Spot]) -> list[Wall]:
    ways = [[-c for c in s.normal] for s in spots]
    return [Wall(t * 1000, spots[n], far, p) for n, (t, p, far, normal) in _exits(doc, body, skin, [s.at for s in spots], ways).items() if _dot(normal, ways[n]) > _FACING]


def _tips(skin: _Skin) -> list[Root]:
    """The points of drilled holes. A countersink, or a point that has come through, ends in a circle and has none."""
    out: list[Root] = []
    for i, (f, surf, box, plane, axis) in enumerate(skin.rows):
        if plane or axis or not surf.IsCone() or not f.FaceInSurfaceSense():
            continue
        p = list(surf.ConeParams)  # a point of the axis, its direction, the radius there and half the angle
        ends = (_on(p[:3], p[3:6], s * p[6] / math.tan(p[7])) for s in (1, -1))
        tip = next((q for q in ends if math.dist(q, list(f.GetClosestPointOn(*q))[:3]) < 1e-6), None)
        if tip is None or any(math.dist(tip, r.at) < 1e-6 for r in out):  # an import has its cones in halves
            continue
        wall = list(f.GetClosestPointOn(*((a + b) / 2 for a, b in zip(box, box[3:]))))[:3]
        way = p[3:6] if _dot(_sub(tip, wall), p[3:6]) > 0 else [-c for c in p[3:6]]
        out.append(Root(len(out), tip, way, {i: [0.0, 0.0, 0.0]}, Face("other", [], point=_mm(tip)), "wall under the point of a hole"))
    return out


def _along_edge(e: Edge, apart: float) -> list[tuple[Vec, Vec]]:
    """Points of an edge (mm) not much more than so far apart, with its direction there; also close to both ends, as a groove can run out."""
    long = sum(math.dist(a, b) for a, b in itertools.pairwise(e.points))
    n = min(24, max(1, math.ceil(long / apart)))
    if long < _NEAR:
        return []
    if e.kind == "line":
        a, way = e.points[0], _unit(_sub(e.points[-1], e.points[0]))
        inset = min(0.05, long / 4)
        return [(_on(a, way, inset + (long - 2 * inset) * k / n), way) for k in range(n + 1)]
    inner = range(1, len(e.points) - 1)  # between them a curved edge is not where its chords are
    return [(e.points[k], _unit(_sub(e.points[k + 1], e.points[k - 1]))) for k in _some(list(inner), n + 1)]


def _some(items: list, most: int) -> list:
    """At most so many of them, spread evenly from the first to the last; the middle one when it is one."""
    if len(items) <= most:
        return items
    return [items[len(items) // 2]] if most == 1 else [items[round(k * (len(items) - 1) / (most - 1))] for k in range(most)]


def _met(skin: _Skin, e: Edge, sides: tuple[int, int], normals: tuple[Vec, Vec], way: Vec) -> float:
    """How near (mm) a face can be behind a straight inside edge that the two flat faces beside it do not measure themselves, as they
    do one that lies square behind them; infinite when there is none. So there are no rays from the inside edges of a part whose
    faces are all square to each other: what is left there are other inside edges, which _webs looks at."""
    a, along = e.points[0], _unit(_sub(e.points[-1], e.points[0]))
    long, beside, least = math.dist(e.points[0], e.points[-1]), _cross(along, way), math.inf
    for k, (_, _, box, plane, _) in enumerate(skin.rows):
        if k in sides or plane and (_dot(plane[0], way) <= _AHEAD or any(-_dot(n, plane[0]) > _SAME for n in normals)):
            continue
        middle = _sub([(lo + hi) * 500 for lo, hi in zip(box, box[3:])], a)
        half = [(hi - lo) * 500 for lo, hi in zip(box, box[3:])]
        at = lambda d, middle=middle, half=half: (_dot(middle, d), sum(h * abs(c) for h, c in zip(half, d)))
        (t, dt), (s, ds), (w, dw) = at(along), at(beside), at(way)
        if t + dt > 0 and t - dt < long and abs(s) < ds + _NEAR and w + dw > 0:
            least = min(least, max(0.0, w - dw))
    return least


def _inside_edges(skin: _Skin, faces: list[Face], apart: float, within: float) -> list[tuple[tuple[int, int], list[tuple[Vec, Vec]], float]]:
    """The edges where two flat or conical faces meet in an inside corner with something nearer than `within` (mm) behind it that
    neither of them measures: the faces, points along the edge with its direction, and how near that can be. The nearest first."""
    found = []
    for i, f in enumerate(faces):
        for e in f.edges():
            if e.sides[0] != i or (j := e.beside(i)) is None or {f.kind, faces[j].kind} - {"plane", "cone"} or not (places := _along_edge(e, apart)):
                continue
            p, along = places[len(places) // 2]
            p = [c / 1000 for c in p]
            n, m = skin.normal(i, p), skin.normal(j, p)
            if not -_SAME < _dot(n, m) < 0.985:  # a cut without width, or nearly one face
                continue
            way = _unit([-a - b for a, b in zip(n, m)])
            least = _met(skin, e, (i, j), (n, m), way) if e.kind == "line" and f.kind == faces[j].kind == "plane" else 0.0
            if least >= within:
                continue
            if (d := skin.into(i, p, along)) is not None and _dot(d, m) > 0:  # along one face away from the other: an inside corner
                found.append(((i, j), places, least))
    return sorted(found, key=lambda x: (x[2], -len(x[1])))


def _roots(skin: _Skin, faces: list[Face], apart: float, most: int, limit: float = math.inf, within: float = math.inf) -> tuple[list[Root], int]:
    """At most so many roots of a body where the material can be thinner than `within` (mm), and behind how many points of holes and
    inside edges it can be thinner than `limit` that have none then."""
    tips, edges = _tips(skin), _inside_edges(skin, faces, apart, within)
    out = tips[:most]
    kept = edges[:most - len(out)]
    for n, ((i, j), places, _) in enumerate(kept, len(out)):
        for p, _ in _some(places, (most - len(tips)) // len(kept)):
            at = [c / 1000 for c in p]
            flanks = {k: skin.normal(k, at) for k in (i, j)}
            out.append(Root(n, at, _unit([-sum(c) for c in zip(*flanks.values())]), flanks, Edge("line", [p, p]), "wall behind an inside edge"))
    return out, len(tips) - min(most, len(tips)) + sum(least < limit for *_, least in edges[len(kept):])


def _behind_roots(doc: Any, body: Any, skin: _Skin, roots: list[Root]) -> tuple[list[Wall], list[Root], int]:
    """The material behind each root, one root of every point or edge where no ray came out at all, and the rays that took."""
    found = _exits(doc, body, skin, [r.at for r in roots], [r.way for r in roots])
    # From the point of a hole the ray can come out right at the point of another one, where a cone has no normal: once more beside it.
    again = [n for n, r in enumerate(roots) if n not in found and isinstance(r.ref, Face)]
    beside = [_on(roots[n].at, _in_plane(roots[n].way)[0], _BESIDE) for n in again]
    found |= {again[k]: there for k, there in _exits(doc, body, skin, beside, [roots[n].way for n in again]).items()} if again else {}
    aslant = [n for n, (_, _, _, normal) in found.items() if _dot(normal, roots[n].way) < _SAME]
    for k, there in _exits(doc, body, skin, [roots[n].at for n in aslant], [found[n][3] for n in aslant]).items():
        if there[0] < found[aslant[k]][0]:  # a far side that leans is nearer square across to it
            found[aslant[k]] = there
    walls = []
    for n, (t, p, far, normal) in found.items():
        r = roots[n]
        back = {i: -_dot(m, normal) for i, m in r.flanks.items()}
        if isinstance(r.ref, Edge) and (_dot(normal, r.way) <= _AHEAD or max(back.values()) > _SAME):  # no wall, or as thick all along that flank
            continue
        # one wall is one finding: with the readings of the flank that faces it, or of the cone; what none faces is a wall of its own
        side = max(back, key=back.__getitem__)
        own = isinstance(r.ref, Edge) and back[side] <= _FACING
        walls.append(Wall(t * 1000, Spot(-1 - r.of if own else side, r.at, [-c for c in r.way], 0.0), far, p, r))
    out = {roots[n].of for n in found}
    lost = {r.of: r for r in roots if r.of not in out}
    return walls, list(lost.values()), len(roots) + len(again) + len(aslant)


def _next_to(e: Edge, p: Vec) -> Vec:
    """The point of an edge nearest to p; on a circle itself, not on the chords it is followed by."""
    if e.centre and len(e.points) > 3:
        x = _unit(_sub(e.points[0], e.centre))
        axis = _unit(_cross(x, _sub(e.points[len(e.points) // 3], e.centre)))
        y, d = _cross(axis, x), _sub(p, e.centre)
        at = lambda q: math.atan2(_dot(q, y), _dot(q, x)) % math.tau
        if math.dist(e.points[0], e.points[-1]) < 1e-6 or at(d) <= at(_sub(e.points[-1], e.centre)):
            out = _on(d, axis, -_dot(d, axis))
            return _on(e.centre, _unit(out) if math.hypot(*out) > 1e-9 else x, e.radius)
        return min(e.points[0], e.points[-1], key=lambda q: math.dist(q, p))  # beyond the ends of an arc
    return min((_on(a, d, min(1.0, max(0.0, _dot(_sub(p, a), d) / _dot(d, d)))) for a, b in itertools.pairwise(e.points) if _dot(d := _sub(b, a), d) > 0), key=lambda q: math.dist(q, p), default=e.points[0])


def _nearest_places(a: Edge, b: Edge) -> list[tuple[Vec, Vec]]:
    """Where two edges come nearest to each other, a point of each: one place, or five along a stretch where they stay as near."""
    if a.kind == b.kind == "line":
        (o, u), (c, v) = ((e.points[0], _sub(e.points[-1], e.points[0])) for e in (a, b))
        found = [(p, _next_to(b, p)) for p in (a.points[0], a.points[-1])] + [(_next_to(a, q), q) for q in (b.points[0], b.points[-1])]
        uu, uv, vv, w = _dot(u, u), _dot(u, v), _dot(v, v), _sub(o, c)
        if (det := uu * vv - uv * uv) > 1e-12 * uu * vv and 0 <= (s := (uv * _dot(v, w) - vv * _dot(u, w)) / det) <= 1 and 0 <= (t := (uu * _dot(v, w) - uv * _dot(u, w)) / det) <= 1:
            found.append((_on(o, u, s), _on(c, v, t)))
    else:
        if len(b.points) > len(a.points):
            return [(p, q) for q, p in _nearest_places(b, a)]
        steps = _some(list(range(len(a.points))), 16)

        def there(t: float) -> tuple[Vec, Vec]:
            p, q = (a.points[min(len(a.points) - 1, max(0, k))] for k in (math.floor(t), math.floor(t) + 1))
            p = _on(p, _sub(q, p), t % 1)
            p = _on(a.centre, _unit(_sub(p, a.centre)), a.radius) if a.centre else p
            return p, _next_to(b, p)

        found = [there(k) for k in steps]
        k = min(range(len(steps)), key=lambda k: math.dist(*found[k]))
        lo, hi = float(steps[max(0, k - 1)]), float(steps[min(len(steps) - 1, k + 1)])
        for _ in range(30):  # what lies between the points looked at
            third = (hi - lo) / 3
            lo, hi = (lo, hi - third) if math.dist(*there(lo + third)) < math.dist(*there(hi - third)) else (lo + third, hi)
        found.append(there((lo + hi) / 2))
    least = min(math.dist(*x) for x in found)
    near = [x for x in found if math.dist(*x) < least + 1e-3]
    first = min(near, key=lambda x: math.dist(*x))
    last = max(near, key=lambda x: math.dist(x[0], first[0]))
    if math.dist(first[0], last[0]) < _NEAR:
        return [first]
    if a.kind == b.kind == "line":  # parallel: near its ends and between them
        return [tuple(_on(p, _sub(q, p), k) for p, q in zip(first, last)) for k in (0.5, 0.02, 0.25, 0.75, 0.98)]
    return [first, *_some([x for x in near if x is not first], 4)]


def _into_faces(skin: _Skin, e: Edge, p: Vec) -> list[Vec] | None:
    """The ways from an edge along the two faces beside it, near a point of it (mm), when they meet in an inside corner there."""
    if e.kind == "line" or len(e.points) < 3:
        at, along = e.middle(), _unit(_sub(e.points[-1], e.points[0]))
    else:  # at a point beside it, as the curve is not where its chords are
        k = min(range(1, len(e.points) - 1), key=lambda k: math.dist(e.points[k], p))
        at, along = e.points[k], _unit(_sub(e.points[k + 1], e.points[k - 1]))
    at = [c / 1000 for c in at]
    i, j = e.sides
    n, m = skin.normal(i, at), skin.normal(j, at)
    if not -_SAME < _dot(n, m) < 0.985 or (d := skin.into(i, at, along)) is None or _dot(d, m) <= 0:
        return None
    return [d, k] if (k := skin.into(j, at, along)) is not None else None


def _webs(doc: Any, body: Any, skin: _Skin, faces: list[Face], known: dict[tuple[int, int], float], limit: float, most: int) -> tuple[list[Wall], int, int]:
    """The material between two inside edges that turn their backs to each other, as the bottoms of two grooves or the corners of two
    openings: straight across from one to the other, which no face measures. Not across a corner of what stands on a face (a boss,
    a rib), whose foot has edges round it. `known` are the walls between two faces that are known already. All that are thinner than `limit` (mm) and the thinnest of the others; how many places there was no ray left
    for; and the rays that took."""
    edges = [(e, *([f(c) for c in zip(*e.points)] for f in (min, max))) for e in {id(e): e for f in faces for e in f.edges()}.values() if len(set(e.sides)) == len(e.sides) == 2]
    if len(edges) < 2:
        return [], 0, 0
    within = max(limit, min(known.values(), default=math.inf))
    k = max(range(3), key=lambda k: max(hi[k] for _, _, hi in edges) - min(lo[k] for _, lo, _ in edges))
    edges.sort(key=lambda x: x[1][k])
    ways: dict[int, list[Vec] | None] = {}  # of an edge in its middle: whether it is an inside one at all
    inside = lambda e: ways[id(e)] if id(e) in ways else ways.setdefault(id(e), _into_faces(skin, e, e.middle()))
    square = lambda e, p: inside(e) if e.kind == "line" else _into_faces(skin, e, p)
    flat = [plane and plane[0] for _, _, _, plane, _ in skin.rows]
    split = {frozenset(e.sides) for e, _, _ in edges if all(flat[i] for i in e.sides) and _dot(*(flat[i] for i in e.sides)) > _SAME}  # one plane in two faces
    one_face = lambda a, b: any(i == j or frozenset((i, j)) in split for i in a.sides for j in b.sides)
    run = lambda e: _unit(_sub(e.points[-1], e.points[0]))
    beside = lambda a, b: a.kind == b.kind == "line" and math.hypot(*_cross(run(a), run(b))) < 1e-6
    ends = [(e.points[0], e.points[-1]) for e, _, _ in edges]
    joined = lambda p, q: any(min(math.dist(p, a) + math.dist(q, b), math.dist(p, b) + math.dist(q, a)) < _NEAR for a, b in ends)
    pairs, open_ = [], []
    for e, lo, hi in edges:
        slack = within + _FINE + 1e-3 * e.radius  # a circle goes out over its chords
        open_ = [x for x in open_ if x[2][k] > lo[k] - slack - 1e-3 * x[0].radius]
        for o, low, high in open_:
            if any(a - b > slack + 1e-3 * o.radius or c - d > slack + 1e-3 * o.radius for a, b, c, d in zip(lo, high, low, hi)):
                continue
            if (foot := one_face(o, e)) and not beside(o, e) or not inside(e) or not inside(o):
                continue
            places = _nearest_places(o, e)
            if foot and len(places) == 1:
                continue
            p, q = places[0]
            if not _NEAR < (long := math.dist(p, q)) < within or any(known.get((min(i, j), max(i, j)), math.inf) <= long + _NEAR for i in o.sides for j in e.sides):
                continue
            d = _unit(_sub(q, p))
            # nearest there also when one goes on along the faces beside them: not so on a stair, or across a groove
            if (u := square(o, p)) and (v := square(e, q)) and max(_dot(d, w) for w in u) < 0.05 and min(_dot(d, w) for w in v) > -0.05:
                if len(places) == 1 and joined(p, q):  # from end to end of an edge: of a tab sunk a little into the plate it stands out from
                    continue
                pairs.append((long, o, e, places))
        open_.append((e, lo, hi))
    pairs.sort(key=lambda x: x[0])
    out: list[Wall] = []
    rays = 0
    for n in range(0, len(pairs), 100):
        part = pairs[n:n + 100]
        if out and part[0][0] >= limit:
            break
        ask = [(k, p, q) for k, (long, _, _, places) in enumerate(part) if long > _TOUCH for p, q in places]
        if rays + len(ask) > most:
            return out, sum(long < limit for long, *_ in pairs[n:]), rays
        rays += len(ask)
        ways_ = [_unit(_sub(q, p)) for _, p, q in ask]
        met = _first(doc, body, [[c / 1000 for c in p] for _, p, _ in ask], ways_) if ask else {}
        for k, (long, a, b, places) in enumerate(part):  # nothing but material between them, at one of the places at least
            if free := [(p, q) for r, (j, p, q) in enumerate(ask) if j == k and (r not in met or met[r][0] * 1000 > long - 2 * _FINE)] or (places[:1] if long <= _TOUCH else []):
                (p, q), d = free[0], _unit(_sub(free[0][1], free[0][0]))
                side, far = (max(e.sides, key=lambda i, e=e, x=x, s=s: s * _dot(d, skin.normal(i, [c / 1000 for c in x]))) for e, x, s in ((a, p, -1), (b, q, 1)))
                at = [c / 1000 for c in p]
                root = Root(-1, at, d, {}, Edge("line", [p, p]), "wall between two inside edges")
                out.append(Wall(long, Spot(side, at, [-c for c in d], 0.0), far, [c / 1000 for c in q], root, (a, b)))
    return out, 0, rays


def _one_each(walls: list[Wall]) -> list[Wall]:
    """Without what is said twice. Between two inside edges the faces beside them often measure something as well, only farther
    out where it is thicker; and the edges of an import come in pieces."""
    webs, rest = [w for w in walls if w.across], [w for w in walls if not w.across]
    pairs: dict[tuple[int, int], list[Wall]] = {}
    for w in rest:
        for i in w.root.flanks if w.root else (w.spot.face,):
            pairs.setdefault((min(i, w.far), max(i, w.far)), []).append(w)
    out, gone = {}, set()
    for w in sorted(webs, key=lambda w: w.thick):
        a, b = w.across
        same = [x for i in a.sides for j in b.sides for x in pairs.get((min(i, j), max(i, j)), ())]
        if any(x.thick < w.thick - _NEAR for x in same):
            continue
        gone |= {id(x) for x in same}
        key = tuple((*(round(c, 2) for c in e.centre), round(e.radius, 2)) if e.centre else id(e) for e in (a, b))
        out.setdefault(key, w)
    return [w for w in rest if id(w) not in gone] + list(out.values())


def _at_roots(doc: Any, body: Any, skin: _Skin, spots: list[Spot], walls: list[Wall], faces: list[Face] | None, limit: float, rays: int, bodies: int,
              gaps: list[tuple[str, tuple[str, ...]]], rules: tuple[str, ...]) -> tuple[list[Wall], int]:
    """The walls of a body: with those that are thinnest under the point of a hole or behind an inside edge, looked for with at
    most so many rays."""
    if faces is None:  # reading the edges takes time, and a plain block has none that go inwards
        faces = [] if len(skin.rows) <= 6 and all(plane and max(map(abs, plane[0])) > _SAME for *_, plane, _ in skin.rows) else _read(body)
    known: dict[tuple[int, int], float] = {}
    for w in walls:
        pair = (min(w.spot.face, w.far), max(w.spot.face, w.far))
        known[pair] = min(w.thick, known.get(pair, math.inf))
    webs, dark, used = _webs(doc, body, skin, faces, known, limit, rays // 2)
    apart = 1000 * math.sqrt(sum(s.area for s in spots) / max(1, len(spots)))
    within = max(limit, min([*known.values(), *(w.thick for w in webs)], default=math.inf))
    roots, more = _roots(skin, faces, apart, (rays - used) // 2, limit, within)
    behind, lost, took = _behind_roots(doc, body, skin, roots) if roots else ([], [], 0)
    if lost:
        gaps.append((f"{body.Name}: what is left behind {len(lost)} point(s) of holes or inside edges, 0.01 mm or less if anything: {_places([r.ref for r in lost])}", rules))
    if dark + more:
        gaps.append((_too_many(body, f"walls behind {dark + more} points of holes and inside edges", bodies), rules))
    return _one_each(walls + behind + webs), used + took


def _too_many(body: Any, what: str, bodies: int) -> str:
    return f"{body.Name}: {what}, because the check stops at {_MOST_RAYS} rays" + ("; check bodies one by one (body=)" if bodies > 1 else "")


def _wall_readings(walls: list[Wall], limit: float) -> list[Reading]:
    """The thinnest place between each two faces, and behind each inside edge that has a wall of its own."""
    thinnest: dict[tuple[int, int], Wall] = {}
    for w in walls:
        pair = (min(w.spot.face, w.far), max(w.spot.face, w.far))
        if pair not in thinnest or w.thick < thinnest[pair].thick:
            thinnest[pair] = w
    # Where inside edges meet, in the corner of a pocket, each of them finds the wall behind that corner: it is said once.
    kept: list[Wall] = []
    for w in sorted((w for w in thinnest.values() if w.root and w.spot.face < 0), key=lambda w: w.thick):
        if not any(1000 * max(math.dist(w.spot.at, k.spot.at), math.dist(w.out, k.out)) < k.thick for k in kept):
            kept.append(w)
    out = []
    for w in thinnest.values():
        if w.root and w.spot.face < 0 and not any(w is k for k in kept):
            continue
        a, b = _mm(w.spot.at), _mm(w.out)
        ref, what = (w.root.ref, w.root.what) if w.root else (Face("other", [], point=a), "wall")
        end = Edge("line", [b, b]) if w.across else Face("other", [], point=b)
        out.append(Reading("wall", w.thick, limit, [(x + y) / 2 for x, y in zip(a, b)], ref, f"{what}, through to {_point(end)}"))
    return out


def _usual(walls: list[Wall]) -> float:
    """The thickness that half of the surface lies below."""
    half, seen = sum(w.spot.area for w in walls) / 2, 0.0
    for w in sorted(walls, key=lambda w: w.thick):
        seen += w.spot.area
        if seen >= half:
            return w.thick
    return 0.0


def _thickest(doc: Any, body: Any, walls: list[Wall], above: float, rays: int) -> tuple[Wall | None, int]:
    """The thickest wall, and how many rays that took. From the narrow edge of a plate the material goes on for the whole
    length of the plate, which is no thickness: what is thinner across, half way in, does not count when it is `above`."""
    left, used = sorted(walls, key=lambda w: -w.thick), 0
    while left:
        part, left = left[:200], left[200:]
        if part[0].thick <= above:
            return part[0], used
        if used + 4 * len(part) > rays:
            return None, used
        base, ways = [], []
        for w in part:
            middle = [(a + b) / 2 for a, b in zip(w.spot.at, w.out)]
            for d in _in_plane(w.spot.normal):
                base += [middle, middle]
                ways += [d, [-c for c in d]]
        free = [math.inf] * len(base)
        for n, p in _hits(doc, [body], base, ways):
            free[n] = min(free[n], math.dist(p, base[n]) * 1000)
        used += len(base)
        for k, w in enumerate(part):
            if w.thick <= above or min(free[4 * k] + free[4 * k + 1], free[4 * k + 2] + free[4 * k + 3]) > 0.98 * w.thick:
                return w, used
    return None, used


def _named(d: Vec) -> str:
    """A direction as `up` takes it."""
    k = max(range(3), key=lambda i: abs(d[i]))
    return ("-" if d[k] < 0 else "+") + "xyz"[k] if abs(d[k]) > 1 - 1e-9 else ",".join(f"{round(c, 4) + 0.0:g}" for c in d)


def _views(doc: Any, body: Any, skin: _Skin, spots: list[Spot], rays: int) -> tuple[list[tuple[Vec, set[int]]], int, bool]:
    """From where a straight tool gets to which spots: along the axes of the part first, then square to the flat faces and along the
    round ones that were not reached so. With the rays it took, and whether these were enough to try them all."""
    out: list[tuple[Vec, set[int]]] = []
    left, used = set(range(len(spots))), 0

    def look(ways: list[Vec]) -> bool:
        nonlocal used
        among = range(len(spots)) if not out else sorted(left)
        ask = [(n, i) for n, d in enumerate(ways) for i in among if _dot(spots[i].normal, d) > -_FLAT]
        if used + len(ask) > rays:
            return False
        used += len(ask)
        seen: list[set[int]] = [set() for _ in ways]
        for (n, i), hit in zip(ask, _blocked(doc, [body], [_on(spots[i].at, spots[i].normal, _LIFT) for _, i in ask], [ways[n] for n, _ in ask])):
            if not hit:
                seen[n].add(i)
        out.extend((d, s) for d, s in zip(ways, seen) if s)
        left.difference_update(*seen)
        return True

    whole = look([[s * float(k == n) for k in range(3)] for n in range(3) for s in (1, -1)])
    for i in sorted({spots[k].face for k in left}):
        if not any(spots[k].face == i for k in left):
            continue
        _, _, _, plane, axis = skin.rows[i]
        ways = [plane[0]] if plane else [axis[3:6], [-c for c in axis[3:6]]] if axis else []
        ways = [w for w in ways if max(abs(c) for c in w) < 1 - 1e-9]
        whole = (look(ways) if ways else True) and whole
    return out, used, whole


def _set_ups(views: list[tuple[Vec, set[int]]], spots: list[Spot]) -> list[dict[str, Any]]:
    """The directions that are needed to get everywhere that can be reached, the one that does most first."""
    area = lambda ks: sum(spots[k].area for k in ks) * 1e6
    # of two that reach the same, the one that sees it from the front and not along the side of the tool
    ahead = lambda v: sum(spots[k].area * max(0.0, _dot(spots[k].normal, v[0])) for k in v[1] & left)
    left = set().union(*(s for _, s in views)) if views else set()
    enough, out = 1e-3 * area(left), []
    while area(left) > enough:
        d, seen = max(views, key=lambda v: (round(area(v[1] & left), 1), ahead(v)))
        out.append({"tool_from": _named(d), "area_mm2": round(area(seen & left), 1)})
        left -= seen
    return out


def _spread(spots: list[Spot], most: int) -> tuple[list[Spot], int]:
    """At most so many of the spots, and how many faces have none then. As long as it goes every face keeps one."""
    of: dict[int, list[Spot]] = {}
    for s in spots:
        of.setdefault(s.face, []).append(s)
    if len(spots) <= most:
        return spots, 0
    step = math.ceil(len(spots) / max(1, most - len(of)))
    kept = []
    for mine in sorted(of.values(), key=lambda m: -sum(s.area for s in m))[:most]:
        some, whole = mine[::step], sum(s.area for s in mine)
        scale = whole / sum(s.area for s in some)
        kept += [Spot(s.face, s.at, s.normal, s.area * scale) for s in some]
    return kept, max(0, len(of) - most)


@dataclass
class _Rays:
    """What a check has looked at by rays."""

    left: int = _MOST_RAYS
    used: int = 0
    points: int = 0
    area: float = 0.0  # of the surface, mm2
    faced: float = 0.0  # of that, what has another face behind it

    def took(self, n: int) -> None:
        self.used, self.left = self.used + n, self.left - n

    def told(self) -> dict[str, Any]:
        each = self.area / max(1, self.points)
        out = {"rays": self.used, "points": self.points, "mm2_per_point": round(each, 3), "points_apart_mm": round(math.sqrt(each), 2)}
        return out | ({"share_with_a_wall_behind": round(self.faced / self.area, 3)} if self.faced else {})


def _looked_at(doc: Any, body: Any, rays: _Rays, most: int, each: int, bodies: int, gaps: list[tuple[str, tuple[str, ...]]], rules: tuple[str, ...]) -> tuple[_Skin, list[Spot]]:
    """The spots of a body, few enough that `each` rays from every one stay within `most`."""
    faces = SW.cast_all(body.GetFaces(), "IFace2")
    spots, dark = _spread(_spots(faces), most // each)
    if dark:
        gaps.append((_too_many(body, f"{dark} of its {len(faces)} faces, the smallest", bodies), rules))
    rays.points += len(spots)
    rays.area += sum(s.area for s in spots) * 1e6
    return _Skin(faces), spots


def _by_rays(doc: Any, bodies: list[Any], wall: float | None, reach: bool, gaps: list[tuple[str, tuple[str, ...]]],
             read: list[list[Face]] | None = None) -> tuple[list[Reading], dict[str, Any], list[tuple[str, float, float]]]:
    """Walls and reach of machined and printed bodies: the readings, what goes into the result, and the faces that no tool gets to
    as (reference, mm2, share of the face). `read` are the faces and edges of the bodies where they have been read already."""
    rays, found, shut, out = _Rays(), [], [], {}
    rules = (*(("wall",) if wall is not None else ()), *(("reach",) if reach else ()))
    for n, b in enumerate(bodies):
        most = rays.left // (len(bodies) - n)
        kept = most // 20 if wall is not None else 0  # for the points of holes and the inside edges, with what the spots leave over
        # a spot asks in five of the six directions along the axes at most; one more is for the slanted ones
        each = (wall is not None) + 6 * reach
        skin, spots = _looked_at(doc, b, rays, most - kept, each, len(bodies), gaps, rules)
        spent = 0
        if wall is not None:
            walls = _behind(doc, b, skin, spots)
            rays.faced += sum(w.spot.area for w in walls) * 1e6
            walls, took = _at_roots(doc, b, skin, spots, walls, read[n] if read else None, wall, most - each * len(spots), len(bodies), gaps, ("wall",))
            spent = len(spots) + took
            found += _wall_readings(walls, wall)
        if reach:
            views, took, whole = _views(doc, b, skin, spots, most - spent)
            spent += took
            out.setdefault("set_ups", {})[b.Name] = _set_ups(views, spots)
            if not whole:
                gaps.append((f"{b.Name}: not every slanted direction was tried, because the check stops at {_MOST_RAYS} rays", ("reach",)))
            seen = set().union(*(s for _, s in views)) if views else set()
            of: dict[int, list[int]] = {}
            for k, s in enumerate(spots):
                of.setdefault(s.face, []).append(k)
            for mine in of.values():
                hidden = [k for k in mine if k not in seen]
                if (area := sum(spots[k].area for k in hidden)) > _MINOR * (all_ := sum(spots[k].area for k in mine)):
                    shut.append((_point(Face("other", [], point=_mm(max((spots[k] for k in hidden), key=lambda s: s.area).at))), area * 1e6, area / all_))
        rays.took(spent)
    out["sampled"] = rays.told()
    return found, out, shut


# ------------------------------------------------------------------------------------------ the tool


def _limits(process: str, given: dict[str, float] | None) -> dict[str, float | None]:
    rules = RULES[process]
    if unknown := [k for k in given or {} if k not in rules]:
        raise SwError(f"limits: {', '.join(unknown)} is not a limit for '{process}'. It takes {', '.join(rules)}.")
    out = {k: r.limit for k, r in rules.items()} | {k: float(v) for k, v in (given or {}).items()}
    if bad := [k for k, v in out.items() if v is not None and (not 0 <= v < 1e6 or not v and k in ("corner_depth_r", "hole_depth_d", "wall_ratio"))]:  # the first two divide
        raise SwError(f"limits: {', '.join(bad)} has to be a positive number" + (" (a large one, such as 1000, switches the rule off)." if process == "machined" else " (0 switches the rule off)."))
    if (out.get("draft_deg") or 0) >= 45:
        raise SwError("limits: draft_deg is an angle in degrees below 45.")
    return out


def _up(text: str) -> Vec:
    m = re.fullmatch(r"([+-]?)([xyz])", text.strip().lower())
    if m:
        return [(-1.0 if m[1] == "-" else 1.0) * (a == m[2]) for a in "xyz"]
    try:
        v = [float(c) for c in text.split(",")]
    except ValueError:
        v = []
    if len(v) != 3 or math.hypot(*v) < 1e-9:
        raise SwError(f"up='{text}': give the build direction as '+z', '-y' ... or as three numbers '0,1,1'.")
    return _unit(v)


def _settle(out: dict[str, Any], gaps: list[tuple[str, tuple[str, ...]]], scope: list[str], wanted: dict[str, float | None]) -> None:
    """What could not be measured goes first under not_checked: (what and why, the rules that miss it). A rule that is for something
    it was not applied to is named under incomplete, and the part is not ok then. A rule switched off with 0 misses nothing."""
    out["not_checked"] = [*(text for text, _ in gaps), *scope]
    if names := [k for k in dict.fromkeys(k for _, rules in gaps for k in rules) if wanted.get(k, 1.0) != 0]:
        out["ok"], out["incomplete"] = False, names


def _places(refs: list[Face | Edge]) -> str:
    return ", ".join(dict.fromkeys(_point(r) for r in refs[:3])) + (" ..." if len(refs) > 3 else "")


def _alone(faces: list[Face], name: str, rules: dict[str, float | None]) -> list[tuple[str, tuple[str, ...]]]:
    """Edges of flat faces that no second face was found for: what is measured through them would be missing without a word."""
    n = sum(1 for i, f in enumerate(faces) if f.kind == "plane" for e in f.edges() if e.beside(i) is None)
    return [(f"{name}: what lies beyond {n} edges, because SolidWorks did not say which face meets the flat one there", tuple(rules))] if n else []


def _point(ref: Face | Edge) -> str:
    """A reference to the face or edge, for the caller to go there."""
    if isinstance(ref, Edge):
        kind, p = "edge", ref.middle()
    else:
        kind, p = "face", g.face_info(ref.com, 0)["point"] if ref.com is not None else ref.point
    return f"{kind}@" + ",".join(f"{round(c, 4) + 0.0:g}" for c in p)


def _breaks(r: Reading, rule: Rule) -> str | None:
    """'fail' or 'warn' for a reading beyond its limit."""
    if r.value > r.limit * (1 + 1e-6) if rule.most else r.value < r.limit - _FINE:
        return r.severity
    return "warn" if r.warn is not None and r.value < r.warn - _FINE else None


def _report(process: str, found: list[Reading], limits: dict[str, float | None], given: dict[str, float] | None, sources: dict[str, str]) -> dict[str, Any]:
    rules = RULES[process]
    nd = lambda v: round(v, 3) + 0.0
    source = lambda k: "your limits" if k in (given or {}) else sources.get(k, rules[k].source)
    found = _worst(found, rules)
    findings, checked, advice, more = [], {}, {}, {}
    for name, rule in rules.items():
        mine = [r for r in found if r.rule == name]
        if limits.get(name) is None:
            continue
        checked[name] = {"measured": len(mine), "limit": limits[name], "source": source(name)}
        mine.sort(key=lambda r: -r.value / r.limit if rule.most else r.value - r.limit)
        if mine:
            checked[name]["tightest"] = {"value": nd(mine[0].value), "limit": nd(mine[0].limit), "unit": rule.unit}
        broken = [(s, r) for r in mine if (s := _breaks(r, rule))]
        if broken:
            advice[name] = rule.advice
        if len(broken) > _ROWS:
            more[name] = len(broken) - _ROWS
        for severity, r in broken[:_ROWS]:
            row = {"rule": name, "severity": severity, "what": r.what, "value": nd(r.value), "limit": nd(r.warn if severity == "warn" and r.warn else r.limit),
                   "unit": rule.unit, "at": _point(r.ref), "source": source(name)}
            if r.area is not None:
                row["area_mm2"] = nd(r.area)
            findings.append(row)
    findings.sort(key=lambda r: r["severity"] != "fail")
    out: dict[str, Any] = {"ok": not any(r["severity"] == "fail" for r in findings), "findings": findings, "checked": checked}
    if advice:
        out["advice"] = advice
    if more:
        out["not_listed"] = {k: f"{n} more" for k, n in more.items()}
    return out


def _chosen(doc: Any, body: str | None) -> list[Any]:
    there = g.bodies(doc)
    if not there:
        raise SwError("The part has no visible solid body to check.")
    if body is None:
        return there
    name = body.removeprefix("body:")
    if not (hit := [b for b in there if b.Name == name]):
        raise SwError(f"No visible solid body named '{name}'. Bodies: {[b.Name for b in there][:30]}")
    return hit


@tool(WRITES, changes=lambda a: a["process"] == "sheet_metal" and bool(a["stock"] or a["gauge_table"]))
def dfm_check(
    process: Annotated[Literal["sheet_metal", "machined", "printed", "moulded"], Field(description="How the part is made; moulded: in a two-part mould, by injection moulding or casting.")],
    limits: Annotated[dict[str, float] | None, Field(description=(
        "The shop's own limits, instead of the defaults. sheet_metal, in thicknesses t: hole_to_bend_t 2.5 (edge of a hole to where the bend begins), hole_diameter_t 1, "
        "hole_to_edge_t 2, web_t 2 (between openings), flange_t 4 (outside height), bend_radius_t (inside radius; default by alloy), and edge_distance_d 2 (hole centre to edge, in "
        "diameters). machined: corner_depth_r 6 (depth of an inside corner / its radius), hole_depth_d 5 (depth / diameter). printed: overhang_deg 45 (from horizontal; give 0 for SLS and MJF, which need no supports). "
        "moulded: draft_deg 1, wall_ratio 1.25 (thickest wall / usual wall). machined, printed and moulded: wall, the thinnest wall in mm, checked only when given: about 1.0 for aluminium, "
        "1.5 titanium, 1.2 FDM, 1.0 SLS, 0.5 metal powder bed; 0 only measures."))] = None,
    up: Annotated[str, Field(description="printed: the build direction, '+z', '-x' ... or 'x,y,z'.")] = "+z",
    stock: Annotated[list[float] | None, Field(description="Largest size available, mm. sheet_metal: [length, width] of the sheet the flat blank is cut from; machined: [a, b, c] of the block; printed: [width, depth, height] of the printer.")] = None,
    gauge_table: Annotated[str | None, Field(description="sheet_metal: also compare thickness, bend radii and K-factor with this gauge table (see the gauge_table tool): the sheets and bending tools the shop has.")] = None,
    body: Annotated[str | None, Field(description="Check only this body ('body:Name'); default is every visible solid body.")] = None,
    pull: Annotated[str | None, Field(description="moulded: the direction the part leaves the mould, as in draft_check ('y', 'plane:Top', a flat face); default is the best of X, Y and Z.")] = None,
    reach: Annotated[bool, Field(description="machined: also find the faces no straight tool gets to, and from which sides the others are cut (set_ups).")] = False,
) -> dict:
    """Check a part for manufacture against limits you can set: sheet metal (holes near bends and edges, small holes, short
    flanges, tight bend radii, blank size), machined (inside corners too tight for their depth, deep holes; with limits={'wall': 1.0} thin
    walls and floors, with reach=true undercuts), 3D printed (overhangs, thin walls) or moulded (undercuts and draft as draft_check
    finds them, thin and thick walls). Walls and reach are looked at from points spread over the faces, and walls from the points of drilled holes and the
    bottoms of grooves as well, which takes up to some 20 s: `sampled` says how far apart they are, and something smaller can be missed. Every finding gives the rule and its source, the measured value, the limit and a face or edge to go to;
    'not_checked' says what was not looked at. The model is not changed (stock and gauge_table flatten a sheet metal part and
    fold it again). 'ok' is true only when nothing fails and every rule could be applied wherever it belongs: 'incomplete' names
    the rules that could not, and 'not_checked' begins with the places and the reasons."""
    wanted = _limits(process, limits)
    if process != "sheet_metal" and gauge_table:
        raise SwError("gauge_table is for process='sheet_metal'.")
    if process != "moulded" and pull:
        raise SwError("pull is the direction the part leaves the mould, for process='moulded'.")
    if process != "machined" and reach:
        raise SwError("reach is for process='machined'.")
    if process == "moulded" and stock is not None:
        raise SwError("stock is for sheet_metal, machined and printed parts.")
    size = {"sheet_metal": 2}.get(process, 3)
    if stock is not None and (len(stock) != size or min(stock) <= 0):
        raise SwError(f"stock: give {size} positive sizes in mm for process='{process}'.")
    way = _up(up)
    if process != "printed" and up != "+z":
        raise SwError("up is the build direction for process='printed'.")
    doc = SW.active("part")
    bodies = _chosen(doc, body)
    if process == "sheet_metal":
        out = _check_sheet(doc, bodies, wanted, limits, stock, gauge_table)
    elif process == "machined":
        out = _check_machined(doc, bodies, wanted, limits, stock, reach)
    elif process == "printed":
        out = _check_printed(doc, bodies, wanted, limits, stock, way, _material(doc))
    else:
        out = _check_moulded(doc, bodies, wanted, limits, pull)
    out["findings"].sort(key=lambda r: r["severity"] != "fail")
    return {"process": process} | {k: out[k] for k in ("ok", "incomplete") if k in out} | out


def _add(out: dict[str, Any], rule: str, what: str, value: Any, limit: Any, unit: str, at: str, source: str, severity: str = "fail") -> None:
    out["findings"].append({"rule": rule, "severity": severity, "what": what, "value": value, "limit": limit, "unit": unit, "at": at, "source": source})
    out["ok"] = out["ok"] and severity != "fail"


def _material(doc: Any) -> str | None:
    m = SW.part(doc).GetMaterialPropertyName2("")
    return (m[0] if isinstance(m, tuple) else m) or None


def _check_sheet(doc: Any, bodies: list[Any], wanted: dict, given: dict | None, stock: list[float] | None, gauge_table: str | None) -> dict[str, Any]:
    _sheet_metal_feature(doc)
    if flat := [fp.Name for fp in _flat_patterns(doc) if _is_flat(fp)]:
        raise SwError(f"The part is shown flat ({', '.join(flat)}), where its bends cannot be measured: fold it with flat_pattern(action='fold') first.")
    if left := unfolded_note(doc):
        raise SwError(f"{left} Bends that lie open cannot be measured.")
    names = {b.Name for b in bodies}
    sheets = [(n, SW.cast(sm.GetDefinition(), "ISheetMetalFeatureData").Thickness * 1000) for n, sm, _ in _sheet_bodies(doc) if n in names]
    if not sheets:
        raise SwError("None of these bodies is sheet metal. convert_to_sheet_metal makes one of a bent plate.")
    gaps: list[tuple[str, tuple[str, ...]]] = [(f"{n}: not a sheet metal body", ()) for n in sorted(names - {n for n, _ in sheets})]
    every = tuple(wanted)
    material, sources, good = _material(doc), {}, None
    if wanted["bend_radius_t"] is None and (alloy := _alloy(material)):
        wanted["bend_radius_t"], good = alloy
        sources["bend_radius_t"] = f"design_guide('sheet_metal') for {material}, a rule of thumb: {alloy[0]:g} to {alloy[1]:g} t"
    found: list[Reading] = []
    facts = {}
    pressed = any(f.GetTypeName2() == "SMGusset" and not f.IsSuppressed() for f in g.iter_features(doc))
    for b in bodies:
        if (t := dict(sheets).get(b.Name)) is not None:
            faces = _read(b)
            if pressed:
                _mark_gussets(faces)
            readings, facts[b.Name] = _sheet_readings(faces, t, wanted, good)
            found += readings
            gaps += _alone(faces, b.Name, wanted)
    out = _report("sheet_metal", found, wanted, given, sources)
    out["sheets"] = [{"body": n, "thickness_mm": round(t, 4), "bends": len(facts[n]["bends"]), "bend_radii_mm": facts[n]["radii"], "flat_regions": facts[n]["flats"]} for n, t in sheets]
    for n, _ in sheets:
        f = facts[n]
        if len(f["radii"]) > 1:
            _add(out, "one_radius", f"{n} is bent with several radii", f["radii"], 1, "radii", _point(max(f["bends"], key=lambda b: b.inner.radius).inner), _GUIDE.format("sheet_metal"), "warn")
        if not f["flats"]:
            gaps.append((f"{n}: its flat sides were not recognised, so nothing was measured on it", every))
        elif f["rest"]:
            gaps.append((f"{n}: {len(f['rest'])} face(s) that were not recognised as flat sheet, bend or cut edge (lofted, swept or conical bends, for example), and what is in or beside them: {_places(f['rest'])}", every))
        if f["low"]:
            gaps.append((f"{n}: the height of {len(f['low'])} low flat(s) beside a bend whose angle was not found: {_places(f['low'])}", ("flange_t",)))
        if f["forms"]:
            gaps.append((f"{n}: the forms themselves (louvres, dimples, ribs), only their distance from edges, bends and each other", ()))
        if f["gussets"]:
            gaps.append((f"{n}: the gussets themselves ({', '.join(f['gussets'])}), and how far holes and bends are from them", ()))
    if wanted["bend_radius_t"] is None and any(f["bends"] for f in facts.values()):
        gaps.append((f"bend radii: no limit is known for {material or 'a part without a material'}; give limits={{'bend_radius_t': ...}} (6061-T6 takes 1.5 to 3)", ("bend_radius_t",)))
    if stock or gauge_table:
        _check_blank(out, [n for n, _ in sheets], facts, stock, gauge_table, gaps)
    _settle(out, gaps, ["width, depth and distance from bends of notches and cut-outs that are open at the edge of the sheet, strips between two arms of one opening",
                        "distance between two bends (the height of a flat between them), flanges that hit the press brake or each other, bend order, grain direction, tolerances, cost"], wanted)
    out["note"] = "Measured on the folded part, holes from their edge to the line where the bend begins (for a bend of 90 degrees that is the inside radius from the other flange). Arcs are followed to 0.002 mm."
    return out


def _check_blank(out: dict[str, Any], names: list[str], facts: dict, stock: list[float] | None, gauge_table: str | None, gaps: list[tuple[str, tuple[str, ...]]]) -> None:
    """The flat blank against the sheet it is cut from, and the part's sheet and bends against the shop's gauge table."""
    for n in names:
        try:
            row = flat_pattern("info", body=f"body:{n}")
        except SwError as e:  # one that does not flatten: what was measured on it, and the other bodies, still count
            gaps.append((f"{n}: its blank ({str(e).rstrip('.')})", (*(("stock",) if stock else ()), *(("gauge_table",) if gauge_table else ()))))
            continue
        size, face = row["flat_size_mm"], f"body:{n}"
        if stock:
            out.setdefault("blank_mm", {})[n] = size
            if any(a > b for a, b in zip(sorted(size), sorted(stock))):
                _add(out, "stock", "flat blank", size, sorted(stock, reverse=True), "mm", face, "your stock")
        if gauge_table:
            table = _gauge(gauge_table)
            _compare_gauge(out, table, row["thickness"], facts[n]["radii"], row.get("default_k_factor"), face, table.get("file") or gauge_table, gaps)


def _compare_gauge(out: dict[str, Any], table: dict, thickness: float, radii: list[float], k: float | None, at: str, source: str, gaps: list[tuple[str, tuple[str, ...]]]) -> None:
    close = lambda a, b: abs(a - b) <= max(0.01, 0.01 * b)
    row = next((x for x in table["gauges"] if close(thickness, x["thickness_mm"])), None)
    out["checked"]["gauge_table"] = {"source": source, "gauge": row["gauge"] if row else None}
    if row is None:
        near = sorted({x["thickness_mm"] for x in table["gauges"]}, key=lambda x: (round(abs(x - thickness), 6), x))[:3]
        _add(out, "gauge_thickness", "sheet thickness that is not in the gauge table", thickness, near, "mm", at, source)
        return
    if radii and not row["bend_radii_mm"]:  # as sheet_metal_base reads it: any radius
        gaps.append((f"bend radii: the table lists none for {row['gauge']}, so they were not compared", ()))
    for r in radii if row["bend_radii_mm"] else ():
        if not any(close(r, x) for x in row["bend_radii_mm"]):
            _add(out, "gauge_radius", f"bend radius the table does not have for {row['gauge']}", r, row["bend_radii_mm"], "mm", at, source)
    if not radii:
        return
    if table.get("k_factor") is None or k is None:
        gaps.append(("K-factor: the table gives it by angle and radius, or the part uses a bend allowance or deduction, so it was not compared", ("k_factor",)))
    elif abs(table["k_factor"] - k) > 0.005:
        _add(out, "k_factor", "the part's K-factor differs from the table's, so the blank comes out another size", k, table["k_factor"], "", at, source, "warn")


def _extent(body: Any, axes: tuple[Vec, ...]) -> list[float]:
    return [round(to_mm(hi - lo), 3) for lo, hi in (_span(body, a) for a in axes)]


def _face_area(face: Face) -> float:
    return face.com.GetArea() * 1e6


def _check_machined(doc: Any, bodies: list[Any], wanted: dict, given: dict | None, stock: list[float] | None, reach: bool) -> dict[str, Any]:
    found: list[Reading] = []
    missed: Missed = []
    gaps: list[tuple[str, tuple[str, ...]]] = []
    read = []
    for b in bodies:
        faces = _read(b)
        read.append(faces)
        corners = list(_corner_readings(faces, wanted["corner_depth_r"], missed))
        holes = list(_drill_readings(faces, _face_area, wanted["hole_depth_d"], missed))
        missed += _shut_in(faces, [r.ref for r in corners + holes], wanted["corner_depth_r"])
        found += corners + holes
        gaps += _alone(faces, b.Name, {k: v for k, v in wanted.items() if k != "wall"})
    walled, rayed, shut = _by_rays(doc, bodies, wanted["wall"], reach, gaps, read) if reach or wanted["wall"] is not None else ([], {}, [])
    out = _report("machined", found + walled, wanted, given, {}) | rayed
    if reach:
        out["checked"]["reach"] = {"measured": out["sampled"]["points"], "limit": 0, "source": "geometry"}
        for at, area, share in sorted(shut, key=lambda s: -s[1])[:_ROWS]:
            _add(out, "reach", f"{share:.0%} of this face is hidden from every direction tried", round(area, 3), 0, "mm2", at, "geometry")
        if shut:
            out.setdefault("advice", {})["reach"] = "Open the undercut to one side, or plan for a T-slot or lollipop cutter, spark erosion or a part in two."
        if len(shut) > _ROWS:
            out.setdefault("not_listed", {})["reach"] = f"{len(shut) - _ROWS} more"
    for rule, what in (("corner_depth_r", "inside corner(s) that a cutter can only come in along, if at all, whose depth was not read (undercuts, slots open at an end, compartments, walls with a free-form outline)"),
                       ("hole_depth_d", "deep hole(s) that are tapered or open along the side")):
        if refs := [r for r, k in missed if k == rule]:
            gaps.append((f"{len(refs)} {what}: {_places(refs)}", (rule,)))
    for b in bodies if stock else []:
        size = _extent(b, ([1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]))
        out.setdefault("size_mm", {})[b.Name] = size
        if any(a > s + 1e-6 for a, s in zip(sorted(size), sorted(stock))):
            _add(out, "stock", "size along X, Y and Z", size, stock, "mm", f"body:{b.Name}", "your stock")
    scope = [*(["wall and floor thickness: give limits={'wall': 1.0} (mm)"] if wanted["wall"] is None else []),
             "whether a tool reaches each face: give reach=true" if not reach else "the width and length of the tool that reaches a face: a straight line of sight counts, however narrow the gap",
             "pockets in a curved face with conical or free-form walls"]
    _settle(out, gaps, [*scope, f"tolerances, threads, holes on a slope, clamping, {'' if reach else 'number of set-ups, '}cost"], wanted)
    out["note"] = ("Corners are those of pockets and windows with a closed outline in a flat face, where the cutter has to come in through the opening; their depth is that of the wall. "
                   "A corner has to have a radius of at least depth / corner_depth_r.")
    if rayed:
        out["note"] += _seen_from(out["sampled"])
    return out


def _seen_from(sampled: dict[str, Any]) -> str:
    text = (f" Walls and reach were looked at from {sampled['points']} points about {sampled['points_apart_mm']:g} mm apart: something smaller can be missed, and a wall that "
            "tapers can be a little thinner between them.")
    if "share_with_a_wall_behind" in sampled:
        text += (" The points of drilled holes, sharp inside edges beside flat faces (bottoms of grooves, corners of pockets) and what is left between two inside edges were looked "
                 "at besides. Elsewhere a far side that leans more than 30 degrees counts as an edge, not as a wall.")
    return text


def _check_moulded(doc: Any, bodies: list[Any], wanted: dict, given: dict | None, pull: str | None) -> dict[str, Any]:
    if len(bodies) > 1:
        raise SwError(f"A mould is for one body: name it with body=, one of {', '.join(b.Name for b in bodies[:30])}.")
    (b,), gaps = bodies, []
    drawn = draft_check(pull=pull, min_draft=wanted["draft_deg"] or 0.01, body=f"body:{b.Name}")
    rays = _Rays()
    skin, spots = _looked_at(doc, b, rays, 4000, 1, 1, gaps, ("wall", "wall_ratio"))
    rays.left = max(5000, rays.left - (2 if pull else 5) * len(spots))  # draft_check took up to so many from each of them, for one direction or three
    walls = _behind(doc, b, skin, spots)
    rays.took(len(spots))
    rays.faced = sum(w.spot.area for w in walls) * 1e6
    some = min(rays.left - 800, max(200, rays.left // 2))  # the thickest wall takes 800 at a time
    every, used = _at_roots(doc, b, skin, spots, walls, None, wanted["wall"] or 0.0, some, 1, gaps, ("wall",) if wanted["wall"] else ())
    rays.took(used)
    found = _wall_readings(every, wanted["wall"] or 0.0)
    if usual := _usual(walls):
        thick, used = _thickest(doc, b, walls, usual * wanted["wall_ratio"], rays.left)
        rays.took(used)
        if thick is None:
            gaps.append((f"{b.Name}: its thickest wall, which would have taken more than {_MOST_RAYS} rays", ("wall_ratio",)))
        else:
            at = _mm(thick.spot.at)
            found.append(Reading("wall_ratio", thick.thick / usual, wanted["wall_ratio"], at, Face("other", [], point=at), f"wall of {thick.thick:.3g} mm, where {usual:.3g} mm is usual", "warn"))
    else:
        gaps.append((f"{b.Name}: its walls, because no two of its faces lie opposite each other", ("wall", "wall_ratio")))
    thin = min((r for r in found if r.rule == "wall"), key=lambda r: r.value, default=None)
    out = _report("moulded", found, wanted, given, {})
    source = "your limits" if "draft_deg" in (given or {}) else RULES["moulded"]["draft_deg"].source
    for row in drawn["undercuts"]:
        _add(out, "undercut", "no half of the mould can form this face", row["area_mm2"], 0, "mm2", row["face"], "geometry")
    for row in [*drawn["no_draft"], *drawn["low_draft"]] if wanted["draft_deg"] else []:
        _add(out, "draft_deg", f"wall of {row['area_mm2']:g} mm2 with too little draft", row.get("draft_deg", 0.0), wanted["draft_deg"], "degrees", row["face"], source)
    out["checked"] |= {"undercut": {"measured": len(skin.rows), "limit": 0, "source": "geometry"}, "draft_deg": {"measured": len(skin.rows), "limit": wanted["draft_deg"], "source": source}}
    if drawn["undercuts"]:
        out.setdefault("advice", {})["undercut"] = "Turn the part in the mould (pull=), open the undercut to one side, or plan for a slide."
    if any(r["rule"] == "draft_deg" for r in out["findings"]):
        out.setdefault("advice", {})["draft_deg"] = RULES["moulded"]["draft_deg"].advice
    out["pull"] = drawn["pull"]
    out |= {k: drawn[k] for k in ("directions", "both_halves", "minor_low_draft_mm2") if drawn.get(k)}
    if more := {k: f"{drawn[k + '_not_shown']} more" for k in ("undercuts", "no_draft", "low_draft") if drawn.get(k + "_not_shown")}:
        out["not_listed"] = more
    if usual:
        out["walls_mm"] = {"usual": round(usual, 3)} | ({"thinnest": round(thin.value, 3), "thinnest_at": _point(thin.ref)} if thin else {})
    out["sampled"] = rays.told()
    _settle(out, gaps, ["how the mould fills, weld lines, sink marks behind ribs (a rib of more than about 60 % of the wall shows), gates, ejectors, shrinkage", "tolerances, texture, cost"], wanted)
    out["note"] = "Undercuts and draft: " + drawn["note"] + _seen_from(out["sampled"]).replace("Walls and reach", "Walls")
    return out


def _check_printed(doc: Any, bodies: list[Any], wanted: dict, given: dict | None, stock: list[float] | None, way: Vec, material: str | None) -> dict[str, Any]:
    found: list[Reading] = []
    stands, unseen = {}, 0
    sources = {}
    gaps: list[tuple[str, tuple[str, ...]]] = []
    scope = ["small holes and gaps, trapped powder or resin, warping, strength across the layers"]
    if wanted["wall"] is None:
        scope[0] = "wall thickness (give limits={'wall': 1.2}, in mm), " + scope[0]
    if re.search(r"\b(?:SLS|MJF)\b", material or "") and "overhang_deg" not in (given or {}):
        wanted["overhang_deg"] = 0.0
        sources["overhang_deg"] = f"{material}: the powder it is printed in holds the part up"
        scope.insert(0, f"overhangs, which need no support in the powder bed of {material}; limits={{'overhang_deg': 45}} lists them all the same")
    else:
        scope.append("bridges: a ceiling held at both sides, or the roof of a small hole lying flat, is listed although many printers close a few millimetres without support")
    for b in bodies:
        readings, area, dark = _print_readings(b, way, wanted["overhang_deg"])
        found += readings
        stands[b.Name] = round(area, 3)
        unseen += dark
    walled, rayed, _ = _by_rays(doc, bodies, wanted["wall"], False, gaps) if wanted["wall"] is not None else ([], {}, [])
    out = _report("printed", found + walled, wanted, given, sources) | rayed
    out["up"] = [round(c, 6) + 0.0 for c in way]
    out["overhang_area_mm2"] = round(sum(r.area for r in found), 3)
    out["stands_on_mm2"] = stands
    for n, area in stands.items():
        if not area and wanted["overhang_deg"]:
            _add(out, "build_plate", "no flat face lies on the build plate, so the part needs support to stand on", 0.0, 0.0, "mm2", f"body:{n}", "geometry; not for SLS and MJF", "warn")
    for b in bodies if stock else []:
        size = _extent(b, (*_axes_beside(way), way))
        out.setdefault("size_mm", {})[b.Name] = size
        if size[2] > stock[2] + 1e-6 or any(a > s + 1e-6 for a, s in zip(sorted(size[:2]), sorted(stock[:2]))):
            _add(out, "stock", "width, depth and height as printed", size, stock, "mm", f"body:{b.Name}", "your stock")
    _settle(out, [*([(f"{unseen} curved face(s) that SolidWorks shows without triangles", ("overhang_deg",))] if unseen else []), *gaps], scope, wanted)
    out["note"] = "Flat faces are exact. Curved faces are judged on the triangles they are displayed with, so their angles and areas are approximate."
    if wanted["overhang_deg"]:
        out["note"] += (" Overhangs and the build plate matter where a part needs supports: FDM, resin and metal powder bed (LPBF). "
                        "Nylon printed in a powder bed (SLS, MJF) needs none: limits={'overhang_deg': 0} switches both off.")
    if rayed:
        out["note"] += _seen_from(out["sampled"]).replace("Walls and reach", "Walls")
    return out


def _axes_beside(way: Vec) -> tuple[Vec, ...]:
    """Two directions across the build direction: the model's own axes where it is one of them."""
    k = max(range(3), key=lambda i: abs(way[i]))
    return tuple([float(i == j) for i in range(3)] for j in range(3) if j != k) if abs(way[k]) > 1 - 1e-9 else _in_plane(way)
