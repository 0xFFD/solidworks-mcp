"""Sheet metal: unfolding, cuts square to the sheet, drawn flange profiles, lofted bends, flanges along arcs, corner
reliefs, and coped tubes, as far as they run without SolidWorks. Reference values are worked by hand."""

from __future__ import annotations

import math

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest

from solidworks_mcp import com
from solidworks_mcp import tools_features as tf
from solidworks_mcp import tools_sheetmetal as sm
from solidworks_mcp import tools_weldment as tw
from solidworks_mcp.com import SW
from solidworks_mcp.errors import SwError


class Obj:
    def __init__(self, **values):
        self.__dict__.update(values)


@pytest.fixture(autouse=True)
def plain_objects(monkeypatch):
    """Let the stand-ins below pass where the code casts COM objects."""
    monkeypatch.setattr(com.SolidWorks, "cast", lambda self, obj, iface: obj)
    monkeypatch.setattr(com.SolidWorks, "cast_all", lambda self, objs, iface: list(objs or []))
    monkeypatch.setattr(SW, "_C", Obj(swThisConfiguration=1, swConfiguration_SheetMetal=3, swConfiguration_SpeedPak=4))


def _tree(*features) -> Obj:
    """A part with these features: (name, type, parents or sub-features, suppressed)."""
    every, made = {}, []
    for name, kind, *rest in features:
        links, off = (rest + [[], False][len(rest):])[:2]
        subs = [Obj(Name=n, GetTypeName2=lambda: "OneBend", GetNextSubFeature=lambda: None) for n in links] if kind.endswith("Flange") else []
        for a, b in zip(subs, subs[1:]):
            a.GetNextSubFeature = lambda b=b: b
        every |= {s.Name: s for s in subs}
        made.append(Obj(Name=name, GetID=lambda n=name: n, GetTypeName2=lambda k=kind: k, IsSuppressed2=lambda *_, o=off: (o,),
                        GetFirstSubFeature=lambda s=subs: s[0] if s else None, GetNextFeature=lambda: None,
                        GetParents=lambda p=links, every=every: [every.get(n) or Obj(Name=n, GetTypeName2=lambda: "SMBaseFlange") for n in p]))
    for a, b in zip(made, made[1:]):
        a.GetNextFeature = lambda b=b: b
    first = made[0] if made else None
    return Obj(FirstFeature=lambda: first, GetType=lambda: 1)


SHEET = [("Base-Flange1", "SMBaseFlange"), ("Edge-Flange1", "EdgeFlange", ["EdgeBend1", "EdgeBend2"])]


def test_which_bends_stand_unfolded():
    two = ["Base-Flange1", "EdgeBend1", "EdgeBend2"]
    assert sm._unfolded(_tree(*SHEET)) == {} and sm.unfolded_note(_tree(*SHEET)) is None and sm.unfolded_note(_tree()) is None
    part = _tree(*SHEET, ("Unfold1", "UnFold", two), ("Cut1", "ICE"))
    assert sm._unfolded(part) == {"EdgeBend1": "Unfold1", "EdgeBend2": "Unfold1"}
    assert "Unfold1 opened EdgeBend1, EdgeBend2, and no Fold follows" in sm.unfolded_note(part)
    # a Fold that closes one of the two, one that closes both, and one that is suppressed
    assert sm._unfolded(_tree(*SHEET, ("Unfold1", "UnFold", two), ("Fold1", "Fold", two[:2]))) == {"EdgeBend2": "Unfold1"}
    assert sm._unfolded(_tree(*SHEET, ("Unfold1", "UnFold", two), ("Fold1", "Fold", two))) == {}
    assert len(sm._unfolded(_tree(*SHEET, ("Unfold1", "UnFold", two), ("Fold1", "Fold", two, True)))) == 2
    assert sm._unfolded(_tree(*SHEET, ("Unfold1", "UnFold", two, True))) == {}
    # opened again after the fold; and an Unfold that does not tell its bends is still told of
    assert sm._unfolded(_tree(*SHEET, ("Unfold1", "UnFold", two), ("Fold1", "Fold", two), ("Unfold2", "UnFold", two[:2]))) == {"EdgeBend1": "Unfold2"}
    blind = _tree(*SHEET, ("Unfold1", "UnFold"))
    assert sm._unfolded(blind) == {"Unfold1": "Unfold1"} and "Unfold1 opened bends, and" in sm.unfolded_note(blind)
    assert sm._unfolded(_tree(*SHEET, ("Unfold1", "UnFold"), ("Fold1", "Fold", two))) == {}


def test_a_part_that_is_shown_flat():
    flat = ("Flat-Pattern1", "FlatPattern")
    assert sm.unfolded_note(_tree(*SHEET, (*flat, [], True))) is None and sm._unfolded(_tree(*SHEET, flat)) == {}
    own = Obj(Name="Default", GetParent=lambda: None)
    for more, said in (((), "The part is shown flat (Flat-Pattern1), so this is its blank and not its finished shape. Fold it"),
                       ([("Unfold1", "UnFold", ["EdgeBend1"])], "not its finished shape. The part is still unfolded: Unfold1 opened EdgeBend1, and no Fold follows")):
        part = _tree(*SHEET, *more, flat)
        part.ConfigurationManager, part.GetConfigurationByName = Obj(ActiveConfiguration=own), lambda name: own
        assert said in sm.unfolded_note(part) and sm.unfolded_note(part).count("flat_pattern(action='fold')") == 1


def test_only_models_are_asked_for_open_bends():
    assert sm.unfolded_note(Obj(GetType=lambda: 2, GetComponents=lambda top: None)) is None and sm.unfolded_note(Obj(GetType=lambda: 3)) is None


def test_bends_and_fixed_belong_to_unfold(monkeypatch):
    part = _tree(("Sheet-Metal1", "SheetMetal"), *SHEET, ("Flat-Pattern1", "FlatPattern", [], True))
    part.Extension = Obj(StartRecordingUndoObject=lambda: None, FinishRecordingUndoObject2=lambda *_: None)
    monkeypatch.setattr(com.SolidWorks, "active", lambda self, kind=None: part)
    for given in ({"bends": ["EdgeBend1"]}, {"fixed": "face@0,0,0"}):
        for action in ("info", "flatten", "fold"):
            with pytest.raises(SwError, match="are for action='unfold'"):
                sm.flat_pattern(action=action, **given)
    for given in ({"export": "a.dxf"}, {"bend_schedule": True}):
        with pytest.raises(SwError, match="takes bends, fixed and body only"):
            sm.flat_pattern(action="unfold", **given)
    monkeypatch.setattr(sm.g, "bodies", lambda doc: [Obj(Name="Edge-Flange1", IsSheetMetal=lambda: True)])
    with pytest.raises(SwError, match="No bend named EdgeBend7. Bends of this part: EdgeBend1, EdgeBend2"):
        sm.flat_pattern(action="unfold", bends=["EdgeBend7"])


# ------------------------------------------------------------------------------------------ cuts square to the sheet


def _flat(n, at, size=0.03) -> Obj:
    """A flat face with this normal through a point (m); its box is a cube about it, and the point its nearest to anything."""
    return Obj(Normal=n, GetBox=lambda: [c - size for c in at] + [c + size for c in at], GetClosestPointOn=lambda *_: (*at, 0, 0),
               GetSurface=lambda: Obj(IsPlane=lambda: True, IsCylinder=lambda: False, EvaluateAtPoint=lambda *_: (*n, 0)))


def _round(axis_at, along, r) -> Obj:
    def normal(*p):
        d = sm._dot([a - b for a, b in zip(p, axis_at)], along)
        return sm._unit([a - b - d * c for a, b, c in zip(p, axis_at, along)])

    return Obj(GetSurface=lambda: Obj(IsPlane=lambda: False, IsCylinder=lambda: True, CylinderParams=(*axis_at, *along, r), EvaluateAtPoint=normal))


def test_the_two_sides_of_a_sheet_are_told_from_its_cut_edges():
    top, under, edge, other_edge = _flat([0, 0, 1], [0, 0, 0.0015]), _flat([0, 0, -1], [0, 0, 0]), _flat([1, 0, 0], [0.05, 0, 0]), _flat([-1, 0, 0], [-0.05, 0, 0])
    facing = _flat([0, 0, -1], [0, 0, 0.003])  # a wall above the sheet, a gap of 1.5 mm away: nothing of the sheet is behind it
    bend, outside, hole = _round([0.05, 0, 0.0035], [0, 1, 0], 0.002), _round([0.05, 0.01, 0.0035], [0, -1, 0], 0.0035), _round([0, 0, 0], [0, 0, 1], 0.002)
    body = Obj(GetFaces=lambda: [top, under, edge, other_edge, facing, bend, outside, hole])
    assert sm._skins(body, 0.0015) == [top, under, bend, outside]


def test_two_sides_of_a_wall_wherever_it_stands():
    """The boxes of the two sides are just a thickness apart: at 30 and 28.5 mm, or 0 and -1.5, they were not taken for neighbours."""
    def side(n: int, z: float) -> Obj:
        return Obj(Normal=[0, 0, n], GetBox=lambda: [-0.05, 0.002, z, 0.05, 0.02, z], GetClosestPointOn=lambda *_: (0.0, 0.011, z, 0, 0),
                   GetSurface=lambda: Obj(IsPlane=lambda: True, IsCylinder=lambda: False))

    for low, high in ((-0.03, -0.0285), (0.0285, 0.03), (-0.0015, 0.0), (0.0, 0.0015), (0.1, 0.1015)):
        wall = [side(1, high), side(-1, low)]
        assert sm._skins(Obj(GetFaces=lambda wall=wall: wall), 0.0015) == wall, (low, high)


@pytest.mark.parametrize("lean", [0.0, 3.0, 45.0])
def test_a_slanted_hole_is_seen_though_it_is_square_at_two_places(monkeypatch, lean):
    """A round hole drawn on Top through a wall that leans: its wall is square to the sheet where it meets the wall's own horizontal line."""
    a = math.radians(lean)
    top, under = _flat([0, 0, 1], [0, 0, 0.0015]), _flat([0, 0, -1], [0, 0, 0])
    wall = _round([0, 0, 0], [math.sin(a), 0, math.cos(a)], 0.004)
    body = Obj(Name="Sheet", IsSheetMetal=lambda: True, GetFaces=lambda: [top, under, wall])
    rim = Obj(GetTwoAdjacentFaces2=lambda: [wall, top])
    wall.GetBody, wall.GetEdges = lambda: body, lambda: [rim]
    # the seam lies on the horizontal line: the point half way round is as square as the seam itself
    monkeypatch.setattr(sm, "_along", lambda edge, k: [0.004 * math.sin(2 * math.pi * k / 100) / math.cos(a), 0.004 * math.cos(2 * math.pi * k / 100), 0.0])
    monkeypatch.setattr(com.SolidWorks, "app", Obj(IsSame=lambda a, b: int(a is b)))
    monkeypatch.setattr(com.SolidWorks, "active", lambda self, kind=None: None)
    monkeypatch.setattr(sm, "_sheet_of", lambda doc, body: None)
    monkeypatch.setattr(sm, "_sheet_size", lambda sheet: (1.5, 2.0))
    cut = Obj(GetFaces=lambda: [wall])
    if lean:
        with pytest.raises(SwError, match="degrees off square"):
            sm.square_walls(cut)
    else:
        assert sm.square_walls(cut) == 1
    body.GetFaces = lambda: [wall]
    with pytest.raises(SwError, match="could not be checked"):
        sm.square_walls(cut)
    with pytest.raises(SwError, match="left no walls"):
        sm.square_walls(Obj(GetFaces=lambda: None))


def test_normal_to_sheet_is_refused_where_it_means_nothing(monkeypatch):
    for given in ({}, {"cut": True, "thin": 2}, {"cut": True, "draft": 3}):
        with pytest.raises(SwError, match="normal_to_sheet is for cuts from a closed profile"):
            tf.extrude(normal_to_sheet=True, **given)
    sheet, block = (Obj(Name=n, IsSheetMetal=lambda m=m: m, GetMassProperties=lambda k: [0, 0, 0, 2e-6]) for n, m in (("Sheet", True), ("Block", False)))
    monkeypatch.setattr(tf, "_body", lambda doc, r: {"body:Sheet": sheet, "body:Block": block}[r])
    monkeypatch.setattr(tf.g, "bodies", lambda doc, hidden=False: [block])
    with pytest.raises(SwError, match="needs a sheet metal part"):
        tf._not_sheet_metal(None, None)
    monkeypatch.setattr(tf.g, "bodies", lambda doc, hidden=False: [sheet, block])
    assert tf._not_sheet_metal(None, ["body:Sheet"]) == {"Block": 2e-6}
    with pytest.raises(SwError, match="body:Block is not sheet metal"):
        tf._not_sheet_metal(None, ["body:Sheet", "body:Block"])


# ------------------------------------------------------------------------------------------ drawn flange profiles


def test_bends_of_a_drawn_flange_profile():
    rim = [[0, 0], [0, 20], [-12, 20], [-12, 10]]
    assert sm._profile_bends(rim, 1.5, 2.0, True) == pytest.approx([90, 90, 90])
    slanted = [[0, 0], [8, 15], [8, 25], [20, 25], [20, 20]]
    lean = math.degrees(math.atan2(15, 8))
    assert sm._profile_bends(slanted, 1.5, 2.0, True) == pytest.approx([lean, 90 - lean, 90, 90])
    # each line keeps what its bends leave: 2 and 3.5 mm of the first, 3.5 at each end of the second, for bends towards the part
    assert sm._profile_bends([[0, 0], [0, 5.51], [-7.01, 5.51], [-7.01, 2]], 1.5, 2.0, True)
    for short, says in (([[0, 0], [0, 5.49], [-12, 5.49]], "5.490 mm long and they take 5.500"), ([[0, 0], [0, 20], [-6.99, 20], [-6.99, 10]], "6.990 mm long and they take 7.000"),
                        ([[0, 0], [0, 20], [-12, 20], [-12, 16.51]], r"\[-12, 20\] to \[-12, 16.51\]")):
        with pytest.raises(SwError, match="no room for the bends in the line.*" + says):
            sm._profile_bends(short, 1.5, 2.0, True)
    # away from the part the drawn side is the inner one of the bend: 2 mm at each end, but 3.5 where it turns up again
    assert sm._profile_bends([[0, 0], [0, 4.01], [5.51, 4.01], [5.51, 8]], 1.5, 2.0, True) == pytest.approx([90, 90, 90])
    with pytest.raises(SwError, match="take 5.500"):
        sm._profile_bends([[0, 0], [0, 4.01], [5.49, 4.01], [5.49, 8]], 1.5, 2.0, True)
    # leaning out by 30 degrees within the outline, the flange starts 1.5 / tan(30) before the edge
    assert sm._profile_bends([[0, 0], [1, math.tan(math.radians(30))]], 1.5, 2.0, True) == pytest.approx([30])
    # 2 x tan(60) = 3.464 off a flange that leans in by 120 degrees, and 1.5 x cot(60) = 0.866 more when it stands inside
    leaning = lambda length: [[0, 0], [-length / 2, length * 3**0.5 / 2]]  # noqa: E731
    assert sm._profile_bends(leaning(3.5), 1.5, 2.0, False) == pytest.approx([120])
    with pytest.raises(SwError, match="take 4.330"):
        sm._profile_bends(leaning(4.3), 1.5, 2.0, True)


@pytest.mark.parametrize("points, says", [
    ([[0, 0]], "first \\[0, 0\\]"),
    ([[1, 0], [1, 20]], "first \\[0, 0\\]"),
    ([[0, 0], [0, 20, 5]], "a list of \\[out, up\\] points"),
    ([[0, 0], [0, float("nan")]], "a list of \\[out, up\\] points"),
    ([[0, 0], [20, 0]], "does not go up"),
    ([[0, 0], [0, -20]], "does not go up"),
    ([[0, 0], [0, 20], [0, 20]], "Points 2 and 3 of the profile are the same"),
    ([[0, 0], [0, 10], [0, 20]], "is no corner"),
    ([[0, 0], [0, 20], [0, 10]], "straight back.*made with hem"),
    ([[0, 0], [0, 20], [-20, 20], [-20, 10], [10, 10]], "crosses itself: the line from \\[0, 0\\]"),
    ([[0, 0], [0, 20], [-20, 20], [-20, -10]], "runs into the sheet"),
    ([[0, 0], [0, 20], [-20, 20], [-20, 0]], "runs into the sheet"),
])
def test_flange_profiles_that_no_sheet_can_take(points, says):
    with pytest.raises(SwError, match=says):
        sm._profile_bends(points, 1.5, 2.0, True)


def test_one_of_length_and_profile():
    line = [[0, 0], [0, 20]]
    for given, says in (({}, "one of the two"), ({"length": 20, "profile": line}, "one of the two"), ({"profile": line, "lip": 5}, "last line of profile")):
        with pytest.raises(SwError, match=says):
            sm.miter_flange(edges=["edge@0,0,30"], **given)


# ------------------------------------------------------------------------------------------ lofted bends


def test_pieces_of_an_open_line_in_their_order():
    a, b, c, d = [0.0, 0, 0], [1.0, 0, 0], [1.0, 1, 0], [2.0, 1, 0]
    assert sm._in_a_row([(b, c), (a, b), (d, c)]) in ([(1, False), (0, False), (2, True)], [(2, False), (0, True), (1, True)])
    assert sm._in_a_row([(a, b)]) == [(0, False)]
    assert sm._in_a_row([(a, b), (b, c), (c, a)]) == []  # closed
    assert sm._in_a_row([(a, b), (c, d)]) == []  # two lines
    assert sm._in_a_row([(a, b), (b, c), (b, d)]) == []  # a fork
    ring = [([5.0, 0, 0], [6.0, 0, 0]), ([6.0, 0, 0], [6.0, 1, 0]), ([6.0, 1, 0], [5.0, 0, 0])]
    assert sm._in_a_row([(a, b), *ring]) == []  # a line and a ring beside it


class _Sketch:
    """A sketch on z = 0 of lines (from, to) and arcs (from, to, centre), mm."""

    def __init__(self, monkeypatch, *segments, kind="ProfileFeature"):
        monkeypatch.setattr(SW, "_C", Obj(swSketchLINE=0, swSketchARC=1, swThisConfiguration=1))
        monkeypatch.setattr(sm, "SketchFrame", lambda sketch: Obj(to_model=list))
        monkeypatch.setattr(sm.g, "feature_by_name", lambda doc, name: None if kind is None else Obj(GetTypeName2=lambda: kind, GetSpecificFeature2=lambda: None))
        m = lambda p: [p[0] / 1000, p[1] / 1000, 0.0]
        pieces = []
        for a, b, *c in segments:
            at = m(c[0]) if c else None
            seg = Obj(GetType=lambda c=c: int(bool(c)), GetCenterPoint2=lambda at=at: Obj(X=at[0], Y=at[1], Z=0.0), GetRotationDir=lambda: 1)
            pieces.append((seg, [] if a is None else [(None, m(a)), (None, m(b))]))
        monkeypatch.setattr(sm, "_curve_pieces", lambda doc, name, whole=False: pieces)


def test_profiles_that_sheet_can_be_bent_along(monkeypatch):
    # an L with a rounded corner of 10, its pieces in any order
    _Sketch(monkeypatch, ((40, 10), (40, 50)), ((0, 0), (30, 0)), ((30, 0), (40, 10), (30, 10)))
    at, n, line = sm._loft_profile(None, "Sketch1")
    assert (at, n) == ([0, 0, 0], [0, 0, 1]) and sorted([line.points[0], line.points[-1]]) == [[0, 0, 0], [0.04, 0.05, 0]] and len(line.points) == 3 + 91 + 3
    # its outside is under the first line and right of the last; half way round the corner it looks down to the right
    assert [line.outer[i][1] for i in (-1, 48, 1)] == [pytest.approx(x, abs=1e-9) for x in ([0, -1, 0], [0.5**0.5, -(0.5**0.5), 0], [1, 0, 0])]
    assert line.points[48] == pytest.approx([0.03 + 0.01 * 0.5**0.5, 0.01 - 0.01 * 0.5**0.5, 0])
    for pieces, kind, says in (
        ([((0, 0), (30, 0)), ((30, 0), (30, 40))], "ProfileFeature", r"sharp corner at \[30.0, 0.0, 0.0\]"),
        ([((0, 0), (30, 0)), ((30, 0), (40, 10), (40, 0))], "ProfileFeature", "sharp corner"),  # an arc that starts across the line
        ([((0, 0), (30, 0)), ((30, 0), (30, 40)), ((30, 40), (0, 0))], "ProfileFeature", "is closed.*gap of about 1 mm"),
        ([(None, None, (0, 0))], "ProfileFeature", "is closed"),  # a circle
        ([((0, 0), (30, 0)), ((50, 0), (60, 0))], "ProfileFeature", "not one line"),
        ([], "ProfileFeature", "no lines or arcs"),
        ([], "3DProfileFeature", "not a sketch on a plane"),
        ([], None, "not a sketch on a plane"),
    ):
        _Sketch(monkeypatch, *pieces, kind=kind)
        with pytest.raises(SwError, match=says):
            sm._loft_profile(None, "Sketch1")


def test_lofted_bend_arguments():
    two = ["Sketch1", "Sketch2"]
    for given, says in (({"bend_radius": 2}, "are for method='bent'"), ({"bends_per_corner": 3}, "are for method='bent'"), ({"method": "bent"}, "needs bend_radius"),
                        ({"profiles": ["Sketch1", "sketch:Sketch1"]}, "two different")):
        with pytest.raises(SwError, match=says):
            sm.lofted_bend(**{"profiles": two, "thickness": 1.5} | given)


# ------------------------------------------------------------------------------------------ flanges along arcs


def _edge(label: str, a, b, centre=None, middle=None, faces=()) -> Obj:
    """A reference to an edge of a flat sheet from a to b (x, y in metres), an arc when it has a centre."""
    at = lambda p: None if p is None else Obj(GetPoint=lambda: [*p, 0.0])  # noqa: E731
    curve = Obj(IsLine=lambda: centre is None, IsCircle=lambda: centre is not None, CircleParams=[*(centre or [0, 0]), 0, 0, 0, 1, 0.05])
    return Obj(label=label, obj=Obj(GetCurve=lambda: curve, GetStartVertex=lambda: at(a), GetEndVertex=lambda: at(b), GetTwoAdjacentFaces2=lambda: list(faces), middle=middle and [*middle, 0.0]))


def _plate_edges(monkeypatch, *given: str) -> list:
    """Edges of a plate 100 wide, 40 deep and rounded at its far end with radius 50 (in xy, metres), with a notch of radius 10 in its near side."""
    monkeypatch.setattr(com.SolidWorks, "app", Obj(IsSame=lambda a, b: int(a is b)))
    inside = lambda x, y: abs(x) <= 0.05 and 0 <= y and (y <= 0.04 or math.hypot(x, y - 0.04) <= 0.05) and math.hypot(x, y) >= 0.01  # noqa: E731
    top = Obj(Normal=[0, 0, 1], GetArea=lambda: 1.0, GetSurface=lambda: Obj(IsPlane=lambda: True),
              GetClosestPointOn=lambda x, y, z: [x, y, 0.0] if inside(x, y) else [0.0, 0.02, 0.0])
    under = Obj(**top.__dict__ | {"Normal": [0, 0, -1]})
    side = Obj(GetSurface=lambda: Obj(IsPlane=lambda: False))
    points = {"right": ([0.05, 0], [0.05, 0.04]), "round": ([0.05, 0.04], [-0.05, 0.04], [0, 0.04], [0, 0.09]), "left": ([-0.05, 0.04], [-0.05, 0]),
              "near": ([-0.05, 0], [-0.01, 0]), "notch": ([-0.01, 0], [0.01, 0], [0, 0], [0, 0.01]), "ring": (None, None, [0, 0.04], [0, 0.05])}
    monkeypatch.setattr(sm, "_along", lambda edge, percent: edge.middle)
    return [_edge(name, *points[name.removeprefix("under ")], faces=[side, under if name.startswith("under") else top]) for name in given]


def test_a_flange_along_arcs_begins_at_a_straight_end(monkeypatch):
    refs = _plate_edges(monkeypatch, "round", "left")
    order, face, p, away = sm._curved_path(refs, 3.5)
    assert order == [1, 0] and p == pytest.approx([-0.05, 0, 0]) and away == pytest.approx([-1, 0, 0]) and face.Normal == [0, 0, 1]
    order, _, p, away = sm._curved_path(_plate_edges(monkeypatch, "left", "round", "right"), 3.5)
    assert order in ([0, 1, 2], [2, 1, 0]) and abs(p[0]) == 0.05 and p[1] == 0 and away == pytest.approx([p[0] / 0.05, 0, 0])
    order, _, p, away = sm._curved_path(_plate_edges(monkeypatch, "round"), 3.5)  # an arc by itself: away from its centre
    assert order == [0] and p == pytest.approx([0.05, 0.04, 0]) and away == pytest.approx([1, 0, 0])


@pytest.mark.parametrize("edges, bend, says", [
    (["ring"], 3.5, "runs all the way round.*extruded hole"),
    (["notch"], 3.5, "curves into the sheet"),
    (["round"], 50.0, "radius of 50.000 mm, and the bend takes 50.000 mm"),
    (["round", "near"], 3.5, "one chain that is open"),
    (["round", "left", "near"], 3.5, "left and near meet at a corner|near and left meet at a corner"),
    (["round", "under left"], 3.5, "one face of the sheet"),
])
def test_edges_that_a_flange_does_not_follow(monkeypatch, edges, bend, says):
    with pytest.raises(SwError, match=says):
        sm._curved_path(_plate_edges(monkeypatch, *edges), bend)


# ------------------------------------------------------------------------------------------ corners


def _outlined(points: list[tuple[float, float]], t: float) -> Obj:
    """A flat sheet (mm in, metres out) with this outline, counterclockwise, as a body of faces and edges."""
    pts, n = [(x / 1000, y / 1000) for x, y in points], len(points)

    def nearest(x, y, z, level):
        on = []
        for (ax, ay), (bx, by) in zip(pts, pts[1:] + pts[:1]):
            k = max(0.0, min(1.0, ((x - ax) * (bx - ax) + (y - ay) * (by - ay)) / ((bx - ax) ** 2 + (by - ay) ** 2)))
            on.append((ax + k * (bx - ax), ay + k * (by - ay)))
        crossings = sum((ay > y) != (by > y) and x < (bx - ax) * (y - ay) / (by - ay) + ax for (ax, ay), (bx, by) in zip(pts, pts[1:] + pts[:1]))
        return (*((x, y) if crossings % 2 else min(on, key=lambda p: math.dist(p, (x, y)))), level)

    plane = Obj(IsPlane=lambda: True)
    skins = [Obj(Normal=[0, 0, s], GetSurface=lambda: plane, GetClosestPointOn=lambda x, y, z, at=at: nearest(x, y, z, at)) for s, at in ((-1, 0.0), (1, t / 1000))]
    vertex = lambda p: Obj(GetPoint=lambda: p)  # noqa: E731
    line = Obj(IsLine=lambda: True)
    edge = lambda a, b, *faces: Obj(GetStartVertex=lambda: vertex(a), GetEndVertex=lambda: vertex(b), GetCurve=lambda: line, GetTwoAdjacentFaces2=lambda: faces, length=math.dist(a, b))  # noqa: E731
    sides = []
    for (ax, ay), (bx, by) in zip(pts, pts[1:] + pts[:1]):
        size = math.dist((ax, ay), (bx, by))
        sides.append(Obj(Normal=[(by - ay) / size, (ax - bx) / size, 0.0], GetSurface=lambda: plane, GetBox=lambda b=(ax, ay, 0.0, bx, by, t / 1000): b))
    through = [edge((*p, 0.0), (*p, t / 1000), sides[i - 1], sides[i]) for i, p in enumerate(pts)]
    borders = [[edge((*pts[i], z), (*pts[(i + 1) % n], z), sides[i], s) for z, s in ((0.0, skins[0]), (t / 1000, skins[1]))] for i in range(n)]
    for i, s in enumerate(sides):
        s.GetEdges = lambda i=i: [through[i], through[(i + 1) % n], *borders[i]]
    return Obj(skins=skins, GetEdges=lambda: through + [b for two in borders for b in two])


def test_free_corners_of_an_l_shaped_sheet(monkeypatch):
    """Five corners stick out, the one in the notch does not, and the short side has no room for two large radii."""
    monkeypatch.setattr(sm, "_skins", lambda body, t: body.skins)
    monkeypatch.setattr(sm.g, "edge_length", lambda e: e.length)
    sheet = _outlined([(0, 0), (60, 0), (60, 5), (20, 5), (20, 40), (0, 40)], 1.5)
    found = sm._free_corners(sheet, 1.5e-3, [])
    assert sorted((round(1000 * c["at"][0]), round(1000 * c["at"][1])) for c in found) == [(0, 0), (0, 40), (20, 40), (60, 0), (60, 5)]
    assert all(c["turn"] == pytest.approx(90) and c["at"][2] == pytest.approx(0.75e-3) for c in found)
    assert sorted(round(length * 1000) for c in found if c["at"][0] > 0.05 for _, length in c["sides"]) == [5, 5, 40, 60]
    fit, area = sm._breakable(found, 2e-3, False)
    assert len(fit) == 5 and area * 1e6 == pytest.approx(5 * (1 - math.pi / 4) * 4)
    fit, area = sm._breakable(found, 3e-3, True)  # 3 + 3 mm of a side of 5
    assert len(fit) == 3 and area * 1e6 == pytest.approx(3 * 4.5)
    near = Obj(GetClosestPointOn=lambda *p: p if p[0] > 0.05 else (1.0, 1.0, 1.0))  # a wall that only the short side belongs to
    assert len(sm._free_corners(sheet, 1.5e-3, [near])) == 2
    blunt = _outlined([(0, 0), (60, 0), (60, 40), (30, 40.5), (0, 40)], 1.5)  # the one in the middle turns by 2 degrees only
    assert len(sm._free_corners(blunt, 1.5e-3, [])) == 5


@pytest.mark.parametrize("turned", [False, True])
@pytest.mark.parametrize("r", [2.0, 0.4])
def test_a_corner_between_two_bends_is_no_outside_corner(monkeypatch, r, turned):
    """The corner of a plate at (0, 0), where walls bent outside it begin on both sides: round its edge three quarters are sheet, and only
    the bends know of two of them. A fillet there adds material."""
    t, clamp = 1.5, lambda v: min(v, 0.0)
    plate = [_flat([0, 0, s], [0, 0, z / 1000]) for s, z in ((1, 0.0), (-1, -t))]
    for f, z in zip(plate, (0.0, -t)):
        f.GetClosestPointOn = lambda x, y, _, z=z: (clamp(x), clamp(y), z / 1000)

    def bend(k: int, radius: float) -> Obj:
        """A quarter round about an axis r above the plate's edge; it goes out along k and ends at the corner."""
        def near(*p):
            a, q = math.atan2(max(p[k], 0.0), r / 1000 - p[2]), [0.0] * 3
            q[k], q[1 - k], q[2] = radius / 1000 * math.sin(a), clamp(p[1 - k]), (r - radius * math.cos(a)) / 1000
            return q

        return Obj(GetSurface=lambda: Obj(IsPlane=lambda: False), GetClosestPointOn=near)

    vertex = [Obj(GetPoint=lambda z=z: [0.0, 0.0, z / 1000]) for z in (0.0, -t)]
    ends = [Obj(Normal=n, GetSurface=lambda: Obj(IsPlane=lambda: True), GetEdges=lambda: [], GetBox=lambda: [0.0] * 6) for n in ([0, 1, 0], [1, 0, 0])]  # where the two bends stop
    edge = Obj(GetStartVertex=lambda: vertex[0], GetEndVertex=lambda: vertex[1], GetCurve=lambda: Obj(IsLine=lambda: True), GetTwoAdjacentFaces2=lambda: ends[::-1] if turned else ends)
    skins = [*plate, *(bend(k, x) for k in (0, 1) for x in (r, r + t))]
    monkeypatch.setattr(sm, "_skins", lambda body, thickness: skins)
    assert sm._free_corners(Obj(GetEdges=lambda: [edge]), t / 1000, []) == []
    del skins[2:]  # the plate alone: a corner like any other
    assert len(sm._free_corners(Obj(GetEdges=lambda: [edge]), t / 1000, [])) == 1


def test_area_lost_at_a_leaning_corner():
    corner = {"at": [0, 0, 0], "turn": 60.0, "sides": [("a", 10.0), ("b", 10.0)]}
    # radius 6 round a corner of 120 degrees: the kite to the centre, 6 x 6 tan(30), less a sixth of the circle
    assert sm._breakable([corner], 6.0, False)[1] == pytest.approx(36 * math.tan(math.radians(30)) - math.pi * 36 / 6)
    assert sm._breakable([corner], 6.0, True)[1] == pytest.approx(0.5 * 6 * 6 * math.sin(math.radians(120)))


def test_closed_corner_does_one_thing_at_a_time(monkeypatch):
    part = _tree(("Sheet-Metal1", "SheetMetal"), *SHEET)
    monkeypatch.setattr(com.SolidWorks, "active", lambda self, kind=None: part)
    with pytest.raises(SwError, match="Give one of break_radius and relief_diameter"):
        sm.closed_corner(break_radius=3, relief_diameter=6)
    with pytest.raises(SwError, match="Give faces"):
        sm.closed_corner()
    monkeypatch.setattr(sm.g, "bodies", lambda doc: [Obj(Name=n, IsSheetMetal=lambda: True) for n in ("Tray", "Lid")])
    with pytest.raises(SwError, match="which sheet metal body is meant, one at a time: Tray, Lid"):
        sm.closed_corner(relief_diameter=6)
    with pytest.raises(SwError, match="Give one of relief_square and relief_slot"):
        sm.closed_corner(relief_square=[8], relief_slot=[10, 6])


RELIEFS = Obj(swCornerCircularRelief=0, swCornerSquareRelief=1, swCornerObroundRelief=5, swFmCornerRelief=99, swCornerReliefBendType_TwoBend=0, swCornerReliefError_None=0)


def test_what_a_corner_relief_is_told_and_how_it_shows(monkeypatch):
    monkeypatch.setattr(SW, "_C", RELIEFS)
    told, called, wall = sm._relief_cut("round", [8])
    assert told == {"ReliefType": 0, "SlotWidth": 0.004} and called == "8 mm" and wall == (0, 4, 1)  # the radius
    told, called, wall = sm._relief_cut("square", [8])
    assert told == {"ReliefType": 1, "SlotLength": 0.008, "AddFilletedCorners": False} and called == "8 x 8 mm" and wall == (1, 8, 2)
    told, _, wall = sm._relief_cut("square", [8, 1])
    assert told["AddFilletedCorners"] and told["CornerFilletDiameter"] == pytest.approx(0.002) and wall == (1, 6, 2)  # the diameter
    told, called, wall = sm._relief_cut("slot", [10, 6])
    assert told == {"ReliefType": 5, "SlotLength": 0.01, "SlotWidth": 0.006} and called == "10 x 6 mm" and wall == (0, 3, 1)
    for shape, size, said in (("square", [8, 4], "nothing straight"), ("square", [8, 1, 1], "relief_square is"), ("square", [], "relief_square is"), ("slot", [6, 6], "relief_slot is"),
                              ("slot", [6], "relief_slot is"), ("slot", [6, -1], "larger than 0"), ("square", [math.nan], "larger than 0")):
        with pytest.raises(SwError, match=said):
            sm._relief_cut(shape, size)


def test_corner_reliefs_are_looked_for_in_the_blank(monkeypatch):
    """What SolidWorks cuts is read from the edge of the blank: the walls that were there before do not count for it."""
    corners = [Obj() for _ in range(4)]
    data = Obj(Initialize=lambda kind: True, SetBodyScope=lambda body: 0, CollectAllCorners=lambda kind: (0, corners))
    doc = Obj(FeatureManager=Obj(CreateDefinition=lambda kind: data, CreateFeature=lambda d: Obj(Name="Corner Relief1")))
    tray = Obj(Name="Tray")
    blank = {"walls": ([4.0], [100.0, 8.0]), "volume": 17638.238}  # a hole of 8 mm and a side of 8 are there already
    monkeypatch.setattr(SW, "_C", RELIEFS)
    monkeypatch.setattr(sm, "_all_or_nothing", lambda doc: sm.contextlib.nullcontext())
    monkeypatch.setattr(sm, "_sheet_of", lambda doc, body: None)
    monkeypatch.setattr(sm, "_sheet_size", lambda sheet: (1.5, 2.0))
    monkeypatch.setattr(sm, "_volume", lambda doc: 17638.238)
    monkeypatch.setattr(sm, "_body_faults", lambda doc: 0)
    monkeypatch.setattr(sm, "_body_with", lambda feat: tray)
    monkeypatch.setattr(sm, "_flat_of", lambda body: {"flat_size_mm": [137.64, 97.64]})
    monkeypatch.setattr(sm.g, "bodies", lambda doc: [tray])
    monkeypatch.setattr(sm.g, "feature_by_name", lambda doc, name: None)
    walls, meeting = iter(()), {"now": set()}
    monkeypatch.setattr(sm, "_blank_walls", lambda doc, body, t: next(walls))
    monkeypatch.setattr(sm, "_meeting_bends", lambda body: meeting["now"])
    monkeypatch.setattr(sm, "result", lambda doc, feat, what, hint: {"feature": feat.Name, "volume_mm3": blank["volume"]})

    walls, blank["volume"] = iter([blank["walls"], ([4.0], [100.0] + [8.0] * 9 + [5.34] * 8)]), 17351.879
    made = sm._relieve_corners(doc, tray, "square", [8])
    assert made["corners"] == 4 and made["removed_mm3"] == pytest.approx(286.359) and made["flat_size_mm"] == [137.64, 97.64]
    assert all(c.SlotLength == 0.008 and c.CenterOnBendLines and c.RatioToThickness is False for c in corners)
    # seven new sides of 8 where four corners have two each; a square that ends in the bends has ragged sides
    walls = iter([blank["walls"], ([4.0], [100.0] + [8.0] * 8)])
    with pytest.raises(SwError, match="did not make 4 square reliefs of 8 x 8 mm: it cut sides of 8 mm. The hole has to reach past both bends where they meet: give a larger square"):
        sm._relieve_corners(doc, tray, "square", [8])
    walls = iter([blank["walls"], ([4.0], [100.0, 8.0] + [3.9988, 0.2269] * 4)])
    with pytest.raises(SwError, match="it cut sides of 0.227, 3.999 mm"):
        sm._relieve_corners(doc, tray, "square", [4])
    walls = iter([blank["walls"], ([4.0] + [3.0] * 3, [100.0, 8.0])])
    with pytest.raises(SwError, match="4 slot reliefs of 10 x 6 mm: it cut holes of 6 mm.*larger slot"):
        sm._relieve_corners(doc, tray, "slot", [10, 6])
    # a slot whose far end is round in the blank, and whose near end lies within the bends
    walls, meeting["now"] = iter([blank["walls"], ([4.0] + [1.5] * 4, [100.0, 8.0])]), {(0.0465, 0.0, 0.0265)}
    with pytest.raises(SwError, match="slot reliefs of 6 x 3 mm are too small: the bends still touch"):
        sm._relieve_corners(doc, tray, "slot", [6, 3])


def test_corners_where_two_bends_touch(same):
    """The floor of a tray with a bend along x and one along z that meet in its corner, and a hole beside the first."""
    def edge(a, b, *faces):
        e = Obj(GetTwoAdjacentFaces2=lambda: list(faces), GetStartVertex=lambda: Obj(GetPoint=lambda: a), GetEndVertex=lambda: Obj(GetPoint=lambda: b))
        for f in faces:
            f.edges.append(e)

    floor = _flat([0, 1, 0], [0, 0, 0])
    along_x, along_z = _round([0, 0.002, 0.0265], [1, 0, 0], 0.002), _round([0.0465, 0.002, 0], [0, 0, 1], 0.002)
    hole = _round([0, 0, 0.0225], [0, 1, 0], 0.004)
    for f in (floor, along_x, along_z, hole):
        f.edges = []
        f.GetEdges = lambda f=f: f.edges
    corner = [0.0465, 0.0, 0.0265]
    edge([-0.0465, 0.0, 0.0265], corner, floor, along_x)
    edge(corner, [0.0465, 0.0, -0.0265], floor, along_z)
    edge([-0.0465, 0.0, 0.0265], [-0.0465, 0.0, 0.0265], floor, hole)
    body = Obj(GetFaces=lambda: [floor, along_x, along_z, hole])
    assert sm._meeting_bends(body) == {tuple(corner)}
    along_z.edges.clear()
    edge([0.0465, 0.0, 0.0225], [0.0465, 0.0, -0.0265], floor, along_z)  # cut back by a relief
    assert sm._meeting_bends(body) == set()


# ------------------------------------------------------------------------------------------ gussets and cross breaks


def _bent(angle: float, r: float = 2.0, t: float = 1.5, half: float = 50.0, wall: float = 40.0, hole: float | None = None, start: float = 3.0) -> Obj:
    """The faces of a sheet with one bend along x whose walls stand at `angle` degrees: from the line where the planes of
    their insides meet, y = z = 0, one runs along y and the other rises from there. `hole` is one of 4 mm radius in the
    middle of the first wall, this far from that line. All in mm here and in metres in the faces."""
    phi, mid = math.radians(angle), math.radians(angle / 2)
    along = [[0.0, 1.0, 0.0], [0.0, math.cos(phi), math.sin(phi)]]
    inward = [[0.0, 0.0, 1.0], [0.0, math.sin(phi), -math.cos(phi)]]
    centre = [0.0, r / math.sin(mid) * math.cos(mid), r / math.sin(mid) * math.sin(mid)]
    metres = lambda p: [c / 1000 for c in p]
    add = lambda p, k, d: [a + k * b for a, b in zip(p, d)]

    def flat(way: list[float], inside: list[float], out: bool, cut: float | None) -> Obj:
        at = add([0.0, 0.0, 0.0], -t, inside) if out else [0.0, 0.0, 0.0]

        def nearest(*p):
            x, d = max(-half, min(half, p[0] * 1000)), max(r / math.tan(mid), min(wall, 1000 * sm._dot(p, way)))
            if cut is not None and (off := math.hypot(x, d - cut)) < 4:
                x, d = (x, d) if off else (1.0, cut)
                x, d = x * 4 / math.hypot(x, d - cut), cut + (d - cut) * 4 / math.hypot(x, d - cut)
            return (*metres(add([x, at[1], at[2]], d, way)), 0, 0)

        return Obj(Normal=[-c for c in inside] if out else inside, GetSurface=lambda: Obj(IsPlane=lambda: True, IsCylinder=lambda: False), GetClosestPointOn=nearest,
                   GetBox=lambda: [*nearest(-1, 0, 0)[:3], *nearest(1, *metres(add([0, 0, 0], 1000, way))[1:])[:3]])

    def bend(radius: float) -> Obj:
        def nearest(*p):
            d = sm._unit([0.0, p[1] - centre[1] / 1000, p[2] - centre[2] / 1000])
            return (*add([max(-half, min(half, p[0] * 1000)) / 1000, centre[1] / 1000, centre[2] / 1000], radius / 1000, d), 0, 0)

        corner = lambda x: Obj(GetPoint=lambda: metres([x, r / math.tan(mid), 0.0]))
        rim = Obj(GetTwoAdjacentFaces2=lambda: [], GetStartVertex=lambda: corner(-half), GetEndVertex=lambda: corner(half))
        return Obj(GetSurface=lambda: Obj(IsPlane=lambda: False, IsCylinder=lambda: True, CylinderParams=(*metres([7.0, *centre[1:]]), 1.0, 0.0, 0.0, radius / 1000)),
                   GetClosestPointOn=nearest, GetEdges=lambda: [rim])

    inner, outer = [flat(w, n, False, hole if k == 0 else None) for k, (w, n) in enumerate(zip(along, inward))], [flat(w, n, True, None) for w, n in zip(along, inward)]
    bends = [bend(r), bend(r + t)]
    for walls, round_ in ((inner, bends[0]), (outer, bends[1])):
        for w in walls:
            w.GetEdges = lambda w=w, b=round_: [Obj(GetTwoAdjacentFaces2=lambda: [w, b])]
    return Obj(inner=inner, outer=outer, GetFaces=lambda: [*inner, *outer, *bends])


@pytest.fixture
def same(monkeypatch):
    monkeypatch.setattr(com.SolidWorks, "app", Obj(IsSame=lambda a, b: int(a is b)))


@pytest.mark.parametrize("angle", [40.0, 90.0, 120.0])
def test_the_inside_of_a_bend_from_either_side_of_the_sheet(same, angle):
    sheet = _bent(angle)
    for walls in (sheet.inner, sheet.outer):
        b = sm._inside_of(*walls, 0.0015)
        assert b.radius == pytest.approx(0.002) and math.degrees(b.angle) == pytest.approx(angle)
        assert b.at(0.0) == pytest.approx([0, 0, 0], abs=1e-12) and b.at(0.03) == pytest.approx([0.03, 0, 0], abs=1e-12)
        assert b.away[0] == pytest.approx([0, 1, 0], abs=1e-9) and b.away[1] == pytest.approx([0, math.cos(math.radians(angle)), math.sin(math.radians(angle))], abs=1e-9)
        assert sm._inner_faces(sheet, b, b.at(0.0))[1] == sheet.inner and len(sm._inner_faces(sheet, b, b.at(0.0))[0]) == 1
    with pytest.raises(SwError, match="do not meet at a bend"):
        sm._inside_of(sheet.inner[0], sheet.outer[1], 0.0015)
    # the round back of a gusset touches both walls too
    back = Obj(GetSurface=lambda: Obj(IsPlane=lambda: False, IsCylinder=lambda: True, CylinderParams=(0.03, 0.0, 0.009, 0.0, 0.7071, -0.7071, 0.006)))
    for w in sheet.inner:
        rest = w.GetEdges()
        w.GetEdges = lambda w=w, rest=rest: [Obj(GetTwoAdjacentFaces2=lambda: [back, w]), *rest]
    assert sm._inside_of(*sheet.inner, 0.0015).radius == pytest.approx(0.002)


def test_room_for_a_gusset(same):
    def fits(sheet, legs, width, x):
        b = sm._inside_of(*sheet.inner, 0.0015)
        sm._room_for(b, sm._inner_faces(sheet, b, b.at(x / 1000)), ["face@a", "face@b"], [v / 1000 for v in legs], width / 1000, x / 1000)

    plain, holed = _bent(90), _bent(90, hole=15)
    for legs, width, x in (([20, 15], 10, 0), ([40, 40], 100, 0), ([20, 15], 10, 45), ([20, 15], 10, -45)):
        fits(plain, legs, width, x)
    fits(holed, [10, 38], 8, 0)  # ends before the hole, which begins at 11
    fits(holed, [30, 10], 8, 9)  # beside it
    for sheet, legs, width, x, said in ((plain, [20, 15], 10, 46, r"does not fit at \[46.0, 0.0, 0.0\]: the bend ends there"), (plain, [20, 41], 10, 0, "needs 41 mm of flat wall from the corner on face@b"),
                                        (holed, [14, 10], 8, 0, "needs 14 mm of flat wall from the corner on face@a"), (holed, [30, 10], 8, 7, "a hole or another gusset"),
                                        (_bent(90, hole=17.3), [30, 10], 30, -9, "a hole or another gusset")):  # inside its outline, away from the edges
        with pytest.raises(SwError, match=said):
            fits(sheet, legs, width, x)


@pytest.fixture
def bracket(monkeypatch, same):
    """An angle of sheet, 100 along the bend, in which SolidWorks presses gussets."""
    made: list[str] = []
    sheet = _bent(90)
    body = Obj(Name="Angle", IsSheetMetal=lambda: True, GetFaces=sheet.GetFaces)
    faces = {"a": sheet.inner[0], "b": sheet.inner[1], "outside b": sheet.outer[1], "round": sheet.GetFaces()[4]}
    for f in faces.values():
        f.GetBody = lambda: body
    monkeypatch.setattr(com.SolidWorks, "active", lambda self, kind=None: Obj())
    monkeypatch.setattr(sm.g, "resolve", lambda doc, ref: Obj(kind="face", label=ref, obj=faces[ref]))
    monkeypatch.setattr(sm.g, "feature_by_name", lambda doc, name: Obj(Name=name))
    monkeypatch.setattr(sm, "_flat_patterns", lambda doc: ["Flat-Pattern1"])  # which keeps the outline of every gusset that was ever made
    monkeypatch.setattr(sm, "_sub_features", lambda fp: [Obj(Name=n, GetTypeName2=lambda t=t: t) for n, t in (
        ("Bend-Lines1", "ProfileFeature"), ("Flatten-<EdgeBend1>1", "UiBend"), *((f"{m.split()[0]}-Outline1", "ProfileFeature") for m in made))])
    monkeypatch.setattr(sm, "_sheet_of", lambda doc, body: None)
    monkeypatch.setattr(sm, "_sheet_size", lambda sheet: (1.5, 2.0))
    monkeypatch.setattr(sm, "_all_or_nothing", lambda doc: sm.contextlib.nullcontext())
    monkeypatch.setattr(sm, "_body_with", lambda feat: body)
    monkeypatch.setattr(sm, "_body_faults", lambda doc: 0)
    monkeypatch.setattr(sm, "result", lambda doc, feat, what: {"feature": feat.Name})
    monkeypatch.setattr(sm, "_flat_of", lambda body: {"flat_size_mm": [100, 80], "bends": 1})

    def press(doc, body, bend, legs, width, thickness, back, spot, offset, end):
        made.append(f"G{len(made) + 1} {back} at {1000 * spot:.1f}, {1000 * offset:.1f} from {end}")
        return made[-1]

    monkeypatch.setattr(sm, "_press_gusset", press)
    return made


def test_places_of_gussets_along_a_bend(bracket):
    out = sm.sheet_metal_gusset(["a", "b"], [20, 15], 10)
    assert out["features"] == ["G1 rounded at 0.0, 50.0 from vertex@-50.0,2.0,0.0"] and out["centers"] == [[0, 0, 0]] and out["flat_size_mm"] == [100, 80]
    out = sm.sheet_metal_gusset(["a", "b"], [12, 12], 8, at=[[30, 7, 7], [-20.5, 0, 0]], back="flat")  # in their order along the bend
    assert out["centers"] == [[-20.5, 0, 0], [30, 0, 0]] and out["feature"].startswith("G3 flat at 30.0, 80.0 from vertex@-50.0")


def test_gussets_that_no_sheet_can_take(bracket, monkeypatch):
    for given, said in ((dict(faces=["a", "round"]), "round is not a flat face"), (dict(faces=["a", "outside b"]), "do not meet at a bend"),
                        (dict(width=3), "two thicknesses narrower than the gusset, so width must be more than 3 mm"),
                        (dict(size=[20, 3.5]), "more than 3.500 mm along each wall"), (dict(at=[[0, 0, 0], [9, 0, 0]]), "less than the width of a gusset"), (dict(at=[[30]]), "in at are \\[x, y, z\\]"),
                        (dict(at=[[0, 0, 0], [48, 0, 0]]), "the bend ends there"), (dict(at=[[45, 0, 0]]), "flush with an end of the bend"), (dict(width=100), "flush with an end"), (dict(size=[20, 45]), "needs 45 mm of flat wall")):
        with pytest.raises(SwError, match=said):
            sm.sheet_metal_gusset(**dict(faces=["a", "b"], size=[20, 15], width=10) | given)
    assert not bracket  # nothing is made before all of them have room

    def stiff(body):
        raise SwError("The part does not flatten (error: Unknown).")

    monkeypatch.setattr(sm, "_flat_of", stiff)
    with pytest.raises(SwError, match="does not flatten with the gusset in it; keep it clear of the ends.* keeps G1-Outline1 under the flat pattern"):
        sm.sheet_metal_gusset(["a", "b"], [20, 15], 10)
    with pytest.raises(SwError, match="keeps G2-Outline1, G3-Outline1 under"):  # and not that of the first try once more
        sm.sheet_metal_gusset(["a", "b"], [20, 15], 10, at=[[-20, 0, 0], [20, 0, 0]])


def test_a_gusset_is_made_where_solidworks_counts_from_and_then_moved(monkeypatch, same):
    """SolidWorks counts from the edge at x = 5 of the gusset in the middle of the bend, and answers nothing where the new one does not fit."""
    asked: list[float] = []
    free: list[tuple[float, float]] = []
    bend = sm._inside_of(*_bent(90).inner, 0.0015)
    data = Obj(AccessSelections=lambda *_: True, ReleaseSelectionAccess=lambda: None, ReferencePoint=None, OffsetDistance=None)
    feat = Obj(Name="Gusset2", GetDefinition=lambda: data, ModifyDefinition=lambda d, doc, c: True, GetFaces=lambda: ["new"])

    def insert(use, offset, *_):
        asked.append(round(1000 * offset, 1))
        return feat if any(a + 6 <= 5 + 1000 * offset <= b - 6 for a, b in free) else None

    corner = lambda x: (x / 1000, [x / 1000, 0.002, 0.0])
    ends = lambda faces, along: [corner(1000 * (data.OffsetDistance - 0.050) + d) for d in (-6, 6)] if faces == ["new"] else [corner(x) for x in faces[0]]
    monkeypatch.setattr(SW, "_C", Obj(swSheetMetalGussetProfileDimType_ProfileDimensions=1, swSheetMetalRibGussetType_Flat=1, swSheetMetalRibGussetType_Rounded=0))
    monkeypatch.setattr(sm, "_inner_faces", lambda body, bend, near: (free, ["a", "b"]))
    monkeypatch.setattr(sm, "_ends_along", ends)
    monkeypatch.setattr(sm, "feature_error", lambda f: None)
    monkeypatch.setattr(sm.g, "bodies", lambda doc: [Obj(Name="Angle")])
    monkeypatch.setattr(sm.g, "Ref", lambda *_: Obj(select=lambda doc: None))
    monkeypatch.setattr(sm.g, "resolve", lambda doc, ref: Obj(obj=ref))
    monkeypatch.setattr(sm.g, "feature_by_name", lambda doc, name: feat)
    doc = Obj(ClearSelection2=lambda every: None, FeatureManager=Obj(InsertSheetMetalGussetFeature3=insert))
    press = lambda x: sm._press_gusset(doc, Obj(Name="Angle"), bend, [0.015, 0.015], 0.012, 0.0015, "rounded", x / 1000, (x + 50) / 1000, "vertex@-50,2,0")
    for lengths, x, want in (([(-50, -5), (5, 50)], -30, [20.0]), ([(-50, -5), (5, 50)], 30, [80.0, 22.5]), ([(-50, -5), (5, 16), (28, 50)], 40, [90.0, 22.5, 11.0, 45.0, 35.0])):
        free[:] = lengths
        asked.clear()
        assert press(x) == "Gusset2" and data.ReferencePoint == "vertex@-50,2,0" and data.OffsetDistance == pytest.approx((x + 50) / 1000)
        assert asked == want
    with pytest.raises(SwError, match=r"could not make a gusset of 15 x 15 mm, 12 wide, at \[-30.0, 0.0, 0.0\]; a rounded back has to be narrow for its depth"):
        monkeypatch.setattr(doc.FeatureManager, "InsertSheetMetalGussetFeature3", lambda *_: None)
        press(-30)


@pytest.fixture
def panel(monkeypatch):
    """A sheet on which SolidWorks makes cross breaks, the way it was seen to: always down, and with an error where a hole is under the lines."""
    made: list[Obj] = []
    body = Obj(IsSheetMetal=lambda: True)
    face = lambda n: Obj(kind="face", label=n, select=lambda doc, append: None, obj=Obj(GetSurface=lambda: Obj(IsPlane=lambda: n != "round"), GetBody=lambda: body))

    def insert(angle, radius):
        data = Obj(BreakAngle=angle, BreakRadius=radius, ReverseDirection=False, AccessSelections=lambda *_: True, ReleaseSelectionAccess=lambda: None)
        made.append(Obj(Name=f"Cross Break{len(made) + 1}", GetTypeName2=lambda: "CrossBreak", IsSuppressed=lambda: False, GetDefinition=lambda: data, ModifyDefinition=lambda d, doc, c: True))
        return made[-1]

    doc = Obj(ClearSelection2=lambda every: None, FeatureManager=Obj(InsertCrossBreak=insert))
    monkeypatch.setattr(com.SolidWorks, "active", lambda self, kind=None: doc)
    monkeypatch.setattr(sm, "_sheet_metal_feature", lambda doc: None)
    monkeypatch.setattr(sm, "_sheet_under", lambda doc, face: None)
    monkeypatch.setattr(sm, "_sheet_size", lambda sheet: (1.5, 2.0))
    monkeypatch.setattr(sm, "_all_or_nothing", lambda doc: sm.contextlib.nullcontext())
    monkeypatch.setattr(sm, "_crease_lines", lambda feat: [])
    monkeypatch.setattr(sm, "result", lambda doc, feat, what, hint: {"feature": feat.Name})
    monkeypatch.setattr(sm.g, "resolve", lambda doc, ref: face(ref))
    monkeypatch.setattr(sm.g, "iter_features", lambda doc: made)
    monkeypatch.setattr(sm.g, "feature_by_name", lambda doc, name: next(f for f in made if f.Name == name))
    return made


def test_cross_breaks_and_their_direction(panel, monkeypatch):
    out = sm.cross_break(["top", "side"], angle=3, direction="up")
    assert [(b["name"], b["angle"], b["radius"], b["direction"]) for b in out["cross_breaks"]] == [("Cross Break1", 3, 2, "up"), ("Cross Break2", 3, 2, "up")]
    assert sm.cross_break(["top"], angle=2, radius=0.5)["cross_breaks"][0] | {"name": ""} == {"name": "", "angle": 2, "radius": 0.5, "direction": "down", "lines": []}
    with pytest.raises(SwError, match="round is not a flat face"):
        sm.cross_break(["top", "round"], angle=3)
    monkeypatch.setattr(sm, "result", lambda doc, feat, what, hint: {"feature": feat.Name, "rebuild": "warning"})
    with pytest.raises(SwError, match="lines from corner to corner do not lie on top all the way"):
        sm.cross_break(["top"], angle=3)


def test_a_cross_break_is_picked_by_its_name():
    picked: list[str] = []
    doc = Obj(ClearSelection2=lambda every: picked.clear(), Extension=Obj(SelectByID2=lambda name, kind, *_: picked.append(f"{name} {kind}")))
    sm.g.pick_feature(doc, Obj(Name="Hem1", GetTypeName2=lambda: "Hem", Select2=lambda append, mark: not picked.append("Hem1")))
    assert picked == ["Hem1"]
    sm.g.pick_feature(doc, Obj(Name="Cross Break1", GetTypeName2=lambda: "CrossBreak", Select2=lambda append, mark: False))
    assert picked == ["Cross Break1 CROSSBREAK"]


# ------------------------------------------------------------------------------------------ coped and slanted members


def _ring(c, n, outer: float, inner: float, steps: int = 180) -> list:
    """The triangles of a tube's square end, mm in and metres out."""
    u, v = sm._in_plane(n)
    at = lambda r, k: [(a + r * (math.cos(2 * math.pi * k / steps) * p + math.sin(2 * math.pi * k / steps) * q)) / 1000 for a, p, q in zip(c, u, v)]  # noqa: E731
    out = []
    for k in range(steps):
        for t in ([at(outer, k), at(outer, k + 1), at(inner, k)], [at(inner, k), at(outer, k + 1), at(inner, k + 1)]):
            out.append((math.hypot(*sm._cross([b - a for a, b in zip(t[0], t[1])], [b - a for a, b in zip(t[0], t[2])])) / 2, t))
    return out


MAIN = tw._Wall([0.0, 0.0, 0.0], [1.0, 0.0, 0.0], 0.020)  # a tube of 40 mm along X
AREA = math.pi * (15**2 - 13**2) * 1e-6  # of a 30 x 2 tube


def test_cope_of_a_tube_on_a_tube():
    """30 x 2 on 40 x 2, 3 mm off its axis: what goes is each point's depth inside the big tube, by quadrature 2962.96 mm3."""
    down = [0.0, -1.0, 0.0]
    want = sum((20**2 - (3 + r * math.sin(p)) ** 2) ** 0.5 * r * (2 * math.pi / 400) * 0.25
               for r in (13 + 0.25 * (k + 0.5) for k in range(8)) for p in (2 * math.pi * (i + 0.5) / 400 for i in range(400)))
    assert want == pytest.approx(2962.96, abs=0.1)
    end = tw._shaped_end("Post", down, [0, 0, 0.003], AREA, _ring((0, 0, 3), down, 15, 13), MAIN, 0.0)  # drawn to the axis
    assert end.move is None and end.angle == pytest.approx(90) and end.lost * 1e9 == pytest.approx(want, rel=2e-3)
    for y in (0.05, -0.03):  # short of the axis, and past it: brought to the axis first
        end = tw._shaped_end("Post", down, [0, y, 0.003], AREA, _ring((0, y * 1000, 3), down, 15, 13), MAIN, 0.0)
        assert end.move == pytest.approx(y) and end.lost * 1e9 == pytest.approx(want, rel=2e-3)
    gapped = tw._shaped_end("Post", down, [0, 0, 0.003], AREA, _ring((0, 0, 3), down, 15, 13), MAIN, 0.001)
    assert gapped.lost > end.lost + AREA * 0.001  # a millimetre more, and a little for the slant of the big tube's sides
    with pytest.raises(SwError, match="reaches 21.000 mm from that member's axis, its radius is 20.000"):
        tw._shaped_end("Post", down, [0, 0, 0.006], AREA, _ring((0, 0, 6), down, 15, 13), MAIN, 0.0)
    with pytest.raises(SwError, match="runs along the member"):
        tw._shaped_end("Post", [1.0, 0.0, 0.0], [0, 0.05, 0], AREA, _ring((0, 50, 0), [1.0, 0, 0], 15, 13), MAIN, 0.0)


def test_slanted_end_of_a_brace():
    """A diagonal brace of 40 x 3 square tube on the top (y = 25) of a beam: the cut is 25 x sqrt(2) from where it was drawn to, along its axis."""
    n, top = sm._unit([-1.0, -1.0, 0.0]), tw._Wall([0.0, 0.025, 0.0], [0.0, 1.0, 0.0], 0.0)
    u, v = sm._unit([1.0, -1.0, 0.0]), [0.0, 0.0, 1.0]
    corner = lambda a, b: [(a * p + b * q) / 1000 for p, q in zip(u, v)]  # noqa: E731
    square = [(0.5, [corner(-20, -20), corner(20, -20), corner(20, 20)]), (0.5, [corner(-20, -20), corner(20, 20), corner(-20, 20)])]
    end = tw._shaped_end("Brace", n, [0.0, 0.0, 0.0], 444e-6, square, top, 0.0)
    assert end.move is None and end.angle == pytest.approx(45) and end.lost * 1e9 == pytest.approx(444 * 25 * 2**0.5)
    # stopping 60 mm short of the crossing: out by those, 20 for the slant and 1 more, and all that is past the wall goes again
    short = [(a, [[x - 0.06 * d for x, d in zip(p, n)] for p in t]) for a, t in square]
    end = tw._shaped_end("Brace", n, [-0.06 * d for d in n], 444e-6, short, top, 0.0)
    assert end.move * 1000 == pytest.approx(60 - 25 * 2**0.5 + 20 + 1) and end.lost * 1e9 == pytest.approx(444 * 21)
    assert tw._shaped_end("Brace", n, [0.0, 0.0, 0.0], 444e-6, square, top, 0.002).lost * 1e9 == pytest.approx(444 * 27 * 2**0.5)


def test_template_of_a_cope():
    strip, start = tw._cope_template(0.015, [0.0, -1.0, 0.0], [0.0, 0.0, 0.0], MAIN)
    assert start == pytest.approx([0.015, 0.020, 0.0])
    assert strip[-1][0] == pytest.approx(94.248, abs=1e-3) and len(strip) == 73
    back = [y for _, y in strip]
    assert max(back) == back[0] == back[36] == pytest.approx(6.7712, abs=1e-3) and min(back) == back[18] == 0  # 20 less sqrt(20^2 - 15^2)
    # at 60 degrees, from the sharp side round: (sqrt(R^2 - r^2 sin^2) + r cos cos 60) / sin 60, less its smallest value
    lean = [math.cos(math.radians(60)), -math.sin(math.radians(60)), 0.0]
    z = [(math.sqrt(400 - (15 * math.sin(a)) ** 2) + 7.5 * math.cos(a)) / math.sin(math.radians(60)) for a in (2 * math.pi * k / 72 for k in range(73))]
    for n in (lean, [-lean[0], lean[1], 0.0]):
        assert [y for _, y in tw._cope_template(0.015, n, [0.0, 0.0, 0.0], MAIN)[0]] == pytest.approx([x - min(z) for x in z], abs=1e-3)
    # a wall at 45 degrees: a sine of 15 mm either way, the sharp side cut back by all of it
    flat = tw._cope_template(0.015, sm._unit([-1.0, -1.0, 0.0]), [0.0, 0.0, 0.0], tw._Wall([0.0, 0.0, 0.0], [0.0, 1.0, 0.0], 0.0))[0]
    assert [flat[k][1] for k in (0, 18, 36)] == pytest.approx([30, 15, 0], abs=1e-3)
    with pytest.raises(SwError, match="wider than the member"):
        tw._cope_template(0.025, [0.0, -1.0, 0.0], [0.0, 0.0, 0.0], MAIN)


def test_a_square_tube_is_not_taken_for_a_round_one(monkeypatch):
    side = lambda w: Obj(GetSurface=lambda: Obj(IsCylinder=lambda: True, CylinderParams=[*w.at, *w.along, w.radius]))  # noqa: E731
    body = Obj(GetFaces=lambda: [side(MAIN), side(MAIN._replace(radius=0.018))])
    monkeypatch.setattr(tw, "_span", lambda body, along: (-0.02, 0.02))
    assert tw._round_member(body) == MAIN and tw._round_member(body, [1.0, 0.0, 0.0]) == MAIN and tw._round_member(body, [0.0, 1.0, 0.0]) is None
    rounded_corner = MAIN._replace(at=[0.0, 0.015, 0.015], radius=0.005)
    assert tw._round_member(Obj(GetFaces=lambda: [side(rounded_corner)])) is None


@pytest.fixture
def frame(monkeypatch):
    """A chord and two braces, each drawn by itself: its feature has its body's name, and a body that is cut goes by the cut (measured)."""
    part = Obj(tree=[], wide=None, faults=0)

    def feature(name: str, kind: str, body: Obj | None = None, takes: float = 0.0) -> Obj:
        f = Obj(Name=name, kind=kind, GetTypeName2=lambda: kind, body=body, takes=takes, was=body and body.Name)
        f.GetID, f.Select2 = lambda: id(f), lambda *_: setattr(part, "picked", f)
        part.tree.append(f)
        return f

    def cut(flip, _a, _b, _c, bodies):
        takes = 5e-6 if bodies[0].Name == part.wide else 0.9e-6
        f = feature(f"SurfaceCut{len(part.tree)}", "SurfCut", bodies[0], takes)
        f.body.size, f.body.Name = f.body.size - takes, f.Name
        return f, 0

    def delete(options):
        part.tree.remove(f := part.picked)
        if f.kind == "WeldMemberFeat":
            part.bodies.remove(f.body)
        elif f.kind == "SurfCut":
            f.body.size, f.body.Name = f.body.size + f.takes, f.was

    part.bodies = [Obj(Name=n, size=35e-6, GetBodyBox=lambda: [0.0] * 6) for n in ("Chord", "A", "B")]
    for b in part.bodies:
        b.GetMassProperties = lambda density, b=b: [0.0, 0.0, 0.0, b.size]
        feature(f"Line of {b.Name}", "3DProfileFeature")
        feature(b.Name, "WeldMemberFeat", b)
    part.feature, part.look = feature, lambda: ([(f.Name, f.kind) for f in part.tree], [(b.Name, b.size) for b in part.bodies])
    part.SketchManager, part.FeatureManager, part.Extension = Obj(ActiveSketch=None), Obj(InsertCutSurface=cut, UpdateFeatureTree=lambda: None), Obj(DeleteSelection2=delete)
    part.ClearSelection2 = part.BlankRefGeom = lambda *_: None
    part.FeatureByPositionReverse = lambda i: part.tree[-1 - i]
    monkeypatch.setattr(SW, "_C", Obj(swDelete_Absorbed=1))
    for name, new in {"rebuild": lambda self, doc: True, "active": lambda self, kind=None: part}.items():
        monkeypatch.setattr(com.SolidWorks, name, new)
    for name, new in {"bodies": lambda doc, hidden=False: list(part.bodies), "iter_features": lambda doc: iter(list(part.tree)),
                      "feature_by_name": lambda doc, name: next((f for f in part.tree if f.Name == name), None),
                      "resolve": lambda doc, ref: Obj(obj=next(b for b in part.bodies if b.Name == ref.removeprefix("body:")))}.items():
        monkeypatch.setattr(tw.g, name, new)
    wall = tw._Wall([0.0] * 3, [1.0, 0.0, 0.0], 0.0)
    for name, new in {"_member_lengths": lambda doc: {}, "_flat_ends": lambda *_: [], "_member_axis": lambda *_: [0.0, 1.0, 0.0], "_dispatch_array": lambda x: x, "_cut_list": lambda doc: [],
                      "_plan_shape": lambda name, *_: tw._End(name, [0.0, -1.0, 0.0], [0.0] * 3, wall, None, 45.0, 0.9e-6, 0.0), "_round_member": lambda *_: MAIN,
                      "_cope_template": lambda *_: ([(0.0, 0.0)], [0.0] * 3), "_cutter": lambda *_: feature(f"Plane{len(part.tree)}", "RefPlane").Name,
                      "_body_faults": lambda doc: part.faults * any(f.kind == "SurfCut" for f in part.tree)}.items():
        monkeypatch.setattr(tw, name, new)
    return part


@pytest.mark.parametrize("wrong", ["second member", "body check", "template"])
def test_a_refused_cope_takes_no_member_with_it(frame, monkeypatch, wrong):
    """The first member's feature had got another name by then, so that its body can have the old one, and went as if the call had made it."""
    was = frame.look()

    def locked(*_):
        raise SwError("cope.csv is open in another program.")

    monkeypatch.setattr(tw, "_write_csv", locked)
    frame.wide, frame.faults = "B" if wrong == "second member" else None, 2 if wrong == "body check" else 0
    with pytest.raises(SwError, match="could not cut the end of B|finds 2 faults|is open in another"):
        tw._end_trim(frame, ["A", "B"] if wrong == "second member" else ["A"], ["Chord"], 0.0, "cope.csv" if wrong == "template" else None)
    assert frame.look() == was


def test_a_roll_back_goes_by_ids_and_gives_names_back(frame):
    was = frame.look()
    with pytest.raises(SwError, match="^no good$"):
        with sm._all_or_nothing(frame):
            frame.tree[3].Name = "A drawn"
            frame.feature("A", "RefPlane")
            raise SwError("no good")
    assert frame.look() == was


def test_what_a_cope_renames_is_told(frame):
    drill = frame.feature("Cut-Extrude1", "Cut", frame.bodies[2])
    frame.bodies[2].Name = drill.Name
    a, b = tw._end_trim(frame, ["A", "Cut-Extrude1"], ["Chord"])["members"]
    assert a["feature_renamed"] == {"A": "A drawn"} and "renamed" not in a
    assert "feature_renamed" not in b and drill.Name == "Cut-Extrude1" and [x.Name for x in frame.bodies] == ["Chord", "A", b["renamed"]]


def test_gap_and_template_belong_to_end_trims():
    for given in ({"gap": 1}, {"template": "cope.csv"}):
        with pytest.raises(SwError, match="are for corner='end'"):
            tw.trim_members(members=["body:A"], to=["body:B"], **given)
