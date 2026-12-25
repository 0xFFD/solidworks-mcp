"""drawing_check: what a checker would mark on a drawing sheet, found from what SolidWorks draws there."""

from __future__ import annotations

import functools
import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from . import geometry as g
from . import tools_drawing as td
from .com import SW, doc_kind, to_mm
from .errors import SwError
from .registry import READ_ONLY, tool

# ------------------------------------------------------------------------------------------ geometry on the sheet (metres)

Point = tuple[float, float]
Segment = tuple[Point, Point]
Box = tuple[Point, Point, Point, Point]  # corners of a rectangle in order round it; the text of a dimension can stand at any angle

SKIN = 0.0003  # what lies in each other by less than this (0.3 mm on paper) is not seen as touching


def upright(x0: float, y0: float, x1: float, y1: float) -> Box:
    return (x0, y0), (x1, y0), (x1, y1), (x0, y1)


def bounds(points: Iterable[Point]) -> tuple[float, float, float, float]:
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs), max(ys)


def centre(box: Box) -> Point:
    return (box[0][0] + box[2][0]) / 2, (box[0][1] + box[2][1]) / 2


def _directions(box: Box) -> list[Point]:
    """Unit vectors along the two sides of a box."""
    out = []
    for (ax, ay), (bx, by) in ((box[0], box[1]), (box[1], box[2])):
        n = math.hypot(bx - ax, by - ay)
        out.append(((bx - ax) / n, (by - ay) / n) if n else (0.0, 0.0))
    return out


def depth(a: Box, b: Box) -> float:
    """How much two boxes cover of each other, in the direction where that is least; negative or 0 when they are clear."""
    least = math.inf
    for ux, uy in _directions(a) + _directions(b):
        p, q = [x * ux + y * uy for x, y in a], [x * ux + y * uy for x, y in b]
        least = min(least, min(max(p), max(q)) - max(min(p), min(q)))
    return least


def inside(line: Segment, box: Box, skin: float = SKIN) -> float:
    """Length of a line within a box, of which `skin` is left out all round."""
    (x0, y0), (x1, y1) = line
    t0, t1 = 0.0, 1.0
    for ux, uy in _directions(box):
        c = [x * ux + y * uy for x, y in box]
        low, high = min(c) + skin, max(c) - skin
        start, run = x0 * ux + y0 * uy, (x1 - x0) * ux + (y1 - y0) * uy
        if low >= high or abs(run) < 1e-12 and not low < start < high:
            return 0.0
        if abs(run) >= 1e-12:
            a, b = sorted(((low - start) / run, (high - start) / run))
            t0, t1 = max(t0, a), min(t1, b)
    return max(0.0, t1 - t0) * math.hypot(x1 - x0, y1 - y0)


def crossing(a: Segment, b: Segment, end: float = SKIN) -> Point | None:
    """Where two lines cross; not where one only meets the other at its end, or runs over it by less than `end`."""
    (px, py), (qx, qy) = a
    (rx, ry), (sx, sy) = b
    ax, ay, bx, by = qx - px, qy - py, sx - rx, sy - ry
    la, lb, d = math.hypot(ax, ay), math.hypot(bx, by), ax * by - ay * bx
    if not la or not lb or abs(d) < 1e-6 * la * lb:  # parallel
        return None
    t, u = ((rx - px) * by - (ry - py) * bx) / d, ((rx - px) * ay - (ry - py) * ax) / d
    if min(t, 1 - t) * la <= end or min(u, 1 - u) * lb <= end:
        return None
    return px + t * ax, py + t * ay


# ------------------------------------------------------------------------------------------ what stands on the sheet

@dataclass
class Item:
    """An annotation, a note or a table as it is drawn on the sheet."""

    view: str  # "" for one of the sheet itself
    name: str  # as the problems call it
    boxes: list[Box]  # its texts, and a frame round them
    leaders: list[Segment] = field(default_factory=list)  # leaders and dimension lines, which no other one should cross
    thin: list[Segment] = field(default_factory=list)  # extension lines, centre lines and marks: they may cross lines, not texts

    def place(self) -> Point:
        return centre(self.boxes[0]) if self.boxes else (self.leaders or self.thin)[0][0]


def _near(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def clashes(items: list[Item], edges: dict[str, list[Segment]] | None = None) -> list[tuple[str, str, str, Point]]:
    """(kind, view, what, place) for texts on each other, lines through texts and leaders that cross, one for each pair of
    items; `edges` are the lines of the model in each view."""
    out: list[tuple[str, str, str, Point]] = []
    reach = [bounds([p for box in i.boxes for p in box] + [p for s in i.leaders + i.thin for p in s]) for i in items]

    def through(lines: list[Segment], text: Item) -> Point | None:
        for box in text.boxes:
            around = bounds(box)
            if any(_near(bounds(s), around) and inside(s, box) > SKIN for s in lines):
                return centre(box)
        return None

    for n, a in enumerate(items):
        for k in range(n):
            b = items[k]
            if not _near(reach[n], reach[k]):
                continue
            deep, at = max(((depth(p, q), centre(p)) for p in a.boxes for q in b.boxes), default=(0.0, (0.0, 0.0)))
            view = a.view or b.view
            if deep > SKIN:
                out.append(("text_overlap", view, f"{b.name} and {a.name} lie on each other by {to_mm(deep):.1f} mm", at))
            elif (at := through(a.leaders + a.thin, b)) or (at := through(b.leaders + b.thin, a)):
                line, text = (a, b) if through(a.leaders + a.thin, b) else (b, a)
                out.append(("line_through_text", view, f"a line of {line.name} runs through {text.name}", at))
            elif (at := next((p for s in a.leaders for t in b.leaders if (p := crossing(s, t))), None)):
                out.append(("leader_crossing", view, f"the leaders or dimension lines of {b.name} and {a.name} cross", at))
    for a in items:
        for view, lines in (edges or {}).items():
            if a.boxes and (at := through(lines, a)):
                out.append(("line_through_text", view, f"an edge of the part runs through {a.name}", at))
                break
    return out


# ------------------------------------------------------------------------------------------ reading the sheet

_KINDS = {"swNote": "note", "swDatumTag": "datum symbol", "swDatumTargetSym": "datum target", "swGTol": "feature control frame", "swSFSymbol": "surface finish symbol",
          "swWeldSymbol": "weld symbol", "swCenterMarkSym": "centre mark", "swCenterLine": "centreline", "swDowelSym": "dowel symbol", "swBlock": "block"}
_PIECE = re.compile(r"<[^>]*>")


@functools.lru_cache(maxsize=2048)
def _text_width(font: str, text: str) -> float:
    """Width of a line of text as a multiple of its height, from Windows' measures of the font; SolidWorks tells the place and the
    height of a dimension's text, but not its width."""
    import win32gui

    dc = win32gui.CreateCompatibleDC(0)
    try:
        look = win32gui.LOGFONT()
        look.lfHeight, look.lfFaceName = -1000, font
        made = win32gui.CreateFontIndirect(look)
        was = win32gui.SelectObject(dc, made)
        width = win32gui.GetTextExtentPoint32(dc, text)[0] / 1000
        win32gui.SelectObject(dc, was)
        win32gui.DeleteObject(made)
        return width
    finally:
        win32gui.DeleteDC(dc)


def text_box(text: str, at: Point, height: float, angle: float, position: int, width: float) -> Box:
    """The box of a line of text `width` long that hangs with `position` (swTextPosition_e) at a point."""
    left = {0: 0.0, 1: 0.0, 3: -1.0, 4: -1.0}.get(position, -0.5) * width
    low = {1: 0.0, 4: 0.0, 2: -0.5}.get(position, -1.0) * height
    cos, sin = math.cos(angle), math.sin(angle)
    corners = ((left, low), (left + width, low), (left + width, low + height), (left, low + height))
    a, b, c, d = ((at[0] + x * cos - y * sin, at[1] + x * sin + y * cos) for x, y in corners)
    return a, b, c, d


def _lines(data: Any) -> list[Segment]:
    rows = (list(data.GetLineAtIndex3(i)) for i in range(data.GetLineCount()))
    return [((r[4], r[5]), (r[7], r[8])) for r in rows]


def _texts(data: Any) -> list[Box]:
    out = []
    for i in range(data.GetTextCount()):
        text = _PIECE.sub("#", data.GetTextAtIndex(i) or "").strip()  # a <SYMBOL> tag draws one glyph
        if text:
            height, at = data.GetTextHeightAtIndex(i), list(data.GetTextPositionAtIndex(i))
            out.append(text_box(text, (at[0], at[1]), height, data.GetTextAngleAtIndex(i), data.GetTextRefPositionAtIndex(i), height * _text_width(data.GetTextFontAtIndex(i) or "", text)))
    return out


def on_arrow(line: Segment, tip: Point, direction: Point) -> bool:
    """Whether a line runs through the tip of an arrow along it: the dimension line, and not the extension line it ends at."""
    (x0, y0), (x1, y1) = line
    length, reach = math.hypot(x1 - x0, y1 - y0), math.hypot(*direction)
    if not length or not reach:
        return False
    ux, uy = (x1 - x0) / length, (y1 - y0) / length
    aside = abs((tip[0] - x0) * uy - (tip[1] - y0) * ux)
    return aside < 2e-4 and abs(ux * direction[1] - uy * direction[0]) < 0.05 * reach


def _dimension(view: str, name: str, dd: Any, data: Any) -> Item:
    C, lines = SW.C, _lines(data)
    if dd.GetType() in (C.swOrdinateDimension, C.swHorOrdinateDimension, C.swVertOrdinateDimension):
        return Item(view, name, _texts(data), thin=lines)
    if dd.IsHoleCallout() or dd.GetType() in (C.swDiameterDimension, C.swRadialDimension):
        return Item(view, name, _texts(data), lines)
    heads = [list(data.GetArrowHeadAtIndex2(i)) for i in range(data.GetArrowHeadCount())]
    leaders = [s for s in lines if any(on_arrow(s, (h[0], h[1]), (h[3], h[4])) for h in heads)]
    return Item(view, name, _texts(data), leaders, [s for s in lines if s not in leaders])


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= 40 else text[:37] + "..."


def _item(view: str, a: Any, dimensions: dict[str, str]) -> Item | None:
    """What a view's annotation draws; `dimensions` are the names of the view's dimensions by the names of their annotations."""
    C, kind = SW.C, a.GetType()
    data = SW.cast(a.GetDisplayData(), "IDisplayData")
    word = next((w for n, w in _KINDS.items() if getattr(C, n) == kind), None)
    if kind == C.swDisplayDimension and data is not None:
        dd = SW.cast(a.GetSpecificAnnotation(), "IDisplayDimension")
        return _dimension(view, f"{dimensions.get(a.GetName(), a.GetName())} '{_short(td._shown_text(a))}'", dd, data)
    if kind == C.swNote:
        return _note(view, SW.cast(a.GetSpecificAnnotation(), "INote"), a, data)
    if word is None or data is None:
        return None
    box = td._annotation_box(a)
    if box is None:
        return Item(view, f"a {word}", [], thin=_lines(data))
    frame = upright(*box)
    out = [s for s in _lines(data) if not all(box[0] - SKIN <= x <= box[2] + SKIN and box[1] - SKIN <= y <= box[3] + SKIN for x, y in s)]
    return Item(view, f"{word} '{_short(td._shown_text(a))}'", [frame], out)


def _note(view: str, note: Any, a: Any, data: Any = None) -> Item | None:
    e = list(note.GetExtent() or [])
    text = note.GetText() or ""
    if len(e) < 6 or not text.strip():
        return None
    box = min(e[0], e[3]), min(e[1], e[4]), max(e[0], e[3]), max(e[1], e[4])
    points = [list(a.GetLeaderPointsAtIndex(i) or []) for i in range(a.GetLeaderCount())]
    leaders = [((p[k], p[k + 1]), (p[k + 3], p[k + 4])) for p in points for k in range(0, len(p) - 5, 3)]
    return Item(view, f"note '{_short(text)}'", [upright(*box)], leaders)


def _edges(view: Any) -> list[Segment]:
    """The visible edges of the model as drawn in a view, without hatching."""
    data, out, i = list(view.GetPolylines7(1, None)[1] or []), [], 0
    while i + 1 < len(data):  # type, size of its geometry, that geometry, six numbers of colour, style and layer, points
        i += 2 + int(data[i + 1]) + 6
        n = int(data[i])
        points = [(data[i + 1 + 3 * k], data[i + 2 + 3 * k]) for k in range(n)]
        out += zip(points, points[1:])
        i += 1 + 3 * n
    return out


# ------------------------------------------------------------------------------------------ the checks

_LINK = re.compile(r'\$PRP(?:SHEET|VIEW|SMODEL|WLD)?:"([^"]*)"')
_MOVE = "view_dimensions(view='{view}', arrange=true), or move={{name: [x, y]}} for one"
_LIMITS = ("Only the layout is checked, with texts measured from their font (to about 5 %): not whether the part is completely or correctly dimensioned, "
           "nor section arrows, break lines and pictures of the sheet format.")


def empty_fields(text: str, linked: str) -> list[str]:
    """Names of the properties a note is linked to, when none of them gives any text."""
    names = _LINK.findall(linked)
    bare = _LINK.sub("", linked)
    return names if names and "".join(text.split()) == "".join(bare.split()) else []


def scale_shown(scale: float, texts: Iterable[str]) -> bool:
    """Whether one of the texts gives the scale ('SCALE 2 : 1')."""
    found = (m.groups() for t in texts for m in re.finditer(r"(\d+(?:[.,]\d+)?)\s*:\s*(\d+(?:[.,]\d+)?)", t))
    ratios = [(float(a.replace(",", ".")), float(b.replace(",", "."))) for a, b in found]
    return any(b and abs(a / b - scale) < 1e-3 * scale for a, b in ratios)


def _border(drw: Any) -> tuple[float, float, float, float]:
    """Inside of the sheet format's border; the edge of the sheet on the sides where none is known."""
    w, h = td._sheet_size(drw)
    default = 0.012, 0.012, w - 0.012, h - 0.012
    return tuple(edge if abs(a - d) < 1e-9 else a for a, d, edge in zip(td._drawing_area(drw), default, (0.0, 0.0, w, h)))


class _Sheet:
    """The active sheet as the checks see it: its views and what stands on it, read once."""

    def __init__(self, drw: Any):
        self.drw = drw
        self.name = SW.cast(drw.GetCurrentSheet(), "ISheet").GetName()
        first = SW.cast(drw.GetFirstView(), "IView")
        self.views = [td._view(drw, row["name"]) for row in td._views(drw)]
        self.annotations = {v.Name: [a for a in SW.cast_all(v.GetAnnotations() or [], "IAnnotation") if a.Visible != SW.C.swAnnotationHidden] for v in self.views}
        self.items: list[Item] = []
        for v in self.views:
            names = {SW.cast(dd.GetAnnotation(), "IAnnotation").GetName(): n for n, dd, _ in td._view_dims(v)}
            self.items += [i for a in self.annotations[v.Name] if (i := _item(v.Name, a, names)) is not None]
        self.format_notes, own = [], []
        for n in SW.cast_all(first.GetNotes() or [], "INote"):
            a = SW.cast(n.GetAnnotation(), "IAnnotation")
            if a.OwnerType == SW.C.swAnnotationOwner_DrawingTemplate:
                self.format_notes.append(n)
            elif a.Visible != SW.C.swAnnotationHidden and (item := _note("", n, a)) is not None:
                own.append(item)
        for t in SW.cast_all(first.GetTableAnnotations() or [], "ITableAnnotation"):
            if (box := td._table_box(t)) is not None:
                own.append(Item("", f"the table '{_short(t.Text2(0, 0, True) or t.Title or '')}'", [upright(*box)]))
        self.items += own

    def problem(self, kind: str, view: str, what: str, at: Point | None, fix: str) -> dict:
        out: dict[str, Any] = {"kind": kind, "sheet": self.name}
        if view:
            out["view"] = view
        out["what"] = what
        if at is not None:
            out["at"] = [round(to_mm(c), 1) for c in at]
        return {**out, "fix": fix}


def _dangling(s: _Sheet) -> list[dict]:
    out = []
    for view, found in s.annotations.items():
        names = {SW.cast(dd.GetAnnotation(), "IAnnotation").GetName(): n for n, dd, _ in td._view_dims(td._view(s.drw, view))}
        for a in found:
            if a.IsDangling():
                item = _item(view, a, names)
                out.append(s.problem("dangling", view, f"{item.name if item else a.GetName()} has lost what it was attached to", item.place() if item else None,
                                     "bring the feature back in the model (feature_action unsuppress, or undo), or delete the annotation in SolidWorks"))
    return out


def _clashes(s: _Sheet) -> list[dict]:
    fixes = {"text_overlap": _MOVE, "line_through_text": _MOVE, "leader_crossing": _MOVE}
    return [s.problem(kind, view, what, at, fixes[kind].format(view=view) if view else "move or delete it in SolidWorks, or add it again elsewhere")
            for kind, view, what, at in clashes(s.items, {v.Name: _edges(v) for v in s.views})]


def _outside(s: _Sheet) -> list[dict]:
    x0, y0, x1, y1 = _border(s.drw)
    out = []

    def check(box: tuple, view: str, name: str, fix: str) -> None:
        past = max(x0 - box[0], y0 - box[1], box[2] - x1, box[3] - y1)
        if past > SKIN:
            out.append(s.problem("outside_area", view, f"{name} reaches {to_mm(past):.1f} mm past the border or the edge of the sheet",
                                 ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2), fix))

    for v in s.views:
        lines = _edges(v)
        check(bounds([p for line in lines for p in line]) if lines else td._outline(v), v.Name, v.Name, f"edit_view(view='{v.Name}', position=[x, y]), a smaller scale or a larger sheet")
    for item in s.items:
        if item.boxes:
            check(bounds([p for box in item.boxes for p in box]), item.view, item.name, _MOVE.format(view=item.view) if item.view else "give it another position")
    return out


def _views(s: _Sheet) -> list[dict]:
    """Views on each other, on a table or on the title block; sections and details without their letter, scales that differ from
    the sheet's without saying so, and views of files that are gone."""
    out = []
    boxes = {}
    for v in s.views:
        lines = _edges(v)
        boxes[v.Name] = upright(*(bounds([p for line in lines for p in line]) if lines else td._outline(v)))
    fixed = [(name, upright(*b)) for name, b in td._fixed_things(s.drw) if name != "a note"]
    names = list(boxes)
    for i, name in enumerate(names):
        for other, box in [(n, boxes[n]) for n in names[:i]] + fixed:
            if (deep := depth(boxes[name], box)) > SKIN:
                out.append(s.problem("views_overlap", name, f"{name} and {other} cover each other by {to_mm(deep):.1f} mm", centre(boxes[name]),
                                     f"edit_view(view='{name}', position=[x, y]), a smaller scale or a larger sheet"))
    p = list(SW.cast(s.drw.GetCurrentSheet(), "ISheet").GetProperties2())
    for v in s.views:
        notes = [SW.cast(a.GetSpecificAnnotation(), "INote").GetText() or "" for a in s.annotations[v.Name] if a.GetType() == SW.C.swNote]
        middle = centre(boxes[v.Name])
        if v.Type in (SW.C.swDrawingSectionView, SW.C.swDrawingDetailView):
            letter = td._label(v)
            if not letter or not any(re.search(rf"(?<!\w){re.escape(letter)}(?!\w)", t) for t in notes):
                out.append(s.problem("label_missing", v.Name, f"{v.Name} has no text that names it" + (f" ({letter})" if letter else ""), middle, "make the view again (edit_view delete, then section_view or detail_view)"))
        if abs(v.ScaleDecimal - p[2] / p[3]) > 1e-6 * v.ScaleDecimal and not scale_shown(v.ScaleDecimal, notes):
            shown = f"{v.ScaleDecimal:g}:1" if v.ScaleDecimal >= 1 else f"1:{1 / v.ScaleDecimal:g}"
            out.append(s.problem("scale_not_shown", v.Name, f"{v.Name} is drawn at {shown} on a sheet of {p[2]:g}:{p[3]:g}, and no text says so", middle,
                                 f"add_note(text='SCALE {shown}', position=[x, y]) under it, or edit_view(view='{v.Name}', scale='sheet')"))
        if v.ReferencedDocument is None and (path := v.GetReferencedModelName() or "") and not Path(path).exists():
            out.append(s.problem("model_missing", v.Name, f"{v.Name} shows {path}, which is not there", middle, "put the file back, or make the view again from the right one"))
    return out


def _title_fields(s: _Sheet) -> list[dict]:
    empty: dict[str, None] = {}
    for n in s.format_notes:
        empty |= dict.fromkeys(empty_fields(n.GetText() or "", n.PropertyLinkedText or ""))
    if not empty:
        return []
    block = td._title_block(s.drw)
    return [s.problem("empty_title_field", "", f"nothing is filled in for {', '.join(empty)}", centre(upright(*block)) if block else None,
                      f"custom_properties(set={{'{next(iter(empty))}': ...}}) on the model, or on the drawing for a field linked to its own properties")]


_CHECKS: list[tuple[str, Callable[[_Sheet], list[dict]]]] = [
    ("dangling annotations", _dangling), ("texts and leaders on each other", _clashes), ("what runs past the border", _outside), ("views, their labels and scales", _views),
    ("title block fields", _title_fields)]


def _marked_dimensions(model: Any) -> dict[str, str]:
    """Full names of a part's dimensions that are marked for the drawing, with their features; without those of suppressed features."""
    out: dict[str, str] = {}
    for f in g.iter_features(model):
        if f.IsSuppressed():
            continue
        dd = f.GetFirstDisplayDimension()
        while dd is not None:
            d = SW.cast(dd, "IDisplayDimension")
            if d.MarkedForDrawing and (dim := SW.cast(d.GetDimension2(0), "IDimension")) is not None:
                out.setdefault(dim.FullName, f.Name)
            dd = f.GetNextDisplayDimension(dd)
    return out


def _model_dimensions(drw: Any, wanted: list[str]) -> tuple[list[dict], list[str]]:
    """Dimensions of the parts drawn that are marked for the drawing and on none of its sheets, or on them more than once."""
    shown: dict[tuple[str, str], list[tuple[str, str]]] = {}  # (full name, configuration): where
    models: dict[str, Any] = {}
    not_checked: list[str] = []
    for row in drw.GetViews() or []:
        first, *views = SW.cast_all(row, "IView")
        for v in views:
            for _, dd, dim in td._view_dims(v):
                if SW.cast(dd.GetAnnotation(), "IAnnotation").Visible != SW.C.swAnnotationHidden:
                    shown.setdefault((dim.FullName, v.ReferencedConfiguration or ""), []).append((first.Name, v.Name))
            if first.Name in wanted and v.ReferencedDocument is not None:
                models.setdefault(v.GetReferencedModelName(), SW.cast(v.ReferencedDocument, "IModelDoc2"))
    out = []
    for (name, _), places in shown.items():
        if len(places) > 1 and any(sheet in wanted for sheet, _ in places):
            out.append({"kind": "duplicate_dimension", "sheet": places[0][0], "view": places[0][1], "what": f"{name} is shown {len(places)} times: in {', '.join(v for _, v in places)}",
                        "fix": "delete all but one in SolidWorks"})
    names = {name for name, _ in shown}
    for path, model in models.items():
        if doc_kind(model) != "part":
            not_checked.append(f"dimensions of {Path(path).name}: only those of parts are compared with the drawing")
            continue
        if missing := [n for n in _marked_dimensions(model) if n not in names]:
            out.append({"kind": "missing_dimension", "sheet": wanted[0], "what": f"{len(missing)} dimensions of {Path(path).name} that are marked for the drawing are on none of its sheets: {', '.join(missing[:12])}"
                        + (", ..." if len(missing) > 12 else ""), "fix": "drawing_dimension(view=..., refs=[...]) between the same edges, or create_drawing(annotations=true)"})
    return out, not_checked


@tool(READ_ONLY)
def drawing_check(
    sheet: Annotated[str, Field(description="'active', the name of a sheet, or 'all'.")] = "active",
) -> dict:
    """What a checker would mark on the drawing: annotations that lost their feature, texts on each other or run through by a
    line, leaders that cross, anything past the border, views on each other or without label or scale, model dimensions
    missing or shown twice, empty title block fields. Each problem says where it is and what mends it. Run it before a
    drawing is issued; it changes nothing."""
    doc = SW.active("drawing")
    drw = SW.drawing(doc)
    names = list(drw.GetSheetNames() or [])
    now = SW.cast(drw.GetCurrentSheet(), "ISheet").GetName()
    by_name = {n.lower(): n for n in names}
    wanted = [by_name[sheet.lower()]] if sheet.lower() in by_name else names if sheet.lower() == "all" else [now] if sheet.lower() == "active" else []
    if not wanted:
        raise SwError(f"No sheet named '{sheet}'. Sheets: {', '.join(names)}.")
    problems: list[dict] = []
    not_checked: list[str] = []
    counts = {"views": 0, "dimensions": 0, "annotations": 0}
    try:
        for name in wanted:
            if name != SW.cast(drw.GetCurrentSheet(), "ISheet").GetName() and not drw.ActivateSheet(name):
                not_checked.append(f"sheet {name}: SolidWorks did not show it")
                continue
            s = _Sheet(drw)
            counts["views"] += len(s.views)
            counts["dimensions"] += sum(len(td._view_dims(v)) for v in s.views)
            counts["annotations"] += len(s.items)
            for what, check in _CHECKS:
                try:
                    problems += check(s)
                except Exception as e:  # said, and never taken for a sheet without problems
                    not_checked.append(f"{what} on {name}: {e}")
    finally:
        if SW.cast(drw.GetCurrentSheet(), "ISheet").GetName() != now:
            drw.ActivateSheet(now)
    try:
        more, left_out = _model_dimensions(drw, wanted)
        problems += more
        not_checked += left_out
    except Exception as e:
        not_checked.append(f"dimensions of the model that are missing or shown twice: {e}")
    return {"sheets": wanted, "ok": not problems and not not_checked, "problems": problems, "checked": counts, "not_checked": not_checked, "note": _LIMITS}
