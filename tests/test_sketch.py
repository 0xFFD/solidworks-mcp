"""The sketch tools without SolidWorks: mirrored copies, outlines, argument checks, and what a failed call leaves behind."""

import inspect
import math
import re
from pathlib import Path
from types import SimpleNamespace

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest

from solidworks_mcp import shapes
from solidworks_mcp.errors import SwError


def _holes(e: dict) -> list[tuple[float, float]]:
    """Hole centres of a circle_grid entity."""
    (ox, oy), (nx, ny), (dx, dy) = e["origin"], e["count"], e["pitch"]
    return sorted((ox + i * dx, oy + j * dy) for i in range(nx) for j in range(ny))


# ------------------------------------------------------------------------------------------ mirror


@pytest.mark.parametrize("mirror,signs", [("left_right", [(-1, 1)]), ("up_down", [(1, -1)]), ("both", [(-1, 1), (1, -1), (-1, -1)])])
def test_mirrored_hole_grid_has_mirrored_holes(mirror, signs):
    e = {"type": "circle_grid", "origin": [10, 10], "count": [3, 2], "pitch": [5, 4], "diameter": 2, "mirror": mirror}
    first, *copies = shapes.expand_mirror(e)
    assert [_holes(c) for c in copies] == [sorted((x * sx, y * sy) for x, y in _holes(first)) for sx, sy in signs]


@pytest.mark.parametrize("mirror,signs", [("left_right", [(-1, 1)]), ("up_down", [(1, -1)]), ("both", [(-1, 1), (1, -1), (-1, -1)])])
@pytest.mark.parametrize("naca", ["4412", "0012"])
def test_mirrored_airfoil_is_the_mirror_image(mirror, signs, naca):
    def loop(e):
        return shapes.airfoil_loop(e["naca"], e["chord"], e["origin"], e["angle"], 40, bool(e.get("flip")))

    first, *copies = shapes.expand_mirror({"type": "airfoil", "naca": naca, "chord": 100, "origin": [10, 3], "angle": 5, "mirror": mirror})
    assert len(copies) == len(signs)
    for copy, (sx, sy) in zip(copies, signs):
        want = [(x * sx, y * sy) for x, y in loop(first)]
        if naca == "0012":  # symmetric about its chord: the same outline, whichever way round
            assert all(min(math.dist(p, q) for q in loop(copy)) < 1e-9 for p in want)
        else:
            assert all(math.dist(p, q) < 1e-9 for p, q in zip(want, loop(copy)))


def test_mirrored_airfoil_keeps_its_number_of_points():
    copies = shapes.expand_mirror({"type": "airfoil", "naca": "2412", "chord": 100, "origin": [0, 0], "points": 60, "mirror": "up_down"})
    assert [c["points"] for c in copies] == [60, 60]


@pytest.mark.parametrize("e,mirror,left", [
    ({"type": "circle", "center": [0, 40], "diameter": 5}, "both", 2),  # on the Y axis: the up/down copy only
    ({"type": "circle", "center": [0, 0], "diameter": 5}, "both", 1),
    ({"type": "circle", "center": [3, 40], "diameter": 5}, "both", 4),
    ({"type": "slot", "start": [0, 25], "end": [0, 42], "width": 10}, "both", 2),
    ({"type": "slot", "start": [-8, 5], "end": [8, 5], "width": 4}, "left_right", 1),  # its own image, from end to start
    ({"type": "slot", "center": [0, 0], "start": [20, 0], "end": [-20, 0], "width": 4}, "left_right", 1),
    ({"type": "slot", "center": [0, 0], "start": [20, 0], "end": [-20, 0], "width": 4}, "up_down", 2),  # the other half of the ring
    ({"type": "slot", "center": [0, 0], "start": [20, 0], "end": [-20, 0], "width": 4, "direction": "Clockwise"}, "both", 2),
    ({"type": "line", "from": [-10, 5], "to": [10, 5]}, "left_right", 1),
    ({"type": "line", "from": [-10, 5], "to": [10, 6]}, "left_right", 2),
    ({"type": "center_rectangle", "center": [0, 20], "size": [8, 4]}, "both", 2),
    ({"type": "rectangle", "corner1": [-5, 2], "corner2": [5, 8]}, "left_right", 1),
    ({"type": "rectangle", "corner1": [-5, 2], "corner2": [6, 8]}, "left_right", 2),
    ({"type": "rounded_rectangle", "corner1": [-5, -8], "corner2": [5, 8], "radius": 2}, "both", 1),
    ({"type": "bolt_circle", "center": [0, 0], "pcd": 30, "count": 4, "hole_diameter": 3, "start_angle": 45}, "both", 1),
    ({"type": "bolt_circle", "center": [0, 0], "pcd": 30, "count": 4, "hole_diameter": 3, "start_angle": 30}, "both", 2),  # half a turn maps it on itself
    ({"type": "bolt_circle", "center": [0, 0], "pcd": 30, "count": 3, "hole_diameter": 3, "start_angle": 90}, "left_right", 1),
    ({"type": "circle_grid", "origin": [-10, 5], "count": [3, 2], "pitch": [10, 4], "diameter": 2}, "both", 2),
    ({"type": "arc", "center": [0, 0], "start": [10, 0], "end": [-10, 0]}, "left_right", 1),
    ({"type": "arc", "center": [0, 0], "start": [10, 0], "end": [-10, 0], "direction": "cw"}, "up_down", 2),
    ({"type": "ellipse", "center": [0, 0], "radius_x": 8, "radius_y": 3}, "both", 1),
    ({"type": "ellipse", "center": [0, 0], "radius_x": 8, "radius_y": 3, "angle": 20}, "both", 2),
    ({"type": "polygon", "center": [0, 9], "sides": 6, "radius": 4}, "left_right", 1),
    ({"type": "polygon", "center": [0, 9], "sides": 5, "radius": 4, "angle": 0}, "left_right", 2),
    ({"type": "polyline", "points": [[-5, 0], [5, 0], [5, 4], [-5, 4]], "closed": True, "radius": 1}, "left_right", 1),
    ({"type": "polyline", "points": [[-5, 0], [5, 0], [5, 4], [-5, 4]], "closed": True, "radius": [1, 0, 0, 0]}, "left_right", 2),
    ({"type": "polyline", "points": [[-5, 0], [-5, 4], [5, 4], [5, 0]]}, "left_right", 1),
    ({"type": "spline", "points": [[-5, 0], [0, 3], [5, 0]]}, "left_right", 1),
    ({"type": "airfoil", "naca": "0012", "chord": 80, "origin": [0, 0]}, "up_down", 1),
    ({"type": "airfoil", "naca": "2412", "chord": 80, "origin": [0, 0]}, "up_down", 2),
    ({"type": "point", "at": [0, 7]}, "both", 2),
])
def test_mirror_does_not_draw_an_entity_twice_on_the_axis(e, mirror, left):
    assert len(shapes.expand_mirror({**e, "mirror": mirror})) == left


def test_mirror_leaves_faults_to_the_drawing():
    # an entity with something missing is passed on: the drawing code names what it needs
    assert len(shapes.expand_mirror({"type": "bolt_circle", "center": [0, 0], "mirror": "left_right"})) == 2
    assert len(shapes.expand_mirror({"type": "polyline", "points": [[0, 0], [1, 1]], "radius": -1, "mirror": "left_right"})) == 2


def test_text_is_not_mirrored():
    for e in ({"at": [5, 0]}, {"arc": {"center": [0, 20], "radius": 30}}):
        with pytest.raises(SwError, match="text cannot be mirrored"):
            shapes.expand_mirror({"type": "text", "text": "PN 1", "mirror": "up_down", **e})


# ------------------------------------------------------------------------------------------ outlines


SQUARE = [(0, 0), (10, 0), (10, 10), (0, 10)]


@pytest.mark.parametrize("points,radius,closed", [
    (SQUARE, 2, True),
    ([*SQUARE, (0, 0)], 2, False),  # comes back to its first point: closed without saying so
    ([*SQUARE, (0, 0)], 2, True),
    ([*SQUARE, (0, 0)], [2] * 5, True),  # one radius per point given, or one per corner
    ([*SQUARE, (0, 0)], [2] * 4, True),
])
def test_outline_that_returns_to_its_start_is_closed(points, radius, closed):
    pts, radii, closed = shapes.corner_radii(points, radius, closed)
    assert pts == SQUARE and radii == [2] * 4 and closed
    assert [i[0] for i in shapes.rounded_path(pts, radii, closed)].count("arc") == 4


def test_open_polylines_stay_open():
    assert shapes.corner_radii(SQUARE, 2, False) == (SQUARE, [2] * 4, False)
    there_and_back = [(0, 0), (10, 0), (0, 0)]
    assert shapes.corner_radii(there_and_back, 0, False)[2] is False


@pytest.mark.parametrize("points,radius,closed,message", [
    ([*SQUARE, (0, 0)], [2, 2, 2, 2, 3], True, "same corner"),
    (SQUARE, [2, 2], True, r"one value per point \(4\)"),
    (SQUARE, -1, True, "negative"),
    (SQUARE, [1, 1, -1, 1], True, "negative"),
    ([(0, 0)], 0, False, "at least 2"),
    ([(0, 0), (10, 0)], 0, True, "at least 3"),
])
def test_outline_faults(points, radius, closed, message):
    with pytest.raises(SwError, match=message):
        shapes.corner_radii(points, radius, closed)


def test_circle_is_a_chain_of_its_own():
    ring = ((5.0, 0.0), (5.0, 0.0))
    line = ((20.0, 0.0), (30.0, 0.0))
    assert shapes.chains([ring]) == [[0]]
    assert sorted(shapes.chains([line, ring, ((30.0, 0.0), (30.0, 9.0))])) == [[0, 2], [1]]


# ------------------------------------------------------------------------------------------ airfoils


def _dat(up, lo, order: str, name: str = "TEST 23012 section", scale: float = 1.0, shift: float = 0.0) -> str:
    """A section as a published coordinate file, in Selig's or Lednicer's order or in the latter without its counts."""
    row = lambda p: f" {p[0] * scale + shift:.6f}  {p[1] * scale:.6f}"  # noqa: E731
    if order == "selig":
        return "\n".join([name, *map(row, reversed(up)), *map(row, lo[1:])])
    if order == "selig from below":
        return "\n".join([name, *map(row, reversed(lo)), *map(row, up[1:])])
    counts = [f"  {len(up)}.   {len(lo)}.", ""] if order == "lednicer" else []
    return "\n".join([name, *counts, *map(row, up), "", *map(row, lo)])


@pytest.mark.parametrize("order,scale,shift", [("selig", 1, 0), ("selig from below", 1, 0), ("lednicer", 1, 0), ("no counts", 1, 0), ("selig", 100, 0), ("lednicer", 250, 40)])
def test_published_sections_are_read_in_either_order(order, scale, shift):
    want = shapes.naca_section("23012", 30)
    name, up, lo = shapes.read_section(_dat(*want, order, scale=scale, shift=shift))
    assert name == "TEST 23012 section"
    for got, side in ((up, want[0]), (lo, want[1])):
        assert len(got) == 31 and max(math.dist(p, q) for p, q in zip(got, side)) < 1e-4
    m = shapes.section_measures([*reversed(up), *lo])
    assert [round(m[k], 3) for k in ("thickness", "camber")] == [0.12, 0.018] and m["thickness_at"] == pytest.approx(0.3, abs=0.02) and m["camber_at"] == pytest.approx(0.14, abs=0.02)


@pytest.mark.parametrize("text,message", [
    ("", "only 0 coordinate pairs"),
    ("NOTE\n1 0\n0 0\n1 0", "only 3 coordinate pairs"),
    ("X\n" + "\n".join(f"{k / 20} 0.1" for k in range(21)), "points on one surface"),
    ("X\n1 0\n0.5 0.05 \nend of upper\n0 0\n1 0", "'end of upper' is not a pair"),
    ("X\n 20. 20.\n" + "\n".join(f"{k / 20} {0.05 * math.sin(k)}" for k in range(20)), r"announces 20 \+ 20 points but has 20"),
    ("X\n" + "\n".join(f"{abs(math.cos(k / 3)):.4f} {math.sin(k / 3):.4f}" for k in range(40)), "do not run once round"),
    ("X\n" + "\n".join(f"{abs(k) / 10} {k / 1e5}" for k in range(-10, 11)), "not the coordinates of a section"),
])
def test_files_that_hold_no_section(text, message):
    with pytest.raises(SwError, match=message):
        shapes.read_section(text)


@pytest.mark.parametrize("digits,camber,at", [("210", 0.05, None), ("220", 0.10, None), ("230", 0.15, 0.0184), ("240", 0.20, None), ("250", 0.25, None), ("231", 0.15, 0.0208)])
def test_naca_5_digit_sections(digits, camber, at):
    """The camber is where the code says, and for a design lift coefficient of 0.3 thin airfoil theory gives the constants."""
    m = shapes.section_measures(shapes.airfoil_loop(f"{digits}12", 1, (0, 0), 0, 200))
    assert m["thickness"] == pytest.approx(0.12, abs=3e-4) and m["camber_at"] == pytest.approx(camber, abs=0.025)
    if at:
        assert m["camber"] == pytest.approx(at, abs=1e-4)
    r, k1, k21 = shapes._CAMBER5[digits[1:]]
    if digits.endswith("0"):
        assert r * (1 - math.sqrt(r / 3)) == pytest.approx(camber, abs=3e-4)
        q = (3 * r - 7 * r**2 + 8 * r**3 - 4 * r**4) / math.sqrt(r * (1 - r)) - 1.5 * (1 - 2 * r) * (math.pi / 2 - math.asin(1 - 2 * r))
        assert 6 * 0.3 / q == pytest.approx(k1, rel=0.03)
    else:
        assert (3 * (r - camber) ** 2 - r**3) / (1 - r) ** 3 == pytest.approx(k21, rel=0.01)
    double = shapes.section_measures(shapes.airfoil_loop(f"4{digits[1:]}12", 1, (0, 0), 0, 200))
    assert double["camber"] == pytest.approx(2 * m["camber"], rel=0.02)  # the first digit is the lift the camber is for


def test_five_digit_codes_that_do_not_exist():
    for bad in ("23512", "00012", "26012", "230120"):
        with pytest.raises(SwError):
            shapes.naca_section(bad)


def test_trailing_edge_thickness():
    blunt = shapes.airfoil_loop("2412", 100, (0, 0), 0)
    assert math.dist(blunt[0], blunt[-1]) == pytest.approx(0.252, abs=1e-3)
    for te in (0, 0.8):
        loop = shapes.airfoil_loop("2412", 100, (0, 0), 0, te=te)
        assert math.dist(loop[0], loop[-1]) == pytest.approx(te, abs=1e-9)
        assert all(math.dist(p, q) < 0.005 for p, q in zip(loop, blunt) if p[0] < 30)  # the nose stays as it was
    # 0 is the published formula for a closed trailing edge, with -0.1036 as its last coefficient
    (x, y), k = shapes.airfoil_loop("0012", 1, (0, 0), 0, te=0)[10], 0.12 * 5
    assert y == pytest.approx(k * (0.2969 * x**0.5 - 0.1260 * x - 0.3516 * x**2 + 0.2843 * x**3 - 0.1036 * x**4), abs=1e-6)
    for te in (-1, 13):
        with pytest.raises(SwError, match="te_thickness must be at least 0 and less than the section's thickness, 12 %"):
            shapes.airfoil_loop("2412", 100, (0, 0), 0, te=te)


# ------------------------------------------------------------------------------------------ faults of an outline


def _path(*pts, closed=False):
    return {i: ("line", a, b) for i, (a, b) in enumerate(zip(pts, [*pts[1:], *pts[:1]][:len(pts) if closed else len(pts) - 1]))}


PLATE = _path((0, 0), (40, 0), (40, 30), (0, 30), closed=True)
RING = lambda x, y, r: ("arc", (x, y), r, None, None, True)  # noqa: E731


def _faults(segs):
    return {k: v for k, v in shapes.outline_faults(segs).items() if v}


def test_clean_outlines_have_no_faults():
    slot = {0: ("line", (0, 0), (10, 0)), 1: ("arc", (10, 5), 5, (10, 0), (10, 10), True), 2: ("line", (10, 10), (0, 10)), 3: ("arc", (0, 5), 5, (0, 0), (0, 10), False)}
    wave = ("poly", [(x / 10, 5 * math.sin(x / 100)) for x in range(315)])
    halves = {0: ("arc", (0, 0), 5, (5, 0), (-5, 0), True), 1: ("arc", (0, 0), 5, (5, 0), (-5, 0), False)}
    for segs in (PLATE, slot, halves, {**PLATE, 4: RING(20, 15, 5)}, {0: wave, 1: ("line", wave[1][-1], wave[1][0])}):
        assert _faults(segs) == {}


def test_a_gap_is_found_with_its_size():
    faults = _faults(_path((0, 0), (40, 0), (40, 30), (0, 30), (0, 0.02)))
    assert list(faults) == ["open_ends"] and [(e["at"], e["segment"], e["nearest_end"], round(e["gap"], 9)) for e in faults["open_ends"]] == [
        ((0, 0), 0, (0, 0.02), 0.02), ((0, 0.02), 3, (0, 0), 0.02)]
    # a line that stops short of the middle of a side: the gap to that side counts, not the one to its far corner
    short = _faults({**PLATE, 4: ("line", (20, 0), (20, 29.98))})["open_ends"]
    assert [(e["nearest_segment"], round(e["segment_gap"], 9)) for e in short] == [(0, 0), (2, 0.02)]


def test_doubled_and_crossing_segments_are_found():
    assert _faults({**PLATE, 4: ("line", (0, 0), (40, 0))})["duplicates"] == [{"segments": [0, 4]}]
    assert _faults({**PLATE, 4: ("line", (10, 0), (30, 0))})["duplicates"] == [{"segments": [0, 4]}]
    assert _faults({0: RING(0, 0, 5), 1: RING(0, 0, 5)}) == {"duplicates": [{"segments": [0, 1]}]}
    quarter = ("arc", (0, 0), 5, (0, 5), (0, -5), True)
    assert _faults({0: ("arc", (0, 0), 5, (5, 0), (-5, 0), True), 1: quarter})["duplicates"] == [{"segments": [0, 1]}]
    over = _faults({**PLATE, 4: RING(40, 15, 6)})
    assert over == {"crossings": [{"at": pytest.approx((40, y)), "segments": [1, 4]} for y in (9, 21)]}
    assert _faults(_path((0, 0), (40, 30), (40, 0), (0, 30), closed=True)) == {"crossings": [{"at": pytest.approx((20, 15)), "segments": [0, 2]}]}
    assert _faults({0: RING(0, 0, 5), 1: RING(10, 0, 5)}) == {"crossings": [{"at": pytest.approx((5, 0)), "segments": [0, 1]}]}
    tail = _faults({**PLATE, 4: ("line", (40, 30), (60, 40))})
    assert tail["branches"] == [{"at": (40, 30), "segments": [1, 2, 4]}] and [e["at"] for e in tail["open_ends"]] == [(60, 40)]


# ------------------------------------------------------------------------------------------ tolerance stack


def test_stack_with_a_limit_outside_the_functions_domain():
    # a worst case without a value is no worst case: 1/a has none at the lower limit of a, 0
    for expression, contributors in (
        ("1 / a", {"a": (0.1, 0.1, 0.1, "normal")}),
        ("sqrt(R**2 - x**2)", {"R": (10, 0.05, 0.05, "normal"), "x": (9.99, 0.05, 0.05, "normal")}),
        ("(R**2 - x**2)**0.5", {"R": (10, 0.05, 0.05, "normal"), "x": (9.99, 0.05, 0.05, "normal")}),
        ("sqrt(10 - x)", {"x": (10, 0.05, 0.05, "normal")}),
    ):
        with pytest.raises(SwError, match="no value everywhere within the tolerances"):
            shapes.formula_stack(expression, contributors, samples=100)
    with pytest.raises(SwError, match="cannot be evaluated at nominal"):
        shapes.formula_stack("(0 - a)**0.5", {"a": (1, 0.1, 0.1, "normal")}, samples=100)


# ------------------------------------------------------------------------------------------ a sketch without SolidWorks


class FakePoint:
    def __init__(self, ident, x, y, z=0.0):
        self.ident, self.X, self.Y, self.Z = ident, x, y, z
        self.picked = False

    def GetID(self):
        return (0, self.ident)

    def Select4(self, append, data):
        self.picked = True
        return True


class FakeSegment(FakePoint):
    """A line or a circle: enough of ISketchSegment, ISketchLine and ISketchArc for the sketch tools."""

    ConstructionGeometry = False

    def __init__(self, ident, kind, *pts, radius=0.0):
        self.ident, self.kind, self.pts, self.radius = ident, kind, pts, radius
        self.picked = False

    def GetType(self):
        return {"line": FakeSW.C.swSketchLINE, "circle": FakeSW.C.swSketchARC, "text": FakeSW.C.swSketchTEXT}[self.kind]

    def GetStartPoint2(self):
        return self.pts[0]

    def GetEndPoint2(self):
        return self.pts[-1]

    GetCenterPoint2 = GetStartPoint2

    def GetRadius(self):
        return self.radius

    def IsCircle(self):
        return True

    def GetLength(self):
        return 2 * math.pi * self.radius


class FakeArc(FakeSegment):
    """An arc, or with an end for each axis a part of an ellipse."""

    def __init__(self, ident, c, a, b, way=1, axes=()):
        super().__init__(ident, "arc", *(FakePoint(ident * 100 + k, *p) for k, p in enumerate((a, b))), radius=math.dist(c, a))
        self.c, self.way, self.axes = FakePoint(0, *c), way, [FakePoint(0, *p) for p in axes]

    def GetType(self):
        return FakeSW.C.swSketchELLIPSE if self.axes else FakeSW.C.swSketchARC

    def IsCircle(self):
        return False

    def GetSketch(self):
        return FakeSketch()

    def GetCenterPoint2(self):
        return self.c

    def GetMajorPoint2(self):
        return self.axes[0]

    def GetMinorPoint2(self):
        return self.axes[1]

    def GetRotationDir(self):
        return self.way

    def GetCurve(self):  # SolidWorks answers with the curve of the whole circle, which turns one way whatever the arc does
        return None


class FakeSketch:
    """The sketch, its manager, its document and the document extension in one object."""

    AddToDB, DisplayWhenAdded = False, True
    AddHorizontalDimension2 = AddVerticalDimension2 = None
    ModelToSketchTransform = type("T", (), {"ArrayData": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]})

    def __init__(self, is3d=False):
        self.is3d, self.segments, self.points, self.log = is3d, [], [], []
        self.ActiveSketch = self.SketchManager = self.Extension = self
        self.locked = False  # deletions fail
        self.relations, self.RelationManager = [], self

    def __getattr__(self, name):  # calls that only matter to the screen
        if name in ("ClearSelection2", "GraphicsRedraw2"):
            return lambda *a: [setattr(x, "picked", False) for x in self.segments + self.points] and None
        raise AttributeError(name)

    def _new(self, kind, *xyz, radius=0.0):
        pts = [FakePoint(len(self.log) * 10 + k, *p) for k, p in enumerate(xyz)]
        self.log.append(kind)
        self.points += pts
        self.segments.append(FakeSegment(len(self.log), kind, *pts, radius=radius))
        return self.segments[-1]

    def picked(self):
        return [x for x in self.segments + self.points if x.picked]

    def CreateSelectData(self):
        return FakePoint(0, 0, 0)

    SelectionManager = property(lambda self: self)

    def GetRelations(self, which):
        return self.relations

    def CreateLine(self, *c):
        return self._new("line", c[:3], c[3:])

    def CreateCircleByRadius(self, x, y, z, r):
        return self._new("circle", (x, y, z), radius=r)

    def Is3D(self):
        return self.is3d

    def GetSketchSegments(self):
        return self.segments

    def GetSketchPoints2(self):
        return self.points

    def GetConstrainedStatus(self):
        return 2

    def DeleteSelection2(self, options):
        if self.locked:
            return False
        gone = [p for s in self.segments if s.picked for p in s.pts]
        self.segments = [s for s in self.segments if not s.picked]
        self.points = [p for p in self.points if not p.picked and p not in gone]
        return True


class FakeSW:
    class C:
        swSketchLINE, swSketchARC, swSketchELLIPSE, swSketchSPLINE, swSketchTEXT = 0, 1, 2, 3, 4
        swInputDimValOnCreate, swSketchOverdefiningDimsPromptToSetState, swSketchOverdefiningDimsSetDrivenByDefault = 10, 100, 101
        swDimensionParamTypeDoubleAngular, swDimensionDriven, swDimensionDriving = 1, 1, 2
        swThisConfiguration, swSetValue_InAllConfigurations = 1, 2
        swAll, swDangling, swOverDefining, swSketchInference = 0, 1, 2, 249
        swSketchSlotCreationType_line, swSketchSlotCreationType_arc, swSketchSlotLengthType_CenterCenter, swSketchSlotLengthType_FullLength = 0, 2, 0, 1
        swSetValue_InvalidValue, swSetValue_DrivenDimension, swSetValue_FrozenFeatureOwner = 2, 3, 5

    def __init__(self, sketch):
        self.sketch = sketch
        self.app = self
        self.toggles = {10: True, 100: True, 101: False, 249: True}

    def GetUserPreferenceToggle(self, key):
        return self.toggles[key]

    def SetUserPreferenceToggle(self, key, value):
        self.toggles[key] = value

    def active(self, kind=None):
        return self.sketch

    def cast(self, obj, iface):
        return obj

    def cast_all(self, objs, iface):
        return list(objs or [])

    def try_cast(self, obj, iface):
        return obj if isinstance(obj, FakeSegment) or iface == "ISketchPoint" else None


@pytest.fixture
def fake(monkeypatch):
    from solidworks_mcp import tools_sketch as ts

    def make(**kw):
        sk = FakeSketch(**kw)
        monkeypatch.setattr(ts, "SW", FakeSW(sk))
        monkeypatch.setattr(ts, "sketch_name", lambda doc, s: "Sketch1")
        return ts, sk

    return make


def test_a_sketch_below_a_wizard_hole_has_its_own_name(monkeypatch):
    """The position sketch of a hole stands only below the hole in the tree, and was taken for the last sketch beside it."""
    from types import SimpleNamespace

    from solidworks_mcp import tools_sketch as ts

    def chain(kind, *names, sub=lambda: None):
        feats = [SimpleNamespace(Name=n, GetTypeName2=lambda: kind, GetSpecificFeature2=lambda n=n: n, GetFirstSubFeature=sub) for n in names]
        for i, f in enumerate(feats):
            f.GetNextFeature = f.GetNextSubFeature = lambda i=i: feats[i + 1] if i + 1 < len(feats) else None
        return feats

    below = chain("3DProfileFeature", "Sketch2", "Sketch3")
    top = chain("ProfileFeature", "Sketch1", "Sketch4") + chain("HoleWzd", "Hole1", sub=lambda: below[0])
    top[1].GetNextFeature = lambda: top[2]
    monkeypatch.setattr(ts, "SW", SimpleNamespace(app=SimpleNamespace(IsSame=lambda a, b: int(a == b))))
    monkeypatch.setattr(ts.g, "SW", SimpleNamespace(cast=lambda obj, iface: obj))
    doc = SimpleNamespace(FirstFeature=lambda: top[0])
    assert [ts.sketch_name(doc, s) for s in ("Sketch1", "Sketch4", "Sketch3", "Sketch2", "one that is not in the tree yet")] == ["Sketch1", "Sketch4", "Sketch3", "Sketch2", "Sketch4"]


def test_a_refused_entity_leaves_the_sketch_as_it_was(fake):
    ts, sk = fake()
    ts.sketch([{"type": "line", "from": [0, 0], "to": [9, 0]}])
    with pytest.raises(SwError, match=r"entities\[2\] \(circle\): circle needs a positive radius or diameter\. Nothing was added\."):
        ts.sketch([{"type": "line", "from": [0, 0], "to": [5, 0]}, {"type": "circle", "center": [5, 0], "radius": 1}, {"type": "circle", "center": [5, 5]}])
    assert sk.log == ["line", "line", "circle"] and len(sk.segments) == 1 and len(sk.points) == 2
    assert not sk.AddToDB and sk.DisplayWhenAdded


@pytest.mark.parametrize("entity,message", [
    ({"type": "rounded_rectangle", "radius": 2}, r"corner1: expected \[x, y\]"),
    ({"type": "circle", "center": [0, 0], "radius": "wide"}, "wrong form"),
    ({"type": "polyline", "points": [[0, 0], [1]]}, "wrong form"),
    ({"type": "circle_grid", "origin": [0, 0], "count": 3, "pitch": [5, 5], "diameter": 2}, "wrong form"),
    ({"type": "triangle"}, "Unknown sketch entity type 'triangle'"),
])
def test_any_fault_names_the_entity(fake, entity, message):
    ts, sk = fake()
    with pytest.raises(SwError, match=rf"entities\[1\] \({entity['type']}\): .*{message}.*Nothing was added"):
        ts.sketch([{"type": "line", "from": [0, 0], "to": [5, 0]}, entity])
    assert not sk.segments and not sk.points


@pytest.mark.parametrize("entity,message", [
    ({"type": "polyline", "points": [[0, 0], [9, 0], [9, 9]], "close": True}, r"polyline does not take close \(did you mean closed\?\); it takes points, closed, radius, construction, mirror\."),
    ({"type": "polyline", "points": [[0, 0], [9, 0], [9, 9]], "radii": [0, 2, 0]}, r"radii \(did you mean radius\?\)"),
    ({"type": "center_rectangle", "center": [0, 0], "size": [60, 40], "angle": 30}, "center_rectangle does not take angle; it takes center, size, radius"),
    ({"type": "bolt_circle", "center": [0, 0], "pcd": 30, "hole_radius": 2}, r"hole_radius \(did you mean hole_diameter\?\)"),
    ({"type": "arc", "start": [0, 0], "mid": [5, 5], "end": [10, 0]}, "arc does not take mid; it takes center, start, end, direction"),
    ({"type": "text", "at": [0, 0], "text": "A", "arc": {"center": [0, 0], "radius": 30, "dir": "cw"}}, r"text\.arc does not take dir \(did you mean direction\?\)"),
    ({"type": "text", "text": "A", "angle": 90, "arc": {"center": [0, 0], "radius": 30}}, "text on an arc takes its angle inside arc"),
])
def test_keys_an_entity_does_not_take_are_refused(fake, entity, message):
    ts, sk = fake()
    with pytest.raises(SwError, match=rf"entities\[1\] \({entity['type']}\): .*{message}.*Nothing was added"):
        ts.sketch([{"type": "line", "from": [0, 0], "to": [5, 0]}, entity])
    assert not sk.log


def test_keys_in_a_3d_sketch(fake):
    ts, sk = fake(is3d=True)
    sk.Create3PointArc = lambda *c: sk.CreateLine(*c[:6])
    arc = {"type": "arc", "start": [0, 0, 0], "mid": [5, 5, 0], "end": [10, 0, 0]}
    assert ts.sketch([{**arc, "radius": None}])["added"] == [{"type": "arc", "segments": 1}]  # nothing is given with None
    with pytest.raises(SwError, match="arc in a 3D sketch does not take center; it takes start, mid, end, construction"):
        ts.sketch([{**arc, "center": [5, 0, 0]}])


def test_every_key_the_tools_describe_is_taken():
    """The descriptions and the design guide write entities and operations as {type:'line', from, to}."""
    from solidworks_mcp import tools_sketch as ts

    tables = {"type": {k: f"{v} construction mirror" for k, v in ts._ENTITY_KEYS.items()}, "op": ts._OP_KEYS}
    seen = {"type": set(), "op": set()}
    for text in (inspect.getsource(ts), Path(ts.__file__).with_name("tools_guide.py").read_text("utf-8")):
        for kind, name, rest in re.findall(r"\{(type|op):'(\w+)'((?:[^{}]|\{[^{}]*\})*)\}", text):
            if name in tables[kind]:
                rest = re.sub(r"'[^']*'|\([^()]*\)|\[[^\[\]]*\]|\{[^{}]*\}", "", rest.replace('"', ""))  # values and remarks
                odd = {k for k in re.findall(r"[,|]\s*(\w+)", rest) if not k.isdigit()} - {*tables[kind][name].split()}
                assert not odd, (name, odd)
                seen[kind].add(name)
    seen["type"].add("center_rectangle")  # an older name for a rectangle with a center, still taken
    assert seen == {kind: {*table} for kind, table in tables.items()}


def test_rectangles_with_a_radius_are_rounded(fake):
    ts, sk = fake()
    arcs = []
    sk.CreateArc = lambda *c: arcs.append(tuple(round(v * 1000, 4) + 0.0 for v in c[:2])) or sk.CreateLine(*c[3:9])
    for e in ({"type": "rectangle", "corner1": [30, 20], "corner2": [-30, -20]}, {"type": "center_rectangle", "center": [0, 0], "size": [60, 40]}):
        assert ts.sketch([{**e, "radius": 5}])["added"] == [{"type": e["type"], "segments": 8}]
        assert sorted(arcs) == [(-25, -15), (-25, 15), (25, -15), (25, 15)]
        arcs.clear()
    with pytest.raises(SwError, match="at most half the shorter side"):
        ts.sketch([{**e, "radius": 21}])


@pytest.mark.parametrize("given,cw", [(None, False), ("", False), ("cw", True), ("CW", True), ("clockwise", True), ("ccw", False), ("counterclockwise", False),
                                      ("counter-clockwise", False), ("Anticlockwise", False)])
def test_directions_may_be_written_out(given, cw):
    from solidworks_mcp.tools_sketch import _arc_points

    e = {"center": [0, 0], "start": [20, 0], "end": [0, 20], "direction": given}
    for t in ("arc", "slot"):
        assert _arc_points({**e, "type": t})[3] == (-1 if cw else 1)
        assert shapes.expand_mirror({**e, "type": t, "mirror": "left_right"})[1]["direction"] == ("ccw" if cw else "cw")


def test_directions_that_are_none(fake):
    ts, sk = fake()
    e = {"center": [0, 0], "start": [20, 0], "end": [0, 20], "direction": "left"}
    for x in ({**e, "type": "arc"}, {**e, "type": "slot", "width": 4}, {**e, "type": "arc", "mirror": "both"}, {"type": "text", "text": "A", "arc": {"center": [0, 0], "radius": 30, "direction": "left"}}):
        with pytest.raises(SwError, match=r"direction is 'ccw' \(counterclockwise\) or 'cw' \(clockwise\), not 'left'"):
            ts.sketch([x])
    with pytest.raises(SwError, match="direction is for an arc slot, which needs a center"):
        ts.sketch([{"type": "slot", "start": [0, 0], "end": [30, 0], "width": 4, "direction": "cw"}])
    assert not sk.log


def test_circle_by_radius_or_diameter(fake):
    ts, sk = fake()
    for size in ({"radius": 5, "diameter": 10}, {"radius": None, "diameter": 10}, {"radius": 5}):
        ts.sketch([{"type": "circle", "center": [0, 0], **size}])
        assert sk.segments[-1].radius == pytest.approx(0.005)
    with pytest.raises(SwError, match="radius 5 and diameter 5 are not the same circle"):
        ts.sketch([{"type": "circle", "center": [0, 0], "radius": 5, "diameter": 5}])


def test_a_center_that_had_to_give_way_is_answered(fake):
    ts, sk = fake()
    _slots(sk)
    a = math.radians(2)
    e = {"type": "slot", "center": [0, 0], "start": [100, 0], "width": 1}
    row = ts.sketch([{**e, "end": [100.015 * math.cos(a), 100.015 * math.sin(a)]}])["added"][0]
    c = row["center"]
    assert math.dist(c, (0, 0)) > 0.1 and math.dist(c, (100, 0)) == pytest.approx(math.dist(c, (100.015 * math.cos(a), 100.015 * math.sin(a))), abs=2e-4)
    assert "start and end were kept" in row["note"]
    assert set(ts.sketch([{**e, "end": [round(100 * math.cos(1), 2), round(100 * math.sin(1), 2)]}])["added"][0]) == {"type", "segments"}  # what rounding does


def test_faults_seen_before_drawing_draw_nothing(fake):
    ts, sk = fake()
    with pytest.raises(SwError, match=r"entities\[1\] \(text\): text cannot be mirrored"):
        ts.sketch([{"type": "line", "from": [0, 0], "to": [5, 0]}, {"type": "text", "text": "A", "at": [0, 0], "mirror": "both"}])
    assert not sk.log


def test_what_cannot_be_taken_back_is_said(fake):
    ts, sk = fake()
    sk.locked = True
    with pytest.raises(SwError, match="3 segments and points it had already drawn could not be deleted"):
        ts.sketch([{"type": "line", "from": [0, 0], "to": [5, 0]}, {"type": "circle", "center": [5, 5]}])


def test_mirrored_copies_on_the_axis_are_reported(fake):
    ts, sk = fake()
    out = ts.sketch([{"type": "circle", "center": [0, 40], "radius": 2, "mirror": "both"}, {"type": "circle", "center": [9, 40], "radius": 2, "mirror": "both"}])
    assert [a["segments"] for a in out["added"]] == [2, 4]
    assert "symmetric" in out["added"][0]["note"] and "note" not in out["added"][1]
    assert sorted(round(s.pts[0].Y * 1000) for s in sk.segments) == [-40] * 3 + [40] * 3


def test_mirror_in_a_3d_sketch_is_refused(fake):
    ts, sk = fake(is3d=True)
    with pytest.raises(SwError, match="mirror works in 2D sketches only"):
        ts.sketch([{"type": "line", "from": [0, 0, 0], "to": [5, 0, 0], "mirror": "left_right"}])
    assert not sk.log


def test_model_points_must_be_on_the_sketch_plane():
    from solidworks_mcp.tools_sketch import SketchFrame, _to_sketch_mm

    top = SketchFrame.__new__(SketchFrame)  # a face at y = 8 mm: sketch +Y is model -Z
    top.R, top.T, top.s = [[1, 0, 0], [0, 0, 1], [0, -1, 0]], [0.0, 0.0, -0.008], 1.0
    assert _to_sketch_mm({"type": "circle", "center": [20, 8, 15]}, top)["center"] == pytest.approx([20, -15])
    assert _to_sketch_mm({"type": "circle", "center": [20, 8.04, 15]}, top)["center"] == pytest.approx([20, -15])  # rounded coordinates
    with pytest.raises(SwError, match=r"circle\.center: \[20, 15, 0\] is 7 mm off the sketch plane, which goes through \[0.0, 8.0, 0.0\] with normal \[0.0, 1.0, 0.0\]"):
        _to_sketch_mm({"type": "circle", "center": [20, 15, 0]}, top)
    text = {"type": "text", "text": "SN", "arc": {"center": [0, 8, 10], "radius": 20}}
    assert _to_sketch_mm(text, top)["arc"] == {"center": pytest.approx([0, -10]), "radius": 20}
    assert text["arc"]["center"] == [0, 8, 10]  # the caller's entity is not changed
    assert _to_sketch_mm({"type": "airfoil", "origin": [0, 8, 0], "points": 60}, top)["points"] == 60


@pytest.mark.parametrize("entity,message", [
    ({"type": "circle_grid", "origin": [0, 0], "count": [3, 1], "diameter": 2}, "pitch 0 mm in x the 3 holes of 2 mm diameter overlap"),
    ({"type": "circle_grid", "origin": [0, 0], "count": [3, 2], "pitch": [10, 0], "diameter": 2}, "pitch 0 mm in y the 2 holes"),
    ({"type": "circle_grid", "origin": [0, 0], "count": [3, 2], "pitch": [10, -1.5], "diameter": 2}, "pitch -1.5 mm in y"),
    ({"type": "arc", "center": [0, 0], "start": [10, 0], "end": [0, 12]}, "start is 10 mm from the center and end is 12 mm"),
    ({"type": "arc", "center": [0, 0], "start": [10, 0], "end": [10, 0]}, "use circle"),
    ({"type": "airfoil", "naca": "2412", "chord": 50, "origin": [0, 0], "points": 0}, "whole number of at least 5"),
    ({"type": "airfoil", "naca": "2412", "chord": 50, "origin": [0, 0], "points": [[0, 0]]}, "whole number of at least 5"),
])
def test_entities_that_cannot_be_what_was_meant(entity, message):
    from solidworks_mcp.tools_sketch import _add

    with pytest.raises(SwError, match=message):
        _add(None, None, entity)


# ------------------------------------------------------------------------------------------ polygons, slots, airfoils from files


def test_polygons_by_radius_or_across_flats():
    assert shapes.polygon_radius({"radius": 5}) == (6, 5)
    n, r = shapes.polygon_radius({"sides": 6, "across_flats": 10})
    assert n == 6 and r == pytest.approx(10 / math.sqrt(3))
    assert shapes.polygon_radius({"sides": 4, "across_flats": 8})[1] == pytest.approx(4 * math.sqrt(2))
    for bad, message in (({}, "one of them"), ({"radius": 5, "across_flats": 8}, "one of them"), ({"radius": 0}, "above 0"), ({"sides": 2, "radius": 5}, "at least 3"), ({"sides": 5, "across_flats": 8}, "no opposite sides")):
        with pytest.raises(SwError, match=message):
            shapes.polygon_radius(bad)
    hexes = shapes.expand_mirror({"type": "polygon", "center": [0, 9], "across_flats": 7, "mirror": "left_right"})
    assert len(hexes) == 1  # its own mirror image, also without a radius


def test_polygons_are_drawn_without_inference_and_measured(fake):
    """SolidWorks' polygon tool catches on what it finds near, so inference is off while it draws and the size is read back."""
    ts, sk = fake()
    on, asked = ts.SW.toggles, []

    def create(cx, cy, cz, x, y, z, n, inscribed):
        asked.append(on[249])
        r, a = math.dist((x, y), (cx, cy)) * (1.017 if len(asked) > 1 else 1), math.atan2(y - cy, x - cx)
        p = [(cx + r * math.cos(a + 2 * math.pi * k / n), cy + r * math.sin(a + 2 * math.pi * k / n), 0) for k in range(n + 1)]
        return [sk.CreateLine(*u, *v) for u, v in zip(p, p[1:])]

    sk.CreatePolygon = create
    hexagon = {"type": "polygon", "center": [60, 0], "across_flats": 13}
    assert ts.sketch([hexagon])["added"] == [{"type": "polygon", "segments": 6, "across_corners": 15.0111, "across_flats": 13}]
    with pytest.raises(SwError, match="its corners 7.63315 mm from the center instead of 7.50555 mm. Nothing was added"):
        ts.sketch([hexagon])
    assert asked == [False, False] and on[249] is True and len(sk.segments) == 6


class FakeSlot:
    def __init__(self, width, length):
        self.Width, self.Length = width, length


def _slots(sk, off=0.0):
    """CreateSketchSlot as SolidWorks 2026 does it: the points are the centers of the ends whatever the length type."""
    asked = []

    def create(kind, length, w, *c):
        pts, d = [tuple(round(v * 1000, 6) + 0.0 for v in c[k:k + 2]) for k in (0, 3, 6)], c[9]
        asked.append((kind, length, pts, d))
        if kind == 0:
            size = math.dist(*pts[:2]) + w * 1000 * length
        else:
            turn = [math.atan2(p[1] - pts[0][1], p[0] - pts[0][0]) for p in pts[1:]]
            size = math.dist(*pts[:2]) * ((turn[1] - turn[0]) * d % (2 * math.pi))
        sk.CreateLine(*c[:6])
        return FakeSlot(w, size / 1000 + off)
    sk.CreateSketchSlot = create
    return asked


def test_slots_by_centers_overall_length_and_on_an_arc(fake):
    ts, sk = fake()
    asked = _slots(sk)
    s, f = [0, 0], [30, 0]
    for x in ({"start": s, "end": f}, {"start": s, "end": f, "length": "overall"}, {"center": [0, 0], "start": [20, 0], "end": [0, 20]}, {"center": [0, 0], "start": [20, 0], "end": [0, 20], "direction": "cw"}):
        ts.sketch([{"type": "slot", "width": 6, **x}])
    assert asked == [(0, 0, [(0, 0), (30, 0), (0, 0)], 1), (0, 1, [(3, 0), (27, 0), (0, 0)], 1), (2, 0, [(0, 0), (20, 0), (0, 20)], 1), (2, 0, [(0, 0), (20, 0), (0, 20)], -1)]
    n = len(sk.segments)
    for x, message in (({"start": s, "end": [6, 0], "length": "overall"}, "6 mm apart, which must be more than the width, 6 mm"), ({"start": s, "end": f, "width": 0}, "width above 0"),
                       ({"start": s, "end": f, "length": "full"}, "'centers' .* or 'overall'"), ({"center": s, "start": [20, 0], "end": [0, 25]}, "start is 20 mm from the center and end is 25 mm"),
                       ({"center": s, "start": [2.9, 0], "end": [0, 2.9]}, "does not fit a radius of 2.9 mm"), ({"center": s, "start": [20, 0], "end": [20 * math.cos(6.2), 20 * math.sin(6.2)]}, "run into each other"),
                       ({"center": s, "start": [20, 0], "end": [0, 20], "length": "overall"}, "for straight slots")):
        with pytest.raises(SwError, match=message):
            ts.sketch([{"type": "slot", "width": 6, **x}])
    _slots(sk, off=0.001)
    with pytest.raises(SwError, match="drew the slot 31 x 6 mm instead of 30 x 6 mm"):
        ts.sketch([{"type": "slot", "start": s, "end": f, "width": 6}])
    assert len(sk.segments) == n


def test_mirrored_arc_slot_turns_the_other_way():
    e = {"type": "slot", "center": [0, 0], "start": [20, 0], "end": [0, 20], "width": 4}
    copy = shapes.expand_mirror({**e, "mirror": "left_right"})[1]
    assert (copy["start"], copy["end"], copy["direction"]) == ([-20, 0], [0, 20], "cw")
    assert "direction" not in shapes.expand_mirror({"type": "slot", "start": [5, 0], "end": [9, 0], "width": 4, "mirror": "left_right"})[1]


def test_airfoil_files_are_checked_before_drawing(fake, tmp_path):
    from solidworks_mcp import registry
    from solidworks_mcp.config import Settings

    ts, sk = fake()
    registry.configure(Settings(workspace=tmp_path, audit_enabled=False))
    (tmp_path / "good.dat").write_text(_dat(*shapes.naca_section("2412", 30), "selig", "My section"))
    (tmp_path / "bad.dat").write_text("My section\n1 0\n0 0\n")
    e = {"type": "airfoil", "file": "good.dat", "chord": 100, "origin": [0, 0]}
    full = ts._with_section(e)
    assert full["_name"] == "My section" and "_section" not in e
    assert max(math.dist(p, q) for p, q in zip(ts._airfoil_points(full), shapes.airfoil_loop("2412", 0.1, (0, 0), 0, 30))) < 1e-7
    for x, message in (({"naca": "2412"}, "naca or file, not both"), ({"points": 50}, "has its own"), ({"file": "none.dat"}, "does not exist"), ({"file": "bad.dat"}, "bad.dat is not a file of airfoil coordinates .* only 2 coordinate pairs"),
                       ({"file": "good.dwg"}, "expected one of")):
        with pytest.raises(SwError, match=message):
            ts.sketch([{"type": "line", "from": [0, 0], "to": [1, 0]}, {**e, **x}])
    assert not sk.log


# ------------------------------------------------------------------------------------------ curves from equations


def _in_solidworks(text: str, **var) -> float:
    """A formula as SolidWorks reads it: ^ for powers, no exponents, arc functions by their long names."""
    assert "**" not in text and not re.search(r"\d[eE]|(?<!arc)(asin|acos|atan)|sinh|cosh|tanh|hypot|\blog\b.*\bln\b", text), text
    known = {"sin": math.sin, "cos": math.cos, "tan": math.tan, "arcsin": math.asin, "arccos": math.acos, "arctan": math.atan, "sqrt": math.sqrt, "exp": math.exp, "log": math.log, "log10": math.log10, "abs": abs, "pi": math.pi}
    return eval(text.replace("^", "**"), {"__builtins__": {}}, {**known, **var})  # noqa: S307 - our own text


@pytest.mark.parametrize("text", ["0.02*x*x", "x^2/10", "-x^2", "x**3/500 - 1e-3*x", "2^x^0.5", "ATAN(x) + Asin(x/9)", "atn(x)+acos(x/9)", "5*sinh(x/10) + cosh(x/7)", "tanh(x/3)", "hypot(x, 3)*2", "SQR(x)", "ln(x)-log(x)/2+log10(x)", "e^(x/3)", "1.5+-x", "3-(2-x)", "8/(4/x)", "abs(x-9)*PI"])
def test_formulas_mean_the_same_in_solidworks(text):
    for scale in (1, 25.4):
        written, f = shapes.curve_formula(text, "x", scale)
        for x in (0.7, 4.0):
            assert _in_solidworks(written, x=x / scale) == pytest.approx(f(x), rel=1e-9), (text, written)
    assert shapes.curve_formula("-x^2", "x")[1](3) == -9 and shapes.curve_formula("2^x^0.5", "x")[1](4) == 4


@pytest.mark.parametrize("text,message", [
    ("2x", r"not a valid formula .* write products with \*"), ("", "not a valid formula"), ("foo(x)", "no function foo"), ("t+1", "t is not known"), ("x if x else 1", "IfExp is not allowed"),
    ('"Sag"*x', "does not follow global variables"), ("sin(x, 1)", "sin takes one value"), ("__import__('os')", "no function __import__"), ("x.real", "Attribute is not allowed"), ("1/(x-1)", "no value at x = 1"), ("sqrt(-x)", "no value at x = 1"), ("(-x)^0.5", "no value at x = 1"),
])
def test_formulas_that_cannot_be_drawn(text, message):
    with pytest.raises(SwError, match=message):
        shapes.curve_formula(text, "x")[1](1.0)


def _curves(ts, sk, monkeypatch, unit=1000.0, off=0.0):
    """CreateEquationSpline2 of a document whose length unit goes `unit` times into a metre."""
    asked = []

    class Curve:
        def __init__(self, path):
            self.path = path

    def create(fx, fy, fz, a, b, *rest):
        asked.append((fx, fy, a, b))
        var, (a, b) = "t" if fx else "x", (_in_solidworks(a), _in_solidworks(b))
        at = lambda v: ((_in_solidworks(fx, t=v) if fx else v) / unit, _in_solidworks(fy, **{var: v}) / unit + off, _in_solidworks(fz, t=v) / unit if fz else 0.0)  # noqa: E731
        path = [at(a + (b - a) * k / 800) for k in range(801)]
        sk._new("line", path[0], path[-1])
        seg = sk.segments[-1]
        seg.GetCurve, seg.GetLength = lambda: Curve(path), lambda: sum(map(math.dist, path, path[1:]))
        return seg

    sk.CreateEquationSpline2 = create
    sk.GetUserUnit = lambda kind: type("Unit", (), {"GetConversionFactor": lambda self: unit})()
    FakeSW.C.swLengthUnit = 0
    monkeypatch.setattr(ts, "_curve_ends", lambda c: [list(c.path[0]), list(c.path[-1])])
    monkeypatch.setattr(ts, "_curve_dist", lambda c, p: min(math.dist(p, q) for q in c.path))
    return asked


@pytest.mark.parametrize("unit", [1000.0, 1000 / 25.4, 1.0])
def test_equation_curves_are_in_mm_in_every_document(fake, monkeypatch, unit):
    ts, sk = fake()
    asked = _curves(ts, sk, monkeypatch, unit)
    out = ts.sketch([{"type": "equation", "y": "0.02*x*x", "range": [-50, 50]}, {"type": "equation", "x": "10*cos(t)", "y": "5*sin(t)", "t": [0, "pi/2"]}])["added"]
    assert out[0] == {"type": "equation", "segments": 1, "start": [-50, 50], "end": [50, 50], "length": pytest.approx(50 * 5**0.5 + 25 * math.asinh(2), abs=1e-2)}
    assert (out[1]["start"], out[1]["end"]) == ([10, 0], [0, 5])
    if unit == 1000:
        assert asked == [("", "((0.02*x)*x)", "(-50)", "50"), ("(10*cos(t))", "(5*sin(t))", "0", "(pi/2)")]


@pytest.mark.parametrize("e,message", [
    ({"y": "x"}, "needs y as a formula of x and range"), ({"y": "x", "t": [0, 1]}, "needs y as a formula of x and range"), ({"x": "t", "t": [0, 1]}, "or x and y as formulas of t"), ({"y": "x", "range": [3]}, "range:"),
    ({"y": "x", "range": [3, 3]}, "x begins and ends at 3"), ({"x": "2", "y": "3", "t": [0, 1]}, "one point"), ({"y": "1/x", "range": [-5, 5]}, "no value at x = 0"),
    ({"x": "10*cos(t)", "y": "10*sin(t)", "t": [0, "2*pi"]}, "ends where it begins.* t from 0 to 3.14159 and on to 6.28319"), ({"y": "x", "range": [0, '"W"']}, "write their values as numbers"),
    ({"y": "x", "range": [0, 5], "mirror": "both"}, "cannot be mirrored"),
])
def test_equations_that_give_no_curve(fake, monkeypatch, e, message):
    ts, sk = fake()
    asked = _curves(ts, sk, monkeypatch)
    with pytest.raises(SwError, match=message):
        ts.sketch([{"type": "equation", **e}])
    assert not asked
    if "mirror" not in e:
        with pytest.raises(SwError, match="without coords='model'"):
            ts._to_sketch_mm({"type": "equation", **e}, None)


def test_a_curve_unlike_its_equation_is_refused(fake, monkeypatch):
    ts, sk = fake()
    _curves(ts, sk, monkeypatch, off=0.001)
    with pytest.raises(SwError, match="another curve than the equation gives. Nothing was added"):
        ts.sketch([{"type": "equation", "y": "x", "range": [0, 5]}])
    sk.CreateEquationSpline2 = lambda *a: None
    with pytest.raises(SwError, match="It must be smooth"):
        ts.sketch([{"type": "equation", "y": "abs(x)", "range": [-5, 5]}])


# ------------------------------------------------------------------------------------------ relations and dimensions


class FakeRelation:
    Suppressed = False

    def __init__(self, sketch, kind, items, dim=None, picked=None):
        self.sketch, self.kind, self.items, self.dim, self.picked = sketch, kind, items, dim, picked or items

    def GetRelationType(self):
        return self.kind

    def GetEntities(self):
        return self.items

    def GetDefinitionEntities2(self):
        return self.picked

    def GetDisplayDimension(self):
        return self.dim


@pytest.fixture
def held(fake, monkeypatch):
    """A plate with its corner on the origin, a width of 50 mm and a driven height."""
    ts, sk = fake()
    ts.sketch([{"type": "line", "from": a, "to": b} for a, b in (([0, 0], [50, 0]), ([50, 0], [50, 30]))])
    monkeypatch.setattr(ts, "const_name", lambda prefix, v: v)
    width, height = FakeDimension(sk, 0.05), FakeDimension(sk, 0.03, driven=True)
    height.FullName = "D2@Sketch1@Part1.Part"
    a, b = sk.segments
    sk.relations = [FakeRelation(sk, "COINCIDENT", [FakePoint(99, 0, 0), a.pts[0]], picked=[a.pts[0], a.pts[0]]), FakeRelation(sk, "HORIZONTAL", [a]), FakeRelation(sk, "VERTICAL", [b]),
                    FakeRelation(sk, "DISTANCE", [*a.pts], dim=width)]
    dims = [width, height]
    monkeypatch.setattr(ts, "_dimensions", lambda doc, s: dims)
    sk.GetRelationsCount = lambda which: len(sk.relations)
    sk.DeleteRelation = lambda r: sk.relations.remove(r) is None
    sk.SelectByID2 = lambda name, kind, *rest: sk.log.append(name) is None

    def delete(options):
        gone = [d for d in dims if "@".join(d.FullName.split("@")[:2]) in sk.log]
        dims[:] = [d for d in dims if d not in gone]
        sk.relations = [r for r in sk.relations if r.dim not in gone or r.dim is None]
        return True

    sk.DeleteSelection2 = delete
    FakeSW.IsSame = lambda self, x, y: 1 if x is y else 2
    return ts, sk


def test_relations_are_listed_with_their_items(held):
    ts, sk = held
    assert ts._relation_rows(sk, sk, None) == [
        {"r": 0, "type": "coincident", "items": ["origin", "pt:0"]}, {"r": 1, "type": "horizontal", "items": ["seg:0"]}, {"r": 2, "type": "vertical", "items": ["seg:1"]},
        {"r": 3, "type": "distance", "items": ["pt:0", "pt:1"], "dimension": "D1@Sketch1", "value": 50, "unit": "mm"},
        {"type": "dimension", "dimension": "D2@Sketch1", "value": 30, "unit": "mm", "driven": True}]


def test_the_hidden_curve_of_an_equation_is_no_lost_edge(held, monkeypatch):
    ts, sk = held
    a, b = sk.segments
    gone, hidden = FakePoint(98, 5, 5), FakePoint(97, 6, 6)
    ours, lost = FakeRelation(sk, "ON_EDGE", [hidden, a]), FakeRelation(sk, "ON_EDGE", [gone, b])
    sk.relations = [ours, lost]
    sk.GetRelations = lambda which: [lost] if which == FakeSW.C.swDangling else [ours, lost]
    assert [r["items"] for r in ts._relation_rows(sk, sk, None)[:2]] == [["missing", "seg:0"], ["missing", "seg:1"]]
    monkeypatch.setattr(ts, "_equation_of", lambda s: {"y": "x"} if s is a else None)
    assert [r["items"] for r in ts._relation_rows(sk, sk, None)[:2]] == [["equation", "seg:0"], ["missing", "seg:1"]]
    assert [r["items"] for r in ts._relation_rows(sk, sk, "dangling")] == [["missing", "seg:1"]]


def test_relations_and_dimensions_are_deleted(held):
    ts, sk = held
    out = ts.modify_sketch([{"op": "delete_relation", "items": ["seg@25,0"], "type": "horizontal"}, {"op": "delete", "items": ["rel:0", "dim:D2"]}, {"op": "delete_relation", "items": ["rel:1"]}])["done"]
    assert out == [{"op": "delete_relation", "relations_deleted": ["horizontal"]}, {"op": "delete", "relations_deleted": ["coincident"], "dimensions_deleted": ["D2@Sketch1"]},
                   {"op": "delete_relation", "dimensions_deleted": ["D1@Sketch1"]}]  # the relation of a dimension goes with it
    assert [r.kind for r in sk.relations] == ["VERTICAL"] and len(sk.segments) == 2


@pytest.mark.parametrize("op,message", [
    ({"op": "delete_relation", "items": ["rel:7"]}, r"rel:7: the sketch has 4 relations, rel:0 to rel:3"),
    ({"op": "delete_relation", "items": ["seg@25,0"]}, "takes 'rel:N' .*not seg@25,0 alone"),
    ({"op": "delete_relation", "items": ["seg@25,0"], "type": "vertical"}, "has no vertical relation; it has horizontal"),
    ({"op": "delete", "items": ["dim:D9"]}, "no such dimension; it has D1@Sketch1, D2@Sketch1"),
    ({"op": "delete", "items": ["rel:0", "dim:D1", "seg@99,99"]}, "seg@99,99: the nearest one is"),  # the relation named first stays too
    ({"op": "delete", "items": ["rel:0", "feature:Boss-Extrude1"]}, r"takes segments and points .*of this sketch, and its pictures and blocks \(Sketch Picture1, Block1-1\), not feature:Boss-Extrude1\. .*feature_action"),
    ({"op": "delete", "items": ["Boss-Extrude1"]}, "not Boss-Extrude1"),
    ({"op": "delete", "items": ["origin"]}, "not origin"),
])
def test_what_is_not_there_is_not_deleted(held, op, message):
    ts, sk = held
    _things(sk)
    with pytest.raises(SwError, match=message):
        ts.modify_sketch([op])
    assert len(sk.relations) == 4 and len(ts._dimensions(sk, sk)) == 2 and not sk.picked()


class Thing(FakePoint):
    """A sketch picture with its feature, or an instance of a block."""

    def __init__(self, name):
        super().__init__(0, 0, 0)
        self.Name = name

    def GetFeature(self):
        return self

    def Select2(self, append, mark):
        return self.Select4(append, None)

    Select = Select4 = FakePoint.Select4


def _things(sk):
    things = [Thing("Sketch Picture1"), Thing("Block1-1")]
    sk.GetSketchPictures, sk.GetSketchBlockInstances = lambda: things[:1] if things[0].Name.startswith("S") else [], lambda: [t for t in things if t.Name.startswith("B")]
    return things


def test_pictures_and_blocks_of_the_sketch_are_deleted_by_name(fake):
    ts, sk = fake()
    ts.sketch([{"type": "line", "from": [0, 0], "to": [9, 0]}])
    things = _things(sk)
    lines = sk.DeleteSelection2

    def delete(options):
        things[:] = [t for t in things if not t.picked] or [Thing("none")]
        return lines(options)

    sk.DeleteSelection2 = delete
    ts.modify_sketch([{"op": "delete", "items": ["sketch picture1", "seg:0", "feature:Block1-1"]}])
    assert [t.Name for t in things] == ["none"] and not sk.segments


def test_a_delete_says_what_stayed(fake):
    ts, sk = fake()
    ts.sketch([{"type": "line", "from": [0, 0], "to": [9, 0]}, {"type": "line", "from": [0, 5], "to": [9, 5]}])
    keep = sk.points[2]
    sk.DeleteSelection2 = lambda options: [setattr(p, "picked", False) for p in [keep]] and FakeSketch.DeleteSelection2(sk, options)
    assert ts.modify_sketch([{"op": "delete", "items": ["seg:0", "pt@0,5"]}])["done"] == [{"op": "delete", "not_deleted": ["pt@0,5"], "segments_removed": 1}]
    with pytest.raises(SwError, match="SolidWorks did not delete pt@0,5"):
        ts.modify_sketch([{"op": "delete", "items": ["pt@0,5"]}])


@pytest.fixture
def plate(fake, monkeypatch):
    """A fully defined rectangle, 60 x 40 mm. Relations are handed out as SolidWorks does it: those between two items first,
    then those of one line, those of dimensions last, whatever their age, and as new objects every time."""
    ts, sk = fake()
    monkeypatch.setattr(ts, "const_name", lambda prefix, v: v)
    FakeSW.IsSame = lambda self, x, y: 1 if x is y else 2
    ts.sketch([{"type": "line", "from": a, "to": b} for a, b in (([0, 0], [60, 0]), ([60, 0], [60, 40]), ([60, 40], [0, 40]), ([0, 40], [0, 0]))])
    bottom, right, top, left = sk.segments
    height = FakeDimension(sk, 0.04)
    height.FullName = "D2@Sketch1@Part1.Part"
    sk.relations = [*(FakeRelation(sk, k, [s]) for k, s in (("HORIZONTAL", bottom), ("VERTICAL", right), ("HORIZONTAL", top), ("VERTICAL", left))),
                    FakeRelation(sk, "DISTANCE", [*bottom.pts], dim=FakeDimension(sk, 0.06)), FakeRelation(sk, "DISTANCE", [*left.pts], dim=height)]
    real = sk.relations

    def handed_out(which):
        out = []
        for r in sorted(real, key=lambda r: 2 if r.dim else len(r.items) == 1):
            out.append(FakeRelation(sk, r.kind, r.items, dim=r.dim))
            out[-1].real = r
        return out

    sk.GetRelations = handed_out
    sk.GetRelationsCount = lambda which: len(real)
    sk.DeleteRelation = lambda r: r.real in real and real.remove(r.real) is None
    sk.SketchAddConstraints = lambda kind: real.append(FakeRelation(sk, "SAMELENGTH", sk.picked()))
    sk.GetConstrainedStatus = lambda: 4 if any(r.kind == "SAMELENGTH" for r in real) else 3
    return ts, sk, real


def test_a_conflicting_relation_is_taken_out_again_and_nothing_else(plate):
    ts, sk, real = plate
    before = list(real)
    equal = {"op": "relation", "type": "equal", "items": ["seg@30,0", "seg@0,20"]}
    with pytest.raises(SwError, match=r"The equal relation conflicts with the sketch's existing relations or dimensions and was not added\."):
        ts.modify_sketch([equal])
    assert real == before  # the dimensions, which come last in the list, are still there

    sk.DeleteRelation = lambda r: False
    with pytest.raises(SwError, match=r"could not be taken out again cleanly\. Still there: equal \(seg:0, seg:3\)\. Look with list_sketch"):
        ts.modify_sketch([equal])
    assert real[:-1] == before
    del real[-1]

    # SolidWorks dropped one for it: then it is not clear which are new, and none is touched
    sk.SketchAddConstraints = lambda kind: (real.extend(FakeRelation(sk, "SAMELENGTH", sk.picked()) for _ in range(2)), real.remove(before[1]))
    with pytest.raises(SwError, match=r"Still there: equal \(seg:0, seg:3\), equal \(seg:0, seg:3\)\. Lost: vertical \(seg:1\)\."):
        ts.modify_sketch([equal])


def test_a_move_says_which_relations_it_cost(fake, monkeypatch):
    ts, sk = fake()
    monkeypatch.setattr(ts, "const_name", lambda prefix, v: v)
    ts.sketch([{"type": "line", "from": [0, 0], "to": [9, 0]}])
    line = sk.segments[0]
    sk.relations = [FakeRelation(sk, "COINCIDENT", [line.pts[0]]), FakeRelation(sk, "HORIZONTAL", [line])]

    def shift(copy, n, keep, x, y, z, dx, dy, dz):
        for p in line.pts:
            p.X, p.Y = p.X + dx, p.Y + dy
        sk.relations = sk.relations[1:]

    sk.MoveOrCopy = shift
    go = {"op": "move", "items": ["seg:0"], "by": [0, 5]}
    assert ts.modify_sketch([go])["done"][0]["relations_removed"] == {"coincident": 1}
    sk.relations = [sk.relations[0], None]  # SolidWorks can hand out empty places
    assert ts.modify_sketch([go])["done"][0]["relations_removed"] == {"horizontal": 1}


# ------------------------------------------------------------------------------------------ the mirror operation


def _reflect(sk, wrong=False):
    """SketchMirror about the last selected line, for lines."""
    def go():
        *items, axis = [s for s in sk.segments if s.picked]
        (a, b) = axis.pts
        t = math.atan2(b.Y - a.Y, b.X - a.X)
        for s in items:
            pts = [(p.X - a.X, p.Y - a.Y) for p in s.pts]
            c, d = math.cos(2 * t), math.sin(2 * t)
            sk._new("line", *[(a.X + c * x + d * y + wrong, a.Y + d * x - c * y, 0) for x, y in pts])
            sk.relations.append(FakeRelation(sk, "SYMMETRIC", [s, sk.segments[-1], axis]))
    return go


def test_mirror_about_a_line_of_the_sketch(fake, monkeypatch):
    ts, sk = fake()
    monkeypatch.setattr(ts, "const_name", lambda prefix, v: v)
    FakeSW.IsSame = lambda self, x, y: 1 if x is y else 2
    ts.sketch([{"type": "line", "from": [10, 0], "to": [30, 5]}, {"type": "line", "from": [0, 0], "to": [40, 40]}])
    go = {"op": "mirror", "items": ["seg@20,2.5"], "about": "seg@20,20"}
    sk.SketchMirror = _reflect(sk)
    assert ts.modify_sketch([go])["done"] == [{"op": "mirror", "symmetric_relations": 1, "segments_added": 1}]
    assert ((0, 10), (5, 30)) in _mm(sk)
    for x, message in (({"about": "seg@20,2.5"}, "among the items"), ({"about": ""}, "needs about: 'x' or 'y'"), ({"about": "edge:3"}, "needs about"), ({"items": []}, "needs items"), ({"items": ["origin"]}, "takes segments and points")):
        with pytest.raises(SwError, match=message):
            ts.modify_sketch([{**go, **x}])
    ts.sketch([{"type": "line", "from": [50, 0], "to": [60, 0]}])
    sk.SketchMirror = _reflect(sk, wrong=True)
    with pytest.raises(SwError, match="did not draw the mirror image of seg@55,0. Nothing was mirrored"):
        ts.modify_sketch([{**go, "items": ["seg@55,0"]}])
    assert len(sk.segments) == 4
    with pytest.raises(SwError, match="mirror works in 2D sketches only"):
        sk.is3d = True
        ts.modify_sketch([{**go, "items": ["seg:0"]}])


# ------------------------------------------------------------------------------------------ the check of a sketch


def test_check_says_what_is_wrong_and_where(fake, monkeypatch):
    ts, sk = fake()
    monkeypatch.setattr(ts, "const_name", lambda prefix, v: v)
    ts.sketch([{"type": "line", "from": a, "to": b} for a, b in (([0, 0], [40, 0]), ([40, 0], [40, 30]), ([40, 30], [0, 0.02]))])

    class Contour:
        def IsClosed(self):
            return self.closed

        def GetSketchSegments(self):
            return sk.segments[:3]

    Contour.closed = False
    sk.GetSketchContours = lambda: [Contour()]
    status = {"BOSSEXTRUDE": "WrongOpen", "BOSSREVOLVE": "WrongOpen"}
    ts.SW.C = type("C", (FakeSW.C,), {f"swSketchCheckFeature_{k}": k for k in status})
    sk.CheckFeatureUse = lambda what, a, b: (status[what], 0, 0)
    out = ts._check(sk)
    assert out == {"usable_for_extrude": False, "usable_for_revolve": False, "problem": "the contour is open: join its ends (open_ends)",
                   "open_ends": [{"at": [0, 0], "segment": 0, "gap": 0.02, "nearest_end": [0, 0.02]}, {"at": [0, 0.02], "segment": 2, "gap": 0.02, "nearest_end": [0, 0]}],
                   "contours": [{"closed": False, "segments": [0, 1, 2]}]}
    Contour.closed, status = True, dict.fromkeys(status, "OK")
    sk.CheckFeatureUse = lambda what, a, b: (status[what], 0, 1)
    assert ts._check(sk)["revolve_note"] == "no centerline: give revolve an axis"
    for x, usable in ((20, False), (50, True), (40, True)):  # through the profile, beside it, along its edge
        sk.CreateLine(x / 1000, -0.01, 0, x / 1000, 0.05, 0).ConstructionGeometry = True
        got = ts._check(sk)
        sk.segments.pop()
        assert got["usable_for_extrude"] and got["usable_for_revolve"] is usable and ("both sides" in got.get("problem", "")) is not usable


def test_a_weight_stands_beside_its_control_point(fake, monkeypatch):
    """A quarter circle; with points multiplied by their weights SolidWorks draws another curve."""
    ts, _ = fake()
    monkeypatch.setattr(ts, "_doubles", list)
    data = SimpleNamespace(SetControlPoints=lambda v: setattr(data, "points", v), SetKnotPoints=lambda v: None)
    sm = SimpleNamespace(CreateSplineParamData=lambda: data, CreateSplinesByEqnParams2=lambda d: ["drawn"])
    assert ts._curve(sm, ("spline", 2, [0, 0, 0, 1, 1, 1], [(20, 0), (20, 20), (0, 20)], (1, 0.5, 1))) == "drawn"
    assert data.Dimension == 4 and data.points == pytest.approx([0.02, 0, 0, 1, 0.02, 0.02, 0, 0.5, 0, 0.02, 0, 1])


def test_the_handles_of_a_spline_are_on_while_its_tangent_is_set(fake, monkeypatch):
    """With the user's option for them off, the handles take neither angle nor weight, and SolidWorks says nothing."""
    from solidworks_mcp import tools_doc

    ts, _ = fake()
    monkeypatch.setattr(tools_doc, "SW", ts.SW)
    monkeypatch.setattr(ts.SW.C, "swDisplayAllSplineHandles", 233, raising=False)
    handle = SimpleNamespace(X=0.0, Y=0.0, Z=0.0)
    seg = SimpleNamespace(GetType=lambda: 3, GetSplineHandles=lambda: [handle])
    monkeypatch.setattr(ts, "_sketch_item", lambda sk, ref: seg)
    op = {"op": "spline_tangent", "items": ["seg:0"], "at": [0, 0], "angle": 20}
    for option in (False, True):
        ts.SW.toggles[233], seen = option, []
        monkeypatch.setattr(ts, "_tangent", lambda *a, seen=seen: seen.append(ts.SW.toggles[233]) or {"tangent_deg": 20})
        assert ts.modify_sketch([op])["done"][0]["tangent_deg"] == 20 and seen == [True] and ts.SW.toggles[233] is option
        with pytest.raises(SwError, match="not a fit point"):
            ts.modify_sketch([{**op, "at": [5, 5]}])
        assert ts.SW.toggles[233] is option


def test_a_construction_line_through_an_outline_parts_no_region(fake):
    ts, sk = fake()
    ts.SW.C = type("C", (FakeSW.C,), {"swSketchCheckFeature_BOSSEXTRUDE": 1, "swSketchCheckFeatureStatus_OK": 0, "swSelFACES": 2})
    sk.GetReferenceEntity = lambda kind: (None, 4)
    sk.GetSketchRegionCount = lambda: 3  # SolidWorks counts one on either side of the line
    for answer, regions in (((0, 0, 2), 2), ((12, 0, 0), 3)):  # the outlines counted by the check, and one that finds a fault
        sk.CheckFeatureUse = lambda *what, answer=answer: answer
        assert ts._closed_regions(sk) == regions


def test_grid_of_one_row_needs_one_pitch(fake):
    ts, sk = fake()
    ts.sketch([{"type": "circle_grid", "origin": [0, 0], "count": [3, 1], "pitch": [-5, 0], "diameter": 2}])
    assert [round(s.pts[0].X * 1000, 6) for s in sk.segments] == [0, -5, -10]


# ------------------------------------------------------------------------------------------ editing a sketch without SolidWorks


def _mm(sk) -> set[tuple]:
    """The lines of a fake sketch in mm, as pairs of end points without a direction."""
    return {tuple(sorted(tuple(round(v * 1000, 4) + 0.0 for v in (p.X, p.Y)) for p in s.pts)) for s in sk.segments if s.kind == "line"}


def test_a_failed_operation_says_what_was_done_before(fake):
    ts, sk = fake()
    ts.sketch([{"type": "line", "from": [0, 0], "to": [9, 0]}, {"type": "line", "from": [0, 5], "to": [9, 5]}])
    with pytest.raises(SwError, match=r"operations\[1\] \(delete\): seg@4,9: the nearest one is 9\.000 mm away.*Already applied: \[\{'op': 'delete', 'segments_removed': 1\}\]"):
        ts.modify_sketch([{"op": "delete", "items": ["seg@4,5"]}, {"op": "delete", "items": ["seg@4,9"]}])
    assert _mm(sk) == {((0, 0), (9, 0))}
    with pytest.raises(SwError, match=r"operations\[0\] \(set_point\): an argument is missing or has the wrong form .* No earlier operation was applied"):
        ts.modify_sketch([{"op": "set_point", "items": ["pt@0,0"], "to": ["left", 1]}])


@pytest.mark.parametrize("op,is3d,message", [
    ({"op": "delete"}, False, "delete needs items"),
    ({"op": "pattern", "items": [], "count": 3}, False, "pattern needs items"),
    ({"op": "move", "items": ["seg:0"]}, False, r"move needs by:\[x, y\] in sketch mm, how far to go"),
    ({"op": "move", "items": ["seg:0"], "by": [1, 2]}, True, r"move needs by:\[x, y, z\] in model mm"),
    ({"op": "move", "items": ["seg:0"], "by": [1, 2, 3]}, False, r"by:\[x, y\]"),
    ({"op": "copy", "items": ["seg:0"], "by": [0, 0]}, False, "a distance other than zero"),
    ({"op": "trim"}, False, r"trim needs at:\[x, y\]"),
    ({"op": "split", "at": [1, 1]}, True, r"split needs at:\[x, y, z\]"),
    ({"op": "rotate", "items": ["seg:0"], "center": [0, 0]}, False, "an angle other than zero"),
    ({"op": "pattern", "items": ["seg:0"], "center": [0, 0], "count": 1}, False, "at least 2"),
    ({"op": "pattern", "items": ["seg:0"], "count": [3, 2], "spacing": 5}, False, "spacing"),
    ({"op": "offset", "items": ["seg:0"], "distance": 2}, True, "offset works in 2D sketches only"),
    ({"op": "fillet", "items": ["pt:0"], "radius": 0}, False, "fillet needs radius"),
    ({"op": "dimension", "items": ["seg:0"], "value": 0}, False, "value must be above 0"),
    ({"op": "dimension", "items": ["seg:0"], "value": -5}, False, "value must be above 0"),
    ({"op": "relation", "type": "merge", "items": ["pt:0"]}, False, "merge needs two or more points"),
    ({"op": "construction", "items": ["pt:0"]}, False, "construction takes segments"),
    ({"op": "rotate", "items": ["seg:0"], "angle": 60, "count": 5}, False, "count is the number of copies, so it needs copy:true"),
    ({"op": "rotate", "items": ["seg:0"], "angle": 60, "axis": [1, 0, 0]}, False, "axis is for 3D sketches"),
    ({"op": "pattern", "items": ["seg:0"], "center": [0, 0], "count": 4, "spacing": [5, 5]}, False, "not both"),
    ({"op": "move", "items": ["seg:0"], "by": [0, 5], "copy": True}, False, r"move does not take copy; it takes items, by, keep_relations\."),
    ({"op": "offset", "items": ["seg:0"], "distance": 2, "bothsides": True}, False, r"bothsides \(did you mean both_sides\?\)"),
    ({"op": "turn", "items": ["seg:0"]}, False, "Unknown sketch operation 'turn'. Use delete, delete_relation, move"),
    ({"op": "picture", "file": "a.png", "width": -5}, False, "picture needs file"),
    ({"op": "picture", "file": "a.png", "width": 5, "at": [1]}, False, r"picture needs at:\[x, y\]"),
    ({"op": "insert_block", "file": "a.sldblk", "at": 5}, False, r"insert_block needs at:\[x, y\]"),
])
def test_operations_that_cannot_work_change_nothing(fake, op, is3d, message):
    ts, sk = fake(is3d=is3d)
    sk.CreateLine(0, 0, 0, 0.009, 0, 0)
    with pytest.raises(SwError, match=message):
        ts.modify_sketch([op])
    assert _mm(sk) == {((0, 0), (9, 0))}


def test_all_operations_are_looked_at_before_the_first_is_done(fake):
    ts, sk = fake()
    sk.CreateLine(0, 0, 0, 0.009, 0, 0)
    with pytest.raises(SwError, match=r"operations\[1\] \(fillet\): fillet does not take r \(did you mean radius\?\); it takes items, radius\. None of the operations was applied\."):
        ts.modify_sketch([{"op": "delete", "items": ["seg:0"]}, {"op": "fillet", "items": ["pt:0"], "r": 2}])
    assert len(sk.segments) == 1


# ------------------------------------------------------------------------------------------ blocks


class FakeBlock(Thing):
    """A block definition and its feature in one object; it has no `Definition`, as an instance would."""

    kind, center, turned = "circle", (0, 0), 0.0

    def __init__(self, name, file="", content=b""):
        super().__init__(name)
        self.FileName, self.content, self.LinkToFile, self.placed, self.radius = file, content, False, 0, 0.004

    def GetInstanceCount(self):
        return self.placed

    def GetInstances(self):
        c, s = math.cos(self.turned), math.sin(self.turned)
        return [SimpleNamespace(BlockToSketchTransform=SimpleNamespace(ArrayData=[c, s, 0, -s, c, 0, 0, 0, 1, 0, 0, 0, 1]))]

    def GetSketch(self):
        sk = FakeSketch()
        if self.kind == "point":
            sk.points.append(FakePoint(0, *self.center))
        else:
            sk._new(self.kind, self.center, radius=self.radius)
        return sk

    def Save(self, file):
        """As in SolidWorks the definition does not learn where it was saved."""
        Path(file).write_bytes(self.content)
        return True


@pytest.fixture
def blocks(fake, monkeypatch, tmp_path):
    from solidworks_mcp import registry
    from solidworks_mcp.config import Settings

    ts, sk = fake()
    registry.configure(Settings(workspace=tmp_path, audit_enabled=False))
    monkeypatch.setattr(ts, "_BLOCK_FILES", {})
    monkeypatch.setattr(ts, "_doubles", list)
    defs = []

    def place(d, *a):
        d.placed += 1
        return d

    def make(name, *a):
        defs.append(FakeBlock(name, *a))
        return place(defs[-1])

    sk.GetPathName, sk.GetTitle = lambda: "", lambda: "Part1"
    sk.GetSketchBlockDefinitions = lambda: defs
    sk.InsertSketchBlockInstance = place
    sk.MakeSketchBlockFromFile = lambda at, file, linked, *a: make(Path(file).stem, file, Path(file).read_bytes())  # which it does once per file
    sk.MakeSketchBlockFromSelected = lambda at: make(f"Block{len(defs) + 1}", "", b"made here")
    ts.SW.GetMathUtility = lambda: type("Math", (), {"CreatePoint": staticmethod(lambda p: p)})
    ts.sketch([{"type": "circle", "center": [0, 0], "radius": 4}])
    return ts, sk, defs, tmp_path


def test_a_block_file_that_changed_is_not_placed_in_its_old_form(blocks):
    ts, sk, defs, folder = blocks
    file, go = folder / "hole.sldblk", {"op": "insert_block", "file": "hole.sldblk", "at": [10, 0]}
    file.write_bytes(b"4 mm")
    for _ in range(2):
        assert ts.modify_sketch([go])["done"] == [{"op": "insert_block", "block": "hole.sldblk"}]
    assert len(defs) == 1 and defs[0].placed == 2
    file.write_bytes(b"6 mm")
    with pytest.raises(SwError, match="hole.sldblk has changed since this document took it in.*under another file name"):
        ts.modify_sketch([go])
    assert defs[0].placed == 2
    ts._BLOCK_FILES.clear()  # taken in by someone else, or before this server started: nobody knows whether it changed
    assert "placed as this document already has it" in ts.modify_sketch([go])["done"][0]["note"]
    # a block saved over the file is what the file holds now
    ts.modify_sketch([{"op": "block", "items": ["seg:0"], "save_as": "hole.sldblk", "overwrite": True}, go])
    assert [d.placed for d in defs] == [3, 2]


def test_a_block_saved_here_is_placed_as_long_as_it_is_what_the_file_holds(blocks, monkeypatch):
    ts, sk, defs, folder = blocks
    file, go = folder / "hole.sldblk", {"op": "insert_block", "file": "hole.sldblk", "at": [10, 0]}
    save = {"op": "block", "items": ["seg:0"], "save_as": "hole.sldblk", "overwrite": True}

    def placed(*ops):
        """How often each block is in the sketch after these operations and the insertion; those read from the file by their content."""
        ts.modify_sketch([*ops, go])
        return [(d.content.decode() if d.FileName else d.Name, d.placed) for d in defs]

    def afresh():
        defs.clear()
        ts._BLOCK_FILES.clear()
        ts.modify_sketch([save])

    assert placed(save) == [("Block1", 2)]
    file.write_bytes(b"6 mm")  # by another program: SolidWorks has not read it in this document
    assert placed() == [("Block1", 2), ("6 mm", 1)]
    file.write_bytes(b"made here")  # the older version comes back, and is that block
    assert placed() == [("Block1", 3), ("6 mm", 1)]
    file.write_bytes(b"8 mm")
    with pytest.raises(SwError, match="hole.sldblk has changed since this document took it in"):
        ts.modify_sketch([go])
    # the part is closed without saving, and a new block gets the name of the one that was saved
    afresh()
    defs.clear()
    assert placed({"op": "block", "items": ["seg:0"]}) == [("Block1", 1), ("made here", 1)]
    # it is made in SolidWorks itself, or the block is edited there
    for kind, change in (("circle", {"radius": 0.005}), ("point", {"center": (0.001, 0)})):
        monkeypatch.setattr(FakeBlock, "kind", kind)
        afresh()
        vars(defs[0]).update(change)
        assert placed() == [("Block1", 1), ("made here", 1)]
    # a text can be another one without a sign of it
    monkeypatch.setattr(FakeBlock, "kind", "text")
    afresh()
    assert placed() == [("Block1", 1), ("made here", 1)]
    # SolidWorks links only what it reads from the file
    afresh()
    ts.modify_sketch([{**go, "linked": True}])
    assert [bool(d.FileName) for d in defs] == [False, True]


def test_copies_of_a_block_are_turned_as_its_items_are(blocks, monkeypatch):
    """SolidWorks lays the axes of a block along one of its lines, here at 7.6 degrees, and counts the angle of an instance from them."""
    ts, sk, defs, folder = blocks
    angles, put = [], sk.InsertSketchBlockInstance
    sk.InsertSketchBlockInstance = lambda d, at, scale, angle: angles.append(round(math.degrees(angle), 6)) or put(d)
    go = {"op": "block", "items": ["seg:0"], "copies": [[20, 0], [40, 0]], "angle": 30, "save_as": "a.sldblk"}
    assert "note" not in ts.modify_sketch([go])["done"][0] and angles == [30, 30]
    monkeypatch.setattr(FakeBlock, "turned", math.radians(-7.594643))
    done = ts.modify_sketch([{**go, "save_as": "b.sldblk"}])["done"][0]
    assert angles[2:] == [22.405357, 22.405357] and "insert_block needs angle=-7.594643 to place it like this" in done["note"]
    assert "note" not in ts.modify_sketch([{**go, "save_as": None}])["done"][0]


def test_a_block_in_the_document_is_linked_when_asked(blocks):
    ts, sk, defs, folder = blocks
    (folder / "hole.sldblk").write_bytes(b"4 mm")
    go = {"op": "insert_block", "file": "hole.sldblk", "at": [10, 0]}
    ts.modify_sketch([go, {**go, "linked": True}])
    assert defs[0].LinkToFile is True and defs[0].placed == 2
    ts.modify_sketch([go])  # not asked: stays as it is
    assert defs[0].LinkToFile is True
    type(defs[0]).LinkToFile = property(lambda self: True, lambda self, v: None)
    try:
        with pytest.raises(SwError, match="did not unlink the block .*nothing was placed"):
            ts.modify_sketch([{**go, "linked": False}])
    finally:
        del type(defs[0]).LinkToFile
    assert defs[0].placed == 3


def test_a_block_is_checked_before_it_is_made(blocks):
    ts, sk, defs, folder = blocks
    go = {"op": "block", "items": ["seg:0"]}
    for x, message in (({"copies": [[20, 0], [40]]}, r"block needs copies:\[x, y\] .*one such point for each copy"), ({"copies": [20, 0]}, "one such point for each copy"), ({"base": 5}, r"block needs base:\[x, y\]"), ({"angle": "up"}, "wrong form")):
        with pytest.raises(SwError, match=message):
            ts.modify_sketch([{**go, **x}])
    assert not defs
    put = sk.InsertSketchBlockInstance
    sk.InsertSketchBlockInstance = lambda d, at, *a: put(d) if at[0] < 0.03 else None
    with pytest.raises(SwError, match=r"could not place a block instance at \[40\.0, 0\.0\]\. The items are a block now \(Block1\), with 1 of 2 copies placed; that stays in the sketch\."):
        ts.modify_sketch([{**go, "copies": [[20, 0], [40, 0]]}])
    FakeBlock.Save, save = lambda self, file: False, FakeBlock.Save
    try:
        with pytest.raises(SwError, match=r"could not save the block to .*a\.sldblk\. The items are a block now \(Block2\), with 1 of 1 copies placed"):
            ts.modify_sketch([{**go, "copies": [[20, 0]], "save_as": "a.sldblk"}])
    finally:
        FakeBlock.Save = save


# ------------------------------------------------------------------------------------------ moving and copying


def test_items_that_did_not_move_are_reported(fake):
    ts, sk = fake()
    ts.sketch([{"type": "line", "from": [0, 0], "to": [9, 0]}])
    go = {"op": "move", "items": ["seg:0"], "by": [0, 5]}
    sk.MoveOrCopy = lambda *a: None
    with pytest.raises(SwError, match="did not move the items: relations or dimensions hold them"):
        ts.modify_sketch([go])

    def shift(copy, n, keep, x, y, z, dx, dy, dz):
        for p in sk.segments[0].pts[1:]:  # one end is held
            p.X, p.Y = p.X + dx, p.Y + dy

    sk.MoveOrCopy = shift
    with pytest.raises(SwError, match=r"a point is at \[0.0, 0.0\] instead of \[0.0, 5.0\]"):
        ts.modify_sketch([go])


def _circular(sk, asked, sign=1):
    """CreateCircularSketchStepAndRepeat as SolidWorks 2026 does it: about a point `radius` away in the direction `angle` from the
    middle of the box round the items, clockwise."""
    def call(radius, angle, count, step, *rest):
        asked.append((round(radius * 1000, 6), round(math.degrees(angle), 6), count, round(math.degrees(step), 6)))
        seed = [s for s in sk.segments if s.picked]
        xs, ys = [p.X for s in seed for p in s.pts], [p.Y for s in seed for p in s.pts]
        c = ((min(xs) + max(xs)) / 2 + radius * math.cos(angle), (min(ys) + max(ys)) / 2 + radius * math.sin(angle))
        for k in range(1, count):
            a = -k * step * sign
            for s in seed:
                q = [(c[0] + (p.X - c[0]) * math.cos(a) - (p.Y - c[1]) * math.sin(a), c[1] + (p.X - c[0]) * math.sin(a) + (p.Y - c[1]) * math.cos(a), 0) for p in s.pts]
                sk._new("line", *q)
    return call


def test_circular_pattern_turns_about_the_given_centre(fake):
    ts, sk = fake()
    for a, b in (([25, -2], [35, -2]), ([35, -2], [35, 2]), ([35, 2], [25, 2]), ([25, 2], [25, -2])):
        ts.sketch([{"type": "line", "from": a, "to": b}])
    asked = []
    sk.CreateCircularSketchStepAndRepeat = _circular(sk, asked)
    out = ts.modify_sketch([{"op": "pattern", "items": [f"seg:{i}" for i in range(4)], "center": [0, 0], "count": 4}])
    assert asked == [(30, 180, 4, -90)] and out["done"] == [{"op": "pattern", "segments_added": 12}]
    assert {((-2, 25), (2, 25)), ((-2, 35), (2, 35)), ((-35, -2), (-25, -2)), ((-2, -35), (-2, -25))} <= _mm(sk)


def test_part_of_a_circle_is_patterned_counterclockwise(fake):
    ts, sk = fake()
    ts.sketch([{"type": "line", "from": [10, 0], "to": [20, 0]}])
    asked = []
    sk.CreateCircularSketchStepAndRepeat = _circular(sk, asked)
    ts.modify_sketch([{"op": "pattern", "items": ["seg:0"], "center": [0, 0], "count": 3, "angle": 90}])
    assert asked == [(15, 180, 3, -45)] and ((0, 10), (0, 20)) in _mm(sk)


def test_copies_in_the_wrong_place_are_taken_back(fake):
    ts, sk = fake()
    ts.sketch([{"type": "line", "from": [10, 0], "to": [20, 0]}])
    sk.CreateCircularSketchStepAndRepeat = _circular(sk, [], sign=-1)
    sk.RotateOrCopy = lambda *a: None
    with pytest.raises(SwError, match="did not place copy 1 of the items where it belongs. No copy was kept"):
        ts.modify_sketch([{"op": "pattern", "items": ["seg:0"], "center": [0, 0], "count": 3, "angle": 90}])
    assert _mm(sk) == {((10, 0), (20, 0))}


class FakeDimension:
    """IDisplayDimension and IDimension in one object."""

    FullName = "D1@Sketch1@Part1.Part"

    def __init__(self, sketch, value, driven=False, status=0, solves=True):
        self.sketch, self.value, self.status, self.solves = sketch, value, status, solves
        self.DrivenState, self.picked, self.pts = 1 if driven else 2, False, ()

    def GetDimension2(self, i):
        return self

    def GetType(self):
        return 0

    def GetSystemValue3(self, *a):
        return (self.value,)

    def SetSystemValue3(self, value, *a):
        if not self.status:
            self.value = value
            self.sketch.GetConstrainedStatus = lambda: 2 if self.solves or value == 0.05 else 6
        return self.status


@pytest.mark.parametrize("dim,value,message", [
    ({"driven": True}, 60, r"already defined there \(it measures 50 mm\), so 60 mm cannot be set .*The dimension was not kept"),
    ({"status": 2}, 60, r"rejected 60 mm \(it measures 50 mm\): that is not a possible value here\. The dimension was not kept"),
    ({"solves": False}, 60, "With 60 mm the sketch cannot be solved together with its other relations and dimensions. The dimension was not kept"),
])
def test_a_refused_dimension_does_not_stay(fake, dim, value, message):
    ts, sk = fake()
    ts.sketch([{"type": "line", "from": [0, 0], "to": [30, -40]}])
    dims, at = [], []

    def add(x, y, z):
        assert ts.SW.toggles == {10: False, 100: False, 101: True, 249: True}  # no dialog can come up
        at.append((round(x * 1000), round(y * 1000)))
        dims.append(FakeDimension(sk, 0.05, **dim))
        return dims[-1]

    sk.AddDimension2 = add
    sk.SelectByID2 = lambda name, kind, *a: (name, kind) == ("D1@Sketch1", "DIMENSION")
    sk.DeleteSelection2 = lambda options: dims.pop() is not None
    with pytest.raises(SwError, match=message):
        ts.modify_sketch([{"op": "dimension", "items": ["seg:0"], "value": value}])
    assert not dims and at == [(5, 5)]
    assert ts.SW.toggles == {10: True, 100: True, 101: False, 249: True}


def test_dimensions_say_what_they_measured(fake):
    ts, sk = fake()
    ts.sketch([{"type": "line", "from": [0, 0], "to": [30, -40]}])
    sk.AddDimension2 = lambda *p: FakeDimension(sk, 0.05)
    assert ts.modify_sketch([{"op": "dimension", "items": ["seg:0"], "value": 60}])["done"] == [
        {"op": "dimension", "dimension": "D1@Sketch1", "value": 60, "unit": "mm", "was": 50}]
    sk.AddDimension2 = lambda *p: FakeDimension(sk, 0.05, driven=True)
    assert ts.modify_sketch([{"op": "dimension", "items": ["seg:0"]}])["done"] == [
        {"op": "dimension", "driven": True, "dimension": "D1@Sketch1", "value": 50, "unit": "mm"}]


@pytest.mark.parametrize("deg", [1, 60, 120, 179, -60, -120])
def test_angle_text_goes_between_the_lines(deg):
    a = math.radians(deg)
    for scale in (1, -1):  # whichever way the lines are drawn
        lines = [[[5, 5, 0], [35, 5, 0]], [[5, 5, 0], [5 + 20 * math.cos(a), 5 + 20 * math.sin(a), 0]]]
        x, y, z = shapes.wedge(*[line[::scale] for line in lines])
        assert math.degrees(math.atan2(y - 5, x - 5)) == pytest.approx(deg / 2) and math.hypot(x - 5, y - 5) == pytest.approx(10) and z == 0


def test_parallel_and_crossing_lines():
    assert shapes.wedge([[0, 0], [30, 0]], [[0, 5], [30, 5]]) is None
    x, y = shapes.wedge([[-10, 0], [10, 0]], [[0, -10], [0, 10]])
    assert abs(x) == pytest.approx(abs(y)) and math.hypot(x, y) == pytest.approx(5)


def test_turning_about_an_axis_in_space():
    from solidworks_mcp.tools_sketch import _turned

    assert _turned([2, 1, 5], [1, 1, 0], [0, 0, 1], math.pi / 2) == pytest.approx([1, 2, 5])
    assert _turned([3, 4, 0], [0, 4, 0], [0, 1, 0], math.pi / 2) == pytest.approx([0, 4, -3])


def test_arc_centre_and_box():
    # ends rounded to a hundredth of a millimetre: the centre gives way, not the ends
    c = shapes.arc_centre((0, 0), (10, 0), (7.07, 7.07))
    assert math.dist(c, (10, 0)) == pytest.approx(math.dist(c, (7.07, 7.07)), abs=1e-12) and math.hypot(*c) < 0.003
    box = shapes.arc_reach((0, 0), 10, (0, -10), (0, 10))  # the right half
    assert (min(p[0] for p in box), max(p[0] for p in box)) == pytest.approx((0, 10))
    full = shapes.arc_reach((1, 2), 3)
    assert (min(p[0] for p in full), max(p[1] for p in full)) == (-2, 5)


@pytest.mark.parametrize("way", [1, -1])
def test_the_middle_of_an_arc_is_on_it_whichever_way_it_runs(fake, way):
    ts, sk = fake()
    arc = FakeArc(1, (30, 0), (40, 0), (30, 10), way)  # a quarter counterclockwise, three quarters clockwise
    a = math.radians(45 if way == 1 else 225)
    assert ts._item_xyz(arc) == pytest.approx([30 + 10 * math.cos(a), 10 * math.sin(a), 0])
    row = ts._seg_geom(FakeArc(1, (0.03, 0), (0.04, 0), (0.03, 0.01), way))
    assert (row["start"], row["end"], row["direction"]) == ([40, 0], [30, 10], "ccw" if way == 1 else "cw")


def test_mirror_of_a_clockwise_arc_is_recognised(fake, monkeypatch):
    ts, sk = fake()
    monkeypatch.setattr(ts, "const_name", lambda prefix, v: v)
    FakeSW.IsSame = lambda self, x, y: 1 if x is y else 2
    sk.CreateLine(0, -0.04, 0, 0, 0.04, 0)
    sk.segments.append(FakeArc(5, (0.03, 0), (0.04, 0), (0.03, -0.01), -1))
    sk.SketchMirror = lambda: sk.segments.append(FakeArc(6, (-0.03, 0), (-0.04, 0), (-0.03, -0.01), 1))
    assert ts.modify_sketch([{"op": "mirror", "items": ["seg:1"], "about": "seg:0"}])["done"][0]["segments_added"] == 1


HALF = [(0, 0), (20, 0), (0, 10), (20, 0), (-20, 0)]  # centre, an end of each axis, start and end of what is drawn


def test_part_of_an_ellipse():
    for minor in ((0, 10), (0, -10)):  # either end of the axis
        upper, lower = (shapes.ellipse_path(HALF[0], HALF[1], minor, *HALF[3:], ccw) for ccw in (True, False))
        assert upper[len(upper) // 2] == pytest.approx((0, 10)) and lower[len(lower) // 2] == pytest.approx((0, -10))
        assert upper[0] == lower[0] == (20, 0) and upper[-1] == lower[-1] == (-20, 0)
        assert min(p[1] for p in upper) == pytest.approx(0, abs=1e-9) and all((x / 20) ** 2 + (y / 10) ** 2 == pytest.approx(1) for x, y in upper + lower)
    # turned by 30 degrees, a quarter of it: the box from its extremes is the box of many points on it
    c, s = math.cos(math.radians(30)), math.sin(math.radians(30))
    turned = [(3 + x * c - y * s, 4 + x * s + y * c) for x, y in (*HALF[:4], (0, 10))]
    for e in (turned[:3], (*turned, True), (*turned, False)):
        reach, fine = shapes.ellipse_reach(*e), shapes.ellipse_path(*e, steps=20000)
        for i in (0, 1):
            assert (min(p[i] for p in reach), max(p[i] for p in reach)) == pytest.approx((min(p[i] for p in fine), max(p[i] for p in fine)), abs=1e-5)


def test_a_trimmed_ellipse_is_not_a_whole_one(fake):
    ts, sk = fake()
    m = [(x / 1000, y / 1000) for x, y in HALF]
    upper, lower = (FakeArc(k, m[0], *m[3:], way, m[1:3]) for k, way in ((1, 1), (2, -1)))
    row = ts._seg_geom(upper)
    assert {k: v for k, v in row.items() if k != "_pick"} == {"type": "ellipse", "center": [0, 0], "radius_x": 20, "radius_y": 10, "angle": 0, "start": [20, 0], "end": [-20, 0], "direction": "ccw"}
    assert ts._dist(row, (0, 10)) < 0.01 and ts._dist(row, (0, -10)) == pytest.approx(20, abs=0.01)  # where it was trimmed away there is nothing to pick
    assert min(p[1] for p in ts._reach(upper)) == pytest.approx(0, abs=1e-12) and min(p[1] for p in ts._reach(lower)) == pytest.approx(-0.01)
    assert ts._on_item(upper)[1] == pytest.approx([0, 0.01, 0]) and ts._on_item(lower)[1] == pytest.approx([0, -0.01, 0])
    sk.segments = [upper]
    before = ts._signature(sk)
    sk.segments = [lower]
    assert ts._signature(sk) != before
    # with a line across it is an outline, which the check goes round; a whole ellipse is one by itself
    line = sk._new("line", (-0.02, 0, 0), (0.02, 0, 0))
    assert _faults({0: ts._shape(upper), 1: ts._shape(line)}) == {}
    assert _faults({0: ts._shape(upper)})
    assert _faults({0: ts._shape(FakeArc(3, m[0], m[1], m[1], 1, m[1:3]))}) == {}


def test_rectangle_is_four_lines_with_relations(fake, monkeypatch):
    ts, sk = fake()
    added = []

    class Relations:
        def AddRelation(self, lines, kind):
            added.append((sk.segments.index(lines[0]), kind))
            return object()

    sk.RelationManager = Relations()
    monkeypatch.setattr(ts, "_dispatches", list)
    ts.SW.C.swConstraintType_HORIZONTAL, ts.SW.C.swConstraintType_VERTICAL = "level", "upright"
    ts.sketch([{"type": "rectangle", "corner1": [50, 30], "corner2": [0, 0]}])
    ends = [tuple(tuple(round(v * 1000) for v in (p.X, p.Y)) for p in s.pts) for s in sk.segments]
    assert ends == [((50, 30), (0, 30)), ((50, 30), (50, 0)), ((50, 0), (0, 0)), ((0, 30), (0, 0))]
    assert added == [(1, "upright"), (0, "level"), (3, "upright"), (2, "level")]
    with pytest.raises(SwError, match="rectangle: the corners are 0 x 30 mm apart"):
        ts.sketch([{"type": "rectangle", "corner1": [5, 0], "corner2": [5, 30]}])
    assert len(sk.segments) == 4


def test_a_rectangle_by_its_centre():
    from solidworks_mcp import tools_sketch as ts

    whole = {"type": "center_rectangle", "center": [1, 2], "size": [60, 40]}
    for given in (whole, {"type": "rectangle", "center": [1, 2], "width": 60, "height": 40}, {"type": "rectangle", "center": [1, 2], "size": [60, 40]}):
        assert ts._copies(given, None, False) == [whole]
    assert ts._copies({"type": "rectangle", "center": [1, 2], "width": 60, "height": 40, "radius": 5}, None, False) == [{**whole, "radius": 5}]
    with pytest.raises(SwError, match="either corner1 and corner2, or center, width and height"):
        ts._copies({"type": "rectangle", "corner1": [0, 0], "corner2": [9, 9], "width": 60}, None, False)
