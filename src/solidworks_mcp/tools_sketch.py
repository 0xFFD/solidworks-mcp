"""Sketch tools."""

from __future__ import annotations

import difflib
import hashlib
import math
import re
from collections import Counter
from functools import partial
from typing import Annotated, Any, Literal

from pydantic import Field

from . import dxf, shapes
from . import geometry as g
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
    kinds = ("ProfileFeature", "3DProfileFeature")
    same = lambda f: SW.app.IsSame(f.GetSpecificFeature2(), sketch) == 1
    feats = [f for f in g.iter_features(doc) if f.GetTypeName2() in kinds]
    if (found := next((f for f in reversed(feats) if same(f)), None)) is None:  # those of a wizard hole stand only below it
        found = next((s for f in g.iter_features(doc) for s in g._parts_of(f) if s.GetTypeName2() in kinds and same(s)), feats[-1] if feats else None)
    return found.Name if found is not None else "?"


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

    if (e.get("type") or "").lower() == "equation":
        raise SwError("equation: its formulas are in sketch coordinates; add it in a call without coords='model'.")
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
    cw = shapes.clockwise(arc.get("direction"), "text.arc", "cw")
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


def _curve_points(doc: Any, ref: str) -> tuple[list[tuple[float, float]], bool]:
    """Many points (metres, sketch space) along an edge or a segment of the open sketch, and whether it is closed. All of them
    are read here, before any text is made: SolidWorks drops the curves of a sketch as soon as text is put into it."""
    sk = active_sketch(doc)
    ref = ref.strip()
    steps = [k / 720 for k in range(721)]
    if _SEG_RE.match(ref):
        seg = SW.try_cast(_sketch_item(sk, ref), "ISketchSegment")
        kind = seg.GetType() if seg is not None else None
        if kind == SW.C.swSketchSPLINE:
            curve = SW.cast(seg.GetCurve(), "ICurve")
            _, t0, t1, _, _ = curve.GetEndParams()
            pts = [tuple(list(curve.Evaluate2(t0 + (t1 - t0) * k, 0))[:2]) for k in steps]
        elif kind == SW.C.swSketchELLIPSE:
            points, way = _ellipse(seg)
            pts = shapes.ellipse_path(*(p[:2] for p in points), *way, steps=720)
        elif kind in (SW.C.swSketchLINE, SW.C.swSketchARC):
            shape = _seg_geom(seg)["_pick"]
            pts = [(mm(x), mm(y)) for x, y in (shapes.curve_point(shape, k) for k in steps)]
        else:
            raise SwError(f"text.along: {ref} is no curve; give a line, arc, ellipse or spline of this sketch ('seg@x,y') or an edge ('edge@x,y,z').")
    else:
        found = g.resolve(doc, ref)
        if found.kind != "edge":
            raise SwError(f"text.along takes one edge ('edge@x,y,z') or a segment of this sketch ('seg@x,y'), not {ref}.")
        frame, xf = SketchFrame(sk), g.placement(doc, g.component_of(ref))
        cp = SW.cast(found.obj.GetCurveParams3(), "ICurveParamData")
        space = [list(found.obj.Evaluate2(cp.UMinValue + (cp.UMaxValue - cp.UMinValue) * k, 0))[:3] for k in steps]
        flat = [frame.to_sketch(xf.point(p) if xf else p) for p in space]
        off = max(abs(p[2]) for p in flat)
        if off > mm(0.01):
            raise SwError(f"text.along: {ref} leaves the plane of the sketch by {to_mm(off):.3g} mm; choose an edge that lies in it, or convert the edge into the sketch first.")
        pts = [(p[0], p[1]) for p in flat]
    return pts, math.dist(pts[0], pts[-1]) < 1e-7


def _text_along(doc: Any, sm: Any, e: dict) -> list[Any]:
    """Text that follows an edge or a sketch curve, letter by letter: each is measured, turned to the direction of the curve
    where it stands, measured again (its outline changes a little when it is turned) and moved to its final place."""
    text = str(e.get("text", ""))
    if not text.strip():
        raise SwError("text needs a non-empty text.")
    if e.get("font"):
        _check_font(str(e["font"]))
    h, spacing = mm(e.get("height", 5)), float(e.get("spacing", 1.0))
    off = mm(e["offset"]) if e.get("offset") is not None else 0.3 * h
    side = str(e.get("side") or "above").lower()
    if h <= 0 or off < 0 or side not in ("above", "below"):
        raise SwError("text.along needs a height above 0, an offset of at least 0 (mm between the curve and the letters), and side 'above' or 'below' (of the curve, as the text reads).")
    pts, closed = _curve_points(doc, str(e["along"]))
    if e.get("at") is None and closed:
        raise SwError("text.along: the curve is closed, so give at:[x, y], the place on it that the middle of the text goes to.")
    length = sum(map(math.dist, pts, pts[1:]))
    if e.get("at") is None:
        run, mid = 0.0, 0
        while run < length / 2:
            run, mid = run + math.dist(pts[mid], pts[mid + 1]), mid + 1
    else:
        mid = min(range(len(pts)), key=lambda i: math.dist(pts[i], _pt(e, "at")))
    a, b = pts[max(mid - 1, 0)], pts[min(mid + 1, len(pts) - 1)]
    backwards = b[0] - a[0] < -1e-6 * math.dist(a, b) or abs(b[0] - a[0]) <= 1e-6 * math.dist(a, b) and b[1] < a[1]
    if backwards != bool(e.get("reverse")):  # it reads from left to right where its middle is, or upwards
        pts, mid = pts[::-1], len(pts) - 1 - mid
    line = shapes.letter_line(pts, closed, off if side == "above" else -off - h)
    room, centre = line[-1][0], line[mid][0]
    gap = 0.14 * h * spacing
    space = lambda ch: 0.5 * h * spacing if ch.isspace() else None  # noqa: E731
    rough = sum(space(ch) or h * _GLYPH_ADVANCE.get(ch.upper(), 0.8) for ch in text)

    def fits(size: float, exact: bool = True) -> None:
        """Whether text of this length has its place on the line; an estimate may be a fifth out."""
        slack = 1.0 if exact else 0.8
        if size * slack > room * (0.95 if closed else 1.0):
            raise SwError(f"the text is {'' if exact else 'about '}{to_mm(size):.1f} mm long and the curve has {to_mm(room):.1f} mm where it stands. Make it shorter or smaller.")
        s0, s1 = centre - size * slack / 2, centre + size * slack / 2
        if not closed and (s0 < -1e-9 or s1 > room + 1e-9):
            raise SwError(f"the text is {'' if exact else 'about '}{to_mm(size):.1f} mm long and runs over an end of the curve; move at towards the middle of the curve, or leave it out.")
        inner, outer = shapes.bend_to_letters(line, s0, s1, closed)
        if inner < 2 * h or outer < h:
            raise SwError(f"the curve bends too tightly for letters {to_mm(h):g} mm high: where the text stands its radius goes down to {to_mm(min(inner, outer)):.2f} mm"
                          f"{' on the side of the letters, which then run into each other (at least two heights are needed there)' if inner < 2 * h else ' (at least one height is needed)'}. "
                          "Use smaller letters, the other side, or a straighter part of the curve.")

    fits(rough, exact=False)
    frame = SketchFrame(active_sketch(doc))
    letters: list[Any] = []
    sm.DisplayWhenAdded = True  # text outlines are only generated when the text is displayed
    try:
        for ch in text:
            if ch.isspace():
                letters.append(None)
                continue
            st = doc.InsertSketchText(line[mid][1], line[mid][2], 0, ch, 0, 0, 0, 100, 0)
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
            letters.append(st)

        def spans(rows: list[tuple[float, float, float] | None]) -> list[tuple[float, float]]:
            """Where each letter begins and ends along its own direction, from the point it is placed at."""
            out = []
            for ch, st, row in zip(text, letters, rows):
                if st is None:
                    out.append((0.0, space(ch)))
                elif (span := _glyph_span(st, frame, row[:2], (math.cos(row[2]), math.sin(row[2])))) is None:
                    raise SwError(f"SolidWorks drew no outline for the character '{ch}'.")
                else:
                    out.append(span)
            return out

        def lay_out(spans: list[tuple[float, float]]) -> tuple[list[tuple[float, float, float]], float]:
            """The place of each letter's middle on the line, and the length of the text."""
            widths = [b - a for a, b in spans]
            size = sum(widths) + gap * (sum(1 for x in letters if x is not None) - 1)
            fits(size)
            out, pos = [], centre - size / 2
            for st, w in zip(letters, widths):
                out.append(shapes.at_length(line, pos + w / 2, closed))
                pos += w + (gap if st is not None else 0.0)
            return out, size

        def place(rows: list[tuple[float, float, float]], spans: list[tuple[float, float]]) -> list[tuple[float, float, float]]:
            """Put the middle of each letter at its place; the point the letter is placed at is returned."""
            out = []
            for st, (x, y, angle), (a, b) in zip(letters, rows, spans):
                x, y = x - (a + b) / 2 * math.cos(angle), y - (a + b) / 2 * math.sin(angle)
                if st is not None:
                    st.SetCoordinates(x, y, 0)
                    fmt = SW.cast(st.GetTextFormat(), "ITextFormat")
                    fmt.Escapement = angle
                    st.SetTextFormat(False, fmt)
                out.append((x, y, angle))
            return out

        upright = spans([(line[mid][1], line[mid][2], 0.0)] * len(text))
        rows, _ = lay_out(upright)
        turned = spans(place(rows, upright))
        rows, size = lay_out(turned)
        stand = place(rows, turned)
        for ch, (a, b), (p, q) in zip(text, turned, spans(stand)):
            if abs(a + b - p - q) / 2 > 0.03 * h:
                raise SwError(f"SolidWorks put the character '{ch}' {to_mm(abs(a + b - p - q) / 2):.3g} mm beside its place on the curve.")
    finally:
        sm.DisplayWhenAdded = False
    at = lambda s: [round(to_mm(v), 3) + 0.0 for v in shapes.at_length(line, s, closed)[:2]]  # noqa: E731
    e.get("_along", {}).update(curve_length=round(to_mm(length), 3), text_length=round(to_mm(size), 3), offset=round(to_mm(off), 3), starts_at=at(centre - size / 2), ends_at=at(centre + size / 2))
    return [st for st in letters if st is not None]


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


def _no_snap(fn: Any) -> Any:
    """Run fn without sketch inference. AddToDB does not keep it off SolidWorks' polygon tool, which catches on whatever
    it takes for near (a hexagon of 13 mm came out at 13.2, others with a third of their size off)."""
    key = SW.C.swSketchInference
    old = SW.app.GetUserPreferenceToggle(key)
    SW.app.SetUserPreferenceToggle(key, False)
    try:
        return fn()
    finally:
        SW.app.SetUserPreferenceToggle(key, old)


def _arc_points(e: dict) -> tuple[tuple, tuple, tuple, int]:
    """Center, start and end (metres) and direction (1 counterclockwise, -1 clockwise) of an arc or an arc slot."""
    t = e.get("type")
    c, a, b = _pt(e, "center"), _pt(e, "start"), _pt(e, "end")
    if math.dist(a, b) < 1e-9:
        raise SwError(f"{t}: start and end are the same point" + ("; use circle for a full circle." if t == "arc" else "."))
    # SolidWorks draws nothing, and says nothing, when the end is not on the circle through the start. Rounded
    # coordinates never quite are: the ends are kept, so that the outline closes, and the center gives way.
    r1, r2 = (to_mm(math.dist(c, p)) for p in (a, b))
    if abs(r1 - r2) > 0.02:
        raise SwError(f"{t}: start is {r1:g} mm from the center and end is {r2:g} mm; both must be one radius away from it.")
    return shapes.arc_centre(c, a, b), a, b, -1 if shapes.clockwise(e.get("direction"), t) else 1


def _slot(sm: Any, e: dict) -> Any:
    """A straight slot, or an arc slot when it has a center. Its start and end are the centers of the round ends, or the
    outermost points of a straight one with length 'overall'."""
    C, w = SW.C, mm(e.get("width"))
    length = str(e.get("length") or "centers").lower()
    if w <= 0 or length not in ("centers", "overall"):
        raise SwError("slot needs a width above 0" + (", and length is 'centers' (start and end are the centers of the round ends) or 'overall' (they are its outermost points)." if w > 0 else "."))
    kind, reach = C.swSketchSlotLengthType_CenterCenter, C.swSketchSlotCreationType_line
    if e.get("center") is None:
        if e.get("direction") is not None:
            raise SwError("slot: direction is for an arc slot, which needs a center as well.")
        (c, d), a, b = ((0.0, 0.0), 1), _pt(e, "start"), _pt(e, "end")
        points, want = (a, b, c), math.dist(a, b)
        if length == "overall":
            if want <= w * (1 + 1e-9):
                raise SwError(f"slot: with length 'overall' start and end are {to_mm(want):g} mm apart, which must be more than the width, {to_mm(w):g} mm.")
            kind = C.swSketchSlotLengthType_FullLength
            k = w / 2 / want  # SolidWorks takes the centers either way; the type says which length its dimension shows
            points = tuple((p[0] + k * (q[0] - p[0]), p[1] + k * (q[1] - p[1])) for p, q in ((a, b), (b, a))) + (c,)
    else:
        if length == "overall":
            raise SwError("slot: length 'overall' is for straight slots; an arc slot's start and end are the centers of its round ends.")
        c, a, b, d = _arc_points(e)
        r = math.dist(c, a)
        turn = shapes.turn(("arc", c, r, a, b, d == 1))[1]
        if w >= 2 * r:
            raise SwError(f"slot: a width of {to_mm(w):g} mm does not fit a radius of {to_mm(r):g} mm.")
        if math.dist(a, b) <= w and turn > math.pi:
            raise SwError("slot: its ends run into each other; make it shorter, or a ring of two circles.")
        reach, points, want = C.swSketchSlotCreationType_arc, (c, a, b), r * turn
    slot = sm.CreateSketchSlot(reach, kind, w, *(v for p in points for v in (*p, 0.0)), d, False)
    if slot is None:
        return None
    got = SW.cast(slot, "ISketchSlot")
    if abs(got.Width - w) > 1e-7 or abs(got.Length - want) > 1e-6:
        raise SwError(f"SolidWorks drew the slot {to_mm(got.Length):g} x {to_mm(got.Width):g} mm instead of {to_mm(want):g} x {to_mm(w):g} mm.")
    return slot


def _circle(sm: Any, x: float, y: float, r: float) -> Any:
    return sm.CreateCircleByRadius(x, y, 0, r)


def _with_section(e: dict) -> dict:
    """An airfoil entity with the section its coordinate file gives; other entities as they are."""
    if (e.get("type") or "").lower() != "airfoil" or not e.get("file"):
        return e
    if e.get("naca"):
        raise SwError("airfoil takes naca or file, not both.")
    if e.get("points") is not None:
        raise SwError("airfoil: points is for NACA sections; a coordinate file has its own.")
    path = app().path(str(e["file"]), must_exist=True, suffixes=(".dat", ".txt", ".csv"))
    if path.stat().st_size > 200_000:
        raise SwError(f"{path.name} is too large for a file of airfoil coordinates.")
    try:
        name, up, lo = shapes.read_section(path.read_text("utf-8", errors="replace"))
    except SwError as err:
        raise SwError(f"{path.name} is not a file of airfoil coordinates in Selig's or Lednicer's order: {err}") from None
    return {**e, "_section": (up, lo), "_name": name or path.stem}


_DXF_KEYS = ("type", "file", "layers", "units", "origin", "at", "scale", "angle", "broken_lines", "construction", "mirror")


def _with_drawing(e: dict) -> dict:
    """A dxf entity with the curves of its file (mm, the chosen origin at 0,0) and what there is to say about them;
    other entities as they are."""
    t = (e.get("type") or "").lower()
    if t == "text" and e.get("along"):
        if e.get("arc") or e.get("angle"):
            raise SwError("text takes one of arc, along and angle.")
        return {**e, "_along": {}}  # what drawing it finds out goes here
    if t == "text" and (odd := [k for k in ("side", "offset", "reverse") if e.get(k) is not None]):
        raise SwError(f"text: {', '.join(odd)} go with along, the curve that the text follows.")
    if t != "dxf":
        return e
    if odd := [k for k in e if k not in _DXF_KEYS]:  # a misspelt layers or units would quietly give another outline
        raise SwError(f"dxf does not know {', '.join(odd)}; it takes {', '.join(_DXF_KEYS[1:])}.")
    if not e.get("file"):
        raise SwError("dxf needs file, the path of a DXF file.")
    layers = [e["layers"]] if isinstance(e.get("layers"), str) else e.get("layers")
    if layers is not None and (not isinstance(layers, (list, tuple)) or not layers or not all(isinstance(n, str) for n in layers)):
        raise SwError("dxf.layers is a list of layer names; without it all visible layers are drawn.")
    path = app().path(str(e["file"]), must_exist=True, suffixes=(".dxf",))
    try:
        if (size := path.stat().st_size) > dxf.MAX_BYTES:
            raise dxf.too_large(size)
        out = dxf.outline(dxf.load(path.read_bytes()), layers, e.get("units"), e.get("scale", 1.0), e.get("broken_lines"))
        x, y = dxf.pivot(out.box, e.get("origin"))
    except SwError as err:
        raise SwError(f"{path.name}: {err}") from None
    return {**{k: v for k, v in e.items() if k != "origin"}, "_report": {"file": path.name, **out.report},
            "_curves": shapes.placed_curves(out.curves, (-x, -y)), "_broken": shapes.placed_curves(out.broken, (-x, -y))}


def _placed_drawing(e: dict, key: str = "_curves") -> list[shapes.Curve]:
    """The curves of a dxf entity where they belong in the sketch (mm)."""
    at = tuple(to_mm(v) for v in _pt(e, "at")) if e.get("at") is not None else (0.0, 0.0)
    if not (curves := shapes.placed_curves(e[key], at, float(e.get("angle", 0)), bool(e.get("flip")))):
        return []
    if (far := max(map(abs, shapes.curves_box(curves)))) > dxf.FAR:
        raise SwError(f"the outline reaches {far / 1000:g} m away from the sketch origin, and SolidWorks ends at 500 m. Look at units and scale, or place it with origin:'center'.")
    return curves


def _curve(sm: Any, c: shapes.Curve) -> Any:
    """Draw one curve of an outline (mm)."""
    xyz = lambda p: (mm(p[0]), mm(p[1]), 0.0)  # noqa: E731
    if c[0] == "line":
        return sm.CreateLine(*xyz(c[1]), *xyz(c[2]))
    if c[0] == "arc":
        _, m, r, a, b, ccw = c
        return _circle(sm, *xyz(m)[:2], mm(r)) if a is None else sm.CreateArc(*xyz(m), *xyz(a), *xyz(b), 1 if ccw else -1)
    if c[0] == "ellipse":
        _, m, u, v, a, b, ccw = c
        axes = [w for p in (m, (m[0] + u[0], m[1] + u[1]), (m[0] + v[0], m[1] + v[1])) for w in xyz(p)]
        return sm.CreateEllipse(*axes) if a is None else sm.CreateEllipticalArc(*axes, *xyz(a), *xyz(b), 1 if ccw else -1)
    if c[0] == "through":
        return sm.CreateSpline2(_doubles([v for p in c[1] for v in xyz(p)]), True)
    _, degree, knots, pts, w = c  # by its own definition, so that it is the curve of the file and not one like it
    data = SW.cast(sm.CreateSplineParamData(), "ISplineParamData")
    data.Dimension, data.Order, data.Periodic, data.ControlPointsCount = 4 if w else 3, degree + 1, 0, len(pts)
    rows = [(*xyz(p), q) for p, q in zip(pts, w)] if w else map(xyz, pts)  # not multiplied by the weight, whatever the API help says
    data.SetControlPoints(_doubles([v for row in rows for v in row]))
    data.SetKnotPoints(_doubles(knots))
    made = sm.CreateSplinesByEqnParams2(data)
    return made[0] if isinstance(made, (tuple, list)) and len(made) == 1 else None


def _strays(seg: Any, c: shapes.Curve) -> float:
    """How far (mm) a drawn segment is from the curve it should be: at its ends, and unless it is a line at points between them."""
    seg = SW.cast(seg, "ISketchSegment")
    off, ends = 0.0, shapes.curve_ends(c)
    if ends and c[0] in ("line", "arc", "ellipse"):
        x = SW.cast(seg, {"line": "ISketchLine", "arc": "ISketchArc", "ellipse": "ISketchEllipse"}[c[0]])
        got = [_xy(x.GetStartPoint2()), _xy(x.GetEndPoint2())]
        same, turned = (max(math.dist(p, q) for p, q in zip(way, ends)) for way in (got, got[::-1]))
        if c[0] == "line":
            return min(same, turned)
        if (x.GetRotationDir() != -1) != (c[-1] if same <= turned else not c[-1]):
            return math.inf  # the other part of the circle
        off = min(same, turned)
    curve = SW.cast(seg.GetCurve(), "ICurve")
    if ends and c[0] in ("spline", "through"):
        off = to_mm(max(min(math.dist([mm(v) for v in p], q[:2]) for q in _curve_ends(curve)) for p in ends))
    between = c[1] if c[0] == "through" else [shapes.curve_point(c, k) for k in (0.1, 0.45, 0.8)]
    return max(off, *(to_mm(math.dist((mm(x), mm(y), 0.0), list(curve.GetClosestPointOn(mm(x), mm(y), 0.0))[:3])) for x, y in between))


def _outline(sm: Any, e: dict) -> list[Any]:
    """The curves of a drawing, each compared with what was asked for once it is drawn."""
    made = []
    outline = _placed_drawing(e)
    for i, c in enumerate(outline + _placed_drawing(e, "_broken")):
        seg = _curve(sm, c)
        off = _strays(seg, c) if seg is not None else math.inf
        if off > 1e-3:
            at = [round(v, 3) + 0.0 for v in shapes.curve_point(c, 0.5)]
            raise SwError(f"SolidWorks drew the {c[0]} at {at} {off:.3g} mm beside its place." if seg is not None else f"SolidWorks could not draw the {c[0]} at {at}, segment {i} of the outline.")
        if i >= len(outline):
            _make_construction(sm, [seg], c[0])
        made.append(seg)
    return made


def _airfoil_points(e: dict) -> list[tuple[float, float]]:
    """The outline of an airfoil entity in metres, from the upper trailing edge round the nose to the lower one."""
    chord, n, te = mm(e.get("chord", 0)), e.get("points", 40), e.get("te_thickness")
    if chord <= 0:
        raise SwError("airfoil needs a chord length.")
    if isinstance(n, bool) or not isinstance(n, (int, float)) or n != int(n) or n < 5:
        raise SwError("airfoil.points is the number of points on each side of the section, a whole number of at least 5.")
    return shapes.airfoil_loop(e.get("_section") or str(e.get("naca", "0012")), chord, _pt(e, "origin"), float(e.get("angle", 0)), int(n), bool(e.get("flip")),
                               None if te is None else mm(te))


def _airfoil(sm: Any, e: dict) -> list[Any]:
    """An airfoil as one spline and a line across its trailing edge, or, when that is a point, as two splines that meet
    tangentially at the nose: a spline that ends where it starts is a closed one, which rounds the trailing edge off."""
    loop = _airfoil_points(e)
    spline = lambda pts: sm.CreateSpline2(_doubles([c for x, y in pts for c in (x, y, 0.0)]), False)  # noqa: E731
    if math.dist(loop[0], loop[-1]) > 1e-8:
        return [spline(loop), sm.CreateLine(*loop[-1], 0, *loop[0], 0)]
    nose = max(range(len(loop)), key=lambda i: math.dist(loop[i], loop[0]))
    halves = [spline(loop[:nose + 1]), spline(loop[nose:])]
    if None not in halves:
        rm = SW.cast(SW.cast(sm.ActiveSketch, "ISketch").RelationManager, "ISketchRelationManager")
        if rm.AddRelation(_dispatches(halves), SW.C.swConstraintType_TANGENT) is None:
            raise SwError("SolidWorks could not join the two sides of the airfoil smoothly at the nose.")
    return halves


def _equation(sm: Any, e: dict, is3d: bool = False) -> Any:
    """A curve from formulas in mm: y of x over a range, or x and y (and z in a 3D sketch) of t."""
    doc = SW.active()
    axes = ("x", "y", "z") if is3d else ("x", "y")
    explicit = e.get("x") is None and not is3d
    var, limits = ("x", e.get("range")) if explicit else ("t", e.get("t"))
    given = {k for k in ("x", "y", "z", "range", "t") if e.get(k) is not None}
    want = {"y", "range"} if explicit else {*axes, "t"}
    if given != want or not isinstance(limits, (list, tuple)) or len(limits) != 2:
        raise SwError("equation needs x, y and z as formulas of t, and t:[first, last]." if is3d else
                      "equation needs y as a formula of x and range:[first x, last x], or x and y as formulas of t and t:[first, last].")
    unit = 1000.0 / SW.cast(doc.GetUserUnit(SW.C.swLengthUnit), "IUserUnit").GetConversionFactor()  # mm in one unit of the document
    unit = 1.0 if abs(unit - 1) < 1e-9 else round(unit, 9)
    parts = {k: shapes.curve_formula(e[k], var, unit if explicit else 1.0) for k in axes if k in given}
    ends = [shapes.curve_formula(v) for v in limits]
    a, b = (f(0.0) for _, f in ends)
    if abs(b - a) < 1e-9:
        raise SwError(f"equation: {var} begins and ends at {a:g}.")
    at = lambda u: tuple(mm(parts[k][1](u)) if k in parts else mm(u) for k in axes) + (() if is3d else (0.0,))  # noqa: E731
    path = [at(a + (b - a) * k / 400) for k in range(401)]  # this also finds places where a formula has no value
    size = max(math.dist(p, path[0]) for p in path)
    if size < 1e-7:
        raise SwError("equation: all of the curve is one point.")
    if math.dist(path[0], path[-1]) < 1e-6 * size + 1e-8:  # SolidWorks leaves such a sketch without a solution, for good
        raise SwError(f"equation: the curve ends where it begins, which SolidWorks cannot draw as one; give it in two parts, {var} from {a:g} to {(a + b) / 2:g} and on to {b:g}.")
    doc_units = lambda text: text if unit == 1 else f"({text})/{unit:g}"  # noqa: E731
    made = sm.CreateEquationSpline2(*(doc_units(parts[k][0]) if k in parts else "" for k in ("x", "y", "z")), *(doc_units(s) if explicit else s for s, _ in ends),
                                    False, 0.0, 0.0, 0.0, True, True)
    if made is None:
        raise SwError("SolidWorks could not draw a curve from the equation. It must be smooth (no corner, jump or pole in the range) and not cross itself.")
    curve = SW.cast(SW.cast(made, "ISketchSegment").GetCurve(), "ICurve")
    tol = max(1e-6, 1e-4 * size)
    if max(min(math.dist(p, q) for q in _curve_ends(curve)) for p in (path[0], path[-1])) > tol or max(_curve_dist(curve, list(p)) for p in path[::50]) > tol:
        raise SwError("SolidWorks drew another curve than the equation gives.")
    return made


def _read_back(e: dict, made: list[Any], copies: list[dict] | None = None) -> dict:
    """What the answer says about an entity beyond its number of segments, for the agent to check; `copies` are the entity
    and its mirror images, which may make one outline only together."""
    t = (e.get("type") or "").lower()
    if t == "text" and e.get("_along"):
        return {"along": e["_along"]}
    if t == "dxf":
        curves = [c for x in copies or [e] for c in _placed_drawing(x)]
        return {"dxf": {**e["_report"], "box": [round(v, 4) + 0.0 for v in shapes.curves_box(curves)], **dxf.joints(curves)}}
    if t == "polygon":
        (n, r), c = shapes.polygon_radius(e), _pt(e, "center")
        got = [to_mm(math.dist(p[:2], c)) for x in made if (s := SW.cast(x, "ISketchSegment")).GetType() == SW.C.swSketchLINE for p in _item_points(s)]
        if not got or max(abs(v - r) for v in got) > 1e-3:
            raise SwError(f"SolidWorks drew the polygon with its corners {max(got, default=0):g} mm from the center instead of {r:g} mm.")
        return {"across_corners": round(2 * r, 4), "across_flats": round(2 * r * math.cos(math.pi / n), 4)} if n % 2 == 0 else {}
    if t == "airfoil":
        (ox, oy), chord, a = _pt(e, "origin"), mm(e["chord"]), math.radians(float(e.get("angle", 0)))
        ca, sa, up = math.cos(a), math.sin(a), -1 if e.get("flip") else 1

        def unit(p: Any) -> tuple[float, float]:
            x, y = (p[0] - ox) / chord, (p[1] - oy) / chord
            return x * ca + y * sa, up * (y * ca - x * sa)

        want = shapes.section_measures([unit(p) for p in _airfoil_points(e)])
        curves = [s for s in made if SW.cast(s, "ISketchSegment").GetType() == SW.C.swSketchSPLINE]
        got = shapes.section_measures([unit(p) for s in curves for p in _reach(s)])
        if max(abs(got[k] - want[k]) for k in ("thickness", "camber")) > 0.005:
            raise SwError(f"the spline through the points of this section is {got['thickness'] * 100:.2f} % thick instead of {want['thickness'] * 100:.2f} %, "
                          "so it swings between them; they are too few or not smooth.")
        return {"section": e.get("_name") or f"NACA {str(e.get('naca', '0012')).strip()}", "max_thickness": round(to_mm(got["thickness"] * chord), 4),
                **{f"{k}_pct": round(100 * got[k], 2) + 0.0 for k in ("thickness", "thickness_at", "camber", "camber_at") if k != "camber_at" or abs(got["camber"]) > 1e-4},
                "te_thickness": round(to_mm(got["te"] * chord), 4)}
    if t in ("arc", "slot") and e.get("center") is not None:
        c = _arc_points(e)[0]
        if (off := to_mm(math.dist(c, _pt(e, "center")))) > 0.01:
            return {"center": [round(to_mm(v), 4) + 0.0 for v in c], "note": (
                f"start and end were kept, and the center equally far from both is {off:.2g} mm from the one given (center: where it is, in sketch "
                "coordinates). Where that matters, as for a concentric arc, give start and end to more decimals")}
    if t == "equation":
        seg = SW.cast(made[0], "ISketchSegment")
        n = 3 if e.get("z") is not None else 2
        a, b = ([round(to_mm(c), 4) + 0.0 for c in p[:n]] for p in _curve_ends(SW.cast(seg.GetCurve(), "ICurve")))
        return {"start": a, "end": b, "length": round(to_mm(seg.GetLength()), 4)}
    return {}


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
        if e.get("radius"):
            return _add(doc, sm, {**e, "type": "rounded_rectangle"})
        (x1, y1), (x2, y2) = P("corner1"), P("corner2")
        segs += _rectangle(sm, x1, y1, x2, y2)
    elif t == "center_rectangle":
        (cx, cy) = P("center")
        w, h = (mm(v) for v in e.get("size") or (0, 0))
        if w <= 0 or h <= 0:
            raise SwError("center_rectangle size must be [width, height] with both above 0.")
        if e.get("radius"):
            return _add(doc, sm, {**e, "type": "rounded_rectangle", **{k: [to_mm(cx + s * w / 2), to_mm(cy + s * h / 2)] for k, s in (("corner1", -1), ("corner2", 1))}})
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
        r, dia = mm(e.get("radius")), mm(e.get("diameter"))
        if r and dia and abs(2 * r - dia) > 1e-9:
            raise SwError(f"circle: radius {to_mm(r):g} and diameter {to_mm(dia):g} are not the same circle; give one of them.")
        r = r or dia / 2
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
        (cx, cy), (sx, sy), (ex, ey), d = _arc_points(e)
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
        sides, r = shapes.polygon_radius(e)
        r = mm(r)
        a0 = math.radians(e.get("angle", 90))
        segs += list(_no_snap(lambda: sm.CreatePolygon(cx, cy, 0, cx + r * math.cos(a0), cy + r * math.sin(a0), 0, sides, bool(e.get("inscribed", True)))) or [])
    elif t == "slot":
        segs.append(_slot(sm, e))
    elif t == "point":
        (x, y) = P("at")
        segs.append(sm.CreatePoint(x, y, 0))
    elif t == "spline":
        pts = [(mm(p[0]), mm(p[1])) for p in e.get("points") or []]
        if len(pts) < 2:
            raise SwError("spline needs at least 2 points.")
        segs.append(sm.CreateSpline2(_doubles([c for x, y in pts for c in (x, y, 0.0)]), True))
    elif t == "equation":
        segs.append(_equation(sm, e))
    elif t == "airfoil":
        segs += _airfoil(sm, _with_section(e))
    elif t == "dxf":
        segs += _outline(sm, e)
    elif t == "text" and e.get("arc"):
        segs += _arc_text(doc, sm, e)
    elif t == "text" and e.get("along"):
        segs += _text_along(doc, sm, e)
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
            "circle, bolt_circle, circle_grid, arc, ellipse, polygon, slot, point, spline, equation, airfoil, dxf or text."
        )
    if not segs or any(s is None for s in segs):
        raise SwError(f"SolidWorks rejected the {t} { {k: v for k, v in e.items() if not k.startswith('_')} }.")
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
    elif t == "equation":
        segs.append(_equation(sm, e, True))
    elif t == "point":
        (a,) = pts("at")
        segs.append(sm.CreatePoint(*a))
    else:
        raise SwError(f"'{t}' is not available in a 3D sketch. Use line, centerline, polyline (with optional bend radius), arc (start/mid/end), spline, equation or point.")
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
        if ref.component:
            xf = g.placement(doc, ref.component)
            n, p = xf.direction(n), xf.point(p)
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


# What each entity takes beside type, construction and mirror. A type that is not here checks its own keys.
_ENTITY_KEYS = {
    "line": "from to", "centerline": "from to", "polyline": "points closed radius", "rectangle": "corner1 corner2 center width height radius",
    "center_rectangle": "center size radius", "rounded_rectangle": "corner1 corner2 radius", "circle": "center radius diameter",
    "bolt_circle": "center pcd count hole_diameter start_angle", "circle_grid": "origin count pitch diameter", "arc": "center start end direction",
    "ellipse": "center radius_x radius_y angle", "polygon": "center sides radius across_flats angle inscribed",
    "slot": "start end width length center direction", "point": "at", "spline": "points", "equation": "x y z range t",
    "airfoil": "naca file chord origin angle te_thickness points flip",
    "text": "at text height angle spacing font bold arc along offset side reverse",
}


def _known(what: str, given: dict, takes: str) -> None:
    """Refuse a key that `what` does not take. It would be dropped without a word, and something else drawn or done than was asked."""
    known = takes.split()
    odd = [str(k) for k, v in given.items() if k not in known and v is not None and not str(k).startswith("_")]

    def hint(k: str) -> str:
        low = k.lower()
        near = difflib.get_close_matches(low, known, 1) or [x for x in known if x.startswith(low) or set(x.split("_")) & set(low.split("_"))]
        return f"{k} (did you mean {near[0]}?)" if near else k

    if odd:
        raise SwError(f"{what} does not take {', '.join(map(hint, odd))}; it takes {', '.join(known)}.")


def _copies(e: dict, frame: SketchFrame | None, is3d: bool) -> list[dict]:
    """An entity in sketch coordinates with its mirrored copies."""
    t = (e.get("type") or "").lower()
    if t in ("rectangle", "center_rectangle", "rounded_rectangle") and e.get("center") is not None and e.get("corner1") is e.get("corner2") is None:
        # by its centre, whatever it is called, with size=[w, h] or width and height
        sides = [e.get("width"), e.get("height")]
        e = {k: v for k, v in e.items() if k not in ("width", "height")} | {"type": "center_rectangle"} | ({"size": sides} if e.get("size") is None and None not in sides else {})
        t = "center_rectangle"
    if t in _ENTITY_KEYS:
        takes = "start mid end" if is3d and t == "arc" else _ENTITY_KEYS[t]
        _known(t + " in a 3D sketch" * is3d, {k: v for k, v in e.items() if k not in ("type", "mirror" if is3d else "")}, takes + " construction" + " mirror" * (not is3d))
    if t == "rectangle" and any(e.get(k) is not None for k in ("center", "width", "height")):
        raise SwError("rectangle takes either corner1 and corner2, or center, width and height.")
    if t == "text" and isinstance(e.get("arc"), dict):
        _known("text.arc", e["arc"], "center radius angle direction")
        if e.get("angle"):
            raise SwError("text on an arc takes its angle inside arc: arc:{center, radius, angle}, the direction from the center to the middle of the text.")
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
        "{type:'rectangle', corner1, corner2, radius (optional)}, {type:'rectangle', center, width, height, radius (optional)}, "
        "{type:'circle', center, radius|diameter}, "
        "{type:'bolt_circle', center, pcd, count, hole_diameter, start_angle} (pcd: pitch circle diameter; a square S x S pattern is pcd S*1.4142 at start_angle 45), "
        "{type:'circle_grid', origin, count:[nx, ny], pitch:[dx, dy], diameter}, "
        "{type:'arc', center, start, end, direction:'ccw'|'cw'} (start and end equally far from center), {type:'ellipse', center, radius_x, radius_y, angle}, "
        "{type:'polygon', center, sides, radius | across_flats, angle} (radius goes to the corners; across_flats is the spanner size, for an even "
        "number of sides; angle: direction of a corner, default 90; inscribed:false puts the construction circle through the corners; answers across_corners and across_flats), "
        "{type:'slot', start, end, width, length} (start and end are the centers of the round ends, or with length:'overall' the outermost points), "
        "{type:'slot', center, start, end, width, direction} (arc slot: start and end are the centers of the round ends, equally far from center), "
        "{type:'point', at}, {type:'spline', points}, "
        "{type:'equation', y:'0.02*x*x', range:[-50, 50]} or {type:'equation', x, y, t:[0, '2*pi']} (curve from formulas in mm, z too in a 3D sketch; angles in radians; "
        "+ - * / ^, pi, sin, atan, sqrt, exp, log ...; a closed curve takes two halves; answers start, end and length), "
        "{type:'airfoil', naca:'2412' (4 or 5 digits) | file:'e387.dat' (Selig or Lednicer coordinates), chord, origin (leading edge), angle (degrees counterclockwise), "
        "te_thickness (trailing edge in mm, 0 closes it to a point; default as the section has it), points} (closed profile; answers thickness and camber read from the section), "
        "{type:'dxf', file:'panel.dxf', layers:['CUT'] (default: all visible), units:'auto' (what the file says)|'mm'|'inch'|'cm'|'m'|'ft', at, origin:'file'|'center'|'corner' (the point of the drawing that goes to at, default its 0,0), scale, angle, "
        "broken_lines:'construction'|'skip'|'solid' (shapes with a broken line type: bend, centre and hidden lines)} "
        "(outlines from a DXF file: lines, arcs, circles, polylines, ellipses, splines and blocks of them; answers size, layers, closed_outlines and open_ends (with mirror, of all copies together) and what was left out: compare the size with what the part should measure), "
        "{type:'text', at, text, height, angle, spacing, font, bold, arc: {center:[x, y], radius, angle (deg, where the text is centred), direction:'cw'|'ccw'}, "
        "along:'edge@x,y,z'|'seg@x,y'} (part number marking; along: follows an edge in the sketch plane or a curve of this sketch, centred on it or, with at, at the point nearest to at, reading left to right; "
        "side:'above'|'below' the curve, offset (mm from it, default 0.3 height), reverse:true; at = start of the baseline, characters are spaced from their measured outlines, spacing scales the gap between them, default 1.0, font a Windows font name such as 'Arial' or a stencil font; extrude-cut it about 0.3 mm). "
        "Any entity can carry construction:true to make it construction geometry and, in a 2D sketch, "
        "mirror:'left_right' | 'up_down' | 'both' to add copies mirrored about the sketch axes (not text or equation). In a 3D sketch (start_sketch on='3d') points are [x, y, z] in model mm "
        "and the types are line, centerline, polyline (radius bends the corners, for tube and harness runs), arc {start, mid, end}, spline, equation and point."))],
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
            plan.append(_copies(_with_drawing(_with_section(e)), frame, is3d))
            at += 1
        at = 0
        had = _contents(sk)
        sm.AddToDB = True
        sm.DisplayWhenAdded = False
        try:
            for e, copies in zip(entities, plan):
                made = [_add3d(sm, x) if is3d else _add(doc, sm, x) for x in copies]
                row = {"type": e.get("type"), "segments": sum(map(len, made)), **_read_back(copies[0], made[0], copies)}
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


def _fully_define(doc: Any, scheme: str = "baseline") -> bool:
    """Add relations and dimensions to the open sketch; whether they are taken from its origin."""
    rel = 0
    for n in ("Coincident", "Colinear", "Concentric", "Equal", "Horizontal", "Midpoint", "Parallel", "Perpendicular", "Tangent", "Vertical"):
        rel |= getattr(SW.C, f"swSketchFullyDefineRelationType_{n}")
    sch = {"chain": 0, "baseline": 1, "ordinate": 2}[scheme]
    doc.ClearSelection2(True)
    # the sketch origin is the datum for both directions (selection mark 6)
    datum = _select_origin(doc, False, 6)
    doc.SketchManager.FullyDefineSketch(True, True, rel, True, sch, None, sch, None, 1, 1)
    doc.ClearSelection2(True)
    return datum


@tool(WRITES)
def finish_sketch(
    fully_define: Annotated[bool, Field(description="Add relations and dimensions so the sketch is fully defined (good practice for released parts; the dimensions also appear in drawings).")] = False,
    scheme: Annotated[Literal["baseline", "chain", "ordinate"], Field(description="Dimension scheme used by fully_define.")] = "baseline",
) -> dict:
    """Close the open sketch and report its definition status and closed regions; when it does not do for an extrude,
    check says what is wrong and where (open ends, crossings, doubled segments). When features are built on it they are
    rebuilt, and those that fail now are listed as rebuild_errors."""
    from .tools_features import _volume, feature_error

    doc = SW.active()
    sk = active_sketch(doc)
    name = sketch_name(doc, sk)
    note = None
    is3d = bool(sk.Is3D())
    if fully_define:
        datum = _fully_define(doc, scheme)
        if sketch_status(sk) != "fully_defined":
            note = ("fully_define works on 2D sketches; define a 3D sketch with modify_sketch: relations along_x/along_y/along_z and dimensions." if is3d
                    else "SolidWorks could not fully define every entity; check the sketch in SolidWorks." if datum
                    else "SolidWorks could not use the origin as the datum, so the sketch may still move; tie it to the origin with modify_sketch relations and dimensions.")
    status = sketch_status(sk)
    regions = 0 if is3d else _closed_regions(sk)
    # whatever would stop an extrude is said now, while the sketch is open; an empty one needs no list of faults
    faults = _check(sk, 10) if not is3d and _segments(sk) and (regions == 0 or _use(sk, "BOSSEXTRUDE") != "OK") else None
    feature = g.feature_by_name(doc, name)
    built = bool(feature is not None and feature.GetChildren())  # features use it: this was an edit
    doc.SketchManager.InsertSketch(True)
    doc.ClearSelection2(True)
    out = {"sketch": name, "status": status, "3d": True} if is3d else {"sketch": name, "status": status, "closed_regions": regions}
    if note:
        out["note"] = note
    if regions == 0 and not is3d:
        out["hint"] = "No closed region: extrude and revolve need a closed profile, or thin= to make a wall along an open one (sweep paths and guide curves need neither)."
    if faults:
        out["check"] = faults
    if built:
        SW.rebuild(doc)
        if failed := {f.Name: err for f in g.tree_features(doc) if (err := feature_error(f))}:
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
                        direction="ccw" if ccw else "cw", _pick=("arc", c, rad_, s, e, ccw))
    elif t == C.swSketchELLIPSE:
        points, way = _ellipse(seg)
        c, a, b, *ends = (p[:2] for p in points)
        info.update(type="ellipse", center=[r(to_mm(v)) for v in c], radius_x=r(to_mm(math.dist(c, a))), radius_y=r(to_mm(math.dist(c, b))),
                    angle=r(math.degrees(math.atan2(a[1] - c[1], a[0] - c[0])) % 180) % 180)
        if ends:
            info.update({k: [r(to_mm(v)) for v in p] for k, p in zip(("start", "end"), ends)}, direction="ccw" if way[0] else "cw")
        info["_pick"] = ("poly", [(to_mm(x), to_mm(y)) for x, y in shapes.ellipse_path(c, a, b, *ends, *way)])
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


def _ellipse(seg: Any) -> tuple[list[list[float]], list[bool]]:
    """Centre and an end of each axis of an ellipse (metres), and when only a part of it is drawn, which is what a trim
    leaves, also where that starts and ends; then whether that part runs counterclockwise."""
    x = SW.cast(seg, "ISketchEllipse")
    points = [_xyz(p) for p in (x.GetCenterPoint2(), x.GetMajorPoint2(), x.GetMinorPoint2(), x.GetStartPoint2(), x.GetEndPoint2()) if p is not None]
    if len(points) < 5 or math.dist(*points[3:]) < 1e-9:
        return points[:3], []
    return points, [x.GetRotationDir() != -1]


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
    if seg.GetType() == SW.C.swSketchELLIPSE and not SW.cast(seg.GetSketch(), "ISketch").Is3D():  # like an arc, it may be a part of what its curve is
        points, way = _ellipse(seg)
        path = shapes.ellipse_path(*(p[:2] for p in points), *way)
        return [*path[len(path) // 2], points[0][2]]
    curve = SW.cast(seg.GetCurve(), "ICurve")
    if seg.GetType() == SW.C.swSketchARC:  # the curve is the whole circle: halfway between the arc's own ends
        arc = SW.cast(seg, "ISketchArc")
        if not SW.cast(seg.GetSketch(), "ISketch").Is3D():
            c, r = _xyz(arc.GetCenterPoint2()), arc.GetRadius()
            ends = [None, None] if arc.IsCircle() else [_xyz(q) for q in (arc.GetStartPoint2(), arc.GetEndPoint2())]
            a, size = shapes.turn(("arc", c, r, *ends, arc.GetRotationDir() != -1))
            return [c[0] + r * math.cos(a + size / 2), c[1] + r * math.sin(a + size / 2), c[2]]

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
        return _ellipse(seg)[0]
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


# ------------------------------------------------------------------------------------------ relations and dimensions

# names for SolidWorks' relation types (swConstraintType_...) as the relation operation has them, where they differ
RELATION_NAMES = {
    "HORIZPOINTS": "horizontal", "VERTPOINTS": "vertical", "SAMELENGTH": "equal", "COLINEAR": "collinear", "ATMIDDLE": "midpoint", "MERGEPOINTS": "merge",
    **{f"ALONG{a}{k}": f"along_{a.lower()}" for a in "XYZ" for k in ("", "3D", "POINTS", "POINTS3D")},
    "DOUBLEDISTANCE": "distance", "ANGLE3P": "angle", "DOUBLEANGLE": "angle", "ARCLENGTH": "arc_length", "USEEDGE": "on_edge", "OFFSETEDGE": "offset", "SKETCHOFFSET": "offset",
    "ATINTERSECT": "intersection", "ATPIERCE": "pierce", "PATTERNED": "pattern", "SAMESLOTS": "equal", "FAKESLOTCONSTRAINT": "slot", "FIXEDSLOT": "fixed",
}


def _relation_type(r: Any) -> str:
    name = const_name("swConstraintType_", r.GetRelationType())
    return RELATION_NAMES.get(name, name.lower())


def _relations(sk: Any, which: int | None = None) -> list[Any]:
    rm = SW.cast(sk.RelationManager, "ISketchRelationManager")
    return SW.cast_all([r for r in rm.GetRelations(SW.C.swAll if which is None else which) or [] if r is not None], "ISketchRelation")


def _numbers(sk: Any) -> dict[tuple, str]:
    """What list_sketch calls each segment and point, by its identity."""
    return {**{(s.GetType(), *s.GetID()): f"seg:{i}" for i, s in enumerate(_segments(sk))}, **{("point", *p.GetID()): f"pt:{i}" for i, p in enumerate(_points(sk))}}


def _number(item: Any, numbers: dict[tuple, str]) -> str | None:
    seg = SW.try_cast(item, "ISketchSegment")
    if seg is not None:
        return numbers.get((seg.GetType(), *seg.GetID()))
    p = SW.try_cast(item, "ISketchPoint")
    return numbers.get(("point", *p.GetID())) if p is not None else None


def _outside(item: Any) -> str:
    """What a relation holds on to outside its sketch, as a reference where there is one."""
    at = lambda p: ",".join(f"{round(c, 4) + 0.0:g}" for c in p)  # noqa: E731
    if (f := SW.try_cast(item, "IFeature")) is not None:
        return f"plane:{f.Name}" if f.GetTypeName2() == "RefPlane" else f.Name
    if (edge := SW.try_cast(item, "IEdge")) is not None:
        return f"edge@{at(g.edge_info(edge, 0)['mid'])}"
    if (v := SW.try_cast(item, "IVertex")) is not None:
        return f"vertex@{at(to_mm(c) for c in list(v.GetPoint())[:3])}"
    if SW.try_cast(item, "IFace2") is not None:
        return "face"
    p = SW.try_cast(item, "ISketchPoint")
    return "origin" if p is not None and math.hypot(p.X, p.Y, p.Z) < 1e-9 else "missing"


def _relation_items(r: Any, numbers: dict[tuple, str]) -> list[str]:
    """A relation's items. What lies outside the sketch is in GetEntities as a projection of it only, and in
    GetDefinitionEntities2 as what was picked (or, when that is gone, as the projection again)."""
    items = []
    picked = list(r.GetDefinitionEntities2() or [])
    for k, x in enumerate(r.GetEntities() or []):
        name = None if x is None else _number(x, numbers)
        if name is None:
            real = picked[k] if k < len(picked) else None
            name = _outside(real if real is not None and _number(real, numbers) is None else x) if x is not None else "missing"
        items.append(name)
    return items


def _dimension_of(display: Any) -> dict:
    d = SW.cast(SW.cast(display, "IDisplayDimension").GetDimension2(0), "IDimension")
    v = d.GetSystemValue3(SW.C.swThisConfiguration, None)
    v = v[0] if isinstance(v, (tuple, list)) else v
    angular = d.GetType() == SW.C.swDimensionParamTypeDoubleAngular
    out = {"dimension": "@".join(d.FullName.split("@")[:2]), "value": round(math.degrees(v), 6) if angular else to_mm(v), "unit": "deg" if angular else "mm"}
    if d.DrivenState == SW.C.swDimensionDriven:
        out["driven"] = True
    return out


def _dimensions(doc: Any, sk: Any) -> list[Any]:
    """The display dimensions of a sketch."""
    out, f = [], g.feature_by_name(doc, sketch_name(doc, sk))
    d = f.GetFirstDisplayDimension() if f is not None else None
    while d is not None:
        out.append(d)
        d = f.GetNextDisplayDimension(d)
    return out


def _equation_of(seg: Any) -> dict | None:
    """The formulas of a curve from an equation, as SolidWorks has them; None for other segments. Its range is left out:
    SolidWorks answers 0 for a limit given as an expression."""
    sp = SW.try_cast(seg, "ISketchSpline") if seg.GetType() == SW.C.swSketchSPLINE else None
    got = sp.GetEquationParameters2() if sp is not None else (False,)
    if not got[0]:
        return None
    return {k: v for k, v in zip("xyz", got[1:4]) if v}


def _relation_key(r: Any, numbers: dict[tuple, str]) -> tuple:
    """A relation by its type, items and dimension. SolidWorks lists relations in no order of age, and what it hands out
    for one of them now is not the same object as before."""
    dd = r.GetDisplayDimension()
    return _relation_type(r), tuple(_relation_items(r, numbers)), _dimension_of(dd)["dimension"] if dd is not None else None


def _relation_rows(doc: Any, sk: Any, which: str | None) -> list[dict]:
    """Relations and dimensions of a sketch; r is their number for delete_relation."""
    numbers = _numbers(sk)
    # a curve from an equation follows a hidden one, which is in no list of the sketch but no lost edge either
    hidden = any(_equation_of(s) for s in _segments(sk))
    lost = [(_relation_type(r), _relation_items(r, numbers)) for r in _relations(sk, SW.C.swDangling)] if hidden else []
    rows = []
    for k, r in enumerate(_relations(sk)):
        row: dict[str, Any] = {"r": k, "type": _relation_type(r), "items": _relation_items(r, numbers)}
        if hidden and (row["type"], row["items"]) not in lost:
            row["items"] = ["equation" if x == "missing" else x for x in row["items"]]
        if (dd := r.GetDisplayDimension()) is not None:
            row.update(_dimension_of(dd))
        if r.Suppressed:
            row["suppressed"] = True
        rows.append(row)
    if which is None:  # driven dimensions hold nothing and are no relations
        there = {row.get("dimension") for row in rows}
        return rows + [{"type": "dimension", **d} for d in map(_dimension_of, _dimensions(doc, sk)) if d["dimension"] not in there]
    want = [_relation_key(r, numbers) for r in _relations(sk, {"over_defining": SW.C.swOverDefining, "dangling": SW.C.swDangling}[which])]
    return [row for row in rows if (row["type"], tuple(row["items"]), row.get("dimension")) in want]


def _counts(sk: Any) -> Counter:
    return Counter(_relation_type(r) for r in _relations(sk))


def _dropped(sk: Any, before: Counter) -> dict:
    """What to say when a move or rotation has cost relations: SolidWorks drops those that are in its way unasked."""
    lost = before - _counts(sk)
    if not lost:
        return {}
    return {"relations_removed": dict(lost), "note": "SolidWorks removed these relations and dimensions to place the items; add those that are still wanted again."}


def _drop(sk: Any, relation: Any) -> bool:
    """Delete a relation; whether it is gone."""
    rm = SW.cast(sk.RelationManager, "ISketchRelationManager")
    n = rm.GetRelationsCount(SW.C.swAll)
    return bool(rm.DeleteRelation(relation)) and rm.GetRelationsCount(SW.C.swAll) < n


def _refuse_relation(doc: Any, sk: Any, rel: str, numbers: dict[tuple, str], held: Counter, drawn: list[str]) -> None:
    """Take a relation that over-defines the sketch out again and say so. `held` are the relations from before it was
    added, by their keys, and `drawn` the segments."""
    rows = [(r, _relation_key(r, numbers)) for r in _relations(sk)]
    now = Counter(key for _, key in rows)
    new = now - held
    if not held - now:  # else SolidWorks has changed others as well, and which one is new cannot be told
        for r, key in rows:
            if new[key] and key[2] is None:  # a relation never comes with a dimension
                new[key] -= 1
                _drop(sk, r)
    doc.ClearSelection2(True)
    now = Counter(_relation_key(r, numbers) for r in _relations(sk))
    why = f"The {rel} relation conflicts with the sketch's existing relations or dimensions"
    name = lambda some: ", ".join(f"{t} ({d or ', '.join(items)})" for t, items, d in some.elements())  # noqa: E731
    if now != held:
        raise SwError(f"{why}, and it could not be taken out again cleanly." + (f" Still there: {name(now - held)}." if now - held else "")
                      + (f" Lost: {name(held - now)}." if held - now else "") + " Look with list_sketch(relations=true) and mend the sketch before going on.")
    if sk.GetConstrainedStatus() in (4, 5, 6) or _signature(sk) != drawn:
        raise SwError(f"{why}. It was taken out again, but the sketch is not as it was before ({sketch_status(sk)}); look with list_sketch before going on.")
    raise SwError(f"{why} and was not added.")


def _own_things(sk: Any) -> dict[str, Any]:
    """Pictures and blocks of a sketch by name, each with what selects it: the feature tree has them, list_sketch does not."""
    features = [SW.cast(SW.cast(p, "ISketchPicture").GetFeature(), "IFeature") for p in sk.GetSketchPictures() or []]
    return {**{f.Name: partial(f.Select2, True, 0) for f in features},
            **{b.Name: partial(b.Select, True, None) for b in SW.cast_all(sk.GetSketchBlockInstances() or [], "ISketchBlockInstance")}}


def _delete(doc: Any, sk: Any, items: list[str], only: str | None = None) -> dict:
    """Delete segments, points, relations ('rel:N') and dimensions ('dim:D1') of the sketch; with `only`, a type of
    relation, the relations of that type on the segments and points given instead of these themselves."""
    refs = [r.strip() for r in items]
    asked = {r.partition(":")[0].lower() for r in refs}
    held = _relations(sk) if only is not None or "rel" in asked else []
    there = [_dimension_of(d)["dimension"] for d in _dimensions(doc, sk)] if "dim" in asked else []
    gone: list[Any] = []
    dims: list[str] = []
    rest = []
    for ref in refs:
        kind, _, key = ref.partition(":")
        if kind.lower() == "rel":
            if not key.isdigit() or int(key) >= len(held):
                raise SwError(f"{ref}: the sketch has {len(held)} relations, rel:0 to rel:{len(held) - 1}. Numbers change after edits; look with list_sketch(relations=true)." if held
                              else f"{ref}: the sketch has no relations.")
            gone.append(held[int(key)])
        elif kind.lower() == "dim":
            name = next((n for n in there if key.lower() in (n.lower(), n.split("@")[0].lower())), None)
            if name is None:
                raise SwError(f"{ref}: this sketch has no such dimension; it has {', '.join(there) or 'none'}.")
            dims.append(name)
        else:
            rest.append(ref)
    if only is not None:
        numbers = _numbers(sk)
        for ref in rest:
            name = _number(_sketch_item(sk, ref), numbers)
            hit = [r for r in held if _relation_type(r) == only and name in _relation_items(r, numbers)]
            if not hit:
                raise SwError(f"{ref} has no {only} relation; it has {', '.join(sorted({_relation_type(r) for r in held if name in _relation_items(r, numbers)})) or 'none'}.")
            gone += [r for r in hit if not any(SW.app.IsSame(r, x) == 1 for x in gone)]
        rest = []
    # everything is looked up before anything goes: a wrong reference must not cost the relations named beside it
    own = _own_things(sk) if any(not _SEG_RE.match(r) for r in rest) else {}
    select: dict[str, tuple[Any, Any]] = {}  # what selects each, and by what to know it afterwards
    for ref in rest:
        if _SEG_RE.match(ref):
            x = _sketch_item(sk, ref)
            select[ref] = partial(x.Select4, True, None), (x.GetType() if ref[0] in "sS" else "point", *x.GetID())
        elif (name := next((n for n in own if ref.lower() in (n.lower(), f"feature:{n}".lower())), None)) is not None:
            select[ref] = own[name], name
        else:
            raise SwError("delete takes segments and points ('seg:N', 'pt@x,y'), relations ('rel:N') and dimensions ('dim:D1') of this sketch"
                          + (f", and its pictures and blocks ({', '.join(own)})" if own else "") + f", not {ref}. To delete a feature use feature_action.")
    dims += [_dimension_of(dd)["dimension"] for r in gone if (dd := r.GetDisplayDimension()) is not None]  # these go by their name
    gone = [r for r in gone if r.GetDisplayDimension() is None]
    out: dict[str, Any] = {}

    def fail(why: str) -> None:
        raise SwError(f"SolidWorks {why}." + (f" Deleted before that: {', '.join(x for v in out.values() for x in v)}." if out else ""))

    for r in gone:
        name = _relation_type(r)
        if not _drop(sk, r):
            fail(f"did not delete the {name} relation")
        out.setdefault("relations_deleted", []).append(name)
    if dims := list(dict.fromkeys(dims)):
        doc.ClearSelection2(True)
        for name in dims:
            if not doc.Extension.SelectByID2(name, "DIMENSION", 0, 0, 0, True, 0, None, 0):
                fail(f"could not select the dimension {name}")
        doc.Extension.DeleteSelection2(0)
        left = {_dimension_of(d)["dimension"] for d in _dimensions(doc, sk)}
        if went := [n for n in dims if n not in left]:
            out["dimensions_deleted"] = went
        if len(went) < len(dims):
            fail(f"did not delete {', '.join(n for n in dims if n in left)}")
    if select:
        doc.ClearSelection2(True)
        for ref, (pick, _) in select.items():
            if not pick():
                fail(f"could not select {ref}")
        ok = doc.Extension.DeleteSelection2(0)
        there = _contents(sk) | (set(_own_things(sk)) if own else set())
        kept = [ref for ref, (_, mark) in select.items() if mark in there]
        if not ok or len(kept) == len(select):
            fail(f"did not delete {', '.join(kept or select)}")
        if kept:  # the end point of a segment that stays, for one
            out["not_deleted"] = kept
    return out


# ------------------------------------------------------------------------------------------ checking an outline

# what ISketch.CheckFeatureUse answers (swSketchCheckFeatureStatus_...), and where to look
FAULTS = {
    "EmptySketch": "it has no geometry for a profile (construction geometry and points do not count)",
    "WrongOpen": "the contour is open: join its ends (open_ends)",
    "OpenWantClosed": "the contour is open: join its ends (open_ends)",
    "OpenOrUnclear": "a contour is open or not clear (open_ends, crossings)",
    "ManyOpen": "it has more than one open contour: join their ends (open_ends)",
    "MixedContours": "it mixes closed and open contours (contours): close the open ones, delete them or make them construction geometry",
    "ThreeEnts": "more than two segments meet in one point (branches): delete what is not part of the outline or is drawn twice",
    "EntXEnt": "the outline crosses itself (crossings)",
    "EntXSelf": "a segment crosses itself",
    "CturXCtur": "contours cross, touch or lie on each other (crossings, duplicates)",
    "DoubleContainment": "a contour lies inside another one that is itself inside a third: draw the innermost in a sketch of its own",
    "ZeroLengthEnt": "a segment has no length",
    "EntUnspecBad": "a segment is not valid geometry",
}


def _use(sk: Any, feature: str) -> str:
    """Whether a sketch does for a kind of feature: 'OK' or the name of what is wrong with it."""
    r = sk.CheckFeatureUse(getattr(SW.C, f"swSketchCheckFeature_{feature}"), 0, 0)
    return const_name("swSketchCheckFeatureStatus_", r[0] if isinstance(r, (tuple, list)) else r)


def _shape(seg: Any) -> shapes.Shape | None:
    """A segment in mm as shapes.outline_faults takes it; None for text."""
    pick = _seg_geom(seg).get("_pick")
    if pick is not None and pick[0] == "curve":
        return ("poly", [(to_mm(p[0]), to_mm(p[1])) for p in _reach(seg)])
    return pick


def _closed_regions(sk: Any) -> int:
    """How many closed regions the sketch itself has: the closed contours that the check of the whole sketch counts, text
    among them. SolidWorks' own regions are more, since construction lines part them, and on a face its edges as well. They
    count only where the check finds none: there those that lie wholly between the sketch's own segments, on a face."""
    r = sk.CheckFeatureUse(SW.C.swSketchCheckFeature_BOSSEXTRUDE, 0, 0)
    if closed := r[2] if isinstance(r, (tuple, list)) and r[0] == SW.C.swSketchCheckFeatureStatus_OK else 0:
        return closed
    ref = sk.GetReferenceEntity(0)
    if (ref[1] if isinstance(ref, (tuple, list)) else None) != SW.C.swSelFACES:
        return sk.GetSketchRegionCount()
    frame, drawn = SketchFrame(sk), [_seg_geom(s) for s in _segments(sk)]

    def own(edge: Any) -> bool:
        cp = SW.cast(edge.GetCurveParams3(), "ICurveParamData")
        p = frame.to_sketch(list(edge.Evaluate2((cp.UMinValue + cp.UMaxValue) / 2, 0))[:3])
        # an ellipse is known by points on it, with chords between them
        return any(_dist(s, (to_mm(p[0]), to_mm(p[1]))) < (1e-3 + 2e-3 * s["radius_x"] if s["type"] == "ellipse" else 1e-3) for s in drawn)

    return sum(all(own(edge) for edge in SW.cast_all(x.GetEdges(), "IEdge")) for x in SW.cast_all(sk.GetSketchRegions(), "ISketchRegion"))


def _check(sk: Any, limit: int = 20) -> dict:
    """What keeps a 2D sketch from being extruded or revolved, and where."""
    status, turn = _use(sk, "BOSSEXTRUDE"), _use(sk, "BOSSREVOLVE")
    segs = _segments(sk)
    drawn = {i: x for i, s in enumerate(segs) if not s.ConstructionGeometry and (x := _shape(s)) is not None}
    out: dict[str, Any] = {"usable_for_extrude": status == "OK", "usable_for_revolve": turn == "OK"}
    if status != "OK":
        out["problem"] = FAULTS.get(status, status)
    elif turn != "OK":
        out["problem"] = f"for a revolve: {FAULTS.get(turn, turn)}"
    numbers = _numbers(sk)
    contours = [{"closed": bool(c.IsClosed()), "segments": [int(n.split(":")[1]) for s in SW.cast_all(c.GetSketchSegments(), "ISketchSegment") if (n := _number(s, numbers))]}
                for c in SW.cast_all(sk.GetSketchContours(), "ISketchContour")]
    axes = [x for s in segs if s.ConstructionGeometry and (x := _shape(s)) is not None and x[0] == "line"]
    if turn == "OK":
        if len(axes) == 1 and any(shapes.on_both_sides([drawn[i] for i in c["segments"] if i in drawn], *axes[0][1:]) for c in contours):
            out["usable_for_revolve"], out["problem"] = False, "for a revolve: a contour lies on both sides of the centerline; it must be on one side"
        elif len(axes) != 1:
            out["revolve_note"] = "no centerline: give revolve an axis" if not axes else f"{len(axes)} centerlines: revolve takes a single one, or an axis"
    r = lambda v: round(v, 4) + 0.0  # noqa: E731
    for what, rows in shapes.outline_faults(drawn).items():
        if rows:
            out[what] = [{k: [r(c) for c in v] if k in ("at", "nearest_end") else r(v) if isinstance(v, float) else v for k, v in row.items()} for row in rows[:limit]]
            if len(rows) > limit:
                out[f"{what}_count"] = len(rows)
    if contours:
        out["contours"] = contours[:limit]
        if len(contours) > limit:
            out["contours_count"] = len(contours)
    return out


@tool(READ_ONLY)
def list_sketch(
    sketch: Annotated[str | None, Field(description="Sketch name; default is the open sketch.")] = None,
    near: Annotated[list[float] | None, Field(description="Sort by distance from this sketch point [x, y] (mm; [x, y, z] model mm in a 3D sketch).")] = None,
    limit: Annotated[int, Field(ge=1, le=500, description="At most this many segments and points; the counts in the result are the numbers there are.")] = 100,
    relations: Annotated[bool | Literal["over_defining", "dangling"], Field(description="Also list the relations and dimensions with their items and values ('rel:N' and 'dim:D1' for modify_sketch delete), and which segments and points are still under_defined. 'over_defining' or 'dangling' lists only those at fault.")] = False,
    check: Annotated[bool, Field(description="Also say whether the sketch does for extrude and revolve and what is wrong: open ends with their gaps, crossings, segments drawn twice, contours (2D sketches).")] = False,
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
    if check and is3d:
        raise SwError("check works on 2D sketches; a 3D sketch is no profile.")
    if is3d:  # model coordinates
        if near and len(near) != 3:
            raise SwError("In a 3D sketch 'near' is [x, y, z] in model mm.")
        for i, s in enumerate(_segments(sk)):
            row = {"i": i, **_seg_geom3d(s)}
            if formulas := _equation_of(s):
                row["equation"] = formulas
            if near:
                row["_d"] = to_mm(_dist3d(s, [mm(v) for v in near]))
            segs.append(row)
        pts = [{"i": i, "at": [round(to_mm(v), 4) + 0.0 for v in _xyz(p)]} for i, p in enumerate(_points(sk))]
    else:
        for i, s in enumerate(_segments(sk)):
            info = _seg_geom(s)
            row = {"i": i, **{k: v for k, v in info.items() if not k.startswith("_")}}
            if formulas := _equation_of(s):
                row["equation"] = formulas
            if near:
                row["_d"] = _dist(info, (near[0], near[1]))
            segs.append(row)
        pts = [{"i": i, "at": [round(v, 4) + 0.0 for v in _xy(p)]} for i, p in enumerate(_points(sk))]
    if relations:
        for rows, held in ((segs, _segments(sk)), (pts, _points(sk))):
            for row, x in zip(rows, held):
                row["status"] = STATUS.get(x.Status, "unknown")
    if near:
        segs.sort(key=lambda r: r.pop("_d"))
        pts.sort(key=lambda r: math.dist(r["at"], near[:len(r["at"])]))
    out = {"sketch": sketch or sketch_name(doc, sk), "status": sketch_status(sk), **({"3d": True, "units": "model mm"} if is3d else {}),
           "segment_count": len(segs), "segments": segs[:limit], "point_count": len(pts), "points": pts[:limit]}
    if relations:
        rows = _relation_rows(doc, sk, None if relations is True else relations)
        out["relation_count"], out["relations"] = len(rows), rows[:limit]
    if check:
        out["check"] = _check(sk, limit)
    return out if is3d else {**out, **SketchFrame(sk).describe()}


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
        points, way = _ellipse(seg)
        return [[*p, points[0][2]] for p in shapes.ellipse_reach(*(p[:2] for p in points), *way)]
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


def _on_item(item: Any) -> list[list[float]]:
    """Points (metres) that lie on a sketch segment and tell where all of it is, or the sketch point itself."""
    seg = SW.try_cast(item, "ISketchSegment")
    t = seg.GetType() if seg is not None else None
    if t == SW.C.swSketchLINE:
        a, b = _item_points(seg)
        return [a, b, [(p + q) / 2 for p, q in zip(a, b)]]
    if t == SW.C.swSketchARC:
        return [_item_xyz(seg), *(_item_points(seg)[1:] or _reach(seg))]
    if t == SW.C.swSketchELLIPSE:
        points, way = _ellipse(seg)
        path = shapes.ellipse_path(*(p[:2] for p in points), *way)
        return [[*path[k], 0.0] for k in (0, len(path) // 2, -1)] if way else points[1:]
    if t == SW.C.swSketchSPLINE:
        return _reach(seg)[::20]
    return _item_points(item)


def _mirror_line(doc: Any, sk: Any, about: str) -> Any:
    """The line to mirror about: one of the sketch, or for 'x' and 'y' a centerline on that axis, drawn and held there
    when there is none yet."""
    C = SW.C
    if about.lower() not in ("x", "y"):
        if not about.lower().startswith("seg"):
            raise SwError("mirror needs about: 'x' or 'y' (the sketch axes), or a line of the sketch ('seg@x,y').")
        line = _sketch_item(sk, about)
        if line.GetType() != C.swSketchLINE:
            raise SwError(f"mirror: {about} is not a line.")
        return line
    k = 1 if about.lower() == "x" else 0  # the coordinate that is 0 on this axis
    for s in _segments(sk):
        if s.GetType() == C.swSketchLINE and s.ConstructionGeometry and all(abs(p[k]) < 1e-8 for p in _item_points(s)):
            return s
    far = max([abs(c) for s in _segments(sk) if s.GetType() != C.swSketchTEXT for p in _reach(s) for c in p[:2]], default=0.0) + mm(5)
    ends = [-far, 0.0, 0.0, far, 0.0, 0.0] if k == 1 else [0.0, -far, 0.0, 0.0, far, 0.0]
    sm = doc.SketchManager
    sm.AddToDB = True
    try:
        line = SW.cast(sm.CreateCenterLine(*ends), "ISketchSegment")
    finally:
        sm.AddToDB = False
    if line is None:
        raise SwError(f"SolidWorks could not draw a centerline along the {about.lower()} axis.")
    for name, both in (("horizontal" if k == 1 else "vertical", False), ("coincident", True)):  # the line stays on the axis
        doc.ClearSelection2(True)
        line.Select4(False, None)
        if not both or _select_origin(doc, True, 0):
            doc.SketchAddConstraints(RELATIONS[name])
    if any(abs(p[k]) > 1e-8 for p in _item_points(line)):
        raise SwError(f"SolidWorks did not keep the centerline on the {about.lower()} axis.")
    return line


def _mirror(doc: Any, sk: Any, op: dict, items: list[str]) -> dict:
    """Mirror images of segments and points about a line, tied to the originals by symmetric relations."""
    if sk.Is3D():
        raise SwError("mirror works in 2D sketches only; in a 3D sketch add the mirrored geometry with sketch().")
    originals = _own_items(doc, sk, "mirror", items)
    had, held, was = _contents(sk), _counts(sk), _signature(sk)
    new_line = False
    try:
        line = _mirror_line(doc, sk, str(op.get("about") or ""))
        new_line = (line.GetType(), *line.GetID()) not in had
        if any(SW.app.IsSame(x, line) == 1 for x in originals):
            raise SwError("mirror: the line to mirror about is among the items.")
        a, b = _item_points(line)
        size = math.dist(a, b)
        ux, uy = (b[0] - a[0]) / size, (b[1] - a[1]) / size

        def image(p: list[float]) -> tuple[float, float]:
            t = 2 * ((p[0] - a[0]) * ux + (p[1] - a[1]) * uy)
            return to_mm(2 * a[0] - p[0] + t * ux), to_mm(2 * a[1] - p[1] + t * uy)

        want = [(ref, SW.try_cast(x, "ISketchSegment") is not None, [image(p) for p in _on_item(x)]) for ref, x in zip(items, originals)]
        doc.ClearSelection2(True)
        data = SW.cast(SW.cast(doc.SelectionManager, "ISelectionMgr").CreateSelectData(), "ISelectData")
        for mark, xs in ((1, originals), (2, [line])):  # by the objects: a new centerline has changed the numbers
            data.Mark = mark
            if not all(x.Select4(True, data) for x in xs):
                raise SwError("SolidWorks could not select the items to mirror.")
        doc.SketchMirror()
        # A line or arc that ends on the mirror line at right angles is not copied but carried on across it, so what
        # counts is that something lies where the image belongs
        drawn, points = [_seg_geom(s) for s in _segments(sk)], [_xy(p) for p in _points(sk)]
        for ref, seg, pts in want:
            if any(min((_dist(s, p) for s in drawn) if seg else (math.dist(p, q) for q in points), default=math.inf) > 1e-3 for p in pts):
                raise SwError(f"SolidWorks did not draw the mirror image of {ref}.")
    except Exception as err:
        left = _take_back(doc, sk, had) or ("" if _signature(sk) == was else "Some of the items have changed; look with list_sketch before going on.")
        raise SwError(f"{_reason(err, 'modify_sketch')} {left or 'Nothing was mirrored.'}") from None
    new = _counts(sk) - held
    out: dict[str, Any] = {"symmetric_relations": new["symmetric"]}
    if new_line:
        out["centerline"] = f"added along the {op['about'].lower()} axis through the origin"
    if not new["symmetric"]:
        out["note"] = "SolidWorks tied nothing symmetrically: the items are their own mirror images, or were carried on across the line."
    return out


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


_OP_KEYS = {
    "delete": "items", "delete_relation": "items type", "move": "items by keep_relations", "copy": "items by count keep_relations",
    "rotate": "items center axis angle copy count keep_relations", "mirror": "items about", "block": "items base copies angle save_as overwrite",
    "insert_block": "file at angle scale linked", "set_point": "items to", "spline_insert": "items at", "spline_tangent": "items at angle weight",
    "picture": "file at width", "trim": "at", "extend": "at", "split": "at", "pattern": "items count spacing angle center",
    "offset": "items distance both_sides chain", "convert": "refs items chain inner_loops", "fillet": "items radius", "chamfer": "items distance",
    "construction": "items on", "relation": "type items", "dimension": "items value orientation at",
}


def _check_op(op: dict, is3d: bool) -> None:
    """Refuse an operation that could not be done as it is written."""
    kind = (op.get("op") or "").lower()
    if kind not in _OP_KEYS:
        raise SwError(f"Unknown sketch operation '{kind}'. Use {', '.join(_OP_KEYS)}.")
    _known(kind, {k: v for k, v in op.items() if k != "op"}, _OP_KEYS[kind])
    if kind == "rotate":
        if int(op.get("count") or 1) != 1 and not op.get("copy"):
            raise SwError("rotate: count is the number of copies, so it needs copy:true as well; without copies leave it out.")
        if not is3d and (axis := op.get("axis")) is not None and (len(axis) != 3 or axis[0] or axis[1] or axis[2] <= 0):
            raise SwError("rotate: axis is for 3D sketches; in a 2D sketch items turn about center, counterclockwise for a positive angle.")
    if kind == "pattern" and op.get("center") is not None and op.get("spacing") is not None:
        raise SwError("pattern takes spacing:[dx, dy] (rows) or center:[x, y] (round a circle), not both.")


# for each block taken from a file or saved to one, by document and name: the file and its content then, and of one that was
# saved what is in it as well. The definition itself knows only the path it was read from, and nothing of one it was saved to.
_BLOCK_FILES: dict[tuple[str, str], tuple] = {}


def _block_key(doc: Any, defn: Any) -> tuple[str, str]:
    f = defn.GetFeature()
    return doc.GetPathName() or doc.GetTitle(), SW.cast(f, "IFeature").Name if f is not None else ""


def _stamp(path: Any) -> tuple[str, str]:
    return str(path).lower(), hashlib.sha256(path.read_bytes()).hexdigest()


def _drawn(defn: Any) -> tuple:
    """The lines and points of a block, to know whether it is still the one that was saved: it can be edited, or be another one of
    that name. A text is not told apart, so a block with one is never the same: its file is read again."""
    sk = SW.cast(defn.GetSketch(), "ISketch")
    points = sorted([round(to_mm(v), 4) for v in _xyz(p)] for p in _points(sk))
    return *_signature(sk), points, round(to_mm(sum(math.nan if s.GetType() == SW.C.swSketchTEXT else s.GetLength() for s in _segments(sk))), 4)


def _block_from(doc: Any, path: Any, linked: bool) -> tuple[Any, str]:
    """The definition a document already has of a block file, and what to say about it; None when the file is still to be read.
    SolidWorks reads a file once per document, and places that first version ever after. A block that was saved to the file here
    is what it holds, too, but SolidWorks does not link it."""
    was, now = [], _stamp(path)
    for d in SW.cast_all(doc.SketchManager.GetSketchBlockDefinitions() or [], "ISketchBlockDefinition"):
        file, stamp = (d.FileName or "").lower(), _BLOCK_FILES.get(_block_key(doc, d))
        if file == now[0]:
            was.append((d, stamp and stamp[:2]))
        elif not file and not linked and stamp and stamp[:2] == now and stamp[2:] == _drawn(d):
            return d, ""
    if not was:
        return None, ""
    for d, stamp in was:
        if stamp == now:
            return d, ""
    for d, stamp in was:
        if stamp is None:
            return d, f"placed as this document already has it: SolidWorks reads {path.name} once per document, so what has changed in the file since is not in it"
    raise SwError(f"{path.name} has changed since this document took it in, and SolidWorks reads a block file once per document: it would place the old version. "
                  "Save the new version under another file name and insert that.")


_ON_ITEMS = ("delete", "delete_relation", "mirror", "move", "copy", "rotate", "block", "pattern", "offset", "fillet", "chamfer", "construction", "relation", "dimension")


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

    if kind in ("delete", "delete_relation"):
        only = op.get("type") if kind == "delete_relation" else None
        if kind == "delete_relation" and not only and (odd := [r for r in items if not re.match(r"\s*(rel|dim):", r, re.I)]):
            raise SwError(f"delete_relation takes 'rel:N' (list_sketch(relations=true) shows them), or segments and points with the type of relation to delete from them, not {odd[0]} alone.")
        out.update(_delete(doc, sk, items, str(only).lower() if only else None))
    elif kind in ("move", "copy"):
        by = [mm(c) for c in _where(op, "by", is3d, what="how far to go")]
        copies = int(op.get("count", 1)) if kind == "copy" else 0
        if not any(by) or kind == "copy" and copies < 1:
            raise SwError(f"{kind} needs by, a distance other than zero" + (", and count of at least 1." if kind == "copy" else "."))
        held = _counts(sk)
        _placed(doc, sk, kind, _own_items(doc, sk, kind, items), copies,
                lambda: doc.Extension.MoveOrCopy(kind == "copy", max(copies, 1), bool(op.get("keep_relations", False)), 0, 0, 0, *by),
                lambda p, k: [p[i] + k * by[i] for i in range(3)])
        out.update(_dropped(sk, held))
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
        file, at = op.get("file"), _where(op, "at", False, [0, 0])
        if not file:
            raise SwError("insert_block needs file (a .sldblk block file) and at:[x, y].")
        path = app().path(file, must_exist=True, suffixes=(".sldblk",))
        mu = SW.cast(SW.app.GetMathUtility(), "IMathUtility")
        where = mu.CreatePoint(_doubles([mm(c) for c in at]))
        scale, ang = float(op.get("scale", 1.0)), math.radians(float(op.get("angle", 0)))
        # a block file already in the document is placed again from its definition (a second load fails)
        defn, note = _block_from(doc, path, bool(op.get("linked")))
        if defn is not None:
            if op.get("linked") is not None and bool(defn.LinkToFile) != bool(op["linked"]):
                defn.LinkToFile = bool(op["linked"])
                if bool(defn.LinkToFile) != bool(op["linked"]):
                    raise SwError(f"SolidWorks did not {'link' if op['linked'] else 'unlink'} the block that this document already has from {path.name}; nothing was placed.")
            inst = sm.InsertSketchBlockInstance(defn, where, scale, ang)
        else:
            stamp = _stamp(path)
            inst = sm.MakeSketchBlockFromFile(where, str(path), bool(op.get("linked", False)), scale, ang)  # the definition, with one instance placed
            if inst is not None:
                _BLOCK_FILES[_block_key(doc, SW.cast(inst, "ISketchBlockDefinition"))] = stamp
        if inst is None:
            raise SwError(f"SolidWorks could not insert the block {path.name}.")
        out["block"] = path.name
        if note:
            out["note"] = note
    elif kind == "spline_tangent":
        at, angle = op.get("at"), op.get("angle")
        if len(items) != 1 or not at or angle is None:
            raise SwError("spline_tangent needs one spline (items:['seg@x,y']), at:[x, y] (one of its fit points) and angle (degrees from sketch x).")
        if op.get("weight") is not None and float(op["weight"]) <= 0:
            raise SwError("spline_tangent: weight must be above 0.")
        seg = SW.cast(_sketch_item(sk, items[0]), "ISketchSegment")
        if seg.GetType() != C.swSketchSPLINE:
            raise SwError(f"{items[0]} is not a spline.")
        from .tools_doc import _preferences

        with _preferences(toggles={C.swDisplayAllSplineHandles: True}):  # with the user's option for them off, handles take nothing and do not say so
            q = [mm(c) for c in at] + [0.0] * (3 - len(at))
            handles = SW.cast_all(SW.cast(seg, "ISketchSpline").GetSplineHandles(), "ISplineHandle")
            h = min(handles, key=lambda x: math.dist([x.X, x.Y, x.Z], q)) if handles else None
            if h is None or math.dist([h.X, h.Y, h.Z], q) > 1e-5:
                raise SwError(f"{at} is not a fit point of that spline; use list_sketch for its points.")
            out.update(_tangent(sk, seg, h, q, float(angle), None if op.get("weight") is None else float(op["weight"])))
    elif kind == "picture":
        file, at, width = op.get("file"), _where(op, "at", False, [0, 0]), float(op.get("width") or 0)
        if not file or width <= 0:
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
        # all checked before the block is made, which cannot be taken back; a file that is there is not replaced unasked
        base = _where(op, "base", False, [0, 0])
        copies = [_where({"op": kind, "copies": p}, "copies", False, what="one such point for each copy: copies:[[x, y], ...]") for p in op.get("copies") or []]
        ang = math.radians(float(op.get("angle", 0)))
        target = app().path(str(op["save_as"]), suffixes=(".sldblk",), overwrite=bool(op.get("overwrite", False))) if op.get("save_as") else None
        _select_items(doc, sk, items)
        mu = SW.cast(SW.app.GetMathUtility(), "IMathUtility")
        defn = sm.MakeSketchBlockFromSelected(mu.CreatePoint(_doubles([mm(c) for c in base])))
        doc.ClearSelection2(True)
        if defn is None:
            raise SwError("SolidWorks could not make a block of those items.")
        defn = SW.cast(defn, "ISketchBlockDefinition")
        key = _block_key(doc, defn)
        _BLOCK_FILES.pop(key, None)  # of one that had this name before
        stays = lambda n: f" The items are a block now{' (' + key[1] + ')' if key[1] else ''}, with {n} of {len(copies)} copies placed; that stays in the sketch."  # noqa: E731
        # SolidWorks lays the block's own axes along one of its lines and counts the angle of an instance from those, but gives 0 for this first one
        own = SW.cast(SW.cast_all(defn.GetInstances(), "ISketchBlockInstance")[0].BlockToSketchTransform, "IMathTransform").ArrayData
        turned = math.atan2(own[1], own[0])
        for k, at in enumerate(copies):
            if sm.InsertSketchBlockInstance(defn, mu.CreatePoint(_doubles([mm(c) for c in at])), 1.0, ang + turned) is None:
                raise SwError(f"SolidWorks could not place a block instance at {at[:2]}.{stays(k)}")
        out["block"] = key[1] or None
        out["instances"] = defn.GetInstanceCount()
        if target is not None:
            if not defn.Save(str(target)) or not target.exists():
                raise SwError(f"SolidWorks could not save the block to {target}.{stays(len(copies))}")
            _BLOCK_FILES[key] = (*_stamp(target), *_drawn(defn))
            out["saved"] = str(target)
            if abs(turned) > 1e-7:
                out["note"] = f"SolidWorks saves a block along one of its own lines, not as it is turned here: insert_block needs angle={math.degrees(turned):.6f} to place it like this."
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
        held = _counts(sk)
        _placed(doc, sk, kind, _own_items(doc, sk, kind, items), copies,
                lambda: run(bool(copies), max(copies, 1), bool(op.get("keep_relations", False)), *c, *axis, angle),
                lambda p, k: _turned(p, c, axis, k * angle))
        out.update(_dropped(sk, held))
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
    elif kind == "mirror":
        out.update(_mirror(doc, sk, op, items))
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
        numbers, drawn = _numbers(sk), _signature(sk)
        held = Counter(_relation_key(r, numbers) for r in _relations(sk))
        _select_items(doc, sk, items)
        rm = SW.cast(sk.RelationManager, "ISketchRelationManager")
        before = rm.GetRelationsCount(C.swAll)
        was_over = sk.GetConstrainedStatus() in (4, 5, 6)
        on_points = all(re.match(r"\s*(pt[:@]|origin\s*$|vertex@|point:)", r, re.I) for r in items)
        doc.SketchAddConstraints(POINT_RELATIONS.get(rel, RELATIONS[rel]) if on_points else RELATIONS[rel])
        if rm.GetRelationsCount(C.swAll) == before:
            raise SwError(f"SolidWorks did not add the {rel} relation; check that the items suit it and that it does not exist already.")
        if not was_over and sk.GetConstrainedStatus() in (4, 5, 6):
            _refuse_relation(doc, sk, rel, numbers, held, drawn)
    elif kind == "dimension":
        out.update(_dimension(doc, sk, op, items, to_model))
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
        "{op:'delete', items} (items also 'rel:N' for a relation and 'dim:D1' for a dimension, from list_sketch(relations=true), and the sketch's own pictures and blocks by name), "
        "{op:'delete_relation', items, type} (relations by 'rel:N', or with type those of that type on the given segments and points), "
        "{op:'move', items, by:[dx, dy]}, {op:'copy', items, by, count}, "
        "{op:'rotate', items, center:[x, y], angle (deg, counterclockwise), copy, count} (in a 3D sketch about axis:[x, y, z], default Z; "
        "move and rotate drop relations that no longer hold and answer them as relations_removed), "
        "{op:'mirror', items, about:'seg@x,y' | 'x' | 'y'} (2D: adds the mirror image about a line or sketch axis, held by symmetric relations, so that a dimension on one side drives both), "
        "{op:'trim', at:[x, y]} (removes the piece of the segment under the point, up to the nearest intersections), "
        "{op:'extend', at:[x, y]} (extends the segment from its end nearest the point to the next segment), "
        "{op:'split', at:[x, y]} (splits an open segment at the point), "
        "{op:'pattern', items, count:[nx, ny], spacing:[dx, dy], angle} (linear sketch pattern) or "
        "{op:'pattern', items, center:[x, y], count, angle (total, default 360, counterclockwise)} (circular; count includes the items), "
        "{op:'offset', items (sketch segments or model edges/faces), distance (mm; the sign picks the side), both_sides, chain}, "
        "{op:'convert', refs:['edge@x,y,z' | 'face:N', ...]} (project model edges into the sketch), "
        "{op:'fillet', items:['pt@x,y'], radius}, {op:'chamfer', items:['pt@x,y'], distance}, "
        "{op:'block', items, base:[x, y], copies:[[x, y], ...], angle, save_as:'name.sldblk', overwrite} (make a sketch block and place copies "
        "with their base point at each point, rotated by angle; optionally save it as a block file, over an existing one only with overwrite:true), "
        "{op:'insert_block', file:'name.sldblk', at:[x, y], angle, scale, linked} (place a saved block; angle counts from the block's own axes, which SolidWorks lays along one of its lines; a document reads each file once), "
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
    """Edit the open sketch: delete, move, copy, rotate, mirror, trim, extend, split, pattern, offset, convert model edges, sketch fillets and
    chamfers, construction geometry, add and remove relations and driving dimensions (their names work with set_dimensions)."""
    doc = SW.active()
    sk = active_sketch(doc)
    done = []
    for i, op in enumerate(operations):
        try:
            _check_op(op, bool(sk.Is3D()))
        except Exception as err:  # noqa: BLE001
            raise SwError(f"operations[{i}] ({op.get('op')}): {_reason(err, 'modify_sketch')} None of the operations was applied.") from None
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
