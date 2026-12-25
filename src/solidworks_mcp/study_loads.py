"""Gravity, contact and springs of a motion study: checked before there is a study, given to SolidWorks, and what the solved
study shows of them.

Basic Motion hands them to a physics engine made for games. It keeps mates and motors and takes mass and shape from the solid
bodies. SolidWorks also accepts forces, dampers, and friction and restitution of a contact without a word, and the parts move as
if they had not been given: they are left out here."""

from __future__ import annotations

import contextlib
import math
from dataclasses import dataclass, field
from itertools import combinations, product
from typing import Any

from . import geometry as g
from . import tools_assembly as ta
from .com import SW, mm, to_mm
from .errors import SwError

Pose = tuple[list[list[float]], list[float]]  # the turned axes and the origin (m), as tools_assembly._pose gives them

_EARTH = 9.80665  # m/s2
_TOUCH = 0.01  # mm: closer than this is touching
_STEPS = 1280  # a second, that the solver takes, whatever the frames
# A spring of Basic Motion pulls and pushes with 0.7 of its stiffness, and not at all within 2.5 mm of its free length (measured from 2 to 10000
# N/m, 17 g to 1.3 kg). So one spring is given as two, which never come near their free lengths: one of free length 0 that always pulls, and one
# far longer than it gets that always pushes. Together their force is stiffness * (length - free length)
_SOFT, _SLACK, _PUSH = 0.7, 2.5, 0.1  # the share of the stiffness, mm, the share of the spring that pushes
_SHORTEST = 5.0  # mm, of a free length
_HELD = 1.7  # a swing in radians during a step of the solver, sqrt(k / m) / 1280: up to here a spring has its force (measured with 1 g and 49 g). At 2 it is 15 %
# off, at 3 many times too much, and at 11 what hangs on it flies away
_DEEP = 0.6  # mm: parts that rest on each other are 0.1 mm deep in each other, those of a contact that does not work soon more
_LEAN = 0.1  # deg that the part with the reference of gravity may turn: 0.2 % of the pull goes sideways
_INSIDE = 60  # looks in one call at how deep two parts in contact are in each other: each takes up to 0.4 s
_MOST = 60  # contacts made for the parts of sub-assemblies in one call
_TOLD = 10  # pairs told about whether they touch or not: seven parts in one contact are 21
_WATCHED = 200  # pairs of parts in one call: twenty parts in one contact are 190
_LOOKS, _QUICK = 40, 160  # poses looked at a second: for touching and turning, and for springs, which can swing to and fro between two of the former
_MEASURED = 2000  # distances between parts measured at fixed times to see when they touch, and as many again where they could: each takes 5 ms. The frame
# itself takes up to 13 more for a pair


@dataclass
class Gravity:
    pulls: list[float]  # the direction, in the assembly
    strength: float  # m/s2
    axis: int  # 0 x, 1 y, 2 z
    against: bool  # whether it pulls against that axis, or against the normal of the reference
    ref: str | None = None
    on: str | None = None  # the component that the reference moves with


@dataclass
class Pair:
    """Two components that may touch, and what was seen of them."""

    names: tuple[str, str]
    parts: list[tuple[Any, Any]]  # the parts of the one with those of the other
    start: float = 0.0  # mm apart
    gaps: dict[int, float] = field(default_factory=dict)  # mm apart in the frames looked at
    touched: float | None = None  # s
    wrong: str = ""  # what shows that Basic Motion did not hold them apart
    room: float = 0.0  # mm that the two can still go towards each other before they could touch
    clear: int = 0  # the last frame in which they are known not to touch

    @property
    def closest(self) -> float:
        return min(self.gaps.values(), default=self.start)


@dataclass
class End:
    ref: str
    component: str | None  # None for the assembly itself
    point: list[float]  # m, in the component

    def place(self, poses: dict[str, Pose]) -> list[float]:
        if self.component is None:
            return self.point
        rows, at = poses[self.component]
        return [sum(self.point[j] * rows[j][i] for j in range(3)) + at[i] for i in range(3)]


@dataclass
class Spring:
    ends: tuple[End, End]
    stiffness: float  # N/mm
    free: float  # mm
    most: float = math.inf  # N/mm, that the solver holds with what the spring moves
    lengths: list[float] = field(default_factory=list)  # mm, at all poses looked at

    @property
    def pushes(self) -> float:
        """The free length (mm) of the one of the two that pushes."""
        return _SLACK + (self.free - _SLACK * (1 - _PUSH)) / _PUSH

    def length(self, poses: dict[str, Pose]) -> float:
        return to_mm(math.dist(*(e.place(poses) for e in self.ends)))


# ------------------------------------------------------------------------------------------------------------- checks


def _number(where: str, value: Any, least: float, what: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        out = math.nan
    if isinstance(value, bool) or not math.isfinite(out) or out < least or out <= 0:
        raise SwError(f"{where} is {what}, not {value!r}.")
    return out


def _fields(where: str, given: Any, needs: str, *allowed: str) -> dict[str, Any]:
    if not isinstance(given, dict) or set(given) - set(allowed):
        raise SwError(f"{where} takes {needs}.")
    return {k: v for k, v in given.items() if v is not None}


def _gravity(doc: Any, comps: dict[str, Any], given: Any) -> Gravity:
    from .tools_motion import _line_of

    needs = "{direction, strength}: the direction it pulls in, '-y' or another axis of the assembly with its sign, or a plane or flat face it pulls square onto; strength in m/s2 (default 9.80665)"
    v = _fields("gravity", given, needs, "direction", "strength")
    way = v["direction"].strip().lower() if isinstance(v.get("direction"), str) else ""
    if not way or way in ("x", "y", "z"):
        raise SwError(f"gravity takes {needs}. Say which way is down: it differs from one assembly to the next.")
    strength = _number("gravity: strength", v.get("strength", _EARTH), 0, "a pull above 0 m/s2")
    if way in ("+x", "-x", "+y", "-y", "+z", "-z"):
        axis, down = "xyz".index(way[1]), way[0] == "-"
        return Gravity([(-1.0 if down else 1.0) if i == axis else 0.0 for i in range(3)], strength, axis, down)
    ref = v["direction"].strip()
    point, normal = _line_of(doc, ref)
    if point is not None:  # SolidWorks takes an edge as well, but which way it then pulls cannot be told
        raise SwError(f"gravity: {ref} is neither a plane nor a flat face. Give one that it pulls square onto, or '-y', '+x' and the like.")
    name = g.resolve(doc, ref).component or g.component_of(ref)
    return Gravity([-c + 0.0 for c in normal], strength, 1, True, ref, _body(comps, g.find_component(doc, name).Name2) if name else None)


def _body(comps: dict[str, Any], name: str) -> str:
    """The component that a study moves as one with this one: a rigid sub-assembly moves whole."""
    parts = name.split("/")
    for i in range(1, len(parts)):
        if (c := comps.get(whole := "/".join(parts[:i]))) is not None and c.Solving != SW.C.swComponentFlexibleSolving:
            return whole
    return name


def _held(comps: dict[str, Any], name: str) -> bool:
    """Whether a component is known to stay where it is. What is in a fixed sub-assembly says that it is fixed, also where that is flexible and it moves."""
    body = _body(comps, name)
    return "/" not in body and bool(comps[body].IsFixed())


def _partner(comps: dict[str, Any], doc: Any, where: str, name: Any) -> tuple[str, list[Any]]:
    """The full name of a component that can take part in a contact, and its parts with solid bodies: it is there, and loaded."""
    C = SW.C
    if not isinstance(name, str) or not name.strip():
        raise SwError(f"{where} takes names of components, as list_components gives them, not {name!r}.")
    c = g.find_component(doc, name.strip().removeprefix("comp:"))
    if g.is_suppressed(c):
        raise SwError(f"{where}: {c.Name2} is {'left out, as its file is missing' if g.is_missing(c) else 'suppressed'}, so nothing can touch it.")
    inside = [p for n, p in comps.items() if g.belongs(n, [c.Name2]) and p.GetPathName().lower().endswith(".sldprt") and not g.is_suppressed(p)]
    if light := [p.Name2 for p in inside if p.GetSuppression2() in (C.swComponentLightweight, C.swComponentFullyLightweight)]:
        raise SwError(f"{where}: {g.some(light)} {'are' if len(light) > 1 else 'is'} lightweight. Load the bodies first with edit_component(action='resolve').")
    if not (solid := [p for p in inside if p.GetBodies2(C.swSolidBody)]):
        raise SwError(f"{where}: {c.Name2} has no solid body to touch.")
    if hidden := [n for n, p in comps.items() if any(g.belongs(q.Name2, [n]) for q in solid) and p.IsHidden(False)]:
        raise SwError(f"{where}: {g.some(hidden)} {'are' if len(hidden) > 1 else 'is'} hidden, and Basic Motion lets parts go through what is hidden. "
                      "Show it first with edit_component(action='show').")
    for p in solid:
        if veiled := [b.Name for b in SW.cast_all(p.GetBodies2(C.swSolidBody), "IBody2") if not b.Visible]:
            raise SwError(f"{where}: in {p.Name2} the body {g.some(veiled)} is hidden, and Basic Motion lets parts go through what is hidden. Show it in the part in SolidWorks, or take it out with delete_body.")
    return c.Name2, solid


def _contacts(doc: Any, comps: dict[str, Any], given: list[Any]) -> tuple[list[list[str]], list[Pair]]:
    """The parts of each contact as SolidWorks is given them, and the pairs of components that were asked about."""
    groups: list[list[str]] = []
    pairs: dict[frozenset, Pair] = {}
    for i, names in enumerate(given):
        where = f"contacts[{i}]"
        if not isinstance(names, (list, tuple)) or len(names) < 2:
            raise SwError(f"{where} takes the names of two or more components that may touch each other, such as ['Ball-1', 'Plate-1'].")
        group = dict(_partner(comps, doc, where, n) for n in names)
        if len(group) < len(names) or any(a != b and g.belongs(a, [b]) for a in group for b in group):
            raise SwError(f"{where}: name each component once, and a sub-assembly or parts of it, not both.")
        body = {n: _body(comps, n) for n in group}
        if len(set(body.values())) < 2:
            raise SwError(f"{where}: {g.some(list(group))} belong to a rigid sub-assembly, which moves as one: they cannot move against each other.")
        if not (loose := [n for n in group if not _held(comps, n)]):
            raise SwError(f"{where}: {g.some(list(group))} are all fixed, so none of them can move against another.")
        between = [Pair((a, b), [(p, q) for p in group[a] for q in group[b]]) for a, b in combinations(group, 2)
                   if body[a] != body[b] and (a in loose or b in loose)]
        for p in between:
            pairs.setdefault(frozenset(p.names), p)
        if all([p.Name2 for p in parts] == [n] for n, parts in group.items()):
            groups.append(list(group))
        else:  # SolidWorks takes a sub-assembly as well, but nothing then touches it: its parts do, each in a contact of its own
            groups += [[p.Name2, q.Name2] for pair in between for p, q in pair.parts]
    if len(groups) > _MOST:
        raise SwError(f"These contacts are between {len(groups)} pairs of parts, more than the {_MOST} of one study. Name the parts of the sub-assemblies that touch, such as 'Cart-1/Wheel-2'.")
    if (count := sum(len(p.parts) for p in pairs.values())) > _WATCHED:
        raise SwError(f"These contacts are between {count} pairs of parts, more than the {_WATCHED} that can be watched in one study: every part named in a contact may touch every other one in it. "
                      "Name only those that can meet, in contacts of their own, such as [['Ball-1', 'Ramp-1'], ['Ball-1', 'Wall-1']].")
    _one_shape(comps, {n for group in groups for n in group})
    return groups, list(pairs.values())


def _one_shape(comps: dict[str, Any], names: set[str]) -> None:
    """Refuse a file that is used inside a rigid sub-assembly and outside of it. SolidWorks makes one contact shape for the two and moves it to where
    the part is in the sub-assembly; when that comes first, the other part has its shape as far from itself."""
    files: dict[str, list[str]] = {}
    for n in sorted(names):
        files.setdefault(comps[n].GetPathName().lower(), []).append(n)
    for same in files.values():
        inside = [n for n in same if (body := _body(comps, n)) != n and not _same_place(ta._pose(comps[n]), ta._pose(comps[body]))]
        if inside and (outside := [n for n in same if _body(comps, n) == n]):
            raise SwError(f"contacts: {inside[0]} and {outside[0]} are of one file, and only the first is in a rigid sub-assembly. SolidWorks may then put the contact shape of {outside[0]} in the "
                          "wrong place, and it stops in mid-air or goes through. Leave one of them out of contacts, dissolve the sub-assembly (subassembly) or make it flexible in SolidWorks, "
                          "or give one of them a file of its own (edit_component(action='replace') with a copy).")


def _same_place(a: Pose, b: Pose) -> bool:
    return math.dist(a[1], b[1]) < 1e-6 and all(math.dist(p, q) < 1e-6 for p, q in zip(a[0], b[0]))


def _apart(doc: Any, pairs: list[Pair]) -> None:
    """Measure the pairs where they stand, and refuse those that overlap: contact is between bodies that touch or lie apart."""
    for p in pairs:
        if (gap := _gap(doc, p)) is None:
            raise SwError(f"SolidWorks cannot measure the distance from {p.names[0]} to {p.names[1]}, so whether they touch could not be told. Leave them out of contacts.")
        p.start = p.gaps[0] = gap
    for p, (volume, deep) in zip(pairs, _overlaps(doc, pairs)):
        if deep > _TOUCH:  # mates put parts in place to a few nanometres
            raise SwError(f"{p.names[0]} and {p.names[1]} overlap by {volume:g} mm3 where they stand (a press fit, a modelled thread, a wrong place?). "
                          "Contact needs bodies that touch or lie apart: move one of them first, or leave the two out of contacts.")


def _overlaps(doc: Any, pairs: list[Pair]) -> list[tuple[float, float]]:
    """How much (mm3) and how deep (mm, on average) the bodies of each pair are in each other as they are shown, a study included."""
    out = [(0.0, 0.0)] * len(pairs)
    if not pairs:
        return out
    mgr = SW.cast(SW.assembly(doc).InterferenceDetectionManager, "IInterferenceDetectionMgr")
    mgr.TreatCoincidenceAsInterference = mgr.TreatSubAssembliesAsComponents = mgr.IncludeMultibodyPartInterferences = False
    mgr.ShowIgnoredInterferences = True
    try:
        for it in SW.cast_all(mgr.GetInterferences() or [], "IInterference"):
            names, volume = [SW.cast(c, "IComponent2").Name2 for c in it.Components or []], round(it.Volume * 1e9, 4)
            common = SW.cast(it.GetInterferenceBody(), "IBody2")
            area = common.GetMassProperties(1.0)[4] * 1e6 if common is not None else 0
            for i, p in enumerate(pairs):
                if all(any(g.belongs(n, [name]) for n in names) for name in p.names):
                    out[i] = out[i][0] + volume, max(out[i][1], 2 * volume / area if area else volume ** (1 / 3))  # of a flat patch, twice the volume over the surface is its thickness
    finally:
        mgr.Done()
    return out


def _depth(doc: Any, pair: Pair) -> float:
    """How deep (mm, on average) the two of a pair are in each other as they are shown. _overlaps tells the same, but goes through the whole assembly: 1.5 s
    for four parts."""
    from .tools_surface import _boolean, _copy_of

    def placed(part: Any) -> list[Any]:
        out = [_copy_of(b) for b in SW.cast_all(part.GetBodies2(SW.C.swSolidBody) or [], "IBody2")]
        return [b for b in out if b.ApplyTransform(SW.cast(part.Transform2, "IMathTransform"))]

    deep = 0.0
    for p, q in pair.parts:
        if 0 <= doc.ClosestDistance(p, q)[0] < mm(_TOUCH):  # some 1e-18 m where they overlap
            for a, b in product(placed(p), placed(q)):
                with contextlib.suppress(SwError):  # bodies that SolidWorks cannot intersect: the look at the end is still to come
                    for m in (common.GetMassProperties(1.0) for common in _boolean(a, _copy_of(b), SW.C.SWBODYINTERSECT)):
                        deep = max(deep, 2000 * m[3] / m[4] if m[4] else 0.0)
    return deep


def _thickness(pair: Pair) -> float:
    """About how thick the thinnest body of a pair is (mm): twice the volume over the surface."""
    bodies = [SW.cast(b, "IBody2").GetMassProperties(1.0) for part in {id(p): p for both in pair.parts for p in both}.values() for b in part.GetBodies2(SW.C.swSolidBody) or []]
    return min((2000 * m[3] / m[4] for m in bodies if m[4]), default=math.inf)


def _gap(doc: Any, pair: Pair) -> float | None:
    """How far two components are apart (mm) as they are shown; None when SolidWorks cannot tell."""
    found = [doc.ClosestDistance(p, q)[0] for p, q in pair.parts]
    return to_mm(min(found)) if found and min(found) >= 0 else None


def _reach(comps: dict[str, Any], part: Any) -> tuple[str, float]:
    """The component that a part moves with, and how far (m) it reaches from the origin of that: no point of it goes further when that turns."""
    body = _body(comps, part.Name2)
    at, box = ta._pose(comps[body])[1], list(part.GetBox(False, False) or [])
    return body, math.hypot(*(max(abs(box[i] - at[i]), abs(box[i + 3] - at[i])) for i in range(3))) if len(box) == 6 else 1e3


def _end(doc: Any, comps: dict[str, Any], where: str, ref: Any) -> End:
    """A point that SolidWorks is known to fasten a spring to: of a flat face it takes a corner, of a straight edge one of its ends."""
    if not isinstance(ref, str) or not ref.strip():
        raise SwError(f"{where}: between takes two references, not {ref!r}.")
    r = g.resolve(doc, ref)
    name = r.component or g.component_of(ref)
    point = None
    if r.kind == "vertex":
        point = list(r.obj.GetPoint())
    elif r.kind == "point":
        point = [r.obj.X, r.obj.Y, r.obj.Z]
    elif r.kind == "edge" and SW.cast(curve := r.obj.GetCurve(), "ICurve").IsCircle() and r.obj.GetStartVertex() is None:
        point = list(SW.cast(curve, "ICurve").CircleParams)[:3]
    if point is None:
        raise SwError(f"{where}: a spring ends at 'vertex@Arm-1/x,y,z', at the centre of a full round edge 'edge@Arm-1/x,y,z' or at an origin 'point:Arm-1/origin', "
                      f"not at {ref}. Of other faces and edges SolidWorks picks some corner.")
    return End(ref, g.find_component(doc, name).Name2 if name else None, point)


def _ease(doc: Any, comp: Any, at: list[float], way: list[float]) -> float:
    """How easily a pull at a point of a component moves that point (1/kg): 1 over its mass, and more where the pull goes by its centre of mass and turns it
    as well. Mates can only make it heavier."""
    from .tools_inspect import _mass_of

    try:
        mp = _mass_of(doc, [comp])
        arm = [p - c for p, c in zip(at, mp.CenterOfMass)]
        turn = [arm[1] * way[2] - arm[2] * way[1], arm[2] * way[0] - arm[0] * way[2], arm[0] * way[1] - arm[1] * way[0]]
        return 1 / mp.Mass + sum(sum(t * v for t, v in zip(turn, mp.PrincipalAxesOfInertia(i))) ** 2 / inertia for i, inertia in enumerate(mp.PrincipalMomentsOfInertia))
    except (SwError, ZeroDivisionError):  # nothing solid in it
        return 0.0


def _springs(doc: Any, comps: dict[str, Any], given: list[Any]) -> list[Spring]:
    needs = "{between: [reference, reference], stiffness (N/mm), free_length (mm)}"
    out, home = [], {n: ta._pose(c) for n, c in comps.items() if not g.is_suppressed(c)}
    for i, spring in enumerate(given):
        where = f"springs[{i}]"
        v = _fields(where, spring, needs, "between", "stiffness", "free_length")
        ends = v.get("between")
        if not isinstance(ends, (list, tuple)) or len(ends) != 2 or not {"stiffness", "free_length"} <= v.keys():
            raise SwError(f"{where} takes {needs}.")
        stiff = _number(f"{where}: stiffness", v["stiffness"], 0, "a number of N/mm above 0")
        free = _number(f"{where}: free_length", v["free_length"], _SHORTEST, f"the length without load, {_SHORTEST:g} mm or more")
        a, b = (_end(doc, comps, where, ref) for ref in ends)
        bodies = [_body(comps, e.component) if e.component else "" for e in (a, b)]
        if bodies[0] == bodies[1]:
            raise SwError(f"{where}: both ends are on {bodies[0] or 'the assembly itself'}, which moves as one: a spring goes between two components, or a component and 'point:origin'.")
        if all(not n or _held(comps, n) for n in bodies):
            raise SwError(f"{where}: neither end can move ({g.some([n or 'the assembly origin' for n in bodies])} fixed).")
        s = Spring((a, b), stiff, free)
        if (now := s.length(home)) < _SLACK:
            raise SwError(f"{where}: its ends are {now:.3g} mm apart; a spring needs two points at least {_SLACK:g} mm apart to have a direction.")
        s.lengths.append(now)
        at = [e.place(home) for e in (a, b)]
        way = [(q - p) / mm(now) for p, q in zip(*at)]
        if ease := sum(_ease(doc, comps[n], p, way) for n, p in zip(bodies, at) if n and not _held(comps, n)):
            s.most = (_HELD * _STEPS) ** 2 / ease / 1000
        out.append(s)
    return out


# --------------------------------------------------------------------------------------------------------- in the study


def _add(st: Any, data: Any, kind: str, what: str) -> None:
    """Make a feature of a study from its data. What CreateFeature returns may be another feature, so they are counted."""

    def count() -> int:
        return sum(SW.cast(f, "IFeature").GetTypeName2() == kind for f in st.GetMotionFeatures() or [])

    before = count()
    st.CreateFeature(data)
    if count() != before + 1:
        raise SwError(f"SolidWorks did not add {what} to the motion study.")


class Loads:
    """What acts in a study besides its motors."""

    def __init__(self, doc: Any, gravity: Any, contacts: list[Any], springs: list[Any]):
        from .tools_inspect import _doubts

        comps = {c.Name2: c for c in g.components(doc)}
        self.gravity = _gravity(doc, comps, gravity) if gravity is not None else None
        self.groups, self.pairs = _contacts(doc, comps, contacts)
        self.springs = _springs(doc, comps, springs)
        self.looks = _QUICK if self.springs else _LOOKS
        self.last: tuple[float, dict[str, Pose]] = (0.0, {})  # the last frame of the study (s)
        _apart(doc, self.pairs)
        self.reach = {part.Name2: _reach(comps, part) for p in self.pairs for both in p.parts for part in both}
        self.blind = 0.0  # s between two looks at the gaps, where that is more than usual
        self.stopped = {_body(comps, n) for p in self.pairs for n in p.names}  # by something that they may not reach in the study
        self.inside = {n for n, c in comps.items() if "/" in n and _body(comps, n) == n and not g.is_suppressed(c)}  # what moves by itself in flexible sub-assemblies
        self.named = self.inside | {e.component for s in self.springs for e in s.ends if e.component}  # beside those of the top level, whose poses are needed
        if self.gravity and self.gravity.on:
            self.named.add(self.gravity.on)
        loose = [c for n, c in comps.items() if "/" not in n and not c.IsFixed() and not g.is_suppressed(c)]
        self.doubts = _doubts(doc, loose, {}) if loose and (springs or contacts) else []  # a fall and a swing do not hang on the mass

    def put(self, doc: Any, st: Any) -> None:
        """Give a study its gravity, contacts and springs."""
        C = SW.C
        if gr := self.gravity:
            data = SW.cast(st.CreateDefinition(C.swFmAEMGravity), "ISimulationGravityFeatureData")
            data.Axis = gr.axis
            if gr.ref:
                data.DirectionReference = g.resolve(doc, gr.ref).obj
            data.ReverseDirection, data.Strength = gr.against, gr.strength
            _add(st, data, "AEMGravity", "gravity")
        for group in self.groups:
            data = SW.cast(st.CreateDefinition(C.swFmAEM3DContact), "ISimulation3DContactFeatureData")
            data.ContactComponents = ta._dispatch_array([g.find_component(doc, n) for n in group])
            _add(st, data, "AEM3DContact", f"the contact between {g.some(group)}")
        for i, s in enumerate(self.springs):
            for share, free in ((1 - _PUSH, 0.0), (_PUSH, s.pushes)):
                data = SW.cast(st.CreateDefinition(C.swFmAEMLinearMotionSpring), "ISimulationSpringFeatureData")
                if not data.SetEndPoints(*(g.resolve(doc, e.ref).obj for e in s.ends)):
                    raise SwError(f"springs[{i}]: SolidWorks does not fasten a spring to {s.ends[0].ref} and {s.ends[1].ref}.")
                data.SpringConstant, data.FreeLength = share * s.stiffness * 1000 / _SOFT, mm(free)
                _add(st, data, "AEMLinearSpring", f"springs[{i}]")

    def seen(self, doc: Any, poses: dict[str, Pose]) -> dict[str, Any]:
        """The gaps, and the lengths and forces of the springs, in the poses that are shown."""
        out: dict[str, Any] = {}
        if self.pairs:
            gaps = [_gap(doc, p) for p in self.pairs]
            out["contacts"] = [{"between": list(p.names), "gap_mm": None if gap is None else round(gap, 3)} for p, gap in zip(self.pairs, gaps)]
        if self.springs:
            long = [s.length(poses) for s in self.springs]
            out["springs"] = [{"length_mm": round(v, 3), "force_n": round(s.stiffness * (v - s.free), 4) + 0.0} for s, v in zip(self.springs, long)]
        return out

    def watch(self, doc: Any, st: Any, looks: list[int], rate: int, path: list[dict[str, Pose]]) -> None:
        """Keep how long the springs get in a solved study, how close the pairs come and when they first touch. `path` are the poses at
        the start and at the frames `looks`."""
        self.last = looks[-1] / rate, path[-1]
        if (gr := self.gravity) and gr.on:
            for k, poses in zip(looks, path[1:]):
                if ta._relative_rotation(path[0][gr.on][0], poses[gr.on][0])[0] > _LEAN:
                    raise SwError(f"gravity: {gr.on} had turned at {k / rate:.3g} s, and the pull square onto {gr.ref} turns with it. Give '-y' or the like, a plane of the assembly, "
                                  "or a face of a part that does not turn.")
        for s in self.springs:
            s.lengths += [s.length(poses) for poses in path[1:]]
        if not self.pairs:
            return

        def measure(k: int, pairs: list[Pair]) -> None:
            ta._show(st, k / rate)
            for p in pairs:
                if (gap := _gap(doc, p)) is not None:
                    p.gaps[k] = gap

        # many pairs are not measured at every look but at each n-th, and where the two have moved so far since then that they could touch
        every = math.ceil(sum(len(p.parts) for p in self.pairs) * len(looks) / _MEASURED)
        apart, spans, spare = [p for p in self.pairs if p.start >= _TOUCH], [], _MEASURED
        for p in apart:
            p.room = p.start
        for i, (k, a, b) in enumerate(zip(looks, path, path[1:]), 1):
            due = []
            for p in apart:
                p.room -= max(self._nearer(q.Name2, r.Name2, a, b) for q, r in p.parts)
                if i % every == 0 or k == looks[-1]:
                    due.append(p)
                elif p.room >= _TOUCH:
                    p.clear = k
                elif spare > 0:
                    spare -= len(p.parts)
                    due.append(p)
            if due:
                measure(k, due)
            met, knocks = set(), {}
            for p in due:
                if (gap := p.gaps.get(k)) is None:
                    continue
                if gap < _TOUCH:
                    spans.append((p, p.clear, k, k))
                    met.add(id(p))
                    continue
                if gap + p.room < 2 * _TOUCH and spare > 0:  # they had the way to meet and part again since the last look, as when one knocks the other away
                    for between in range(p.clear + 1, k):
                        knocks.setdefault(between, []).append(p)
                p.room, p.clear = gap, k
            for between, some in sorted(knocks.items()):
                if some := [p for p in some if id(p) not in met]:
                    spare -= sum(len(p.parts) for p in some)
                    measure(between, some)
                    met |= {id(p) for p in some if p.gaps.get(between, _TOUCH) < _TOUCH}
            apart = [p for p in apart if id(p) not in met]
        self.blind = max(b - a for a, b in zip([0, *looks], looks)) / rate * (1 if spare > 0 else every)
        measure(looks[-1], [p for p in self.pairs if looks[-1] not in p.gaps])
        # the frame where they first touch, or come closest, is between two of those: halved until there is none in between, for all pairs at once,
        # since a frame takes longer to show than a distance to measure
        for p in apart:
            seen = sorted(p.gaps)
            i = seen.index(min(seen, key=p.gaps.__getitem__))
            spans.append((p, seen[max(0, i - 1)], seen[i], seen[min(len(seen) - 1, i + 1)]))
        while wide := [span for span in spans if max(span[2] - span[1], span[3] - span[2]) > 1]:
            spans, halves = [], {}
            for p, low, at, high in wide:
                halves.setdefault((low + at) // 2 if at - low >= high - at else (at + high) // 2, []).append((p, low, at, high))
            for k, some in sorted(halves.items()):
                measure(k, [p for p, *_ in some])
                for p, low, at, high in some:
                    gap = p.gaps.get(k, math.inf)
                    if gap < _TOUCH:
                        spans.append((p, low if k < at else at, k, k))
                    elif gap < p.gaps[at]:
                        spans.append((p, low, k, at) if k < at else (p, at, k, high))
                    else:
                        spans.append((p, k, at, high) if k < at else (p, low, at, k))
        for p in self.pairs:
            first = min((k for k, gap in p.gaps.items() if gap < _TOUCH), default=None)
            p.touched = None if first is None else first / rate
        self._through(doc, st, looks, rate, path)
        self._check(doc, st, looks[-1], rate)

    def _nearer(self, one: str, other: str, a: dict[str, Pose], b: dict[str, Pose]) -> float:
        """How far (mm) two parts can have come towards each other at most from one set of poses to the next."""
        way, turn = [], 0.0
        for name in (one, other):
            body, reach = self.reach[name]
            (rows, at), (then, to) = a[body], b[body]
            way.append([v - u for u, v in zip(at, to)])
            turn += reach * math.dist(sum(rows, []), sum(then, [])) / math.sqrt(2)  # the way of a point 1 m from the axis
        return to_mm(math.dist(*way) + turn)

    def _through(self, doc: Any, st: Any, looks: list[int], rate: int, path: list[dict[str, Pose]]) -> None:
        """See whether parts that touched go into each other on the way: a motor can push one through another, and it is out again at the end. They are
        looked at when they touch, and whenever they have moved against each other by about half the thickness of the thinner one."""

        def deep_at(k: int, p: Pair) -> float:
            ta._show(st, k / rate)
            return _depth(doc, p)

        thin = [_thickness(p) / 2 if p.touched is not None else math.inf for p in self.pairs]
        room, spare = [0.0 if v < math.inf else v for v in thin], _INSIDE
        for k, a, b in zip(looks, path, path[1:]):
            for i, p in enumerate(self.pairs):
                if room[i] == math.inf or k <= p.touched * rate or spare <= 0:
                    continue
                room[i] -= max(self._nearer(q.Name2, r.Name2, a, b) for q, r in p.parts)
                if room[i] > 0:
                    continue
                spare -= len(p.parts)
                room[i], deep = thin[i], deep_at(k, p)
                if not deep:
                    room[i] += _gap(doc, p) or 0.0
                # what lands is as deep in one frame, and what is pushed on or goes through also in the one before or after
                elif deep > _DEEP and max(deep_at(j, p) for j in (k - 1, k + 1) if j <= looks[-1]) > _DEEP:
                    p.wrong, room[i] = f"{p.names[0]} and {p.names[1]} are some {deep:.1f} mm deep in each other at {k / rate:.3g} s", math.inf

    def _check(self, doc: Any, st: Any, last: int, rate: int) -> None:
        """See whether the contacts held. The solver looks for them once a step: what goes on by its own thickness in one is through."""
        ta._show(st, last / rate)
        for p, (_, deep) in zip(self.pairs, _overlaps(doc, self.pairs)):
            if p.wrong:
                continue
            if (held := p.gaps.get(last, math.inf) < _TOUCH and last - p.touched * rate > 2) and deep > _DEEP:  # in the moment of landing they are deeper
                p.wrong = f"{p.names[0]} and {p.names[1]} are some {deep:.1f} mm deep in each other at the end"
            run = sorted(k for k in p.gaps if p.touched is None or k <= round(p.touched * rate))
            speed = max(((p.gaps[a] - p.gaps[b]) * rate / (b - a) for a, b in zip(run, run[1:])), default=0.0)  # mm/s towards each other
            step = speed / _STEPS
            if not held and step > 0.2 and p.closest < speed / rate and step > (thick := _thickness(p)) / 2:
                p.wrong = f"{p.names[0]} and {p.names[1]} met at {speed / 1000:.1f} m/s, {step:.1f} mm in a step of the solver, and one of them is only about {thick:.1f} mm thick, so it may have gone through"

    def tell(self, start: dict[str, Pose], rows: list[dict[str, Any]]) -> dict[str, Any]:
        """What the whole study shows, and how far Basic Motion can be trusted with it. `rows` are the results at the times."""
        out: dict[str, Any] = {}
        notes = []
        if gr := self.gravity:
            out["gravity"] = {"pulls": [round(v, 5) for v in gr.pulls], "strength": gr.strength}
            notes.append("A fall goes 1/2560 s ahead (0.8 % too far at 0.1 s, 0.1 % at 1 s) and a swing keeps its period within 0.3 %. There is no friction in the mates and no drag of the air.")
            t, poses = self.last
            free = to_mm(gr.strength * t * (t + 1 / _STEPS) / 2)  # as the solver counts it
            fell: list[str] = []
            past: list[str] = []  # what contacts name to stop them
            for n, (_, at) in poses.items():
                way = [to_mm(b - a) for a, b in zip(start[n][1], at)]
                if ("/" not in n or n in self.inside) and not g.belongs(n, fell) and math.dist(way, [free * v for v in gr.pulls]) < 0.01 * free:
                    (past if g.belongs(n, self.stopped) else fell).append(n)
            if fell:
                out["fell_freely"] = fell
                notes.append(f"{g.some(fell)} fell freely all the time: nothing holds or stops {'it' if len(fell) == 1 else 'them'}. Fix or mate what should stay, or give contacts with what it should land on.")
            if past:
                notes.append(f"{g.some(past)} fell freely all the time as well: what contacts name was missed or not reached in {t:g} s.")
        if self.pairs:
            told = [len(self.pairs) <= _TOLD or p.touched is not None for p in self.pairs]
            for row in rows:
                row["contacts"] = [gap for gap, keep in zip(row["contacts"], told) if keep]
            if not all(told):
                notes.append(f"{told.count(False)} more pairs of parts in contacts were not seen to touch and are left out.")
            if self.blind * _LOOKS > 1.01:
                notes.append(f"The gaps were measured every {self.blind:.2g} s: a pair that met for less than that can be missed, or be told with a later touch. "
                             "A shorter study, and contacts of only the parts that can meet, are looked at more closely.")
            out["contacts"] = [{"between": list(p.names), "start_gap_mm": round(p.start, 3), "touched_at_s": None if p.touched is None else round(p.touched, 5),
                                **({"closest_mm": round(p.closest, 3)} if p.touched is None else {})} for p, keep in zip(self.pairs, told) if keep]
            if wrong := [p.wrong for p in self.pairs if p.wrong]:
                out["contacts_warning"] = f"{'; '.join(wrong)}. Where Basic Motion does not hold parts apart, what the study shows from there on is not to be used: let them meet slower, or thicker."
            notes.append("Parts in contact stop each other to about 0.1 mm on flat faces and 0.4 mm on round ones and edges (they sink that far into each other). "
                         "One that lands loose may drift some mm and turn some degrees where it should lie still. They do not bounce, and slide with a friction that SolidWorks lets nobody set: lead a part that should slide by mates, which have none, and leave what it slides on out of contacts.")
        if self.springs:
            out["springs"] = [{"between": [e.ref for e in s.ends], "stiffness": s.stiffness, "free_length_mm": s.free, "start_mm": round(s.lengths[0], 3),
                               "shortest_mm": round(min(s.lengths), 3), "longest_mm": round(max(s.lengths), 3)} for s in self.springs]
            notes.append("force_n is positive where a spring pulls its ends together. Each stands in the study as two, which add up to it: Basic Motion holds a single one 0.7 times as stiff, "
                         "and slack within 2.5 mm of its free length. The solver damps fast swings (6 % of the travel in a second at 2 Hz, 80 % at 10 Hz); a damper cannot be given.")
            wrong = [f"springs[{i}] got {'as short as' if short else 'as long as'} {min(s.lengths) if short else max(s.lengths):.1f} mm" for i, s in enumerate(self.springs)
                     for short in (True, False) if (min(s.lengths) < _SLACK if short else max(s.lengths) > s.pushes - _SLACK)]
            said = [f"{'; '.join(wrong)}, where its force is not right any more: what the study shows from there on is not to be used."] if wrong else []
            if stiff := [f"springs[{i}] ({s.stiffness:g} N/mm, where about {float(f'{s.most:.2g}'):g} is the most)" for i, s in enumerate(self.springs) if s.stiffness > s.most]:
                said.append(f"{'; '.join(stiff)}: too stiff for the mass that moves on it. The solver goes in steps of 1/1280 s and gives such a spring a wrong force, or throws the parts "
                            "about. Give a softer one, or a mate where it would hardly give.")
            if said:
                out["springs_warning"] = " ".join(said)
        out["loads_note"] = " ".join(notes)
        if self.doubts:
            out["mass_warning"] = " ".join(self.doubts)
        return out


def loads_of(doc: Any, gravity: Any, contacts: Any, springs: Any) -> Loads | None:
    """What acts in a study besides its motors, checked against the assembly; None when nothing does."""
    return Loads(doc, gravity, contacts or [], springs or []) if gravity is not None or contacts or springs else None
