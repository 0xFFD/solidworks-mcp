"""The sketch tools without SolidWorks: mirrored copies, outlines, argument checks, and what a failed call leaves behind."""

import math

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
        return {"line": FakeSW.C.swSketchLINE, "circle": FakeSW.C.swSketchARC}[self.kind]

    def GetStartPoint2(self):
        return self.pts[0]

    def GetEndPoint2(self):
        return self.pts[-1]

    GetCenterPoint2 = GetStartPoint2

    def GetRadius(self):
        return self.radius

    def IsCircle(self):
        return True


class FakeSketch:
    """The sketch, its manager, its document and the document extension in one object."""

    AddToDB, DisplayWhenAdded = False, True
    AddHorizontalDimension2 = AddVerticalDimension2 = None
    ModelToSketchTransform = type("T", (), {"ArrayData": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]})

    def __init__(self, is3d=False):
        self.is3d, self.segments, self.points, self.log = is3d, [], [], []
        self.ActiveSketch = self.SketchManager = self.Extension = self
        self.locked = False  # deletions fail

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
        swSetValue_InvalidValue, swSetValue_DrivenDimension, swSetValue_FrozenFeatureOwner = 2, 3, 5

    def __init__(self, sketch):
        self.sketch = sketch
        self.app = self
        self.toggles = {10: True, 100: True, 101: False}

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
])
def test_operations_that_cannot_work_change_nothing(fake, op, is3d, message):
    ts, sk = fake(is3d=is3d)
    sk.CreateLine(0, 0, 0, 0.009, 0, 0)
    with pytest.raises(SwError, match=message):
        ts.modify_sketch([op])
    assert _mm(sk) == {((0, 0), (9, 0))}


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
        assert ts.SW.toggles == {10: False, 100: False, 101: True}  # no dialog can come up
        at.append((round(x * 1000), round(y * 1000)))
        dims.append(FakeDimension(sk, 0.05, **dim))
        return dims[-1]

    sk.AddDimension2 = add
    sk.SelectByID2 = lambda name, kind, *a: (name, kind) == ("D1@Sketch1", "DIMENSION")
    sk.DeleteSelection2 = lambda options: dims.pop() is not None
    with pytest.raises(SwError, match=message):
        ts.modify_sketch([{"op": "dimension", "items": ["seg:0"], "value": value}])
    assert not dims and at == [(5, 5)]
    assert ts.SW.toggles == {10: True, 100: True, 101: False}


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
