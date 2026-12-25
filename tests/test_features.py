"""Feature tools without SolidWorks: what is refused before it is asked, and the logic around its answers on small fakes."""

import math
import re
from pathlib import Path
from types import SimpleNamespace

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest
import pywintypes

from solidworks_mcp import geometry, tools_doc, tools_inspect, tools_weldment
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

    def session(self):
        return self.app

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
        return SimpleNamespace(Name=name, GetID=lambda: name, GetTypeName2=lambda: kind, Select2=lambda *a: setattr(self, "picked", name))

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


class Dying:
    """A face that is there until the model is built anew."""

    alive = True

    def Select4(self, append, data):
        if not self.alive:
            raise OSError("The object invoked has disconnected from its clients.")
        return True


@pytest.mark.parametrize("side, given, again", [("outside", "face@0,50,0", "face@0,50,0"), ("inside", "face:3", "face@0.0,50.0,0.0")])
def test_a_wall_built_again_on_its_other_side_ends_at_the_same_face(fake, monkeypatch, side, given, again):
    """The first wall comes out on the wrong side and is taken out, and the face it ended at is another object then."""
    doc, faces, built, asked = Tree("Box", "Sketch1#ProfileFeature"), [Dying()], [], []
    doc.SelectionManager = SimpleNamespace(CreateSelectData=lambda: SimpleNamespace(Mark=0))
    fake(doc)

    def discard(doc, feat):
        faces[0].alive = False
        faces[0] = Dying()

    def wall(*args):
        built.append(args[21])  # which side SolidWorks is asked for
        return SimpleNamespace(Name="Extrude-Thin1")

    def resolve(doc, r):
        asked.append(r)
        return geometry.Ref(faces[0], "face", r) if r.startswith("face") else geometry.Ref(SimpleNamespace(Select2=lambda *a: True), "feature", r)

    doc.FeatureManager = SimpleNamespace(FeatureExtrusionThin2=wall)
    monkeypatch.setattr(geometry, "resolve", resolve)
    monkeypatch.setattr(geometry, "face_info", lambda f, i: {"point": [0.0, 50.0, 0.0]})
    monkeypatch.setattr(geometry, "bodies", lambda *a, **k: [])
    for name, answer in (("_select_sketch", "Sketch1"), ("_sketch_of", None), ("SketchFrame", None), ("_aim", ("UpToSurface", False)), ("_outward", ([0, 0], [1, 0]))):
        monkeypatch.setattr(tf, name, lambda *a, answer=answer: answer)
    monkeypatch.setattr(tf, "_wall_is_outside", lambda *a: (len(built) == 2) == (side == "outside"))
    monkeypatch.setattr(tf, "_discard_keeping_sketch", discard)
    monkeypatch.setattr(tf, "result", lambda *a: {"feature": "Extrude-Thin1"})
    assert tf.extrude(thin=2, thin_side=side, up_to=given)["feature"] == "Extrude-Thin1"
    assert built == ([0, 1] if side == "outside" else [1, 0]) and [r for r in asked if r.startswith("face")][-1] == again


def test_the_axis_of_a_thin_revolve_is_read_before_the_wall_is_made(fake, monkeypatch):
    log = []
    doc = Tree("Box", "Sketch1#ProfileFeature")
    doc.FeatureManager = SimpleNamespace(FeatureRevolve2=lambda *a: log.append(f"side {a[14]}") or SimpleNamespace())
    fake(doc)
    monkeypatch.setattr(geometry, "select", lambda doc, r, **k: log.append(r))
    monkeypatch.setattr(geometry, "bodies", lambda *a, **k: [])
    for name, answer in (("_select_sketch", "Sketch1"), ("_sketch_of", None), ("SketchFrame", None), ("_outward", ([0, 0], [1, 0])), ("_wall_is_outside", False),
                         ("_discard_keeping_sketch", None), ("result", {}), ("_as_points", ["edge@0,5,0"])):
        monkeypatch.setattr(tf, name, lambda *a, answer=answer: answer)
    monkeypatch.setattr(tf, "_axis_in", lambda doc, sk, frame, axis: log.append(f"read {axis}"))
    tf.revolve(axis="edge:7", thin=2, thin_side="outside")
    assert log == ["read edge:7", "sketch:Sketch1", "edge@0,5,0", "side 0", "sketch:Sketch1", "edge@0,5,0", "side 1"]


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
    ({"mode": "normal_to_curve", "refs": ["edge@0,0,0"], "flip": True}, "flip does not apply"),
    ({"mode": "normal_to_curve", "refs": ["edge@0,0,0"], "distance": -3}, "cannot be negative"),
    ({"mode": "normal_to_curve", "refs": ["edge@0,0,0", "vertex@0,0,0"], "distance": 3}, "not both"),
])
def test_ref_plane_refuses_what_does_not_fit_the_mode(fake, args, says):
    fake(SimpleNamespace(ClearSelection2=lambda all_: None))
    with pytest.raises(SwError, match=says):
        tf.ref_plane(**args)


def test_a_plane_square_to_an_edge_is_compared_with_it_in_time(fake, monkeypatch):
    """SolidWorks lets go of the edge once the plane is made."""
    made = []

    def curve():
        assert not made
        return SimpleNamespace(GetClosestPointOn=lambda *p: [*p, 0.0], Evaluate2=lambda u, n: [0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0])

    edge, corner = SimpleNamespace(kind="IEdge", GetCurve=curve), SimpleNamespace(kind="IVertex", GetPoint=lambda: [0.0, 0.0, 0.0])
    fake(Tree("Box")).try_cast = lambda obj, iface: obj if obj.kind == iface else None
    monkeypatch.setattr(tf, "_curve_pieces", lambda doc, name: [(edge, [(corner, [0.0, 0.0, 0.0])])])
    monkeypatch.setattr(tf, "_pick", lambda *a: None)
    for normal in ([1.0, 0.0, 0.0], [1.0, 1.0, 0.0]):
        monkeypatch.setattr(tf, "_new_plane", lambda doc, constraints, normal=normal: made.append(1) or {"feature": "Plane1", "plane": {"normal": normal}})
        if normal[1]:
            with pytest.raises(SwError, match="45.0 degrees off square"):
                tf.ref_plane(mode="normal_to_curve", refs=["edge:1"])
        else:
            assert tf.ref_plane(mode="normal_to_curve", refs=["edge:1"])["feature"] == "Plane1"
        made.clear()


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


@pytest.mark.parametrize("args, says", [
    ({"count2": 3, "spacing2": 15}, "give direction2"), ({"direction2": "edge@1,0,0", "count2": 3}, "spacing2 above 0"),
    ({"direction2": "edge@1,0,0", "spacing2": 15}, "give count2"), ({"spacing2": 15}, "give count2"), ({"reverse2": True}, "give count2"),
])
def test_linear_pattern_needs_all_of_a_second_direction(args, says):
    with pytest.raises(SwError, match=says):
        tf.linear_pattern(features=["Cut1"], direction="edge@0,0,0", count=4, spacing=20, **args)


@pytest.mark.parametrize("call, says", [
    (lambda: tf.sweep(path="Sketch2", profile="Sketch1", circular_diameter=6), "two sections"),
    (lambda: tf.sweep(path="Sketch2", circular_diameter=6, guides=["Sketch3"]), "give it as profile"),
    (lambda: tf.mirror(plane="plane:Right", features=["Cut1"], bodies=True), "every solid body"),
    (lambda: tf.move_body(bodies=["body:A"], translate=[5, 0, 0], count=3), "give copy=true"),
    (lambda: tf.driven_pattern(features=["Cut1"], points=[[0, 0, 0]], spacing=5), "spacing does not apply to a pattern by points"),
    (lambda: tf.driven_pattern(features=["Cut1"], curve="edge@0,0,0", on="face@0,0,0"), "on does not apply to a pattern by curve"),
    (lambda: tf.helix(pitch=2, revolutions=3, spiral=True, taper_angle=5), "no taper"),
])
def test_tools_refuse_what_they_would_ignore(fake, call, says):
    fake()
    with pytest.raises(SwError, match=says):
        call()


@pytest.mark.parametrize("args, says", [
    ({"kind": "variable", "faces2": ["face:1"]}, "faces2 does not go with a variable fillet, only with kind='face'"),
    ({"kind": "face", "faces": ["face:0"], "edges": ["edge:1"]}, "edges does not go with a face fillet, only with kind='constant' or 'variable'"),
    ({"kind": "full_round", "distance2": 2}, "distance2 does not go with a full round fillet"),
    ({"faces2": ["face:1"], "conic_rho": 0.5}, "conic_rho does not go with a face fillet"),
    ({"vertex_radii": [{}], "setback": [{}]}, "setback does not go with a variable fillet"),
    ({"radii": [1, 2], "vertex_radii": [{}]}, "not both"),
    ({"radii": [1, 2], "edges": ["edge:1", "edge:2"]}, "needs one edge and radii"),  # they make it a variable one
    ({"faces2": ["face:1"], "radius": 3}, "needs faces .first set."),
])
def test_fillet_takes_only_what_its_kind_uses(fake, monkeypatch, args, says):
    fake(SimpleNamespace(ClearSelection2=lambda all_: None, FeatureManager=None))
    monkeypatch.setattr(tf, "_volume", lambda doc: 0.0)
    monkeypatch.setattr(geometry, "resolve", lambda doc, r: geometry.Ref(r, "face", r))
    with pytest.raises(SwError, match=says):
        tf.fillet(**args)


@pytest.mark.parametrize("args, says", [
    ({"end": "through_all", "depth": 5}, "depth does not apply to end='through_all'"),
    ({"end": "midplane", "depth": 5, "depth2": 5}, "depth2 does not apply to end='midplane'"),
    ({"end": "through_all", "offset": 3}, "offset is measured from the face or plane"), ({"end": "blind", "offset": 3}, "does not go with end='blind'"),
    ({"depth": 8, "standard": "ansi_inch", "fastener": "drill"}, "give size as well"),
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


# ------------------------------------------------------------------------------------------ edited definitions


class Definition(SimpleNamespace):
    """What a feature is defined by, opened and given back. A radius set in it is read as it was until then, as SolidWorks does it."""

    DefaultRadius = property(lambda self: vars(self)["DefaultRadius"], lambda self, r: None)

    def AccessSelections(self, doc, component):
        return True

    def ReleaseSelectionAccess(self):
        pass


@pytest.fixture
def edit_f1(fake, monkeypatch):
    """Edits a feature F1 with the given type, definition and number of faces."""
    def run(kind, data, faces=0, **args):
        fake(Tree("Box"))
        feat = SimpleNamespace(Name="F1", GetTypeName2=lambda: kind, GetDefinition=lambda: data, ModifyDefinition=lambda *a: True, GetFaceCount=lambda: faces,
                               GetFaces=lambda: [SimpleNamespace(GetSurface=lambda s=s: s) for s in getattr(data, "surfaces", list)()])
        seed = SimpleNamespace(GetFaceCount=lambda: 1)
        monkeypatch.setattr(geometry, "feature_by_name", lambda doc, name: feat if name == "F1" else seed)
        monkeypatch.setattr(tf, "result", lambda *a: {"feature": "F1"})
        monkeypatch.setattr(tf, "_errors_after", lambda *a: {})
        return tf.edit_feature(feature="F1", **args)

    return run


def _fan(each_side, step, **args):
    """A circular pattern to both sides of its seed, as circular_pattern makes it: so many on each side, the seed among them."""
    return Definition(**{**dict(TotalInstances=each_side, TotalInstances2=each_side, Spacing=math.radians(step), EqualSpacing=False, Direction2=True, Symmetric=True,
                                SkippedItemArray=None, BodyPattern=False, PatternFeatureArray=[SimpleNamespace(Name="Cut1")]), **args})


@pytest.mark.parametrize("args, count, step", [
    ({"angle": 80}, 5, 20), ({"count": 3, "angle": 30}, 3, 15), ({"count": 7}, 7, 20), ({"count": 5, "angle": 320}, 5, 80),
])
def test_the_angle_of_a_symmetric_pattern_is_that_of_all_of_it(edit_f1, args, count, step):
    data = _fan(3, 20)
    out = edit_f1("CirPattern", data, faces=count - 1, **args)
    assert math.degrees(data.Spacing) == pytest.approx(step) and "note" not in out
    assert (out["instances"], out["angle_between"], out["angle_total"]) == (count, pytest.approx(step), pytest.approx(step * (count - 1)))


@pytest.mark.parametrize("data, args, says", [
    (_fan(3, 80), {"count": 7}, "480 degrees"), (_fan(3, 20), {"angle": 360}, "meet itself"),
    (_fan(3, 20), {"count": 1, "angle": 30}, "3 or more, not 1"), (_fan(3, 20), {"count": 4}, "3 or more, not 4"),
])
def test_a_symmetric_pattern_does_not_meet_itself(edit_f1, data, args, says):
    with pytest.raises(SwError, match=says):
        edit_f1("CirPattern", data, **args)


def test_an_equally_spaced_pattern_to_both_sides_holds_the_angle_of_one(edit_f1):
    data = _fan(3, 40, EqualSpacing=True)
    out = edit_f1("CirPattern", data, faces=4, angle=60)
    assert math.degrees(data.Spacing) == pytest.approx(30) and (out["angle_between"], out["angle_total"]) == (15, 60)


def test_an_edited_pattern_tells_of_copies_off_the_part(edit_f1):
    row = lambda **a: Definition(**{**dict(D1TotalInstances=3, D1Spacing=0.02, SkippedItemArray=None, BodyPattern=False, PatternFeatureArray=[SimpleNamespace(Name="Cut1")],  # noqa: E731
                                           IsDirection2Specified=lambda: False), **a})
    assert "9 copies should have 9 faces and have 4" in edit_f1("LPattern", row(), faces=4, count=10)["note"]
    assert "note" not in edit_f1("LPattern", row(), faces=9, count=10)
    assert "note" not in edit_f1("LPattern", row(BodyPattern=True, PatternFeatureArray=None), faces=0, count=10)


@pytest.mark.parametrize("call, made, instances, note", [
    (lambda: tf.circular_pattern(features=["Cut1"], axis="axis:A", count=6), 5, 6, None),
    (lambda: tf.circular_pattern(features=["Cut1"], axis="axis:A", count=6), 1, 6, "5 copies should have 5 faces and have 1"),
    (lambda: tf.driven_pattern(features=["Cut1"], points=[[0, 5, 0], [70, 5, 0]]), 1, 3, "2 copies should have 2 faces and have 1: some may have missed the part or run into each other"),
    (lambda: tf.driven_pattern(features=["Cut1"], sketch="Sketch2"), 2, 3, None),
    (lambda: tf.driven_pattern(features=["Cut1"], curve="edge@0,5,30", count=4, spacing=12), 3, 4, None),
])
def test_patterns_count_the_seed_and_tell_of_copies_off_the_part(fake, monkeypatch, call, made, instances, note):
    doc, row = Tree("Box"), SimpleNamespace(Name="Pattern1", GetFaceCount=lambda: made)
    doc.FeatureManager = SimpleNamespace(FeatureCircularPattern5=lambda *a: row, FeatureSketchDrivenPattern=lambda *a: row)
    doc.FeatureCurvePattern = lambda *a: None
    fake(doc)
    points = [SimpleNamespace(Type=t) for t in ("swSketchPointType_User", "swSketchPointType_User", "swSketchPointType_Internal")]
    monkeypatch.setattr(geometry, "resolve", lambda doc, r: geometry.Ref(SimpleNamespace(GetFaceCount=lambda: 1), "feature", r))
    monkeypatch.setattr(geometry, "feature_by_name", lambda doc, name: row)
    monkeypatch.setattr(geometry, "select", lambda *a, **k: None)
    monkeypatch.setattr(geometry, "iter_features", lambda doc: [])
    monkeypatch.setattr(tf, "_point_sketch", lambda *a: "Sketch2")
    monkeypatch.setattr(tf, "_sketch_of", lambda *a: SimpleNamespace(GetSketchPoints2=lambda: points))
    for name in ("result", "created_since"):
        monkeypatch.setattr(tf, name, lambda *a: {"feature": "Pattern1"})
    out = call()
    assert out["instances"] == instances and ("note" in out) is (note is not None)
    if note:
        assert re.search(note, out["note"])


def _drawn(*lines, kind="swSketchLINE", construction=False):
    """Sketch lines (mm), from [x, y, z] to [x, y, z]; a closed curve has no ends, only a length."""
    at = lambda p: SimpleNamespace(X=p[0] / 1000, Y=p[1] / 1000, Z=p[2] / 1000)  # noqa: E731
    return [SimpleNamespace(GetType=lambda: kind, ConstructionGeometry=construction, GetLength=lambda x=x: x / 1000 if isinstance(x, (int, float)) else math.dist(*x) / 1000,
                            IsCircle=lambda x=x: isinstance(x, (int, float)), GetStartPoint2=lambda x=x: at(x[0]), GetEndPoint2=lambda x=x: at(x[1])) for x in lines]


Z, A, B, C = (0, 0, 0), (30, 0, 0), (30, 40, 0), (0, 40, 0)


@pytest.fixture
def along(fake, monkeypatch):
    """driven_pattern along a curve: an edge, or a sketch with the given segments. Returns the result and what SolidWorks was asked for."""
    def run(curve, others=(), **args):
        doc, asked = Tree("Box", "Cut1"), []
        doc.FeatureCurvePattern = lambda *a: asked.append(a) or doc.names.append("CrvPattern1")
        fake(doc)
        sketch = SimpleNamespace(Is3D=lambda: True, GetSketchSegments=lambda: curve)
        line = SimpleNamespace(GetTypeName2=lambda: "3DProfileFeature", GetSpecificFeature2=lambda: sketch)
        seed = SimpleNamespace(GetFaceCount=lambda: 1)
        found = {"feature:Cut1": geometry.Ref(seed, "feature", ""), "edge:1": geometry.Ref(curve, "edge", ""), "sketch:Line": geometry.Ref(line, "feature", "")}
        monkeypatch.setattr(geometry, "resolve", lambda doc, r: found[r])
        monkeypatch.setattr(geometry, "select", lambda *a, **k: None)
        monkeypatch.setattr(geometry, "iter_features", lambda doc: others)
        monkeypatch.setattr(geometry, "feature_by_name", lambda doc, n: SimpleNamespace(GetFaceCount=lambda: 9) if n == "CrvPattern1" else None)
        monkeypatch.setattr(tf, "created_since", lambda *a: {"feature": "CrvPattern1"})
        try:
            return tf.driven_pattern(features=["Cut1"], curve="Line" if isinstance(curve, list) else "edge:1", **args), asked
        finally:
            run.names = doc.names

    return run


def test_instances_are_spread_over_the_length_of_the_curve(along):
    """SolidWorks' own equal spacing hung it for good, so it is given the spacing and never that flag."""
    for curve, count, step in ((Edge(Z, (60, 0, 0)), 4, 20), (Edge((60, 0, 0), Z, against=True), 4, 20), (_drawn((Z, A), (B, A)), 6, 14), (_drawn(120, kind="swSketchARC"), 4, 30),
                               (_drawn((Z, A), (A, B), (B, C), (C, Z)), 4, 35), (_drawn((Z, A)) + _drawn((A, B), construction=True), 3, 15)):
        out, ((n, spacing, _, _, _, _, equal, equal2, *_),) = along(curve, count=count)
        assert (n, spacing, equal, equal2) == (count, pytest.approx(step / 1000), False, False)
        assert (out["instances"], out["spacing"]) == (count, pytest.approx(step))
    out, ((n, spacing, *_),) = along(_drawn((Z, A)), count=5, spacing=7)
    assert (n, spacing, out["spacing"]) == (5, 0.007, 7)


@pytest.mark.parametrize("curve, args, says", [
    (_drawn((Z, A), (B, C)), {}, "not one line from end to end.*give spacing"), (_drawn((Z, A), (A, B), (A, C)), {}, "give spacing"),
    (_drawn((Z, A), (A, B), (B, Z)) + _drawn(50, kind="swSketchARC"), {}, "give spacing"), (_drawn((Z, A), kind="swSketchELLIPSE"), {}, "other than lines, arcs and splines.*give spacing"),
    ([], {}, "give spacing"), (_drawn((Z, A)), {"spacing": 0}, "above 0, got 0"), (_drawn((Z, A)), {"spacing": -5}, "reverse goes the other way"),
    (_drawn((Z, A)), {"spacing": 5, "others": ["Cut0", "Cut1"]}, "Edge row copies Cut1 along a curve already.*points="),
])
def test_a_curve_pattern_is_refused_before_solidworks_is_asked(along, curve, args, says):
    rows = SimpleNamespace(PatternFeatureArray=[SimpleNamespace(Name=n) for n in args.pop("others", [])])
    row = SimpleNamespace(Name="Edge row", GetTypeName2=lambda: "CurvePattern", GetDefinition=lambda: rows)
    with pytest.raises(SwError, match=says):
        along(curve, others=[row], **args)
    assert along.names == ["Box", "Cut1"]


class Extrusion(Definition):
    """An extruded feature that ends some way, with the depth SolidWorks holds for it."""

    def __init__(self, end, depth=0.0, cut=False):
        super().__init__(end=end, depth=depth, cut=cut, BothDirections=False, ReverseDirection=False, FromType="swStartSketchPlane", Merge=True)

    def IsBossFeature(self):
        return not self.cut

    def IsBaseExtrude(self):
        return False

    def GetEndCondition(self, forward):
        return self.end if forward else "swEndCondBlind"

    def SetEndCondition(self, forward, end):
        self.end = end

    def GetDepth(self, forward):
        return self.depth

    def SetDepth(self, forward, depth):
        self.depth = depth

    def GetReverseOffset(self, forward):
        return False

    def SetReverseOffset(self, forward, past):
        pass

    def SetEndConditionReference(self, forward, obj):
        pass


@pytest.mark.parametrize("end", ["swEndCondThroughAll", "swEndCondOffsetFromSurface"])
def test_a_feature_without_a_depth_is_asked_for_one(edit_f1, end):
    for new in ("blind", "midplane"):
        data = Extrusion(end, 0.002)
        with pytest.raises(SwError, match=f"no depth of its own .*give depth with end='{new}'"):
            edit_f1("ICE", data, end=new)
        assert data.end == end
        edit_f1("ICE", data, end=new, depth=5)
        assert data.depth == 0.005
    data = Extrusion("swEndCondBlind", 0.004)
    assert edit_f1("ICE", data, end="midplane")["changed"] == ["end"] and data.depth == 0.004


def test_a_feature_that_ends_at_a_face_goes_towards_it(edit_f1, monkeypatch):
    monkeypatch.setattr(tf, "_end_ref", lambda *a: geometry.Ref(None, "face", "the face it ends at"))
    monkeypatch.setattr(tf, "_own_sketch", lambda feat: None)
    monkeypatch.setattr(tf, "_aim", lambda *a: ("swEndCondOffsetFromSurface", False))  # the face lies on the side that is not reversed
    for args in ({"reverse": True}, {"reverse": True, "offset": 3}, {"reverse": True, "start_offset": 1}):
        data = Extrusion("swEndCondOffsetFromSurface", 0.002)
        with pytest.raises(SwError, match="F1 cannot be turned round: the face it ends at lies on the side it goes to now"):
            edit_f1("Boss", data, **args)
        assert data.ReverseDirection is False
    data = Extrusion("swEndCondOffsetFromSurface", 0.002)
    assert edit_f1("Boss", data, reverse=False, offset=3)["changed"] == ["offset", "reverse"] and data.depth == 0.003
    edit_f1("Boss", data, reverse=True, depth=20)  # not to the face any more
    assert (data.end, data.depth, data.ReverseDirection) == ("swEndCondBlind", 0.02, True)


@pytest.mark.parametrize("kind", ["ICE", "SweepCut", "BlendCut"])
def test_a_cut_has_nothing_to_merge(edit_f1, kind):
    with pytest.raises(SwError, match="merge .it is a cut. does not apply"):
        edit_f1(kind, Extrusion("swEndCondBlind", 0.01, cut=True), merge=False)


def test_a_hole_is_asked_for_the_depth_it_never_had(edit_f1, monkeypatch):
    drilled = lambda end: Definition(EndCondition=end, ThreadEndCondition=-1, HoleDepth=0.006, HoleDiameter=0.0066, DrillAngle=2, HoleFit=1, ChangeStandard=lambda *a: True)  # noqa: E731
    monkeypatch.setattr(tf, "_used", lambda data, names: [n for n in names if n in ("HoleDepth", "HoleDiameter")])
    monkeypatch.setattr(tf, "_hole_table", lambda data, standard, fastener: (1, 2, standard, fastener))
    with pytest.raises(SwError, match="give depth with end='blind'"):
        edit_f1("HoleWzd", drilled("swEndCondThroughAll"), end="blind")
    assert edit_f1("HoleWzd", drilled("swEndCondThroughAll"), end="blind", depth=6)["changed"] == ["end", "depth"]
    assert edit_f1("HoleWzd", drilled("swEndCondBlind"), end="blind")["changed"] == ["end"]
    assert edit_f1("HoleWzd", drilled("swEndCondBlind"), size="1/4", standard="ansi_inch", fastener="clearance")["changed"] == ["size"]
    ends_at = ["inner face"]
    for end in ("swEndCondUpToSurface", "swEndCondUpToNext"):
        through_one = drilled(end)

        def change(standard, table, size, hole=through_one):
            ends_at.append(None)
            if hole.EndCondition == "swEndCondThroughAll":  # with another end SolidWorks says yes as well, and leaves the size
                hole.HoleDiameter = float(size[1:]) / 1000
            return True

        through_one.GetEndConditionReference = lambda: (ends_at[-1], 2)
        through_one.SetEndConditionReference = ends_at.append
        through_one.ChangeStandard = change
        assert edit_f1("HoleWzd", through_one, size="Ø8", standard="iso", fastener="drill")["changed"] == ["size"]
        assert (through_one.EndCondition, through_one.HoleDiameter) == (end, 0.008)
        assert ends_at.pop() == ("inner face" if end == "swEndCondUpToSurface" else None)
        ends_at.append("inner face")


@pytest.mark.parametrize("tip", [math.radians(118), 0.0])
def test_a_blind_hole_that_came_out_of_the_body_is_to_do_so_still(edit_f1, monkeypatch, tip):
    """A tapped M6 through the curved wall of a tube, 5.22 deep: a drill of 8.5 has to go 5.62 to come out all round."""
    monkeypatch.setattr(tf, "_used", lambda data, names: [n for n in names if n in ("HoleDepth", "HoleDiameter")])
    monkeypatch.setattr(tf, "_hole_table", lambda data, standard, fastener: (1, 2, "iso", "tapped"))
    kind = lambda name: SimpleNamespace(**{f"Is{k}": (lambda k=k: k == name) for k in ("Plane", "Cylinder", "Cone")}, ConeParams=[0.0] * 7 + [math.radians(59)])  # noqa: E731

    def drilled(needs=5.62, end="swEndCondBlind"):
        data = Definition(EndCondition=end, GetEndConditionReference=lambda: ("face", 2), SetEndConditionReference=lambda face: None, ThreadEndCondition=0, ThreadDepth=0.0052098, HoleDepth=0.00522, HoleDiameter=0.005, DrillAngle=tip, HoleFit=-1)
        data.ChangeStandard = lambda *a: vars(data).update(HoleDiameter=0.0085, HoleDepth=0.0275, ThreadDepth=0.02) or True  # a thread comes with depths of its own
        # SolidWorks shows the cone of the drill where some of it is left
        data.surfaces = lambda: [kind("Cylinder")] + [kind("Cone" if tip else "Plane")] * (2 * (1000 * (data.HoleDepth if end == "swEndCondBlind" else 0.00522) < (needs if data.HoleDiameter > 0.005 else needs - 0.4)))
        return data

    monkeypatch.setattr(Constants, "swEndThreadTypeBLIND", 0, raising=False)
    for end in ("swEndCondBlind", "swEndCondUpToSurface"):  # at a face it is an inside corner that the wider one meets
        data = drilled(end=end)
        assert "F1 came out of the body before and does not any more, or not all round" in edit_f1("HoleWzd", data, size="M10")["warning"]
        assert data.ThreadDepth == pytest.approx(0.0052098)
    out = edit_f1("HoleWzd", drilled(), size="M10", depth=5.7)
    assert "warning" not in out and out["note"] == "The thread stays 5.21 mm deep; thread_depth takes it further."
    out = edit_f1("HoleWzd", drilled(), size="M10", depth=5.7, thread_depth=5.7)
    assert "warning" not in out and "note" not in out
    assert "warning" not in edit_f1("HoleWzd", drilled(needs=9), size="M10")  # it never came out


@pytest.mark.parametrize("end, tip, before, after, args", [
    ("swEndCondBlind", 118, [("Cone", 0.022)], [("Cone", 0.0115)] * 2, {"depth": 18.5}),
    ("swEndCondThroughAll", 0, [], [("Plane", 0.0)], {"size": "M5"}),
])
def test_a_hole_with_more_faces_but_no_more_bottoms_is_not_warned_about(edit_f1, monkeypatch, end, tip, before, after, args):
    """Made deeper into a bore across, which cuts its cone in two; and a counterbore through all of a plate, thinner than its head was."""
    monkeypatch.setattr(tf, "_used", lambda data, names: [n for n in names if n in ("HoleDepth", "HoleDiameter")])
    monkeypatch.setattr(tf, "_hole_table", lambda data, standard, fastener: (1, 2, "iso", "socket_head"))
    data = Definition(EndCondition=end, ThreadEndCondition=-1, HoleDepth=0.008, HoleDiameter=0.0055, DrillAngle=math.radians(tip), HoleFit=-1, ChangeStandard=lambda *a: True)
    faces = iter([before, after])
    data.surfaces = lambda: [SimpleNamespace(IsPlane=lambda k=k: k == "Plane", IsCone=lambda k=k: k == "Cone", ConeParams=(0.0, y, *[0.0] * 5, math.radians(59))) for k, y in next(faces)]
    assert "warning" not in edit_f1("HoleWzd", data, **args)


def test_an_edited_fillet_warns_like_a_new_one(edit_f1, monkeypatch):
    """A block 80 x 50 x 10: the side face beside the top edge is 10 mm across."""
    def line(y):
        a, b = (SimpleNamespace(GetPoint=lambda z=z: [0.04, y, z]) for z in (-0.025, 0.025))
        return SimpleNamespace(GetStartVertex=lambda: a, GetEndVertex=lambda: b, GetCurve=lambda: SimpleNamespace(IsLine=lambda: True))

    top, low = line(0.01), line(0.0)
    side = SimpleNamespace(GetSurface=lambda: SimpleNamespace(IsPlane=lambda: True), GetEdges=lambda: [top, low])
    top.GetTwoAdjacentFaces2 = lambda: (side,)
    blend = lambda **a: Definition(**{**dict(Type="swConstRadiusFillet", DefaultRadius=0.002, DefaultDistance=0.0, AsymmetricFillet=False, Edges=[top]), **a})  # noqa: E731
    assert "10.00 mm across" in edit_f1("Fillet", blend(), radius=12)["warning"]
    assert "warning" not in edit_f1("Fillet", blend(), radius=9)
    assert "warning" in edit_f1("Fillet", blend(AsymmetricFillet=True, DefaultDistance=0.012), radius=3)
    monkeypatch.setattr(tf, "_edges_from", lambda *a: [top])
    monkeypatch.setattr(tf, "_dispatch_array", list)
    assert "warning" in edit_f1("Fillet", blend(Edges=[], DefaultRadius=0.011), edges=["edge@40,10,0"])


@pytest.mark.parametrize("kind, args, says", [
    ("swFullRoundFillet", {"radius": 3}, "radius .a full round"), ("swFullRoundFillet", {"edges": ["edge@40,10,0"]}, "edges .it goes between faces"),
    ("swFaceFillet", {"edges": ["edge@40,10,0"], "radius": 3}, "edges .it goes between faces"),
])
def test_fillets_between_faces_have_no_edges_to_change(edit_f1, kind, args, says):
    with pytest.raises(SwError, match=says):
        edit_f1("Fillet", Definition(Type=kind, DefaultRadius=0.002), **args)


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


def refuses(code):
    """What SolidWorks answers when it does not do what it is asked."""
    def call(*args):
        raise pywintypes.com_error(code, "refused", None, None)
    return call


def test_every_kind_of_failure_says_what_would_not_go(fake):
    fake()
    doc = Tree("Origin", stuck=("Fillet1",))
    with pytest.raises(tf.LeftBehind, match="0x80020009.*Fillet1 is still in the tree") as e:
        with tf._or_nothing(doc):
            doc.names += ["Fillet1", "Fillet2"]
            refuses(-2147352567)()
    assert e.value.left == "Fillet1" and isinstance(e.value.first, pywintypes.com_error)
    with pytest.raises(SwError, match="^no good$"):  # what a step inside leaves behind goes with the whole after all
        with tf._or_nothing(doc):
            doc.stuck = ("Fillet3",)
            try:
                with tf._or_nothing(doc):
                    doc.names.append("Fillet3")
                    raise SwError("no good")
            finally:
                doc.stuck = ()
    assert doc.names == ["Origin", "Fillet1"]
    with pytest.raises(tf.LeftBehind, match="no good .*part of it is still in the tree"):  # it does not even say what is there
        with tf._or_nothing(doc):
            doc.names.append("Fillet4")
            doc.GetFeatureCount = refuses(-2147417846)
            raise SwError("no good")


def test_sheet_metal_and_surfaces_say_what_would_not_go(fake, monkeypatch):
    from solidworks_mcp import tools_sheetmetal, tools_surface

    sw = fake()
    monkeypatch.setattr(tools_surface, "SW", sw)
    monkeypatch.setattr(tools_sheetmetal, "SW", sw)
    monkeypatch.setattr(geometry, "iter_features", lambda doc: [doc.FeatureByPositionReverse(i) for i in reversed(range(len(doc.names)))])
    monkeypatch.setattr(geometry, "feature_by_name", lambda doc, name: name if name in doc.names else None)
    for undoing in (tools_sheetmetal._all_or_nothing, tools_surface._one_feature):
        for stuck in ((), ("Made1",)):
            doc = Tree("Origin", "Sketch1", stuck=stuck)
            with pytest.raises(SwError, match="no good.*Made1 is still in the tree" if stuck else "^no good$") as e:
                with undoing(doc):
                    doc.names.append("Made1")
                    raise SwError("no good")
            assert isinstance(e.value, tf.LeftBehind) == bool(stuck) and doc.names == ["Origin", "Sketch1", *stuck]


def test_a_solidworks_that_is_gone_left_nothing_behind(fake):
    sw = fake()
    for first in (SwError("no good"), pywintypes.com_error(-2147023174, "gone", None, None)):
        doc = Tree("Origin")
        with pytest.raises(pywintypes.com_error) as e:  # by which the caller learns that it crashed
            with tf._or_nothing(doc):
                doc.names.append("Fillet1")
                doc.GetFeatureCount, sw.session = refuses(-2147023174), lambda: None
                raise first
        assert e.value.args[0] == -2147023174


def test_what_was_made_since_is_named_in_order(fake):
    fake()
    doc = Tree("Origin", "a#FlatPattern")
    mark = tf._tree_end(doc)
    assert tf._made_since(doc, mark) == []
    doc.names[1:1] = ["Boss1", "Hole1"]
    assert tf._made_since(doc, mark) == ["Boss1", "Hole1"]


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


# ------------------------------------------------------------------------------------------ fillets along edges


class Edge:
    """A straight edge from one point to another (mm), between two flat faces whose normals are given, 20 and 40 mm across. When
    its curve runs `against` it, SolidWorks' StartPoint is the end of the edge."""

    def __init__(self, a, b, normals=((0, 0, 1), (0, 1, 0)), against=False):
        self.ends, self.chain = [[c / 1000 for c in p] for p in (a, b)], []
        self.GetTangentEdges = lambda: [e for e in self.chain if e is not self]
        self.corners = [SimpleNamespace(GetPoint=lambda p=p: p) for p in self.ends]
        self.GetStartVertex, self.GetEndVertex = (lambda c=c: c for c in self.corners)
        self.Select4 = lambda *a: True
        self.GetCurve = lambda: SimpleNamespace(IsLine=lambda: True, GetLength3=lambda u, v: v - u)
        first, last = self.ends[::-1] if against else self.ends
        self.GetCurveParams3 = lambda: SimpleNamespace(StartPoint=first, EndPoint=last, UMinValue=0.0, UMaxValue=math.dist(*self.ends))
        # the first face lies against its surface, whose normal then points the other way
        far = [SimpleNamespace(GetPoint=lambda n=n, w=w: [p - w * c for p, c in zip(self.ends[0], n)]) for n, w in zip(normals[::-1], (0.02, 0.04))]
        self.GetTwoAdjacentFaces2 = lambda: [SimpleNamespace(FaceInSurfaceSense=lambda i=i: i == 0, GetSurface=lambda n=n, i=i: SimpleNamespace(
            IsPlane=lambda: True, EvaluateAtPoint=lambda *p: [(-c if i == 0 else c) for c in n] + [0.0] * 8),
            GetEdges=lambda i=i: [self, SimpleNamespace(GetStartVertex=lambda: far[i], GetEndVertex=lambda: None)]) for i, n in enumerate(normals)]

    def GetClosestPointOn(self, *p):
        a, b = self.ends
        d = [y - x for x, y in zip(a, b)]
        t = min(1.0, max(0.0, sum((q - x) * c for q, x, c in zip(p, a, d)) / sum(c * c for c in d)))
        return [x + c * t for x, c in zip(a, d)]


class Arc:
    """A quarter circle of 10 mm from (10, 0) to (0, 10), whose parameters mean the angle `at` gives from them."""

    def __init__(self, low, high, at, against=False):
        point = lambda deg: [0.01 * math.cos(math.radians(deg)), 0.01 * math.sin(math.radians(deg)), 0.0]  # noqa: E731
        ends = [point(0), point(90)]
        self.GetStartVertex, self.GetEndVertex = (lambda p=p: SimpleNamespace(GetPoint=lambda: p) for p in ends)
        self.GetCurve = lambda: SimpleNamespace(IsLine=lambda: False, Evaluate2=lambda u, n: [9.0, 9.0, 9.0, 0.0])
        self.Evaluate2 = lambda u, n: [*point(at(u)), 0.0]
        self.GetCurveParams3 = lambda: SimpleNamespace(StartPoint=ends[against], EndPoint=ends[not against], UMinValue=low, UMaxValue=high)
        self.GetClosestPointOn = lambda *p: [*p, 0.0]


def test_an_edge_is_measured_from_its_start_vertex(fake):
    """Whichever way its curve and the parameters run: list_edges, control points and radii all go by that end."""
    fake()
    for against in (False, True):
        edge = Edge((-30, 20, 0), (30, 20, 0), against=against)
        info = geometry.edge_info(edge, 0)
        assert (info["start"], info["end"], info["length"]) == ([-30, 20, 0], [30, 20, 0], 60)
        assert tf._along(edge, 25) == pytest.approx([-0.015, 0.02, 0])
    for arc in (Arc(0, 90, lambda u: u), Arc(-90, 0, lambda u: -u, against=True), Arc(-90, 0, lambda u: u + 90, against=True)):
        assert tf._along(arc, 25) == pytest.approx([0.01 * math.cos(math.pi / 8), 0.01 * math.sin(math.pi / 8), 0])
        curve = SimpleNamespace(Evaluate2=lambda u, n: [0.01, 0.0, 0.0, 0.0])  # it can answer with an end of the edge
        half = [0.01 * math.sqrt(0.5), 0.01 * math.sqrt(0.5), 0]
        assert geometry._edge_mid(arc, curve, *((p := arc.GetCurveParams3()).UMinValue, p.UMaxValue), p.StartPoint, p.EndPoint, False) == pytest.approx(half)
    ring = SimpleNamespace(GetStartVertex=lambda: None)
    assert geometry.edge_ends(ring, SimpleNamespace(StartPoint=(1, 2, 3), EndPoint=(1, 2, 3))) == ([1, 2, 3], [1, 2, 3])


class Blend(Definition):
    """A variable fillet on one edge. SolidWorks counts its control points from the edge's start vertex; the radii it is made
    with are for its vertices in the `order` given."""

    FilletEdgeCount = 1

    def __init__(self, edge, order=(0, 1)):
        super().__init__(edge=edge, order=order, picked=[], radii=[0.0, 0.0], control=[])

    def AccessSelections(self, doc, component):
        self.opened = list(self.radii), list(self.control)  # what it answers until it is given back
        return True

    def make(self, *args):
        self.radii, self.control = [args[7][i] for i in self.order], [[r, 100 * math.dist(p, self.edge.ends[0]) / math.dist(*self.edge.ends)] for p, r in zip(self.picked, args[11] or [])]
        return SimpleNamespace(Name="VarFillet1")

    def pick(self, name, kind, x, y, z, *rest):
        self.picked.append((x, y, z))
        return True

    def GetFilletEdgeAtIndex(self, i):
        return self.edge

    def GetRadius(self, v):
        return self.opened[0][self.edge.corners.index(v)]

    def SetRadius(self, v, r):
        self.radii[self.edge.corners.index(v)] = r

    def GetControlPointsCount(self):
        return len(self.control)

    def GetControlPointRadiusAtIndex(self, i):
        return (*self.opened[1][i], self.edge)

    def SetControlPointRadiusAtIndex(self, i, percent, r):
        self.control[i] = [r, percent]


@pytest.fixture
def blend(fake, monkeypatch):
    def run(against=False, order=(0, 1), stuck=False):
        edge = Edge((-30, 20, 20), (30, 20, 20), against=against)
        data, doc = Blend(edge, order), Tree("Box")
        if stuck:  # it takes no other radius for a vertex or a control point
            data.SetRadius = data.SetControlPointRadiusAtIndex = lambda *a: None
        feat = SimpleNamespace(Name="VarFillet1", GetTypeName2=lambda: "VarFillet", GetDefinition=lambda: data, ModifyDefinition=lambda *a: True)
        doc.Extension.SelectByID2, doc.FeatureManager = data.pick, SimpleNamespace(FeatureFillet3=data.make)
        fake(doc, swFeatureFilletPropagate=1, swFeatureFilletVarRadiusType=2)
        monkeypatch.setattr(tf, "_edges_from", lambda *a: [edge])
        monkeypatch.setattr(geometry, "feature_by_name", lambda doc, n: feat)
        monkeypatch.setattr(tf, "_doubles", list)
        monkeypatch.setattr(tf, "result", lambda *a: {"feature": "VarFillet1"})
        monkeypatch.setattr(tf, "_errors_after", lambda *a: {})
        return data

    return run


@pytest.mark.parametrize("against", [False, True])
@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_a_variable_fillet_has_its_radii_at_the_ends_they_are_given_for(blend, against, order):
    """Whichever way SolidWorks takes the edge; radii= says that the fillet is variable, also with control points."""
    data = blend(against, order)
    out = tf.fillet(edges=["edge:1"], radii=[2, 6], control_points=[{"position": 25, "radius": 8}], transition="straight")
    assert data.radii == pytest.approx([0.002, 0.006])
    assert out["vertex_radii"] == [{"vertex": [-30, 20, 20], "radius": 2}, {"vertex": [30, 20, 20], "radius": 6}]
    assert out["control_points"] == [{"index": 0, "at": [-15, 20, 20], "position": 25, "radius": 8}]
    assert "warning" not in out
    out = tf.edit_feature(feature="VarFillet1", control_points=[{"index": 0, "position": 80, "radius": 10}], vertex_radii=[{"vertex": [30, 20, 20], "radius": 7}])
    assert data.control == [[pytest.approx(0.01), 80]] and data.radii == pytest.approx([0.002, 0.007])
    assert out["control_points"] == [{"index": 0, "at": [18, 20, 20], "position": 80, "radius": 10}]


def test_a_variable_fillet_wider_than_its_faces_is_flagged(blend):
    """SolidWorks makes it, whatever radius it is; the edge's faces are 20 and 40 mm across."""
    blend()
    assert "warning" not in tf.fillet(edges=["edge:1"], radii=[3, 20])
    assert "(20.00 mm across)" in tf.fillet(edges=["edge:1"], radii=[3, 21])["warning"]
    assert "(20.00 mm across)" in tf.fillet(edges=["edge:1"], radii=[3, 3], control_points=[{"position": 50, "radius": 45}])["warning"]
    assert "warning" not in tf.edit_feature(feature="VarFillet1", control_points=[{"index": 0, "radius": 9}])
    assert "(20.00 mm across)" in tf.edit_feature(feature="VarFillet1", vertex_radii=[{"vertex": [30, 20, 20], "radius": 21}])["warning"]
    assert "(20.00 mm across)" in tf.edit_feature(feature="VarFillet1", control_points=[{"index": 0, "position": 40}])["warning"]  # still as wide
    assert "warning" not in tf.edit_feature(feature="VarFillet1", vertex_radii=[{"vertex": [30, 20, 20], "radius": 4}])
    assert "(20.00 mm across)" in tf.edit_feature(feature="VarFillet1", control_points=[{"index": 0, "radius": 25}])["warning"]


def test_a_variable_fillet_that_solidworks_makes_otherwise_is_refused(blend):
    blend(order=(1, 0), stuck=True)
    with pytest.raises(SwError, match="vertex radii came out as"):
        tf.fillet(edges=["edge:1"], radii=[2, 6])
    blend(stuck=True)
    tf.fillet(edges=["edge:1"], radii=[2, 6], control_points=[{"position": 25, "radius": 8}])
    with pytest.raises(SwError, match="its control points are now .*'position': 25"):
        tf.edit_feature(feature="VarFillet1", control_points=[{"index": 0, "position": 80}])


def test_setback_edges_run_on_tangentially(fake):
    fake()
    one, two, other, corner = Edge((0, 0, 0), (20, 0, 0)), Edge((20, 0, 0), (50, 0, 0)), Edge((50, 0, 0), (60, 0, 0)), Edge((0, 0, 0), (0, 0, 9))
    seam = Edge((60, 0, 0), (70, 0, 0), normals=((0, 0, 1), (0, 0, 1)))  # nothing to round there
    for e in (one, two, other, seam):
        e.chain = [one, two, other, seam]
    assert tf._with_tangent_edges([one, corner]) == [one, corner, two, other]
    assert tf._with_tangent_edges([two, one]) == [two, one, other] and tf._with_tangent_edges([corner]) == [corner]


def test_control_points_go_edge_by_edge(fake, monkeypatch):
    fake()
    a, b = Edge((0, 0, 0), (40, 0, 0)), Edge((40, 0, 0), (40, 0, 20))
    monkeypatch.setattr(tf, "_edges_from", lambda doc, edges, faces: [{"edge:1": a, "edge:2": b, "edge:3": Edge((0, 0, 0), (0, 9, 0))}[e] for e in edges])
    got = tf._control_points(None, [a, b], [{"at": [40, 0, 5], "radius": 2}, {"edge": "edge:1", "position": 25, "radius": 3}, {"edge": "edge:2", "position": 50, "radius": 4}])
    assert [(n, r) for n, _, r in got] == [(0, 3), (1, 2), (1, 4)]
    assert [p for _, p, _ in got] == [pytest.approx([0.01, 0, 0]), pytest.approx([0.04, 0, 0.005]), pytest.approx([0.04, 0, 0.01])]
    assert tf._control_points(None, [a], [{"position": 75, "radius": 3}])[0][1] == pytest.approx([0.03, 0, 0])
    for cp, says in (({"at": [10, 0, 0]}, "radius above 0"), ({"radius": 3}, "where it is"), ({"at": [10, 0, 0], "position": 3, "radius": 3}, "where it is"),
                     ({"at": [10, 1, 0], "radius": 3}, "not on the filleted edges"), ({"edge": "edge:1", "position": 100, "radius": 3}, "between 0 and 100"),
                     ({"position": 50, "radius": 3}, "which of the edges|on which"), ({"edge": "edge:3", "position": 50, "radius": 3}, "not one of the filleted"),
                     ({"vertex": [0, 0, 0], "radius": 3}, "has no vertex")):
        with pytest.raises(SwError, match=says):
            tf._control_points(None, [a, b], [cp])
    with pytest.raises(SwError, match="goes with kind='variable'"):
        tf.fillet(radius=3, edges=["edge:1"], control_points=[{"position": 50, "radius": 3}])


# ------------------------------------------------------------------------------------------ edits checked by the shape of the part


class Copy(SimpleNamespace):
    """A definition as SolidWorks hands it out: one of its own every time, and what is set in it counts once it is given back."""

    def GetDepth(self, forward):
        return self.depth

    def SetDepth(self, forward, depth):
        self.depth = depth

    def IsDirection2Specified(self):
        return "D2TotalInstances" in vars(self)


@pytest.fixture
def edit(fake, monkeypatch):
    """edit_feature on a part with one feature of the given type, whose definition is `now`; `moves` says whether the part
    changes with it, and `keeps` names what SolidWorks leaves as it was. `edit.open` tells whether a definition was left open."""

    def run(kind, moves=True, now=None, faces=9, keeps=(), dots=0, **args):
        run.open, kept = False, dict(now or {})
        dims = {"D1@It": "D1", "D3@It": "D1Spacing", "D4@It": "D2Spacing"}

        def opened(is_open):
            run.open = is_open
            return True

        def take(data, *rest):
            kept.update({k: v for k, v in vars(data).items() if k in kept and k not in keeps})
            return opened(True)

        def parameter(name):
            key = dims.get(name if "@" in name else f"{name}@It")
            return SimpleNamespace(SystemValue=kept[key], SetSystemValue3=lambda v, *a: None if key in keeps else kept.update({key: v})) if key in kept else None

        doc = SimpleNamespace(Parameter=parameter)
        sw = fake(doc)
        sw.rebuild = lambda doc: opened(False)
        names = ["Seed1", "Seed2", "PtsA", "PtsB", "Late1"]
        copy = lambda: Copy(**kept, AccessSelections=lambda *a: opened(True), ReleaseSelectionAccess=lambda: opened(False))  # noqa: E731
        feat = SimpleNamespace(Name="It", GetTypeName2=lambda: kind, GetDefinition=copy, ModifyDefinition=take, GetFaceCount=lambda: faces, Parameter=parameter)
        sketch = lambda n: SimpleNamespace(Name=n, GetTypeName2=lambda: "ProfileFeature", GetSpecificFeature2=lambda: SimpleNamespace(Name=n))  # noqa: E731
        shapes = iter([[1], [2 if moves else 1]])
        monkeypatch.setattr(geometry, "iter_features", lambda doc: [SimpleNamespace(Name=n, GetTypeName2=lambda: "ICE") for n in (*names[:4], "It", names[4])])
        monkeypatch.setattr(geometry, "feature_by_name", lambda doc, n: feat if n == "It" else sketch(n) if n.startswith("Pts") else None)
        monkeypatch.setattr(geometry, "resolve", lambda doc, r: SimpleNamespace(obj=SimpleNamespace(Name=r.partition(":")[2], GetFaceCount=lambda: 1)))
        monkeypatch.setattr(tf, "_sketch_of", lambda doc, n: SimpleNamespace(GetSketchPoints2=lambda: [SimpleNamespace(Type="swSketchPointType_User")] * dots))
        monkeypatch.setattr(tf, "_errors_after", lambda doc, name: {})
        monkeypatch.setattr(tf, "_shape", lambda doc: next(shapes))
        monkeypatch.setattr(tf, "_dispatch_array", list)
        monkeypatch.setattr(tf, "_doubles", list)
        monkeypatch.setattr(tf, "_skip_array", list)
        monkeypatch.setattr(tf, "result", lambda doc, f, what: {"feature": f.Name})
        return tf.edit_feature(feature="It", **args), Copy(**kept)

    return run


BEND = {"BendAngle": 1.5, "BendRadius": 0.001, "UseDefaultBendRadius": True}


@pytest.mark.parametrize("kind, now, args, then", [
    ("Rib", {"Thickness": 0.003}, {"thickness": 4}, {"Thickness": 0.004}),
    ("Dome", {"Height": 0.003}, {"height": 4}, {"Height": 0.004}),
    ("Hem", {"Length": 0.006}, {"length": 9}, {"Length": 0.009}),
    ("EdgeFlange", {"OffsetDistance": 0.015, **BEND}, {"length": 25, "angle": 60, "radius": 4},
     {"OffsetDistance": 0.025, "BendAngle": math.pi / 3, "BendRadius": 0.004, "UseDefaultBendRadius": False}),
    ("EdgeFlange", {"OffsetDistance": 0.015, **BEND}, {"length": 25}, {"OffsetDistance": 0.025, **BEND}),
    ("SM3dBend", {"ReverseDirection": False, **BEND}, {"angle": 45, "reverse": True}, {"BendAngle": math.pi / 4, "ReverseDirection": True, "UseDefaultBendRadius": True}),
    ("SMBaseFlange", {"Thickness": 0.001, "BendRadius": 0.001, "D1OffsetDistance": 0.04, "D2OffsetDistance": 0.001, "OffsetDirections": 1}, {"thickness": 2, "radius": 3, "depth": 60}, {"Thickness": 0.002, "BendRadius": 0.003, "D1OffsetDistance": 0.06, "D2OffsetDistance": 0.001}),
    ("SMBaseFlange", {"Thickness": 0.001, "BendRadius": 0.001, "D1OffsetDistance": 0.02, "D2OffsetDistance": 0.02, "OffsetDirections": 2}, {"depth": 60}, {"D1OffsetDistance": 0.03, "D2OffsetDistance": 0.03}),
    ("CurvePattern", {"D1Spacing": 0.01, "D1InstanceCount": 3, "D1ReverseDirection": False, "D1IsEqualSpaced": False, "PatternFeatureArray": None},
     {"count": 4, "spacing": 12, "reverse": True}, {"D1Spacing": 0.012, "D1InstanceCount": 4, "D1ReverseDirection": True}),
    ("OffsetRefSurface", {"Distance": 0.005, "Flip": False}, {"distance": 8}, {"Distance": 0.008, "Flip": False}),
    ("CombineBodies", {"OperationType": 1, "MainBody": "A", "BodiesToCombine": ["B"]}, {"operation": "common"}, {"OperationType": 2, "MainBody": "A"}),
    ("ExtruRefSurface", {"depth": 0.01, "ReverseDirection": False}, {"depth": 20, "reverse": True}, {"depth": 0.02, "ReverseDirection": True}),
    ("MoveFace", {"D1": 0.005, "MoveType": "swMoveFaceTypeOffset", "ReverseDirection": False}, {"distance": 8}, {"D1": 0.008, "ReverseDirection": False}),
])
def test_measures_go_to_the_definition(edit, kind, now, args, then):
    out, data = edit(kind, now=now, **args)
    assert {k: getattr(data, k) for k in then} == pytest.approx(then)
    assert set(out["changed"]) == set(args) and {k: out["now"][k] for k in args} == pytest.approx(args)


@pytest.mark.parametrize("kind, now, args, says", [
    ("Rib", {"Thickness": 0.003}, {"length": 9}, "length does not apply to a Rib feature"),
    ("Hem", {"Length": 0.006}, {"length": 9, "angle": 30}, "angle does not apply"),
    ("EdgeFlange", {"OffsetDistance": 0.015, **BEND}, {"angle": 180}, "below 180 degrees"),
    ("OffsetRefSurface", {"Distance": 0.005, "Flip": False}, {"distance": -8}, "reverse goes the other way"),
    ("CurvePattern", {"D1Spacing": 0.01, "D1InstanceCount": 3, "D1ReverseDirection": False, "D1IsEqualSpaced": True, "PatternFeatureArray": None}, {"spacing": 9}, "spreads its copies evenly"),
    ("CurvePattern", {"D1Spacing": 0.01, "D1InstanceCount": 3, "D1ReverseDirection": False, "D1IsEqualSpaced": True, "PatternFeatureArray": None}, {"reverse": True}, "can hang SolidWorks"),
    ("MirrorPattern", {"PatternFeatureArray": None}, {"count": 3}, "count does not apply to a MirrorPattern"),
    ("MirrorPattern", {"PatternFeatureArray": None}, {"features": ["Seed1", "Late1"]}, "Late1 comes after It in the tree"),
    ("MirrorPattern", {"PatternFeatureArray": None}, {"features": ["body:Seed1"]}, "copies features"),
    ("MirrorSolid", {}, {"features": ["Seed1"]}, "copies bodies"),
    ("Rib", {"Thickness": 0.003}, {"features": ["Seed1"]}, "features does not apply"),
    ("CurveInFile", {}, {"points": [[0, 0, 0]]}, "two or more"),
    ("CurveInFile", {}, {"points": [[0, 0, 0], [0, 0, 1], [0, 0, 1]]}, "twice in a row"),
])
def test_edits_refuse_what_does_not_fit_the_kind(edit, kind, now, args, says):
    with pytest.raises(SwError, match=says):
        edit(kind, now=now, **args)
    assert not edit.open  # the model would stay rolled back to before the feature


def test_a_subtraction_gets_a_main_body(edit):
    bodies = [SimpleNamespace(Name="Plate"), SimpleNamespace(Name="Pin")]
    out, data = edit("CombineBodies", now={"OperationType": 0, "MainBody": None, "BodiesToCombine": bodies}, operation="subtract")
    assert data.MainBody is bodies[0] and data.BodiesToCombine == bodies[1:] and data.OperationType == 1
    assert out["note"].startswith("Pin is cut out of Plate") and out["now"] == {"operation": "subtract"}


def test_an_edit_without_effect_is_no_success(edit):
    with pytest.raises(SwError, match="same volume and size"):
        edit("Rib", moves=False, now={"Thickness": 0.003}, thickness=4)
    with pytest.raises(SwError, match=r"left thickness at 3\.0\. Take it back"):
        edit("Rib", now={"Thickness": 0.003}, keeps=["Thickness"], thickness=4)
    with pytest.raises(SwError, match=r"left angle at 90\.0"):
        edit("SM3dBend", now={"ReverseDirection": False, **BEND, "BendAngle": math.pi / 2}, keeps=["BendAngle"], angle=45, radius=3)
    with pytest.raises(SwError, match=r"left distance at 5\.0"):
        edit("MoveFace", now={"D1": 0.005, "MoveType": "swMoveFaceTypeOffset", "ReverseDirection": False}, keeps=["D1"], distance=8)
    out, _ = edit("Rib", moves=False, now={"Thickness": 0.004}, thickness=4)
    assert "like that before" in out["note"]
    pair = [SimpleNamespace(Name="Seed1"), SimpleNamespace(Name="Seed2")]
    out, _ = edit("LPattern", moves=False, now={**ROW, "PatternFeatureArray": pair}, features=["Seed2", "Seed1"], count=3)
    assert "like that before" in out["note"]  # the same seeds in another order
    out, _ = edit("SMBaseFlange", moves=False, now={"Thickness": 0.001, "BendRadius": 0.001, "D1OffsetDistance": 0.0, "OffsetDirections": 1}, radius=2)
    assert "No bend has changed" in out["note"]
    out, data = edit("MirrorPattern", now={"PatternFeatureArray": [SimpleNamespace(Name="Seed1")]}, features=["Seed1", "Seed2"])
    assert out["now"] == {"features": ["Seed1", "Seed2"]} and len(data.PatternFeatureArray) == 2 and "note" not in out
    out, _ = edit("MirrorPattern", faces=1, now={"PatternFeatureArray": [SimpleNamespace(Name="Seed1")]}, features=["Seed1", "Seed2"])
    assert "should have 2 faces and have 1" in out["note"]


ROW = {"PatternFeatureArray": [SimpleNamespace(Name="Seed1")], "BodyPattern": False, "D1TotalInstances": 3, "D1Spacing": 0.01, "D1ReverseDirection": False, "SkippedItemArray": None}
GRID = {**ROW, "D2TotalInstances": 2, "D2Spacing": 0.02}
RING = {"PatternFeatureArray": [SimpleNamespace(Name="Seed1")], "BodyPattern": False, "TotalInstances": 4, "TotalInstances2": 1, "Spacing": 2 * math.pi, "EqualSpacing": True,
        "Direction2": False, "Symmetric": False, "ReverseDirection": False, "SkippedItemArray": None}


@pytest.mark.parametrize("kind, now, args, faces, instances", [
    ("LPattern", GRID, {"count2": 4}, 11, 12), ("LPattern", GRID, {"skip": [[2, 1]]}, 4, 5), ("LPattern", GRID, {"spacing2": 5}, 5, 6), ("LPattern", ROW, {"count": 5, "spacing": 7}, 4, 5),
    ("LPattern", {**ROW, "SkippedItemArray": [1]}, {"skip": []}, 2, 3), ("CirPattern", RING, {"skip": [3.0]}, 2, 3), ("CirPattern", RING, {"count": 6, "angle": 180}, 5, 6),
])
def test_a_pattern_that_copies_the_same_can_still_change(edit, kind, now, args, faces, instances):
    out, _ = edit(kind, now=now, faces=faces, features=["Seed1"], **args)
    assert "note" not in out and out["instances"] == instances and set(out["changed"]) == {"features", *args}
    assert {k: out["now"][k] for k in args} == args


@pytest.mark.parametrize("kind, now, args", [
    ("LPattern", ROW, {"count": 3}), ("LPattern", GRID, {"count2": 2, "spacing2": 20}), ("LPattern", {**GRID, "SkippedItemArray": [2]}, {"skip": [[2, 1]]}),
    ("CirPattern", RING, {"count": 4, "angle": 360}), ("CirPattern", {**RING, "SkippedItemArray": [2, 7]}, {"skip": [3], "reverse": False}),
])
def test_a_pattern_edit_can_be_repeated(edit, kind, now, args):
    out, _ = edit(kind, now=now, moves=False, features=["Seed1"], **args)
    assert out["note"] == "It was like that before: nothing has changed."


def test_an_edit_of_a_pattern_at_points_counts_them(edit):
    points = {"PatternFeatureArray": [SimpleNamespace(Name="Seed1")], "BodyPattern": False, "Sketch": SimpleNamespace(Name="PtsA")}
    out, data = edit("SketchPattern", now=points, faces=5, dots=8, path="sketch:PtsB")
    assert data.Sketch.Name == out["now"]["path"] == "PtsB" and out["instances"] == 9
    assert "8 copies should have 8 faces and have 5" in out["note"]
    out, _ = edit("SketchPattern", now=points, faces=5, dots=4, features=["Seed1", "Seed2"])
    assert out["instances"] == 5 and "4 copies should have 8 faces and have 5" in out["note"]
    out, _ = edit("SketchPattern", now=points, faces=8, dots=8, path="PtsB")
    assert out["instances"] == 9 and "note" not in out
    unnamed = {**points, "Sketch": None}  # SolidWorks does not always name it
    out, _ = edit("SketchPattern", now=unnamed, faces=1, features=["Seed1", "Seed2"])
    assert not {"instances", "note"} & set(out)


def test_the_points_of_a_curve_are_read_back(edit):
    line, now = [[0, 0, 0], [0, 10, 0], [5, 20, 0]], {"PointArray": [0, 0, 0, 0, 0, 0.01]}
    out, data = edit("CurveInFile", now=now, points=line)
    assert data.PointArray == pytest.approx([0, 0, 0, 0, 0.01, 0, 0.005, 0.02, 0]) and out["points"] == 3
    with pytest.raises(SwError, match=r"its points are now \[\[0.0, 0.0, 0.0\], \[0.0, 0.0, 10.0\]\]"):
        edit("CurveInFile", now=now, keeps=["PointArray"], points=line)


# ------------------------------------------------------------------------------------------ coordinate systems


@pytest.fixture
def making(fake, monkeypatch):
    """A block of 1000 mm3 on which each new feature leaves the volume that `volumes` gives next."""

    def install(*volumes):
        tree, left = Tree("Block"), list(volumes)
        make = lambda *a: tree.names.append(f"New{len(volumes) - len(left) + 1}") or left.pop(0)  # noqa: E731
        tree.InsertDome, tree.FeatureManager = make, SimpleNamespace(InsertRib=make, CreateCoordinateSystemUsingNumericalValues=lambda *a: make() and tree.FeatureByPositionReverse(0))
        now = lambda doc: 1000.0 if len(tree.names) == 1 else volumes[int(tree.names[-1].removeprefix("New")) - 1]  # noqa: E731
        fake(tree)
        monkeypatch.setattr(tf, "doc_kind", lambda doc: "part")
        monkeypatch.setattr(tf, "_volume", now)
        monkeypatch.setattr(tf, "_select_sketch", lambda doc, name: "Sketch1")
        monkeypatch.setattr(tf, "feature_error", lambda f: None)
        monkeypatch.setattr(geometry, "resolve", lambda doc, r: SimpleNamespace(kind="face", select=lambda doc, mark: None))
        monkeypatch.setattr(tf, "result", lambda doc, f, what, *hint: {"feature": f.Name, "type": what, "volume_mm3": now(doc)})
        monkeypatch.setattr(tf, "created_since", lambda doc, start, what, hint: {"feature": doc.names[-1], "volume_mm3": now(doc)})
        return tree

    return install


def test_a_rib_without_material_is_taken_out(making):
    tree = making(1000.0, 1200.0)
    out = tf.rib(thickness=3)
    assert tree.names == ["Block", "New2"] and out["added_mm3"] == 200 and "the other way" in out["note"]
    tree = making(1000.0, 1000.0)
    with pytest.raises(SwError, match="Sketch1 must be an open outline"):
        tf.rib(thickness=3)
    assert tree.names == ["Block"]


@pytest.mark.parametrize("concave, volume, made", [(False, 1100.0, True), (False, 900.0, False), (False, 1000.0, False), (True, 900.0, True), (True, 1100.0, False)])
def test_a_dome_adds_and_a_hollow_takes_away(making, concave, volume, made):
    tree = making(volume)
    if made:
        assert tf.dome("face@0,0,0", height=3, concave=concave)["added_mm3"] == volume - 1000
    else:
        with pytest.raises(SwError, match="taken out again"):
            tf.dome("face@0,0,0", height=3, concave=concave)
    assert tree.names == ["Block", "New1"][:1 + made]


@pytest.mark.parametrize("off", [None, "origin_mm", "y_axis"])
def test_a_coordinate_system_is_where_it_was_asked_for(making, monkeypatch, off):
    tree, at = making(1000.0), {"origin_mm": [1, 2, 3], "x_axis": [1, 0, 0], "y_axis": [0, 1, 0], "z_axis": [0, 0, 1]}
    monkeypatch.setattr(tf, "_frame_at", lambda f: at | ({off: [0, 0, 1]} if off else {}))
    if off:
        with pytest.raises(SwError, match="removed again"):
            tf.coordinate_system(origin=[1, 2, 3])
    else:
        assert tf.coordinate_system(origin=[1, 2, 3])["origin_mm"] == [1, 2, 3]
    assert tree.names == ["Block", "New1"][:1 + (off is None)]


def test_a_turned_frame_as_solidworks_turns_it():
    flat = lambda r: [round(c, 4) + 0.0 for axis in tf._turned_axes(r) for c in axis]  # noqa: E731
    assert flat([30, 20, 40]) == [0.7198, 0.6877, 0.0945, -0.604, 0.5535, 0.5734, 0.342, -0.4698, 0.8138]  # as SolidWorks 2026 made it
    assert flat([90, 0, 0]) == [1, 0, 0, 0, 0, 1, 0, -1, 0]


@pytest.mark.parametrize("args, says", [
    ({"x": "edge:1", "y": "edge:2", "z": "edge:3"}, "leave one of"), ({"rotate": [0, 0, 30], "x": "edge:1"}, "not both"),
    ({"flip": ["x"], "z": "face:1"}, "x is not one of them"), ({"origin": [1, 2]}, "origin is"), ({"rotate": [30]}, "three angles"),
    ({"origin": "vertex@0,0,0", "rotate": [0, 0, 30]}, "origin in numbers"),
])
def test_coordinate_system_refuses_what_contradicts_itself(args, says):
    with pytest.raises(SwError, match=says):
        tf.coordinate_system(**args)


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


# ------------------------------------------------------------------------------------------ split round faces


class Face:
    """A face on a cylinder, on a plane, or on a cone of 45 degrees that is so wide at `point`."""

    Normal = (0.0, 0.0, 1.0)

    def __init__(self, point=(0, 0, 0), axis=(0, 0, 1), radius=0.005, hole=True, plane=False, cone=False):
        self.kind, self.cyl, self.hole, self.edges = "plane" if plane else "cone" if cone else "cylinder", (*point, *axis, radius), hole, []

    def GetSurface(self):
        return SimpleNamespace(IsPlane=lambda: self.kind == "plane", IsCylinder=lambda: self.kind == "cylinder", IsCone=lambda: self.kind == "cone",
                               PlaneParams=(*self.Normal, 0, 0, 0), CylinderParams=self.cyl, ConeParams=(*self.cyl, math.pi / 4, 0, 0))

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


def test_a_hole_is_moved_whole_by_its_countersink(fake):
    """Deleting the faces of a countersink leaves the plain hole; moving it takes the bore along, also when another hole's bore is picked with it."""
    fake()

    def hole(x):
        down = (0, 0, -1)
        sink, half, bore, other = (Face((x, 0, 0), down, 0.006, cone=True), Face((x, 0, -0.002), down, 0.004, cone=True), Face((x, 0, 0), radius=0.003), Face((x, 0, 0), radius=0.003))
        for a, b in ((sink, half), (sink, bore), (half, other), (bore, other)):
            _touch(a, b)
        return sink, half, bore, other

    one, two = hole(0), hole(0.05)
    grown = lambda *picked, **how: {id(f) for f in tf._with_split_halves(tf._hole_cavity(None, tf._with_split_halves(list(picked)), **how))}
    all_of = lambda *faces: {id(f) for f in faces}
    assert grown(one[0]) == all_of(*one[:2]) and grown(one[2]) == all_of(*one)
    assert grown(one[0], cones=True) == all_of(*one) and grown(one[0], two[2], cones=True) == all_of(*one, *two)


def test_split_cones_are_found_across_their_seams(fake):
    fake()
    down = (0, 0, -1)
    one, two = Face(axis=down, radius=0.006, cone=True), Face(point=(0, 0, -0.002), axis=down, radius=0.004, cone=True)  # one tip
    bore, deeper = Face(radius=0.003), Face(point=(0, 0, -0.02), axis=down, radius=0.006, cone=True)
    _touch(one, two)
    _touch(one, bore)
    _touch(two, bore)
    _touch(two, deeper)
    assert tf._with_split_halves([two]) == [two, one]  # neither the bore below nor another cone about the same axis


@pytest.mark.parametrize("b, same", [
    (Face((0, 0, 0.3), (0, 0, -1)), True), (Face((0, 0.001, 0)), False), (Face(axis=(0, math.sin(0.1), math.cos(0.1))), False), (Face(radius=0.006), False),
    (Face(hole=False), False), (Face(cone=True), False), (Face(plane=True), False),
])
def test_same_cylinder(fake, b, same):
    fake()
    assert tf._same_surface(tf._surface_of(Face()), tf._surface_of(b)) is same


class Props:
    """The properties of a cut list item."""

    def __init__(self, **text):
        self.text = text

    def GetNames(self):
        return list(self.text)

    def Get6(self, name, cached):
        return True, self.text[name], self.text[name], True, False

    def Add3(self, name, kind, value, how):
        self.text[name] = value


@pytest.fixture
def frame(fake, monkeypatch):
    """A frame with plates of 6 mm: two end caps, a gusset and a tube, each in the cut list with the description given."""

    def install(**described):
        thick = {"End cap1": ("EndCap", 0.006), "End cap2": ("EndCap", 0.004), "Gusset1": ("Gusset", 0.006), "Tube": ("WeldMemberFeat", None)}
        feats = {n: SimpleNamespace(Name=n, GetTypeName2=lambda k=k: k, GetDefinition=lambda t=t: SimpleNamespace(Thickness=t)) for n, (k, t) in thick.items()}
        items = {n: Props(**({"DESCRIPTION": text} if text else {})) for n, text in described.items()}
        body = lambda n: SimpleNamespace(GetFaces=lambda: [SimpleNamespace(GetFeature=lambda: feats[n])])  # noqa: E731
        monkeypatch.setattr(tools_weldment, "SW", fake())
        monkeypatch.setattr(tools_weldment, "write_property", lambda cpm, name, value: cpm.Add3(name, 0, value, 0))
        monkeypatch.setattr(geometry, "iter_features", lambda doc: list(feats.values()))
        monkeypatch.setattr(tools_weldment, "_cut_list_folders", lambda doc: [
            (SimpleNamespace(Name=f"Item {n}", CustomPropertyManager=cpm), SimpleNamespace(GetBodies=lambda n=n: [body(n.replace("_", " "))])) for n, cpm in items.items()])
        return lambda: {n: next(iter(cpm.text.values()), "") for n, cpm in items.items()}

    return install


def test_the_cut_list_follows_the_thickness_of_a_plate(frame):
    now = frame(End_cap1="END CAP 4 THK", End_cap2="END CAP 4 THK", Gusset1="GUSSET 0.5 THK", Tube="TUBE 30 X 3")
    assert tools_weldment.describe_plates(None, "End cap1") == []
    assert now() == {"End_cap1": "END CAP 6 THK", "End_cap2": "END CAP 4 THK", "Gusset1": "GUSSET 6 THK", "Tube": "TUBE 30 X 3"}
    now = frame(End_cap1="", Tube="")  # an item that SolidWorks made when the plates began to differ
    tools_weldment.describe_plates(None, "End cap1")
    assert now() == {"End_cap1": "END CAP 6 THK", "Tube": ""}
    now = frame(End_cap1="LID, 4 mm", Gusset1="RIB")
    (note,) = tools_weldment.describe_plates(None, "End cap1")
    assert "'LID, 4 mm'" in note and now() == {"End_cap1": "LID, 4 mm", "Gusset1": "RIB"}


@pytest.mark.parametrize("kind", ["EndCap", "Gusset"])
def test_a_plate_made_thicker_is_described_anew(edit, monkeypatch, kind):
    monkeypatch.setattr(tools_weldment, "describe_plates", lambda doc, *names: [f"{names} told"])
    out, _ = edit(kind, now={"Thickness": 0.004}, thickness=6)
    assert out["now"]["thickness"] == pytest.approx(6) and out["note"] == "('It',) told"


def test_a_plate_made_thicker_by_its_dimension_is_described_anew(fake, monkeypatch):
    told, kinds = [], {"End cap1": "EndCap", "Boss1": "Extrusion"}
    dim = SimpleNamespace(GetType=lambda: "swDimensionParamTypeDoubleLinear", SetSystemValue3=lambda *a: 0)
    doc = SimpleNamespace(Parameter=lambda n: dim, SketchManager=SimpleNamespace(ActiveSketch=None))
    monkeypatch.setattr(tools_inspect, "SW", fake(doc))
    monkeypatch.setattr(tools_inspect, "doc_kind", lambda doc: "part")
    monkeypatch.setattr(tools_inspect, "_config_names", lambda doc: [])
    monkeypatch.setattr(tools_inspect, "_config_scope", lambda *a: (None, None))
    monkeypatch.setattr(tools_inspect, "_value_in", lambda *a: 0)
    monkeypatch.setattr(tools_inspect, "rebuild_errors", lambda doc: [])
    monkeypatch.setattr(geometry, "feature_by_name", lambda doc, n: SimpleNamespace(Name=n, GetTypeName2=lambda: kinds[n]) if n in kinds else None)
    monkeypatch.setattr(tools_weldment, "describe_plates", lambda doc, *names: told.append(names) or ["check it"])
    assert "note" not in tools_inspect.set_dimensions({"D1@Boss1": 5, "D1@Sketch1": 5}) and not told
    assert tools_inspect.set_dimensions({"D1@Boss1": 5, "D1@End cap1": 6})["note"] == "check it" and told == [("End cap1",)]


@pytest.fixture
def framed(fake, monkeypatch):
    """export of a part with the coordinate system 'CNC zero'. `framed.frame` is what the user's option names, `framed.used`
    what it named while SolidWorks wrote, with the arguments of the export then."""
    state = SimpleNamespace(frame="Mine", used=None, takes=True, answer={"file": "x", "bytes": 1})

    def put(option, value):
        assert option == "swExportOutputCoordinateSystem"
        if state.takes:
            state.frame = value
        return state.takes

    def written(path, step_ap, all_sheets, mesh, framed=False):
        assert framed
        state.used = (state.frame, step_ap, mesh)
        if isinstance(state.answer, Exception):
            raise state.answer
        return dict(state.answer)

    sw = fake(SimpleNamespace())
    sw.app = SimpleNamespace(GetUserPreferenceStringValue=lambda option: state.frame, SetUserPreferenceStringValue=put)
    feats = {"CNC zero": "CoordSys", "Boss1": "Extrusion"}
    monkeypatch.setattr(tools_doc, "SW", sw)
    monkeypatch.setattr(tools_doc, "app", lambda: SimpleNamespace(path=Path))
    monkeypatch.setattr(tools_doc, "doc_kind", lambda doc: "part")
    monkeypatch.setattr(geometry, "feature_by_name", lambda doc, n: SimpleNamespace(Name=n, GetTypeName2=lambda: feats[n]) if n in feats else None)
    monkeypatch.setattr(tools_doc, "_export", written)
    state.export = tools_doc.export
    return state


def test_an_export_in_a_coordinate_system_of_the_part(framed):
    out = framed.export("x.step", coordinate_system="CNC zero")
    assert framed.used == ("CNC zero", "214", None) and framed.frame == "Mine" and out["coordinate_system"] == "CNC zero"
    framed.export("x.step", step_ap="203", coordinate_system="CNC zero")
    assert framed.used == ("CNC zero", "203", None)
    framed.answer |= {"size_mm": [1, 2, 3]}
    out = framed.export("x.stl", mesh={"deviation": 0.1}, coordinate_system="CNC zero")
    assert framed.used == ("CNC zero", "214", {"deviation": 0.1, "keep_position": True}) and framed.frame == "Mine"
    assert out["size_mm"] == [1, 2, 3]
    framed.answer = {"size_mm": [1, 2, 3]}
    assert "size_mm" not in framed.export("x.wrl", coordinate_system="CNC zero")  # it is the model's, along its own axes


def test_an_export_that_fails_gives_the_user_their_coordinate_system_back(framed):
    framed.answer = SwError("no room on the disk")
    with pytest.raises(SwError, match="no room"):
        framed.export("x.x_t", coordinate_system="CNC zero")
    assert framed.used[0] == "CNC zero" and framed.frame == "Mine"
    framed.takes, framed.used = False, None
    with pytest.raises(SwError, match="did not take CNC zero"):
        framed.export("x.x_t", coordinate_system="CNC zero")
    assert framed.used is None and framed.frame == "Mine"


@pytest.mark.parametrize("name, args, says", [
    ("x.pdf", {}, "applies to .step"), ("x.step", {"step_ap": "242"}, "use step_ap='214'"), ("x.stl", {"mesh": {"keep_position": False}}, "leave one of them out"),
    ("x.step", {"coordinate_system": "Boss1"}, "Boss1 is not a coordinate system"), ("x.step", {"coordinate_system": "Zero"}, "Zero is not a coordinate system"),
])
def test_an_export_in_a_coordinate_system_is_refused_before_it_is_written(framed, name, args, says):
    with pytest.raises(SwError, match=says):
        framed.export(name, **{"coordinate_system": "CNC zero", **args})
    assert framed.used is None and framed.frame == "Mine"


@pytest.mark.parametrize("way, rise, hand", [(1, 1, "right"), (-1, 1, "left"), (1, -1, "left"), (-1, -1, "right"), (1, 0, None)])
def test_the_hand_of_a_helix(monkeypatch, way, rise, hand):
    """Four turns of radius 10 and pitch 5 about Y, seen from +Y counterclockwise for way 1; without a rise it is a flat spiral."""
    monkeypatch.setattr(tf.SW, "cast", lambda obj, iface: obj)

    def at(u, n):
        r, a = 0.01 + (0.003 * u if not rise else 0), way * 2 * math.pi * u
        slope = [r * way * 2 * math.pi * math.cos(a), 0.005 * rise, -r * way * 2 * math.pi * math.sin(a)]
        return [r * math.sin(a), 0.005 * rise * u, r * math.cos(a), *(slope if n else ()), 0.0]

    ends = SimpleNamespace(UMinValue=0, UMaxValue=4, StartPoint=at(0, 0), EndPoint=at(4, 0))
    edge = SimpleNamespace(GetCurveParams3=lambda: ends, GetCurve=lambda: SimpleNamespace(Evaluate2=at))
    out = tf._helix_ends(SimpleNamespace(GetSpecificFeature2=lambda: SimpleNamespace(GetFirstSegment=lambda: edge)), 4)
    assert out.get("hand") == hand and out["start_point"] == [0, 0, 10] and out["end_point"][1] == 20 * rise
