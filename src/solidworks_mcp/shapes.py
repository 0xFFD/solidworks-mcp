"""Pure 2D geometry used by the sketch tool: rounded outlines, airfoils, mirrored copies and curves from files.

Nothing here talks to SolidWorks, so it is unit tested directly. Lengths are in whatever unit the caller
uses consistently (the sketch tool passes metres).
"""

from __future__ import annotations

import bisect
import itertools
import math
import random
import re
from collections.abc import Callable, Iterator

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


Points = list[tuple[float, float]]

# NACA 5-digit camber lines for a design lift coefficient of 0.3: the first arc's end and constant, and what the second
# arc of a reflexed one is of the first (Abbott and von Doenhoff; NASA TM 4741)
_CAMBER5 = {
    "10": (0.0580, 361.400, 0.0), "20": (0.1260, 51.640, 0.0), "30": (0.2025, 15.957, 0.0), "40": (0.2900, 6.643, 0.0), "50": (0.3910, 3.230, 0.0),
    "21": (0.1300, 51.990, 0.000764), "31": (0.2170, 15.793, 0.00677), "41": (0.3180, 6.520, 0.0303), "51": (0.4410, 3.191, 0.1355),
}


def naca_section(code: str, n: int = 40) -> tuple[Points, Points]:
    """Upper and lower surfaces (unit chord, leading edge first, cosine spacing) of a NACA 4-digit or 5-digit airfoil."""
    code = re.sub(r"^naca[\s-]*", "", str(code).strip(), flags=re.I)
    if not (code.isascii() and code.isdigit() and len(code) in (4, 5)):
        raise SwError(f"NACA code '{code}' must be 4 digits (e.g. '0012', '2412') or 5 (e.g. '23012'); other sections need a coordinate file.")
    t = int(code[-2:]) / 100
    if t <= 0:
        raise SwError("NACA thickness (last two digits) must be above 0.")
    if len(code) == 4:
        m, p = int(code[0]) / 100, int(code[1]) / 10
        if m > 0 and p == 0:
            raise SwError("A cambered NACA section needs a camber position digit between 1 and 9.")

        def camber(x: float) -> tuple[float, float]:
            if m == 0:
                return 0.0, 0.0
            if x < p:
                return m / p**2 * (2 * p * x - x**2), 2 * m / p**2 * (p - x)
            return m / (1 - p) ** 2 * ((1 - 2 * p) + 2 * p * x - x**2), 2 * m / (1 - p) ** 2 * (p - x)
    else:
        if code[1:3] not in _CAMBER5 or code[0] == "0":
            raise SwError(f"NACA {code} is not a 5-digit section: the first digit is the design lift (1 to 6 as a rule), and the next two are one of {', '.join(sorted(_CAMBER5))} (ending in 1: reflexed).")
        r, k1, k21 = _CAMBER5[code[1:3]]
        k = k1 / 6 * int(code[0]) / 2

        def camber(x: float) -> tuple[float, float]:
            a, b = ((x - r) ** 3, 3 * (x - r) ** 2) if x < r else (k21 * (x - r) ** 3, 3 * k21 * (x - r) ** 2)
            fall = k21 * (1 - r) ** 3 + r**3
            return k * (a - fall * x + r**3), k * (b - fall)
    up, lo = [], []
    for i in range(n + 1):
        x = (1 - math.cos(math.pi * i / n)) / 2
        yt = 5 * t * (0.2969 * math.sqrt(x) - 0.1260 * x - 0.3516 * x**2 + 0.2843 * x**3 - 0.1015 * x**4)
        yc, dyc = camber(x)
        th = math.atan(dyc)
        up.append((x - yt * math.sin(th), yc + yt * math.cos(th)))
        lo.append((x + yt * math.sin(th), yc - yt * math.cos(th)))
    return up, lo


def read_section(text: str) -> tuple[str, Points, Points]:
    """Name, upper and lower surface (unit chord, leading edge first) from the text of an airfoil coordinate file.

    Published files come in two orders: Selig's goes once round, from the trailing edge over the top to the leading edge
    and back below; Lednicer's gives how many points each surface has and then both of them from the leading edge.
    """
    rows: list[tuple[float, float]] = []
    name = ""
    for line in filter(str.strip, text.splitlines()):
        parts = line.replace(",", " ").replace(";", " ").split()
        try:
            x, y = float(parts[0]), float(parts[1])
            if not (math.isfinite(x) and math.isfinite(y)):
                raise ValueError
        except (ValueError, IndexError):
            if rows:
                raise SwError(f"line '{line.strip()[:60]}' is not a pair of coordinates.") from None
            name = name or line.strip()
            continue
        if not rows or (x, y) != rows[-1]:
            rows.append((x, y))
    counts = rows and all(v == int(v) and v > 2 for v in rows[0])
    if counts:
        n = int(rows[0][0])
        a, b = rows[1:n + 1], rows[n + 1:]
        if a and b and a[-1] == b[0]:  # both surfaces end and start in one point, which was read once
            b.insert(0, a[-1])
        if abs(len(a) - rows[0][0]) > 1 or abs(len(b) - rows[0][1]) > 1:
            raise SwError(f"it announces {rows[0][0]:g} + {rows[0][1]:g} points but has {len(rows) - 1}.")
    else:
        if len(rows) < 10:
            raise SwError(f"only {len(rows)} coordinate pairs were found; a section needs at least 10, one 'x y' pair on a line.")
        size = max(p[0] for p in rows) - min(p[0] for p in rows)
        back = next((i for i in range(1, len(rows)) if rows[i - 1][0] - rows[i][0] > 0.8 * size), None)
        if back is not None:  # both surfaces from the leading edge, without the line that counts them
            a, b = rows[:back], rows[back:]
        else:
            nose = min(range(len(rows)), key=lambda i: rows[i][0])
            a, b = rows[nose::-1], rows[nose:]
    if min(len(a), len(b)) < 5:
        raise SwError(f"it has {len(a)} points on one surface and {len(b)} on the other; each needs at least 5.")
    lo_x, hi_x = min(p[0] for p in a + b), max(p[0] for p in a + b)
    size = hi_x - lo_x
    for side in (a, b):
        if sum(max(0.0, p[0] - q[0]) for p, q in zip(side, side[1:])) > 0.02 * size or side[-1][0] - side[0][0] < 0.9 * size:
            raise SwError("the points do not run once round a section, or along both surfaces from the leading to the trailing edge.")
    if abs(lo_x) > 0.01 or abs(hi_x - 1) > 0.01:  # not in chords: scaled, and moved if it does not start at 0
        x0 = lo_x if abs(lo_x) > 0.01 * size else 0.0
        a, b = ([((x - x0) / (hi_x - x0), y / (hi_x - x0)) for x, y in side] for side in (a, b))
    if section_measures([*reversed(a), *b])["thickness"] < section_measures([*reversed(b), *a])["thickness"]:
        a, b = b, a
    m = section_measures([*reversed(a), *b])
    if not 0.005 < m["thickness"] < 0.7:
        raise SwError(f"its thickness comes out as {m['thickness'] * 100:.2f} % of the chord, so these are not the coordinates of a section.")
    return name, a, b


def section_measures(loop: Points) -> dict[str, float]:
    """Largest thickness and camber of a section and where along the chord they are, all in chords. The points go from
    the upper trailing edge round the nose to the lower one; both are measured square to the chord."""
    nose = min(range(len(loop)), key=lambda i: loop[i][0])
    up, lo = loop[nose::-1], loop[nose:]

    def height(side: Points, x: float) -> float:
        for p, q in zip(side, side[1:]):
            if p[0] <= x <= q[0] and q[0] > p[0]:
                return p[1] + (q[1] - p[1]) * (x - p[0]) / (q[0] - p[0])
        return side[-1][1] if x > side[-1][0] else side[0][1]

    end = min(up[-1][0], lo[-1][0])
    at = [end * k / 500 for k in range(1, 501)]
    pairs = [(height(up, x), height(lo, x)) for x in at]
    t = max(range(500), key=lambda k: pairs[k][0] - pairs[k][1])
    c = max(range(500), key=lambda k: abs(pairs[k][0] + pairs[k][1]))
    return {"thickness": pairs[t][0] - pairs[t][1], "thickness_at": at[t], "camber": (pairs[c][0] + pairs[c][1]) / 2, "camber_at": at[c],
            "te": math.dist(up[-1], lo[-1])}


def trailing_edge(up: Points, lo: Points, gap: float) -> tuple[Points, Points]:
    """The section with its trailing edge opened or closed to `gap` (in chords). The change grows with the fourth power
    of the distance from the nose, as between the two published NACA thickness formulas, so the front stays as it is."""
    a, b = up[-1], lo[-1]
    now = math.dist(a, b)
    along = ((a[0] - b[0]) / now, (a[1] - b[1]) / now) if now > 1e-9 else (0.0, 1.0)
    half = (gap - now) / 2

    def moved(side: Points, sign: int) -> Points:
        return [(x + sign * along[0] * half * max(x, 0.0) ** 4 / side[-1][0] ** 4, y + sign * along[1] * half * max(x, 0.0) ** 4 / side[-1][0] ** 4) for x, y in side]

    up, lo = moved(up, 1), moved(lo, -1)
    if gap == 0:
        lo[-1] = up[-1]
    return up, lo


def airfoil_loop(section: str | tuple[Points, Points], chord: float, origin: tuple[float, float], angle_deg: float, n: int = 40, flip: bool = False,
                 te: float | None = None) -> Points:
    """Airfoil outline from the upper trailing edge round the nose to the lower trailing edge,
    scaled to `chord`, rotated counterclockwise by `angle_deg` about the leading edge at `origin`. The section is a NACA
    code or its two surfaces, and `te` the thickness of the trailing edge if it is to change (0: a point).
    `flip` turns the section upside down about its chord first, which is what a mirror image needs."""
    up, lo = naca_section(section, n) if isinstance(section, str) else section
    if te is not None:
        thick = section_measures([*reversed(up), *lo])["thickness"]
        if not 0 <= te / chord < thick:
            raise SwError(f"airfoil: te_thickness must be at least 0 and less than the section's thickness, {thick * 100:.3g} % of the chord.")
        up, lo = trailing_edge(up, lo, te / chord)
    if flip:
        up, lo = ([(x, -y) for x, y in side] for side in (up, lo))
    a = math.radians(angle_deg)
    ca, sa = math.cos(a), math.sin(a)
    ox, oy = origin

    def tf(q: tuple[float, float]) -> tuple[float, float]:
        return ox + chord * (q[0] * ca - q[1] * sa), oy + chord * (q[0] * sa + q[1] * ca)

    return [tf(q) for q in reversed(up)] + [tf(q) for q in (lo[1:] if math.dist(up[0], lo[0]) < 1e-7 else lo)]


def polygon_radius(e: dict) -> tuple[int, float]:
    """Number of sides of a polygon entity and the distance from its center to its corners, in the entity's units."""
    n, r, flats = int(e.get("sides", 6)), e.get("radius"), e.get("across_flats")
    if n < 3:
        raise SwError("polygon needs at least 3 sides.")
    if (r is None) == (flats is None) or not float(r if flats is None else flats) > 0:
        raise SwError("polygon needs radius (center to corner) or across_flats (between opposite sides, as spanner sizes are given), one of them and above 0.")
    if flats is None:
        return n, float(r)
    if n % 2:
        raise SwError(f"A polygon with {n} sides has no opposite sides, so no across_flats; give radius (center to corner).")
    return n, float(flats) / 2 / math.cos(math.pi / n)


_KNOWN = ("sin", "cos", "tan", "asin", "acos", "atan", "sinh", "cosh", "tanh", "sqrt", "exp", "log", "log10", "abs", "hypot")
_OTHER_NAMES = {"arcsin": "asin", "arccos": "acos", "arctan": "atan", "atn": "atan", "sqr": "sqrt", "ln": "log"}
_IN_SOLIDWORKS = {"asin": "arcsin", "acos": "arccos", "atan": "arctan"}  # it does not know atan
# what SolidWorks has no function for, in terms of those it has
_MADE_OF = {"sinh": "((exp({0})-exp(-({0})))/2)", "cosh": "((exp({0})+exp(-({0})))/2)", "tanh": "((exp({0})-exp(-({0})))/(exp({0})+exp(-({0}))))", "hypot": "sqrt(({0})^2+({1})^2)"}


def curve_formula(text: str, variable: str = "", scale: float = 1.0) -> tuple[str, Callable[[float], float]]:
    """A formula in SolidWorks' notation, with `variable` multiplied by `scale` in it, and the same as a function.

    It may be written as in SolidWorks (x^2, sqr, arctan) or as in Python (x**2, sqrt, atan, 1e-3): SolidWorks takes
    neither ** nor exponents nor atan, and says only that there is no curve. Names of global variables are refused:
    SolidWorks takes them, but puts a changed value into the curve at a forced rebuild only, so the model would be stale.
    """
    import ast
    from decimal import Decimal

    if '"' in str(text):
        raise SwError(f"'{text}': a curve does not follow global variables and dimensions; write their values as numbers.")
    try:
        tree = ast.parse(str(text).lower().replace("^", "**").strip(), mode="eval")
    except SyntaxError as err:
        raise SwError(f"'{text}' is not a valid formula ({err.msg}); write products with *, as in 2*{variable or 'pi'}.") from None
    ops = {ast.Add: ("+", lambda a, b: a + b), ast.Sub: ("-", lambda a, b: a - b), ast.Mult: ("*", lambda a, b: a * b), ast.Div: ("/", lambda a, b: a / b), ast.Pow: ("^", lambda a, b: a**b)}

    def build(node: ast.AST) -> tuple[str, Callable[[float], float]]:
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            v = float(node.value)
            return format(Decimal(repr(v)), "f").removesuffix(".0"), lambda x: v
        if isinstance(node, ast.Name):
            if variable and node.id == variable:
                return (variable if scale == 1 else f"({variable}*{scale:g})"), lambda x: x
            if node.id in ("pi", "e"):
                v = getattr(math, node.id)
                return "pi" if node.id == "pi" else repr(v), lambda x: v
            raise SwError(f"'{text}': {node.id} is not known. The formula takes {f'{variable}, ' if variable else ''}numbers, pi, {', '.join(_KNOWN)}.")
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            s, f = build(node.operand)
            return (f"(-{s})", lambda x: -f(x)) if isinstance(node.op, ast.USub) else (s, f)
        if isinstance(node, ast.BinOp) and type(node.op) in ops:
            (a, f), (b, h), (sign, do) = build(node.left), build(node.right), ops[type(node.op)]
            return f"({a}{sign}{b})", lambda x: do(f(x), h(x))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
            name = _OTHER_NAMES.get(node.func.id, node.func.id)
            if name in _KNOWN:
                args = [build(a) for a in node.args]
                if len(args) != (2 if name == "hypot" else 1):
                    raise SwError(f"'{text}': {node.func.id} takes {'two values' if name == 'hypot' else 'one value'}.")
                do = abs if name == "abs" else getattr(math, name)
                inner = [a[0] for a in args]
                return (_MADE_OF[name].format(*inner) if name in _MADE_OF else f"{_IN_SOLIDWORKS.get(name, name)}({inner[0]})"), lambda x: do(*(a[1](x) for a in args))
            raise SwError(f"'{text}': SolidWorks has no function {node.func.id}; there are {', '.join(_KNOWN)}.")
        raise SwError(f"'{text}': {type(node).__name__} is not allowed in a formula.")

    written, value = build(tree.body)

    def f(x: float) -> float:
        try:
            v = value(x)
            if isinstance(v, complex) or not math.isfinite(v):
                raise ValueError
        except (ValueError, ArithmeticError):
            raise SwError(f"'{text}' has no value" + (f" at {variable} = {x:g}." if variable else ".")) from None
        return v

    return written, f


def clockwise(direction: object, what: str, default: str = "ccw") -> bool:
    """Whether a direction as the caller gives it is clockwise: 'cw' or 'ccw', or the word written out."""
    word = default if direction is None or direction == "" else direction
    word = re.sub(r"[\s_-]", "", word.lower()) if isinstance(word, str) else None
    if word in ("cw", "clockwise"):
        return True
    if word in ("ccw", "counterclockwise", "anticlockwise"):
        return False
    raise SwError(f"{what}: direction is 'ccw' (counterclockwise) or 'cw' (clockwise), not {direction!r}.")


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
        if t == "arc" or t == "slot" and e.get("center") is not None:
            out["direction"] = "cw" if (e.get("direction") or "ccw").lower() == "ccw" else "ccw"
        if t in ("airfoil", "dxf", "ellipse", "polygon", "bolt_circle"):
            key = "start_angle" if t == "bolt_circle" else "angle"
            default = 90 if t == "polygon" else 0
            a = out.get(key, default)
            out[key] = (180 - a) if sx < 0 else -a
        if t in ("airfoil", "dxf"):  # turning alone would put the camber on the wrong side
            out["flip"] = not out.get("flip", False)
    elif sx < 0 and sy < 0 and t in ("airfoil", "dxf", "ellipse", "polygon", "bolt_circle"):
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
        (n, r), a0 = polygon_radius(e), math.radians(e.get("angle", 90))
        return polar(e["center"], r, [a0 + 2 * math.pi * k / n for k in range(n)])
    if t == "circle_grid":
        o, (nx, ny), (dx, dy) = e["origin"], e.get("count") or (1, 1), e.get("pitch") or (0, 0)
        return [(o[0] + i * dx, o[1] + j * dy) for i in (0, nx - 1) for j in (0, ny - 1)]
    if t == "ellipse":
        a = math.radians(e.get("angle", 0))
        return [p for r, q in ((e["radius_x"], a), (e["radius_y"], a + math.pi / 2)) for p in polar(e["center"], r, [q, q + math.pi])]
    if t == "arc" or t == "slot" and e.get("center") is not None:
        c, s, f = e["center"], e["start"], e["end"]
        if (e.get("direction") or "ccw").lower() == "cw":
            s, f = f, s
        a = math.atan2(s[1] - c[1], s[0] - c[0])
        sweep = (math.atan2(f[1] - c[1], f[0] - c[0]) - a) % (2 * math.pi)
        return [tuple(s), tuple(f), *polar(c, math.dist(c, s), [a + sweep / 2])]
    if t == "airfoil":
        return airfoil_loop(e.get("_section") or str(e.get("naca", "0012")), e["chord"], tuple(e["origin"]), e.get("angle", 0), 6, bool(e.get("flip")))
    if t == "dxf":
        marks = []
        for c in placed_curves(e["_curves"] + e.get("_broken", []), tuple(e.get("at") or (0, 0)), e.get("angle", 0), bool(e.get("flip"))):
            # one for each curve, the same whichever way it runs: its points in pairs from both ends, by their sums and by
            # products of their differences, which do not change when all differences change their sign
            p, q, mid, r, s = curve_marks(c)
            ways = (s[0] - p[0], s[1] - p[1], r[0] - q[0], r[1] - q[1])
            size = math.hypot(*ways) or 1.0
            marks.append((*mid, p[0] + s[0], p[1] + s[1], q[0] + r[0], q[1] + r[1], *(a * b / size for a in ways for b in ways)))
        return marks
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
    if (e.get("type") or "").lower() == "equation":
        raise SwError("a curve from an equation cannot be mirrored; give the mirror image as an equation of its own, or draw half and use modify_sketch mirror.")
    base = dict(e)
    base.pop("mirror")
    if base.get("direction") is not None:  # one spelling, for its copies to turn round
        base["direction"] = "cw" if clockwise(base["direction"], str(e.get("type"))) else "ccw"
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


def _ellipse_run(c: tuple, a: tuple, b: tuple, start: tuple | None = None, end: tuple | None = None, ccw: bool = True) -> tuple[Callable[[float], tuple[float, float]], list[float], float, float]:
    """An ellipse, or the part of it from start to end, given by its centre and an end of each axis: its points by the angle
    from the first axis (as a circle before it was pressed flat), the angles where it is upright and level, the angle at
    its start, and how far it goes from there, below 0 clockwise."""
    ux, uy = a[0] - c[0], a[1] - c[1]
    k = math.dist(b, c) / math.hypot(ux, uy)
    vx, vy = -uy * k, ux * k  # the other axis, on the counterclockwise side whichever of its ends was given

    def angle(p: tuple) -> float:
        x, y = p[0] - c[0], p[1] - c[1]
        return math.atan2((x * vx + y * vy) / k**2, x * ux + y * uy)

    at = lambda t: (c[0] + ux * math.cos(t) + vx * math.sin(t), c[1] + uy * math.cos(t) + vy * math.sin(t))  # noqa: E731
    first, sweep = 0.0, 2 * math.pi
    if start is not None and end is not None:
        first, sweep = angle(start), (angle(end) - angle(start)) % (2 * math.pi)
        if not ccw:
            sweep -= 2 * math.pi
    return at, [math.atan2(vx, ux), math.atan2(vy, uy)], first, sweep


def ellipse_path(*ellipse, steps: int = 72) -> list[tuple[float, float]]:
    """Points along an ellipse as `_ellipse_run` takes it, `steps` of them to a whole turn; the middle one is halfway."""
    at, _, first, sweep = _ellipse_run(*ellipse)
    n = 2 * max(1, math.ceil(steps * abs(sweep) / (4 * math.pi) - 1e-9))
    path = [at(first + sweep * k / n) for k in range(n + 1)]
    if len(ellipse) > 3:  # the ends as they are, for outlines to close there
        path[0], path[-1] = ellipse[3], ellipse[4]
    return path


def ellipse_reach(*ellipse) -> list[tuple[float, float]]:
    """Points of an ellipse that its bounding box goes through, like arc_reach."""
    at, tips, first, sweep = _ellipse_run(*ellipse)
    way = 1 if sweep > 0 else -1
    return [at(t) for q in tips for t in (q, q + math.pi) if way * (t - first) % (2 * math.pi) <= abs(sweep)] + list(ellipse[3:5])


def dist_to_polyline(p: tuple[float, float], pts: list[tuple[float, float]]) -> float:
    if len(pts) == 1:
        return math.dist(p, pts[0])
    return min(dist_to_line(p, pts[i], pts[i + 1]) for i in range(len(pts) - 1))


# ---------------------------------------------------------------------------------------------- faults of an outline

# A segment's shape, as dist_to_line, dist_to_arc and dist_to_polyline take it:
# ("line", a, b), ("arc", centre, radius, start, end, ccw) with start and end None for a circle, or ("poly", points)
Shape = tuple

TOUCH = 1e-5  # mm: ends closer than this are one point; SolidWorks joins them too


def _ends(shape: Shape) -> list[tuple]:
    if shape[0] == "line":
        return [shape[1], shape[2]]
    if shape[0] == "arc":
        return [] if shape[3] is None else [shape[3], shape[4]]
    return [] if math.dist(shape[1][0], shape[1][-1]) < TOUCH else [shape[1][0], shape[1][-1]]


def _box(shape: Shape) -> tuple[float, float, float, float]:
    pts = arc_reach(*shape[1:]) if shape[0] == "arc" else shape[1:] if shape[0] == "line" else shape[1]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def _away(p: tuple, shape: Shape) -> float:
    return {"line": dist_to_line, "arc": dist_to_arc, "poly": dist_to_polyline}[shape[0]](p, *shape[1:])


def _line_meets_line(a: tuple, b: tuple, c: tuple, d: tuple) -> list[tuple]:
    ux, uy, vx, vy = b[0] - a[0], b[1] - a[1], d[0] - c[0], d[1] - c[1]
    det = ux * vy - uy * vx
    if abs(det) < 1e-12 * max(math.hypot(ux, uy) * math.hypot(vx, vy), 1e-30):
        return []
    t = ((c[0] - a[0]) * vy - (c[1] - a[1]) * vx) / det
    return [(a[0] + t * ux, a[1] + t * uy)]


def _line_meets_circle(a: tuple, b: tuple, c: tuple, r: float) -> list[tuple]:
    size = math.dist(a, b)
    if size == 0:
        return []
    ux, uy = (b[0] - a[0]) / size, (b[1] - a[1]) / size
    t = (c[0] - a[0]) * ux + (c[1] - a[1]) * uy
    foot = (a[0] + t * ux, a[1] + t * uy)
    d = math.dist(foot, c)
    if d > r + TOUCH:
        return []
    h = math.sqrt(max(r * r - d * d, 0.0))
    return [(foot[0] + k * ux, foot[1] + k * uy) for k in ((-h, h) if d < r - TOUCH else (0.0,))]


def _circles_meet(c: tuple, r: float, k: tuple, q: float) -> list[tuple]:
    d = math.dist(c, k)
    if d < TOUCH or d > r + q + TOUCH or d < abs(r - q) - TOUCH:
        return []
    ux, uy = (k[0] - c[0]) / d, (k[1] - c[1]) / d
    t = (d * d + r * r - q * q) / (2 * d)
    h = math.sqrt(max(r * r - t * t, 0.0))
    if abs(d - r - q) < TOUCH or abs(d - abs(r - q)) < TOUCH:  # they touch
        h = 0.0
    return [(c[0] + t * ux - m * uy, c[1] + t * uy + m * ux) for m in ((-h, h) if h else (0.0,))]


def _meet(a: Shape, b: Shape) -> list[tuple]:
    """Points where two segments cross or touch, their ends included; none for segments that run along each other."""
    if a[0] == "poly" or b[0] == "poly":
        if a[0] != "poly":
            a, b = b, a
        x0, y0, x1, y1 = _box(b)
        out = []
        for p, q in zip(a[1], a[1][1:]):
            if min(p[0], q[0]) <= x1 + TOUCH and max(p[0], q[0]) >= x0 - TOUCH and min(p[1], q[1]) <= y1 + TOUCH and max(p[1], q[1]) >= y0 - TOUCH:
                out += _meet(("line", p, q), b)
        return out
    if a[0] == b[0] == "line":
        pts = _line_meets_line(*a[1:], *b[1:])
    elif a[0] == b[0]:
        pts = _circles_meet(*a[1:3], *b[1:3])
    else:
        a, b = (a, b) if a[0] == "line" else (b, a)
        pts = _line_meets_circle(*a[1:], *b[1:3])
    return [p for p in pts if _away(p, a) < TOUCH and _away(p, b) < TOUCH]


def _along(a: Shape, b: Shape) -> bool:
    """Whether two segments lie on each other for part of their length."""
    if a[0] != b[0]:
        return False
    if a[0] == "line":
        (p, q), (c, d) = a[1:], b[1:]
        size = math.dist(p, q)
        if size < TOUCH:
            return False
        ux, uy = (q[0] - p[0]) / size, (q[1] - p[1]) / size
        if max(abs((e[0] - p[0]) * uy - (e[1] - p[1]) * ux) for e in (c, d)) > TOUCH:
            return False
        t = sorted((e[0] - p[0]) * ux + (e[1] - p[1]) * uy for e in (c, d))
        return min(size, t[1]) - max(0.0, t[0]) > 10 * TOUCH
    if a[0] == "arc":
        if math.dist(a[1], b[1]) > TOUCH or abs(a[2] - b[2]) > TOUCH:
            return False
        (p, u), (q, v) = turn(a), turn(b)
        shift = (q - p) % (2 * math.pi)
        both = max(0.0, min(u, shift + v) - shift) + max(0.0, min(u, shift + v - 2 * math.pi))
        return both * a[2] > 10 * TOUCH
    return all(dist_to_polyline(p, b[1]) < 1e-3 for p in a[1][:: max(len(a[1]) // 12, 1)])


def turn(arc: Shape) -> tuple[float, float]:
    """Where an arc starts and how far it goes counterclockwise, in radians."""
    _, c, _, s, e, ccw = arc
    if s is None:
        return 0.0, 2 * math.pi
    if not ccw:
        s, e = e, s
    a = math.atan2(s[1] - c[1], s[0] - c[0])
    return a, (math.atan2(e[1] - c[1], e[0] - c[0]) - a) % (2 * math.pi)


def on_both_sides(shapes: list[Shape], a: tuple, b: tuple) -> bool:
    """Whether segments lie on both sides of the line through a and b, as a profile must not about its axis."""
    size = math.dist(a, b)
    nx, ny = (a[1] - b[1]) / size, (b[0] - a[0]) / size
    far = []
    for s in shapes:
        pts = list(s[1:] if s[0] == "line" else _ends(s) if s[0] == "arc" else s[1])
        if s[0] == "arc":
            pts += [p for k in (s[2], -s[2]) if _away(p := (s[1][0] + k * nx, s[1][1] + k * ny), s) < TOUCH]
        far += [(p[0] - a[0]) * nx + (p[1] - a[1]) * ny for p in pts]
    return min(far, default=0) < -TOUCH and max(far, default=0) > TOUCH


def outline_faults(shapes: dict[int, Shape]) -> dict[str, list[dict]]:
    """Why segments do not make clean outlines (mm): ends that meet nothing, points where more than two ends meet, places
    where segments cross or touch away from their ends, and segments drawn over each other. Keys are the segments' numbers."""
    places: list[tuple[tuple, list[int]]] = []  # a point, and the segments with an end there (twice for one that returns)
    for i, s in shapes.items():
        for p in _ends(s):
            here = next((at for at in places if math.dist(at[0], p) < TOUCH), None)
            if here is None:
                places.append((p, [i]))
            else:
                here[1].append(i)
    out: dict[str, list[dict]] = {"open_ends": [], "branches": [], "crossings": [], "duplicates": []}
    for p, who in places:
        if len(who) == 1:
            i = who[0]
            row: dict = {"at": p, "segment": i}
            # the other end of the same line says nothing, that of a nearly closed arc or spline does
            if near := [(math.dist(p, q), q) for q, at in places if q is not p and (i not in at or shapes[i][0] != "line")]:
                row["gap"], row["nearest_end"] = min(near)
            joined = {k for _, at in places if i in at for k in at}
            if beside := [(_away(p, s), k) for k, s in shapes.items() if k not in joined]:
                gap, k = min(beside)
                if gap < row.get("gap", math.inf) - TOUCH:  # it stops short of the middle of a segment, or on it
                    row["nearest_segment"], row["segment_gap"] = k, gap
            out["open_ends"].append(row)
        elif len(who) > 2:
            out["branches"].append({"at": p, "segments": who})
    boxes = {i: _box(s) for i, s in shapes.items()}
    for i, j in itertools.combinations(shapes, 2):
        a, b = boxes[i], boxes[j]
        if a[0] > b[2] + TOUCH or b[0] > a[2] + TOUCH or a[1] > b[3] + TOUCH or b[1] > a[3] + TOUCH:
            continue
        if _along(shapes[i], shapes[j]) or _along(shapes[j], shapes[i]):
            out["duplicates"].append({"segments": [i, j]})
            continue
        # an end that lies on the other segment is among the open ends already
        shared = [p for p, who in places if i in who and j in who or len(who) == 1 and who[0] in (i, j)]
        seen: list[tuple] = []
        for p in _meet(shapes[i], shapes[j]):
            if all(math.dist(p, q) > 0.01 for q in shared + seen):  # segments that meet smoothly come close before they meet
                seen.append(p)
                out["crossings"].append({"at": p, "segments": [i, j]})
    return out


# ---------------------------------------------------------------------------------------------- curves of a drawing

Point = tuple[float, float]

# What an outline from a file is made of. Lines and arcs are the shapes above; besides them there are
# ("ellipse", centre, a, b, start, end, ccw) with a and b from the centre to the ends of its axes, start and end None for all of it,
# ("spline", degree, knots, points, weights) with weights None for a plain B-spline, and ("through", points)
Curve = tuple


def ellipse_turn(c: Curve) -> tuple[float, float]:
    """Where an ellipse starts and how far it goes, in the angle t of centre + a cos t + b sin t; below 0 against t."""
    _, m, a, b, s, e, ccw = c
    if s is None:
        return 0.0, 2 * math.pi

    def angle(p: Point) -> float:
        x, y = p[0] - m[0], p[1] - m[1]
        return math.atan2((x * b[0] + y * b[1]) / (b[0] ** 2 + b[1] ** 2), (x * a[0] + y * a[1]) / (a[0] ** 2 + a[1] ** 2))

    t0, t1 = angle(s), angle(e)
    if ccw == (a[0] * b[1] - a[1] * b[0] > 0):
        return t0, (t1 - t0) % (2 * math.pi)
    return t0, -((t0 - t1) % (2 * math.pi))


def _on_ellipse(c: Curve, t: float) -> Point:
    _, m, a, b, *_ = c
    return m[0] + a[0] * math.cos(t) + b[0] * math.sin(t), m[1] + a[1] * math.cos(t) + b[1] * math.sin(t)


def _on_spline(s: Curve, u: float) -> Point:
    """A point of a B-spline (de Boor), rational ones in coordinates multiplied by their weights."""
    _, deg, knots, pts, w = s
    k = min(max(bisect.bisect_right(knots, u) - 1, deg), len(pts) - 1)
    while k > deg and knots[k] == knots[k + 1]:  # the end of the last piece
        k -= 1
    d = [(pts[j][0] * q, pts[j][1] * q, q) for j in range(k - deg, k + 1) for q in ((w[j] if w else 1.0),)]
    for r in range(1, deg + 1):
        for j in range(deg, r - 1, -1):
            lo, hi = knots[j + k - deg], knots[j + 1 + k - r]
            t = (u - lo) / (hi - lo)
            d[j] = tuple(p + t * (q - p) for p, q in zip(d[j - 1], d[j]))
    return d[deg][0] / d[deg][2], d[deg][1] / d[deg][2]


def curve_ends(c: Curve) -> list[Point]:
    """The two ends of a curve; none for a circle and a whole ellipse."""
    if c[0] == "line":
        return [c[1], c[2]]
    if c[0] in ("arc", "ellipse"):
        s, e = (c[3], c[4]) if c[0] == "arc" else (c[4], c[5])
        return [] if s is None else [s, e]
    pts = c[3] if c[0] == "spline" else c[1]
    return [pts[0], pts[-1]]


def curve_point(c: Curve, k: float) -> Point:
    """A point of a curve, k from 0 at its start to 1 at its end; of a curve known only by points it goes through, one of those or between two."""
    if c[0] == "line":
        return c[1][0] + k * (c[2][0] - c[1][0]), c[1][1] + k * (c[2][1] - c[1][1])
    if c[0] == "arc":
        a, size = turn(c)
        a = a + k * size if c[5] else a + (1 - k) * size
        return c[1][0] + c[2] * math.cos(a), c[1][1] + c[2] * math.sin(a)
    if c[0] == "ellipse":
        t, size = ellipse_turn(c)
        return _on_ellipse(c, t + k * size)
    if c[0] == "spline":
        lo, hi = c[2][c[1]], c[2][len(c[3])]
        return _on_spline(c, lo + k * (hi - lo))
    at = k * (len(c[1]) - 1)
    i = min(int(at), len(c[1]) - 2)
    return tuple(p + (at - i) * (q - p) for p, q in zip(c[1][i], c[1][i + 1]))


def curve_turn(c: Curve) -> float:
    """How far an arc or an ellipse goes round, in radians, whichever way it runs."""
    return turn(c)[1] if c[0] == "arc" else abs(ellipse_turn(c)[1])


def curve_marks(c: Curve) -> list[Point]:
    """Five points that tell a curve from others of its type, in reverse order when it runs the other way: its ends, its middle
    and two between them, at no simple fraction, where a wave and its mirror image might cross. A circle and a whole ellipse
    begin anywhere: they are known by the centre and the length of their axes, an ellipse also by both ends of the longer one."""
    if ends := curve_ends(c):
        return [ends[0], *(curve_point(c, k) for k in (0.23, 0.5, 0.77)), ends[1]]
    m = c[1]
    if c[0] == "arc":
        return [m, (m[0] + c[2], m[1]), m, (m[0] + c[2], m[1]), m]
    beside = (m[0] + math.hypot(*c[3]), m[1])
    return [(m[0] + c[2][0], m[1] + c[2][1]), beside, m, beside, (m[0] - c[2][0], m[1] - c[2][1])]


def split_spline(s: Curve, u: float) -> list[Curve]:
    """A B-spline cut at a parameter: the pieces before and after it, or only one where nothing is left of the other. The curve
    stays what it is: the knot is put in until the curve goes through one of its points (Boehm)."""
    _, deg, knots, pts, w = s
    lo, hi, knots = knots[deg], knots[len(pts)], list(knots)
    d = [(p[0] * q, p[1] * q, q) for p, q in zip(pts, w or [1.0] * len(pts))]
    while (n := knots.count(u)) < deg:
        k = max(i for i, v in enumerate(knots) if v <= u)
        mixed = []
        for i in range(k - deg + 1, k - n + 1):
            t = (u - knots[i]) / (knots[i + deg] - knots[i])
            mixed.append(tuple(p + t * (q - p) for p, q in zip(d[i - 1], d[i])))
        d = d[:k - deg + 1] + mixed + d[k - n:]
        knots.insert(k + 1, u)
    j = knots.index(u)

    def piece(knots: list[float], d: list[tuple]) -> Curve:
        return "spline", deg, tuple(knots), tuple((x / q, y / q) for x, y, q in d), tuple(q for *_, q in d) if w else None

    twice = knots.count(u) > deg  # then the pieces need not even meet there
    before, after = (knots[:j + deg] + [u], d[:j]), ([u] * (not twice) + knots[j:], d[j if twice else j - 1:])
    return [piece(*x) for x, there in ((before, u > lo), (after, u < hi)) if there]


def circle_through(a: Point, b: Point, c: Point) -> Point | None:
    """The centre of the circle through three points; None when they lie in a line."""
    ux, uy, vx, vy = b[0] - a[0], b[1] - a[1], c[0] - a[0], c[1] - a[1]
    det = 2 * (ux * vy - uy * vx)
    uu, vv = ux * ux + uy * uy, vx * vx + vy * vy
    if abs(det) < 1e-9 * (uu + vv):
        return None
    return a[0] + (vy * uu - uy * vv) / det, a[1] + (ux * vv - vx * uu) / det


def curves_box(curves: list[Curve]) -> tuple[float, float, float, float]:
    """The smallest upright rectangle round curves: x and y of its lower left and its upper right corner."""
    pts: list[Point] = []
    for c in curves:
        pts += curve_ends(c)
        if c[0] == "arc":
            pts += arc_reach(*c[1:])
        elif c[0] == "ellipse":
            t0, size = ellipse_turn(c)
            for k in (0, 1):  # where it is upright, and where it is level
                t = math.atan2(c[3][k], c[2][k])
                pts += [_on_ellipse(c, q) for q in (t, t + math.pi) if c[4] is None or (q - t0 if size > 0 else t0 - q) % (2 * math.pi) <= abs(size)]
        elif c[0] == "through":
            pts += c[1]
    # a spline stays within its points, so only those with points beyond the rest need a search
    ways = [lambda p, x=x, y=y: p[0] * x + p[1] * y for x, y in ((1, 0), (-1, 0), (0, 1), (0, -1))]
    most = [max(map(reach, pts)) for reach in ways]
    for c in (c for c in curves if c[0] == "spline"):
        n, on = 8 * len(c[3]), []
        for k, reach in enumerate(ways):
            if max(map(reach, c[3])) <= most[k]:
                continue
            on = on or [curve_point(c, i / n) for i in range(n + 1)]
            i = max(range(n + 1), key=lambda i: reach(on[i]))
            lo, hi = max(i - 1, 0) / n, min(i + 1, n) / n
            for _ in range(40):
                p, q = lo + (hi - lo) / 3, hi - (hi - lo) / 3
                lo, hi = (p, hi) if reach(curve_point(c, p)) < reach(curve_point(c, q)) else (lo, q)
            pts.append(curve_point(c, (lo + hi) / 2))
            most[k] = max(most[k], reach(pts[-1]))
    return min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts)


def placed_curves(curves: list[Curve], at: Point, angle_deg: float = 0.0, flip: bool = False) -> list[Curve]:
    """Curves turned counterclockwise about 0,0 and then moved there; `flip` turns them upside down (y to -y) first, which is what a mirror image needs."""
    ca, sa, up = math.cos(math.radians(angle_deg)), math.sin(math.radians(angle_deg)), -1 if flip else 1
    turned = lambda p: (p[0] * ca - up * p[1] * sa, p[0] * sa + up * p[1] * ca)
    moved = lambda p: None if p is None else (at[0] + p[0] * ca - up * p[1] * sa, at[1] + p[0] * sa + up * p[1] * ca)
    out = []
    for c in curves:
        if c[0] == "line":
            out.append(("line", moved(c[1]), moved(c[2])))
        elif c[0] == "arc":
            out.append(("arc", moved(c[1]), c[2], moved(c[3]), moved(c[4]), c[5] if c[3] is None else c[5] != flip))
        elif c[0] == "ellipse":
            out.append(("ellipse", moved(c[1]), turned(c[2]), turned(c[3]), moved(c[4]), moved(c[5]), c[6] if c[4] is None else c[6] != flip))
        elif c[0] == "spline":
            out.append((*c[:3], tuple(map(moved, c[3])), c[4]))
        else:
            out.append(("through", tuple(map(moved, c[1]))))
    return out


def letter_line(points: Points, closed: bool, away: float) -> list[tuple[float, float, float, float]]:
    """The line letters stand on beside a curve, `away` to its left (below 0: to its right). The curve is given by many
    points, the first one again at the end if it is closed. Rows of running length, x, y and direction (radians, without jumps)."""
    n = len(points) - 1
    rows: list[tuple[float, float, float, float]] = []
    for i, p in enumerate(points):
        a, b = (points[(i - 1) % n], points[(i + 1) % n]) if closed else (points[max(i - 1, 0)], points[min(i + 1, n)])
        dx, dy = b[0] - a[0], b[1] - a[1]
        if not closed and i in (0, n) and n > 1:  # a chord points along the middle of its arc: carry on from the next one to the end
            q, r = (points[0], points[2]) if i == 0 else (points[n - 2], points[n])
            ex, ey = r[0] - q[0], r[1] - q[1]
            turn = 2 * math.atan2(ex * dy - ey * dx, ex * dx + ey * dy)
            dx, dy = ex * math.cos(turn) - ey * math.sin(turn), ex * math.sin(turn) + ey * math.cos(turn)
        angle = math.atan2(dy, dx)
        if rows:
            angle = rows[-1][3] + (angle - rows[-1][3] + math.pi) % (2 * math.pi) - math.pi
        q = (p[0] - away * math.sin(angle), p[1] + away * math.cos(angle))
        s = 0.0
        if rows:
            s, x, y, _ = rows[-1]
            if (q[0] - x) * math.cos(angle) + (q[1] - y) * math.sin(angle) > 0:  # inside a bend tighter than `away` the line runs back: no room there
                s += math.dist(q, (x, y))
        rows.append((s, *q, angle))
    return rows


def at_length(rows: list[tuple[float, float, float, float]], s: float, closed: bool = False) -> tuple[float, float, float]:
    """x, y and direction at a running length of a line from letter_line; a closed one goes round again."""
    if closed:
        s %= rows[-1][0]
    i = min(max(bisect.bisect_right(rows, s, key=lambda r: r[0]) - 1, 0), len(rows) - 2)
    a, b = rows[i], rows[i + 1]
    k = (s - a[0]) / (b[0] - a[0]) if b[0] > a[0] else 0.0
    return tuple(p + k * (q - p) for p, q in zip(a[1:], b[1:]))


def bend_to_letters(rows: list[tuple[float, float, float, float]], s0: float, s1: float, closed: bool = False) -> tuple[float, float]:
    """The smallest radius between two running lengths where the line bends towards the letters on its left, and where it bends away from them."""
    total, tight = rows[-1][0], [math.inf, math.inf]
    for a, b in zip(rows, rows[1:]):
        mid, bend = (a[0] + b[0]) / 2, b[3] - a[3]
        if abs(bend) > 1e-9 and any(s0 <= mid + k * total <= s1 for k in ((-1, 0, 1) if closed else (0,))):
            tight[bend < 0] = min(tight[bend < 0], (b[0] - a[0]) / abs(bend))
    return tight[0], tight[1]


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
            others = [s for s in touching[nxt] if s != seg] if len(touching[nxt]) == 2 else []  # none for a circle, which meets itself: a chain of its own
            if not others or others[0] in used:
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
                       room: dict[str, float] | None = None, spare: dict[str, float] | None = None) -> dict[str, tuple[float, float]]:
    """New text positions for linear dimensions around a drawing view, packed in rows by side.

    `dims` are (name, length on the sheet, (x, y) text position, vertical[, depth[, span]]) and `outline` is
    (x0, y0, x1, y1); depth is how far the text reaches across the row (its width when horizontal text labels a
    vertical dimension), and a side's rows are at least the largest depth plus `clearance` apart. `room` caps
    how far each side may reach (the gap to a neighbouring view or the sheet edge): rows are squeezed to fit,
    but never closer than `spacing`; the longest dimensions of a side that is still too full go to the opposite
    one while that has room for them, or `spare` room where that is given: what the dimensions of other views leave.
    Horizontal dimensions go above or below the view (the side their text is on), vertical ones left or right.
    Each side is filled in rows `spacing` apart, shortest first, each dimension in the nearest row where it
    does not overlap another along the row; its span is (from, to), or its length, centred on the text. Dimensions
    whose text sits inside the outline across the row direction are left where they are. The text keeps its
    position along the dimension line.
    """
    x0, y0, x1, y1 = outline
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    sides: dict[str, list[tuple[float, str, tuple[float, float]]]] = {"top": [], "bottom": [], "left": [], "right": []}
    depth: dict[str, float] = {}
    spans: dict[str, tuple[float, float]] = {}
    for item in dims:
        name, length, (x, y), vertical = item[:4]
        depth[name] = item[4] if len(item) > 4 else 0.0
        c = y if vertical else x
        spans[name] = item[5] if len(item) > 5 else (c - length / 2, c + length / 2)
        if vertical:
            if x0 <= x <= x1:
                continue
            sides["right" if x > cx else "left"].append((length, name, (x, y)))
        else:
            if y0 <= y <= y1:
                continue
            sides["top" if y > cy else "bottom"].append((length, name, (x, y)))

    def in_rows(items: list[tuple[float, str, tuple[float, float]]]) -> tuple[list[tuple[str, int, float, float]], int]:
        """Each dimension with its row, and how many rows there are."""
        rows: list[list[tuple[float, float]]] = []
        placed: list[tuple[str, int, float, float]] = []
        for _, name, (x, y) in sorted(items):
            span = spans[name][0] - gap, spans[name][1] + gap
            k = next((i for i, row in enumerate(rows) if all(span[1] <= a + 1e-9 or span[0] >= b - 1e-9 for a, b in row)), len(rows))
            if k == len(rows):
                rows.append([])
            rows[k].append(span)
            placed.append((name, k, x, y))
        return placed, len(rows)

    def too_full(side: str, items: list[tuple], room: dict[str, float] | None) -> bool:
        # a deep text, one that reads across its line, stands half on either side of the line
        return bool(items) and room is not None and side in room and in_rows(items)[1] * spacing + max(depth[n] for _, n, _ in items) / 2 > room[side] + 1e-9

    for side, other in (("top", "bottom"), ("bottom", "top"), ("left", "right"), ("right", "left")):
        free = {**(room or {}), **(spare or {})}
        while too_full(side, sides[side], room) and other in free and not too_full(other, [*sides[other], longest := max(sides[side])], free):
            sides[side].remove(longest)
            sides[other].append(longest)
            room = {**room, other: free[other]}  # its rows are squeezed into that as well
    out: dict[str, tuple[float, float]] = {}
    for side, items in sides.items():
        placed, count = in_rows(items)
        pitch = max([spacing] + [depth[n] + clearance for _, n, _ in items])
        if room and side in room and count:
            # the outermost row's text must stay inside the room
            pitch = max(spacing, min(pitch, (room[side] - max(depth.get(n, 0.0) for _, n, _ in items)) / count))
        for name, k, x, y in placed:
            d = pitch * (k + 1)
            out[name] = {"top": (x, y1 + d), "bottom": (x, y0 - d), "right": (x1 + d, y), "left": (x0 - d, y)}[side]
    return out


def spread(wanted: list[float], sizes: list[float], low: float, high: float, gap: float) -> list[float] | None:
    """Lower edges for a column of texts in the given order from the bottom up, `sizes` high and `gap` apart between `low` and
    `high`, with their centres as near those wanted as that allows; None when they do not fit."""
    if sum(sizes) + gap * (len(sizes) - 1) > high - low + 1e-12:
        return None
    groups: list[list[float]] = []  # texts that touch and move together: how many, their lower edge, their height
    for centre, size in zip(wanted, sizes):
        groups.append([1, centre - size / 2, size])
        while len(groups) > 1 and groups[-2][1] + groups[-2][2] + gap > groups[-1][1]:
            n, y, height = groups.pop()
            below = groups[-1]
            below[1] = (below[1] * below[0] + (y - below[2] - gap) * n) / (below[0] + n)
            below[0] += n
            below[2] += gap + height
    out: list[float] = []
    for n, y, height in groups:
        y = min(max(y, low), high - height)
        for size in sizes[len(out):len(out) + int(n)]:
            y = max(y, out[-1] + sizes[len(out) - 1] + gap) if out else y  # a group moved up from the lower end pushes the next
            out.append(y)
            y += size + gap
    top = high
    for i in range(len(out) - 1, -1, -1):  # and one moved down from the upper end the ones below it
        out[i] = min(out[i], top - sizes[i])
        top = out[i] - gap
    return out


def lines_cross(p: tuple, q: tuple, r: tuple, s: tuple) -> bool:
    """Whether the line p-q crosses r-s; meeting at an end is no crossing."""
    def side(a: tuple, b: tuple, c: tuple) -> float:
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    return side(p, q, r) * side(p, q, s) < 0 and side(r, s, p) * side(r, s, q) < 0


def place_labels(items: list[tuple[str, tuple[float, float], float, float]], outline: tuple[float, float, float, float],
                 area: tuple[float, float, float, float], taken: list[tuple], gap: float = 0.003, off: float = 0.01,
                 lines: list[tuple[tuple, tuple]] | None = None, walls: list[tuple[tuple, tuple]] | None = None) -> dict[str, tuple[float, float]]:
    """Lower left corners for texts with leaders, in columns beside a drawing view in the order of their features, so that
    the leaders do not cross.

    `items` are (name, (x, y) of the feature the leader points at, width, height); `area` is where texts may stand and `taken`
    what is there already. Each text goes `off` from the outline on the side nearest its feature that has room, the ones on the
    left ending in line. A full side hands the text whose feature is nearest the other side over to that one; what finds no
    place on either is left out of the result.

    With `lines` (dimension lines that stay) this is one way of several: the texts can also stand all on one side, or one by
    one in the gaps between `taken`, somewhat higher or lower than their features where a leader can go round the end of a line.
    Of these it is the one that leaves out the fewest texts, then the one whose leaders cross the fewest of each other and of
    `walls` (leaders, texts and views that stay), and then the fewest lines."""
    x0, y0, x1, y1 = outline
    middle = (y0 + y1) / 2

    def reach(side: str, width: float) -> tuple[float, float]:
        """From where to where a column of that width can stand on a side; nothing when low is above high."""
        a, b = (x1 + off, x1 + off + width) if side == "right" else (x0 - off - width, x0 - off)
        low, high = area[1], area[3]
        if a < area[0] - 1e-9 or b > area[2] + 1e-9:
            return high, low
        for t in taken:
            if t[0] < b + gap and a < t[2] + gap:
                if t[1] < middle:
                    low = max(low, t[3] + gap)
                if t[3] > middle:
                    high = min(high, t[1] - gap)
        return low, high

    def far(side: str, item: tuple) -> float:
        return x1 - item[1][0] if side == "right" else item[1][0] - x0

    def column(side: str, texts: list[tuple]) -> dict[str, tuple[float, float]] | None:
        if not texts:
            return {}
        width = max(t[2] for t in texts)
        low, high = reach(side, width)
        x = x1 + off if side == "right" else x0 - off
        texts = sorted(texts, key=lambda t: t[1][1])
        for _ in range(200):
            ys = spread([t[1][1] for t in texts], [t[3] for t in texts], low, high, gap)
            if ys is None:
                return None
            ends = [(x, y + t[3] / 2) for y, t in zip(ys, texts)]
            pair = next(((i, j) for i in range(len(texts)) for j in range(i) if lines_cross(texts[i][1], ends[i], texts[j][1], ends[j])), None)
            if pair is None:
                break
            i, j = pair
            texts[i], texts[j] = texts[j], texts[i]
        return {t[0]: (x if side == "right" else x - t[2], y) for y, t in zip(ys, texts)}

    def columns(first: str | None) -> dict[str, tuple[float, float]]:
        """In a column on both sides, or all on the side given while it has room."""
        sides: dict[str, list[tuple]] = {"right": [], "left": []}
        other = {"right": "left", "left": "right"}
        for item in items:
            fits = [side for side in sides if (r := reach(side, item[2]))[1] - r[0] >= item[3]]
            if fits:
                sides[first if first in fits else min(fits, key=lambda s: far(s, item))].append(item)
        placed = {}
        handed: set[str] = set()
        for side in ("right", "left", "right"):
            while (got := column(side, sides[side])) is None:
                most = max(sides[side], key=lambda t: far(side, t))
                sides[side].remove(most)
                if most[0] not in handed:
                    handed.add(most[0])
                    sides[other[side]].append(most)
            placed[side] = got
        return placed["left"] | placed["right"]

    def end(x: float, y: float, w: float, h: float) -> tuple[float, float]:
        """Where the leader meets a text: at its side towards the view."""
        return (x if x > x1 else x + w), y + h / 2

    def one_by_one() -> dict[str, tuple[float, float]]:
        out: dict[str, tuple[float, float]] = {}
        placed: dict[str, float] = {}  # the heights of those texts
        boxes, drawn = list(taken), list(walls or [])

        def way(item: tuple, x: float, y: float) -> tuple[int, int, float, float, float]:
            to = end(x, y, *item[2:])
            return sum(lines_cross(item[1], to, *s) for s in drawn), sum(lines_cross(item[1], to, *s) for s in lines or []), math.dist(item[1], to), x, y

        def past_ends(item: tuple, x: float) -> Iterator[float]:
            """Heights at which the leader passes the ends of the lines between its feature and a text at x, not far above or
            below the view: a line that is crossed is better than a leader across the sheet."""
            (fx, fy), w, h = item[1:]
            run = end(x, 0, w, h)[0] - fx
            for ex, ey in (e for s in [*drawn, *(lines or [])] for e in s):
                if run and 0.01 < (part := (ex - fx) / run) <= 1:
                    for beside in (max(gap, h), -max(gap, h)):  # the text can hang on its leader by any height of it
                        if y0 - 2 * off <= (y := fy + (ey + beside - fy) / part - h / 2) <= y1 + 2 * off:
                            yield y

        for item in sorted(items, key=lambda t: t[1][1]):  # from the bottom up, each above those that are on its side already
            name, feature, w, h = item
            free: list[tuple[float, float, float]] = []  # x of a text, and between which heights its lower edge can be there
            for x in (x1 + off, x0 - off - w):
                if x < area[0] - 1e-9 or x + w > area[2] + 1e-9:
                    continue
                beside = sorted((t for t in boxes if t[0] < x + w + gap and x < t[2] + gap), key=lambda t: t[1])
                low = max([area[1], *(out[n][1] + placed[n] + gap for n in out if (out[n][0] > x1) == (x > x1))])
                for top, above in [(t[1] - gap, t[3] + gap) for t in beside] + [(area[3], area[3])]:
                    if top - low >= h - 1e-12:
                        free.append((x, low, top - h))
                    low = max(low, above)
            ways = [way(item, x, min(max(feature[1] - h / 2, low), high)) for x, low, high in free]
            if ways and any(min(ways)[:2]):  # nearest to the feature every leader crosses a line: one that slants can go round its end
                ways += [way(item, x, y) for x in {f[0] for f in free} for y in past_ends(item, x) if any(f[0] == x and f[1] <= y <= f[2] for f in free)]
            if ways:
                *_, x, y = min(ways)
                out[name], placed[name] = (x, y), h
                boxes.append((x, y, x + w, y + h))
                drawn.append((feature, end(x, y, w, h)))
        return out

    def cost(spots: dict[str, tuple[float, float]]) -> tuple[int, int, int]:
        """How many texts found no place, how often the leaders of the others cross each other or a wall, and how often a line."""
        leaders = [(feature, end(*spots[name], w, h)) for name, feature, w, h in items if name in spots]
        return (len(items) - len(spots), sum(lines_cross(*a, *b) for i, a in enumerate(leaders) for b in [*(walls or []), *leaders[:i]]),
                sum(lines_cross(*a, *b) for a in leaders for b in lines or []))

    nearest = columns(None)
    return nearest if lines is None else min((nearest, one_by_one(), columns("right"), columns("left")), key=cost)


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


def cutting_plan(pieces: list[tuple[str, float]], stock: float, kerf: float) -> tuple[list[dict], list[tuple[str, float]]]:
    """How to cut pieces (name, length) from bars of one length: the longest first, each from the first bar with room for
    it. Every cut takes the kerf, a last piece that uses up the bar needs none. Returns the bars, those cut alike as one
    entry {bars, cuts: [{item, length, quantity}], offcut}, and the pieces longer than a bar."""
    bars: list[tuple[list[tuple[str, float]], float]] = []  # (pieces, length left after them and their cuts)
    too_long = [p for p in pieces if p[1] > stock + 1e-6]
    for piece in sorted((p for p in pieces if p[1] <= stock + 1e-6), key=lambda p: (-p[1], p[0])):
        i = next((i for i, (_, left) in enumerate(bars) if piece[1] <= left + 1e-6), len(bars))
        if i == len(bars):
            bars.append(([], stock))
        cut, left = bars[i]
        bars[i] = ([*cut, piece], left - piece[1] - kerf)
    out: list[dict] = []
    for cut, left in bars:
        cuts = [{"item": n, "length": v, "quantity": cut.count((n, v))} for n, v in dict.fromkeys(cut)]
        if alike := next((b for b in out if b["cuts"] == cuts), None):
            alike["bars"] += 1
        else:
            out.append({"bars": 1, "cuts": cuts, "offcut": max(0.0, round(left, 3))})
    return out, too_long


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
        cx = cy = 0.0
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
        area, (cx, cy), ixx, iyy, ixy = _outline_moments(outlines)
        fibres = [(x - cx, y - cy) for x, y in outlines[0][0]]
    sec = _properties(area, (cx, cy), ixx, iyy, ixy, fibres) | {
        "shear": _peak_shear(shape, d, (cx, cy), ixx, iyy, ixy), "shape": shape, "twist": _twist(shape, d), **_thin_wall_properties(shape, d)}
    return sec | {"wagner": _wagner(sec, d)}


def _outline_moments(outlines: list[tuple[list[tuple[float, float]], int]]) -> tuple[float, tuple[float, float], float, float, float]:
    """Area, centroid and centroidal Ixx, Iyy, Ixy of polygons that add (+1) or take away (-1), however they are turned."""
    tot = [0.0] * 6
    for pts, sign in outlines:
        m = _polygon_moments(pts)
        s = sign * (1 if m[0] > 0 else -1)
        tot = [u + s * v for u, v in zip(tot, m)]
    area, qx, qy, ixx, iyy, ixy = tot
    cx, cy = qy / area, qx / area
    return area, (cx, cy), ixx - area * cy * cy, iyy - area * cx * cx, ixy - area * cx * cy


def _properties(area: float, centroid: tuple[float, float], ixx: float, iyy: float, ixy: float, fibres: list[tuple[float, float]]) -> dict:
    mean, half = (ixx + iyy) / 2, math.hypot((ixx - iyy) / 2, ixy)
    imax, imin = mean + half, mean - half
    angle = 0.5 * math.degrees(math.atan2(-2 * ixy, ixx - iyy)) if half > 1e-12 * mean else 0.0
    return {"area": area, "centroid": centroid, "ixx": ixx, "iyy": iyy, "ixy": ixy, "imax": imax, "imin": imin,
            "principal_angle": angle, "r_min": math.sqrt(imin / area), "fibres": fibres}


def outline_properties(outer: list[tuple[float, float]], holes: list[list[tuple[float, float]]]) -> dict:
    """Section properties of any outline with holes, as polygons. What the bending needs only: peak shear, torsion constant
    and walls cannot be told from an outline, so they are missing here and are not checked."""
    area, (cx, cy), *inertia = _outline_moments([(outer, 1), *((h, -1) for h in holes)])
    return _properties(area, (cx, cy), *inertia, [(x - cx, y - cy) for x, y in outer])


def _peak_shear(shape: str, d: list[float], centroid: tuple[float, float], ixx: float, iyy: float, ixy: float) -> dict[str, float]:
    """Highest shear stress per newton of shear force (1/mm2) for a force through the shear centre along x and along y:
    V Q / (I t), with the walls cut square across, which peaks where the bending stress passes through zero."""
    if shape in ("round_tube", "round_bar"):
        r = d[0] / 2
        ri = r - d[1] if shape == "round_tube" else 0.0
        both = 2 / 3 * (r ** 3 - ri ** 3) / (ixx * 2 * (r - ri))
        return {"x": both, "y": both}
    if shape == "flat_bar":
        return {"x": 1.5 / (d[0] * d[1]), "y": 1.5 / (d[0] * d[1])}
    if shape in ("rect_tube", "square_tube"):
        w, h, t = (d[0], d[1], d[2]) if shape == "rect_tube" else (d[0], d[0], d[1])

        def tube(across: float, along: float, i: float) -> float:  # half of the tube: one wall across the force, two halves along it
            return (across * t * (along - t) / 2 + t * (along / 2 - t) ** 2) / (i * 2 * t)

        return {"x": tube(h, w, iyy), "y": tube(w, h, ixx)}
    det = ixx * iyy - ixy * ixy

    def leg(across: float, start: float, tip: float, own: float, other: float) -> float:
        """Peak in a leg that runs from the corner (`start`) to a free `tip`, `across` off the centroid: the bending stress
        grows by (own * s + other * across) / det along it, and the shear at a cut balances that of all beyond the cut."""
        zero = -other * across / own if own else math.inf
        cuts = [start] + ([zero] if min(start, tip) < zero < max(start, tip) else [])
        return max(abs(own * (tip * tip - s * s) / 2 + other * across * (tip - s)) / det for s in cuts)

    cx, cy = centroid
    if shape == "angle":
        a, b, t = d
        flat, up = (t / 2 - cy, t / 2 - cx, a - cx), (t / 2 - cx, t / 2 - cy, b - cy)
        return {"x": max(leg(*flat, ixx, -ixy), leg(*up, -ixy, ixx)), "y": max(leg(*flat, -ixy, iyy), leg(*up, iyy, -ixy))}
    h, b, t = d  # channel: the flanges share a force along them, the web takes one along it
    return {"x": leg(0.0, t / 2 - cx, b - cx, ixx, 0.0), "y": (b * t * (h - t) / 2 + t * (h / 2 - t) ** 2 / 2) / (ixx * t)}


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
        # The sectorial coordinate is linear along the walls, zero in the middle of the web: e hc / 2 where the web meets a flange and
        # (bc - e) hc / 2 of the other sign at the flange's tip. Signed for the top (y > 0) of a section turned from x towards y,
        # against bending that presses on the bottom, for the corners in the order of section_properties.
        tip, corner = -(bc - e) * hc / 2, e * hc / 2
        half = [corner, tip, tip, corner]
        return {"walls": [("web", hc, t, _HELD), ("flange", b, t, _FREE)], "torsion": ((t / 2 - e, 0.0), (hc + 2 * bc) * t ** 3 / 3, cw),
                "warping": [-w for w in half] + half[::-1]}
    return {"walls": []}


def _wagner(sec: dict, d: list[float]) -> float:
    """What bending about the strong axis does to the twisting stiffness of a profile that is not symmetric about that axis: with tension
    on the positive side of the weak axis a moment M adds M times this many mm to G J. It is the integral of v (u^2 + v^2) over the section by
    the strong moment of inertia, less twice the shear centre's v, in principal axes (AISC 360 F10 and its table C-F10.1 for angles: beta w)."""
    if sec["shape"] == "angle":
        a, b, t = d
        blocks = [(0.0, 0.0, a, t), (0.0, t, t, b)]
    elif sec["shape"] == "channel":
        h, b, t = d
        blocks = [(0.0, -h / 2, t, h / 2), (t, -h / 2, b, t - h / 2), (t, h / 2 - t, b, h / 2)]
    else:
        return 0.0
    (cx, cy), (sx, sy) = sec["centroid"], sec["torsion"][0]
    total, r = 0.0, math.sqrt(1 / 3)  # two points each way are exact for a cubic
    for x0, y0, x1, y1 in blocks:
        points = [((x0 + x1 + p * (x1 - x0)) / 2 - cx, (y0 + y1 + q * (y1 - y0)) / 2 - cy) for p in (-r, r) for q in (-r, r)]
        total += (x1 - x0) * (y1 - y0) / 4 * sum(v * (u * u + v * v) for u, v in _principal(sec, points))
    return total / sec["imax"] - 2 * _principal(sec, [(sx - cx, sy - cy)])[0][1]


def _twist(shape: str, d: list[float]) -> tuple[float, float]:
    """Torsion constant J (mm4) and the highest shear stress per unit of torque (1/mm3), both without the ends' resistance to
    warping: Roark's Formulas for Stress and Strain (8th ed.), table 10.7 (circle, tube, rectangle, thin tube), and for
    open profiles J = sum(b t^3) / 3 with the stress T t / J on the walls' faces (Timoshenko, Strength of Materials II)."""
    if shape in ("round_tube", "round_bar"):
        r = d[0] / 2
        j = math.pi / 2 * (r ** 4 - ((r - d[1]) ** 4 if shape == "round_tube" else 0.0))
        return j, r / j
    if shape in ("rect_tube", "square_tube"):
        w, h, t = (d[0], d[1], d[2]) if shape == "rect_tube" else (d[0], d[0], d[1])
        inside = (w - t) * (h - t)  # by the middle of the walls
        return 2 * t * inside ** 2 / (w + h - 2 * t), 1 / (2 * inside * t)
    j = _thin_wall_properties(shape, d)["torsion"][1]
    if shape == "flat_bar":
        w, t = max(d), min(d)
        k = t / w
        return j, 3 / (w * t * t) * (1 + 0.6095 * k + 0.8865 * k ** 2 - 1.8023 * k ** 3 + 0.9100 * k ** 4)
    return j, d[2] / j


def _wall_buckling(sec: dict, e: float, poisson: float) -> tuple[str, float, float] | None:
    """The wall that buckles first in uniform compression: (name, width or diameter over thickness, elastic stress)."""
    if "tube" in sec:  # a cylinder, with NASA SP-8007's reduction for the imperfections of real ones
        r, t = sec["tube"]
        gamma = 1 - 0.901 * (1 - math.exp(-math.sqrt(r / t) / 16))
        return "tube wall", 2 * r / t + 1, gamma * e / math.sqrt(3 * (1 - poisson ** 2)) * t / r
    walls = [(name, b / t, k * math.pi ** 2 * e / (12 * (1 - poisson ** 2)) * (t / b) ** 2) for name, b, t, k in sec.get("walls", ())]
    return min(walls, key=lambda w: w[2]) if walls else None


def twists_as_it_bends(sec: dict) -> bool:
    """Whether a column of this profile twists as it bows out, because its shear centre is beside its centroid."""
    return "torsion" in sec and math.dist(sec["torsion"][0], sec["centroid"]) > 1e-6


def _torsional_buckling(sec: dict, k_length: float, e: float, poisson: float, twist: float | None = None) -> float | None:
    """Lowest elastic stress at which a column of an open or flat profile buckles by twisting and bending together
    (the lowest root of the usual cubic, in principal axes), or None for profiles that are stiff in torsion. `twist` is the stress at
    which it twists alone, when that is known better than from its length."""
    if "torsion" not in sec:
        return None
    (sx, sy), j, cw = sec["torsion"]
    area, angle = sec["area"], math.radians(sec["principal_angle"])
    dx, dy = sx - sec["centroid"][0], sy - sec["centroid"][1]
    u, v = dx * math.cos(angle) + dy * math.sin(angle), dy * math.cos(angle) - dx * math.sin(angle)
    ip = sec["imax"] + sec["imin"] + area * (u * u + v * v)  # polar, about the shear centre
    fu, fv = (math.pi ** 2 * e * i / (area * k_length ** 2) for i in (sec["imax"], sec["imin"]))
    ft = (e / (2 * (1 + poisson)) * j + math.pi ** 2 * e * cw / k_length ** 2) / ip if twist is None else twist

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
# Bending about both axes twists a member, as the parts of the load move apart: G J th'' = -Mx My (1 / E Imin - 1 / E Imax). The largest twist is this
# times L^2 / G J and the right-hand side with the moments of _BEAM_CASES: the integral of (M / cM P L)^2 x from an end to the middle, or to the tip.
_TURN = {
    ("cantilever", "point"): 1 / 12,
    ("cantilever", "distributed"): 1 / 30,
    ("simply_supported", "point"): 1 / 16,
    ("simply_supported", "distributed"): 11 / 120,
    ("fixed_fixed", "point"): 1 / 24,
    ("fixed_fixed", "distributed"): 3 / 160,
}
# A wall whose elastic buckling stress is above this many times the yield stress yields before it buckles: the usual
# limits on width over thickness (AISC 360: 1.40 sqrt(E/Fy) for tube walls, 0.45 sqrt(E/Fy) for legs; the Aluminum Design
# Manual's first slenderness limits) lie at 1.9 to 2.6
_WALL_YIELDS_FIRST = 2.5
# Compression below this part of the elastic buckling load does not weaken a member in bending (EN 1993-1-1, 6.3.1.2 (4))
SLIGHT_COMPRESSION = 0.04


def wall_limit(sec: dict, e: float, poisson: float, fty: float) -> tuple[str, float, float] | None:
    """The wall that buckles first, as in _wall_buckling, or None when the walls yield before they buckle."""
    wall = _wall_buckling(sec, e, poisson)
    return None if wall and wall[2] >= _WALL_YIELDS_FIRST * fty else wall


def johnson(elastic: float, fty: float) -> float:
    """Johnson's parabola: the elastic buckling stress, reduced for yielding above half the yield stress."""
    return elastic if elastic <= fty / 2 else fty * (1 - fty / (4 * elastic))


def column_limit(sec: dict, flexural: float, torsional: float | None, wall: tuple[str, float, float] | None, fty: float) -> tuple[str, float]:
    """How a column gives way and at what stress, from the elastic stresses of its flexural and torsional-flexural buckling (None
    for profiles that are stiff in torsion) and its thin wall (see wall_limit).

    A column whose walls buckle at about the same load gives way well below either: the Johnson-Euler curve then starts from
    the wall's buckling stress instead of the yield stress (USAF Stress Analysis Manual, AFFDL-TR-69-42, 2.3.2, and for the
    torsional-flexural mode NASA CR-61287, both with the crippling stress; the first buckling of the wall used here is on the safe
    side of it). The legs of an angle meet in its shear centre, so their buckling is the twist itself, which is not counted twice."""
    top = johnson(wall[2], fty) if wall else fty
    ways = [(johnson(flexural, top), "flexural", flexural, top)]
    if torsional is not None and torsional < flexural * (1 - 1e-6):
        own = top if sec["torsion"][2] else fty  # an angle has no warping constant
        ways.append((johnson(torsional, own), "torsional-flexural", torsional, own))
    stress, mode, elastic, start = min(ways)
    if start < fty and elastic > start / 2:
        return "local" if stress > 0.95 * start else f"local with {mode}", stress  # a short column is no weaker than its walls
    return ("euler" if flexural <= fty / 2 else "johnson") if mode == "flexural" else mode, stress


def amplified(support: str, load_type: str, press: float, length: float, ei: float) -> tuple[float, float]:
    """How a compressive force makes the largest moment and the deflection of a beam grow, as (moment factor, deflection
    factor): the exact solutions of E I v'''' + P v'' = q (Timoshenko and Gere, Theory of Elastic Stability, 2nd ed., chapter 1).
    Infinite from the buckling load on."""
    cm, cd, _, k = _BEAM_CASES[(support, load_type)]
    part = press * (k * length) ** 2 / (math.pi ** 2 * ei)  # of the buckling load
    if part >= 1:
        return math.inf, math.inf
    if part < 1e-3:  # the formulas below lose their digits
        return 1 / (1 - part), 1 / (1 - part)
    v = length * math.sqrt(press / ei)
    u = v / 2
    if support == "cantilever":
        m = math.tan(v) / v if load_type == "point" else 2 * (v * math.tan(v) + 1 - 1 / math.cos(v)) / v ** 2
    elif support == "simply_supported":
        m = math.tan(u) / u if load_type == "point" else 2 * (1 / math.cos(u) - 1) / u ** 2
    else:  # at the ends
        m = math.tan(u / 2) / (u / 2) if load_type == "point" else 3 * (1 - u / math.tan(u)) / u ** 2
    # the deflection follows from equilibrium: the moments are those of the load and of the force on the deflected member
    if support != "fixed_fixed":
        return m, cm * (m - 1) / (cd * v ** 2)
    middle = m / 8 if load_type == "point" else (u / math.sin(u) - 1) / (4 * u ** 2)
    return m, (cm * m + middle - (1 / 4 if load_type == "point" else 1 / 8)) / (cd * v ** 2)


def twisted(support: str, load_type: str, torque: float, length: float, gj: float, ecw: float) -> tuple[float, float]:
    """Largest twist (rad) and bimoment (N mm2) of a member twisted by a torque applied like the load, whole or spread
    evenly: E Cw th'''' - G J th'' = m (Vlasov; Timoshenko and Gere, chapter 5). A fixed end holds the section against warping, a
    simple support only against twist. Without a warping constant the bimoment is zero."""
    a = math.sqrt(ecw / gj)
    if support == "cantilever":
        plain, x = torque * length * (1 if load_type == "point" else 1 / 2), length / a if a else 0.0
    else:
        plain, x = torque * length * (1 / 4 if load_type == "point" else 1 / 8), length / (2 * a) if a else 0.0
    if not a:
        return plain / gj, 0.0
    sech = 1 / math.cosh(min(x, 700.0))
    spread = torque * a * a / length
    if support == "cantilever":
        b = torque * a * math.tanh(x) if load_type == "point" else spread * (x * math.tanh(x) - 1 + sech)
        return (plain - b) / gj, b
    if support == "simply_supported":
        b = torque / 2 * a * math.tanh(x) if load_type == "point" else spread * (1 - sech)
        return (plain - b) / gj, b
    if load_type == "point":  # each quarter is a cantilever
        b = torque / 2 * a * math.tanh(x / 2)
        return (plain - 2 * b) / gj, b
    b = spread * (x / math.tanh(x) - 1)
    return (plain - b - spread * (1 - x / math.sinh(min(x, 700.0)))) / gj, b


def _shifted_legendre(n: int, x: float) -> list[tuple[float, float, float]]:
    """For k = 1..n on 0..1: the integral from 0 to x of the Legendre polynomial of degree k - 1, that polynomial, and its slope.
    From k = 2 on the first is zero at both ends."""
    s = 2 * x - 1
    p, slope = [1.0, s], [0.0, 1.0]
    for i in range(2, n + 1):
        p.append(((2 * i - 1) * s * p[-1] - (i - 1) * p[-2]) / i)
        slope.append(slope[-2] + (2 * i - 1) * p[i - 1])
    return [(x if k == 1 else (p[k] - p[k - 2]) / (2 * (2 * k - 1)), p[k - 1], 2 * slope[k - 1]) for k in range(1, n + 1)]


def _is_positive(m: list[list[float]]) -> bool:
    """Whether a symmetric matrix is positive definite (its Cholesky factor exists)."""
    n = len(m)
    low = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1):
            v = m[i][j] - sum(low[i][k] * low[j][k] for k in range(j))
            if i == j:
                if v <= 1e-12 * abs(m[i][i]):
                    return False
                low[i][i] = math.sqrt(v)
            else:
                low[i][j] = v / low[j][j]
    return True


def lateral_buckling(moment: Callable[[float], float], length: float, ei_side: float, gj: float, ecw: float = 0.0, free_end: bool = False,
                     point: tuple[float, float] | None = None, spread: float = 0.0, height: float = 0.0, skew: float = 0.0) -> float:
    """By what factor the loads on a member may grow before it buckles sideways (lateral-torsional buckling). `moment` gives
    the moment about the strong axis (N mm) at x = 0..1 along it. Both ends are held against twist and sideways movement,
    but may turn sideways and warp; with free_end only the end at 0 is held, and there against turning sideways as well.
    `point` (x, N) and `spread` (N, along the whole length) are loads that sit `height` mm beyond the shear centre, on the side they push from.
    `skew` is that of `_wagner`, for which the moment needs its sign: positive with tension on the positive side of the weak axis.

    Energy method (Timoshenko and Gere, chapter 6): with the sideways curvature that belongs to a twist put in, half the integral of
    E Cw th''^2 + (G J + M skew) th'^2 - M^2 th^2 / (E Iy) less the work of the raised loads, height x load x th^2 / 2, is zero at
    buckling. The twist is a series of polynomials, which converges on the exact value from above (within 1e-4 here)."""
    n, steps = 8, 200
    first = 1 if free_end else 2  # the first shape is not zero at the far end
    twist = [[0.0] * n for _ in range(n)]
    bend = [[0.0] * n for _ in range(n)]
    lift = [[0.0] * n for _ in range(n)]
    warp = ecw / (gj * length ** 2)
    for s in range(steps + 1):
        x = s / steps
        w = (1 if s in (0, steps) else 4 if s % 2 else 2) / (3 * steps)  # Simpson; a kink in the middle falls between two panels
        shapes_ = _shifted_legendre(n + first - 1, x)[first - 1:]
        m = w * moment(x) ** 2 * length ** 2 / (ei_side * gj)
        q = w * height * spread * length / gj
        r = w * skew * moment(x) / gj
        for i, (f, d, c) in enumerate(shapes_):
            for j, (g, e, h) in enumerate(shapes_[:i + 1]):
                twist[i][j] += w * (d * e + warp * c * h)
                bend[i][j] += m * f * g
                lift[i][j] += q * f * g - r * d * e
    if point:
        shapes_ = _shifted_legendre(n + first - 1, point[0])[first - 1:]
        for i in range(n):
            for j in range(i + 1):
                lift[i][j] += height * point[1] * length / gj * shapes_[i][0] * shapes_[j][0]
    for m_ in (twist, bend, lift):
        for i in range(n):
            for j in range(i):
                m_[j][i] = m_[i][j]

    def stands(f: float) -> bool:
        return _is_positive([[twist[i][j] - f * f * bend[i][j] - f * lift[i][j] for j in range(n)] for i in range(n)])

    hi = 1.0
    while stands(hi):
        hi *= 4
        if hi > 1e12:
            return math.inf
    lo = hi / 4 if hi > 1 else 0.0
    while hi - lo > 1e-7 * hi:
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if stands(mid) else (lo, mid)
    return lo


def _sideways(sec: dict, load: float, support: str, load_type: str, length: float, e: float, poisson: float) -> tuple[float, float] | None:
    """Factors on the load (N, across the strong axis) at which a profile that is bent about its strong axis buckles sideways,
    with the load at its outer edge, pushing from there, and at its shear centre; None for profiles that do not."""
    if not load or not may_buckle_sideways(sec):
        return None
    cm, *_ = _BEAM_CASES[(support, load_type)]
    size = load * length
    if support == "cantilever":
        moment = (lambda x: -size * (1 - x)) if load_type == "point" else (lambda x: -size * (1 - x) ** 2 / 2)
    else:
        end = cm if support == "fixed_fixed" else 0.0
        moment = (lambda x: size * (min(x, 1 - x) / 2 - end)) if load_type == "point" else (lambda x: size * (x * (1 - x) / 2 - end))
    ecw = e * sec["torsion"][2] if "torsion" in sec else 0.0
    centre = _principal(sec, [(sec["torsion"][0][0] - sec["centroid"][0], sec["torsion"][0][1] - sec["centroid"][1])])[0][1] if "torsion" in sec else 0.0
    edge = max(0.0, max(math.copysign(1, load) * (centre - v) for _, v in _principal(sec, sec["fibres"])))
    on = {"point": (1.0 if support == "cantilever" else 0.5, abs(load))} if load_type == "point" else {"spread": abs(load)}
    return tuple(lateral_buckling(moment, length, e * sec["imin"], shear_modulus(e, poisson) * sec["twist"][0], ecw, support == "cantilever",
                                  height=h, skew=sec["wagner"], **on) for h in (edge, 0.0))


def may_buckle_sideways(sec: dict) -> bool:
    """Whether a profile bent about its strong axis can buckle sideways."""
    return sec.get("shape") in ("flat_bar", "rect_tube", "angle", "channel") and sec["imax"] > 1.001 * sec["imin"]


def turning_matters(sec: dict) -> bool:
    """Whether a profile bends differently once it is turned: round and square ones do not, however far they are twisted."""
    return "torsion" in sec or may_buckle_sideways(sec)


def yields_before_sideways(sec: dict, elastic: float, fty: float) -> bool:
    """Whether a beam with this elastic lateral buckling stress is so stocky that it does not buckle sideways: up to a slenderness
    sqrt(Fty / stress) of 0.4, or 0.6 for solid bars, whose section does not buckle locally (EN 1999-1-1, 6.3.2.2: 0.6 for
    classes 1 and 2, 0.4 for 3 and 4, not checked against a copy of it; EN 1993-1-1, 6.3.2.3: 0.4). AISC 360, F11, gives flat bars at least
    their yield moment up to 1."""
    return elastic >= fty / (0.36 if sec["shape"] == "flat_bar" else 0.16)


def shear_modulus(e: float, poisson: float) -> float:
    return e / (2 * (1 + poisson))


def _principal(sec: dict, points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Points or vectors of the section in its principal axes, the strong one first."""
    c, s = math.cos(math.radians(sec["principal_angle"])), math.sin(math.radians(sec["principal_angle"]))
    return [(x * c + y * s, y * c - x * s) for x, y in points]


def member_check(sec: dict, length: float, support: str, load_type: str, load: float, direction: str | tuple[float, float],
                 axial: float, e: float, fty: float, ftu: float | None, yield_factor: float, ultimate_factor: float,
                 poisson: float = 0.33, fsu: float | None = None, offset: tuple[float, float] = (0.0, 0.0), braced: bool = False) -> dict:
    """Closed-form strength check of a straight prismatic member (mm, N, MPa). load is the transverse load along the
    profile's x or y, or a unit vector in those axes (point load at the tip or mid-span, or the total of a
    uniform load), `offset` mm from the shear centre; axial is positive in tension. Bending is unsymmetric (exact for angles), and stresses are
    summed with the axial stress at the outer fibres. The column load is that of flexural (Euler) or torsional-flexural
    buckling, with Johnson's reduction for yielding or for walls that buckle first (see column_limit); a thin wall
    is also checked for the highest compressive stress in the member.

    An axial compression makes the bending grow (see `amplified`), which is not proportional to the load, so the stresses behind the
    margins are those of the factored loads: a margin is allowable / stress at the factored loads - 1. Of a member that has buckled by
    then a margin is the lower of what is left without that growth and of how much of the load it carries. A load off the
    shear centre twists the member (see `twisted`), and so does bending about both axes unless it is `braced`: warping stress joins
    the bending stress, the turned section is also bent about its other axis, and the shear stresses count by von Mises, as if the
    highest were at the most stressed point.
    A flat bar, angle, channel or rectangular tube that is bent about its strong axis and not `braced` can buckle sideways.
    `twist` is that of the limit load without its growth near buckling, `twist_factored` with it at the largest factor (infinite once buckled)."""
    cm, cd, cv, k = _BEAM_CASES[(support, load_type)]
    area, imax, imin = sec["area"], sec["imax"], sec["imin"]
    way = {"x": (1.0, 0.0), "y": (0.0, 1.0)}[direction] if isinstance(direction, str) else direction
    [(across, along)] = _principal(sec, [(load * way[0], load * way[1])])  # the load along the strong axis and along the weak one
    spots = _principal(sec, sec["fibres"])
    strong = [cm * along * length * v / imax for _, v in spots]  # stresses of the bending about each axis at the limit load
    weak = [cm * across * length * u / imin for u, _ in spots]
    torque = load * (way[1] * offset[0] - way[0] * offset[1])
    twist = bimoment = 0.0
    warp = [0.0] * len(spots)
    if torque:
        cw = sec["torsion"][2] if "torsion" in sec else 0.0
        twist, bimoment = twisted(support, load_type, torque, length, shear_modulus(e, poisson) * sec["twist"][0], e * cw)
        if cw:
            warp = [bimoment * w / cw for w in sec["warping"]]

    press = max(0.0, -axial)
    slender = k * length / sec["r_min"]
    euler = math.pi ** 2 * e / slender ** 2
    torsional = _torsional_buckling(sec, k * length, e, poisson)
    sideways = None if braced else _sideways(sec, along, support, load_type, length, e, poisson)
    both = 0.0  # what bending about both axes twists the member by; it goes with the square of the load
    if sideways:
        both = _TURN[(support, load_type)] * abs(along * across) * (cm * length) ** 2 * (1 / imin - 1 / imax) / e * length ** 2 / (shear_modulus(e, poisson) * sec["twist"][0])

    def room(f: float) -> float:
        """What is left at f times the limit load until the member buckles by twisting: the twist grows as 1 / this."""
        return 1 - (f * press / (torsional * area) if torsional else 0.0) - (f / sideways[0] if sideways else 0.0)

    def at(f: float, both: float = both) -> tuple[list[tuple[float, float, float]], float]:
        """Bending about the strong axis, the other direct stresses but the axial one, and what the turning of the section adds, for
        every fibre at f times the limit load, and the highest margin there can be: infinite, or when the member has buckled by then
        how much of the load it carries, with the stresses that it would have without growth."""
        grow_strong, grow_weak = (amplified(support, load_type, f * press, length, e * i)[0] for i in (imax, imin))
        spare, most = room(f), math.inf
        if math.isinf(grow_strong) or math.isinf(grow_weak) or spare <= 0:
            used = f * press / (min(euler, torsional or euler) * area) + (f / sideways[0] if sideways else 0.0)
            grow_strong = grow_weak = spare = 1.0
            most = min(0.0, 1 / used - 1)
        turn = f * (abs(twist) + f * both) / spare
        return [(f * grow_strong * s, f * (grow_weak * w + b / spare),
                 turn * f * (abs(grow_strong * cm * along * length * u) / imin + abs(grow_weak * cm * across * length * v) / imax))
                for s, w, b, (u, v) in zip(strong, weak, warp, spots)], most

    def peak(state: list[tuple[float, float, float]]) -> float:
        """Highest direct stress without the axial one. A cantilever has its moment at the end that does not turn; in the
        middle there is at most half of it."""
        return max(max(abs(s + r), (abs(s + r) + t) / 2) if support == "cantilever" else abs(s + r) + t for s, r, t in state)

    def pressing(state: list[tuple[float, float, float]]) -> float:
        """Highest compression without the axial one. The stresses are positive for tension on the side that the load points to, as in the middle
        of a member; at a fixed end it is the other way round."""
        if support == "cantilever":
            return max(max(s + r, (s + r + t) / 2) for s, r, t in state)
        if support == "simply_supported":
            return max(t - s - r for s, r, t in state)
        middle = 0.5 if load_type == "distributed" and not press else 1.0  # of the moment at the ends; compression makes it grow faster
        return max(max(s + r, -middle * (s + r)) + t for s, r, t in state)

    bending = max(abs(s + w) for s, w in zip(strong, weak))
    now, most = at(1.0)
    stands = math.isinf(most)  # the limit load
    direct = peak(now) + abs(axial) / area if stands else math.inf
    shear = None
    if sec.get("shear"):
        shear = cv * abs(load) * (abs(way[0]) * sec["shear"]["x"] + abs(way[1]) * sec["shear"]["y"])
    torsion_shear = cv * abs(torque) * sec["twist"][1] if torque else 0.0
    push = [amplified(support, load_type, press, length, e * i)[1] for i in (imax, imin)]
    out = {"bending_moment": cm * load * length, "bending_stress": bending, "axial_stress": axial / area, "max_stress": direct,
           "shear_force": cv * abs(load), "average_shear_stress": cv * abs(load) / area,
           "max_shear_stress": None if shear is None else shear + torsion_shear,
           "deflection": cd * length ** 3 / e * math.hypot(along * push[0] / imax, across * push[1] / imin) if load else 0.0}
    if not stands:
        out["deflection"] = math.inf
    if press and load:
        out["amplification"] = max((g for g, part in zip((amplified(support, load_type, press, length, e * i)[0] for i in (imax, imin)), (along, across))
                                    if abs(part) > 1e-9 * abs(load)), default=1.0)
    if torque or both:
        far = max(1.0, yield_factor, ultimate_factor)
        out.update({"torque": torque, "twist": abs(twist) + both, "twist_growth": 1 / room(1.0) if stands else math.inf, "warping_stress": max(map(abs, warp)), "torsion_shear": torsion_shear,
                    "twist_of_bending": both, "twist_factored": far * (abs(twist) + far * both) / room(far) if math.isinf(at(far)[1]) else math.inf})

    def margin(allowable: float, f: float) -> float:
        """Against yielding or breaking at f times the limit load."""
        state, most = at(f)
        stress = peak(state) + f * abs(axial) / area
        if torque:
            stress = math.sqrt(stress ** 2 + 3 * (f * out["max_shear_stress"]) ** 2)
        return min(most, allowable / stress - 1 if stress > 0 else math.inf)

    out["ms_yield"] = margin(fty, yield_factor)
    if ftu:
        out["ms_ultimate"] = margin(ftu, ultimate_factor)
    if fsu and shear is not None:
        out["ms_shear"] = fsu / (ultimate_factor * out["max_shear_stress"]) - 1 if load else math.inf

    factored, most = at(ultimate_factor)
    out["buckles_by"] = min((f for f in (1.0, yield_factor, ultimate_factor) if at(f)[1] < math.inf), default=None)
    wall = wall_limit(sec, e, poisson, fty)
    compression = max(0.0, pressing(factored) / ultimate_factor - axial / area)
    if wall and compression > 0:
        limit = johnson(wall[2], fty)
        out.update({"wall": wall[0], "wall_ratio": wall[1], "wall_stress": limit,
                    "ms_wall": min(most, limit / (ultimate_factor * compression) - 1)})
    used = 0.0  # of what the member carries as a column
    if axial < 0:
        mode, crit = column_limit(sec, euler, torsional, wall, fty)
        used = ultimate_factor * press / (crit * area)
        out.update({"slenderness": slender, "buckling_mode": mode, "critical_load": crit * area, "ms_buckling": 1 / used - 1})
        if load and ultimate_factor * press > SLIGHT_COMPRESSION * min(euler, torsional or euler, wall[2] if wall else euler) * area:
            # P / Pcr + bending stress / Fty <= 1 with the grown bending: the interaction formula of a column with side loads
            # (AISC 360, H1, with whole instead of 8/9 bending; Bruhn, Analysis and Design of Flight Vehicle Structures, C4)
            out["ms_beam_column"] = min(most, 1 / (used + peak(factored) / fty) - 1)
    if sideways and not yields_before_sideways(sec, sideways[0] * max(map(abs, strong)), fty):
        limit = johnson(sideways[0] * max(map(abs, strong)), fty)
        out.update({"lateral_moment": sideways[0] * cm * abs(along) * length, "lateral_moment_centre": sideways[1] * cm * abs(along) * length,
                    "lateral_stress": limit})
        # the stresses of both axes with their signs at each point (AISC 360, H2), but no less than the bending about the strong axis alone;
        # adding the two up already covers that they twist the member
        out["ms_lateral"] = min(most, 1 / (used + peak([(s / limit, x, t / fty) for s, r, t in at(ultimate_factor, 0.0)[0] for x in (r / fty, 0.0)])) - 1)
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
