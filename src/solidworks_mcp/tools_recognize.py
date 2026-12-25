"""Holes, pockets, slots and bosses read from the faces of a body, so that a part from a STEP file, which has no
features, can be asked the same questions as one that was modelled here.

`holes` and `outlines` work on plain faces and edges in mm; what reads those from SolidWorks is at the end."""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import Field

from . import geometry as g
from .com import SW, mm, to_mm
from .errors import SwError
from .registry import READ_ONLY, tool
from .tools_select import _doubles, numbers

Vec = list[float]

TOL = 0.005  # mm: files from other systems are not exact, and no feature is this small
SQUARE = 1e-5  # sine of the angle by which two directions may differ and still count as parallel
FULL = 2 * math.pi - 0.02
# A wall that goes round less than this is a fillet, a pocket corner or the end of a slot (half a turn), not a hole.
MOST = math.radians(190)
# An opening cone narrower than this many hole diameters is taken for a broken edge, not for the seat of a screw head
# (ISO 10642 heads are twice as wide as their clearance holes).
HEAD = 1.4


def _dot(a: Iterable[float], b: Iterable[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _sub(a: Vec, b: Vec) -> Vec:
    return [x - y for x, y in zip(a, b)]


def _along(p: Vec, a: Vec, t: float) -> Vec:
    return [x + y * t for x, y in zip(p, a)]


def _unit(v: Vec) -> Vec:
    n = math.sqrt(_dot(v, v))
    return [x / n for x in v] if n > 1e-12 else list(v)


def _cross(a: Vec, b: Vec) -> Vec:
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _off_axis(q: Vec, p: Vec, a: Vec) -> Vec:
    """The way from the axis (through p along a) to q, square to the axis."""
    d = _sub(q, p)
    return _sub(d, [c * _dot(d, a) for c in a])


def _parallel(a: Vec, b: Vec) -> bool:
    return math.hypot(*_cross(a, b)) < SQUARE


# ---------------------------------------------------------------------------------------------- what is looked at


@dataclass
class Face:
    kind: str  # plane, cylinder, cone, sphere, torus or freeform
    point: Vec = field(default_factory=list)  # on the plane or the axis, or the centre of a sphere or torus
    axis: Vec = field(default_factory=list)  # outward normal of a plane, else the axis
    concave: bool = False  # the material is outside: the wall of a hole, not of a shaft
    radius: float = 0.0  # cylinder, sphere; that of a cone at `point`; the large one of a torus
    minor: float = 0.0  # of a torus
    slope: float = 0.0  # cone: how much the radius grows for each mm along the axis
    span: float = 0.0  # how far round its axis a concave wall goes, rad
    ends: tuple[tuple[float, float], ...] = ()  # of a concave wall: (place along the axis from `point`, radius) at both ends
    edges: list[Any] = field(default_factory=list)
    inner: list[list[Any]] = field(default_factory=list)  # planes: the edges round every opening or island in the face
    body: int = 0
    obj: Any = None

    def normal(self, q: Vec) -> Vec | None:
        """The outward normal at a point of the face."""
        if self.kind == "plane":
            return self.axis
        if self.kind == "sphere":
            n = _sub(q, self.point)
        elif self.kind in ("cylinder", "cone", "torus"):
            n = _unit(_off_axis(q, self.point, self.axis))
            if self.kind == "cone":
                n = _along(n, self.axis, -self.slope)
            elif self.kind == "torus":
                n = _sub(q, _along(self.point, n, self.radius))
        else:
            return None
        return _unit([-c for c in n] if self.concave else n)

    def above(self, q: Vec) -> float:
        """How far a point lies out of the material by this face alone, whether or not the face reaches so far."""
        if self.kind == "plane":
            return _dot(_sub(q, self.point), self.axis)
        if self.kind == "sphere":
            d = math.dist(q, self.point) - self.radius
        elif self.kind in ("cylinder", "cone", "torus"):
            far, along = math.hypot(*_off_axis(q, self.point, self.axis)), _dot(_sub(q, self.point), self.axis)
            d = math.hypot(far - self.radius, along) - self.minor if self.kind == "torus" else far - self.radius - self.slope * along
        else:
            return 0.0
        return -d if self.concave else d

    def crossing(self, p: Vec, a: Vec, near: float) -> float | None:
        """Where the line from p along a goes through the surface: the place nearest to `near`, None if it does not."""
        if self.kind == "plane":
            slant = _dot(a, self.axis)
            return _dot(_sub(self.point, p), self.axis) / slant if abs(slant) > 1e-6 else None
        radius, grows = self.radius, 0.0  # of the surface where the line begins, and for each mm along the line
        if self.kind in ("cylinder", "cone"):
            w, v = _off_axis(p, self.point, self.axis), _off_axis(a, [0.0] * 3, self.axis)
            radius += self.slope * _dot(_sub(p, self.point), self.axis)
            grows = self.slope * _dot(a, self.axis)
        elif self.kind == "sphere":
            w, v = _sub(p, self.point), a
        else:
            return None
        aa, half, c = _dot(v, v) - grows**2, _dot(w, v) - radius * grows, _dot(w, w) - radius**2
        if abs(aa) < 1e-9 or half * half < aa * c:
            return None
        root = math.sqrt(half * half - aa * c)
        # a cone goes on beyond its tip, but no face does
        return min((t for t in ((-half - root) / aa, (-half + root) / aa) if radius + grows * t >= 0), key=lambda t: abs(t - near), default=None)


@dataclass
class Edge:
    kind: str  # line, circle or other
    start: Vec
    end: Vec
    faces: list[int] = field(default_factory=list)  # the two faces that meet here
    read: Callable[[], dict] | None = None  # gives what follows, for the few edges where it is needed
    info: dict | None = None  # as geometry.edge_info gives it: center, axis, radius, mid; `points` of what is no line or circle

    @property
    def more(self) -> dict:
        if self.info is None:
            self.info = self.read() if self.read else {}
        return self.info

    def _arc(self) -> tuple[Vec, Vec, Vec, float]:
        """A circle as its centre, the ways from there to its start and to a quarter turn on, and how far round it goes (rad)."""
        i = self.more
        c, x = i["center"], _sub(self.start, i["center"])
        y = _cross(i["axis"], x)
        turn = lambda q: math.atan2(_dot(_sub(q, c), y), _dot(_sub(q, c), x)) % (2 * math.pi)
        whole = math.dist(self.start, self.end) < 1e-6
        to, over = 2 * math.pi if whole else turn(self.end), 0.0 if whole else turn(i["mid"])
        return c, x, y, to - 2 * math.pi if over > to else to  # below 0 when it runs the other way round

    def points(self) -> list[Vec]:
        """Points along the edge, one after the other."""
        if self.kind == "line":
            return [self.start, self.end]
        if self.kind != "circle":
            return self.more.get("points") or [self.start, self.more.get("mid", self.end), self.end]
        c, x, y, to = self._arc()
        return [[c[k] + x[k] * math.cos(t) + y[k] * math.sin(t) for k in range(3)] for t in (to * n / 72 for n in range(73))]

    def reach(self, d: Vec) -> tuple[float, float]:
        """From where to where the edge goes in a direction."""
        if self.kind != "circle":
            at = [_dot(q, d) for q in self.points()]
        else:  # exact: between two points of a circle its side can lie a little farther out
            c, x, y, to = self._arc()
            side = math.atan2(_dot(y, d), _dot(x, d))
            turns = [0.0, to] + [t for n in range(-2, 3) if min(0.0, to) <= (t := side + n * math.pi) <= max(0.0, to)]
            at = [_dot(c, d) + _dot(x, d) * math.cos(t) + _dot(y, d) * math.sin(t) for t in turns]
        return min(at), max(at)


# ---------------------------------------------------------------------------------------------- holes


@dataclass
class _Part:
    """A stretch of a hole with one bore or one cone."""

    cone: bool
    ends: list[list[float]]  # [place along the axis, radius] at both ends, the lower first
    pieces: list[tuple[float, float, float]]  # (from, to, angle) of the faces it is made of
    faces: list[int]

    def radius(self, t: float) -> float:
        (t0, r0), (t1, r1) = self.ends
        return r0 + (r1 - r0) * (t - t0) / (t1 - t0) if self.cone and t1 - t0 > 1e-9 else r0

    def goes_round(self) -> float:
        """How far round the axis the wall reaches where it reaches farthest."""
        cuts = sorted({t for a, b, _ in self.pieces for t in (a, b)})
        return max((sum(s for a, b, s in self.pieces if a <= m <= b) for m in ((x + y) / 2 for x, y in itertools.pairwise(cuts))), default=0.0)


@dataclass
class _End:
    t: float
    open: bool
    how: str = "flat"  # flat, rounded (a corner fillet, or a rounded edge at an opening), ball, curved or unknown
    fillet: float = 0.0  # its radius, or that of the ball
    faces: list[int] = field(default_factory=list)


def _coaxial(f: Face, p: Vec, a: Vec) -> bool:
    # Written out, as it is asked for every pair of round faces in a part.
    x, y, z = f.point[0] - p[0], f.point[1] - p[1], f.point[2] - p[2]
    t = x * a[0] + y * a[1] + z * a[2]
    return (x - t * a[0]) ** 2 + (y - t * a[1]) ** 2 + (z - t * a[2]) ** 2 < TOL**2 and (f.kind == "sphere" or _parallel(f.axis, a))


def _square(f: Face, a: Vec) -> bool:
    """A flat face square to the axis."""
    return f.kind == "plane" and _parallel(f.axis, a)


def _round_corner(j: int, faces: list[Face], beside: list[set[int]], p: Vec, a: Vec) -> set[int]:
    """The faces that face j meets, also those behind a fillet round the axis."""
    return beside[j] | {k for n in beside[j] if faces[n].kind == "torus" and _coaxial(faces[n], p, a) for k in beside[n]}


def _section(i: int, faces: list[Face], edges: dict[Any, Edge], alone: bool = False) -> dict[int, list[Vec]]:
    """A cut square to the axis of round wall i at half its height: the faces that go round the opening there (or this wall
    alone), each meeting the next one in a straight edge, with the ways from the axis to those edges."""
    p, a = faces[i].point, faces[i].axis
    half = sum(t for t, _ in faces[i].ends) / 2
    out: dict[int, list[Vec]] = {}
    todo = [i]
    while todo:
        if (j := todo.pop()) in out:
            continue
        out[j] = []
        for e in (edges[k] for k in faces[j].edges):
            lo, hi = (_dot(_sub(q, p), a) for q in (e.start, e.end))
            if e.kind == "line" and (lo < half) != (hi < half):
                out[j].append(_off_axis(_along(e.start, _sub(e.end, e.start), (half - lo) / (hi - lo)), p, a))
                todo += [] if alone else e.faces
    return out


def _nearest(cut: dict[int, list[Vec]], leave: Iterable[int], faces: list[Face], edges: dict[Any, Edge], p: Vec, a: Vec) -> tuple[float, bool]:
    """How near the faces of a cut come to the axis, and whether the axis lies on the open side of the nearest one."""
    best, on_open_side = math.inf, True
    wall = faces[min(leave)]
    rim = edges[next((k for k in wall.edges if edges[k].kind != "line"), wall.edges[0])].points()
    half = sum(_dot(_sub(_along(wall.point, wall.axis, t), p), a) for t, _ in wall.ends) / 2
    on_wall = _along(_along(p, a, half), _off_axis(rim[len(rim) // 2], p, a), 1.0)
    for j in cut.keys() - set(leave):
        f, at = faces[j], cut[j]
        if f.kind == "plane":
            run = _cross(a, f.axis)
            at = sorted(at, key=lambda c, run=run: _dot(c, run))
            pieces = list(zip(at[::2], at[1::2]))
        elif _coaxial(f, p, a) or f.concave and f.above(on_wall) < 0:
            # A hole that breaks through this wall takes material away and brings none nearer, though its edges at other
            # heights can run through the middle of this one.
            pieces = list(zip(at, at))
        else:
            pieces = [pair for k in f.edges if edges[k].kind != "line" for pair in itertools.pairwise(_off_axis(q, p, a) for q in edges[k].points())]
        for u, v in pieces:
            way = _sub(v, u)
            c = _along(u, way, min(max(-_dot(u, way) / _dot(way, way), 0.0), 1.0) if _dot(way, way) > 1e-12 else 0.0)
            if math.hypot(*c) < best - 1e-9:
                n = f.normal([x + y for x, y in zip(p, c)])
                best, on_open_side = math.hypot(*c), n is None or _dot(n, c) < 0
    return best, on_open_side


def _wall_radius(f: Face, t: float | None = None) -> float:
    """The radius of a round wall at a place on its axis; at half its height when none is given."""
    (t0, r0), (t1, r1) = f.ends
    return (r0 + r1) / 2 if t is None or abs(t1 - t0) < 1e-9 else r0 + (r1 - r0) * (t - t0) / (t1 - t0)


def _one_bore(i: int, faces: list[Face], edges: dict[Any, Edge], known: dict[int, dict]) -> dict[int, list[Vec]]:
    """The parts of one cylinder or cone that keyways or splines have cut into arcs, with the ways to their ends as in
    _section. What lies between them must be cut out of the wall: the outer walls of several slots on one circle lie on
    one cylinder too, but there the material between them comes nearer to the axis. `known` keeps the answers: a ring with
    teeth has hundreds of such arcs."""
    if i in known:
        return known[i]
    f = faces[i]
    level = lambda j: sum(_dot(_along(faces[j].point, faces[j].axis, t), f.axis) for t, _ in faces[j].ends) / 2

    def same(o: Face) -> bool:
        if not o.concave or o.kind != f.kind or o.body != f.body or not _coaxial(o, f.point, f.axis):
            return False
        return all(abs(_wall_radius(o, _dot(_sub(_along(f.point, f.axis, t), o.point), o.axis)) - r) < TOL for t, r in f.ends)

    if f.span < FULL and (others := {j for j, o in enumerate(faces) if j != i and same(o)}):
        cut = _section(i, faces, edges)
        arcs = {j: at for j, at in cut.items() if j == i or j in others}
        together = len(arcs) > 1 and _nearest(cut, arcs, faces, edges, f.point, f.axis)[0] > _wall_radius(f) - TOL
        known.update({j: arcs if together else {j: at} for j, at in arcs.items() if abs(level(j) - level(i)) < TOL})
    else:
        known[i] = _section(i, faces, edges, alone=True)
    return known[i]


def _widest_gap(i: int, faces: list[Face], edges: dict[Any, Edge], known: dict[int, dict]) -> float:
    """The widest opening between the arcs of a round wall, rad."""
    arcs = _one_bore(i, faces, edges, known)
    if any(len(at) != 2 for at in arcs.values()):
        return 2 * math.pi
    x = _unit(arcs[i][0])
    y = _cross(faces[i].axis, x)
    placed = []
    for j, ends in arcs.items():
        u, v = (math.atan2(_dot(c, y), _dot(c, x)) for c in ends)
        placed.append((u if abs((v - u) % (2 * math.pi) - faces[j].span) < 0.01 else v, faces[j].span))
    placed.sort()
    return max((after - start - span + 0.01) % (2 * math.pi) - 0.01 for (start, span), (after, _) in zip(placed, placed[1:] + placed[:1]))


def _hole_walls(i: int, faces: list[Face], edges: dict[Any, Edge], beside: list[set[int]], known: dict[int, dict]) -> set[int]:
    """All round walls of the hole that wall i belongs to: those it meets, those that keyways part from it, and those behind
    a step square to the axis, also when a fillet lies in the corner. Two walls on the same side of a plane, such as a
    bore and the ring groove round it, are two features."""
    p, a = faces[i].point, faces[i].axis
    wall = lambda j: faces[j].kind in ("cylinder", "cone") and faces[j].concave and _coaxial(faces[j], p, a)
    place = lambda j: sum(_dot(_sub(_along(faces[j].point, faces[j].axis, t), p), a) for t, _ in faces[j].ends) / 2
    out, todo = {i}, [i]
    behind: dict[int, list[tuple[int, float]]] = {}  # the walls at a flat face, with their places
    while todo:
        j = todo.pop()
        near = _round_corner(j, faces, beside, p, a)
        found = {k for k in near if wall(k)} | _one_bore(j, faces, edges, known).keys()
        for s in near:
            if _square(faces[s], a):
                if s not in behind:
                    behind[s] = [(k, place(k)) for k in _round_corner(s, faces, beside, p, a) if wall(k)]
                step = _dot(_sub(faces[s].point, p), a)
                found |= {k for k, at in behind[s] if (at - step) * (place(j) - step) < 0}
        todo += found - out
        out |= found
    return out


def _parts(walls: set[int], faces: list[Face], p: Vec, a: Vec) -> list[_Part]:
    """The walls put together: halves and other pieces of one cylinder or cone are one part, lowest first."""
    out: list[_Part] = []
    for i in sorted(walls):
        f = faces[i]
        ends = sorted([_dot(_sub(_along(f.point, f.axis, t), p), a), r] for t, r in f.ends)
        new = _Part(f.kind == "cone", ends, [(ends[0][0], ends[1][0], f.span)], [i])
        for old in [o for o in out if o.cone == new.cone]:
            lo, hi = max(old.ends[0][0], ends[0][0]), min(old.ends[1][0], ends[1][0])
            if lo - hi < TOL and all(abs(old.radius(t) - r) < TOL for t, r in ends) and all(abs(new.radius(t) - r) < TOL for t, r in old.ends):
                out.remove(old)
                new = _Part(new.cone, [min(old.ends[0], new.ends[0]), max(old.ends[1], new.ends[1])], old.pieces + new.pieces, old.faces + new.faces)
        out.append(new)
    return sorted(out, key=lambda s: s.ends[0][0] + s.ends[1][0])


def _rims(walls: set[int], faces: list[Face], edges: dict[Any, Edge], p: Vec, a: Vec) -> list[tuple[list[float], list[int], Vec, tuple[float, float]]]:
    """The closed lines where a hole meets other faces: (places on the axis, the likeliest first; those faces; a point of the
    line; from where to where it runs along the axis). On a curved or slanted face the place is where the axis goes through
    that face; where two faces meet, that must not lie outside the other one."""
    # Straight edges run along the wall (the sides of a keyway), so they are not part of a rim.
    free = [e for k in {k for i in walls for k in faces[i].edges} if (e := edges[k]).kind != "line" and any(j not in walls for j in e.faces)]
    chains, out = [], []
    while free:
        chain = [free.pop()]
        for c in chain:  # grows while it is walked
            touching = [e for e in free if any(math.dist(x, y) < TOL for x in (c.start, c.end) for y in (e.start, e.end))]
            chain += touching
            free = [e for e in free if not any(e is x for x in touching)]
        chains.append(chain)
    for chain in chains:
        across = sorted({j for e in chain for j in e.faces if j not in walls})
        # the axis goes through a round face twice, and the ends of a curve can lie half way between the two places
        middle = [_dot(_sub(q, p), a) for e in chain for q in (e.points() if e.kind == "other" and any(faces[j].kind != "plane" for j in across) else (e.start, e.end))]
        middle = (min(middle) + max(middle)) / 2
        crossed = {j: t for j in across if (t := faces[j].crossing(p, a, middle)) is not None}
        places = [t for j, t in crossed.items() if all(faces[k].above(_along(p, a, t)) < TOL for k in across if k != j)] or list(crossed.values())
        # its ends tell which of two lines is farther out; with more of them, where the curves between go counts as well
        along = [_dot(_sub(q, p), a) for e in chain for q in (e.points() if e.kind == "other" and len(chains) > 2 else (e.start, e.end))]
        out.append((sorted(places, key=lambda t: abs(t - middle)) or [middle], across, chain[0].start, (min(along), max(along))))
    return out


def _end(parts: list[_Part], rims: list, faces: list[Face], beside: list[set[int]], p: Vec, a: Vec, sign: int) -> _End | None:
    """How a hole ends in the direction sign * a. Material lies there when the face it runs into looks back at it."""
    t, r = max((e for s in parts for e in s.ends), key=lambda e: sign * e[0])
    if r < TOL:
        return _End(t, False, "point")
    if not rims:
        return None
    # The line that lies farthest out is the end. The mouth of an inclined hole in the side of a bore is a line as well,
    # and the axis can go through the surface of that hole far beyond the end of the bore.
    places, across, at, along = max(rims, key=lambda m: max(sign * v for v in m[3]))
    farthest = max(sign * v for v in along)
    t = max(places, key=lambda v: sign * v)  # at the top of a plate, not at the hole across this one that goes through there
    looks = lambda n: _dot(n, a) * sign
    level = lambda j: _dot(_sub(faces[j].point, p), a)
    # Another hole can cut into the same line, so what closes the end is looked for among all the faces there.
    corner = [j for j in across if faces[j].kind == "torus" and _coaxial(faces[j], p, a)]
    if corner:  # a fillet: what counts is the face behind it
        first = faces[corner[0]]
        after = {j for i in corner for j in beside[i]}
        if behind := sorted(j for j in after if _square(faces[j], a)):
            return _End(level(behind[0]), looks(faces[behind[0]].axis) > 0, "rounded", first.minor, behind)
        if dish := [j for j in after if faces[j].kind == "sphere" and faces[j].concave and _coaxial(faces[j], p, a)]:
            across = dish
        elif first.concave:  # the round bottom of a groove, when there is a wall on its other side too
            groove = any(not faces[j].concave and faces[j].kind in ("cylinder", "cone") and _coaxial(faces[j], p, a) for j in after)
            return _End(_dot(_sub(first.point, p), a) + sign * first.minor if groove else t, False, "rounded", first.minor, corner)
    if dish := [j for j in across if faces[j].kind == "sphere" and faces[j].concave and _coaxial(faces[j], p, a)]:
        first = faces[dish[0]]
        return _End(_dot(_sub(first.point, p), a) + sign * first.radius, False, "ball", first.radius, dish)
    if floor := [j for j in across if _square(faces[j], a) and looks(faces[j].axis) < 0 and abs(sign * level(j) - farthest) < TOL]:
        return _End(level(floor[0]), False, "flat", 0.0, floor)
    normals = [n for j in across if (n := faces[j].normal(at)) is not None]
    if not normals:
        return _End(t, True, "unknown", 0.0, across)
    flat = all(faces[j].kind == "plane" and _parallel(faces[j].axis, a) for j in across)
    return _End(t, any(looks(n) > -SQUARE for n in normals), "flat" if flat else "curved", 0.0, across)


def holes(faces: list[Face], edges: dict[Any, Edge]) -> tuple[list[dict], list[dict]]:
    """Every round hole, described from its opening, and what could not be described: {why, face, faces}. `faces` of a hole
    are its walls, `own` those with its steps, rounded edges and floor."""
    beside = [{j for k in f.edges for j in edges[k].faces if j != i} for i, f in enumerate(faces)]
    done: set[int] = set()
    known: dict[int, dict] = {}
    found, skipped = [], []
    for i, f in enumerate(faces):
        if i in done or not f.concave or f.kind not in ("cylinder", "cone"):
            continue
        walls = _hole_walls(i, faces, edges, beside, known)
        done |= walls
        p, a = f.point, f.axis
        parts = _parts(walls, faces, p, a)
        widest = max(parts, key=_Part.goes_round)
        if widest.goes_round() < MOST and _widest_gap(widest.faces[0], faces, edges, known) > 2 * math.pi - MOST:
            continue
        inside = _inside(parts, faces, edges)
        if inside == 0:  # the outer wall of a slot that runs round in an arc: its middle is material
            continue
        rims = _rims(walls, faces, edges, p, a)
        ends = {s: _end(parts, rims, faces, beside, p, a, s) for s in (-1, 1)}
        if None in ends.values() or abs(ends[1].t - ends[-1].t) < 1e-6:
            skipped.append({"why": "a round wall whose ends could not be made out", "face": i, "faces": sorted(walls)})
            continue
        own = _own(walls, parts, ends, faces, beside, p, a)
        if not any(e.open for e in ends.values()):
            skipped.append({"why": "a cavity inside the body, closed at both ends", "face": i, "faces": sorted(own)})
            continue
        row = _described(parts, ends, p, a, faces)
        if inside is not None:
            row["nearest_wall"] = inside
            _note(row, "Its wall is no full circle, and something flat or curved reaches into it (a D-shaped hole): `nearest_wall` is how near that comes to the axis.")
        core, rise = _core(own, ends, faces, edges, beside, p, a)
        if core and rise > -TOL:  # its floor goes round something that stands in the middle
            row.update(kind="ring_groove", inner_diameter=2 * max(faces[j].radius for j in core if faces[j].kind == "cylinder"))
            if rise > TOL:
                _note(row, f"What stands in its middle rises {_short(rise)} mm above the opening.")
            else:
                walls |= core
        found.append(row | {"faces": sorted(walls), "own": sorted(own | walls), "body": f.body})
    return found, skipped


def _short(v: float) -> str:
    return f"{v:.3f}".rstrip("0").rstrip(".")


def _note(row: dict, text: str) -> None:
    row["note"] = f"{row['note']} {text}" if "note" in row else text


def _inside(parts: list[_Part], faces: list[Face], edges: dict[Any, Edge]) -> float | None:
    """How near to the axis something reaches into the circle of a wall that does not go all the way round: None when
    nothing does, 0 when the axis itself lies in the material."""
    out = []
    for s in parts:
        if s.goes_round() < FULL:
            f = faces[s.faces[0]]
            near, axis_is_free = _nearest(_section(s.faces[0], faces, edges), s.faces, faces, edges, f.point, f.axis)
            if near < _wall_radius(f) - TOL:
                out.append(near if axis_is_free and near > TOL else 0.0)
    return min(out, default=None)


def _own(walls: set[int], parts: list[_Part], ends: dict[int, _End], faces: list[Face], beside: list[set[int]], p: Vec, a: Vec) -> set[int]:
    """All faces of a hole: its walls, the rounded edges and steps between them, and the floor."""
    near = {j for w in walls for j in _round_corner(w, faces, beside, p, a)} - walls
    around = {j for e in ends.values() if e.open for j in e.faces}
    out = walls | {j for e in ends.values() if not e.open for j in e.faces} | {j for j in near if faces[j].kind in ("torus", "sphere") and _coaxial(faces[j], p, a)}
    for s in near - around:
        if _square(faces[s], a) and sum(not _round_corner(s, faces, beside, p, a).isdisjoint(part.faces) for part in parts) > 1:
            out.add(s)
    return out


def _core(own: set[int], ends: dict[int, _End], faces: list[Face], edges: dict[Any, Edge], beside: list[set[int]], p: Vec, a: Vec) -> tuple[set[int], float]:
    """The round wall in the middle of a ring groove, with the fillet at its foot and the broken edge at its top, and how
    far it stands above the opening of the groove, which can be a step in a wider hole (below 0: it stays under it)."""
    down = next((s for s, e in ends.items() if not e.open and e.how in ("flat", "rounded")), None)
    if down is None:
        return set(), 0.0
    centred = lambda js, concave, *kinds: {j for j in js if faces[j].kind in kinds and faces[j].concave == concave and _coaxial(faces[j], p, a)}
    next_to = lambda js: {n for j in js for n in beside[j]}
    floor = set(ends[down].faces)
    foot = centred(floor | next_to(floor), True, "torus")
    core = centred(next_to(floor | foot), False, "cylinder")
    if not core:
        return core, 0.0
    core |= centred(next_to(core), False, "cylinder", "cone", "torus") | (foot & next_to(core))
    if ends[-down].how == "curved":  # the edges in a curved face lie at no one height
        return core, 0.0
    top = max(-down * _dot(_sub(q, p), a) for c in core for k in faces[c].edges for q in (edges[k].start, edges[k].end))
    steps = [_dot(_sub(faces[j].point, p), a) for j in own - floor if _square(faces[j], a)]
    rises = [top + down * t for t in (ends[-down].t, *steps)]
    return core, 0.0 if any(abs(r) < TOL for r in rises) else max(rises)


def _described(parts: list[_Part], ends: dict[int, _End], p: Vec, a: Vec, faces: list[Face]) -> dict:
    """The sizes of one hole as a machinist would give them, seen from its opening."""
    wide = {s: (parts[-1] if s > 0 else parts[0]).radius(ends[s].t) for s in ends}

    def rank(s: int) -> tuple:  # the wider opening; for a plain through hole the one outside a tube, or the upper one, as it would be drilled
        down = [-s * c for c in a]
        in_a_bore = any(faces[j].concave and faces[j].kind in ("cylinder", "cone", "sphere") for j in ends[s].faces)
        return ends[s].open, round(wide[s], 2), not in_a_bore, -max(down, key=abs)

    top = max(ends, key=rank)
    start, bottom = ends[top], ends[-top]
    into = [-top * c for c in a]
    # each stretch as [diameter at its upper end, at its lower end, from, to, its angle when it is a cone, face, how far round]
    seen = []
    for s in parts if top < 0 else parts[::-1]:
        (t0, r0), (t1, r1) = s.ends if top < 0 else s.ends[::-1]
        angle = 2 * math.degrees(math.atan2(abs(r1 - r0), abs(t1 - t0))) if s.cone else 0.0
        seen.append([2 * r0, 2 * r1, abs(t0 - start.t) if (t0 - start.t) * -top > 0 else 0.0, (t1 - start.t) * -top, angle, s.faces[0], s.goes_round()])
    if not seen[0][4]:
        seen[0][2] = 0.0  # it begins at the face, also where that is curved or slanted
    out: dict[str, Any] = {"kind": "plain", "at": _along(p, a, start.t), "direction": into, "through": bottom.open}
    if bottom.how == "point" and len(seen) > 1:
        out["bottom"] = f"{seen.pop()[4]:.0f} deg point"
    elif not bottom.open:
        out["bottom"] = bottom.how
        if bottom.how == "ball":  # the full diameter ends where the ball begins
            out["ball_radius"] = bottom.fillet
        elif not seen[-1][4]:
            seen[-1][3] = abs(bottom.t - start.t)
        if bottom.how == "rounded" and bottom.fillet:
            out["corner_radius"] = bottom.fillet
    elif not seen[-1][4]:
        seen[-1][3] = abs(bottom.t - start.t)
    if start.fillet:
        out["edge_radius"] = start.fillet
    edge_break = lambda c, bore: c[4] and not bore[4] and max(c[0], c[1]) < HEAD * bore[0]
    if len(seen) > 1 and edge_break(seen[0], seen[1]) and seen[0][0] > seen[0][1]:
        out["chamfer"] = {"diameter": seen[0][0], "angle": seen[0][4]}
        seen.pop(0)
    if len(seen) > 1 and bottom.open and edge_break(seen[-1], seen[-2]) and seen[-1][1] > seen[-1][0]:
        out["far_chamfer"] = {"diameter": seen[-1][1], "angle": seen[-1][4]}
        seen.pop()
    bores = [s for s in seen if not s[4]]
    main = min((bores or seen)[::-1], key=lambda s: round(min(s[0], s[1]), 2))  # the deepest one of the narrowest
    out["diameter"] = min(main[0], main[1])
    out["depth"] = main[3]
    shape = ["cone" if s[4] else "bore" for s in seen]
    if shape == ["cone"]:
        out.update(kind="tapered", head_diameter=max(main[0], main[1]), head_angle=main[4])
    elif shape == ["bore", "bore"] and seen[0][0] > seen[1][0]:
        out.update(kind="counterbore", head_diameter=seen[0][0], head_depth=seen[1][2])
    elif shape == ["cone", "bore"] and seen[0][0] > seen[0][1]:
        out.update(kind="countersink", head_diameter=seen[0][0], head_angle=seen[0][4])
    elif len(seen) > 1:
        out.update(kind="stepped", steps=[{"diameter": s[0] if abs(s[0] - s[1]) < 1e-3 else [s[0], s[1]], "from": s[2], "to": s[3]} for s in seen])
    if main[6] < FULL:
        out["wall_deg"] = math.degrees(main[6])
    if "unknown" in (start.how, bottom.how):
        out["note"] = "It ends at a freeform face: its depth there is read at the edge, and that it is open is assumed."
    out["face"] = main[5]
    return out


# nominal size: the ISO 273 clearance holes fine, medium and coarse, and the drill for the coarse thread
_SCREWS = {
    "M2": (2.2, 2.4, 2.6, 1.6), "M2.5": (2.7, 2.9, 3.1, 2.05), "M3": (3.2, 3.4, 3.6, 2.5), "M4": (4.3, 4.5, 4.8, 3.3), "M5": (5.3, 5.5, 5.8, 4.2),
    "M6": (6.4, 6.6, 7.0, 5.0), "M8": (8.4, 9.0, 10.0, 6.8), "M10": (10.5, 11.0, 12.0, 8.5), "M12": (13.0, 13.5, 14.5, 10.2),
    "M16": (17.0, 17.5, 18.5, 14.0), "M20": (21.0, 22.0, 24.0, 17.5),
}


def fits(diameter: float) -> list[str]:
    """The metric screws a hole of this diameter is a usual hole for."""
    return [f"{size} {use}" for size, sizes in _SCREWS.items()
            for use, d in zip(("clearance, close", "clearance, normal", "clearance, loose", "tap drill"), sizes) if abs(d - diameter) < 0.03]


def bolt_circle(points: list[Vec]) -> dict | None:
    """The circle on which at least three holes lie evenly spaced."""
    n = len(points)
    if n < 3:
        return None
    centre = [sum(p[k] for p in points) / n for k in range(3)]
    radii = [math.dist(p, centre) for p in points]
    chord = 2 * radii[0] * math.sin(math.pi / n)
    even = sum(abs(math.dist(p, q) - chord) < 2 * TOL for p, q in itertools.combinations(points, 2))
    if max(radii) - min(radii) > TOL or radii[0] < TOL or even < n:
        return None
    return {"diameter": 2 * radii[0], "centre": centre}


def _alike(a: Any, b: Any) -> bool:
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_alike(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_alike(x, y) for x, y in zip(a, b))
    if isinstance(a, float) and isinstance(b, float):
        return abs(a - b) < TOL
    return a == b


def grouped(found: list[dict]) -> list[dict]:
    """Holes of one size and direction that open at one level of one body, as one entry with all their positions."""
    out: list[dict] = []
    for h in found:
        size = {k: v for k, v in h.items() if k not in ("at", "face", "faces", "own", "direction")}
        level = _dot(h["at"], h["direction"])
        for o in out:
            if _parallel(o["direction"], h["direction"]) and _dot(o["direction"], h["direction"]) > 0 and abs(o["level"] - level) < TOL and _alike(o["size"], size):
                o["holes"].append(h)
                break
        else:
            out.append({"size": size, "direction": h["direction"], "level": level, "holes": [h]})
    return sorted(out, key=lambda o: (-len(o["holes"]), o["size"]["diameter"]))


# ---------------------------------------------------------------------------------------------- pockets, slots and bosses


def _beyond(start: Iterable[int], stop: set[int], faces: list[Face], edges: dict[Any, Edge], goal: int | None = None) -> set[int]:
    """The faces that follow on from `start`, from edge to edge, without going through those in `stop`; all of them, or
    those met until `goal` was reached."""
    out = set(start)
    todo = list(out)
    while todo and goal not in out:
        more = {j for k in faces[todo.pop()].edges for j in edges[k].faces} - out - stop
        out |= more
        todo += more
    return out


def _groups(some: set[int], faces: list[Face], edges: dict[Any, Edge]) -> list[list[int]]:
    """Faces sorted into groups that hang together."""
    out, left = [], set(some)
    while left:
        group = {left.pop()}
        todo = list(group)
        while todo:
            more = {j for k in faces[todo.pop()].edges for j in edges[k].faces} & left
            left -= more
            group |= more
            todo += more
        out.append(sorted(group))
    return sorted(out)


def outlines(faces: list[Face], edges: dict[Any, Edge], in_holes: set[int]) -> tuple[list[dict], list[dict], list[dict]]:
    """What stands on a flat face or is sunk into it: (pockets, bosses, what could not be told: {why, face, faces}). Every
    opening or island in the face is followed to the faces behind it, as far as the next opening in a flat face. `in_holes`
    are the faces that belong to round holes: an outline that shows nothing else is left out. `faces` of a pocket or boss
    are all it is made of, `odd` those of them, in groups, that its sizes do not describe."""
    borders = {k for f in faces for loop in f.inner for k in loop}
    found: dict[bool, list[tuple[tuple, dict]]] = {True: [], False: []}  # the bosses and the pockets, with which view of one is the better
    skipped = []
    into: dict[int, dict] = {}
    for i, f in enumerate(faces):
        n = f.axis
        zero = _dot(f.point, n)
        height = lambda q, n=n, zero=zero: _dot(q, n) - zero
        for loop in f.inner:
            walls = {j for k in loop for j in edges[k].faces if j != i}
            if walls <= in_holes:
                continue
            shape = _outline([edges[k] for k in loop], n)
            inside = lambda q, box=shape["box"], x=shape["x"], y=shape["y"]: all(
                lo - TOL <= _dot(q, d) <= hi + TOL for d, (lo, hi) in zip((x, y), box))
            region, todo, away = set(walls), list(walls), set()
            while todo:
                for k in faces[todo.pop()].edges:
                    if k in loop:
                        continue
                    for j in edges[k].faces:
                        if j == i or j in region:
                            continue
                        if k in borders or not all(inside(q) for m in faces[j].edges for q in (edges[m].start, edges[m].end)):
                            # the far side of the part, unless it is a floor or top with a feature of its own in it
                            if not any(k in own for r in region for own in faces[r].inner):
                                away.add(j)
                            continue
                        region.add(j)
                        todo.append(j)
            measured = region - in_holes or region  # a relief hole in a corner can be deeper than the pocket
            heights = [v - zero for k in {k for j in measured for k in faces[j].edges} for v in _heights(edges[k], faces, n)]
            heights += [height(_along(faces[j].point, n, s * faces[j].radius)) for j in measured if faces[j].kind == "sphere" for s in (-1, 1)
                        if (s < 0) == faces[j].concave]
            heights += [height(_along(faces[j].point, faces[j].axis, t)) for j in measured if faces[j].kind == "cone" for t, r in faces[j].ends if r < TOL]  # a drill point
            lo, hi = min(heights), max(heights)
            if lo < -TOL and hi > TOL:
                skipped.append({"why": "part of what lies behind this outline stands out of the face and part is sunk into it", "face": min(walls), "faces": sorted(region)})
                continue
            if hi - lo < TOL:
                skipped.append({"why": "nothing deep or high enough to measure behind this outline", "face": min(walls), "faces": sorted(region)})
                continue
            up = hi > TOL
            far = hi if up else lo
            flat = {j: height(faces[j].point) for j in region if _square(faces[j], n) and _dot(faces[j].axis, n) > 0}
            ends = [j for j, h in flat.items() if abs(h - far) < TOL]
            row = {k: v for k, v in shape.items() if k not in ("box", "x", "y")}
            row.update({"height" if up else "depth": abs(far), "direction": n if up else [-c for c in n], "rim_face": i,
                        "end_face": ends[0] if ends else None, "faces": sorted(region)})
            odd = _odd(up, walls, measured, flat, n, faces, edges, into)
            row["odd"] = _groups(odd, faces, edges)
            levels = sorted({round(abs(h), 3) for j, h in flat.items() if j in measured and j not in odd or j in ends})
            if any(abs(v - abs(far)) > TOL for v in levels):
                row["levels"] = levels
            seen_from_inside = False
            behind = set() if up else _beyond(away, region, faces, edges, goal=i)
            # where it widens there is a ceiling, though some of its walls can go on below that
            wider = 0.0 if up else abs(max((h for j in away if _square(faces[j], n) and _dot(faces[j].axis, n) < 0 and (h := height(faces[j].point)) > lo + TOL), default=0.0))
            if not up:
                row["through"] = not ends and i in behind
            if up and away:
                _note(row, "It goes on beyond its outline (a flange or another body part on top): the height is that of the part inside.")
            elif away and i not in behind:  # nothing leads back to the outside: a chamber
                there, here = ([height(q) for j in js for k in faces[j].edges for q in (edges[k].start, edges[k].end)] for js in (behind, _beyond({i}, region, faces, edges)))
                seen_from_inside = max(there) - min(there) > max(here) - min(here)
                row["depth"] = wider or row["depth"]
                _note(row, "This is the way out of a closed chamber, seen from inside it." if seen_from_inside else
                      f"Behind this opening it widens into a closed chamber that goes down to {_short(-min(there))} mm: size and depth are those of the opening.")
            elif wider:
                _note(row, f"From {_short(wider)} mm down it is wider than its outline.")
            _besides(row, up, walls, measured, flat, bool(away), n, faces, edges)
            if odd:
                _note(row, f"{len(odd)} of its faces {'is' if len(odd) == 1 else 'are'} sloped, curved, undercut or cut into its side, which these sizes do not tell: see `skipped`.")
            if walls & in_holes:
                _note(row, "Part of its wall is round enough for a hole and is listed as one too (a keyway in a bore, a keyhole, relieved corners).")
            # What goes through shows in the face at its other end as well: seen from outside, then the wider side, then the upper one.
            rank = (not seen_from_inside, round(math.prod(row.get("size", [row.get("diameter", 0.0)])), 1), -max(row["direction"], key=abs))
            twin = next((t for t in found[up] if t[1]["faces"] == row["faces"]), None)
            if twin is None:
                found[up].append((rank, row))
            elif rank > twin[0]:
                found[up][found[up].index(twin)] = (rank, row)
    return [row for _, row in found[False]], [row for _, row in found[True]], skipped


def _heights(e: Edge, faces: list[Face], n: Vec) -> tuple[float, float]:
    """From where to where an edge goes along n. Most lie at one height, which is seen without reading more of them."""
    level = e.kind == "line" or any(_square(f, n) or (e.kind == "circle" and f.kind in ("cylinder", "cone") and _parallel(f.axis, n)) for f in (faces[j] for j in e.faces))
    return (_dot(e.start, n), _dot(e.end, n)) if level else e.reach(n)


def _straight(f: Face, n: Vec) -> bool:
    return abs(_dot(f.axis, n)) < SQUARE if f.kind == "plane" else f.kind == "cylinder" and _parallel(f.axis, n)


def _end_radii(up: bool, region: set[int], flat: dict[int, float], n: Vec, faces: list[Face], edges: dict[Any, Edge]) -> list[float]:
    """The radii of the fillets round the floors of a pocket or the tops of a boss."""
    at_end = {j for m in flat for k in faces[m].edges for j in edges[k].faces} & region
    return sorted({round(w.minor or w.radius, 3) for w in (faces[j] for j in at_end) if w.concave != up
                   and (w.kind == "cylinder" and abs(_dot(w.axis, n)) < SQUARE or w.kind == "torus" and _parallel(w.axis, n))})


def _odd(up: bool, walls: set[int], region: set[int], flat: dict[int, float], n: Vec, faces: list[Face], edges: dict[Any, Edge], into: dict[int, dict]) -> set[int]:
    """The faces of a pocket or boss that its outline, its levels and its fillets do not describe."""
    radii = _end_radii(up, region, flat, n, faces, edges)
    fillet = lambda w: w.kind in ("cylinder", "torus", "sphere") and w.concave != up and round(w.minor or w.radius, 3) in radii
    out = {j for j in region - walls - flat.keys() if not _straight(faces[j], n) and not fillet(faces[j])}
    if not all(_straight(faces[j], n) for j in walls):  # drafted, or with a fillet at the rim: then the other walls may slope too
        out = {j for j in out if faces[j].kind == "freeform" or (_dot(faces[j].axis, n) < -SQUARE if faces[j].kind == "plane" else faces[j].concave == up)}
    # In a boss what meets one of them in an inside corner is part of the same thing: the sides and the floor of a keyway.
    todo = list(out) if up else []
    while todo:
        j = todo.pop()
        for k in faces[j].edges:
            for m in set(edges[k].faces) & region - walls - out:
                if any(faces[x].kind == "plane" and _corner(x, y, k, faces, edges, into) for x, y in ((j, m), (m, j))):
                    out.add(m)
                    todo.append(m)
    if out:  # and what can only be reached across them
        out |= region - _beyond((walls | flat.keys()) - out, out, faces, edges)
    return out


def _besides(row: dict, up: bool, walls: set[int], region: set[int], flat: dict[int, float], open_: bool, n: Vec, faces: list[Face], edges: dict[Any, Edge]) -> None:
    """Say what a pocket or boss has besides straight walls and a flat end: fillets there, or shapes its sizes do not tell."""
    if radii := _end_radii(up, region, flat, n, faces, edges):
        row["top_radius" if up else "floor_radius"] = radii[0] if len(radii) == 1 else radii
    if not all(_straight(faces[j], n) for j in walls):
        round_walls = [faces[j].radius for j in region if faces[j].kind == "cylinder" and "diameter" in row and _coaxial(faces[j], row["centre"], n)]
        if round_walls:
            row["wall_diameter"] = 2 * (max if up else min)(round_walls)
        _note(row, "Its walls are rounded, chamfered or drafted at the rim: sizes are those of the outline in the rim face.")
    elif not flat and not open_:
        _note(row, f"It has no flat {'top' if up else 'floor'}: the {'height' if up else 'depth'} is that of its outermost edges.")


def _outline(loop: list[Edge], normal: Vec) -> dict:
    """The shape of a closed outline in a flat face, with its sizes, its middle, and a box round it along x and y."""
    lines, arcs = [e for e in loop if e.kind == "line"], [e for e in loop if e.kind == "circle"]
    if lines:
        longest = max(lines, key=lambda e: math.dist(e.start, e.end))
        x = _unit(_sub(longest.end, longest.start))
    else:
        x = _unit(_off_axis([1.0, 0.0, 0.0] if abs(normal[0]) < 0.9 else [0.0, 1.0, 0.0], [0.0] * 3, normal))
    y = _cross(normal, x)
    box = [(min(lo), max(hi)) for lo, hi in (zip(*(e.reach(d) for e in loop)) for d in (x, y))]
    level = _dot(loop[0].start, normal)
    at = lambda u, v: [u * x[k] + v * y[k] + level * normal[k] for k in range(3)]
    size = [hi - lo for lo, hi in box]
    centres: list[Vec] = []
    for e in arcs:
        if not any(math.dist(e.more["center"], c) < TOL for c in centres):
            centres.append(e.more["center"])
    radii = [e.more["radius"] for e in arcs]
    one_radius = bool(radii) and max(radii) - min(radii) < TOL
    out: dict[str, Any] = {"shape": "other", "size": size, "centre": at(*(sum(b) / 2 for b in box)), "along": x, "x": x, "y": y, "box": box}
    if len(arcs) + len(lines) < len(loop):
        return out
    # every side runs along the box round the outline, so that nothing is taken for a rectangle that has a notch in it
    on_box = lambda e, d, b: _parallel(_unit(_sub(e.end, e.start)), _cross(normal, d)) and any(abs(_dot(e.start, d) - s) < TOL for s in b)
    on_side = all(any(on_box(e, d, b) for d, b in zip((x, y), box)) for e in lines)
    if one_radius and not lines and len(centres) == 1:
        out.update(shape="circle", diameter=2 * radii[0], centre=centres[0])
        del out["size"], out["along"]
    elif one_radius and lines and on_side and len(centres) == 2 and abs(size[1] - 2 * radii[0]) < TOL and abs(size[0] - math.dist(*centres) - 2 * radii[0]) < TOL:
        out.update(shape="slot", centres=centres)
    elif lines and on_side and (not arcs or (one_radius and len(centres) == 4 and all(
            abs(abs(_dot(_sub(c, out["centre"]), d)) - s / 2 + radii[0]) < TOL for c in centres for d, s in zip((x, y), size)))):
        out.update(shape="rectangle", corner_radius=radii[0] if arcs else 0.0)
    return out


# ---------------------------------------------------------------------------------------------- the faces that are left


def _into(f: Face, edges: dict[Any, Edge]) -> dict[Any, tuple[Vec, Vec]]:
    """For every edge of a flat face a point on it, and the direction from there into the face, square to the edge."""
    inner = {k for loop in f.inner for k in loop}
    out = {}
    for loop, outside in [([k for k in f.edges if k not in inner], True), *((loop, False) for loop in f.inner)]:
        # put end to end, the edges run round the outline one way or the other, which the sign of its area tells
        left, order = list(loop), []
        while left:
            at = order[-1][1][-1] if order else edges[left[0]].start
            k, turned = min(((k, t) for k in left for t in (False, True)), key=lambda c, at=at: math.dist(at, edges[c[0]].end if c[1] else edges[c[0]].start))
            left.remove(k)
            line = edges[k].points()
            order.append((k, line[::-1] if turned else line))
        if not order:
            continue
        o = order[0][1][0]
        area = sum(_dot(f.axis, _cross(_sub(u, o), _sub(v, o))) for _, line in order for u, v in itertools.pairwise(line))
        for k, line in order:
            at = len(line) // 2
            way = _sub(line[at], line[at - 1])
            d = _unit(_cross(f.axis, way))
            out[k] = _along(line[at - 1], way, 0.5), d if (area > 0) == outside else [-c for c in d]
    return out


def _corner(i: int, j: int, k: Any, faces: list[Face], edges: dict[Any, Edge], into: dict[int, dict]) -> bool:
    """Whether flat face i meets face j in an inside corner at edge k. `into` keeps what was worked out for a face."""
    if i not in into:
        into[i] = _into(faces[i], edges)
    at, way = into[i][k]
    n = faces[j].normal(at)
    # a fillet in the corner goes on smoothly from the face
    return n is not None and ((up := _dot(way, n)) > 1e-3 or up > -1e-3 and faces[j].concave and _dot(n, faces[i].axis) > 0)


def _in_a_corner(i: int, faces: list[Face], edges: dict[Any, Edge], known: set[Any], into: dict[int, dict]) -> bool:
    """Whether an outward face of the body meets another one in an inside corner, or stands on it, elsewhere than in an edge
    that is `known` as the outline of a boss."""
    f = faces[i]
    if any(faces[x].kind == "plane" and _corner(x, y, k, faces, edges, into)
           for k in f.edges if k not in known for j in set(edges[k].faces) - {i} for x, y in ((i, j), (j, i))):
        return True
    if f.kind in ("cylinder", "cone"):  # round a round face there may be no flat one: a pin on a shaft
        ends = [(e, [_dot(_sub(q, f.point), f.axis) for q in (e.start, e.end)]) for e in (edges[k] for k in f.edges if k not in known)]
        lowest, highest = (pick([v for _, at in ends for v in at], default=0.0) for pick in (min, max))
        for e, at in ends:  # only its two ends: at an opening in its side the face goes on the other way
            up = min(at) < lowest + TOL, max(at) > highest - TOL
            for j in set(e.faces) - {i} if e.kind != "line" and any(up) else ():
                n = faces[j].normal(e.start)
                if n is not None and _dot(n, f.axis) * (1 if up[0] else -1) > 1e-3:
                    return True
    return False


def unexplained(faces: list[Face], edges: dict[Any, Edge], used: set[int], listed: set[int], bosses: list[dict]) -> list[dict]:
    """The faces that belong to no feature in `used` or `listed`, and are not simply the outside of the body either:
    {why, face, faces} for every group of them that hangs together."""
    rest = set(range(len(faces))) - used
    alone = rest - listed
    spots: dict[int, list[Vec]] = {}  # by body
    rounds: dict[int, list[tuple[Vec, float, Vec]]] = {}  # and how far its round edges can bulge: centre, radius, axis
    for e in edges.values():
        if here := [faces[j] for j in e.faces if j in rest]:
            spots.setdefault(here[0].body, []).extend((e.start, e.end))
            if e.kind == "circle" and (turned := next((f for f in here if f.kind in ("cylinder", "cone", "torus")), None)):
                off = _off_axis(e.start, turned.point, turned.axis)
                rounds.setdefault(here[0].body, []).append((_sub(e.start, off), math.hypot(*off), turned.axis))
    outermost: dict[tuple, float] = {}
    towards = lambda f, way=1: (f.body, *(round(way * c, 5) + 0.0 for c in f.axis))
    looking: dict[tuple, list[int]] = {}  # the flat faces by the way they look
    for i, f in enumerate(faces):
        if f.kind == "plane":
            looking.setdefault(towards(f), []).append(i)

    def faced(f: Face) -> bool:
        """Whether anything of the body can lie in front of a flat face, which is quicker to see than its corners."""
        if (key := towards(f)) not in outermost:
            outermost[key] = max([_dot(q, f.axis) for q in spots.get(f.body, [])]
                                 + [_dot(c, f.axis) + r * math.sqrt(max(0.0, 1 - _dot(a, f.axis) ** 2)) for c, r, a in rounds.get(f.body, [])], default=-math.inf)
        return outermost[key] > _dot(f.point, f.axis) + TOL

    def across(i: int) -> bool:
        """Whether another flat face looks back at this one over a gap, as at the mouth of a T-slot."""
        f = faces[i]
        if any(k in known for k in f.edges):  # the flange of a boss, which is told
            return False
        x = _unit(_off_axis([1.0, 0.0, 0.0] if abs(f.axis[0]) < 0.9 else [0.0, 1.0, 0.0], [0.0] * 3, f.axis))
        box = lambda j: [(min(lo), max(hi)) for lo, hi in (zip(*(edges[k].reach(d) for k in faces[j].edges)) for d in (x, _cross(f.axis, x)))]
        others = [box(j) for j in looking.get(towards(f, -1), ()) if _dot(_sub(faces[j].point, f.point), f.axis) > TOL]
        mine = box(i) if others else []
        return any(all(min(m[1], o[1]) - max(m[0], o[0]) > TOL for m, o in zip(mine, other)) for other in others)

    into: dict[int, dict] = {}
    raised = {j for b in bosses for j in b["faces"]}
    known = {k for i, f in enumerate(faces) for loop in f.inner if all(j in raised for k in loop for j in edges[k].faces if j != i) for k in loop}
    odd = {i for i in alone if faces[i].kind == "freeform" or faces[i].concave
           or (faces[i].kind != "plane" or faced(faces[i])) and (_in_a_corner(i, faces, edges, known, into) or faces[i].kind == "plane" and across(i))}
    out = []
    for group in _groups(odd, faces, edges):
        kinds = {faces[i].kind for i in group}
        if kinds == {"freeform"}:
            why = "free-form faces, whose shape cannot be measured"
        elif not any(faces[i].kind == "plane" or faces[i].concave for i in group):
            why = "something round that stands on a curved face; bosses are looked for on flat faces only"
        else:
            why = "a step, an open slot, a groove, an inside corner, or an opening in a curved face: only what has a closed outline in a flat face is measured"
        out.append({"why": why, "face": group[0], "faces": group})
    return out


# ---------------------------------------------------------------------------------------------- reading them from SolidWorks


def _read(bodies: list[Any], xf: g.Placement | None) -> tuple[list[Face], dict[Any, Edge]]:
    """Faces and edges of solid bodies, in mm and in the coordinates of the assembly when `xf` places a component."""
    C = SW.C
    kinds = {C.PLANE_TYPE: "plane", C.CYLINDER_TYPE: "cylinder", C.CONE_TYPE: "cone", C.SPHERE_TYPE: "sphere", C.TORUS_TYPE: "torus"}
    P = lambda v: [to_mm(c) for c in (xf.point(v) if xf else list(v)[:3])]
    V = lambda v: _unit(xf.direction(v) if xf else list(v)[:3])
    faces: list[Face] = []
    edges: dict[Any, Edge] = {}
    known: dict[Any, str] = {}

    def edge_of(e: Any, owner: int) -> Any:
        """The key of an edge, the same from both of its faces: its body, its ends and the stretch of its curve. Asking
        SolidWorks whether two edges are the same one would take a call for every pair."""
        curve = e.GetCurve()  # GetCurveParams2 answers only after this
        prm = e.GetCurveParams2()
        key = (faces[owner].body, *(round(v, 8) for v in prm[:8]))  # bodies that touch have edges in the same place
        if (kind := known.get(key)) != "line":
            curve = SW.cast(curve, "ICurve")
            kind = known[key] = kind or ("line" if curve.IsLine() else "circle" if curve.IsCircle() else "other")
            if kind != "line" and math.dist(prm[0:3], prm[3:6]) > 1e-9:  # two curves can run from one point to another
                key += tuple(round(v, 8) for v in curve.Evaluate2((prm[6] + prm[7]) / 2, 0)[:3])
        if key not in edges:
            a, b = P(prm[0:3]), P(prm[3:6])
            more = (lambda: g.edge_info(e, 0, xf)) if kind != "other" else lambda: {"points": [P(q) for q in _traced(e, curve, prm[0:3], prm[3:6])]}
            edges[key] = Edge(kind, a, b, read=more)
        edges[key].faces.append(owner)
        return key

    for n, body in enumerate(bodies):
        for f in SW.cast_all(body.GetFaces(), "IFace2"):
            s = SW.cast(f.GetSurface(), "ISurface")
            i, new = len(faces), Face(kinds.get(s.Identity(), "freeform"), body=n, obj=f)
            faces.append(new)
            if new.kind == "plane":
                new.axis, new.point = V(f.Normal), P(s.PlaneParams[3:6])
            elif new.kind != "freeform":
                prm = list(getattr(s, f"{new.kind.capitalize()}Params"))
                new.point, new.concave = P(prm[0:3]), bool(f.FaceInSurfaceSense())
                if new.kind == "sphere":
                    new.radius = to_mm(prm[3])
                else:
                    new.axis, new.radius = V(prm[3:6]), to_mm(prm[6])
                if new.kind == "torus":
                    new.minor = to_mm(prm[7])
                elif new.kind == "cone":
                    new.slope = -math.tan(prm[7])  # the axis SolidWorks gives points at the apex
                if new.concave and new.kind in ("cylinder", "cone"):
                    u0, u1, v0, v1 = f.GetUVBounds()
                    rim = [P(s.Evaluate((u0 + u1) / 2, v, 0, 0)) for v in (v0, v1)]
                    new.span = u1 - u0
                    new.ends = tuple(sorted((_dot(_sub(q, new.point), new.axis), math.hypot(*_off_axis(q, new.point, new.axis))) for q in rim))
            if new.kind == "plane":
                for loop in SW.cast_all(f.GetLoops(), "ILoop2"):
                    keys = [edge_of(e, i) for e in SW.cast_all(loop.GetEdges(), "IEdge")]
                    new.edges += keys
                    if keys and not loop.IsOuter():
                        new.inner.append(keys)
            else:
                new.edges = [edge_of(e, i) for e in SW.cast_all(f.GetEdges(), "IEdge")]
    return faces, edges


def _traced(e: Any, curve: Any, start: Any, end: Any) -> list[Vec]:
    """Points (m) along an edge that is neither a line nor an arc, close enough together to read its size from them. The
    curve under it goes on beyond the edge and can run the other way, so what SolidWorks returns is checked."""
    on = lambda p: (q := e.GetClosestPointOn(*p)) is not None and math.dist(p, list(q)[:3]) < 1e-6
    for a, b in ((start, end), (end, start)):
        t = list(curve.GetTessPts(1e-6, 1e-6, _doubles(list(a)), _doubles(list(b))) or ())
        points = [t[i:i + 3] for i in range(0, len(t) - 2, 3)]
        if len(points) > 2 and all(on(points[len(points) * n // 4]) for n in (1, 2, 3)):
            return points
    info = g.edge_info(e, 0)
    return [list(start)[:3], [mm(c) for c in info["mid"]], list(end)[:3]]


def _rounded(v: Any) -> Any:
    if isinstance(v, dict):
        return {k: _rounded(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_rounded(x) for x in v]
    return round(v, 3) + 0.0 if isinstance(v, float) else v


@tool(READ_ONLY)
def recognize_features(
    kinds: Annotated[list[Literal["holes", "pockets", "bosses"]] | None, Field(description="What to look for; default all three. Slots are pockets of shape 'slot'.")] = None,
    component: Annotated[str | None, Field(description="Assembly component name (e.g. 'Bracket-1'), needed in an assembly; positions are then in assembly coordinates.")] = None,
    near: Annotated[list[float] | None, Field(description="Sort by distance to this [x, y, z] point (mm); default is the largest group of holes first.")] = None,
    limit: Annotated[int, Field(ge=1, le=500, description="Most entries to return of each kind.")] = 50,
) -> dict:
    """Read holes, pockets, slots and bosses with their sizes from the geometry of any part, also an imported STEP or
    Parasolid file without features. Nothing is changed.
    Holes come in groups of one size, direction and level: kind (plain, counterbore, countersink, tapered, stepped,
    ring_groove), diameter, depth to the end of the full diameter (to the floor when the bottom is 'rounded' or 'curved'),
    through (open at both ends), direction (into the material), positions at the opening (as hole(positions=...) takes
    them), an even bolt_circle, wall_deg when the wall does not go all round, faces (one wall per hole, for delete_faces,
    move_faces and add_mate). `fits` are the metric screws a diameter is usual for, a guess: a STEP file does not say which
    holes are threaded. Pockets and bosses are those with a closed outline inside one flat face; `faces` are all their walls
    and floor or top, for delete_faces; `depth` is that of the deepest floor, `levels` those of all floors when there are
    several. Read `note` where there is one. `skipped` lists what is none of these, such as a slot or step open to the side,
    and what the sizes of a pocket or boss do not tell, such as its chamfer or a keyway in its side, with a face to look at
    and the reason. With all three kinds `face_counts` says how many faces belong to the features, are plain outside, or
    were not recognised: when the last is 0, nothing was left out."""
    want = set(kinds or ("holes", "pockets", "bosses"))
    if near is not None and len(near) != 3:
        raise SwError("near must be [x, y, z] in mm.")
    doc = SW.active()
    xf = g.placement(doc, component)
    bodies = g.bodies(doc, component)
    if not bodies:
        raise SwError(f"{component or doc.GetTitle()} has no visible solid body to read. An import that came in as surfaces can be closed with knit_surfaces(form_solid=true).")
    faces, edges = _read(bodies, xf)
    found, skipped = holes(faces, edges)
    names = [b.Name for b in bodies] if len(bodies) > 1 else None

    def ref(i: int) -> str:
        info = g.face_info(faces[i].obj, 0, xf)
        if (name := info.get("feature")) and name not in made_by:
            made_by.append(name)
        return f"face@{f'{component}/' if component else ''}{numbers(info['point'])}"

    def listed(rows: list[Any], away: Callable[[Any], float]) -> list[Any]:
        if near is not None:
            rows = sorted(rows, key=away)
        return rows[:limit]

    made_by: list[str] = []
    out: dict[str, Any] = {"component": component} if component else {}
    if "holes" in want:
        groups = grouped(found)
        out.update(hole_count=len(found), hole_groups=len(groups), holes=[])
        for o in listed(groups, lambda o: min(math.dist(near, h["at"]) for h in o["holes"])):
            made_by.clear()
            size, at = dict(o["size"]), [h["at"] for h in o["holes"]]
            body = size.pop("body")
            row = {"kind": size.pop("kind"), "count": len(at), "diameter": size.pop("diameter"), "depth": size.pop("depth"), "through": size.pop("through"),
                   **size, "direction": o["direction"], "positions": at}
            if circle := bolt_circle(at):
                row["bolt_circle"] = circle
            if usual := fits(row["diameter"]):
                row["fits"] = usual
            row["faces"] = [ref(h["face"]) for h in o["holes"]]
            if names:
                row["body"] = names[body]
            out["holes"].append(_rounded(row) | {"features": list(made_by)})
    if want & {"pockets", "bosses"}:
        in_holes = {j for h in found for j in h["own"]}
        sunk, raised, unclear = outlines(faces, edges, in_holes)
        skipped = (skipped if "holes" in want else []) + unclear
        if len(want) == 3:
            used = in_holes.union(*(r["faces"] for r in sunk + raised))
            skipped += unexplained(faces, edges, used, {j for s in skipped for j in s["faces"]}, raised)
            odd = {j for r in sunk + raised for group in r["odd"] for j in group}
            used -= odd
            left = len({j for s in skipped for j in s["faces"]} | odd - used)
            out["face_counts"] = {"all": len(faces), "in_features": len(used), "outside": len(faces) - len(used) - left, "not_recognised": left}
        for name, counted, rows, end in (("pockets", "pocket_count", sunk, "floor"), ("bosses", "boss_count", raised, "top")):
            if name not in want:
                continue
            out.update({counted: len(rows), name: []})
            skipped += [{"why": f"sloped, curved or undercut faces of the {counted.split('_')[0]} at {numbers(_rounded(r['centre']))}, or a cut in its side, which its sizes do not tell",
                         "face": group[0], "faces": group} for r in rows for group in r["odd"]]
            for r in listed(rows, lambda r: math.dist(near, r["centre"])):
                made_by.clear()
                inside = [ref(j) for j in r["faces"]]
                row = {k: v for k, v in r.items() if k not in ("rim_face", "end_face", "faces", "odd", "note")}
                if r["end_face"] is not None:
                    row[end] = inside[r["faces"].index(r["end_face"])]
                row = _rounded(row) | {"faces": inside, "features": list(made_by), "rim_face": ref(r["rim_face"])}
                if names:
                    row["body"] = names[faces[r["rim_face"]].body]
                out[name].append(row | ({"note": r["note"]} if "note" in r else {}))
    if skipped:
        out["skipped"] = [{"why": s["why"], "face": ref(s["face"]), "face_count": len(s["faces"])} for s in skipped[:20]]
        if len(skipped) > 20:
            out["skipped_count"] = len(skipped)
    if freeform := sum(f.kind == "freeform" for f in faces):
        out["freeform_faces"] = freeform
        if not any(f.kind in ("cylinder", "cone") for f in faces) and freeform > len(faces) / 2:
            out["note"] = ("The faces of this body are free-form surfaces, also where they look flat or round, as IGES files bring them in. "
                           "Nothing can be read from them; ask for a STEP or Parasolid file of the part.")
    return out
