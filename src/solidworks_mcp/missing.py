"""Faces that a skin lacks, worked out from the edges round the gap.

The edges round a missing face lie on it. When all of them lie in one plane, or on one cylinder, cone, sphere or torus that
the round edges among them belong to, the face is that surface, trimmed by the edges: a flat face with holes in it, half a
bore, a rounded edge. Two circles on one axis are the ends of a bore. SolidWorks' own import diagnosis closes each gap by
itself instead: a bore without a wall gets a lid on either end, and half a bore a bulge that is nearly right."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import cache, cached_property
from typing import Any, NamedTuple

from . import geometry as g
from .com import SW, mm
from .errors import SwError

ON = mm(0.005)  # m: how far an edge may be off a surface and still count as lying on it
_TRUE = mm(0.0005)  # m: how far a free-form curve may be off a circle and still be one
_MOST = 40  # edges of a gap that is still tried as two faces at once
_ROUND = 10  # circles on one axis that are paired in every possible way at once
_LEVEL = 1e-3  # how far a direction may lean out of a plane and still count as lying in it
_FINE = math.radians(3)  # between two points along an arc of an outline, close enough together to go straight from one to the next
_SMOOTH = 1.0  # degrees between the normals of two faces that still go on into each other
_NEARLY = 10.0  # degrees between a round face and a flat one that closes a small gap in it, at most: a gap within ON of a plane is that small
_APART = mm(0.1)  # m: how far the edges of a face may be off its surface or apart, at most: the widest gap that SolidWorks knits
_FLATTEST = 100.0  # m: an arc of a larger radius is a straight edge that is not exact, and SolidWorks holds nothing beyond 1000 m

Vec = list[float]


class Surface(NamedTuple):
    """An endless surface (m): a point of a plane and its normal; a point on the axis of a round one, its direction, and the radius
    there, with the slope of a cone and the tube radius of a torus as `size`."""

    kind: str
    point: Vec
    way: Vec
    radius: float = 0.0
    size: float = 0.0

    def off(self, p: Vec) -> float:
        """How far a point is from the surface."""
        d = _less(p, self.point)
        z = _dot(d, self.way)
        if self.kind == "plane":
            return abs(z)
        if self.kind == "sphere":
            return abs(math.hypot(*d) - self.radius)
        out = math.sqrt(max(0.0, _dot(d, d) - z * z))
        return abs(math.hypot(out - self.radius, z) - self.size) if self.kind == "torus" else abs(out - self.radius - z * self.size)

    def normal(self, p: Vec) -> Vec:
        """The direction square to the surface at a point on it."""
        if self.kind == "plane":
            return self.way
        d = _less(p, self.point)
        if self.kind == "sphere":
            return _unit(d)
        z = _dot(d, self.way)
        out = _unit([a - z * w for a, w in zip(d, self.way)])
        return _unit([a - self.radius * o for a, o in zip(d, out)]) if self.kind == "torus" else _unit([o - self.size * w for o, w in zip(out, self.way)])

    def holds(self, points: Iterable[Vec]) -> bool:
        return all(self.off(p) < ON for p in points)

    def same(self, other: Surface) -> bool:
        """Whether two planes, or two cylinders, are one."""
        return (self.kind == other.kind and abs(_dot(self.way, other.way)) > 1 - 1e-9 and abs(self.radius - other.radius) < ON
                and (self.off(other.point) < ON if self.kind == "plane" else math.dist(other.point, _foot(self, other.point)) < ON))


@dataclass(eq=False)
class Free:
    """The free-form surface of a face that is there: SolidWorks is asked for what the others work out themselves. Many a file gives a
    cylinder or a rounding as one."""

    asked: Any
    kind: str = "free"

    def normal(self, p: Vec) -> Vec:
        return list(self.asked.EvaluateAtPoint(*p) or (0.0, 0.0, 0.0))[:3]

    def holds(self, points: Iterable[Vec]) -> bool:
        return all((q := self.asked.GetClosestPointOn(*p)) is not None and math.dist(p, list(q)[:3]) < ON for p in points)


@dataclass(eq=False)
class Rim:
    """The edges round a gap, one after the other. What follows from them is kept: a perforated plate has hundreds of rims, and each
    is held against all the others."""

    body: str
    edges: list[Any]
    runs: list[list[Vec]]  # points along each edge, from end to end (m)
    arcs: list[Surface | None]  # for each edge that is round the cylinder that stands on it
    beside: list[Surface | Free | None]  # for each edge the surface of the face that it has
    past: Callable[[], Vec]  # the way in which that face would go on past the first edge: asked only of circles that may belong together

    @cached_property
    def points(self) -> list[Vec]:
        return [p for run in self.runs for p in run]

    @property
    def loop(self) -> list[Piece]:
        return [Piece(e, run[0], run[-1], arc, run[len(run) // 2]) for e, run, arc in zip(self.edges, self.runs, self.arcs)]

    @cached_property
    def outline(self) -> list[Vec]:
        """Points all the way round, close enough together to go straight from one to the next. `points` are too few for that: straight
        lines between those of a round edge cut off the holes close to it."""
        return [p for run, arc in zip(self.runs, self.arcs) for p in (bent(run) if arc is None else turn(arc, run[0], run[len(run) // 2], run[-1], _FINE))[:-1]]

    @cached_property
    def drawn(self) -> tuple[Vec, Vec, list[tuple[float, float]]]:
        """Of a flat one two directions square to each other in its plane, and the outline along them."""
        u = across(self.flat.way)
        v = _cross(self.flat.way, u)
        return u, v, [(_dot(p, u), _dot(p, v)) for p in self.outline]

    @cached_property
    def box(self) -> list[tuple[float, float]]:
        if (c := self.circle) is not None:
            return [(p - r, p + r) for p, r in ((p, c.radius * math.sqrt(max(0.0, 1 - w * w))) for p, w in zip(c.point, c.way))]
        return [(min(c), max(c)) for c in zip(*self.outline)]

    @cached_property
    def flat(self) -> Surface | None:
        """The plane that it lies in."""
        return plane(self.points)

    @cached_property
    def circle(self) -> Surface | None:
        """The circle that it is, as the cylinder that stands on it."""
        a = self.arcs[0]
        return a if a is not None and all(b is not None and math.dist(b.point, a.point) < ON and b.same(a) for b in self.arcs) else None

    @cached_property
    def lid(self) -> bool:
        """Whether it is the edge of flat faces in its own plane: a hole in a face, or the outline of one. Those planes are held against
        its points, for its own is as good as it is large: a millimetre across, points rounded in the file tilt it."""
        return self.flat is not None and all(b is not None and b.kind == "plane" and b.holds(self.points) for b in self.beside)

    @property
    def in_skin(self) -> bool:
        """Whether it is the edge of one face alone: a hole in it, such as the mouth of a keyway, or its outline."""
        return all(b is not None and b.holds(self.points) for b in self.beside)


class Piece(NamedTuple):
    """A piece of the outline of a missing face: an edge, or without one a straight line, run from one point to the other. A round one
    has the cylinder that stands on it, and the point halfway."""

    edge: Any
    start: Vec
    end: Vec
    arc: Surface | None = None
    middle: Vec | None = None


class Face(NamedTuple):
    """A missing face: its surface, the loops round it, the gaps they are from, whether the edges leave no doubt, and points on its
    outline when that is not the whole of the first gap."""

    surface: Surface
    loops: list[list[Piece]]
    rims: list[Rim]
    sure: bool = True
    around: list[Vec] | None = None

    @property
    def points(self) -> list[Vec]:
        return self.around or self.rims[0].points


def _dot(a: Vec, b: Vec) -> float:
    return sum(x * y for x, y in zip(a, b))


def _less(a: Vec, b: Vec) -> Vec:
    return [x - y for x, y in zip(a, b)]


def _cross(a: Vec, b: Vec) -> Vec:
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _unit(v: Vec) -> Vec:
    n = math.hypot(*v)
    return [c / n for c in v]


def _foot(axis: Surface, p: Vec) -> Vec:
    """The point of an axis next to p."""
    z = _dot(_less(p, axis.point), axis.way)
    return [a + z * w for a, w in zip(axis.point, axis.way)]


def across(way: Vec) -> Vec:
    """A direction square to a unit vector."""
    k = min(range(3), key=lambda i: abs(way[i]))
    return _unit([float(i == k) - way[k] * way[i] for i in range(3)])


def plane(points: list[Vec]) -> Surface | None:
    """The plane that points lie in; None when they are in no plane, or all on one line."""
    a = points[0]
    along = _less(max(points, key=lambda p: math.dist(p, a)), a)
    if math.hypot(*along) < ON:
        return None
    along = _unit(along)
    normal = max((_cross(along, _less(p, a)) for p in points), key=lambda v: math.hypot(*v))
    if math.hypot(*normal) < ON:
        return None
    found = Surface("plane", a, _unit(normal))
    return found if found.holds(points) else None


def _round(points: list[Vec], arcs: list[Surface | None]) -> tuple[Surface, bool] | None:
    """The cylinder, sphere, cone or torus on the axis of one of the arcs that holds all points, and whether it is the only one
    that does: through two circles at different heights goes a cone, but also a rounding."""
    arcs = [a for a in arcs if a is not None]
    for arc in arcs:
        if arc.holds(points):
            return arc, True
        ball = arc._replace(kind="sphere")
        if ball.holds(points):
            return ball, True
        z = [_dot(_less(p, arc.point), arc.way) for p in points]
        far = max(range(len(z)), key=lambda i: abs(z[i]))
        if abs(z[far]) < ON:
            continue
        slope = (math.dist(points[far], _foot(arc, points[far])) - arc.radius) / z[far]
        cone = arc._replace(kind="cone", size=slope)
        if cone.holds(points):
            return cone, any(ON < abs(v) < abs(z[far]) - ON for v in z)
        for tube in arcs:
            middle = _foot(arc, tube.point)
            ring = Surface("torus", middle, arc.way, math.dist(middle, tube.point), tube.radius)
            if ring.radius > ring.size and ring.holds(points):
                return ring, True
    return None


def surface(points: list[Vec], arcs: list[Surface | None]) -> tuple[Surface, bool] | None:
    """The one plane or round surface that holds all points."""
    return (flat, True) if (flat := plane(points)) is not None else _round(points, arcs)


def _inside(inner: Rim, outer: Rim) -> bool:
    a, b = inner.box, outer.box
    return all(q[0] - ON < p[0] and p[1] < q[1] + ON for p, q in zip(a, b)) and any(q[1] - q[0] > p[1] - p[0] + ON for p, q in zip(a, b))


def _within(inner: Rim, outer: Rim) -> bool:
    """Whether a rim lies inside another one in the same plane, and not just beside it in a notch."""
    if not _inside(inner, outer):
        return False
    if (circle := outer.circle) is not None:
        return 2 * sum(math.dist(p, circle.point) < circle.radius for p in inner.points) > len(inner.points)
    u, v, ring = outer.drawn
    at = [(_dot(p, u), _dot(p, v)) for p in inner.points]
    low, high = (f(y for _, y in at) for f in (min, max))
    level = [(p, q) for p, q in zip(ring, ring[1:] + ring[:1]) if (p[1] > low or q[1] > low) and (p[1] <= high or q[1] <= high)]  # few are, and a plate has hundreds of holes
    crossed = lambda x, y: sum((b > y) != (d > y) and x < a + (y - b) * (c - a) / (d - b) for (a, b), (c, d) in level) % 2  # noqa: E731
    return 2 * sum(crossed(x, y) for x, y in at) > len(at)


def _walls(rims: list[Rim]) -> list[Face]:
    """The round walls that are missing: bores, bosses, chamfers and countersinks, each between two circles on one axis."""
    left = [(r, c) for r in rims if (c := r.circle) is not None and not _framed(r, c, rims)]
    out = []
    while left:
        axis = left[0][1]._replace(radius=0.0)
        on = [(r, c) for r, c in left if c._replace(radius=0.0).same(axis)]
        left = [x for x in left if not any(x[0] is r for r, _ in on)]
        on.sort(key=lambda x: _dot(_less(x[1].point, axis.point), axis.way))
        out += [_wall(a, b, rims, abs(a[1].radius - b[1].radius) < ON and (a[0].lid or b[0].lid)) for a, b in _pairs(on, axis) if math.dist(a[1].point, b[1].point) > ON]
    return out


def _framed(rim: Rim, circle: Surface, rims: list[Rim]) -> bool:
    """Whether a circle is a hole in a missing flat face, which another gap in its plane goes round."""
    if rim.lid or rim.flat is None:
        return False
    round_it = (o for o in rims if o is not rim and _inside(rim, o) and not o.lid and o.flat is not None and o.flat.holds(rim.points))
    return any(o.circle is None or math.dist(o.circle.point, circle.point) > ON for o in round_it)


def _pairs(on: list[tuple[Rim, Surface]], axis: Surface) -> list[tuple]:
    """Which circles on one axis, sorted along it, a missing face joins. As many as can be, first of all those in a flat face, which
    nothing flat can close, and in all with the shortest way between them: a shaft without its chamfers is no pin between its ends.
    Two in one plane are the rims of a flat ring."""
    at = [(_dot(_less(c.point, axis.point), axis.way), c.radius) for _, c in on]
    flat = [r.lid for r, _ in on]

    @cache
    def on_up(k: int) -> float:  # whether the face there would go on up or down
        return _dot(on[k][0].past(), axis.way)

    def fits(i: int, j: int) -> bool:
        if at[j][0] - at[i][0] < ON:
            return not (flat[i] and flat[j])
        return not (on_up(i) < -_LEVEL and on_up(j) > _LEVEL)  # what is there lies between them: two ends that lack their caps

    @cache
    def best(left: tuple[int, ...]) -> tuple[int, int, float, tuple]:
        if not left:
            return 0, 0, 0.0, ()
        i, rest = left[0], left[1:]
        ways = [best(rest)]
        for j in rest:
            if fits(i, j):
                flats, pairs, near, chosen = best(tuple(k for k in rest if k != j))
                ways.append((flats + flat[i] + flat[j], pairs + 1, near - math.dist(at[i], at[j]), ((i, j), *chosen)))
        return max(ways)

    out, left = [], tuple(range(len(on)))
    while left:  # a long row, such as the holes through a stack of plates, a stretch at a time
        i, j = next(iter(best(left[:_ROUND])[3]), (left[0], None))
        if j is not None:
            out.append((on[i], on[j]))
        left = tuple(k for k in left if k > i and k != j)
    return out


def _wall(a: tuple[Rim, Surface], b: tuple[Rim, Surface], rims: list[Rim], sure: bool) -> Face:
    """The wall between two circles, with the holes in it."""
    height = _dot(_less(b[1].point, a[1].point), a[1].way)
    rise = b[1].radius - a[1].radius
    wall = a[1] if abs(rise) < ON else a[1]._replace(kind="cone", size=rise / height)
    between = lambda p: -ON < _dot(_less(p, a[1].point), a[1].way) * math.copysign(1, height) < abs(height) + ON  # noqa: E731
    holes = [r for r in rims if r is not a[0] and r is not b[0] and r.circle is None and wall.holds(r.points) and all(map(between, r.points))]
    return Face(wall, [r.loop for r in (a[0], b[0], *holes)], [a[0], b[0], *holes], sure, a[0].points + b[0].points)


def _flats(rims: list[Rim]) -> list[Face]:
    """The missing flat faces: in each plane the outermost gaps, with those just inside them as holes. A gap whose edges all belong to
    faces in its plane is a hole in them, and no face is missing for it. A single circle may as well have had a dome or the tip of a
    drilled hole on it, and a small gap in a large round face is as good as flat: what is missing there are the walls of a hole."""
    left = [(r, r.flat) for r in rims if r.flat is not None]
    out = []
    while left:
        flat = max(left, key=lambda x: math.dist(*zip(*x[0].box)))[1]  # the plane of the largest is the most exact, and all inside it are held against that
        in_it = [r for r, _ in left if flat.holds(r.points)]
        left = [x for x in left if not any(x[0] is r for r in in_it)]
        depth = [sum(_within(r, o) for o in in_it) for r in in_it]
        for r, d in zip(in_it, depth):
            holes = [h for h, e in zip(in_it, depth) if e == d + 1 and _within(h, r)]
            if d % 2 == 0 and not all(x.lid for x in (r, *holes)):
                sure = bool(holes) or r.circle is None and not (r.in_skin and _smooth(r, flat, _NEARLY) is not None)
                out.append(Face(flat, [x.loop for x in (r, *holes)], [r, *holes], sure))
    return out


def _two(rim: Rim) -> list[Face]:
    """Two missing faces that meet in a straight edge, which is missing with them: the one way to part the rim into two pieces that lie
    on a surface each, together with the line between their ends. One that is flush with all its neighbours is no face that is missing,
    but the mouth of a pocket that breaks out through an edge of the part, or the foot of a boss there."""
    n, ways, loop = len(rim.edges), [], rim.loop
    if n > _MOST:
        return []
    for i in range(n):
        for j in range(i + 1, n):
            one, other = list(range(i, j)), [*range(j, n), *range(i)]
            start, end = rim.runs[i][0], rim.runs[j][0]
            line = [start, [(a + b) / 2 for a, b in zip(start, end)], end]
            found = []
            for part, a, b in ((one, end, start), (other, start, end)):
                points = [p for k in part for p in rim.runs[k]] + line
                s = surface(points, [rim.arcs[k] for k in part])
                if s is None or not s[1]:
                    break
                found.append(Face(s[0], [[*(loop[k] for k in part), Piece(None, a, b)]], [rim], True, points))
            if len(found) == 2 and not found[0].surface.same(found[1].surface):
                flush = any(all((b := rim.beside[k]) is not None and b.holds(f.points) for k in part) for part, f in zip((one, other), found))
                ways.append([f._replace(sure=not flush) for f in found])
    return ways[0] if len(ways) == 1 else []


def _smooth(rim: Rim, s: Surface, bend: float = _SMOOTH) -> int | None:
    """The first edge past which the face that is there goes on smoothly into a surface. On a ball or a ring that tells on which side of
    the rim the missing face lies."""
    middles = (run[len(run) // 2] for run in rim.runs)
    return next((k for k, (b, p) in enumerate(zip(rim.beside, middles)) if b is not None and abs(_dot(b.normal(p), s.normal(p))) > math.cos(math.radians(bend))), None)


def faces(rims: list[Rim]) -> tuple[list[Face], list[Rim]]:
    """The missing faces that the edges round the gaps give away, and the gaps that they do not."""
    out = _walls(rims)
    left = lambda: [r for r in rims if not any(r is u for f in out for u in f.rims)]  # noqa: E731
    out += _flats(left())
    for r in left():
        if any(r is u for f in out for u in f.rims) or r.flat is not None:
            continue
        if (s := _round(r.points, r.arcs)) is not None:
            holes = [h for h in left() if h is not r and _inside(h, r) and s[0].holds(h.points)]
            one_piece = s[0].kind not in ("sphere", "torus") or _smooth(r, s[0]) is not None
            out.append(Face(s[0], [x.loop for x in (r, *holes)], [r, *holes], s[1] and one_piece and not r.in_skin))
        else:
            out += _two(r)
    return out, left()


# ------------------------------------------------------------------------------------------ in SolidWorks


def chain(runs: list[list[Vec]], near: float) -> list[tuple[int, bool]]:
    """The order of edges round a gap, each with whether it is run backwards; [] when they do not go round."""
    order, end = [(0, False)], runs[0][-1]
    left = list(range(1, len(runs)))
    while left:
        k, back = min(((k, back) for k in left for back in (False, True)), key=lambda x: math.dist(runs[x[0]][-1 if x[1] else 0], end))
        if math.dist(runs[k][-1 if back else 0], end) > near:
            return []
        order.append((k, back))
        end = runs[k][0 if back else -1]
        left.remove(k)
    return order if math.dist(end, runs[0][0]) <= near else []


def _run(edge: Any) -> tuple[list[Vec], Surface | None]:
    """Points along an edge (m), its ends among them, and for a round one the cylinder that stands on it."""
    prm = SW.cast(edge.GetCurveParams3(), "ICurveParamData")
    start, end = g.edge_ends(edge, prm)
    curve = SW.cast(edge.GetCurve(), "ICurve")
    if curve.IsLine():
        return [start, [(a + b) / 2 for a, b in zip(start, end)], end], None
    u0, u1 = prm.UMinValue, prm.UMaxValue
    at = lambda k: list(edge.GetClosestPointOn(*list(edge.Evaluate2(u0 + (u1 - u0) * k / 8, 0))[:3]))[:3]  # noqa: E731
    if curve.IsCircle():
        c = list(curve.CircleParams)
        arc = Surface("cylinder", c[:3], c[3:6], c[6])
        return turn(arc, start, at(4), end), arc  # worked out here, because each answer of SolidWorks takes its time
    between = [at(k) for k in range(1, 8)]
    if math.dist(between[0], start) > math.dist(between[-1], start) and math.dist(start, end) > 1e-9:
        between.reverse()
    run = [start, *between, end]
    return run, circle_through(run)


def turn(circle: Surface, start: Vec, middle: Vec, end: Vec, fine: float = 0.0) -> list[Vec]:
    """Nine points along an arc from one end through a point of it to the other, or all the way round when the two are one; `fine`: as
    many as keep that angle between them."""
    u = _unit(_less(start, circle.point))
    v = _cross(circle.way, u)
    angle = lambda p: math.atan2(_dot(d := _less(p, circle.point), v), _dot(d, u)) % math.tau  # noqa: E731
    whole = angle(end) if math.dist(start, end) > 1e-9 else math.tau
    if angle(middle) > whole:
        whole -= math.tau
    steps = math.ceil(abs(whole) / fine) if fine else 8
    angles = [whole * k / steps for k in range(1, steps)]
    return [start, *([c + circle.radius * (math.cos(t) * a + math.sin(t) * b) for c, a, b in zip(circle.point, u, v)] for t in angles), end]


def bent(run: list[Vec]) -> list[Vec]:
    """Points along a free-form edge with three more between each two, on the curves through them that run at each in the direction from
    the one before to the one after."""
    if len(run) < 4:
        return run  # a straight one
    if math.dist(run[0], run[-1]) < 1e-9:
        before, after = run[-2], run[1]
    else:
        before, after = ([2 * a - b for a, b in zip(run[i], run[k])] for i, k in ((0, 1), (-1, -2)))
    on = [before, *run, after]
    weights = [((-t + 2 * t * t - t ** 3) / 2, (2 - 5 * t * t + 3 * t ** 3) / 2, (t + 4 * t * t - 3 * t ** 3) / 2, (t ** 3 - t * t) / 2) for t in (0.0, 0.25, 0.5, 0.75)]
    return [*([_dot(w, c) for c in zip(*on[k:k + 4])] for k in range(len(run) - 1) for w in weights), run[-1]]


def circle_through(points: list[Vec]) -> Surface | None:
    """The circle that all points of an edge lie on, as the cylinder that stands on it. In skins that are not closed SolidWorks makes
    free-form curves of the circles of the file. It goes through the two ends, unless they (nearly) meet: SolidWorks draws no arc between
    points that are 0.00001 mm off its circle."""
    last = len(points) - 1
    open_ = math.dist(points[0], points[-1]) > math.dist(points[0], points[last // 2]) / 4
    a, b, c = (points[k] for k in ((0, last // 2, last) if open_ else (0, last // 3, 2 * last // 3)))
    u, v = _less(b, a), _less(c, a)
    n = _cross(u, v)
    if (size := _dot(n, n)) < ON ** 4:
        return None
    middle = [p + (_dot(v, v) * x + _dot(u, u) * y) / (2 * size) for p, x, y in zip(a, _cross(n, u), _cross(v, n))]
    found = Surface("cylinder", middle, _unit(n), math.dist(a, middle))
    return found if found.radius < _FLATTEST and all(abs(math.dist(p, middle) - found.radius) < _TRUE and abs(_dot(_less(p, middle), found.way)) < _TRUE for p in points) else None


def _face(edge: Any) -> Any:
    """The one face that an edge has."""
    face = next((f for f in edge.GetTwoAdjacentFaces2() or () if f is not None), None)
    return None if face is None else SW.cast(face, "IFace2")


def _onward(edge: Any, run: list[Vec]) -> tuple[Vec, Vec]:
    """The middle of an edge, and the direction in which its face would go on past it there. `run`: points along the edge. What the curve
    of the edge answers is no use: for half a circle that runs against it that can be a point of the other half."""
    from .tools_surface import _way_on

    k = len(run) // 2
    return _way_on(_face(edge), run[k], _unit(_less(run[k + 1], run[k - 1])))


def _beside(edge: Any, run: list[Vec]) -> Surface | Free | None:
    """The surface of the one face that an edge has."""
    face = _face(edge)
    s = None if face is None else SW.cast(face.GetSurface(), "ISurface")
    if s is None:
        return None
    if s.IsPlane():
        p = list(s.PlaneParams)
        return Surface("plane", p[3:6], p[:3])
    if s.IsCylinder():
        p = list(s.CylinderParams)
        return Surface("cylinder", p[:3], p[3:6], p[6])
    if s.IsCone():
        p = list(s.ConeParams)
        ways = [Surface("cone", p[:3], p[3:6], p[6], slope) for slope in (-math.tan(p[7]), math.tan(p[7]))]
        return min(ways, key=lambda c: max(map(c.off, run)))  # the edge tells whether it opens along its axis or against it
    if s.IsSphere():
        p = list(s.SphereParams)
        return Surface("sphere", p[:3], [0.0, 0.0, 1.0], p[3])
    if s.IsTorus():
        p = list(s.TorusParams)
        return Surface("torus", p[:3], p[3:6], p[6], p[7])
    return Free(s)


def rim(body: str, edges: list[Any], near: float) -> Rim:
    """The edges round a gap in their order, described. `near` (m) is how far ends that meet may be apart."""
    runs, arcs = map(list, zip(*map(_run, edges)))
    beside = [_beside(e, run) for e, run in zip(edges, runs)]
    order = chain(runs, near) or [(k, False) for k in range(len(edges))]
    return Rim(body, [edges[k] for k, _ in order], [runs[k][::-1] if back else runs[k] for k, back in order], *([x[k] for k, _ in order] for x in (arcs, beside)),
               lambda: _onward(edges[0], runs[0])[1])


def _array(kind: int, values: list[Any]) -> Any:
    import pythoncom
    from win32com.client import VARIANT

    return VARIANT(pythoncom.VT_ARRAY | kind, values)


def doubles(values: Iterable[float]) -> Any:
    import pythoncom

    return _array(pythoncom.VT_R8, [float(v) for v in values])


def turning(piece: Piece, back: bool) -> Vec:
    """The direction round which a round piece turns the right way, from its start through its middle or back."""
    c = piece.arc
    sign = _dot(_cross(_less(piece.start, c.point), _less(piece.middle, c.point)), c.way) if math.dist(piece.start, piece.end) > 1e-9 else 1.0
    return [-w for w in c.way] if (sign < 0) != back else c.way


def _drawn(curve: Any) -> Any:
    if curve is None:
        raise SwError("SolidWorks could not draw an edge of a missing face")
    return SW.cast(curve, "ICurve")


def _curve(modeler: Any, piece: Piece, back: bool) -> Any:
    """A piece of an outline as a curve between its ends, run from one to the other or back."""
    start, end = (piece.end, piece.start) if back else (piece.start, piece.end)
    if piece.edge is None:
        return _drawn(_drawn(modeler.CreateLine(doubles(start), doubles(_unit(_less(end, start))))).CreateTrimmedCurve2(*start, *end))
    if piece.arc is not None:
        arc = modeler.CreateArc(doubles(piece.arc.point), doubles(turning(piece, back)), piece.arc.radius, doubles(start), doubles(end))
        if arc is not None:  # or the edge itself will do
            return _drawn(_drawn(arc).CreateTrimmedCurve2(*start, *end)) if math.dist(start, end) > 1e-9 else _drawn(arc)
    curve = _drawn(SW.cast(piece.edge.GetCurve(), "ICurve").Copy())
    if curve.Identity() == SW.C.SPCURVE_TYPE:  # drawn in the coordinates of the face that is there, which only that one can be trimmed with
        curve = _drawn(curve.MakeBsplineCurve2())
    prm = SW.cast(piece.edge.GetCurveParams3(), "ICurveParamData")
    start, end = list(prm.StartPoint)[:3], list(prm.EndPoint)[:3]
    if math.dist(start, end) > 1e-9:
        curve = _drawn(curve.CreateTrimmedCurve2(*start, *end))
        back ^= math.dist(start, piece.start) > math.dist(end, piece.start)
    return _drawn(curve.ReverseCurve()) if back else curve


def endless(s: Surface) -> Any:
    """The surface itself, without edges."""
    modeler = SW.cast(SW.app.GetModeler(), "IModeler")
    way = s.way if s.kind != "cone" or s.size > 0 else [-c for c in s.way]  # a cone opens along its axis
    at, along, side = doubles(s.point), doubles(way), doubles(across(way))
    if s.kind == "plane":
        made = modeler.CreatePlanarSurface2(at, along, side)
    elif s.kind == "sphere":
        made = modeler.CreateSphericalSurface2(at, along, side, s.radius)
    elif s.kind == "torus":
        made = modeler.CreateToroidalSurface(at, along, side, s.radius, s.size)
    elif s.kind == "cone":
        made = modeler.CreateConicalSurface2(at, along, side, s.radius, math.atan(abs(s.size)))
    else:
        made = modeler.CreateCylindricalSurface2(at, along, side, s.radius)
    return SW.cast(made, "ISurface")


def _trimmed(face: Face, back: bool) -> Any:
    """The surface of a face between its edges, or None. The copy of a free-form edge, such as the rim of a cross hole, only comes near the
    surface: what SolidWorks refuses as it is, it is asked for once more with a tolerance."""
    import pythoncom

    modeler = SW.cast(SW.app.GetModeler(), "IModeler")
    for tolerance in (None, _APART):
        curves: list[Any] = []
        for loop in face.loops:
            way = loop[::-1] if back else loop
            curves += ([None] if curves else []) + [_curve(modeler, piece, back)._oleobj_ for piece in way]  # None parts the loops
        surface, edges = endless(face.surface), _array(pythoncom.VT_DISPATCH, curves)
        made = surface.CreateTrimmedSheet4(edges, True) if tolerance is None else surface.CreateTrimmedSheet5(edges, True, tolerance)
        if made is not None:
            return SW.cast(made, "IBody2")
    return None


def sheet(face: Face) -> Any:
    """A temporary body of the missing face alone. On a ball or a ring the outline has a piece of the surface on either side of it, and
    the way it is run says which one is meant: the one into which a neighbour goes on smoothly, or the smaller one where none does."""
    from .tools_surface import _STEP, _on, _to

    made = [_trimmed(face, back) for back in ((False, True) if face.surface.kind in ("sphere", "torus") else (False,))]
    made = [b for b in made if b is not None]
    if face.surface.kind in ("sphere", "torus") and (k := _smooth(round_it := face.rims[0], face.surface)) is not None:
        ahead, back = (_on(*_onward(round_it.edges[k], round_it.runs[k]), step) for step in (_STEP, -_STEP))
        off = lambda b, p: min(_to(f, p) for f in SW.cast_all(b.GetFaces(), "IFace2"))  # noqa: E731
        made = [b for b in made if off(b, ahead) < off(b, back)]  # also when SolidWorks made only one of them
    if not made:
        raise SwError("SolidWorks could not make a missing face")
    return min(made, key=lambda b: sum(f.GetArea() for f in SW.cast_all(b.GetFaces(), "IFace2")))
