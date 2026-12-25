"""Feature tools without SolidWorks: what is refused before it is asked, and the logic around its answers on small fakes."""

import math
import re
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
    """What a feature is defined by, opened and given back."""

    def AccessSelections(self, doc, component):
        return True

    def ReleaseSelectionAccess(self):
        pass


@pytest.fixture
def edit_f1(fake, monkeypatch):
    """Edits a feature F1 with the given type, definition and number of faces."""
    def run(kind, data, faces=0, **args):
        fake(Tree("Box"))
        feat = SimpleNamespace(Name="F1", GetTypeName2=lambda: kind, GetDefinition=lambda: data, ModifyDefinition=lambda *a: True, GetFaceCount=lambda: faces)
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
    (lambda: tf.driven_pattern(features=["Cut1"], curve="edge@0,5,30", count=4), 3, 4, None),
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
    monkeypatch.setattr(tf, "_point_sketch", lambda *a: "Sketch2")
    monkeypatch.setattr(tf, "_sketch_of", lambda *a: SimpleNamespace(GetSketchPoints2=lambda: points))
    for name in ("result", "created_since"):
        monkeypatch.setattr(tf, name, lambda *a: {"feature": "Pattern1"})
    out = call()
    assert out["instances"] == instances and ("note" in out) is (note is not None)
    if note:
        assert re.search(note, out["note"])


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
