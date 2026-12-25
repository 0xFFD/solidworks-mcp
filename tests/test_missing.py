"""Which faces are missing from a skin, worked out from the edges round its openings, without SolidWorks."""

import contextlib
import math
from types import SimpleNamespace as NS

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest

from solidworks_mcp import missing
from solidworks_mcp.com import SolidWorks
from solidworks_mcp.errors import SwError
from solidworks_mcp.missing import Rim, Surface

Z, DOWN = [0.0, 0.0, 1.0], [0.0, 0.0, -1.0]
m = lambda p: [c / 1000 for c in p]  # noqa: E731


def line(a, b):
    return [m(a), m([(x + y) / 2 for x, y in zip(a, b)]), m(b)], None


def arc(centre, radius, start=0.0, end=360.0, axis=Z):
    """A round edge: points along it, and the cylinder that stands on it."""
    u = missing.across(axis)
    v = missing._cross(axis, u)
    turn = [math.radians(start + (end - start) * k / 8) for k in range(9)]
    return [m([c + radius * (math.cos(t) * x + math.sin(t) * y) for c, x, y in zip(centre, u, v)]) for t in turn], Surface("cylinder", m(centre), axis, radius / 1000)


def rim(*parts, beside=None, body="sheet", past=None):
    """The edges round a gap; past: the way in which the face that is there would go on past the first."""
    runs = [run for run, _ in parts]
    order = missing.chain(runs, 1e-6)
    assert order, "the edges do not go round"
    beside = beside if isinstance(beside, list) else [beside] * len(parts)
    return Rim(body, [f"edge{k}" for k, _ in order], [runs[k][::-1] if back else runs[k] for k, back in order], [parts[k][1] for k, _ in order], [beside[k] for k, _ in order], lambda: past or [0.0, 0.0, 0.0])


def outline(*corners, **more):
    return rim(*(line(a, b) for a, b in zip(corners, [*corners[1:], corners[0]])), **more)


def flat(z):
    return Surface("plane", m([7, 7, z]), Z)


def wall(x, y, radius):
    return Surface("cylinder", m([x, y, -3]), Z, radius / 1000)


TOP = ((0, 0, 20), (40, 0, 20), (40, 30, 20), (0, 30, 20))


def told(rims):
    faces, rest = missing.faces(rims)
    return [(f.surface.kind, [len(x) for x in f.loops], f.sure) for f in faces], len(rest)


def test_a_flat_face_with_the_holes_in_it():
    hole = rim(arc((20, 15, 20), 5), beside=wall(20, 15, 5))
    boss = rim(arc((8, 8, 20), 3, 0, 180), arc((8, 8, 20), 3, 180, 360), beside=wall(8, 8, 3), body="boss")  # a round wall in two halves
    assert told([outline(*TOP)]) == ([("plane", [4], True)], 0)
    assert told([hole, outline(*TOP), boss]) == ([("plane", [4, 1, 2], True)], 0)
    island = outline((16, 12, 20), (24, 12, 20), (24, 18, 20), (16, 18, 20))  # a flat top of its own inside a pocket, missing as well
    pocket = outline((10, 5, 20), (30, 5, 20), (30, 25, 20), (10, 25, 20))
    assert told([island, outline(*TOP), pocket]) == ([("plane", [4], True), ("plane", [4, 4], True)], 0)


def test_a_hole_in_a_face_is_no_missing_face_but_two_on_one_axis_are_a_bore():
    top, bottom = rim(arc((20, 15, 20), 5), beside=flat(20)), rim(arc((20, 15, 0), 5), beside=flat(0))
    assert told([top]) == ([], 1)
    (bore,), rest = missing.faces([top, bottom])
    assert not rest and bore.sure and bore.surface.kind == "cylinder" and bore.surface.radius == pytest.approx(0.005) and [len(x) for x in bore.loops] == [1, 1]
    # a cone goes through circles of two sizes, but so does a rounding
    assert told([top, rim(arc((20, 15, 0), 7), beside=flat(0))]) == ([("cone", [1, 1], False)], 0)
    walls = [rim(arc((0, 0, z), 5), beside=flat(z)) for z in (35, 0, 40, 5)]  # two walls with a bore each, not one bore across the space between them
    faces, rest = missing.faces(walls)
    assert not rest and sorted(sorted(round(1000 * r.points[0][2]) for r in f.rims) for f in faces) == [[0, 5], [35, 40]]
    # the ends of a pin whose wall is there: two flat faces, if they were not domes
    assert told([rim(arc((0, 0, z), 5), beside=wall(0, 0, 5), past=way) for z, way in ((0, DOWN), (20, Z))]) == ([("plane", [1], False)] * 2, 0)


def closed(rims):
    """The round walls and the flat faces that are made, each by the heights and radii of its rims, and whether it is sure."""
    faces, rest = missing.faces(rims)
    size = lambda r: (round(1000 * r.points[0][2], 6), round(1000 * r.arcs[0].radius, 6))  # noqa: E731
    return sorted((f.surface.kind, sorted(map(size, f.rims)), f.sure) for f in faces), len(rest)


def turned(z, radius, past, beside=None):
    """A rim round the z axis whose neighbour would go on past it that way: up, down, or inward or outward in a flat face."""
    way = {"up": Z, "down": DOWN}.get(past, [1.0, 0.0, 0.0])
    slant = [way[0] + 0.7, 0.0, way[2]] if past in ("up", "down") and beside is None else way  # a chamfer
    return rim(arc((0, 0, z), radius), beside=flat(z) if past == "flat" else beside, past=missing._unit(slant))


def test_a_shaft_without_its_wall_or_its_chamfers():
    """A shaft of diameter 20 and length 40 with chamfers of 1 mm: it is no pin between its end faces, and none of its circles is an end of it."""
    pin, face = wall(0, 0, 10), "flat"
    assert closed([turned(1, 10, "up"), turned(39, 10, "down")]) == ([("cylinder", [(1, 10), (39, 10)], False)], 0)
    low, high = [turned(0, 9, face), turned(1, 10, "down", pin)], [turned(39, 10, "up", pin), turned(40, 9, face)]
    assert closed(low) == ([("cone", [(0, 9), (1, 10)], False)], 0)
    assert closed([high[1], *low, high[0]]) == ([("cone", [(0, 9), (1, 10)], False), ("cone", [(39, 10), (40, 9)], False)], 0)
    # one chamfer gone at the one end, the end face at the other
    assert closed([*low, turned(40, 10, "up", pin)]) == ([("cone", [(0, 9), (1, 10)], False), ("plane", [(40, 10)], False)], 0)
    # both end faces of a stepped shaft, and both of a tube: two circles in one plane are the rims of a ring
    assert closed([turned(0, 10, "down", pin), turned(40, 5, "up", wall(0, 0, 5))]) == ([("plane", [(0, 10)], False), ("plane", [(40, 5)], False)], 0)
    tube = [turned(z, r, way, wall(0, 0, r)) for z, way in ((0, "down"), (40, "up")) for r in (10, 6)]
    assert closed(tube) == ([("plane", [(0, 6), (0, 10)], True), ("plane", [(40, 6), (40, 10)], True)], 0)


@pytest.mark.parametrize("start, end", [(0, 360), (0, 180), (90, -30), (300, 45), (10, 350)])
def test_points_along_an_arc(start, end):
    """From its two ends and any point of it, whichever way it goes round."""
    points, circle = arc((20, 15, 8), 5, start, end)
    assert missing.turn(circle, points[0], points[3], points[-1]) == [pytest.approx(p, abs=1e-12) for p in points]


def test_which_way_a_round_piece_turns():
    (points, circle), whole = arc((20, 15, 8), 5, 30, 200), arc((20, 15, 8), 5)
    piece = missing.Piece("edge", points[0], points[-1], circle, points[4])
    other = piece._replace(start=points[-1], end=points[0])  # the same piece of the circle, run from its other end
    assert [missing.turning(p, back) for p in (piece, other) for back in (False, True)] == [Z, DOWN, DOWN, Z]
    round_it = missing.Piece("edge", whole[0][0], whole[0][-1], circle, whole[0][4])
    assert (missing.turning(round_it, False), missing.turning(round_it, True)) == (Z, DOWN)


def test_a_countersink_that_is_missing_whole():
    assert closed([turned(20, 7, "flat"), turned(18, 5, "up", wall(0, 0, 5))]) == ([("cone", [(18, 5), (20, 7)], False)], 0)
    both = [turned(20, 7, "flat"), turned(18, 5, "up", wall(0, 0, 5)), turned(2, 5, "down", wall(0, 0, 5)), turned(0, 7, "flat")]
    assert closed(both) == ([("cone", [(0, 7), (2, 5)], False), ("cone", [(18, 5), (20, 7)], False)], 0)
    # thick plates close together, with a bore through each: not a pin from one to the next
    assert closed([turned(z, 5, "flat") for z in (0, 20, 25, 45)]) == ([("cylinder", [(0, 5), (20, 5)], True), ("cylinder", [(25, 5), (45, 5)], True)], 0)
    fins = [turned(z + d, 5, "flat") for z in range(0, 300, 10) for d in (0, 2)]
    assert closed(fins) == ([("cylinder", [(z, 5), (z + 2, 5)], True) for z in range(0, 300, 10)], 0)


@pytest.mark.parametrize("tilt", [0.0, 3e-4])
def test_the_bores_on_either_side_of_a_slot_are_holes_in_its_walls(tilt):
    """The walls of a slot across a bore are missing: the circles in them are no wall between the walls. A circle that comes as a free-form
    curve may be tilted a little: 0.0015 mm on its radius of 5, but 0.008 mm where the outline of the wall is."""
    side = lambda z: outline((-20, -20, z), (20, -20, z), (20, 20, z), (-20, 20, z))  # noqa: E731
    hole = lambda z, way: rim(arc((0, 0, z), 5, axis=missing._unit([tilt, 0.0, 1.0])), beside=wall(0, 0, 5), past=way)  # noqa: E731
    faces, rest = missing.faces([side(5), hole(5, Z), side(15), hole(15, DOWN)])
    assert not rest and [(f.surface.kind, [len(x) for x in f.loops], f.sure) for f in faces] == [("plane", [4, 1], True)] * 2


def spread(count, radius, on, start=0.0):
    """Rims of round holes on a circle about the z axis."""
    ways = [math.radians(start + 360 * k / count) for k in range(count)]
    return [rim(arc((on * math.cos(t), on * math.sin(t), 0), radius), beside=wall(on * math.cos(t), on * math.sin(t), radius)) for t in ways]


def test_holes_close_to_the_edge_of_a_round_face():
    """A circle is described by eight points, and straight lines between those reach only 0.924 of its radius."""
    cover = lambda radius, start=0.0: rim(arc((0, 0, 0), radius, start, start + 360), beside=wall(0, 0, radius))  # noqa: E731
    assert told([cover(100), *spread(6, 1.7, 95)]) == ([("plane", [1] * 7, True)], 0)
    assert told([*spread(8, 1.7, 95), cover(100, 22.5)]) == ([("plane", [1] * 9, True)], 0)
    assert told([cover(60), *spread(8, 1.2, 56.5, 22.5)]) == ([("plane", [1] * 9, True)], 0)
    assert told([cover(20), cover(19, 30)]) == ([("plane", [1, 1], True)], 0)  # the end of a tube
    assert told([cover(100), rim(arc((72, 72, 0), 1), beside=wall(72, 72, 1))]) == ([("plane", [1], False)] * 2, 0)  # 101.8 from the middle: beside it, not in it
    slot = [arc((0, 0, 0), 100, 90, 270), line((0, -100, 0), (300, -100, 0)), arc((300, 0, 0), 100, -90, 90), line((300, 100, 0), (0, 100, 0))]
    x, y = -98.9 * math.cos(math.radians(11.25)), 98.9 * math.sin(math.radians(11.25))  # between two of the points of half a circle, which are 22.5 degrees apart
    (face,), rest = missing.faces([rim(*slot), rim(arc((x, y, 0), 0.5), beside=wall(x, y, 0.5))])
    assert not rest and [len(x) for x in face.loops] == [4, 1]


def test_holes_close_to_the_edge_of_an_oval_face():
    """The ellipse is one free-form edge: 200 x 100, with holes on another one of 190 x 95."""
    at = lambda a, b, k, n: (a * math.cos(2 * math.pi * k / n), b * math.sin(2 * math.pi * k / n), 0)  # noqa: E731
    oval = [m(at(100, 50, k, 8)) for k in range(8)]
    holes = [rim(arc(at(95, 47.5, k + 0.5, 8), 1), beside=wall(*at(95, 47.5, k + 0.5, 8)[:2], 1)) for k in range(8)]
    assert told([rim(([*oval, oval[0]], None)), *holes]) == ([("plane", [1] * 9, True)], 0)
    curve = missing.bent([*oval, oval[0]])
    assert len(curve) == 33 and curve[::4] == [pytest.approx(p) for p in [*oval, oval[0]]] and all(abs(math.hypot(x / 0.1, y / 0.05) - 1) < 0.009 for x, y, _ in curve)
    assert missing.bent(oval[:3]) == oval[:3]
    straight = [m([k, 2 * k, 0]) for k in range(9)]
    assert missing.bent(straight) == [pytest.approx(m([k / 4, k / 2, 0])) for k in range(33)]


def test_the_holes_of_a_toothed_plate_are_not_held_against_every_step_of_its_outline(monkeypatch):
    """100 bores in halves in a plate with 40 teeth: 80 short arcs and 80 lines round it. Which holes are in it is worked out for each of
    them, so a point of its outline is turned into the plane once, and a short arc is no more than two steps."""
    at = lambda k, r: (r * math.cos(math.pi * k / 40), r * math.sin(math.pi * k / 40), 0)  # noqa: E731
    teeth = [x for k in range(80) for x in (arc((0, 0, 0), 100 + 2 * (k % 2), 4.5 * k, 4.5 * (k + 1)), line(at(k + 1, 100 + 2 * (k % 2)), at(k + 1, 102 - 2 * (k % 2))))]
    spots = [(12 * i - 54, 12 * k - 54) for i in range(10) for k in range(10)]
    rims = [rim(*teeth), *(rim(arc((x, y, 0), 3, 0, 180), arc((x, y, 0), 3, 180, 360), beside=wall(x, y, 3)) for x, y in spots)]
    asked, dot = [0], missing._dot
    monkeypatch.setattr(missing, "_dot", lambda a, b: (asked.__setitem__(0, asked[0] + 1), dot(a, b))[1])
    assert len(rims[0].outline) == 320 and told(rims) == ([("plane", [160, *[2] * 100], True)], 0) and asked[0] < 50_000


def sloping(p):
    """A point (mm) of a plane that looks along none of the axes, as a file writes it that gives three decimals."""
    u, v = missing._unit([2.0, 1.0, 0.5]), missing._unit(missing._cross([0.3, -0.2, 1.0], [2.0, 1.0, 0.5]))
    return [round(3 + p[0] * a + p[1] * b, 3) for a, b in zip(u, v)]


@pytest.mark.parametrize("size", [2, 4, 8, 12])
def test_an_opening_in_a_sloping_face_whose_points_are_rounded(size):
    """0.001 mm on an opening 4 mm wide is more of a slope than two planes may have between them. It is a hole in the face for all that, and
    the mouth of a pocket when the face is there."""
    window = lambda x, y, **k: outline(*map(sloping, ((x, y), (x + size, y), (x + size, y + size), (x, y + size))), **k)  # noqa: E731
    lid = outline(*map(sloping, ((0, 0), (40, 0), (40, 30), (0, 30))))
    spots = [(2 + 2.3 * i, 2 + 1.7 * k) for i in range(10) for k in range(9)]
    assert all(told(rims) == ([("plane", [4, 4], True)], 0) for x, y in spots for rims in ([lid, window(x, y)], [window(x, y), lid]))
    assert all(told([window(x, y, beside=lid.flat)]) == ([], 1) for x, y in spots)


def test_a_face_in_the_notch_of_another_is_no_hole_in_it():
    step = outline((0, 0, 20), (40, 0, 20), (40, 10, 20), (10, 10, 20), (10, 30, 20), (0, 30, 20))
    assert told([step, outline((20, 15, 20), (30, 15, 20), (30, 25, 20), (20, 25, 20))]) == ([("plane", [6], True), ("plane", [4], True)], 0)
    assert told([step, rim(arc((5, 5, 20), 3), beside=wall(5, 5, 3))]) == ([("plane", [6, 1], True)], 0)


def test_the_mouth_of_a_keyway_is_no_missing_piece_of_the_shaft():
    """Its edges all belong to the shaft, which is whole; what is missing are the walls and the floor of the keyway."""
    ends = [arc((0, 0, z), 10, 70, 110) for z in (10, 30)]
    sides = [line([1000 * c for c in ends[0][0][k]], [1000 * c for c in ends[1][0][k]]) for k in (0, -1)]
    assert told([rim(*ends, *sides, beside=wall(0, 0, 10))]) == ([("cylinder", [4], False)], 0)
    assert told([rim(*ends, *sides, beside=[flat(10), flat(30), wall(0, 0, 10), wall(0, 0, 10)])]) == ([("cylinder", [4], True)], 0)


def test_a_small_hole_in_a_large_round_face_is_as_good_as_flat():
    """2 mm across on a radius of 400 are 0.00125 mm out of a plane. The end of an oval pin has one neighbour as well, but that stands square to it."""
    drum = wall(0, 0, 400)
    wide = math.degrees(2 / 400)
    ends = [arc((0, 0, z), 400, 0, wide) for z in (10, 12)]
    mouth = [*ends, *(line([1000 * c for c in ends[0][0][k]], [1000 * c for c in ends[1][0][k]]) for k in (0, -1))]
    assert told([rim(*mouth, beside=drum)]) == ([("plane", [4], False)], 0)
    assert told([rim(*mouth, beside=[flat(10), flat(12), side(0, 400), side(0, 400)])]) == ([("plane", [4], True)], 0)
    for radius, hole in ((400, 1), (12, 0.24), (1.5, 0.08)):  # drilled across, from where it leans over most: 3 degrees on the smallest
        bored = [m([radius * math.cos(t), radius * math.sin(t), 10 + hole * math.sin(a)]) for a in (math.tau * k / 8 for k in range(9)) for t in (math.asin(hole * math.cos(a) / radius),)]
        assert missing.circle_through(bored) is None and told([rim((bored, None), beside=wall(0, 0, radius))]) == ([("plane", [1], False)], 0)
    oval = [m([20 * math.cos(math.tau * k / 8), 10 * math.sin(math.tau * k / 8), 5]) for k in range(9)]
    pin = missing.Free(NS(GetClosestPointOn=lambda *p: [*p, 0.5, 0.5], EvaluateAtPoint=lambda x, y, z: [*missing._unit([x, 4 * y, 0.0]), 1.0, 0.0, 0.0]))
    assert told([rim((oval, None), beside=pin)]) == ([("plane", [1], True)], 0)


def test_the_mouth_of_a_keyway_in_a_tapered_shaft_or_a_ball():
    """The faces that are there may give a cone by another point of its axis for each edge."""
    ends = [arc((0, 0, z), r, 70, 110) for z, r in ((5, 9.5), (15, 8.5))]
    sides = [line([1000 * c for c in ends[0][0][k]], [1000 * c for c in ends[1][0][k]]) for k in (0, -1)]
    tapers = [Surface("cone", [0.0, 0.0, 0.0], Z, 0.010, -0.1), Surface("cone", [0.0, 0.0, 0.020], DOWN, 0.008, 0.1)]
    assert told([rim(*ends, *sides, beside=tapers * 2)]) == ([("cone", [4], False)], 0)
    assert told([rim(*ends, *sides, beside=[flat(5), flat(15), *tapers])]) == ([("cone", [4], True)], 0)  # half of it is missing
    ball = Surface("sphere", [0.0, 0.0, 0.0], Z, 0.010)
    assert told([ball_rim(90, beside=[ball, ball])]) == ([("sphere", [2], False)], 0)


def ball_rim(turn, neck=0, beside=None):
    """The edges round a piece of so many degrees of a ball of radius 10: two arcs up to its top, and one at a neck."""
    low = math.sqrt(100 - neck ** 2)
    ways = [(math.cos(math.radians(t)), math.sin(math.radians(t)), 0.0) for t in (0, turn)]
    start = math.degrees(math.asin(low / 10))
    up = [([m([10 * math.cos(t) * x, 10 * math.cos(t) * y, 10 * math.sin(t)]) for t in (math.radians(-start + (90 + start) * k / 8) for k in range(9))], Surface("cylinder", [0.0] * 3, [y, -x, 0.0], 0.010)) for x, y, _ in ways]
    foot = [([m([neck * math.cos(t), neck * math.sin(t), -low]) for t in (math.radians(turn * k / 8) for k in range(9))], Surface("cylinder", m([0, 0, -low]), Z, neck / 1000))] if neck else []
    return rim(*up, *foot, beside=beside)


def test_on_which_side_of_its_edges_a_piece_of_a_ball_lies():
    """Two arcs from pole to pole have a quarter of the ball on their one side and three quarters on the other. The two flat sides of a
    quarter that is cut out fit both; another piece of the ball goes on into the missing one."""
    ball, sides = Surface("sphere", [0.0, 0.0, 0.0], Z, 0.010), [Surface("plane", [0.0, 0.0, 0.0], way) for way in ([0.0, 1.0, 0.0], [1.0, 0.0, 0.0])]
    assert told([ball_rim(90, beside=sides)]) == ([("sphere", [2], False)], 0)
    assert told([ball_rim(90)]) == ([("sphere", [2], False)], 0)
    assert told([ball_rim(180, neck=4, beside=[ball, ball, wall(0, 0, 4)])]) == ([("sphere", [3], True)], 0)


@pytest.mark.parametrize("off, tried", [(0.0, [0]), (0.04, [0, 0.1]), (0.2, [0, 0.1])])
def test_a_face_whose_edges_only_come_near_its_surface(monkeypatch, off, tried):
    """SolidWorks makes no face from edges that are further off its surface than the tolerance that it is given."""
    asked = []
    make = lambda curves, exact, tolerance=0.0: (asked.append((curves, round(1000 * tolerance, 6))), "face" if 1000 * tolerance >= off else None)[1]  # noqa: E731
    monkeypatch.setattr(SolidWorks, "app", NS(GetModeler=lambda: "modeler"))
    monkeypatch.setattr(missing.SW, "cast", lambda obj, iface: obj, raising=False)
    monkeypatch.setattr(missing, "endless", lambda surface: NS(CreateTrimmedSheet4=make, CreateTrimmedSheet5=make))
    monkeypatch.setattr(missing, "_curve", lambda modeler, piece, back: NS(_oleobj_=(piece.edge, back)))
    monkeypatch.setattr(missing, "_array", lambda kind, values: values)
    (face,), _ = missing.faces([rim(arc((20, 15, 20), 5), beside=wall(20, 15, 5)), outline(*TOP)])
    assert missing._trimmed(face, False) == ("face" if off < 0.1 else None)
    assert asked == [([("edge0", False), ("edge1", False), ("edge2", False), ("edge3", False), None, ("edge0", False)], t) for t in tried]


@pytest.mark.parametrize("beside, makes, taken", [("ball", (353, 903), 903), ("flat sides", (353, 903), 353), ("ball", (353,), None), ("ball", (903,), 903), ("flat sides", (903,), 903)])
def test_the_piece_of_a_ball_that_is_made(monkeypatch, beside, makes, taken):
    """The larger one when the smaller one is there already, and none when SolidWorks makes only that one once more. It is a stand-in that
    knows how far each piece is from points 0.01 mm to either side of the edge."""
    ball = Surface("sphere", [0.0, 0.0, 0.0], Z, 0.010)
    round_it = ball_rim(90, neck=4, beside=[ball, ball, wall(0, 0, 4)] if beside == "ball" else [Surface("plane", [0.0, 0.0, 0.0], way) for way in ([0.0, 1.0, 0.0], [1.0, 0.0, 0.0])] + [wall(0, 0, 4)])
    (face,), _ = missing.faces([round_it])
    quarter = lambda x, y, z: [max(x, 0.0), max(y, 0.0), z]  # noqa: E731 - between the two arcs
    rest = lambda x, y, z: [x, y, z] if min(x, y) < 0 else [x, 0.0, z] if y < x else [0.0, y, z]  # noqa: E731
    pieces = {area: NS(GetFaces=lambda area=area, nearest=nearest: [NS(GetArea=lambda: area * 1e-6, GetClosestPointOn=nearest)]) for area, nearest in ((353, quarter), (903, rest))}
    monkeypatch.setattr(missing, "_trimmed", lambda face, back: pieces[k] if (k := 903 if back else 353) in makes else None)
    monkeypatch.setattr(missing.SW, "cast_all", lambda objs, iface: list(objs), raising=False)
    monkeypatch.setattr(missing, "_onward", lambda edge, run: (m([10, 0, 0]), [0.0, -1.0, 0.0]) if edge == "edge0" else 1 / 0)
    assert face.surface.kind == "sphere"
    with contextlib.nullcontext() if taken else pytest.raises(SwError, match="could not make a missing face"):
        assert sum(f.GetArea() for f in missing.sheet(face).GetFaces()) * 1e6 == pytest.approx(taken)


def test_a_bore_with_a_hole_across_it():
    ends = [rim(arc((0, 0, z), 5), beside=flat(z)) for z in (0, 20)]
    turn = [2 * math.pi * k / 24 for k in range(25)]  # where a cross hole of radius 2 at half height breaks through
    across = [m([math.sqrt(25 - (2 * math.cos(t)) ** 2), 2 * math.cos(t), 10 + 2 * math.sin(t)]) for t in turn]
    assert told([*ends, rim((across, None))]) == ([("cylinder", [1, 1, 1], True)], 0)


def half(low, high, r_low, r_high):
    """The edges round half a wall between two heights."""
    a, b = arc((0, 0, low), r_low, 0, 180), arc((0, 0, high), r_high, 0, 180)
    return rim(a, b, *(line([1000 * c for c in a[0][k]], [1000 * c for c in b[0][k]]) for k in (0, -1)))


def rounded_corner(radius):
    """The three edges, quarter circles about one centre, of the ball-shaped piece between three rounded edges, each with the cylinder of its neighbour."""
    x, y = [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]
    turn = [math.pi / 2 * i / 8 for i in range(9)]
    return [([m([radius * (math.cos(t) * a + math.sin(t) * b) for a, b in zip(start, end)]) for t in turn], Surface("cylinder", [0.0] * 3, axis, radius / 1000)) for axis, start, end in ((x, y, Z), (y, Z, x), (Z, x, y))]


def test_half_a_bore_half_a_countersink_and_a_rounded_corner():
    (bore,), _ = missing.faces([half(0, 20, 5, 5)])
    assert (bore.surface.kind, bore.sure) == ("cylinder", True)
    (sink,), _ = missing.faces([half(0, 2, 5, 7)])
    assert (sink.surface.kind, sink.sure) == ("cone", True) and abs(sink.surface.size) == pytest.approx(1)
    corner = rounded_corner(4)
    assert told([rim(*corner, beside=[a for _, a in corner])]) == ([("sphere", [3], True)], 0)


def test_half_a_rounding_at_the_foot_of_a_boss():
    low, high = arc((0, 0, 0), 12, 0, 180), arc((0, 0, 2), 10, 0, 180)

    def across(k):
        out = [c / 0.012 for c in low[0][k]]  # outward
        centre = [12 * c for c in out[:2]] + [2.0]
        return ([m([c - 2 * (math.cos(t) * o + math.sin(t) * z) for c, o, z in zip(centre, out, Z)]) for t in (math.pi / 2 * i / 8 for i in range(9))],
                Surface("cylinder", m(centre), missing._cross(out, Z), 0.002))

    other = Surface("torus", m([0, 0, 2]), Z, 0.012, 0.002)  # the half that is there
    (face,), rest = missing.faces([rim(low, high, across(0), across(-1), beside=[flat(0), wall(0, 0, 10), other, other])])
    assert not rest and face.sure and face.surface.kind == "torus" and (face.surface.radius, face.surface.size) == (pytest.approx(0.012), pytest.approx(0.002))


def side(axis, at):
    """The plane across an axis of the model, so far along it."""
    way = [float(i == axis) for i in range(3)]
    return Surface("plane", [at / 1000 * w for w in way], way)


def test_two_sides_of_a_block_that_meet_in_an_edge():
    corner = outline((0, 0, 20), (40, 0, 20), (40, 0, 0), (40, 30, 0), (40, 30, 20), (0, 30, 20), beside=[side(1, 0), side(1, 0), side(2, 0), side(1, 30), side(1, 30), side(0, 0)])
    (one, other), rest = missing.faces([corner])
    assert not rest and [f.surface.kind for f in (one, other)] == ["plane", "plane"]
    seams = [[p.start, p.end] for f in (one, other) for p in f.loops[0] if p.edge is None]
    assert all(sorted(seam) == [m((40, 0, 20)), m((40, 30, 20))] for seam in seams) and seams[0] == seams[1][::-1]  # the straight edge that went with them
    assert all(p.end == q.start for f in (one, other) for p, q in zip(f.loops[0], [*f.loops[0][1:], f.loops[0][0]]))  # the outlines go round
    assert {len(f.loops[0]) for f in (one, other)} == {4} and one.sure and other.sure


def test_the_mouth_of_a_pocket_that_breaks_out_through_an_edge():
    """A half-round pocket of radius 5 and 8 deep, open to the front, and a square one: two flat faces close it, but the top and the front
    are there and whole. What is missing are the walls and the floor."""
    front, top = side(1, 0), side(2, 20)
    lines = [line(a, b) for a, b in (((15, 0, 20), (15, 0, 12)), ((15, 0, 12), (25, 0, 12)), ((25, 0, 12), (25, 0, 20)))]
    assert told([rim(*lines, arc((20, 0, 20), 5, 180, 0), beside=[front] * 3 + [top])]) == ([("plane", [4], False), ("plane", [2], False)], 0)
    square = [line(a, b) for a, b in (((25, 0, 20), (25, 6, 20)), ((25, 6, 20), (15, 6, 20)), ((15, 6, 20), (15, 0, 20)))]
    assert told([rim(*lines, *square, beside=[front] * 3 + [top] * 3)]) == ([("plane", [4], False)] * 2, 0)


def test_what_the_edges_do_not_tell_is_left_alone():
    three = outline((40, 0, 20), (40, 0, 0), (40, 30, 0), (0, 30, 0), (0, 30, 20), (0, 0, 20))  # three sides round a corner
    assert told([three]) == ([], 1)
    wave = [m([20 * math.cos(t), 20 * math.sin(t), 3 * math.sin(3 * t)]) for t in (2 * math.pi * k / 40 for k in range(41))]
    assert told([rim((wave, None))]) == ([], 1)


def test_edges_are_put_in_their_order_and_a_gap_in_them_is_seen():
    a, b, c = line((0, 0, 0), (1, 0, 0))[0], line((0, 1, 0), (1, 0, 0))[0], line((0, 0, 0), (0, 1, 0))[0]
    assert missing.chain([a, c, b], 1e-6) == [(0, False), (2, True), (1, True)]
    assert missing.chain([a, b], 1e-6) == []


def test_an_edge_that_is_nearly_straight_is_no_arc():
    """0.0001 mm of noise on 40 mm is an arc with a radius of 2 km, and SolidWorks holds nothing beyond 1 km."""
    bowed = lambda bow, long=40.0: [m([long * k / 8, bow * (1 - (k / 4 - 1) ** 2), 0]) for k in range(9)]  # noqa: E731
    assert [missing.circle_through(bowed(bow)) for bow in (0.00001, 0.0001, 0.0009)] == [None] * 3 and missing.circle_through(bowed(0.001, 400.0)) is None
    assert missing.circle_through(arc((3, 4, 5), 2000, 10, 11)[0]).radius == pytest.approx(2, rel=1e-6)


def test_an_arc_goes_through_the_ends_of_its_edge():
    """The curve of a file is a circle to 0.00005 mm only, and SolidWorks draws no arc from or to a point that is 0.00001 mm off it."""
    for start, end in ((0, 90), (10, 190), (0, 300)):
        run = [m([(4 + 5e-5 * math.sin(math.pi * k / 8)) * f(math.radians(start + (end - start) * k / 8)) for f in (math.cos, math.sin)] + [7.0]) for k in range(9)]
        found = missing.circle_through(run)
        assert found.radius == pytest.approx(0.004, abs=2e-7) and all(abs(math.dist(p, found.point) - found.radius) < 1e-12 for p in (run[0], run[-1]))
    for end in (359, 360):  # ends that nearly meet do not tell how the circle lies
        run, circle = arc((3, 4, 5), 4, 0, end)
        assert missing.circle_through(run).point == pytest.approx(circle.point, abs=1e-12)


@pytest.mark.parametrize("fails", ["CreateArc Copy", "CreateArc", "CreateLine", "CreateTrimmedCurve2", "Copy"])
def test_an_edge_that_solidworks_does_not_draw(monkeypatch, fails):
    """An arc is copied from the edge then."""
    monkeypatch.setattr(missing.SW, "cast", lambda obj, iface: obj, raising=False)
    monkeypatch.setattr(missing.SW, "_C", NS(SPCURVE_TYPE=3006))
    monkeypatch.setattr(missing, "doubles", list)
    make = lambda name, made: lambda *a: None if name in fails.split() else made  # noqa: E731
    trimmed = NS(ReverseCurve=lambda: "run back")
    curve = NS(CreateTrimmedCurve2=make("CreateTrimmedCurve2", trimmed), Identity=lambda: 3001)
    modeler = NS(CreateArc=make("CreateArc", curve), CreateLine=make("CreateLine", curve))
    edge = NS(GetCurve=lambda: NS(Copy=make("Copy", curve)), GetCurveParams3=lambda: NS(StartPoint=piece.start, EndPoint=piece.end))
    run, circle = arc((0, 0, 0), 5, 0, 90)
    round_, copied, straight = missing.Piece(edge, run[0], run[-1], circle, run[4]), missing.Piece(edge, m([0, 0, 0]), m([9, 0, 0])), missing.Piece(None, m([0, 0, 0]), m([9, 0, 0]))
    piece = {"CreateArc Copy": round_, "CreateArc": round_, "Copy": copied}.get(fails, straight)
    with contextlib.nullcontext() if fails == "CreateArc" else pytest.raises(SwError, match="could not draw an edge"):
        assert missing._curve(modeler, piece, False) is trimmed and missing._curve(modeler, piece, True) == "run back"


@pytest.mark.parametrize("kind, params, off", [
    ("Plane", [0.0, 0.0, 1.0, 0.0, 0.0, 0.005], 0.0), ("Cylinder", [0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0095], 0.0),
    ("Cone", [0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.010, math.atan(0.1)], 0.0), ("Cone", [0.0, 0.0, 0.0, 0.0, 0.0, -1.0, 0.010, math.atan(0.1)], 0.0),  # 10 wide at 0, 9.5 at 5, whichever way its axis looks
    ("Sphere", [0.0, 0.0, 0.0, math.hypot(9.5, 5) / 1000], 0.0), ("Torus", [0.0, 0.0, 0.005, 0.0, 0.0, 1.0, 0.0075, 0.002], 0.0),
])
def test_the_face_beside_an_edge(monkeypatch, kind, params, off):
    monkeypatch.setattr(missing.SW, "cast", lambda obj, iface: obj, raising=False)
    face = NS(GetSurface=lambda: NS(**{f"Is{k}": lambda k=k: k == kind for k in ("Plane", "Cylinder", "Cone", "Sphere", "Torus")}, **{f"{kind}Params": params}))
    run = arc((0, 0, 5), 9.5, 0, 90)[0]
    found = missing._beside(NS(GetTwoAdjacentFaces2=lambda: (None, face)), run)
    assert (found.kind, max(map(found.off, run))) == (kind.lower(), pytest.approx(off, abs=1e-12))
    assert missing._beside(NS(GetTwoAdjacentFaces2=lambda: (NS(GetSurface=lambda: None), None)), run) is None


def free(s, there=lambda p: True):
    """The B-spline that a file gives for a cylinder: SolidWorks tells the point of it next to another one, and its normal there."""
    def nearest(*p):
        return [*(a + s.radius * w for a, w in zip(missing._foot(s, p), s.normal(p))), 0.5, 0.5] if there(p) else None

    return missing.Free(NS(GetClosestPointOn=nearest, EvaluateAtPoint=lambda *p: [*s.normal(p), 1.0, 0.0, 0.0]))


def test_neighbours_that_are_free_form(monkeypatch):
    """A keyway in a cylinder that a file gives as a B-spline is as unsure as in any other, half a bore and a rounded corner are as sure."""
    ends, shaft = [arc((0, 0, z), 10, 0, 40) for z in (10, 30)], free(wall(0, 0, 10))
    mouth = [*ends, *(line([1000 * c for c in ends[0][0][k]], [1000 * c for c in ends[1][0][k]]) for k in (0, -1))]
    assert told([rim(*mouth, beside=shaft)]) == ([("cylinder", [4], False)], 0)
    assert told([rim(*mouth, beside=[flat(10), flat(30), shaft, shaft])]) == ([("cylinder", [4], True)], 0)
    level = missing.Free(NS(GetClosestPointOn=lambda x, y, z: [x, y, 0.02, 0.5, 0.5], EvaluateAtPoint=lambda *p: [0.0, 0.0, 1.0, 1.0, 0.0, 0.0]))
    assert told([outline(*TOP, beside=level)]) == ([("plane", [4], False)], 0)  # the mouth of a pocket in a flat one
    corner = rounded_corner(4)
    assert told([rim(*corner, beside=[free(a) for _, a in corner])]) == ([("sphere", [3], True)], 0)
    assert told([rim(*corner)]) == ([("sphere", [3], False)], 0)


def test_a_free_form_face_is_asked_in_solidworks(monkeypatch):
    """And one that does not answer holds nothing and goes on nowhere."""
    monkeypatch.setattr(missing.SW, "cast", lambda obj, iface: obj, raising=False)
    kinds = {f"Is{k}": lambda: False for k in ("Plane", "Cylinder", "Cone", "Sphere", "Torus")}
    beside = lambda **answers: missing._beside(NS(GetTwoAdjacentFaces2=lambda: (NS(GetSurface=lambda: NS(**kinds, **answers)), None)), [])  # noqa: E731
    found = beside(GetClosestPointOn=lambda x, y, z: [x, y, 0.0, 0.5, 0.5], EvaluateAtPoint=lambda *p: [0.0, 0.0, 1.0, 1.0, 0.0, 0.0])  # flat, at z = 0
    assert found.holds([m([3, 4, 0.004]), m([5, 0, 0])]) and not found.holds([m([5, 0, 0]), m([3, 4, 0.006])]) and found.normal(m([3, 4, 0])) == Z
    broken = beside(GetClosestPointOn=lambda *p: None, EvaluateAtPoint=lambda *p: None)
    assert not broken.holds([m([5, 0, 0])]) and broken.normal(m([5, 0, 0])) == [0.0, 0.0, 0.0]


@pytest.mark.parametrize("inward", [True, False])
def test_the_way_on_past_an_edge(monkeypatch, inward):
    """Half the edge of a round hole of radius 6 in a flat face, or half the edge of a disc: asked in its own middle, not of its curve."""
    monkeypatch.setattr(missing.SW, "cast", lambda obj, iface: obj, raising=False)

    def nearest(x, y, z):
        r = math.hypot(x, y)
        k = 1 if (r > 0.006) == inward else 0.006 / r
        return [x * k, y * k, 0.0]

    run, _ = arc((0, 0, 0), 6, 180, 360)
    edge = NS(GetTwoAdjacentFaces2=lambda: (NS(GetSurface=lambda: NS(EvaluateAtPoint=lambda *p: [0.0, 0.0, 1.0]), GetClosestPointOn=nearest), None))
    p, way = missing._onward(edge, run)
    assert p == run[4] and way == pytest.approx([-c / 0.006 if inward else c / 0.006 for c in run[4]])


def test_which_way_each_kind_of_surface_looks():
    """Straight away from the surface: a step that way is as far off as it is long."""
    slope = math.sqrt(0.5)
    for s, p, way in ((side(0, 3), [3, 5, 6], [1, 0, 0]), (Surface("cylinder", m([0, 0, 9]), Z, 0.010), [0, 10, 4], [0, 1, 0]), (Surface("sphere", m([1, 0, 0]), Z, 0.003), [1, 0, 3], [0, 0, 1]),
                      (Surface("cone", m([0, 0, 0]), Z, 0.005, 1.0), [9, 0, 4], [slope, 0, -slope]), (Surface("torus", m([0, 0, 0]), Z, 0.010, 0.002), [0, 10, 2], [0, 0, 1])):
        assert s.off(m(p)) == pytest.approx(0, abs=1e-12) and s.normal(m(p)) == pytest.approx(way), s.kind


def test_how_far_a_point_is_from_each_kind_of_surface():
    p = m([13, 0, 4])
    for s, off in ((Surface("plane", m([0, 0, 1]), Z), 3), (Surface("cylinder", m([0, 0, 9]), Z, 0.010), 3), (Surface("sphere", m([13, 0, 0]), Z, 0.003), 1),
                   (Surface("cone", m([0, 0, 0]), Z, 0.005, 1.0), 4), (Surface("torus", m([0, 0, 0]), Z, 0.010, 0.002), 3)):
        assert s.off(p) * 1000 == pytest.approx(off), s.kind
