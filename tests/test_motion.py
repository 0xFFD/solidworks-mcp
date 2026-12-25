"""Mechanisms led through their travel, and stacks measured in the model: what can be checked without SolidWorks."""

from __future__ import annotations

import math
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest
from test_assembly import CONSTANTS, Component, Doc, Feature, Located, mate, sw, turned_about  # noqa: F401 - sw is a fixture

from solidworks_mcp import followers as fo
from solidworks_mcp import motor_laws as ml
from solidworks_mcp import stack_model as sm
from solidworks_mcp import tools_assembly as ta
from solidworks_mcp import tools_inspect as ti
from solidworks_mcp import tools_motion as tm
from solidworks_mcp.com import SW
from solidworks_mcp.errors import SwError


def turned(deg: float) -> list[list[float]]:
    c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    return [[c, s, 0.0], [-s, c, 0.0], [0.0, 0.0, 1.0]]


class CrankSlider(tm.Drive):
    """A crank of 20 mm and a rod of 60 mm in closed form instead of in SolidWorks. `stop` is how far it turns, `leap` an angle
    at which the slider goes over to the other side in a step of more than `fine` deg."""

    def __init__(self, at: float = 0.0, stop: float = math.inf, leap: float | None = None, fine: float = 0.0):
        self.stop, self.leap, self.fine, self.other = stop, leap, fine, False
        self.now, self.solved = at, 0
        self.top = ["crank", "slider"]
        self.trail, self.jumps, self.failed = [(at, self.poses(), {})], [], at

    def poses(self) -> dict[str, tm.Pose]:
        t = math.radians(self.now)
        reach = math.sqrt(3600 - (20 * math.sin(t)) ** 2) * (-1 if self.other else 1)
        return {"crank": (turned(self.now), [0.0, 0.0, 0.0]), "slider": (turned(0), [(20 * math.cos(t) + reach) / 1000, 0.0, 0.0])}

    def solve(self, value: float) -> str:
        self.solved += 1
        if value > self.stop:
            return "LimitAngle1 cannot be met there"
        if self.leap is not None and self.at < self.leap <= value and value - self.at > self.fine:
            self.other = True
        self.now = value
        before, poses = self.trail[-1][1], self.poses()
        self.trail.append((value, poses, {n: tm._shift(before[n], poses[n]) for n in self.top}))
        return ""

    def back_to(self, mark: int) -> None:
        del self.trail[mark:]
        self.now, self.other = self.at, self.trail[-1][1]["slider"][1][0] < 0


def slider(deg: float) -> float:
    t = math.radians(deg)
    return 20 * math.cos(t) + math.sqrt(3600 - (20 * math.sin(t)) ** 2)


# ------------------------------------------------------------------------------------------------ positions


def test_positions_of_a_drive():
    assert tm._positions({"mate": "Angle1", "from": 0, "to": 180, "steps": 4}, 30) == [0, 45, 90, 135, 180]
    assert tm._positions({"mate": "D", "to": 10, "steps": 2}, 4) == [4, 7, 10] and tm._positions({"values": [5, 0, 2]}, 9) == [5, 0, 2]
    assert len(tm._positions({"to": 360}, 0)) == 13
    for bad, why in (({}, "needs to="), ({"to": 5, "values": [1]}, "not both"), ({"to": 3}, "where the mechanism stands"), ({"to": 5, "steps": 500}, "501 positions"),
                     ({"to": "far"}, "are numbers"), ({"values": []}, "0 positions"), ({"to": 5, "steps": -1}, "1 or more"), ({"to": math.inf}, "positions")):
        with pytest.raises(SwError, match=why):
            tm._positions(bad, 3)


def test_drive_is_checked():
    assert tm._check_drive({"mate": "Angle1", "to": 5}) == "mate" and tm._check_drive({"component": "A-1", "along": "x", "to": 5}) == "component"
    for bad, why in (({"to": 5}, "needs mate"), ({"mate": "A", "component": "B", "about": "x"}, "needs mate"), ({"mate": "A", "about": "x"}, "by a mate has no about"),
                     ({"component": "B", "to": 5}, "needs about"), ({"component": "B", "about": "x", "along": "y"}, "one of them"), ({"mate": "A", "speed": 5}, "no speed")):
        with pytest.raises(SwError, match=why):
            tm._check_drive(bad)


def test_what_an_angle_mate_can_tell():
    assert [tm._fold(v) for v in (0, 10, 180, 190, 350, 360, 370, -10)] == [0, 10, 180, 170, 10, 0, 10, 10]


def test_poses_there_and_back():
    pose = (turned(30), [0.1, -0.2, 0.3])
    p = [0.01, 0.02, 0.03]
    assert tm._local(pose, tm._world(pose, p)) == pytest.approx(p)
    assert tm._world(pose, [1, 0, 0], True) == pytest.approx([math.cos(math.radians(30)), 0.5, 0])
    assert tm._between([0, 0, 2], [0, 3, 0]) == 90 and tm._between([1, 0, 0], [-1, 0, 0]) == 180


# ------------------------------------------------------------------------------------------------ the travel


def test_crank_slider_positions_ratio_and_stroke():
    mv = CrankSlider(at=10)
    rows, stops, left_out = tm.sweep(mv, [0, 45, 90, 135, 180], dict)
    assert not stops and not left_out and not mv.jumps
    steps, travel, unsure = tm._motion(mv, rows, ["crank", "slider"])
    assert [s["slider"]["origin_mm"][0] for s in steps] == pytest.approx([80, 72.4517, 56.5685, 44.1674, 40], abs=1e-4)
    assert travel["slider"]["stroke_mm"] == [40, 0, 0] and "axis" not in travel["slider"] and not unsure
    assert [s["crank"]["turned_deg"] for s in steps] == pytest.approx([-10, 35, 80, 125, 170]) and travel["crank"]["axis"] == [0, 0, 1]
    # close to 90 deg the slider goes 20 mm per radian
    mv = CrankSlider(at=80)
    rows, _, _ = tm.sweep(mv, [89, 90, 91], dict)
    ratio = tm._motion(mv, rows, ["slider", "crank"])[0][1]
    assert ratio["slider"]["per_deg"]["mm"][0] == pytest.approx(-20 * math.pi / 180, abs=2e-4) and ratio["crank"]["per_deg"]["deg"] == 1


def test_long_steps_are_made_in_parts_and_whole_turns_counted():
    mv = CrankSlider()
    rows, _, _ = tm.sweep(mv, [0, 360, 720], dict)
    assert mv.solved == 1 + (2 + 8 + 11) + 12 and max(b[0] - a[0] for a, b in zip(mv.trail, mv.trail[1:])) == 30  # the first part in two short ones and eight
    assert [s["crank"]["turned_deg"] for s in tm._motion(mv, rows, ["crank"])[0]] == pytest.approx([0, 360, 720])


def test_end_of_the_travel_is_found():
    mv = CrankSlider(stop=40)
    rows, stops, left_out = tm.sweep(mv, [0, 30, 60, 90, 20], dict)
    assert [r["value"] for r in rows] == pytest.approx([0, 30, 40, 20], abs=tm._EDGE) and rows[2]["value"] <= 40
    assert stops[0]["at"] == rows[2]["value"] and stops[0]["side"] == 1 and "LimitAngle1" in stops[0]["why"] and left_out == 2


def test_jump_to_another_solution():
    # quick but steady motion is none: the slider starts slowly at the dead centre
    mv = CrankSlider()
    tm.sweep(mv, [2 * k for k in range(91)], dict)
    assert not mv.jumps
    # a solver that changes over in a long step only stays on its solution in small ones
    mv = CrankSlider(leap=50, fine=2)
    tm.sweep(mv, [10 * k for k in range(10)], dict)
    assert not mv.jumps and mv.trail[-1][1]["slider"][1][0] == pytest.approx(slider(90) / 1000)
    # one that changes over however small the step is noted, where it does
    mv = CrankSlider(leap=52, fine=0)
    tm.sweep(mv, [10 * k for k in range(10)], dict)
    (jump,) = mv.jumps
    assert jump["component"] == "slider" and jump["between"] == [51.25, 52.5] and jump["moved_mm"] > 100


@pytest.mark.parametrize("leap", [0.1, 2, 20, 40, 70, 100])
def test_jump_in_the_first_steps(leap):
    """Nothing has been seen of the motion yet, and still a leap is avoided or named: 360 deg in the twelve steps of the default."""
    mv = CrankSlider(leap=leap, fine=5)
    rows, _, _ = tm.sweep(mv, [30 * k for k in range(13)], dict)
    assert not mv.jumps and [mv.trail[r["place"]][1]["slider"][1][0] * 1000 for r in rows] == pytest.approx([slider(30 * k) for k in range(13)])
    mv = CrankSlider(leap=leap, fine=0)
    tm.sweep(mv, [30 * k for k in range(13)], dict)
    (jump,) = mv.jumps
    assert jump["component"] == "slider" and jump["between"][0] < leap <= jump["between"][1] and jump["between"][1] - jump["between"][0] <= 3.75 and mv.solved <= 30


def test_first_steps_are_as_short_as_the_travel():
    mv = CrankSlider()
    assert mv.way_to(0) == [0] and mv.way_to(0.05) == [0.05] and mv.way_to(-0.3) == pytest.approx([-0.2, -0.3])
    assert mv.way_to(2) == pytest.approx([0.2, 0.5, 1, 1.5, 2]) and mv.way_to(60) == pytest.approx([0.2, 0.5, *(3.75 * k for k in range(1, 9)), 60])
    mv.unit, mv.longest = "mm", math.inf
    assert mv.way_to(40) == pytest.approx([0.02, 0.05, *(5 * k for k in range(1, 9))])
    tm.sweep(mv, [1, 2, 3], dict)
    assert mv.way_to(4) == [4]


class Led(tm.Drive):
    """Stands for a component that is dragged: the parts are where exact mates put them, a function of the position. `stop` is
    how far it goes."""

    law, stop, about = staticmethod(lambda v: {}), math.inf, None

    def __init__(self, doc, name, line, unit):
        self.name, self.unit, self.about, self.now = name, unit, line[1] if unit == "deg" else None, 0.0
        self.longest = 30.0 if unit == "deg" else math.inf
        self.doc, self.errors, self.trail, self.jumps, self.failed = doc, {}, [(0.0, self.poses(), {})], [], 0.0

    def poses(self): return type(self).law(self.now)

    def ask(self, value):
        if value > self.stop:
            return "LimitDistance1 cannot be met there"
        self.now = value
        return ""

    def missed(self, value, poses): return ""

    def put(self, poses):
        self.now = self.at
        return []

    def home(self): self.now = 0.0; return []  # noqa: E702


@pytest.fixture
def ranged(sw, monkeypatch):  # noqa: F811
    """motion_range of parts that follow a law of the position."""
    def run(law, comps=(), clashes=None, **args):
        doc = sw(Doc("assembly", [Feature("Mates", "MateGroup")], comps=[*(Located(n) for n in law(0.0)), *comps]))
        monkeypatch.setattr(tm, "DragDrive", type("Law", (Led,), {"law": staticmethod(law)}))
        monkeypatch.setattr(tm, "_line_of", lambda d, ref: ([0.0, 0.0, 0.0], [0.0, 0.0, 1.0]))
        monkeypatch.setattr(ta, "interference_check", lambda: clashes(doc))
        return tm.motion_range(**args)

    return run


O = [0.0, 0.0, 0.0]  # noqa: E741
TURN = {"component": "slow-1", "about": "axis:A", "to": 360}


@pytest.mark.parametrize("ratio", [-0.3, 4, 8.5, 10, 12, -13, 24, 100])
def test_geared_parts_count_right_however_fast_they_turn(ranged, ratio):
    out = ranged(lambda v: {"slow-1": (turned(v), O), "fast-1": (turned(ratio * v), O)}, drive=TURN)
    assert sorted(out["travel"]["fast-1"]["turned_deg"]) == pytest.approx(sorted([0, 360 * ratio]), abs=1e-3) and "warning" not in out
    assert [s["components"]["fast-1"]["per_deg"]["deg"] for s in out["steps"]] == pytest.approx([ratio] * 13)


@pytest.mark.parametrize("lead", [0.5, 2, 4, 5, 20])
def test_screw_of_a_nut_that_is_pushed(ranged, lead):
    out = ranged(lambda v: {"nut-1": (turned(0), [0.0, 0.0, v / 1000]), "screw-1": (turned(360 * v / lead), O)}, drive={"component": "nut-1", "along": "z", "to": 40})
    assert out["travel"]["screw-1"]["turned_deg"] == pytest.approx([0, 14400 / lead], abs=1e-2) and out["steps"][5]["components"]["screw-1"]["per_mm"]["deg"] == pytest.approx(360 / lead)
    assert "warning" not in out and out["travel"]["nut-1"]["stroke_mm"] == [0, 0, 40]


def test_whole_turns_that_are_not_sure_are_said(ranged):
    # a rate that rises from nothing to 40 deg per deg; and one so high that the first steps hide a turn
    for law in (lambda v: v * v / 18, lambda v: 4000 * v):
        out = ranged(lambda v, law=law: {"slow-1": (turned(v), O), "fast-1": (turned(law(v)), O)}, drive=TURN)
        assert "fast-1 turns so far" in out["warning"] and "slow-1" not in out["warning"]
    # one that follows a crank to either side is sure, also in long steps
    assert "warning" not in ranged(lambda v: {"slow-1": (turned(v), O), "rod-1": (turned(-math.degrees(math.asin(math.sin(math.radians(v)) / 1.2))), O)}, drive=TURN)


def test_parts_that_move_inside_a_sub_assembly(ranged):
    """A flexible sub-assembly that stands still while its rod goes out, and a rigid one that is carried along."""
    push = {"component": "slide-1", "along": "x", "to": 40, "steps": 2}
    rod = lambda v: {"frame-1": (turned(0), O), "Act-1": (turned(30), [0.1, 0.0, 0.0]), "Act-1/Rod-1": (turned(30), [0.1 + v / 1000, 0.0, 0.0]), "Act-1/Tube-1": (turned(30), [0.1, 0.0, 0.0])}
    out = ranged(rod, drive=push)
    assert list(out["travel"]) == ["Act-1/Rod-1"] and out["travel"]["Act-1/Rod-1"]["stroke_mm"] == [40, 0, 0] and "warning" not in out
    assert [s["components"]["Act-1/Rod-1"]["origin_mm"] for s in out["steps"]] == [[100, 0, 0], [120, 0, 0], [140, 0, 0]]
    carried = lambda v: {"Kit-1": (turned(v), [v / 1000, 0.0, 0.0]), "Kit-1/Sub-1": (turned(v + 20), [v / 1000, 0.0, 0.0]), "Kit-1/Sub-1/Pin-1": (turned(v), [v / 1000, 0.0, 0.0])}
    assert list(ranged(carried, drive=push)["travel"]) == ["Kit-1"]
    assert list(ranged(carried, drive=push, report=["Kit-1/Sub-1/Pin-1"])["travel"]) == ["Kit-1/Sub-1/Pin-1"]
    # what leaps inside is named; what carries nothing is said to
    leaps = lambda v: rod(v) | {"Act-1/Rod-1": (turned(30), [0.1 + v / 1000 + (0.05 if v > 31 else 0), 0.0, 0.0])}
    assert [j["component"] for j in ranged(leaps, drive=push)["jumps"]] == ["Act-1/Rod-1"]
    assert "Nothing moved" in ranged(lambda v: rod(0), drive=push)["warning"]


def test_report_of_a_component_without_a_place(ranged, tmp_path):
    solved = []
    law = lambda v: solved.append(v) or {"slow-1": (turned(v), O)}
    for comp, why in ((Located("cover-1", __file__, state=0), "no position to give for cover-1: suppressed.*unsuppress"), (Located("cover-1", str(tmp_path / "gone.sldprt"), state=0), "its file is missing.*put the file back")):
        with pytest.raises(SwError, match=why):
            ranged(law, comps=[comp], drive=TURN, report=["slow-1", "cover-1"])
    assert set(solved) == {0.0}  # before anything moved


def test_ignored_overlaps_and_missing_files_are_named(ranged, tmp_path):
    seen = []

    def clashes(doc):  # two lugs of the arm in the frame, and a press fit that somebody accepted
        seen.append(1)
        return {"items": [{"components": ["frame-1", "arm-1"], "volume_mm3": 900.0}, {"components": ["arm-1", "frame-1"], "volume_mm3": 0.4}],
                "ignored": [{"components": ["arm-1", "pin-1"], "volume_mm3": 10.0 * len(seen)}]}

    law = lambda v: {"slow-1": (turned(v), O)}
    out = ranged(law, clashes=clashes, drive={**TURN, "steps": 2}, interference=True, comps=[Located("gone-1", str(tmp_path / "gone.sldprt"), state=0)])
    assert out["interferences"] == [{"components": ["arm-1", "frame-1"], "volume_mm3": 900.4, "at": 0, "from": 0, "also_at_the_start": True}]
    assert out["ignored"] == [{"components": ["arm-1", "pin-1"], "volume_mm3": 40, "at": 360, "from": 0}] and out["file_missing"] == ["gone-1"]
    assert "arm-1 and pin-1 overlap where somebody marked it as ignored" in out["warning"] and "gone-1 is missing" in out["warning"]
    out = ranged(law, clashes=lambda doc: {"items": []}, drive={**TURN, "steps": 2}, interference=True)
    assert out["interferences"] == [] and not {"ignored", "file_missing", "warning"} & out.keys()


def rigid(turn=0.0, way=0.0, arr=None):
    return SimpleNamespace(ArrayData=list(arr) if arr else [*(c for row in turned(turn) for c in row), way / 1000, 0.0, 0.0, 1, 0, 0, 0])


class Geared:
    """An assembly as SolidWorks was seen to solve it: `slow-1` turns about Z or slides along X, and Gear1 ties `fast-1` to it,
    `ratio` deg for each deg or mm. A drag takes the one alone, before and after the rebuild; the value of a mate takes the other
    along. The value 90 of an angle mate and the distance from a plane at X = 30 or so fall while the drive goes up; from 0 or 180
    deg an angle opens back to where it came from. `refuses`: how many mates do not work at first; `aside`: how many put the
    component on the other side; `limits`: a limit mate instead of the gears, which holds the component at the value it has at every
    rebuild and gives way within its range to another mate alone."""

    def __init__(self, sw, monkeypatch, ratio, turns=True, refuses=0, aside=0, lean=0.0, limits=None):  # noqa: F811
        self.ratio, self.turns, self.refuses, self.aside, self.lean, self.selected, self.dim = ratio, turns, refuses, aside, lean, None, None
        self.limits, self.stands = limits, 0.0
        self.slow, self.fast = Located("slow-1"), Located("fast-1")
        self.slow.Transform2 = self.fast.Transform2 = rigid()
        self.tree = [Feature("Mates", "MateGroup"), mate("Limit1", "MateLimitDistanceDim", 5, (self.slow, 2), (self.fast, 2), value=0.001) if limits else self.feature("Gear1", 10)]
        self.doc = sw(Doc("assembly", self.tree[:1], comps=[self.slow, self.fast]))
        self.doc.FeatureByName = lambda name: next((f for f in self.tree if f.Name == name), None)
        self.doc.Extension = SimpleNamespace(DeleteSelection2=lambda how: self.grow([f for f in self.tree if f.Name != self.selected]))
        self.doc.FeatureManager = SimpleNamespace(InsertRefPlane=self.plane)
        self.doc.GetDragOperator = lambda: self
        self.grow(self.tree)
        made = lambda axis, a: rigid(arr=[*(c for row in turned_about(axis, math.degrees(a)) for c in row), 0, 0, 0, 1, 0, 0, 0])
        for where, name, stand in (
                (SW, "math", lambda: SimpleNamespace(CreatePoint=list, CreateVector=list, CreateTransformRotateAxis=lambda p, w, a: made(w, a))), (SW, "assembly", lambda doc: doc),
                (SW, "rebuild", self.rebuild), (ta, "_transform", lambda arr: rigid(arr=arr)), (ta, "_doubles", list), (ta, "add_mate", self.add_mate),
                (tm, "_line_of", self.line), (tm.g, "select", lambda *a, **k: None)):
            monkeypatch.setattr(where, name, stand)

    def feature(self, name, kind, data=None):
        f = Feature(name, "RefPlane" if data else "MateDim")
        f.GetSpecificFeature2 = lambda: data or SimpleNamespace(Type=kind, DisplayDimension2=lambda i: SimpleNamespace(GetDimension2=lambda j: self.dim), GetMateEntityCount=lambda: 2,
                                                                MateEntity=lambda i: SimpleNamespace(ReferenceComponent=(self.slow, self.fast)[i]))
        f.Select2 = lambda append, mark: setattr(self, "selected", name)
        return f

    def grow(self, tree):  # the mates hang in their group, planes stand after it
        self.tree, group, planes = tree, [f for f in tree[1:] if f.type != "RefPlane"], [f for f in tree if f.type == "RefPlane"]
        tree[0].subs, tree[0].next = group, planes[0] if planes else None
        for a, b in zip(group, [*group[1:], None]):
            a.next = b
        if not any(f.Name == "Lead1" for f in tree):
            self.dim = None

    def line(self, doc, ref):
        own = "slow-1/" in ref
        rows = ta._pose(self.slow)[0] if own else turned_about((0.6, 0.8, 0.0), self.lean)
        k = next((k for k, w in enumerate(("Right", "Top", "Front")) if ref.endswith(w)), None)
        return (None, rows[k]) if k is not None else (O, [0.0, 0.0, 1.0] if self.turns else [1.0, 0.0, 0.0])

    def plane(self, how, offset, *rest):
        self.grow([*self.tree, self.feature("Plane1", 0, SimpleNamespace(Transform=rigid(way=offset * 1000)))])

    @property
    def at(self):  # of the slow one: deg or mm
        (x, *_), origin = ta._pose(self.slow)
        return math.degrees(math.atan2(x[1], x[0])) if self.turns else origin[0] * 1000

    def go(self, by):
        self.slow.Transform2 = rigid(self.at + by) if self.turns else rigid(way=self.at + by)

    def add_mate(self, type, refs, flip, angle=None, distance=None):
        assert type == ("angle" if self.turns else "distance") and refs[0].startswith("plane:slow-1/")
        if self.refuses:
            self.refuses -= 1
            raise SwError("The mate does not work with the others and was taken out again.")
        self.dim = SimpleNamespace(SystemValue=math.radians(angle) if self.turns else distance / 1000)
        self.dim.SetSystemValue3 = lambda v, where, names: setattr(self.dim, "SystemValue", v)
        self.grow([*self.tree, self.feature("Lead1", 6)])
        self.zero, self.way = self.at + self.size(), 1
        if self.aside:
            self.aside -= 1
            self.go(2 * self.size())
        self.solved = self.at, self.size()
        return {"mate": "Lead1"}

    def size(self): return math.degrees(self.dim.SystemValue) if self.turns else self.dim.SystemValue * 1000

    def rebuild(self, doc):
        if self.dim is None:
            return self.go(self.stands - self.at) if self.limits else None
        off = lambda a, b: (a - b + 180) % 360 - 180 if self.turns else a - b
        size, (at, was) = self.size(), self.solved
        if abs(off(self.at, at)) > 1e-6:  # it was put somewhere: there the value fits on one side or the other
            self.way = 1 if abs(off(self.zero - size, self.at)) < 1e-6 else -1
        elif by := off(was, size):
            if self.turns and not round(was, 6) % 180:
                self.way = -self.way
            if self.limits and not self.limits[0] <= self.at + self.way * by <= self.limits[1]:
                return None
            self.go(self.way * by)
            self.stands = self.at
            x = ta._pose(self.fast)[0][0]
            self.fast.Transform2 = rigid(math.degrees(math.atan2(x[1], x[0])) + self.ratio * self.way * by)
        self.solved = self.at, size

    # the drag operator
    def AddComponent(self, comp, sub): return comp is self.slow
    def BeginDrag(self): return True
    def EndDrag(self): return True

    def Drag(self, step):
        rows, origin = [step.ArrayData[k:k + 3] for k in (0, 3, 6)], step.ArrayData[9:12]
        self.go(math.degrees(math.atan2(rows[0][1], rows[0][0])) if self.turns else origin[0] * 1000)
        return True


PUSH = {"component": "slow-1", "along": "x", "to": 30, "steps": 6}


def test_parts_of_a_flexible_sub_assembly_go_back_as_well(sw, monkeypatch):  # noqa: F811
    """An arm held parallel to a rotor inside a sub-assembly: as SolidWorks was seen to solve it, the rotor that is left where the
    arm took it turns the arm again. What is inside a rigid sub-assembly goes with that, and is not moved in it."""
    monkeypatch.setattr(ta, "_transform", lambda arr: rigid(arr=arr))
    comps = {n: Located(n) for n in ("box-1/rotor-1", "box-1", "arm-1", "kit-1/pin-1", "kit-1")}
    comps["box-1"].Solving, moved = 1, []

    class Pin(Located):
        Transform2 = property(lambda self: comps["kit-1"].Transform2, lambda self, t: moved.append(t))

    comps["kit-1/pin-1"] = Pin("kit-1/pin-1")
    moved.clear()
    for n in ("box-1/rotor-1", "box-1", "arm-1", "kit-1"):
        comps[n].Transform2 = rigid()
    start = {n: ta._pose(c) for n, c in comps.items()}
    for n in ("box-1/rotor-1", "arm-1", "kit-1"):
        comps[n].Transform2 = rigid(100)
    monkeypatch.setattr(SW, "rebuild", lambda doc: setattr(comps["arm-1"], "Transform2", comps["box-1/rotor-1"].Transform2))
    assert tm.put_back(None, comps, start) == [] and all(tm._same(ta._pose(c), start[n]) for n, c in comps.items()) and not moved


@pytest.mark.parametrize("more", [{}, {"refuses": 1}, {"aside": 1}])
@pytest.mark.parametrize("drive, ratio, ends", [(TURN, -12, [-4320, 0]), ({**TURN, "from": 100, "to": -200}, 0.5, [-100, 50]), (PUSH, 90, [0, 2700]), ({**PUSH, "from": -20}, 90, [-1800, 2700])])
def test_dragged_component_takes_its_geared_partner_along(sw, monkeypatch, drive, ratio, ends, more):  # noqa: F811
    asm = Geared(sw, monkeypatch, ratio, turns="about" in drive, **more)
    out = tm.motion_range(drive=drive)
    assert out["travel"]["fast-1"]["turned_deg"] == pytest.approx(ends, abs=0.01) and "warning" not in out and "blocked_at" not in out
    per = "per_deg" if "about" in drive else "per_mm"
    assert [s["components"]["fast-1"][per]["deg"] for s in out["steps"]] == pytest.approx([ratio] * len(out["steps"]))
    assert out["drive"]["component"] == "slow-1" and out["steps"][-1]["value"] == drive["to"]
    # nothing stays, and all stand where they did
    assert [f.Name for f in asm.tree] == ["Mates", "Gear1"] and out["returned_to_start"]
    assert all(tm._same(ta._pose(c), (turned(0), O)) for c in (asm.slow, asm.fast))


@pytest.mark.parametrize("more, why", [({"lean": 20}, "do not lie along the axis"), ({"refuses": 3}, "was taken out again"), ({"aside": 3}, "Lead1 moved slow-1")])
def test_geared_partner_that_is_left_behind_is_said(sw, monkeypatch, more, why):  # noqa: F811
    asm = Geared(sw, monkeypatch, 4, **more)
    out = tm.motion_range(drive=TURN)
    assert "Gear1 did not act" in out["warning"] and why in out["warning"] and "add an angle mate on it" in out["warning"]
    assert out["travel"]["slow-1"]["turned_deg"] == pytest.approx([0, 360]) and "fast-1" not in out["travel"] and [f.Name for f in asm.tree] == ["Mates", "Gear1"]
    # a gear mate that is suppressed ties nothing
    asm = Geared(sw, monkeypatch, 4, **more)
    asm.tree[1].suppressed = True
    assert "warning" not in tm.motion_range(drive=TURN)


def tie(name, kind, *parts):
    """A mate between components; None stands for the assembly itself."""
    f = Feature(name, "MateDim")
    f.GetSpecificFeature2 = lambda: SimpleNamespace(Type=kind, GetMateEntityCount=lambda: len(parts), MateEntity=lambda i: SimpleNamespace(ReferenceComponent=parts[i]))
    return f


class Carried(Located):
    """Goes along with `lead`, whatever ties the two."""
    lead = None
    Transform2 = property(lambda self: self.lead.Transform2 if self.lead else rigid(), lambda self, to: None)


@pytest.mark.parametrize("kind", [10, 18])  # a gear, and a linear coupler, which nobody has seen in a drag
def test_only_mates_of_what_moves_are_said_not_to_act(sw, monkeypatch, kind):  # noqa: F811
    def warning(one, other, comps=()):
        asm = Geared(sw, monkeypatch, 4, lean=20)  # no plane lies along the axis, so slow-1 is dragged
        asm.doc.comps = [asm.slow, *comps]
        for c in comps:
            c.lead = asm.slow
        asm.grow([asm.tree[0], tie("Tie1", kind, one or asm.slow, other)])
        return tm.motion_range(drive=TURN).get("warning", "")

    wheels = [Located("wheel-1"), Located("wheel-2")]
    assert warning(*wheels, comps=wheels) == ""  # a gearbox beside the mechanism
    says = "Tie1 did not act: SolidWorks does not solve such a mate" if kind == 10 else "Tie1 may not have acted when the component was dragged"
    for still, comps in ((wheels[0], wheels), (Located("Fake", root=True), ()), (None, ())):
        text = warning(None, still, comps=comps)
        assert text.startswith(says) and "add an angle mate on it" in text
    pinion = Carried("pinion-1")
    text = warning(None, pinion, comps=[pinion])
    assert text.startswith("Both components of Tie1 moved") and "check that they moved in its ratio. No mate could lead slow-1 instead" in text


class Inside(Geared):
    """The partner is in the flexible sub-assembly Kit-1, which holds the gear mate, or the top assembly does. slow-1 goes no farther than `stop` deg.
    `stays`: SolidWorks does not take the partner to a place that is set."""

    def __init__(self, sw, monkeypatch, ratio, own=True, stop=math.inf, stays=False):  # noqa: F811
        super().__init__(sw, monkeypatch, ratio)
        if stays:
            class Heavy(Located):
                stands = rigid()
                Transform2 = property(lambda c: c.stands, lambda c, to: None if hasattr(to, "set") else setattr(c, "stands", to))

            self.doc.comps[1] = self.fast = Heavy("fast-1")
            monkeypatch.setattr(ta, "_transform", lambda arr: SimpleNamespace(**vars(rigid(arr=arr)), set=True))
        self.stop, self.bad = stop, False
        kit, inner = Located("Kit-1", "C:\\w\\kit.SLDASM"), Located("fast-1")  # as the sub-assembly names it
        kit.Solving, kit.GetModelDoc2 = 1, lambda: Doc("assembly", [Feature("Mates", "MateGroup", subs=[tie("Gear2", 10, inner, None)] if own else [])])
        self.fast.Name2 = "Kit-1/fast-1"
        self.doc.comps = [self.slow, kit, self.fast]
        if own:
            self.grow(self.tree[:1])
        monkeypatch.setattr(ta, "_broken_mates", lambda doc: {"LimitAngle1": "over-defined"} if self.bad else {})

    def rebuild(self, doc):  # past the limit nothing moves
        if self.dim is None:
            return
        stood = self.slow.Transform2, self.fast.Transform2, self.way
        super().rebuild(doc)
        self.bad = self.at > self.stop + 1e-6
        if self.bad:
            self.slow.Transform2, self.fast.Transform2, self.way = stood
            self.solved = self.at, self.size()


@pytest.mark.parametrize("own", [True, False])
def test_partner_inside_a_flexible_sub_assembly_goes_back(sw, monkeypatch, own):  # noqa: F811
    Inside(sw, monkeypatch, 3.5, own)
    out = tm.motion_range(drive={**TURN, "to": 60})
    assert out["travel"]["Kit-1/fast-1"]["turned_deg"] == pytest.approx([0, 210], abs=1) and out["returned_to_start"] is True and "warning" not in out
    # or that is said, with what to do
    Inside(sw, monkeypatch, 3.5, own, stays=True)
    out = tm.motion_range(drive={**TURN, "to": 60})
    assert out["returned_to_start"] is False
    assert "Kit-1/fast-1 did not go back to where the travel began. For Kit-1/fast-1 close the assembly without saving, which drops other unsaved work too: edit_component does not" in out["warning"]


def test_stop_beside_a_part_inside_a_sub_assembly(sw, monkeypatch):  # noqa: F811
    """What was seen up to the stop is reported, also when the part does not come back from there."""
    Inside(sw, monkeypatch, 3.5, stop=70)
    out = tm.motion_range(drive={**TURN, "to": 170, "steps": 17})
    assert out["blocked_at"][0]["value"] == 70 and out["returned_to_start"] and "to about" in out["note"] and "warning" not in out
    asm = Inside(sw, monkeypatch, 3.5, stop=70, stays=True)
    out = tm.motion_range(drive={**TURN, "to": 170, "steps": 17})
    assert out["blocked_at"] == [{"value": 70, "why": "at 80 deg: slow-1 went 0.000 deg instead of 10.000"}] and out["positions_left_out"] == 10
    assert [s["value"] for s in out["steps"]] == [10 * k for k in range(8)] and out["travel"]["Kit-1/fast-1"]["turned_deg"] == pytest.approx([0, 245], abs=1)
    assert "Kit-1/fast-1 did not come back to 70 deg" in out["warning"] and "to about" not in out["note"] and not out["returned_to_start"]
    assert [f.Name for f in asm.tree] == ["Mates"]


def test_travel_is_given_up_where_an_inner_part_stays_behind():
    at = lambda arm, kit, rotor: {"arm-1": (turned(arm), O), "Kit-1": (turned(kit), O), "Kit-1/rotor-1": (turned(rotor), O)}
    mv = tm.Drive.__new__(tm.Drive)
    mv.trail, mv.restore = [(30.0, at(30, 0, 30), {}), (40.0, at(40, 0, 40), {})], lambda value: None
    mv.put = lambda poses: [n for n, p in mv.poses().items() if not tm._same(p, poses[n])]
    for now, names in ((at(40, 0, 30), "arm-1"), (at(30, 10, 40), "Kit-1, Kit-1/rotor-1")):  # the sub-assembly took its part along
        mv.poses = lambda now=now: now
        with pytest.raises(SwError, match=f"did not take {names} back to where .* stood at 30 deg"):
            mv.back_to(1)
    mv.poses = lambda: at(40, 0, 40)  # the arm is mated to the rotor, which holds it
    assert mv.back_to(1) == mv.astray == ["arm-1", "Kit-1/rotor-1"] and mv.go(50) == "arm-1, Kit-1/rotor-1 did not come back" and mv.edge(90) == 30

    class Stuck(CrankSlider):
        def back_to(self, mark):
            super().back_to(mark)
            self.astray = ["Kit-1/rod-1"]
            return self.astray

    rows, stops, left_out = tm.sweep(Stuck(stop=40), [0, 30, 60, 90, 20], dict)
    assert [r["value"] for r in rows] == [0, 30] and [(s["at"], s["why"]) for s in stops] == [(30, "at 60 deg: LimitAngle1 cannot be met there")] and left_out == 3
    # also where a step was only to be made again in parts, as the slider went much farther in it than before
    rows, stops, left_out = tm.sweep(Stuck(), [10 * k for k in range(10)], dict)
    assert [r["value"] for r in rows] == [0, 10, 20, 30] and [(s["at"], s["why"]) for s in stops] == [(30, "Kit-1/rod-1 did not come back from 40 deg")] and left_out == 6
    with pytest.raises(SwError, match="No position could be looked at: at 52.5 deg: LimitAngle1"):
        tm.sweep(Stuck(at=30, stop=50), [60, 90], dict)
    # where contact begins is not moved to a place that nobody looked at
    mv = CrankSlider()
    rows = [{"value": v, "gaps": [40 - v]} for v in (0, 30, 60)]

    def go(value):
        mv.astray = ["Kit-1/rod-1"] if value == 45 else []
        return "lost" if mv.astray else ""

    mv.go = go
    assert tm._refined(mv, rows, 0, lambda: (1.0, {})) == {"mm": -20, "at": 60}


def test_what_did_not_go_back_and_how_to_put_it_back():
    mv = CrankSlider(at=30)
    mv.name, mv.trail = "Lead", [(30.0, {"arm-1": (turned(30), [0.01, 0.0, -0.0025]), "Kit-1/pin-1": (turned(0), O)}, {})]
    text = tm._not_back(["arm-1", "Kit-1/pin-1", "Lead1", "Plane1"], mv)
    assert text.startswith("Lead1, Plane1, added to lead Lead, could not be taken out again: feature_action(action='delete') does that. arm-1, Kit-1/pin-1 did not go back")
    assert "Move arm-1 to position=[10.0, 0.0, -2.5], rotation=[0.0, 0.0, 30.0] with edit_component(action='move'). For Kit-1/pin-1 close the assembly without saving" in text and "undo" not in text
    assert "close" not in tm.by_hand(["Kit-1", "Kit-1/pin-1"], {"Kit-1": (turned(0), O)})  # it goes along
    many = [f"pin-{k}" for k in range(12)]
    assert tm.by_hand(many, dict.fromkeys(many, (turned(0), O))).endswith("For pin-10, pin-11 close the assembly without saving, which drops other unsaved work too.")
    hinge = Hinge(math.radians(41.5))
    hinge.dimension = "D1@Angle1"
    assert tm._not_back(["D1@Angle1"], hinge) == "D1@Angle1 did not go back: set it to 41.5 deg with set_dimensions, in the active configuration only."


@pytest.mark.parametrize("drive, limits, travel, ends", [
    (PUSH, (-5, 40), [0, 30], []), (PUSH, (-5, 20), [0, 20], [20]), ({**PUSH, "from": 10, "to": -10, "steps": 4}, (-5, 20), [-5, 10], [-5]), (TURN, (-10, 50), [0, 50], [50])])
def test_dragged_component_goes_to_the_ends_of_a_limit_mate(sw, monkeypatch, drive, limits, travel, ends):  # noqa: F811
    asm = Geared(sw, monkeypatch, 0, turns="about" in drive, limits=limits)
    out = tm.motion_range(drive=drive)
    seen = [s["components"]["slow-1"]["turned_deg"] if "about" in drive else s["components"]["slow-1"]["origin_mm"][0] for s in out["steps"]]
    assert [min(seen), max(seen)] == pytest.approx(travel, abs=0.03), out
    assert [b["value"] for b in out.get("blocked_at", [])] == pytest.approx(ends, abs=0.03) and out["returned_to_start"] and asm.at == pytest.approx(0, abs=1e-6)
    assert "limit mate" not in out.get("warning", "") and [f.Name for f in asm.tree] == ["Mates", "Limit1"]
    # dragged and not led it would be taken back at once
    Geared(sw, monkeypatch, 0, turns="about" in drive, limits=limits, refuses=3)
    out = tm.motion_range(drive=drive)
    assert out["blocked_at"][0]["value"] == 0 and "back to the value of its limit mate, so with Limit1 blocked_at can say" in out["warning"]
    # SolidWorks calls one that only a limit mate leaves some way fully constrained; where no other mate moves it, it is
    asm = Geared(sw, monkeypatch, 0, turns="about" in drive, limits=limits)
    asm.slow.GetConstrainedStatus = lambda: 3
    assert [b["value"] for b in tm.motion_range(drive=drive).get("blocked_at", [])] == pytest.approx(ends, abs=0.03)
    asm.refuses = 3
    with pytest.raises(SwError, match="slow-1 is held in every direction by its mates .Limit1.. Suppress the mate that stops"):
        tm.motion_range(drive=drive)
    # one that holds something else keeps nothing from moving
    Geared(sw, monkeypatch, 0, turns="about" in drive, limits=limits, refuses=3).limits = None
    out = tm.motion_range(drive=drive)
    assert "warning" not in out and "blocked_at" not in out


def test_dragged_component_that_no_mate_could_lead_is_not_said_to_be_held(sw, monkeypatch):  # noqa: F811
    """A hinge line that lies in no default plane, with stops: whether the part is held was not tried."""
    asm = Geared(sw, monkeypatch, 0, lean=20, limits=(-10, 40))
    asm.slow.GetConstrainedStatus = lambda: 3
    with pytest.raises(SwError, match="slow-1 fully constrained, as it does where a limit mate leaves some way.*do not lie along the axis.: add an angle mate on it") as e:
        tm.motion_range(drive=TURN)
    assert "held in every direction" not in str(e.value) and [f.Name for f in asm.tree] == ["Mates", "Limit1"]


@pytest.mark.parametrize("to, stays", [(30, False), (-30, False), (-30, True)])
def test_limit_angle_that_passed_zero_counts_as_before(sw, monkeypatch, to, stays):  # noqa: F811
    """SolidWorks flips a limit angle that goes below 0 deg, and leaves it so when it comes back to exactly 0. Where it `stays` so
    also from the other side, that is said."""
    asm = Geared(sw, monkeypatch, 0, limits=(-10, 40))
    count = SimpleNamespace(Type=6, Flipped=False)
    asm.tree[1].GetSpecificFeature2 = lambda: count

    def rebuild(doc):
        asm.rebuild(doc)
        if abs(asm.at) > 1e-6:
            count.Flipped = asm.at < 0 or stays and count.Flipped

    monkeypatch.setattr(SW, "rebuild", rebuild)
    out = tm.motion_range(drive={**TURN, "to": to})
    assert out["returned_to_start"] and asm.at == pytest.approx(0, abs=1e-6) and count.Flipped == stays
    assert ("Limit1 passed 0 deg, and SolidWorks counts it the other way round since" in out.get("note", "")) == stays


def test_ratio_where_the_drive_turns_round():
    assert [tm._beside([0, 30, 60, 20, 20, 40], k) for k in range(6)] == [(0, 1), (0, 2), (2, 1), (3, 2), (4, 5), (5, 4)]
    assert tm._beside([5], 0) == (0, 0) and tm._beside([0, 80, 0], 1) == (1, 0)
    mv = CrankSlider()
    rows, _, _ = tm.sweep(mv, [0, 80, 10], dict)
    ratio = tm._motion(mv, rows, ["slider"])[0][1]["slider"]["per_deg"]["mm"][0]
    assert ratio == pytest.approx((slider(80) - slider(10)) / 70, abs=1e-5)  # and not the slope between 0 and 10 deg


class Hinge(tm.MateDrive):
    """An angle mate as SolidWorks was seen to solve it: exact, but from a dead centre (0 or 180 deg) it can open back to where
    it came from, and its value does not show that."""

    def __init__(self, at):
        self.name, self.unit, self.limited, self.doc = "Angle1", "deg", False, None
        self.errors, self.jumps, self.failed, self.sense, self.supplement = {}, [], at, None, None
        self.angle, self.value, self.way, self.start, self.was = at, at, 1, at, at
        self.trail = [(at, self.poses(), {})]
        self.ends, self.names, self.checked = [(None, "plane", O, [0.0, 1.0, 0.0], 0.0), ("arm", "plane", O, [0.0, 1.0, 0.0], 0.0)], [None, "arm"], True

    def poses(self): return {"arm": (turned(self.angle), O)}

    def ask(self, value):
        if not self.value % 180 and value != self.value:  # past it in one step it goes on
            self.way = -self.way
        self.angle += self.way * (value - self.value)
        self.value = value
        return ""

    def restore(self, value): self.value = value

    def put(self, poses):
        rows = poses["arm"][0]
        self.angle = math.degrees(math.atan2(rows[0][1], rows[0][0])) % 360
        self.way = 1 if abs(tm._fold(self.angle - self.value)) < 1e-6 else -1
        return []


@pytest.mark.parametrize("a, b, n", [(170, 190, 20), (178, 182, 16), (178, 182, 80), (175, 185, 190), (182, 178, 80), (3, -3, 120), (357, 363, 60)])
def test_past_a_dead_centre_in_small_steps(sw, monkeypatch, a, b, n):  # noqa: F811
    monkeypatch.setattr(ta, "_broken_mates", lambda doc: {})
    mv = Hinge(a)
    rows, stops, _ = tm.sweep(mv, tm._positions({"from": a, "to": b, "steps": n}, a), dict)
    turns = ta._swing([mv.trail[r["place"]][1]["arm"][0] for r in rows], [r["value"] for r in rows])[0]
    assert not stops and [r["value"] for r in rows][-1] == b and [abs(v) for v in turns] == pytest.approx([abs(r["value"] - a) for r in rows], abs=2e-3)


def test_dead_centre_that_cannot_be_passed_is_said(sw, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ta, "_broken_mates", lambda doc: {})
    mv = Hinge(179.5)  # nothing on the way is far enough from it to start again
    rows, stops, left_out = tm.sweep(mv, tm._positions({"from": 179.5, "to": 181, "steps": 30}, 179.5), dict)
    assert stops[0]["at"] == pytest.approx(180, abs=tm._EDGE) and "turns Angle1 back at 180 deg instead of on; it can go on from a position more than 1 deg before that" in stops[0]["why"]
    assert left_out == 20 and mv.angle <= 180 + tm._EDGE
    mv = Hinge(179.5)
    mv.limited = True  # the value of a limit angle never takes it past
    stops = tm.sweep(mv, tm._positions({"from": 179.5, "to": 181, "steps": 30}, 179.5), dict)[1]
    assert "as the value of a limit angle does not take it past that; turn the component itself" in stops[0]["why"]


def test_limit_angle_does_not_lead_below_zero(sw, monkeypatch):  # noqa: F811
    """SolidWorks puts the flap where +10 has it when it is asked for -10: from 0 that went without a word."""
    class Stop(Hinge):
        def __init__(self, doc, name):  # the flap is fixed inside its sub-assembly, which is not
            super().__init__(at)
            self.name, self.limited, self.names = name, limited, ["spar-1", "Kit-1/flap-1"]
            self.comps = {n: SimpleNamespace(IsFixed=lambda n=n: n in fixed) for n in ("spar-1", "Kit-1", "Kit-1/flap-1")}

    sw(Doc("assembly"))
    monkeypatch.setattr(tm, "MateDrive", Stop)
    fixed, limited = ["spar-1", "Kit-1/flap-1"], True
    for at, drive in ((0, {"to": -10}), (20, {"values": [-10, 40]}), (-5, {"from": 0, "to": 10})):
        with pytest.raises(SwError, match=f"LimitAngle1 cannot lead below 0 deg.*component: 'Kit-1', about.*{at} deg of LimitAngle1"):
            tm.motion_range(drive={"mate": "LimitAngle1", **drive})
    fixed = []  # held by mates only: which of the two turns is not known
    with pytest.raises(SwError, match="component: 'spar-1' or 'Kit-1', about"):
        tm.motion_range(drive={"mate": "LimitAngle1", "to": -10})
    at = 0
    Stop(None, "LimitAngle1").check([0, 20, 40])
    limited = False  # a plain angle passes 0
    Stop(None, "Angle1").check([-10, 40])


class Slide(tm.MateDrive):
    """A distance mate of two round faces (radii 5 and 3 mm) whose axes stand `beside` mm farther apart than its value; `held`
    is a distance of the axes it cannot leave."""

    def __init__(self, beside, limited, held=None):
        self.name, self.unit, self.limited, self.doc, self.longest = "Distance1", "mm", limited, None, math.inf
        self.errors, self.jumps, self.failed, self.beside, self.apart, self.held, self.value = {}, [], 20.0, None, beside, held, 20.0
        self.trail = [(20.0, self.poses(), {})]
        self.ends, self.names = [(None, "line", O, [0.0, 0.0, 1.0], 0.005), ("b", "line", O, [0.0, 0.0, 1.0], 0.003)], [None, "b"]
        self.checked = self.limited or not self._off(20.0, self.trail[0][1])

    def poses(self): return {"b": (turned(0), [(self.held or self.value + self.apart) / 1000, 0.0, 0.0])}
    def ask(self, value): self.value = value; return ""  # noqa: E702
    def restore(self, value): self.value = value
    def put(self, poses): return []


@pytest.mark.parametrize("limited", [False, True])
def test_distances_of_round_faces(sw, monkeypatch, limited):  # noqa: F811
    """From axis to axis, where they are closest (8 mm less), farthest apart, or closest on the one and farthest on the other."""
    monkeypatch.setattr(ta, "_broken_mates", lambda doc: {})
    for beside in (0, 8, -8, 5, -2):
        mv = Slide(beside, limited)
        rows, stops, _ = tm.sweep(mv, [20, 25, 30, 40], dict)
        assert [r["value"] for r in rows] == [20, 25, 30, 40] and not stops and mv.checked and mv.beside[0] == pytest.approx(beside / 1000)
        # from then on it has to be that one: a mechanism that stops is seen, also where another one would fit
        mv.held = 40 + beside
        assert mv.go(43).startswith("Distance1 stands at 40.0000 mm instead")
    for stands in (28.0, 23.0, 31.0):  # held from the start on, where the first position happens to fit or not
        _, stops, left_out = tm.sweep(Slide(0, True, held=stands), [20, 25, 28, 30], dict)
        assert stops and "stands at" in stops[0]["why"] and left_out >= 3
    assert Slide(1.5, False).checked is False  # any other distance: what the mate holds is not known


@pytest.mark.parametrize("stop", [20, 23])
def test_limit_mate_that_follows_what_another_mate_holds(sw, monkeypatch, stop):  # noqa: F811
    """Its value goes back at the rebuild, without an error: the travel ends there, and what was solved before is kept. Where it
    goes back at once that says nothing of the travel: two limit mates on a slide that can move do so."""
    class Held(Slide):
        ask, restore = tm.MateDrive.ask, tm.MateDrive.restore
        value = property(lambda self: self.dim.SystemValue * 1000, lambda self, v: None)

    monkeypatch.setattr(SW, "_C", SimpleNamespace(**CONSTANTS, swSetValue_InvalidValue=2, swSetValue_DrivenDimension=3, swSetValue_Successful=0))
    monkeypatch.setattr(ta, "_broken_mates", lambda doc: {})
    monkeypatch.setattr(ta, "_held_by", lambda doc, name: ["Distance1", "LimitDistance1"] if name == "b" else ["Fixed1"])
    dim = SimpleNamespace(SystemValue=0.02)
    dim.SetSystemValue3 = lambda v, where, names: setattr(dim, "SystemValue", v)
    monkeypatch.setattr(SW, "rebuild", lambda doc: setattr(dim, "SystemValue", min(dim.SystemValue, stop / 1000)))
    monkeypatch.setattr(Held, "dim", dim, raising=False)
    mv = Held(0, True)
    mv.name, mv.dimension, mv.start, mv.was, mv.names, mv.comps = "LimitDistance1", "D1@LimitDistance1", 20.0, 0.02, ["a", "b"], {n: SimpleNamespace(IsFixed=lambda n=n: n == "a") for n in "ab"}
    if stop == 20:
        with pytest.raises(SwError, match="went back to 20 mm by itself: other mates hold its parts .Distance1.*by the component itself.$"):
            tm.sweep(mv, [20, 21, 22, 24, 25], dict)
    else:
        rows, stops, left_out = tm.sweep(mv, [20, 21, 22, 24, 25], dict)
        assert [r["value"] for r in rows] == pytest.approx([20, 21, 22, 23], abs=tm._EDGE) and stops[0]["at"] == rows[-1]["value"] and left_out == 2
        assert "went back to 23 mm by itself: other mates hold its parts (Distance1)" in stops[0]["why"]
    mv.limited = False
    with pytest.raises(SwError, match=f"D1@LimitDistance1 went back to {stop} mm by itself: an equation, a design table"):
        mv.solve(26)


def test_follower_and_carrier_within_limits(sw):  # noqa: F811
    """SolidWorks calls both fully constrained; whether they can move is not known."""
    car, plate, floor = (Located(n) for n in ("car-1", "plate-1", "floor-1"))
    floor.fixed, car.GetConstrainedStatus, plate.GetConstrainedStatus = True, lambda: 3, lambda: 3
    ends = mate("LimitDistance1", "MateLimitDistanceDim", 5, (car, 2), (floor, 2), value=0.02)
    lift = mate("LimitDistance2", "MateLimitDistanceDim", 5, (plate, 2), (floor, 2), value=0.02)
    doc = sw(Doc("assembly", [Feature("Mates", "MateGroup", subs=[ends, lift, mate("Coincident1", "MateCoincident", 0, (car, 2), (floor, 2))])], comps=[car, plate, floor]))
    assert fo._held(doc, car, [], None) == ["car-1 goes along the path only as far as LimitDistance1 lets it, and not at all where another mate holds it too."]
    assert "belongs to plate-1, which LimitDistance2 may let move, and the curves made for the follower would stay behind" in fo._held(doc, car, [], plate)[1]
    ends.suppressed = lift.suppressed = True
    assert fo._held(doc, car, ["Coincident1"], plate) == ["car-1 cannot move along the path: its other mates hold it ()."]


def test_path_inside_a_sub_assembly_stands_as_still_as_that(sw, monkeypatch):  # noqa: F811
    """edit_component fixes a sub-assembly and not what is inside it, and a part that is fixed inside goes along with it."""
    car, kit, rail = Located("car-1"), Located("Kit-1"), Located("Kit-1/rail-1")
    rail.fixed, kit.Solving = True, 0
    doc = sw(Doc("assembly", comps=[car, kit, rail]))
    monkeypatch.setattr(ta, "_corner", lambda doc, ref, what: (car, SimpleNamespace(GetPoint=lambda: (0, 0, 0) if what == "refs[0]" else (0.04, 0, 0))))
    monkeypatch.setattr(fo, "path_pieces", lambda doc, path: ([], [], "rail-1"))
    with pytest.raises(SwError, match="belongs to Kit-1, which can move.*Fix Kit-1 first"):
        fo.follow(doc, doc, ["vertex@car-1/0,0,0", "sketch:Kit-1/rail-1/Path"], "tangent", "vertex@car-1/40,0,0", None, False, [])
    assert fo._carrier(doc, "Kit-1/rail-1") is kit
    kit.Solving = 1  # it moves by itself in there
    assert fo._carrier(doc, "Kit-1/rail-1") is rail and fo._carrier(doc, "car-1") is car


def test_part_that_does_not_move_in_short_steps():
    """Turned or pushed against its stop, however short the steps are; one that follows passes, also where it is asked to stay."""
    def drive(unit, follows):
        mv = object.__new__(tm.DragDrive)
        mv.name, mv.unit, mv.direction, now = "flap-1", unit, [0.0, 0.0, 1.0], [0.0]
        mv.trail = [(0.0, {"flap-1": (turned(0), O)}, {})]

        def step(value):
            now[0] += (value - mv.at) * follows
            poses = {"flap-1": (turned(now[0]), O) if unit == "deg" else (turned(0), [0.0, 0.0, now[0] / 1000])}
            why = mv.missed(value, poses)
            mv.trail.append((value, poses, {}))
            return why

        return step

    for unit, steps in (("deg", (0.2, 0.05, 0.008, 0.001)), ("mm", (0.02, 0.002, 0.0008))):
        for by in steps:
            assert drive(unit, 0)(by).startswith("flap-1 went 0.000") and drive(unit, 0.5)(by) and not drive(unit, 1)(by) and not drive(unit, 1)(0.0)
    assert drive("deg", 0)(0.008) == "flap-1 went 0.00000 deg instead of 0.00800"


# ------------------------------------------------------------------------------------------------ clearances


def test_smallest_value_in_a_valley():
    x, y = tm.smallest(lambda v: (v - 3.3) ** 2 + 7, 0, 10, 30)
    assert x == pytest.approx(3.3, abs=1e-3) and y == pytest.approx(7, abs=1e-6)
    looks = []
    tm.smallest(lambda v: looks.append(v) or abs(v), -1, 1)
    assert len(looks) == tm._LOOKS


def gaps_over(mv: CrankSlider, values: list[float], gap):
    """The smallest gap found for a pair whose distance is a function of the position."""
    rows, _, _ = tm.sweep(mv, values, lambda: {"gaps": [gap(mv.at)]})
    return tm._refined(mv, rows, 0, lambda: (gap(mv.at), {}))


def test_smallest_clearance_between_positions():
    # a pin of 6 mm on a radius of 30 mm passes a wall 40 mm from the axis at 100 deg: 40 - 30 - 3 = 7
    wall = lambda v: 40 - 30 * math.cos(math.radians(v - 100)) - 3
    found = gaps_over(CrankSlider(), [30 * k for k in range(7)], wall)
    assert found["mm"] == pytest.approx(7, abs=0.01) and found["at"] == pytest.approx(100, abs=1.5)
    # smallest at the end of the travel: nothing to look for beyond it, and one look tells
    mv = CrankSlider()
    assert gaps_over(mv, [0, 30, 60], wall) == {"mm": pytest.approx(wall(60)), "at": 60} and mv.solved == 1 + 10 + 1 + 1
    # smallest at the first or last position seen, and smaller still between that and the next one: 7 at 14 deg
    close = lambda v: 37 - 30 * math.cos(math.radians(v - 14))
    for values in ([0, 30, 60, 90], [90, 60, 30, 0], [0, 30, 0]):
        found = gaps_over(CrankSlider(), values, close)
        assert found["mm"] == pytest.approx(7, abs=0.01) and found["at"] == pytest.approx(14, abs=1.5)
    # with the wall 7.5 mm nearer they meet there, from acos(29.5 / 30) = 10.48 deg before 14 deg on, whichever way it comes
    for values, at in (([0, 30, 60, 90], 3.52), ([90, 60, 30, 0], 24.48)):
        found = gaps_over(CrankSlider(), values, lambda v: max(0.0, close(v) - 7.5))
        assert found["mm"] == 0 and found["at"] == pytest.approx(at, abs=0.05)
    # they meet at 45 deg: 0 is all that SolidWorks says from there on
    found = gaps_over(CrankSlider(), [0, 30, 60, 90], lambda v: max(0.0, 45 - v))
    assert found["mm"] == 0 and found["at"] == pytest.approx(45, abs=0.05)
    assert gaps_over(CrankSlider(), [0, 30, 60], lambda v: 0.0) == {"mm": 0, "at": 0}  # mated faces touch all the way


def test_clashes_by_pair():
    items = [{"components": ["B-1", "A-1"], "volume_mm3": 900.0}, {"components": ["A-1", "C-1"], "volume_mm3": 0}, {"components": ["A-1", "B-1"], "volume_mm3": 0.4}]
    assert tm._clashes(items) == {("A-1", "B-1"): 900.4}  # a lever with two lugs in one plate


# ------------------------------------------------------------------------------------------------ stacks measured in the model


class Size:
    """A dimension of the model (m or rad) with a symmetric tolerance; `held` is a value that an equation gives it at every rebuild."""

    def __init__(self, name, value, tol=0.0, angle=False, held=False, refuses=lambda v: False):
        self.FullName, self.value, self.angle, self.held, self.refuses = name, value, angle, held, refuses
        self.first, self.DrivenState, self.set = value, 0, []
        self.Tolerance = SimpleNamespace(Type=4 if tol else 0, GetMaxValue=lambda: tol, GetMinValue=lambda: -tol, GetHoleFitValue=lambda: "", GetShaftFitValue=lambda: "")

    SystemValue = property(lambda self: self.value)

    def GetType(self): return int(self.angle)
    def GetSystemValue3(self, option, names): return (self.value,)

    def SetSystemValue3(self, value, where, names):
        if self.refuses(value):
            return 2
        self.value = value
        self.set.append(value)
        return 0


@pytest.fixture
def plate(sw, monkeypatch):  # noqa: F811
    """A plate of height H with a hole of diameter D at the distance L from a corner, under the angle T."""
    deg = math.radians
    sizes = {"H": Size("H", 0.080, 0.0002), "L": Size("L", 0.100, 0.0003), "T": Size("T", deg(30), deg(0.5), angle=True), "D": Size("D", 0.010, 0.0001)}
    doc = sw(Doc("part", [Feature("Plate")], dims=sizes))
    doc.sizes, doc.lost = sizes, lambda: False
    monkeypatch.setattr(SW, "_C", SimpleNamespace(**CONSTANTS, swDimensionDriven=1))

    def rebuild(d):
        d.rebuilt.append(1)
        for size in d.sizes.values():
            if size.held:
                size.value = size.first
        d.features[0].error = 10 if d.sizes["H"].value > 0.0805 else 0

    monkeypatch.setattr(SW, "rebuild", rebuild)

    class End:
        def __init__(self, d, ref): self.ref = ref

        def shape(self):
            if doc.lost():
                raise SwError(f"{self.ref} is gone.")
            at = {n: size.value * 1000 for n, size in sizes.items()}
            if self.ref == "top":
                return sm.Shape("plane", [10, at["H"], 0], [0, 1, 0])
            t = sizes["T"].value
            return sm.Shape("axis", [at["L"] * math.cos(t), at["L"] * math.sin(t), 0], [0, 0, 1], at["D"] / 2, True)

    monkeypatch.setattr(sm, "End", End)
    return doc


BETWEEN = {"between": ["hole", "top"]}
ALL = [{"dimension": n} for n in "HLTD"]


def test_stack_measured_in_the_model(plate):
    r = ti.tolerance_stack(contributors=ALL, result=BETWEEN, requirement={"min": 23.8}, samples=2000)
    assert r["nominal"] == 25 and [row["sensitivity"] for row in r["contributors"]] == pytest.approx([1, -0.5, -1.51148, -0.5], abs=2e-5)
    assert r["contributors"][2]["curvature"] == pytest.approx(0.015231, abs=1e-6) and r["contributors"][2]["unit"] == "deg" and "curvature" not in r["contributors"][0]
    assert r["worst_case"] == pytest.approx([23.8462, 26.1576], abs=1e-4)  # the movements one by one, and
    assert r["worst_case_measured"] == pytest.approx([23.8439, 26.1554], abs=1e-4)  # all at once: H - L sin t - D / 2
    assert r["rss"][1] - r["rss"][0] == pytest.approx(2 * 0.79759, abs=1e-3) and sum(row["share_rss"] for row in r["contributors"]) == pytest.approx(1, abs=2e-3)
    assert r["worst_case_ok"] is True and r["restored"] is True and r["rebuilds"] == 12 == len(plate.rebuilt) and "warning" not in r
    assert all(size.value == size.first for size in plate.sizes.values())
    # the measured corner counts as well: 23.8450 lies between the two
    assert ti.tolerance_stack(contributors=ALL, result=BETWEEN, requirement={"min": 23.845}, samples=1000)["worst_case_ok"] is False


def test_measured_stack_takes_limits_and_other_contributors(plate):
    r = ti.tolerance_stack(result=BETWEEN, samples=1000, contributors=[
        {"dimension": "H", "lower": -0.1, "upper": 0, "name": "height"}, {"gdt": "position", "tolerance": 0.2}, {"nominal": 2, "plus": 0.1, "minus": 0, "direction": -1}])
    assert r["nominal"] == 23 and r["worst_case"] == r["worst_case_measured"] == [22.7, 23.1]  # 25 - 0.1 - 0.1 - 2.1 and 25 + 0.1 - 2
    assert [(row["name"], row["source"]) for row in r["contributors"]] == [("height", "given"), ("position 0.2", "given"), ("#3", "given")]
    # a tolerance large enough to close the gap goes on below zero
    r = ti.tolerance_stack(contributors=[{"dimension": "D", "plus": 60, "minus": 0}], result=BETWEEN, samples=1000)
    assert r["worst_case"] == [-5, 25] == r["worst_case_measured"] and r["rebuilds"] == 4  # the one corner is the limit it was measured at


def test_measured_stack_puts_everything_back(plate):
    def refused(why, contributors=ALL, **more):
        with pytest.raises(SwError, match=why):
            ti.tolerance_stack(**{"contributors": contributors, "result": BETWEEN, "samples": 1000} | more)
        assert all(size.value == size.first for size in plate.sizes.values())

    refused("With H = 81: the model does not rebuild .Plate.*Every dimension is back", [{"dimension": "H", "plus": 1}])
    assert plate.features[0].error == 0
    plate.sizes["D"].held = True
    refused("after the rebuild D had another value than the one set: an equation")
    plate.sizes["D"].held = False
    plate.sizes["L"].refuses = lambda v: v > 0.1002
    refused("With L = 100.3: SolidWorks does not take it: the value is invalid")
    plate.sizes["L"].refuses = lambda v: False
    plate.lost = lambda: plate.sizes["T"].value > math.radians(30.2)
    refused("With T = 30.5: hole is gone")
    # a value that does not go back is named
    plate.sizes["L"].refuses = lambda v: v == 0.1 and plate.sizes["L"].set
    with pytest.raises(SwError, match="could not be put back completely: L .was 100.: SolidWorks does not take it.*Set it right with set_dimensions, or undo.$"):
        ti.tolerance_stack(contributors=[{"dimension": "L"}], result=BETWEEN)


def test_measured_stack_checks_before_it_touches_anything(plate):
    for contributors, more, why in (
            ([{"dimension": "H", "direction": -1}], {}, "the model itself says how H counts; leave direction out"),
            ([{"dimension": "H"}, {"dimension": "H"}], {}, "the same dimension as H"),
            ([{"nominal": 1, "plus": 0.1}], {}, "names none"), ([{"dimension": "X"}], {}, "no dimension 'X'"),
            (ALL, {"expression": "H"}, "not both"), (ALL, {"result": {"between": ["top"]}}, "the two references"),
            (ALL, {"result": BETWEEN | {"of": 1}}, "result has no of"), (ALL, {"result": BETWEEN | {"value": "gap"}}, "value must be one of")):
        with pytest.raises(SwError, match=why):
            ti.tolerance_stack(**{"contributors": contributors, "result": BETWEEN} | more)
    plate.sizes["H"].Tolerance.Type = plate.sizes["D"].Tolerance.Type = 0
    with pytest.raises(SwError, match="No tolerance on H, D. Give plus"):
        ti.tolerance_stack(contributors=ALL, result=BETWEEN)
    plate.sizes["L"].DrivenState = 1
    equations = ['"wall" = 25', '"L" = 2 * "D"']
    plate.GetEquationMgr = lambda: SimpleNamespace(GetCount=lambda: len(equations), Equation=lambda i: equations[i])
    with pytest.raises(SwError, match='an equation sets L .*"L" = 2 . "D".*Give the dimensions in it instead'):
        ti.tolerance_stack(contributors=ALL, result=BETWEEN)
    equations.pop()
    with pytest.raises(SwError, match="L is a driven dimension"):
        ti.tolerance_stack(contributors=ALL, result=BETWEEN)
    plate.SketchManager.ActiveSketch = object()
    with pytest.raises(SwError, match="A sketch is open"):
        ti.tolerance_stack(contributors=ALL, result=BETWEEN)
    assert not plate.rebuilt and not any(size.set for size in plate.sizes.values())


def test_gap_between_shapes():
    plane, axis, point = (partial(sm.Shape, kind) for kind in ("plane", "axis", "point"))
    x, y, z = [1.0, 0, 0], [0, 1.0, 0], [0, 0, 1.0]

    def gap(a, b, value="distance", then=None):
        """Read once, or a second time after the ends have moved: the first reading gives the sign."""
        read = sm.Gap(value)
        first = read(a, b)
        return read(*then) if then else first

    slot = plane([0, 0, 0], x)
    assert gap(slot, plane([12, 5, 5], [-1.0, 0, 0])) == 12 and gap(slot, plane([-12, 0, 0], x)) == 12
    assert gap(slot, plane([12, 0, 0], x), then=(slot, plane([-1, 0, 0], x))) == -1  # not 1: it went through
    assert gap(slot, plane([0, 0, 0], x), then=(slot, plane([-0.1, 0, 0], x))) == -0.1
    # a wall beside a hole, from either end; without the radii
    hole = axis([20, 0, 7], z, radius=5, hole=True)
    assert gap(slot, hole) == gap(hole, slot) == 15 and gap(slot, hole, "center_distance") == 20
    # a pin in its hole, two holes side by side, an edge along a pin, a ball over a plane
    assert gap(hole, axis([20.1, 0, 0], z, radius=4.8)) == pytest.approx(0.1) and gap(hole, axis([32, 0, 0], z, radius=4, hole=True)) == 3
    assert gap(axis([20, 9, 0], z), axis([20, 0, 0], z, radius=5)) == 4 and gap(slot, point([9, 3, 3], radius=2)) == 7
    assert gap(point([0, 0, 0]), point([3, 4, 0])) == 5 and gap(point([20, 8, 99]), hole, "center_distance") == 8
    # coordinates keep their sign, and need something that has one
    assert gap(hole, slot, "dx") == -20 and gap(point([0, 1, 0]), plane([5, 5, 5], y), "dy") == 4 and gap(slot, point([0, 0, 4]), "dx") == 0
    assert gap(axis([0, 0, 0], z), axis([0, 3, 0], x), "dy") == 3
    for a, b, value, why in ((slot, hole, "dz", "not square to Z"), (hole, hole, "dz", "no single Z position"), (slot, plane([0, 0, 0], y), "distance", "not parallel"),
                             (hole, axis([0, 0, 0], x), "distance", "axes are not parallel"), (slot, axis([0, 0, 0], x), "distance", "not parallel"),
                             (slot, slot, "angle", "the two are parallel"), (slot, axis([0, 0, 0], x), "angle", "square to the flat one"), (slot, point([0, 0, 0]), "angle", "no direction")):
        with pytest.raises(SwError, match=why):
            gap(a, b, value)
    # angles go on past 90 deg, and an axis past a plane
    lean = lambda d: [math.cos(math.radians(d)), math.sin(math.radians(d)), 0]
    assert gap(slot, plane([0, 0, 0], lean(60)), "angle") == pytest.approx(60) and gap(slot, plane([0, 0, 0], lean(150)), "angle") == pytest.approx(30)
    assert gap(slot, plane([0, 0, 0], y), "angle", then=(slot, plane([0, 0, 0], lean(91)))) == pytest.approx(91)
    assert gap(slot, axis([0, 0, 0], y), "angle", then=(slot, axis([0, 0, 0], lean(91)))) == pytest.approx(-1)


def test_measured_stack_of_a_component(sw, monkeypatch):  # noqa: F811
    """A dimension of a part is set in the configuration the component uses; its twins are named."""
    monkeypatch.setattr(SW, "_C", SimpleNamespace(**CONSTANTS, swDimensionDriven=1))
    size, asked = Size("D1@Boss@plate.Part", 0.012, 0.0001), []
    size.SetSystemValue3 = lambda value, where, names: asked.append((where, names)) or setattr(size, "value", value) or 0
    model = Doc("part")
    model.GetTitle = lambda: "plate"
    stands = SimpleNamespace(ArrayData=[1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0])
    comp = lambda name, **more: SimpleNamespace(**{"Name2": name, "Solving": 0, "GetSpecificTransform": lambda assembled: stands, "ReferencedConfiguration": "Long", "GetSuppression2": lambda: 2, "GetPathName": lambda: "C:\\w\\plate.SLDPRT",
                                                   "GetModelDoc2": lambda: model, "FeatureByName": lambda n: SimpleNamespace(Parameter=lambda d: size if (n, d) == ("Boss", "D1") else None)} | more)
    doc = sw(Doc("assembly", comps=[comp("plate-1"), comp("plate-2"), comp("lid-1", GetModelDoc2=lambda: None, GetPathName=lambda: "C:\\w\\lid.SLDPRT")]))
    monkeypatch.setattr(sm, "End", lambda d, ref: SimpleNamespace(shape=lambda: sm.Shape("plane", [0, 0, 0 if ref == "floor" else 20.5 - 2000 * size.value], [0, 0, 1.0])))
    r = ti.tolerance_stack(contributors=[{"dimension": "D1@Boss@plate-1"}], result={"between": ["floor", "top"]}, samples=1000)
    assert (r["nominal"], r["contributors"][0]["sensitivity"], r["worst_case_measured"]) == (3.5, 2, [3.3, 3.7])  # |20.5 - 2 x 12| grows with the thickness
    assert asked[0] == (3, ["Long"]) and size.value == 0.012 and "plate-1, plate-2 are the same part" in r["warning"] and len(doc.rebuilt) == 4
    for name, why in (("D1@Boss@lid-1", "lid-1 is lightweight.*action='resolve'"), ("D2@Boss@plate-1", "plate-1 has no dimension 'D2@Boss'"),
                      ("D1@Boss@plate.Part", "'D1@Boss@plate-1'"), ("D1@Boss@cap-1", "named with its component")):
        with pytest.raises(SwError, match=why):
            ti.tolerance_stack(contributors=[{"dimension": name}], result={"between": ["floor", "top"]})


@pytest.mark.parametrize("exploded", [False, True])
def test_measured_stack_puts_pushed_parts_back(sw, monkeypatch, exploded):  # noqa: F811
    """A dimension takes a slide along that the mates leave free, and leaves it there when it goes back: both places satisfy them."""
    monkeypatch.setattr(SW, "_C", SimpleNamespace(**CONSTANTS, swDimensionDriven=1))
    monkeypatch.setattr(ta, "_transform", lambda values: SimpleNamespace(ArrayData=list(values)))
    monkeypatch.setattr(SW, "assembly", lambda d: d)
    size, sticks = Size("D1@Distance1@Kit", 0.010, 0.0002), []

    def gone(ref): raise SwError(f"{ref} is gone.")

    class Sliding(Located):
        """What is set is the place where it is shown, 50 mm further out while the assembly is exploded."""
        x = 0.0
        def GetSpecificTransform(self, assembled): return SimpleNamespace(ArrayData=[1, 0, 0, 0, 1, 0, 0, 0, 1, self.x, 0, 0, 1, 0, 0, 0])

        @property
        def Transform2(self): return SimpleNamespace(ArrayData=[1, 0, 0, 0, 1, 0, 0, 0, 1, self.x + 0.05 * doc.exploded, 0, 0, 1, 0, 0, 0])
        @Transform2.setter
        def Transform2(self, t):
            if self.x and not sticks:  # nothing to put back while it is made
                self.x = t.ArrayData[9] - 0.05 * doc.exploded

    slide, plate = Sliding("slide-1"), Sliding("plate-1")
    doc = sw(Doc("assembly", [Feature("Mates", "MateGroup")], dims={"D1@Distance1": size}, comps=[slide, plate, Located("off-1", state=0)]))
    doc.exploded, doc.GetExplodedViewNames, doc.ShowExploded2 = exploded, lambda: ["View1"], lambda on, name: setattr(doc, "exploded", on)
    slide.x = 0.0095  # behind the mate: the first rebuild, which was pending, puts it at 10

    def rebuild(d):
        d.rebuilt.append(1)
        slide.x, plate.x = max(slide.x, size.value), 0.1 + size.value

    monkeypatch.setattr(SW, "rebuild", rebuild)
    monkeypatch.setattr(sm, "End", lambda d, ref: SimpleNamespace(shape=lambda: sm.Shape("plane", [{"floor": 0, "slide": 1000 * slide.x, "plate": 1000 * plate.x}[ref], 0, 0], [1.0, 0, 0])))

    def measured(to): return ti.tolerance_stack(contributors=[{"dimension": "D1@Distance1"}], result={"between": ["floor", to]}, samples=1000)

    r = measured("plate")
    assert r["worst_case_measured"] == [109.8, 110.2] and r["restored"] is True and "warning" not in r and doc.exploded is exploded
    assert slide.x == pytest.approx(0.010, abs=1e-9) and size.value == 0.010
    # the gap itself hangs on it: 10 at nominal, and 10.2 from then on
    with pytest.raises(SwError, match="depends on where slide-1 stands, and the mates leave that open.*Hold it with a mate.*Every dimension is back at its value.$"):
        measured("slide")
    assert slide.x == pytest.approx(0.010, abs=1e-9)
    # one that does not go back is named, and the stack is not lost
    sticks.append(1)
    r = measured("plate")
    assert r["restored"] is False and r["worst_case"] == [109.8, 110.2] and "undo" not in r["warning"]
    assert "slide-1 did not go back to where it stood. Move slide-1 to position=[10.0, 0.0, 0.0], rotation=[0.0, 0.0, 0.0] with edit_component(action='move')." in r["warning"]
    slide.x = 0.010
    monkeypatch.setattr(sm, "End", lambda d, ref: SimpleNamespace(shape=lambda: sm.Shape("plane", [size.value * 1000, 0, 0], [1.0, 0, 0]) if size.value < 0.0101 or ref == "floor" else gone(ref)))
    with pytest.raises(SwError, match="= 10.2: plate is gone. Every dimension is back at its value. slide-1 did not go back"):
        measured("plate")
    # nor is a dimension of an assembly set right by an undo
    size.set.clear()
    size.refuses = lambda v: v == 0.010 and size.set
    with pytest.raises(SwError, match=r"could not be put back completely: .*Set it right with set_dimensions\.( slide-1 .*)?$"):
        measured("plate")


def test_measured_stack_names_the_limit_mates_it_depends_on(sw, monkeypatch):  # noqa: F811
    """A slide 1 to 5 mm above a plate. SolidWorks keeps it at the value the limit mate has, wherever the plate goes."""
    monkeypatch.setattr(SW, "_C", SimpleNamespace(**CONSTANTS, swDimensionDriven=1))
    monkeypatch.setattr(SW, "assembly", lambda d: d)
    sizes = {n: Size(f"{n}@Kit", v, 0.0002, refuses=refuses) for n, v, refuses in (
        ("D1@Distance1", 0.010, lambda v: False), ("D1@LimitDistance1", 0.001, lambda v: not 0.001 - 1e-9 <= v <= 0.005 + 1e-9), ("D1@LimitDistance2", 0.007, lambda v: not 0 <= v <= 0.007 + 1e-9))}
    parts = [Located(f"{n}-1") for n in ("plate", "slide", "door")]
    for part in parts:
        part.GetSpecificTransform = lambda assembled: SimpleNamespace(ArrayData=[1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0])
    limited = [mate(name, "MateLimitDistanceDim", 5, (parts[k], 2), (parts[0], 2), value=0.0, limits=limits) for name, k, limits in (
        ("LimitDistance1", 1, (0, 0.004)), ("LimitDistance2", 2, (-0.007, 0)))]
    for f in limited:  # the dimension of the mate and the one the document gives are the same
        held, size = f.GetSpecificFeature2(), sizes[f"D1@{f.Name}"]
        held.DisplayDimension2 = lambda i, size=size: SimpleNamespace(GetDimension2=lambda j: size)
        f.GetSpecificFeature2 = lambda held=held: held
    sw(Doc("assembly", [Feature("Mates", "MateGroup", subs=limited)], dims=sizes, comps=parts)).GetEquationMgr = lambda: SimpleNamespace(GetCount=lambda: 0)
    sees = {"floor": lambda: 0.0, "plate": lambda: sizes["D1@Distance1"].value, "slide": lambda: sizes["D1@Distance1"].value + sizes["D1@LimitDistance1"].value}
    monkeypatch.setattr(sm, "End", lambda d, ref: SimpleNamespace(shape=lambda: sm.Shape("plane", [0, 0, 1000 * sees[ref]()], [0, 0, 1.0])))
    lift = {"dimension": "D1@Distance1"}

    def measured(to, *more): return ti.tolerance_stack(contributors=[lift, *more], result={"between": ["floor", to]}, samples=1000)

    r = measured("plate")
    assert r["worst_case_measured"] == [9.8, 10.2] and "warning" not in r and r["rebuilds"] == 6 and len(r["contributors"]) == 1
    r = measured("slide")
    assert r["nominal"] == 11 and r["worst_case"] == r["worst_case_measured"] == [10.8, 11.2] and r["restored"] is True
    assert "where slide-1 and plate-1 stand within the limit mate LimitDistance1 (1 to 5 mm): SolidWorks keeps it at its present value, 1," in r["warning"] and "LimitDistance2" not in r["warning"]
    # the contributor it asks for, at one end of its range
    assert "{dimension: 'D1@LimitDistance1', lower: 0, upper: 4}" in r["warning"]
    r = measured("slide", {"dimension": "D1@LimitDistance1", "lower": 0, "upper": 4})
    assert r["worst_case"] == r["worst_case_measured"] == [10.8, 15.2] and "warning" not in r and r["contributors"][1]["sensitivity"] == 1
    # one that cannot be moved is said, and everything goes back all the same
    sizes["D1@LimitDistance2"].DrivenState = 1
    sizes["D1@LimitDistance1"].refuses = lambda v: v != 0.001
    r = measured("slide")
    assert r["worst_case"] == [10.8, 11.2] and "LimitDistance1 could not be moved within its range (other mates hold the parts, or something else sets the value)" in r["warning"]
    assert "LimitDistance2 could not be tried: LimitDistance2: D1@LimitDistance2 is a driven dimension" in r["warning"]
    assert all(size.value == size.first for size in sizes.values())
    # each is tried by itself, the second in the same place as the first and by as much
    sizes["D1@LimitDistance2"].DrivenState, sizes["D1@LimitDistance2"].refuses, sizes["D1@LimitDistance1"].refuses = 0, lambda v: False, lambda v: False
    limited[1].GetSpecificFeature2().MinimumVariation, limited[1].GetSpecificFeature2().MaximumVariation = 0, 0.004
    sees["slide"] = lambda: sizes["D1@Distance1"].value + sizes["D1@LimitDistance2"].value
    assert "within the limit mate LimitDistance2 (7 to 11 mm)" in measured("slide")["warning"]


@pytest.mark.parametrize("others", [0, 1])
def test_measured_stack_beside_a_limit_mate_of_a_part_that_is_held(sw, monkeypatch, others):  # noqa: F811
    """Distance1 holds the plate and LimitDistance1 is only its stop: at every rebuild SolidWorks gives it the distance there is."""
    monkeypatch.setattr(SW, "_C", SimpleNamespace(**CONSTANTS, swDimensionDriven=1))
    monkeypatch.setattr(SW, "assembly", lambda d: d)
    lift, stop = Size("D1@Distance1@Kit", 0.010, 0.0002), Size("D1@LimitDistance1@Kit", 0.010)
    plate, base = parts = [Located("plate-1"), Located("base-1")]
    plate.GetSpecificTransform = base.GetSpecificTransform = lambda assembled: SimpleNamespace(ArrayData=[1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0])
    limited = [mate(f"LimitDistance{k + 1}", "MateLimitDistanceDim", 5, (plate, 2), (base, 2), value=0.0, limits=(-0.005, 0.005)) for k in range(1 + others)]
    for f in limited:
        held = f.GetSpecificFeature2()
        held.DisplayDimension2 = lambda i: SimpleNamespace(GetDimension2=lambda j: stop)
        f.GetSpecificFeature2 = lambda held=held: held
    sw(Doc("assembly", [Feature("Mates", "MateGroup", subs=limited)], dims={"D1@Distance1": lift, "D1@LimitDistance1": stop}, comps=parts)).GetEquationMgr = lambda: SimpleNamespace(GetCount=lambda: 0)
    monkeypatch.setattr(SW, "rebuild", lambda doc: setattr(stop, "value", lift.value))
    monkeypatch.setattr(sm, "End", lambda d, ref: SimpleNamespace(shape=lambda: sm.Shape("plane", [0, 0, 1000 * lift.value if ref == "plate" else 0.0], [0, 0, 1.0])))
    r = ti.tolerance_stack(contributors=[{"dimension": "D1@Distance1"}], result={"between": ["floor", "plate"]}, samples=1000)
    assert r["worst_case_measured"] == [9.8, 10.2] and r["restored"] is True and lift.value == stop.value == 0.010
    # with a second one the two may hold each other, and there can be play in both
    assert ("LimitDistance1, LimitDistance2 could not be moved within their range" in r["warning"]) if others else "warning" not in r


def test_measured_stack_of_a_limit_angle_stays_on_one_side_of_zero(sw, monkeypatch):  # noqa: F811
    """A flap of 100 mm. SolidWorks takes -5 for the value of its limit angle, says so afterwards, and puts the flap where 5 puts it."""
    monkeypatch.setattr(SW, "_C", SimpleNamespace(**CONSTANTS, swDimensionDriven=1))
    monkeypatch.setattr(SW, "assembly", lambda d: d)
    lift, swing = Size("D1@Distance1@Kit", 0.010, 0.0002), Size("D1@LimitAngle1@Kit", 0.0, 0.0, angle=True)
    flap, base = Located("flap-1"), Located("base-1")
    for part in (flap, base):
        part.GetSpecificTransform = lambda assembled: SimpleNamespace(ArrayData=[1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0])
    stop = mate("LimitAngle1", "MateLimitAngleDim", 6, (flap, 2), (base, 2), value=0.0, limits=(math.radians(-10), math.radians(40)), angle=True)
    held = stop.GetSpecificFeature2()
    held.DisplayDimension2 = lambda i: SimpleNamespace(GetDimension2=lambda j: swing)
    stop.GetSpecificFeature2 = lambda: held
    doc = sw(Doc("assembly", [Feature("Mates", "MateGroup", subs=[stop])], dims={"D1@Distance1": lift, "D1@LimitAngle1": swing}, comps=[flap, base]))
    doc.GetEquationMgr, doc.FeatureByName = lambda: SimpleNamespace(GetCount=lambda: 0), lambda name: stop if name == "LimitAngle1" else None
    tip = lambda: 1000 * lift.value + 100 * math.sin(abs(swing.value))
    monkeypatch.setattr(sm, "End", lambda d, ref: SimpleNamespace(shape=lambda: sm.Shape("plane", [0, 0, tip() if ref == "tip" else 0], [0, 0, 1.0])))

    def measured(**play): return ti.tolerance_stack(contributors=[{"dimension": "D1@Distance1"}, *([{"dimension": "D1@LimitAngle1", **play}] if play else [])], result={"between": ["floor", "tip"]}, samples=1000)

    with pytest.raises(SwError, match=r"D1@LimitAngle1 is the value of a limit angle and passes 0 deg on its way from -10 to 40.*same side.*Put an angle mate in its place"):
        measured(lower=-10, upper=40)
    assert not swing.set and swing.value == 0  # nothing was touched
    out = measured(lower=0, upper=30)
    assert out["worst_case_measured"] == pytest.approx([9.8, 60.2], abs=1e-3) and out["restored"] is True
    out = measured()
    assert "within the limit mate LimitAngle1 (-10 to 40 deg)" in out["warning"] and "does not take that value past 0 deg" in out["warning"] and "lower:" not in out["warning"]
    for free in (90, 180):  # and there SolidWorks goes on to the other side
        swing.value = swing.first = math.radians(free)
        assert measured(lower=-10, upper=10)["restored"] is True


def test_measured_stack_of_an_angle_mate_goes_past_zero(sw, monkeypatch):  # noqa: F811
    """A flap of 100 mm at 0 deg. SolidWorks refuses -5 for its angle mate, and 355 puts it where -5 is meant."""
    monkeypatch.setattr(SW, "_C", SimpleNamespace(**CONSTANTS, swDimensionDriven=1))
    monkeypatch.setattr(SW, "assembly", lambda d: d)
    swing = Size("D1@Angle1@Kit", 0.0, 0.0, angle=True, refuses=lambda v: not 0 <= v <= 2 * math.pi)
    flap, base = Located("flap-1"), Located("base-1")
    for part in (flap, base):
        part.GetSpecificTransform = lambda assembled: SimpleNamespace(ArrayData=[1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0])
    held = mate("Angle1", "MateAngleDim", 6, (flap, 2), (base, 2), value=0.0, angle=True)
    doc = sw(Doc("assembly", [Feature("Mates", "MateGroup", subs=[held])], dims={"D1@Angle1": swing}, comps=[flap, base]))
    doc.GetEquationMgr, doc.FeatureByName = lambda: SimpleNamespace(GetCount=lambda: 0), lambda name: held if name == "Angle1" else None
    monkeypatch.setattr(sm, "End", lambda d, ref: SimpleNamespace(shape=lambda: sm.Shape("plane", [0, 0, 150 + 100 * math.sin(swing.value) if ref == "tip" else 0], [0, 0, 1.0])))
    out = ti.tolerance_stack(contributors=[{"dimension": "D1@Angle1", "plus": 5, "minus": 5}], result={"between": ["floor", "tip"]}, samples=1000)
    reach = 100 * math.sin(math.radians(5))
    assert out["nominal"] == 150 and out["worst_case_measured"] == pytest.approx([150 - reach, 150 + reach], abs=1e-3) and out["restored"] is True and swing.value == 0
    assert math.degrees(max(swing.set)) == pytest.approx(355)


def test_units_of_a_measured_angle(plate, monkeypatch):
    """The leaning axis of the hole against the plate: 30 deg, 0.5 to either side, and what is not a dimension in degrees as well."""
    tilt = lambda ref: SimpleNamespace(shape=lambda: sm.Shape("plane", O, turned(0 if ref == "top" else math.degrees(plate.sizes["T"].value))[0]))
    monkeypatch.setattr(sm, "End", lambda d, ref: tilt(ref))
    angle = {"result": BETWEEN | {"value": "angle"}, "samples": 1000}
    lean = {"dimension": "T"}
    r = ti.tolerance_stack(contributors=[lean, {"nominal": 0, "plus": 0.1, "unit": "deg", "name": "play"}], **angle)
    assert r["worst_case"] == [29.4, 30.6] and [row["unit"] for row in r["contributors"]] == ["deg", "deg"] and r["result"]["unit"] == "deg"
    # 0.2 mm of zone over 100 mm of face: 0.1 to either side is 0.0573 deg
    zone = {"gdt": "parallelism", "tolerance": 0.2}
    r = ti.tolerance_stack(contributors=[lean, {**zone, "sensitivity": math.degrees(1) / 100}], **angle)
    assert r["worst_case"] == [29.4427, 30.5573] and r["contributors"][1]["unit"] == "mm"
    for more, why in ((zone, r"parallelism 0.2 is a length, not an angle: give its sensitivity \(deg of result per mm; for a zone on a face L mm long that is 57.3 / L\)\.$"),
                      ({"nominal": 0, "plus": 0.1}, r"#2 is a length, not an angle: give unit: 'deg' if it is an angle, or its sensitivity \(deg of result per mm\)\.$"),
                      ({"nominal": 0, "plus": 0.1, "unit": "mm"}, "#2 is a length, not an angle: give its sensitivity")):
        with pytest.raises(SwError, match=why):
            ti.tolerance_stack(contributors=[lean, more], **angle)
    # a length goes on taking lengths, and a formula takes what it is given
    with pytest.raises(SwError, match=r"play is an angle, not a length: give its sensitivity \(mm of result per deg\)\.$"):
        ti.tolerance_stack(contributors=[{"dimension": "H"}, {"nominal": 0, "plus": 0.1, "unit": "deg", "name": "play"}], result=BETWEEN)
    with pytest.raises(SwError, match="per deg., or an expression that uses it"):
        ti.tolerance_stack(contributors=[{"nominal": 0, "plus": 0.1, "unit": "deg"}])


def test_unit_of_a_dimension_that_is_moved(plate):
    inch = [{"dimension": "L", "plus": 0.005, "minus": 0.005, "unit": "in"}]
    for more in ({"result": BETWEEN}, {}):
        with pytest.raises(SwError, match="L counts in mm, not 'in'; give its values in mm and leave unit out"):
            ti.tolerance_stack(contributors=inch, **more)
    assert not plate.rebuilt
    same = [{"dimension": "L", "unit": " MM"}, {"dimension": "T", "unit": "deg"}]
    assert ti.tolerance_stack(contributors=same, result=BETWEEN, samples=1000)["nominal"] == 25


def test_bonus_that_grows_with_the_hole():
    c = [{"name": "edge", "nominal": 20}, {"name": "u", "nominal": 0, "plus": 1}, {"name": "hole", "nominal": 10, "plus": 0.2, "minus": 0}]
    assert ti.tolerance_stack(contributors=c, expression="edge + u * (0.2 + hole - 10) / 2 - hole / 2", samples=1000)["worst_case"] == [14.7, 15.1]


def test_tolerances_of_model_dimensions(sw, monkeypatch):  # noqa: F811
    monkeypatch.setattr(SW, "_C", SimpleNamespace(**CONSTANTS))

    class Tol:
        def __init__(self): self.Type, self.limits = 0, (0.0, 0.0)
        def GetMinValue(self): return self.limits[0]
        def GetMaxValue(self): return self.limits[1]
        def GetHoleFitValue(self): return ""
        GetShaftFitValue = GetHoleFitValue
        def SetValues(self, low, high):
            self.limits = (low, high)
            return high < 0.001

    sizes = {n: Size(n, 0.01) for n in ("D1@A", "D2@A")}
    for size in sizes.values():
        size.Tolerance = Tol()
    sw(Doc("part", dims=sizes))
    out = ti.set_dimensions(tolerances={"D1@A": {"type": "symmetric", "plus": 0.2}}, values={"D2@A": 12})
    assert out["changed"] == {"D2@A": 12} and out["tolerances"] == {"D1@A": {"type": "symmetric", "plus": 0.2}}
    assert ti._toleranced(sizes["D1@A"], "D1@A") == (10, 0.2, 0.2, "mm")
    with pytest.raises(SwError, match="rejected the tolerance on D2@A.*Nothing was changed"):
        ti.set_dimensions(tolerances={"D1@A": {"plus": 0.3, "minus": 0.1}, "D2@A": {"plus": 5}}, values={"D2@A": 13})
    sizes["D2@A"].refuses = lambda v: v > 0.02
    with pytest.raises(SwError, match="rejected D2@A = 30.*Nothing was changed"):
        ti.set_dimensions(tolerances={"D1@A": {"plus": 0.3, "minus": 0.1}}, values={"D2@A": 30})
    assert ti._toleranced(sizes["D1@A"], "D1@A") == (10, 0.2, 0.2, "mm") and sizes["D2@A"].Tolerance.Type == 0 and sizes["D2@A"].value == 0.012
    with pytest.raises(SwError, match="Give values"):
        ti.set_dimensions()


# ------------------------------------------------------------------------------------------------ followers of a path


class Line:
    def __init__(self, a, b): self.a, self.b = a, b

    def GetClosestPointOn(self, *p):
        way = fo.unit([q - v for v, q in zip(self.a, self.b)])
        t = fo.dot([q - v for v, q in zip(self.a, p)], way)
        return (*fo.ahead(self.a, way, t), t, 0)

    def Evaluate2(self, t, n):
        way = fo.unit([q - v for v, q in zip(self.a, self.b)])
        return (*fo.ahead(self.a, way, t), *way, 1)


class Circle:
    """In the XY plane of its own coordinates, running against the clock."""

    def __init__(self, x, y, r): self.x, self.y, self.r = x, y, r

    def GetClosestPointOn(self, *p):
        t = math.atan2(p[1] - self.y, p[0] - self.x)
        return (*self.Evaluate2(t, 0)[:3], t, 0)

    def Evaluate2(self, t, n):
        c, s = math.cos(t), math.sin(t)
        return (self.x + self.r * c, self.y + self.r * s, 0.0, -self.r * s, self.r * c, 0.0, 1)

    def arc(self, a, b): return [list(self.Evaluate2(math.radians(a + (b - a) * k / 8), 0)[:3]) for k in range(9)]


def track(*curves, out=lambda p: list(p), back=lambda p: list(p)):
    return fo.Track([fo.Piece(c, points, out, back) for c, points in curves])


BEND = Circle(0.1, 0.1, 0.1)  # R 100 mm, tangent to the X axis at x = 100 mm


def test_path_of_a_line_and_an_arc():
    line = Line([0.1, 0, 0], [0, 0, 0])  # drawn against the arc's sense
    t = track((line, [[0.1, 0, 0], [0, 0, 0]]), (BEND, BEND.arc(-90, 0)))
    t.check_corners()
    assert t.length == pytest.approx(0.1 + 0.1 * math.pi / 2, rel=1e-2) and not t.closed and len(t.joints) == 1
    first, last = t.samples[0], t.samples[-1]
    assert {tuple(round(c, 9) for c in s.at) for s in (first, last)} == {(0, 0, 0), (0.2, 0.1, 0)}
    side = 1 if first.at[0] < 0.05 else -1
    assert all(fo.dot(a.way, [q - p for p, q in zip(a.at, b.at)]) > 0 for a, b in zip(t.samples, t.samples[1:]))  # one sense all along
    assert all(math.dist(s.at[:2], (0.1, 0.1)) == pytest.approx(0.1, abs=1e-12) for s in t.samples if s.at[0] > 0.1 + 1e-9)  # on the arc, not on its chords
    # 30 deg into the bend the tangent has turned by 30 deg; exact between the samples
    q, way = t.at([0.1 + 0.11 * math.sin(math.radians(30)), 0.1 - 0.11 * math.cos(math.radians(30)), 0.004])
    assert math.dist(q[:2], (0.1, 0.1)) == pytest.approx(0.1) and [side * c for c in way] == pytest.approx([math.cos(math.radians(30)), 0.5, 0])
    # close to the joint as well, where the line would go on beyond its end and the circle before its start
    for at, turn in ((0.09999, 0), (0.1001, 0.0573), (0.10025, 0.14324)):
        q, way = t.at([at, 0.0001, 0])
        assert fo.between([side * c for c in way], [1.0, 0, 0]) == pytest.approx(turn, abs=1e-3) and q[1] == pytest.approx(0.1 - 0.1 * math.cos(math.radians(turn)), abs=1e-9)
    # the second corner, 40 mm ahead: the line goes on, and round the bend it runs on a radius of sqrt(100^2 + 40^2)
    points = fo.ahead_curve(t, side, 0.04)
    far = [p for s, p in zip(t.samples, points) if s.at[0] > 0.1 + 1e-9]
    assert all(math.dist(p[:2], (0.1, 0.1)) == pytest.approx(0.1077033, abs=1e-7) for p in far)
    assert all(p == pytest.approx([s.at[0] + 0.04, 0, 0]) for s, p in zip(t.samples, points) if s.at[0] < 0.1 - 1e-9)
    assert fo.fitted(t, side, 0.04, lambda p: min(math.dist(p, q) for q in points)) < 0.0003  # half a step at most: it asks for places on that curve
    exact = lambda p: min(abs(p[1]) if p[0] <= 0.14 + 1e-9 else 1, abs(math.dist(p[:2], (0.1, 0.1)) - math.hypot(0.1, 0.04)))
    assert fo.fitted(t, side, 0.04, exact) < 1e-9


def test_path_in_a_sketch_on_another_plane():
    # sketch x, y on the Top plane are x and -z of the assembly
    t = track((BEND, BEND.arc(-90, 0)), out=lambda p: [p[0], p[2] + 0.05, -p[1]], back=lambda p: [p[0], -p[2], p[1] - 0.05])
    assert t.samples[0].at == pytest.approx([0.1, 0.05, 0]) and t.samples[-1].at == pytest.approx([0.2, 0.05, -0.1])
    assert t.samples[-1].way == pytest.approx([0, 0, -1]) and t.at([0.21, 0.05, -0.1])[0] == pytest.approx([0.2, 0.05, -0.1])


def test_corner_in_a_path():
    a, b = Line([0, 0, 0], [0.1, 0, 0]), [0.2, 0.1 * math.tan(math.radians(10)), 0]
    t = track((a, [a.a, a.b]), (Line(a.b, b), [a.b, b]))
    with pytest.raises(SwError, match=r"corner of 10.0 deg at \[100.0, 0.0, 0.0\] mm.*two_point"):
        t.check_corners()
    round_track = Circle(0, 0, 0.05)
    closed = track((round_track, round_track.arc(0, 360)))
    closed.check_corners()
    assert closed.closed and len(closed.joints) == 1


def test_two_corners_on_the_path():
    t = track((BEND, BEND.arc(-90, 90)))
    for length, angle, middle in ((0.04, 11.537, 2.0204), (0.1, 30, 13.3975)):  # asin(L / 2R), R - sqrt(R^2 - L^2 / 4)
        i, q = t.spot(100, 1, length)
        p = t.samples[i]
        assert i == 100 and math.dist(p.at, q) == pytest.approx(length, abs=1e-7)
        assert fo.between([b - a for a, b in zip(p.at, q)], p.way) == pytest.approx(angle, abs=2e-3)
        half = [(a + b) / 2 for a, b in zip(p.at, q)]
        assert 1000 * math.dist(half, t.at(half)[0]) == pytest.approx(middle, abs=1e-3)
    # near the end it starts far enough back, either way round
    n = len(t.samples)
    i, q = t.spot(n - 3, 1, 0.04)
    assert i < n - 3 and math.dist(t.samples[i].at, t.samples[-1].at) >= 0.04 and math.dist(q, t.samples[-1].at) < 0.0006
    i, q = t.spot(3, -1, 0.04)
    assert i > 3 and math.dist(t.samples[i].at, q) == pytest.approx(0.04, abs=1e-6)
    with pytest.raises(SwError, match="shorter than the 250 mm"):
        t.spot(0, 1, 0.25)


def test_corner_behind_the_other():
    """A carriage fits a bend either way round: which way it stands tells the place of its corners along the path."""
    path = track((BEND, BEND.arc(-90, 90)))
    here, there = path.samples[len(path.samples) // 2].at, path.samples[len(path.samples) // 2 + 9].at
    assert not path.behind(here, there, 1) and path.behind(there, here, 1) and path.behind(here, there, -1) and not path.behind(there, here, -1)
    ring = Circle(0, 0, 0.05)
    path = track((ring, ring.arc(0, 360)))  # the short way round
    first, last = path.samples[3].at, path.samples[-4].at
    assert path.behind(first, last, 1) and not path.behind(last, first, 1) and not path.behind(first, last, -1)


def test_curve_is_selected_where_the_corner_goes(sw, monkeypatch):  # noqa: F811
    """By its name and that point, which the solver goes by; where the name leads to another curve, as it lies."""
    picked = []
    curve = lambda: SimpleNamespace(GetName=lambda: "Spline1", Select4=lambda append, data: picked.append((it, data.Mark)))  # noqa: E731
    it, other = curve(), curve()
    named = {"Spline1@3DSketch2": it, "Spline1@Sketch1": other}

    def by_name(name, kind, x, y, z, append, mark, callout, how):
        picked.extend([(named[name], mark, [x, y, z])] if name in named else [])
        return name in named

    chosen = SimpleNamespace(GetSelectedObjectCount2=lambda mark: len(picked), GetSelectedObject6=lambda n, mark: picked[n - 1][0], DeSelect2=lambda n, mark: picked.pop(n - 1), CreateSelectData=SimpleNamespace)
    monkeypatch.setattr(type(SW), "app", SimpleNamespace(IsSame=lambda a, b: int(a is b)))
    doc = SimpleNamespace(SelectionManager=chosen, Extension=SimpleNamespace(SelectByID2=by_name))
    for sketch, want in (("3DSketch2", (it, 1, [0.1, 0.2, 0])), ("Sketch1", (it, 1)), ("Sketch9", (it, 1))):
        picked.clear()
        fo._marked(doc, it, sketch, [0.1, 0.2, 0])()
        assert picked == [want]


def test_follower_is_turned_along_the_path():
    x, y, z = [1.0, 0, 0], [0, 1.0, 0], [0, 0, 1.0]
    assert fo.turned_to(x, x, z, z) == [x, y, z]
    lean = fo.unit([1, 1, 0.5])
    rows = fo.turned_to(y, lean, z, z)  # its own Y goes ahead, its Z stays as upright as the climb leaves it, and X is level
    assert rows[1] == pytest.approx(lean) and rows[0][2] == pytest.approx(0) and rows[2][2] > 0.9
    assert all(fo.dot(rows[a], rows[b]) == pytest.approx(float(a == b), abs=1e-12) for a in range(3) for b in range(3)) and fo.cross(rows[0], rows[1]) == pytest.approx(rows[2])


def test_path_options_of_a_mate():
    given = {"distance": None, "angle": None, "percent": None, "slot_position": "free", "path_orientation": "tangent", "forward": "vertex@A-1/0,0,0", "up": "plane:Top", "reverse": True}
    assert ta._check_mate_options("path", "free", given) is None
    assert "forward, up, reverse had no effect: type='path' with path_orientation='fixed'" in ta._check_mate_options("path", "free", given | {"path_orientation": "fixed"})
    assert "path_orientation, forward, up, reverse had no effect: type='lock'" in ta._check_mate_options("lock", "free", given)


# ------------------------------------------------------------------------------------------------ exploded views that turn


def lean(v, axis, deg):
    """A vector turned about a unit axis through the origin."""
    rows = turned_about(axis, deg)
    return [sum(v[j] * rows[j][k] for j in range(3)) for k in range(3)]


class Exploded:
    """An assembly whose one step moves and turns its components along `way`, against the sense asked for where `against` says so."""

    def __init__(self, way, against=(False, False), group=False, takes_axis=True):
        self.way, self.against, self.group, self.takes_axis = way, against, group, takes_axis
        self.steps, self.shown = [], []
        self.home = {"A-1": [0.0, 0.0, 0.0], "B-1": [0.1, 0.0, 0.0]}
        self.middle = [0.02, 0.01, 0.008]  # of the box of each, from its origin
        self.comps = [type("Placed", (Component,), {"Transform2": property(lambda c: self.place(c.Name2))})(n) for n in self.home]

    def place(self, name):
        rows, at = [[1.0, 0, 0], [0, 1.0, 0], [0, 0, 1.0]], self.home[name]
        for st in self.steps:
            go = st.dist * (-1 if st.ReverseTranslationDirection != self.against[0] else 1)
            deg = st.deg * (-1 if st.ReverseRotationDirection != self.against[1] else 1)
            axis = self.way if st.axis else (0.0, 0.0, 1.0)
            centre = [a + b for a, b in zip(self.home["A-1" if self.group else name], self.middle)]
            rows = [lean(r, axis, deg) for r in rows]
            at = [c + a + go * w for c, a, w in zip(centre, lean([p - c for p, c in zip(at, centre)], axis, deg), self.way)]
        return SimpleNamespace(ArrayData=[*rows[0], *rows[1], *rows[2], *at, 1, 0, 0, 0])

    def AddExplodeStep2(self, dist, index, reverse, angle, ring, *flags):
        st = SimpleNamespace(Name="Step1", dist=dist, deg=math.degrees(angle), axis=False, ReverseTranslationDirection=reverse, ReverseRotationDirection=False, SetExplodeDirection=lambda obj, k: True)
        st.SetRotationAxis = lambda obj, k: setattr(st, "axis", self.takes_axis)
        self.steps.append(st)
        return st, 0


@pytest.mark.parametrize("against", [(False, False), (True, False), (False, True), (True, True)])
def test_explode_step_that_turns_about_its_direction(sw, monkeypatch, against):  # noqa: F811
    way = (math.cos(math.radians(30)), 0.5, 0.0)

    def run(distance, rotate, comps=("A-1",), **more):
        doc = Exploded(way, against, **more)
        sw(doc)
        monkeypatch.setattr(SW, "assembly", lambda d: SimpleNamespace(
            ShowExploded2=lambda *a: doc.shown.append(a), GetExplodedViewNames=lambda: ["Exploded View1"], GetComponents=lambda top: doc.comps))
        monkeypatch.setattr(SW, "rebuild", lambda d: True)
        doc.GetType, doc.GetComponents, doc.ClearSelection2 = lambda: 2, lambda top: doc.comps, lambda all: None
        monkeypatch.setattr(ta.g, "select", lambda *a, **k: None)
        monkeypatch.setattr(ta.g, "resolve", lambda d, ref: SimpleNamespace(kind="edge", obj=None))
        monkeypatch.setattr(ta, "_way_of", lambda d, name, ref: list(way))
        plan = ta._explode_plan(doc, [{"components": list(comps), "direction": "edge@A-1/20,20,16", "distance": distance, "rotate": rotate}])
        added = []
        return doc, added, lambda: ta._explode_step(doc, doc, 0, plan[0], added)

    doc, added, step = run(50, 90)
    assert step() == {"components": ["A-1"], "direction": "edge@A-1/20,20,16", "distance": 50, "rotate": 90, "measured": {"A-1": {"moved_mm": 50, "turned_deg": 90}}}
    assert added == ["Step1"] and doc.shown == [(True, "Exploded View1")]
    # drawn back the other way it turns right-handed about that way: against the edge
    assert run(-50, 90)[2]()["measured"] == {"A-1": {"moved_mm": -50, "turned_deg": -90}}
    assert run(-50, -30)[2]()["measured"] == {"A-1": {"moved_mm": -50, "turned_deg": 30}} and run(0, 30)[2]()["measured"]["A-1"] == {"moved_mm": 0, "turned_deg": 30}
    assert run(30, 720)[2]()["measured"]["A-1"]["turned_deg"] == pytest.approx(0, abs=1e-3) and abs(run(30, 180)[2]()["measured"]["A-1"]["turned_deg"]) == 180
    assert run(50, 90, ("A-1", "B-1"))[2]()["turned"] == "each about an axis of its own" and run(50, 90, ("A-1", "B-1"), group=True)[2]()["turned"] == "together, about one axis"
    with pytest.raises(SwError, match=r"turned A-1 about \[0.0, 0.0, -?1.0\] and not about edge@A-1"):
        run(50, 90, takes_axis=False)[2]()
    with pytest.raises(SwError, match="leave axis out"):
        ta._explode_plan(doc, [{"components": ["A-1"], "direction": "edge@A-1/20,20,16", "rotate": 30, "axis": "z"}])


# ------------------------------------------------------------------------------------------------------ motors with a law


def test_smooth_curve_through_a_table():
    at = ml.through([(0, 0), (1, 10), (4, 10)])
    assert [at(t) for t in (-1, 0, 1, 2.5, 4, 9)] == pytest.approx([0, 0, 10, 10, 10, 10])  # level where the table is, and never past it
    assert max(at(k / 100) for k in range(400)) == pytest.approx(10) and all(at(k / 100) <= at((k + 1) / 100) for k in range(100))
    assert ml.through([(0, 0), (2, 5)])(0.5) == 1.25 and ml.through([(0, 0), (1, 2), (3, 6)])(1.7) == pytest.approx(3.4)  # a straight line stays one
    peak = ml.through([(0, 0), (0.5, 40), (1, -20)])
    assert max(peak(k / 100) for k in range(101)) == peak(0.5) == 40


def test_laws_of_motors():
    law = lambda length=1.0, **m: ml.law_of("motors[0]", m, length)  # noqa: E731
    assert law(rpm=60) is None and law(kind="linear", speed=5) is None
    there = law(oscillate={"travel": 30, "frequency": 1})
    assert (there.unit, there.asked, there.points) == ("deg", ("oscillate", 30, 1), []) and there.value(0.25) == pytest.approx(15) and there.value(0.5) == pytest.approx(30)
    # what SolidWorks was seen to show of a swing of 2 Hz at 0.05 s, 2.538, is the mean of two steps
    quick = law(oscillate={"travel": 30, "frequency": 2})
    assert (quick.value(0.05) + quick.value(0.05 - 1 / 160)) / 2 == pytest.approx(2.538, abs=5e-4) and quick.around(0.05)[0] < 2.538 < quick.around(0.05)[1] < 3.2
    assert [ml.rate_for(t) for t in (0.1, 5, 5.1, 20, 40, 41)] == [160, 160, 80, 40, 20, 16]
    both = law(oscillate={"amplitude": 15, "frequency": 2})
    assert both.asked == ("table",) and both.travel == pytest.approx(30, rel=1e-3) and both.fastest == pytest.approx(15 * 4 * math.pi, rel=1e-3)
    assert len(both.points) == 128 + 1 + 3 and both.points[16] == (0.125, pytest.approx(15))
    move = law(kind="linear", move={"by": -25, "start": 0.2, "duration": 0.5})
    assert (move.unit, move.asked) == ("mm", ("move", -25, 0.2, 0.5)) and [move.value(t) for t in (0.1, 0.45, 0.7, 1)] == pytest.approx([0, -12.5, -25, -25])
    table = law(4.0, table=[[0, 0], [0.51, 10], [1, 10]], hold=True)
    assert table.value(3.9) == 10 and {0, 0.51, 1, 4} <= {t for t, _ in table.points} and min(b[0] - a[0] for a, b in zip(table.points, table.points[1:])) > 1 / 1100
    assert law(formula="25*sin(2*pi*t)").value(0.25) == 25 and law(0.73, formula="sqrt(0.73 - t) - sqrt(0.73)").points[-1][1] == pytest.approx(-math.sqrt(0.73))


@pytest.mark.parametrize("motor, says", [
    ({"rpm": 5, "move": {"by": 90, "duration": 1}}, "takes one of rpm, speed, .* not rpm and move"),
    ({"hold": True, "rpm": 5}, "hold goes with table"),
    ({"oscillate": {"amplitude": 5}}, "oscillate takes .amplitude, frequency."),
    ({"oscillate": {"amplitude": 5, "travel": 10, "frequency": 1}}, "oscillate takes"),
    ({"oscillate": {"amplitude": 5, "frequency": 9}}, "at most 8 Hz"),
    ({"oscillate": {"amplitude": "wide", "frequency": 1}}, "oscillate.amplitude needs a number, not 'wide'"),
    ({"move": 90}, "move takes .by, duration, start."),
    ({"move": {"by": 90, "start": 0.7, "duration": 0.5}}, "ends at 1.2 s and the study at 1 s; set duration=1.2"),
    ({"move": {"by": 90, "duration": 0}}, "lasts more than 0 s"),
    ({"move": {"by": 90, "duration": 0.005}}, "too quick to be shown"),
    ({"move": {"by": 0, "duration": 1}}, "asks for no motion"),
    ({"table": [[0, 5], [1, 10]]}, "they would jump"),
    ({"table": [[0, 0]]}, "two or more"),
    ({"table": [[0, 0], [0.5, 10], [0.5, 20], [1, 0]]}, "table.2. is at 0.5 s, not after 0.5 s"),
    ({"table": [[0, 0], [0.5, 10]]}, "Set hold=true to keep its last value"),
    ({"table": [[0, 0], [2, 10]]}, "set duration=2"),
    ({"formula": "5*cos(t)"}, r"is 5 at t = 0.*'5\*cos\(t\) - \(5\)'"),
    ({"formula": "5*time"}, "Unknown name 'time'.*one of t, the time in seconds"),
    ({"formula": "9*sin(2*pi*64*t)"}, "too quick to be shown"),
    ({"formula": "1/(t - 0.5) + 2"}, "no value at t = 0.5 s"),
    ({"formula": "__import__('os')"}, "motors.0.: The expression"),
])
def test_laws_that_cannot_be_shown(motor, says):
    with pytest.raises(SwError, match=says):
        ml.law_of("motors[0]", motor, 1.0)


class Motor:
    """The data of a motor as SolidWorks was seen to take it, in radians and metres."""

    ReverseDirection, law, files = False, None, []  # noqa: RUF012

    def ConstantSpeedMotor(self, speed): self.law = lambda t: speed * t
    def OscillatingMotor(self, size, f): self.law = lambda t: size / 2 * (1 - math.cos(2 * math.pi * f * t))
    def InterpolatedMotor(self, drive, scheme): assert (drive, scheme) == (0, 1)
    def GetInterpolatedValue(self, t): return self.law(t)

    def DistanceMotor(self, size, start, lasts):
        assert size > 0
        self.law = lambda t: size * (u := min(1, max(0, (t - start) / lasts))) * u * (3 - 2 * u)

    def LoadSplineData(self, path):
        self.files.append(path)
        self.law = ml.through([tuple(map(float, row.split(","))) for row in Path(path).read_text().splitlines()])
        return True


def motor_study(sw, monkeypatch, motor, motor_data=Motor, held=lambda v: v, **args):  # noqa: F811
    """motion_study of one part on a motor. As SolidWorks was seen to, it moves from frame to frame, shows the mean of the law at two of them
    and the last frame before the time asked for, and turns a motor against the axis. What a linear motor drives stays where the last step that
    moved it left it."""
    clock, made = SimpleNamespace(t=0.0, step=1 / 16), []

    def ask(name, *rate):
        clock.step = 1 / rate[0] if rate else clock.step
        return 1 if rate else round(1 / clock.step)
    turns = motor.get("kind", "rotary") == "rotary"

    class Led(Located):
        @property
        def Transform2(self):
            t = clock.t
            while made and not turns and t > 0 and made[0].law(t) == made[0].law(t - clock.step):
                t -= clock.step
            v = held((made[0].law(t) + made[0].law(max(0, t - clock.step))) / 2 * (1 if made[0].ReverseDirection else -1)) if made else 0
            return SimpleNamespace(ArrayData=[c for r in turned_about((0, 0, 1), math.degrees(v) if turns else 0) for c in r] + [0.1, 0 if turns else v, 0, 1, 0, 0, 0])
        @Transform2.setter
        def Transform2(self, t): pass

    class Study:
        Name, IsActive, IsPlaying, end = "Motion Study 1", False, False, 0.0
        def Activate(self): pass
        def GetProperties(self, kind): return self
        def SetDuration(self, t): self.end = t
        def SetTime(self, t): clock.t = min(self.end, math.floor(t / clock.step + 1e-9) * clock.step)
        def GetTime(self): return self.end  # as it was asked for, wherever the last step ended
        def CreateDefinition(self, kind): return motor_data()

        def CreateFeature(self, data):
            made.append(data)
            return data

        def Calculate(self):
            clock.t = math.floor(self.end * 1280 + 1e-6) / 1280
            return True

    dropped = []
    manager = SimpleNamespace(CreateMotionStudy=Study, ActivateMotionStudy=lambda label: True, DeleteMotionStudy=lambda name: dropped.append(name) or True, GetMotionStudyNames=list)
    doc = sw(Doc("assembly", [Feature("Mates", "MateGroup")], comps=[Led("flap-1")]))
    monkeypatch.setattr(SW, "_C", SimpleNamespace(**CONSTANTS, swSimulationMotorDrive_Displacement=0))
    doc.GraphicsRedraw2 = lambda: None
    doc.Extension = SimpleNamespace(GetMotionStudyManager=lambda: manager)
    monkeypatch.setattr(ta.g, "resolve", lambda d, ref: SimpleNamespace(obj=ref))
    monkeypatch.setattr(ml, "Interface", lambda obj, iface: SimpleNamespace(ask=ask))
    monkeypatch.setattr("time.sleep", lambda s: None)
    try:
        out = ta.motion_study(motors=[{"face": "face@flap-1/0,0,0", **motor}], **args)
    except SwError:
        assert dropped == ["Motion Study 1 failed"]  # nothing is left behind
        raise
    return out, made[0]


def test_study_with_a_motor_of_its_own_law(sw, monkeypatch):  # noqa: F811
    swing = {"oscillate": {"travel": 30, "frequency": 1}}
    out, _ = motor_study(sw, monkeypatch, swing, times=[0.25, 1.0])  # late by half of 1/160 s, at 94 deg/s
    assert [r["motors"] for r in out["results"]] == [[{"motor": 0, "law_deg": 15, "reached_deg": 14.706}], [{"motor": 0, "law_deg": 0, "reached_deg": 0.006}]]
    assert out["results"][0]["components"]["flap-1"] == {"moved_mm": [0, 0, 0], "turned_deg": 14.706, "axis": [0, 0, -1]} and "law_note" in out
    long, _ = motor_study(sw, monkeypatch, swing, duration=45.0)  # too long for more frames than SolidWorks gives a study
    assert long["results"][0]["motors"] == [{"motor": 0, "law_deg": 0, "reached_deg": 0.571}] and "steps of 1/16 s in this study" in long["law_note"]
    assert out["motor_laws"] == [{"motor": 0, "component": "flap-1", "unit": "deg", "travel": 30, "fastest_per_s": pytest.approx(94.24, abs=0.02), "positive_axis": [0, 0, -1]}]
    assert "motor_note" not in out
    # a negative travel turns the motor round, and so does reverse; the law keeps its sign
    out, data = motor_study(sw, monkeypatch, {"move": {"by": -90, "start": 0.2, "duration": 0.5}}, times=[0.2, 1.0])
    assert data.ReverseDirection and out["motor_laws"][0]["positive_axis"] == [0, 0, -1] and "law_note" not in out
    assert [r["motors"][0]["reached_deg"] for r in out["results"]] == [0, -90] and out["results"][1]["components"]["flap-1"]["axis"] == [0, 0, 1]
    out, data = motor_study(sw, monkeypatch, {"move": {"by": -90, "duration": 0.5}, "reverse": True})
    assert not data.ReverseDirection and out["motor_laws"][0]["positive_axis"] == [0, 0, 1] and out["results"][0]["motors"][0]["reached_deg"] == -90
    # more than a turn is counted out; at the end of the move the mean of the last two steps is still a little short
    assert motor_study(sw, monkeypatch, {"move": {"by": 500, "duration": 2}}, duration=2.0)[0]["results"][0]["motors"][0]["reached_deg"] == 499.993


def test_study_with_a_table_or_a_formula(sw, monkeypatch):  # noqa: F811
    monkeypatch.setattr(Motor, "files", [])
    out, _ = motor_study(sw, monkeypatch, {"table": [[0, 0], [1, 10], [4, 10]]}, duration=4.0, times=[2, 4])
    assert [r["motors"][0] for r in out["results"]] == [{"motor": 0, "law_deg": 10, "reached_deg": 10}] * 2 and not {"law_note", "motor_note"} & out.keys()
    out, _ = motor_study(sw, monkeypatch, {"kind": "linear", "formula": "-25*t**2"}, times=[0.5, 1.0])
    assert [r["motors"][0]["law_mm"] for r in out["results"]] == [-6.25, -25] and out["motor_laws"][0]["positive_direction"] == [0, -1, 0]
    assert out["results"][0]["motors"][0]["reached_mm"] == pytest.approx(-25 * (0.5**2 + 0.49375**2) / 2, abs=2e-3)
    between, _ = motor_study(sw, monkeypatch, {"kind": "linear", "formula": "-25*t**2"}, times=[0.333])  # between two frames: solved to
    assert between["results"][0]["motors"][0]["reached_mm"] == pytest.approx(-25 * (0.3328125**2 + 0.3265625**2) / 2, abs=2e-3)
    assert between["results"][0]["solved_time_s"] == 0.332813 and between["results"][0]["motors"][0]["law_mm"] == -2.769  # 25 mm x (426 / 1280)2: the solver goes in whole steps
    out, _ = motor_study(sw, monkeypatch, {"kind": "linear", "formula": "-25*t**2"})
    assert out["results"][0]["motors"][0]["reached_mm"] == pytest.approx(-25 * (1 + 0.99375**2) / 2, abs=0.01)  # the table goes level after its end, and a little before
    # a slider does not get all the way: in long studies the mean of the law at 11/16 and 12/16 s, long after that as well
    rest = {"kind": "linear", "move": {"by": 25, "duration": 0.75}}
    assert motor_study(sw, monkeypatch, rest)[0]["results"][0]["motors"] == [{"motor": 0, "law_mm": 25, "reached_mm": 24.997}]
    for more in ({"duration": 45.0}, {"duration": 90.0}):
        out, _ = motor_study(sw, monkeypatch, rest, **more)
        assert out["results"][0]["motors"] == [{"motor": 0, "law_mm": 25, "reached_mm": 24.754}] and "motor_note" not in out and "stays that far behind where its law comes to rest" in out["law_note"]
    assert "motors[0] had taken flap-1 to 20.0 mm" in motor_study(sw, monkeypatch, rest, held=lambda v: max(v, -0.02))[0]["motor_note"]
    out, _ = motor_study(sw, monkeypatch, {"oscillate": {"amplitude": 15, "frequency": 1}}, times=[0.25, 0.75])
    assert [r["motors"][0]["reached_deg"] for r in out["results"]] == pytest.approx([15, -15], abs=0.02)
    assert len(Motor.files) == 5 and not any(Path(f).exists() for f in Motor.files)


def test_study_says_when_the_motor_was_not_followed(sw, monkeypatch):  # noqa: F811
    out, _ = motor_study(sw, monkeypatch, {"move": {"by": 90, "duration": 0.5}}, held=lambda v: max(v, -math.radians(40)))
    assert out["results"][0]["motors"] == [{"motor": 0, "law_deg": 90, "reached_deg": 40}]
    assert out["motor_note"] == "motors[0] had taken flap-1 to 40.0 deg at 1 s, where its law asks for 90.0: look for a mate or a contact that holds the part back."
    out, _ = motor_study(sw, monkeypatch, {"move": {"by": 720, "duration": 0.5}}, held=lambda v: v / 2)
    assert "up to 2160 deg/s: Basic Motion turns no motor faster than 120 rpm" in out["motor_note"]
    out, _ = motor_study(sw, monkeypatch, {"formula": "20*t"}, held=lambda v: 0.0)
    assert out["results"][0]["motors"][0]["reached_deg"] == 0 and "to 0.0 deg at 1 s" in out["motor_note"]


def test_study_whose_table_is_not_taken(sw, monkeypatch):  # noqa: F811
    monkeypatch.setattr(Motor, "files", [])
    refusing = type("Refusing", (Motor,), {"LoadSplineData": lambda self, path: self.files.append(path)})
    with pytest.raises(SwError, match="did not take the table"):
        motor_study(sw, monkeypatch, {"formula": "20*t"}, motor_data=refusing)
    other = type("Other", (Motor,), {"GetInterpolatedValue": lambda self, t: self.law(t) * 1.1})
    with pytest.raises(SwError, match="another way than it was given"):
        motor_study(sw, monkeypatch, {"formula": "20*t"}, motor_data=other)
    assert not any(Path(f).exists() for f in Motor.files) and Motor.files
