"""A mechanism led through its travel: exact positions, ratios and clearances, and everything put back afterwards."""

from __future__ import annotations

import math
import statistics
from collections.abc import Callable
from typing import Annotated, Any, NamedTuple

from pydantic import Field

from . import geometry as g
from . import tools_assembly as ta
from .com import SW, mm, rad, to_deg, to_mm
from .errors import SwError
from .registry import WRITES, tool
from .tools_inspect import measure as measure_refs

Vec = list[float]
Pose = tuple[list[Vec], Vec]  # the turned axes and the origin (m), as tools_assembly._pose gives them

_MOST = 200  # positions in one call: each takes a rebuild, about a second
_BACK = 1e-6  # m, and as good as rad: closer than this a component is where it was
_EDGE = 0.02  # deg or mm: how closely the end of the travel is looked for
_LOOKS = 10  # positions tried between two others to find the smallest clearance, or where contact begins
_FIRST = {"deg": (0.2, 0.5), "mm": (0.02, 0.05)}  # the first two steps of all: short enough to see how fast geared parts and screws turn


def _dot(a: Vec, b: Vec) -> float:
    return sum(x * y for x, y in zip(a, b))


def _cross(a: Vec, b: Vec) -> Vec:
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _between(a: Vec, b: Vec) -> float:
    """Angle between two directions, 0 to 180 deg."""
    return math.degrees(math.atan2(math.hypot(*_cross(a, b)), _dot(a, b)))


def _same(a: Pose, b: Pose) -> bool:
    return math.dist(a[1], b[1]) < _BACK and all(math.dist(u, v) < _BACK for u, v in zip(a[0], b[0]))


def _shift(a: Pose, b: Pose) -> tuple[float, float]:
    """How far a component went (mm) and turned (deg) from one pose to the other."""
    return to_mm(math.dist(a[1], b[1])), ta._relative_rotation(a[0], b[0])[0]


def _own(poses: dict[str, Pose], name: str) -> Pose:
    """The pose of a component; of one inside a sub-assembly as that sees it, so what is carried along stands still."""
    parent = poses.get(name.rpartition("/")[0])
    if parent is None:
        return poses[name]
    rows, origin = poses[name]
    return [_local(parent, row, True) for row in rows], _local(parent, origin)


def _went(before: dict[str, Pose], after: dict[str, Pose]) -> dict[str, tuple[float, float]]:
    """How far every component went (mm) and turned (deg) by itself from one position to the next."""
    return {n: _shift(_own(before, n), _own(after, n)) for n in after}


def _world(pose: Pose, p: Vec, direction: bool = False) -> Vec:
    rows, origin = pose
    return [sum(p[j] * rows[j][i] for j in range(3)) + (0.0 if direction else origin[i]) for i in range(3)]


def _local(pose: Pose, p: Vec, direction: bool = False) -> Vec:
    rows, origin = pose
    q = p if direction else [a - b for a, b in zip(p, origin)]
    return [_dot(q, row) for row in rows]


def put_back(doc: Any, comps: dict[str, Any], poses: dict[str, Pose]) -> list[str]:
    """Put the components of an assembly in poses that satisfy the mates; the names of those that are not there afterwards.
    Those inside a flexible sub-assembly as well: left where they are, they take what is mated to them along again."""
    for _ in range(2):  # the first rebuild can bring a mate's value back and take the components the other way round
        for n, c in sorted(comps.items(), key=lambda e: e[0].count("/")):
            inside = comps.get(n.rpartition("/")[0])  # a rigid one has carried them back by now
            if (inside is None or inside.Solving == SW.C.swComponentFlexibleSolving) and not _same(ta._pose(c), poses[n]):
                rows, at = poses[n]
                c.Transform2 = ta._transform([*rows[0], *rows[1], *rows[2], *at, 1, 0, 0, 0])
        SW.rebuild(doc)
        if not (off := [n for n, c in comps.items() if not _same(ta._pose(c), poses[n])]):
            break
    return off


def by_hand(names: list[str], poses: dict[str, Pose]) -> str:
    """How to bring components back that `put_back` could not. An undo is no way: SolidWorks keeps no step for a move and takes back what came before."""
    top = [n for n in names if "/" not in n][:10]
    rest = [n for n in names if n.split("/")[0] not in top]  # what is inside one that is moved goes along
    out = []
    if top:
        places = [f"{n} to position={[round(to_mm(c), 4) + 0.0 for c in poses[n][1]]}, rotation={g.angles(poses[n][0])}" for n in top]
        out.append(f"Move {'; '.join(places)} with edit_component(action='move').")
    if rest:
        out.append(f"For {g.some(rest)} close the assembly without saving, which drops other unsaved work too"
                   + (": edit_component does not move what is inside a sub-assembly." if any("/" in n for n in rest) else "."))
    return " ".join(out)


# ---------------------------------------------------------------------------------------------- leading a mechanism


class Drive:
    """A mechanism that is led from position to position and then back to where it stood.

    `trail` holds every position it was solved at, the start first and the present one last: its value (deg or mm), where each
    component is, and how far each went from the one before. A subclass says how one step is made and whether it arrived."""

    unit = "deg"
    name = ""
    about: Vec | None = None  # the axis it is turned about
    longest = 30.0  # a longer step is made in parts, as the solver can change to another solution of the mates in it
    astray: list[str] = []  # what did not come back together with parts inside a sub-assembly: it is not led on after that
    ways: dict[str, bool] = {}  # which way round every limit angle counted at the start

    def __init__(self, doc: Any, value: float):
        self.doc = doc
        self.comps = {c.Name2: c for c in g.components(doc) if not g.is_suppressed(c)}
        self.errors = ta._broken_mates(doc)
        self.ways = _limit_ways(doc)
        self.trail: list[tuple[float, dict[str, Pose], dict[str, tuple[float, float]]]] = [(value, self.poses(), {})]
        self.jumps: list[dict[str, Any]] = []
        self.failed = value  # the position it could not reach last

    # what a subclass knows
    def ask(self, value: float) -> str:
        """Have SolidWorks go to a position; says what stood in the way, or ''."""
        raise NotImplementedError

    def missed(self, value: float, poses: dict[str, Pose]) -> str:
        """Whether the components are where a position puts them: '' or what is wrong."""
        raise NotImplementedError

    def restore(self, value: float) -> None:
        """Give the mate that drives the mechanism the value of an earlier position; the components are put there after it."""

    @property
    def at(self) -> float:
        return self.trail[-1][0]

    def poses(self) -> dict[str, Pose]:
        return {n: ta._pose(c) for n, c in self.comps.items()}

    def solve(self, value: float) -> str:
        """One step. What is wrong at the new position, or '' when it was reached: then it is on the trail."""
        if why := self.ask(value):
            return why
        poses = self.poses()
        if broken := {n: e for n, e in ta._broken_mates(self.doc).items() if n not in self.errors}:
            return f"{', '.join(broken)} cannot be met there"
        if why := self.missed(value, poses):
            return why
        self.trail.append((value, poses, _went(self.trail[-1][1], poses)))
        return ""

    def steps(self) -> list[int]:
        """The places on the trail that were reached by a step, and not by staying where it was."""
        return [k for k in range(1, len(self.trail)) if abs(self.trail[k][0] - self.trail[k - 1][0]) > 1e-9]

    def way_to(self, value: float) -> list[float]:
        """The positions to solve on the way to another one: parts that are not too long. A leap stands out only against steps
        before it, so with less than three of them the first part is made in eight, after two very short ones."""
        start, way, done = self.at, value - self.at, len(self.steps())
        n = max(1, math.ceil(abs(way) / self.longest - 1e-9))
        out = [start + way * k / n for k in range(1, n)] + [value]
        if done < 3 and abs(first := out[0] - start) > 1e-9:
            m = min(8, math.ceil(abs(first) / _FIRST[self.unit][1] - 1e-9))
            short = [start + math.copysign(v, first) for v in _FIRST[self.unit] if not done and v < abs(first) / m]
            out[:1] = [*short, *(start + first * k / m for k in range(1, m)), out[0]]
        return out

    def go(self, value: float) -> str:
        """Lead the mechanism to a position in steps that are not too long. Where it cannot go on it stays at the last one it
        reached; the answer says why."""
        if self.astray:
            return f"{g.some(self.astray)} did not come back"
        for v in self.way_to(value):
            mark = len(self.trail)
            if why := self.solve(v):
                self.failed = v
                return f"at {v:g} {self.unit}: {why}" if self.back_to(mark) else why
            self.look_for_jump(mark)
            if self.astray:
                return f"{g.some(self.astray)} did not come back from {v:g} {self.unit}"
            if len(steps := self.steps()) == 2 and (names := self.sudden(steps[0], steps[1:])):
                self.note_jumps(names, steps[0] - 1, self.trail[steps[0]:steps[0] + 1])  # the first step of all, seen only by the second
        return ""

    def sudden(self, mark: int, others: list[int] | None = None) -> list[str]:
        """The components that went much farther in the step `mark` than in those before it (or in the others named)."""
        value, _, went = self.trail[mark]
        size = abs(value - self.trail[mark - 1][0])
        past = [(abs(self.trail[k][0] - self.trail[k - 1][0]), self.trail[k][2]) for k in others or [k for k in self.steps() if mark - 11 < k < mark]]
        out = []
        for n, (far, turned) in went.items():
            if not past:
                if turned > 90:
                    out.append(n)
                continue
            usual = [statistics.median(p[n][i] / d for d, p in past) * size for i in (0, 1)]
            if far > max(1.0, 5 * usual[0]) or turned > max(5.0, 5 * usual[1]):
                out.append(n)
        return out

    def look_for_jump(self, mark: int) -> None:
        """A step in which something went much farther than before is made again in eight parts: where the motion then spreads
        over them it was only quick, and a solver that had changed to another solution mostly stays on the right one. What
        still goes in one leap is noted."""
        names = self.sudden(mark)
        if not names:
            return
        a, b = self.trail[mark - 1][0], self.trail[mark][0]
        if abs(b - a) < 1e-3:
            return
        if self.back_to(mark):
            return
        for k in range(1, 9):
            if self.solve(b if k == 8 else a + (b - a) * k / 8):  # the parts lead nowhere, so the one long step has to do
                if self.back_to(mark):
                    return
                if why := self.solve(b):
                    raise SwError(f"SolidWorks reached {b:g} {self.unit} once and not again: {why}.")
                break
        self.note_jumps(names, mark - 1, self.trail[mark:])

    def note_jumps(self, names: list[str], before: int, parts: list[tuple]) -> None:
        """Note which of the components went most of the way in one of the steps that follow a place on the trail."""
        for n in names:
            for i, least in ((0, 1.0), (1, 5.0)):
                whole = sum(p[2][n][i] for p in parts)
                k = max(range(len(parts)), key=lambda j: parts[j][2][n][i])
                if parts[k][2][n][i] > max(least, 0.5 * whole):
                    u = parts[k - 1][0] if k else self.trail[before][0]
                    self.jumps.append({"component": n, "between": [round(u, 4) + 0.0, round(parts[k][0], 4) + 0.0], "moved_mm": round(parts[k][2][n][0], 3), "turned_deg": round(parts[k][2][n][1], 3)})
                    break

    def put(self, poses: dict[str, Pose]) -> list[str]:
        return put_back(self.doc, self.comps, poses)

    def back_to(self, mark: int) -> list[str]:
        """Forget the trail from an entry on, and go back to the one before it. Returns what is `astray` then."""
        del self.trail[mark:]
        self.restore(self.at)
        want = self.trail[-1][1]
        if off := self.put(want):
            now = self.poses()
        if any("/" in n and not _same(_own(now, n), _own(want, n)) for n in off):  # what is mated to them may be off as well
            self.astray = off
        elif off:
            raise SwError(f"SolidWorks did not take {g.some(off)} back to where {'it' if len(off) == 1 else 'they'} stood at {self.at:g} {self.unit}.")
        return self.astray

    def home(self) -> list[str]:
        """Back to the start; the names of the components that are not where they were.

        SolidWorks turns a limit angle round when it passes 0 deg, so that its value stays positive, and one that comes back to
        exactly 0 stays turned: its limits then read mirrored, for the same travel. It is as it was again when it comes back from
        the other side."""
        value, poses, _ = self.trail[0]
        self.restore(value)
        off = self.put(poses)
        for by in (1.0, -1.0):
            if off or not self.mirrored():
                break
            for v in (value + by, value):
                self.restore(v)
                SW.rebuild(self.doc)
            off = self.put(poses)
        return off

    def mirrored(self) -> list[str]:
        """The limit angles that count the other way round than at the start."""
        return [n for n, way in _limit_ways(self.doc).items() if way != self.ways.get(n, way)] if self.ways else []

    def edge(self, beyond: float) -> float:
        """How far it can go towards a position out of its reach. It is left there."""
        while abs(beyond - self.at) > _EDGE and not self.astray:
            if self.go((self.at + beyond) / 2):
                beyond = self.failed
        return self.at


def _fold(deg: float) -> float:
    """What an angle mate can tell of an angle: 0 to 180 deg, the same either way round."""
    return abs((deg + 180) % 360 - 180)


class MateDrive(Drive):
    """Led by the value of a distance or angle mate."""

    def __init__(self, doc: Any, name: str):
        C = SW.C
        rows = [(f, ta._mate_row(f)[0]) for f in g.mates(doc)]
        text = name.split("@")[-1].strip()
        found = next(((f, r) for f, r in rows if r["name"] == text), None)
        if found is None or found[0].IsSuppressed() or found[1]["type"].removeprefix("limit_") not in ("distance", "angle"):
            can = [f"{r['name']} ({r['type'].replace('_', ' ')}, {r.get('value')} {r.get('unit')})" for f, r in rows
                   if r["type"].removeprefix("limit_") in ("distance", "angle") and not f.IsSuppressed()]
            why = "is suppressed" if found and found[0].IsSuppressed() else f"is a {found[1]['type']} mate" if found else "is no mate of this assembly"
            raise SwError(f"{text} {why}. A distance or angle mate can drive the mechanism: {', '.join(can) or 'there is none'}. "
                          "Without one turn a component: drive={component, about, to}.")
        f, row = found
        self.mate = SW.cast(f.GetSpecificFeature2(), "IMate2")
        self.dim = _dimension(self.mate)
        if self.dim.DrivenState == C.swDimensionDriven:
            if by := ta.equation_of(doc, row["dimension"]):
                raise SwError(f"An equation sets {row['dimension']} ({by}), so it cannot lead the mechanism. Drive it by another mate, or take the equation out first (equations).")
            raise SwError(f"{row['dimension']} is a driven dimension: it follows the others and cannot lead the mechanism.")
        self.name, self.dimension, self.limited = text, row["dimension"], row["type"].startswith("limit_")
        self.unit = row["unit"]
        self.longest = 30.0 if self.unit == "deg" else math.inf  # for a distance as a part of the travel, once that is known
        self.was = self.dim.SystemValue  # exactly, to put it back
        self.start = (to_deg if self.unit == "deg" else to_mm)(self.was)
        super().__init__(doc, self.start)
        self.ends = [self._entity(i) for i in range(self.mate.GetMateEntityCount())][:2]
        self.names = [n for n, *_ in self.ends]
        self.beside: tuple[float, float, bool] | None = None  # see _off
        self.supplement: bool | None = None  # whether the two normals make 180 deg less the value: known once a position tells
        self.sense: tuple[Vec, float] | None = None
        self.checked = len(self.ends) == 2 and (self.limited or not self._off(self.start, self.trail[0][1]))

    def check(self, values: list[float]) -> None:
        """Refuse what SolidWorks does not take, or takes for something else, before anything moves."""
        if self.unit == "mm" and not self.limited and min(values) < 0:
            raise SwError(f"{self.name} is a distance mate, and SolidWorks takes no value below 0 for it. Drive by values from 0 up, or push a component (drive={{component, along, to}}).")
        if self.unit == "deg" and self.limited and min(self.start, *values) < -1e-6:
            raise SwError(f"SolidWorks ignores the sign of a limit angle and puts the parts where the positive value has them, so {self.name} cannot lead below 0 deg. Turn the part instead, which goes to both "
                          f"limits: drive={{component: {' or '.join(map(repr, self.loose()))}, about: (its hinge face or axis), from, to}}, in deg about that axis from where it stands now ({self.start:g} deg of {self.name}).")

    def loose(self) -> list[str]:
        """The components that the mate ties and that are not fixed, a sub-assembly for what is inside it."""
        return [n for n in dict.fromkeys(n.split("/")[0] for n in self.names if n) if not self.comps[n].IsFixed()]

    def shift_start(self, first: float) -> None:
        """The way from where an angle stands to the first position is the short one: 350 deg is 10 from 0, not 350."""
        if self.unit == "deg" and not self.limited:
            self.start += 360 * round((first - self.start) / 360)
            self.trail[0] = (self.start, *self.trail[0][1:])

    def _entity(self, i: int) -> tuple[str | None, str, Vec, Vec, float]:
        """What one side of the mate holds: its component, whether it is a plane, line or point, a point and a direction in
        the component's coordinates, and the radius of a round face."""
        C = SW.C
        e = SW.cast(self.mate.MateEntity(i), "IMateEntity2")
        p = [float(v) for v in e.EntityParams or []] + [0.0] * 6
        comp = SW.cast(e.ReferenceComponent, "IComponent2")
        name = None if comp is None or comp.IsRoot() or comp.Name2 not in self.comps else comp.Name2
        kind = {C.swMateEntity2ReferenceType_Plane: "plane", C.swMateEntity2ReferenceType_Line: "line", C.swMateEntity2ReferenceType_Cylinder: "line",
                C.swMateEntity2ReferenceType_Point: "point"}.get(e.ReferenceType, "other")
        radius = p[6] if e.ReferenceType == C.swMateEntity2ReferenceType_Cylinder else 0.0
        if name is None:
            return None, kind, p[:3], p[3:6], radius
        pose = self.trail[0][1][name]
        return name, kind, _local(pose, p[:3]), _local(pose, p[3:6], True), radius

    def _placed(self, poses: dict[str, Pose]) -> list[tuple[str, Vec, Vec]]:
        return [(kind, p, d) if n is None else (kind, _world(poses[n], p), _world(poses[n], d, True)) for n, kind, p, d, _ in self.ends]

    def _off(self, value: float, poses: dict[str, Pose]) -> str:
        """Measures the mate's value from where its two entities are; '' when it is the one asked for."""
        (ka, pa, da), (kb, pb, db) = self._placed(poses)
        if self.unit == "deg":
            got, want = _between(da, db), _fold(value)
            fits = [s for s in (False, True) if abs(got - (180 - want if s else want)) < 0.01]
            if self.supplement is None and len(fits) == 1:
                self.supplement = fits[0]
            if self.supplement in fits or self.supplement is None and fits:
                return ""
            return f"{self.name} stands at {180 - got if self.supplement else got:.3f} deg instead"
        way = [b - a for a, b in zip(pa, pb)]
        if "plane" in (ka, kb):
            got = abs(_dot(way, da if ka == "plane" else db))
        elif "line" in (ka, kb):
            got = math.hypot(*_cross(way, da if ka == "line" else db))
        else:
            got = math.hypot(*way)
        # round faces can be mated at their axes, where they are closest or where they are farthest apart: the axes are then that
        # many radii farther apart than the value. Which it is shows at a position that fits one of them, and once another value
        # fits it as well it has to stay that one, or a mechanism that is held would pass
        (one, two), known = (e[4] for e in self.ends), self.beside
        for beside in [known[0]] if known and known[2] else [0.0, *(a * one + b * two for a in (1, 0, -1) for b in (1, 0, -1))]:
            if abs(got - mm(abs(value)) - beside) < _BACK:
                self.beside = (known[0], known[1], value != known[1]) if known and known[0] == beside else (beside, value, False)
                return ""
        return f"{self.name} stands at {to_mm(got - (known[0] if known else 0.0)):.4f} mm instead{' (from axis to axis)' if (one or two) and not (known and known[0]) else ''}"

    def _system(self, value: float) -> float:
        # SolidWorks takes 0 to 360 deg only; a limit mate takes what lies between its limits
        return mm(value) if self.unit == "mm" else rad(value if self.limited else value % 360)

    def ask(self, value: float) -> str:
        C = SW.C
        target = self._system(value)
        done = self.dim.SetSystemValue3(target, C.swSetValue_InThisConfiguration, None)
        if done == C.swSetValue_InvalidValue:
            return f"{self.name} does not take this value" + (" (it is outside its limits)" if self.limited else "")
        if done == C.swSetValue_DrivenDimension:
            raise SwError(f"{self.dimension} is a driven dimension: it follows the others and cannot lead the mechanism.")
        if done not in (C.swSetValue_Successful, None):
            raise SwError(f"SolidWorks did not take {value:g} {self.unit} for {self.dimension} (code {done}; 5: a frozen feature).")
        SW.rebuild(self.doc)
        if abs(self.dim.SystemValue - target) > 1e-9:
            went = f"{self.dimension} went back to {(to_deg if self.unit == 'deg' else to_mm)(self.dim.SystemValue):g} {self.unit} by itself"
            if not self.limited:
                raise SwError(f"{went}: an equation, a design table or a configuration drives it. Drive the mechanism by another mate.")
            others = {m for n in self.loose() for m in ta._held_by(self.doc, n)} - {self.name}
            why = f"{went}: other mates hold its parts ({', '.join(sorted(others)) or 'those of their partners'}), and the value of a limit mate follows them. Drive by the mate that holds them, or, where that is a limit mate too, by the component itself"
            if not self.steps():  # not where a travel ends: two limit mates on one slide hold each other, and it can move all the same
                raise SwError(f"{why}.")
            return why
        return ""

    def missed(self, value: float, poses: dict[str, Pose]) -> str:
        if self.checked and (off := self._off(value, poses)):
            return off
        if self.unit == "deg" and self.checked and self._turned_back(value, poses):
            # an angle of 0 or 180 deg opens either way: go past it from a position that knows its way
            before = next((t for t in reversed(self.trail) if min(_fold(t[0]), 180 - _fold(t[0])) > 1 and abs(t[0] - value) < 90), None)
            why = f"SolidWorks turns {self.name} back at {180 * round(value / 180):g} deg instead of on"
            if self.limited:
                return f"{why}, as the value of a limit angle does not take it past that; turn the component itself (drive={{component, about, to}})"
            if before is None:
                return f"{why}; it can go on from a position more than 1 deg before that, so begin the travel there"
            self.restore(before[0])
            self.put(before[1])
            if refused := self.ask(value):
                return refused
            poses.update(self.poses())
            if self._turned_back(value, poses) or self._off(value, poses):
                return why
        return ""

    def _turned_back(self, value: float, poses: dict[str, Pose]) -> bool:
        """Whether the two sides turned against each other the other way than so far: SolidWorks counts an angle up to 180 deg
        and then down again, so its value alone does not tell."""
        def seen(at: dict[str, Pose]) -> list[Vec]:  # the axes of the first in the coordinates of the second
            still: list[Vec] = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
            a, b = (at[n][0] if n else still for n in self.names)
            return [[_dot(u, v) for v in b] for u in a]

        # the turn since a position some way back, as one of a small step says little: it is that of the value, or that of the
        # value mirrored at the dead centre beside it
        back = next((t for t in reversed(self.trail) if abs(value - t[0]) >= 1), None) or max(self.trail, key=lambda t: abs(value - t[0]))
        centre = 180 * round(value / 180)
        went, mirrored = value - back[0], 2 * centre - value - back[0]
        turned, axis = ta._relative_rotation(seen(back[1]), seen(poses))
        if self.sense is None:  # its size alone tells the two apart, except from the dead centre itself: there either way is right
            on, off = abs(turned - abs(went)), abs(turned - abs(mirrored))
            if turned > 0.05 and on < 0.1 and on <= off:
                self.sense = (axis, math.copysign(1.0, went))
        else:
            along = _dot(axis, self.sense[0]) * self.sense[1]
            if turned > 0.05 and abs(along) < 0.9:
                return False  # it moves in another way as well, and the turn says nothing
            on, off = (abs(math.copysign(turned, along) - v) for v in (went, mirrored))
        return min(back[0], value) <= centre <= max(back[0], value) and off < 0.1 and off < on / 3 and on > 1e-3

    def restore(self, value: float) -> None:
        self.dim.SetSystemValue3(self.was if value == self.start else self._system(value), SW.C.swSetValue_InThisConfiguration, None)

    def home(self) -> list[str]:
        off = super().home()
        return off + ([self.dimension] if abs(self.dim.SystemValue - self.was) > 1e-9 else [])


def _dimension(mate: Any) -> Any:
    return SW.cast(SW.cast(mate.DisplayDimension2(0), "IDisplayDimension").GetDimension2(0), "IDimension")


class DragDrive(Drive):
    """Led by a component that is turned about a line or pushed along a direction, as with the mouse but exactly.

    A drag leaves what a gear, screw or rack mate ties to the component where it is, and the rebuild after it takes a component
    with a limit mate back to the value that mate has. Only the value of another mate moves them: where there are such mates
    one is added for the time and leads the component (see lead_by_mate)."""

    def __init__(self, doc: Any, name: str, line: tuple[Vec | None, Vec], unit: str):
        comp = g.find_component(doc, name.removeprefix("comp:").strip())
        full = comp.Name2
        self.point, self.direction = line
        self.about = self.direction if unit == "deg" else None
        self.unit = unit
        self.longest = 30.0 if unit == "deg" else math.inf
        if "/" in full:
            raise SwError(f"{full} is inside a sub-assembly: drive the sub-assembly, or open it and drive the component there.")
        if g.is_suppressed(comp) or comp.IsFixed():
            raise SwError(f"{full} is {'suppressed' if g.is_suppressed(comp) else 'fixed'} and cannot be moved; name the part that moves (list_mates: can_move, within_limits).")
        self.held = ""  # why it cannot be moved at all, unless a limit mate gives way
        self.tried = False  # whether a mate was there to lead it, so that a refusal shows that it is held
        if comp.GetConstrainedStatus() == SW.C.swFullyConstrained:
            rows = [r for r, _ in map(ta._mate_row, g.mates(doc)) if "suppressed" not in r]
            lead = [r["name"] for r in rows if r["type"] in ("distance", "angle")]
            self.held = (f"{full} is held in every direction by its mates ({', '.join(ta._held_by(doc, full))}). "
                         + (f"Drive the mechanism by a mate instead: {', '.join(lead)}." if lead else "Suppress the mate that stops the motion you mean (feature_action)."))
            if not any(r["type"].startswith("limit_") for r in rows):  # with one SolidWorks says so of what can still move
                raise SwError(self.held)
        self.name = full
        self.dim: Any = None  # of the mate that leads it, where one does
        self.added: list[str] = []
        self.base, self.sign = 0.0, 0  # the value of that mate at the start, and whether it grows with that of the drive
        super().__init__(doc, 0.0)

    def lead_by_mate(self, farthest: float) -> str:
        """Lead the component by an angle or distance mate that home() takes out again, up to `farthest` (deg or mm) from where
        it stands; '' or why that is not possible."""
        doc, C, turn, start = self.doc, SW.C, self.unit == "deg", self.trail[0][1]
        fits = (lambda n: abs(_dot(n, self.direction)) < 1e-6) if turn else (lambda n: math.hypot(*_cross(n, self.direction)) < 1e-6)
        try:
            pairs = [(abs(_dot(u, v)), a, b, u, v) for a, u in _planes(doc, self.name) if fits(u) for b, v in _planes(doc) if fits(v)]
        except SwError as e:
            return f"the default planes of {self.name} and of the assembly cannot be read: {e}"
        if not pairs:
            return f"the default planes of {self.name} and of the assembly do not lie {'along the axis' if turn else 'square to the direction'}"
        _, a, b, u, v = min(pairs)  # of an angle the one nearest to 90 deg, as one of 0 or 180 opens either way
        if turn:
            size = _between(u, v)
            tries = [(False, size), (True, size), (False, 180 - size)]
        else:  # a distance is never below 0: from a plane so far away that the component does not get there
            def planes() -> dict[str, Any]:
                return {f.Name: f for f in g.iter_features(doc) if f.GetTypeName2() == "RefPlane"}

            before, at = planes(), to_mm(_dot(start[self.name][1], v))
            doc.ClearSelection2(True)
            g.select(doc, b, mark=0)
            doc.FeatureManager.InsertRefPlane(C.swRefPlaneReferenceConstraint_Distance, mm(abs(at) + 2 * farthest + 10), 0, 0, 0, 0)
            doc.ClearSelection2(True)
            self.added += (new := [n for n in planes() if n not in before])
            if len(new) != 1:
                return "SolidWorks made no plane to measure from"
            b = f"plane:{new[0]}"
            far = list(SW.cast(SW.cast(planes()[new[0]].GetSpecificFeature2(), "IRefPlane").Transform, "IMathTransform").ArrayData)[9:12]
            tries = [(flip, abs(at - to_mm(_dot(far, v)))) for flip in (False, True)]
        self.tried, why = True, ""
        for flip, size in tries:
            try:
                name = ta.add_mate(type="angle" if turn else "distance", refs=[a, b], flip=flip, **{"angle" if turn else "distance": size})["mate"]
            except SwError as e:
                why = str(e)
                continue
            self.added.append(name)
            if all(_same(p, start[n]) for n, p in self.poses().items()):
                self.dim = _dimension(SW.cast(g.feature_by_name(doc, name).GetSpecificFeature2(), "IMate2"))
                self.base = (to_deg if turn else to_mm)(self.dim.SystemValue)
                self.errors[name] = ""  # whether it is met is measured on the component
                return ""
            why = f"the mate {name} moved {self.name}"
            self._take_out([name])
            self.put(start)
        return why

    def advice(self) -> str:
        kind, where = ("an angle", "along the axis, well away from 0 and 180 deg to each other") if self.unit == "deg" else ("a distance", "square to the direction")
        return f"add {kind} mate on it (two flat faces or planes {where}), drive={{mate, to}}, and delete the mate afterwards."

    def _take_out(self, names: list[str]) -> list[str]:
        """Delete what was added to lead the component; the names of what SolidWorks keeps."""
        for n in reversed(names):
            if (f := g.feature_by_name(self.doc, n)) is not None:
                f.Select2(False, 0)
                self.doc.Extension.DeleteSelection2(SW.C.swDelete_Absorbed)
        self.doc.ClearSelection2(True)
        self.added = [n for n in self.added if n not in names]
        return [n for n in names if g.feature_by_name(self.doc, n) is not None]

    def _set(self, value: float, sign: int) -> None:
        to = self.base + sign * value
        self.dim.SetSystemValue3(rad(to % 360) if self.unit == "deg" else mm(to), SW.C.swSetValue_InThisConfiguration, None)

    def restore(self, value: float) -> None:
        if self.dim is not None:
            self._set(value, self.sign)

    def home(self) -> list[str]:
        if self.dim is not None:
            self.restore(0.0)
            SW.rebuild(self.doc)  # with the mate still there: a limit mate keeps the value that the last rebuild gave it
            super().home()
        self.dim, kept = None, self._take_out(self.added)
        return super().home() + kept

    def ask(self, value: float) -> str:
        if self.dim is None:
            return self._drag(value)
        ways = [(s, self.trail[-1]) for s in ([self.sign] if self.sign else [1, -1])]
        if self.unit == "deg" and self.sign:  # an angle of 0 or 180 deg opens either way: go past it from a position that knows its way
            ways += [(self.sign, t) for t in reversed(self.trail) if 1 < _fold(self.base + self.sign * t[0]) < 179 and abs(t[0] - value) < 90][:1]
        why = ""
        for k, (sign, (at, poses, _)) in enumerate(ways):
            if k:
                self._set(at, sign)
                self.put(poses)
            self._set(value, sign)
            SW.rebuild(self.doc)
            if not (why := self.missed(value, self.poses())):
                self.sign = sign if abs(value - self.at) > 1e-3 else self.sign  # to stay where it is tells nothing
                break
        return why

    def _drag(self, value: float) -> str:
        by = value - self.at
        math_ = SW.math()
        still = ta._transform([1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0])
        if self.unit == "deg":
            step = math_.CreateTransformRotateAxis(math_.CreatePoint(ta._doubles(self.point)), math_.CreateVector(ta._doubles(self.direction)), rad(by))
        else:
            step = ta._transform([1, 0, 0, 0, 1, 0, 0, 0, 1, *(mm(by) * c for c in self.direction), 1, 0, 0, 0])
        op = SW.cast(SW.assembly(self.doc).GetDragOperator(), "IDragOperator")
        if op is None or not op.AddComponent(self.comps[self.name], False):
            raise SwError(f"SolidWorks does not let {self.name} be dragged.")
        op.CollisionDetectionEnabled = op.DynamicClearanceEnabled = op.GraphicsRedrawEnabled = False
        op.TransformType = 1 if self.unit == "deg" else 0  # a turn about an axis, or a shift
        op.DragMode = 0
        if not op.BeginDrag():
            raise SwError(f"SolidWorks could not begin to drag {self.name}.")
        try:
            op.Drag(still)  # without this the others do not follow the first real step
            done = op.Drag(step)
        finally:
            op.EndDrag()
        SW.rebuild(self.doc)  # the mates are solved, not only followed
        return "" if done else f"SolidWorks could not drag {self.name} there"

    def missed(self, value: float, poses: dict[str, Pose]) -> str:
        a, b, by = self.trail[-1][1][self.name], poses[self.name], value - self.at
        slack = max(1e-4, min(0.01 if self.unit == "deg" else 1e-3, 0.2 * abs(by)))  # a part that stands still fails a short step too
        if self.unit == "deg":
            turned, axis = ta._relative_rotation(a[0], b[0])
            got = turned * _dot(axis, self.direction)
            near = abs(got - by) < slack and abs(turned - abs(by)) < slack
        else:
            got = to_mm(_dot([v - u for u, v in zip(a[1], b[1])], self.direction))
            near = abs(got - by) < slack
        digits = 3 if abs(by) > 0.05 else 5
        return "" if near else f"{self.name} went {got:.{digits}f} {self.unit} instead of {by:.{digits}f}"


def _planes(doc: Any, component: str = "") -> list[tuple[str, Vec]]:
    """The three default planes of the assembly or of a component, with their normals in the assembly."""
    refs = [f"plane:{component}/{w}" if component else f"plane:{w}" for w in ("Front", "Top", "Right")]
    return [(r, _line_of(doc, r)[1]) for r in refs]


def _limit_ways(doc: Any) -> dict[str, bool]:
    """Whether each limit angle mate is flipped."""
    limits = {f.Name: SW.try_cast(f.GetSpecificFeature2(), "IMate2") for f in g.mates(doc) if "Limit" in f.GetTypeName2()}
    return {n: bool(m.Flipped) for n, m in limits.items() if m is not None and m.Type == SW.C.swMateANGLE}


class Tie(NamedTuple):
    """A mate that ties the motion of one component to that of another without holding them against each other."""

    name: str  # after the flexible sub-assembly it is in
    left_out: bool  # whether SolidWorks is known not to solve its kind in a drag
    parts: list[str]  # the components by their full names, '' for the assembly itself


def undragged(doc: Any) -> tuple[list[Tie], list[str]]:
    """The mates that a drag may not solve: those that tie one component to another, and the names of the limit mates. Those
    inside flexible sub-assemblies are included, and named after them."""
    C, tied, limits = SW.C, [], []
    kinds = {C.swMateGEAR: True, C.swMateSCREW: True, C.swMateRACKPINION: True, C.swMateLINEARCOUPLER: False, C.swMateUNIVERSALJOINT: False}
    subs = [(f"{c.Name2}/", c.GetModelDoc2()) for c in g.components(doc) if not g.is_suppressed(c) and c.Solving == C.swComponentFlexibleSolving]
    for prefix, model in [("", doc), *((p, SW.cast(m, "IModelDoc2")) for p, m in subs if m is not None)]:
        for f in g.mates(model) if g.doc_kind(model) == "assembly" else []:
            mate = SW.try_cast(f.GetSpecificFeature2(), "IMate2")
            if mate is None or f.IsSuppressed():
                continue
            if mate.Type in kinds:
                comps = [SW.cast(SW.cast(mate.MateEntity(i), "IMateEntity2").ReferenceComponent, "IComponent2") for i in range(mate.GetMateEntityCount())]
                parts = [prefix[:-1] if c is None or c.IsRoot() else prefix + c.Name2 for c in comps]  # a sub-assembly names its own without itself
                tied.append(Tie(prefix + f.Name, kinds[mate.Type], parts))
            elif "Limit" in f.GetTypeName2():
                limits.append(prefix + f.Name)
    return tied, limits


def _line_of(doc: Any, ref: str) -> tuple[Vec | None, Vec]:
    """A point on an axis and its direction, in the assembly (m); a flat face or a plane gives a direction only."""
    letter = {"x": [1.0, 0.0, 0.0], "y": [0.0, 1.0, 0.0], "z": [0.0, 0.0, 1.0]}.get(ref.strip().lower().lstrip("+-"))
    if letter:
        return None, [-c + 0.0 for c in letter] if ref.strip().startswith("-") else letter
    r = g.resolve(doc, ref)
    owner = r.component or g.component_of(ref)
    at = g.Placement(g.find_component(doc, owner)) if owner else None
    point: Vec | None = None
    way: Vec | None = None
    if r.kind == "face":
        surf = SW.cast(r.obj.GetSurface(), "ISurface")
        if surf.IsCylinder():
            p = list(surf.CylinderParams)
            point, way = p[:3], p[3:6]
        elif surf.IsPlane():
            way = list(r.obj.Normal)[:3]
    elif r.kind == "edge":
        curve = SW.cast(r.obj.GetCurve(), "ICurve")
        if curve.IsLine() or curve.IsCircle():
            p = list(curve.LineParams if curve.IsLine() else curve.CircleParams)
            point, way = p[:3], p[3:6]
    elif r.kind == "feature":
        obj = r.obj.GetSpecificFeature2()
        if r.obj.GetTypeName2() == "RefAxis":
            p = list(SW.cast(obj, "IRefAxis").GetRefAxisParams())
            point, way = p[:3], [b - a for a, b in zip(p[:3], p[3:6])]
        elif r.obj.GetTypeName2() == "RefPlane":
            way = list(SW.cast(SW.cast(obj, "IRefPlane").Transform, "IMathTransform").ArrayData)[6:9]
    if way is None:
        raise SwError(f"{ref} gives no axis or direction. Use a round face, a straight or round edge or an axis; for a push also a flat face, a plane, 'x', 'y' or 'z'.")
    if at is not None:
        point, way = at.point(point) if point else None, at.direction(way)
    size = math.hypot(*way)
    return point, [c / size for c in way]


_DRIVE = {"mate": {"mate"}, "component": {"component", "about", "along"}}
_TRAVEL = {"from", "to", "steps", "values"}


def _check_drive(drive: dict[str, Any]) -> str:
    kind = next((k for k in _DRIVE if drive.get(k)), None)
    if kind is None or drive.get("mate") and drive.get("component"):
        raise SwError("drive needs mate (the name of a distance or angle mate) or component with about or along, and to= or values=.")
    if extra := sorted(set(drive) - _DRIVE[kind] - _TRAVEL):
        raise SwError(f"drive by a {kind} has no {', '.join(extra)}; it takes {', '.join(sorted(_DRIVE[kind] | _TRAVEL))}.")
    if kind == "component" and bool(drive.get("about")) == bool(drive.get("along")):
        raise SwError("drive by a component needs about (an axis to turn it round) or along (a direction to push it), one of them.")
    return kind


def _positions(drive: dict[str, Any], now: float) -> list[float]:
    """The positions to look at (deg or mm), in the order given."""
    try:
        if drive.get("values") is not None:
            if {"from", "to", "steps"} & set(drive):
                raise SwError("drive takes values, or from, to and steps, not both.")
            values = [float(v) for v in drive["values"]]
        else:
            if drive.get("to") is None:
                raise SwError("drive needs to= (where the travel ends, deg or mm) or values=[...].")
            a, b, n = float(drive["from"]) if drive.get("from") is not None else now, float(drive["to"]), int(drive.get("steps") or 12)
            if n < 1:
                raise SwError("drive: steps is a number of parts, 1 or more.")
            if abs(a - b) < 1e-9:
                raise SwError(f"drive: from and to are both {b:g}" + (", where the mechanism stands." if drive.get("from") is None else "."))
            values = [a + (b - a) * k / n for k in range(n + 1)]
    except (TypeError, ValueError):
        raise SwError("drive: from, to, steps and values are numbers.") from None
    if not values or len(values) > _MOST or not all(map(math.isfinite, values)):
        raise SwError(f"drive asks for {len(values)} positions; one call looks at 1 to {_MOST}, each taking a rebuild.")
    return values


# ---------------------------------------------------------------------------------------------------- what is looked at


def _riding(doc: Any, ref: str) -> Callable[[], str]:
    """A reference by coordinates goes along with its component: how to write it where that is at the moment."""
    g.resolve(doc, ref)  # a wrong one is reported before anything moves
    m = g._AT_RE.match(ref.strip())
    if not m or not m.group("comp"):
        return lambda: ref
    comp = g.find_component(doc, m.group("comp"))
    local = g.Placement(comp).local([mm(float(m.group(k))) for k in (3, 4, 5)])
    return lambda: f"{m.group(1).lower()}@{comp.Name2}/" + ",".join(f"{to_mm(c):.6f}" for c in g.Placement(comp).point(local))


def _gap(doc: Any, pair: list[str]) -> tuple[float, dict]:
    """Smallest distance (mm) between two components, sub-assemblies part by part, and where."""
    found = ta._clearances(doc, 0.0, pair, False, [], [])
    if found.get("not_measured") or not found["clearances"]:
        raise SwError(f"SolidWorks could not measure the distance between {pair[0]} and {pair[1]} (a part without a solid body?).")
    row = found["clearances"][0]
    return row["distance_mm"], row


def smallest(f: Callable[[float], float], lo: float, hi: float, looks: int = _LOOKS) -> tuple[float, float]:
    """Where a function with one valley between lo and hi is lowest, by golden section, and its value there."""
    k = (math.sqrt(5) - 1) / 2
    a, b = hi - k * (hi - lo), lo + k * (hi - lo)
    fa, fb = f(a), f(b)
    for _ in range(looks - 2):
        if fa <= fb:
            hi, b, fb = b, a, fa
            a = hi - k * (hi - lo)
            fa = f(a)
        else:
            lo, a, fa = a, b, fb
            b = lo + k * (hi - lo)
            fb = f(b)
    return (a, fa) if fa <= fb else (b, fb)


def sweep(mv: Drive, values: list[float], look: Callable[[], dict]) -> tuple[list[dict], list[dict], int]:
    """Lead a mechanism through positions and look at each. Where it can go no farther the end of the travel is looked for
    and looked at, and the positions beyond it are left out; all that follow when something is `astray`. Returns the looks
    (with the place on the trail), the ends of the travel and how many positions were left out."""
    rows, stops, left_out = [], [], 0
    for k, v in enumerate(values):
        if any(s["side"] * (v - s["at"]) > 1e-9 for s in stops):
            left_out += 1
            continue
        side = 1 if v > mv.at else -1
        if why := mv.go(v):
            at = mv.edge(mv.failed)
            stops.append({"at": at, "side": side, "why": why})
            if mv.astray:  # there is nothing to look at: it does not stand there any more
                if not rows:
                    raise SwError(f"No position could be looked at: {why}.")
                return rows, stops, left_out + len(values) - k
            left_out += 1
        rows.append({"value": mv.at, "place": len(mv.trail) - 1, **look()})
    return rows, stops, left_out


def _refined(mv: Drive, rows: list[dict], i: int, gap: Callable[[], tuple[float, dict]]) -> dict:
    """The smallest distance of pair i over the travel, looked for more closely between the positions beside the smallest one
    seen; where the two meet, where that begins."""
    order = [(r["value"], r["gaps"][i]) for r in rows]

    def at(v: float) -> float:
        return math.inf if mv.go(v) else gap()[0]

    def contact(free: float, met: float) -> float:
        """Where contact begins between a position and one where the two meet."""
        if mv.go(free):
            return met
        for _ in range(_LOOKS):
            why = mv.go(middle := (free + met) / 2)
            if mv.astray:
                break
            if why or gap()[0] <= 0:
                met = middle
            else:
                free = middle
        return met

    if (k := next((j for j, (_, d) in enumerate(order) if d <= 0), None)) is not None:
        return {"mm": order[k][1], "at": contact(order[k - 1][0], order[k][0]) if k else order[k][0]}
    seen = sorted(dict(order).items())
    best = min(range(len(seen)), key=lambda k: seen[k][1])
    found = {"mm": seen[best][1], "at": seen[best][0]}
    if len({d for _, d in seen}) == 1:
        return found
    lo, hi = seen[max(0, best - 1)][0], seen[min(len(seen) - 1, best + 1)][0]
    if best in (0, len(seen) - 1) and at(found["at"] + 0.02 * (hi - lo) * (-1 if best else 1)) >= found["mm"]:
        return found  # it grows from the end of the travel on
    v, d = smallest(at, lo, hi)
    if d <= 0:  # from the one of the two that came first
        return {"mm": d, "at": contact(next(u for u, _ in order if u in (lo, hi)), v)}
    if d < found["mm"] and not mv.go(v):
        found = {"mm": d, "at": v}
    return found


def _upright(axis: Vec, about: Vec | None) -> bool:
    """Whether turns are to be counted about this axis or against it: as the drive turns, or else about an axis that points up."""
    along = _dot(axis, about) if about else 0.0
    return along > 0 if abs(along) > 0.1 else max(axis, key=abs) > 0


def _beside(values: list[float], k: int) -> tuple[int, int]:
    """The two positions between which the ratio at position k is taken: those before and after it, or, where the drive turned
    round there, k itself and the nearer of them that has another value."""
    near = sorted((j for j in (k - 1, k + 1) if 0 <= j < len(values) and abs(values[j] - values[k]) > 1e-9), key=lambda j: abs(values[j] - values[k]))
    if len(near) == 2 and (values[near[0]] - values[k]) * (values[near[1]] - values[k]) < 0:
        return k - 1, k + 1
    return (k, near[0]) if near else (k, k)


def _motion(mv: Drive, rows: list[dict], names: list[str]) -> tuple[list[dict], dict[str, dict], list[str]]:
    """Of each named component: at every position its origin, how far it has turned since the start and how much it goes per deg
    or mm of the drive; over the travel its stroke and turns; and the names of those whose whole turns are not sure."""
    steps: list[dict] = [{} for _ in rows]
    travel, unsure = {}, []
    last = max(r["place"] for r in rows)
    beside = [_beside([r["value"] for r in rows], k) for k in range(len(rows))]
    for n in names:
        turns, axis, off = ta._swing([t[1][n][0] for t in mv.trail[:last + 1]], [t[0] for t in mv.trail[:last + 1]])
        if off > 120:
            unsure.append(n)
        if axis and not _upright(axis, mv.about):
            axis, turns = [-c + 0.0 for c in axis], [-v for v in turns]
        at = [[to_mm(c) for c in mv.trail[r["place"]][1][n][1]] for r in rows]
        deg = [turns[r["place"]] for r in rows]
        for k in range(len(rows)):
            a, b = beside[k]
            row: dict[str, Any] = {"origin_mm": [round(c, 4) + 0.0 for c in at[k]], "turned_deg": round(deg[k], 4) + 0.0}
            if abs(d := rows[b]["value"] - rows[a]["value"]) > 1e-9:
                row[f"per_{mv.unit}"] = {"mm": [round((q - p) / d, 6) + 0.0 for p, q in zip(at[a], at[b])], "deg": round((deg[b] - deg[a]) / d, 6) + 0.0}
            steps[k][n] = row
        travel[n] = {"stroke_mm": [round(max(p[i] for p in at) - min(p[i] for p in at), 4) + 0.0 for i in range(3)],
                     "turned_deg": [round(min(deg), 4) + 0.0, round(max(deg), 4) + 0.0]}
        if axis and max(map(abs, deg)) > 1e-3:
            travel[n]["axis"] = axis
    return steps, travel, unsure


def _not_back(names: list[str], mv: Drive) -> str:
    """What is not as it was before the travel, and what to do about it. A mate goes first: it would hold the components where they are."""
    start = mv.trail[0][1]
    off, out = [n for n in names if n in start], []
    if rest := [n for n in names if n not in start]:
        if isinstance(mv, MateDrive):
            out.append(f"{mv.dimension} did not go back: set it to {round((to_deg if mv.unit == 'deg' else to_mm)(mv.was), 6):g} {mv.unit} with set_dimensions, in the active configuration only.")
        else:
            out.append(f"{', '.join(rest)}, added to lead {mv.name}, could not be taken out again: feature_action(action='delete') does that.")
    if off:
        out.append(f"{g.some(off)} did not go back to where the travel began. {by_hand(off, start)}")
    return " ".join(out)


def _clashes(items: list[dict]) -> dict[tuple[str, ...], float]:
    """The volume in which each pair of components overlaps, all the places where it does together."""
    out: dict[tuple[str, ...], float] = {}
    for i in items:
        pair = tuple(sorted(i["components"]))
        if i["volume_mm3"] > 0:
            out[pair] = round(out.get(pair, 0.0) + i["volume_mm3"], 4)
    return out


def _worst(rows: list[dict], what: str) -> dict[tuple[str, ...], dict]:
    """Of each pair that overlaps somewhere on the travel, where that is first seen and where it is worst."""
    out: dict[tuple[str, ...], dict] = {}
    for r in rows:
        at = round(r["value"], 4) + 0.0
        for p, v in r[what].items():
            row = out.setdefault(p, {"components": list(p), "volume_mm3": v, "at": at, "from": at})
            if v > row["volume_mm3"]:
                row.update(volume_mm3=v, at=at)
    return out


@tool(WRITES)
def motion_range(
    drive: Annotated[dict[str, Any], Field(description=(
        "What moves the mechanism, and how far. By the value of a distance or angle mate (list_mates): {mate: 'Angle1', from: 0, to: 350, "
        "steps: 36}, a limit angle only from 0 up. Or by turning a component that is still free to move, from where it stands: {component: 'Crank-1', about: "
        "'face@Pin-1/5,0,2' (a round face, round or straight edge, or axis), to: 360, steps: 72}; or by pushing one: {component: 'Slide-1', "
        "along: 'x' (or an edge, axis, flat face), to: 40}. Degrees or mm; from defaults to where it stands (0 for a component), steps to 12; "
        "or values: [0, 5, 10] instead of from, to and steps."))],
    report: Annotated[list[str] | None, Field(description="Components to give at every position (also 'Kit-1/Pin-2'); default everything that moves, in a flexible sub-assembly part by part.")] = None,
    clearances: Annotated[list[list[str]] | None, Field(description="Pairs of components to keep apart, e.g. [['Rod-1', 'Frame-1']]: their distances at every position (clearances_mm, in this order), and the smallest one over the travel.")] = None,
    minimum_clearance: Annotated[float | None, Field(ge=0, description="clearances: the distance in mm to check them against.")] = None,
    measure: Annotated[list[list[str]] | None, Field(description="Pairs of references to measure at every position, e.g. [['face@Flap-1/10,2,5', 'plane:Top']]: distance and angle. Points are given where the parts are now and go along with them.")] = None,
    interference: Annotated[bool, Field(description="Also look for interfering parts at every position, with their volume (about 1.5 s each).")] = False,
) -> dict:
    """Move a mechanism through its travel and report where everything is at each position: slides, linkages, hinges, landing
    gear. Exact kinematics with all mates active, limit mates included: positions, turns, ratio (per_deg, per_mm: the mean
    between the neighbouring positions), clearances, where the travel ends (blocked_at) and where a part jumps to another
    solution (jumps). Geometry only, no time, speed or forces (motion_study shows a motion over time). Everything is put back
    (returned_to_start; parts inside a flexible sub-assembly may not come back) and nothing stays in the tree, but the assembly
    counts as changed. About 1 s per position, and 10 to 20 s more to begin with."""
    kind = _check_drive(drive)
    for what, pairs in (("clearances", clearances), ("measure", measure)):
        if bad := [p for p in pairs or [] if len(p) != 2]:
            raise SwError(f"{what} takes pairs, e.g. [['A-1', 'B-1']], not {bad[0]}.")
    if minimum_clearance is not None and not clearances:
        raise SwError("minimum_clearance needs clearances=[['A-1', 'B-1'], ...], the pairs to check.")
    doc = SW.active("assembly")
    if doc.IsExploded():
        raise SwError("The assembly is shown exploded, and its parts would move from there: collapse it first with exploded_view(show=False).")
    if doc.SketchManager.ActiveSketch is not None:
        raise SwError("A sketch is open, and moving the assembly would close it: finish_sketch first.")
    if kind == "mate":
        mv: Drive = MateDrive(doc, str(drive["mate"]))
    else:
        line = _line_of(doc, str(drive.get("about") or drive["along"]))
        if drive.get("about") and line[0] is None:
            raise SwError(f"{drive['about']} gives a direction but no axis; give a round face, an edge or an axis to turn about.")
        mv = DragDrive(doc, str(drive["component"]), line, "deg" if drive.get("about") else "mm")
    values = _positions(drive, mv.at)
    if isinstance(mv, MateDrive):
        mv.check(values)
        mv.shift_start(values[0])
    if mv.unit == "mm":  # led in parts of the whole way
        mv.longest = max(abs(b - a) for a in (mv.at, *values) for b in values) / 12 or math.inf
    named = [g.find_component(doc, n.removeprefix("comp:").strip()).Name2 for n in report or []]
    if absent := [n for n in named if n not in mv.trail[0][1]]:
        lost = any(g.is_missing(g.find_component(doc, n)) for n in absent)
        raise SwError(f"report: no position to give for {g.some(absent)}: {'its file is missing' if lost else 'suppressed'}. Leave it out, or "
                      f"{'put the file back' if lost else 'bring it back first with feature_action(action=' + repr('unsuppress') + ')'}.")
    pairs = [[g.find_component(doc, n.removeprefix("comp:").strip()).Name2 for n in p] for p in clearances or []]
    rides = [(p, [_riding(doc, r) for r in p]) for p in measure or []]
    keep = ("distance_mm", "center_distance_mm", "normal_distance_mm", "angle_deg")

    def look() -> dict:
        got: dict[str, Any] = {"gaps": [_gap(doc, p)[0] for p in pairs]}
        if rides:
            got["measured"] = [{k: v for k, v in measure_refs(refs=[r() for r in ride]).items() if k in keep} for _, ride in rides]
        if interference:
            found = ta.interference_check()
            got["clashes"], got["ignored"] = _clashes(found["items"]), _clashes(found.get("ignored", []))
        return got

    start = look()  # what cannot be measured is said before anything moves
    tied, limits = undragged(doc) if isinstance(mv, DragDrive) else ([], [])
    unled = ""
    try:
        if tied or limits:
            unled = mv.lead_by_mate(max(map(abs, values)))
            if unled and mv.held:
                raise SwError(mv.held if mv.tried else f"SolidWorks calls {mv.name} fully constrained, as it does where a limit mate leaves some way, and no mate could lead it to find out ({unled}): {mv.advice()}")
        rows, stops, left_out = sweep(mv, values, look)
        nearest = []
        for i, p in enumerate(pairs):
            found = _refined(mv, rows, i, lambda p=p: _gap(doc, p))
            nearest.append({"components": p, "minimum_mm": round(found["mm"], 4) + 0.0, "at": round(found["at"], 4) + 0.0})
        stood = {n: _own(mv.trail[0][1], n) for n in mv.trail[0][1]}
        moving = [n for n in stood if any(not _same(stood[n], _own(t[1], n)) for t in mv.trail)]
        steps, travel, unsure = _motion(mv, rows, named or moving)
    except Exception as e:
        try:
            left = mv.home()
        except Exception:
            left = [mv.name] if isinstance(e, SwError) else []  # SolidWorks is gone or stuck: the first error says it better
        if left:
            raise SwError(f"{e} {_not_back(left, mv)}") from e
        raise
    left = mv.home()

    def shown(k: int) -> dict:
        row: dict[str, Any] = {"value": round(rows[k]["value"], 4) + 0.0}
        if named or len(rows) * len(moving) <= 150:
            row["components"] = steps[k]
        if pairs:
            row["clearances_mm"] = rows[k]["gaps"]
        if rides:
            row["measured"] = rows[k]["measured"]
        if interference and rows[k]["clashes"]:
            row["interferences"] = [{"components": list(p), "volume_mm3": v} for p, v in rows[k]["clashes"].items()]
        return row

    out: dict[str, Any] = {"drive": {**({"mate": mv.name} if isinstance(mv, MateDrive) else {"component": mv.name, "axis" if mv.unit == "deg" else "direction": [round(c, 6) + 0.0 for c in line[1]]}),
                                     "unit": mv.unit, "started_at": round(mv.trail[0][0], 4) + 0.0},
                           "positions": len(rows), "steps": [shown(k) for k in range(len(rows))], "travel": travel}
    warnings, notes = [], []
    if pairs:
        out["minimum_clearance"] = nearest
        if minimum_clearance is not None:
            for r in nearest:
                r["ok"] = r["minimum_mm"] >= minimum_clearance - 1e-6
            out["clearance_ok"] = all(r["ok"] for r in nearest)
        if met := [r for r in nearest if r["minimum_mm"] <= 0]:
            notes.append(f"{'; '.join(' and '.join(r['components']) for r in met)} meet from the given position on: a distance of 0 is contact or overlap"
                         + (", see interferences." if interference else "; interference=true tells which."))
        notes.append("The smallest distance is looked for between the positions beside the smallest one measured; a narrower approach elsewhere between two positions "
                     "is not seen: more steps find it.")
    if interference:
        worst = _worst(rows, "clashes")
        for p in start["clashes"]:
            if p in worst:
                worst[p]["also_at_the_start"] = True
        out["interferences"] = sorted(worst.values(), key=lambda r: -r["volume_mm3"])
        if accepted := _worst(rows, "ignored"):
            out["ignored"] = sorted(accepted.values(), key=lambda r: -r["volume_mm3"])
            warnings.append(f"{'; '.join(' and '.join(p) for p in accepted)} overlap where somebody marked it as ignored in SolidWorks (listed in ignored, not in interferences): "
                            "see that it is meant over the whole travel.")
    warnings += g.note_missing(g.components(doc), out, "it was neither moved nor measured nor checked for clearance or interference.")
    if stops:
        out["blocked_at"] = [{"value": round(s["at"], 2) + 0.0, "why": s["why"]} for s in stops]
        out["positions_left_out"] = left_out
        notes.append(f"blocked_at is where the travel ends{'' if mv.astray else f', to about {_EDGE:g} {mv.unit}'}; the positions beyond it were left out.")
    if mv.astray:
        warnings.append(f"{g.some(mv.astray)} did not come back to {mv.at:g} {mv.unit}, so the travel was given up there: "
                        "what was still to be looked at is left out, and where exactly the travel ends or a distance is smallest was not looked for.")
    if mv.jumps:
        out["jumps"] = mv.jumps
        warnings.append("In jumps a component went most of a step at once, even in small steps: the start of an intermittent motion, or the mates allow several positions "
                        "and SolidWorks changed to another one. A real mechanism does not leap, so check what is reported after it.")
    if not moving and not stops:
        warnings.append("Nothing moved over the whole travel: the mechanism does not depend on this drive.")
    if unsure:
        warnings.append(f"{', '.join(unsure)} turns so far from one solved position to the next, and at a rate that changes so much, that whole turns may be missing in its turned_deg "
                        "and ratio; give more steps.")
    if not named and len(rows) * len(moving) > 150:
        notes.append(f"{len(moving)} components move; name some in report for their place at every position.")
    if isinstance(mv, MateDrive) and not mv.checked:
        notes.append(f"What {mv.name} holds is not a pair of planes, lines or points that its value could be checked against, so only the mates' own errors were looked at.")
    moved = {n for n, p in mv.trail[0][1].items() if any(not _same(p, t[1][n]) for t in mv.trail)}  # in the assembly: a pinion that is carried along its rack has moved
    acting = [t for t in tied if moved & set(t.parts)]
    if unled and (acting or limits and stops):
        half, whole = ([t for t in acting if moved.issuperset(t.parts) is both] for both in (False, True))
        said = []
        if names := [t.name for t in half if t.left_out]:
            said.append(f"{g.some(names)} did not act: SolidWorks does not solve such a mate when a component is dragged, so what it ties to the parts that move stands still here.")
        if names := [t.name for t in half if not t.left_out]:
            said.append(f"{g.some(names)} may not have acted when the component was dragged: only one of the components it ties moved.")
        if names := [t.name for t in whole]:
            said.append(f"Both components of {g.some(names)} moved, which other mates can do as well: check that they moved in its ratio.")
        if limits and stops:
            said.append(f"SolidWorks takes a component that was dragged back to the value of its limit mate, so with {g.some(limits)} blocked_at can say that it does not move at all.")
        warnings.append(f"{' '.join(said)} No mate could lead {mv.name} instead ({unled}): {mv.advice()}")
    out["returned_to_start"] = not left
    if turned := mv.mirrored():
        notes.append(f"{g.some(turned)} passed 0 deg, and SolidWorks counts it the other way round since: its limits read mirrored in list_mates, for the same travel.")
    if left:
        warnings.append(_not_back(left, mv))
    if notes:
        out["note"] = " ".join(notes)
    if warnings:
        out["warning"] = " ".join(warnings)
    return out
