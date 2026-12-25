"""Pure 2D geometry used by the sketch tool: rounded outlines, airfoils and mirrored copies.

Nothing here talks to SolidWorks, so it is unit tested directly. Lengths are in whatever unit the caller
uses consistently (the sketch tool passes metres).
"""

from __future__ import annotations

import itertools
import math
import random
from collections.abc import Callable

from .errors import SwError

POINT_KEYS = ("from", "to", "corner1", "corner2", "center", "start", "end", "at", "origin")
LIST_KEYS = ("points",)

Line = tuple[str, float, float, float, float]
Arc = tuple[str, float, float, float, float, float, float, int]


def _straight_parts(pts: list[tuple], radii: list[float], setbacks: list[float], closed: bool, what: str, unit: float) -> list[bool]:
    """Whether each segment keeps a straight part between the arcs at its two ends; SwError if those arcs overlap.

    A corner's arc starts and ends one setback (radius / tan(half the corner angle)) from the corner, along both of
    its segments. The two corners of a segment therefore share its length in any proportion, and a sharp corner or
    the end of an open polyline takes none of it. Arcs that use a segment up exactly meet, with no line between
    them. Both limits are relative to the segment, so they hold in any unit and at any distance from the origin.
    """
    def size(v: float) -> str:
        return f"{v / unit:g}"

    n = len(pts)
    straight = []
    for i in range(n if closed else n - 1):
        j = (i + 1) % n
        length = math.dist(pts[i], pts[j])
        need = setbacks[i] + setbacks[j]
        if need > length * (1 + 1e-9):
            if setbacks[i] > 0 and setbacks[j] > 0:
                raise SwError(f"{what} radii {size(radii[i])} at point {i} and {size(radii[j])} at point {j} are too large: their arcs "
                              f"need {size(setbacks[i])} + {size(setbacks[j])} of the segment between them, which is {size(length)} long.")
            k, other = (i, j) if setbacks[i] > 0 else (j, i)
            raise SwError(f"{what} radius {size(radii[k])} at point {k} is too large: its arc needs {size(setbacks[k])} of the "
                          f"segment to point {other}, which is {size(length)} long.")
        straight.append(length - need > 1e-9 * length)
    return straight


def corner_radii(pts: list[tuple], radius: float | list[float], closed: bool) -> tuple[list[tuple], list[float], bool]:
    """Points, one radius per point, and whether the outline is closed, for a polyline as the caller gives it.

    An outline that comes back to its first point is closed, whether or not it says so. The repeated point is one
    corner with the first, so it is dropped together with its radius; a radius list may leave that one out.
    """
    pts, given = list(pts), len(pts)
    repeated = given > 2 and math.dist(pts[0], pts[-1]) < 1e-9
    closed = closed or (repeated and given > 3)
    if closed and repeated:
        pts.pop()
    if len(pts) < 2:
        raise SwError("polyline needs at least 2 points.")
    if closed and len(pts) < 3:
        raise SwError("A closed polyline needs at least 3 different points.")
    if isinstance(radius, (list, tuple)):
        radii = [float(r or 0) for r in radius]
        if len(pts) < given == len(radii):
            if radii[0] != radii.pop():
                raise SwError("polyline: the first and the last point are the same corner, so give both the same radius.")
        if len(radii) != len(pts):
            raise SwError(f"polyline radius list needs one value per point ({len(pts)}).")
    else:
        radii = [float(radius or 0)] * len(pts)
    if min(radii) < 0:
        raise SwError("polyline: a radius cannot be negative (0 leaves a corner sharp).")
    return pts, radii, closed


def rounded_path(pts: list[tuple[float, float]], radii: list[float], closed: bool, unit: float = 1.0) -> list[tuple]:
    """Lines and tangent arcs for a polyline whose corners are rounded with the given radii.

    Returns ('line', x1, y1, x2, y2) and ('arc', cx, cy, sx, sy, ex, ey, direction) items, direction
    1 for counterclockwise from start to end. A radius of 0 leaves a sharp corner. The corners at the two ends of a
    segment share its length, so a large radius fits beside a small one or a sharp corner. An error gives lengths
    in multiples of `unit` (the sketch tool works in metres and reports millimetres).
    """
    n = len(pts)
    setbacks = [0.0] * n
    corners: list[tuple[tuple[float, float], tuple[float, float], tuple | None]] = []  # (arrive, leave, arc)
    for i in range(n):
        p = pts[i]
        r = radii[i]
        if r <= 0 or (not closed and i in (0, n - 1)):
            corners.append((p, p, None))
            continue
        a, b = pts[i - 1], pts[(i + 1) % n]
        u = (a[0] - p[0], a[1] - p[1])
        v = (b[0] - p[0], b[1] - p[1])
        lu, lv = math.hypot(*u), math.hypot(*v)
        if lu < 1e-12 or lv < 1e-12:
            raise SwError("polyline has repeated points.")
        u, v = (u[0] / lu, u[1] / lu), (v[0] / lv, v[1] / lv)
        theta = math.acos(max(-1.0, min(1.0, u[0] * v[0] + u[1] * v[1])))
        if theta < 1e-6 or abs(theta - math.pi) < 1e-6:
            corners.append((p, p, None))  # collinear: nothing to round
            continue
        t = r / math.tan(theta / 2)
        setbacks[i] = t
        t1 = (p[0] + u[0] * t, p[1] + u[1] * t)
        t2 = (p[0] + v[0] * t, p[1] + v[1] * t)
        bis = (u[0] + v[0], u[1] + v[1])
        lb = math.hypot(*bis)
        d = r / math.sin(theta / 2)
        c = (p[0] + bis[0] / lb * d, p[1] + bis[1] / lb * d)
        cross = (t1[0] - c[0]) * (t2[1] - c[1]) - (t1[1] - c[1]) * (t2[0] - c[0])
        corners.append((t1, t2, (c[0], c[1], t1[0], t1[1], t2[0], t2[1], 1 if cross > 0 else -1)))
    # Neighbouring fillets share the actual segment length, not equal halves.
    straight = _straight_parts(pts, radii, setbacks, closed, "Corner", unit)
    items: list[tuple] = []
    for i in range(n):
        if corners[i][2] is not None:
            items.append(("arc", *corners[i][2]))
        if i < len(straight) and straight[i]:
            a = corners[i][1]
            b = corners[(i + 1) % n][0]
            items.append(("line", a[0], a[1], b[0], b[1]))
    return items


def naca4(code: str, n: int = 40, closed_te: bool = False) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """Upper and lower surfaces (unit chord, leading edge first, cosine spacing) of a NACA 4-digit airfoil."""
    code = str(code).strip()
    if not (len(code) == 4 and code.isdigit()):
        raise SwError(f"NACA code '{code}' must be 4 digits, e.g. '0012' or '2412'.")
    m, p, t = int(code[0]) / 100, int(code[1]) / 10, int(code[2:]) / 100
    if t <= 0:
        raise SwError("NACA thickness (last two digits) must be above 0.")
    if m > 0 and not 0 < p < 1:
        raise SwError("A cambered NACA section needs a camber position digit between 1 and 9.")
    a4 = -0.1036 if closed_te else -0.1015
    up, lo = [], []
    for i in range(n + 1):
        x = (1 - math.cos(math.pi * i / n)) / 2
        yt = 5 * t * (0.2969 * math.sqrt(x) - 0.1260 * x - 0.3516 * x**2 + 0.2843 * x**3 + a4 * x**4)
        if m > 0:
            if x < p:
                yc, dyc = m / p**2 * (2 * p * x - x**2), 2 * m / p**2 * (p - x)
            else:
                yc, dyc = m / (1 - p) ** 2 * ((1 - 2 * p) + 2 * p * x - x**2), 2 * m / (1 - p) ** 2 * (p - x)
        else:
            yc, dyc = 0.0, 0.0
        th = math.atan(dyc)
        up.append((x - yt * math.sin(th), yc + yt * math.cos(th)))
        lo.append((x + yt * math.sin(th), yc - yt * math.cos(th)))
    return up, lo


def airfoil_loop(code: str, chord: float, origin: tuple[float, float], angle_deg: float, n: int = 40, flip: bool = False) -> list[tuple[float, float]]:
    """Airfoil outline from the upper trailing edge round the nose to the lower trailing edge,
    scaled to `chord`, rotated counterclockwise by `angle_deg` about the leading edge at `origin`.
    `flip` turns the section upside down about its chord first, which is what a mirror image needs."""
    up, lo = naca4(code, n)
    if flip:
        up, lo = ([(x, -y) for x, y in side] for side in (up, lo))
    a = math.radians(angle_deg)
    ca, sa = math.cos(a), math.sin(a)
    ox, oy = origin

    def tf(q: tuple[float, float]) -> tuple[float, float]:
        return ox + chord * (q[0] * ca - q[1] * sa), oy + chord * (q[0] * sa + q[1] * ca)

    return [tf(q) for q in reversed(up)] + [tf(q) for q in lo[1:]]


def mirrored(e: dict, sx: float, sy: float) -> dict:
    """Copy of an entity reflected by (x, y) -> (sx*x, sy*y)."""
    out = dict(e)
    out.pop("mirror", None)

    def f(p):
        return [p[0] * sx, p[1] * sy]

    for k in POINT_KEYS:
        if out.get(k) is not None:
            out[k] = f(out[k])
    for k in LIST_KEYS:
        if isinstance(out.get(k), (list, tuple)):  # an airfoil's points is a number of points
            out[k] = [f(p) for p in out[k]]
    t = (out.get("type") or "").lower()
    if t == "circle_grid" and out.get("pitch") is not None:
        out["pitch"] = f(out["pitch"])
    if sx * sy < 0:
        if t == "arc":
            out["direction"] = "cw" if (e.get("direction") or "ccw").lower() == "ccw" else "ccw"
        if t in ("airfoil", "ellipse", "polygon", "bolt_circle"):
            key = "start_angle" if t == "bolt_circle" else "angle"
            default = 90 if t == "polygon" else 0
            a = out.get(key, default)
            out[key] = (180 - a) if sx < 0 else -a
        if t == "airfoil":  # turning alone would put the camber on the wrong side
            out["flip"] = not out.get("flip", False)
    elif sx < 0 and sy < 0 and t in ("airfoil", "ellipse", "polygon", "bolt_circle"):
        key = "start_angle" if t == "bolt_circle" else "angle"
        out[key] = out.get(key, 90 if t == "polygon" else 0) + 180
    return out


def _marks(e: dict) -> list[tuple[float, ...]]:
    """Points that tell an entity from its mirrored copies, which differ from it only in where they lie."""
    t = (e.get("type") or "").lower()

    def edges(pts: list, closed: bool) -> list[tuple[float, ...]]:
        """The points and the quarter points between them: the same for a path and its reverse, and for a loop
        from wherever it starts."""
        pairs = zip(pts, pts[1:] + pts[:1] if closed else pts[1:])
        return [tuple(p) for p in pts] + [tuple(a + (b - a) * k for a, b in zip(p, q)) for p, q in pairs for k in (0.25, 0.75)]

    def polar(c: list[float], r: float, angles: list[float]) -> list[tuple[float, ...]]:
        return [(c[0] + r * math.cos(a), c[1] + r * math.sin(a)) for a in angles]

    if t == "polyline":
        pts, radii, closed = corner_radii([tuple(p) for p in e["points"]], e.get("radius") or 0, bool(e.get("closed")))
        if not closed:
            radii[0] = radii[-1] = 0.0  # the ends have no corner to round
        return edges([(*p, r) for p, r in zip(pts, radii)], closed)
    if t == "spline":
        return edges(e["points"], False)
    if t in ("rectangle", "rounded_rectangle"):
        a, b = e["corner1"], e["corner2"]
        return [(x, y) for x in (a[0], b[0]) for y in (a[1], b[1])]
    if t == "bolt_circle":
        n, a0 = int(e.get("count", 4)), math.radians(e.get("start_angle", 0))
        return polar(e["center"], e["pcd"] / 2, [a0 + 2 * math.pi * k / n for k in range(n)])
    if t == "polygon":
        n, a0 = int(e.get("sides", 6)), math.radians(e.get("angle", 90))
        return polar(e["center"], e["radius"], [a0 + 2 * math.pi * k / n for k in range(n)])
    if t == "circle_grid":
        o, (nx, ny), (dx, dy) = e["origin"], e.get("count") or (1, 1), e.get("pitch") or (0, 0)
        return [(o[0] + i * dx, o[1] + j * dy) for i in (0, nx - 1) for j in (0, ny - 1)]
    if t == "ellipse":
        a = math.radians(e.get("angle", 0))
        return [p for r, q in ((e["radius_x"], a), (e["radius_y"], a + math.pi / 2)) for p in polar(e["center"], r, [q, q + math.pi])]
    if t == "arc":
        c, s, f = e["center"], e["start"], e["end"]
        if (e.get("direction") or "ccw").lower() == "cw":
            s, f = f, s
        a = math.atan2(s[1] - c[1], s[0] - c[0])
        sweep = (math.atan2(f[1] - c[1], f[0] - c[0]) - a) % (2 * math.pi)
        return [tuple(s), tuple(f), *polar(c, math.dist(c, s), [a + sweep / 2])]
    if t == "airfoil":
        return airfoil_loop(str(e.get("naca", "0012")), e["chord"], tuple(e["origin"]), e.get("angle", 0), 6, bool(e.get("flip")))
    return [tuple(e[k]) for k in POINT_KEYS if e.get(k) is not None]  # line, slot, circle, center_rectangle, point


def _same_place(a: dict, b: dict) -> bool:
    """Whether a mirrored copy lies exactly on another one (within 1e-6 mm)."""
    try:
        rest = _marks(b)
        for p in _marks(a):
            k = next((i for i, q in enumerate(rest) if math.dist(p, q) < 1e-6), None)
            if k is None:
                return False
            rest.pop(k)
        return not rest
    except (KeyError, TypeError, ValueError, IndexError, ArithmeticError, SwError):
        return False  # something is missing or wrong in the entity: drawing it says what


def expand_mirror(e: dict) -> list[dict]:
    """The entity plus mirrored copies requested with mirror='left_right' | 'up_down' | 'both' (points in mm).
    A copy that would lie exactly on the entity or on another copy, because it is symmetric about the axis, is left out."""
    m = (e.get("mirror") or "").lower()
    if not m:
        return [e]
    if (e.get("type") or "").lower() == "text":
        raise SwError("text cannot be mirrored, the copy would not be readable; add a second text entity where it should stand.")
    base = dict(e)
    base.pop("mirror")
    copies = {"left_right": [(-1, 1)], "up_down": [(1, -1)], "both": [(-1, 1), (1, -1), (-1, -1)]}.get(m)
    if copies is None:
        raise SwError("mirror must be 'left_right' (about the sketch Y axis), 'up_down' (about the X axis) or 'both'.")
    out = [base]
    for sx, sy in copies:
        copy = mirrored(base, sx, sy)
        if not any(_same_place(copy, x) for x in out):
            out.append(copy)
    return out


# ---------------------------------------------------------------------------------------------- picking


def dist_to_line(p: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    """Distance from p to the segment a-b."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    ll = dx * dx + dy * dy
    t = 0.0 if ll == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / ll))
    return math.dist(p, (a[0] + t * dx, a[1] + t * dy))


def dist_to_arc(p: tuple[float, float], c: tuple[float, float], r: float, start: tuple[float, float] | None = None,
                end: tuple[float, float] | None = None, ccw: bool = True) -> float:
    """Distance from p to a circle, or to the arc from start to end (counterclockwise unless ccw is False)."""
    if start is None or end is None or math.dist(start, end) < 1e-12:
        return abs(math.dist(p, c) - r)
    a0 = math.atan2(start[1] - c[1], start[0] - c[0])
    a1 = math.atan2(end[1] - c[1], end[0] - c[0])
    ap = math.atan2(p[1] - c[1], p[0] - c[0])
    if not ccw:
        a0, a1 = a1, a0
    sweep = (a1 - a0) % (2 * math.pi)
    if (ap - a0) % (2 * math.pi) <= sweep:
        return abs(math.dist(p, c) - r)
    return min(math.dist(p, start), math.dist(p, end))


def wedge(a: list[list[float]], b: list[list[float]]) -> list[float] | None:
    """A point inside the angle between two segments (their two ends each, 2D or 3D), about as far out as their middles;
    None when they are parallel."""
    dot = lambda u, v: sum(x * y for x, y in zip(u, v))  # noqa: E731
    d, e, w = ([q - p for p, q in zip(*pair)] for pair in (a, b, (b[0], a[0])))
    dd, de, ee = dot(d, d), dot(d, e), dot(e, e)
    if dd * ee - de * de <= 1e-10 * dd * ee:
        return None
    t = (de * dot(e, w) - ee * dot(d, w)) / (dd * ee - de * de)
    x = [p + t * v for p, v in zip(a[0], d)]  # where the lines meet
    out, reach = [0.0] * len(x), []
    for seg in (a, b):
        far = max(seg, key=lambda p: math.dist(p, x))  # the side the segment is on
        out = [o + (f - c) / math.dist(far, x) for o, f, c in zip(out, far, x)]
        reach.append(max(math.dist([(p + q) / 2 for p, q in zip(*seg)], x), math.dist(*seg) / 4))
    size = math.hypot(*out)
    return [c + o / size * min(reach) for c, o in zip(x, out)]


def arc_centre(c: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
    """The point nearest to c that is equally far from a and b: the centre an arc from a to b can have."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    k = ((c[0] - (a[0] + b[0]) / 2) * dx + (c[1] - (a[1] + b[1]) / 2) * dy) / (dx * dx + dy * dy)
    return c[0] - k * dx, c[1] - k * dy


def arc_reach(c: tuple[float, float], r: float, start: tuple[float, float] | None = None, end: tuple[float, float] | None = None,
              ccw: bool = True) -> list[tuple[float, float]]:
    """Points of a circle or arc that its bounding box goes through: its ends, and where it is level or upright."""
    quarter = [(c[0] + r * x, c[1] + r * y) for x, y in ((1, 0), (0, 1), (-1, 0), (0, -1))]
    return [q for q in quarter if dist_to_arc(q, c, r, start, end, ccw) < 1e-9 * max(r, 1)] + [p for p in (start, end) if p is not None]


def dist_to_polyline(p: tuple[float, float], pts: list[tuple[float, float]]) -> float:
    if len(pts) == 1:
        return math.dist(p, pts[0])
    return min(dist_to_line(p, pts[i], pts[i + 1]) for i in range(len(pts) - 1))


# ---------------------------------------------------------------------------------------------- frames


def chains(ends: list[tuple[tuple, tuple]]) -> list[list[int]]:
    """Split segments (pairs of end points) into simple chains: runs that only pass through points where
    exactly two segments meet. Weldment member groups must be chains like this."""
    touching: dict[tuple, list[int]] = {}
    for i, (a, b) in enumerate(ends):
        touching.setdefault(a, []).append(i)
        touching.setdefault(b, []).append(i)
    used: set[int] = set()
    out: list[list[int]] = []

    def walk(start: int, node: tuple) -> list[int]:
        run, seg, here = [start], start, node
        used.add(start)
        while True:
            a, b = ends[seg]
            nxt = b if a == here else a
            others = [s for s in touching[nxt] if s != seg]  # none for a circle, which meets itself: a chain of its own
            if len(touching[nxt]) != 2 or not others or others[0] in used:
                return run
            seg, here = others[0], nxt
            used.add(seg)
            run.append(seg)

    for p, segs in touching.items():  # start at every end or branch point
        if len(segs) != 2:
            for s in segs:
                if s not in used:
                    out.append(walk(s, p))
    for i, (a, _) in enumerate(ends):  # what is left are closed loops
        if i not in used:
            out.append(walk(i, a))
    return out


def rounded_path_3d(pts: list[tuple[float, float, float]], radii: list[float], closed: bool = False, unit: float = 1.0) -> list[tuple]:
    """Lines and arcs of a 3D polyline whose corners are bent to the given radii (tube and harness runs).

    Returns ('line', a, b) and ('arc', start, mid, end) items with 3D points. A radius of 0 leaves a sharp corner.
    The bends at the two ends of a segment share its length, and an error gives lengths in multiples of `unit`,
    as in rounded_path.
    """
    def sub(a, b):
        return tuple(x - y for x, y in zip(a, b))

    def add(a, b):
        return tuple(x + y for x, y in zip(a, b))

    def mul(a, k):
        return tuple(x * k for x in a)

    def direction(a):
        n = math.sqrt(sum(x * x for x in a))
        if n < 1e-12:
            raise SwError("polyline has repeated points.")
        return mul(a, 1 / n)

    n = len(pts)
    setbacks = [0.0] * n
    corners: list[tuple] = []
    for i in range(n):
        p, r = pts[i], radii[i]
        if r <= 0 or (not closed and i in (0, n - 1)):
            corners.append((p, p, None))
            continue
        u, v = direction(sub(pts[i - 1], p)), direction(sub(pts[(i + 1) % n], p))
        theta = math.acos(max(-1.0, min(1.0, sum(a * b for a, b in zip(u, v)))))
        if theta < 1e-6 or abs(theta - math.pi) < 1e-6:
            corners.append((p, p, None))
            continue
        t = r / math.tan(theta / 2)
        setbacks[i] = t
        b = direction(add(u, v))
        centre = add(p, mul(b, r / math.sin(theta / 2)))
        mid = sub(centre, mul(b, r))
        corners.append((add(p, mul(u, t)), add(p, mul(v, t)), mid))
    straight = _straight_parts(pts, radii, setbacks, closed, "Bend", unit)
    items: list[tuple] = []
    for i in range(n):
        if corners[i][2] is not None:
            items.append(("arc", corners[i][0], corners[i][2], corners[i][1]))
        if i < len(straight) and straight[i]:
            items.append(("line", corners[i][1], corners[(i + 1) % n][0]))
    return items


def arrange_dimensions(dims: list[tuple], outline: tuple[float, float, float, float],
                       spacing: float, gap: float = 0.0, clearance: float = 0.0,
                       room: dict[str, float] | None = None) -> dict[str, tuple[float, float]]:
    """New text positions for linear dimensions around a drawing view, packed in rows by side.

    `dims` are (name, length on the sheet, (x, y) text position, vertical[, depth]) and `outline` is
    (x0, y0, x1, y1); depth is how far the text reaches across the row (its width when horizontal text labels a
    vertical dimension), and a side's rows are at least the largest depth plus `clearance` apart. `room` caps
    how far each side may reach (the gap to a neighbouring view or the sheet edge): rows are squeezed to fit,
    but never closer than `spacing`.
    Horizontal dimensions go above or below the view (the side their text is on), vertical ones left or right.
    Each side is filled in rows `spacing` apart, shortest first, each dimension in the nearest row where it
    does not overlap another along the row (its span is its length, centred on the text). Dimensions whose text
    sits inside the outline across the row direction are left where they are. The text keeps its position
    along the dimension line.
    """
    x0, y0, x1, y1 = outline
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    sides: dict[str, list[tuple[float, str, tuple[float, float]]]] = {"top": [], "bottom": [], "left": [], "right": []}
    depth: dict[str, float] = {}
    for item in dims:
        name, length, (x, y), vertical = item[:4]
        depth[name] = item[4] if len(item) > 4 else 0.0
        if vertical:
            if x0 <= x <= x1:
                continue
            sides["right" if x > cx else "left"].append((length, name, (x, y)))
        else:
            if y0 <= y <= y1:
                continue
            sides["top" if y > cy else "bottom"].append((length, name, (x, y)))
    out: dict[str, tuple[float, float]] = {}
    for side, items in sides.items():
        rows: list[list[tuple[float, float]]] = []
        placed: list[tuple[str, int, float, float]] = []
        for length, name, (x, y) in sorted(items):
            c = x if side in ("top", "bottom") else y
            span = (c - length / 2 - gap, c + length / 2 + gap)
            k = next((i for i, row in enumerate(rows) if all(span[1] <= a or span[0] >= b for a, b in row)), len(rows))
            if k == len(rows):
                rows.append([])
            rows[k].append(span)
            placed.append((name, k, x, y))
        pitch = max([spacing] + [depth[n] + clearance for _, n, _ in items])
        if room and side in room and rows:
            # the outermost row's text must stay inside the room
            pitch = max(spacing, min(pitch, (room[side] - max(depth.get(n, 0.0) for _, n, _ in items)) / len(rows)))
        for name, k, x, y in placed:
            d = pitch * (k + 1)
            out[name] = {"top": (x, y1 + d), "bottom": (x, y0 - d), "right": (x1 + d, y), "left": (x0 - d, y)}[side]
    return out


def tolerance_stack(contributors: list[tuple[float, float, float, float]]) -> dict:
    """Linearised tolerance stack of (nominal, plus, minus, sensitivity) contributors (minus as a positive
    magnitude). The sensitivity is +1 or -1 for a one-dimensional chain, and the partial derivative of the result
    with respect to the contributor for 2D and 3D stacks (cos of the angle between a dimension and the gap).
    Each contributor is centred on its mid-limit; worst case adds the weighted half tolerances, RSS (statistical)
    takes their root sum of squares."""
    nominal = sum(d * n for n, _, _, d in contributors)
    mean = sum(d * (n + (p - m) / 2) for n, p, m, d in contributors)
    halves = [abs(d) * (p + m) / 2 for _, p, m, d in contributors]
    wc = sum(halves)
    rss = math.sqrt(sum(h * h for h in halves))
    return {"nominal": nominal, "mean": mean, "worst_case": (mean - wc, mean + wc), "rss": (mean - rss, mean + rss)}


def within(band: tuple[float, float], limits: tuple[float, float]) -> bool:
    """Whether a result band lies inside its limits; one that meets a limit exactly does, whatever its last digit."""
    return limits[0] - 1e-9 <= band[0] and band[1] <= limits[1] + 1e-9


def order_chain(ends: list[tuple[tuple[float, ...], tuple[float, ...]]], tol: float = 1e-6) -> list[tuple[int, bool]]:
    """Order segments given by (start, end) points into one open chain: [(index, reversed), ...] from one free end
    to the other. Raises SwError if they do not form a single chain without branches."""
    n = len(ends)
    if n == 0:
        raise SwError("No segments to chain.")

    def same(p, q):
        return math.dist(p, q) <= tol

    def degree(p):
        return sum(same(p, e[0]) for e in ends) + sum(same(p, e[1]) for e in ends)

    free = [(i, k) for i, e in enumerate(ends) for k in (0, 1) if degree(e[k]) == 1]
    if any(degree(e[k]) > 2 for e in ends for k in (0, 1)):
        raise SwError("The path branches; give one chain of curves.")
    i, k = free[0] if free else (0, 0)  # a closed loop starts anywhere
    out, used = [], set()
    while True:
        out.append((i, k == 1))
        used.add(i)
        tail = ends[i][1 - k]
        nxt = next(((j, kk) for j, e in enumerate(ends) if j not in used for kk in (0, 1) if same(e[kk], tail)), None)
        if nxt is None:
            break
        i, k = nxt
    if len(out) != n:
        raise SwError("The path's curves are not connected end to end.")
    return out


def _polygon_moments(pts: list[tuple[float, float]]) -> tuple[float, float, float, float, float, float]:
    """Signed area, first moments (Qx about x, Qy about y) and second moments (Ixx, Iyy, Ixy) of a polygon about
    the origin; positive for a counter-clockwise outline."""
    a = qx = qy = ixx = iyy = ixy = 0.0
    for (x0, y0), (x1, y1) in zip(pts, pts[1:] + pts[:1]):
        c = x0 * y1 - x1 * y0
        a += c / 2
        qy += (x0 + x1) * c / 6
        qx += (y0 + y1) * c / 6
        ixx += (y0 * y0 + y0 * y1 + y1 * y1) * c / 12
        iyy += (x0 * x0 + x0 * x1 + x1 * x1) * c / 12
        ixy += (x0 * y1 + 2 * x0 * y0 + 2 * x1 * y1 + x1 * y0) * c / 24
    return a, qx, qy, ixx, iyy, ixy


def _rect(w: float, h: float) -> list[tuple[float, float]]:
    return [(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]


def section_properties(shape: str, d: list[float]) -> dict:
    """Section properties (mm) of the generated weldment profiles, sharp-cornered and in the same sketch axes as
    the profile: area, centroid, centroidal Ixx, Iyy, Ixy, principal Imax/Imin with the angle of the major axis
    from x, radius of gyration about the minor axis, and the outer fibre points used for stresses."""
    if shape in ("round_tube", "round_bar"):
        r = d[0] / 2
        ri = r - d[1] if shape == "round_tube" else 0.0
        if shape == "round_tube" and ri <= 0:
            raise SwError("The tube wall is too thick for its diameter.")
        area = math.pi * (r * r - ri * ri)
        i = math.pi * (r ** 4 - ri ** 4) / 4
        cx = cy = ixx_o = iyy_o = ixy_o = 0.0
        ixx, iyy, ixy = i, i, 0.0
        fibres = [(r * math.cos(k * math.pi / 36), r * math.sin(k * math.pi / 36)) for k in range(72)]
    else:
        if shape in ("rect_tube", "square_tube"):
            w, h, t = (d[0], d[1], d[2]) if shape == "rect_tube" else (d[0], d[0], d[1])
            if 2 * t >= min(w, h):
                raise SwError("The tube wall is too thick for its size.")
            outlines = [(_rect(w, h), 1), (_rect(w - 2 * t, h - 2 * t), -1)]
        elif shape == "flat_bar":
            outlines = [(_rect(d[0], d[1]), 1)]
        elif shape == "angle":
            a, b, t = d
            if t >= min(a, b):
                raise SwError("The angle's thickness must be less than both legs.")
            outlines = [([(0, 0), (a, 0), (a, t), (t, t), (t, b), (0, b)], 1)]
        elif shape == "channel":
            h, b, t = d
            if 2 * t >= h or t >= b:
                raise SwError("The channel's thickness must be less than its flange and half its height.")
            pts = [(0, 0), (b, 0), (b, t), (t, t), (t, h - t), (b, h - t), (b, h), (0, h)]
            outlines = [([(x, y - h / 2) for x, y in pts], 1)]
        else:
            raise SwError(f"Unknown profile shape '{shape}'.")
        tot = [0.0] * 6
        for pts, sign in outlines:
            m = _polygon_moments(pts)
            s = sign * (1 if m[0] > 0 else -1)  # orientation-independent
            tot = [u + s * v for u, v in zip(tot, m)]
        area, qx, qy, ixx_o, iyy_o, ixy_o = tot
        cx, cy = qy / area, qx / area
        ixx, iyy, ixy = ixx_o - area * cy * cy, iyy_o - area * cx * cx, ixy_o - area * cx * cy
        fibres = [(x - cx, y - cy) for x, y in outlines[0][0]]
    mean, half = (ixx + iyy) / 2, math.hypot((ixx - iyy) / 2, ixy)
    imax, imin = mean + half, mean - half
    angle = 0.5 * math.degrees(math.atan2(-2 * ixy, ixx - iyy)) if half > 1e-12 * mean else 0.0
    return {"area": area, "centroid": (cx, cy), "ixx": ixx, "iyy": iyy, "ixy": ixy, "imax": imax, "imin": imin,
            "principal_angle": angle, "r_min": math.sqrt(imin / area), "fibres": fibres, **_thin_wall_properties(shape, d)}


# Buckling coefficients of a long flat wall in uniform compression: held along both long edges, or along one (nu = 0.3)
_HELD, _FREE = 4.0, 0.43


def _thin_wall_properties(shape: str, d: list[float]) -> dict:
    """What torsional and wall buckling need, from the centrelines of the walls: 'walls' as (name, width, thickness,
    buckling coefficient), or 'tube' as (mean radius, wall); and for the profiles that are weak in torsion (open and
    flat ones, not tubes and round bars) 'torsion' as (shear centre in sketch axes, torsion constant J, warping
    constant Cw). A leg's width is taken to its outside corner, on the safe side."""
    if shape == "round_tube":
        return {"tube": ((d[0] - d[1]) / 2, d[1]), "walls": []}
    if shape in ("rect_tube", "square_tube"):
        w, h, t = (d[0], d[1], d[2]) if shape == "rect_tube" else (d[0], d[0], d[1])
        return {"walls": [("wall", max(w, h) - t, t, _HELD)]}
    if shape == "flat_bar":
        w, t = max(d), min(d)
        return {"walls": [], "torsion": ((0.0, 0.0), w * t ** 3 / 3 * (1 - 0.63 * t / w * (1 - t ** 4 / (12 * w ** 4))), 0.0)}
    if shape == "angle":  # the legs' centrelines meet in the shear centre; an angle hardly resists warping
        a, b, t = d
        return {"walls": [("leg", max(a, b), t, _FREE)], "torsion": ((t / 2, t / 2), (a + b - t) * t ** 3 / 3, 0.0)}
    if shape == "channel":
        h, b, t = d
        hc, bc = h - t, b - t / 2
        e = 3 * bc ** 2 / (6 * bc + hc)  # the shear centre lies behind the web
        cw = t * bc ** 3 * hc ** 2 / 12 * (3 * bc + 2 * hc) / (6 * bc + hc)
        return {"walls": [("web", hc, t, _HELD), ("flange", b, t, _FREE)], "torsion": ((t / 2 - e, 0.0), (hc + 2 * bc) * t ** 3 / 3, cw)}
    return {"walls": []}


def _wall_buckling(sec: dict, e: float, poisson: float) -> tuple[str, float, float] | None:
    """The wall that buckles first in uniform compression: (name, width or diameter over thickness, elastic stress)."""
    if "tube" in sec:  # a cylinder, with NASA SP-8007's reduction for the imperfections of real ones
        r, t = sec["tube"]
        gamma = 1 - 0.901 * (1 - math.exp(-math.sqrt(r / t) / 16))
        return "tube wall", 2 * r / t + 1, gamma * e / math.sqrt(3 * (1 - poisson ** 2)) * t / r
    walls = [(name, b / t, k * math.pi ** 2 * e / (12 * (1 - poisson ** 2)) * (t / b) ** 2) for name, b, t, k in sec["walls"]]
    return min(walls, key=lambda w: w[2]) if walls else None


def _torsional_buckling(sec: dict, k_length: float, e: float, poisson: float) -> float | None:
    """Lowest elastic stress at which a column of an open or flat profile buckles by twisting and bending together
    (the lowest root of the usual cubic, in principal axes), or None for profiles that are stiff in torsion."""
    if "torsion" not in sec:
        return None
    (sx, sy), j, cw = sec["torsion"]
    area, angle = sec["area"], math.radians(sec["principal_angle"])
    dx, dy = sx - sec["centroid"][0], sy - sec["centroid"][1]
    u, v = dx * math.cos(angle) + dy * math.sin(angle), dy * math.cos(angle) - dx * math.sin(angle)
    ip = sec["imax"] + sec["imin"] + area * (u * u + v * v)  # polar, about the shear centre
    fu, fv = (math.pi ** 2 * e * i / (area * k_length ** 2) for i in (sec["imax"], sec["imin"]))
    ft = (e / (2 * (1 + poisson)) * j + math.pi ** 2 * e * cw / k_length ** 2) / ip

    def cubic(f: float) -> float:
        return (f - fu) * (f - fv) * (f - ft) - f * f * area / ip * ((f - fv) * u * u + (f - fu) * v * v)

    lo, hi = 0.0, min(fu, fv, ft)  # the lowest root lies at or below the three separate modes, and is the only one there
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if cubic(mid) < 0 else (lo, mid)
    return lo


# (moment coefficient, deflection coefficient, end shear coefficient, effective length factor K) for
# load P (point) or wL (distributed): M = cM * P * L, deflection = cD * P * L^3 / (E I), V = cV * P
_BEAM_CASES = {
    ("cantilever", "point"): (1.0, 1 / 3, 1.0, 2.0),
    ("cantilever", "distributed"): (1 / 2, 1 / 8, 1.0, 2.0),
    ("simply_supported", "point"): (1 / 4, 1 / 48, 1 / 2, 1.0),
    ("simply_supported", "distributed"): (1 / 8, 5 / 384, 1 / 2, 1.0),
    ("fixed_fixed", "point"): (1 / 8, 1 / 192, 1 / 2, 0.5),
    ("fixed_fixed", "distributed"): (1 / 12, 1 / 384, 1 / 2, 0.5),
}
# A wall whose elastic buckling stress is above this many times the yield stress yields before it buckles: the usual
# limits on width over thickness (AISC 360: 1.40 sqrt(E/Fy) for tube walls, 0.45 sqrt(E/Fy) for legs; the Aluminum Design
# Manual's first slenderness limits) lie at 1.9 to 2.6
_WALL_YIELDS_FIRST = 2.5


def member_check(sec: dict, length: float, support: str, load_type: str, load: float, direction: str,
                 axial: float, e: float, fty: float, ftu: float | None, yield_factor: float, ultimate_factor: float,
                 poisson: float = 0.33) -> dict:
    """Closed-form strength check of a straight prismatic member (mm, N, MPa). load is the transverse load in
    the profile's x or y direction through the shear centre (point load at the tip or mid-span, or the total of a
    uniform load); axial is positive in tension. Bending is unsymmetric (exact for angles), and stresses are summed
    with the axial stress at the outer fibres. The column load is the lowest of flexural (Euler), torsional-flexural
    and wall buckling, with Johnson's reduction where the elastic stress is above half the yield stress; a thin wall
    is also checked for the highest compressive stress in the member. Margins of safety are
    allowable / (factor x applied) - 1."""
    cm, cd, cv, k = _BEAM_CASES[(support, load_type)]
    ixx, iyy, ixy, area = sec["ixx"], sec["iyy"], sec["ixy"], sec["area"]
    det = ixx * iyy - ixy * ixy
    m = cm * load * length
    if direction == "y":  # moment about x
        stress = [m * (iyy * y - ixy * x) / det for x, y in sec["fibres"]]
        flex = math.hypot(iyy, ixy) / det
    else:  # moment about y
        stress = [m * (ixx * x - ixy * y) / det for x, y in sec["fibres"]]
        flex = math.hypot(ixx, ixy) / det
    bending = max(abs(s) for s in stress)
    combined = max(max(abs(axial / area + s), abs(axial / area - s)) for s in stress)
    out = {"bending_moment": m, "bending_stress": bending, "axial_stress": axial / area, "max_stress": combined,
           "shear_force": cv * abs(load), "average_shear_stress": cv * abs(load) / area,
           "deflection": cd * abs(load) * length ** 3 * flex / e}
    out["ms_yield"] = fty / (yield_factor * combined) - 1 if combined > 0 else math.inf
    if ftu:
        out["ms_ultimate"] = ftu / (ultimate_factor * combined) - 1 if combined > 0 else math.inf
    def allowable(elastic: float) -> float:
        """Johnson's parabola: the elastic buckling stress, reduced for yielding above half the yield stress."""
        return elastic if elastic <= fty / 2 else fty * (1 - fty / (4 * elastic))

    wall = _wall_buckling(sec, e, poisson)
    if wall and wall[2] >= _WALL_YIELDS_FIRST * fty:
        wall = None
    compression = max(0.0, bending - axial / area)
    if wall and compression > 0:
        out.update({"wall": wall[0], "wall_ratio": wall[1], "wall_stress": allowable(wall[2]),
                    "ms_wall": allowable(wall[2]) / (ultimate_factor * compression) - 1})
    if axial < 0:
        slender = k * length / sec["r_min"]
        euler = math.pi ** 2 * e / slender ** 2
        modes = {"euler" if euler <= fty / 2 else "johnson": euler}
        if (torsional := _torsional_buckling(sec, k * length, e, poisson)) is not None and torsional < euler * (1 - 1e-6):
            modes["torsional-flexural"] = torsional
        if wall:
            modes["local"] = wall[2]
        mode = min(modes, key=modes.__getitem__)
        crit = allowable(modes[mode])
        out.update({"slenderness": slender, "buckling_mode": mode, "critical_load": crit * area,
                    "ms_buckling": crit * area / (ultimate_factor * -axial) - 1})
    return out


_FORMULA_FUNCS = {name: getattr(math, name) for name in (
    "sin", "cos", "tan", "asin", "acos", "atan", "atan2", "sqrt", "hypot", "radians", "degrees", "exp", "log")}
_FORMULA_FUNCS.update(abs=abs, min=min, max=max)


def formula(expression: str, names: list[str]):
    """A function of the named values from an arithmetic expression (numbers, the names, pi, e, + - * / ** and the
    math functions sin, cos, tan, asin, acos, atan, atan2, sqrt, hypot, radians, degrees, exp, log, abs, min, max).
    Anything else is refused, so the expression cannot run code."""
    import ast

    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as err:
        raise SwError(f"The expression is not valid: {err.msg}.") from None
    allowed_ops = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.USub, ast.UAdd, ast.Mod)
    known = set(names) | {"pi", "e"}
    called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Expression, ast.Load, ast.BinOp, ast.UnaryOp, *allowed_ops)):
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            try:
                node.value = float(node.value)  # 9**9**9 overflows at once instead of being worked out to its last digit
            except OverflowError:
                raise SwError("The expression has a number that is too large.") from None
            continue
        if isinstance(node, ast.Name):
            if node.id not in known and node.id not in _FORMULA_FUNCS:
                raise SwError(f"Unknown name '{node.id}' in the expression; contributors are {', '.join(names)}.")
            if node.id not in known and id(node) not in called:
                raise SwError(f"{node.id} is a function; write it with its argument, as in {node.id}(...).")
            continue
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FORMULA_FUNCS and not node.keywords:
            continue
        raise SwError(f"The expression may only use numbers, the contributor names and math functions ({type(node).__name__} is not allowed).")
    code = compile(tree, "<stack>", "eval")
    env = {"__builtins__": {}, "pi": math.pi, "e": math.e, **_FORMULA_FUNCS}

    def f(values: dict[str, float]) -> float:
        """Raises ValueError or ArithmeticError where the expression has no value."""
        try:
            v = eval(code, env, values)  # noqa: S307 - the tree was checked above
        except TypeError as err:  # sin(a, b), min(a)
            raise SwError(f"The expression is not valid: {err}.") from None
        if isinstance(v, complex) or not math.isfinite(v):
            raise ValueError("a root of a negative number" if isinstance(v, complex) else "not a finite number")
        return float(v)

    return f


def extremes(f: Callable[[dict[str, float]], float], limits: dict[str, tuple[float, float]], nominal: dict[str, float],
             rng: random.Random) -> tuple[float, float]:
    """Smallest and largest value of f with every variable anywhere within its limits. The extremes of a function that
    is not linear can lie at any corner of the tolerances or inside them (hypot, or cos about zero), so f is evaluated
    at the corners, at the mid-limits and nominals and at random points, and the best points are improved one variable
    at a time. Numerical: exact for corners, and to about 1e-9 of the range for a smooth extreme in between."""
    names = [n for n, (a, b) in limits.items() if b > a]
    fixed = dict(nominal)
    steps = [sorted({*limits[n], (limits[n][0] + limits[n][1]) / 2, nominal[n]}) if len(names) <= 6 else limits[n] for n in names]
    points = [dict(zip(names, p)) for p in itertools.product(*steps)] if len(names) <= 12 else []
    points += [{n: rng.uniform(*limits[n]) for n in names} for _ in range(2000)] if names else []

    def at(p: dict[str, float]) -> float:
        try:
            return f({**fixed, **p})
        except (ArithmeticError, ValueError) as err:
            where = ", ".join(f"{n} = {v:.6g}" for n, v in {**fixed, **p}.items())
            raise SwError(f"The expression has no value everywhere within the tolerances: {err} at {where}. "
                          "Correct the expression or the limits.") from None

    def best(sign: float) -> float:
        def g(p: dict[str, float]) -> float:
            return sign * at(p)

        top = math.inf
        for p in sorted(points, key=g)[:4]:
            p, now = dict(p), g(p)
            for _ in range(30):
                before = now
                for n in names:
                    a, b = limits[n]
                    cells = [a + (b - a) * k / 8 for k in range(9)]  # f may rise and fall more than once
                    k = min(range(9), key=lambda i: g({**p, n: cells[i]}))
                    lo, hi = cells[max(0, k - 1)], cells[min(8, k + 1)]
                    for _ in range(40):  # golden section
                        x1, x2 = hi - (hi - lo) * 0.6180339887498949, lo + (hi - lo) * 0.6180339887498949
                        if g({**p, n: x1}) <= g({**p, n: x2}):
                            hi = x2
                        else:
                            lo = x1
                    for v in (cells[k], (lo + hi) / 2):
                        if (new := g({**p, n: v})) < now:
                            p[n], now = v, new
                if before - now <= 1e-12 * max(1.0, abs(now)):
                    break
            top = min(top, now)
        return sign * top

    if not names:
        return at({}), at({})
    return best(1.0), best(-1.0)


def formula_stack(expression: str, contributors: dict[str, tuple[float, float, float, str]], samples: int = 20000,
                  seed: int = 1, requirement: tuple[float, float] | None = None) -> dict:
    """Tolerance stack of a non-linear result: contributors {name: (nominal, plus, minus, distribution)} with minus as
    a positive magnitude and distribution 'normal' (the tolerance band is +/-3 sigma about the mid-limit) or
    'uniform'. Gives the result at nominal, the sensitivity of each contributor (central difference at the
    mid-limits), the worst case (the numerical extremes within the tolerances) beside the linearised one, the
    linearised RSS, whether the result is far enough from linear to make those differ, and a Monte Carlo simulation
    (mean, standard deviation, extremes, 0.135 % and 99.865 % points, and the fraction inside the requirement)."""
    import statistics

    names = list(contributors)
    f = formula(expression, names)
    mids = {n: c[0] + (c[1] - c[2]) / 2 for n, c in contributors.items()}
    halves = {n: (c[1] + c[2]) / 2 for n, c in contributors.items()}
    limits = {n: (c[0] - c[2], c[0] + c[1]) for n, c in contributors.items()}
    nominals = {n: c[0] for n, c in contributors.items()}
    try:
        nominal = f(nominals)
        mean_lin = f(mids)
    except (ArithmeticError, ValueError, TypeError) as err:
        raise SwError(f"The expression cannot be evaluated at nominal: {err}.") from None
    worst = extremes(f, limits, nominals, random.Random(seed))
    sens = {}
    for n in names:
        # across the tolerance; an exact contributor is moved a little instead, to one side where the other has no value
        lo, hi = limits[n] if halves[n] else (mids[n] - max(abs(mids[n]) * 1e-6, 1e-9), mids[n] + max(abs(mids[n]) * 1e-6, 1e-9))
        ends = []
        for v in (lo, hi):
            try:
                ends.append((v, f({**mids, n: v})))
            except (ArithmeticError, ValueError):
                ends.append((mids[n], mean_lin))
        (lo, f_lo), (hi, f_hi) = ends
        if hi == lo:
            raise SwError(f"The expression has no value on either side of {n} = {mids[n]:g}, so its sensitivity is unknown.")
        sens[n] = (f_hi - f_lo) / (hi - lo)
    wc = sum(abs(sens[n]) * halves[n] for n in names)
    rss = math.sqrt(sum((sens[n] * halves[n]) ** 2 for n in names))
    off = max(abs(worst[0] - (mean_lin - wc)), abs(worst[1] - (mean_lin + wc)))
    rng = random.Random(seed)
    results = []
    for _ in range(samples):
        vals = {}
        for n, (_, _, _, dist) in contributors.items():
            if dist == "uniform":
                vals[n] = rng.uniform(mids[n] - halves[n], mids[n] + halves[n])
            else:
                vals[n] = rng.gauss(mids[n], halves[n] / 3)
        try:
            results.append(f(vals))
        except (ArithmeticError, ValueError):
            continue
    if len(results) < samples * 0.99:
        raise SwError("The expression fails for many sampled values (e.g. a square root of a negative); check it.")
    results.sort()
    q = lambda p: results[min(len(results) - 1, max(0, round(p * (len(results) - 1))))]  # noqa: E731
    mc = {"samples": len(results), "mean": statistics.fmean(results), "std": statistics.pstdev(results),
          "min": results[0], "max": results[-1], "p00135": q(0.00135), "p99865": q(0.99865)}
    if requirement is not None:
        mc["inside_fraction"] = sum(1 for v in results if within((v, v), requirement)) / len(results)
    return {"nominal": nominal, "mean": mean_lin, "sensitivity": sens, "worst_case": worst, "worst_case_linear": (mean_lin - wc, mean_lin + wc),
            "nonlinear": off > 0.05 * (worst[1] - worst[0]) + 1e-9, "rss": (mean_lin - rss, mean_lin + rss), "monte_carlo": mc}
