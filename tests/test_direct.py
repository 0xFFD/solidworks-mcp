"""Direct editing without SolidWorks: what is refused before it is asked, and the reckoning by which results are checked."""

import contextlib
import itertools
import math
import weakref
from types import SimpleNamespace

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest
import pywintypes
from test_features import FakeSW, Tree, refuses
from test_recognize import Block, polygon, rounded

from solidworks_mcp import followers, geometry
from solidworks_mcp import tools_convert as tc
from solidworks_mcp import tools_dfm as dfm
from solidworks_mcp import tools_features as tf
from solidworks_mcp import tools_surface as ts
from solidworks_mcp import tools_tube as tt
from solidworks_mcp.errors import SwError

# ------------------------------------------------------------------------------------------ move_faces


@pytest.mark.parametrize("args, says", [
    ({}, "Give one of distance"),
    ({"distance": 1, "translate": [1, 0, 0]}, "Give one of distance"),
    ({"distance": 1, "about": "axis:A", "angle": 5}, "Give one of distance"),
    ({"about": "axis:A"}, "give both about"), ({"angle": 5}, "give both about"),
    ({"translate": [0, 0, 0]}, "move of 0 changes nothing"), ({"about": "axis:A", "angle": 0}, "turn of 0 changes nothing"),
    ({"translate": [1, 0]}, r"translate is \[dx, dy, dz\]"), ({"translate": []}, r"translate is \[dx, dy, dz\]"),
])
def test_move_faces_takes_one_way_to_move(args, says):
    with pytest.raises(SwError, match=says):
        tf.move_faces(faces=["face@0,0,0"], **args)


PLANE = ("plane", [[0.0, 0.02, 0.0]], [0.0, 1.0, 0.0], [])
BORE = ("cylinder", [[0.01, 0.0, 0.0]], [0.0, 1.0, 0.0], [0.003, 1.0])


def test_surfaces_are_told_apart_after_a_move():
    same = tf._same_surface
    assert same(PLANE, tf._shifted(PLANE, [0.05, 0, 0.03])) and not same(PLANE, tf._shifted(PLANE, [0, 0.001, 0]))  # it slides within itself
    assert not same(PLANE, ("plane", PLANE[1], [0.0, -1.0, 0.0], []))  # the other side of a wall
    assert same(BORE, ("cylinder", [[0.01, 0.04, 0.0]], [0.0, -1.0, 0.0], [0.003, 1.0]))  # an axis has no beginning and no sense
    assert not same(BORE, tf._shifted(BORE, [0.001, 0, 0])) and not same(BORE, ("cylinder", *BORE[1:3], [0.0031, 1.0]))
    assert not same(BORE, ("cylinder", *BORE[1:3], [0.003, 0.0]))  # a boss of the size is no hole
    ball = ("sphere", [[0.0, 0.0, 0.0]], [], [0.005, 0.0])
    assert same(ball, ball) and not same(ball, tf._shifted(ball, [0, 0, 1e-5])) and not same(ball, BORE)
    cone = ("cone", [[0.0, 0.0, 0.0]], [0.0, 1.0, 0.0], [0.5, 1.0])
    assert same(cone, cone) and not same(cone, ("cone", cone[1], [0.0, -1.0, 0.0], cone[3]))


def test_turning_goes_by_the_right_hand_rule():
    assert tf._turned([1, 0, 0], [0, 0, 1], math.pi / 2) == pytest.approx([0, 1, 0])
    kind, (p,), d, sizes = tf._swung(BORE, [0, 0, 0], [0, 0, 1], math.pi / 2)
    assert (kind, sizes) == ("cylinder", [0.003, 1.0]) and p == pytest.approx([0, 0.01, 0]) and d == pytest.approx([-1, 0, 0])
    assert tf._same_surface(BORE, tf._swung(BORE, [0.01, 0, 0], [0, 1, 0], 1.0))  # a bore about its own axis


def test_an_offset_goes_along_the_outward_normal(monkeypatch):
    monkeypatch.setattr(tf, "SW", FakeSW())
    to = lambda surface, by, face=None: tf._offset(face, surface, by)
    assert to(PLANE, 0.003)[1] == [pytest.approx([0, 0.023, 0])]
    assert to(BORE, 0.0005)[3] == pytest.approx([0.0025, 1]) and to(BORE, -0.001)[3] == pytest.approx([0.004, 1])  # out of the material is into the hole
    assert to(("cylinder", *BORE[1:3], [0.005, 0.0]), 0.002)[3] == pytest.approx([0.007, 0]) and to(("cylinder", *BORE[1:3], [0.005, 0.0]), -0.005) is None
    assert to(("torus", [[0.0, 0.0, 0.0]], [0.0, 1.0, 0.0], [0.01, 0.002, 0.0]), 0.001)[3] == pytest.approx([0.01, 0.003, 0])
    for hollow, y in ((0.0, 0.002), (1.0, -0.002)):  # its angle stays, so the tip of one of 60 degrees moves by 1 / sin 30
        kind, (tip,), d, sizes = to(("cone", [[0.0, 0.0, 0.0]], [0.0, 1.0, 0.0], [math.radians(30), hollow]), 0.001)
        assert tip == pytest.approx([0, y, 0]) and sizes == [math.radians(30), hollow]
    free = lambda flipped, n: SimpleNamespace(GetSurface=lambda: SimpleNamespace(EvaluateAtPoint=lambda *p: n), FaceInSurfaceSense=lambda: flipped)
    skin = ("other", [[0.01, 0.0, 0.0]], [], [])
    assert to(skin, 0.002, free(False, [1.0, 0.0, 0.0, 0, 0]))[1] == [pytest.approx([0.012, 0, 0])] and to(skin, 0.002, free(True, [1.0, 0.0, 0.0]))[1] == [pytest.approx([0.008, 0, 0])]
    assert to(skin, 0.002, free(False, None)) is None


class Wall:
    """A flat end face at x = 60 that stands on the edge at its foot."""

    def __init__(self, tilt=0.0):
        self.tilt, self.out = tilt, 0.0

    def GetSurface(self):
        return SimpleNamespace(IsPlane=lambda: True, PlaneParams=[0, 0, 0, 0.06 + self.out, 0.0, 0.0])

    @property
    def Normal(self):
        return [math.cos(self.tilt), math.sin(self.tilt), 0.0]


@pytest.fixture
def plate(monkeypatch):
    """A part of one wall and a SolidWorks that turns it by `way(reverse, angle)` and offsets it by `offset(distance)`; what was
    made and undone is counted."""

    def install(way=lambda reverse, angle: 0.0, bodies=(1, 1), offset=lambda by: 0.0, rebuild="ok"):
        wall, log = Wall(), SimpleNamespace(made=[], undone=0)

        def insert(kind, reverse, angle, distance, translation, rotation, end, _):
            log.made.append((kind, reverse, translation))
            wall.tilt, wall.out = way(reverse, angle), offset(-distance if reverse else distance)
            return "feature"

        doc = SimpleNamespace(ClearSelection2=lambda all_: None, FeatureManager=SimpleNamespace(InsertMoveFace3=insert))
        monkeypatch.setattr(tf, "SW", FakeSW(doc))
        monkeypatch.setattr(geometry, "SW", tf.SW)

        class OrNothing:
            def __init__(self, doc):
                pass

            def __enter__(self):
                pass

            def __exit__(self, kind, *rest):
                if kind:
                    wall.tilt, wall.out, log.undone = 0.0, 0.0, log.undone + 1

        monkeypatch.setattr(tf, "_or_nothing", OrNothing)
        monkeypatch.setattr(tf, "_faces_from", lambda doc, refs: [wall])
        monkeypatch.setattr(tf, "_with_split_halves", lambda faces: faces)
        monkeypatch.setattr(tf, "_hole_cavity", lambda doc, faces, cones=False: faces)
        monkeypatch.setattr(tf, "_volume", lambda doc: 100.0)
        monkeypatch.setattr(tf, "_axis_line", lambda doc, ref: (None, [0.06, 0.0, 0.0], [0.0, 0.0, 1.0]))
        monkeypatch.setattr(tf, "_doubles", list)
        monkeypatch.setattr(tf, "result", lambda doc, feat, what, hint="": {"ok": True, "feature": "Move Face1", "rebuild": rebuild, "volume_mm3": 90.0})
        monkeypatch.setattr(geometry, "faces", lambda doc: [wall])
        monkeypatch.setattr(geometry, "bodies", lambda doc, *a: [None] * bodies[bool(log.made)])
        monkeypatch.setattr(geometry, "select", lambda doc, ref, mark=0: None)
        monkeypatch.setattr(geometry.Ref, "select", lambda self, doc, mark=0: None)
        monkeypatch.setattr(geometry, "feature_by_name", lambda doc, name: None)
        monkeypatch.setattr("solidworks_mcp.tools_inspect._dims_of", lambda f: [{"name": "D1@Move Face1@Part1.Part"}])
        return log

    return install


def test_a_turn_is_told_from_where_the_faces_end_up(plate):
    log = plate(lambda reverse, angle: angle if reverse else -angle)
    out = tf.move_faces(["face@60,10,0"], about="edge@60,0,0", angle=5)
    assert log.undone == 1 and [r for _, r, _ in log.made] == [False, True]  # the first went the other way
    assert out["turned"] == {"about": "edge@60,0,0", "direction": [0, 0, 1], "angle": 5} and out["volume_change_mm3"] == -10 and out["dimensions"] == ["D1@Move Face1"]
    log = plate(lambda reverse, angle: angle if reverse else -angle)
    tf.move_faces(["face@60,10,0"], about="edge@60,0,0", angle=-5)
    assert log.undone == 0


def test_a_move_that_did_not_happen_is_no_success(plate):
    log = plate(lambda reverse, angle: 0.0)
    with pytest.raises(SwError, match="1 of the 1 faces did not end up where"):
        tf.move_faces(["face@60,10,0"], about="edge@60,0,0", angle=5)
    assert log.undone == 2
    log = plate(lambda reverse, angle: 0.0)
    with pytest.raises(SwError, match="did not end up where"):
        tf.move_faces(["face@60,10,0"], translate=[3, 0, 0])
    assert log.undone == 1 and log.made[0][2] == pytest.approx([0.003, 0, 0])
    log = plate(lambda reverse, angle: angle, bodies=(1, 2))
    with pytest.raises(SwError, match="leaves 2 solid bodies instead of 1"):
        tf.move_faces(["face@60,10,0"], about="edge@60,0,0", angle=5)


def test_an_offset_is_checked_like_any_other_move(plate):
    log = plate(offset=lambda by: by)
    out = tf.move_faces(["face@60,10,0"], distance=-2)
    assert log.made == [("swMoveFaceTypeOffset", True, None)] and log.undone == 0
    assert out["moved_faces"] == 1 and out["dimensions"] == ["D1@Move Face1"] and "note" not in out
    for says, broken in (("1 of the 1 faces did not end up where they were to go", {"offset": lambda by: 0.0}), ("the feature has an error 48", {"offset": lambda by: by, "rebuild": "error 48"})):
        log = plate(**broken)
        with pytest.raises(SwError, match=f"made the offset, but {says}, so it was removed again"):
            tf.move_faces(["face@60,10,0"], distance=-2)
        assert log.undone == 1
    log = plate(offset=lambda by: by, bodies=(1, 2))  # a slot widened until it parts the plate can be meant
    assert "in 2 solid bodies now instead of 1; delete Move Face1" in tf.move_faces(["face@60,10,0"], distance=-2)["note"] and log.undone == 0


def test_faces_that_slide_within_themselves_are_refused(plate):
    log = plate(lambda reverse, angle: angle)
    with pytest.raises(SwError, match="slide within themselves"):
        tf.move_faces(["face@60,10,0"], translate=[0, 5, 5])
    assert not log.made


# ------------------------------------------------------------------------------------------ hole() with sizes of its own


@pytest.mark.parametrize("args, says", [
    ({"size": "M6", "head_diameter": 12}, "simple hole takes no head_diameter"),
    ({"size": "M6", "kind": "counterbore", "head_angle": 90}, "counterbore hole takes no head_angle"),
    ({"size": "M6", "kind": "countersink", "head_depth": 3}, "countersink hole takes no head_depth"),
    ({"size": "M6", "kind": "tapped", "diameter": 5.1}, "goes by the thread"),
    ({"size": "M6", "diameter": 7.3, "fit": "loose"}, "does not go with fit"),
    ({"size": "M6", "kind": "counterbore", "diameter": 7, "head_diameter": 7}, "must be wider"),
    ({"size": "M6", "kind": "counterbore", "depth": 6, "head_depth": 6}, "as deep as the hole"),
    ({"size": "M6", "depth": 6, "end": "up_to_next"}, "depth says where the hole ends"),
])
def test_hole_refuses_sizes_that_do_not_go_together(monkeypatch, args, says):
    monkeypatch.setattr(tf, "SW", FakeSW())
    with pytest.raises(SwError, match=says):
        tf.hole(positions=[[0, 0, 0]], **args)


class Flat:
    """A flat face of a bar along z, seen from its end: from a to b (mm), looking to the right of that way."""

    def __init__(self, a, b):
        self.a, self.d = [c / 1000 for c in a], [(q - p) / 1000 for p, q in zip(a, b)]
        self.Normal = (self.d[1] / math.hypot(*self.d), -self.d[0] / math.hypot(*self.d), 0.0)

    def GetSurface(self):
        no = lambda: False  # noqa: E731
        return SimpleNamespace(IsPlane=lambda: True, IsCone=no, IsCylinder=no, PlaneParams=(*self.Normal, *self.a, 0.0))

    def GetClosestPointOn(self, x, y, z):
        t = ((x - self.a[0]) * self.d[0] + (y - self.a[1]) * self.d[1]) / (self.d[0] ** 2 + self.d[1] ** 2)
        return [*(p + min(max(t, 0), 1) * q for p, q in zip(self.a, self.d)), z]

    def deep(self, p, w):
        """How far it is from p along w to the plane of the face."""
        return sum((a - b) * n for a, b, n in zip(self.a, p, self.Normal)) / sum(c * n for c, n in zip(w, self.Normal))

    def met(self, p, w):
        if abs(w[0] * self.Normal[0] + w[1] * self.Normal[1]) > 1e-9:
            q = [a + self.deep(p, w) * b for a, b in zip(p, w)]
            if math.dist(q, self.GetClosestPointOn(*q)) < 1e-9:
                yield self.deep(p, w)


class Arc:
    """A round face of radius r about `at`, from one angle to another; `inside`: that of a bore."""

    def __init__(self, r, inside=False, turn=(0, 360), at=(0, 0)):
        self.r, self.inside, self.turn, self.at = r / 1000, inside, turn, [c / 1000 for c in at]

    def GetSurface(self):
        no = lambda: False  # noqa: E731
        return SimpleNamespace(IsPlane=no, IsCone=no, IsCylinder=lambda: True, CylinderParams=[*self.at, 0, 0, 0, 1, self.r], EvaluateAtPoint=lambda x, y, z: [*self.out(x, y), 0])

    def FaceInSurfaceSense(self):
        return self.inside

    def out(self, x, y):
        x, y = x - self.at[0], y - self.at[1]
        return x / math.hypot(x, y), y / math.hypot(x, y)

    def GetClosestPointOn(self, x, y, z):
        u, v = self.out(x, y)
        lo, hi = self.turn
        if (t := (math.degrees(math.atan2(v, u)) - lo) % 360) > hi - lo + 1e-7:  # beside it: the nearer end
            a = math.radians(hi if t - (hi - lo) < 360 - t else lo)
            u, v = math.cos(a), math.sin(a)
        return [self.at[0] + self.r * u, self.at[1] + self.r * v, z]

    def met(self, p, w):
        x, y = p[0] - self.at[0], p[1] - self.at[1]
        half, rest = x * w[0] + y * w[1], x * x + y * y - self.r ** 2
        for t in ((s * math.sqrt(half * half - rest) - half for s in (1, -1)) if half * half > rest else ()):
            q = [p[0] + t * w[0], p[1] + t * w[1], 0.0]
            if math.dist(q, self.GetClosestPointOn(*q)) < 1e-9:
                yield t


class Extruded:
    def __init__(self, name, *faces):
        self.Name, self.faces = name, faces
        for f in faces:
            f.GetBody = lambda: self

    def GetFaces(self):
        return self.faces

    def met(self, p, w):
        """How far a ray goes until it meets each face; an edge is met once."""
        out = []
        for t in sorted(t for f in self.faces for t in f.met(p, w) if t > 0):
            out += [t] if not out or t - out[-1] > 1e-9 else []
        return out


def ring(*points):
    """Flat faces round a body, against the clock; round an opening in it, with the clock."""
    return [Flat(a, b) for a, b in zip(points, [*points[1:], points[0]])]


def rect(x, y, x2, y2, inside=False):
    corners = [(x, y), (x2, y), (x2, y2), (x, y2)]
    return ring(*reversed(corners) if inside else corners)


def tube(*seam):
    """20 outside, 15 inside; with a seam at that angle the bore comes in halves."""
    return Extruded("tube", Arc(20), *(Arc(15, True, (a, a + 180)) for s in seam for a in (s, s + 180)), *([] if seam else [Arc(15, True)]))


@pytest.fixture
def wizard(monkeypatch):
    """A Hole Wizard that drills with a wall of this diameter into bars, by default one with a wall 10 thick, 12 from x = 50 on, and
    another from 30 to 40 behind it. A hole that is told to end at a flat face does so, unless it `goes_on`. `ghost` is a depth where
    rays end without a face there."""

    def install(*bodies, wall=6.6, goes_on=False, ghost=None):
        bodies = bodies or (Extruded("box", *rect(-100, -40, 100, 0), *ring((90, -30), (-90, -30), (-90, -10), (50, -10), (50, -12), (90, -12))),)
        doc = Tree("Boss1")
        data = SimpleNamespace(EndCondition=None, ends_at=None, HoleDepth=None, AccessSelections=lambda doc, comp: True, ReleaseSelectionAccess=lambda: None)
        data.SetEndConditionReference = lambda face: setattr(data, "ends_at", face)

        at, holes = [], []  # where the last one is drilled, and those that were told to end at a face, with that face

        def hits(doc, asked, base, ways):
            for n, (p, w) in enumerate(zip(base, ways)):
                stop = next((face for q, face in holes if math.hypot(p[0] - q[0], p[2] - q[2]) < wall / 2000), None)
                for places in (b.met(p, w) for b in asked):
                    if stop:  # nothing is left of a body before that, and behind it what was there
                        end = stop.deep(p, w)
                        behind = [t for t in places if t > end + 1e-9]
                        places = [] if goes_on else [end] * (len(behind) % 2) + behind
                    elif ghost:
                        places = [ghost, *places]
                    yield from ((n, [a + t * b for a, b in zip(p, w)]) for t in reversed(places))

        def walls():
            """The faces of the hole: a bore, and what is left in the plane of the face it ends at where the body goes on behind that."""
            yield Arc(wall / 2, True)
            for q, face in holes:
                for p in ([q[0] + s * 0.499e-3 * wall, q[1], q[2]] for s in (1, -1)):
                    end = face.deep(p, [0.0, -1.0, 0.0])
                    if sum(t > end + 1e-9 for t in bodies[0].met(p, [0.0, -1.0, 0.0])) % 2:
                        yield Flat(*([1000 * (a + k * d) for a, d in zip((p[0], p[1] - end), face.d)] for k in (0.01, -0.01)))

        def initialize(kind, standard, fastener, size, asked):
            data.EndCondition, data.ends_at, data.HoleDiameter = asked, None, wall / 1000

        def created(*args):
            doc.names.append(f"Hole{len(doc.names)}")
            if len(args) > 1:
                data.EndCondition, data.ends_at, data.HoleDiameter = args[4], None, wall / 1000
                data.HoleDepth, data.thread, data.CosmeticThreadType = args[6], args[15], "with callout"  # whatever args[14] says
            return SimpleNamespace(Name=doc.names[-1], GetDefinition=lambda: data, GetFaces=walls,
                                   ModifyDefinition=lambda data, doc, comp: holes.extend((q, data.ends_at) for q in at if data.ends_at) or True)

        data.InitializeHole = initialize
        doc.FeatureManager = SimpleNamespace(CreateDefinition=lambda kind: data, CreateFeature=created, HoleWizard5=created)
        sw = FakeSW(doc)
        for module in (tf, geometry):
            monkeypatch.setattr(module, "SW", sw)
        monkeypatch.setattr(ts, "_hits", hits)
        monkeypatch.setattr(geometry, "bodies", lambda doc, component=None: list(bodies))
        monkeypatch.setattr(geometry, "surface_bodies", lambda doc: [])
        monkeypatch.setattr(geometry.Ref, "select", lambda *a, **k: None)
        monkeypatch.setattr(tf, "_placement_sketch", lambda feat: (None, SimpleNamespace(Is3D=lambda: False)))
        monkeypatch.setattr(tf, "_place_on_plane", lambda doc, sub, sketch, pts, positions: at.__setitem__(slice(None), pts))
        monkeypatch.setattr(tf, "const_name", lambda prefix, value: value)
        monkeypatch.setattr(tf, "result", lambda doc, feat, what: {"feature": feat.Name})
        ends = lambda: round(1000 * data.ends_at.a[1], 6) if data.EndCondition == "swEndCondUpToSurface" else data.EndCondition  # noqa: E731
        return SimpleNamespace(doc=doc, data=data, ends=ends)

    return install


def test_a_hole_that_is_to_stop_at_the_next_face_does(wizard):
    """SolidWorks takes the end of that name and drills through everything, so the hole gets the face where it comes out as its end."""
    w = wizard()
    assert tf.hole("Ø6.6", [[0, 0, 0], [20, 0, 0]], end="up_to_next")["feature"] == "Hole1" and w.ends() == -10
    w = wizard()
    out = tf.hole("Ø6.6", [[0, 0, 0], [60, 0, 0], [20, 0, 0]], end="up_to_next")  # where the wall is thicker it ends at another face
    assert out["holes"] == 3 and len(out["features"]) == 2 and w.ends() == -12
    w = wizard(ghost=0.006)  # that of the countersink that was there before
    assert tf.hole("Ø6.6", [[0, 0, 0]], end="up_to_next")["feature"] == "Hole1" and w.ends() == -10
    w = wizard()
    tf.hole("Ø6.6", [[0, 0, 0]])
    assert (w.ends(), w.data.ends_at) == ("swEndCondThroughAll", None)
    w = wizard(wall=5)
    tf.hole("M6", [[0, 0, 0]], kind="tapped", end="up_to_next")
    assert (w.data.EndCondition, w.data.thread) == ("swEndCondUpToSurface", "swEndThreadTypeTHROUGH_NEXT")
    assert [tf.hole("M6", [[0, 0, 0]], kind="tapped", cosmetic_thread=wanted)["cosmetic_thread"] for wanted in (True, False)] == [True, False]
    w = wizard(goes_on=True)
    with pytest.raises(SwError, match="did not let the hole end at the next face, so nothing was created"):
        tf.hole("Ø6.6", [[0, 0, 0]], end="up_to_next")
    assert w.doc.names == ["Boss1"]


@pytest.mark.parametrize("other", [None, (-6, -8, 6, 8), (-6, -5, 6, 8), (-30, -30, 30, 8)])
def test_a_body_that_touches_the_wall_does_not_hide_its_face(wizard, other):
    """The lugs of a clevis, 8 to 18 above and below the middle, and a spacer that touches both, one, or the near one all over."""
    lugs = Extruded("clevis", *rect(-30, 8, 30, 18), *rect(-30, -18, 30, -8))
    for args in ({"size": "Ø6.6"}, {"size": "M6", "kind": "tapped"}):
        w = wizard(lugs, *([Extruded("spacer", *rect(*other))] if other else []))
        tf.hole(positions=[[0, 18, 0]], end="up_to_next", **args)
        assert w.ends() == 8


@pytest.mark.parametrize("x, says", [(10, None), (13, r"comes out at \[13.0, 17.0, 0.0\] the wall is thicker .* stay partly closed"), (14, "comes out on an edge, where two faces meet.*Give depth"), (15.5, "part of the drill comes out beside it")])
def test_a_hole_beside_an_inside_corner_comes_out_whole_or_not_at_all(wizard, x, says):
    """A box tube of 40 x 40 x 3 whose inside corner is rounded with 3, from x = 14 on: SolidWorks ends the hole in the plane of the flat
    inner face and leaves what the wall is thicker beside it."""
    inner = Flat((-17, 17), (14, 17)), Arc(3, True, (0, 90), at=(14, 14)), Flat((17, 14), (17, -17)), Flat((17, -17), (-17, -17)), Flat((-17, -17), (-17, 17))
    w = wizard(Extruded("box", *rect(-20, -20, 20, 20), *inner))
    with pytest.raises(SwError, match=says) if says else contextlib.nullcontext():
        tf.hole("Ø6.6", [[0, 20, 0], [x, 20, 0]], end="up_to_next")
    assert w.doc.names == (["Boss1"] if says else ["Boss1", "Hole1"]) and (says or w.ends() == 17)


@pytest.mark.parametrize("x, says", [(0, "comes out on an edge"), (1, "stay partly closed"), (5, None)])
def test_a_hole_into_a_square_bore_that_stands_on_its_corner(wizard, x, says):
    w = wizard(Extruded("box", *rect(-20, -20, 20, 20), *ring((0, 10), (10, 0), (0, -10), (-10, 0))))
    with pytest.raises(SwError, match=says) if says else contextlib.nullcontext():
        tf.hole("Ø6.6", [[x, 20, 0]], end="up_to_next")
    assert w.doc.names == (["Boss1"] if says else ["Boss1", "Hole1"])


def test_a_drill_comes_out_where_solidworks_tells_no_normal(wizard):
    """That is at the tip of a cone, when a drill meets another hole head-on, and at the tip of an ogive."""
    pipe = tube()
    surface = pipe.faces[1].GetSurface()
    surface.EvaluateAtPoint = lambda x, y, z: None
    pipe.faces[1].GetSurface = lambda: surface
    w = wizard(pipe, wall=8)
    tf.hole("Ø8", [[0, 20, 0]], end="up_to_next")
    assert 1000 * w.data.HoleDepth == pytest.approx(5.55)


def test_a_way_out_that_was_missed_is_not_passed_over(wizard):
    """The first wall's inner face is a hair beside where the ray leaves it: the hole does not end at the next wall instead."""
    box = Extruded("box", *rect(-20, -20, 20, 20), *rect(-17, -17, 17, 17, inside=True))
    top = next(f for f in box.faces if f.a[1] == 0.017 and f.d[1] == 0)
    top.GetClosestPointOn = lambda x, y, z: [x, y + 2e-6, z]
    w = wizard(box)
    with pytest.raises(SwError, match="could not be told where a drill at .* comes out"):
        tf.hole("Ø6.6", [[0, 20, 0]], end="up_to_next")
    assert w.doc.names == ["Boss1"]


def test_a_blind_hole_comes_out_of_a_curved_face_all_round(wizard):
    """A tube of 20 outside and 15 inside along z: a drill of radius 4 from outside leaves it at 5 in the middle, and beside that at
    20 - sqrt(15^2 - 4^2) = 5.543. From inside it leaves at 5, and at sqrt(20^2 - 4^2) - 15 = 4.596 beside it."""

    def deep(d, *bodies, y=20):
        w = wizard(*bodies, wall=d)
        out = tf.hole(f"Ø{d}", [[0, y, 0]], end="up_to_next")
        assert w.data.EndCondition == "swEndCondBlind" and f"blind and {1000 * w.data.HoleDepth:g} mm deep" in out["note"]
        return pytest.approx(1000 * w.data.HoleDepth)

    assert 5.55 == deep(8, tube()) and 6.26 == deep(12, tube())  # 20 - sqrt(15^2 - 6^2) = 6.252, and a skin of 0.0025 between two rays
    assert 5.01 == deep(8, tube(), y=15)
    assert all(5.55 == deep(8, tube(seam)) for seam in (90, 85, 80, 0))  # a bore in halves, whose seam is in line with the drill, in its rim, or elsewhere
    fine = Extruded("fine", Arc(6), Arc(2, True))  # its other side begins again at 6 + sqrt(2^2 - r^2)
    assert 4.68 == deep(3, fine, y=6)  # 6 - sqrt(2^2 - 1.5^2) = 4.677; its tip ends at 5.58 and the other side begins at 7.32
    with pytest.raises(SwError, match="tip would go 6.73 mm deep into more of the same body, which begins at 6.44 mm"):
        deep(3.9, fine, y=6)  # 5.556
    with pytest.raises(SwError, match="part of the drill comes out beside it.*give depth"):
        deep(5, fine, y=6)  # wider than the bore


@pytest.mark.parametrize("inside", [[Arc(15)], [Arc(15), Arc(10, True)], [Arc(14.95)]])
def test_a_blind_hole_leaves_the_body_behind_alone(wizard, inside):
    """A core or a bushing that touches the bore, or nearly does: it would be drilled into."""
    w = wizard(tube(), Extruded("core", *inside), wall=5)
    for args in ({"size": "Ø5"}, {"size": "M6", "kind": "tapped"}):
        with pytest.raises(SwError, match=r"its tip would go 6.72 mm deep into another body, which begins at 5.0\d mm. Nothing was created"):
            tf.hole(positions=[[0, 20, 0]], end="up_to_next", **args)
    assert w.doc.names == ["Boss1"]


def test_a_hole_ends_behind_a_curved_face_as_a_blind_one(wizard):
    w = wizard(tube(), wall=5)
    out = tf.hole("Ø5", [[0, 20, 0]], end="up_to_next")
    assert out["note"].endswith("When the wall gets thicker or the hole wider, it needs more: edit_feature(depth=...).") and "just through the wall" in out["note"]
    out = tf.hole("Ø5", [[0, 20, 0], [0, 20, 20]], end="up_to_next")
    assert len(out["features"]) == 2 and out["note"].count("blind") == 1
    out = tf.hole("M6", [[0, 20, 0]], kind="tapped", end="up_to_next")  # how wide the table makes it is seen on one that is taken out again
    assert (w.data.EndCondition, w.data.thread, w.data.HoleDepth) == ("swEndCondBlind", "swEndThreadTypeBLIND", pytest.approx(0.00522))
    assert out["note"].endswith("edit_feature(depth=..., thread_depth=...).")
    with pytest.raises(SwError, match="deeper than the wall"):
        tf.hole("M6", [[0, 20, 0]], kind="tapped", end="up_to_next", thread_depth=11)
    assert w.doc.names == ["Boss1", "Hole1", "Hole2", "Hole3", "Hole4"]


@pytest.mark.parametrize("args", [{"kind": "tapped", "end": "up_to_next"}, {"fit": "close"}])
def test_a_hole_made_to_read_the_table_is_gone_or_named(wizard, args):
    w = wizard(tube(), wall=5)
    w.data.HoleFit = 1
    w.doc.stuck = ("Hole1",)
    with pytest.raises(tf.LeftBehind, match="only to read the table's diameter.*Hole1 is still in the tree; delete it with feature_action"):
        tf.hole("M6", [[0, 20, 0]], **args)
    assert w.doc.names == ["Boss1", "Hole1"]


def test_a_hole_is_measured_by_its_walls(monkeypatch):
    monkeypatch.setattr(tf, "SW", FakeSW())
    kinds = lambda **k: SimpleNamespace(**{f"Is{n}": (lambda n=n: n in k) for n in ("Cylinder", "Cone")}, CylinderParams=[0.0] * 6 + [k.get("Cylinder", 0)], ConeParams=[0.0] * 7 + [k.get("Cone", 0)])
    rims = [SimpleNamespace(GetCurve=lambda r=r: SimpleNamespace(IsCircle=lambda: True, CircleParams=[0.0] * 6 + [r])) for r in (0.0035, 0.0065)]
    made = SimpleNamespace(GetFaces=lambda: [SimpleNamespace(GetSurface=lambda s=s: s, GetEdges=lambda: rims) for s in (kinds(Cylinder=0.0035), kinds(Cylinder=0.006), kinds(Cone=math.radians(50)))])
    assert tf._own_hole_sizes(made, False, 7.0, 12.0, None) is None and tf._own_hole_sizes(made, True, 7.0, 13.0, 100.0) is None
    assert tf._own_hole_sizes(made, False, 7.0, 11.0, None) == "walls of Ø7, Ø12 instead of Ø11"
    assert tf._own_hole_sizes(made, True, None, None, 90.0) == "cones of 100 degrees instead of 90"
    assert tf._own_hole_sizes(made, True, 7.0, 12.0, None) == "a head of Ø13 instead of Ø12"


class RoundEdge:
    """An edge as SolidWorks hands it out: its curve answers only as long as somebody holds the edge."""

    def __init__(self, radius):
        self.radius = radius

    def GetCurve(self):
        mine = weakref.ref(self)

        class Curve:
            def __getattr__(self, name):
                if mine() is None:
                    raise pywintypes.com_error(-2147417848, "The object invoked has disconnected from its clients.", None, None)
                return {"IsCircle": lambda: True, "CircleParams": [0.0, 0.0, 0.0, 0.0, 0.0, 1.0, mine().radius], "GetClosestPointOn": lambda *p: (*p, 0.0),
                        "Evaluate2": lambda u, n: (0.0, 0.0, 0.0, 1.0, 0.0, 0.0)}[name]

        return Curve()

    def GetCurveParams3(self):
        return None


def test_curves_are_read_while_their_edges_are_held(monkeypatch):
    for module in (tf, tt, followers):
        monkeypatch.setattr(module, "SW", FakeSW())
    cone = SimpleNamespace(IsCylinder=lambda: False, IsCone=lambda: True, ConeParams=[0.0] * 7 + [math.radians(45)])
    face = SimpleNamespace(GetSurface=lambda: cone, GetEdges=lambda: [RoundEdge(0.003), RoundEdge(0.006)])
    assert tf._own_hole_sizes(SimpleNamespace(GetFaces=lambda: [face]), True, None, 12.0, 90.0) is None
    assert [r for _, r in tt._circles(face)] == [3, 6]
    monkeypatch.setattr(followers.g, "resolve", lambda doc, ref: SimpleNamespace(obj=RoundEdge(0.01)))
    monkeypatch.setattr(followers.g, "edge_ends", lambda edge, prm: ([0.0] * 3, [0.0] * 3))
    monkeypatch.setattr(followers, "_tessellated", lambda curve, a, b: [a, b])
    (piece,), _, _ = followers.path_pieces(None, "edge@0,0,0")
    assert piece.on([1.0, 2.0, 3.0]) == ([1.0, 2.0, 3.0], [1.0, 0.0, 0.0])


# ------------------------------------------------------------------------------------------ convert_to_features


@pytest.fixture
def imported(monkeypatch):
    """A block whose faces belong to no feature, with a SolidWorks that writes down what it is told. `volumes` are those of the
    part after each feature that is made, 1000 when nothing is said; face i is found at face@i,0,0. Features in `stuck` cannot be
    deleted. `behind` are the places (m) where the rays from the far end of a through hole meet the part again."""

    def install(b, volumes=(), native=(), stuck=(), behind=()):
        log, left, undone, doc, ends = [], list(volumes), [], Tree("Imported1", stuck=stuck), {}
        for i, f in enumerate(b.faces):
            owner = SimpleNamespace(Name="Hole1", GetTypeName2=lambda: "HoleWzd") if i in native else None
            f.obj = SimpleNamespace(i=i, GetFeature=lambda owner=owner: owner)
        state = {"volume": 1000.0}

        def tool(name, **answer):
            def call(*args, **more):
                log.append((name, *args, more))
                if name == "finish_sketch":
                    doc.names.append(answer["sketch"])
                if name in ("hole", "extrude", "fillet", "chamfer", "delete_faces"):
                    if "sketch" in more:  # the cut takes its sketch in, and along when it is deleted
                        if more["sketch"] not in doc.names:
                            raise SwError(f"No feature named '{more['sketch']}'.")
                        doc.names.remove(more["sketch"])
                    if name != "delete_faces":
                        state["volume"] = left.pop(0) if left else 1000.0
                    doc.names.append(f"{name.capitalize()}{len(log)}")
                    ends[doc.names[-1]] = "swEndCondBlind" if "depth" in more else more.get("end")
                return {"feature": f"{name.capitalize()}{len(log)}", **answer}
            return call

        @contextlib.contextmanager
        def or_nothing(doc):
            try:
                with tf._or_nothing(doc):
                    yield
            except Exception:
                undone.append(len(log))
                state["volume"] = 1000.0
                raise

        sw = FakeSW(doc)
        monkeypatch.setattr(tc, "SW", sw)
        monkeypatch.setattr(tf, "SW", sw)
        monkeypatch.setattr(tc, "_hits", lambda doc, bodies, base, ways: iter(behind))
        monkeypatch.setattr(tc.tr, "_read", lambda bodies, xf: (b.faces, b.edges))
        monkeypatch.setattr(tc.g, "bodies", lambda doc: [1])
        monkeypatch.setattr(tc.g, "face_info", lambda obj, i: {"point": [float(obj.i), 0.0, 0.0]})
        monkeypatch.setattr(tc.g, "resolve", lambda doc, ref: geometry.Ref(b.faces[int(ref[5:].split(",")[0])].obj, "face", ref) if ref.startswith("face@")
                            else geometry.Ref(SimpleNamespace(GetClosestPointOn=lambda *p: p), "edge", ref))
        monkeypatch.setattr(tc.g, "feature_by_name", lambda doc, name: SimpleNamespace(
            Name=name, GetTypeName2=lambda: "ICE" if name.startswith("Extrude") else "HoleWzd", GetDefinition=lambda: SimpleNamespace(GetEndCondition=lambda forward: ends[name], EndCondition=ends[name])))
        monkeypatch.setattr(tc, "_dims_of", lambda f: [{"name": f"D1@{f.Name}@Part1.Part", "value": 6.6}])  # whatever the end is
        monkeypatch.setattr(tc, "_volume", lambda doc: state["volume"])
        monkeypatch.setattr(tc, "_or_nothing", or_nothing)
        monkeypatch.setattr(tc, "_surface_of", lambda f: f.i)
        monkeypatch.setattr(tc, "_missing_after", lambda doc, wanted: 0)
        for name, answer in {"hole": {}, "extrude": {}, "fillet": {}, "chamfer": {}, "delete_faces": {"volume_change_mm3": 700.0}, "start_sketch": {}, "sketch": {},
                             "modify_sketch": {}, "finish_sketch": {"sketch": "Sketch9"}}.items():
            monkeypatch.setattr(tc, name, tool(name, **answer))
        return SimpleNamespace(log=log, undone=undone, calls=lambda *names: [c for c in log if c[0] in names], tree=doc, sw=sw)

    return install


@pytest.mark.parametrize("measures, dims, end, kept", [
    ({"HoleDiameter": 0, "ThruHoleDepth": 0.012}, {"Thru Hole Dia.": 8.0, "Thru Hole Depth": 12.0}, "swEndCondThroughAll", ["Thru Hole Dia."]),
    ({"Depth": 0.028}, {"Diameter": 6.6, "Depth": 28.0, "C-Bore Diameter": 11.0, "C-Bore Depth": 6.4}, "swEndCondThroughAll", ["Diameter", "C-Bore Diameter", "C-Bore Depth"]),
    ({"HoleDepth": 0.01}, {"Hole Dia.": 6.0, "Hole Depth": 10.0}, "swEndCondBlind", ["Hole Dia.", "Hole Depth"]),
])
def test_the_depth_of_a_hole_that_goes_through_is_no_dimension_of_it(monkeypatch, measures, dims, end, kept):
    """SolidWorks lists one, takes another value for it and changes nothing."""
    sw = FakeSW()
    monkeypatch.setattr(tc, "SW", sw)
    monkeypatch.setattr(tf, "SW", sw)
    monkeypatch.setattr(tc, "_dims_of", lambda f: [{"name": f"{n}@Sketch2@Part1.Part", "value": v} for n, v in dims.items()])
    hole = SimpleNamespace(GetTypeName2=lambda: "HoleWzd", GetDefinition=lambda: SimpleNamespace(EndCondition=end, **measures))
    assert [d["name"].partition("@")[0] for d in tc._dimensions(hole)] == kept


def test_one_face_takes_all_holes_of_its_size(imported):
    b = Block()
    walls = [b.hole(x, z, (20, 3.3000000004), (0, 3.3))[0] for x in (-50, 50) for z in (-30, 30)]
    sw = imported(b)
    out = tc.convert_to_features([f"face@{walls[0]},0,0"], "holes")
    (name, size, at, more), = sw.calls("hole")
    assert (size, more) == ("Ø6.6", {}) and sorted(at) == [[x, 20, z] for x in (-50, 50) for z in (-30, 30)]
    assert sw.log[0] == ("delete_faces", [f"face@{w},0,0" for w in walls], {})
    (row,) = out["converted"]
    assert row["was"] == "plain hole Ø6.6, through" and row["count"] == 4 and row["dimensions"] == {"D1@Hole2": 6.6} and out["volume_change_mm3"] == 0
    sw = imported(b)
    tc.convert_to_features([f"face@{walls[0]},0,0", f"face@{walls[1]},0,0"], "holes", only_these=True)
    assert [len(c[2]) for c in sw.calls("hole")] == [2]
    sw = imported(b, native=[walls[1]])  # it has its feature already
    assert "it belongs to Hole1 already" in tc.convert_to_features([f"face@{walls[1]},0,0", f"face@{walls[0]},0,0"], "holes")["skipped"][0]["why"]
    assert [len(c[2]) for c in sw.calls("hole")] == [3]


def test_sizes_outside_the_tables_come_second_and_a_wrong_shape_is_undone(imported):
    b = Block()
    m6, own, csk = b.hole(0, 0, (20, 5.5), (13.6, 5.5), (13.6, 3.3), (0, 3.3)), b.hole(40, 0, (20, 6), (12.5, 6), (12.5, 3.5), (0, 3.5)), b.hole(-40, 0, (20, 6), (16.75, 2.75), (0, 2.75))
    sw = imported(b, [1003, 1000, 1000])
    out = tc.convert_to_features([f"face@{m6[0]},0,0", f"face@{own[1]},0,0"], "holes")
    assert [(c[1], c[3]) for c in sw.calls("hole")] == [
        ("M6", {"kind": "counterbore"}), ("M6", {"kind": "counterbore", "diameter": 6.6, "head_diameter": 11, "head_depth": 6.4}),
        ("M6", {"kind": "counterbore", "diameter": 7, "head_diameter": 12, "head_depth": 7.5})]
    assert sw.undone == [2] and len(out["converted"]) == 2 and out["converted"][1]["was"] == "counterbore hole Ø7, head Ø12 x 7.5 deep, through"
    sw = imported(b, [990, 1000.02])
    with pytest.raises(SwError, match=r"Nothing was converted.*Ø5.5, head Ø12 x 90 deg, through: as a feature it would change the volume by 0.020 mm3"):
        tc.convert_to_features([f"face@{csk[0]},0,0"], "holes")
    assert sw.calls("hole")[1][3] == {"kind": "countersink", "diameter": 5.5, "head_diameter": 12, "head_angle": 90} and len(sw.undone) == 3  # both ways and the deletion


def test_an_error_of_solidworks_does_not_hide_what_was_converted_before_it(imported, monkeypatch):
    b = Block()
    one, two = b.hole(0, 0, (20, 3.3), (0, 3.3)), b.hole(40, 0, (20, 4), (0, 4))
    sw = imported(b)
    good = tc.hole

    def hole(size, *args, **more):
        if size == "Ø8":
            raise pywintypes.com_error(-2147352567, "Exception occurred.", None, None)
        return good(size, *args, **more)

    monkeypatch.setattr(tc, "hole", hole)
    out = tc.convert_to_features([f"face@{one[0]},0,0", f"face@{two[0]},0,0"], "holes")
    assert [r["was"] for r in out["converted"]] == ["plain hole Ø6.6, through"] and len(sw.calls("delete_faces")) == 2
    assert out["skipped"][0]["why"].startswith("plain hole Ø8, through: SolidWorks COM error 0x80020009")


def two_bores():
    b = Block()
    return b, [f"face@{b.hole(x, 0, (20, r), (0, r))[0]},0,0" for x, r in ((0, 3.3), (40, 4), (-40, 5))]


def test_what_cannot_be_undone_stops_the_conversion_and_is_named(imported, monkeypatch):
    b, refs = two_bores()
    sw = imported(b, [990] * 9, stuck=("Delete_faces1",))
    with pytest.raises(SwError, match=r"^Nothing was converted\. The part is not as it was: .*Delete_faces1 is still in the tree\. Take that away with feature_action") as e:
        tc.convert_to_features(refs, "holes")
    assert "the part is as it was" not in str(e.value) and str(e.value).count("not tried, as the part is not as it was") == 2
    assert len(sw.calls("delete_faces")) == 1 and sw.tree.names == ["Imported1", "Delete_faces1"]
    # one is converted already: that is told, and the trouble before it; an error of SolidWorks itself is no different
    sw = imported(b, stuck=("Delete_faces3",))
    good = tc.hole
    monkeypatch.setattr(tc, "hole", lambda size, *args, **more: good(size, *args, **more) if size == "Ø6.6" else refuses(-2147352567)())
    out = tc.convert_to_features(refs, "holes")
    assert next(iter(out)) == "warning" and "Delete_faces3 is still in the tree" in out["warning"] and "not_converted" not in out
    assert [r["features"] for r in out["converted"]] == [["Hole2"]] and [s["face"] for s in out["skipped"]] == refs[1:] and len(sw.calls("delete_faces")) == 2


def test_a_solidworks_that_is_gone_is_no_skipped_hole(imported, monkeypatch):
    b, refs = two_bores()
    sw = imported(b)
    monkeypatch.setattr(tc, "delete_faces", refuses(-2147023174))
    sw.sw.session = lambda: None
    with pytest.raises(pywintypes.com_error):
        tc.convert_to_features(refs, "holes")


def test_a_changed_volume_is_not_as_it_was(imported):
    sw = imported(Block())
    mark = tf._tree_end(sw.tree)
    assert tc._not_undone(sw.tree, mark, 1000.005, SwError("")) == "" and tc._not_undone(sw.tree, mark, 1300.0, SwError("")) == "its volume is 1000 mm3 instead of 1300"
    sw.tree.GetFeatureCount = refuses(-2147417846)
    assert tc._not_undone(sw.tree, mark, 1000.0, tf.LeftBehind(SwError("no."), "part of it")) == "part of it is still in the tree"


def test_a_hole_with_more_of_the_part_behind_it_stops_at_the_next_face(imported, monkeypatch):
    b = Block()
    bore, m6 = b.hole(0, 0, (20, 3.3), (0, 3.3)), b.hole(40, 0, (20, 5.5), (13.6, 5.5), (13.6, 3.3), (0, 3.3))
    lug = [(0, [0.0, -0.01, 0.0]), (0, [0.0, -0.02, 0.0])]
    sw = imported(b, behind=lug)
    out = tc.convert_to_features([f"face@{bore[0]},0,0", f"face@{m6[0]},0,0"], "holes")
    assert [c[-1] for c in sw.calls("hole")] == [{"end": "up_to_next"}, {"kind": "counterbore", "end": "up_to_next"}] and not any("note" in r for r in out["converted"])
    # where no way stops there, through all is right in shape when the lug behind has its opening already; that is said
    sw = imported(b, [990, 990, 990, 1000], behind=lug)
    (row,) = tc.convert_to_features([f"face@{bore[0]},0,0"], "holes")["converted"]
    assert [c[-1].get("end") for c in sw.calls("hole", "extrude")] == ["up_to_next"] * 3 + [None] and "runs on through the opening behind it" in row["note"]
    imported(b, [980, 990.2, 717, 717], behind=lug)  # where that is wrong too, what counts is why it did not end at the next face
    with pytest.raises(SwError, match=r"change the volume by -9.800 mm3\.$"):
        tc.convert_to_features([f"face@{m6[0]},0,0"], "holes", only_these=True)
    imported(b, behind=lug)
    good = tc.hole
    monkeypatch.setattr(tc, "hole", lambda *args, **more: good(*args, **more) | {"note": "This one is blind."})  # behind a curved wall
    assert tc.convert_to_features([f"face@{bore[0]},0,0"], "holes")["converted"][0]["note"] == "This one is blind."
    sw = imported(b, behind=lug[:1])  # beside a slanted exit a ray leaves the wall of the hole itself
    tc.convert_to_features([f"face@{bore[0]},0,0"], "holes")
    assert sw.calls("hole")[0][-1] == {}


def test_what_lies_behind_a_hole_is_found_by_rays(monkeypatch):
    # two lugs of 10, 20 apart, and an opening of 6 x 6 through both
    clevis = lambda x, y, z: (x < 10 or x > 30) and not (abs(y) < 3 and abs(z) < 3)
    for solid, more in ((clevis, True), (lambda x, y, z: x < 10 and clevis(x, y, z), False)):
        body = Cells((0, 10, 30, 40), (-20, -3, 3, 20), (-20, -3, 3, 20), solid)
        for name, stand_in in (("_doubles", list), ("_dispatches", list)):
            monkeypatch.setattr(ts, name, stand_in)
        monkeypatch.setattr(tc.g, "bodies", lambda doc, body=body: [body])
        assert tc._goes_on(body, {"at": [0.0, 0.0, 0.0], "direction": [1.0, 0.0, 0.0], "depth": 10.0, "diameter": 6.0}) is more


def test_flat_bottoms_broken_edges_and_threads(imported):
    b = Block()
    flat, broken = b.hole(0, 0, (20, 4), (15, 4)), b.hole(40, 0, (20, 6), (19, 5), (1, 5), (0, 6))
    tap = b.hole(-40, 0, (20, 2.5), (8, 2.5), (8 - 2.5 / math.tan(math.radians(59)), 0))
    sw = imported(b)
    tc.convert_to_features([f"face@{flat[0]},0,0"], "holes")
    assert not sw.calls("hole")
    assert sw.calls("sketch")[0][-1] == {"entities": [{"type": "circle", "center": [0, 20, 0], "radius": 4}], "coords": "model"}
    assert sw.calls("extrude")[0][-1] == {"sketch": "Sketch9", "cut": True, "depth": 5}
    sw = imported(b)
    out = tc.convert_to_features([f"face@{broken[1]},0,0"], "holes")
    assert [(c[1], c[-1]) for c in sw.calls("chamfer")] == [(1, {"edges": ["edge@45.000000,20.000000,0.000000"]}), (1, {"edges": ["edge@45.000000,0.000000,0.000000"]})]
    assert len(out["converted"][0]["features"]) == 3
    sw = imported(b)
    out = tc.convert_to_features([f"face@{tap[0]},0,0"], "holes", thread="M6")
    assert sw.calls("hole")[0][1:] == ("M6", [[-40, 20, 0]], {"kind": "tapped", "standard": "iso", "depth": 12}) and out["converted"][0]["was"] == "M6 tapped hole, 12 deep"
    with pytest.raises(SwError, match="made from a plain one with sharp edges"):
        tc.convert_to_features([f"face@{broken[1]},0,0"], "holes", thread="M10")
    with pytest.raises(SwError, match="thread goes with"):
        tc.convert_to_features(["face@0,0,0"], "pockets", thread="M10")


def test_what_is_no_plain_hole_is_left_with_its_reason(imported):
    b = Block()
    stepped = b.hole(30, 0, (20, 8), (16, 8), (16, 5), (10, 5), (10, 3), (0, 3))
    tapered, bored = b.hole(60, 0, (20, 7), (0, 6)), b.hole(-60, 0, (20, 6), (15, 6), (15, 3), (5, 3))
    b.prism(rounded(-40, -10, -10, 10, 3), 14)
    corner = next(i for i, f in enumerate(b.faces) if f.kind == "cylinder" and f.radius == 3 and f.span < 2)
    sw = imported(b)
    with pytest.raises(SwError) as e:
        tc.convert_to_features([f"face@{i},0,0" for i in (stepped[0], tapered[0], bored[0], corner, b.top)], "holes")
    for says in ("a stepped hole", "a tapered hole", "counterbore hole with a flat bottom", "the corner of a pocket?", f"face@{b.top},0,0: it belongs to no round hole."):
        assert says in str(e.value)
    assert sw.log == []


def corner(b, cx, cz, r, sx, sz, y0=0.0, y1=20.0):
    """A fillet of radius r on an upright edge of the block, between the walls at x = cx + sx * r and z = cz + sz * r."""
    x, z = b.face("plane", [cx + sx * r, 0, 0], [sx, 0, 0]), b.face("plane", [0, 0, cz + sz * r], [0, 0, sz])
    f = b.face("cylinder", [cx, 0, cz], [0, 1, 0], radius=r)
    b.edge("line", [cx + sx * r, y0, cz], [cx + sx * r, y1, cz], x, f)
    b.edge("line", [cx, y0, cz + sz * r], [cx, y1, cz + sz * r], z, f)
    return f


def test_the_sharp_edge_under_a_fillet():
    b = Block()
    f = corner(b, 94, 44, 6, 1, 1)
    assert tc._sharp_edge(f, b.faces, b.edges) == pytest.approx([100, 10, 50])
    b.prism(rounded(-40, -10, -10, 10, 3), 14)
    inner = next(i for i, x in enumerate(b.faces) if x.kind == "cylinder" and x.radius == 3)
    assert tc._sharp_edge(inner, b.faces, b.edges) == pytest.approx([-10, 17, -10])
    b.prism([("line", (45, 4), (65, 4), {}), ("circle", (65, 4), (65, -4), {"c": (65, 0), "r": 4, "m": (69, 0), "span": math.pi}),
             ("line", (65, -4), (45, -4), {}), ("circle", (45, -4), (45, 4), {"c": (45, 0), "r": 4, "m": (41, 0), "span": math.pi})], 15)
    assert tc._sharp_edge(len(b.faces) - 1, b.faces, b.edges) is None and tc._sharp_edge(b.top, b.faces, b.edges) is None
    # between a flat face and a round one that is not flat where they meet: a wall at x = 10 and a post of radius 5 at the origin of z
    post, wall = b.face("cylinder", [0, 0, 0], [0, 1, 0], radius=5), b.face("plane", [0, 0, -4], [0, 0, 1])
    x = math.sqrt((5 + 2) ** 2 - 2**2)  # a ball of 2 that touches both
    blend = b.face("cylinder", [x, 0, -2], [0, 1, 0], radius=2, concave=True)
    b.edge("line", [x, 0, -4], [x, 20, -4], wall, blend)
    b.edge("line", [5 * x / 7, 0, -10 / 7], [5 * x / 7, 20, -10 / 7], post, blend)
    assert tc._sharp_edge(blend, b.faces, b.edges) == pytest.approx([3, 10, -4])


@pytest.mark.parametrize("halves", [False, True])
def test_fillets_round_a_mouth_and_a_floor(imported, halves):
    b = Block(halves)
    w = b.wall(0, 0, 19, 10, 12, 10)
    n = 2 if halves else 1
    mouth, foot = ([b.face("torus", [0, y, 0], [0, 1, 0], radius=big, minor=r, concave=c) for _ in range(n)] for y, big, r, c in ((19, 11, 1, False), (12, 8, 2, True)))
    floor = b.face("plane", [0, 10, 0], [0, 1, 0])
    b.ring(0, 0, 20, 11, [b.top], mouth, b.top)
    b.ring(0, 0, 19, 10, mouth, w)
    b.ring(0, 0, 12, 10, w, foot)
    b.ring(0, 0, 10, 8, foot, [floor])
    for faces, y in ((mouth, 20), (foot, 10)):
        p = tc._sharp_edge(faces[0], b.faces, b.edges)
        assert [math.hypot(p[0], p[2]), p[1]] == pytest.approx([10, y])
    sw = imported(b)
    assert "its edge is rounded" in str(pytest.raises(SwError, tc.convert_to_features, [f"face@{w[0]},0,0"], "holes").value)
    assert "it is no fillet" in str(pytest.raises(SwError, tc.convert_to_features, [f"face@{w[0]},0,0"], "fillets").value) and sw.log == []
    for faces in (mouth, foot):
        assert "rounded edge or floor of a hole" in str(pytest.raises(SwError, tc.convert_to_features, [f"face@{faces[0]},0,0"], "fillets").value) and sw.log == []


def test_a_fillet_is_tried_without_what_it_runs_on_to(imported):
    b = Block()
    f = corner(b, 94, 44, 6, 1, 1)
    sw = imported(b, [1008, 1000])
    out = tc.convert_to_features([f"face@{f},0,0"], "fillets")
    assert [c[1:] for c in sw.calls("fillet")] == [(6, {"edges": ["edge@100.000000,10.000000,50.000000"]}), (6, {"edges": ["edge@100.000000,10.000000,50.000000"], "tangent_propagation": False})]
    assert out["converted"][0]["was"] == "fillet R6" and "not_converted" not in out


def test_a_pocket_is_sketched_before_its_faces_go(imported):
    b = Block()
    floor = b.prism(rounded(-60, -10, -20, 10, 3), 12)
    window = b.prism(polygon((0, -5), (24, -5), (24, 9), (0, 9)), 0, end=b.bottom)
    side = b.faces.index(next(f for f in b.faces if f.kind == "plane" and f.point[0] == 0 and f.point[2] == -5))
    sw = imported(b, [1000, 1500, 1000])
    out = tc.convert_to_features([f"face@{floor},0,0", f"face@{side},0,0"], "pockets")
    assert window == b.bottom and [c[0] for c in sw.log[:5]] == ["start_sketch", "modify_sketch", "finish_sketch", "delete_faces", "extrude"]
    (op,) = sw.calls("modify_sketch")[0][-1]["operations"]
    assert op["op"] == "convert" and len(op["refs"]) == 8 and "edge@-40.000000,20.000000,-10.000000" in op["refs"]
    assert len(sw.calls("delete_faces")[0][1]) == 9
    assert [c[-1] for c in sw.calls("extrude")] == [{"sketch": "Sketch9", "cut": True, **end} for end in ({"depth": 8}, {"end": "up_to_next"}, {"end": "through_all"})]
    # the undone cut took its sketch along: it is drawn again on the edges that are back, before the faces go once more
    assert [c[0] for c in sw.log[5:]] == ["start_sketch", "modify_sketch", "finish_sketch", "delete_faces", "extrude"] * 2 and len(sw.tree.names) == 5
    assert ["only its depth has" in r["note"] and "move_faces" in r["note"] for r in out["converted"]] == [True, False] and "no dimensions of its own" in out["converted"][1]["note"]
    assert [list(r["dimensions"]) for r in out["converted"]] == [["D1@Extrude5"], []]  # what goes through has a depth in SolidWorks too, which changes nothing
    assert [r["was"] for r in out["converted"]] == ["pocket 40 x 20 R3, 8 deep", "pocket 24 x 14, through"] and out["not_converted"] == {"pockets": 2}  # nothing changes in this block
    with pytest.raises(SwError, match="belongs to no pocket"):
        tc.convert_to_features([f"face@{b.top},0,0"], "pockets")
    plain = {"faces": [7, 8], "odd": []}
    assert tc._unfit_pocket(plain, {3}) is None and "there is a hole in it" in tc._unfit_pocket(plain, {8})
    for more, says in (({"levels": [3, 6]}, "several depths"), ({"floor_radius": [1, 2]}, "several radii"), ({"odd": [[8]]}, "neither straight walls"), ({"note": "It narrows."}, "It narrows")):
        assert says in tc._unfit_pocket(plain | more, set())


# ------------------------------------------------------------------------------------------ dfm_check by rays


class Cells:
    """A body of those boxes of a grid (mm) whose middle is in `solid`, which answers as SolidWorks does: its faces with their
    triangles, and the document that casts rays at it. Faces that look the same way at one level are one face."""

    Name = "Part"

    def __init__(self, xs, ys, zs, solid):
        self.grid, self.solid, self.rays = (xs, ys, zs), solid, 0
        self.Extension, sides = self, {}
        full = lambda c: all(0 <= i < len(v) - 1 for i, v in zip(c, self.grid)) and solid(*((v[i] + v[i + 1]) / 2 for i, v in zip(c, self.grid)))
        for c in itertools.product(*(range(len(v) - 1) for v in self.grid)):
            for k, s in itertools.product(range(3), (0, 1)):
                if full(c) and not full(tuple(i + (2 * s - 1) * (n == k) for n, i in enumerate(c))):
                    u, v = (n for n in range(3) if n != k)
                    corner = lambda a, b, c=c, k=k, s=s, u=u, v=v: [self.grid[n][c[n] + {k: s, u: a, v: b}[n]] / 1000 for n in range(3)]
                    p, q, r, t = corner(0, 0), corner(1, 0), corner(1, 1), corner(0, 1)
                    sides.setdefault((k, s, p[k]), []).extend([[p, q, r], [p, r, t]])
        self.faces = [self.face("Plane", tris, [(2 * s - 1.0) * (n == k) for n in range(3)]) for (k, s, _), tris in sides.items()]

    @staticmethod
    def face(kind, tris, normal=None, closest=None, params=None, **surface):
        """A face of these triangles (m); a hollow one when it is round."""
        points = [p for t in tris for p in t]
        is_ = {f"Is{n}": lambda n=n: n == kind for n in ("Plane", "Cylinder", "Cone")}
        surf = SimpleNamespace(**is_, **{f"{kind}Params": params or [*normal, *points[0]]}, **surface)
        return SimpleNamespace(
            Normal=normal, GetArea=lambda: sum(ts._area(t) for t in tris), GetTessTriangles=lambda _: [c for p in points for c in p], FaceInSurfaceSense=lambda: kind != "Plane",
            GetBox=[f(p[n] for p in points) for f in (min, max) for n in range(3)], GetClosestPointOn=closest, GetSurface=lambda: surf)

    def inside(self, p):
        return all(v[0] < c < v[-1] for c, v in zip(p, self.grid)) and self.solid(*p)

    def cuts(self, p, d):
        """How far on a ray can go in or out (mm)."""
        return {(x - c) / w for c, w, v in zip(p, d, self.grid) if abs(w) > 1e-12 for x in v}

    def GetFaces(self):  # noqa: N802
        return self.faces

    def GetType(self):  # noqa: N802
        return "swSolidBody"

    def RayIntersections(self, bodies, points, ways, *_):  # noqa: N802
        self.found = []
        for n in range(len(points) // 3):
            p, d = [1000 * c for c in points[3 * n:3 * n + 3]], ways[3 * n:3 * n + 3]
            at = sorted({0.0, 1e4} | {t for t in self.cuts(p, d) if t > 1e-9})
            full = [self.inside([c + w * (a + b) / 2 for c, w in zip(p, d)]) for a, b in itertools.pairwise(at)]
            for t, a, b in zip(at[1:], full, full[1:]):
                if a != b:
                    self.found += [0, n, 1, *((c + w * t) / 1000 for c, w in zip(p, d))]
            self.rays += 1

    def GetRayIntersectionsPoints(self):  # noqa: N802
        return self.found


class Drilled(Cells):
    """A plate of 60 x 40 x 20 with a hole of 10 from above that ends in a point, `left` mm above the bottom; below 0 it has come
    through. The cone can be in halves, as in an import."""

    def __init__(self, left, point=118, halves=1):
        self.left, self.half, self.rays, self.Extension = left, math.radians(point / 2), 0, self
        self.foot, slope, n = left + 5 / math.tan(self.half), math.tan(self.half), 36
        self.grid = (-30, 30), (0, self.foot, 20), (-20, 20)
        low = max(0.0, left)
        self.solid = lambda x, y, z: math.hypot(x, z) > (5 if y > self.foot else (y - left) * slope)
        ring = lambda k, r, y: [r * math.cos(math.tau * k / n) / 1000, y / 1000, r * math.sin(math.tau * k / n) / 1000]
        quad = lambda a, b, c, d: [[a, b, c], [a, c, d]]
        box = lambda s, k: [[(v if i != k else abs(v) * s) / 1000 for i, v in enumerate(p)] for p in ((-30, 0, -20), (30, 0, -20), (30, 0, 20), (-30, 0, 20))]
        wall = lambda x, z, dx, dz: quad(*([a / 1000, b / 1000, c / 1000] for a, b, c in ((x - dx, 0, z - dz), (x + dx, 0, z + dz), (x + dx, 20, z + dz), (x - dx, 20, z - dz))))

        def rim(k):  # where the ray from the axis leaves the plate
            c, s = math.cos(math.tau * k / n), math.sin(math.tau * k / n)
            t = min(30 / max(abs(c), 1e-9), 20 / max(abs(s), 1e-9))
            return [t * c / 1000, 0.02, t * s / 1000]

        def on_cone(x, y, z):
            r, (c, s) = math.hypot(x, z), (math.cos(self.half), math.sin(self.half))
            q = min(max(r * s + (y - left / 1000) * c, (low - left) / 1000 / c), 0.005 / s)
            u, w = (x / r, z / r) if r > 1e-12 else (1.0, 0.0)
            return [u * q * s, left / 1000 + q * c, w * q * s, 0.0, 0.0]

        def out_of_cone(x, y, z):
            r = math.hypot(x, z)
            return [math.cos(self.half) * x / r, -math.sin(self.half), math.cos(self.half) * z / r]

        sector = [quad(ring(k, 5, self.foot), ring(k + 1, 5, self.foot), ring(k + 1, (low - left) * slope, low), ring(k, (low - left) * slope, low)) for k in range(n)]
        cone = [0.0, self.foot / 1000, 0.0, 0.0, -1.0, 0.0, 0.005, self.half]
        self.faces = [
            self.face("Plane", quad(*box(1, 1)), [0.0, -1.0, 0.0]), self.face("Plane", [t for k in range(n) for t in quad(ring(k, 5, 20), ring(k + 1, 5, 20), rim(k + 1), rim(k))], [0.0, 1.0, 0.0]),
            *(self.face("Plane", wall(30 * s, 0, 0, 20), [float(s), 0.0, 0.0]) for s in (1, -1)), *(self.face("Plane", wall(0, 20 * s, 30, 0), [0.0, 0.0, float(s)]) for s in (1, -1)),
            self.face("Cylinder", [t for k in range(n) for t in quad(ring(k, 5, 20), ring(k + 1, 5, 20), ring(k + 1, 5, self.foot), ring(k, 5, self.foot))], params=[0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.005]),
            *(self.face("Cone", [t for s in sector[h * n // halves:(h + 1) * n // halves] for t in s], closest=on_cone, params=cone, EvaluateAtPoint=out_of_cone) for h in range(halves))]

    def cuts(self, p, d):
        out, h = super().cuts(p, d), p[1] - self.left
        for k, off in ((0.0, 25.0), (math.tan(self.half) ** 2, 0.0)):  # x2 + z2 = k (y - tip)2 + off
            a, b, c = d[0]**2 + d[2]**2 - k * d[1]**2, p[0] * d[0] + p[2] * d[2] - k * h * d[1], p[0]**2 + p[2]**2 - k * h * h - off
            if abs(a) > 1e-12 and b * b >= a * c:
                out |= {(-b + s * math.sqrt(b * b - a * c)) / a for s in (1, -1)}
            elif abs(a) <= 1e-12 < abs(b):
                out.add(-c / (2 * b))
        return out


class Prism(Cells):
    """An outline in x and y (mm, counterclockwise), 60 long along z, that is seen whole from its first corner; with its edges."""

    def __init__(self, *corners):
        self.corners, self.rays, self.Extension = corners, 0, self
        self.sides = [(a, b, (b[1] - a[1], a[0] - b[0]), math.dist(a, b)) for a, b in zip(corners, (*corners[1:], corners[0]))]
        self.grid = *((min(c) - 1, max(c) + 1) for c in zip(*corners)), (-30, 30)
        at = lambda p, z: [p[0] / 1000, p[1] / 1000, z / 1000]
        self.faces = [self.face("Plane", [[at(a, -30), at(b, -30), at(b, 30)], [at(a, -30), at(b, 30), at(a, 30)]], [n[0] / long, n[1] / long, 0.0],
                                closest=lambda x, y, z, a=a, b=b: [*self.near((1000 * x, 1000 * y), a, b), min(max(z, -0.03), 0.03)]) for a, b, n, long in self.sides]
        self.faces += [self.face("Plane", [[at(corners[0], z), at(a, z), at(b, z)] for a, b in itertools.pairwise(corners[1:])], [0.0, 0.0, z / 30], closest=lambda *p, z=z: self.on_end(*p, z)) for z in (-30, 30)]

    @staticmethod
    def near(p, a, b):
        t = min(max(sum((q - i) * (j - i) for q, i, j in zip(p, a, b)) / math.dist(a, b) ** 2, 0.0), 1.0)
        return [(i + t * (j - i)) / 1000 for i, j in zip(a, b)]

    def on_end(self, x, y, _, z):
        p = 1000 * x, 1000 * y
        return [*([x, y] if self.solid(*p, 0) else min((self.near(p, a, b) for a, b, *_ in self.sides), key=lambda q: math.dist(q, (x, y)))), z / 1000]

    def solid(self, x, y, z):
        return sum((a[1] > y) != (b[1] > y) and x < a[0] + (y - a[1]) * (b[0] - a[0]) / (b[1] - a[1]) for a, b, *_ in self.sides) % 2 == 1

    def cuts(self, p, d):
        flat = {((a[0] - p[0]) * n[0] + (a[1] - p[1]) * n[1]) / w for a, _, n, _ in self.sides if abs(w := d[0] * n[0] + d[1] * n[1]) > 1e-9}
        return flat | super().cuts(p, d)

    def read(self):
        n = len(self.corners)
        long = [dfm.Edge("line", [[*p, -30.0], [*p, 30.0]], sides=sorted({(k - 1) % n, k})) for k, p in enumerate(self.corners)]
        ends = {z: [dfm.Edge("line", [[*a, z], [*b, z]], sides=[k, n + (z > 0)]) for k, (a, b, *_) in enumerate(self.sides)] for z in (-30.0, 30.0)}
        faces = [dfm.Face("plane", [dfm.Loop(True, [long[k], ends[30.0][k], long[(k + 1) % n], ends[-30.0][k]])], way=f.Normal) for k, f in enumerate(self.faces[:n])]
        return faces + [dfm.Face("plane", [dfm.Loop(True, ends[z])], way=[0.0, 0.0, z / 30]) for z in (-30.0, 30.0)]


class Bar(Cells):
    """A round bar of 20 with a square passage of 13 along it: 10 - 6.5 sqrt 2 thick behind its corners; beside its walls 3.5, and
    10 cos 30 - 6.5 where the outside leans 30 degrees."""

    def __init__(self):
        self.rays, self.Extension, self.grid = 0, self, ((-6.5, 6.5), (-6.5, 6.5), (-30, 30))
        self.corners = [(6.5, -6.5), (6.5, 6.5), (-6.5, 6.5), (-6.5, -6.5)]
        at = lambda p, z: [p[0] / 1000, p[1] / 1000, z / 1000]
        tube = lambda a, b: [[at(a, -30), at(b, -30), at(b, 30)], [at(a, -30), at(b, 30), at(a, 30)]]
        ring = [(10 * math.cos(math.tau * k / 48), 10 * math.sin(math.tau * k / 48)) for k in range(49)]
        self.faces = [self.face("Plane", tube(a, b), [-float(k == 0) + (k == 2), -float(k == 1) + (k == 3), 0.0],
                                closest=lambda x, y, z, a=a, b=b: [*Prism.near((1000 * x, 1000 * y), a, b), z]) for k, (a, b) in enumerate(zip(self.corners, (*self.corners[1:], self.corners[0])))]
        self.faces.append(self.face("Cylinder", [t for a, b in itertools.pairwise(ring) for t in tube(a, b)], params=[0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.01]))
        self.faces[-1].FaceInSurfaceSense = lambda: False

    def inside(self, p):
        return abs(p[2]) < 30 and math.hypot(*p[:2]) < 10 and max(abs(p[0]), abs(p[1])) > 6.5

    def cuts(self, p, d):
        a, b, c = d[0]**2 + d[1]**2, p[0] * d[0] + p[1] * d[1], p[0]**2 + p[1]**2 - 100
        return super().cuts(p, d) | ({(-b + s * math.sqrt(b * b - a * c)) / a for s in (1, -1)} if a > 1e-12 and b * b >= a * c else set())

    def read(self):
        edges = [dfm.Edge("line", [[*p, -30.0], [*p, 30.0]], sides=sorted({(k - 1) % 4, k})) for k, p in enumerate(self.corners)]
        return [dfm.Face("plane", [dfm.Loop(True, [edges[k], edges[(k + 1) % 4]])], way=f.Normal) for k, f in enumerate(self.faces[:4])] + [dfm.Face("cylinder", [])]


@pytest.fixture
def check(monkeypatch):
    def run(body, process="machined", **args):
        sw = FakeSW(body)
        monkeypatch.setattr(dfm, "SW", sw)
        monkeypatch.setattr(ts, "SW", sw)
        monkeypatch.setattr(ts, "_doubles", list)
        monkeypatch.setattr(ts, "_dispatches", list)
        monkeypatch.setattr(ts, "_one_body", lambda doc, name: body)
        monkeypatch.setattr(dfm, "_chosen", lambda doc, name: [body])
        monkeypatch.setattr(dfm, "_material", lambda doc: None)
        monkeypatch.setattr(dfm, "_read", lambda b: b.read() if hasattr(b, "read") else [])
        monkeypatch.setattr(dfm, "_print_readings", lambda *_: ([], 100.0, 0))
        return dfm.dfm_check(process=process, **args)

    return run


def pocketed(**more):
    """A block of 100 x 60 x 20 with a pocket of 97 x 40, 18 deep: walls of 1.5 and 10, a floor of 2."""
    return Cells((-50, -48.5, 48.5, 50), (0, 2, 20), (-30, -20, 20, 30), lambda x, y, z: not (abs(x) < 48.5 and abs(z) < 20 and y > 2))


def rows(out, rule):
    return sorted(f["value"] for f in out["findings"] if f["rule"] == rule)


def test_walls_are_measured_from_face_to_face(check):
    body = pocketed()
    out = check(body, limits={"wall": 1.0})
    assert out["ok"] is True and out["checked"]["wall"]["tightest"] == {"value": 1.5, "limit": 1, "unit": "mm"} and out["checked"]["wall"]["source"] == "your limits"
    assert out["checked"]["wall"]["measured"] == 8  # five walls, the rim from top to bottom, and the block along its floor both ways
    assert 2000 < body.rays == out["sampled"]["rays"] <= dfm._MOST_RAYS and 0 < out["sampled"]["points_apart_mm"] < 5
    assert "wall and floor" not in " ".join(out["not_checked"]) and "reach=true" in " ".join(out["not_checked"])
    out = check(body, limits={"wall": 1.8})
    assert out["ok"] is False and rows(out, "wall") == [1.5, 1.5] and out["advice"].keys() == {"wall"}
    x = float(out["findings"][0]["at"].removeprefix("face@").split(",")[0])
    assert abs(x) in (48.5, 50) and "through to face@" in out["findings"][0]["what"]
    assert rows(check(body, limits={"wall": 2.1}), "wall") == [1.5, 1.5, 2]
    assert rows(check(body, "printed", limits={"wall": 1.8}), "wall") == [1.5, 1.5] and check(body, limits={"wall": 0})["ok"] is True
    out = check(pocketed())  # nothing is asked, nothing is cast
    assert "sampled" not in out and "wall" not in out["checked"] and "limits={'wall': 1.0}" in out["not_checked"][0]


@pytest.mark.parametrize("point, halves", [(90, 1), (118, 1), (118, 2), (135, 1), (140, 1)])
def test_a_floor_is_thinnest_under_the_point_of_a_drill(check, point, halves):
    body = Drilled(0.4, point, halves)
    for process in ("machined", "printed"):
        out = check(body, process, limits={"wall": 1.0})
        thin = out["findings"][0]
        assert out["ok"] is False and (thin["value"], thin["at"]) == (0.4, "face@0,0.4,0") and thin["what"] == "wall under the point of a hole, through to face@0,0,0"
        assert body.rays == out["sampled"]["rays"] == out["sampled"]["points"] + 1  # the ray from the point, once for both halves
        body.rays = 0
    assert check(Drilled(1.2, point, halves), limits={"wall": 1.0})["ok"] is True


def test_a_drill_that_nearly_or_really_comes_through(check):
    out = check(Drilled(0.005), limits={"wall": 1.0})  # less than a ray can tell
    assert out["ok"] is False and out["incomplete"] == ["wall"] and "behind 1 point(s) of holes or inside edges, 0.01 mm or less if anything: face@0,0.005,0" in out["not_checked"][0]
    open_ = Drilled(-1.0)
    out = check(open_, limits={"wall": 1.0})
    assert open_.rays == out["sampled"]["points"] and "incomplete" not in out


def groove(left, angle, lean=0.0):
    """A plate 20 thick with a V groove from above, down to `left` mm above a bottom that rises by `lean` degrees."""
    wide = (20 - left) * math.tan(math.radians(angle / 2))
    end, rise = wide + 6, (wide + 6) * math.tan(math.radians(lean))
    return Prism((0, left), (-wide, 20), (-end, 20), (-end, -rise), (end, rise), (end, 20), (wide, 20))


def test_walls_are_thinnest_behind_inside_edges(check):
    for angle in (60, 90, 140):
        body = groove(0.4, angle)
        out = check(body, "printed", limits={"wall": 1.0})
        thin = out["findings"][0]
        assert out["ok"] is False and thin["value"] == 0.4 and thin["at"].startswith("edge@0,0.4,") and "wall behind an inside edge, through to face@0,0," in thin["what"]
        assert out["sampled"]["points"] < body.rays == out["sampled"]["rays"] <= out["sampled"]["points"] + 25 and check(groove(1.2, angle), "printed", limits={"wall": 1.0})["ok"] is True
    # square across to a bottom that leans it is less than straight down
    assert check(groove(0.4, 90, 20), "printed", limits={"wall": 1.0})["findings"][0]["value"] == pytest.approx(0.4 * math.cos(math.radians(20)), abs=1e-3)
    # an angle of 10 thick with 16 off its outer corner: from the inner corner to that it is (10 + 10 - 16) / sqrt 2
    angle = Prism((10, 10), (10, 40), (0, 40), (0, 16), (16, 0), (40, 0), (40, 10))
    assert rows(check(angle, "printed", limits={"wall": 3.0}), "wall") == [pytest.approx(4 / math.sqrt(2), abs=1e-3)]
    # with the corner there both faces beside the inner edge measure what is behind it, and no ray is spent on that
    whole = Prism((10, 10), (10, 40), (0, 40), (0, 0), (40, 0), (40, 10))
    assert check(whole, "printed", limits={"wall": 11.0})["sampled"]["points"] == whole.rays


def test_every_corner_of_a_passage_is_a_place_of_its_own(check):
    left = round(10 - 6.5 * math.sqrt(2), 3)
    assert rows(check(Bar(), "printed", limits={"wall": 1.0}), "wall") == [left] * 4
    assert sorted(f["at"].rsplit(",", 1)[0] for f in check(Bar(), "printed", limits={"wall": 1.0})["findings"] if f["rule"] == "wall") == ["edge@-6.5,-6.5", "edge@-6.5,6.5", "edge@6.5,-6.5", "edge@6.5,6.5"]
    *corners, a, b, c, d = rows(check(Bar(), "printed", limits={"wall": 3.6}), "wall")
    assert corners == [left] * 4 and all(10 * math.cos(math.radians(30)) - 6.5 <= v < 2.5 for v in (a, b, c, d))


def test_more_inside_edges_than_rays(check, monkeypatch):
    body = groove(0.4, 90)
    check(body, "printed", limits={"wall": 1.0})
    skin = dfm._Skin(body.faces)
    assert dfm._roots(skin, body.read(), 5.0, 0) == ([], 1)
    ((root,), dark) = dfm._roots(skin, body.read(), 5.0, 1)  # one point is the middle
    assert dark == 0 and root.at == pytest.approx([0, 0.0004, 0]) and root.way == pytest.approx([0, -1, 0])
    assert [round(1000 * r.at[2], 2) for r in dfm._roots(skin, body.read(), 5.0, 3)[0]] == [-29.95, 0, 29.95]
    # the bottom is 0.4 thick and nothing else is near: an edge that was left out is missed only by a limit above that
    assert dfm._roots(skin, body.read(), 5.0, 0, 0.3) == ([], 0) and dfm._roots(skin, body.read(), 5.0, 9, 0.3, 0.3) == ([], 0)
    monkeypatch.setattr(dfm, "_spread", lambda spots, most: (spots[:19], 0))
    monkeypatch.setattr(dfm, "_Rays", lambda left=20, R=dfm._Rays: R(left=left))
    out = check(body, "printed", limits={"wall": 1.0})
    assert out["incomplete"] == ["wall"]
    assert out["not_checked"][0] == "Part: walls behind 1 points of holes and inside edges, because the check stops at 20000 rays"  # one body: nothing to check one by one


def scored(left, above, below, off=0.0):
    """A plate 5 thick with a V groove from below, 2 deep, and one from above, `off` mm beside it, that leave so much between their points."""
    a, b = 2 * math.tan(math.radians(below / 2)), (3 - left) * math.tan(math.radians(above / 2))
    return Prism((0, 2), (a, 0), (30, 0), (30, 5), (off + b, 5), (off, 2 + left), (off - b, 5), (-30, 5), (-30, 0), (-a, 0))


def test_what_is_left_between_two_inside_edges(check):
    for above, below, off in ((90, 90, 0), (60, 60, 0), (60, 45, 0), (30, 30, 0), (90, 60, 0), (90, 89, 0), (90, 90, 0.1)):
        for process in ("printed", "machined"):
            (thin,) = [f for f in check(scored(0.4, above, below, off), process, limits={"wall": 1.0})["findings"] if f["rule"] == "wall"]
            assert thin["value"] == round(math.hypot(0.4, off), 3) and thin["at"] == "edge@0,2,0" and thin["what"].endswith(f"through to edge@{off:g},2.4,0"), (above, below, off)
    out = check(scored(1.2, 60, 60), "printed", limits={"wall": 1.0})
    assert out["ok"] is True and out["checked"]["wall"]["tightest"]["value"] == 1.2  # it is told all the same
    # two square openings, corner to corner: everything is square, and no face looks at another one across what is left
    knee = Prism((0.3, 4.7), (20, 4.7), (20, 30), (0, 30), (0, 5), (-20, 5), (-20, -20), (0.3, -20))
    assert rows(check(knee, "printed", limits={"wall": 1.0}), "wall") == [round(0.3 * math.sqrt(2), 3)]
    # on a stair the inside edges are as near to each other, with nothing thin between them
    stair = Prism((0, 0), (20, 0), (20, 6), (19.5, 6), (19.5, 6.5), (19, 6.5), (19, 7), (18.5, 7), (18.5, 7.5), (0, 7.5))
    assert check(stair, "printed", limits={"wall": 1.0})["ok"] is True


def flat_faces(*outlines):
    """Flat faces from their outlines (mm, counterclockwise from outside, first corner a convex one), and what they are for _webs."""
    sub, cross = (lambda p, q: [i - j for i, j in zip(p, q)]), (lambda u, v: [u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]])
    dot = lambda u, v: sum(i * j for i, j in zip(u, v))
    shown, edges, lines = [], {}, [[(p, q) for p, q in zip(o, (*o[1:], o[0]))] for o in outlines]

    def closest_on(sides, n, at):
        a, b = [k for k in range(3) if k != max(range(3), key=lambda k: abs(n[k]))]

        def closest(*metres):
            p = [1000 * c for c in metres]
            p = [c - dot(sub(p, at), n) * w for c, w in zip(p, n)]
            if sum((u[b] > p[b]) != (v[b] > p[b]) and p[a] < u[a] + (p[b] - u[b]) * (v[a] - u[a]) / (v[b] - u[b]) for u, v in sides) % 2:
                return [c / 1000 for c in p]
            on = lambda u, v: [i + min(max(dot(sub(p, u), sub(v, u)) / dot(sub(v, u), sub(v, u)), 0), 1) * (j - i) for i, j in zip(u, v)]
            return [c / 1000 for c in min((on(u, v) for u, v in sides), key=lambda q: math.dist(p, q))]

        return closest

    for k, (o, sides) in enumerate(zip(outlines, lines)):
        n = cross(sub(o[1], o[0]), sub(o[2], o[1]))
        n = [c / math.hypot(*n) for c in n]
        for p, q in sides:
            edges.setdefault(frozenset((p, q)), dfm.Edge("line", [list(p), list(q)])).sides.append(k)
        surface = SimpleNamespace(IsPlane=lambda: True, IsCylinder=lambda: False, PlaneParams=[*n, *(c / 1000 for c in o[0])])
        shown.append(SimpleNamespace(GetSurface=lambda s=surface: s, Normal=n, GetClosestPointOn=closest_on(sides, n, o[0]), GetBox=lambda o=o: [f(c) / 1000 for f in (min, max) for c in zip(*o)]))
    return shown, [dfm.Face("plane", [dfm.Loop(True, [edges[frozenset(s)] for s in sides])]) for sides in lines]


def test_the_corners_of_what_stands_on_a_face_are_no_walls(monkeypatch):
    """The foot of a boss is an inside edge all round: from one side of a rounded or broken corner to the other is no wall."""
    monkeypatch.setattr(dfm, "SW", SimpleNamespace(cast=lambda obj, _: obj))
    monkeypatch.setattr(dfm, "_first", lambda doc, body, spots, ways: {})  # nothing but material, wherever it looks

    def webs(*outlines, limit=1.0):
        shown, faces = flat_faces(*outlines)
        return [round(w.thick, 3) for w in dfm._webs(None, None, dfm._Skin(shown), faces, {}, limit, 1000)[0] if w.thick < limit]

    def standing(foot, top, *plate):  # on y 10, 8 high; foot and top in x and z
        rows = [[(x, y, z) for x, z in o] for o, y in ((foot, 10), (top, 18))]
        return [*plate, *([rows[0][k - len(foot) + 1], rows[0][k], rows[1][k], rows[1][k - len(foot) + 1]] for k in range(len(foot)))]

    at = lambda *corners: [(x, 10, z) for x, z in corners]
    corners = [(9.5, 6), (-9.5, 6), (-10, 5.5), (-10, -5.5), (-9.5, -6), (9.5, -6), (10, -5.5), (10, 5.5)]  # broken by 0.5
    ring = lambda foot: at((-30, -20), (-30, 20), (30, 20), (30, -20), (-30, -20), *foot, foot[0])  # the plate round it
    assert webs(*standing(corners, corners, ring(corners))) == []
    # the top of the plate in two faces that meet at the corners of the boss
    left = at((-30, -20), (-30, 20), (9.5, 20), *corners[:6], (9.5, -20))
    right = at((9.5, 20), (30, 20), (30, -20), (9.5, -20), (9.5, -6), (10, -5.5), (10, 5.5), (9.5, 6))
    assert webs(*standing(corners, corners, left, right)) == []
    # a rib whose sides lean in is thinnest at its foot, and no two faces measure it
    foot, top = ([(x, 12), (-x, 12), (-x, -12), (x, -12)] for x in (0.3, 3))
    assert webs(*standing(foot, top, ring(foot))) == [0.6]
    # a tab sunk 1 into the plate over whose end it stands out: the short edge between them is no wall
    tab = [at((-30, -20), (-30, 20), (30, 20), (30, 8), (20, 8), (20, -8), (30, -8), (30, -20)),
           [(30, y, z) for y, z in ((0, -20), (10, -20), (10, -8), (9, -8), (9, 8), (10, 8), (10, 20), (0, 20))],
           [(x, y, -8) for x, y in ((20, 10), (20, 15), (40, 15), (40, 9), (30, 9), (30, 10))], [(x, y, 8) for x, y in ((30, 10), (30, 9), (40, 9), (40, 15), (20, 15), (20, 10))],
           [(30, 9, -8), (40, 9, -8), (40, 9, 8), (30, 9, 8)], [(20, 10, -8), (20, 10, 8), (20, 15, 8), (20, 15, -8)]]
    assert webs(*tab, limit=1.5) == []


def test_edges_that_meet_in_a_corner_say_its_wall_once():
    """The square pocket in a round bar: behind each of its corners the upright edge and both edges of the floor find the same wall."""
    def wall(of, thick, at, out, face=None):
        ref = dfm.Edge("line", [at, at])
        return dfm.Wall(thick, ts.Spot(-1 - of if face is None else face, [c / 1000 for c in at], [0.0, 0.0, 1.0], 0.0), 9, [c / 1000 for c in out],
                        dfm.Root(of, at, [0.0, 0.0, 1.0], {}, ref, "wall behind an inside edge"))
    upright, floor = wall(0, 0.808, [6.5, 10.05, 6.5], [7.07, 10.05, 7.07]), wall(1, 0.845, [6.5, 10.0, 6.45], [7.15, 10.0, 7.0])
    other, flank = wall(2, 0.808, [-6.5, 10.05, 6.5], [-7.07, 10.05, 7.07]), wall(3, 0.9, [6.5, 10.0, 6.4], [7.15, 10.0, 6.9], face=4)
    said = lambda *walls: sorted((r.value, round(r.at[0])) for r in dfm._wall_readings(list(walls), 1.0))
    assert said(floor, upright, other) == [(0.808, -7), (0.808, 7)]
    assert said(upright, flank) == [(0.808, 7), (0.9, 7)]  # with the readings of a flat face it stands for that whole wall
    through = wall(4, 0.9, [6.5, 9.95, 6.5], [6.5, 5.0, 6.5])  # from the same place another way: down through the floor
    assert said(upright, through) == [(0.808, 7), (0.9, 6)]


def test_where_two_edges_are_nearest():
    line = lambda a, b: dfm.Edge("line", [a, b])
    ring = lambda r, y, k=73, of=72: dfm.Edge("circle", [[r * math.cos(math.tau * n / of), y, r * math.sin(math.tau * n / of)] for n in range(k)], [0, y, 0], r)
    near = lambda a, b: [math.dist(p, q) for p, q in dfm._nearest_places(a, b)]
    # crossing far from their ends and from any point one would look from
    ((p, q),) = dfm._nearest_places(line([-200, 2.4, 12], [200, 2.4, 12]), line([9.5, 2, -200], [9.5, 2, 200]))
    assert (p, q) == (pytest.approx([9.5, 2.4, 12]), pytest.approx([9.5, 2, 12]))
    assert near(line([0, 0, 0], [10, 0, 0]), line([13, 4, 0], [20, 4, 0])) == [pytest.approx(5)]
    side = dfm._nearest_places(line([0, 0, 0], [10, 0, 0]), line([14, 3, 0], [4, 3, 0]))  # they run beside each other from 4 to 10
    assert side[0][0][0] == 7 and sorted(p[0] for p, _ in side) == pytest.approx([4.12, 5.5, 7, 8.5, 9.88]) and all(math.dist(p, q) == pytest.approx(3) for p, q in side)
    # two ring grooves, one outside and one in the bore, and a half one beside a line that its middle comes nearest to
    assert near(ring(10, 0), ring(9.7, 0.4)) == pytest.approx([0.5] * 5)
    assert near(ring(10, 0, 37), line([-5, 0, 10.3], [5, 0, 10.3])) == [pytest.approx(0.3, abs=1e-6)]
    assert near(ring(10, 0, 37), line([-5, 0, -1], [5, 0, -1])) == [pytest.approx(math.sqrt(26), abs=1e-6)] * len(near(ring(10, 0, 37), line([-5, 0, -1], [5, 0, -1])))


@pytest.mark.parametrize("at_tip", [[0.0, 0.0, 0.0], None])
def test_two_drill_points_that_face_each_other(monkeypatch, at_tip):
    """Drilled on one axis from both sides, 5 left: the ray from one point comes out at the other, where a cone has no normal."""
    half = math.radians(59)

    def cone(tip, way):  # way: from the point to the mouth
        foot = tip + way * 2.5e-3 / math.tan(half)

        def closest(x, y, z):
            r, d = math.hypot(x, z), (y - tip) * way
            q = min(max(r * math.sin(half) + d * math.cos(half), 0), 2.5e-3 / math.sin(half))
            u = (x / r, z / r) if r > 1e-12 else (1, 0)
            return [u[0] * q * math.sin(half), tip + way * q * math.cos(half), u[1] * q * math.sin(half)]

        normal = lambda x, y, z: at_tip if (r := math.hypot(x, z)) < 1e-9 else [math.cos(half) * x / r, -way * math.sin(half), math.cos(half) * z / r]
        surf = SimpleNamespace(IsPlane=lambda: False, IsCylinder=lambda: False, IsCone=lambda: True, ConeParams=[0, foot, 0, 0, -way, 0, 2.5e-3, half], EvaluateAtPoint=normal)
        return SimpleNamespace(GetSurface=lambda: surf, FaceInSurfaceSense=lambda: True, GetClosestPointOn=closest,
                               GetBox=[-2.5e-3, min(tip, foot), -2.5e-3, 2.5e-3, max(tip, foot), 2.5e-3])

    monkeypatch.setattr(dfm, "SW", FakeSW(None))
    beside = lambda p: math.hypot(p[0], p[2]) / math.tan(half)
    monkeypatch.setattr(dfm, "_hits", lambda doc, bodies, base, ways: [  # a slanted ray goes on into the plate
        (n, [p[0], 5e-3 + beside(p) if w[1] > 0 else -beside(p), p[2]]) for n, (p, w) in enumerate(zip(base, ways)) if abs(w[1]) == 1])
    gaps = []
    walls, used = dfm._at_roots(None, SimpleNamespace(Name="Part"), dfm._Skin([cone(0.0, -1), cone(5e-3, 1)]), [ts.Spot(0, [0, 0, 0], [0, 1, 0], 1e-6)], [], [], 1.0, 100, 1, gaps, ("wall",))
    assert gaps == [] and [w.thick for w in walls] == pytest.approx([5, 5], abs=dfm._FINE) and {r.rule for r in dfm._wall_readings(walls, 1.0)} == {"wall"} and used > 2


def test_what_no_straight_tool_gets_to(check):
    out = check(pocketed(), reach=True)
    assert out["ok"] is True and [(s["tool_from"], s["area_mm2"]) for s in out["set_ups"]["Part"]] == [
        ("+y", pytest.approx(6000 + 2 * (100 + 60) * 20 + 2 * (97 + 40) * 18, abs=1)), ("-y", pytest.approx(6000, abs=1))]
    # a T-slot along z: its ceilings are seen from the side, as it is open at both ends; closed at the ends they are not
    tee = lambda x, y, z: not (abs(z) < 25 and (abs(x) < 5 and y > 6 or abs(x) < 15 and 6 < y < 12))
    slot = Cells((-30, -15, -5, 5, 15, 30), (0, 6, 12, 20), (-30, -25, 25, 30), tee)
    out = check(slot, reach=True)
    # hidden are the ceilings; the floor and the ends below them, and the far walls, which look at each other
    assert out["ok"] is False and rows(out, "reach") == pytest.approx([2 * 10 * 6] * 2 + [6 * 50] * 2 + [2 * 10 * 50] * 2, abs=30) and out["advice"].keys() == {"reach"}
    ceiling = next(f for f in out["findings"] if f["at"].split(",")[1] == "12")
    assert ceiling["value"] == pytest.approx(1000) and ceiling["what"].startswith("100% of this face")
    open_ = Cells((-30, -15, -5, 5, 15, 30), (0, 6, 12, 20), (-25, 25), tee)
    assert check(open_, reach=True)["ok"] is True and slot.rays <= dfm._MOST_RAYS


def test_a_moulded_part_has_draft_and_even_walls(check):
    # a lid of 2 with a rim of 2 all round and a block of 12 x 12 x 10 in one corner of it
    lid = lambda x, y, z: y < 2 or max(abs(x), abs(z)) > 38 or x > 26 and z > 26
    body = Cells((-40, -38, 26, 38, 40), (0, 2, 12), (-40, -38, 26, 38, 40), lid)
    out = check(body, "moulded", pull="y")
    assert out["pull"] == [0, 1, 0] and out["ok"] is False and "undercut" not in {f["rule"] for f in out["findings"]}
    assert rows(out, "draft_deg") == [0] * 10 and out["walls_mm"]["usual"] == 2 and out["walls_mm"]["thinnest"] == 2
    (thick,) = [f for f in out["findings"] if f["rule"] == "wall_ratio"]
    assert thick["severity"] == "warn" and thick["value"] == pytest.approx(12 / 2) and "12 mm, where 2 mm is usual" in thick["what"]
    out = check(body, "moulded", pull="y", limits={"draft_deg": 0, "wall": 2.5, "wall_ratio": 10})
    assert {f["rule"] for f in out["findings"]} == {"wall"} and out["checked"]["draft_deg"]["limit"] == 0
    # sideways the rim is an undercut, and left alone the check takes the best direction
    assert "undercut" in {f["rule"] for f in check(body, "moulded", pull="x")["findings"]} and check(body, "moulded")["pull"] == [0, 1, 0]


def test_many_faces_share_the_rays():
    spots = [ts.Spot(i % 50, [0.0, 0.0, 0.0], [0.0, 0.0, 1.0], 1.0) for i in range(5000)]
    kept, dark = dfm._spread(spots, 1000)
    assert len(kept) <= 1000 and dark == 0 and sum(s.area for s in kept) == pytest.approx(5000) and {s.face for s in kept} == set(range(50))
    kept, dark = dfm._spread(spots, 20)
    assert len({s.face for s in kept}) == 20 and dark == 30


@pytest.mark.parametrize("args, says", [
    ({"process": "machined", "pull": "y"}, "pull is the direction"), ({"process": "printed", "reach": True}, "reach is for process='machined'"),
    ({"process": "moulded", "stock": [1, 2, 3]}, "stock is for"), ({"process": "moulded", "up": "+x"}, "up is the build direction"),
    ({"process": "moulded", "limits": {"draft_deg": 45}}, "below 45"), ({"process": "moulded", "limits": {"wall_ratio": 0}}, "positive number"),
    ({"process": "sheet_metal", "limits": {"wall": 1}}, "wall is not a limit for 'sheet_metal'"),
])
def test_dfm_arguments_that_do_not_go_together(args, says):
    with pytest.raises(SwError, match=says):
        dfm.dfm_check(**args)
