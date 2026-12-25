"""Sketch tools."""

from __future__ import annotations

import math
import re
from typing import Annotated, Any, Literal

from pydantic import Field

from . import geometry as g
from . import shapes
from .com import SW, const_name, doc_kind, mm, to_mm
from .errors import SwError
from .registry import READ_ONLY, WRITES, _explain, app, tool

STATUS = {1: "unknown", 2: "under_defined", 3: "fully_defined", 4: "over_defined", 5: "no_solution", 6: "invalid_solution", 7: "autosolve_off"}


# ------------------------------------------------------------------------------------------ transforms


class SketchFrame:
    """Model <-> sketch coordinates for a 2D sketch, from ISketch.ModelToSketchTransform.

    SolidWorks transforms act on row vectors: sketch = scale * (model . R) + T.
    """

    def __init__(self, sketch: Any):
        arr = list(SW.cast(sketch.ModelToSketchTransform, "IMathTransform").ArrayData)
        self.R = [arr[0:3], arr[3:6], arr[6:9]]
        self.T = arr[9:12]
        self.s = arr[12] or 1.0

    def to_sketch(self, p: list[float]) -> list[float]:
        return [self.s * sum(p[j] * self.R[j][i] for j in range(3)) + self.T[i] for i in range(3)]

    def to_model(self, p: list[float]) -> list[float]:
        q = [(p[i] - self.T[i]) / self.s for i in range(3)]
        return [sum(q[j] * self.R[i][j] for j in range(3)) for i in range(3)]

    def describe(self) -> dict:
        o = self.to_model([0.0, 0.0, 0.0])
        x = [a - b for a, b in zip(self.to_model([1.0, 0.0, 0.0]), o)]
        y = [a - b for a, b in zip(self.to_model([0.0, 1.0, 0.0]), o)]
        n = [x[1] * y[2] - x[2] * y[1], x[2] * y[0] - x[0] * y[2], x[0] * y[1] - x[1] * y[0]]
        r = lambda v: [round(c, 6) + 0.0 for c in v]  # noqa: E731
        return {"origin_mm": [round(to_mm(c), 4) + 0.0 for c in o], "sketch_x_axis": r(x), "sketch_y_axis": r(y), "normal": r(n)}


def active_sketch(doc: Any) -> Any:
    sk = doc.SketchManager.ActiveSketch
    if sk is None:
        raise SwError("No sketch is open. Call start_sketch or edit_sketch first.")
    return SW.cast(sk, "ISketch")


def sketch_name(doc: Any, sketch: Any) -> str:
    """Feature name of an ISketch (an ISketch does not expose IFeature through QueryInterface)."""
    feats = [f for f in g.iter_features(doc) if f.GetTypeName2() in ("ProfileFeature", "3DProfileFeature")]
    for f in reversed(feats):
        if SW.app.IsSame(f.GetSpecificFeature2(), sketch) == 1:
            return f.Name
    return feats[-1].Name if feats else "?"


def last_sketch(doc: Any) -> str:
    """Name of the most recent sketch in the feature tree."""
    name = None
    for f in g.iter_features(doc):
        if f.GetTypeName2() in ("ProfileFeature", "3DProfileFeature"):
            name = f.Name
    if name is None:
        raise SwError("The model has no sketches yet. Create one with start_sketch.")
    return name


def sketch_status(sketch: Any) -> str:
    return STATUS.get(sketch.GetConstrainedStatus(), "unknown")


# ------------------------------------------------------------------------------------------ entities


OFF_PLANE = 0.05  # mm a model point may lie off the sketch plane: rounded coordinates on an inclined face do


def _to_sketch_mm(e: dict, frame: SketchFrame) -> dict:
    """Convert every model-space point [x, y, z] of an entity into sketch-space [x, y] (mm). A point that is not on
    the sketch plane is refused: its projection is rarely what was meant (a swapped axis, another face)."""

    def conv(p: Any, what: str) -> list[float]:
        if not isinstance(p, (list, tuple)) or len(p) != 3:
            raise SwError(f"{what}: with coords='model' points are [x, y, z] in mm.")
        q = frame.to_sketch([mm(c) for c in p])
        if abs(to_mm(q[2])) > OFF_PLANE:
            d = frame.describe()
            raise SwError(f"{what}: {list(p)} is {abs(to_mm(q[2])):g} mm off the sketch plane, which goes through {d['origin_mm']} with "
                          f"normal {d['normal']}. Give a point on the plane, or sketch coordinates [x, y] with coords='sketch'.")
        return [to_mm(q[0]), to_mm(q[1])]

    out = dict(e)
    for k in shapes.POINT_KEYS:
        if out.get(k) is not None:
            out[k] = conv(out[k], f"{e.get('type')}.{k}")
    for k in shapes.LIST_KEYS:
        if isinstance(out.get(k), (list, tuple)):  # an airfoil's points is a number of points
            out[k] = [conv(p, f"{e.get('type')}.{k}") for p in out[k]]
    if isinstance(out.get("arc"), dict) and out["arc"].get("center") is not None:  # text on an arc
        out["arc"] = {**out["arc"], "center": conv(out["arc"]["center"], "text.arc.center")}
    return out


def _pt(e: dict, key: str) -> tuple[float, float]:
    p = e.get(key)
    if not isinstance(p, (list, tuple)) or len(p) < 2:
        raise SwError(f"{e.get('type')}.{key}: expected [x, y] in mm.")
    return mm(p[0]), mm(p[1])


# Approximate advance widths (fraction of the character height) for the default sketch font, so
# characters placed one by one read as normal text without touching.
_GLYPH_ADVANCE = {
    **{c: 0.8 for c in "ABCDEFGHJKLNOPQRSTUVXYZ023456789"},
    "M": 1.05, "W": 1.15, "O": 0.95, "Q": 0.95, "C": 0.9, "G": 0.95, "D": 0.85,
    "I": 0.45, "1": 0.6, "J": 0.6, "-": 0.6, ".": 0.4, ",": 0.4, ":": 0.4, "/": 0.6, " ": 0.5,
}


_FONTS: set[str] | None = None


def _check_font(name: str) -> None:
    """Refuse a font Windows does not have: SolidWorks stores any name, and the text would then be drawn in a
    substitute font with different glyph shapes and widths."""
    global _FONTS
    if _FONTS is None:
        import re
        import winreg

        fonts: set[str] = set()
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(root, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts") as k:
                    for i in range(winreg.QueryInfoKey(k)[1]):
                        for fam in winreg.EnumValue(k, i)[0].split("&"):  # 'Arial Bold (TrueType)', 'Cambria & Cambria Math'
                            fonts.add(re.sub(r"\s*\(.*?\)\s*$", "", fam).strip().lower())
            except OSError:
                continue
        _FONTS = fonts
    if not _FONTS:
        return
    want = name.strip().lower()
    if not any(f == want or f.startswith(want + " ") for f in _FONTS):
        import difflib

        near = difflib.get_close_matches(want, sorted(_FONTS), n=4, cutoff=0.6)
        raise SwError(f"Font '{name}' is not installed" + (f"; close: {', '.join(near)}." if near else ".") +
                      " Windows would draw the text in a substitute font.")


def _arc_text(doc: Any, sm: Any, e: dict) -> list[Any]:
    """Text along a circle (markings on round housings, flanges, bosses): each character is measured upright,
    then turned to the tangent and placed by arc length, centred on arc.angle. Clockwise text reads across the top
    with the glyphs standing outward; counter-clockwise reads along the bottom with them hanging inward."""
    arc = e["arc"]
    txt = str(e.get("text", ""))
    if not txt:
        raise SwError("text needs a non-empty text.")
    try:
        cx, cy = (mm(float(v)) for v in arc["center"])
        r = mm(float(arc["radius"]))
    except (KeyError, TypeError, ValueError):
        raise SwError("text.arc needs center: [x, y] and radius (mm).") from None
    if r <= 0:
        raise SwError("text.arc radius must be above 0.")
    if e.get("font"):
        _check_font(str(e["font"]))
    cw = str(arc.get("direction", "cw")).lower() != "ccw"
    mid = math.radians(float(arc.get("angle", 90 if cw else 270)))
    h = mm(e.get("height", 5))
    spacing = float(e.get("spacing", 1.0))
    gap = 0.14 * h * spacing
    rough = sum(h * (spacing * 0.5 if ch.isspace() else _GLYPH_ADVANCE.get(ch.upper(), 0.8)) for ch in txt)
    if rough > 2 * math.pi * r:  # clearly too long: refuse before placing anything
        raise SwError(f"The text is about {to_mm(rough):.0f} mm long and does not fit round a {to_mm(r):.1f} mm radius.")
    sk = sm.ActiveSketch
    frame = SketchFrame(SW.cast(sk, "ISketch"))
    glyphs: list[tuple[Any, float, float] | None] = []  # (text, left offset, width) per character; None for a space
    sm.DisplayWhenAdded = True
    try:
        for ch in txt:
            if ch.isspace():
                glyphs.append(None)
                continue
            st = doc.InsertSketchText(cx, cy, 0, ch, 0, 0, 0, 100, 0)
            if st is None:
                raise SwError(f"SolidWorks rejected the character '{ch}'.")
            st = SW.cast(st, "ISketchText")
            fmt = SW.cast(st.GetTextFormat(), "ITextFormat")
            fmt.CharHeight = h
            if e.get("font"):
                fmt.TypeFaceName = str(e["font"])
            if e.get("bold"):
                fmt.Bold = True
            st.SetTextFormat(False, fmt)
            span = _glyph_span(st, frame, (cx, cy), (1.0, 0.0))
            if span is None:
                span = (0.0, h * _GLYPH_ADVANCE.get(ch.upper(), 0.8))
            glyphs.append((st, span[0], span[1] - span[0]))
        widths = [g_[2] if g_ else 0.5 * h * spacing for g_ in glyphs]
        total = sum(widths) + gap * (sum(1 for g_ in glyphs if g_) - 1)
        if total > 2 * math.pi * r * 0.95:
            doc.ClearSelection2(True)  # take the measured characters back out
            for g_ in glyphs:
                if g_:
                    SW.cast(g_[0], "ISketchSegment").Select4(True, None)
            doc.Extension.DeleteSelection2(0)
            raise SwError(f"The text is {to_mm(total):.1f} mm long and does not fit round a {to_mm(r):.1f} mm radius.")
        sign = -1.0 if cw else 1.0
        pos = -total / 2  # arc length from the centre angle
        for g_, w in zip(glyphs, widths):
            if g_ is None:
                pos += w
                continue
            st, left, width = g_
            theta = mid + sign * (pos + width / 2) / r
            esc = theta - math.pi / 2 if cw else theta + math.pi / 2
            ux, uy = math.cos(esc), math.sin(esc)
            mx, my = cx + r * math.cos(theta), cy + r * math.sin(theta)
            st.SetCoordinates(mx - ux * (left + width / 2), my - uy * (left + width / 2), 0)
            fmt = SW.cast(st.GetTextFormat(), "ITextFormat")
            fmt.Escapement = esc
            st.SetTextFormat(False, fmt)
            pos += width + gap
    finally:
        sm.DisplayWhenAdded = False
    return [g_[0] for g_ in glyphs if g_]


def _glyph_span(st: Any, frame: SketchFrame, origin: tuple[float, float], u: tuple[float, float]) -> tuple[float, float] | None:
    """Extent (metres) of a sketch text's outline along the text direction u, measured from origin; None when
    SolidWorks has not generated the outline."""
    vals = []
    for e in SW.cast_all(st.GetEdges() or [], "IEdge"):
        cp = SW.cast(e.GetCurveParams3(), "ICurveParamData")
        for k in range(7):
            q = frame.to_sketch(list(e.Evaluate2(cp.UMinValue + (cp.UMaxValue - cp.UMinValue) * k / 6, 0))[:3])
            vals.append((q[0] - origin[0]) * u[0] + (q[1] - origin[1]) * u[1])
    return (min(vals), max(vals)) if vals else None


def _doubles(values: list[float]) -> Any:
    """SolidWorks array arguments must be explicit arrays of doubles; a Python list is not accepted."""
    import pythoncom
    from win32com.client import VARIANT

    return VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, [float(v) for v in values])


def _dispatches(objs: list[Any]) -> Any:
    """An array of COM objects as a SolidWorks argument."""
    import pythoncom
    from win32com.client import VARIANT

    return VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, [o._oleobj_ for o in objs])


def _corners(e: dict, pts: list[tuple]) -> tuple[list[tuple], list[float], bool]:
    """shapes.corner_radii for a polyline entity whose points are already in metres."""
    r = e.get("radius") or 0
    return shapes.corner_radii(pts, [mm(v) for v in r] if isinstance(r, (list, tuple)) else mm(r), bool(e.get("closed")))


def _rectangle(sm: Any, x1: float, y1: float, x2: float, y2: float) -> list[Any]:
    """Four lines, held level and upright. Not SolidWorks' own rectangle calls: they are its interactive tools, which
    draw a square while the user happens to hold Shift, and snap to what is there. The lines come in the order and
    direction those calls give, with the same relations."""
    if min(abs(x2 - x1), abs(y2 - y1)) < 1e-6:
        raise SwError(f"rectangle: the corners are {to_mm(abs(x2 - x1)):g} x {to_mm(abs(y2 - y1)):g} mm apart; both sides must be above 0.")
    sides = [(x1, y1, x2, y1), (x1, y1, x1, y2), (x1, y2, x2, y2), (x2, y1, x2, y2)]
    lines = [sm.CreateLine(a, b, 0, c, d, 0) for a, b, c, d in sides]
    if any(x is None for x in lines):
        return lines
    rm = SW.cast(SW.cast(sm.ActiveSketch, "ISketch").RelationManager, "ISketchRelationManager")
    for k in (1, 0, 3, 2):
        if rm.AddRelation(_dispatches([lines[k]]), SW.C.swConstraintType_VERTICAL if k % 2 else SW.C.swConstraintType_HORIZONTAL) is None:
            raise SwError("SolidWorks could not hold a side of the rectangle level or upright.")
    for line, want in zip(lines, sides):
        line = SW.cast(line, "ISketchLine")
        if math.dist(want, [*_xyz(line.GetStartPoint2())[:2], *_xyz(line.GetEndPoint2())[:2]]) > 1e-7:
            raise SwError("SolidWorks drew a side of the rectangle somewhere else than asked.")
    return lines


def _circle(sm: Any, x: float, y: float, r: float) -> Any:
    return sm.CreateCircleByRadius(x, y, 0, r)


def _add(doc: Any, sm: Any, e: dict) -> list:
    """Create one entity (points in sketch space, mm) and return the created objects."""
    t = (e.get("type") or "").lower()
    P = lambda key: _pt(e, key)  # noqa: E731
    segs: list = []
    if t in ("line", "centerline"):
        (x1, y1), (x2, y2) = P("from"), P("to")
        segs.append((sm.CreateCenterLine if t == "centerline" else sm.CreateLine)(x1, y1, 0, x2, y2, 0))
    elif t == "polyline":
        pts, radii, closed = _corners(e, [(mm(p[0]), mm(p[1])) for p in e.get("points") or []])
        for it in shapes.rounded_path(pts, radii, closed, unit=mm(1)):
            if it[0] == "line":
                segs.append(sm.CreateLine(it[1], it[2], 0, it[3], it[4], 0))
            else:
                segs.append(sm.CreateArc(it[1], it[2], 0, it[3], it[4], 0, it[5], it[6], 0, it[7]))
    elif t == "rectangle":
        (x1, y1), (x2, y2) = P("corner1"), P("corner2")
        segs += _rectangle(sm, x1, y1, x2, y2)
    elif t == "center_rectangle":
        (cx, cy) = P("center")
        w, h = (mm(v) for v in e.get("size") or (0, 0))
        if w <= 0 or h <= 0:
            raise SwError("center_rectangle size must be [width, height] with both above 0.")
        segs += _rectangle(sm, cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
    elif t == "rounded_rectangle":
        (x1, y1), (x2, y2) = ([to_mm(v) for v in P(k)] for k in ("corner1", "corner2"))
        r = float(e.get("radius", 0))
        if r <= 0 or 2 * r > min(abs(x2 - x1), abs(y2 - y1)) + 1e-9:
            raise SwError("rounded_rectangle: radius must be positive and at most half the shorter side.")
        xa, xb, ya, yb = min(x1, x2), max(x1, x2), min(y1, y2), max(y1, y2)
        return _add(doc, sm, {"type": "polyline", "closed": True, "radius": r, "construction": e.get("construction"),
                              "points": [[xa, ya], [xb, ya], [xb, yb], [xa, yb]]})
    elif t == "circle":
        (cx, cy) = P("center")
        r = mm(e["radius"]) if "radius" in e else mm(e.get("diameter", 0)) / 2
        if r <= 0:
            raise SwError("circle needs a positive radius or diameter.")
        segs.append(_circle(sm, cx, cy, r))
    elif t == "bolt_circle":
        (cx, cy) = P("center")
        pcd, hd, count = mm(e.get("pcd", 0)), mm(e.get("hole_diameter", 0)), int(e.get("count", 4))
        if pcd <= 0 or hd <= 0 or count < 1:
            raise SwError("bolt_circle needs pcd (pitch circle diameter), hole_diameter and count.")
        a0 = math.radians(e.get("start_angle", 0))
        for i in range(count):
            a = a0 + 2 * math.pi * i / count
            segs.append(_circle(sm, cx + pcd / 2 * math.cos(a), cy + pcd / 2 * math.sin(a), hd / 2))
    elif t == "circle_grid":
        (ox, oy) = P("origin")
        nx, ny = (int(v) for v in (e.get("count") or (1, 1)))
        dx, dy = (mm(v) for v in (e.get("pitch") or (0, 0)))
        hd = mm(e.get("diameter", 0))
        if hd <= 0 or nx < 1 or ny < 1:
            raise SwError("circle_grid needs origin, count [nx, ny], pitch [dx, dy] and diameter.")
        for n, d, axis in ((nx, dx, "x"), (ny, dy, "y")):
            if n > 1 and abs(d) < hd:
                raise SwError(f"circle_grid: with pitch {to_mm(d):g} mm in {axis} the {n} holes of {to_mm(hd):g} mm diameter overlap; "
                              "give pitch [dx, dy] above the diameter (a negative one goes the other way).")
        for i in range(nx):
            for j in range(ny):
                segs.append(_circle(sm, ox + i * dx, oy + j * dy, hd / 2))
    elif t == "arc":
        (cx, cy), (sx, sy), (ex, ey) = P("center"), P("start"), P("end")
        d = -1 if (e.get("direction") or "ccw").lower() == "cw" else 1
        if math.dist((sx, sy), (ex, ey)) < 1e-9:
            raise SwError("arc: start and end are the same point; use circle for a full circle.")
        # SolidWorks draws nothing, and says nothing, when the end is not on the circle through the start. Rounded
        # coordinates never quite are: the ends are kept, so that the outline closes, and the center gives way.
        r1, r2 = (to_mm(math.dist((cx, cy), p)) for p in ((sx, sy), (ex, ey)))
        if abs(r1 - r2) > 0.02:
            raise SwError(f"arc: start is {r1:g} mm from the center and end is {r2:g} mm; both must be one radius away from it.")
        cx, cy = shapes.arc_centre((cx, cy), (sx, sy), (ex, ey))
        segs.append(sm.CreateArc(cx, cy, 0, sx, sy, 0, ex, ey, 0, d))
    elif t == "ellipse":
        (cx, cy) = P("center")
        a, b = mm(e.get("radius_x", 0)), mm(e.get("radius_y", 0))
        if a <= 0 or b <= 0:
            raise SwError("ellipse needs radius_x and radius_y.")
        ang = math.radians(e.get("angle", 0))
        ca, sa = math.cos(ang), math.sin(ang)
        segs.append(sm.CreateEllipse(cx, cy, 0, cx + a * ca, cy + a * sa, 0, cx - b * sa, cy + b * ca, 0))
    elif t == "polygon":
        (cx, cy) = P("center")
        sides = int(e.get("sides", 6))
        r = mm(e.get("radius", 0))
        a0 = math.radians(e.get("angle", 90))
        segs += list(sm.CreatePolygon(cx, cy, 0, cx + r * math.cos(a0), cy + r * math.sin(a0), 0, sides, bool(e.get("inscribed", True))) or [])
    elif t == "slot":
        (x1, y1), (x2, y2) = P("start"), P("end")
        w = mm(e.get("width", 0))
        C = SW.C
        slot = sm.CreateSketchSlot(C.swSketchSlotCreationType_line, C.swSketchSlotLengthType_CenterCenter, w, x1, y1, 0, x2, y2, 0, 0, 0, 0, 1, False)
        if slot is not None:
            segs.append(slot)
    elif t == "point":
        (x, y) = P("at")
        segs.append(sm.CreatePoint(x, y, 0))
    elif t == "spline":
        pts = [(mm(p[0]), mm(p[1])) for p in e.get("points") or []]
        if len(pts) < 2:
            raise SwError("spline needs at least 2 points.")
        segs.append(sm.CreateSpline2(_doubles([c for x, y in pts for c in (x, y, 0.0)]), True))
    elif t == "airfoil":
        (ox, oy) = P("origin")
        chord = mm(e.get("chord", 0))
        if chord <= 0:
            raise SwError("airfoil needs a chord length.")
        n = e.get("points", 40)
        if isinstance(n, bool) or not isinstance(n, (int, float)) or n != int(n) or n < 5:
            raise SwError("airfoil.points is the number of points on each side of the section, a whole number of at least 5.")
        loop = shapes.airfoil_loop(str(e.get("naca", "0012")), chord, (ox, oy), float(e.get("angle", 0)), int(n), bool(e.get("flip")))
        segs.append(sm.CreateSpline2(_doubles([c for x, y in loop for c in (x, y, 0.0)]), False))
        segs.append(sm.CreateLine(loop[-1][0], loop[-1][1], 0, loop[0][0], loop[0][1], 0))  # blunt trailing edge
    elif t == "text" and e.get("arc"):
        segs += _arc_text(doc, sm, e)
    elif t == "text":
        (x, y) = P("at")
        txt = str(e.get("text", ""))
        if not txt:
            raise SwError("text needs a non-empty text.")
        if e.get("font"):
            _check_font(str(e["font"]))
        # One text entity per character: in a single text entity adjacent glyph outlines can touch, and
        # SolidWorks then refuses to extrude or cut the whole string. Each glyph is measured from its outline
        # and the next one starts a fixed gap after it, so any font is spaced like normal text.
        h = mm(e.get("height", 5))
        spacing = float(e.get("spacing", 1.0))
        ang = math.radians(e.get("angle", 0))
        ux, uy = math.cos(ang), math.sin(ang)
        gap = 0.14 * h * spacing
        sk = sm.ActiveSketch
        frame = SketchFrame(SW.cast(sk, "ISketch")) if sk is not None else None
        sm.DisplayWhenAdded = True  # text outlines are only generated when the text is displayed
        try:
            pos = 0.0
            for ch in txt:
                if ch.isspace():  # a word space on top of the gap that already follows the last glyph
                    pos += 0.3 * h * spacing
                    continue
                st = doc.InsertSketchText(x + pos * ux, y + pos * uy, 0, ch, 0, 0, 0, 100, 0)
                if st is not None:
                    st = SW.cast(st, "ISketchText")
                    fmt = SW.cast(st.GetTextFormat(), "ITextFormat")
                    if fmt is not None:
                        fmt.CharHeight = h
                        if e.get("font"):
                            fmt.TypeFaceName = str(e["font"])
                        if e.get("bold"):
                            fmt.Bold = True
                        if ang:
                            fmt.Escapement = ang
                        st.SetTextFormat(False, fmt)
                    span = _glyph_span(st, frame, (x, y), (ux, uy)) if frame is not None else None
                    if span is not None:  # put the glyph's left edge at the cursor and move on past its right edge
                        shift = pos - span[0]
                        st.SetCoordinates(x + (pos + shift) * ux, y + (pos + shift) * uy, 0)
                        pos = span[1] + shift + gap
                    else:
                        pos += h * spacing * _GLYPH_ADVANCE.get(ch.upper(), 0.8)
                segs.append(st)
        finally:
            sm.DisplayWhenAdded = False
    else:
        raise SwError(
            f"Unknown sketch entity type '{t}'. Use line, centerline, polyline, rectangle, center_rectangle, rounded_rectangle, "
            "circle, bolt_circle, circle_grid, arc, ellipse, polygon, slot, point, spline, airfoil or text."
        )
    if not segs or any(s is None for s in segs):
        raise SwError(f"SolidWorks rejected the {t} {e}.")
    if e.get("construction"):
        _make_construction(sm, segs, t)
    return segs


def _make_construction(sm: Any, created: list, t: str) -> None:
    """Mark what an entity drew as construction geometry. Points have no such flag, and a slot is not a segment
    itself: its own segments are looked up."""
    if t == "point":
        return
    if t == "slot":
        slot = created[0]
        created = [s for s in _segments(SW.cast(sm.ActiveSketch, "ISketch"))
                   if (own := s.GetSketchSlot()) is not None and SW.app.IsSame(own, slot) == 1]
    for s in created:
        s = SW.cast(s, "ISketchSegment")
        s.ConstructionGeometry = True
        if not s.ConstructionGeometry:
            raise SwError(f"SolidWorks did not make the {t} construction geometry.")


def _add3d(sm: Any, e: dict) -> list:
    """Create one entity of a 3D sketch (points [x, y, z] in model mm)."""
    t = (e.get("type") or "").lower()

    def pts(key: str) -> list[tuple[float, float, float]]:
        raw = e.get(key) if key == "points" else [e.get(key)]
        out = []
        for p in raw or []:
            if not isinstance(p, (list, tuple)) or len(p) != 3:
                raise SwError(f"{t}.{key}: in a 3D sketch points are [x, y, z] in model mm.")
            out.append(tuple(mm(c) for c in p))
        return out

    segs: list = []
    if t in ("line", "centerline"):
        (a,), (b,) = pts("from"), pts("to")
        segs.append((sm.CreateCenterLine if t == "centerline" else sm.CreateLine)(*a, *b))
    elif t == "polyline":
        ps, radii, closed = _corners(e, pts("points"))
        for it in shapes.rounded_path_3d(ps, radii, closed, unit=mm(1)):  # bend radii for tube and harness runs
            if it[0] == "line":
                segs.append(sm.CreateLine(*it[1], *it[2]))
            else:
                segs.append(sm.Create3PointArc(*it[1], *it[3], *it[2]))
    elif t == "arc":
        (a,), (m,), (b,) = pts("start"), pts("mid"), pts("end")
        segs.append(sm.Create3PointArc(*a, *b, *m))
    elif t == "spline":
        ps = pts("points")
        if len(ps) < 2:
            raise SwError("spline needs at least 2 points.")
        segs.append(sm.CreateSpline2(_doubles([c for p in ps for c in p]), True))
    elif t == "point":
        (a,) = pts("at")
        segs.append(sm.CreatePoint(*a))
    else:
        raise SwError(f"'{t}' is not available in a 3D sketch. Use line, centerline, polyline (with optional bend radius), arc (start/mid/end), spline or point.")
    if not segs or any(s is None for s in segs):
        raise SwError(f"SolidWorks rejected the {t} {e}.")
    if e.get("construction"):
        for s in segs:
            SW.cast(s, "ISketchSegment").ConstructionGeometry = True
    return segs


# ------------------------------------------------------------------------------------------ tools


def _flat(doc: Any, ref: g.Ref) -> list[list[float]]:
    """Three points (metres, model space) on the plane or planar face a reference names; anything else is refused:
    SolidWorks opens a sketch somewhere else then, or waits for a plane to be picked in its window."""
    if ref.kind == "face":
        surf = SW.cast(ref.obj.GetSurface(), "ISurface")
        if not surf.IsPlane():
            kind = next((k for k in ("Cylinder", "Cone", "Sphere", "Torus") if getattr(surf, f"Is{k}")()), "curved face").lower()
            raise SwError(f"{ref.label} is a {kind}; a sketch needs a planar face or a plane (ref_plane makes one, tangent to a face or at a distance).")
        n, p = list(surf.PlaneParams)[:3], list(surf.PlaneParams)[3:6]
        xf = g.placement(doc, g.component_of(ref.label))
        if xf:
            n, p = xf.direction(n), xf.point(p)
    elif ref.kind == "feature" and ref.obj.GetTypeName2() == "RefPlane":
        arr = list(SW.cast(SW.cast(ref.obj.GetSpecificFeature2(), "IRefPlane").Transform, "IMathTransform").ArrayData)
        n, p = arr[6:9], arr[9:12]
    else:
        what = ref.obj.GetTypeName2() if ref.kind == "feature" else ref.kind
        raise SwError(f"{ref.label} is not a plane or planar face ({what}). Use 'plane:Front', a plane's name, 'face:N' or 'face@x,y,z'.")
    k = min(range(3), key=lambda i: abs(n[i]))  # the axis least along the normal gives two directions in the plane
    a = [n[(k + 1) % 3] * (i == (k + 2) % 3) - n[(k + 2) % 3] * (i == (k + 1) % 3) for i in range(3)]
    b = [n[1] * a[2] - n[2] * a[1], n[2] * a[0] - n[0] * a[2], n[0] * a[1] - n[1] * a[0]]
    return [p, [p[i] + 0.1 * a[i] for i in range(3)], [p[i] + 0.1 * b[i] for i in range(3)]]


@tool(WRITES)
def start_sketch(
    on: Annotated[str, Field(description="Sketch plane: 'plane:Front' (XY), 'plane:Top' (XZ), 'plane:Right' (YZ), another plane name, a planar face ('face:3' or 'face@x,y,z'), or '3d' for a 3D sketch (points [x, y, z] in model mm; for sweep paths, tubes and harness runs).")],
) -> dict:
    """Open a new 2D sketch on a plane or planar face, or a 3D sketch. Returns how sketch X/Y map into
    model space so coordinates can be converted; on the Top plane sketch +Y is model -Z."""
    doc = SW.active()
    if doc.SketchManager.ActiveSketch is not None:
        doc.SketchManager.InsertSketch(True)
    doc.ClearSelection2(True)
    if on.strip().lower() in ("3d", "3d_sketch", "3dsketch"):
        doc.SketchManager.Insert3DSketch(True)
        sk = doc.SketchManager.ActiveSketch
        if sk is None:
            raise SwError("Could not start a 3D sketch.")
        return {"sketch": sketch_name(doc, SW.cast(sk, "ISketch")), "3d": True, "note": "Points are [x, y, z] in model mm."}
    ref = g.resolve(doc, on)
    where = _flat(doc, ref)
    ref.select(doc, append=False)
    doc.SketchManager.InsertSketch(True)
    sk = doc.SketchManager.ActiveSketch
    if sk is None:
        doc.ClearSelection2(True)
        doc.SetPickMode()  # SolidWorks may be waiting for a plane to be picked
        raise SwError(f"Could not start a sketch on {on}. Use a plane or a planar face.")
    sk = SW.cast(sk, "ISketch")
    frame = SketchFrame(sk)
    off = [abs(frame.to_sketch(p)[2]) for p in where]
    if max(off) > 1e-6:
        name = sketch_name(doc, sk)
        doc.SketchManager.InsertSketch(True)
        raise SwError(f"SolidWorks opened {name} on another plane than {on}. Delete {name}, then choose another plane or face.")
    out = {"sketch": sketch_name(doc, sk)}
    out.update(SketchFrame(sk).describe())
    return out


@tool(WRITES)
def edit_sketch(
    sketch: Annotated[str, Field(description="Name of an existing sketch, e.g. 'Sketch3'.")],
) -> dict:
    """Reopen an existing sketch to add geometry with sketch(); close it again with finish_sketch.
    Features built on the sketch update when it is closed."""
    doc = SW.active()
    if doc.SketchManager.ActiveSketch is not None:
        doc.SketchManager.InsertSketch(True)
    doc.ClearSelection2(True)
    f = g.feature_by_name(doc, sketch)
    if f is None or f.GetTypeName2() not in ("ProfileFeature", "3DProfileFeature"):
        raise SwError(f"'{sketch}' is not a sketch. Use list_features to see sketch names.")
    f.Select2(False, 0)
    doc.EditSketch()
    sk = doc.SketchManager.ActiveSketch
    if sk is None:
        raise SwError(f"Could not open {sketch} for editing.")
    sk = SW.cast(sk, "ISketch")
    out = {"sketch": sketch, "status": sketch_status(sk)}
    out.update(SketchFrame(sk).describe())
    return out


def _reason(err: Exception, name: str) -> str:
    """An error as text for the agent. Arguments of the wrong shape (two numbers where three are needed, a missing
    key, text for a number) surface as Python errors."""
    if isinstance(err, (KeyError, TypeError, ValueError, IndexError)):
        what = f"{err} is missing" if isinstance(err, KeyError) else str(err)
        return f"an argument is missing or has the wrong form ({what})."
    return _explain(name, err)


def _copies(e: dict, frame: SketchFrame | None, is3d: bool) -> list[dict]:
    """An entity in sketch coordinates with its mirrored copies."""
    if not is3d:
        return shapes.expand_mirror(_to_sketch_mm(e, frame) if frame else e)
    if e.get("mirror"):
        raise SwError("mirror works in 2D sketches only; in a 3D sketch add the mirrored points as an entity of their own.")
    return [e]


def _contents(sk: Any) -> set[tuple]:
    """Identities of the segments and points of a sketch (an ID is only unique among entities of one type)."""
    return {(s.GetType(), *s.GetID()) for s in _segments(sk)} | {("point", *p.GetID()) for p in _points(sk)}


def _take_back(doc: Any, sk: Any, had: set[tuple]) -> str:
    """Delete what a failed call added to the sketch; the answer is empty, or says what could not be deleted."""
    try:
        for find in (lambda: [s for s in _segments(sk) if (s.GetType(), *s.GetID()) not in had],
                     lambda: [p for p in _points(sk) if ("point", *p.GetID()) not in had]):  # what the segments left behind
            if new := find():
                doc.ClearSelection2(True)
                for x in new:
                    x.Select4(True, None)
                doc.Extension.DeleteSelection2(0)
        left = len(_contents(sk) - had)
    except Exception:  # noqa: BLE001 - SolidWorks may be gone; the error that got us here is the one to report
        return "What it had already drawn may still be in the sketch; look with list_sketch before trying again."
    finally:
        try:
            doc.ClearSelection2(True)
        except Exception:  # noqa: BLE001
            pass
    return f"{left} segments and points it had already drawn could not be deleted; look with list_sketch before trying again." if left else ""


@tool(WRITES)
def sketch(
    entities: Annotated[list[dict[str, Any]], Field(description=(
        "Entities to add, in mm. Points are [x, y] in sketch coordinates (or [x, y, z] with coords='model'). Types: "
        "{type:'line', from, to}, {type:'centerline', from, to}, "
        "{type:'polyline', points:[...], closed, radius} (radius: corner fillet in mm, one value or one per point; draws any rounded outline such as a frame plate or arm), "
        "{type:'rectangle', corner1, corner2}, {type:'center_rectangle', center, size:[w, h]}, {type:'rounded_rectangle', corner1, corner2, radius}, "
        "{type:'circle', center, radius|diameter}, "
        "{type:'bolt_circle', center, pcd, count, hole_diameter, start_angle} (pcd: pitch circle diameter; a square S x S pattern is pcd S*1.4142 at start_angle 45), "
        "{type:'circle_grid', origin, count:[nx, ny], pitch:[dx, dy], diameter}, "
        "{type:'arc', center, start, end, direction:'ccw'|'cw'} (start and end equally far from center), {type:'ellipse', center, radius_x, radius_y, angle}, "
        "{type:'polygon', center, sides, radius, inscribed, angle}, {type:'slot', start, end, width}, {type:'point', at}, {type:'spline', points}, "
        "{type:'airfoil', naca:'2412', chord, origin (leading edge), angle (degrees counterclockwise), points} (NACA 4-digit section as a closed profile), "
        "{type:'text', at, text, height, angle, spacing, font, bold, arc: {center:[x, y], radius, angle (deg, where the text is centred), direction:'cw'|'ccw'}} (part number marking, at = start of the baseline, characters are spaced from their measured outlines, spacing scales the gap between them, default 1.0, font a Windows font name such as 'Arial' or a stencil font; extrude-cut it about 0.3 mm). "
        "Any entity can carry construction:true to make it construction geometry and, in a 2D sketch, any but text can carry "
        "mirror:'left_right' | 'up_down' | 'both' to add copies mirrored about the sketch axes. In a 3D sketch (start_sketch on='3d') points are [x, y, z] in model mm "
        "and the types are line, centerline, polyline (radius bends the corners, for tube and harness runs), arc {start, mid, end}, spline and point."))],
    coords: Annotated[Literal["sketch", "model"], Field(description="Coordinate space of the points.")] = "sketch",
) -> dict:
    """Add geometry to the open sketch at exact coordinates (snapping and inference are bypassed). All or nothing: when
    one entity is refused, none of the call stays in the sketch."""
    doc = SW.active()
    sk = active_sketch(doc)
    is3d = bool(sk.Is3D())
    frame = SketchFrame(sk) if coords == "model" and not is3d else None
    sm = doc.SketchManager
    created, plan = [], []
    had = None  # what the sketch held before this call
    at = 0
    try:
        for e in entities:  # what this refuses is refused before anything is drawn
            plan.append(_copies(e, frame, is3d))
            at += 1
        at = 0
        had = _contents(sk)
        sm.AddToDB = True
        sm.DisplayWhenAdded = False
        try:
            for e, copies in zip(entities, plan):
                n = sum(len(_add3d(sm, x) if is3d else _add(doc, sm, x)) for x in copies)
                row = {"type": e.get("type"), "segments": n}
                if e.get("mirror") and len(copies) < (4 if e["mirror"].lower() == "both" else 2):
                    row["note"] = "symmetric about the mirror axis: a mirrored copy would lie on it, so it was not drawn twice"
                created.append(row)
                at += 1
            drawn = len(_segments(sk)) - sum(1 for k in had if k[0] != "point")
            if drawn < (want := sum(r["segments"] for r in created if r["type"].lower() != "point")):
                raise SwError(f"SolidWorks drew only {drawn} of the {want} segments.")
        finally:
            sm.AddToDB = False
            sm.DisplayWhenAdded = True
    except Exception as err:  # noqa: BLE001 - whatever stopped it, the sketch goes back to what it was
        left = _take_back(doc, sk, had) if had is not None else ""
        where = f"entities[{at}] ({entities[at].get('type')}): " if at < len(entities) else ""
        raise SwError(f"{where}{_reason(err, 'sketch')} {left or 'Nothing was added.'}") from None
    doc.GraphicsRedraw2()
    return {"sketch": sketch_name(doc, sk), "added": created, "status": sketch_status(sk)}


@tool(WRITES)
def finish_sketch(
    fully_define: Annotated[bool, Field(description="Add relations and dimensions so the sketch is fully defined (good practice for released parts; the dimensions also appear in drawings).")] = False,
    scheme: Annotated[Literal["baseline", "chain", "ordinate"], Field(description="Dimension scheme used by fully_define.")] = "baseline",
) -> dict:
    """Close the open sketch and report its definition status and closed regions. When features are built on it they are
    rebuilt, and those that fail now are listed as rebuild_errors."""
    from .tools_features import _volume, feature_error

    doc = SW.active()
    sk = active_sketch(doc)
    name = sketch_name(doc, sk)
    C = SW.C
    note = None
    is3d = bool(sk.Is3D())
    if fully_define:
        rel = 0
        for n in ("Coincident", "Colinear", "Concentric", "Equal", "Horizontal", "Midpoint", "Parallel", "Perpendicular", "Tangent", "Vertical"):
            rel |= getattr(C, f"swSketchFullyDefineRelationType_{n}")
        sch = {"chain": 0, "baseline": 1, "ordinate": 2}[scheme]
        doc.ClearSelection2(True)
        # the sketch origin is the datum for both directions (selection mark 6)
        datum = _select_origin(doc, False, 6)
        doc.SketchManager.FullyDefineSketch(True, True, rel, True, sch, None, sch, None, 1, 1)
        doc.ClearSelection2(True)
        if sketch_status(sk) != "fully_defined":
            note = ("fully_define works on 2D sketches; define a 3D sketch with modify_sketch: relations along_x/along_y/along_z and dimensions." if is3d
                    else "SolidWorks could not fully define every entity; check the sketch in SolidWorks." if datum
                    else "SolidWorks could not use the origin as the datum, so the sketch may still move; tie it to the origin with modify_sketch relations and dimensions.")
    status = sketch_status(sk)
    regions = sk.GetSketchRegionCount()
    feature = g.feature_by_name(doc, name)
    built = bool(feature is not None and feature.GetChildren())  # features use it: this was an edit
    doc.SketchManager.InsertSketch(True)
    doc.ClearSelection2(True)
    out = {"sketch": name, "status": status, "3d": True} if is3d else {"sketch": name, "status": status, "closed_regions": regions}
    if note:
        out["note"] = note
    if regions == 0 and not is3d:
        out["hint"] = "No closed region: extrude and revolve need a closed profile, or thin= to make a wall along an open one (sweep paths and guide curves need neither)."
    if built:
        SW.rebuild(doc)
        if failed := {f.Name: err for f in g.iter_features(doc) if (err := feature_error(f))}:
            out["rebuild_errors"] = failed
        if doc_kind(doc) == "part" and (vol := _volume(doc)) is not None:
            out["volume_mm3"] = vol
    return out


# ------------------------------------------------------------------------------------------ editing

_SEG_RE = re.compile(r"^(seg|pt)(?::(\d+)|@\s*(-?[\d.]+(?:e-?\d+)?)\s*,\s*(-?[\d.]+(?:e-?\d+)?)\s*(?:,\s*(-?[\d.]+(?:e-?\d+)?)\s*)?)$", re.I)

RELATIONS = {
    "horizontal": "sgHORIZONTAL2D", "vertical": "sgVERTICAL2D", "coincident": "sgCOINCIDENT", "tangent": "sgTANGENT",
    "parallel": "sgPARALLEL", "perpendicular": "sgPERPENDICULAR", "concentric": "sgCONCENTRIC", "equal": "sgSAMELENGTH",
    "collinear": "sgCOLINEAR", "fixed": "sgFIXED", "midpoint": "sgATMIDDLE", "coradial": "sgCORADIAL",
    "symmetric": "sgSYMMETRIC", "merge": "sgMERGEPOINTS",
    # 3D sketches: a line along a model axis
    "along_x": "sgALONGX3D", "along_y": "sgALONGY3D", "along_z": "sgALONGZ3D",
}

# the same for points: level with each other, one above the other
POINT_RELATIONS = {
    "horizontal": "sgHORIZONTALPOINTS2D", "vertical": "sgVERTICALPOINTS2D",
    "along_x": "sgALONGXPOINTS3D", "along_y": "sgALONGYPOINTS3D", "along_z": "sgALONGZPOINTS3D",
}


def _xy(p: Any) -> tuple[float, float]:
    p = SW.cast(p, "ISketchPoint")
    return to_mm(p.X), to_mm(p.Y)


def _seg_geom(seg: Any) -> dict:
    """Describe a sketch segment in sketch mm. Keys starting with '_' are for picking only."""
    C = SW.C
    t = seg.GetType()
    r = lambda v: round(v, 4) + 0.0  # noqa: E731
    info: dict[str, Any] = {}
    if t == C.swSketchLINE:
        ln = SW.cast(seg, "ISketchLine")
        a, b = _xy(ln.GetStartPoint2()), _xy(ln.GetEndPoint2())
        info.update(type="line", start=[r(v) for v in a], end=[r(v) for v in b], length=r(math.dist(a, b)), _pick=("line", a, b))
    elif t == C.swSketchARC:
        arc = SW.cast(seg, "ISketchArc")
        c, rad_ = _xy(arc.GetCenterPoint2()), to_mm(arc.GetRadius())
        if arc.IsCircle():
            info.update(type="circle", center=[r(v) for v in c], radius=r(rad_), _pick=("arc", c, rad_, None, None, True))
        else:
            s, e = _xy(arc.GetStartPoint2()), _xy(arc.GetEndPoint2())
            ccw = arc.GetRotationDir() != -1
            info.update(type="arc", center=[r(v) for v in c], radius=r(rad_), start=[r(v) for v in s], end=[r(v) for v in e],
                        _pick=("arc", c, rad_, s, e, ccw))
    elif t == C.swSketchELLIPSE:
        el = SW.cast(seg, "ISketchEllipse")
        c, a, b = _xy(el.GetCenterPoint2()), _xy(el.GetMajorPoint2()), _xy(el.GetMinorPoint2())
        ra, rb = math.dist(c, a), math.dist(c, b)
        ang = math.atan2(a[1] - c[1], a[0] - c[0])
        ring = [(c[0] + ra * math.cos(u) * math.cos(ang) - rb * math.sin(u) * math.sin(ang),
                 c[1] + ra * math.cos(u) * math.sin(ang) + rb * math.sin(u) * math.cos(ang)) for u in (2 * math.pi * k / 72 for k in range(73))]
        info.update(type="ellipse", center=[r(v) for v in c], radius_x=r(ra), radius_y=r(rb), _pick=("poly", ring))
    elif t == C.swSketchSPLINE:
        curve = SW.cast(seg.GetCurve(), "ICurve")
        pts = [_xy(q) for q in SW.cast(seg, "ISketchSpline").GetPoints2() or []]
        ends = pts or [[to_mm(v) for v in q[:2]] for q in _curve_ends(curve)]  # equation curves and converted edges have no fit points
        info.update(type="spline", start=[r(v) for v in ends[0]], end=[r(v) for v in ends[-1]], _pick=("curve", curve))
        if pts:
            info["points"] = len(pts)
    elif t == C.swSketchTEXT:
        info.update(type="text")
    else:
        info.update(type=const_name("swSketch", t).lower())
    if seg.ConstructionGeometry:
        info["construction"] = True
    return info


def _dist(info: dict, p: tuple[float, float]) -> float:
    pick = info.get("_pick")
    if pick is None:
        return float("inf")
    if pick[0] == "line":
        return shapes.dist_to_line(p, pick[1], pick[2])
    if pick[0] == "arc":
        return shapes.dist_to_arc(p, *pick[1:])
    if pick[0] == "curve":
        return to_mm(_curve_dist(pick[1], [mm(p[0]), mm(p[1]), 0.0]))
    return shapes.dist_to_polyline(p, pick[1])


def _segments(sk: Any) -> list[Any]:
    return SW.cast_all(sk.GetSketchSegments(), "ISketchSegment")


def _points(sk: Any) -> list[Any]:
    return SW.cast_all(sk.GetSketchPoints2(), "ISketchPoint")


def _xyz(p: Any) -> list[float]:
    p = SW.cast(p, "ISketchPoint")
    return [p.X, p.Y, p.Z]


def _curve_ends(curve: Any) -> list[list[float]]:
    _, t0, t1, _, _ = curve.GetEndParams()
    return [list(curve.Evaluate2(t, 0))[:3] for t in (t0, t1)]


def _curve_dist(curve: Any, p: list[float]) -> float:
    """Distance (metres) from a point to a spline's curve, not beyond its ends."""
    q = curve.GetClosestPointOn(*p)
    if q is None:
        return float("inf")
    _, t0, t1, _, _ = curve.GetEndParams()
    if t0 - 1e-9 <= q[3] <= t1 + 1e-9:
        return math.dist(p, list(q)[:3])
    return min(math.dist(p, e) for e in _curve_ends(curve))


def _dist3d(seg: Any, p: list[float]) -> float:
    """Distance (metres) from a model point to a 3D sketch segment, bounded to the segment."""
    seg = SW.cast(seg, "ISketchSegment")
    if seg.GetType() == SW.C.swSketchLINE:
        ln = SW.cast(seg, "ISketchLine")
        a, b = _xyz(ln.GetStartPoint2()), _xyz(ln.GetEndPoint2())
        d = [b[i] - a[i] for i in range(3)]
        n2 = sum(c * c for c in d) or 1e-30
        t = max(0.0, min(1.0, sum((p[i] - a[i]) * d[i] for i in range(3)) / n2))
        return math.dist(p, [a[i] + d[i] * t for i in range(3)])
    q = SW.cast(seg.GetCurve(), "ICurve").GetClosestPointOn(*p)
    return math.dist(p, list(q)[:3]) if q is not None else float("inf")


def _seg_geom3d(seg: Any) -> dict:
    """Describe a 3D sketch segment in model mm: type, start, end and true length."""
    C = SW.C
    seg = SW.cast(seg, "ISketchSegment")
    t = seg.GetType()
    r = lambda v: round(to_mm(v), 4) + 0.0  # noqa: E731
    kind = {C.swSketchLINE: "line", C.swSketchARC: "arc", C.swSketchSPLINE: "spline"}.get(t, "curve")
    if t in (C.swSketchLINE, C.swSketchARC):  # an arc's curve is its whole circle, so take its own end points
        ent = SW.cast(seg, "ISketchLine" if t == C.swSketchLINE else "ISketchArc")
        a, b = _xyz(ent.GetStartPoint2()), _xyz(ent.GetEndPoint2())
    else:
        a, b = _curve_ends(SW.cast(seg.GetCurve(), "ICurve"))
    return {"type": kind, "start": [r(v) for v in a], "end": [r(v) for v in b], "length": r(seg.GetLength())}


def _item_xyz(item: Any) -> list[float]:
    """A model point (metres) on a 3D sketch segment (its middle) or point, for placing a dimension."""
    seg = SW.try_cast(item, "ISketchSegment")
    if seg is None:
        return _xyz(item)
    if seg.GetType() == SW.C.swSketchLINE:
        ln = SW.cast(seg, "ISketchLine")
        a, b = _xyz(ln.GetStartPoint2()), _xyz(ln.GetEndPoint2())
        return [(a[i] + b[i]) / 2 for i in range(3)]
    curve = SW.cast(seg.GetCurve(), "ICurve")
    if seg.GetType() == SW.C.swSketchARC:  # the curve is the whole circle: halfway between the arc's own ends
        arc = SW.cast(seg, "ISketchArc")

        def param(q: Any) -> float:
            u = curve.ReverseEvaluate(*_xyz(q))
            return float(u[0] if isinstance(u, (tuple, list)) else u)

        t0, t1 = param(arc.GetStartPoint2()), param(arc.GetEndPoint2())
        if t1 < t0:
            t1 += 2 * math.pi
        return list(curve.Evaluate2((t0 + t1) / 2, 0))[:3]
    _, t0, t1, _, _ = curve.GetEndParams()
    return list(curve.Evaluate2((t0 + t1) / 2, 0))[:3]


def _resolve3d(doc: Any, sk: Any) -> None:
    """Let SolidWorks solve a 3D sketch after a dimension change (some only solve on rebuild): close it,
    rebuild and reopen it. The ISketch object stays valid."""
    name = sketch_name(doc, sk)
    doc.SketchManager.InsertSketch(True)
    SW.rebuild(doc)
    doc.ClearSelection2(True)
    g.select(doc, f"sketch:{name}")
    doc.EditSketch()
    doc.ClearSelection2(True)
    if doc.SketchManager.ActiveSketch is None:
        raise SwError(f"SolidWorks did not reopen {name} after solving it; reopen it with edit_sketch.")


def _sketch_item(sk: Any, ref: str) -> Any:
    """A sketch segment or point: 'seg:N', 'pt:N' (list_sketch indices), 'seg@x,y', 'pt@x,y' (nearest, sketch mm)
    or, in a 3D sketch, 'seg@x,y,z', 'pt@x,y,z' (model mm)."""
    m = _SEG_RE.match(ref.strip())
    if not m:
        raise SwError(f"'{ref}' is not a sketch reference. Use 'seg:N', 'pt:N', 'seg@x,y' or 'pt@x,y' (sketch mm, from list_sketch).")
    kind = m.group(1).lower()
    what = "segments" if kind == "seg" else "points"
    items = _segments(sk) if kind == "seg" else _points(sk)
    if m.group(2) is not None:
        i = int(m.group(2))
        if i >= len(items):
            raise SwError(f"{ref}: the sketch has {len(items)} {what}. Indices change after edits; run list_sketch again.")
        return items[i]
    if m.group(5) is not None:  # 'seg@x,y,z' in a 3D sketch: model mm
        p3 = [mm(float(m.group(k))) for k in (3, 4, 5)]
        dists = [to_mm(math.dist(p3, _xyz(q))) for q in items] if kind == "pt" else [to_mm(_dist3d(s, p3)) for s in items]
    else:
        p = (float(m.group(3)), float(m.group(4)))
        dists = [math.dist(p, _xy(q)) for q in items] if kind == "pt" else [_dist(_seg_geom(s), p) for s in items]
    if not dists:
        raise SwError(f"{ref}: the sketch has no {what}.")
    i = min(range(len(dists)), key=dists.__getitem__)
    if dists[i] > 0.5:
        raise SwError(f"{ref}: the nearest one is {dists[i]:.3f} mm away. Use list_sketch for exact positions.")
    return items[i]


def _select_origin(doc: Any, append: bool, mark: int) -> bool:
    """Select the origin as a sketch reference. By the origin's own point rather than by name: 'Point1@Origin' only
    names it on an English SolidWorks (the Origin feature is '原点' in Japanese, 'Ursprung' in German)."""
    try:
        origin = next(f for f in g.iter_features(doc) if f.GetTypeName2() == "OriginProfileFeature")
        point = SW.cast((SW.cast(origin.GetSpecificFeature2(), "ISketch").GetSketchPoints2() or [])[0], "ISketchPoint")
        data = SW.cast(SW.cast(doc.SelectionManager, "ISelectionMgr").CreateSelectData(), "ISelectData")
        data.Mark = mark
        if point.Select4(append, data):
            return True
    except Exception:
        pass
    return bool(doc.Extension.SelectByID2("Point1@Origin", "EXTSKETCHPOINT", 0, 0, 0, append, mark, None, 0))


def _select_items(doc: Any, sk: Any, refs: list[str], mark: int = 0) -> list[Any]:
    """Add sketch items ('seg@..', 'pt:..'), the origin ('origin') or model entities (edges, faces, planes) to the selection."""
    sm = SW.cast(doc.SelectionManager, "ISelectionMgr")
    out = []
    for ref in refs:
        if ref.strip().lower() == "origin":
            if not _select_origin(doc, True, mark):
                raise SwError("Could not select the sketch origin.")
            out.append(None)
        elif _SEG_RE.match(ref.strip()):
            item = _sketch_item(sk, ref)
            data = SW.cast(sm.CreateSelectData(), "ISelectData")
            data.Mark = mark
            if not item.Select4(True, data):
                raise SwError(f"Could not select {ref}.")
            out.append(item)
        else:
            out += [r.obj for r in g.select(doc, ref, mark=mark)]
    return out


def _pick_segment(doc: Any, sk: Any, at: list[float], ref: str, to_model) -> bool:
    """Select the segment under a sketch point the way a mouse pick does, which SketchTrim needs. The pick
    uses a screen tolerance, so when it lands on a neighbouring segment the view is zoomed in and it is
    retried. Returns True when the view was zoomed; zoom back out only after the trim."""
    want = _sketch_item(sk, ref)
    p = to_model(at)
    sel = SW.cast(doc.SelectionManager, "ISelectionMgr")
    for zoom in (False, True):
        if zoom:
            h = 0.002
            doc.ViewZoomTo2(p[0] - h, p[1] - h, p[2] - h, p[0] + h, p[1] + h, p[2] + h)
        doc.ClearSelection2(True)
        doc.Extension.SelectByID2("", "SKETCHSEGMENT", p[0], p[1], p[2], False, 0, None, 0)
        got = sel.GetSelectedObject6(1, -1) if sel.GetSelectedObjectCount2(-1) else None
        if got is not None and SW.app.IsSame(got, want) == 1:
            return zoom
    doc.ViewZoomtofit2()
    doc.ClearSelection2(True)
    raise SwError(f"Could not pick the segment at {at}; give a point further from other segments.")


def _signature(sk: Any) -> list[str]:
    describe = _seg_geom3d if sk.Is3D() else _seg_geom
    return sorted(str({k: v for k, v in describe(s).items() if not k.startswith("_")}) for s in _segments(sk))


def _where(op: dict, key: str, is3d: bool, default: list[float] | None = None, what: str = "") -> list[float]:
    """A point or direction of an operation as [x, y, z] in mm: two values in a 2D sketch, three in a 3D one."""
    v = op.get(key)
    v = default if v is None else v
    ok = isinstance(v, (list, tuple)) and all(isinstance(c, (int, float)) for c in v)
    if ok and is3d and len(v) == 3:
        return [float(c) for c in v]
    if ok and not is3d and (len(v) == 2 or len(v) == 3 and not v[2]):
        return [float(v[0]), float(v[1]), 0.0]
    raise SwError(f"{op.get('op')} needs {key}:" + ("[x, y, z] in model mm (this is a 3D sketch)" if is3d else "[x, y] in sketch mm") + (f", {what}." if what else "."))


def _item_points(item: Any) -> list[list[float]]:
    """The points (metres) that say where a sketch segment or point lies."""
    seg = SW.try_cast(item, "ISketchSegment")
    if seg is None:
        return [_xyz(item)]
    C, t = SW.C, seg.GetType()
    if t == C.swSketchLINE:
        x = SW.cast(seg, "ISketchLine")
        return [_xyz(x.GetStartPoint2()), _xyz(x.GetEndPoint2())]
    if t == C.swSketchARC:
        x = SW.cast(seg, "ISketchArc")
        return [_xyz(q) for q in ([x.GetCenterPoint2()] if x.IsCircle() else [x.GetCenterPoint2(), x.GetStartPoint2(), x.GetEndPoint2()])]
    if t == C.swSketchELLIPSE:
        x = SW.cast(seg, "ISketchEllipse")
        return [_xyz(q) for q in (x.GetCenterPoint2(), x.GetMajorPoint2(), x.GetMinorPoint2())]
    if t == C.swSketchTEXT:
        return [list(SW.cast(seg, "ISketchText").GetCoordinates())[:3]]
    return _curve_ends(SW.cast(seg.GetCurve(), "ICurve"))


def _lies(got: list[list[float]], want: list[list[float]], tol: float = 1e-6) -> bool:
    return len(got) == len(want) and all(min(math.dist(p, q) for q in got) < tol for p in want)


def _turned(p: list[float], c: list[float], axis: list[float], a: float) -> list[float]:
    """Point p turned by the angle a about the axis (a unit vector) through c."""
    v = [p[i] - c[i] for i in range(3)]
    along = sum(v[i] * axis[i] for i in range(3)) * (1 - math.cos(a))
    cross = [axis[1] * v[2] - axis[2] * v[1], axis[2] * v[0] - axis[0] * v[2], axis[0] * v[1] - axis[1] * v[0]]
    return [c[i] + v[i] * math.cos(a) + cross[i] * math.sin(a) + axis[i] * along for i in range(3)]


def _own_items(doc: Any, sk: Any, kind: str, refs: list[str]) -> list[Any]:
    """Select segments and points of the sketch itself."""
    if odd := [r for r in refs if not _SEG_RE.match(r.strip())]:
        raise SwError(f"{kind} takes segments and points of this sketch ('seg:N', 'seg@x,y', 'pt@x,y'), not {odd[0]}.")
    return _select_items(doc, sk, refs)


def _placed(doc: Any, sk: Any, kind: str, items: list[Any], steps: int, act, place) -> None:
    """Run `act`, which moves the selected items or makes copies of them in `steps` steps, and check the result:
    SolidWorks says nothing when relations or dimensions hold the items, and then does nothing or something else.
    place(p, k) is where a point p of an item belongs after step k (metres)."""
    was, had = [_item_points(x) for x in items], _contents(sk)
    act()
    if steps == 0:  # moved
        off = [(p, q) for pts, x in zip(was, items) for p, q in zip([place(p, 1) for p in pts], _item_points(x)) if math.dist(p, q) > 1e-6]
        if not off:
            return
        if all(math.dist(p, q) < 1e-9 for pts, x in zip(was, items) for p, q in zip(pts, _item_points(x))):
            raise SwError(f"SolidWorks did not {kind} the items: relations or dimensions hold them. Delete those, or change a dimension instead.")
        mm3 = lambda v: [round(to_mm(c), 4) + 0.0 for c in (v if sk.Is3D() else v[:2])]  # noqa: E731
        raise SwError(f"SolidWorks moved the items, but not to where they should be: a point is at {mm3(off[0][1])} instead of {mm3(off[0][0])}, "
                      "because relations or dimensions hold them. Look with list_sketch before going on.")
    now = {True: [_item_points(x) for x in _segments(sk) if (x.GetType(), *x.GetID()) not in had], False: [_item_points(x) for x in _points(sk)]}
    kinds = [SW.try_cast(x, "ISketchSegment") is not None for x in items]
    missing = [k for k in range(1, steps + 1) for seg, pts in zip(kinds, was) if not any(_lies(q, [place(p, k) for p in pts]) for q in now[seg])]
    if missing:
        left = _take_back(doc, sk, had)
        raise SwError(f"SolidWorks did not place copy {missing[0]} of the items where it belongs. {left or 'No copy was kept.'}")


@tool(READ_ONLY)
def list_sketch(
    sketch: Annotated[str | None, Field(description="Sketch name; default is the open sketch.")] = None,
    near: Annotated[list[float] | None, Field(description="Sort by distance from this sketch point [x, y] (mm; [x, y, z] model mm in a 3D sketch).")] = None,
    limit: Annotated[int, Field(ge=1, le=500)] = 100,
) -> dict:
    """Segments and points of a sketch in sketch coordinates (mm), with the indices that modify_sketch
    takes as 'seg:N' and 'pt:N'. Indices change after every edit; 'seg@x,y' and 'pt@x,y' do not."""
    doc = SW.active()
    if sketch:
        f = g.feature_by_name(doc, sketch)
        if f is None or f.GetTypeName2() not in ("ProfileFeature", "3DProfileFeature"):
            raise SwError(f"'{sketch}' is not a sketch. Use list_features to see sketch names.")
        sk = SW.cast(f.GetSpecificFeature2(), "ISketch")
    else:
        sk = active_sketch(doc)
    segs = []
    is3d = bool(sk.Is3D())
    if is3d:  # model coordinates
        if near and len(near) != 3:
            raise SwError("In a 3D sketch 'near' is [x, y, z] in model mm.")
        for i, s in enumerate(_segments(sk)):
            row = {"i": i, **_seg_geom3d(s)}
            if near:
                row["_d"] = to_mm(_dist3d(s, [mm(v) for v in near]))
            segs.append(row)
        pts = [{"i": i, "at": [round(to_mm(v), 4) + 0.0 for v in _xyz(p)]} for i, p in enumerate(_points(sk))]
    else:
        for i, s in enumerate(_segments(sk)):
            info = _seg_geom(s)
            row = {"i": i, **{k: v for k, v in info.items() if not k.startswith("_")}}
            if near:
                row["_d"] = _dist(info, (near[0], near[1]))
            segs.append(row)
        pts = [{"i": i, "at": [round(v, 4) + 0.0 for v in _xy(p)]} for i, p in enumerate(_points(sk))]
    if near:
        segs.sort(key=lambda r: r.pop("_d"))
        pts.sort(key=lambda r: math.dist(r["at"], near[:len(r["at"])]))
    if is3d:
        return {"sketch": sketch or sketch_name(doc, sk), "status": sketch_status(sk), "3d": True, "units": "model mm",
                "segment_count": len(segs), "segments": segs[:limit], "point_count": len(pts), "points": pts[:limit]}
    return {"sketch": sketch or sketch_name(doc, sk), "status": sketch_status(sk), "segment_count": len(segs), "segments": segs[:limit],
            "point_count": len(pts), "points": pts[:limit], **SketchFrame(sk).describe()}


def _no_dim_prompt(fn):
    """Run fn without the dialogs SolidWorks has for a new dimension: the one that asks for its value, and the one that
    asks whether a dimension that over-defines the sketch should be driven (it is made driven)."""
    app_, C = SW.app, SW.C
    want = {C.swInputDimValOnCreate: False, C.swSketchOverdefiningDimsPromptToSetState: False, C.swSketchOverdefiningDimsSetDrivenByDefault: True}
    old = {k: app_.GetUserPreferenceToggle(k) for k in want}
    try:
        for k, v in want.items():
            app_.SetUserPreferenceToggle(k, v)
        return fn()
    finally:
        for k, v in old.items():
            app_.SetUserPreferenceToggle(k, v)


def _dimension(doc: Any, sk: Any, op: dict, items: list[str], to_model) -> dict:
    C = SW.C
    value = None if op.get("value") is None else float(op["value"])
    if value is not None and value <= 0:  # SolidWorks takes 0 and cannot solve the sketch, and a negative one turns the line round
        raise SwError(f"dimension: value must be above 0, not {value:g}. For no distance use a relation (coincident, collinear); to turn something round, move it.")
    picked = _select_items(doc, sk, items)
    at = op.get("at")
    is3d = bool(sk.Is3D())
    orient = (op.get("orientation") or "aligned").lower()
    if is3d and orient != "aligned":
        raise SwError("In a 3D sketch dimensions are aligned (true length); use relations along_x/y/z for the direction.")
    if at is not None:
        if is3d and len(at) != 3:
            raise SwError("In a 3D sketch 'at' is [x, y, z] in model mm.")
        p = to_model(at)
    else:
        lines = [_item_points(x) for x, r in zip(picked, items) if len(picked) == len(items) == 2 and re.match(r"\s*seg", r, re.I) and x.GetType() == C.swSketchLINE]
        p = shapes.wedge(*lines) if len(lines) == 2 else None  # the text picks which of the angles between two lines is dimensioned
        if p is not None:
            p = p if is3d else SketchFrame(sk).to_model(p)
        else:  # beside the first item
            first = picked[0] if _SEG_RE.match(items[0].strip()) else None
            if is3d:
                base = [to_mm(v) for v in _item_xyz(first)] if first is not None else [0, 0, 0]
            elif first is None or items[0].strip().lower().startswith("pt"):
                base = [0, 0] if first is None else _xy(first)
            else:
                info = _seg_geom(first)
                base = info.get("center") or info.get("start") or [0, 0]
            p = to_model([c + 5 for c in base])
    add = {"aligned": doc.AddDimension2, "horizontal": doc.AddHorizontalDimension2, "vertical": doc.AddVerticalDimension2}.get(orient)
    if add is None:
        raise SwError("dimension orientation must be aligned, horizontal or vertical.")
    was_over = sk.GetConstrainedStatus() in (4, 5, 6)
    dd = _no_dim_prompt(lambda: add(p[0], p[1], p[2]))
    if dd is None:
        doc.SetPickMode()  # a failed add leaves the dimension tool running, and the next dimension would fail too
        raise SwError("SolidWorks could not dimension the selection.")
    d = SW.cast(SW.cast(dd, "IDisplayDimension").GetDimension2(0), "IDimension")
    name = "@".join(d.FullName.split("@")[:2])
    angular = d.GetType() == C.swDimensionParamTypeDoubleAngular
    unit = "deg" if angular else "mm"

    def read() -> float:
        v = d.GetSystemValue3(C.swThisConfiguration, None)
        v = v[0] if isinstance(v, (tuple, list)) else v
        return round(math.degrees(v), 6) if angular else to_mm(v)

    def refuse(why: str) -> None:
        """Take the new dimension out again, so that a second try does not meet it, and say why."""
        doc.ClearSelection2(True)
        gone = doc.Extension.SelectByID2(name, "DIMENSION", 0, 0, 0, False, 0, None, 0) and doc.Extension.DeleteSelection2(0)
        raise SwError(f"{why} " + ("The dimension was not kept." if gone else f"{name} is still in the sketch; delete it before trying again."))

    out: dict[str, Any] = {}
    measured = read()
    driven = d.DrivenState == C.swDimensionDriven
    if driven and value is not None:
        refuse(f"The sketch is already defined there (it measures {measured:g} {unit}), so {value:g} {unit} cannot be set with another dimension. "
               "Change the dimension that is there with set_dimensions, or delete the relation or dimension that holds it.")
    if driven:
        out["driven"] = True
    if value is not None:
        r = d.SetSystemValue3(math.radians(value) if angular else mm(value), C.swSetValue_InAllConfigurations, None)
        if r not in (0, None):
            refuse(f"SolidWorks rejected {value:g} {unit} (it measures {measured:g} {unit})" + {
                C.swSetValue_InvalidValue: ": that is not a possible value here.", C.swSetValue_DrivenDimension: ": other dimensions or relations already define it.",
                C.swSetValue_FrozenFeatureOwner: ": the sketch is frozen in the feature tree."}.get(r, "."))
    if not was_over and sk.GetConstrainedStatus() in (4, 5, 6):
        if value is not None:
            d.SetSystemValue3(math.radians(measured) if angular else mm(measured), C.swSetValue_InAllConfigurations, None)
        refuse(f"With {value if value is not None else measured:g} {unit} the sketch cannot be solved together with its other relations and dimensions.")
    if value is not None and is3d:
        _resolve3d(doc, sk)
    out.update({"dimension": name, "value": read(), "unit": unit})
    if value is not None:
        out["was"] = measured
    return out


def _merge(doc: Any, sk: Any, refs: list[str]) -> list[float]:
    """Join end points into one, which leaves fewer points but no relation to count. SolidWorks merges two at a time;
    the first point given stays where it is. The answer is where the point is, in mm."""
    points = _own_items(doc, sk, "merge", refs)
    if len(points) < 2 or any(not r.strip().lower().startswith("pt") for r in refs):
        raise SwError("merge needs two or more points of this sketch, items:['pt@x,y', 'pt@x,y'].")
    for ref, p in zip(refs[1:], points[1:]):
        n = sk.GetSketchPointsCount2()
        doc.ClearSelection2(True)
        points[0].Select4(True, None)
        p.Select4(True, None)
        doc.SketchAddConstraints(RELATIONS["merge"])
        if sk.GetSketchPointsCount2() >= n:
            raise SwError(f"SolidWorks did not merge {refs[0]} and {ref}; they must be end points of different segments that nothing holds apart.")
    return [round(to_mm(c), 4) + 0.0 for c in _xyz(points[0])[:3 if sk.Is3D() else 2]]


def _reach(item: Any) -> list[list[float]]:
    """Points (metres) whose box is the box round a sketch segment."""
    seg = SW.try_cast(item, "ISketchSegment")
    t = seg.GetType() if seg is not None else None
    if t == SW.C.swSketchARC:
        x = SW.cast(seg, "ISketchArc")
        c, full = _xyz(x.GetCenterPoint2()), x.IsCircle()
        ends = [None, None] if full else [_xyz(q)[:2] for q in (x.GetStartPoint2(), x.GetEndPoint2())]
        return [[*q, c[2]] for q in shapes.arc_reach(c[:2], x.GetRadius(), *ends, x.GetRotationDir() != -1)]
    if t == SW.C.swSketchELLIPSE:
        (cx, cy, z), a, b = _item_points(seg)
        w, h = math.hypot(a[0] - cx, b[0] - cx), math.hypot(a[1] - cy, b[1] - cy)
        return [[cx - w, cy - h, z], [cx + w, cy + h, z]]
    if t == SW.C.swSketchSPLINE:
        curve = SW.cast(seg.GetCurve(), "ICurve")
        _, t0, t1, _, _ = curve.GetEndParams()
        return [list(curve.Evaluate2(t0 + (t1 - t0) * k / 200, 0))[:3] for k in range(201)]
    return _item_points(item)


def _pattern(doc: Any, sk: Any, op: dict, items: list[Any]) -> str | None:
    """Linear or circular sketch pattern of the selected items; the answer is a note when it is one."""
    if op.get("center") is not None:  # circular, about center
        c = [mm(v) for v in _where(op, "center", False)]
        count = int(op.get("count", 2))
        total = math.radians(float(op.get("angle", 360)))
        if count < 2 or not total:
            raise SwError("A circular pattern needs count (at least 2, the items included) and an angle other than zero.")
        step = total / count if abs(abs(total) - 2 * math.pi) < 1e-9 else total / (count - 1)
        place = lambda p, k: _turned(p, c, [0.0, 0.0, 1.0], k * step)  # noqa: E731
        # SolidWorks takes the pattern's centre as a distance and a direction from the middle of the box round the items,
        # and its spacing clockwise
        box = [p for x in items for p in _reach(x)]
        ref = [(min(p[i] for p in box) + max(p[i] for p in box)) / 2 for i in range(2)]
        away = [c[i] - ref[i] for i in range(2)]
        try:
            _placed(doc, sk, "pattern", items, count - 1, lambda: doc.CreateCircularSketchStepAndRepeat(
                math.hypot(*away), math.atan2(away[1], away[0]) % (2 * math.pi), count, -step, True, ""), place)
            return None
        except SwError:  # e.g. the middle of the items is the centre, which a pattern cannot have
            doc.ClearSelection2(True)
            for x in items:
                x.Select4(True, None)
            _placed(doc, sk, "pattern", items, count - 1, lambda: doc.Extension.RotateOrCopy(True, count - 1, False, *c, 0, 0, 1, step), place)
            return "SolidWorks would not pattern these items about that centre, so they are plain copies: changing the originals does not change them."
    pair = lambda v, rest: [v, rest] if isinstance(v, (int, float)) else list(v)  # noqa: E731 - one number is the first direction only
    nx, ny = (int(v) for v in pair(op.get("count") or 2, 1))
    dx, dy = (mm(v) for v in pair(op.get("spacing") or 0, 0))
    if nx < 1 or ny < 1 or nx * ny < 2 or nx > 1 and not dx or ny > 1 and not dy:
        raise SwError("A linear pattern needs count:[nx, ny] (the items included) and spacing:[dx, dy] with a distance in each direction that has more than one.")
    ang = math.radians(float(op.get("angle", 0)))
    # spacings must be positive; a negative one turns its direction round
    ax, ay = ang + (math.pi if dx < 0 else 0.0), ang + math.pi / 2 + (math.pi if dy < 0 else 0.0)
    ux, uy = (math.cos(ang), math.sin(ang)), (-math.sin(ang), math.cos(ang))
    at = [(i * dx, j * dy) for j in range(ny) for i in range(nx)]
    _placed(doc, sk, "pattern", items, nx * ny - 1, lambda: doc.CreateLinearSketchStepAndRepeat(nx, ny, abs(dx), abs(dy), ax, ay, ""),
            lambda p, k: [p[0] + at[k][0] * ux[0] + at[k][1] * uy[0], p[1] + at[k][0] * ux[1] + at[k][1] * uy[1], p[2]])
    return None


def _tangent(sk: Any, seg: Any, h: Any, at: list[float], angle: float, weight: float | None) -> dict:
    """Direct a spline through the fit point `at` (metres) whose handle is h; the spline is put back when SolidWorks
    cannot do it."""
    C, wrong = SW.C, (4, 5, 6)
    if weight is not None and sum(math.dist([h.X, h.Y, h.Z], p) < 1e-6 for p in _curve_ends(SW.cast(seg.GetCurve(), "ICurve"))) != 1:
        # both sides of such a point have one, each changes the other, and SolidWorks keeps neither as given
        raise SwError("spline_tangent: weight can be set at the two ends of a spline only; between them give the angle alone.")
    was_wrong, was_driving = sk.GetConstrainedStatus() in wrong, h.TangentDriving
    h.TangentDriving = True
    sides = (C.swTangentMagnitudeDirection1, C.swTangentMagnitudeDirection2)  # the end of a spline has one of them
    was_angle, was_weight = h.TangentRadialDirection, [h.TangentMagnitude(side) for side in sides]
    h.TangentRadialDirection = math.radians(angle)
    out: dict[str, Any] = {}
    fault = ""
    if weight is not None:
        for side in sides:
            h.SetTangentMagnitude(side, weight)
        out["weight"] = weight
        if not any(abs(h.TangentMagnitude(side) - weight) < 1e-6 * weight for side in sides):
            fault = f"SolidWorks did not take the weight {weight:g}."
    if not was_wrong and sk.GetConstrainedStatus() in wrong:  # the next edit of such a sketch can lose the spline
        fault = f"SolidWorks cannot solve the spline with this tangent{'' if weight is None else f' and weight {weight:g}'}."
    if not fault:
        curve = SW.cast(seg.GetCurve(), "ICurve")
        d = list(curve.Evaluate2(curve.GetClosestPointOn(*at)[3], 1))[3:5]
        got = math.degrees(math.atan2(d[1], d[0]))
        if min(abs((got - angle + 180) % 360 - 180), abs((got - angle) % 360 - 180)) <= 0.01:
            return {**out, "tangent_deg": round(got, 3)}
        fault = f"SolidWorks did not set the tangent (it is {got:.2f} deg)."
    if weight is not None:
        for side, v in zip(sides, was_weight):
            h.SetTangentMagnitude(side, v)
        fault += f" The weight there is {max(was_weight):.3g} now; one of that order keeps the curve smooth, larger ones make it loop."
    h.TangentRadialDirection = was_angle
    h.TangentDriving = was_driving
    raise SwError(fault + (" The spline was put back as it was." if was_wrong or sk.GetConstrainedStatus() not in wrong else " The spline could not be put back; undo it or draw it again."))


_ON_ITEMS = ("delete", "move", "copy", "rotate", "block", "pattern", "offset", "fillet", "chamfer", "construction", "relation", "dimension")


def _op(doc: Any, sk: Any, op: dict) -> dict:
    C = SW.C
    sm = doc.SketchManager
    kind = (op.get("op") or "").lower()
    items = op.get("items") or []
    if isinstance(items, str):
        items = [items]
    is3d = bool(sk.Is3D())
    frame = SketchFrame(sk)
    to_model = lambda p: [mm(c) for c in p] if is3d else frame.to_model([mm(p[0]), mm(p[1]), 0.0])  # noqa: E731
    seg_at = lambda p: "seg@" + ",".join(f"{c:.6f}" for c in (p if is3d else p[:2]))  # noqa: E731
    if kind in _ON_ITEMS and not items:
        raise SwError(f"{kind} needs items, a list such as ['seg@x,y', 'pt@x,y'] (list_sketch shows them).")
    if kind == "offset" and is3d:
        raise SwError("offset works in 2D sketches only.")
    out: dict[str, Any] = {"op": kind}
    doc.ClearSelection2(True)
    n = len(_segments(sk))

    if kind == "delete":
        _select_items(doc, sk, items)
        if not doc.Extension.DeleteSelection2(0):
            raise SwError("SolidWorks could not delete the selection.")
    elif kind in ("move", "copy"):
        by = [mm(c) for c in _where(op, "by", is3d, what="how far to go")]
        copies = int(op.get("count", 1)) if kind == "copy" else 0
        if not any(by) or kind == "copy" and copies < 1:
            raise SwError(f"{kind} needs by, a distance other than zero" + (", and count of at least 1." if kind == "copy" else "."))
        _placed(doc, sk, kind, _own_items(doc, sk, kind, items), copies,
                lambda: doc.Extension.MoveOrCopy(kind == "copy", max(copies, 1), bool(op.get("keep_relations", False)), 0, 0, 0, *by),
                lambda p, k: [p[i] + k * by[i] for i in range(3)])
    elif kind == "set_point":
        to = op.get("to")
        if len(items) != 1 or not to or len(to) not in (2, 3):
            raise SwError("set_point needs one point (items:['pt@x,y']) and to:[x, y] (or [x, y, z] in a 3D sketch).")
        pt = SW.cast(_sketch_item(sk, items[0]), "ISketchPoint")
        q = [mm(c) for c in to] + [0.0] * (3 - len(to))
        sm.AddToDB = True
        try:
            ok = pt.SetCoords(*q)
        finally:
            sm.AddToDB = False
        got = [pt.X, pt.Y, pt.Z]
        if not ok or math.dist(got, q) > 1e-7:
            raise SwError(f"SolidWorks could not put the point at {to}; relations or dimensions may hold it (it is at {[round(to_mm(c), 4) for c in got]}).")
    elif kind == "insert_block":
        file, at = op.get("file"), op.get("at") or [0, 0]
        if not file:
            raise SwError("insert_block needs file (a .sldblk block file) and at:[x, y].")
        path = app().path(file, must_exist=True, suffixes=(".sldblk",))
        mu = SW.cast(SW.app.GetMathUtility(), "IMathUtility")
        where = mu.CreatePoint(_doubles([mm(at[0]), mm(at[1]), 0.0]))
        scale, ang = float(op.get("scale", 1.0)), math.radians(float(op.get("angle", 0)))
        # a block file already in the document is placed again from its definition (a second load fails)
        defn = next((d for d in SW.cast_all(sm.GetSketchBlockDefinitions() or [], "ISketchBlockDefinition")
                     if (d.FileName or "").lower() == str(path).lower()), None)
        if defn is not None:
            inst = sm.InsertSketchBlockInstance(defn, where, scale, ang)
        else:
            inst = sm.MakeSketchBlockFromFile(where, str(path), bool(op.get("linked", False)), scale, ang)
        if inst is None:
            raise SwError(f"SolidWorks could not insert the block {path.name}.")
        out["block"] = path.name
    elif kind == "spline_tangent":
        at, angle = op.get("at"), op.get("angle")
        if len(items) != 1 or not at or angle is None:
            raise SwError("spline_tangent needs one spline (items:['seg@x,y']), at:[x, y] (one of its fit points) and angle (degrees from sketch x).")
        if op.get("weight") is not None and float(op["weight"]) <= 0:
            raise SwError("spline_tangent: weight must be above 0.")
        seg = SW.cast(_sketch_item(sk, items[0]), "ISketchSegment")
        if seg.GetType() != C.swSketchSPLINE:
            raise SwError(f"{items[0]} is not a spline.")
        sp = SW.cast(seg, "ISketchSpline")
        q = [mm(c) for c in at] + [0.0] * (3 - len(at))
        handles = SW.cast_all(sp.GetSplineHandles(), "ISplineHandle")
        h = min(handles, key=lambda x: math.dist([x.X, x.Y, x.Z], q)) if handles else None
        if h is None or math.dist([h.X, h.Y, h.Z], q) > 1e-5:
            raise SwError(f"{at} is not a fit point of that spline; use list_sketch for its points.")
        out.update(_tangent(sk, seg, h, q, float(angle), None if op.get("weight") is None else float(op["weight"])))
    elif kind == "picture":
        file, at, width = op.get("file"), op.get("at") or [0, 0], op.get("width")
        if not file or not width:
            raise SwError("picture needs file (a PNG, JPG or BMP), at:[x, y] (lower-left corner) and width (mm; the height keeps the aspect ratio).")
        path = app().path(file, must_exist=True, suffixes=(".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"))
        pic = sm.InsertSketchPicture2(str(path), True)
        if pic is None:
            raise SwError(f"SolidWorks could not insert the picture {path.name}.")
        pic = SW.cast(pic, "ISketchPicture")
        w0, h0 = pic.GetSize(0.0, 0.0)[:2]
        h_mm = mm(width) * (h0 / w0) if w0 else mm(width)
        pic.SetSize(mm(width), h_mm, True)
        pic.SetOrigin(mm(at[0]), mm(at[1]))
        out["picture"] = path.name
        out["size_mm"] = [round(to_mm(c), 3) for c in pic.GetSize(0.0, 0.0)[:2]]
        out["origin_mm"] = [round(to_mm(c), 3) for c in pic.GetOrigin(0.0, 0.0)[:2]]
    elif kind == "spline_insert":
        at = op.get("at")
        if len(items) != 1 or not at:
            raise SwError("spline_insert needs one spline (items:['seg@x,y']) and at:[x, y], a point on or near it.")
        seg = SW.cast(_sketch_item(sk, items[0]), "ISketchSegment")
        if seg.GetType() != C.swSketchSPLINE:
            raise SwError(f"{items[0]} is not a spline.")
        sp = SW.cast(seg, "ISketchSpline")
        count = sp.GetPointCount()
        q = [mm(c) for c in at] + [0.0] * (3 - len(at))
        on = list(SW.cast(seg.GetCurve(), "ICurve").GetClosestPointOn(*q))[:3]
        if not sp.InsertPoint(*on) or sp.GetPointCount() != count + 1:
            raise SwError(f"SolidWorks could not insert a spline point near {at}.")
        out["inserted"] = [round(to_mm(c), 4) for c in on[:len(at)]]
    elif kind == "block":
        base, copies = op.get("base") or [0, 0], op.get("copies") or []
        if not items:
            raise SwError("block needs items (the geometry to make a block of), base:[x, y] and copies:[[x, y], ...].")
        _select_items(doc, sk, items)
        mu = SW.cast(SW.app.GetMathUtility(), "IMathUtility")
        defn = sm.MakeSketchBlockFromSelected(mu.CreatePoint(_doubles([mm(base[0]), mm(base[1]), 0.0])))
        doc.ClearSelection2(True)
        if defn is None:
            raise SwError("SolidWorks could not make a block of those items.")
        defn = SW.cast(defn, "ISketchBlockDefinition")
        ang = math.radians(float(op.get("angle", 0)))
        for at in copies:
            if sm.InsertSketchBlockInstance(defn, mu.CreatePoint(_doubles([mm(at[0]), mm(at[1]), 0.0])), 1.0, ang) is None:
                raise SwError(f"SolidWorks could not place a block instance at {at}.")
        out["block"] = SW.cast(defn.GetFeature(), "IFeature").Name if defn.GetFeature() is not None else None
        out["instances"] = defn.GetInstanceCount()
        if op.get("save_as"):
            target = app().path(str(op["save_as"]), suffixes=(".sldblk",))
            if not defn.Save(str(target)) or not target.exists():
                raise SwError(f"SolidWorks could not save the block to {target}.")
            out["saved"] = str(target)
    elif kind == "rotate":
        c = [mm(v) for v in _where(op, "center", is3d, [0, 0, 0])]
        axis = _where(op, "axis", True, [0, 0, 1]) if is3d else [0.0, 0.0, 1.0]
        size = math.hypot(*axis)
        angle = math.radians(float(op.get("angle") or 0))
        copies = int(op.get("count", 1)) if op.get("copy") else 0
        if not angle or not size or op.get("copy") and copies < 1:
            raise SwError("rotate needs an angle other than zero (degrees), " + ("an axis [x, y, z] with a length, " if is3d else "") + "and with copy:true a count of at least 1.")
        axis = [v / size for v in axis]
        run = sm.RotateOrCopy3DAboutVector if is3d else doc.Extension.RotateOrCopy
        _placed(doc, sk, kind, _own_items(doc, sk, kind, items), copies,
                lambda: run(bool(copies), max(copies, 1), bool(op.get("keep_relations", False)), *c, *axis, angle),
                lambda p, k: _turned(p, c, axis, k * angle))
    elif kind == "trim":
        at = _where(op, "at", is3d, what="a point on the piece to remove")
        before = _signature(sk)
        zoomed = _pick_segment(doc, sk, at, seg_at(at), to_model)
        # the pick point is in sketch coordinates here (SelectByID2 above took model coordinates);
        # SketchTrim returns False even when it trims
        sm.SketchTrim(C.swSketchTrimClosest, *[mm(v) for v in at])
        if zoomed:
            doc.ViewZoomtofit2()
        if _signature(sk) == before:
            raise SwError(f"Nothing was trimmed at {at}. The point must lie on a segment.")
    elif kind in ("extend", "split"):
        at = _where(op, "at", is3d, what=f"a point on the segment, {'near the end to extend' if kind == 'extend' else 'where to split it'}")
        before = _signature(sk)
        if kind == "extend":
            zoomed = _pick_segment(doc, sk, at, seg_at(at), to_model)
            sm.SketchExtend(*[mm(v) for v in at])
            if zoomed:
                doc.ViewZoomtofit2()
        else:
            _sketch_item(sk, seg_at(at)).Select4(False, None)
            doc.SplitOpenSegment(*[mm(v) for v in at])
        if _signature(sk) == before:
            raise SwError(f"Nothing was {'extended' if kind == 'extend' else 'split'} at {at}." + (" The segment must reach another segment when extended." if kind == "extend" else ""))
    elif kind == "pattern":
        if note := _pattern(doc, sk, op, _own_items(doc, sk, kind, items)):
            out["note"] = note
    elif kind == "offset":
        d = float(op.get("distance", 0))
        if not d:
            raise SwError("offset needs a non-zero distance (mm; the sign picks the side).")
        _select_items(doc, sk, items)
        if not sm.SketchOffset2(mm(d), bool(op.get("both_sides", False)), bool(op.get("chain", True)), 0, 0, False) or len(_segments(sk)) == n:
            raise SwError("SolidWorks could not offset the selection; a smaller distance may work.")
    elif kind == "convert":
        refs = op.get("refs") or items
        if not refs:
            raise SwError("convert needs refs: model edges or faces ('edge@x,y,z', 'face:N') to project into the sketch.")
        for r in refs:
            g.select(doc, r)
        if not sm.SketchUseEdge3(bool(op.get("chain", False)), bool(op.get("inner_loops", True))):
            raise SwError("SolidWorks could not convert the selected entities.")
    elif kind in ("fillet", "chamfer"):
        size = float(op.get("radius" if kind == "fillet" else "distance") or 0)
        if size <= 0:
            raise SwError(f"{kind} needs {'radius' if kind == 'fillet' else 'distance'} (mm) above 0.")
        corners = [items]  # the two segments that meet
        # one corner at a time: given several at once SolidWorks leaves out those that do not fit and says nothing.
        # First where they all are, because pt:N indices change on the way
        if all(r.strip().lower().startswith("pt") for r in items):
            corners = [["pt@" + ",".join(f"{to_mm(c):.6f}" for c in _xyz(_sketch_item(sk, r))[:3 if is3d else 2])] for r in items]
        for k, corner in enumerate(corners):
            doc.ClearSelection2(True)
            now = len(_segments(sk))
            _select_items(doc, sk, corner)
            if kind == "fillet":
                r = sm.CreateFillet(mm(size), C.swConstrainedCornerKeepGeometry)
            else:  # the second distance counts for an equal chamfer too: with 0 SolidWorks throws and leaves a side cut in two
                r = sm.CreateChamfer(C.swSketchChamfer_DistanceEqual, mm(size), mm(size))
            if r is None or len(_segments(sk)) == now:
                raise SwError(f"SolidWorks could not add the sketch {kind} at {items[k] if len(corners) > 1 else ' and '.join(items)}"
                              + (f" (done before it: {', '.join(items[:k])})" if k else "")
                              + ". Give corner points ('pt@x,y') where two segments meet, and a size that fits their lengths.")
    elif kind == "construction":
        if odd := [r for r in items if not r.strip().lower().startswith("seg")]:
            raise SwError(f"construction takes segments ('seg:N', 'seg@x,y'), not {odd[0]}.")
        on = bool(op.get("on", True))
        for r, it in zip(items, _select_items(doc, sk, items)):
            it.ConstructionGeometry = on
            if bool(it.ConstructionGeometry) != on:
                raise SwError(f"SolidWorks did not change {r}.")
    elif kind == "relation":
        rel = (op.get("type") or "").lower()
        if rel not in RELATIONS:
            raise SwError(f"Unknown relation '{rel}'. Use one of {', '.join(RELATIONS)}.")
        if rel == "merge":
            out["at"] = _merge(doc, sk, items)
            doc.ClearSelection2(True)
            return out
        _select_items(doc, sk, items)
        rm = SW.cast(sk.RelationManager, "ISketchRelationManager")
        before = rm.GetRelationsCount(C.swAll)
        was_over = sk.GetConstrainedStatus() in (4, 5, 6)
        on_points = all(re.match(r"\s*(pt[:@]|origin\s*$|vertex@|point:)", r, re.I) for r in items)
        doc.SketchAddConstraints(POINT_RELATIONS.get(rel, RELATIONS[rel]) if on_points else RELATIONS[rel])
        if rm.GetRelationsCount(C.swAll) == before:
            raise SwError(f"SolidWorks did not add the {rel} relation; check that the items suit it and that it does not exist already.")
        if not was_over and sk.GetConstrainedStatus() in (4, 5, 6):
            # a conflicting relation over-defines the sketch: take it back out
            added = SW.cast_all(rm.GetRelations(C.swAll), "ISketchRelation")[before:]
            for r in added:
                rm.DeleteRelation(r)
            doc.ClearSelection2(True)
            raise SwError(f"The {rel} relation conflicts with the sketch's existing relations or dimensions and was not added.")
    elif kind == "dimension":
        out.update(_dimension(doc, sk, op, items, to_model))
    else:
        raise SwError(f"Unknown sketch operation '{kind}'. Use delete, move, copy, rotate, block, insert_block, set_point, spline_insert, spline_tangent, picture, trim, extend, split, pattern, offset, convert, fillet, chamfer, "
                      "construction, relation or dimension.")
    doc.ClearSelection2(True)
    change = len(_segments(sk)) - n
    if change > 0:
        out["segments_added"] = change
    elif change < 0:
        out["segments_removed"] = -change
    return out


@tool(WRITES)
def modify_sketch(
    operations: Annotated[list[dict[str, Any]], Field(description=(
        "Edits to the open sketch, applied in order. Items are 'seg:N' / 'pt:N' (indices from list_sketch, which change after "
        "every edit) or 'seg@x,y' / 'pt@x,y' (the segment or point nearest that sketch point, mm), plus 'origin'. In a 3D sketch every "
        "point and distance has three values, in model mm: 'seg@x,y,z', by:[dx, dy, dz], at:[x, y, z]. Operations: "
        "{op:'delete', items}, {op:'move', items, by:[dx, dy]}, {op:'copy', items, by, count}, "
        "{op:'rotate', items, center:[x, y], angle (deg, counterclockwise), copy, count} (in a 3D sketch about axis:[x, y, z], default Z), "
        "{op:'trim', at:[x, y]} (removes the piece of the segment under the point, up to the nearest intersections), "
        "{op:'extend', at:[x, y]} (extends the segment from its end nearest the point to the next segment), "
        "{op:'split', at:[x, y]} (splits an open segment at the point), "
        "{op:'pattern', items, count:[nx, ny], spacing:[dx, dy], angle} (linear sketch pattern) or "
        "{op:'pattern', items, center:[x, y], count, angle (total, default 360, counterclockwise)} (circular; count includes the items), "
        "{op:'offset', items (sketch segments or model edges/faces), distance (mm; the sign picks the side), both_sides, chain}, "
        "{op:'convert', refs:['edge@x,y,z' | 'face:N', ...]} (project model edges into the sketch), "
        "{op:'fillet', items:['pt@x,y'], radius}, {op:'chamfer', items:['pt@x,y'], distance}, "
        "{op:'block', items, base:[x, y], copies:[[x, y], ...], angle, save_as:'name.sldblk'} (make a sketch block and place copies "
        "with their base point at each point, rotated by angle; optionally save it as a block file), "
        "{op:'insert_block', file:'name.sldblk', at:[x, y], angle, scale, linked} (place a saved block), "
        "{op:'spline_tangent', items:['seg@x,y'], at:[x, y] (a fit point), angle (deg from sketch x), weight (at the ends of the spline: how long the curve keeps to the tangent; SolidWorks' own is about 0.1, above 0.5 it bulges)}, "
        "{op:'picture', file, at:[x, y] (lower-left), width (mm)} (a reference image to trace, e.g. a legacy drawing), {op:'set_point', items:['pt@x,y'], to:[x, y]} (put a point at exact coordinates; a spline fit point reshapes the spline "
        "through it), {op:'spline_insert', items:['seg@x,y'], at:[x, y]} (add a fit point on a spline), "
        "{op:'construction', items, on}, "
        "{op:'relation', type, items} (types: " + ", ".join(RELATIONS) + "; horizontal, vertical and along_x/y/z take lines, or points to line up "
        "with each other or 'origin'), "
        "{op:'dimension', items, value, orientation:'aligned'|'horizontal'|'vertical', at:[x, y]} "
        "(one line: length; circle: diameter; arc: radius; two items: distance, or the angle between two lines in degrees; "
        "in a 3D sketch true lengths and distances, at:[x, y, z] model mm; at is where the text goes, 'was' in the answer what it measured before)."))],
) -> dict:
    """Edit the open sketch: delete, move, copy, rotate, trim, extend, split, pattern, offset, convert model edges, sketch fillets and
    chamfers, construction geometry, relations and driving dimensions (their names work with set_dimensions)."""
    doc = SW.active()
    sk = active_sketch(doc)
    done = []
    for i, op in enumerate(operations):
        try:
            done.append(_op(doc, sk, op))
        except Exception as err:  # noqa: BLE001 - whatever stopped it, the agent must know what was done before
            try:
                doc.ClearSelection2(True)
            except Exception:  # noqa: BLE001 - SolidWorks may be gone; the first error is the one to report
                pass
            raise SwError(f"operations[{i}] ({op.get('op')}): {_reason(err, 'modify_sketch')}" + (f" Already applied: {done}" if done else " No earlier operation was applied.")) from None
    doc.GraphicsRedraw2()
    return {"sketch": sketch_name(doc, sk), "done": done, "status": sketch_status(sk), "segments": len(_segments(sk))}
