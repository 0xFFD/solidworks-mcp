"""Model topology queries and entity references.

Faces and edges are addressed by references the model can build from `list_faces` / `list_edges`
output or from coordinates it already knows:

    face:3              face index 3 from list_faces (indices change after every feature)
    edge:12             edge index 12 from list_edges
    face@50,0,10        the face closest to the point (50, 0, 10) mm
    edge@25,0,0         the edge closest to the point
    vertex@50,0,0       the corner (vertex) at the point
    face:Bracket-1/3    face 3 of assembly component Bracket-1 (same for edge:, face@ and edge@); a component of a
                        sub-assembly is named with its path, e.g. face@Gearbox-1/Bolt-2/10,0,5
    plane:Top           a reference plane by name; Front, Top and Right map to the default planes
    axis:Axis1, feature:Boss-Extrude1, sketch:Sketch2, point:Point1, comp:Bracket-1, body:Boss-Extrude1
    plane:Bracket-1/Top, axis:Kit-1/Pin-2/Axis1
                        the same inside an assembly component, to mate and measure by (also sketch:, point: and coord:)
    point:Origin, point:Bracket-1/Origin
                        the origin itself, of the document or of a component
    Front Plane         a bare name is looked up as a feature (planes, sketches, axes, features)
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from .com import SW, doc_kind, mm, to_mm
from .errors import SwError

_POINT = r"\s*(-?[\d.]+(?:e-?\d+)?)\s*"
_AT_RE = re.compile(rf"^(face|edge|vertex)@(?:(?P<comp>.+)/)?{_POINT},{_POINT},{_POINT}$", re.I)
_IDX_RE = re.compile(r"^(face|edge):(?:(?P<comp>.+)/)?(?P<idx>\d+)$", re.I)
_DEFAULT_PLANES = {"front": 0, "top": 1, "right": 2}


def _r(v: float, nd: int = 4) -> float:
    v = round(float(v), nd)
    return 0.0 if v == 0 else v


def _pt(xyz: Any) -> list[float]:
    return [_r(to_mm(c)) for c in list(xyz)[:3]]


def _vec(xyz: Any) -> list[float]:
    return [_r(c, 5) for c in list(xyz)[:3]]


# ---------------------------------------------------------------------------------------------- bodies


def components(doc: Any) -> list[Any]:
    asm = SW.assembly(doc)
    return SW.cast_all(asm.GetComponents(False), "IComponent2")


def is_suppressed(comp: Any) -> bool:
    """IComponent2.IsSuppressed also answers True for a lightweight component, which is there and has mass."""
    return comp.GetSuppression2() == SW.C.swComponentSuppressed


def is_missing(comp: Any) -> bool:
    """Whether SolidWorks left a component out because its file is not there: it only shows it as suppressed. A virtual
    component has a file of its own only while the assembly is open."""
    if not is_suppressed(comp) or comp.IsVirtual:
        return False
    path = comp.GetPathName()
    return bool(path) and not os.path.exists(path)


def some(names: list[str], most: int = 10) -> str:
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def note_missing(comps: list[Any], out: dict[str, Any], what: str) -> list[str]:
    """Names the components whose file is missing in a result, and gives the warning about them, if there is one."""
    if not (missing := [c.Name2 for c in comps if is_missing(c)]):
        return []
    out["file_missing"] = missing
    return [f"The file of {some(missing)} is missing, so SolidWorks left it out: {what}"]


def belongs(name: str, owners: Iterable[str]) -> bool:
    """Whether a component is one of these or inside one of them."""
    return any(name == o or name.startswith(o + "/") for o in owners)


def envelopes(comps: list[Any]) -> list[str]:
    """Names of the envelopes among components: reference shapes (a room, a keep-out volume) and no part of the product. What
    an envelope sub-assembly holds is told by its name (see `belongs`)."""
    return [c.Name2 for c in comps if not is_suppressed(c) and c.IsEnvelope()]


def find_component(doc: Any, name: str) -> Any:
    if doc_kind(doc) != "assembly":
        raise SwError(f"Component references like '{name}/...' only work in an assembly.")
    named = [(c.Name2, c) for c in components(doc)]
    if exact := next((c for n, c in named if n == name), None):
        return exact
    hits = [(n, c) for n, c in named if n.split("/")[-1] == name]  # inside a sub-assembly, named without its path
    if len(hits) == 1:
        return hits[0][1]
    if hits:
        raise SwError(f"'{name}' is in several sub-assemblies: {', '.join(n for n, _ in hits)}. Give the full name.")
    raise SwError(f"No component named '{name}'. Components: {[n for n, _ in named][:30]}")


def bodies(doc: Any, component: str | None = None, hidden: bool = False) -> list[Any]:
    """Solid bodies of the active part, or of one component when `component` is given. Hidden bodies of a part are left
    out unless `hidden` (they still count for mass and interference, and cannot be picked)."""
    if component:
        comp = find_component(doc, component)
        raw = comp.GetBodies2(0)
    elif doc_kind(doc) == "part":
        raw = SW.part(doc).GetBodies2(0, not hidden)
    else:
        raise SwError("Face and edge queries need a part, or an assembly component (component='Name-1').")
    return SW.cast_all(raw, "IBody2")


class Placement:
    """Component placement in its assembly (IComponent2.Transform2): local -> assembly coordinates.

    Bodies returned by IComponent2.GetBodies2 are in the component's own coordinates, so points and
    directions are mapped through this transform for output and back for point look-ups. While an exploded view is
    shown this is the exploded position, as on the screen; `assembled` gives the position the mates hold instead.
    """

    def __init__(self, comp: Any, assembled: bool = False):
        arr = list(SW.cast(comp.GetSpecificTransform(True) if assembled else comp.Transform2, "IMathTransform").ArrayData)
        self.R = [arr[0:3], arr[3:6], arr[6:9]]
        self.T = arr[9:12]
        self.s = arr[12] or 1.0

    def point(self, p: Any) -> list[float]:
        p = list(p)[:3]
        return [self.s * sum(p[j] * self.R[j][i] for j in range(3)) + self.T[i] for i in range(3)]

    def direction(self, d: Any) -> list[float]:
        d = list(d)[:3]
        return [sum(d[j] * self.R[j][i] for j in range(3)) for i in range(3)]

    def local(self, p: Any) -> list[float]:
        q = [(list(p)[i] - self.T[i]) / self.s for i in range(3)]
        return [sum(q[j] * self.R[i][j] for j in range(3)) for i in range(3)]


def rotation(deg: list[float]) -> list[list[float]]:
    """Orientation (rows are the turned axes, as in Placement.R) after a turn of deg[0] about the X axis, then of deg[1] about
    Y, then of deg[2] about Z; the axes stand still."""
    (sa, ca), (sb, cb), (sc, cc) = ((math.sin(math.radians(v)), math.cos(math.radians(v))) for v in deg)
    return [[cc * cb, sc * cb, -sb], [cc * sb * sa - sc * ca, sc * sb * sa + cc * ca, cb * sa], [cc * sb * ca + sc * sa, sc * sb * ca - cc * sa, cb * ca]]


def angles(r: list[list[float]]) -> list[float]:
    """The turns about X, then Y, then Z (deg) that `rotation` makes this orientation of."""
    b = math.atan2(-r[0][2], math.hypot(r[0][0], r[0][1]))
    if math.hypot(r[0][0], r[0][1]) > 1e-9:
        a, c = math.atan2(r[1][2], r[2][2]), math.atan2(r[0][1], r[0][0])
    else:  # a quarter turn about Y: turns about X and Z come to the same, so all of it is given as Z
        a, c = 0.0, math.atan2(-r[1][0], r[1][1])
    return [_r(math.degrees(v)) for v in (a, b, c)]


def surface_bodies(doc: Any, hidden: bool = False) -> list[Any]:
    """Surface (sheet) bodies of the active part."""
    if doc_kind(doc) != "part":
        return []
    return SW.cast_all(SW.part(doc).GetBodies2(1, not hidden), "IBody2")


def placement(doc: Any, component: str | None) -> Placement | None:
    return Placement(find_component(doc, component)) if component else None


def faces(doc: Any, component: str | None = None) -> list[Any]:
    """Faces of the solid bodies, then of a part's surface bodies (after them, so solid face indices stay put)."""
    out: list[Any] = []
    for b in bodies(doc, component) + ([] if component else surface_bodies(doc)):
        out += SW.cast_all(b.GetFaces(), "IFace2")
    return out


def edges(doc: Any, component: str | None = None) -> list[Any]:
    """Edges of the solid bodies, then of a part's surface bodies (after them, so solid edge indices stay put)."""
    out: list[Any] = []
    for b in bodies(doc, component):
        out += SW.cast_all(b.GetEdges(), "IEdge")
    if not component:
        for b in surface_bodies(doc):
            out += SW.cast_all(b.GetEdges(), "IEdge")
    return out


def vertices(doc: Any, component: str | None = None) -> list[Any]:
    """Corners of the solid bodies, then of a part's surface bodies."""
    out: list[Any] = []
    for b in bodies(doc, component) + ([] if component else surface_bodies(doc)):
        out += SW.cast_all(b.GetVertices(), "IVertex")
    return out


# ---------------------------------------------------------------------------------------------- descriptors


def _inner_point(face: Any, middle: list[float], flat: bool) -> list[float]:
    """A point of the face away from its rim, so that it names this face and no other: the one nearest the middle of its
    box, or the middle of the largest triangle it is shaded with (on a washer the nearest one lies on the bore)."""
    p = list(face.GetClosestPointOn(*middle))[:3]
    rim = math.dist(p, middle) > 1e-7 if flat else False
    if rim or any((q := e.GetClosestPointOn(*p)) is not None and math.dist(p, q[:3]) < 1e-7 for e in SW.cast_all(face.GetEdges(), "IEdge")):
        t = list(face.GetTessTriangles(True) or ())
        corners = [[t[i:i + 3], t[i + 3:i + 6], t[i + 6:i + 9]] for i in range(0, len(t) - 8, 9)]
        if corners:
            a, b, c = max(corners, key=lambda k: abs(_cross_size(k)))
            inner = face.GetClosestPointOn(*[(x + y + z) / 3 for x, y, z in zip(a, b, c)])
            if inner is not None:
                return list(inner)[:3]
    return p


def _cross_size(corners: list[list[float]]) -> float:
    (ax, ay, az), (bx, by, bz) = ([p - q for p, q in zip(corners[k], corners[0])] for k in (1, 2))
    return math.hypot(ay * bz - az * by, az * bx - ax * bz, ax * by - ay * bx)


def face_info(face: Any, index: int, xf: Placement | None = None) -> dict:
    """Describe a face; with `xf` (an assembly component) coordinates are in assembly space."""
    P = (lambda v: _pt(xf.point(v))) if xf else _pt  # noqa: E731
    V = (lambda v: _vec(xf.direction(v))) if xf else _vec  # noqa: E731
    surf = SW.cast(face.GetSurface(), "ISurface")
    info: dict[str, Any] = {"i": index}
    # FaceInSurfaceSense() is True when the face normal is opposite to the surface normal.
    flip = -1.0 if face.FaceInSurfaceSense() else 1.0
    if surf.IsPlane():
        info["type"] = "plane"
        info["normal"] = V(face.Normal)  # outward normal of a planar face
    elif surf.IsCylinder():
        p = surf.CylinderParams
        info["type"] = "cylinder"
        info["radius"] = _r(to_mm(p[6]))
        info["axis"] = V(p[3:6])
        info["axis_point"] = P(p[0:3])
        info["hole"] = flip < 0
    elif surf.IsCone():
        p = surf.ConeParams
        info["type"] = "cone"
        info["axis"] = V(p[3:6])
        info["half_angle_deg"] = _r(math.degrees(p[7]), 3)
    elif surf.IsSphere():
        p = surf.SphereParams
        info["type"] = "sphere"
        info["center"] = P(p[0:3])
        info["radius"] = _r(to_mm(p[3]))
    elif surf.IsTorus():
        info["type"] = "torus"
    else:
        info["type"] = "freeform"
    info["area_mm2"] = _r(face.GetArea() * 1e6, 3)
    box = face.GetBox
    if callable(box):
        box = box()
    info["point"] = P(_inner_point(face, [(box[i] + box[i + 3]) / 2 for i in range(3)], surf.IsPlane()))
    feat = face.GetFeature()
    if feat is not None:
        info["feature"] = SW.cast(feat, "IFeature").Name
    return info


def _edge_mid(edge: Any, curve: Any, u0: float, u1: float, start: list[float], end: list[float], line: bool) -> list[float]:
    """A point halfway along the edge. The edge is asked before the curve under it, which counts its parameters another way: for
    an arc it can answer with an end of the edge, or with a point off the edge. Neither is taken."""
    if line:
        return [(a + b) / 2 for a, b in zip(start, end)]
    for evaluate in (lambda: edge.Evaluate2((u0 + u1) / 2, 0), lambda: curve.Evaluate2((u0 + u1) / 2, 0)):
        try:
            p = list(evaluate())[:3]
        except Exception:
            continue
        q = edge.GetClosestPointOn(*p)
        if q is not None and math.dist(p, list(q)[:3]) < 1e-8 and min(math.dist(p, start), math.dist(p, end)) > 1e-8:
            return p
    q = edge.GetClosestPointOn(*[(a + b) / 2 for a, b in zip(start, end)])
    return list(q)[:3] if q is not None else start


def edge_ends(edge: Any, prm: Any) -> tuple[list[float], list[float]]:
    """Where an edge starts and ends (m), with its curve's parameters (ICurveParamData) at hand. Its start is its start vertex,
    from where SolidWorks measures along it; the start of its curve is the other end when the two run against each other."""
    start, end = list(prm.StartPoint)[:3], list(prm.EndPoint)[:3]
    v = edge.GetStartVertex()  # None when it is closed
    if v is not None:
        p = list(SW.cast(v, "IVertex").GetPoint())[:3]
        if math.dist(p, end) < math.dist(p, start):
            return end, start
    return start, end


def edge_length(edge: Any) -> float:
    """How long an edge is (m)."""
    prm = SW.cast(edge.GetCurveParams3(), "ICurveParamData")
    return SW.cast(edge.GetCurve(), "ICurve").GetLength3(prm.UMinValue, prm.UMaxValue)


def edge_info(edge: Any, index: int, xf: Placement | None = None) -> dict:
    """Describe an edge; with `xf` (an assembly component) coordinates are in assembly space."""
    P = (lambda v: _pt(xf.point(v))) if xf else _pt  # noqa: E731
    V = (lambda v: _vec(xf.direction(v))) if xf else _vec  # noqa: E731
    curve = SW.cast(edge.GetCurve(), "ICurve")
    prm = SW.cast(edge.GetCurveParams3(), "ICurveParamData")
    u0, u1 = prm.UMinValue, prm.UMaxValue
    start, end = edge_ends(edge, prm)
    info: dict[str, Any] = {"i": index}
    if curve.IsLine():
        info["type"] = "line"
    elif curve.IsCircle():
        cp = curve.CircleParams
        closed = math.dist(start, end) < 1e-9
        info["type"] = "circle" if closed else "arc"
        info["center"] = P(cp[0:3])
        info["axis"] = V(cp[3:6])
        info["radius"] = _r(to_mm(cp[6]))
    elif curve.IsEllipse():
        info["type"] = "ellipse"
    else:
        info["type"] = "spline"
    try:
        info["length"] = _r(to_mm(curve.GetLength3(u0, u1)))
    except Exception:
        pass
    info["mid"] = P(_edge_mid(edge, curve, u0, u1, start, end, info["type"] == "line"))
    if info["type"] in ("line", "arc", "spline", "ellipse"):
        info["start"] = P(start)
        info["end"] = P(end)
    return info


# ---------------------------------------------------------------------------------------------- references


@dataclass
class Ref:
    obj: Any  # IFace2, IEdge, IVertex, IFeature, ISketchPoint, IComponent2 or IBody2
    kind: str  # face, edge, vertex, feature, point (the origin), component, body
    label: str
    component: str | None = None  # of a plane, axis, point or sketch inside an assembly component: its own coordinates are that component's

    def select(self, doc: Any, append: bool = True, mark: int = 0) -> None:
        if self.kind == "feature":
            ok = self.obj.Select2(append, mark)
        else:
            sm = SW.cast(doc.SelectionManager, "ISelectionMgr")
            data = SW.cast(sm.CreateSelectData(), "ISelectData")
            data.Mark = mark
            if self.kind in ("face", "edge", "vertex"):
                ok = SW.cast(self.obj, "IEntity").Select4(append, data)
            elif self.kind == "body":
                ok = self.obj.Select2(append, data)
            elif self.kind == "component":
                ok = self.obj.Select4(append, data, False)
            else:
                ok = self.obj.Select4(append, data)
        if not ok:
            raise SwError(f"Could not select {self.label}.")


def pick_feature(doc: Any, feat: Any) -> None:
    """Select this feature and nothing else. The cross break of a sheet does not take part in Select2, only its name does."""
    doc.ClearSelection2(True)
    if not feat.Select2(False, 0) and feat.GetTypeName2() == "CrossBreak":
        doc.Extension.SelectByID2(feat.Name, "CROSSBREAK", 0, 0, 0, False, 0, None, 0)


def feature_by_name(doc: Any, name: str) -> Any:
    kind = doc_kind(doc)
    if kind == "part":
        f = SW.part(doc).FeatureByName(name)
    elif kind == "assembly":
        f = SW.assembly(doc).FeatureByName(name)
    else:
        f = SW.cast(doc, "IDrawingDoc").FeatureByName(name)
    return SW.cast(f, "IFeature") if f is not None else None


def iter_features(doc: Any):
    """The features of a document, or of an assembly component."""
    f = SW.cast(doc.FirstFeature(), "IFeature")
    while f is not None:
        yield f
        f = SW.cast(f.GetNextFeature(), "IFeature")


def _parts_of(feature: Any) -> Iterator[Any]:
    sub = SW.cast(feature.GetFirstSubFeature(), "IFeature")
    while sub is not None:
        yield sub
        sub = SW.cast(sub.GetNextSubFeature(), "IFeature")


def tree_features(doc: Any) -> Iterator[Any]:
    """iter_features with the weld beads of a part in the place of their folder: they stand two levels below it, sorted by size."""
    for f in iter_features(doc):
        if f.GetTypeName2() == "CosmeticWeldCutList":
            for size in _parts_of(f):
                yield from _parts_of(size)
        else:
            yield f


def mates(doc: Any) -> list[Any]:
    """The mates of an assembly, as features: iter_features gives only the group that holds them. Folders that the mates
    were sorted into stand between them, as a start and an end."""
    out = []
    for f in iter_features(doc):
        if f.GetTypeName2() == "MateGroup":
            sub = SW.cast(f.GetFirstSubFeature(), "IFeature")
            while sub is not None:
                if sub.GetTypeName2() != "FtrFolder":
                    out.append(sub)
                sub = SW.cast(sub.GetNextSubFeature(), "IFeature")
    return out


def default_plane(doc: Any, which: str) -> Any:
    """Front, Top or Right of a document or an assembly component, whatever its template calls them."""
    n = _DEFAULT_PLANES[which]
    planes = (f for f in iter_features(doc) if f.GetTypeName2() == "RefPlane")
    for i, f in enumerate(planes):  # they come first in the tree, so a long one is not read to its end
        if i == n:
            return f
    raise SwError("The document does not have the three default planes.")


# what list_features and the feature tree call the things a prefix stands for
_NAMED_TYPES = {"plane": ("RefPlane",), "axis": ("RefAxis",), "point": ("RefPoint",), "sketch": ("ProfileFeature", "3DProfileFeature"), "coord": ("CoordSys",)}


def _of_component(doc: Any, name: str) -> tuple[Any, str] | None:
    """The component a name like 'Kit-1/Pin-2/Axis1' begins with, and what is left of it: the longest component name that
    fits, as the name of a hole can hold a slash as well ('1/4-20 Tapped Hole1'). None when it begins with none."""
    if "/" not in name or doc_kind(doc) != "assembly":
        return None
    known = {n for c in components(doc) for n in (c.Name2, c.Name2.split("/")[-1])}
    for i in reversed([i for i, ch in enumerate(name) if ch == "/"]):
        if name[:i] in known and name[i + 1:]:
            return find_component(doc, name[:i]), name[i + 1:]
    return None


def origin_point(owner: Any) -> Any:
    """The point of the origin of a document or of an assembly component, as something to mate or measure to."""
    for f in iter_features(owner):
        if f.GetTypeName2() == "OriginProfileFeature":
            return SW.cast_all(SW.cast(f.GetSpecificFeature2(), "ISketch").GetSketchPoints2(), "ISketchPoint")[0]
    raise SwError("There is no origin in the feature tree.")


def _nearest(items: list[Any], p: tuple[float, float, float]) -> tuple[int, float]:
    best, best_d = -1, float("inf")
    for i, it in enumerate(items):
        q = it.GetClosestPointOn(*p)
        if q is None:
            continue
        d = math.dist(p, list(q)[:3])
        if d < best_d:
            best, best_d = i, d
    return best, best_d


def _round_surface(face: Any) -> list[float] | None:
    """The measures of a round face (cylinder, cone, sphere, torus), None for others."""
    s = SW.cast(face.GetSurface(), "ISurface")
    for n, shape in enumerate(("Cylinder", "Cone", "Sphere", "Torus")):
        if getattr(s, f"Is{shape}")():
            return [n, *getattr(s, f"{shape}Params")]
    return None


def _tied(items: list[Any], p: tuple[float, float, float], best: int, d: float, kind: str) -> list[int]:
    """Which faces or edges a point belongs to: more than one when it lies on their boundary. The parts of one round
    surface count as one (a bore from a STEP file comes in halves)."""
    near = [i for i, it in enumerate(items) if i == best or ((q := it.GetClosestPointOn(*p)) is not None and math.dist(p, list(q)[:3]) - d < 1e-6)]
    if len(near) > 1 and kind == "face":
        first = _round_surface(items[best])
        near = [i for i in near if i == best or first is None or (other := _round_surface(items[i])) is None or len(other) != len(first)
                or any(abs(a - b) > 1e-7 for a, b in zip(first, other))]
    return near


def component_of(ref: str) -> str | None:
    """Component name in a 'face:Comp-1/3' or 'face@Comp-1/x,y,z' reference, else None."""
    m = _IDX_RE.match(ref.strip()) or _AT_RE.match(ref.strip())
    return m.group("comp") if m else None


def resolve(doc: Any, ref: str) -> Ref:
    ref = ref.strip()
    if m := _IDX_RE.match(ref):
        kind, comp, idx = m.group(1).lower(), m.group("comp"), int(m.group("idx"))
        items = faces(doc, comp) if kind == "face" else edges(doc, comp)
        if idx >= len(items):
            raise SwError(f"{ref}: there are only {len(items)} {kind}s. Run list_{kind}s again, indices change after every feature.")
        return Ref(items[idx], kind, ref)
    if m := _AT_RE.match(ref):
        kind, comp = m.group(1).lower(), m.group("comp")
        p = (mm(float(m.group(3))), mm(float(m.group(4))), mm(float(m.group(5))))
        if comp:  # the point is given in assembly coordinates; component bodies are in local ones
            p = tuple(placement(doc, comp).local(p))
        items = {"face": faces, "edge": edges, "vertex": vertices}[kind](doc, comp)
        i, d = _nearest(items, p)
        if i < 0:
            raise SwError(f"{ref}: {comp or 'the model'} has no visible body with {'vertices' if kind == 'vertex' else kind + 's'}.")
        if d > 0.0005:
            exact = "the ends in list_edges give" if kind == "vertex" else f"list_{kind}s gives"
            raise SwError(f"{ref}: the nearest {kind} is {to_mm(d):.3f} mm away from that point; {exact} exact positions.")
        tied = _tied(items, p, i, d, kind) if kind != "vertex" else []
        if kind == "face" and len(tied) > 1 and not comp and (sheets := surface_bodies(doc)):
            solid = len(items) - sum(b.GetFaceCount() for b in sheets)  # a surface can lie on the solid it was copied from: the solid's face is meant
            tied = [n for n in tied if n < solid] or tied
            i = i if i in tied else tied[0]
        if len(tied) > 1:
            at = f"{kind}:{comp}/" if comp else f"{kind}:"
            raise SwError(f"{ref}: the point lies where {len(tied)} {kind}s meet ({', '.join(f'{at}{n}' for n in tied)}). Give a point inside "
                          f"the {kind} you mean, or its index from list_{kind}s.")
        return Ref(items[i], kind, ref)
    if m := re.match(r"(face|edge|vertex)@", ref, re.I):
        kind = m.group(1).lower()
        raise SwError(f"{ref}: expected {kind}@x,y,z in mm, or {kind}@Component-1/x,y,z in an assembly.")
    prefix, _, name = ref.partition(":")
    prefix, name = prefix.lower(), name.strip()
    if prefix not in ("plane", "axis", "feature", "sketch", "point", "comp", "coord", "body") or not name:
        prefix, name = "feature", ref
    if prefix == "comp":
        return Ref(find_component(doc, name), "component", ref)
    if prefix == "body":
        everything = bodies(doc, hidden=True) + surface_bodies(doc, hidden=True)
        found = [b for b in everything if b.Name == name]
        if not found:
            raise SwError(f"No body named '{name}'. Bodies: {[b.Name for b in everything]}")
        return Ref(found[0], "body", ref)
    owner, comp = doc, None
    if "/" in name and feature_by_name(doc, name) is None and (part := _of_component(doc, name)):
        owner, name = part
        comp = owner.Name2
        if is_suppressed(owner):
            raise SwError(f"{ref}: {comp} is suppressed; bring it back first with feature_action(features=['{comp}'], action='unsuppress').")
    if prefix == "plane" and name.lower() in _DEFAULT_PLANES:
        return Ref(default_plane(owner, name.lower()), "feature", ref, comp)
    if prefix == "point" and name.lower() == "origin":
        return Ref(origin_point(owner), "point", ref, comp)
    f = SW.cast(owner.FeatureByName(name), "IFeature") if comp else feature_by_name(doc, name)
    if f is None and name.lower().removesuffix(" plane") in _DEFAULT_PLANES:
        return Ref(default_plane(owner, name.lower().removesuffix(" plane")), "feature", ref, comp)
    if f is None and comp:
        there = [x.Name for x in iter_features(owner) if x.GetTypeName2() in _NAMED_TYPES.get(prefix, sum(_NAMED_TYPES.values(), ()))]
        what = {"coord": "coordinate system", "feature": "plane, axis, point or sketch"}.get(prefix, prefix)
        raise SwError(f"{ref}: nothing named '{name}' in {comp}. " + (f"It has {', '.join(there[:30])}." if there else f"It has no {what}."))
    if f is None and "/" in name and doc_kind(doc) == "assembly":
        raise SwError(f"{ref}: '{name}' begins with no component of this assembly. Components: {[c.Name2 for c in components(doc)][:30]}")
    if f is None:
        raise SwError(f"Nothing named '{name}' in the feature tree. Use list_features to see names.")
    return Ref(f, "feature", ref, comp)


def select(doc: Any, refs: list[str] | str, mark: int = 0, append: bool = True) -> list[Ref]:
    """Resolve and select references with the given selection mark (selection is not cleared)."""
    if isinstance(refs, str):
        refs = [refs]
    out = [resolve(doc, r) for r in refs]
    for r in out:
        r.select(doc, append=append, mark=mark)
    return out
