"""A tolerance stack taken from the model itself: every dimension is moved to its limits, the gap is measured after each
rebuild, and everything is put back. The numbers go to the same analysis as a formula given by hand."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import geometry as g
from . import shapes
from . import tools_assembly as ta
from . import tools_inspect as ti
from .com import SW, doc_kind, mm, rad
from .errors import SwError
from .tools_motion import by_hand, put_back, undragged

Vec = list[float]

VALUES = ("distance", "center_distance", "angle", "dx", "dy", "dz")
_MOST = 20  # dimensions in one call: each takes two rebuilds
_LIMITS = 10  # limit mates that are tried for whether the gap depends on them
_PARALLEL = 1e-6  # sine of the angle up to which two directions count as parallel or square
_BACK = 1e-6  # mm or deg: the gap has to come back this closely at the end
_REFUSED = {1: "it failed", 2: "the value is invalid, for example outside a limit mate's range", 3: "it is a driven dimension",
            4: "its model is not loaded", 5: "the feature is frozen"}

# ---------------------------------------------------------------------------------------------------- what is measured


@dataclass
class Shape:
    """One end of the gap as it is now, in mm in the document's axes: a flat face or plane, an axis or a point."""

    kind: str  # plane, axis or point
    at: Vec
    way: Vec = field(default_factory=lambda: [0.0, 0.0, 0.0])  # normal (of a face: out of the material) or direction of the axis
    radius: float = 0.0  # of a round face
    hole: bool = False


def _dot(a: Vec, b: Vec) -> float:
    return sum(x * y for x, y in zip(a, b))


def _across(a: Vec, b: Vec) -> float:
    """Sine of the angle between two directions."""
    return math.hypot(a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


class Gap:
    """The measured value with a sign: the first reading (all dimensions at nominal) says which side counts as positive, so
    a gap that closes goes on below zero, where a measured minimum distance would stay at zero or grow again."""

    def __init__(self, value: str):
        self.value = value
        self.side = 0.0  # of the first reading: +1 or -1
        self.inside: bool | None = None  # a pin in its hole
        self.note = ""

    def __call__(self, a: Shape, b: Shape) -> float:
        if self.value == "angle":
            return self._angle(a, b)
        if self.value in ("dx", "dy", "dz"):
            k = "xyz".index(self.value[1])
            return self._coordinate(b, k) - self._coordinate(a, k)
        radii = self.value == "distance"
        if b.kind == "plane" and a.kind != "plane":
            a, b = b, a
        if a.kind == "plane":
            if b.kind != "point" and (_across(a.way, b.way) if b.kind == "plane" else abs(_dot(a.way, b.way))) > _PARALLEL:
                raise SwError(f"the two are not parallel, so there is no one distance between them. Measure to a corner (vertex@x,y,z){'' if b.kind == 'plane' else ', a face'} or ask for value 'angle'.")
            off = _dot([q - p for p, q in zip(a.at, b.at)], a.way)
            if not self.side:
                self.side = -1.0 if off < -1e-9 else 1.0
                self.note = ("Positive as it is at nominal; below zero the two have passed each other." if abs(off) > 1e-9 else
                             "It is zero at nominal, and counts as positive on the side the first one faces.")
            return self.side * off - (b.radius if radii else 0.0)
        far = [q - p for p, q in zip(a.at, b.at)]
        if a.kind == "axis" and b.kind == "axis" and _across(a.way, b.way) > _PARALLEL:
            raise SwError("the two axes are not parallel, so there is no one distance between them. Measure to a corner (vertex@x,y,z) or a face.")
        if along := next((s.way for s in (a, b) if s.kind == "axis"), None):
            t = _dot(far, along)
            far = [c - t * w for c, w in zip(far, along)]
        off = math.hypot(*far)
        if not radii:
            return off
        if self.inside is None:
            self.inside = a.hole != b.hole and off < max(a.radius, b.radius)
            self.note = ("Clearance on the radius where the two are closest; below zero they overlap." + (" The axes coincide at nominal, so an offset takes clearance away "
                         "whichever way it goes." if off < 1e-6 else "")) if self.inside else "Below zero the two overlap."
        if self.inside:
            bore, pin = (a, b) if a.hole else (b, a)
            return bore.radius - pin.radius - off
        return off - a.radius - b.radius

    @staticmethod
    def _coordinate(s: Shape, k: int) -> float:
        if s.kind != "point" and (abs(s.way[k]) if s.kind == "axis" else math.sqrt(max(0.0, 1 - s.way[k] ** 2))) > _PARALLEL:
            raise SwError(f"a {'flat face or plane' if s.kind == 'plane' else 'round face or axis'} that is not square to {'XYZ'[k]} has no single {'XYZ'[k]} position. Measure to a corner (vertex@x,y,z).")
        return s.at[k]

    def _angle(self, a: Shape, b: Shape) -> float:
        if "point" in (a.kind, b.kind):
            raise SwError("a point has no direction, so there is no angle; give faces, planes, edges or axes.")
        if a.kind != b.kind:  # an axis against a plane: through zero without a fold
            lean = math.degrees(math.asin(max(-1.0, min(1.0, _dot(a.way, b.way)))))
            if not self.side and abs(lean) > 89.999:
                raise SwError("the axis is square to the flat one, and the angle between them would only fall whichever way they turn. Measure against a face along the axis.")
            self.side = self.side or (-1.0 if lean < -1e-9 else 1.0)
            return self.side * lean
        turn = math.degrees(math.atan2(_across(a.way, b.way), _dot(a.way, b.way)))
        if not self.side:
            if min(turn, 180 - turn) < 1e-3:
                raise SwError("the two are parallel, and the angle between them would only grow whichever way they turn. Measure against a face square to them.")
            self.side = -1.0 if turn > 90 else 1.0
        return turn if self.side > 0 else 180 - turn


class End:
    """An entity that is found again after every rebuild, whatever its number or place is by then."""

    def __init__(self, doc: Any, ref: str):
        self.doc, self.ref = doc, ref
        r = g.resolve(doc, ref)
        self.kind, self.obj, self.form = r.kind, r.obj, None
        owner = r.component or g.component_of(ref)
        self.component = g.find_component(doc, owner) if owner else None
        if r.kind in ("face", "edge", "vertex"):
            self.form = self._pin(r.obj)
        elif not (r.kind == "point" or r.kind == "feature" and r.obj.GetTypeName2() in ("RefPlane", "RefAxis", "RefPoint")):
            raise SwError(f"{ref}: result measures faces, straight edges, corners, planes, axes and points.")

    def _pin(self, obj: Any) -> Any:
        """The persistent reference of a face, edge or corner, in the form SolidWorks takes back."""
        import pythoncom
        from win32com.client import VARIANT

        pid = SW.cast(self.doc.Extension, "IModelDocExtension").GetPersistReference3(obj)
        if pid is not None:
            for form in (lambda: pid, lambda: VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_UI1, bytes(pid))):
                try:
                    if self._look_up(value := form()) is not None:
                        return value
                except Exception:  # noqa: BLE001 - not taken in this form
                    continue
        raise SwError(f"{self.ref}: SolidWorks gives no lasting reference to it, so it could not be found again after a rebuild. Measure to a plane, axis or reference point instead.")

    def _look_up(self, form: Any) -> Any:
        got = SW.cast(self.doc.Extension, "IModelDocExtension").GetObjectByPersistReference3(form)
        return got[0] if isinstance(got, tuple) else got

    def shape(self) -> Shape:
        obj = self.obj
        if self.form is not None:
            obj = self._look_up(self.form)
            if obj is None:
                raise SwError(f"{self.ref} is gone.")
            obj = SW.cast(obj, {"face": "IFace2", "edge": "IEdge", "vertex": "IVertex"}[self.kind])
        s = self._read(obj)
        if self.component is not None:
            at = g.Placement(self.component, assembled=True)
            s.at, s.way = at.point(s.at), at.direction(s.way)
        size = math.hypot(*s.way) or 1.0
        return Shape(s.kind, [1000.0 * v for v in s.at], [v / size for v in s.way], 1000.0 * s.radius, s.hole)

    def _read(self, obj: Any) -> Shape:
        """In m, in the coordinates of the entity's own part."""
        if self.kind == "vertex":
            return Shape("point", list(obj.GetPoint())[:3])
        if self.kind == "point":  # the origin
            return Shape("point", [0.0, 0.0, 0.0])
        if self.kind == "edge":
            curve = SW.cast(obj.GetCurve(), "ICurve")
            if curve.IsLine():
                p = list(curve.LineParams)
                return Shape("axis", p[:3], p[3:6])
            raise SwError(f"{self.ref} is a curved edge; use the face it belongs to, or a straight edge or corner.")
        if self.kind == "face":
            surf = SW.cast(obj.GetSurface(), "ISurface")
            if surf.IsPlane():
                return Shape("plane", list(surf.PlaneParams)[3:6], list(obj.Normal)[:3])
            hole = bool(obj.FaceInSurfaceSense())
            if surf.IsCylinder():
                p = list(surf.CylinderParams)
                return Shape("axis", p[:3], p[3:6], p[6], hole)
            if surf.IsSphere():
                p = list(surf.SphereParams)
                return Shape("point", p[:3], radius=p[3], hole=hole)
            raise SwError(f"{self.ref}: result takes flat, cylindrical and spherical faces, whose place and size are known exactly. Use an axis, plane, edge or corner of this one.")
        what, data = obj.GetTypeName2(), obj.GetSpecificFeature2()
        if what == "RefPlane":
            m = list(SW.cast(SW.cast(data, "IRefPlane").Transform, "IMathTransform").ArrayData)
            return Shape("plane", m[9:12], m[6:9])
        if what == "RefAxis":
            p = list(SW.cast(data, "IRefAxis").GetRefAxisParams())
            return Shape("axis", p[:3], [b - a for a, b in zip(p[:3], p[3:6])])
        return Shape("point", list(SW.cast(SW.cast(data, "IRefPoint").GetRefPoint(), "IMathPoint").ArrayData)[:3])


# ---------------------------------------------------------------------------------------------------- what is varied


class Dial:
    """A dimension of the model that is moved within its tolerance. Offsets are from nominal, in mm or degrees."""

    def __init__(self, doc: Any, spec: dict[str, Any], where: str):
        C = SW.C
        self.name = str(spec["dimension"])
        self.doc, self.configuration, self.alike = doc, None, []
        self.dim = self._find(doc, where)
        if self.dim.DrivenState == C.swDimensionDriven:
            if by := ta.equation_of(self.doc, self.name):
                raise SwError(f"{where}: an equation sets {self.name} ({by}). Give the dimensions in it instead, or its limits as a nominal contributor.")
            raise SwError(f"{where}: {self.name} is a driven dimension; it shows a result. Give the dimensions that drive it.")
        given = bool(ti._STACK_LIMITS & set(spec))
        _, plus, minus, self.unit = ti._toleranced(self.dim, self.name, not given)
        if self.unit == "count":
            raise SwError(f"{where}: {self.name} is a count, which has no tolerance; leave it out.")
        ti.check_unit(spec, self.name, self.unit, where)
        if given:
            plus, minus = ti._given_limits(spec, where)
        if plus < -minus:
            raise SwError(f"{where}: the upper limit (plus {plus:g}) is below the lower one (minus {minus:g}).")
        self.plus, self.minus = plus, minus
        self.source = "given" if given else "model"
        self.distribution = str(spec.get("distribution", "normal")).lower()
        self.label = str(spec.get("name") or self.name)
        self.raw = ti._value_in(self.dim, self.configuration)
        if self.raw is None:
            raise SwError(f"{where}: SolidWorks does not say what {self.name} is in this configuration.")
        self.wanted = self.raw
        self.nominal = math.degrees(self.raw) if self.unit == "deg" else 1000.0 * self.raw
        self.mate = self._angle_mate()
        low, high = (self.nominal + o for o in self.limits)
        if self.mate == "limit" and (passed := next((c for c in (0, 360) if low < c - 1e-9 and high > c + 1e-9), None)) is not None:
            raise SwError(f"{where}: {self.name} is the value of a limit angle and passes {passed} deg on its way from {round(low, 6):g} to {round(high, 6):g}. SolidWorks opens such a mate to the same side "
                          "before and after that, so the gap would be wrong. Put an angle mate in its place, which goes past that (suppress this one with feature_action, add_mate type='angle'), and vary that.")

    def _find(self, doc: Any, where: str) -> Any:
        parts = self.name.split("@")
        if doc_kind(doc) == "assembly" and len(parts) >= 3:
            owner = "@".join(parts[2:])
            if any(owner in (c.Name2, c.Name2.split("/")[-1]) for c in g.components(doc)):
                return self._of_component(doc, g.find_component(doc, owner), parts[0], parts[1], where)
            if owner.lower().endswith(".part"):
                raise SwError(f"{where}: name the component whose part it is, e.g. '{parts[0]}@{parts[1]}@{owner[:-5]}-1'.")
        dim = doc.Parameter(self.name)
        if dim is None:
            of = " In an assembly a dimension of a part is named with its component, e.g. 'D1@Sketch1@Bracket-1'." if doc_kind(doc) == "assembly" else ""
            raise SwError(f"{where}: no dimension '{self.name}' in {doc.GetTitle()} (names as in the dimensions tool).{of}")
        return SW.cast(dim, "IDimension")

    def _of_component(self, doc: Any, comp: Any, dim: str, feature: str, where: str) -> Any:
        if g.is_suppressed(comp):
            raise SwError(f"{where}: {comp.Name2} is suppressed.")
        model = SW.cast(comp.GetModelDoc2(), "IModelDoc2")
        if model is None:
            raise SwError(f"{where}: {comp.Name2} is lightweight, so its dimensions are not loaded. Load it with edit_component(components=['{comp.Name2}'], action='resolve').")
        self.doc, self.configuration = model, comp.ReferencedConfiguration
        same = (comp.GetPathName(), comp.ReferencedConfiguration)
        self.alike = [c.Name2 for c in g.components(doc) if not g.is_suppressed(c) and (c.GetPathName(), c.ReferencedConfiguration) == same]
        f = SW.cast(comp.FeatureByName(feature), "IFeature")
        found = f.Parameter(dim) if f is not None else None
        if found is None:
            found = model.Parameter(f"{dim}@{feature}")
        if found is None:
            raise SwError(f"{where}: {comp.Name2} has no dimension '{dim}@{feature}' (dimensions lists them with the part open).")
        return SW.cast(found, "IDimension")

    def _angle_mate(self) -> str:
        """'angle' or 'limit' for the value of such a mate, else ''."""
        f = g.feature_by_name(self.doc, self.dim.FullName.split("@")[1]) if self.unit == "deg" and self.configuration is None and doc_kind(self.doc) == "assembly" else None
        mate = SW.try_cast(f.GetSpecificFeature2(), "IMate2") if f is not None else None
        return "" if mate is None or mate.Type != SW.C.swMateANGLE else "limit" if "Limit" in f.GetTypeName2() else "angle"

    @property
    def limits(self) -> tuple[float, float]:
        return -self.minus, self.plus

    @property
    def steps(self) -> tuple[float, float]:
        """The two places to look at: the limits, or half way where a limit is nominal itself (a limit mate that stands at one
        end of its range takes nothing beyond it)."""
        lo, hi = self.limits
        return (lo if abs(lo) > 1e-12 else hi / 2), (hi if abs(hi) > 1e-12 else lo / 2)

    def put(self, offset: float) -> None:
        C = SW.C
        value = self.raw + (rad(offset) if self.unit == "deg" else mm(offset)) if offset else self.raw
        if offset and self.mate == "angle":  # it takes 0 to 360 deg only
            value %= math.tau
        if value == self.wanted:
            return
        which = (C.swSetValue_InThisConfiguration, None) if self.configuration is None else (C.swSetValue_InSpecificConfigurations, ti._name_array([self.configuration]))
        self.wanted = value  # before it is set: what fails half way is put back as well
        code = self.dim.SetSystemValue3(value, *which)
        if code not in (0, None):
            raise SwError(f"SolidWorks does not take it: {_REFUSED.get(code, f'code {code}')}.")

    def off(self) -> bool:
        """Whether the model has another value than the one that was set."""
        return abs((ti._value_in(self.dim, self.configuration) or 0.0) - self.wanted) > 1e-10


def dials(doc: Any, contributors: list[dict[str, Any]]) -> list[Dial]:
    """The dimensions among the contributors, all checked before anything is touched."""
    out: list[Dial] = []
    seen: dict[tuple, str] = {}
    for i, spec in enumerate(contributors):
        if "dimension" not in spec:
            continue
        where = f"contributors[{i}]"
        if extra := sorted({"direction", "angle", "sensitivity"} & set(spec)):
            raise SwError(f"{where}: with result the model itself says how {spec['dimension']} counts; leave {' and '.join(extra)} out.")
        d = Dial(doc, spec, where)
        key = (d.dim.FullName, d.configuration)
        if key in seen:
            raise SwError(f"{where}: {d.name} is the same dimension as {seen[key]}; give it once (all instances of a part move together).")
        seen[key] = d.name
        out.append(d)
    if not out:
        raise SwError("result varies dimensions of the model, and contributors names none. Add {dimension: 'D1@Sketch1'} (in an assembly 'D1@Sketch1@Bracket-1').")
    if len(out) > _MOST:
        raise SwError(f"{len(out)} dimensions would take {2 * len(out) + 4} rebuilds; one call varies up to {_MOST}. Leave out those that hardly count.")
    if bare := [d.name for d in out if d.plus == -d.minus]:
        raise SwError(f"No tolerance on {', '.join(bare)}. Give plus and minus here, put the tolerance on the dimension (set_dimensions, tolerances), or leave it out: it then counts as exact.")
    return out


# ---------------------------------------------------------------------------------------------------- the trial


class Trial:
    """The model with its dimensions moved about; `restore` puts it back.

    A dimension can also take along a component that the mates leave some freedom, and as the place it is taken to satisfies
    them as well, it can stay there when the dimension goes back."""

    def __init__(self, doc: Any, varied: list[Dial], measure: Callable[[], float]):
        self.doc, self.varied, self.measure = doc, varied, measure
        self.docs = {m.GetTitle(): m for m in [doc, *(d.doc for d in varied)]}
        self.errors = self._errors()
        self.seen: dict[tuple[float, ...], float] = {}
        self.rebuilds, self.base = 0, None
        self.comps = {c.Name2: c for c in g.components(doc) if not g.is_suppressed(c)} if doc_kind(doc) == "assembly" else {}
        self.home: dict[str, tuple[list[Vec], Vec]] = {}  # where they are with every dimension at nominal
        self.pushed: list[str] = []  # those that were pushed along and took the gap with them

    def _errors(self) -> set[tuple[str, str]]:
        return {(e["feature"], str(e["rebuild"])) for m in self.docs.values() for e in ti.rebuild_errors(m)}

    def _rebuild(self) -> None:
        SW.rebuild(self.doc)
        self.rebuilds += 1

    def read(self, offsets: dict[int, float]) -> float:
        """The gap with some dimensions (by their place in `varied`) off nominal, the others at nominal."""
        key = tuple(offsets.get(k, 0.0) for k in range(len(self.varied)))
        if key in self.seen:
            return self.seen[key]
        said = " and ".join(f"{d.name} = {round(d.nominal + o, 6):g}" for d, o in zip(self.varied, key) if o) or "every dimension at nominal"
        try:
            for d, o in zip(self.varied, key):
                d.put(o)
            self._rebuild()
            if other := [d.name for d in self.varied if d.off()]:
                raise SwError(f"after the rebuild {', '.join(other)} had another value than the one set: an equation, a design table or a link drives it. Give what drives it, or its limits as a nominal contributor.")
            if new := self._errors() - self.errors:
                raise SwError(f"the model does not rebuild ({'; '.join(f'{f}: {e}' for f, e in sorted(new))}).")
            self.seen[key] = self.measure()
        except SwError as e:
            raise SwError(f"With {said}: {e}") from None
        if not any(key):  # and not before this rebuild: one that was pending can have moved something
            self.base, self.home = self.seen[key], self._places()
        return self.seen[key]

    def _places(self) -> dict[str, tuple[list[Vec], Vec]]:
        """Where the mates hold each component, also while an exploded view is shown."""
        return {n: ((p := g.Placement(c, assembled=True)).R, p.T) for n, c in self.comps.items()}

    def _away(self) -> list[str]:
        """The components that are not where they were at nominal."""
        now = self._places() if self.home else {}
        return [n for n, (rows, at) in now.items() if any(math.dist(u, v) > 1e-6 for u, v in zip([*rows, at], [*self.home[n][0], self.home[n][1]]))]

    def restore(self) -> tuple[str, list[str]]:
        """Every dimension back at its value and every component at its place, checked on the model. What is wrong with the
        dimensions and the gap is returned in words, then the components that did not go back."""
        wrong: list[str] = []
        away: list[str] = []
        for d in self.varied:
            try:
                d.put(0.0)
            except Exception as e:  # noqa: BLE001 - go on with the others
                wrong.append(f"{d.name} (was {d.nominal:g}): {e}")
        try:
            self._rebuild()
            wrong += [f"{d.name} is not at {d.nominal:g}" for d in self.varied if d.off()]
            if new := self._errors() - self.errors:
                wrong.append(f"rebuild errors that were not there before: {', '.join(sorted(f for f, _ in new))}")
            now = self.measure() if self.base is not None else 0.0
            if away := self._away():
                if abs(now - self.base) > _BACK:
                    self.pushed = away
                with ta._collapsed(self.doc):  # what is set is the place where a component is shown
                    put_back(self.doc, self.comps, self.home)
                self.rebuilds, away, now = self.rebuilds + 1, self._away(), self.measure()
            if self.base is not None and not away and abs(now - self.base) > _BACK:
                wrong.append(f"the gap is {now:.6f} and was {self.base:.6f}")
        except Exception as e:  # noqa: BLE001
            wrong.append(str(e))
        return "; ".join(wrong), away


@dataclass
class Bend:
    """The gap against the offset of one dimension: a * offset + b * offset**2 more than at nominal."""

    a: float
    b: float

    def at(self, o: float) -> float:
        return self.a * o + self.b * o * o

    def extreme(self, limits: tuple[float, float], sign: float) -> float:
        """The offset within the limits that makes it largest (sign 1) or smallest (-1)."""
        spots = [*limits]
        if self.b and limits[0] < (top := -self.a / (2 * self.b)) < limits[1]:
            spots.append(top)
        return max(spots, key=lambda o: sign * self.at(o))


def bend(base: float, one: tuple[float, float], two: tuple[float, float]) -> Bend:
    """The parabola through nominal and two readings (offset, gap)."""
    (o1, f1), (o2, f2) = one, two
    s1, s2 = (f1 - base) / o1, (f2 - base) / o2
    b = (s1 - s2) / (o1 - o2)
    return Bend(s1 - b * o1, b)


def analyse(trial: Trial, others: list[tuple[float, float, float, float, str]], limits: tuple[float, float] | None, samples: int) -> dict[str, Any]:
    """Move the dimensions of `trial` one after another, then both worst corners at once. `others` are contributors that are
    not in the model: (nominal, plus, minus, sensitivity, distribution). The model is not put back here."""
    varied = trial.varied
    base = trial.read({})
    bends = [bend(base, *((o, trial.read({k: o})) for o in d.steps)) for k, d in enumerate(varied)]
    names = [f"d{k}" for k in range(len(varied))]
    more = [f"c{k}" for k in range(len(others))]
    text = " + ".join([repr(base + sum(n * s for n, _, _, s, _ in others)), *(f"({b.a!r}) * {n} + ({b.b!r}) * {n} ** 2" for n, b in zip(names, bends)),
                       *(f"({s!r}) * {n}" for n, (_, _, _, s, _) in zip(more, others))])
    stack = {n: (0.0, d.plus, d.minus, d.distribution) for n, d in zip(names, varied)} | {n: (0.0, p, m, dist) for n, (_, p, m, _, dist) in zip(more, others)}
    found = shapes.formula_stack(text, stack, samples, 1, limits)
    corners = []
    for sign in (-1.0, 1.0):
        spot = {k: o for k, (d, b) in enumerate(zip(varied, bends)) if (o := b.extreme(d.limits, sign))}
        corners.append(trial.read(spot) + sum(n * s + max(sign * s * p, -sign * s * m) * sign for n, p, m, s, _ in others))
    return {**found, "bends": bends, "corners": corners, "names": names, "more": more}


def _both_sides(row: dict[str, Any]) -> bool:
    """Whether the range of a limit angle lies on both sides of 0 deg, which its value does not take it past."""
    return row["unit"] == "deg" and row["minimum"] < 0 < row["maximum"]


def _limit_mates(trial: Trial) -> tuple[list[tuple[dict[str, Any], Dial | None, str]], list[str]]:
    """The limit mates of the assembly that no contributor names, as they stand with every dimension at nominal: the row of
    list_mates, its value as something to move, or why it is none. Then the names of those inside flexible sub-assemblies."""
    if not trial.comps:
        return [], []
    trial.read({})
    named = {"@".join(d.dim.FullName.split("@")[:2]) for d in trial.varied if d.configuration is None}
    out: list[tuple[dict[str, Any], Dial | None, str]] = []
    for r in (ta._mate_row(f)[0] for f in g.mates(trial.doc) if "Limit" in f.GetTypeName2() and not f.IsSuppressed()):
        if "minimum" not in r or r["dimension"] in named:
            continue
        down, up = r["minimum"] - r["value"], r["maximum"] - r["value"]
        if _both_sides(r):
            down, up = (max(down, -r["value"]), up) if r["value"] >= 0 else (down, min(up, -r["value"]))
        try:
            out.append((r, Dial(trial.doc, {"dimension": r["dimension"], "lower": down, "upper": up}, r["name"]), ""))
        except SwError as e:
            out.append((r, None, str(e)))
    return out, [n for n in undragged(trial.doc)[1] if "/" in n]


def _plays(trial: Trial, mates: list[tuple[dict[str, Any], Dial | None, str]], inside: list[str]) -> list[str]:
    """The limit mates that the gap depends on, in words. SolidWorks solves one as a mate of the value it has, at every rebuild, so
    the stack knows nothing of its range: whether the gap would follow is seen by moving that value a little within it."""
    out, held = [], []
    varied, seen = trial.varied, dict(trial.seen)
    for r, dial, why in mates[:_LIMITS]:
        if dial is None:
            out.append(f"Whether the gap depends on the limit mate {r['name']} could not be tried: {why}")
            continue
        down, up = dial.limits
        step = min(1.0, up / 2) if up > -down else max(-1.0, down / 2)
        if abs(step) < 1e-4:
            continue
        trial.varied = [*varied, dial]
        try:
            follows = abs(trial.read({len(varied): step}) - trial.base) > 1e-5
        except SwError:
            follows = False
            if len(mates) + len(inside) > 1 or not dial.off():  # the only one goes back to its value when mates without play hold its parts
                held.append(r["name"])
        trial.seen = dict(seen)  # the next one is tried in the place of this one
        try:
            dial.put(0.0)
        except SwError:
            varied = trial.varied  # restore() says that it is not back
        if follows:
            out.append(f"The gap also depends on where {' and '.join(r['components'])} stand within the limit mate {r['name']} ({r['minimum']:g} to {r['maximum']:g} {r['unit']}): SolidWorks keeps it "
                       f"at its present value, {r['value']:g}, and so does this stack. "
                       + ("SolidWorks does not take that value past 0 deg: to count the play, put an angle mate in its place (suppress this one) and give that as a contributor, with lower and upper to "
                          "the ends of the range." if _both_sides(r) else
                          f"To count that play add the contributor {{dimension: '{r['dimension']}', lower: {round(down, 4) + 0.0:g}, upper: {round(up, 4) + 0.0:g}}}."))
    trial.varied = varied
    if held:
        out.append(f"{g.some(held)} could not be moved within {'its' if len(held) == 1 else 'their'} range (other mates hold the parts, or something else sets the value): if a part can move there, "
                   "that play is not counted.")
    if len(mates) > _LIMITS:
        out.append(f"Only {_LIMITS} of the {len(mates)} limit mates were tried for whether the gap depends on them.")
    if inside:
        out.append(f"Limit mates inside flexible sub-assemblies are not tried: {g.some(inside)}. If the gap depends on one, its play is not counted.")
    return out


def _not_back(names: list[str], poses: dict[str, tuple[list[Vec], Vec]]) -> str:
    return f"{g.some(names)} did not go back to where {'it' if len(names) == 1 else 'they'} stood. {by_hand(names, poses)}"


def stack(doc: Any, contributors: list[dict[str, Any]], given: Callable[[int, dict[str, Any], str], tuple[dict[str, Any], tuple]], result: dict[str, Any],
          limits: tuple[float, float] | None, samples: int) -> dict[str, Any]:
    """tolerance_stack(result=...). `given` reads a contributor that is no dimension of the model, for a result in a unit: its
    row of the answer, and nominal, plus, minus and sensitivity."""
    if extra := sorted(set(result) - {"between", "value"}):
        raise SwError(f"result has no {', '.join(extra)}; it takes between (two references) and value ({', '.join(VALUES)}).")
    refs, value = result.get("between"), str(result.get("value") or "distance").lower()
    if not (isinstance(refs, (list, tuple)) and len(refs) == 2 and all(isinstance(r, str) for r in refs)):
        raise SwError("result needs between: the two references whose gap is meant, e.g. ['face@0,0,10', 'face:Lid-1/3'].")
    if value not in VALUES:
        raise SwError(f"result: value must be one of {', '.join(VALUES)}.")
    if doc_kind(doc) == "drawing":
        raise SwError("result rebuilds the model, so the part or assembly itself has to be active, not its drawing (activate_document).")
    if doc.SketchManager.ActiveSketch is not None:
        raise SwError("A sketch is open; close it with finish_sketch first: the model has to rebuild.")
    varied = dials(doc, contributors)
    unit = "deg" if value == "angle" else "mm"
    rows, others = [], []
    for i, spec in enumerate(contributors):
        if "dimension" not in spec:
            row, (nominal, plus, minus, sens) = given(i, spec, unit)
            rows.append({**row, "source": "given"})
            others.append((nominal, plus, minus, sens, str(spec.get("distribution", "normal")).lower()))
        else:
            rows.append(None)
    ends = [End(doc, r) for r in refs]
    gap = Gap(value)
    began = time.monotonic()
    trial = Trial(doc, varied, lambda: gap(*(e.shape() for e in ends)))
    repair = "Set it right with set_dimensions" + ("." if doc_kind(doc) == "assembly" else ", or undo.")  # in an assembly SolidWorks keeps no step for it
    try:
        tries = _limit_mates(trial)  # before anything moves: the value of one can follow the parts
        found = analyse(trial, others, limits, samples)
        plays = _plays(trial, *tries)
    except BaseException as e:
        left, away = trial.restore()
        lost = f" {_not_back(away, trial.home)}" if away else ""
        if left:
            raise SwError(f"{e} The model could not be put back completely: {left}. {repair}{lost}") from e
        if isinstance(e, SwError):
            raise SwError(f"{e} Every dimension is back at its value.{lost}") from None
        raise
    left, away = trial.restore()
    lost = f" {_not_back(away, trial.home)}" if away else ""
    if left:
        raise SwError(f"The stack was measured, but the model could not be put back completely: {left}. {repair}{lost}")
    if trial.pushed:
        raise SwError(f"The gap depends on where {g.some(trial.pushed)} stands, and the mates leave that open: moved to its limits a dimension took it along, and it stayed there, so there "
                      f"is no one result. Hold it with a mate where you mean it to be, and measure again. Every dimension is back at its value.{lost}")
    return _report(rows, varied, found, limits, {"between": list(refs), "value": value, "unit": unit}, gap,
                   {"rebuilds": trial.rebuilds, "seconds": round(time.monotonic() - began, 1), "restored": not away}, plays + ([lost.strip()] if away else []))


def _report(rows: list[Any], varied: list[Dial], found: dict[str, Any], limits: tuple[float, float] | None, what: dict[str, Any], gap: Gap, work: dict[str, Any],
            warnings: list[str]) -> dict[str, Any]:
    def band(v: Any) -> list[float]:
        return [round(x, 4) + 0.0 for x in v]

    moved, still = iter(zip(varied, found["names"], found["bends"])), iter(found["more"])
    shares = {}
    total = found["rss"][1] - found["rss"][0]
    for i, row in enumerate(rows):
        if row is None:
            d, n, b = next(moved)
            row = rows[i] = {"name": d.label, "nominal": round(d.nominal, 4), "plus": round(d.plus, 4), "minus": round(d.minus, 4)}
            if d.label != d.name:
                row["dimension"] = d.name
            if d.plus < 0 or d.minus < 0:
                row["lower"], row["upper"] = -row["minus"], row["plus"]
            if d.unit != "mm" or what["unit"] != "mm":
                row["unit"] = d.unit
            row |= {"source": d.source, "sensitivity": round(found["sensitivity"][n], 6)}
            if abs(b.b) * max(abs(v) for v in d.limits) ** 2 > 5e-5:
                row["curvature"] = round(2 * b.b, 6)
            if len(d.alike) > 1:
                warnings.append(f"{', '.join(d.alike)} are the same part, so they moved together; real parts differ from one another, and this counts them as all alike.")
            half = (d.plus + d.minus) / 2
        else:
            n = next(still)
            half = (row["plus"] + row["minus"]) / 2
        shares[i] = (2 * found["sensitivity"][n] * half) ** 2
    if total > 0:
        for i, s in shares.items():
            rows[i]["share_rss"] = round(s / total**2, 3)
    worst, corners = found["worst_case"], found["corners"]
    out: dict[str, Any] = {"result": what, "contributors": rows, "nominal": round(found["nominal"], 4) + 0.0, "mean": round(found["mean"], 4) + 0.0,
                           "worst_case": band(worst), "worst_case_measured": band(corners), "rss": band(found["rss"]),
                           "monte_carlo": {k: (round(v, 6) if isinstance(v, float) else v) for k, v in found["monte_carlo"].items()}, **work}
    apart = max(abs(a - b) for a, b in zip(worst, corners))
    if apart > 0.01 * (worst[1] - worst[0]) and apart > 1e-6:
        warnings.append(f"The two worst corners, with every dimension at its limit at once, measure up to {apart:.4g} {what['unit']} away from what the single "
                        "movements add up to: the dimensions act on each other. Go by the wider of worst_case and worst_case_measured; rss and monte_carlo are estimates.")
    if found["nonlinear"]:
        out["worst_case_linear"] = band(found["worst_case_linear"])
        warnings.append("The result bends within the tolerances, so sensitivity and rss are rough estimates: rely on worst_case, worst_case_measured and monte_carlo.")
    if found["nominal"] < 0 and what["value"] == "distance":
        warnings.append("The gap is below zero at nominal: the two overlap there, or the wrong side of a round face is meant (value 'center_distance' leaves the radii out).")
    if warnings:
        out["warning"] = " ".join(dict.fromkeys(warnings))
    out["note"] = (f"{gap.note} " if gap.note else "") + ("Sensitivities are local: measured between the limits of each dimension with the others at nominal. Faces are taken as perfect; add "
                                                          "form and position errors, and play between parts, as contributors of their own.")
    if limits:
        low, high = min(worst[0], corners[0]), max(worst[1], corners[1])
        rss_ok = shapes.within(found["rss"], limits)
        if found["nonlinear"]:
            rss_ok = rss_ok and shapes.within((found["monte_carlo"]["p00135"], found["monte_carlo"]["p99865"]), limits)
        out["worst_case_ok"], out["rss_ok"] = shapes.within((low, high), limits), rss_ok
    return out
