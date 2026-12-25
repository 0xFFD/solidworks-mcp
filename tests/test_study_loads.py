"""Gravity, contact and springs of a motion study, against stand-ins that move as Basic Motion was seen to."""

from __future__ import annotations

import math
import re
from copy import copy
from itertools import combinations
from types import SimpleNamespace

import guard  # noqa: F401
import pytest
from test_assembly import CONSTANTS, Doc, Feature, Located, sw  # noqa: F401

from solidworks_mcp import study_loads as sl
from solidworks_mcp import tools_assembly as ta
from solidworks_mcp import tools_inspect as ti
from solidworks_mcp import tools_motion as tm
from solidworks_mcp.com import SW
from solidworks_mcp.errors import SwError

KINDS = {74: "AEMGravity", 85: "AEM3DContact", 81: "AEMLinearSpring"}
STEP = 1 / 1280  # s
SUNK = 0.000105  # m that parts in contact go into each other


class Box(Located):
    """A part that goes up and down the y axis: its middle (m), and how far it reaches up and down from there."""

    clock = None  # the study that is shown

    def __init__(self, name, y, reach=0.01, mass=0.05, fixed=False, path=None, material="Steel", solid=True, hidden=False, turns=0, **more):
        super().__init__(name, path or f"C:\\w\\{name.rpartition('/')[2].rpartition('-')[0]}.SLDPRT", material=material, **more)
        self.y, self.reach, self.mass, self.fixed, self.solid, self.hidden, self.turns = y, reach, mass, fixed, solid, hidden, turns  # deg/s about z

    @property
    def Transform2(self):
        a = math.radians(self.turns * self.clock.t) if self.clock else 0.0
        return SimpleNamespace(ArrayData=[math.cos(a), math.sin(a), 0, -math.sin(a), math.cos(a), 0, 0, 0, 1, 0, self.y, 0, 1, 0, 0, 0])
    @Transform2.setter
    def Transform2(self, t): pass
    def GetBodies2(self, kind): return (Slab(2 * self.reach, self.solid != "hidden"),) if self.solid else None
    def IsHidden(self, consider): return self.hidden
    def GetBox(self, planes, sketches): return [-0.01, self.y - self.reach, -0.01, 0.01, self.y + self.reach, 0.01]


class Slab:
    """A body of 20 x 20 mm, so many metres high."""

    Name, at = "Boss-Extrude1", 0.0

    def __init__(self, thick, shown=True): self.thick, self.Visible = thick, shown
    def GetMassProperties(self, density): return [0, 0, 0, 4e-4 * self.thick, 8e-4 + 0.08 * self.thick]
    def Copy2(self, wire): return copy(self)

    def ApplyTransform(self, t):
        self.at += t.ArrayData[10]
        return True

    def Operations2(self, kind, other):
        deep = (self.thick + other.thick) / 2 - abs(self.at - other.at)
        return ((Slab(deep),), 0) if deep > 1e-9 else (None, 1067)


class Study:
    """Falls, springs and contacts in the steps of the solver. SolidWorks takes a contact with a sub-assembly and then ignores it, and lets a part through that
    goes on by its thickness in one step; a spring has 0.7 of
    its stiffness and none within 2.5 mm of its free length, and what CreateFeature gives back is not always what it made."""

    Name, IsActive, IsPlaying, end, rate, holds = "Motion Study 1", False, False, 0.0, 16, True

    def __init__(self, comps):
        self.comps, self.home, self.made, self.frames, self.t = comps, [c.y for c in comps], [], [], 0.0
        for c in comps:
            c.clock = self

    def Activate(self): pass
    def GetProperties(self, kind): return self
    def SetDuration(self, t): self.end = t
    def GetTime(self): return self.t
    def GetMotionFeatures(self): return [SimpleNamespace(GetTypeName2=lambda k=k: KINDS[k]) for k, _ in self.made] or None

    def ask(self, name, *rate):
        self.rate = rate[0] if rate else self.rate
        return self.rate

    def CreateDefinition(self, kind):
        data = {74: {"Axis": 2, "ReverseDirection": True, "Strength": 9.80665, "DirectionReference": None}, 85: {"ContactComponents": None},
                81: {"SpringConstant": 1.0, "FreeLength": 0.0}}[kind]
        self.kind = kind
        out = SimpleNamespace(**data)
        out.SetEndPoints = lambda a, b: setattr(out, "ends", (a, b)) or True
        return out

    def CreateFeature(self, data):
        self.made.append((self.kind, data))
        return self.made[0]

    def pull(self, c):
        """Newtons on a part, up."""
        force = 0.0
        for kind, d in self.made:
            if kind == 74 and (d.Axis == 1 or d.DirectionReference):
                force += c.mass * d.Strength * (-1 if d.ReverseDirection else 1)
            elif kind == 81 and any(e.owner is c for e in d.ends):
                (own, at), (_, to) = sorted(((e.owner, (e.owner.y if e.owner else 0) + e.up) for e in d.ends), key=lambda e: e[0] is not c)
                stretch = abs(to - at) - d.FreeLength
                force += 0.7 * d.SpringConstant * math.copysign(max(0.0, abs(stretch) - 0.0025), stretch) * math.copysign(1, to - at)
        return force

    def Calculate(self):
        loose = [c for c in self.comps if not c.fixed]
        speed = {c.Name2: 0.0 for c in loose}
        for c, y in zip(self.comps, self.home):
            c.y = y
        self.frames = [list(self.home)]
        for k in range(1, round(self.end / STEP) + 1):
            for c in loose:
                speed[c.Name2] += self.pull(c) / c.mass * STEP
                c.y += speed[c.Name2] * STEP
                for other in {o for kind, d in self.made if kind == 85 and c in d.ContactComponents for o in d.ContactComponents if o is not c and o.path.endswith("PRT")}:
                    room = c.reach + other.reach - SUNK
                    if self.holds and abs(c.y - other.y) < room and abs(speed[c.Name2]) * STEP < 2 * c.reach:
                        c.y, speed[c.Name2] = other.y + math.copysign(room, c.y - other.y), 0.0
            if k % (1280 // self.rate) == 0 or k == round(self.end / STEP):
                self.frames.append([c.y for c in self.comps])
        self.t = self.end
        return True

    def SetTime(self, t):
        self.t = t
        for c, y in zip(self.comps, self.frames[min(len(self.frames) - 1, int(t * self.rate + 1e-9))] if self.frames else self.home):
            c.y = y


@pytest.fixture
def world(sw, monkeypatch):  # noqa: F811
    """motion_study of boxes, with the study that it made."""

    def study(*comps, clash=(), **args):
        monkeypatch.setattr(SW, "_C", SimpleNamespace(**CONSTANTS, swFmAEMGravity=74, swFmAEM3DContact=85, swFmAEMLinearMotionSpring=81, swSolidBody=0,
                                                         SWBODYINTERSECT=15901, swBodyOperationNoIntersect=1067, swBodyOperationDisjointBodies=5))
        doc, made, dropped = sw(Doc("assembly", [Feature("Mates", "MateGroup")], comps=comps)), [], []
        doc.GraphicsRedraw2 = lambda: None
        doc.ClosestDistance = lambda p, q: (max(1e-18, abs(p.y - q.y) - p.reach - q.reach) if p.path.endswith("PRT") and q.path.endswith("PRT") else -1.0, None, None)
        doc.Extension = SimpleNamespace(GetMotionStudyManager=lambda: SimpleNamespace(
            CreateMotionStudy=lambda: made.append(Study(list(comps))) or made[-1], ActivateMotionStudy=lambda label: True, DeleteMotionStudy=lambda name: dropped.append(name) or True,
            GetMotionStudyNames=list))
        by_name = {c.Name2: c for c in comps}

        def resolve(d, ref):
            """'vertex@Ball-1/0,10,0' is 10 mm above the middle of Ball-1; 'edge@' a full round edge there, 'edge@.../0,10,1' a straight one."""
            kind, _, rest = ref.partition("@" if "@" in ref else ":")
            owner, _, at = rest.rpartition("/")
            up = float(at.split(",")[1]) / 1000 if "," in at else 0.0
            curve = SimpleNamespace(IsCircle=lambda: not ref.endswith("1"), CircleParams=(0, up, 0, 0, 1, 0, 0.005))
            obj = SimpleNamespace(owner=by_name.get(owner), up=up, GetPoint=lambda: (0, up, 0), X=0, Y=0, Z=0, GetCurve=lambda: curve, GetStartVertex=lambda: None)
            return SimpleNamespace(kind=kind, obj=obj, component=owner or None)

        # a stick along x, 60 mm long and 10 mm thick, about its middle
        monkeypatch.setattr(ti, "_mass_of", lambda d, items: SimpleNamespace(
            Mass=items[0].mass, CenterOfMass=(0, items[0].y, 0), PrincipalMomentsOfInertia=[items[0].mass * v / 12 for v in (2e-4, 3.7e-3, 3.7e-3)],
            PrincipalAxesOfInertia=lambda i: [float(i == j) for j in range(3)]))
        monkeypatch.setattr(ta.g, "resolve", resolve)
        monkeypatch.setattr(ta.motor_laws, "Interface", lambda props, iface: props)

        def clashes():
            deep = [(p, q, p.reach + q.reach - abs(p.y - q.y)) for p, q in combinations([c for c in comps if c.path.endswith("PRT")], 2)]
            return [SimpleNamespace(Components=[p, q], Volume=4e-4 * d, GetInterferenceBody=lambda d=d: Slab(d)) for p, q, d in deep if d > 1e-9] + [
                SimpleNamespace(Components=[by_name[n] for n in clash], Volume=1.25e-8, GetInterferenceBody=lambda: None)][:bool(clash)]

        doc.InterferenceDetectionManager = SimpleNamespace(GetInterferences=lambda: clashes() or None, Done=lambda: None)
        monkeypatch.setattr("time.sleep", lambda s: None)
        out = ta.motion_study(**args)
        assert not dropped and [c.y for c in comps] == made[0].home
        return out, made[0]

    return study


def test_a_part_falls(world):
    out, study = world(Box("Ball-1", 0.0), Box("Plate-1", -1.0, fixed=True), gravity={"direction": "-y"}, times=[0.25, 0.3331, 1.0])
    fell = [-r["components"]["Ball-1"]["moved_mm"][1] for r in out["results"]]
    assert fell == pytest.approx([9806.65 * t * t / 2 for t in (0.25, 0.3331, 1.0)], rel=0.004) and study.rate == 160
    assert out["gravity"] == {"pulls": [0, -1, 0], "strength": 9.80665} and out["fell_freely"] == ["Ball-1"] and "Fix or mate what should stay" in out["loads_note"]
    assert not {"contacts", "springs", "mass_warning", "warning"} & out.keys() and "contacts" not in out["results"][0]
    assert [r.get("solved_time_s") for r in out["results"]] == [None, 0.332813, None]  # 426 whole steps of 1/1280 s
    # over so soon that the steps of the solver count: 0.05 s are 64 of them, and the fall 65/64 of the one by hand
    out, _ = world(Box("Ball-1", 0.0), gravity={"direction": "-y"}, duration=0.05)
    assert out["results"][0]["components"]["Ball-1"]["moved_mm"][1] == pytest.approx(-12.258 * 65 / 64, abs=0.001) and out["fell_freely"] == ["Ball-1"] and "1/2560 s ahead (0.8 % too far at 0.1 s" in out["loads_note"]
    # the other way, on the moon, for a while longer than there are fine frames
    up, study = world(Box("Ball-1", 0.0), gravity={"direction": "+Y", "strength": 1.62}, duration=8.0)
    assert up["results"][0]["components"]["Ball-1"]["moved_mm"][1] == pytest.approx(1620 * 32, rel=0.001) and study.rate == 80 and not study.made[0][1].ReverseDirection


def test_gravity_square_onto_a_face(world, monkeypatch):
    lines = {"plane:Top": (None, [0.0, 1.0, 0.0]), "edge@Ball-1/0,0,1": ([0, 0, 0], [0.0, 1.0, 0.0])}
    monkeypatch.setattr(tm, "_line_of", lambda doc, ref: lines[ref])
    out, study = world(Box("Ball-1", 0.0), gravity={"direction": "plane:Top"})
    assert out["gravity"]["pulls"] == [0, -1, 0] and study.made[0][1].DirectionReference is not None and out["results"][0]["components"]["Ball-1"]["moved_mm"][1] < -4900
    with pytest.raises(SwError, match="neither a plane nor a flat face"):
        world(Box("Ball-1", 0.0), gravity={"direction": "edge@Ball-1/0,0,1"})
    # the pull turns with the part that the face is on: what is said of its direction holds as long as that does not turn
    lines["face@Kit-1/Wheel-1/0,10,0"] = lines["plane:Top"]
    kit = Box("Kit-1", 0.0, fixed=True, path="C:\\w\\kit.SLDASM")
    for speed, solving in ((0, 0), (0, 1), (360, 1)):  # deg/s
        wheel, kit.Solving = Box("Kit-1/Wheel-1", 0.0, turns=speed), solving
        args = {"gravity": {"direction": "face@Kit-1/Wheel-1/0,10,0"}}
        if speed:
            with pytest.raises(SwError, match=r"gravity: Kit-1/Wheel-1 had turned at 0.025 s, and the pull square onto face@Kit-1/Wheel-1/0,10,0 turns with it. Give '-y'"):
                world(Box("Ball-1", 0.0), kit, wheel, **args)
        else:
            assert world(Box("Ball-1", 0.0), kit, wheel, **args)[0]["gravity"]["pulls"] == [0, -1, 0]


def test_a_part_lands_on_another(world):
    ball = lambda **more: Box("Ball-1", 0.12, **more)  # 100 mm above the plate
    out, study = world(ball(), Box("Plate-1", 0.0, fixed=True), Box("Loose-1", 5.0), gravity={"direction": "-y"}, contacts=[["Ball-1", "Plate-1"]], times=[0.1, 0.5])
    assert [r["contacts"] for r in out["results"]] == [[{"between": ["Ball-1", "Plate-1"], "gap_mm": pytest.approx(100 - 49.4, abs=0.1)}], [{"between": ["Ball-1", "Plate-1"], "gap_mm": 0}]]
    # sqrt(2 * 0.1 / g) is 0.1428 s, and the next frame of 1/160 s 0.14375 s
    assert out["contacts"] == [{"between": ["Ball-1", "Plate-1"], "start_gap_mm": 100, "touched_at_s": 0.14375}] and out["fell_freely"] == ["Loose-1"]
    assert out["results"][1]["components"]["Ball-1"]["moved_mm"][1] == pytest.approx(-100.105) and "do not bounce" in out["loads_note"]
    # one that never gets there, and one that lies there from the start
    out, _ = world(ball(material=""), Box("Plate-1", 0.0, fixed=True), gravity={"direction": "+y"}, contacts=[["Plate-1", "Ball-1"]])
    assert out["contacts"] == [{"between": ["Plate-1", "Ball-1"], "start_gap_mm": 100, "touched_at_s": None, "closest_mm": 100}] and "No material on" in out["mass_warning"]
    out, _ = world(Box("Ball-1", 0.02 - 1e-8), Box("Plate-1", 0.0, fixed=True), gravity={"direction": "-y"}, contacts=[["Plate-1", "Ball-1"]])
    assert out["contacts"][0]["touched_at_s"] == 0 and "fell_freely" not in out
    # looked at before it lands, and a study that is over by then: it has something to land on
    for more in ({"times": [0.1]}, {"duration": 0.1}):
        out, _ = world(ball(), Box("Plate-1", 0.0, fixed=True), gravity={"direction": "-y"}, contacts=[["Ball-1", "Plate-1"]], **more)
        assert "fell_freely" not in out and (out["contacts"][0]["touched_at_s"] is None) is ("duration" in more)


def test_contacts_that_do_not_hold_are_told(world, monkeypatch):
    """A sheet of 1 mm that comes down at 1.4 m/s goes on by 1.1 mm in a step of the solver, and is through; one that comes slower is not."""
    sheet, floor = lambda y: Box("Sheet-1", y, reach=0.0005), Box("Plate-1", 0.0, fixed=True)
    drop = {"gravity": {"direction": "-y"}, "contacts": [["Sheet-1", "Plate-1"]], "duration": 0.5}
    out, _ = world(sheet(0.1105), floor, **drop)
    assert out["contacts_warning"].startswith("Sheet-1 and Plate-1 met at 1.") and "about 0.9 mm thick, so it may have gone through" in out["contacts_warning"]
    assert "Sheet-1 fell freely all the time as well" in out["loads_note"] and "fell_freely" not in out
    out, _ = world(sheet(0.0305), floor, **drop)
    assert "contacts_warning" not in out and out["results"][0]["components"]["Sheet-1"]["moved_mm"][1] == pytest.approx(-20.105)
    # should SolidWorks take a contact and let the two into each other all the same
    monkeypatch.setattr(Study, "holds", False)
    # 10 mm deep, of which twice the volume over the surface makes 2 x 4000 / 1600 = 5
    out, _ = world(Box("Ball-1", 0.12), floor, gravity={"direction": "-y", "strength": 1}, contacts=[["Ball-1", "Plate-1"]], duration=0.47)
    assert out["contacts_warning"].startswith("Ball-1 and Plate-1 are some 5.0 mm deep in each other at 0.469 s. Where Basic Motion")
    with monkeypatch.context() as m:  # after more looks than there are for one call the end is still looked at
        m.setattr(sl, "_INSIDE", 0)
        out, _ = world(Box("Ball-1", 0.12), floor, gravity={"direction": "-y", "strength": 1}, contacts=[["Ball-1", "Plate-1"]], duration=0.47)
        assert "5.0 mm deep in each other at the end" in out["contacts_warning"]
    # through and out at the other side by the end, as a motor can push a part: 40 mm at 0.45 m/s, from 0.447 to 0.529 s
    out, _ = world(Box("Ball-1", 0.12), floor, gravity={"direction": "-y", "strength": 1}, contacts=[["Ball-1", "Plate-1"]], duration=0.8)
    told = re.match(r"Ball-1 and Plate-1 are some ([\d.]+) mm deep in each other at ([\d.]+) s\. Where Basic Motion", out["contacts_warning"])
    assert told and 1 < float(told[1]) < 7 and 0.447 < float(told[2]) < 0.529 and out["contacts"][0]["touched_at_s"] == 0.45


def test_a_stack_in_one_contact(world):
    """Of the 15 pairs of six parts only those that touched are told."""
    stack = [Box("Plate-1", 0.0, fixed=True), *(Box(f"Box-{i}", 0.025 * i) for i in range(1, 6))]
    out, study = world(*stack, gravity={"direction": "-y"}, contacts=[[b.Name2 for b in stack]], times=[0.05, 1.0])
    touching = [["Plate-1", "Box-1"], *([f"Box-{i}", f"Box-{i + 1}"] for i in range(1, 5))]
    assert [c["between"] for c in out["contacts"]] == [c["between"] for c in out["results"][0]["contacts"]] == touching and "10 more pairs of parts in contacts were not seen to touch" in out["loads_note"]
    assert len([1 for kind, _ in study.made if kind == 85]) == 1 and out["results"][1]["components"]["Box-5"]["moved_mm"][1] == pytest.approx(-25.5, abs=0.2)


def twenty():
    return [sl.Pair((a, b), [(SimpleNamespace(Name2=a), SimpleNamespace(Name2=b))], start=900.0, gaps={0: 900.0}) for a, b in combinations([f"Box-{i}" for i in range(20)], 2)]


def shaken(k):
    """Poses of parts that go to and fro so far that any two of them could meet at any time."""
    return {f"Box-{i}": ([[1, 0, 0], [0, 1, 0], [0, 0, 1]], [i * (k % 8), 0, 0]) for i in range(20)}


def watched(monkeypatch, pairs, gap, poses, looks=range(4, 801, 4)):
    """What Loads.watch sees of pairs that are `gap(pair, frame)` apart: the frames that were shown and the pairs that were measured. Parts without a pose stand still."""
    clock, shown, measured = SimpleNamespace(k=0), [], []
    monkeypatch.setattr(ta, "_show", lambda st, t: shown.append(setattr(clock, "k", round(t * 160))))
    monkeypatch.setattr(sl, "_gap", lambda doc, p: measured.append(p) or gap(p, clock.k))
    loads, still = sl.Loads.__new__(sl.Loads), ([[1, 0, 0], [0, 1, 0], [0, 0, 1]], [0, 0, 0])
    loads.pairs, loads.springs, loads.gravity = pairs, [], None
    loads.reach = {q.Name2: (q.Name2, 0.3) for p in pairs for q in p.parts[0]}
    for name in ("_through", "_check"):
        monkeypatch.setattr(loads, name, lambda *a: None)
    loads.watch(None, None, list(looks), 160, [dict.fromkeys(loads.reach, still) | poses(k) for k in (0, *looks)])
    return loads, shown, measured


def test_a_short_touch_among_many_parts_is_seen(monkeypatch):
    """An arm of 300 mm that goes round once a second meets a stop at 76.5 deg, 0.2125 s, for 0.09 s: seen the first time, however many other parts are in the contact."""
    turned = lambda k: math.radians(360 * k / 160)  # in a frame
    arm = lambda k: {"Box-0": ([[math.cos(turned(k)), math.sin(turned(k)), 0], [-math.sin(turned(k)), math.cos(turned(k)), 0], [0, 0, 1]], [0, 0, 0])}

    def gap(p, k):
        if p.names != ("Box-0", "Box-1"):
            return 900.0
        off = abs(k % 160 - 41)  # frames from the middle of the touch, 34 to 48
        return 0.0 if off <= 7 else 600 * math.sin(turned(off - 7) / 2) if off < 87 else 600 * math.sin(turned(153 - off) / 2)

    pairs = twenty()
    pairs[0].start = pairs[0].gaps[0] = gap(pairs[0], 0)
    loads, shown, measured = watched(monkeypatch, pairs, gap, arm)
    assert pairs[0].touched == 34 / 160 and not [p for p in pairs[1:] if p.touched is not None]
    assert len(measured) < 4000 and loads.blind == 1 / 40
    # a loose cube is knocked away in the 17th frame, between two looks, and runs ahead by 0.2 to 0.6 mm until the arm has caught up in the 25th
    ahead = {17: 0.0, 18: 0.224, 19: 0.389, 20: 0.502, 21: 0.552, 22: 0.529, 23: 0.421, 24: 0.221, **dict.fromkeys(range(25, 30), 0.0)}
    knocked = lambda p, k: 900.0 if p.names != ("Box-0", "Box-1") else 3.055 * (17 - k) if k < 17 else ahead.get(k, 0.5 * (k - 29))  # noqa: E731
    for others in (0, 189):
        pairs = twenty()[:others + 1]
        pairs[0].start = pairs[0].gaps[0] = knocked(pairs[0], 0)
        watched(monkeypatch, pairs, knocked, arm)
        assert pairs[0].touched == 17 / 160, others
    # where all of them could meet at every look, more than can be measured, that is told
    loads, *_ = watched(monkeypatch, twenty(), lambda p, k: 1.0, shaken)
    loads.gravity, loads.doubts = None, []
    assert "measured every 0.48 s: a pair that met for less" in loads.tell({}, [])["loads_note"]


def test_many_pairs_are_watched_in_bounds(world, monkeypatch):
    """Twenty parts in one contact are 190 pairs, looked at in 800 frames: the frame in which each touches or is closest is found without going through them all."""
    pairs = twenty()
    meets = {p.names: 20 + 5 * i for i, p in enumerate(pairs)}  # the frame; every third one only comes to 1 mm and goes away again
    passes = {p.names for p in pairs[::3]}
    loads, shown, measured = watched(monkeypatch, pairs, lambda p, k: 1.0 + abs(meets[p.names] - k) if p.names in passes else max(0.0, (meets[p.names] - k) * 1.5), shaken)
    for p in pairs:
        at = min(meets[p.names], 800)
        assert (p.touched, p.closest) == ((None, 1.0 + meets[p.names] - at) if p.names in passes else (at / 160, 0) if meets[p.names] <= 800 else (None, (meets[p.names] - 800) * 1.5))
    assert len(measured) < 4200 + 13 * 190 and len(shown) < 1500 and loads.blind == pytest.approx(19 / 40)
    with pytest.raises(SwError, match="between 210 pairs of parts, more than the 200 that can be watched"):
        world(*(Box(f"Box-{i}", 0.03 * i) for i in range(21)), gravity={"direction": "-y"}, contacts=[[f"Box-{i}" for i in range(21)]])


def test_a_study_that_takes_too_long_is_stopped_first(world, monkeypatch):
    """SolidWorks answers IsPlaying only when it has calculated, so a study that never ends must not be asked, nor deleted before it is stopped."""
    done, clock, drop = [], SimpleNamespace(now=0.0), ta._drop_study
    monkeypatch.setattr(ta, "time", SimpleNamespace(time=lambda: clock.now, sleep=lambda s: setattr(clock, "now", clock.now + s)))
    monkeypatch.setattr(ta, "_drop_study", lambda mgr, st: done.append("drop") or drop(mgr, st))

    class Slow(Study):
        Stop = lambda self: done.append("stop") or True
        IsPlaying = property(lambda self: pytest.fail("this waits for ever") if not done else False)
        def Calculate(self): return True
        def GetTime(self): return 0.001 * (1 + clock.now // 1.0)  # a frame takes a second

    monkeypatch.setitem(globals(), "Study", Slow)
    with pytest.raises(SwError, match="did not finish calculating in time. Try a shorter duration") as e:
        world(Box("Ball-1", 0.0), gravity={"direction": "-y"})
    assert done == ["stop", "drop"] and 120 < clock.now < 121 and "left in the assembly" not in str(e.value)


def test_a_study_that_is_solved_when_the_time_is_over_is_reported(world, monkeypatch):
    """Frames that take long: SolidWorks answers IsPlaying when all is solved, here after 150 s, and then says that it was playing."""
    clock, solved = SimpleNamespace(now=0.0), Study.Calculate
    monkeypatch.setattr(ta, "time", SimpleNamespace(time=lambda: clock.now, sleep=lambda s: setattr(clock, "now", clock.now + s)))
    asked = []

    class Slow(Study):
        Stop = lambda self: pytest.fail("it is solved")

        def Calculate(self):
            self.since = clock.now
            return solved(self)

        def GetTime(self): return self.end if clock.now - self.since > 150 else 0.25

        @property
        def IsPlaying(self):
            waited = clock.now - self.since < 150
            asked.append(clock.now - self.since)
            clock.now = max(clock.now, self.since + 150.1)
            return waited

    monkeypatch.setitem(globals(), "Study", Slow)
    out, _ = world(Box("Ball-1", 0.0), gravity={"direction": "-y"})
    assert out["fell_freely"] == ["Ball-1"] and 8 < asked[0] < 10 and "solved_time_s" not in out["results"][0]


def test_contact_with_a_sub_assembly_goes_to_its_parts(world):
    kit = lambda fixed=False: (Box("Kit-1", 0.0, fixed=fixed, path="C:\\w\\kit.SLDASM"), Box("Kit-1/Plate-1", 0.0, fixed=fixed), Box("Kit-1/Sheet-1", -0.3, fixed=fixed, solid=False), Box("Kit-1/Foot-1", -0.1, fixed=fixed))
    out, study = world(Box("Ball-1", 0.12), Box("Cap-1", 0.5), *kit(True), gravity={"direction": "-y"}, contacts=[["Kit-1", "Ball-1", "Cap-1"]])
    given = [[c.Name2 for c in d.ContactComponents] for kind, d in study.made if kind == 85]
    assert given == [["Kit-1/Plate-1", "Ball-1"], ["Kit-1/Foot-1", "Ball-1"], ["Kit-1/Plate-1", "Cap-1"], ["Kit-1/Foot-1", "Cap-1"], ["Ball-1", "Cap-1"]]
    assert [(c["between"], c["touched_at_s"] is not None) for c in out["contacts"]] == [(["Kit-1", "Ball-1"], True), (["Kit-1", "Cap-1"], False), (["Ball-1", "Cap-1"], True)]
    assert world(Box("Ball-1", 0.12), *kit(True), gravity={"direction": "-y"}, contacts=[["Ball-1", "Kit-1/Plate-1"]])[1].made[1][1].ContactComponents[1].Name2 == "Kit-1/Plate-1"
    for names, says in ((["Kit-1/Plate-1", "Kit-1/Foot-1"], "a rigid sub-assembly, which moves as one"), (["Kit-1", "Kit-1/Foot-1", "Ball-1"], "a sub-assembly or parts of it, not both")):
        with pytest.raises(SwError, match=says):
            world(Box("Ball-1", 0.12), *kit(), gravity={"direction": "-y"}, contacts=[names])
    # two of its parts beside one that lands on them
    out, study = world(Box("Ball-1", 0.12), *kit(True), gravity={"direction": "-y"}, contacts=[["Kit-1/Plate-1", "Kit-1/Foot-1", "Ball-1"]])
    assert [c["between"] for c in out["contacts"]] == [["Kit-1/Plate-1", "Ball-1"], ["Kit-1/Foot-1", "Ball-1"]] and len(study.made[1][1].ContactComponents) == 3
    # the shape of a part outside would be moved to where that of the same file is in the sub-assembly
    loose = lambda: Box("Foot-7", 0.12)
    with pytest.raises(SwError, match="contacts: Kit-1/Foot-1 and Foot-7 are of one file, and only the first is in a rigid"):
        world(loose(), *kit(True), gravity={"direction": "-y"}, contacts=[["Foot-7", "Kit-1"]])
    world(loose(), *kit(True), gravity={"direction": "-y"}, contacts=[["Foot-7", "Kit-1/Plate-1"]])
    flexible = kit(True)
    flexible[0].Solving = 1
    world(loose(), *flexible, gravity={"direction": "-y"}, contacts=[["Foot-7", "Kit-1"]])
    world(Box("Plate-7", 0.12), *kit(True), gravity={"direction": "-y"}, contacts=[["Plate-7", "Kit-1/Plate-1"]])  # it sits at the origin of the sub-assembly


def test_what_moves_in_a_flexible_sub_assembly_is_told(world):
    top, plate, pin = Box("Kit-1", 0.0, fixed=True, path="C:\\w\\kit.SLDASM"), Box("Kit-1/Plate-1", 0.0, fixed=True), Box("Kit-1/Pin-1", 0.1)
    top.Solving = 1
    out, _ = world(top, plate, pin, gravity={"direction": "-y"}, contacts=[["Kit-1/Pin-1", "Kit-1/Plate-1"]])
    assert out["results"][0]["components"] == {"Kit-1/Pin-1": {"moved_mm": [0, pytest.approx(-80.105), 0], "turned_deg": 0, "axis": [0, 0, 0]}}
    top.Solving = 0
    pin.fixed = True
    assert world(top, plate, pin, Box("Ball-1", 1.0), gravity={"direction": "-y"})[0]["fell_freely"] == ["Ball-1"]


def test_a_spring_of_two(world):
    """The two that SolidWorks is given hold a part where the one asked for would, through its free length and beyond."""
    hung = lambda y, **more: (Box("Beam-1", 0.0, fixed=True), Box("Ball-1", y, mass=0.05, **more))
    ends = {"between": ["vertex@Beam-1/0,-10,0", "edge@Ball-1/0,10,0"]}
    # 0.05 kg on 0.01 N/mm: 49.033 mm longer than its 100 mm
    out, study = world(*hung(-0.02 - 0.149033), gravity={"direction": "-y"}, springs=[{**ends, "stiffness": 0.01, "free_length": 100}])
    assert out["results"][0]["springs"] == [{"length_mm": pytest.approx(149.033, abs=0.01), "force_n": pytest.approx(0.49033, abs=1e-4)}]
    assert [(d.SpringConstant, d.FreeLength) for kind, d in study.made if kind == 81] == [(pytest.approx(9 / 0.7), 0), (pytest.approx(1 / 0.7), pytest.approx(0.98))]
    # let go 20 mm too long it swings about its free length by 20 cos(14.142 t): half a period is 0.2221 s
    out, _ = world(*hung(-0.14), springs=[{**ends, "stiffness": 0.01, "free_length": 100}], times=[0.1125, 0.225])
    assert [r["springs"][0]["length_mm"] for r in out["results"]] == pytest.approx([99.59, 80.02], abs=0.15) and [r["springs"][0]["force_n"] for r in out["results"]] == pytest.approx([-0.004, -0.2], abs=0.002)
    told = out["springs"][0]
    assert (told["start_mm"], told["shortest_mm"], told["longest_mm"]) == pytest.approx((120, 80, 120), abs=0.1) and "springs_warning" not in out and "gravity" not in out
    # 13.3 swings a second: 40 looks a second would show no more than half of them
    out, study = world(*hung(-0.13), springs=[{**ends, "stiffness": 0.05 * (2 * math.pi * 40 / 3) ** 2 / 1000, "free_length": 100}])
    assert (out["springs"][0]["shortest_mm"], out["springs"][0]["longest_mm"]) == pytest.approx((90, 110), abs=0.2)
    # one that is far too weak runs out of the length its two halves stand for
    out, _ = world(*hung(-0.04), gravity={"direction": "-y"}, springs=[{**ends, "stiffness": 0.0001, "free_length": 10}])
    assert out["springs_warning"].startswith("springs[0] got as long as") and "not to be used" in out["springs_warning"]


def test_a_spring_too_stiff_for_the_solver_is_told(world):
    """sqrt(k / m) may be 1.7 swings in radians a step: (1.7 * 1280)2 * 0.05 kg = 237 N/mm. At the end of the stick, 30 mm from its middle, 1 / m + r2 / I is 3.92 / m."""
    comps = lambda: (Box("Beam-1", 0.0, fixed=True), Box("Ball-1", -0.12, mass=0.05))
    spring = lambda k, at="0,10,0": {"springs": [{"between": ["vertex@Beam-1/0,-10,0", f"vertex@Ball-1/{at}"], "stiffness": k, "free_length": 100}], "duration": 0.1}
    assert "springs_warning" not in world(*comps(), **spring(230))[0]
    assert "springs[0] (245 N/mm, where about 240 is the most): too stiff" in world(*comps(), **spring(245))[0]["springs_warning"]
    assert sl._ease(None, comps()[1], [0.03, -0.11, 0], [0, 1.0, 0]) == pytest.approx((1 + 0.03**2 * 12 / 3.7e-3) / 0.05)


@pytest.mark.parametrize("args, says", [
    ({}, "give motors, gravity or springs"),
    ({"contacts": [["Ball-1", "Plate-1"]]}, "Contacts only stop what moves"),
    ({"gravity": {}}, "Say which way is down"),
    ({"gravity": {"direction": "y"}}, "Say which way is down"),
    ({"gravity": {"direction": [0, -1, 0]}}, "Say which way is down"),
    ({"gravity": {"direction": "-y", "strength": -9.8}}, "strength is a pull above 0"),
    ({"gravity": {"direction": "-y", "friction": 1}}, "gravity takes .direction, strength."),
    ({"contacts": [["Ball-1"]]}, "two or more components"),
    ({"contacts": [["Ball-1", "Ball-1"]]}, "name each component once"),
    ({"contacts": [["Ball-1", "Brick-1"]]}, "No component named 'Brick-1'"),
    ({"contacts": [["Plate-1", "Wall-1"]]}, "contacts.0.: Plate-1, Wall-1 are all fixed"),
    ({"contacts": [["Ball-1", "Skin-1"]]}, "Skin-1 has no solid body"),
    ({"contacts": [["Ball-1", "Light-1"]]}, "Light-1 is lightweight. Load the bodies"),
    ({"contacts": [["Ball-1", "Gone-1"]]}, "Gone-1 is left out, as its file is missing"),
    ({"contacts": [["Ball-1", "Veiled-1"]]}, "contacts.0.: Veiled-1 is hidden, and Basic Motion lets parts go through"),
    ({"contacts": [["Ball-1", "Kit-1/Nut-1"]]}, "contacts.0.: Kit-1 is hidden"),
    ({"contacts": [["Ball-1", "Core-1"]]}, "contacts.0.: in Core-1 the body Boss-Extrude1 is hidden, and Basic Motion"),
    ({"springs": [{"between": ["vertex@Ball-1/0,0,0"], "stiffness": 1, "free_length": 20}]}, "springs.0. takes .between"),
    ({"springs": [{"between": ["vertex@Ball-1/0,0,0", "point:origin"], "stiffness": 1, "free_length": 20, "damping": 1}]}, "springs.0. takes .between"),
    ({"springs": [{"between": ["vertex@Ball-1/0,0,0", "point:origin"], "stiffness": 0, "free_length": 20}]}, "a number of N/mm above 0, not 0"),
    ({"springs": [{"between": ["vertex@Ball-1/0,0,0", "point:origin"], "stiffness": 1, "free_length": 0}]}, "5 mm or more, not 0"),
    ({"springs": [{"between": ["face@Ball-1/0,0,0", "point:origin"], "stiffness": 1, "free_length": 20}]}, "not at face@Ball-1/0,0,0. Of other faces"),
    ({"springs": [{"between": ["edge@Ball-1/0,0,1", "point:origin"], "stiffness": 1, "free_length": 20}]}, "not at edge@Ball-1/0,0,1"),
    ({"springs": [{"between": ["vertex@Ball-1/0,10,0", "vertex@Ball-1/0,-10,0"], "stiffness": 1, "free_length": 20}]}, "both ends are on Ball-1, which moves as one"),
    ({"springs": [{"between": ["vertex@Plate-1/0,10,0", "point:origin"], "stiffness": 1, "free_length": 20}]}, "neither end can move"),
    ({"springs": [{"between": ["vertex@Ball-1/0,10,0", "vertex@Near-1/0,-10,0"], "stiffness": 1, "free_length": 20}]}, "its ends are 1 mm apart"),
])
def test_loads_that_are_refused(world, args, says):
    comps = [Box("Ball-1", 0.5), Box("Plate-1", 0.0, fixed=True), Box("Wall-1", 0.1, fixed=True), Box("Skin-1", 0.2, solid=False), Box("Light-1", 0.3, state=1), Box("Gone-1", 0.4, state=0), Box("Near-1", 0.521),
             Box("Veiled-1", 0.6, hidden=True), Box("Core-1", 0.65, solid="hidden"), Box("Kit-1", 0.7, hidden=True, path="C:\\w\\kit.SLDASM"), Box("Kit-1/Nut-1", 0.7)]
    with pytest.raises(SwError, match=says):
        world(*comps, **({"gravity": {"direction": "-y"}} if "contacts" in args and "Contacts only" not in says else {}), **args)


def test_parts_that_overlap_are_no_contact(world):
    pair = lambda: (Box("Bolt-1", 0.0), Box("Nut-1", 0.03, fixed=True))  # the distance may be that of a part deep inside another
    with pytest.raises(SwError, match="Bolt-1 and Nut-1 overlap by 12.5 mm3 where they stand"):
        world(*pair(), clash=("Nut-1", "Bolt-1"), gravity={"direction": "-y"}, contacts=[["Bolt-1", "Nut-1"]])
    world(*pair(), Box("Pin-1", 9.0), clash=("Pin-1", "Bolt-1"), gravity={"direction": "-y"}, contacts=[["Bolt-1", "Nut-1"]])  # an overlap of others is theirs


def test_a_load_that_solidworks_does_not_make(world, monkeypatch):
    monkeypatch.setattr(Study, "GetMotionFeatures", lambda self: None)
    with pytest.raises(SwError, match="did not add gravity to the motion study"):
        world(Box("Ball-1", 0.0), gravity={"direction": "-y"})


def test_the_two_halves_of_a_spring():
    s = sl.Spring((sl.End("a", None, [0, 0, 0]), sl.End("b", None, [0, 0, 0])), 2.0, 40.0)
    force = lambda k, free, long: 0.7 * k * math.copysign(max(0.0, abs(long - free) - 2.5), long - free)
    for long in (3, 20, 39, 40, 41, 60, 200, s.pushes - 3):
        assert force(0.9 * 2 / 0.7, 0, long) + force(0.1 * 2 / 0.7, s.pushes, long) == pytest.approx(2 * (long - 40))
