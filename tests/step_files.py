"""STEP files written by hand, sound ones and faulty ones, for the tests of imports: what is wrong with them, and where, is
known to the last digit. SolidWorks itself writes no faulty file.

    write(path, box(40, 30, 20))                              a sound block with a corner at the origin
    write(path, box(40, 30, 20, leave_out=("top",)))          a side is missing, but the file claims to be a solid
    write(path, box(40, 30, 20, leave_out=("top",)), False)   the same as an open shell
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

Point = tuple[float, float, float]
SIDES = {  # the corners of each side of a unit cube, counterclockwise as seen from outside, and its normal
    "bottom": (((0, 0, 0), (0, 1, 0), (1, 1, 0), (1, 0, 0)), (0, 0, -1)), "top": (((0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)), (0, 0, 1)),
    "front": (((0, 0, 0), (1, 0, 0), (1, 0, 1), (0, 0, 1)), (0, -1, 0)), "back": (((0, 1, 0), (0, 1, 1), (1, 1, 1), (1, 1, 0)), (0, 1, 0)),
    "left": (((0, 0, 0), (0, 0, 1), (0, 1, 1), (0, 1, 0)), (-1, 0, 0)), "right": (((1, 0, 0), (1, 1, 0), (1, 1, 1), (1, 0, 1)), (1, 0, 0)),
}


class Face:
    """A flat face: its corners in order (counterclockwise seen from outside), its normal, round holes in it as (centre, radius),
    whether it has edges and corners of its own instead of sharing those of its neighbours, and a point of its plane."""

    def __init__(self, corners: list[Point], normal: Point, holes: list[tuple[Point, float]] = (), own: bool = False, at: Point | None = None):
        self.corners, self.normal, self.holes, self.own, self.at = list(corners), normal, list(holes), own, at or corners[0]


class Bore:
    """The wall of a round hole along z, from its centre at the bottom up to a height: a cone when it has another radius at the top.
    With `boss` the wall of a pin, with the material inside. `mouth`: the edges round an opening in it, as in Skin."""

    def __init__(self, centre: Point, radius: float, top: float, wide: float | None = None, boss: bool = False, mouth: list[tuple] = ()):
        self.centre, self.radius, self.top, self.wide, self.boss, self.mouth = centre, radius, top, radius if wide is None else wide, boss, list(mouth)


class Disc:
    """A round flat face that looks up or down, with a round hole in its middle if that has a radius, and others as (centre, radius)."""

    def __init__(self, centre: Point, radius: float, up: bool, hole: float = 0.0, holes: list[tuple[Point, float]] = ()):
        self.centre, self.radius, self.up, self.holes = centre, radius, up, [*([(centre, hole)] if hole else []), *holes]


class Skin:
    """A face of a plane, a cylinder or a ball that has the material behind it: a point of the plane, of the axis, or the middle of the
    ball, and the normal or the axis. Its edges in their order, counterclockwise seen from outside: (from, to) for a straight one,
    (from, to, centre, axis) for an arc that turns counterclockwise seen against its axis."""

    def __init__(self, kind: str, at: Point, way: Point, edges: list[tuple], radius: float = 0.0):
        self.kind, self.at, self.way, self.edges, self.radius = kind, at, way, edges, radius


class Patch:
    """A free-form face over the unit square of a B-spline surface, its poles given as rows of points; `edges` when they are not straight,
    and those round an opening in it as `mouth`, both as in Skin."""

    def __init__(self, poles: list[list[Point]], edges: list[tuple] = (), mouth: list[tuple] = ()):
        corners = [poles[0][0], poles[-1][0], poles[-1][-1], poles[0][-1]]
        self.poles, self.edges, self.mouth = poles, list(edges) or list(zip(corners, corners[1:] + corners[:1])), list(mouth)


def rolled(centre: Point, along: Point, a: Point, b: Point, mouth: list[tuple] = ()) -> Patch:
    """A piece of a cylinder as many a CAD system writes it, as a polynomial surface: from `a` to `b` round a centre, which is no more than
    90 degrees, and so far along the axis, to the side from which that is counterclockwise. It is less than 0.000004 of its radius off."""
    at = lambda p: tuple(x - c for x, c in zip(p, centre))  # noqa: E731
    u, w, r = at(a), at(b), math.dist(a, centre)
    turn = math.acos(sum(p * q for p, q in zip(u, w)) / r ** 2)
    v = [(q - p * math.cos(turn)) / math.sin(turn) for p, q in zip(u, w)]

    def end(t: float, way: int) -> list[list[float]]:  # the four poles at an end of a curve of degree 7, from its first three derivatives there
        d = [[(way * turn) ** k * (math.cos(t + k * math.pi / 2) * p + math.sin(t + k * math.pi / 2) * q) for p, q in zip(u, v)] for k in range(4)]
        one = [p + q / 7 for p, q in zip(d[0], d[1])]
        two = [2 * p - o + q / 42 for p, o, q in zip(one, d[0], d[2])]
        return [d[0], one, two, [3 * p - 3 * o + n + q / 210 for p, o, n, q in zip(two, one, d[0], d[3])]]

    far = tuple(c + s for c, s in zip(centre, along))
    rows = [*end(0.0, 1), *end(turn, -1)[::-1]]
    low, high = ([a, *(tuple(c + p for c, p in zip(o, row)) for row in rows[1:-1]), b] for o in (centre, far))
    high[0], high[-1] = (tuple(c + s for c, s in zip(p, along)) for p in (a, b))
    axis = tuple(s / math.hypot(*along) for s in along)
    round_it = [(a, b, centre, axis), (b, high[-1]), (high[-1], high[0], far, tuple(-c for c in axis)), (high[0], a)]
    return Patch([list(x) for x in zip(low, high)], round_it, mouth)


def box(x: float, y: float, z: float, leave_out: tuple[str, ...] = (), own: tuple[str, ...] = ()) -> dict[str, Any]:
    return {n: Face([(a * x, b * y, c * z) for a, b, c in corners], normal, own=n in own) for n, (corners, normal) in SIDES.items() if n not in leave_out}


class _Ref(int):
    """The number of a line of the file."""


def _text(value: Any) -> str:
    if isinstance(value, _Ref):
        return f"#{int(value)}"
    if isinstance(value, bool):
        return ".T." if value else ".F."
    if isinstance(value, (list, tuple)):
        return "(" + ",".join(map(_text, value)) + ")"
    return f"{value:.12f}" if isinstance(value, float) else str(value)


class _Step:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.seen: dict[tuple, _Ref] = {}

    def add(self, kind: str, *values: Any) -> _Ref:
        self.lines.append(kind + _text(values))
        return _Ref(len(self.lines))

    def raw(self, text: str) -> _Ref:
        self.lines.append(text)
        return _Ref(len(self.lines))

    def point(self, p: Point) -> _Ref:
        return self.add("CARTESIAN_POINT", "''", [float(c) for c in p])

    def direction(self, d: Point) -> _Ref:
        return self.add("DIRECTION", "''", [c / math.hypot(*d) for c in d])

    def frame(self, at: Point, z: Point) -> _Ref:
        return self.add("AXIS2_PLACEMENT_3D", "''", self.point(at), self.direction(z), self.direction((1, 0, 0) if abs(z[0]) < 0.9 else (0, 1, 0)))

    def line(self, a: Point, b: Point) -> _Ref:
        return self.add("LINE", "''", self.point(a), self.add("VECTOR", "''", self.direction(tuple(q - p for p, q in zip(a, b))), 1.0))

    def vertex(self, p: Point, whose: str = "") -> _Ref:
        if (key := ("vertex", p, whose)) not in self.seen:
            self.seen[key] = self.add("VERTEX_POINT", "''", self.point(p))
        return self.seen[key]

    def edge(self, a: Point, b: Point, whose: str = "") -> _Ref:
        """The edge of a face from a to b: the same one for both faces that share it, run through the other way by the second."""
        if (back := self.seen.get(("edge", b, a, whose))) is not None:
            return self.add("ORIENTED_EDGE", "''", "*", "*", back, False)
        if (key := ("edge", a, b, whose)) not in self.seen:
            self.seen[key] = self.add("EDGE_CURVE", "''", self.vertex(a, whose), self.vertex(b, whose), self.line(a, b), True)
        return self.add("ORIENTED_EDGE", "''", "*", "*", self.seen[key], True)

    def arc(self, a: Point, b: Point, centre: Point, axis: Point) -> _Ref:
        """A piece of a circle from a to b, shared like a straight edge."""
        if (back := self.seen.get(("arc", b, a, centre, tuple(-c for c in axis)))) is not None:
            return self.add("ORIENTED_EDGE", "''", "*", "*", back, False)
        if (key := ("arc", a, b, centre, tuple(axis))) not in self.seen:
            circle = self.add("CIRCLE", "''", self.frame(centre, axis), math.dist(a, centre))
            self.seen[key] = self.add("EDGE_CURVE", "''", self.vertex(a), self.vertex(b), circle, True)
        return self.add("ORIENTED_EDGE", "''", "*", "*", self.seen[key], True)

    def loop(self, edges: list[tuple]) -> list[_Ref]:
        return [self.edge(*e) if len(e) == 2 else self.arc(*e) for e in edges]

    def ring(self, centre: Point, radius: float, along: bool) -> _Ref:
        """A circle as one closed edge, counterclockwise seen from above or the other way."""
        if (key := ("ring", centre, radius)) not in self.seen:
            v = self.vertex((centre[0] + radius, *centre[1:]))
            self.seen[key] = self.add("EDGE_CURVE", "''", v, v, self.add("CIRCLE", "''", self.frame(centre, (0, 0, 1)), float(radius)), True)
        return self.add("ORIENTED_EDGE", "''", "*", "*", self.seen[key], along)

    def bound(self, edges: list[_Ref], outer: bool = True) -> _Ref:
        return self.add("FACE_OUTER_BOUND" if outer else "FACE_BOUND", "''", self.add("EDGE_LOOP", "''", edges), True)

    def face(self, name: str, f: Face | Bore | Disc | Skin | Patch) -> _Ref:
        if isinstance(f, Bore):
            low, high = f.centre, (*f.centre[:2], f.top)
            a, b = (low[0] + f.radius, *low[1:]), (high[0] + f.wide, *high[1:])
            loop = [self.ring(high, f.wide, not f.boss), self.edge(b, a), self.ring(low, f.radius, f.boss), self.edge(a, b)]
            narrow, up = (low, 1) if f.wide > f.radius else (high, -1)  # a cone opens along its axis
            wall = (self.add("CYLINDRICAL_SURFACE", "''", self.frame(low, (0, 0, 1)), float(f.radius)) if f.wide == f.radius else
                    self.add("CONICAL_SURFACE", "''", self.frame(narrow, (0, 0, up)), float(min(f.radius, f.wide)), math.atan(abs(f.wide - f.radius) / (high[2] - low[2]))))
            return self.add("ADVANCED_FACE", f"'{name}'", [self.bound(loop)] + ([self.bound(self.loop(f.mouth), outer=False)] if f.mouth else []), wall, f.boss)
        if isinstance(f, Disc):
            bounds = [self.bound([self.ring(f.centre, f.radius, f.up)])] + [self.bound([self.ring(centre, radius, not f.up)], outer=False) for centre, radius in f.holes]
            return self.add("ADVANCED_FACE", f"'{name}'", bounds, self.add("PLANE", "''", self.frame(f.centre, (0, 0, 1 if f.up else -1))), True)
        if isinstance(f, Skin):
            kind = {"plane": "PLANE", "cylinder": "CYLINDRICAL_SURFACE", "ball": "SPHERICAL_SURFACE"}[f.kind]
            surface = self.add(kind, "''", self.frame(f.at, f.way), *([] if f.kind == "plane" else [float(f.radius)]))
            return self.add("ADVANCED_FACE", f"'{name}'", [self.bound(self.loop(f.edges))], surface, True)
        if isinstance(f, Patch):
            u, v = len(f.poles) - 1, len(f.poles[0]) - 1
            surface = self.add("B_SPLINE_SURFACE_WITH_KNOTS", "''", u, v, [[self.point(p) for p in row] for row in f.poles], ".UNSPECIFIED.", False, False, False,
                               [u + 1, u + 1], [v + 1, v + 1], [0.0, 1.0], [0.0, 1.0], ".UNSPECIFIED.")
            return self.add("ADVANCED_FACE", f"'{name}'", [self.bound(self.loop(f.edges))] + ([self.bound(self.loop(f.mouth), outer=False)] if f.mouth else []), surface, True)
        whose = name if f.own else ""
        bounds = [self.bound([self.edge(a, b, whose) for a, b in zip(f.corners, f.corners[1:] + f.corners[:1])])]
        bounds += [self.bound([self.ring(centre, radius, f.normal[2] < 0)], outer=False) for centre, radius in f.holes]
        return self.add("ADVANCED_FACE", f"'{name}'", bounds, self.add("PLANE", "''", self.frame(f.at, f.normal)), True)


def write(path: Path, faces: dict[str, Any], solid: bool = True) -> Path:
    """Write faces (mm) as one solid, which the file then claims to be closed whether it is or not, or as an open shell."""
    s, name = _Step(), f"'{path.stem}'"
    app = s.add("APPLICATION_CONTEXT", "'automotive design'")
    s.add("APPLICATION_PROTOCOL_DEFINITION", "'international standard'", "'automotive_design'", 2000, app)
    product = s.add("PRODUCT", name, name, "''", [s.add("PRODUCT_CONTEXT", "''", app, "'mechanical'")])
    version = s.add("PRODUCT_DEFINITION_FORMATION", "''", "''", product)
    definition = s.add("PRODUCT_DEFINITION", "'design'", "''", version, s.add("PRODUCT_DEFINITION_CONTEXT", "'part definition'", app, "'design'"))
    mm = s.raw("(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.))")
    radian = s.raw("(NAMED_UNIT(*)PLANE_ANGLE_UNIT()SI_UNIT($,.RADIAN.))")
    steradian = s.raw("(NAMED_UNIT(*)SI_UNIT($,.STERADIAN.)SOLID_ANGLE_UNIT())")
    fine = s.add("UNCERTAINTY_MEASURE_WITH_UNIT", "LENGTH_MEASURE(1.E-05)", mm, "'distance_accuracy_value'", "''")
    units = s.raw(f"(GEOMETRIC_REPRESENTATION_CONTEXT(3)GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT(({_text(fine)}))"
                  f"GLOBAL_UNIT_ASSIGNED_CONTEXT({_text([mm, radian, steradian])})REPRESENTATION_CONTEXT('',''))")
    shell = s.add("CLOSED_SHELL" if solid else "OPEN_SHELL", "''", [s.face(n, f) for n, f in faces.items()])
    item = s.add("MANIFOLD_SOLID_BREP", name, shell) if solid else s.add("SHELL_BASED_SURFACE_MODEL", name, [shell])
    kind = "ADVANCED_BREP_SHAPE_REPRESENTATION" if solid else "MANIFOLD_SURFACE_SHAPE_REPRESENTATION"
    s.add("SHAPE_DEFINITION_REPRESENTATION", s.add("PRODUCT_DEFINITION_SHAPE", "''", "''", definition), s.add(kind, "''", [s.frame((0, 0, 0), (0, 0, 1)), item], units))
    data = "\n".join(f"#{i}={line};" for i, line in enumerate(s.lines, 1))
    path.write_text("ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION((''),'2;1');\n"
                    f"FILE_NAME({name},'2026-01-01T00:00:00',(''),(''),'','','');\nFILE_SCHEMA(('AUTOMOTIVE_DESIGN {{ 1 0 10303 214 1 1 1 1 }}'));\n"
                    f"ENDSEC;\nDATA;\n{data}\nENDSEC;\nEND-ISO-10303-21;\n", encoding="ascii")
    return path
