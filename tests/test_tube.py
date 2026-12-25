"""Tube runs and manufacturability checks without SolidWorks. Reference values are worked by hand."""

from __future__ import annotations

import math
from types import SimpleNamespace

import guard
import pytest

from solidworks_mcp import registry
from solidworks_mcp import tools_dfm as dfm
from solidworks_mcp import tools_features as tf
from solidworks_mcp import tools_tube as tt
from solidworks_mcp.config import Settings
from solidworks_mcp.errors import SwError

RUN = [[0, 0, 0], [0, 0, 200], [150, 0, 200], [150, 120, 200], [150, 120, 50]]


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "APP", registry.App(Settings(workspace=tmp_path, audit_enabled=False)))
    return tmp_path


# ------------------------------------------------------------------------------------------ bend tables


def _from_table(rows: list[dict], last: float) -> list[list[float]]:
    """Corner points of a bend table, as a bender would make the tube: along +X, the first bend towards +Y. A bend turns the
    tube about n, and before the next one n is turned about the tube by the rotation (right-hand rule along the run)."""
    def turned(v, k, a):
        c = tt._cross(k, v)
        return [x * math.cos(a) + y * math.sin(a) + z * tt._dot(k, v) * (1 - math.cos(a)) for x, y, z in zip(v, c, k)]

    p, d, n, back, out = [0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, 1.0], 0.0, [[0.0, 0.0, 0.0]]
    for r in rows:
        n = turned(n, d, math.radians(r["rotation_deg"]))
        t = r["radius_mm"] * math.tan(math.radians(r["angle_deg"]) / 2)
        p = [x + y * (back + r["straight_before_mm"] + t) for x, y in zip(p, d)]
        out.append(p)
        d, back = turned(d, n, math.radians(r["angle_deg"])), t
    return [*out, [x + y * (back + last) for x, y in zip(p, d)]]


def _handed(p: list[list[float]]) -> float:
    a, b, c = (tt._sub(p[i + 1], p[i]) for i in range(3))
    return tt._dot(tt._cross(a, b), c)


def test_bend_table_of_a_run_worked_by_hand():
    out = tt.tube_route(points=RUN, bend_radius=30, diameter=14, wall=1, action="check")
    assert [(b["straight_before_mm"], b["rotation_deg"], b["angle_deg"], b["radius_mm"]) for b in out["bends"]] == [
        (170, 0, 90, 30), (90, 90, 90, 30), (60, -90, 90, 30)]  # 150 - 2 x 30 = 90, 120 - 2 x 30 = 60
    assert out["last_straight_mm"] == 120 and out["developed_length_mm"] == pytest.approx(440 + 45 * math.pi, abs=1e-3)
    assert out["xyz"] == RUN and out["wall_mm"] == 1
    assert out["bends"][0]["outer_strain"] == pytest.approx(14 / 60, abs=1e-4) and out["bends"][0]["outer_wall_mm"] == pytest.approx(30 / 37, abs=1e-4)
    assert "warnings" not in out and "right-hand rule" in out["rotation_convention"] and "Springback" in out["not_covered"]
    # the first turn: from +Z to +X about +Y; the second: +X to +Y about +Z. From +Y to +Z is +90 degrees about +X, the way along
    rod = tt.tube_route(points=RUN[:2], diameter=8, action="check")
    assert rod["bends"] == [] and rod["developed_length_mm"] == rod["last_straight_mm"] == 200 and rod["wall_mm"] is None and "limits" not in rod


def test_bend_table_gives_the_tube_back_and_reads_the_same_from_both_ends():
    pts = [[0, 0, 0], [100, 20, 5], [160, 90, -40], [260, 80, 60], [300, 200, 90]]
    run = tt._route(pts, [25, 20, 30], 12)
    rows, last, corners = tt.bend_table(run)
    assert all(math.dist(a, b) < 1e-9 for a, b in zip(corners, pts))
    again = _from_table(rows, last)
    assert all(abs(math.dist(again[i], again[j]) - math.dist(pts[i], pts[j])) < 1e-9 for i in range(5) for j in range(i))
    assert _handed(again) * _handed(pts) > 0 and _handed(again[1:]) * _handed(pts[1:]) > 0  # not the mirrored tube
    back, first, _ = tt.bend_table(tt._backwards(run))
    assert first == pytest.approx(rows[0]["straight_before_mm"])
    assert [r["straight_before_mm"] for r in back] == pytest.approx([last, *[r["straight_before_mm"] for r in rows[:0:-1]]])
    assert [r["rotation_deg"] for r in back[1:]] == pytest.approx([r["rotation_deg"] for r in rows[:0:-1]])
    assert [r["angle_deg"] for r in back] == pytest.approx([r["angle_deg"] for r in rows[::-1]])
    assert tt._same_table(tt._backwards(tt._backwards(run)), run) and not tt._same_table(run, tt._route(pts, [25, 20, 31], 12))


def test_a_point_on_a_straight_leg_is_no_bend_and_an_s_turns_half_round():
    straight = tt.tube_route(points=[[0, 0, 0], [40, 0, 0], [100, 0, 0]], bend_radius=20, diameter=10, action="check")
    assert straight["bends"] == [] and straight["last_straight_mm"] == 100 and straight["xyz"] == [[0, 0, 0], [100, 0, 0]]
    s = tt.tube_route(points=[[0, 0, 0], [100, 0, 0], [100, 100, 0], [200, 100, 0]], bend_radius=20, diameter=10, action="check")
    assert [b["rotation_deg"] for b in s["bends"]] == [0, 180]
    # a way point with rounded coordinates, 0.0004 mm off the leg, is no bend either; nor does it shorten the leg for the next one
    leg = [[0, 0, 0], [133.333, 266.667, 400], [133.333, 266.667, 700]]
    plain = tt.tube_route(points=leg, bend_radius=30, diameter=10, action="check")
    for way in ([100, 200, 300], [0.333, 0.667, 1], [130, 260.001, 390]):
        out = tt.tube_route(points=[leg[0], way, *leg[1:]], bend_radius=[5.1, 30], diameter=10, action="check")
        assert len(out["bends"]) == 1 and out["bends"][0] == pytest.approx(plain["bends"][0], abs=0.02) and out["xyz"] == leg
    assert len(tt.tube_route(points=[leg[0], [100, 200, 300.2], *leg[1:]], bend_radius=30, diameter=10, action="check")["bends"]) == 2  # 0.1 mm off: meant
    assert tt.tube_route(points=[[0, 0, 0], [40, 0, 0], [100, 0, 0]], diameter=10, action="check")["bends"] == []  # and needs no radius
    u = tt.tube_route(points=[[0, 0, 0], [100, 0, 0], [100, 100, 0], [0, 100, 0]], bend_radius=[20, 50], diameter=10, action="check")
    assert [b["rotation_deg"] for b in u["bends"]] == [0, 0] and [b["straight_before_mm"] for b in u["bends"]] == [80, 30]


def test_halves_of_a_bend_are_one_and_half_a_turn_has_no_corner():
    line = tt._straight([-50, 0, 0], [0, 0, 0])
    r2 = 20 / math.sqrt(2)
    half = tt._bend([0, 0, 0], [r2, 20 - r2, 0], [20, 20, 0]), tt._bend([20, 20, 0], [r2, 20 + r2, 0], [0, 40, 0])
    rows, last, corners = tt.bend_table(tt._merged([line, *half, tt._straight([0, 40, 0], [-30, 40, 0])]))
    assert rows == [pytest.approx({"straight_before_mm": 50, "rotation_deg": 0, "angle_deg": 180, "radius_mm": 20})] and last == 30
    assert corners == [[-50, 0, 0], None, [-30, 40, 0]]
    more = tt._bend([0, 0, 0], [r2, 20 + r2, 0], [-20, 20, 0])  # three quarters of a turn: the point halfway round decides
    assert math.degrees(more.angle) == pytest.approx(270) and more.radius == pytest.approx(20) and more.length == pytest.approx(30 * math.pi)
    with pytest.raises(SwError, match="kink at .0, 0, 0."):
        tt._merged([line, tt._straight([0, 0, 0], [0, 50, 0])])


def test_runs_that_cannot_be_bent_are_refused():
    def refused(match, points=RUN, **kw):
        with pytest.raises(SwError, match=match):
            tt.tube_route(**{"points": points, "bend_radius": 30, "diameter": 14, "action": "check"} | kw)

    refused("Bend radii 80 at point 1 and 80 at point 2 are too large: their arcs need 80 \\+ 80 .* which is 150 long", bend_radius=80)
    refused("Bend radius 160 at point 3 .*segment to point 4, which is 150 long", bend_radius=[30, 1e-9 + 8, 160], diameter=10, points=[RUN[0], [0, 0, 300], [500, 0, 300], [500, 500, 300], [500, 500, 150]])
    refused("Bend radii 80 at point 2 and 80 at point 4 are too large", bend_radius=80, points=[*RUN[:1], [0, 0, 50], RUN[1], [70, 0, 200], *RUN[2:]])  # the caller's numbers
    refused("3 corners lie between the two ends, but 2 radii", bend_radius=[30, 30])
    refused("folds a tube of 14 mm onto itself", bend_radius=7)
    refused("give bend_radius", bend_radius=0)
    refused("turns back on itself at point 1", points=[[0, 0, 0], [100, 0, 0], [0, 0.1, 0]])
    refused("Points 0 and 1 are the same", points=[[0, 0, 0], [0, 0, 0], [100, 0, 0]])
    refused("ends where it begins", points=[[0, 0, 0], [200, 0, 0], [200, 200, 0], [0, 0, 0]])
    refused("at least two points", points=[[0, 0], [100, 0]])
    refused("no bore", wall=7)
    refused("needs points and diameter", diameter=None)
    refused("use it with action='table'", body="body:X")
    refused("reads bend_radius and diameter off the tube", action="table")
    refused("takes one point", action="table", bend_radius=0, diameter=None)


def test_shop_limits_are_warnings():
    out = tt.tube_route(points=RUN, bend_radius=[30, 24, 70], diameter=14, min_radius_d=2, min_straight=30, action="check")
    # straights: 200 - 30, 150 - 30 - 24, 120 - 24 - 70, 150 - 70
    assert [b["straight_before_mm"] for b in out["bends"]] == [170, 96, 26] and out["last_straight_mm"] == 80
    assert out["warnings"] == ["Bend 2: radius 24 mm is 1.71 x the diameter, less than min_radius_d = 2.",
                               "The straight between bends 2 and 3 is 26 mm long, shorter than min_straight = 30 mm: a bender may have nothing to grip."]
    assert out["bends"][1]["inside_radius_mm"] == 17 and "outer_wall_mm" not in out["bends"][1]
    assert out["limits"]["min_straight_mm"] == 30 and tt.tube_route(points=RUN, bend_radius=30, diameter=14, action="check")["limits"]["min_straight_mm"] == 21


def test_a_tube_that_meets_itself():
    def check(points, r, d):
        return tt._meets_itself(tt._route(points, r, d), d)

    assert check(RUN, 30, 14) is None
    hairpin = [[0, 0, 0], [100, 0, 0], [100, 30, 0], [0, 30, 0]]
    assert check(hairpin, 15, 29) is None  # two quarter bends that meet: the legs lie 30 apart
    assert "within 25 mm" in check([[0, 0, 0], [100, 0, 0], [100, 60, 0], [50, 60, 0], [50, 25, 0], [0, 25, 0]], 14.5, 28.9)
    over = [[0, 0, 0], [200, 0, 0], [200, 100, 9], [100, 100, 9], [100, -100, 9]]
    assert "[100, 0, 0]" in check(over, 20, 10) and "within 9 mm" in check(over, 20, 10) and check(over, 20, 8.9) is None
    butt = [[0, 0, 0], [200, 0, 0], [200, 100, 0], [100, 100, 0]]  # an open end 7 mm from the centreline of a leg leaves 2 mm of air
    assert check([*butt, [100, 7, 0]], 20, 10) is None and check([*butt, [100, 4, 0]], 20, 10)
    # ends that lap side by side, and a leg that passes over an end, need a whole diameter, before the end as well as behind it
    lapped = lambda y: [[0, 0, 0], [300, 0, 0], [300, 200, 0], [-100, 200, 0], [-100, y, 0], [150, y, 0]]
    assert "within 8 mm" in check(lapped(8), 30, 10) and check(lapped(5.5), 30, 10) and check(lapped(10.1), 30, 10) is None
    passing = lambda x, z: [[0, 0, 0], [200, 0, 0], [200, 150, 0], [x, 150, z], [x, -100, z]]
    assert all(check(passing(x, 7), 20, 10) for x in (1, 0, -1, -3)) and check(passing(-5.1, 7), 20, 10) is None and check(passing(0, 10.1), 20, 10) is None
    # a frame whose two ends face each other over 1 mm; pushed 3 mm out of line they still do not touch, 1 mm past each other they do
    frame = lambda x, y: [[0, 0, 0], [200, 0, 0], [200, 100, 0], [-100, 100, 0], [-100, y, 0], [x, y, 0]]
    assert check(frame(-1, 0), 20, 10) is None and check(frame(1, 3), 20, 10)


def test_table_as_csv(workspace):
    out = tt.tube_route(points=RUN, bend_radius=30, diameter=14, wall=1, action="check", export="run.csv")
    lines = (workspace / "run.csv").read_text(encoding="utf-8").splitlines()
    assert out["exported"] == str(workspace / "run.csv") and lines[0] == "point,x_mm,y_mm,z_mm,straight_before_mm,rotation_deg,angle_deg,radius_mm"
    assert lines[1:6] == ["start,0.0,0.0,0.0,,,,", "bend 1,0.0,0.0,200.0,170.0,0.0,90.0,30.0", "bend 2,150.0,0.0,200.0,90.0,90.0,90.0,30.0",
                          "bend 3,150.0,120.0,200.0,60.0,-90.0,90.0,30.0", "end,150.0,120.0,50.0,120.0,,,"]
    assert "developed_length_mm,581.3717" in lines and any(x.startswith("rotation_convention,") for x in lines)
    with pytest.raises(SwError, match="expected one of .csv"):
        tt.tube_route(points=RUN, bend_radius=30, diameter=14, action="check", export="run.txt")


def test_a_table_that_cannot_be_written_does_not_lose_the_tube(workspace, monkeypatch):
    file, made = workspace / "run.csv", []
    file.write_text("old")

    def create(points, radii, *_):
        made.append((points, radii))
        file.chmod(0o444)
        return {"body": "Tube"}

    monkeypatch.setattr(tt, "_create", create)
    monkeypatch.setattr(tt.SW, "active", lambda kind=None: "part")
    monkeypatch.setattr(tt, "checked_marking", lambda doc: "EAR99")
    call = {"points": [RUN[0], [0, 0, 70], *RUN[1:]], "bend_radius": [30, 30, 25, 30], "diameter": 14, "export": "run.csv"}
    try:
        out = tt.tube_route(**call)  # the file is locked while the tube is modelled
        assert out["body"] == "Tube" and "exported" not in out and "The tube is modelled, only its table is not exported" in out["warnings"][0]
        assert made == [(RUN, [0, 30, 25, 30, 0])]  # drawn without the way point
        for action in ("create", "check"):  # locked from the start: said before anything is drawn
            with pytest.raises(SwError, match="run.csv could not be written .*read-only or open in another program"):
                tt.tube_route(**call, action=action)
        assert len(made) == 1 and file.read_text() == "old"
    finally:
        file.chmod(0o666)
    monkeypatch.setattr(tt, "_create", lambda *a: {})
    out = tt.tube_route(**call)
    assert out["replaced"] is True and out["marking"] == "EAR99" and file.read_text().startswith("point,x_mm")
    file.unlink()
    out = tt.tube_route(**call, action="check")  # a table of numbers that were given, of no document
    assert file.exists() and "replaced" not in out and "marking" not in out

    def refuse(doc):
        raise SwError("Export blocked: no marking")

    monkeypatch.setattr(tt, "checked_marking", refuse)
    with pytest.raises(SwError, match="Export blocked"):  # before the tube is modelled
        tt.tube_route(**call)
    assert len(made) == 1


def test_only_reading_calls_work_in_read_only_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "APP", registry.App(Settings(workspace=tmp_path, read_only=True, audit_enabled=False)))
    route = next(f for f, _ in registry.TOOLS if f.__name__ == "tube_route")
    given = {"points": RUN, "bend_radius": 30, "diameter": 14}
    assert '"developed_length_mm": 581.3717' in route(**given, action="check")
    for kw in ({}, {"action": "check", "export": "x.csv"}):
        with pytest.raises(SwError, match="read-only"):
            route(**given, **kw)


# ------------------------------------------------------------------------------------------ reading a tube, on fakes


class _Round:
    """A round face as SolidWorks describes it, in metres: its surface, the circles that end it and points of it."""

    def __init__(self, params, ends, r, points=(), hollow=False, share=1.0):
        self.params, self.r, self.points = [c / 1000 if i not in (3, 4, 5) else c for i, c in enumerate(params)], r, points
        self.edges = [SimpleNamespace(GetCurve=lambda p=p, q=q: SimpleNamespace(IsCircle=lambda: True, CircleParams=[*(c / 1000 for c in p), 0, 0, 1, q / 1000]))
                      for p, q in ends]
        self.TorusParams = self.CylinderParams = self.params
        length = math.dist(ends[0][0], ends[1][0]) if len(params) == 7 else params[6] * math.pi / 2  # a quarter bend
        self.area, self.hollow = 2 * math.pi * r * length * share / 1e6, hollow

    def GetArea(self):
        return self.area

    def FaceInSurfaceSense(self):
        return self.hollow

    def GetSurface(self):
        return self

    def IsTorus(self):
        return len(self.params) == 8

    def IsCylinder(self):
        return len(self.params) == 7

    def IsCone(self):
        return False

    def GetEdges(self):
        return self.edges

    def GetClosestPointOn(self, *p):
        at = [c * 1000 for c in p]
        return [c / 1000 for c in min(self.points or [[1e3] * 3], key=lambda q: math.dist(q, at))]


def _tube(radii, bend=20.0, halves=False):
    """A leg along +X, a quarter bend up to +Y about [50, 20, 0], a leg along +Y; one set of faces for each radius, the first the outside."""
    out = []
    for r in radii:
        inside = {"hollow": r < radii[0]}
        out.append(_leg(0, 50, r, **inside))
        mid = [50 + bend * math.sin(math.pi / 4), 20 - bend * math.cos(math.pi / 4), r]
        seams = [([50, 20, 0], bend + r)] if halves else []  # the seam of a half is a circle about the middle of the bend
        out += [_Round([50, 20, 0, 0, 0, 1, bend, r], [([50, 0, 0], r), ([70, 20, 0], r), *seams], r, [mid], share=0.5 if halves else 1.0, **inside)] * (2 if halves else 1)
        out.append(_Round([70, 99, 0, 0, -1, 0, r], [([70, 80, 0], r), ([70, 20, 0], r)], r, **inside))
    return _body(*out)


def _leg(a, b, r, **what):
    """A cylinder along X, from a to b."""
    return _Round([0, 0, 0, 1, 0, 0, r], [([a, 0, 0], r), ([b, 0, 0], r)], r, **what)


def _body(*faces, flat=2):
    ends = [SimpleNamespace(GetSurface=lambda: SimpleNamespace(IsTorus=lambda: False, IsCylinder=lambda: False, IsCone=lambda: False))] * flat
    return SimpleNamespace(Name="Tube", GetFaces=lambda: [*faces, *ends])


@pytest.fixture
def plain_com(monkeypatch):
    monkeypatch.setattr(tt, "SW", SimpleNamespace(cast=lambda o, _: o, cast_all=lambda o, _: list(o), active=lambda _: None))


@pytest.mark.parametrize("halves", [False, True])
def test_centreline_from_the_faces_of_a_tube(plain_com, halves):
    run, diameter, wall, others, notes = tt._read(_tube((5.0, 4.0), halves=halves))
    rows, last, corners = tt.bend_table(run if run[0].start == [0, 0, 0] else tt._backwards(run))
    assert (diameter, wall, others, notes) == (pytest.approx(10), pytest.approx(1), 0, [])
    assert rows == [pytest.approx({"straight_before_mm": 50, "rotation_deg": 0, "angle_deg": 90, "radius_mm": 20})] and last == pytest.approx(60)
    assert corners[1] == pytest.approx([70, 0, 0])
    solid = tt._read(_tube((5.0,)))
    assert solid[1:] == (pytest.approx(10), None, 0, [])


def test_the_table_is_that_of_most_of_the_run(plain_com):
    def read(*faces, **kw):
        run, diameter, wall, _, notes = tt._read(_body(*faces, **kw))
        return pytest.approx(sum(p.length for p in run)), pytest.approx(diameter), wall and round(wall, 6), notes

    bent = 50 + 10 * math.pi + 60
    leg, bend, end, bore, *inside = _tube((5.0, 4.0)).GetFaces()[:6]
    # a socket of 9 mm bored into the start of a 10 x 1 tube; a rod of 10 mm with a blind bore, and with 15 mm turned down to 8
    assert read(leg, bend, end, _leg(10, 50, 4.0, hollow=True), *inside, _leg(0, 10, 4.5, hollow=True)) == (
        bent, 10, 1, ["The bore is 9 mm wide over 10 mm of the run; wall_mm is that of the bore of 8 mm."])
    assert read(leg, bend, end, _leg(0, 15, 2.5, hollow=True)) == (bent, 10, None, ["The bore is 5 mm wide over 15 mm of the run; most of the run is solid, so there is no wall_mm."])
    assert read(leg, bend, end, _leg(-15, 0, 4.0)) == (bent + 15, 10, None, ["The outside is 8 mm across over 15 mm (a collar or a turned end), which are counted in the length."])
    # a collar on a straight tube of 14 x 1; a rod whose end is rounded with half its radius (a torus as well, but no bend)
    assert read(_leg(0, 145, 7.0), _leg(155, 300, 7.0), _leg(145, 155, 10.0), _leg(0, 300, 6.0, hollow=True))[:3] == (300, 14, 1)
    assert read(_leg(0, 3, 2.0), _Round([3, 0, 0, 1, 0, 0, 1, 1], [([3, 0, 0], 2), ([4, 0, 0], 1)], 1)) == (4, 4, None, [])
    # chamfered by 1 mm at both ends: the tube is as long as it was before
    chamfer = [_Round([0, 0, 0, 1, 0, 0, 5], [(a, 5), (b, 4)], 5) for a, b in (([0, 0, 0], [-1, 0, 0]), ([70, 80, 0], [70, 81, 0]))]
    for c in chamfer:
        c.IsCylinder, c.IsCone = (lambda: False), (lambda: True)
    assert read(leg, bend, end, *chamfer) == (bent + 2, 10, None, [])
    with pytest.raises(SwError, match="no round outside"):  # a plate with a hole
        read(_leg(0, 4, 3.0, hollow=True), flat=6)
    with pytest.raises(SwError, match="goes only 25% of the way round: .* a bend in sheet metal"):
        read(_leg(0, 60, 3.2, share=0.25), _leg(0, 60, 1.6, hollow=True, share=0.25), flat=10)


def test_a_body_that_is_more_than_its_table_is_a_warning(plain_com, monkeypatch):
    tube = _tube((5.0, 4.0))
    monkeypatch.setattr(tt, "_tube_body", lambda *_: tube)
    plain = 9 * math.pi * (110 + 10 * math.pi)
    for volume, said in ((plain, False), (plain * 1.0005, False), (plain - 50, True)):
        tube.GetMassProperties = lambda _, v=volume: [0, 0, 0, v / 1e9]
        out = tt.tube_route(action="table", min_straight=0)
        assert out["wall_mm"] == 1 and ("warnings" in out) is said
    assert f"a plain tube of this table {plain:.6g}" in out["warnings"][0]


def test_tubes_that_give_no_table_say_why(plain_com):
    with pytest.raises(SwError, match="freeform faces"):
        tt._read(SimpleNamespace(Name="B", GetFaces=lambda: _tube((5.0,)).GetFaces()[-2:]))
    gap = _tube((5.0,)).GetFaces()
    with pytest.raises(SwError, match="do not join into one run"):
        tt._read(SimpleNamespace(Name="B", GetFaces=lambda: [gap[0], *gap[2:]]))
    half = _Round([50, 20, 0, 0, 0, 1, 20, 5], [([50, 0, 0], 5), ([50, 40, 0], 5)], 5.0, [[70, 20, 5]], share=2)
    with pytest.raises(SwError, match="or a closed ring"):
        tt._read(_body(half, _Round([50, 20, 0, 0, 0, 1, 20, 5], [([50, 40, 0], 5), ([50, 0, 0], 5)], 5.0, [[30, 20, 5]], share=2)))
    gap[2].edges.pop(0)
    with pytest.raises(SwError, match="does not end square"):
        tt._read(SimpleNamespace(Name="B", GetFaces=lambda: gap))


def test_sweep_thin_is_for_round_sections():
    for kw, match in (({"thin": 1}, "circular_diameter"), ({"thin": 1, "profile": "Sketch2"}, "circular_diameter"),
                      ({"thin": 1, "circular_diameter": 10, "cut": True}, "without profile and cut"), ({"thin": 5, "circular_diameter": 10}, "leaves no bore")):
        with pytest.raises(SwError, match=match):
            tf.sweep(path="Sketch1", **kw)


# ------------------------------------------------------------------------------------------ dfm_check


class Model:
    """Faces and edges of a made-up body, as dfm_check reads them; faces that share an edge share the object."""

    def __init__(self):
        self.faces: list[dfm.Face] = []
        self.known: dict[tuple, dfm.Edge] = {}

    def _edge(self, spec) -> dfm.Edge:
        """A straight line (two points), or a circle ('o', centre, axis, radius[, from, to in degrees]); an edge as it is."""
        if isinstance(spec, dfm.Edge):
            return spec
        if spec[0] == "o":
            _, c, axis, r, *part = spec
            u, v = (tt._unit(x) for x in dfm._in_plane(axis))
            a0, a1 = (math.radians(x) for x in (part or (0, 360)))
            pts = [[p + r * (math.cos(a) * x + math.sin(a) * y) for p, x, y in zip(c, u, v)] for a in (a0 + (a1 - a0) * k / 90 for k in range(91))]
            made = dfm.Edge("circle", pts, list(c), r)
        else:
            made = dfm.Edge("line", [list(p) for p in spec])
        spot = lambda p: tuple(round(c, 6) for c in p)
        key = (made.kind, *sorted((spot(made.points[0]), spot(made.points[-1]))), spot(made.points[45]) if len(made.points) > 45 else None)
        return self.known.setdefault(key, made)

    def add(self, kind, loops, **what) -> dfm.Face:
        """loops: the outer one first, each a list of edges, or of corner points."""
        out = []
        for n, loop in enumerate(loops):
            if not isinstance(loop[0], dfm.Edge) and not isinstance(loop[0][0], (str, list, tuple)):
                loop = list(zip(loop, loop[1:] + loop[:1]))
            out.append(dfm.Loop(n == 0, [self._edge(e) for e in loop]))
        face = dfm.Face(kind, out, **what)
        for e in face.edges():
            e.sides.append(len(self.faces))
        self.faces.append(face)
        return face

    def hole(self, at, way, r, depth):
        """The wall of a hole and its two rims; it goes from `at` along -way."""
        rims = [[("o", at, way, r)], [("o", dfm._on(at, way, -depth), way, r)]]
        self.add("cylinder", rims, point=list(at), way=list(way), radius=r, hollow=True)
        return rims


def _bracket(holes=(), flange=20.0, t=1.6, r=1.6, width=60.0, base=80.0, slots=()) -> list[dfm.Face]:
    """An angle of sheet metal: the base lies in y = 0 (inside) and -t from x = r to base, the flange stands in x = 0 and -t up to
    y = flange. holes: (x, z, diameter) in the base; slots: (x1, x2, z1, z2)."""
    m = Model()
    z = [0.0, 0.0, 1.0]
    rims = [m.hole([x, 0.0, y], [0.0, 1.0, 0.0], d / 2, t) for x, y, d in holes]
    boxes = [([[a, 0.0, c], [b, 0.0, c], [b, 0.0, d], [a, 0.0, d]], [[a, -t, c], [b, -t, c], [b, -t, d], [a, -t, d]]) for a, b, c, d in slots]
    for top, low in boxes:
        for k in range(4):
            a, b, c, d = top[k - 1], top[k], low[k], low[k - 1]
            n = [1.0, 0.0, 0.0] if k % 2 == 0 else [0.0, 0.0, 1.0]
            m.add("plane", [[a, b, c, d]], point=a, way=n)
    for side, y, way in ((0, 0.0, 1.0), (1, -t, -1.0)):
        rect = [[r, y, 0.0], [base, y, 0.0], [base, y, width], [r, y, width]]
        m.add("plane", [rect, *(x[side] for x in rims), *(b[side] for b in boxes)], point=[r, y, 0.0], way=[0.0, way, 0.0])
        x = 0.0 if side == 0 else -t
        m.add("plane", [[[x, r, 0.0], [x, flange, 0.0], [x, flange, width], [x, r, width]]], point=[x, r, 0.0], way=[way, 0.0, 0.0])
        big = r if side == 0 else r + t
        arcs = [[p, q] for p, q in ((([r, y, 0.0]), [r, y, width]), ([x, r, 0.0], [x, r, width]))]
        ends = [dfm.Edge("circle", [[r - big * math.sin(a), r - big * math.cos(a), h] for a in (math.pi / 2 * k / 20 for k in range(21))], None, big) for h in (0.0, width)]
        c = m.add("cylinder", [[arcs[0], arcs[1]]], point=[r, r, 5.0], way=z, radius=big, hollow=side == 0)
        a, b = c.loops[0].edges
        c.loops[0].edges = [a, ends[1], b, ends[0]]
        for e in ends:
            e.sides.append(len(m.faces) - 1)
    return m.faces


def _gusseted(width: float = 0.0, a: float = 0.0, b: float = 0.0, flange: float = 40.0, back: str = "rounded", t: float = 1.5, r: float = 2.0) -> list[dfm.Face]:
    """An angle of sheet metal, 100 wide, with a gusset `width` wide pressed into its bend, which reaches a and b up the walls: its
    side faces share the arcs of the bend, and on the outside there is the groove, a sheet's thickness in from each side."""
    m, z = Model(), [0.0, 0.0, 1.0]
    n = (b / math.hypot(a, b), a / math.hypot(a, b)) if width else (0.0, 0.0)
    for side, off, way in ((0, 0.0, 1.0), (1, -t, -1.0)):
        big = r if side == 0 else r + t
        base, wall = (lambda x, h, off=off: [x, off, h]), (lambda y, h, off=off: [off, y, h])
        arc = lambda h, big=big: dfm.Edge("circle", [[r - big * math.sin(q), r - big * math.cos(q), h] for q in (math.pi / 2 * k / 20 for k in range(21))], [r, r, h], big)
        flats = ((base, 58.5, [0.0, way, 0.0]), (wall, flange, [way, 0.0, 0.0]))
        if not width:
            for on, far, normal in flats:
                m.add("plane", [[on(r, 0.0), on(r, 100.0), on(far, 100.0), on(far, 0.0)]], point=on(r, 0.0), way=normal)
            m.add("cylinder", [[m._edge((base(r, 0.0), base(r, 100.0))), arc(100.0), m._edge((wall(r, 0.0), wall(r, 100.0))), arc(0.0)]], point=[r, r, 5.0], way=z, radius=big, hollow=side == 0)
            continue
        h, c = width / 2 - side * t, n[0] * a
        low, high = 50.0 - h, 50.0 + h
        top, cuts, rims = c - width / 2, (arc(low), arc(high)), []
        for k, on in enumerate((base, wall)):
            if back == "rounded":
                rims.append(dfm.Edge("other", [on((top + h * math.sin(q) - n[1 - k] * off) / n[k], 50.0 - h * math.cos(q)) for q in (math.pi * j / 40 for j in range(41))]))
            else:
                rims.append(m._edge([on((c - side * t - n[1 - k] * off) / n[k], x) for x in (low, high)]))
        for (on, far, normal), e in zip(flats, rims):
            p, q = e.points[0], e.points[-1]
            around = [(on(r, 0.0), on(r, low)), (on(r, low), p), e, (q, on(r, high)), (on(r, high), on(r, 100.0)), (on(r, 100.0), on(far, 100.0)), (on(far, 100.0), on(far, 0.0)), (on(far, 0.0), on(r, 0.0))]
            m.add("plane", [[m._edge(x) for x in around]], point=on(r, 0.0), way=normal)
        for h1, h2, e1, e2 in ((0.0, low, arc(0.0), cuts[0]), (high, 100.0, cuts[1], arc(100.0))):
            m.add("cylinder", [[m._edge((base(r, h1), base(r, h2))), e2, m._edge((wall(r, h1), wall(r, h2))), e1]], point=[r, r, 5.0], way=z, radius=big, hollow=side == 0)
        for k, at, d in ((0, low, -1.0), (-1, high, 1.0)):
            m.add("plane", [[m._edge((base(r, at), rims[0].points[k])), m._edge((rims[0].points[k], rims[1].points[k])), m._edge((rims[1].points[k], wall(r, at))), cuts[k]]],
                  point=base(r, at), way=[0.0, 0.0, d * way], gusset="Sheet Metal Gusset1")
        around = [m._edge((rims[0].points[0], rims[1].points[0])), rims[1], m._edge((rims[1].points[-1], rims[0].points[-1])), rims[0]]
        if back == "rounded":
            m.add("cylinder", [around], point=[top * n[0], top * n[1], 50.0], way=[n[1], -n[0], 0.0], radius=h, hollow=side == 1, gusset="Sheet Metal Gusset1")
        else:
            m.add("plane", [around], point=rims[0].points[0], way=[way * n[0], way * n[1], 0.0], gusset="Sheet Metal Gusset1")
    for f in m.faces:
        f.kind = "gusset" if f.gusset else f.kind  # as _mark_gussets does
    return m.faces


def _blank(*openings, t=2.0, outline=((0, 0), (100, 0), (100, 60), (0, 60)), back=lambda loop: loop) -> list[dfm.Face]:
    """A flat sheet in y = 0 and -t. The outline and each opening: corners (x, z), or a circle [x, z, r], in two arcs with 'halves' after
    it. back: what becomes of a loop on the far side."""
    m = Model()

    def loops(shape, hollow):
        if not isinstance(shape[0], tuple):
            x, z, r, *halves = shape
            arcs = [(0, 180), (180, 360)] if halves else [()]
            top, low = ([m._edge(("o", [x, y, z], [0, 1, 0], r, *a)) for a in arcs] for y in (0.0, -t))
            for e, f in zip(top, low):
                seams = [(e.points[k], f.points[k]) for k in (0, -1)]
                m.add("cylinder", [[e, seams[0], f, seams[1]]] if halves else [[e], [f]], point=[x, 0.0, z], way=[0.0, 1.0, 0.0], radius=r, hollow=hollow)
            return top, low
        top, low = ([[x, y, z] for x, z in shape] for y in (0.0, -t))
        for k in range(len(top)):
            a, b, c, d = top[k - 1], top[k], low[k], low[k - 1]
            out = 1 if (dfm._area(shape) > 0) is not hollow else -1
            m.add("plane", [[a, b, c, d]], point=a, way=tt._unit([out * (b[2] - a[2]), 0.0, out * (a[0] - b[0])]))
        return top, back(low)

    edge, cuts = loops(outline, False), [loops(x, True) for x in openings]
    for side, y in ((0, 0.0), (1, -t)):
        m.add("plane", [edge[side], *(c[side] for c in cuts)], point=[0.0, y, 0.0], way=[0.0, 1.0 - 2 * side, 0.0])
    return m.faces


def _folded(base, tabs, bends, height=3.4, t=1.6, r=1.6) -> list[dfm.Face]:
    """The angle of _bracket with a bend that is parted: each flat of the base and of the flange is a list of the stretches (z1, z2) in
    which it runs into bends, with a cut 1 mm deep between them."""
    m = Model()
    for side, y, way in ((0, 0.0, 1.0), (1, -t, -1.0)):
        x, big = (0.0, r) if side == 0 else (-t, r + t)
        on = (lambda h, z, y=y: [h, y, z]), (lambda h, z, x=x: [x, h, z])
        for at, flats, far, normal in ((on[0], base, 80.0, [0.0, way, 0.0]), (on[1], tabs, height, [way, 0.0, 0.0])):
            for flat in flats:
                pts = [at(far, flat[-1][1]), at(far, flat[0][0])]
                for k, (a, b) in enumerate(flat):
                    pts += [at(r, a), at(r, b)] + ([at(r + 1, b), at(r + 1, flat[k + 1][0])] if k + 1 < len(flat) else [])
                m.add("plane", [pts], point=at(r, 0.0), way=normal)
        for a, b in bends:
            ends = [dfm.Edge("circle", [[r - big * math.sin(q), r - big * math.cos(q), h] for q in (math.pi / 2 * k / 20 for k in range(21))], [r, r, h], big) for h in (a, b)]
            sides = []
            for at, flats in zip(on, (base, tabs)):
                cuts = sorted({a, b, *(z for flat in flats for s in flat for z in s if a < z < b)})
                sides.append([m._edge((at(r, p), at(r, q))) for p, q in zip(cuts, cuts[1:])])
            m.add("cylinder", [[*sides[0], ends[1], *sides[1][::-1], ends[0]]], point=[r, r, 5.0], way=[0.0, 0.0, 1.0], radius=big, hollow=side == 0)
    return m.faces


LIMITS = {k: v.limit for k, v in dfm.RULES["sheet_metal"].items()}


def _sheet(faces, t=1.6, warn=None, **limits):
    found, facts = dfm._sheet_readings(faces, t, LIMITS | limits, warn)
    return dfm._report("sheet_metal", found, LIMITS | limits, limits, {}), facts


def _of(out, rule):
    return [(f["severity"], f["value"], f["limit"]) for f in out["findings"] if f["rule"] == rule]


@pytest.mark.parametrize("back", ["rounded", "flat"])
def test_a_gusset_is_neither_a_bend_nor_a_cut_out(back):
    """It divides its bend inside and, by the groove, outside; the round back of one and its groove lie a sheet's thickness apart like a bend."""
    plain, before = _sheet(_gusseted(), t=1.5)
    out, facts = _sheet(_gusseted(12, 15, 15, back=back), t=1.5)
    assert out["findings"] == plain["findings"] == [] and len(facts["bends"]) == len(before["bends"]) == 1 and facts["radii"] == [2.0] and facts["rest"] == facts["low"] == []
    assert facts["gussets"] == ["Sheet Metal Gusset1"] and out["checked"]["flange_t"]["measured"] == plain["checked"]["flange_t"]["measured"] == 2
    # a flange that is too low is found beside a gusset as well: 4 mm and the sheet, 6 wanted
    assert _of(_sheet(_gusseted(flange=4.0), t=1.5)[0], "flange_t") == _of(_sheet(_gusseted(3.2, 3.9, 3.9, 4.0, back), t=1.5)[0], "flange_t") == [("fail", 5.5, 6.0)]


def _parted(*gaps: tuple[float, float, str], reach: float = 4.0, slot: tuple[float, float] | None = None, holes=(), t: float = 1.5, r: float = 2.0) -> list[dfm.Face]:
    """An angle, 100 wide, whose bend is parted from z1 to z2 for each of `gaps`: by a gusset of that name with a flat back, `reach` up both
    walls, or without a name by a cut-out 1 mm longer than the bend. slot: cut right through what is there, 25 up both walls."""
    m, sides = Model(), []
    for side, off, way in ((0, 0.0, 1.0), (1, -t, -1.0)):
        big, toe = r + side * t, reach - side * t * (math.sqrt(2) - 1)
        on = [lambda x, h, off=off: [x, off, h], lambda x, h, off=off: [off, x, h]]
        ends = [(a + side * t, b - side * t, name) if name else (a, b, name) for a, b, name in gaps]  # the groove is narrower than the rib
        zs = [0.0, *(z for a, b, _ in ends for z in (a, b)), 100.0]
        arcs = {h: dfm.Edge("circle", [[r - big * math.sin(q), r - big * math.cos(q), h] for q in (math.pi / 2 * k / 20 for k in range(21))], [r, r, h], big) for h in zs}
        for k, (far, normal) in enumerate(((58.5, [0.0, way, 0.0]), (40.0, [way, 0.0, 0.0]))):
            pts = [on[k](far, 100.0), on[k](far, 0.0), on[k](r, 0.0)]
            for a, b, name in ends:
                deep = toe if name else r + 1
                cut = [on[k](deep, slot[0]), on[k](25.0, slot[0]), on[k](25.0, slot[1]), on[k](deep, slot[1])] if slot and a < slot[0] < b else []
                pts += [on[k](r, a), on[k](deep, a), *cut, on[k](deep, b), on[k](r, b)]
            m.add("plane", [[*pts, on[k](r, 100.0)], *([("o", [x, off, h], [0.0, 1.0, 0.0], size / 2)] for x, h, size in holes if k == 0)], point=on[k](r, 0.0), way=normal)
        for a, b in zip(zs[::2], zs[1::2]):
            m.add("cylinder", [[m._edge((on[0](r, a), on[0](r, b))), arcs[b], m._edge((on[1](r, a), on[1](r, b))), arcs[a]]], point=[r, r, 5.0], way=[0.0, 0.0, 1.0], radius=big, hollow=side == 0)
        for a, b, name in ends:
            if not name:
                continue
            for h, d in ((a, -way), (b, way)):
                m.add("plane", [[m._edge((on[0](r, h), on[0](toe, h))), m._edge((on[0](toe, h), on[1](toe, h))), m._edge((on[1](toe, h), on[1](r, h))), arcs[h]]], point=on[0](r, h), way=[0.0, 0.0, d], gusset=name)
            for lo, hi in ((a, slot[0]), (slot[1], b)) if slot and a < slot[0] < b else ((a, b),):
                m.add("plane", [[on[0](toe, lo), on[0](toe, hi), on[1](toe, hi), on[1](toe, lo)]], point=on[0](toe, lo), way=[way * math.sqrt(0.5), way * math.sqrt(0.5), 0.0], gusset=name)
        sides.append((on, arcs, toe))
    (on, inner, toe), (out, outer, toe2) = sides
    for a, b, name in gaps:  # the walls of cut-outs
        for h in () if name else (a, b):
            m.add("plane", [[inner[h], m._edge((on[0](r, h), out[0](r, h))), outer[h], m._edge((on[1](r, h), out[1](r, h)))]], point=on[0](r, h), way=[0.0, 0.0, 1.0])
    for h in slot or ():
        m.add("plane", [[on[0](toe, h), on[0](25.0, h), out[0](25.0, h), out[0](toe2, h), out[1](toe2, h), out[1](25.0, h), on[1](25.0, h), on[1](toe, h)]], point=on[0](toe, h), way=[0.0, 0.0, 1.0])
    for x, h, size in holes:
        m.hole([x, 0.0, h], [0.0, 1.0, 0.0], size / 2, t)
    for f in m.faces:
        f.kind = "gusset" if f.gusset else f.kind
    return m.faces


def test_a_hole_in_front_of_a_gusset_is_as_near_to_the_bend_as_without_it():
    """The line where the bend begins is gone under the foot of the gusset; measured to its ends the hole was 5.2 mm away and passed."""
    near = {"holes": [(7.0, 50.0, 3.0)]}  # 3.5 mm from the bend, 2.5 t is 3.75
    plain, ribbed = (_sheet(_parted(*gaps, **near), t=1.5)[0] for gaps in ((), ((44.0, 56.0, "Rib"),)))
    assert _of(plain, "hole_to_bend_t") == _of(ribbed, "hole_to_bend_t") == [("fail", 3.5, 3.75)] and plain["ok"] is ribbed["ok"] is False


def test_each_cut_out_across_a_bend_is_told_once():
    crossed = lambda *gaps, **how: [f["what"] for f in _sheet(_parted(*gaps, **how), t=1.5)[0]["findings"]]
    what = "cut-out that runs right across the bend"
    assert crossed((40.0, 50.0, "")) == [what] and crossed((20.0, 30.0, ""), (60.0, 70.0, "")) == [what] * 2
    assert crossed((20.0, 30.0, "Rib"), (60.0, 70.0, "")) == [what]
    assert crossed((10.0, 20.0, "Rib1"), (45.0, 55.0, ""), (80.0, 90.0, "Rib2")) == [what]


def test_a_slot_that_parts_a_gusset_parts_the_bend():
    """Both halves of it still belong to the one gusset feature."""
    whole, facts = _sheet(_parted((40.0, 60.0, "Rib"), reach=15.0), t=1.5)
    cut, apart = _sheet(_parted((40.0, 60.0, "Rib"), reach=15.0, slot=(48.0, 52.0)), t=1.5)
    assert whole["findings"] == [] and len(facts["bends"]) == 1
    assert [f["what"] for f in cut["findings"]] == ["cut-out that runs right across the bend"] and len(apart["bends"]) == 2


def test_the_faces_of_a_gusset_are_known_by_their_feature(monkeypatch):
    """Copies belong to the mirror or the pattern, and the rounds of its edges to a fillet; other fillets are none of its business."""
    monkeypatch.setattr(dfm, "SW", SimpleNamespace(cast=lambda o, _: o))
    feature = lambda kind, name: SimpleNamespace(GetTypeName2=lambda: kind, Name=name)
    rib = feature("SMGusset", "Rib")
    owners = [(feature("EdgeFlange", "Edge-Flange1"), None), (rib, None), (None, None), (feature("LPattern", "LPattern1"), rib), (feature("MirrorPattern", "Mirror1"), feature("ICE", "Cut1")),
              (feature("Fillet", "Fillet1"), None), (feature("Chamfer", "Chamfer1"), None), (feature("Fillet", "Fillet2"), None)]
    faces = [dfm.Face("plane", [], com=SimpleNamespace(GetFeature=lambda a=a: a, GetPatternSeedFeature=lambda b=b: b)) for a, b in owners]
    for a, b in ((1, 5), (5, 6), (6, 0), (0, 7)):  # rib, round, chamfer, flange and a round of the flange, one beside the other
        e = dfm.Edge("line", [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0]], sides=[a, b])
        for n in (a, b):
            faces[n].loops.append(dfm.Loop(True, [e]))
    dfm._mark_gussets(faces)
    assert [f.gusset for f in faces] == ["", "Rib", "", "Rib", "", "Rib", "Rib", ""] and [f.kind == "gusset" for f in faces] == [bool(f.gusset) for f in faces]


def test_hole_to_bend_is_measured_from_where_the_bend_begins():
    # 5 mm holes 9.5 and 7 mm from the inside of the flange, t = r = 1.6: 5.4 and 2.9 mm from the end of the bend, 4 mm wanted
    out, facts = _sheet(_bracket(holes=[(9.5, 15, 5), (7, 45, 5)]))
    assert _of(out, "hole_to_bend_t") == [("fail", 2.9, 4.0)] and out["ok"] is False and out["checked"]["hole_to_bend_t"]["measured"] == 2
    at = [float(c) for c in out["findings"][0]["at"].removeprefix("edge@").split(",")]
    assert math.dist(at, [7, at[1], 45]) == pytest.approx(2.5) and at[1] in (0, -1.6)  # on the rim of the second hole
    assert len(facts["bends"]) == 1 and facts["bends"][0].angle == pytest.approx(90) and facts["radii"] == [1.6] and facts["flats"] == 2 and facts["rest"] == [] and facts["low"] == []
    assert "design_guide('sheet_metal')" in out["findings"][0]["source"] and "hole_to_bend_t" in out["advice"]
    again, _ = _sheet(_bracket(holes=[(9.5, 15, 5), (7, 45, 5)]), hole_to_bend_t=1.8)  # 1.8 x 1.6 = 2.88
    assert again["ok"] is True and again["findings"] == [] and again["checked"]["hole_to_bend_t"]["source"] == "your limits"


def test_small_holes_edges_and_webs():
    out, _ = _sheet(_bracket(holes=[(40, 30, 1.2), (76, 30, 5), (40, 40, 8), (48.5, 40, 6)]))
    assert _of(out, "hole_diameter_t") == [("fail", 1.2, 1.6)]
    assert _of(out, "hole_to_edge_t") == [("fail", 1.5, 3.2)]  # 80 - 76 - 2.5
    assert _of(out, "edge_distance_d") == [("warn", 4, 10)]
    assert _of(out, "web_t") == [("fail", 1.5, 3.2)]  # 8.5 - 4 - 3
    assert [f["severity"] for f in out["findings"]] == ["fail", "fail", "fail", "warn"]
    # a slot of 20 x 1.4: its width counts, and its long side is 2 mm from the bend. SolidWorks runs round the far side of the sheet
    # the other way, and may start at any corner
    for turn in range(4):
        flat, _ = _sheet(_blank([(30, 20), (50, 20), (50, 21.4), (30, 21.4)], back=lambda x, k=turn: (x[k:] + x[:k])[::-1]), t=2)
        assert _of(flat, "hole_diameter_t") == [("fail", 1.4, 2)] and {k: v["measured"] for k, v in flat["checked"].items() if v["measured"]} == {"hole_diameter_t": 1, "hole_to_edge_t": 1}
    slot, _ = _sheet(_bracket(slots=[(3.6, 5, 20, 40)]))
    assert _of(slot, "hole_diameter_t") == [("fail", 1.4, 1.6)] and _of(slot, "hole_to_bend_t") == [("fail", 2, 4)] and "edge_distance_d" not in slot["advice"]


def test_the_narrowest_place_of_an_opening():
    ell = [(30, 20), (50, 20), (50, 21), (31, 21), (31, 40), (30, 40)]
    keyhole = [(30, 30), (30, 40), (38, 40), (38, 30), (34.5, 30), (34.5, 10), (33.5, 10), (33.5, 30)]
    window = [(1, 0), (20, 0), (20, 20), (0, 20), (0, 1)]  # a corner cut off by 1 mm is no narrow place
    taper = [(0, 0), (30, -1), (30, 2), (0, 1)]
    waist = [(0, 0), (5, 3), (10, 0), (10, 10), (5, 5), (0, 10)]  # two teeth, 2 mm apart
    tooth = [(0, 0), (10, 0), (10, 10), (5, 1.5), (0, 10)]
    disc = [(3 * math.cos(math.radians(a)), 3 * math.sin(math.radians(a))) for a in range(0, 360, 3)]
    for pts, width in ((ell, 1), (keyhole, 1), (window, 20), (taper, 1), (waist, 2), (tooth, 1.5), (disc, 6), ([(0, 0), (20, 0), (20, 1.4), (0, 1.4)], 1.4)):
        assert dfm._narrowest(pts) == dfm._narrowest(pts[::-1]) == pytest.approx(width, abs=0.02)
    out, _ = _sheet(_blank(ell), t=2)
    assert _of(out, "hole_diameter_t") == [("fail", 1, 2)] and out["ok"] is False and out["checked"]["hole_diameter_t"]["measured"] == 1
    # a C round a hole: the middle of its box is the middle of the hole, that of its area is not
    c = [(-8, -8), (8, -8), (8, -4), (-4, -4), (-4, 4), (8, 4), (8, 8), (-8, 8)]
    out, _ = _sheet(_blank([(50 + x, 30 + z) for x, z in c], [50, 30, 2]), t=2)
    assert {k: out["checked"][k]["measured"] for k in ("hole_diameter_t", "web_t")} == {"hole_diameter_t": 2, "web_t": 1}
    assert _of(out, "web_t") == [("fail", 2, 4)] and out["checked"]["hole_diameter_t"]["tightest"]["value"] == 4


@pytest.mark.parametrize("halves", [(), ("halves",)])
def test_round_blanks_and_holes_in_two_halves(halves):
    # a lid of 100 mm in 2 mm sheet: 50 - 20 - 3 = 27 mm from the hole to the edge; the far corner of a square window lies at (20, 5)
    out, facts = _sheet(_blank([20, 0, 3, *halves], outline=[0, 0, 50, *halves]), t=2)
    tight = {k: v["tightest"]["value"] for k, v in out["checked"].items() if v["measured"]}
    assert out["ok"] is True and tight == {"hole_diameter_t": 6, "hole_to_edge_t": 27, "edge_distance_d": 30} and facts["rest"] == [] and facts["flats"] == 1
    out, _ = _sheet(_blank([(10, -5), (20, -5), (20, 5), (10, 5)], outline=[0, 0, 50, *halves]), t=2)
    assert out["checked"]["hole_to_edge_t"]["tightest"]["value"] == pytest.approx(50 - math.hypot(20, 5), abs=1e-3)
    out, _ = _sheet(_blank([95, 30, 3, *halves]), t=2)
    assert _of(out, "hole_to_edge_t") == [("fail", 2, 4)] and _of(out, "edge_distance_d") == [("warn", 5, 12)] and out["findings"][0]["what"].startswith("hole of 6 mm")
    # a hole about the centre of a rounded corner, 4 mm from the arc: the chords of the arc must not make it 3.999
    arc = [(90 + 10 * math.cos(math.radians(a)), 50 + 10 * math.sin(math.radians(a))) for a in range(0, 91, 2)]
    out, _ = _sheet(_blank([90, 50, 5.996, *halves], outline=[(0, 0), (100, 0), *arc, (0, 60)]), t=2)
    assert out["checked"]["hole_to_edge_t"]["tightest"]["value"] == pytest.approx(4, abs=0.0025) and _of(out, "hole_to_edge_t") == []


def test_a_fastener_is_judged_by_its_hole_not_by_its_countersink():
    for sink in ("cone", "cylinder"):  # 4.3 mm, 9 mm wide at the top, 10 mm from the edge of 3 mm sheet
        m = Model()
        top, foot = [("o", [90, 0, 30], [0, 1, 0], 4.5)], [("o", [90, -3, 30], [0, 1, 0], 2.15)]
        mid, step = [("o", [90, -2, 30], [0, 1, 0], 2.15)], [("o", [90, -2, 30], [0, 1, 0], 4.5)]
        what = {"point": [90, 0, 30], "way": [0, 1.0, 0], "hollow": True}
        if sink == "cone":
            m.add("cone", [top, mid], **what)
        else:
            m.add("cylinder", [top, step], radius=4.5, **what)
            m.add("plane", [step, mid], point=[90, -2, 30], way=[0, 1.0, 0])
        m.add("cylinder", [mid, foot], radius=2.15, **what)
        for side, y, rim in ((0, 0.0, top), (1, -3.0, foot)):
            m.add("plane", [[[0, y, 0], [100, y, 0], [100, y, 60], [0, y, 60]], rim], point=[0, y, 0], way=[0, 1.0 - 2 * side, 0])
        out, facts = _sheet(m.faces, t=3)
        assert out["checked"]["edge_distance_d"]["tightest"] == {"value": 10, "limit": 8.6, "unit": "mm"} and _of(out, "edge_distance_d") == []
        assert _of(out, "hole_to_edge_t") == [("fail", 5.5, 6)] and facts["rest"] == []  # the strip beside the wide end is that narrow


def test_a_slot_beside_a_rounded_end_is_no_bend():
    """A link of 2 mm sheet, 60 mm between centres: a slot of radius 3 in ends of radius 5 leaves 2 mm, one thickness."""
    m, sides = Model(), {}
    for r, hollow in ((3.0, True), (5.0, False)):
        for y in (0.0, -2.0):
            arc = lambda x, a, r=r, y=y: dfm.Edge("circle", [[x + r * math.cos(q), y, r * math.sin(q)] for q in (math.radians(a + 180 * k / 40) for k in range(41))], [x, y, 0.0], r)
            sides[r, y] = [m._edge(([0.0, y, -r], [60.0, y, -r])), arc(60.0, -90), m._edge(([60.0, y, r], [0.0, y, r])), arc(0.0, 90)]
        for k, (e, f) in enumerate(zip(sides[r, 0.0], sides[r, -2.0])):
            loop = [e, (e.points[0], f.points[0]), f, (e.points[-1], f.points[-1])]
            if k % 2:
                m.add("cylinder", [loop], point=[60.0 * (k == 1), 0.0, 0.0], way=[0.0, 1.0, 0.0], radius=r, hollow=hollow)
            else:
                m.add("plane", [loop], point=list(e.points[0]), way=[0.0, 0.0, (k - 1.0) * (-1 if hollow else 1)])
    for y in (0.0, -2.0):
        m.add("plane", [sides[5.0, y], sides[3.0, y]], point=[0.0, y, 0.0], way=[0.0, y + 1, 0.0])
    out, facts = _sheet(m.faces, t=2)
    assert facts["bends"] == [] and facts["rest"] == [] and _of(out, "hole_to_edge_t") == [("fail", pytest.approx(2, abs=0.003), 4)]
    narrow, facts = _sheet(_bracket(width=3, base=30, flange=30, t=2, r=2), t=2)  # a strip whose side faces are larger than its flats is bent all the same
    assert len(facts["bends"]) == 1 and narrow["checked"]["flange_t"]["measured"] == 2


def test_flange_height_is_the_outside_one_and_radii_have_limits():
    for height, ok in ((3.4, False), (4.8, True), (8.4, True)):  # 5, 6.4 and 10 mm outside; 4 t = 6.4
        out, _ = _sheet(_bracket(flange=height))
        assert _of(out, "flange_t") == ([] if ok else [("fail", 5, 6.4)]) and out["ok"] is ok and out["checked"]["flange_t"]["measured"] == 2
    out, _ = _sheet(_bracket(), bend_radius_t=2.5)
    assert _of(out, "bend_radius_t") == [("fail", 1.6, 4)]
    found, _ = dfm._sheet_readings(_bracket(r=4), 1.6, LIMITS | {"bend_radius_t": 1.5}, 3.0)  # 6061-T6: 2.4 is tight, 4.8 comfortable
    assert [(r.value, r.limit, dfm._breaks(r, dfm.RULES["sheet_metal"][r.rule])) for r in found if r.rule == "bend_radius_t"] == [(4, pytest.approx(2.4), "warn")]
    assert "bend_radius_t" not in _sheet(_bracket())[0]["checked"]  # nothing is known, so it is not said to be checked


def test_a_low_flange_is_found_whatever_parts_its_bend():
    whole, two = [(0, 60)], [(0, 20), (40, 60)]
    each = lambda stretches: [[s] for s in stretches]
    slit = [(0, 29), (31, 60)]
    for name, faces, low, bends in (("a window across the bend", _folded([two], [two], two), 1, 2), ("a rail with two tabs", _folded(each(two), [two], two), 1, 2),
                                    ("a flange slit down to the bend", _folded([whole], each(slit), whole), 2, 1)):
        out, facts = _sheet(faces)
        assert _of(out, "flange_t") == [("fail", 5, 6.4)] * low and out["ok"] is False, name
        assert len(facts["bends"]) == bends and all(b.angle == pytest.approx(90) for b in facts["bends"]) and facts["low"] == [], name
    # a hem is measured from its outside; where the angle of a bend is not known, a flat that is high enough by itself passes
    for angle, height, value in ((180, 3.4, 5), (None, 3.4, None), (None, 8.4, 6.8)):
        faces = _bracket(flange=height)
        bends = dfm._bends(faces, 1.6)
        bends[0].angle = angle
        flat = next(i for i, f in enumerate(faces) if f.kind == "plane" and abs(f.way[0]) == 1)
        r = dfm._flange_reading(dfm._Sheet(faces, flat, bends, 1.6), 6.4)
        assert r is None if value is None else r.value == pytest.approx(value) and ("hem" in r.what) is (angle == 180)
    s = dfm._Sheet(faces, flat, bends, 1.6)
    n, e, (_, line) = s.lines[0]
    s.lines.append((n, e, (None, [(x + 30, y + 30) for x, y in line])))  # one with bends at two sides has no height
    assert not s.hangs()


def test_a_flange_that_is_low_in_one_place_and_cut_outs_in_the_bend():
    faces = _bracket(flange=20)
    for f in faces:  # a notch from the free edge down to 2 mm over the bend, on both sides of the flange
        if f.kind == "plane" and abs(f.way[0]) == 1 and f.point[1] == 1.6:
            x = f.point[0]
            pts = [[x, 1.6, 0], [x, 20, 0], [x, 20, 20], [x, 3.6, 20], [x, 3.6, 40], [x, 20, 40], [x, 20, 60], [x, 1.6, 60]]
            f.loops[0].edges = [dfm.Edge("line", [a, b], sides=[faces.index(f)]) for a, b in zip(pts, pts[1:])] + [e for e in f.loops[0].edges if len(e.sides) == 2]
    out, _ = _sheet(faces)
    assert _of(out, "flange_t") == [("warn", 5.2, 6.4)] and out["ok"] is True  # 2 + 1.6 + 1.6
    faces = _bracket()
    outer = next(f for f in faces if f.kind == "cylinder" and f.radius == 3.2)
    i = faces.index(outer)
    a = outer.loops[0].edges[0]
    parts = [dfm.Edge("line", [[1.6, -1.6, z1], [1.6, -1.6, z2]], sides=list(a.sides)) for z1, z2 in ((0, 20), (30, 60))]
    bite = dfm.Edge("other", [[1.6, -1.6, 20], [0, -1.2, 25], [1.6, -1.6, 30]], sides=[i])
    hole = dfm.Edge("other", [[-0.6, -0.6, 45], [-0.6, -0.7, 46], [-0.6, -0.6, 45]], sides=[i])
    outer.loops[0].edges = [parts[0], bite, parts[1], *outer.loops[0].edges[1:]]
    outer.loops.append(dfm.Loop(False, [hole]))
    found = list(dfm._bend_openings(faces, dfm._bends(faces, 1.6), 4))
    assert [(r.what, r.severity, r.value) for r in found] == [("cut-out that runs into the bend", "warn", 0), ("hole in the bend itself", "fail", 0)]


def test_a_flat_blank_and_a_form():
    m = Model()
    rims = m.hole([20, 0, 20], [0, 1, 0], 3, 2)
    dimple = [[("o", [50, 0, 20], [0, 1, 0], 6)], [("o", [50, -2, 20], [0, 1, 0], 6)]]
    lip = [("o", [50, -0.5, 20], [0, 1, 0], 5.5)]
    dome = [[("o", [50, y, 20], [0, 1, 0], 5.5)] for y in (-5, -7)]
    m.add("other", [dimple[0], lip])  # pressed down by 5 mm: a rounding inside the thickness, then a straight wall that leaves it
    for a, b in zip((lip, dimple[1]), dome):
        m.add("cylinder", [a, b], point=[50, 0, 20], way=[0, 1.0, 0], radius=5.5)
        m.add("plane", [b], point=[50, b[0][1][1], 20], way=[0, 1.0, 0])
    for side, y in ((0, 0.0), (1, -2.0)):
        m.add("plane", [[[0, y, 0], [100, y, 0], [100, y, 40], [0, y, 40]], rims[side], dimple[side]], point=[0, y, 0], way=[0, 1.0 - 2 * side, 0])
    out, facts = _sheet(m.faces, t=2)
    assert out["ok"] is True and facts["flats"] == 1 and facts["bends"] == []
    assert out["checked"]["hole_diameter_t"]["measured"] == 1 and out["checked"]["hole_to_edge_t"]["measured"] == 2  # the form has no diameter to punch
    assert facts["forms"] == 5 and facts["rest"] == []
    assert out["checked"]["hole_to_bend_t"]["measured"] == 0 and out["checked"]["web_t"]["tightest"]["value"] == 21  # 30 - 3 - 6


def _pocket(depth=18.0, corner=0.0, boss=False, chamfer=0.0, draft=0.0) -> list[dfm.Face]:
    """A flat face at z = 0 with a rectangular pocket of 40 x 20 (or a boss of that size) and its walls. chamfer: of the rim, 45
    degrees; draft: by how much each wall leans in at the bottom."""
    m, z, far = Model(), [0.0, 0.0, 1.0], depth if boss else -depth
    levels = [(0.0, chamfer), *([(-chamfer, 0.0)] if chamfer else []), (far, -draft)]  # height, how much larger the outline is there
    rims = []
    for h, o in levels:
        x1, x2, y1, y2, r = -o, 40.0 + o, -o, 20.0 + o, corner + o if corner else 0.0
        box, rim = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)], []
        for k, (x, y) in enumerate(box):
            if r:
                c = [x + (r if x == x1 else -r), y + (r if y == y1 else -r), h]
                pts = [[c[0] - r * math.cos(q), c[1] - r * math.sin(q), h] for q in (math.pi / 2 * (k + i / 30) for i in range(31))]
                rim.append(dfm.Edge("circle", pts, c, r))
            nx, ny = box[(k + 1) % 4]
            tx, ty = tt._unit([nx - x, ny - y])
            rim.append(m._edge(([x + r * tx, y + r * ty, h], [nx - r * tx, ny - r * ty, h])))
        rims.append(rim)
    m.add("plane", [[[-50.0, -50.0, 0.0], [90.0, -50.0, 0.0], [90.0, 70.0, 0.0], [-50.0, 70.0, 0.0]], rims[0]], point=[0.0, 0.0, 0.0], way=z)
    for one, two in zip(rims, rims[1:]):
        for a, b in zip(one, two):
            loop = [a, (a.points[0], b.points[0]), b, (a.points[-1], b.points[-1])]
            if a.kind == "line":
                way = tt._unit(dfm._cross(dfm._sub(a.points[-1], a.points[0]), dfm._sub(a.points[0], b.points[0])))
                m.add("plane", [loop], point=a.points[0], way=way if boss else [-c for c in way])
            else:
                round_ = {"kind": "cylinder", "radius": b.radius} if a.radius == b.radius else {"kind": "cone"}
                m.add(loops=[loop], way=z, hollow=not boss, point=a.centre, **round_)
    return m.faces


def test_inside_corners_of_a_pocket():
    rules = {"corner_depth_r": 6.0, "hole_depth_d": 5.0}
    sharp = dfm._report("machined", list(dfm._corner_readings(_pocket(), 6)), rules, None, {})
    assert [(f["value"], f["limit"], f["what"]) for f in sharp["findings"]] == [(0, 3, "sharp inside corner 18 mm deep")] * 4  # 18 / 6
    assert {f["at"] for f in sharp["findings"]} == {"edge@0,0,-9", "edge@40,0,-9", "edge@40,20,-9", "edge@0,20,-9"} and "spark erosion" in sharp["advice"]["corner_depth_r"]
    for r, ok in ((5, True), (2, False)):
        found = list(dfm._corner_readings(_pocket(corner=r), 6))
        assert [(x.value, x.limit) for x in found] == [(r, 3)] * 4 and dfm._report("machined", found, rules, None, {})["ok"] is ok
    assert list(dfm._corner_readings(_pocket(boss=True), 6)) == [] and list(dfm._corner_readings(_pocket(boss=True, corner=5), 6)) == []


def _block(outline, depth=20.0) -> Model:
    """A block standing on z = 0, its outline given as corners (x, y), counter-clockwise."""
    m = Model()
    top, low = ([[float(x), float(y), h] for x, y in outline] for h in (depth, 0.0))
    for k in range(len(top)):
        a, b, c, d = top[k - 1], top[k], low[k], low[k - 1]
        m.add("plane", [[a, b, c, d]], point=a, way=tt._unit([b[1] - a[1], a[0] - b[0], 0.0]))
    for pts, way in ((top, 1.0), (low[::-1], -1.0)):
        m.add("plane", [pts], point=pts[0], way=[0.0, 0.0, way])
    return m


def test_corners_below_a_chamfer_with_draft_and_unread():
    for shape, r in (({"chamfer": 1.0}, 5), ({"draft": 1.0}, 4), ({"chamfer": 1.0, "draft": 1.0}, 4)):
        missed = []
        found = list(dfm._corner_readings(_pocket(corner=5, **shape), 6, missed))
        assert [(x.value, x.limit) for x in found] == [(r, 3)] * 4 and missed == []
        found = list(dfm._corner_readings(_pocket(**shape), 6, missed))
        assert [(x.value, x.limit, x.what) for x in found] == [(0, 3, "sharp inside corner 18 mm deep")] * 4 and missed == []
    faces = _pocket(corner=5)
    for f in faces:  # a rounding of constant radius along a corner between leaning walls leans as well, and ends in an ellipse
        if f.kind == "cylinder":
            f.way, f.radius = tt._unit([0.1, 0.1, 1.0]), 2.5
    assert [(x.value, x.limit) for x in dfm._corner_readings(faces, 6, missed)] == [(2.5, 3)] * 4 and missed == []
    faces = _pocket(corner=5)
    for f in faces:  # a wall of a kind that is not read is not passed over
        f.kind = "other" if f.kind == "cylinder" else f.kind
    assert list(dfm._corner_readings(faces, 6, missed)) == [] and missed == [(e, "corner_depth_r") for e in faces[0].loops[1].edges if e.kind == "circle"]


def test_inside_corners_that_are_open_at_an_end():
    ell = _block([(0, 0), (40, 0), (40, 20), (20, 20), (20, 40), (0, 40)])
    slot = _block([(0, 0), (60, 0), (60, 40), (40, 40), (40, 10), (20, 10), (20, 40), (0, 40)])
    # a T-slot: 10 wide at the top, 20 wide at y = 10 to 20. A cutter that comes from the top does not get into its four corners
    tee = _block([(0, 0), (60, 0), (60, 40), (35, 40), (35, 20), (40, 20), (40, 10), (20, 10), (20, 20), (25, 20), (25, 40), (0, 40)])
    for m, n in ((ell, 0), (slot, 0), (tee, 4)):
        assert list(dfm._corner_readings(m.faces, 6)) == [] and [(e.kind, rule) for e, rule in dfm._shut_in(m.faces, [], 6)] == [("line", "corner_depth_r")] * n
    corners = {tuple(e.middle()[:2]) for e, _ in dfm._shut_in(tee.faces, [], 6)}
    assert corners == {(20, 10), (40, 10), (40, 20), (20, 20)}
    # a keyway of radius 4 in a round shaft, 40 between the centres of its ends: more than 24 mm deep is too deep to come in along it
    for foot, ends, n in ((-5.0, (0, 40), 2), (10.0, (0, 40), 0), (-5.0, (0,), 0)):  # the last is open at the far end
        m, top, y = Model(), 29.7, [0.0, 1.0, 0.0]
        for z in (4.0, -4.0):
            m.add("plane", [[[0.0, foot, z], [40.0, foot, z], [40.0, top, z], [0.0, top, z]]], point=[0.0, foot, z], way=[0.0, 0.0, -z / 4])
        for x in ends:
            low, high = (m._edge(("o", [x, h, 0], y, 4, *((180, 360) if x else (0, 180)))) for h in (foot, top))
            m.add("cylinder", [[low, (low.points[-1], high.points[-1]), high, (high.points[0], low.points[0])]], point=[float(x), foot, 0.0], way=y, radius=4.0, hollow=True)
            assert max(p[0] for p in low.points) == pytest.approx(44 if x else 0) and all(len(e.sides) == 2 for e in m.faces[-1].edges() if e.kind == "line")
        assert [(f.kind, rule) for f, rule in dfm._shut_in(m.faces, [], 6)] == [("cylinder", "corner_depth_r")] * n
    pocket = _pocket()
    read = [r.ref for r in dfm._corner_readings(pocket, 6)]
    assert len(read) == 4 and dfm._shut_in(pocket, read, 6) == [] and len(dfm._shut_in(pocket, [], 6)) == 4


def test_hole_depth_and_what_is_no_hole():
    m = Model()
    m.hole([0, 0, 20], [0, 0, 1], 2.15, 20)  # 4.3 mm through 20 mm
    m.hole([30, 0, 20], [0, 0, 1], 5, 5)  # a counterbore over a pilot hole
    m.hole([30, 0, 15], [0, 0, 1], 2.5, 15)
    m.hole([60, 0, 5], [0, 0, 1], 5, 5)  # two lugs in line
    m.hole([60, 0, 45], [0, 0, 1], 5, 5)
    m.add("cylinder", [[("o", [90, 0, 30], [0, 0, 1], 3, 0, 90)], [("o", [90, 0, 0], [0, 0, 1], 3, 0, 90)]], point=[90, 0, 0], way=[0, 0, 1.0], radius=3, hollow=True)
    area = lambda f: 2 * math.pi * f.radius * (dfm._reach(f, [0, 0, 1.0])[1] - dfm._reach(f, [0, 0, 1.0])[0]) * (0.25 if f.point[0] == 90 else 1)
    found = dfm._worst(list(dfm._drill_readings(m.faces, area, 4)), dfm.RULES["machined"])
    assert sorted((round(r.value, 3), r.what) for r in found) == [(0.5, "hole of 10 mm, 5 mm deep")] * 3 + [(3, "hole of 5 mm, 15 mm deep"), (4.651, "hole of 4.3 mm, 20 mm deep")]
    out = dfm._report("machined", found, {"corner_depth_r": 6, "hole_depth_d": 4}, {"hole_depth_d": 4}, {})
    assert [(f["value"], f["limit"], f["unit"], f["source"]) for f in out["findings"]] == [(4.651, 4, "x diameter", "your limits")]
    assert out["findings"][0]["at"] == "face@0,0,20" and out["checked"]["corner_depth_r"]["measured"] == 0
    # a round hole in a flat face has no corners, in one piece or in two halves; a deep one that is open along its side is not passed over
    for n, halves in ((1, ()), (2, ("halves",))):
        plate = _blank([20, 30, 3, *halves], t=20)
        assert list(dfm._corner_readings(plate, 6)) == []
        (hole,) = dfm._drill_readings(plate, lambda f, n=n: math.pi * 6 * 20 / n, 5)
        assert (round(hole.value, 3), hole.what) == (3.333, "hole of 6 mm, 20 mm deep") and dfm._shut_in(plate, [hole.ref], 1) == []
    for depth, n in ((30, 0), (42, 1)):  # a taper from 8 to 7 mm
        m, missed = Model(), []
        m.add("cone", [[("o", [0, 0, 0], [0, 0, 1], 4)], [("o", [0, 0, -depth], [0, 0, 1], 3.5)]], way=[0, 0, 1.0], hollow=True)
        assert list(dfm._drill_readings(m.faces, lambda _: 0, 5, missed)) == [] and [k for _, k in missed] == ["hole_depth_d"] * n
    for share, limit, n in ((0.7, 3, 1), (0.7, 4, 0), (0.5, 3, 0)):
        missed = []
        wall = [f for f in _blank([20, 30, 3], t=20) if f.kind == "cylinder"]
        assert list(dfm._drill_readings(wall, lambda f, x=share: math.pi * 6 * 20 * x, limit, missed)) == [] and [k for _, k in missed] == ["hole_depth_d"] * n


def test_overhangs():
    up = [0, 0, 1.0]
    lean = lambda deg: [math.sin(math.radians(deg)), 0, -math.cos(math.radians(deg))]  # faces down, that far from a ceiling
    assert [round(dfm._steep(n, up), 6) for n in ([0, 0, -1.0], lean(30), [1.0, 0, 0], [0, 0, 1.0])] == [0, 30, 90, 180]
    tri = lambda at, size: [[at, 0, 0], [at + size, 0, 0], [at, size, 0]]
    low, share, where = dfm._overhang([(tri(0, 2), lean(20)), (tri(10, 4), lean(40)), (tri(20, 6), lean(45)), (tri(30, 2), up)], up, 45)
    assert low == pytest.approx(20) and share == pytest.approx((2 + 8) / (2 + 8 + 18 + 2)) and where == pytest.approx([10 + 4 / 3, 4 / 3, 0])
    assert dfm._overhang([(tri(0, 2), lean(45))], up, 45) is None  # 45 degrees prints


def test_alloys_the_guide_has_a_radius_for():
    assert dfm._alloy("6061-T6 (SS)") == (1.5, 3) and dfm._alloy("5052-H32") == (0.5, 1) and dfm._alloy("7075-T6, Plate (SS)") == (5, 9)
    assert dfm._alloy("AISI 304") == dfm._alloy("AISI 316L Stainless Steel") == dfm._alloy("AISI Type 316L stainless steel") == (0.5, 1)
    assert [dfm._alloy(x) for x in ("6061-O (SS)", "6061-T4 (SS)", "AISI 3130", "AISI 4130", "Ti-6Al-4V Solution treated and aged (SS)", None, "")] == [None] * 7


def test_limits_and_arguments_are_checked_first():
    def refused(match, **kw):
        with pytest.raises(SwError, match=match):
            dfm.dfm_check(**kw)

    refused("hole_depth_d is not a limit for 'sheet_metal'. It takes hole_to_bend_t", process="sheet_metal", limits={"hole_depth_d": 4})
    refused("flange_t has to be a positive number", process="sheet_metal", limits={"flange_t": -1})
    for rule in ("corner_depth_r", "hole_depth_d"):
        refused(rule + " has to be a positive number .a large one", process="machined", limits={rule: 0})
    assert dfm._limits("sheet_metal", {"web_t": 0})["web_t"] == 0 == dfm._limits("printed", {"overhang_deg": 0})["overhang_deg"]
    refused("give 2 positive sizes", process="sheet_metal", stock=[1000])
    refused("give 3 positive sizes", process="printed", stock=[200, 200])
    refused("gauge_table is for process='sheet_metal'", process="printed", gauge_table="steel")
    refused("up is the build direction", process="machined", up="+x")
    refused("give the build direction as", process="printed", up="north")
    assert dfm._up("-y") == [0, -1, 0] and dfm._up("z") == [0, 0, 1] and dfm._up("0,3,4") == [0, 0.6, 0.8]


def test_sheet_against_a_gauge_table():
    table = {"k_factor": 0.44, "gauges": [{"gauge": "Gauge 14", "thickness_mm": 1.6, "bend_radii_mm": [1.6, 3.2]}, {"gauge": "Gauge 12", "thickness_mm": 2.0, "bend_radii_mm": [2.0]}]}
    def compare(t, radii, k):
        out, skipped = {"ok": True, "findings": [], "checked": {}}, []
        dfm._compare_gauge(out, table, t, radii, k, "body:B", "shop.xlsx", skipped)
        return out, skipped

    out, skipped = compare(1.6, [1.6], 0.44)
    assert out["ok"] and out["findings"] == [] and out["checked"]["gauge_table"] == {"source": "shop.xlsx", "gauge": "Gauge 14"} and skipped == []
    out, _ = compare(1.6, [1.6, 2.0], 0.5)
    assert [(f["rule"], f["severity"], f["value"], f["limit"]) for f in out["findings"]] == [("gauge_radius", "fail", 2.0, [1.6, 3.2]), ("k_factor", "warn", 0.5, 0.44)] and not out["ok"]
    assert compare(1.8, [2], 0.44)[0]["findings"][0]["limit"] == [1.6, 2.0]
    three = {"gauges": [{"gauge": str(t), "thickness_mm": t, "bend_radii_mm": []} for t in (2.0, 1.5, 1.2)]}
    dfm._compare_gauge(out := {"ok": True, "findings": [], "checked": {}}, three, 1.6, [], None, "body:B", "shop.xlsx", [])
    assert out["findings"][0]["limit"] == [1.5, 1.2, 2.0]  # equally near are the thinner ones first, whatever the last digit of a difference is
    (text, rules), = compare(2.0, [2.0], None)[1]
    assert text.startswith("K-factor: the table") and rules == ("k_factor",)
    assert compare(2.0, [], None)[1] == [] and compare(2.0, [], 0.5)[0]["findings"] == []  # nothing is bent
    table["gauges"][1]["bend_radii_mm"] = []  # a row without radii: sheet_metal_base bends that sheet with any
    out, skipped = compare(2.0, [2.0, 5.0], 0.44)
    assert out["ok"] and out["findings"] == [] and skipped == [("bend radii: the table lists none for Gauge 12, so they were not compared", ())]
    assert [f["rule"] for f in compare(2.0, [2.0], 0.5)[0]["findings"]] == ["k_factor"] and compare(2.0, [], 0.44)[1] == []


def _closed(faces: list[dfm.Face]) -> list[dfm.Face]:
    """Those faces with one more, square to it, at every edge of a flat one that has nothing beside it yet."""
    for i, f in enumerate(list(faces)):
        for e in f.edges() if f.kind == "plane" else ():
            if e.beside(i) is None:
                e.sides.append(len(faces))
                faces.append(dfm.Face("plane", [dfm.Loop(True, [e])], point=e.points[0], way=tt._unit(dfm._cross(dfm._sub(e.points[-1], e.points[0]), f.way))))
    return faces


class _Printed:
    """A body as the check for printing reads it, in metres: flat faces as (outward normal, height, area in mm2), and curved ones."""

    def __init__(self, *flats, curved=()):
        self.flats, self.curved, self.Name = flats, curved, "Part"

    def GetFaces(self):
        plane = [SimpleNamespace(Normal=n, GetArea=lambda a=a: a / 1e6, GetSurface=lambda n=n, h=h: SimpleNamespace(IsPlane=lambda: True, PlaneParams=[*n, 0, 0, h / 1000]))
                 for n, h, a in self.flats]
        return plane + [SimpleNamespace(GetArea=lambda: 1e-4, GetTessTriangles=lambda _, t=t: t[0], GetTessNorms=lambda t=t: t[1],
                                        GetClosestPointOn=lambda *p: p, GetSurface=lambda: SimpleNamespace(IsPlane=lambda: False)) for t in self.curved]

    def GetExtremePoint(self, x, y, z):
        return (True, 0, 0, max(h * z for _, h, _ in self.flats) * z / 1000)


@pytest.fixture
def checked(monkeypatch):
    """dfm_check on made-up bodies: lists of faces, or _Printed ones."""

    def blank(action, body, blanks, t, k):
        name = body.removeprefix("body:")
        if name not in blanks:
            raise SwError("The part does not flatten (it cuts itself). Check the flanges with list_features.")
        return {"body": name, "flat_size_mm": blanks[name], "thickness": t, "default_k_factor": k}

    def check(process, *bodies, material=None, t=1.6, blanks=None, k=None, **kw):
        there = [b if isinstance(b, _Printed) else SimpleNamespace(Name=f"Body{n + 1}", faces=b) for n, b in enumerate(bodies)]
        for name, new in {"SW": SimpleNamespace(cast=lambda o, _: o, cast_all=lambda o, _: list(o), active=lambda _: None), "_chosen": lambda *_: there, "_material": lambda _: material,
                          "_read": lambda b: b.faces, "_sheet_metal_feature": lambda _: None, "_flat_patterns": lambda _: [], "unfolded_note": lambda _: None, "_face_area": lambda f: 2 * math.pi * f.radius * 20,
                          "_sheet_bodies": lambda _: [(b.Name, SimpleNamespace(GetDefinition=lambda: SimpleNamespace(Thickness=t / 1000)), None) for b in there if b.faces is not None],
                          "flat_pattern": lambda action, body: blank(action, body, blanks or {}, t, k)}.items():
            monkeypatch.setattr(dfm, name, new)
        monkeypatch.setattr(dfm.g, "face_info", lambda *_: {"point": [0, 0, 0]})
        monkeypatch.setattr(dfm.g, "iter_features", lambda _: [])
        return dfm.dfm_check(process=process, **kw)

    return check


def test_sheet_is_not_ok_while_a_rule_could_not_be_applied(checked):
    given = {"bend_radius_t": 1.0}
    bracket = _closed(_bracket())
    good = checked("sheet_metal", bracket, limits=given)
    assert list(good)[:3] == ["process", "ok", "findings"] and good["ok"] is True and "incomplete" not in good
    for kw in ({"material": "5052-H32"}, {"limits": {"bend_radius_t": 0}}):
        assert checked("sheet_metal", bracket, **kw)["ok"] is True
    # no limit is known for the radius: nothing fails, and it is not ok
    out = checked("sheet_metal", bracket, material="AISI 1020")
    assert list(out)[:3] == ["process", "ok", "incomplete"] and out["ok"] is False and out["findings"] == [] and out["incomplete"] == ["bend_radius_t"]
    assert out["not_checked"][0].startswith("bend radii: no limit is known for AISI 1020; give limits=")
    assert checked("sheet_metal", _blank(), t=2)["ok"] is True  # nothing is bent
    # a face that is no flat, bend or cut edge, such as a lofted bend: whatever is beside it was not measured
    faces = _closed(_bracket())
    faces[-1].kind = "other"
    faces[-1].loops[0].edges.append(dfm.Edge("line", [[80.0, 0.0, 0.0], [90.0, 9.0, 0.0]]))
    out = checked("sheet_metal", faces, limits=given)
    assert out["ok"] is False and set(out["incomplete"]) == set(dfm.RULES["sheet_metal"]) and "1 face(s) that were not recognised" in " ".join(out["not_checked"])
    # an edge of a flat side that SolidWorks names only one face for: a cut-out there would go unseen
    out = checked("sheet_metal", _bracket(), limits=given)
    assert out["ok"] is False and out["not_checked"][0].startswith("Body1: what lies beyond 12 edges")
    # one body of two is no sheet metal, or has no flat sides that can be told
    out = checked("sheet_metal", bracket, None, limits=given)
    assert out["ok"] is True and out["not_checked"][0] == "Body2: not a sheet metal body"
    out = checked("sheet_metal", bracket, [f for f in _bracket() if f.kind != "cylinder"][:1], limits=given)
    assert out["ok"] is False and "Body2: its flat sides were not recognised" in " ".join(out["not_checked"])


def test_blank_and_gauge_table_of_every_body(checked, monkeypatch):
    monkeypatch.setattr(dfm, "_gauge", lambda _: {"k_factor": 0.44, "gauges": [{"gauge": "16", "thickness_mm": 1.6, "bend_radii_mm": [1.6]}]})
    one = _closed(_bracket())
    two = {"limits": {"bend_radius_t": 1.0}, "stock": [200, 100], "gauge_table": "steel"}
    out = checked("sheet_metal", one, one, blanks={"Body1": [100, 60], "Body2": [120, 60]}, k=0.44, **two)
    assert out["ok"] is True and out["blank_mm"] == {"Body1": [100, 60], "Body2": [120, 60]} and "incomplete" not in out
    out = checked("sheet_metal", one, one, blanks={"Body1": [100, 60]}, k=None, **two)
    assert out["ok"] is False and out["incomplete"] == ["k_factor", "stock", "gauge_table"] and "Body2: its blank (The part does not flatten (it cuts itself). Check the flanges with list_features)" in out["not_checked"]
    assert out["blank_mm"] == {"Body1": [100, 60]} and [s["body"] for s in out["sheets"]] == ["Body1", "Body2"]  # the rest is not lost


def test_a_corner_that_was_not_read_is_named(checked):
    assert checked("machined", _closed(_pocket(corner=5)))["ok"] is True
    for f in (odd := _closed(_pocket(corner=5))):
        f.kind = "other" if f.kind == "cylinder" else f.kind
    out = checked("machined", odd)
    assert out["ok"] is False and out["incomplete"] == ["corner_depth_r"] and out["findings"] == [] and out["not_checked"][0].startswith("4 inside corner(s)") and "edge@" in out["not_checked"][0]


def test_overhangs_count_only_where_a_part_needs_supports(checked):
    down, up, wall = [0, 0, -1.0], [0, 0, 1.0], [1.0, 0, 0]
    shed = _Printed((down, 0, 400), (up, 30, 900), (down, 20, 500), (wall, 10, 600))
    for material, limits, n, source in ((None, None, 1, "FDM"), ("AlSi10Mg LPBF (generic)", None, 1, "LPBF"), ("PA12 SLS (generic)", None, 0, "powder"),
                                        ("PA12 SLS (generic)", {"overhang_deg": 45}, 1, "your limits"), (None, {"overhang_deg": 0}, 0, "your limits")):
        out = checked("printed", shed, material=material, limits=limits)
        assert out["ok"] is (n == 0) and out["overhang_area_mm2"] == 500 * n and len(out["findings"]) == n and source in out["checked"]["overhang_deg"]["source"], material
        assert ("SLS" in out["not_checked"][0]) is (source == "powder") and ("incomplete" in out) is False
    peg = _Printed((up, 30, 900), (wall, 0, 600))  # nothing flat to stand on
    assert [f["rule"] for f in checked("printed", peg)["findings"]] == ["build_plate"] and checked("printed", peg, material="PA12 MJF (generic)")["findings"] == []
    # curved faces are judged on the triangles they are shown with; without any the part is not ok
    blind = _Printed((down, 0, 400), (up, 30, 900), curved=[(None, None)])
    out = checked("printed", blind)
    assert out["ok"] is False and out["incomplete"] == ["overhang_deg"] and out["not_checked"][0].startswith("1 curved face(s)")
    assert checked("printed", blind, limits={"overhang_deg": 0})["ok"] is True


def test_what_changes_the_model(tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "APP", registry.App(Settings(workspace=tmp_path, read_only=True, audit_enabled=False)))
    check = next(f for f, _ in registry.TOOLS if f.__name__ == "dfm_check")
    with pytest.raises(SwError, match="read-only"):
        check(process="sheet_metal", stock=[1000, 500])  # flattens the part for a moment
    with pytest.raises(guard.Refused, match="tried to connect"):  # allowed: it goes on to SolidWorks
        check(process="machined", stock=[100, 100, 100])
