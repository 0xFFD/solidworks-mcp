"""Draft, parting lines, tank volumes, curves and surfaces without SolidWorks: the geometry behind them, and what is refused."""

import contextlib
import math
from types import SimpleNamespace as NS

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest

from solidworks_mcp import geometry, registry
from solidworks_mcp import tools_features as tf
from solidworks_mcp import tools_surface as ts
from solidworks_mcp.config import Settings
from solidworks_mcp.errors import SwError


@pytest.fixture
def sw(monkeypatch):
    """Stand-ins without interfaces: a cast gives back the object, and it has an interface when it names it in `has`."""
    consts = {n: i for i, n in enumerate(("swComponentSuppressed", "SWBODYINTERSECT", "SWBODYCUT", "swRefPlaneReferenceConstraint_Perpendicular",
                                          "swRefPlaneReferenceConstraint_Coincident"))}
    monkeypatch.setattr(ts.SW, "cast", lambda obj, iface: obj, raising=False)
    monkeypatch.setattr(ts.SW, "try_cast", lambda obj, iface: obj if iface in getattr(obj, "has", ()) else None, raising=False)
    monkeypatch.setattr(ts.SW, "_C", NS(**consts))
    return monkeypatch


UP = [0.0, 1.0, 0.0]


@pytest.mark.parametrize("slope, up, down, side", [
    (1.0, True, False, "+"), (-1.0, False, True, "-"), (0.0, True, True, "0"),
    (0.0, True, False, "+"),  # a step wall: no draft, but only one half reaches it
    (0.0, False, False, "x"), (1.0, False, True, "x"),  # faces up under a roof: free below only through the material
    (-0.01, True, False, "x"),  # leans over by 0.6 degrees, though the short wall lets the ray by
])
def test_which_half_forms_a_spot(slope, up, down, side):
    assert ts._side(slope, up, down) == side


@pytest.mark.parametrize("sides, walls, half", [({"0"}, "-", "-"), ({"0"}, "+", "+"), ({"+", "0"}, "-", "+"), ({"-", "0"}, "+", "-")])
def test_walls_either_half_could_form(sides, walls, half):
    assert ts._half(sides, walls) == half


def test_triangles_are_cut_to_size_and_keep_their_area():
    tri = [[0.0, 0.0, 0.0], [0.06, 0.0, 0.0], [0.0, 0.04, 0.0]]
    size = ts._spot_size([tri])
    pieces = list(ts._pieces(tri, size))
    assert ts._SPOTS / 2 < len(pieces) < ts._SPOTS * 2
    assert sum(map(ts._area, pieces)) == pytest.approx(0.0012)
    assert max(math.dist(p[i], p[i - 1]) for p in pieces for i in range(3)) <= size


def test_the_draft_report_lists_faces_by_what_is_wrong():
    up, flat = [0.0, 1.0, 0.0], [1.0, 0.0, 0.0]
    lean = lambda deg: [math.cos(math.radians(deg)), math.sin(math.radians(deg)), 0.0]
    spot = lambda face, normal, area: ts.Spot(face, [face / 1000, 0.0, 0.0], normal, area * 1e-6)
    spots = [spot(0, up, 100), spot(1, flat, 50), spot(2, lean(0.5), 40), spot(3, up, 30), spot(3, up, 10),
             spot(4, lean(80), 99), spot(4, lean(0.2), 1),  # a fillet
             spot(5, up, 5), spot(5, [0.0, -1.0, 0.0], 5)]
    sides = ["+", "0", "+", "x", "+", "+", "+", "+", "-"]
    out = ts._draft_report(spots, sides, [ts._dot(s.normal, up) for s in spots], 1.0)
    assert not out["ok"]
    assert out["undercuts"] == [{"face": "face@3,0,0", "area_mm2": 30.0}]
    assert out["no_draft"] == [{"face": "face@1,0,0", "area_mm2": 50.0}]
    assert out["low_draft"] == [{"face": "face@2,0,0", "area_mm2": 40.0, "draft_deg": 0.5}]
    assert out["both_halves"] == [{"face": "face@5,0,0", "area_mm2": 10.0}]
    assert out["minor_low_draft_mm2"] == 1  # the 1 % of the fillet, which is not a fault
    clean = ts._draft_report(spots[:1], sides[:1], [1.0], 1.0)
    assert clean["ok"] and "minor_low_draft_mm2" not in clean


def test_parting_edges_are_chained_into_loops():
    a, b, c, d = (0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)
    e, f, h = (5, 5, 0), (6, 5, 0), (5, 6, 0)
    loops = ts._loops([(a, b), (c, d), None, (f, e), (c, b), (a, d), (e, h), (h, f)])
    assert sorted(map(sorted, loops)) == [[0, 1, 4, 5], [2], [3, 6, 7]]
    first = next(x for x in loops if 0 in x)
    assert first in ([0, 4, 1, 5], [0, 5, 1, 4])  # in the order they are walked
    for broken in ([(a, b), (b, c)], [(a, b), (b, c), (c, a), (a, e), (e, f), (f, a)]):  # open, and two loops that share a corner
        with pytest.raises(SwError, match="simple closed loops"):
            ts._loops(broken)


def test_a_tank_is_full_at_its_lowest_opening():
    tank = lambda opening: lambda h: h * 100 if h <= opening else 0.0
    assert ts._outlet(tank(0.0123), 0.0, 0.03) == (0.0123, True)  # exactly, not a hair below it
    assert ts._outlet(tank(1 / 81), 0.0, 0.03)[0] == pytest.approx(1 / 81, abs=1e-6)
    assert ts._outlet(tank(1.0), 0.0, 0.03)[0] == pytest.approx(0.03)
    two = lambda h: tank(0.01)(h) + (h * 400 if h <= 0.02 else 0.0)  # a small room that opens lower does not decide
    assert ts._outlet(two, 0.0, 0.03)[0] == 0.02


def test_openings_between_the_even_steps_are_found_where_the_shape_turns(monkeypatch):
    room = lambda area, floor, rim: lambda h: area * (h - floor) if floor < h <= rim + 1e-12 else 0.0
    tray, cup = room(0.04, 0.003, 0.02), room(1e-4, 0.5, 0.53)  # in a rack 600 mm high: the first step is at 25
    assert ts._outlet(tray, 0.0, 0.6, [0.0, 0.003, 0.02, 0.6]) == (0.02, True)
    asked = []
    both = lambda h: asked.append(h) or tray(h) + cup(h)
    assert ts._outlet(both, 0.0, 0.6, [0.003, 0.02, 0.5, 0.53], 0.05) == (0.02, True)
    n = len(asked)  # what cannot hold more than is known already is not tried
    assert ts._outlet(both, 0.0, 0.6, [*(k / 1e4 for k in range(100, 200)), 0.02, *(0.3 + k / 1e4 for k in range(500))], 0.05) == (0.02, True) and len(asked) < n + 80
    odd = room(0.01, 0.0, 0.0621)  # 62.1 mm, and not at any height that is known
    assert ts._outlet(lambda h: odd(h) + room(0.009, 0.06, 0.125)(h), 0.0, 0.6, [0.0621], 0.05) == (0.0621, True)
    monkeypatch.setattr(ts, "_TRIES", 3)
    assert ts._outlet(lambda h: 0.0, 0.0, 0.6, [k / 1000 for k in range(1, 600)])[1] is False


class Piece:
    """A box-shaped piece of liquid: area, floor, top."""

    def __init__(self, area, low, high):
        self.area, self.low, self.high = area, low, high

    def GetMassProperties(self, density):
        return [0.0, (self.low + self.high) / 2, 0.0, self.area * (self.high - self.low)]

    def GetExtremePoint(self, x, y, z):
        return True, 0.0, self.high if y > 0 else self.low, 0.0


@pytest.fixture
def tank(sw):
    """cavity_volume on rooms given as (area m2, floor m, rim m), a rim above the top for a closed one."""

    def run(*rooms, top, turns=None, whole=True, **args):
        class Inside(ts._Inside):
            def __init__(self, bodies, up):
                self.low, self.high, self.area, self.whole = 0.0, top, 0.05, whole
                self.turns = [h for r in rooms for h in r[1:]] if turns is None else turns

            def parts(self, height, space=None):
                here = [r for r in (rooms if space is None else space) if r[1] < height]
                closed = [r for r in here if height <= r[2] + 1e-12]
                return sorted((Piece(a, low, min(height, top)) for a, low, _ in closed), key=ts._volume_in, reverse=True), [r for r in here if r not in closed]

        sw.setattr(ts.SW, "active", lambda kind=None: None, raising=False)
        sw.setattr(ts, "doc_kind", lambda doc: "part")
        sw.setattr(ts, "_tank_bodies", lambda doc, bodies: ["wall"])
        sw.setattr(ts, "_Inside", Inside)
        return ts.cavity_volume(**args)

    return run


TRAY, CUP = (0.04, 0.003, 0.02), (1e-4, 0.5, 0.53)


def test_what_a_tank_holds_and_what_it_loses(tank):
    out = tank(TRAY, top=0.6)
    assert (out["volume_mm3"], out["level_mm"]) == (680000, 20) and out["note"].startswith("Filled to the height at which it holds most") and "not counted" not in out["note"]
    assert tank(TRAY, CUP, top=0.6)["volume_mm3"] == 680000
    note = "680000.0 mm3 up to 20 mm, where it runs out"
    assert note in tank(TRAY, CUP, top=0.6, level=530)["note"]
    with pytest.raises(SwError, match=note):
        tank(TRAY, top=0.6, level=25)
    bays = (0.001, 0.0, 0.04), (0.002, 0.0, 0.1)  # the smaller one runs over lower down
    out = tank(*bays, top=0.11)
    assert (out["volume_mm3"], out["level_mm"]) == (200000, 100)
    assert "holds most" in out["note"] and "not counted: it holds 40000.0 mm3 up to 40 mm" in out["note"]
    assert tank(*bays, top=0.11, level=100)["note"] in out["note"]
    assert "note" not in tank(*bays, top=0.11, level=30)
    assert "not counted" not in tank((0.04, 0.0, 0.1), (1e-6, 0.0, 0.05), top=0.11)["note"]  # the socket of a screw
    out = tank((0.01, 0.002, 1.0), top=0.05)
    assert out["volume_mm3"] == 480000 and out["note"] == "Closed all round, so filled completely."


def test_a_tank_whose_rim_can_be_anywhere_says_how_closely_it_was_looked_at(tank):
    assert "looked for every 25 mm" in tank(TRAY, CUP, top=0.6, whole=False)["note"]
    with pytest.raises(SwError, match="closed off at any height.*looked for every 25 mm"):
        tank(TRAY, top=0.6, turns=[], whole=False)
    with pytest.raises(SwError, match="with this direction up.$"):
        tank(top=0.6)


def test_heights_where_a_shape_turns(sw):
    line = NS(IsCircle=lambda: False, IsLine=lambda: True)
    edge = lambda curve, a=0.0, b=1.0, closed=True, on=lambda t: t: NS(  # on: where the curve has what the edge calls t
        GetCurve=lambda: curve, GetStartVertex=lambda: None if closed else 1, GetCurveParams3=lambda: NS(UMinValue=a, UMaxValue=b),
        Evaluate2=lambda t, n: curve.Evaluate2(on(t), n))
    circle = NS(IsCircle=lambda: True, CircleParams=(0.0, 0.05, 0.0, 1.0, 0.0, 0.0, 0.004))  # a bore in an upright wall
    flat = NS(IsCircle=lambda: True, CircleParams=(0.0, 0.07, 0.0, 0.0, 1.0, 0.0, 0.004))
    saddle = NS(IsCircle=lambda: False, IsLine=lambda: False, Evaluate2=lambda t, n: (0.0, 0.02 + 0.006 * math.sin(2 * math.pi * t + 0.4), 0.0, 0.0))
    arch = NS(IsCircle=lambda: False, IsLine=lambda: False, Evaluate2=lambda t, n: (t, 0.03 + 0.01 * t - 0.02 * t * t if 0 <= t <= 1 else 9.0, 0.0, 0.0))
    kinds = ("Plane", "Cone", "Cylinder", "Sphere", "Torus")
    face = lambda kind, prm=(): NS(GetSurface=lambda: NS(**{f"Is{k}": lambda k=k: k == kind for k in kinds}, **{f"{kind}Params": prm}))
    body = lambda high, edges=(), faces=(), corners=(), n=1: NS(
        GetEdgeCount=lambda: n, GetEdges=lambda: edges, GetFaces=lambda: faces, GetVertices=lambda: [NS(GetPoint=lambda p=p: p) for p in corners],
        GetBodyBox=lambda: (0, 0, 0, high, high, high), GetExtremePoint=lambda x, y, z: (True, 0.0, high, 0.0))
    turns = lambda *bodies: (lambda out: (sorted({round(h, 9) for h in out[0]}), out[1]))(ts._turns_of(list(bodies), UP))
    assert turns(body(0.1, [NS(GetCurve=lambda c=c: c) for c in (circle, flat, line)], corners=[(0.0, 0.01, 0.0)])) == ([0.01, 0.046, 0.054, 0.07, 0.1], True)
    assert turns(body(0.1, [edge(saddle)])) == ([0.014, 0.026, 0.1], True)
    # an open edge, and one that runs against its curve: its parameters come with the other sign
    for a, b, on in ((0.0, 1.0, lambda t: t), (-1.0, 0.0, lambda t: -t)):
        assert turns(body(0.1, [edge(arch, a, b, False, on)])) == ([0.03125, 0.1], True)
    # half a circle that runs against its curve, which has the same ends as the other half, and one that is counted from another start
    round_ = NS(IsCircle=lambda: False, IsLine=lambda: False, Evaluate2=lambda t, n: (0.01 * math.cos(t), 0.05 + 0.01 * math.sin(t), 0.0, 0.0))
    for a, b, on, top in ((0.0, math.pi, lambda t: t, 0.06), (0.0, math.pi, lambda t: -t, 0.04), (1.5 * math.pi, 2.5 * math.pi, lambda t: t - math.pi / 2, 0.04)):
        assert turns(body(0.1, [edge(round_, a, b, False, on)])) == ([top, 0.1], True)
    faces = [face("Plane"), face("Cylinder", (0.0, 0.05, 0.0, 1.0, 0.0, 0.0, 0.004)), face("Cylinder", (0.0, 0.05, 0.0, 0.0, 1.0, 0.0, 0.03)),
             face("Torus", (0.0, 0.08, 0.0, 0.0, 1.0, 0.0, 0.02, 0.003)), face("Sphere", (0.0, 0.03, 0.0, 0.001))]
    assert turns(body(0.1, faces=faces)) == ([0.029, 0.031, 0.046, 0.054, 0.077, 0.083, 0.1], True)
    assert turns(body(0.1, faces=[face("Spline")])) == ([0.1], False)
    # too many edges: the largest bodies first, and the others are told of
    many = ts._EDGES - 1
    assert turns(body(0.02, corners=[(0.0, 0.01, 0.0)], n=2), body(0.1, corners=[(0.0, 0.05, 0.0)], n=many)) == ([0.02, 0.05, 0.1], False)


IDENTITY = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)


def placed(turn, shift):
    return NS(ArrayData=[*turn, *shift, 1.0, 0.0, 0.0, 0.0])


def test_the_bodies_of_an_assembled_tank(sw):
    """As assembled, with what is lightweight and without what is hidden, by itself or with its sub-assembly."""

    class Body:
        def __init__(self, name, visible=True, put=None):
            self.name, self.Visible, self.put = name, visible, put

        def Copy2(self, for_display):
            return Body(self.name)

        def ApplyTransform(self, where):
            self.put = where
            return True

    def comp(name, *bodies, hidden=False, state=2):
        return NS(Name2=name, GetSuppression2=lambda: state, IsHidden=lambda suppressed: hidden or suppressed and state == 1, GetBodies2=lambda kind: bodies,
                  Transform2="exploded", GetSpecificTransform=lambda collapsed: "assembled" if collapsed else "exploded")

    parts = [comp("Cover-1/Lid-1", Body("lid")), comp("Tank-1", Body("tank"), Body("tool", visible=False)), comp("Baffle-1", Body("baffle"), state=1),
             comp("Cover-1", hidden=True), comp("Pump-1", Body("pump"), state=0)]
    sw.setattr(ts, "doc_kind", lambda doc: "assembly")
    sw.setattr(geometry, "components", lambda doc: parts)
    assert [(b.name, b.put) for b in ts._tank_bodies(None, None)] == [("tank", "assembled"), ("baffle", "assembled")]


@pytest.mark.parametrize("turn, shift, up", [
    (IDENTITY, (0.0, 0.1, 0.0), UP), ((0.0, 0.0, 1.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0), (0.1, 0.0, 0.0), [1.0, 0.0, 0.0])])  # raised; on its side
def test_a_level_given_as_the_face_of_a_component(sw, turn, shift, up):
    face = NS(Normal=(0.0, 1.0, 0.0), GetSurface=lambda: NS(IsPlane=lambda: True), GetClosestPointOn=lambda x, y, z: (x, 0.005, z, 0.0, 0.0))
    comp = NS(Name2="Baffle-1", Transform2=placed(turn, (9.0, 9.0, 9.0)), GetSpecificTransform=lambda collapsed: placed(turn, shift))
    sw.setattr(geometry, "find_component", lambda doc, name: comp)
    sw.setattr(geometry, "resolve", lambda doc, ref: geometry.Ref(face, "face", ref))
    height, way = ts._surface_at(None, "face@Baffle-1/0,105,0", up)
    assert height == pytest.approx(0.105) and way == pytest.approx(up)


def test_directions_by_letter():
    assert ts._axis("Y") == [0.0, 1.0, 0.0] and ts._axis("-z") == [0.0, 0.0, -1.0] and ts._axis("+x") == [1.0, 0.0, 0.0]
    assert ts._axis("plane:Top") is None


def test_points_of_a_curve_from_a_file(tmp_path):
    registry.configure(Settings(workspace=tmp_path, audit_enabled=False))
    f = tmp_path / "route.txt"
    f.write_text("X;Y;Z\n0; 0; 0\n\n# bend\n10.5\t0 -2\n1,2,3,\n0mm 0mm 5mm\n", encoding="utf-8-sig")
    assert ts._points_from("route.txt") == [[0, 0, 0], [10.5, 0, -2], [1, 2, 3], [0, 0, 5]]
    f.write_text("0 0 0\n1 2\n")
    with pytest.raises(SwError, match="Line 2 of route.txt has 2 numbers"):
        ts._points_from("route.txt")
    f.write_text("0 0 0\nend of list\n")
    with pytest.raises(SwError, match="Line 2 of route.txt is not x, y, z"):
        ts._points_from("route.txt")


@pytest.mark.parametrize("args, says", [
    ({"kind": "points"}, "points or a file"),
    ({"kind": "points", "points": [[0, 0, 0]]}, "at least two"),
    ({"kind": "points", "points": [[0, 0], [1, 1]]}, r"\[x, y, z\]"),
    ({"kind": "points", "points": [[0, 0, 0], [1, 0, 0], [1, 0, 0]]}, "Points 2 and 3 are the same"),
    ({"kind": "points", "points": [[0, 0, 0], [0, 0, 0], [1, 0, 0]]}, "Points 1 and 2 are the same"),
    ({"kind": "points", "points": [[0, 0, 0], [1, 0, 0]], "sketch": "Sketch1"}, "sketch does not apply"),
    ({"kind": "projected", "sketch": "Sketch1"}, "faces the sketch lands on"),
    ({"kind": "projected", "refs": ["Sketch1", "Sketch2"]}, "one second sketch"),
    ({"kind": "composite", "refs": ["edge@0,0,0"]}, "two or more"),
    ({"kind": "composite", "refs": ["a", "b"], "reverse": True}, "reverse does not apply"),
])
def test_curve_refuses_what_does_not_fit(args, says):
    with pytest.raises(SwError, match=says):
        ts.curve(**args)


@pytest.mark.parametrize("args, says", [
    ({"parting": "auto", "parting_surface": "body:S"}, "not both"),
    ({"walls": "core"}, "walls goes with parting='auto'"),
])
def test_mould_split_refuses_what_does_not_go_together(args, says):
    with pytest.raises(SwError, match=says):
        tf.mould_split(parting_plane="plane:Top", **args)


@pytest.mark.parametrize("args, says", [
    ({"kind": "loft", "edges": ["edge@0,0,0"]}, "edges does not apply"),
    ({"kind": "extend", "path": "Sketch1"}, "path does not apply"),
    ({"kind": "extrude", "distance": 25}, "distance does not apply to kind='extrude'.*give its length as depth"),
    ({"kind": "offset", "faces": ["face@0,0,0"], "depth": 2}, "depth does not apply.*give its length as distance"),
    ({"kind": "revolve", "depth": 5}, "which takes sketch, angle, axis, reverse; leave it out"),
    ({"kind": "extrude", "angle": 90}, "angle does not apply"), ({"kind": "extrude", "axis": "axis:A"}, "axis does not apply"),
    ({"kind": "extrude", "faces": ["face@0,0,0"]}, "faces does not apply"), ({"kind": "extrude", "profiles": ["a"]}, "profiles does not apply"),
    ({"kind": "sweep", "sketch": "Sketch1", "path": "b"}, "sketch does not apply"), ({"kind": "offset", "closed": True}, "closed does not apply"),
    ({"kind": "planar", "reverse": True}, "reverse does not apply"), ({"kind": "extend", "reverse": True}, "reverse does not apply"),
    ({"kind": "extrude", "start": "normal"}, "ends of kind='loft'"),
    ({"kind": "extend", "edges": ["edge@0,0,0"]}, "distance in mm above 0"),
    ({"kind": "extend", "edges": ["edge@0,0,0"], "distance": 5, "direction": "normal"}, "'tangent' or 'curved'"),
    ({"kind": "ruled", "distance": 5}, "needs edges"),
    ({"kind": "boundary", "profiles": ["a"]}, "two or more curves"),
    ({"kind": "boundary", "profiles": ["a", "b"], "profiles2": ["c"]}, "two or more curves"),
    ({"kind": "sweep", "profiles": ["a"]}, "one profile and a path"),
    ({"kind": "untrim"}, "needs the surface body"), ({"kind": "untrim", "body": "body:S", "edges": ["edge@0,0,0"]}, "and not both"),
])
def test_surface_refuses_what_does_not_fit_the_kind(args, says, monkeypatch):
    monkeypatch.setattr(tf.SW, "active", lambda kind=None: None, raising=False)
    with pytest.raises(SwError, match=says):
        tf.surface(**args)


@pytest.mark.parametrize("args", [
    {"kind": "extend", "edges": ["e"], "distance": 5, "depth": 10, "angle": 360, "reverse": False, "sketch": ""}, {"kind": "ruled", "edges": ["e"], "distance": 5, "reverse": True},
    {"kind": "boundary", "profiles": ["a", "b"], "profiles2": ["c", "d"]}, {"kind": "sweep", "profiles": ["a"], "path": "b"}, {"kind": "untrim", "body": "body:S"},
    {"kind": "untrim", "edges": ["edge@1,0,0"]}])
def test_surface_passes_on_what_the_kind_takes(args, monkeypatch):
    monkeypatch.setattr(tf.SW, "active", lambda kind=None: None, raising=False)
    got = {}
    monkeypatch.setattr(ts, "more_surface", lambda doc, kind, profiles, distance, reverse, edges, body, path, profiles2, direction: got.update(locals()))
    tf.surface(**args)
    assert {k: got[k] for k, v in args.items() if k in got and v} == {k: v for k, v in args.items() if k not in ("depth", "angle") and v}


def on_a_ball(k, n=3000, r=0.02):
    """The k-th of n points spread evenly over a sphere, as a direction."""
    y, a = 1 - 2 * (k + 0.5) / n, k * math.pi * (3 - math.sqrt(5))
    return [math.sqrt(1 - y * y) * math.cos(a), y, math.sqrt(1 - y * y) * math.sin(a)]


@pytest.mark.parametrize("plane, caught", [(0.0, []), (0.01, ["core"]), (-0.01, ["cavity"])])
def test_a_mould_locks_round_a_ball_unless_it_is_parted_at_its_middle(sw, plane, caught):
    r = 0.02
    wall = lambda upper: [ts.Spot(0, [r * c for c in d], [-c for c in d], 1e-6) for d in map(on_a_ball, range(3000)) if (r * d[1] > plane) == upper]

    def blocked(doc, bodies, base, ways):
        """Rays that meet the ball."""
        out = []
        for p, w in zip(base, ways):
            b, c = ts._dot(p, w), ts._dot(p, p) - r * r
            out.append(b * b > c and math.sqrt(b * b - c) > b)
        return out

    halves = {"cavity": NS(GetFaces=lambda: [True]), "core": NS(GetFaces=lambda: [False]), "part": None}
    sw.setattr(geometry, "resolve", lambda doc, ref: NS(obj=halves[ref.removeprefix("body:")]))
    sw.setattr(ts, "_spots", lambda faces: wall(faces[0]))
    sw.setattr(ts, "_blocked", blocked)
    frame = NS(to_model=lambda p: [p[0], p[2], -p[1]])
    out = ts.opening_facts(None, "cavity", "core", "part", frame)
    if caught:
        assert out["parting"]["opens"] == "no" and f"the {caught[0]} catches at face@" in out["warning"]
        assert ("the cavity" in out["warning"]) == (caught == ["cavity"])
    else:
        assert out == {"parting": {"opens": "yes, tried at 3000 spots of the halves"}}


@pytest.mark.parametrize("shrinkage, told", [(0.0, "face@98,10,5"), (2.0, "face@98,10,5")])
def test_a_refused_mould_names_the_faces_of_the_part_as_it_is_without_the_shrinkage(sw, shrinkage, told):
    k, fixed = 1 + shrinkage / 100, [0.04, 0.0, 0.0]
    now = [q + k * (c - q) for c, q in zip((0.098, 0.01, 0.005), fixed)]  # a point of the part once it is scaled
    body = NS(Name="Part", GetBodyBox=lambda: (0.0, 0.0, 0.0, 0.1, 0.02, 0.02))
    frame = NS(to_sketch=lambda p: list(p), to_model=lambda p: list(p))
    shape = ts.Shape("Copy", [None], [{"x"}], [ts.Spot(0, now, UP, 1e-6)], ["x"], [])
    sw.setattr(tf, "_shrink", lambda *a: (body, None, fixed))
    sw.setattr(tf, "_as_points", lambda doc, refs: refs)
    sw.setattr(tf, "_reach", lambda b, f: (5.0, 0.0))
    sw.setattr(tf, "SketchFrame", lambda sk: frame)
    sw.setattr("solidworks_mcp.tools_sketch.start_sketch", lambda on: {"sketch": "S"})
    sw.setattr("solidworks_mcp.tools_sketch.sketch", lambda entities: None)
    sw.setattr("solidworks_mcp.tools_sketch.finish_sketch", lambda: None)
    sw.setattr(tf, "move_body", lambda **a: None)
    sw.setattr(ts, "_new_name", lambda doc, before, what: "Copy")
    sw.setattr(ts, "_plane_ref", lambda doc, plane: None)
    sw.setattr(ts, "_shape", lambda doc, name, pull: shape)
    sw.setattr(geometry, "bodies", lambda doc: [])
    with pytest.raises(SwError, match=f"undercuts.: {told}\\. "):
        tf._mould_halves(NS(SketchManager=NS(ActiveSketch=None)), body, "plane:Top", 20, 30, 30, shrinkage, None, "+")


def test_openings_in_one_plane():
    ring = [[0.01 * math.cos(k * math.pi / 8), 0.02, 0.01 * math.sin(k * math.pi / 8)] for k in range(16)]
    assert ts._flat(ring)
    assert not ts._flat([*ring[:-1], [p + 1e-5 for p in ring[-1]]])
    assert not ts._flat([[0, 0, 0], [0.01, 0, 0], [0.02, 0, 0]])  # a line has no plane of its own


class Strip:
    """A flat face that starts at the z axis and runs off at an angle to x."""

    def __init__(self, degrees):
        self.way = [math.cos(math.radians(degrees)), math.sin(math.radians(degrees)), 0.0]

    def GetClosestPointOn(self, *p):
        t = max(0.0, p[0] * self.way[0] + p[1] * self.way[1])
        return (*(t * c for c in self.way[:2]), p[2], 0.0)

    def GetSurface(self):
        return self

    def EvaluateAtPoint(self, *p):
        return (-self.way[1], self.way[0], 0.0)


@pytest.mark.parametrize("degrees, seen", [(0, 0), (0.5, 0.5), (-20, 20), (60, 60), (180, 90)])
def test_the_angle_between_new_faces_and_old_ones(degrees, seen, monkeypatch):
    monkeypatch.setattr(ts.SW, "cast", lambda obj, _: obj)
    ways = [[([0.0, 0.0, 0.01], [1.0, 0.0, 0.0])]]
    assert ts.kink([Strip(degrees)], ways) == pytest.approx(seen, abs=1e-6)
    # where two old faces meet, going on from one of them is enough; an edge the new faces do not reach is no answer
    assert ts.kink([Strip(degrees)], [[*ways[0], ([0.0, 0.0, 0.01], Strip(degrees).way)]]) == pytest.approx(0, abs=1e-6)
    assert ts.kink([Strip(degrees)], [*ways, [([-0.01, 0.01, 0.0], [1.0, 0.0, 0.0])]]) is None


@pytest.mark.parametrize("closed, ends, lengths, surface, says", [
    (True, ("free", "normal"), (1, 1), False, "no ends"), (False, ("free", "normal"), (2, 1), False, "start_length"),
    (False, ("normal", "normal"), (1, 2), True, "end_length"),
])
def test_loft_ends_that_do_not_go_together(closed, ends, lengths, surface, says):
    with pytest.raises(SwError, match=says):
        tf._check_ends(closed, ends, lengths, surface)


# ------------------------------------------------------------------------------------------ what an edit shows in, planes on curves


def test_equal_holes_that_move_change_the_shape(sw):
    def plate(holes, hidden=False):
        box = lambda x, r: NS(GetBox=lambda: (x - r, 0.0, -r, x + r, 0.01, r))
        return NS(GetBodyBox=lambda: (-0.04, 0.0, -0.03, 0.04, 0.01, 0.03), GetFaces=lambda: [box(0.0, 0.03), *(box(x, 0.001) for x in holes)], Visible=not hidden)

    def shape(solid, sheet):
        sw.setattr(tf, "_volume", lambda doc: 48000.0)
        sw.setattr(geometry, "bodies", lambda doc, hidden=False: [solid] if solid.Visible or hidden else [])
        sw.setattr(geometry, "surface_bodies", lambda doc, hidden=False: [sheet] if sheet.Visible or hidden else [])
        return tf._shape(None)

    was = shape(plate([-0.01, 0.01]), plate([0.0], hidden=True))
    assert shape(plate([0.01, -0.01]), plate([0.0], hidden=True)) == was  # the order of the faces does not count
    assert shape(plate([-0.02, 0.02]), plate([0.0], hidden=True)) != was  # apart, with the same centroid
    assert shape(plate([-0.01, 0.01]), plate([0.005], hidden=True)) != was  # in a hidden body


def test_a_plane_on_a_curve_of_several_pieces(sw):
    """A curve along x and then up z: the plane at an end is square to the piece that ends there."""
    corner = lambda *p: NS(has=("IVertex",), GetPoint=lambda: tuple(c / 1000 for c in p), at=p)
    a, b, c = corner(0, 0, 0), corner(40, 0, 0), corner(40, 0, 30)
    piece = lambda name, p, q, way: NS(has=("IEdge",), name=name, GetStartVertex=lambda: p, GetEndVertex=lambda: q,
                                       GetCurve=lambda: NS(GetClosestPointOn=lambda *x: (*x, 0.0, 0.0), Evaluate2=lambda u, n: (0.0, 0.0, 0.0, *way, 0.0)))
    pieces = [piece("along x", b, a, (-1.0, 0.0, 0.0)), piece("along z", b, c, (0.0, 0.0, 1.0))]  # the first one runs back
    curve = NS(has=("IReferenceCurve",), GetSegments=lambda: pieces, GetFirstSegment=lambda: pieces[0])
    picked, made = [], []
    sw.setattr(geometry, "resolve", lambda doc, ref: geometry.Ref(NS(GetTypeName2=lambda: "CompositeCurve", GetSpecificFeature2=lambda: curve), "feature", ref))
    sw.setattr(tf, "_or_nothing", lambda doc: contextlib.nullcontext())
    sw.setattr(tf, "_pick", lambda doc, obj, mark: picked.append(getattr(obj, "name", None) or obj.at))
    sw.setattr(tf, "_new_plane", lambda doc, constraints, hint="": {"plane": {"normal": made[-1]}})
    doc = NS(ClearSelection2=lambda all_: picked.clear())

    def plane(normal, *point):
        made.append(normal)
        return tf._plane_on_curve(doc, ["feature:CompCurve1", *point], 0.0) and list(picked)

    assert plane([0.0, 0.0, 1.0], "vertex@40,0,30") == ["along z", (40, 0, 30)]
    assert plane([1.0, 0.0, 0.0]) == ["along x", (0, 0, 0)]  # its start, though that piece ends there
    with pytest.raises(SwError, match="90.0 degrees off square to feature:CompCurve1"):
        plane([1.0, 0.0, 0.0], "vertex@40,0,30")
    with pytest.raises(SwError, match="several pieces"):
        tf._plane_on_curve(doc, ["feature:CompCurve1"], 10.0)


def test_a_loft_without_ends_is_made_as_before():
    assert not tf._check_ends(True, ("free", "free"), (1.0, 1.0))
    assert tf._check_ends(False, ("free", "tangent"), (1.0, 3.0))


def test_bodies_are_told_apart_by_centroid_and_volume(monkeypatch):
    part, other = [0.0, 0.0, 0.0, 2e-5], [0.1, 0.0, 0.0, 1e-5]
    assert ts._same_bodies([part, other], [other, [1e-9, 0.0, 0.0, 2e-5]])
    assert not ts._same_bodies([part, other], [other, [0.0, 0.005, 0.0, 1e-5], [0.0, -0.005, 0.0, 1e-5]])  # the part was cut in two
    assert not ts._same_bodies([part, other], [part])

    class Body:
        def __init__(self, name, mass):
            self.Name, self.mass = name, mass

        def GetMassProperties(self, density):
            return (*self.mass, 0.0)

    # the block round a part in its middle has the part's centroid
    monkeypatch.setattr(ts.g, "bodies", lambda doc: [Body("Block", [0.0, 0.0, 0.0, 2e-4]), Body("Part", part)])
    assert ts._body_at(None, part) == "Part"


class Mould:
    """A part of 1 beside a block that a split divides; `spares` says whether marking the block's pieces keeps the part whole."""

    def __init__(self, spares):
        self.spares, self.bodies, self.log = spares, {"Part": [0.0, 0.0, 0.0, 1.0], "Block": [0.0, 0.0, 0.0, 8.0]}, []

    def split(self, doc, tools, wanted):
        self.log.append("marked" if wanted else "all")
        del self.bodies["Block"]
        self.bodies |= {"Up": [0.0, 1.0, 0.0, 4.0], "Down": [0.0, -1.0, 0.0, 4.0]}
        if self.bodies["Part"][0] == 0 and not (wanted and self.spares):
            del self.bodies["Part"]
            self.bodies |= {"a": [0.0, 0.1, 0.0, 0.5], "b": [0.0, -0.1, 0.0, 0.5]}

    def move(self, doc, mass, by):
        name = min(self.bodies, key=lambda n: math.dist(self.bodies[n], mass))
        self.log.append(f"move {name}")
        m = self.bodies.pop(name)
        self.bodies[name] = [*(a + b for a, b in zip(m, by)), m[3]]

    def undo(self, doc, mark):
        self.log.append("undo")
        self.bodies = {"Part": [0.0, 0.0, 0.0, 1.0], "Block": [0.0, 0.0, 0.0, 8.0]}


@pytest.mark.parametrize("spares, log", [(True, ["marked"]), (False, ["marked", "undo", "move Part", "all", "move Part"])])
def test_the_split_of_a_mould_block_spares_the_part(spares, log, monkeypatch):
    mould = Mould(spares)

    class Body:
        def __init__(self, name):
            self.Name = name
            self.obj = self

        def GetMassProperties(self, density):
            return mould.bodies[self.Name]

    class Frame:
        def to_model(self, p):
            return p

    monkeypatch.setattr(ts.g, "bodies", lambda doc: [Body(n) for n in mould.bodies])
    monkeypatch.setattr(ts.g, "resolve", lambda doc, ref: Body(ref.removeprefix("body:")))
    monkeypatch.setattr(ts, "_along", lambda body, way: 3.0 if body.Name in ("Block", "Up", "Down") else 0.5)
    monkeypatch.setattr(ts, "_split_with", mould.split)
    monkeypatch.setattr(ts, "_move", mould.move)
    monkeypatch.setattr(tf, "_tree_end", lambda doc: ("x", 1))
    monkeypatch.setattr(tf, "_discard_after", mould.undo)
    halves, part = ts._split_block(None, "Block", "Part", ["Sheet"], Frame())
    assert {b.Name for b in halves} == {"Up", "Down"} and part == "Part" and mould.log == log
    assert mould.bodies["Part"] == [0.0, 0.0, 0.0, 1.0]
