"""drawing_check: what a checker would mark on a drawing sheet, found from what SolidWorks draws there."""

from __future__ import annotations

import contextlib
import functools
import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from . import callout, shapes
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


def shared(a: Segment, b: Segment) -> Point | None:
    """The middle of the length over which two lines run on top of each other; not where they only touch, end to end."""
    (px, py), (qx, qy) = a
    length = math.hypot(qx - px, qy - py)
    if not length:
        return None
    ux, uy = (qx - px) / length, (qy - py) / length
    if any(abs((x - px) * uy - (y - py) * ux) > SKIN for x, y in b):
        return None
    low, high = sorted((x - px) * ux + (y - py) * uy for x, y in b)
    low, high = max(low, 0.0), min(high, length)
    return (px + ux * (low + high) / 2, py + uy * (low + high) / 2) if high - low > SKIN else None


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
    kind: str = ""  # "dimension", "label" (a frame, datum symbol or balloon) or "note", which the tools can move; "" for what they cannot
    row: Segment | None = None  # what a linear dimension takes up of its row

    @property
    def drawn(self) -> bool:
        """Whether it has a text or a line; a symbol can consist of arcs alone, or be cropped away."""
        return bool(self.boxes or self.leaders or self.thin)

    def place(self) -> Point:
        return centre(self.boxes[0]) if self.boxes else (self.leaders or self.thin)[0][0]

    def text(self) -> tuple[float, float, float, float]:
        """The upright box round its texts."""
        return bounds([p for box in self.boxes for p in box])

    @functools.cached_property
    def reach(self) -> tuple[float, float, float, float]:
        """The upright box round all it draws."""
        return bounds([p for box in self.boxes for p in box] + [p for s in self.leaders + self.thin for p in s])


def _near(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def through(lines: Iterable[Segment], text: Item) -> Point | None:
    """Where one of the lines runs through a text of an item."""
    for box in text.boxes:
        around = bounds(box)
        if any(_near(bounds(s), around) and inside(s, box) > SKIN for s in lines):
            return centre(box)
    return None


def clashes(items: list[Item], edges: dict[str, list[Segment]] | None = None, printed: Iterable[Item] = ()) -> list[tuple[str, str, str, Point, list[Item]]]:
    """(kind, view, what, place, items) for texts on each other, lines through texts and leaders that cross, one for each pair
    of items; `edges` are the lines of the model in each view, and `printed` the texts of the sheet format, which are not
    compared with each other."""
    out: list[tuple[str, str, str, Point, list[Item]]] = []
    for n, a in enumerate(items):
        for b in [*items[:n], *printed]:
            if not _near(a.reach, b.reach):
                continue
            deep, at = max(((depth(p, q), centre(p)) for p in a.boxes for q in b.boxes), default=(0.0, (0.0, 0.0)))
            view = a.view or b.view
            if deep > SKIN:
                out.append(("text_overlap", view, f"{b.name} and {a.name} lie on each other by {to_mm(deep):.1f} mm", at, [b, a]))
            elif (at := through(a.leaders + a.thin, b)) or (at := through(b.leaders + b.thin, a)):
                line, text = (a, b) if through(a.leaders + a.thin, b) else (b, a)
                out.append(("line_through_text", view, f"a line of {line.name} runs through {text.name}", at, [b, a]))
            elif (at := next((p for s in a.leaders for t in b.leaders if (p := crossing(s, t))), None)):
                out.append(("leader_crossing", view, f"the leaders or dimension lines of {b.name} and {a.name} cross", at, [b, a]))
            elif a.row and b.row and (at := shared(a.row, b.row)):
                out.append(("leader_crossing", view, f"the dimension lines of {b.name} and {a.name} run on top of each other", at, [b, a]))
    for a in items:
        for view, lines in (edges or {}).items():
            if a.boxes and (at := through(lines, a)):
                out.append(("line_through_text", view, f"an edge of the part runs through {a.name}", at, [a]))
                break
    return out


def meets(item: Item, other: Item) -> bool:
    """Whether the leader of an item crosses that of another one, or runs through its text."""
    return _near(item.reach, other.reach) and (through(item.leaders + item.thin, other) is not None or any(crossing(s, t) for s in item.leaders for t in other.leaders))


def burden(item: Item, others: Iterable[Item]) -> int:
    """How badly an item stands among others: 2 when a text or a line lies on its text, 1 when its leader crosses another one or
    runs through a text, 0 when it is clear."""
    worst = 0
    for o in others:
        if not _near(item.reach, o.reach):
            continue
        if any(depth(p, q) > SKIN for p in item.boxes for q in o.boxes) or through(o.leaders + o.thin, item):
            return 2
        if meets(item, o):
            worst = 1
    return worst


# ------------------------------------------------------------------------------------------ reading the sheet

_KINDS = {"swNote": "note", "swDatumTag": "datum symbol", "swDatumTargetSym": "datum target", "swGTol": "feature control frame", "swSFSymbol": "surface finish symbol",
          "swWeldSymbol": "weld symbol", "swCenterMarkSym": "centre mark", "swCenterLine": "centreline", "swDowelSym": "dowel symbol", "swBlock": "block"}
_PIECE = re.compile(r"<[^>]*>")


@functools.lru_cache(maxsize=2048)
def _text_width(font: str, text: str) -> float:
    """Width of a line of text as a multiple of the size of its font, from Windows' measures of it; SolidWorks tells the place and
    the height of a dimension's text, but not its width."""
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


_FONT_SIZE = 4 / 3  # of the height SolidWorks gives a text: a font of 12 points, 4.23 mm, is 3.175 mm high there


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


def _circles(data: Any) -> list[Segment]:
    """Two opposite corners round every arc drawn, the frame of a round balloon. INote.GetBalloonInfo still tells its old place
    after the balloon was moved."""
    rows = (list(data.GetArcAtIndex2(i)) for i in range(data.GetArcCount()))  # from 4 on: its start, its end and its centre
    return [((r[10] - size, r[11] - size), (r[10] + size, r[11] + size)) for r in rows for size in [math.hypot(r[4] - r[10], r[5] - r[11])]]


def _texts(data: Any) -> list[Box]:
    out = []
    for i in range(data.GetTextCount()):
        text = _PIECE.sub("#", data.GetTextAtIndex(i) or "").strip()  # a <SYMBOL> tag draws one glyph
        if text:
            height, at = data.GetTextHeightAtIndex(i) * _FONT_SIZE, list(data.GetTextPositionAtIndex(i))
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


def row_of(tips: list[Point], texts: list[Box]) -> Segment | None:
    """From one arrow of a linear dimension to the other, and on to the middle of a text beside them. The tail of an arrow that
    stands outside is left out: it lies on the next dimension of a chain."""
    if len(tips) != 2 or not (length := math.dist(*tips)):
        return None
    (x, y), (ex, ey) = tips
    ux, uy = (ex - x) / length, (ey - y) / length
    along = [0.0, length]
    for box in texts:
        cx, cy = centre(box)
        if abs((cx - x) * uy - (cy - y) * ux) <= math.dist(box[0], box[3]):  # on the line or right above it, not moved away on a leader of its own
            along.append((cx - x) * ux + (cy - y) * uy)
    return (x + min(along) * ux, y + min(along) * uy), (x + max(along) * ux, y + max(along) * uy)


def _dimension(view: str, name: str, dd: Any, data: Any) -> Item:
    C, lines, texts = SW.C, _lines(data), _texts(data)
    if dd.GetType() in (C.swOrdinateDimension, C.swHorOrdinateDimension, C.swVertOrdinateDimension):
        return Item(view, name, texts, thin=lines, kind="dimension")
    if dd.IsHoleCallout() or dd.GetType() in (C.swDiameterDimension, C.swRadialDimension):
        return Item(view, name, texts, lines, kind="dimension")
    heads = [list(data.GetArrowHeadAtIndex2(i)) for i in range(data.GetArrowHeadCount())]
    leaders = [s for s in lines if any(on_arrow(s, (h[0], h[1]), (h[3], h[4])) for h in heads)]
    linear = dd.GetType() in (C.swLinearDimension, C.swHorLinearDimension, C.swVertLinearDimension, C.swDiametricLinearDimension)
    row = row_of([(h[0], h[1]) for h in heads], texts) if linear else None
    return Item(view, name, texts, leaders, [s for s in lines if s not in leaders], "dimension", row)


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
        return _note(view, SW.cast(a.GetSpecificAnnotation(), "INote"), a)
    if word is None or data is None:
        return None
    box = td._annotation_box(a)
    if box is None:
        return Item(view, f"a {word}", [], thin=_lines(data))
    frame = upright(*box)
    out = [s for s in _lines(data) if not all(box[0] - SKIN <= x <= box[2] + SKIN and box[1] - SKIN <= y <= box[3] + SKIN for x, y in s)]
    return Item(view, f"{word} '{_short(td._shown_text(a)) or a.GetName()}'", [frame], out, kind="label" if kind in (C.swGTol, C.swDatumTag) else "")


def note_box(note: Any, a: Any) -> tuple[float, float, float, float] | None:
    """The box round the texts of a note, and round its balloon or flag. SolidWorks' own measure of one with a leader reaches
    down to what the leader points at."""
    legs = td._leader_lines(a)
    data = SW.cast(a.GetDisplayData(), "IDisplayData") if legs else None
    if data is not None and (points := [p for box in _texts(data) for p in box]):
        frame = [p for line in _lines(data) if not any(all(shapes.dist_to_line(p, *leg) < 6e-4 for p in line) for leg in legs) for p in line]
        return bounds(points + frame + [p for ball in _circles(data) for p in ball])
    e = list(note.GetExtent() or [])
    return (min(e[0], e[3]), min(e[1], e[4]), max(e[0], e[3]), max(e[1], e[4])) if len(e) > 5 else None


def _note(view: str, note: Any, a: Any) -> Item | None:
    text = note.GetText() or ""
    if not text.strip() or (box := note_box(note, a)) is None:
        return None
    return Item(view, f"note '{_short(text)}'", [upright(*box)], td._leader_lines(a), kind="label" if note.GetBalloonStyle() != SW.C.swBS_None else "note")


def _edges(view: Any) -> list[Segment]:
    """The visible edges of the model on the sheet (metres) as drawn in a view, without hatching. SolidWorks gives them at the
    size of the model, round the view's position."""
    data, out, i = list(view.GetPolylines7(1, None)[1] or []), [], 0
    (x, y), size = list(view.Position)[:2], view.ScaleDecimal
    while i + 1 < len(data):  # type, size of its geometry, that geometry, six numbers of colour, style and layer, points
        i += 2 + int(data[i + 1]) + 6
        n = int(data[i])
        points = [(x + size * data[i + 1 + 3 * k], y + size * data[i + 2 + 3 * k]) for k in range(n)]
        out += zip(points, points[1:])
        i += 1 + 3 * n
    return out


def _drawn(view: Any) -> tuple[tuple[float, float, float, float], list[Segment] | None]:
    """The box round the model as drawn in a view, and its visible edges there. Edges that reach out of the view's outline, as
    those of a whole part in a broken view would, are not where they are drawn: None, and the box is the outline without the
    air SolidWorks leaves round the model. That is the same on all sides, and seen in the direction in which nothing is cut out."""
    lines, o = _edges(view), td._outline(view)
    if not lines:
        return o, lines
    b = bounds([p for line in lines for p in line])
    if b[0] >= o[0] - SKIN and b[1] >= o[1] - SKIN and b[2] <= o[2] + SKIN and b[3] <= o[3] + SKIN:
        return b, lines
    air = max(0.0, *((o[i + 2] - o[i] - b[i + 2] + b[i]) / 2 for i in (0, 1)))
    return (o[0] + air, o[1] + air, o[2] - air, o[3] - air), None


def drawn_box(view: Any) -> tuple[float, float, float, float]:
    """The box round the model as drawn in a view; IView.GetOutline leaves some air round it."""
    return _drawn(view)[0]


# ------------------------------------------------------------------------------------------ the checks

_LINK = re.compile(r'\$PRP(?:SHEET|VIEW|SMODEL|WLD)?:"([^"]*)"')
_LIMITS = ("Only the layout is checked, with texts measured from their font (to about 5 %): not whether the part is completely or correctly dimensioned, "
           "nor section arrows, break lines, and the lines and pictures of the sheet format.")


def _mend(items: Iterable[Item], outside: bool = False) -> str:
    """What moves one of the items out of the way (or back onto the sheet): view_dimensions knows dimensions by name, and its
    arrange moves frames, datum symbols and balloons too, and a note only when it is outside. For the rest there is no tool."""
    for i in items:
        if i.kind == "dimension":
            return f"view_dimensions(view='{i.view}', arrange=true), or move={{name: [x, y]}} for one"
    for i in items:
        if i.view and (i.kind == "label" or outside and i.kind == "note"):
            return f"view_dimensions(view='{i.view}', arrange=true), or move it in SolidWorks"
    return "move it in SolidWorks, or delete it there and add it again with another position=[x, y]"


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
        self.pictures = {v.Name: td._picture_of(v, self.views) for v in self.views}  # an alternate position is drawn over the view it belongs to
        self.annotations = {v.Name: [a for a in SW.cast_all(v.GetAnnotations() or [], "IAnnotation") if a.Visible != SW.C.swAnnotationHidden] for v in self.views}
        self.items: list[Item] = []  # without those that draw nothing the checks can measure
        self.notes: list[tuple[str, tuple[float, float, float, float]]] = []  # of the sheet itself: full text, box
        self.printed: list[Item] = []  # texts of the sheet format
        for v in self.views:
            names = {SW.cast(dd.GetAnnotation(), "IAnnotation").GetName(): n for n, dd, _ in td._view_dims(v)}
            self.items += [i for a in self.annotations[v.Name] if (i := _item(v.Name, a, names)) is not None and i.drawn]
        self.format_notes, own = [], []
        for n in SW.cast_all(first.GetNotes() or [], "INote"):
            a = SW.cast(n.GetAnnotation(), "IAnnotation")
            of_format = a.OwnerType == SW.C.swAnnotationOwner_DrawingTemplate
            if of_format:
                self.format_notes.append(n)
            if a.Visible == SW.C.swAnnotationHidden or (item := _note("", n, a)) is None:
                continue
            if of_format:
                item.name = f"'{_short(n.GetText())}' of the sheet format"
                self.printed.append(item)
            else:
                own.append(item)
                self.notes.append((n.GetText(), item.text()))
        for t in SW.cast_all(first.GetTableAnnotations() or [], "ITableAnnotation"):
            if (box := td._table_box(t)) is not None:
                own.append(Item("", f"the table '{_short(t.Text2(0, 0, True) or t.Title or '')}'", [upright(*box)]))
        self.items += own

    @functools.cached_property
    def drawn(self) -> dict[str, tuple[tuple[float, float, float, float], list[Segment] | None]]:
        return {v.Name: _drawn(v) for v in self.views}

    @functools.cached_property
    def edges(self) -> dict[str, list[Segment]]:
        """The edges of the model in each view, without the views whose edges are not told as they are drawn."""
        return {name: lines for name, (_, lines) in self.drawn.items() if lines is not None}

    @functools.cached_property
    def boxes(self) -> dict[str, tuple[float, float, float, float]]:
        """The box round the model in each view, or the view's outline when it draws none."""
        return {name: box for name, (box, _) in self.drawn.items()}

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
                at = item.place() if item is not None and item.drawn else tuple(list(a.GetPosition() or [])[:2]) or None
                out.append(s.problem("dangling", view, f"{item.name if item else a.GetName()} has lost what it was attached to", at,
                                     "bring the feature back in the model (feature_action unsuppress, or undo), or delete the annotation in SolidWorks"))
    return out


def _clashes(s: _Sheet) -> list[dict]:
    return [s.problem(kind, view, what, at, _mend(items)) for kind, view, what, at, items in clashes(s.items, s.edges, s.printed)]


def _outside(s: _Sheet) -> list[dict]:
    x0, y0, x1, y1 = _border(s.drw)
    out = []

    def check(box: tuple, view: str, name: str, fix: str) -> None:
        past = max(x0 - box[0], y0 - box[1], box[2] - x1, box[3] - y1)
        if past > SKIN:
            out.append(s.problem("outside_area", view, f"{name} reaches {to_mm(past):.1f} mm past the border or the edge of the sheet",
                                 ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2), fix))

    for view, box in s.boxes.items():
        check(box, view, view, f"edit_view(view='{s.pictures[view]}', position=[x, y]), a smaller scale or a larger sheet")
    for item in s.items:
        if item.boxes:
            check(item.text(), item.view, item.name, _mend([item], outside=True))
    return out


def _scale_beside(s: _Sheet, view: Any) -> list[str]:
    """Texts of the sheet's own notes that stand on a view or up to 20 mm above or below it, and nearer to it than to any other
    view: a note can be read as one of the view without belonging to it. The dimensions and frames of a view are part of it here."""
    def region(name: str) -> tuple[float, float, float, float]:
        return bounds([p for x0, y0, x1, y1 in [s.boxes[name], *(i.text() for i in s.items if i.view == name and i.boxes)] for p in ((x0, y0), (x1, y1))])

    def away(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> tuple[float, float]:
        return max(a[0] - b[2], b[0] - a[2], 0.0), max(a[1] - b[3], b[1] - a[3], 0.0)

    regions = {v.Name: region(v.Name) for v in s.views if s.pictures[v.Name] == v.Name}
    own = regions[view.Name]
    return [text for text, box in s.notes if (gap := away(box, own))[0] == 0 and gap[1] <= 0.02
            and all(math.hypot(*gap) <= math.hypot(*away(box, r)) for r in regions.values())]


def _views(s: _Sheet) -> list[dict]:
    """Views on each other, on a table or on the title block; sections and details without their letter, scales that differ from
    the sheet's without saying so, and views of files that are gone."""
    out = []
    boxes = {name: upright(*box) for name, box in s.boxes.items()}
    fixed = [(name, upright(*b)) for name, b in td._fixed_things(s.drw) if name != "a note"]
    names = list(boxes)
    for i, name in enumerate(names):
        for other, box in [(n, boxes[n]) for n in names[:i] if s.pictures[n] != s.pictures[name]] + fixed:
            if (deep := depth(boxes[name], box)) > SKIN:
                out.append(s.problem("views_overlap", name, f"{name} and {other} cover each other by {to_mm(deep):.1f} mm", centre(boxes[name]),
                                     f"edit_view(view='{s.pictures[name]}', position=[x, y]), a smaller scale or a larger sheet"))
    p = list(SW.cast(s.drw.GetCurrentSheet(), "ISheet").GetProperties2())
    for v in s.views:
        notes = [SW.cast(a.GetSpecificAnnotation(), "INote").GetText() or "" for a in s.annotations[v.Name] if a.GetType() == SW.C.swNote]
        middle = centre(boxes[v.Name])
        if v.Type in (SW.C.swDrawingSectionView, SW.C.swDrawingDetailView):
            letter = td._label(v)
            if not letter or not any(re.search(rf"(?<!\w){re.escape(letter)}(?!\w)", t) for t in notes):
                out.append(s.problem("label_missing", v.Name, f"{v.Name} has no text that names it" + (f" ({letter})" if letter else ""), middle, "make the view again (edit_view delete, then section_view or detail_view)"))
        if (s.pictures[v.Name] == v.Name and abs(v.ScaleDecimal - p[2] / p[3]) > 1e-6 * v.ScaleDecimal
                and not scale_shown(v.ScaleDecimal, notes) and not scale_shown(v.ScaleDecimal, _scale_beside(s, v))):
            shown = f"{v.ScaleDecimal:g}:1" if v.ScaleDecimal >= 1 else f"1:{1 / v.ScaleDecimal:g}"
            out.append(s.problem("scale_not_shown", v.Name, f"{v.Name} is drawn at {shown} on a sheet of {p[2]:g}:{p[3]:g}, and no text says so", middle,
                                 f"add_note(text='SCALE {shown}', position=[x, y]) at most 20 mm under it, or edit_view(view='{v.Name}', scale='sheet')"))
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


def _fits(s: _Sheet) -> list[dict]:
    """Fits in hole callouts that are written with other limits than their class has at the size of the hole."""
    out = []
    for v in s.views:
        for name, dd, _ in td._view_dims(v):
            ann = SW.cast(dd.GetAnnotation(), "IAnnotation")
            for size in td._sizes_of(dd) if ann.Visible != SW.C.swAnnotationHidden else ():
                held = size.tolerance()
                if said := td._outdated_fit(size, held):
                    kind = next(k for k, c in td._TOLERANCES.items() if getattr(SW.C, c) == held[0])
                    classes = "".join(f", {what}: '{code}'" for what, code in zip(("hole", "shaft"), held[3:]) if code)
                    out.append(s.problem("tolerance_outdated", v.Name, f"the {size.name} in the hole callout {name} has {said}", tuple(list(ann.GetPosition())[:2]),
                                         f"view_dimensions(view='{v.Name}', tolerance={{'{name}': {{type: '{kind}'{classes}, of: '{size.name}'}}}}), which writes the limits again"))
    return out


_CHECKS: list[tuple[str, Callable[[_Sheet], list[dict]]]] = [
    ("dangling annotations", _dangling), ("texts and leaders on each other", _clashes), ("what runs past the border", _outside), ("views, their labels and scales", _views),
    ("title block fields", _title_fields), ("fits in hole callouts", _fits)]


@dataclass
class _Marked:
    """A dimension of a part that is marked for the drawing."""

    display: Any  # IDisplayDimension
    dimension: Any  # IDimension
    shown_in: list[str]  # the configurations drawn that have its feature
    hole: str = ""  # the Hole Wizard hole whose profile it is a size of


def _dimensions_of(f: Any) -> list[tuple[Any, Any]]:
    """(IDisplayDimension, IDimension) of a feature and of the sketches in it, also of one that is suppressed."""
    out, dd = [], f.GetFirstDisplayDimension()
    while dd is not None:
        d = SW.cast(dd, "IDisplayDimension")
        if (dim := SW.cast(d.GetDimension2(0), "IDimension")) is not None:
            out.append((d, dim))
        dd = f.GetNextDisplayDimension(dd)
    return out


def _sketch_of_places(hole: Any) -> Any:
    """The sketch in a Hole Wizard hole that says where its holes are, None without one. The other sketch, of its profile,
    holds the sizes that the wizard gave it."""
    sub = SW.cast(hole.GetFirstSubFeature(), "IFeature")
    while sub is not None and sub.GetTypeName2() not in ("ProfileFeature", "3DProfileFeature"):
        sub = SW.cast(sub.GetNextSubFeature(), "IFeature")
    return sub


def _marked_dimensions(model: Any, configurations: Iterable[str]) -> dict[str, _Marked]:
    """The dimensions of a part that are marked for the drawing, by full name. A feature counts when one of the configurations
    drawn has it, whichever is active now ('' stands for that one). The sketch in a suppressed feature is not suppressed itself:
    it counts where the feature does."""
    from .tools_inspect import _name_array

    out: dict[str, _Marked] = {}
    named = [c for c in configurations if c]
    for f in g.iter_features(model):
        shown_in, owner = list(configurations), f
        while owner is not None and shown_in:
            # one at a time: for several SolidWorks answers in the order of the document, not in the order asked
            suppressed = {c: any(owner.IsSuppressed2(SW.C.swSpecifyConfiguration, _name_array([c])) or []) for c in named}
            here = bool(owner.IsSuppressed())
            shown_in = [c for c in shown_in if not suppressed.get(c, here)]
            owner = SW.cast(owner.GetOwnerFeature(), "IFeature")
        if not shown_in:
            continue
        hole = f.Name if f.GetTypeName2() == "HoleWzd" else ""
        places = {dim.FullName for _, dim in _dimensions_of(sketch)} if hole and (sketch := _sketch_of_places(f)) is not None else ()
        for d, dim in _dimensions_of(f):
            if d.MarkedForDrawing and dim.GetType() != SW.C.swDimensionParamTypeInteger:  # how many a pattern has stands in a text ('4X')
                m = out.setdefault(dim.FullName, _Marked(d, dim, [], hole if dim.FullName not in places else ""))
                m.shown_in += [c for c in shown_in if c not in m.shown_in]  # features can share a sketch
    return out


@dataclass
class _Given:
    """A size that was dimensioned on the drawing itself, or is written in a hole callout."""

    name: str
    view: str
    configuration: str
    kind: str  # as _size gives it
    value: float
    toleranced: bool
    of: str = ""  # which size of a hole callout
    holes: frozenset[str] = frozenset()  # the features whose hole that callout is on
    rounded: float = 0.0  # by how much it can be, for a size that is text in the callout of a hole made with a cut: that takes no tolerance


def _size(dd: Any, value: float) -> tuple[str, float]:
    """What a dimension measures, 'length', 'diameter' or 'angle', and how much (metres, radians); a radius as its diameter."""
    C, kind = SW.C, dd.GetType()
    if kind == C.swAngularDimension:
        return "angle", abs(value)
    if kind in (C.swRadialDimension, C.swRadialLinearDimension) and not dd.Diametric:
        return "diameter", 2 * abs(value)
    round_size = (C.swRadialDimension, C.swRadialLinearDimension, C.swDiameterDimension, C.swDiametricLinearDimension)
    return ("diameter" if kind in round_size or "Ø" in td._shown_text(SW.cast(dd.GetAnnotation(), "IAnnotation")) else "length"), abs(value)


def _toleranced(dim: Any) -> bool:
    tolerance = SW.cast(dim.Tolerance, "IDimensionTolerance")
    return tolerance is not None and tolerance.Type != SW.C.swTolNONE


def _called_out(dd: Any) -> frozenset[str]:
    """Names of the features whose hole a callout is attached to; for one that a pattern repeats, of the feature it repeats too,
    also through a pattern of a pattern."""
    out: set[str] = set()
    for e in SW.cast(dd.GetAnnotation(), "IAnnotation").GetAttachedEntities3() or []:
        with contextlib.suppress(Exception):  # it can hang on something else than an edge, or on nothing any more
            for face in td._beside(SW.cast(e, "IEdge")):
                ahead = [SW.cast(face.GetFeature(), "IFeature")]
                while ahead:
                    if (f := ahead.pop()).Name not in out:
                        out.add(f.Name)
                        ahead += SW.cast_all((f.GetParents() or []) if "Pattern" in f.GetTypeName2() else [], "IFeature")  # the direct ones only
    return frozenset(out)


def _given_sizes(doc: Any, views: list[Any], not_checked: list[str]) -> list[_Given]:
    """The sizes in views of a model that are not dimensions of that model."""
    out = []
    for v in views:
        configuration = v.ReferencedConfiguration or ""
        for name, dd, dim in td._view_dims(v):
            if SW.cast(dd.GetAnnotation(), "IAnnotation").Visible == SW.C.swAnnotationHidden:
                continue
            if dd.IsHoleCallout() and dd.ShowDimensionValue:  # of a hole that was cut: its sizes are the value and what is text around it
                out += [_Given(name, v.Name, configuration, kind, value, not rounded and _toleranced(dim), "" if rounded else td._value_of(dd), rounded=rounded)
                        for kind, value, rounded in td.sizes_written(doc, dd, dim)]
            elif dd.IsHoleCallout():
                try:
                    holes = _called_out(dd)
                    for s in callout.sizes(dd):
                        kind = "angle" if s.angle else "diameter" if s.name.endswith("diameter") else "length"
                        out.append(_Given(name, v.Name, configuration, kind, abs(s.value), s.tolerance()[0] != SW.C.swTolNONE, s.name, holes))
                except Exception as e:
                    not_checked.append(f"the sizes in the hole callout {name} of {v.Name}: {e}")
            elif not dim.FullName.lower().endswith((".part", ".assembly")):  # 'RD1@Drawing View1@Draw1.Drawing'
                out.append(_Given(name, v.Name, configuration, *_size(dd, dim.SystemValue), _toleranced(dim)))
    return out


def _is_same(size: tuple[str, float] | None, given: _Given, of_profile: bool) -> bool:
    """Whether a size there is the one of the model (see _size); in the profile of a hole, half a section, a diameter is a length."""
    if size is None or size[0] != given.kind and not (of_profile and "angle" not in (size[0], given.kind)):
        return False
    return abs(size[1] - given.value) < (1e-5 if given.kind == "angle" else 1e-6 + given.rounded)


def _given_instead(missing: dict[str, _Marked], given: list[_Given]) -> dict[str, tuple[_Given, bool]]:
    """For dimensions of a model that are not on the drawing the size there that stands for them, and whether the model's
    dimension has a tolerance. Equal sizes are common, so each one there stands for one dimension only; the callout of a Hole
    Wizard hole stands for all sizes of its profile, and for those alone. A tolerance on one that it does not write out can only
    stand on a dimension."""
    from .tools_inspect import _value_in

    out: dict[str, tuple[_Given, bool]] = {}
    holes = {m.hole for m in missing.values()} - {""}
    left = [x for x in given if not x.holes & holes]
    for name, m in missing.items():
        sizes = {c: _size(m.display, value) for c in m.shown_in if (value := _value_in(m.dimension, c or None)) is not None}
        toleranced = _toleranced(m.dimension)
        by_callout = [x for x in given if m.hole in x.holes and x.configuration in m.shown_in]
        same = [x for x in by_callout or left if _is_same(sizes.get(x.configuration), x, bool(m.hole))]
        if by_callout and not same:  # what it does not write out: the depth of a hole that goes through, the angle of the drill
            same = [x for x in left if toleranced and x.toleranced and not x.holes and _is_same(sizes.get(x.configuration), x, True)] or [replace(by_callout[0], of="", toleranced=False)]
        if same:
            best = min(same, key=lambda x: (x.toleranced != toleranced, abs(sizes.get(x.configuration, ("", 0.0))[1] - x.value), x.rounded))  # a rounded text can fit several
            if best in left:
                left.remove(best)
            out[name] = best, toleranced
    return out


def _model_dimensions(doc: Any, drw: Any, wanted: list[str]) -> tuple[list[dict], list[dict], list[str], list[str]]:
    """Dimensions of the parts drawn that are marked for the drawing and on none of its sheets, or on them more than once;
    then those that a size made on the drawing stands for, what could not be compared, and what never is."""
    shown: dict[tuple[str, str], list[tuple[str, str]]] = {}  # (full name, configuration): where
    models: dict[str, tuple[Any, dict[str, None]]] = {}  # by path: the model, and its configurations drawn
    views_of: dict[str, list[Any]] = {}
    not_checked: list[str] = []
    for row in drw.GetViews() or []:
        first, *views = SW.cast_all(row, "IView")
        for v in views:
            path = v.GetReferencedModelName() or ""
            views_of.setdefault(path, []).append(v)
            for _, dd, dim in td._view_dims(v):
                if SW.cast(dd.GetAnnotation(), "IAnnotation").Visible != SW.C.swAnnotationHidden:
                    shown.setdefault((dim.FullName, v.ReferencedConfiguration or ""), []).append((first.Name, v.Name))
            if first.Name not in wanted:
                continue
            if v.ReferencedDocument is not None:
                models.setdefault(path, (SW.cast(v.ReferencedDocument, "IModelDoc2"), {}))[1][v.ReferencedConfiguration or ""] = None
            elif path and Path(path).exists():  # one that is gone is a problem of its own
                not_checked.append(f"dimensions of {Path(path).name}: it is not loaded; open_document loads it")
    out, by_reference, never = [], [], []
    for (name, _), places in shown.items():
        if len(places) > 1 and any(sheet in wanted for sheet, _ in places):
            out.append({"kind": "duplicate_dimension", "sheet": places[0][0], "view": places[0][1], "what": f"{name} is shown {len(places)} times: in {', '.join(v for _, v in places)}",
                        "fix": "delete all but one in SolidWorks"})
    names = {name for name, _ in shown}
    for path, (model, configurations) in models.items():
        file = Path(path).name
        if doc_kind(model) != "part":
            never.append(file)
            continue
        missing = {n: m for n, m in _marked_dimensions(model, configurations).items() if n not in names}
        instead = _given_instead(missing, _given_sizes(doc, views_of[path], not_checked)) if missing else {}
        for name, (size, toleranced) in instead.items():
            what = f"the {size.of} in the hole callout {size.name}" if size.of else f"the hole callout {size.name}" if size.holes else size.name
            by_reference.append({"dimension": name, "given_by": what, "view": size.view})
            if toleranced and not size.toleranced and (size.rounded or size.holes and not size.of):
                there = "drawing_dimension(view=..., refs=[the round edge of the bore], kind='auto')" if size.rounded and size.kind == "diameter" else "section_view through the hole, drawing_dimension(view=..., refs=[...]) for this size there,"
                out.append({"kind": "tolerance_missing", "sheet": wanted[0], "view": size.view,
                            "what": f"{name} has a tolerance in the model, and {what} {'gives this size as text, which takes none' if size.rounded else 'does not write this size'}",
                            "fix": f"{there} and view_dimensions(view=..., tolerance={{...}}) on it with the tolerance of the model"})
            elif toleranced and not size.toleranced:
                of = f", of: '{size.of}'" if size.of else ""
                out.append({"kind": "tolerance_missing", "sheet": wanted[0], "view": size.view, "what": f"{name} has a tolerance in the model, and {what}, which gives that size on the drawing, has none",
                            "fix": f"view_dimensions(view='{size.view}', tolerance={{'{size.name}': {{type, plus, minus{of}}}}}) with the tolerance of the model"})
        lost: dict[str, list[str]] = {}
        for n, m in missing.items():
            if n not in instead:
                lost.setdefault(m.hole, []).append(n)
        for hole, left in lost.items():
            some = ", ".join(left[:12]) + (", ..." if len(left) > 12 else "")
            if hole:
                what, fix = f"no callout gives the sizes of the hole {hole} of {file}: {some}", "drawing_dimension(view=..., refs=['edge@x,y,z' on the rim of the hole], kind='hole_callout')"
            else:
                what = f"{len(left)} dimensions of {file} that are marked for the drawing are on none of its sheets: {some}"
                fix = "drawing_dimension(view=..., refs=[...]) between the same edges, which gives the size in its place, or in SolidWorks Insert > Model Items"
            out.append({"kind": "missing_dimension", "sheet": wanted[0], "what": what, "fix": fix})
    return out, by_reference, list(dict.fromkeys(not_checked)), never


@tool(READ_ONLY)
def drawing_check(
    sheet: Annotated[str, Field(description="'active', the name of a sheet, or 'all'.")] = "active",
) -> dict:
    """What a checker would mark on the drawing: annotations that lost their feature, texts on each other or run through by a
    line, leaders that cross, anything past the border, views on each other or without label or scale, model dimensions
    missing or shown twice, fits in hole callouts with the limits of another size, empty title block fields. Each problem says where it is and what mends it. ok is false with a
    problem, and null when there is none but something could not be checked (not_checked). by_reference lists the model
    dimensions that a size made on the drawing stands for. Run it before a drawing is issued; it changes nothing."""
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
    elsewhere: list[str] = []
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
            with contextlib.suppress(Exception):  # which is among those said
                elsewhere += [v.Name for v in s.views if v.Name not in s.edges]
    finally:
        if SW.cast(drw.GetCurrentSheet(), "ISheet").GetName() != now:
            drw.ActivateSheet(now)
    note, by_reference = _LIMITS, []
    if elsewhere:
        note += f" Texts on edges of the part are not found in {', '.join(elsewhere)}: SolidWorks does not tell where the edges are drawn there."
    try:
        more, by_reference, left_out, never = _model_dimensions(doc, drw, wanted)
        problems += more
        not_checked += left_out
        if never:
            note += f" Model dimensions are compared for parts only, not for {', '.join(never)}."
    except Exception as e:
        not_checked.append(f"dimensions of the model that are missing or shown twice: {e}")
    out: dict[str, Any] = {"sheets": wanted, "ok": False if problems else None if not_checked else True, "problems": problems, "checked": counts, "not_checked": not_checked, "note": note}
    if by_reference:  # sizes of the model that are on the drawing, but will not follow a change of its tolerance
        out["by_reference"] = by_reference
    return out
