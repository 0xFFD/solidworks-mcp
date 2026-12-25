"""Direct editing without SolidWorks: what is refused before it is asked, and the reckoning by which results are checked."""

import contextlib
import itertools
import math
from types import SimpleNamespace

import pytest
import pywintypes
from test_features import FakeSW
from test_recognize import Block, polygon, rounded

from solidworks_mcp import geometry
from solidworks_mcp import tools_convert as tc
from solidworks_mcp import tools_dfm as dfm
from solidworks_mcp import tools_features as tf
from solidworks_mcp import tools_surface as ts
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


class Wall:
    """A flat end face at x = 60 that stands on the edge at its foot."""

    def __init__(self, tilt=0.0):
        self.tilt = tilt

    def GetSurface(self):
        return SimpleNamespace(IsPlane=lambda: True, PlaneParams=[0, 0, 0, 0.06, 0.0, 0.0])

    @property
    def Normal(self):
        return [math.cos(self.tilt), math.sin(self.tilt), 0.0]


@pytest.fixture
def plate(monkeypatch):
    """A part of one wall and a SolidWorks that turns it by `way(reverse, angle)`; what was made and undone is counted."""

    def install(way, bodies=(1, 1)):
        wall, log = Wall(), SimpleNamespace(made=[], undone=0)

        def insert(kind, reverse, angle, distance, translation, rotation, end, offset):
            log.made.append((kind, reverse, translation))
            wall.tilt = way(reverse, angle)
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
                    wall.tilt, log.undone = 0.0, log.undone + 1

        monkeypatch.setattr(tf, "_or_nothing", OrNothing)
        monkeypatch.setattr(tf, "_faces_from", lambda doc, refs: [wall])
        monkeypatch.setattr(tf, "_with_split_halves", lambda faces: faces)
        monkeypatch.setattr(tf, "_hole_cavity", lambda doc, faces: faces)
        monkeypatch.setattr(tf, "_volume", lambda doc: 100.0)
        monkeypatch.setattr(tf, "_axis_line", lambda doc, ref: (None, [0.06, 0.0, 0.0], [0.0, 0.0, 1.0]))
        monkeypatch.setattr(tf, "_doubles", list)
        monkeypatch.setattr(tf, "result", lambda doc, feat, what, hint="": {"ok": True, "feature": "Move Face1", "rebuild": "ok", "volume_mm3": 90.0})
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
])
def test_hole_refuses_sizes_that_do_not_go_together(monkeypatch, args, says):
    monkeypatch.setattr(tf, "SW", FakeSW())
    with pytest.raises(SwError, match=says):
        tf.hole(positions=[[0, 0, 0]], **args)


def test_a_hole_is_measured_by_its_walls(monkeypatch):
    monkeypatch.setattr(tf, "SW", FakeSW())
    kinds = lambda **k: SimpleNamespace(**{f"Is{n}": (lambda n=n: n in k) for n in ("Cylinder", "Cone")}, CylinderParams=[0.0] * 6 + [k.get("Cylinder", 0)], ConeParams=[0.0] * 7 + [k.get("Cone", 0)])
    rims = [SimpleNamespace(GetCurve=lambda r=r: SimpleNamespace(IsCircle=lambda: True, CircleParams=[0.0] * 6 + [r])) for r in (0.0035, 0.0065)]
    made = SimpleNamespace(GetFaces=lambda: [SimpleNamespace(GetSurface=lambda s=s: s, GetEdges=lambda: rims) for s in (kinds(Cylinder=0.0035), kinds(Cylinder=0.006), kinds(Cone=math.radians(50)))])
    assert tf._own_hole_sizes(made, False, 7.0, 12.0, None) is None and tf._own_hole_sizes(made, True, 7.0, 13.0, 100.0) is None
    assert tf._own_hole_sizes(made, False, 7.0, 11.0, None) == "walls of Ø7, Ø12 instead of Ø11"
    assert tf._own_hole_sizes(made, True, None, None, 90.0) == "cones of 100 degrees instead of 90"
    assert tf._own_hole_sizes(made, True, 7.0, 12.0, None) == "a head of Ø13 instead of Ø12"


# ------------------------------------------------------------------------------------------ convert_to_features


@pytest.fixture
def imported(monkeypatch):
    """A block whose faces belong to no feature, with a SolidWorks that writes down what it is told. `volumes` are those of the
    part after each feature that is made, 1000 when nothing is said; face i is found at face@i,0,0."""

    def install(b, volumes=(), native=()):
        log, left, undone = [], list(volumes), []
        for i, f in enumerate(b.faces):
            owner = SimpleNamespace(Name="Hole1", GetTypeName2=lambda: "HoleWzd") if i in native else None
            f.obj = SimpleNamespace(i=i, GetFeature=lambda owner=owner: owner)
        state = {"volume": 1000.0}

        def tool(name, **answer):
            def call(*args, **more):
                log.append((name, *args, more))
                if name in ("hole", "extrude", "fillet", "chamfer"):
                    state["volume"] = left.pop(0) if left else 1000.0
                return {"feature": f"{name.capitalize()}{len(log)}", **answer}
            return call

        @contextlib.contextmanager
        def or_nothing(doc):
            try:
                yield
            except SwError:
                undone.append(len(log))
                state["volume"] = 1000.0
                raise

        monkeypatch.setattr(tc, "SW", FakeSW(SimpleNamespace()))
        monkeypatch.setattr(tc.tr, "_read", lambda bodies, xf: (b.faces, b.edges))
        monkeypatch.setattr(tc.g, "bodies", lambda doc: [1])
        monkeypatch.setattr(tc.g, "face_info", lambda obj, i: {"point": [float(obj.i), 0.0, 0.0]})
        monkeypatch.setattr(tc.g, "resolve", lambda doc, ref: geometry.Ref(b.faces[int(ref[5:].split(",")[0])].obj, "face", ref) if ref.startswith("face@")
                            else geometry.Ref(SimpleNamespace(GetClosestPointOn=lambda *p: p), "edge", ref))
        monkeypatch.setattr(tc.g, "feature_by_name", lambda doc, name: name)
        monkeypatch.setattr(tc, "_dims_of", lambda f: [{"name": f"D1@{f}@Part1.Part", "value": 6.6}])
        monkeypatch.setattr(tc, "_volume", lambda doc: state["volume"])
        monkeypatch.setattr(tc, "_or_nothing", or_nothing)
        monkeypatch.setattr(tc, "_surface_of", lambda f: f.i)
        monkeypatch.setattr(tc, "_missing_after", lambda doc, wanted: 0)
        for name, answer in {"hole": {}, "extrude": {}, "fillet": {}, "chamfer": {}, "delete_faces": {"volume_change_mm3": 700.0}, "start_sketch": {}, "sketch": {},
                             "modify_sketch": {}, "finish_sketch": {"sketch": "Sketch9"}}.items():
            monkeypatch.setattr(tc, name, tool(name, **answer))
        return SimpleNamespace(log=log, undone=undone, calls=lambda *names: [c for c in log if c[0] in names])

    return install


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
    assert [c[-1] for c in sw.calls("extrude")] == [{"sketch": "Sketch9", "cut": True, **end} for end in ({"depth": 8}, {"end": "through_all"}, {"end": "up_to_next"})]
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
        self.faces = [self.face(k, s, at, tris) for (k, s, at), tris in sides.items()]

    @staticmethod
    def face(k, s, at, tris):
        points = [p for t in tris for p in t]
        normal = [(2 * s - 1.0) * (n == k) for n in range(3)]
        return SimpleNamespace(
            Normal=normal, GetArea=lambda: sum(ts._area(t) for t in tris), GetTessTriangles=lambda _: [c for p in points for c in p], FaceInSurfaceSense=lambda: False,
            GetBox=[f(p[n] for p in points) for f in (min, max) for n in range(3)],
            GetSurface=lambda: SimpleNamespace(IsPlane=lambda: True, IsCylinder=lambda: False, PlaneParams=[*normal, *(at * (n == k) for n in range(3))]))

    def GetFaces(self):  # noqa: N802
        return self.faces

    def GetType(self):  # noqa: N802
        return "swSolidBody"

    def RayIntersections(self, bodies, points, ways, *_):  # noqa: N802
        self.found = []
        inside = lambda p: all(v[0] < c < v[-1] for c, v in zip(p, self.grid)) and self.solid(*p)
        for n in range(len(points) // 3):
            p, d = [1000 * c for c in points[3 * n:3 * n + 3]], ways[3 * n:3 * n + 3]
            at = sorted({0.0, 1e4} | {t for c, w, v in zip(p, d, self.grid) if abs(w) > 1e-12 for x in v if (t := (x - c) / w) > 1e-9})
            full = [inside([c + w * (a + b) / 2 for c, w in zip(p, d)]) for a, b in itertools.pairwise(at)]
            for t, a, b in zip(at[1:], full, full[1:]):
                if a != b:
                    self.found += [0, n, 1, *((c + w * t) / 1000 for c, w in zip(p, d))]
            self.rays += 1

    def GetRayIntersectionsPoints(self):  # noqa: N802
        return self.found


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
        monkeypatch.setattr(dfm, "_read", lambda b: [])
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
