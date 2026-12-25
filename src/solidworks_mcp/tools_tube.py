"""Tube, pipe and harness runs: a round section bent along straight legs, with the bend table a tube shop works from."""

from __future__ import annotations

import csv
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, TextIO

from pydantic import Field

from . import geometry as g
from . import shapes
from .com import SW
from .errors import SwError
from .registry import WRITES, app, tool
from .tools_features import _or_nothing, sweep
from .tools_sheetmetal import _cross, _dot, _unit
from .tools_sketch import finish_sketch, sketch, start_sketch

Vec = list[float]

_ROTATION = ("rotation_deg turns the plane of a bend against the one before it, about the tube, by the right-hand rule along the "
             "run (thumb from the first point to the last): positive is clockwise seen from the start of the tube. Some benders "
             "count the other way round: then change the sign of every rotation, never of some (that gives the mirrored tube). The "
             "table is the same from the other end, read backwards.")
_NOT_COVERED = ("Lengths are measured along the centreline between the ends of the bends. Springback, the stretch of the tube in "
                "bending and allowances for trimming the ends are not in them; strain and wall thickness on the outside of a bend are "
                "geometry (neutral axis on the centreline), not a forming simulation.")


# ------------------------------------------------------------------------------------------ the centreline, in mm


@dataclass
class Piece:
    """A straight or a bend of a centreline."""

    start: Vec
    end: Vec
    way_in: Vec  # direction of the run where the piece starts, and where it ends
    way_out: Vec
    length: float
    angle: float = 0.0  # radians; 0 for a straight
    radius: float = 0.0
    centre: Vec | None = None
    normal: Vec | None = None  # the bend turns about it by the right-hand rule


def _sub(a: Vec, b: Vec) -> Vec:
    return [x - y for x, y in zip(a, b)]


def _along(p: Vec, d: Vec, t: float) -> Vec:
    return [x + t * y for x, y in zip(p, d)]


def _straight(a: Vec, b: Vec) -> Piece:
    d = _unit(_sub(b, a))
    return Piece(list(a), list(b), d, d, math.dist(a, b))


def _bend(a: Vec, mid: Vec, b: Vec) -> Piece:
    """The arc from a to b through the point halfway along it."""
    chord = [(x + y) / 2 for x, y in zip(a, b)]
    half, rise = math.dist(a, b) / 2, math.dist(mid, chord)
    angle, radius = 4 * math.atan2(rise, half), (half**2 + rise**2) / (2 * rise)
    centre = _along(mid, _unit(_sub(chord, mid)), radius)
    n = _unit(_cross(_sub(mid, a), _sub(b, mid)))
    ways = [_unit(_cross(n, _sub(p, centre))) for p in (a, b)]
    return Piece(list(a), list(b), *ways, radius * angle, angle, radius, centre, n)


def _merged(run: list[Piece]) -> list[Piece]:
    """The run with neighbouring pieces of one straight or one bend joined (a point on a straight leg, a face in two parts)."""
    out: list[Piece] = []
    for p in run:
        last = out[-1] if out else None
        if last is not None and math.dist(last.way_out, p.way_in) > 2e-3:
            raise SwError("The run has a kink at " + _spot(p.start) + ": a bend table needs legs that run smoothly into the bends.")
        if last is not None and not last.angle and not p.angle:
            last.end, last.length = p.end, last.length + p.length
        elif last is not None and last.angle and p.angle and math.dist(last.centre, p.centre) < 0.01 and _dot(last.normal, p.normal) > 0.999999:
            last.end, last.way_out, last.length, last.angle = p.end, p.way_out, last.length + p.length, last.angle + p.angle
        else:
            out.append(p)
    return out


def _spot(p: Vec) -> str:
    return "[" + ", ".join(f"{round(c, 3) + 0.0:g}" for c in p) + "]"


def _off(p: Vec, a: Vec, b: Vec) -> float:
    """Distance of a point from the segment a-b."""
    d = _sub(b, a)
    return math.dist(p, _along(a, d, min(1.0, max(0.0, _dot(_sub(p, a), d) / (_dot(d, d) or 1.0)))))


def _corners(points: list[list[float]], radius: float | list[float], diameter: float) -> tuple[list[Vec], list[float], list[int]]:
    """The ends and corners of a run with the radius at each (0 at the ends), and the caller's number of each. A way point on a
    straight leg is no corner and is left out: from rounded coordinates it would come out as a bend of a thousandth of a
    degree, and it would cut the leg short for the bends beside it."""
    if len(points) < 2 or any(not isinstance(p, (list, tuple)) or len(p) != 3 for p in points):
        raise SwError("points: give at least two points [x, y, z] in mm, the two ends of the tube and every corner between them.")
    inner = len(points) - 2
    radii = [float(r) for r in radius] if isinstance(radius, list) else [float(radius)] * inner
    if len(radii) != inner:
        raise SwError(f"bend_radius: {inner} corners lie between the two ends, but {len(radii)} radii were given. Give one for every corner, or a single one.")
    pts = [[float(c) for c in p] for p in points]
    for i, (a, b) in enumerate(zip(pts, pts[1:])):
        if math.dist(a, b) < 1e-6:
            raise SwError(f"Points {i} and {i + 1} are the same.")
    if math.dist(pts[0], pts[-1]) < 1e-6:
        raise SwError("The run ends where it begins: a tube needs two ends, so leave a gap at the joint.")
    kept = [0]
    for i in range(1, len(pts) - 1):
        if any(_off(pts[k], pts[kept[-1]], pts[i + 1]) > 0.01 for k in range(kept[-1] + 1, i + 1)):
            kept.append(i)
    radii = [radii[i - 1] for i in kept[1:]]
    if radii and not any(radii):
        raise SwError("The run has corners: give bend_radius, to the centreline.")
    if radii and min(radii) <= diameter / 2:
        raise SwError(f"A bend radius of {min(radii):g} mm (to the centreline) folds a tube of {diameter:g} mm onto itself: it has to be more than half the diameter.")
    kept.append(len(pts) - 1)
    pts = [pts[i] for i in kept]
    for i, a, b, c in zip(kept[1:], pts, pts[1:], pts[2:]):
        if _dot(_unit(_sub(b, a)), _unit(_sub(c, b))) < math.cos(math.radians(179)):
            raise SwError(f"The run turns back on itself at point {i}: make a U-bend of two corners, 90 degrees each.")
    return pts, [0.0, *radii, 0.0], kept


def _route(points: list[list[float]], radius: float | list[float], diameter: float) -> list[Piece]:
    """The centreline through corner points, bent to the radii; refused where the bends do not fit the legs."""
    pts, radii, number = _corners(points, radius, diameter)
    try:
        items = shapes.rounded_path_3d(pts, radii)
    except SwError as e:
        raise SwError(re.sub(r"(?<=point )\d+", lambda m: str(number[int(m[0])]), str(e))) from None
    return _merged([_straight(*it[1:]) if it[0] == "line" else _bend(*it[1:]) for it in items])


def _closest(a: Vec, b: Vec, c: Vec, d: Vec) -> tuple[float, float, float]:
    """Smallest distance of the segments a-b and c-d, and how far along each it is (0 to 1)."""
    u, v, w = _sub(b, a), _sub(d, c), _sub(a, c)
    uu, uv, vv, uw, vw = _dot(u, u), _dot(u, v), _dot(v, v), _dot(u, w), _dot(v, w)
    clip = lambda x: min(1.0, max(0.0, x))
    den = uu * vv - uv * uv
    s = clip((uv * vw - vv * uw) / den) if den > 1e-12 * uu * vv else 0.0
    t = (uv * s + vw) / vv
    if not 0 <= t <= 1:
        t = clip(t)
        s = clip((uv * t - uw) / uu)
    return math.dist(_along(a, u, s), _along(c, v, t)), s, t


def _from_rod(a: Vec, b: Vec, r: float, c: Vec, d: Vec) -> float:
    """Smallest distance of the segment c-d from the leg a-b as a solid rod of radius r with square ends."""
    way, size, line = _unit(_sub(b, a)), math.dist(a, b), _sub(d, c)

    def far(t: float) -> float:
        q = _sub(_along(c, line, t), a)
        x = _dot(q, way)
        return math.hypot(max(0.0, -x, x - size), max(0.0, math.hypot(*_cross(q, way)) - r))

    lo, hi = 0.0, 1.0
    for _ in range(60):  # along a line, the distance from a rod falls and then rises
        third = (hi - lo) / 3
        lo, hi = (lo, hi - third) if far(lo + third) < far(hi - third) else (lo + third, hi)
    return far((lo + hi) / 2)


def _meets_itself(run: list[Piece], diameter: float) -> str | None:
    """Where the tube would run into itself: two places of the centreline less than a diameter apart, although the way
    between them along the tube is longer than a bend needs to bring them that close. An open end is cut square: it may come
    closer to what lies ahead of it, but not to what lies beside it."""
    lines: list[tuple[Vec, Vec, float]] = []  # start, end, length of the run before it
    done = 0.0
    for p in run:
        n = max(1, math.ceil(math.degrees(p.angle) / 5))
        pts = [p.start, *(_turned(p, p.angle * k / n) for k in range(1, n)), p.end]
        for k, (a, b) in enumerate(zip(pts, pts[1:])):
            lines.append((a, b, done + p.length * k / n))
        done += p.length
    tight = min((p.radius for p in run if p.angle), default=diameter)
    near = 2 * tight * math.asin(min(1.0, diameter / (2 * tight))) * 1.02
    ends = {0: run[0].way_in, len(lines) - 1: run[-1].way_out}

    def reach(line: int, at_end: bool, gap: Vec) -> float:
        """How far the tube comes out from a point of its centreline towards the other place."""
        side = math.hypot(*_cross(gap, ends[line])) / (math.hypot(*gap) or 1.0) if at_end and math.hypot(*gap) > 1e-9 else 1.0
        return diameter / 2 * side

    worst, text = 0.0, None
    for j, (c, d, at) in enumerate(lines):
        for i, (a, b, before) in enumerate(lines[:max(0, j - 1)]):
            if math.dist(a, c) > math.dist(a, b) + math.dist(c, d) + diameter:
                continue  # far apart
            gap, s, t = _closest(a, b, c, d)
            here, there = before + s * math.dist(a, b), at + t * math.dist(c, d)
            p, q = _along(a, _sub(b, a), s), _along(c, _sub(d, c), t)
            first, last = here < 1e-6, there > done - 1e-6
            room = reach(i, first, _sub(q, p)) + reach(j, last, _sub(p, q))
            if gap - room < worst - 0.002 * tight and there - here > near:
                if first and _from_rod(a, b, diameter / 2, c, d) >= diameter / 2 or last and _from_rod(c, d, diameter / 2, a, b) >= diameter / 2:
                    continue  # past the rim of the end
                worst, text = gap - room, f"near {_spot(p)} and {_spot(q)} its centreline comes within {gap:.4g} mm of itself"
    return text


def _turned(p: Piece, by: float) -> Vec:
    """The point of a bend's centreline at an angle from its start."""
    r = _sub(p.start, p.centre)
    k = _cross(p.normal, r)
    return [c + x * math.cos(by) + y * math.sin(by) for c, x, y in zip(p.centre, r, k)]


def bend_table(run: list[Piece]) -> tuple[list[dict[str, float]], float, list[Vec | None]]:
    """(rows, last straight, corner points) of a run. A row is a bend: the straight before it, how its plane is turned against the
    bend before, its angle and radius, in mm and degrees. A bend of half a turn has no corner point: None."""
    rows: list[dict[str, float]] = []
    corners: list[Vec | None] = [run[0].start]
    straight, plane = 0.0, None
    for p in run:
        if not p.angle:
            straight += p.length
            continue
        turn = 0.0
        if plane is not None:
            turn = math.degrees(math.atan2(_dot(_cross(plane, p.normal), p.way_in), _dot(plane, p.normal)))
            turn = 180.0 if turn < -179.9999 else turn
        rows.append({"straight_before_mm": straight, "rotation_deg": turn, "angle_deg": math.degrees(p.angle), "radius_mm": p.radius})
        corners.append(_along(p.start, p.way_in, p.radius * math.tan(p.angle / 2)) if p.angle < math.radians(179) else None)
        straight, plane = 0.0, p.normal
    return rows, straight, [*corners, run[-1].end]


def _backwards(run: list[Piece]) -> list[Piece]:
    flip = lambda v: [-c for c in v]
    return [Piece(p.end, p.start, flip(p.way_out), flip(p.way_in), p.length, p.angle, p.radius, p.centre, flip(p.normal) if p.normal else None)
            for p in reversed(run)]


def _shop_checks(rows: list[dict[str, float]], last: float, diameter: float, min_radius_d: float, min_straight: float) -> list[str]:
    out = []
    for i, r in enumerate(rows, 1):
        if r["radius_mm"] < min_radius_d * diameter * (1 - 1e-6):
            out.append(f"Bend {i}: radius {r['radius_mm']:.4g} mm is {r['radius_mm'] / diameter:.3g} x the diameter, less than min_radius_d = {min_radius_d:g}.")
    straights = [r["straight_before_mm"] for r in rows] + [last]
    for i, s in enumerate(straights):
        if rows and s < min_straight - 1e-6:
            where = "before bend 1" if i == 0 else f"after bend {i}" if i == len(rows) else f"between bends {i} and {i + 1}"
            out.append(f"The straight {where} is {s:.4g} mm long, shorter than min_straight = {min_straight:g} mm: a bender may have nothing to grip.")
    return out


def _report(run: list[Piece], diameter: float, wall: float | None, min_radius_d: float, min_straight: float | None) -> dict[str, Any]:
    rows, last, corners = bend_table(run)
    grip = 1.5 * diameter if min_straight is None else min_straight
    nd = lambda v: round(v, 4) + 0.0
    table = []
    for i, r in enumerate(rows, 1):
        row = {"bend": i} | {k: nd(v) for k, v in r.items()} | {"outer_strain": nd(diameter / 2 / r["radius_mm"])}
        if wall:
            row["outer_wall_mm"] = nd(wall * r["radius_mm"] / (r["radius_mm"] + diameter / 2))
        else:
            row["inside_radius_mm"] = nd(r["radius_mm"] - diameter / 2)  # where cable and harness limits are usually given
        table.append(row)
    out: dict[str, Any] = {"outside_diameter_mm": nd(diameter), "wall_mm": nd(wall) if wall else None,
                           "developed_length_mm": nd(sum(p.length for p in run)), "bends": table, "last_straight_mm": nd(last),
                           "xyz": [[nd(c) for c in p] if p else None for p in corners]}
    if len(rows) > 1:
        out["rotation_convention"] = _ROTATION
    if None in corners:
        out["note"] = "xyz: a bend of about half a turn has no corner point (null); use the bend table for it."
    if warnings := _shop_checks(rows, last, diameter, min_radius_d, grip):
        out["warnings"] = warnings
    if rows:
        out["limits"] = {"min_radius_d": min_radius_d, "min_straight_mm": nd(grip), "source": "rules of thumb unless you gave them: ask the bending shop"}
        out["not_covered"] = _NOT_COVERED
    return out


def _open(path: Path, mode: str) -> TextIO:
    try:
        return path.open(mode, newline="", encoding="utf-8")
    except OSError as e:
        raise SwError(f"{path} could not be written ({e.strerror}): it is read-only or open in another program (Excel keeps its files to itself). "
                      "Close it there or give another name.") from None


def _write(path: Path, out: dict[str, Any]) -> None:
    """The table as CSV: one row for each point of the run, the bend at that point beside its coordinates."""
    cols = ("straight_before_mm", "rotation_deg", "angle_deg", "radius_mm")
    with _open(path, "w") as fh:
        w = csv.writer(fh)
        w.writerow(["point", "x_mm", "y_mm", "z_mm", *cols])
        for i, p in enumerate(out["xyz"]):
            bend = out["bends"][i - 1] if 0 < i <= len(out["bends"]) else {}
            label = "start" if i == 0 else f"bend {i}" if bend else "end"
            last = {"straight_before_mm": out["last_straight_mm"]} if label == "end" else bend
            w.writerow([label, *(p or ["", "", ""]), *(last.get(c, "") for c in cols)])
        w.writerow([])
        for k in ("outside_diameter_mm", "wall_mm", "developed_length_mm", "rotation_convention"):
            if out.get(k) is not None:
                w.writerow([k, out[k]])


# ------------------------------------------------------------------------------------------ a tube that is there


def _mm(p: Any) -> Vec:
    return [c * 1000 for c in list(p)[:3]]


def _sizes(faces: list[tuple]) -> list[tuple[float, float, list[tuple]]]:
    """Round faces by their radius: (length along the run, radius, faces), the longest first. The length comes from the area, so
    it is right for faces in halves as well."""
    groups: dict[float, list[tuple]] = {}
    for x in faces:
        groups.setdefault(next((r for r in groups if abs(r - x[5]) < 1e-3), x[5]), []).append(x)
    return sorted(((sum(x[0].GetArea() for x in group) * 1e6 / (2 * math.pi * r), r, group) for r, group in groups.items()), key=lambda s: s[:2], reverse=True)


def _pieces(faces: list[tuple]) -> list[tuple[Vec, Vec, tuple, list[Any]]]:
    """Straights and bends: their two ends, and the faces they are made of (an import can have them in halves)."""
    pieces: list[tuple[Vec, Vec, tuple, list[Any]]] = []
    for x in faces:
        ends = _ends(*x)
        if len(ends) != 2:
            at = ",".join(f"{round(c, 4) + 0.0:g}" for c in _mm(x[0].GetClosestPointOn(*[c / 1000 for c in x[2]])))
            raise SwError(f"The round face near {at} does not end square on both sides (a coped or mitred tube, or one joined to other parts), "
                          "so it is not certain where its centreline ends. "
                          "tube_route(action='check', points=...) works the table out from the corner points.")
        for p in pieces:
            same = p[2][1] == x[1] and (not x[1] or math.dist(p[2][2], x[2]) < 0.01)
            if same and all(min(math.dist(e, q) for q in p[:2]) < 0.01 for e in ends):
                p[3].append(x[0])
                break
        else:
            pieces.append((ends[0], ends[1], x, [x[0]]))
    return pieces


def _in_order(pieces: list[tuple[Vec, Vec, tuple, list[Any]]]) -> list[tuple[int, bool]] | None:
    """The pieces as one run, (index, reversed) from end to end; None when they do not join into one with two ends."""
    try:
        order = shapes.order_chain([(tuple(p[0]), tuple(p[1])) for p in pieces], tol=0.01)
    except SwError:
        return None
    (i, back), (j, over) = order[0], order[-1]
    return None if len(order) > 1 and math.dist(pieces[i][back], pieces[j][not over]) < 0.01 else order


def _read(body: Any) -> tuple[list[Piece], float, float | None, int, list[str]]:
    """The centreline of a bent tube from the round faces of its outside: (run, diameter, wall, other faces, what is not the same
    all along the run)."""
    outer, inner, cones = [], [], []  # face, is it a bend, centre (or a point of the axis), axis, bend radius, tube radius; mm
    faces = SW.cast_all(body.GetFaces(), "IFace2")
    for f in faces:
        s = SW.cast(f.GetSurface(), "ISurface")
        if s.IsTorus():
            p = list(s.TorusParams)
            x = (f, True, _mm(p), p[3:6], p[6] * 1000, p[7] * 1000)
        elif s.IsCylinder():
            p = list(s.CylinderParams)
            x = (f, False, _mm(p), p[3:6], 0.0, p[6] * 1000)
        else:
            cones += [f] if s.IsCone() else []
            continue
        (inner if f.FaceInSurfaceSense() else outer).append(x)  # true: the material lies outside, as round a bore
    sizes = _sizes([x for x in outer if not x[1] or _ends(*x)])  # a rounded end is a torus as well, but no circle of its own size ends it
    if not sizes:
        raise SwError(f"{body.Name} has no round outside (cylinders and tori): the bends of some imported tubes are freeform faces, which give no bend table. "
                      "tube_route(action='check', points=...) works the table out from the corner points.")
    length, r, outside = sizes[0]
    on_run = lambda x: any(x[1] == o[1] and (math.dist(x[2], o[2]) < 0.01 if x[1] else _coaxial(x, o)) for o in outside)
    others = _sizes([x for _, _, group in sizes[1:] for x in group if on_run(x)])
    pieces = _pieces(outside)
    # collars and turned ends carry the centreline on, where they fit in
    more = _pieces([x for _, _, group in others for x in group if not x[1] and len(_ends(*x)) == 2])
    order = _in_order(pieces + more)
    if order is None:
        more, order = [], _in_order(pieces)
    no_run = SwError(f"The round faces of {body.Name} do not join into one run with two ends (freeform bends, a fitting or another tube in between, or a closed ring), so there is no bend table.")
    if order is None:
        raise no_run
    run, own = [], 0.0
    for i, back in order:
        a, b, (_, bent, centre, axis, radius, _), halves = (pieces + more)[i]
        a, b = (b, a) if back else (a, b)
        run.append(_bend(a, _middle(a, b, centre, axis, radius, r, halves), b) if bent else _straight(a, b))
        own += run[-1].length if i < len(pieces) else 0.0
    for f in [*cones, *(x[0] for x in outer if x[1] and x[5] < r - 1e-3)]:  # a chamfer or rounding of the rim: the tube goes on for as long as that
        rims = _circles(f)
        for end, way in ((run[0].start, [-c for c in run[0].way_in]), (run[-1].end, run[-1].way_out)):
            high = [_dot(_sub(c, end), way) for c, _ in rims if math.hypot(*_cross(_sub(c, end), way)) < 0.01]
            if high and min(high) > -0.01 and min(high) < 0.01 < max(high):
                tip = _along(end, way, max(high))
                if end is run[0].start:
                    run.insert(0, _straight(tip, end))
                else:
                    run.append(_straight(end, tip))
    if length > 1.25 * own:  # two half turns with the same ends: a ring, not the two halves of one bend
        raise no_run
    if length < 0.75 * own:
        raise SwError(f"The round outside of {body.Name}, {2 * r:.4g} mm across, goes only {length / own:.0%} of the way round: that is a rounded corner or a bend in sheet metal, not a tube.")
    total = sum(p.length for p in run)
    bores = _sizes([x for x in inner if on_run(x)])
    solid = total - sum(n for n, _, _ in bores)
    main = next((b for b in bores if b[1] < r - 1e-3 and b[0] > solid), None)
    notes = [f"The bore is {2 * q:.4g} mm wide over {n:.4g} mm of the run; "
             + (f"wall_mm is that of the bore of {2 * main[1]:.4g} mm." if main else "most of the run is solid, so there is no wall_mm.") for n, q, group in bores if not main or group is not main[2]]
    counted = {id(f) for p in more for f in p[3]}
    notes += [f"The outside is {2 * q:.4g} mm across over {n:.4g} mm (a collar or a turned end), which are "
              + ("counted in the length." if all(id(x[0]) in counted for x in group) else "not in the table.") for n, q, group in others]
    return _merged(run), 2 * r, r - main[1] if main else None, len(faces) - len(outside) - (len(main[2]) if main else 0) - 2, notes


def _volume(run: list[Piece], diameter: float, wall: float | None) -> float:
    return math.pi / 4 * (diameter**2 - (diameter - 2 * wall if wall else 0) ** 2) * sum(p.length for p in run)


def _coaxial(x: tuple, o: tuple) -> bool:
    return abs(abs(_dot(x[3], o[3])) - 1) < 1e-9 and math.hypot(*_cross(_sub(x[2], o[2]), o[3])) < 0.01


def _ends(face: Any, bent: bool, centre: Vec, axis: Vec, radius: float, r: float) -> list[Vec]:
    """Centres of the circles that end a round face, which lie on the centreline (the seams of a bend do not)."""
    out: list[Vec] = []
    for at, size in _circles(face):
        across = not bent or abs(math.dist(at, centre) - radius) < 0.01 and abs(_dot(_sub(at, centre), axis)) < 0.01  # not round the torus itself
        if abs(size - r) < 1e-3 and across and all(math.dist(at, q) > 0.01 for q in out):
            out.append(at)
    return out


def _circles(face: Any) -> list[tuple[Vec, float]]:
    """Centre and radius of the round edges of a face."""
    curves = [SW.cast(e.GetCurve(), "ICurve") for e in SW.cast_all(face.GetEdges(), "IEdge")]
    return [(_mm(p), p[6] * 1000) for p in (list(c.CircleParams) for c in curves if c.IsCircle())]


def _middle(a: Vec, b: Vec, centre: Vec, axis: Vec, radius: float, r: float, faces: list[Any]) -> Vec:
    """The point halfway along a bend. Its two ends leave open which way round it goes: the face is one tube radius from the
    centreline there, and further from the point on the other side."""
    d = [x + y - 2 * c for x, y, c in zip(a, b, centre)]
    if math.hypot(*d) < 1e-6 * radius:  # half a turn
        d = _cross(axis, _sub(a, centre))
    both = [_along(centre, _unit(d), s * radius) for s in (1, -1)]
    return min(both, key=lambda m: min(abs(math.dist(_mm(f.GetClosestPointOn(*[c / 1000 for c in m])), m) - r) for f in faces))


def _tube_body(doc: Any, body: str | None) -> Any:
    if body:
        ref = g.resolve(doc, body if ":" in body else f"body:{body}")
        if ref.kind != "body":
            raise SwError(f"{body} is not a body; list_bodies gives their names.")
        return ref.obj
    there = g.bodies(doc)
    if len(there) != 1:
        raise SwError(f"The part has {len(there)} visible solid bodies: say which is the tube with body=. Bodies: {[b.Name for b in there][:30]}")
    return there[0]


def _same_table(a: list[Piece], b: list[Piece]) -> bool:
    (ra, la, _), (rb, lb, _) = bend_table(a), bend_table(b)
    flat = lambda rows, last: [v for r in rows for v in r.values()] + [last]
    return len(ra) == len(rb) and all(abs(x - y) < 2e-3 or abs(abs(x - y) - 360) < 2e-3 for x, y in zip(flat(ra, la), flat(rb, lb)))


# ------------------------------------------------------------------------------------------ the tool


@tool(WRITES, changes=lambda a: a["action"] == "create" or bool(a["export"]))
def tube_route(
    points: Annotated[list[list[float]] | None, Field(description="Centreline of the run in model mm: one end, every corner, the other end, e.g. [[0,0,0],[0,0,200],[150,0,200],[150,120,200]]. With action='table': optional, one point near the end to start from.")] = None,
    bend_radius: Annotated[float | list[float], Field(description="Bend radius to the centreline, mm: one value, or a list with one for each corner.")] = 0.0,
    diameter: Annotated[float | None, Field(gt=0, description="Outside diameter, mm.")] = None,
    wall: Annotated[float | None, Field(gt=0, description="Wall thickness of a tube, mm. Leave out for a solid run: rod, cable, harness bundle.")] = None,
    action: Annotated[Literal["create", "check", "table"], Field(description="create: model the run as a body of its own; check: only work out the table and warnings, nothing is drawn; table: read the table off a bent tube that is in the part, modelled or imported.")] = "create",
    body: Annotated[str | None, Field(description="With 'table': the tube, 'body:Name'; default is the only body.")] = None,
    min_radius_d: Annotated[float, Field(ge=0, description="Warn below this bend radius, as a multiple of the outside diameter. 2 suits thin metal tube on a mandrel bender, 3 plain bending; take a cable's or harness' own limit from its data.")] = 2.0,
    min_straight: Annotated[float | None, Field(ge=0, description="Warn when a straight next to a bend is shorter, mm; default 1.5 diameters.")] = None,
    export: Annotated[str | None, Field(description="Also write the bend table to this .csv file.")] = None,
) -> dict:
    """Bent tube, pipe, rod or harness run from corner points, with its developed (cut) length and the bend table for the bender:
    corner points (XYZ) and straight, rotation, angle and radius for each bend (LRA / YBC). Bends that do not fit their legs,
    or a tube that runs into itself, are refused; tight bends and short straights are warnings."""
    given = {"points": points, "bend_radius": bend_radius, "diameter": diameter, "wall": wall}
    if action == "table":
        if extra := [k for k in ("bend_radius", "diameter", "wall") if given[k]]:
            raise SwError(f"action='table' reads {' and '.join(extra)} off the tube: leave {'it' if len(extra) == 1 else 'them'} out.")
        if points is not None and (len(points) != 1 or len(points[0]) != 3):
            raise SwError("With action='table', points takes one point [x, y, z] near the end of the tube to start from.")
    else:
        if points is None or diameter is None:
            raise SwError(f"action='{action}' needs points and diameter.")
        if body:
            raise SwError("body names a tube to read: use it with action='table'.")
        if wall and wall >= diameter / 2:
            raise SwError(f"A wall of {wall:g} mm leaves no bore in a tube of {diameter:g} mm: leave wall out for a solid run.")
        run = _route(points, bend_radius, diameter)
        if clash := _meets_itself(run, diameter):
            raise SwError(f"The tube would run into itself: {clash}, and the tube is {diameter:g} mm thick. Move the points apart.")
    file = app().path(export, suffixes=(".csv",)) if export else None
    if file and file.exists():
        _open(file, "r+").close()  # said before a tube is modelled, not after
    made: dict[str, Any] = {}
    notes: list[str] = []
    if action == "table":
        tube = _tube_body(SW.active("part"), body)
        run, diameter, wall, others, notes = _read(tube)
        there, plain = tube.GetMassProperties(1.0)[3] * 1e9, _volume(run, diameter, wall)
        if abs(there - plain) > 1e-3 * plain:
            notes.append(f"The body has {there:.6g} mm3, a plain tube of this table {plain:.6g}: what else is on it (holes, fittings, end treatments, a bore that varies) is not in the table.")
        if points and math.dist(points[0], run[-1].end) < math.dist(points[0], run[0].start):
            run = _backwards(run)
        made = {"body": tube.Name}
        if others > 0:
            made["other_faces"] = f"{others} more faces of the body (holes, fittings, end treatments) are not in the table."
    elif action == "create":
        corners, radii, _ = _corners(points, bend_radius, diameter)
        made = _create(corners, radii, diameter, wall, run)
    out = made | _report(run, diameter, wall, min_radius_d, min_straight)
    if file:
        try:
            _write(file, out)
            out["exported"] = str(file)
        except (SwError, OSError) as e:
            if action != "create":
                raise
            notes.append(f"The tube is modelled, only its table is not exported. {e}")
    if notes:
        out["warnings"] = [*notes, *out.get("warnings", [])]
    return out


def _create(points: list[Vec], radii: list[float], diameter: float, wall: float | None, run: list[Piece]) -> dict[str, Any]:
    """Model the run and prove it on the body that came out: volume, diameter, wall and bend table."""
    doc = SW.active("part")
    if doc.SketchManager.ActiveSketch is not None:
        raise SwError("A sketch is open: close it with finish_sketch first.")
    before = {b.Name for b in g.bodies(doc, hidden=True)}
    with _or_nothing(doc):
        name = start_sketch(on="3d")["sketch"]
        sketch(entities=[{"type": "polyline", "points": points, "radius": radii}])
        finish_sketch()
        feature = sweep(path=f"sketch:{name}", circular_diameter=diameter, thin=wall, merge=False)["feature"]
        new = [b for b in g.bodies(doc, hidden=True) if b.Name not in before]
        if len(new) != 1:
            raise SwError(f"SolidWorks made {len(new)} bodies of the run instead of one.")
        volume = new[0].GetMassProperties(1.0)[3] * 1e9
        want = _volume(run, diameter, wall)
        there, d, t, *_ = _read(new[0])
        if math.dist(there[0].start, run[0].start) > 0.01:
            there = _backwards(there)
        if abs(volume - want) > 1e-3 * want or abs(d - diameter) > 1e-3 or abs((t or 0) - (wall or 0)) > 1e-3 or not _same_table(there, run):
            raise SwError(f"The body SolidWorks made is not the tube that was asked for: {volume:.6g} mm3 instead of {want:.6g}, {d:.6g} mm across"
                          + (f" with a wall of {t:.4g} mm" if t else "") + ".")
        return {"feature": feature, "sketch": name, "body": new[0].Name, "volume_mm3": round(volume, 3), "checked": "volume, diameter, wall and bend table read back from the body"}
