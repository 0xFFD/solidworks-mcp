"""Hand calculations for joints in plain Python, for joint_check: lugs, bolt groups, preloaded bolts and fillet welds (mm, N, MPa).

Nothing here talks to SolidWorks, so it is unit tested directly. Every function names its source, takes limit loads and the factors
to put on them, and gives margins of safety as allowable / (factors x limit load) - 1. Strengths always come from the caller.
"""

from __future__ import annotations

import math
from collections.abc import Callable

from .errors import SwError

Vec = list[float]


def _dot(a: Vec, b: Vec) -> float:
    return sum(x * y for x, y in zip(a, b))


def _cross(a: Vec, b: Vec) -> Vec:
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _plus(a: Vec, b: Vec, f: float = 1.0) -> Vec:
    return [x + f * y for x, y in zip(a, b)]


def spread(parts: list[tuple[float, Vec, Vec]], normal: Vec, force: Vec, at: Vec, moment: Vec, what: str) -> tuple[Vec, dict, Callable[[Vec], Vec]]:
    """How a force at a point and a moment spread over the fasteners or welds in a plane, by the elastic method: each carries an equal
    part of the force, and a part of the moment about the centroid in proportion to its distance from there (Shigley's Mechanical
    Engineering Design, 10th ed., 8-12 and 9-2; AISC Steel Construction Manual, parts 7 and 8, elastic method).

    `parts` are (size, centre, half length): one for a fastener, the length of a straight piece of weld and the vector from
    its centre to its end. Returns the centroid, {"polar": second moment about it} and a function that gives the force at a point on one
    unit of size, whose part along the normal is tension when positive. Out of the plane this neglects that the plates press on each other, which is safe for the
    fasteners' tension; prying is not in it."""
    size = sum(w for w, _, _ in parts)
    centre = [sum(w * c[k] for w, c, _ in parts) / size for k in range(3)]
    flat = lambda v: _plus(v, normal, -_dot(v, normal))  # noqa: E731
    helper = [1.0, 0.0, 0.0] if abs(normal[0]) < 0.9 else [0.0, 1.0, 0.0]
    u = flat(helper)
    u = [c / math.hypot(*u) for c in u]
    v = _cross(normal, u)
    uu = vv = uv = 0.0
    for w, c, h in parts:  # a straight line of length 2 h has w h^2 / 3 about its centre
        r = _plus(c, centre, -1.0)
        for a, share in ((r, w), (h, w / 3)):
            p, q = _dot(a, u), _dot(a, v)
            uu, vv, uv = uu + share * p * p, vv + share * q * q, uv + share * p * q
    polar = uu + vv
    turn = _plus(moment, _cross(_plus(at, centre, -1.0), force))
    about = _dot(turn, normal)
    tip = flat(turn)
    scale = max(math.hypot(*force) * max([math.hypot(*_plus(at, centre, -1.0)), 1.0]), math.hypot(*moment), 1e-9)
    if abs(about) > 1e-6 * scale and polar < 1e-9:
        raise SwError(f"A single {what} cannot hold the moment of {about:.4g} N mm about its axis.")
    # tension g . r with the sum of r x n (g . r) equal to the moment in the plane, so S g = n x moment
    want = _cross(normal, tip)
    b = (_dot(want, u), _dot(want, v))
    det = uu * vv - uv * uv
    if math.hypot(*tip) <= 1e-6 * scale:
        gu = gv = 0.0
    elif det > 1e-9 * polar * polar:
        gu, gv = (vv * b[0] - uv * b[1]) / det, (uu * b[1] - uv * b[0]) / det
    else:  # in one line: only a moment that tips the line itself can be held
        along = (uu, uv) if uu >= vv else (uv, vv)
        n = math.hypot(*along)
        if n == 0 or abs(b[0] * along[1] - b[1] * along[0]) > 1e-6 * scale * n:
            raise SwError(f"The {what}s lie in one line, which cannot hold the moment of {math.hypot(*tip):.4g} N mm that tips the part over it. Put the {what}s in two rows.")
        e = (along[0] / n, along[1] / n)
        g = (b[0] * e[0] + b[1] * e[1]) / polar
        gu, gv = g * e[0], g * e[1]

    def load(p: Vec) -> Vec:
        r = flat(_plus(p, centre, -1.0))
        out = [f / size + (about / polar * c if polar else 0.0) for f, c in zip(force, _cross(normal, r))]
        return _plus(out, normal, gu * _dot(r, u) + gv * _dot(r, v))

    return centre, {"polar": polar}, load


def _load_factor(uses: Callable[[float], float]) -> float:
    """How far the factored load can still grow until `uses` (1 = all of the strength) is reached."""
    if uses(1e9) < 1:
        return math.inf
    lo, hi = 0.0, 1.0
    while uses(hi) < 1:
        lo, hi = hi, hi * 2
    for _ in range(100):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if uses(mid) < 1 else (lo, mid)
    return lo


def combined(shear: float, tension: float, threads_in_shear: bool) -> float:
    """Margin of a bolt whose ultimate loads take these parts of its shear and tension strength: NASA-STD-5020B, eq. 20 (body
    in the shear plane: shear^2.5 + tension^1.5 <= 1) and eq. 22 (threads there: shear^1.2 + tension^2 <= 1), without bolt bending."""
    a, b = (1.2, 2.0) if threads_in_shear else (2.5, 1.5)
    if shear <= 0 and tension <= 0:
        return math.inf
    return _load_factor(lambda f: (f * shear) ** a + (f * max(0.0, tension)) ** b) - 1


def bolt_group(points: list[Vec], normal: Vec, force: Vec, at: Vec, moment: Vec, factor: float, shear_strength: float | None = None,
               tension_strength: float | None = None, threads_in_shear: bool = True, bearing: tuple[float, float, float | None] | None = None,
               either_side: bool = False) -> dict:
    """Loads on the bolts of a pattern (elastic method, see `spread`) and their margins; strengths in N for one bolt, `bearing` =
    (bolt diameter, plate thickness, bearing strength). Bearing stress is the load over diameter x thickness. With `either_side` a push
    counts as tension, for when it is not known on which side of the plane the base is."""
    centre, sizes, load = spread([(1.0, p, [0.0, 0.0, 0.0]) for p in points], normal, force, at, moment, "bolt")
    rows = []
    for p in points:
        f = load(p)
        tension = _dot(f, normal)
        rows.append({"at": p, "shear": math.hypot(*_plus(f, normal, -tension)), "tension": abs(tension) if either_side else tension})
    out: dict = {"centroid": centre, "polar": sizes["polar"], "bolts": rows, "shear": max(r["shear"] for r in rows), "tension": max(0.0, max(r["tension"] for r in rows)), "margins": {}}
    margins = out["margins"]
    if shear_strength:
        margins["shear"] = shear_strength / (factor * out["shear"]) - 1 if out["shear"] > 0 else math.inf
    if tension_strength:
        margins["tension"] = tension_strength / (factor * out["tension"]) - 1 if out["tension"] > 0 else math.inf
    if shear_strength and tension_strength:
        margins["shear and tension"] = min(combined(factor * r["shear"] / shear_strength, factor * r["tension"] / tension_strength, threads_in_shear) for r in rows)
    if bearing:
        d, t, strength = bearing
        out["bearing"] = out["shear"] / (d * t)
        if strength:
            margins["bearing"] = strength / (factor * out["bearing"]) - 1 if out["shear"] > 0 else math.inf
    return out


def weld_group(segments: list[tuple[Vec, Vec]], normal: Vec, leg: float, force: Vec, at: Vec, moment: Vec, factor: float, strength: float | None = None) -> dict:
    """Fillet welds treated as lines (elastic vector method: Shigley 9-1 and 9-2; Blodgett, Design of Welded Structures, 7.4): the force
    on each mm of weld at both ends of every piece, where it is highest, and the stress on the throat, 0.7071 x leg, as if all of it
    were shear there. `strength` is the shear strength of the weld metal on the throat (MPa)."""
    parts = []
    for a, b in segments:
        size = math.dist(a, b)
        if size <= 0:
            raise SwError("A weld segment has no length.")
        parts.append((size, [(p + q) / 2 for p, q in zip(a, b)], [(q - p) / 2 for p, q in zip(a, b)]))
    centre, sizes, load = spread(parts, normal, force, at, moment, "weld")
    line, where = max((math.hypot(*load(p)), p) for s in segments for p in s)
    throat = math.sqrt(0.5) * leg
    out = {"centroid": centre, "length": sum(w for w, _, _ in parts), "polar": sizes["polar"], "line_load": line, "where": where, "throat": throat, "throat_stress": line / throat,
           "leg_stress": line / leg, "margins": {}}
    if strength:
        out["margins"]["weld throat"] = strength / (factor * out["throat_stress"]) - 1 if line > 0 else math.inf
    return out


def circle(centre: Vec, u: Vec, v: Vec, diameter: float, pieces: int = 72) -> list[tuple[Vec, Vec]]:
    """A round weld as straight pieces with the same total length."""
    r = diameter / 2 * (math.pi / pieces) / math.sin(math.pi / pieces)
    pts = [[c + r * (math.cos(a) * p + math.sin(a) * q) for c, p, q in zip(centre, u, v)] for a in (2 * math.pi * k / pieces for k in range(pieces))]
    return list(zip(pts, pts[1:] + pts[:1]))


def bolted_joint(preload: float, scatter: float, tolerance: float, relaxation: float, tension: float, shear: float, share: float, ultimate_factor: float, yield_factor: float,
                 separation_factor: float, tension_strength: float | None = None, yield_load: float | None = None, shear_strength: float | None = None,
                 threads_in_shear: bool = True) -> dict:
    """A preloaded bolt after NASA-STD-5020B, section 4.4, with its equation numbers: `preload` is the nominal one, `scatter` its
    variation (0.25 lubricated, 0.35 dry), `tolerance` that of the torque, `relaxation` the part lost soon after tightening; tension and shear are
    limit loads for one bolt (shear for one shear plane), `share` = n phi the part of the applied tension that the bolt feels while the joint is closed;
    strengths are loads in N. The factors include the fitting factor."""
    high = (1 + tolerance) * (1 + scatter) * preload  # eq. 3
    low = (1 - tolerance) * (1 - scatter) * preload * (1 - relaxation)  # eq. 4 with table 1
    out: dict = {"max_preload": high, "min_preload": low, "bolt_load": high + share * tension, "margins": {}}  # eq. 8
    margins = out["margins"]
    if tension > 0:
        margins["separation"] = low / (separation_factor * tension) - 1  # eq. 19
    opens = high / (1 - share) if share < 1 else math.inf  # eq. 11: the applied load that would open the joint
    out["opens_at"] = opens
    for name, strength, factor in (("ultimate tension", tension_strength, ultimate_factor), ("yield", yield_load, yield_factor)):
        if not strength:
            continue
        breaks = (strength - high) / share  # eq. 10 and 17: the applied load at which a bolt in a closed joint reaches its strength
        out[f"{name} before separation"] = breaks < opens
        if high >= strength:
            margins[name] = strength / high - 1
        elif tension > 0:
            margins[name] = (strength if opens <= breaks else breaks) / (factor * tension) - 1  # eq. 6 and 15, or 7 and 16
    if yield_load:
        out["preload_of_yield"] = high / yield_load
    if shear_strength and shear > 0:
        margins["shear"] = shear_strength / (ultimate_factor * shear) - 1  # eq. 14
        if tension_strength and tension > 0:
            # the preload counts when the bolt breaks before the joint opens (4.4.5), else it has gone by then
            pull = high + share * ultimate_factor * tension if out["ultimate tension before separation"] else ultimate_factor * tension
            margins["shear and tension"] = combined(ultimate_factor * shear / shear_strength, pull / tension_strength, threads_in_shear)
    return out


def lug(width: float, edge: float, thickness: float, hole: float, pin: float, load: float, fty: float, ftu: float, factor: float) -> dict:
    """A pin-loaded plate pulled along its axis, after ASME BTH-1 (Design of Below-the-Hook Lifting Devices), 3-3.3, with the design factor
    Nd = `factor`: tension through the hole, fracture along the middle to the end, shear of the end on two planes, and bearing of the pin. `edge` runs from the
    middle of the hole to the end. The two shear planes are taken straight behind the hole's edges, 2 a t, which is less than the standard allows.
    The numbers of its equations were not checked against a copy of the standard, and they change between editions."""
    if not 0 < pin <= hole:
        raise SwError("The pin must fit the hole: pin <= hole, both above 0.")
    if hole >= width:
        raise SwError("The hole is wider than the lug.")
    a, side = edge - hole / 2, (width - hole) / 2
    if a <= 0:
        raise SwError("edge_distance runs from the middle of the hole to the end of the lug, so it must be more than half the hole.")
    cr = 1 - 0.275 * math.sqrt(1 - (pin / hole) ** 2)  # eq. 3-46, for the looseness of the pin
    beff = min(side, 4 * thickness, 0.6 * side * ftu / fty * math.sqrt(hole / side))  # eq. 3-47 and 3-48
    strengths = {
        "tension beside the hole": cr * ftu / 1.2 * 2 * thickness * beff,  # eq. 3-45
        "fracture behind the hole": cr * ftu / 1.2 * (1.13 * a + 0.92 * side / (1 + side / hole)) * thickness,  # eq. 3-49
        "shear of the end": 0.70 * ftu / 1.2 * 2 * a * thickness,  # eq. 3-50
        "pin bearing": 1.25 * fty * pin * thickness,  # eq. 3-53
    }
    return {"cr": cr, "effective_width": beff, "strengths": strengths, "margins": {k: v / (factor * abs(load)) - 1 if load else math.inf for k, v in strengths.items()},
            "net_stress": abs(load) / ((width - hole) * thickness), "bearing_stress": abs(load) / (pin * thickness), "pin_shear": abs(load) / (2 * math.pi / 4 * pin ** 2)}
