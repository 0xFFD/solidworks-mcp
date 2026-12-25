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
