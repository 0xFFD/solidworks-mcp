"""Feature tools without SolidWorks: what is refused before it is asked, and the logic around its answers on small fakes."""

import math
from types import SimpleNamespace

import pytest

from solidworks_mcp import geometry
from solidworks_mcp import tools_features as tf
from solidworks_mcp.errors import SwError


class Constants:
    """Every constant is its own name, except those given."""

    def __init__(self, **values):
        self.__dict__.update(values)

    def __getattr__(self, name):
        return name


class FakeSW:
    """Objects are their own interfaces, and two are the same only when they are one."""

    def __init__(self, doc=None, **constants):
        self.doc, self.C, self.app = doc, Constants(**constants), SimpleNamespace(IsSame=lambda a, b: int(a is b))
        self.rebuilt = 0

    def active(self, kind=None):
        return self.doc

    def cast(self, obj, iface):
        return obj

    def cast_all(self, objs, iface):
        return list(objs or [])

    def rebuild(self, doc):
        self.rebuilt += 1


@pytest.fixture
def fake(monkeypatch):
    def install(doc=None, **constants):
        sw = FakeSW(doc, **constants)
        monkeypatch.setattr(tf, "SW", sw)
        monkeypatch.setattr(geometry, "SW", sw)
        return sw

    return install


class Tree:
    """A document that knows its features by position and deletes the selected one."""

    def __init__(self, *names, stuck=()):
        self.names, self.stuck, self.picked = list(names), stuck, None
        self.SketchManager = SimpleNamespace(ActiveSketch=None)
        self.Extension = SimpleNamespace(DeleteSelection2=self.delete)

    def FeatureByPositionReverse(self, i):
        if i >= len(self.names):
            return None
        name = self.names[-1 - i]
        kind = name.split("#")[1] if "#" in name else "Boss"
        return SimpleNamespace(Name=name, GetTypeName2=lambda: kind, Select2=lambda *a: setattr(self, "picked", name))

    def GetFeatureCount(self):
        return len(self.names)

    def ClearSelection2(self, all_):
        self.picked = None

    def delete(self, options):
        if self.picked not in self.stuck:
            self.names.remove(self.picked)


# ------------------------------------------------------------------------------------------ arguments refused up front


@pytest.mark.parametrize("args, says", [
    ({"end": "midplane", "depth2": 5}, "depth2 does not apply to end='midplane'"),
    ({"end": "through_all_both", "depth2": 5}, "depth2 does not apply to end='through_all_both'"),
    ({"end": "up_to"}, "needs up_to"),
    ({"end": "through_all", "up_to": "plane:Top"}, "up_to does not apply to end='through_all'"),
    ({"offset": 2}, "distance from the face or plane in up_to"),
    ({"bend_radius": 3}, "give thin as well"),
    ({"thin_side": "inside"}, "give their thickness"),
    ({"bodies": ["body:A"], "merge": False}, "does not go with merge=false"),
])
def test_extrude_refuses_what_it_would_ignore(args, says):
    with pytest.raises(SwError, match=says):
        tf.extrude(depth=10, **args)


def test_revolve_takes_a_side_only_with_a_wall():
    with pytest.raises(SwError, match="give their thickness"):
        tf.revolve(thin_side="outside")


@pytest.mark.parametrize("met, sign, way", [
    ([[20.0], [22.3]], 1, (1, 20.0)),  # a skin over the whole profile
    ([[-20.0], [-22.3]], 1, (-1, 20.0)),  # the same behind it: the extrusion turns round
    ([[30.0, -30.0], [28.0, -28.0]], -1, (-1, 28.0)),  # inside a tube the direction asked for counts
    ([[20.0], []], 1, None), ([[20.0], [-5.0]], 1, None),  # not covered, and a plane that crosses the profile
    ([[0.0], [7.0]], -1, (1, 0.0)),  # a slanting plane that meets the profile at its edge
])
def test_which_way_and_how_far_an_extrusion_meets_its_target(met, sign, way):
    assert tf._way_to(met, sign) == way


def test_the_free_ends_of_a_chain():
    a, b, c = [0.0, 0.0], [0.04, 0.0], [0.04, 0.03]
    assert tf._free_ends([b, a, c, b]) == [1, 2]  # two lines, each drawn its own way
    assert tf._free_ends([a, b, b, c, c, a]) == []


@pytest.mark.parametrize("skip, size, items", [
    ([3], (6, None), [2]), ([[2, 1], [3, 2]], (4, 3), [3, 7]), ([[4]], (4, None), [3]), ([[1, 3], [1, 3]], (4, 3), [2]), ([], (4, 3), []),
])
def test_skipped_instances_as_solidworks_numbers_them(skip, size, items):
    assert tf._skipped(skip, *size) == items


@pytest.mark.parametrize("skip, size, says", [
    ([1], (6, None), "seed itself"), ([[1, 1]], (4, 3), "seed itself"), ([7], (6, None), "no instance 7; the pattern has 6"),
    ([[2, 4]], (4, 3), "has 4 by 3"), ([2], (4, 3), "give \\[i, j\\]"), ([[2, 2]], (6, None), "no instance"), (["2"], (6, None), "whole numbers"),
])
def test_skip_refuses_instances_that_are_not_there(skip, size, says):
    with pytest.raises(SwError, match=says):
        tf._skipped(skip, *size)


def test_gaps_in_a_pattern_to_both_sides():
    assert tf._skipped_around([3, 2], 5, 3) == [1, 2] and tf._skipped_around([5], 5, None) == [4]
    with pytest.raises(SwError, match="on its own side only, here 2 to 3"):
        tf._skipped_around([4], 5, 3)
    with pytest.raises(SwError, match="symmetric needs an odd count"):
        tf.circular_pattern(features=["Cut1"], axis="axis:A", count=4, symmetric=True)
    with pytest.raises(SwError, match="meet itself"):
        tf.circular_pattern(features=["Cut1"], axis="axis:A", count=5, symmetric=True)


@pytest.mark.parametrize("args, says", [
    ({"mode": "three_points", "refs": ["vertex@0,0,0"]}, "needs three points, got 1"),
    ({"mode": "tangent", "refs": ["face@0,0,0"]}, "needs a cylindrical or conical face"),
    ({"mode": "midplane", "refs": ["plane:Top", "plane:Front"], "distance": 3}, "distance does not apply to mode='midplane'"),
    ({"mode": "normal_to_curve", "refs": ["edge@0,0,0"], "angle": 3}, "angle does not apply"),
    ({"mode": "normal_to_curve", "refs": ["edge@0,0,0"], "distance": -3}, "cannot be negative"),
    ({"mode": "normal_to_curve", "refs": ["edge@0,0,0", "vertex@0,0,0"], "distance": 3}, "not both"),
])
def test_ref_plane_refuses_what_does_not_fit_the_mode(fake, args, says):
    fake(SimpleNamespace(ClearSelection2=lambda all_: None))
    with pytest.raises(SwError, match=says):
        tf.ref_plane(**args)


@pytest.mark.parametrize("args, says", [
    ({"pitch": 2, "revolutions": 10, "height": 50}, "10 turns of 2 mm are 20 mm high, not 50"),
    ({"pitch": 2, "revolutions": 3, "height": 6, "spiral": True}, "no height"),
])
def test_helix_refuses_measures_that_disagree(args, says):
    with pytest.raises(SwError, match=says):
        tf.helix(**args)


PITCHED, TALL, SPACED, SPIRAL = 0, 1, 2, 3  # swHelixDefinedBy_e: pitch and turns, height and turns, height and pitch, flat


@pytest.mark.parametrize("kind, given, defined_by, now", [
    (PITCHED, {"pitch": 6}, PITCHED, (6, 4, 24)), (PITCHED, {"revolutions": 8}, PITCHED, (5, 8, 40)), (PITCHED, {"height": 30}, SPACED, (5, 6, 30)),
    (TALL, {"revolutions": 10}, TALL, (2, 10, 20)), (TALL, {"height": 40}, TALL, (10, 4, 40)), (TALL, {"pitch": 10}, PITCHED, (10, 4, 40)),
    (SPACED, {"pitch": 4}, SPACED, (4, 5, 20)), (SPACED, {"revolutions": 8}, PITCHED, (5, 8, 40)),
    (PITCHED, {"revolutions": 5, "height": 30}, TALL, (6, 5, 30)), (TALL, {"pitch": 2, "revolutions": 3, "height": 6}, PITCHED, (2, 3, 6)),
    (SPIRAL, {"pitch": 6}, SPIRAL, (6, 4, None)),
])
def test_a_helix_keeps_the_measure_it_was_made_with(kind, given, defined_by, now):
    got, m = tf._helix_measures(kind, {"pitch": 5.0, "revolutions": 4.0, "height": 20.0}, given)
    assert (got, m["pitch"], m["revolutions"], m["height"]) == (defined_by, *now)


@pytest.mark.parametrize("kind, given, says", [
    (SPIRAL, {"height": 6}, "A spiral is flat"), (PITCHED, {"pitch": 2, "revolutions": 3, "height": 7}, "3 turns of 2 mm are 6 mm high, not 7"),
])
def test_a_helix_edit_refuses_measures_that_disagree(kind, given, says):
    with pytest.raises(SwError, match=says):
        tf._helix_measures(kind, {"pitch": 5.0, "revolutions": 4.0, "height": 20.0}, given)


@pytest.mark.parametrize("args, says", [
    ({"faces": ["face:1"]}, "engrave needs depth"), ({"faces": ["face:1"], "kind": "scribe", "depth": 1}, "takes no depth"),
    ({"faces": ["face:1"], "kind": "scribe", "direction": "plane:Top"}, "scribe has none"), ({"faces": [], "depth": 1}, "Give the face"),
])
def test_wrap_refuses_what_it_would_ignore(args, says):
    with pytest.raises(SwError, match=says):
        tf.wrap(**args)


def test_linear_pattern_needs_a_second_direction_for_count2():
    with pytest.raises(SwError, match="give direction2"):
        tf.linear_pattern(features=["Cut1"], direction="edge@0,0,0", count=4, spacing=20, count2=3, spacing2=15)
    with pytest.raises(SwError, match="spacing2 above 0"):
        tf.linear_pattern(features=["Cut1"], direction="edge@0,0,0", count=4, spacing=20, direction2="edge@1,0,0", count2=3)


@pytest.mark.parametrize("args, says", [
    ({"end": "through_all", "depth": 5}, "depth does not apply to end='through_all'"),
    ({"end": "midplane", "depth": 5, "depth2": 5}, "depth2 does not apply to end='midplane'"),
    ({"distance": -20, "reverse": True}, "positive distance with reverse"),
    ({"radius": 0}, "radius must be above 0, got 0"), ({"radius": -3}, "radius must be above 0, got -3"), ({"thickness": 0}, "thickness must be above 0"),
])
def test_edit_feature_refuses_contradictions(args, says):
    with pytest.raises(SwError, match=says):
        tf.edit_feature(feature="Feature1", **args)


def test_move_faces_refuses_no_distance():
    with pytest.raises(SwError, match="0 changes nothing"):
        tf.move_faces(faces=["face@0,0,0"], distance=0)


@pytest.mark.parametrize("size, hole, diameter, ok", [
    (6.8, True, 8, True), (6.8, True, 6.647, False), (6.8, True, 6.8, False),
    (8, False, 6.647, True), (8, False, 8, False), (8, False, 10, False),
])
def test_thread_diameter_is_the_one_the_part_does_not_have(size, hole, diameter, ok):
    if ok:
        tf._check_thread(size, hole, diameter)
    else:
        with pytest.raises(SwError, match="major" if hole else "minor"):
            tf._check_thread(size, hole, diameter)


@pytest.mark.parametrize("size, want, spellings", [
    ("Ø4", 4.0, ["Ø4.0", "Ø4", "Ø4.00"]), ("⌀ 6.6", 6.6, ["Ø6.6", "Ø6.60"]), ("Ø10.0", 10.0, ["Ø10.0", "Ø10", "Ø10.00"]),
    ("M6", None, ["M6"]), ("1/4-20", None, ["1/4-20"]),
])
def test_drill_sizes_are_tried_in_the_spellings_of_the_tables(size, want, spellings):
    assert tf._drill_size(size) == (want, spellings)


def test_a_hole_is_measured_by_the_one_property_its_type_uses():
    class Tapped:
        HoleDiameter, TapDrillDiameter, ThruTapDrillDiameter = 0.0, 0.0, 0.005

        @property
        def ThruHoleDiameter(self):
            raise RuntimeError("not for this hole")

    assert tf._hole_measure(Tapped(), tf._HOLE_DIAMETER) == 5
    assert tf._is_size(Tapped(), 5.0) and tf._is_size(Tapped(), None) and not tf._is_size(Tapped(), 0.5)


@pytest.mark.parametrize("args, says", [
    ({"size": "M6", "thread_depth": 5}, "thread_depth is for tapped holes"),
    ({"size": "M6", "kind": "tapped", "depth": 10, "thread_depth": 12}, "deeper than the hole"),
    ({"size": "Ø6.6", "fit": "loose"}, "the drill table has one diameter"),
    ({"size": "M6", "kind": "tapped", "fit": "close"}, "the tapped table has one diameter"),
    ({"size": "Ø6.6", "kind": "counterbore"}, "a counterbore hole takes the size of its fastener"),
])
def test_hole_refuses_what_it_would_ignore(fake, args, says):
    fake()
    with pytest.raises(SwError, match=says):
        tf.hole(positions=[[0, 0, 0]], **args)


# ------------------------------------------------------------------------------------------ references


@pytest.mark.parametrize("given, ref", [
    ("Sketch2", "sketch:Sketch2"), ("Sketch1@Part1", "sketch:Sketch1@Part1"), ("sketch:Sketch2", "sketch:Sketch2"),
    ("edge:4", "edge:4"), ("edge@25,0,0", "edge@25,0,0"), ("Face@0,0,10", "Face@0,0,10"),
])
def test_curve_references(given, ref):
    assert tf._curve_ref(given) == ref


def test_index_references_become_points_before_the_model_rolls_back(fake, monkeypatch):
    fake()
    edge = SimpleNamespace(GetClosestPointOn=lambda *p: (*p, 0.0))
    far = SimpleNamespace(GetClosestPointOn=lambda *p: (p[0], p[1] + 0.0001, p[2], 0.0))  # 0.1 mm off: another edge
    now = {"edge:7": edge, "edge@1.5,2.0,0.0": edge}
    monkeypatch.setattr(geometry, "resolve", lambda doc, r: geometry.Ref(now[r], "edge", r))
    monkeypatch.setattr(geometry, "edge_info", lambda e, i: {"mid": [1.5, 2.0, 0.0]})
    given = ["edge:7", "edge@9,9,9"]  # a point may lie on an edge that only the rolled back model has
    points = tf._as_points(None, given)
    assert points == ["edge@1.5,2.0,0.0", "edge@9,9,9"]
    assert tf._there(None, "Fillet1", given, points) == points
    now["edge@1.5,2.0,0.0"] = far
    with pytest.raises(SwError, match="edge:7 is not there yet where Fillet1 stands"):
        tf._there(None, "Fillet1", given, points)


# ------------------------------------------------------------------------------------------ all or nothing


def test_last_feature_skips_every_flat_pattern(fake):
    fake()
    assert tf._last_feature(Tree("Base", "a#FlatPattern", "b#FlatPattern", "c#FlatPattern", "d#FlatPattern", "e#TemplateFlatPattern")).Name == "Base"


def test_a_failure_takes_what_was_made_with_it(fake):
    fake()
    doc = Tree("Origin", "Boss1")
    with pytest.raises(SwError, match="^no good$"):
        with tf._or_nothing(doc):
            doc.names += ["Sketch2", "Fillet1"]
            raise SwError("no good")
    assert doc.names == ["Origin", "Boss1"]
    with tf._or_nothing(doc):
        doc.names.append("Fillet1")
    assert doc.names == ["Origin", "Boss1", "Fillet1"]
    with pytest.raises(SwError, match="^no good$"):
        with tf._or_nothing(doc):  # the mark itself is gone: what was there before is not touched
            doc.names[-1:] = ["Fillet2"]
            raise SwError("no good")
    assert doc.names == ["Origin", "Boss1", "Fillet2"]


def test_a_failure_says_what_would_not_go(fake):
    fake()
    doc = Tree("Origin", stuck=("Fillet1",))
    with pytest.raises(SwError, match="no good Fillet1 .*could not be removed|no good .*Fillet1 is still in the tree"):
        with tf._or_nothing(doc):
            doc.names += ["Fillet1", "Fillet2"]
            raise SwError("no good")
    assert doc.names == ["Origin", "Fillet1"]


def test_a_refused_edit_gives_up_the_access_to_the_definition(fake):
    sw = fake()
    released = []
    data = SimpleNamespace(ReleaseSelectionAccess=lambda: released.append(1))
    tf._redefine(None, SimpleNamespace(ModifyDefinition=lambda *a: True), data, "refused")
    assert not released
    with pytest.raises(SwError, match="refused"):
        tf._redefine(None, SimpleNamespace(ModifyDefinition=lambda *a: False), data, "refused")
    assert released == [1] and sw.rebuilt == 1


def test_setback_corners_are_checked_against_the_edges(fake):
    fake()
    v = SimpleNamespace(GetPoint=lambda: (0.04, 0.01, -0.025))
    edge = SimpleNamespace(GetStartVertex=lambda: v, GetEndVertex=lambda: None)
    assert tf._setback_corners([edge], [{"vertex": [40, 10, -25], "distance": 6}]) == [(v, pytest.approx(0.006))]
    with pytest.raises(SwError, match="not a corner"):
        tf._setback_corners([edge], [{"vertex": [40, 10, -24], "distance": 6}])
    with pytest.raises(SwError, match="distance above 0"):
        tf._setback_corners([edge], [{"vertex": [40, 10, -25]}])


# ------------------------------------------------------------------------------------------ surfaces that meet


class Line:
    """An edge along x at height y, with one face on it (open) or two."""

    def __init__(self, x1, x2, y, faces=1):
        self.x1, self.x2, self.y, self.mid = x1, x2, y, [(x1 + x2) / 2, y, 0]
        self.faces = (object(), object() if faces == 2 else None)

    def GetTwoAdjacentFaces2(self):
        return self.faces

    def GetClosestPointOn(self, x, y, z):  # metres
        return min(max(x, self.x1 / 1000), self.x2 / 1000), self.y / 1000, 0.0, 0.5


def test_a_knit_takes_the_surfaces_that_meet_and_no_others(fake, monkeypatch):
    fake()
    skins = {
        "Patch": [Line(0, 20, 0)], "Skin": [Line(0, 40, 0), Line(0, 40, 30)], "Cap": [Line(0, 40, 30)],  # the cap meets the skin only
        "Next": [Line(40, 80, 0)], "Tool": [Line(0, 40, 0, faces=2), Line(0, 40, 99)],  # end to end, and crossing without a rim there
    }
    monkeypatch.setattr(geometry, "surface_bodies", lambda doc: [SimpleNamespace(Name=n, GetEdges=lambda e=e: e) for n, e in skins.items()])
    monkeypatch.setattr(geometry, "edge_info", lambda e, i: {"mid": e.mid})
    assert tf._bordering(None, ["Patch"]) == ["Patch", "Skin", "Cap"]


# ------------------------------------------------------------------------------------------ split cylinders


class Face:
    def __init__(self, point=(0, 0, 0), axis=(0, 0, 1), radius=0.005, hole=True, plane=False):
        self.cyl, self.hole, self.plane, self.edges = (*point, *axis, radius), hole, plane, []

    def GetSurface(self):
        return SimpleNamespace(IsCylinder=lambda: not self.plane, CylinderParams=self.cyl)

    def FaceInSurfaceSense(self):
        return self.hole

    def GetEdges(self):
        return self.edges


def _touch(*faces):
    e = SimpleNamespace(GetTwoAdjacentFaces2=lambda: faces)
    for f in faces:
        if f is not None:
            f.edges.append(e)


def test_split_halves_are_found_across_their_seams_only(fake):
    fake()
    one, two = Face(), Face(point=(0, 0, 0.01), axis=(0, 0, -1))
    other_lug, boss, top = Face(point=(0, 0, 0.05)), Face(hole=False), Face(plane=True)
    _touch(one, two)
    _touch(two, one)
    _touch(one, top)
    _touch(two, boss)
    _touch(other_lug, None)
    assert tf._with_split_halves([one]) == [one, two]  # not the coaxial bore of the other lug, nor the boss it touches
    assert tf._with_split_halves([top]) == [top]


@pytest.mark.parametrize("b, same", [
    (((0, 0, 0.3), (0, 0, -1), 0.005, True), True), (((0, 0.001, 0), (0, 0, 1), 0.005, True), False),
    (((0, 0, 0), (0, math.sin(0.1), math.cos(0.1)), 0.005, True), False), (((0, 0, 0), (0, 0, 1), 0.006, True), False),
    (((0, 0, 0), (0, 0, 1), 0.005, False), False),
])
def test_same_cylinder(b, same):
    assert tf._same_cylinder(((0, 0, 0), (0, 0, 1), 0.005, True), b) is same
