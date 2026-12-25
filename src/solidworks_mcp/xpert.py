"""What a face is to DimXpert, and which sizes and distances have to come out of it. DimXpert answers a request it cannot meet
with a message box, at which SolidWorks stands until somebody presses OK, so whatever it is asked for is looked at here first."""

from __future__ import annotations

import dataclasses
import math
from typing import Any

from .com import SW, to_mm
from .errors import SwError

Vec = tuple[float, ...]
_FULL = 2 * math.pi - 1e-3


@dataclasses.dataclass(frozen=True)
class Shape:
    """A face as DimXpert takes it, in metres: `way` is the normal of a plane out of the material, or the axis of a round one."""

    kind: str  # plane, floor (of a hole or slot, whose depth is a size), chamfer, hole, boss, fillet, slot
    point: Vec
    way: Vec
    size: float = 0.0  # the diameter of a hole or boss, the radius of a fillet, the width of a slot

    @property
    def round(self) -> bool:
        return self.kind in ("hole", "boss")

    def __str__(self) -> str:
        what = {"hole": "Ø{:g} mm hole", "boss": "Ø{:g} mm boss", "fillet": "R{:g} mm fillet", "slot": "{:g} mm wide slot", "floor": "floor of a hole or slot"}.get(self.kind, self.kind)
        return what.format(round(to_mm(self.size), 4))


def _dot(a: Vec, b: Vec) -> float:
    return sum(x * y for x, y in zip(a, b))


def _surface(face: Any) -> Any:
    return SW.cast(face.GetSurface(), "ISurface")


def _cylinder(face: Any) -> tuple[Vec, Vec, float] | None:
    """A point of the axis, its direction and the radius of a cylindrical face."""
    s = _surface(face)
    if not s.IsCylinder():
        return None
    p = s.CylinderParams
    return tuple(p[:3]), tuple(p[3:6]), p[6]


def _on_axis(a: tuple[Vec, Vec, float], b: tuple[Vec, Vec, float]) -> bool:
    off = [y - x for x, y in zip(a[0], b[0])]
    along = _dot(off, a[1])
    return abs(abs(_dot(a[1], b[1])) - 1) < 1e-9 and math.dist(off, [along * w for w in a[1]]) < 1e-7


def _coaxial(a: tuple[Vec, Vec, float], b: tuple[Vec, Vec, float]) -> bool:
    """Whether two cylinders are one: a bore from a STEP file comes in halves."""
    return _on_axis(a, b) and abs(a[2] - b[2]) < 1e-7


def _box(face: Any) -> Vec:
    box = face.GetBox
    return tuple(box() if callable(box) else box)


def _middle(face: Any) -> Vec:
    """A point of a face near the middle of it."""
    box = _box(face)
    return tuple(face.GetClosestPointOn(*[(box[i] + box[i + 3]) / 2 for i in range(3)])[:3])


def _neighbours(face: Any) -> list[Any]:
    edges = SW.cast_all(face.GetEdges() or [], "IEdge")
    return SW.cast_all([f for e in edges for f in e.GetTwoAdjacentFaces2() or [] if f is not None and SW.app.IsSame(f, face) != 1], "IFace2")


def _span(face: Any) -> float:
    """How much of the turn a cylindrical face goes round, in radians."""
    low, high, *_ = face.GetUVBounds()
    return high - low


def _made_by(face: Any) -> str:
    feature = face.GetFeature()
    return SW.cast(feature, "IFeature").GetTypeName2() if feature is not None else ""


def _slot_sides(end: Any) -> list[Any]:
    """The two walls next to the round end of a slot, [] when the face is not one."""
    c = _cylinder(end)
    if c is None or not end.FaceInSurfaceSense() or abs(_span(end) - math.pi) > 1e-3:
        return []
    walls = [f for f in _neighbours(end) if _surface(f).IsPlane() and abs(_dot(f.Normal, c[1])) < 1e-9]
    return walls if len(walls) == 2 and _dot(walls[0].Normal, walls[1].Normal) < -1 + 1e-9 else []


def _slot(face: Any) -> tuple[Vec, Vec, float] | None:
    """The cylinder of a round end of the slot that a face belongs to: one end and the other, with two walls between them."""
    ends = [face] if _cylinder(face) else [f for f in _neighbours(face) if _cylinder(f)]
    for end in ends:
        c, sides = _cylinder(end), _slot_sides(end)
        if len(sides) == 2 and (end is face or any(SW.app.IsSame(s, face) == 1 for s in sides)):
            other = [f for f in _neighbours(sides[0]) if (o := _cylinder(f)) and not _coaxial(o, c) and abs(o[2] - c[2]) < 1e-7 and _slot_sides(f)]
            if other:
                return c
    return None


def halves(face: Any) -> list[Any]:
    """The rest of the cylinder that a face is a part of, beside it; [] of a whole one and of a face that is no cylinder."""
    c = _cylinder(face)
    return [f for f in _neighbours(face) if (o := _cylinder(f)) and _coaxial(o, c)] if c else []


def _whole(face: Any) -> bool:
    """Whether a cylindrical face goes all the way round, alone or with the rest of its cylinder beside it."""
    return _span(face) + sum(map(_span, halves(face))) >= _FULL


def has_equals(face: Any) -> bool:
    """Whether the body has other holes (or bosses) of the diameter of this one that are parallel to it, with the same head, which DimXpert makes one pattern of."""
    c, hollow = _cylinder(face), face.FaceInSurfaceSense()
    for f in SW.cast_all(SW.cast(face.GetBody(), "IBody2").GetFaces() or [], "IFace2"):
        o = _cylinder(f)
        if o is not None and abs(o[2] - c[2]) < 1e-7 and abs(abs(_dot(o[1], c[1])) - 1) < 1e-9 and f.FaceInSurfaceSense() == hollow and not _coaxial(o, c) and head(f) == head(face):
            return True
    return False


def head(face: Any) -> str:
    """What the hole of a cylindrical face widens to on the same axis, which DimXpert takes with it: "flat" to a counterbore, "conical" to a
    countersink, "" for a plain hole, also one that ends in the point of a drill, and for a boss."""
    c, beside = _cylinder(face), _neighbours(face)
    if not face.FaceInSurfaceSense():
        return ""
    if any((o := _cylinder(n)) and n.FaceInSurfaceSense() and _on_axis(o, c) and not _coaxial(o, c) for f in beside if _surface(f).IsPlane() for n in _neighbours(f)):
        return "flat"
    opens = lambda cone: any(not _surface(n).IsCone() and not ((o := _cylinder(n)) and _coaxial(o, c)) for n in _neighbours(cone))  # the point of a drill has the wall beside it alone
    return "conical" if any(_surface(f).IsCone() and opens(f) for f in beside) else ""


def _is_floor(face: Any) -> bool:
    """Whether a plane closes a hole or a slot: the wall stands on its outline, and not round an opening in it."""
    rim = [e for loop in SW.cast_all(face.GetLoops() or [], "ILoop2") if loop.IsOuter() for e in SW.cast_all(loop.GetEdges() or [], "IEdge")]
    walls = SW.cast_all([f for e in rim for f in e.GetTwoAdjacentFaces2() or [] if f is not None and SW.app.IsSame(f, face) != 1], "IFace2")
    return any(_cylinder(w) is not None and w.FaceInSurfaceSense() and (_whole(w) or _slot(w) is not None) for w in walls)


def shape(face: Any) -> Shape | None:
    """A face as DimXpert takes it, None for one it is not asked about."""
    c = _cylinder(face)
    if c is None and not _surface(face).IsPlane():
        return None
    made_by = _made_by(face)
    if c is not None:
        if _whole(face):
            return Shape("hole" if face.FaceInSurfaceSense() else "boss", c[0], c[1], 2 * c[2])
        if made_by == "Fillet":
            return Shape("fillet", tuple(face.GetClosestPointOn(*c[0])[:3]), c[1], c[2])
    if (end := _slot(face)) is not None:
        return Shape("slot", end[0], end[1], 2 * end[2])
    if c is not None:
        return None
    return Shape("chamfer" if made_by == "Chamfer" else "floor" if _is_floor(face) else "plane", _middle(face), tuple(face.Normal))


def same_surface(a: Any, b: Any) -> bool:
    """Whether two faces, of one part or of two, lie on the same plane or cylinder; others have to fill the same box."""
    round_ones = [_cylinder(f) for f in (a, b)]
    if all(round_ones):
        return _coaxial(*round_ones)
    if any(round_ones):
        return False
    if _surface(a).IsPlane() and _surface(b).IsPlane():
        off = [q - p for p, q in zip(_middle(a), _middle(b))]
        return _dot(a.Normal, b.Normal) > 1 - 1e-9 and abs(_dot(off, a.Normal)) < 1e-7
    return math.dist(_box(a), _box(b)) < 1e-6


AXES = {"x": (1.0, 0.0, 0.0), "y": (0.0, 1.0, 0.0), "z": (0.0, 0.0, 1.0)}


def distance(a: Shape, b: Shape, along: str | None = None) -> tuple[float, Vec]:
    """The distance (m) from one face to the other and the direction it is measured in: across the planes there are, else
    between the axes, as a whole or `along` an axis of the part."""
    off = tuple(y - x for x, y in zip(a.point, b.point))
    flat = [s for s in (a, b) if not s.round]
    if len(flat) == 2 and abs(abs(_dot(a.way, b.way)) - 1) > 1e-9:
        raise SwError("the two faces are not parallel and have no distance; {'kind': 'angle'} gives the angle between them.")
    if len(flat) == 1 and abs(_dot(a.way, b.way)) > 1e-9:
        raise SwError("the axis is not parallel to the plane, so there is no distance between them.")
    if flat:
        way = flat[0].way
        if along and abs(abs(_dot(way, AXES[along])) - 1) > 1e-9:
            raise SwError(f"the distance to a plane is measured across it, and that is not along {along}; leave along out.")
        return abs(_dot(off, way)), way
    if abs(abs(_dot(a.way, b.way)) - 1) > 1e-9:
        raise SwError("the two axes are not parallel and have no one distance.")
    if along:
        if abs(_dot(a.way, AXES[along])) > 1e-9:
            raise SwError(f"the axes do not stand across {along}; their distance can be given along the others.")
        return abs(_dot(off, AXES[along])), AXES[along]
    depth = _dot(off, a.way)
    across = tuple(o - depth * w for o, w in zip(off, a.way))
    size = math.hypot(*across)
    return size, tuple(v / size for v in across) if size > 1e-9 else a.way


def angle(a: Shape, b: Shape) -> float:
    """The angle (degrees) of the material between two planes."""
    turn = math.degrees(math.acos(max(-1.0, min(1.0, _dot(a.way, b.way)))))
    if min(turn, 180 - turn) < 1e-4:
        raise SwError("the two faces are parallel and have no angle; {'kind': 'location'} gives the distance between them.")
    return 180 - turn


def spot(box: Vec, at: Vec, measured: Vec | None = None, axis: Vec | None = None, line: int = 0) -> Vec:
    """Where a text stands clear of the part: `at`, moved out of the box of the part across what is measured. Of a round one only
    the nearest side is taken, in the plane across its axis, in which its text is; what plane the text of others is in DimXpert
    chooses, so it is moved over every side. Each `line` stands further out, so that texts do not lie on each other."""
    out = (0.05 + 0.04 * line) * math.dist(box[:3], box[3:])
    free = [i for i in range(3) if not any(w is not None and abs(w[i]) > 0.7 for w in (measured, axis))]
    room = {i: min((at[i] - box[i], -1), (box[i + 3] - at[i], 1)) for i in free}
    if axis is not None and room:
        nearest = min(room, key=lambda i: room[i][0])
        room = {nearest: room[nearest]}
    p = list(at)
    for i, (_, side) in room.items():
        p[i] = box[i + 3] + out if side > 0 else box[i] - out
    return tuple(p)


# ISO 2768-1, table 1: up to this length (mm) a size without limits of its own may be off by so much in the classes f, m, c and v
_GENERAL = ((3, 0.05, 0.1, 0.2, None), (6, 0.05, 0.1, 0.3, 0.5), (30, 0.1, 0.2, 0.5, 1.0), (120, 0.15, 0.3, 0.8, 1.5), (400, 0.2, 0.5, 1.2, 2.5),
            (1000, 0.3, 0.8, 2.0, 4.0), (2000, 0.5, 1.2, 3.0, 6.0), (4000, None, 2.0, 4.0, 8.0))


def general_like(length: float, limit: float, other: float) -> float | None:
    """The general tolerance of `other` in the class in which `length` has `limit`, all in mm; None when that is no class of ISO 2768-1.
    Within one range of lengths every class has a limit of its own."""
    here, there = (next((limits for up_to, *limits in _GENERAL if 0.5 <= v <= up_to + 1e-6), []) for v in (length, other))
    return next((new for old, new in zip(here, there) if old is not None and abs(old - limit) < 1e-4), None)
