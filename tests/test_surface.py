"""Draft, parting lines, tank volumes, curves and surfaces without SolidWorks: the geometry behind them, and what is refused."""

import math

import pytest

from solidworks_mcp import registry
from solidworks_mcp import tools_features as tf
from solidworks_mcp import tools_surface as ts
from solidworks_mcp.config import Settings
from solidworks_mcp.errors import SwError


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
    assert ts._draft_report(spots[:1], sides[:1], [1.0], 1.0)["ok"]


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
    assert ts._outlet(tank(0.0123), 0.0, 0.03) == 0.0123  # exactly, not a hair below it
    assert ts._outlet(tank(1 / 81), 0.0, 0.03) == pytest.approx(1 / 81, abs=1e-6)
    assert ts._outlet(tank(1.0), 0.0, 0.03) == pytest.approx(0.03)
    two = lambda h: tank(0.01)(h) + (h * 400 if h <= 0.02 else 0.0)  # a small room that opens lower does not decide
    assert ts._outlet(two, 0.0, 0.03) == 0.02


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
    ({"kind": "points", "points": [[0, 0, 0], [1, 0, 0], [1, 0, 0]]}, "Points 1 and 2 are the same"),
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
    ({"kind": "extend", "edges": ["edge@0,0,0"]}, "distance in mm above 0"),
    ({"kind": "extend", "edges": ["edge@0,0,0"], "distance": 5, "direction": "normal"}, "'tangent' or 'curved'"),
    ({"kind": "ruled", "distance": 5}, "needs edges"),
    ({"kind": "boundary", "profiles": ["a"]}, "two or more curves"),
    ({"kind": "boundary", "profiles": ["a", "b"], "profiles2": ["c"]}, "two or more curves"),
    ({"kind": "sweep", "profiles": ["a"]}, "one profile and a path"),
    ({"kind": "untrim"}, "needs the surface body"),
])
def test_surface_refuses_what_does_not_fit_the_kind(args, says, monkeypatch):
    monkeypatch.setattr(tf.SW, "active", lambda kind=None: None, raising=False)
    with pytest.raises(SwError, match=says):
        tf.surface(**args)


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


def test_a_loft_without_ends_is_made_as_before():
    assert not tf._check_ends(True, ("free", "free"), (1.0, 1.0))
    assert tf._check_ends(False, ("free", "tangent"), (1.0, 3.0))
