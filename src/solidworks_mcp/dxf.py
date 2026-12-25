"""Outlines from DXF files for the sketch tool.

SolidWorks' own import into a sketch does nothing when a program calls it, so this reads the file itself: the ASCII form
of the format, and of it what draws a shape (lines, arcs, circles, polylines, ellipses, splines and blocks made of them).
Everything else is counted, so that the answer can say what was left out. Nothing here talks to SolidWorks.

The result is a list of shapes.Curve in mm, seen from above (+Z) in the file's own axes.
"""

from __future__ import annotations

import math
import re
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any

from . import shapes
from .errors import SwError
from .shapes import Curve, Point

MAX_BYTES = 20_000_000
MAX_DEPTH = 8  # blocks within blocks
MAX_VISITED = 100_000  # entities, with those of every block counted as often as it is placed
MAX_CURVES = 2000  # segments in the sketch: SolidWorks gets slow, and no part outline needs more
MAX_PARTS = 25 * MAX_CURVES  # the same before repeated and very short ones are taken out; reading stops there
MAX_POINTS = 200_000  # of splines, likewise
JOIN = 0.01  # mm: ends closer than this are one corner that the file rounded
FAR = 400_000.0  # mm: SolidWorks models end 500 m from their origin

# $INSUNITS: name, mm
UNITS = {
    1: ("inch", 25.4), 2: ("ft", 304.8), 3: ("mile", 1_609_344.0), 4: ("mm", 1.0), 5: ("cm", 10.0), 6: ("m", 1000.0), 7: ("km", 1e6),
    8: ("microinch", 25.4e-6), 9: ("mil", 0.0254), 10: ("yard", 914.4), 11: ("angstrom", 1e-7), 12: ("nm", 1e-6), 13: ("um", 1e-3),
    14: ("dm", 100.0), 15: ("dam", 1e4), 16: ("hm", 1e5), 21: ("US survey ft", 1.2e6 / 3937), 22: ("US survey inch", 1e5 / 3937),
    23: ("US survey yard", 3.6e6 / 3937), 24: ("US survey mile", 5280 * 1.2e6 / 3937),
}
_SAME = {"in": "inch", "inches": "inch", '"': "inch", "feet": "ft", "foot": "ft", "'": "ft", "yd": "yard", "millimeter": "mm", "millimetre": "mm",
         "micron": "um", "thou": "mil"}
_IN_PLANE_OF_NORMAL = ("ARC", "CIRCLE", "LWPOLYLINE", "POLYLINE", "INSERT")  # their coordinates turn with the extrusion direction


@dataclass
class Entity:
    type: str
    groups: list[tuple[int, str]]
    vertices: list[Entity] = field(default_factory=list)  # of a POLYLINE

    @cached_property
    def first(self) -> dict[int, str]:
        """The first value of each group code: some are asked for again wherever a block is placed."""
        return dict(reversed(self.groups))

    def text(self, code: int, default: str = "") -> str:
        return self.first[code].strip() if code in self.first else default

    def number(self, code: int, default: float | None = 0.0) -> float:
        value = self.first.get(code)
        if value is None:
            if default is None:
                raise SwError(f"a {self.type} lacks group {code}, so the file is damaged.")
            return default
        return _float(self.type, code, value)

    def flags(self, code: int = 70) -> int:
        return int(self.number(code))

    def point(self, code: int = 10) -> tuple[float, float, float]:
        return self.number(code, None), self.number(code + 10, None), self.number(code + 20)


@dataclass
class Block:
    base: tuple[float, float, float]
    external: bool
    entities: list[Entity] = field(default_factory=list)


@dataclass
class Drawing:
    header: dict[str, str]
    layers: dict[str, dict[str, Any]]  # by lower-case name: name, off, frozen, line type
    line_types: dict[str, bool]  # by lower-case name: whether it is made of dashes, dots and gaps
    blocks: dict[str, Block]
    entities: list[Entity]


@dataclass
class Outline:
    curves: list[Curve]  # mm, in the file's axes
    broken: list[Curve]  # those with a broken line type, to be drawn as construction geometry
    report: dict[str, Any]
    box: tuple[float, float, float, float]


def _float(what: str, code: int, value: str) -> float:
    try:
        v = float(value)
    except ValueError:
        v = math.nan
    if not math.isfinite(v):
        raise SwError(f"group {code} of a {what} should be a number but reads '{value.strip()[:30]}', so the file is damaged.")
    return v


# ---------------------------------------------------------------------------------------------- the file


def _decoded(data: bytes) -> str:
    if data.startswith(b"AutoCAD Binary DXF"):
        raise SwError("it is a binary DXF file, which is not read; save it as an ASCII (text) DXF.")
    if re.match(rb"AC10\d\d", data):
        raise SwError("it is a DWG file; save it as an ASCII DXF first.")
    try:
        return data.decode("utf-8-sig")  # since the 2007 format
    except UnicodeDecodeError:
        page = re.search(rb"\$DWGCODEPAGE\s+3\s+(?:ANSI_|DOS)?(\w+)", data, re.I)
    for codec in ([f"cp{page[1].decode('ascii', 'replace')}"] if page else []) + ["cp1252"]:
        try:
            return data.decode(codec, "replace")
        except LookupError:
            continue
    raise AssertionError("cp1252 is always there")


def _records(text: str) -> list[Entity]:
    """The file as records: a type (group 0) and the groups up to the next one."""
    lines = text.split("\n") if "\n" in text else text.split("\r")  # not splitlines, which also breaks at characters a text may hold
    out: list[Entity] = []
    for i in range(0, len(lines) - 1, 2):
        try:
            code = int(lines[i])
        except ValueError:
            if not any(x.strip() for x in lines[i:]):
                break
            raise SwError(f"line {i + 1} should hold a group code (a whole number) but reads '{lines[i].strip()[:40]}', so it is damaged or no DXF.") from None
        value = lines[i + 1].rstrip("\r")
        if code == 0:
            if value.strip() == "EOF":
                break
            out.append(Entity(value.strip().upper(), []))
        elif out:
            out[-1].groups.append((code, value))
    return out


def _name(text: str) -> str:
    """A name with the characters written as \\U+00E4 (the way of files before 2007)."""
    return re.sub(r"\\U\+([0-9A-Fa-f]{4})", lambda m: chr(int(m[1], 16)), text)


def too_large(size: int) -> SwError:
    return SwError(f"it is {size / 1e6:.0f} MB large, and at most {MAX_BYTES / 1e6:.0f} MB are read. Save only the outline as a DXF of its own.")


def load(data: bytes) -> Drawing:
    """The parts of an ASCII DXF file that matter for an outline."""
    if len(data) > MAX_BYTES:
        raise too_large(len(data))
    out = Drawing({}, {}, {}, {}, [])
    section, block, found = "", None, False
    host: Entity | None = None  # the POLYLINE whose vertices follow
    for rec in _records(_decoded(data)):
        if rec.type == "SECTION":
            section, host = rec.text(2).upper(), None
            found = found or section == "ENTITIES"
            if section == "HEADER":
                name = ""
                for code, value in rec.groups:
                    if code == 9:
                        name = value.strip().upper()
                    elif name:
                        out.header.setdefault(name, value.strip())  # points have several values; none of them is needed
        elif rec.type == "ENDSEC":
            section = ""
        elif section == "TABLES" and rec.type == "LAYER":
            name = _name(rec.text(2))
            out.layers[name.casefold()] = {"name": name, "frozen": bool(rec.flags() & 1), "off": rec.number(62, 7) < 0, "line_type": _name(rec.text(6))}
        elif section == "TABLES" and rec.type == "LTYPE" and 73 in rec.first:  # how many dashes, dots and gaps it has
            out.line_types[_name(rec.text(2)).casefold()] = rec.flags(73) > 0
        elif section == "BLOCKS" and rec.type == "BLOCK":
            x, y, z = (rec.number(c) for c in (10, 20, 30))
            block = out.blocks[_name(rec.text(2)).casefold()] = Block((x, y, z), bool(rec.flags() & 12))
        elif section == "BLOCKS" and rec.type == "ENDBLK":
            block = None
        elif section == "ENTITIES" or section == "BLOCKS" and block is not None:
            if rec.type == "VERTEX" and host is not None:
                host.vertices.append(rec)
            elif rec.type != "SEQEND":
                (out.entities if section == "ENTITIES" else block.entities).append(rec)
                host = rec if rec.type == "POLYLINE" else None
            else:
                host = None
    if not found:
        raise SwError("it has no ENTITIES section, so it is no DXF drawing, or it was cut off.")
    return out


# ---------------------------------------------------------------------------------------------- entities

# What an entity draws in its own coordinates, before blocks, units and extrusion directions are applied:
# ("line", a, b), ("conic", c, u, v, t0, t1) = c + u cos t + v sin t, all of it when t1 is None,
# ("spline", degree, knots, points, weights or None) or ("through", points)
_Part = tuple


class _Skip(Exception):
    """This entity cannot be drawn; why, in a few words."""


def _facing(e: Entity) -> int:
    """1 for an entity that is seen from above, -1 for one drawn from below; others lie in a plane that is tilted."""
    n = [e.number(c, d) for c, d in ((210, 0.0), (220, 0.0), (230, 1.0))]
    size = math.hypot(*n)
    if size < 1e-12 or abs(n[2]) / size < 1 - 1e-9:
        raise _Skip("in a tilted plane")
    return 1 if n[2] > 0 else -1


def _level(zs: list[float], size: float) -> tuple[float, float]:
    """The height of an entity, and how far apart the heights of its points are: 0 when that is nothing beside its size."""
    spread = max(zs) - min(zs)
    return zs[0], spread if spread > 1e-6 * size else 0.0


def _bulged(a: Point, b: Point, bulge: float) -> _Part:
    """A side of a polyline: its bulge is the tangent of a quarter of the angle it turns, above 0 for counterclockwise."""
    chord = math.dist(a, b)
    if abs(bulge) * chord / 2 < 1e-9 * chord:  # flat to a billionth
        return "line", a, b
    k = (1 - bulge * bulge) / (4 * bulge)
    c = ((a[0] + b[0]) / 2 - k * (b[1] - a[1]), (a[1] + b[1]) / 2 + k * (b[0] - a[0]))
    u = (a[0] - c[0], a[1] - c[1])
    turn = 1 if bulge > 0 else -1
    return "conic", c, u, (-turn * u[1], turn * u[0]), 0.0, 4 * math.atan(abs(bulge))


def _polyline(e: Entity) -> tuple[list[_Part], float, float, bool]:
    """The sides of a polyline, its height as `_level` gives it, and whether it is drawn with a width."""
    flags, wide = e.flags(), False
    pts: list[tuple[float, float, float]] = []  # x, y, bulge
    if e.type == "LWPOLYLINE":
        level = e.number(38), 0.0
        for code, value in e.groups:
            if code == 10:
                pts.append((_float(e.type, code, value), math.nan, 0.0))
            elif code in (20, 42) and pts:
                x, y, b = pts[-1]
                v = _float(e.type, code, value)
                pts[-1] = (x, v, b) if code == 20 else (x, y, v)
            elif code in (40, 41, 43):
                wide = wide or _float(e.type, code, value) > 0
        if any(math.isnan(p[1]) for p in pts):
            raise SwError("a vertex of an LWPOLYLINE has no y, so the file is damaged.")
    else:
        if flags & (16 | 64):
            raise _Skip("mesh")
        rows = [v for v in e.vertices if not v.flags() & 16]  # 16: control points kept beside the smoothed curve
        solid = bool(flags & 8)
        pts = [(*v.point()[:2], 0.0 if solid else v.number(42)) for v in rows]
        zs = [v.point()[2] for v in rows] if solid else [e.number(30)]
        level = _level(zs or [0.0], max((math.dist(p[:2], pts[0][:2]) for p in pts), default=0.0))
        wide = any(x.number(c) > 0 for x in (e, *rows) for c in (40, 41))
    sides = zip(pts, pts[1:] + pts[:1] if flags & 1 else pts[1:])
    return [_bulged(p[:2], q[:2], p[2]) for p, q in sides if p[:2] != q[:2]], *level, wide


def _spline(e: Entity) -> tuple[list[_Part], float, float]:
    values: dict[int, list[float]] = {c: [] for c in (10, 20, 30, 11, 21, 31, 40, 41)}
    for code, value in e.groups:
        if code in values:
            values[code].append(_float(e.type, code, value))
    ctrl, fit = (list(zip(values[c], values[c + 10])) for c in (10, 11))
    zs = values[30] or values[31] or [0.0]
    every = ctrl or fit
    level = _level(zs, max((math.dist(p, every[0]) for p in every), default=0.0))
    deg, knots, w = e.flags(71), values[40], values[41]
    if deg >= 1 and len(ctrl) > deg and len(knots) == len(ctrl) + deg + 1 and all(a <= b for a, b in zip(knots, knots[1:])) and knots[deg] < knots[len(ctrl)]:
        rational = len(w) == len(ctrl) and max(w) - min(w) > 1e-12 * max(w)
        if rational and min(w) <= 0:
            raise _Skip("weights not above 0")
        return [("spline", deg, tuple(knots), tuple(ctrl), tuple(w) if rational else None)], *level
    if len(fit) >= 2:
        return [("through", tuple(p for i, p in enumerate(fit) if not i or p != fit[i - 1]))], *level
    raise _Skip("damaged")


def _drawn(e: Entity) -> tuple[list[_Part], float, float, bool]:
    """What an entity draws, its height as `_level` gives it, and whether it is drawn with a width; _Skip says why it is not drawn."""
    if e.type == "LINE":
        a, b = e.point(10), e.point(11)
        return [("line", a[:2], b[:2])], *_level([a[2], b[2]], math.dist(a, b)), False
    if e.type in ("CIRCLE", "ARC"):
        x, y, z = e.point()
        r = e.number(40, None)
        t0, t1 = 0.0, None
        if e.type == "ARC":
            t0, turn = math.radians(e.number(50)), math.radians((e.number(51) - e.number(50)) % 360)
            t1 = t0 + turn if 1e-9 < turn < 2 * math.pi - 1e-9 else None  # from 0 to 360 degrees: a circle
        if r <= 0:
            raise _Skip("no radius")
        return [("conic", (x, y), (r, 0.0), (0.0, r), t0, t1)], z, 0.0, False
    if e.type in ("LWPOLYLINE", "POLYLINE"):
        return _polyline(e)
    if e.type == "ELLIPSE":
        x, y, z = e.point()
        side = _facing(e)
        mx, my, mz = e.point(11)
        ratio, t0, t1 = e.number(40, None), e.number(41), e.number(42, 2 * math.pi)
        turn = (t1 - t0) % (2 * math.pi)
        whole = turn < 1e-9 or turn > 2 * math.pi - 1e-9
        return [("conic", (x, y), (mx, my), (-side * ratio * my, side * ratio * mx), t0, None if whole else t0 + turn)], *_level([z, z + mz], math.hypot(mx, my)), False
    if e.type == "SPLINE":
        return *_spline(e), False
    raise _Skip("")


@dataclass
class _Frame:
    """Where the coordinates of a block (or the drawing itself) end up: x' = a x + c y + e, y' = b x + d y + f, z' = k z + h."""
    a: float = 1.0
    b: float = 0.0
    c: float = 0.0
    d: float = 1.0
    e: float = 0.0
    f: float = 0.0
    k: float = 1.0
    h: float = 0.0

    def point(self, p: Point) -> Point:
        return self.a * p[0] + self.c * p[1] + self.e, self.b * p[0] + self.d * p[1] + self.f

    def vector(self, p: Point) -> Point:
        return self.a * p[0] + self.c * p[1], self.b * p[0] + self.d * p[1]

    def within(self, o: _Frame) -> _Frame:
        """This frame inside another one."""
        (a, b), (c, d), (e, f) = o.vector((self.a, self.b)), o.vector((self.c, self.d)), o.point((self.e, self.f))
        return _Frame(a, b, c, d, e, f, o.k * self.k, o.k * self.h + o.h)


_FROM_BELOW = _Frame(a=-1.0, k=-1.0)  # the axes of an entity whose extrusion direction is -Z


class _Reader:
    """Collects the curves of the wanted layers and counts everything else; `unit` is that of the file, in mm."""

    def __init__(self, drawing: Drawing, wanted: list[str] | None, unit: float):
        self.drawing, self.wanted, self.unit = drawing, None if wanted is None else {n.casefold() for n in wanted}, unit
        self.parts: list[_Part] = []
        self.broken: list[_Part] = []  # drawn with a line type that is not continuous
        self.known: dict[int, tuple | str] = {}  # what an entity draws, or why it does not: worked out once however often its block is placed
        self.taken: Counter[str] = Counter()  # entities by layer
        self.ignored: Counter[str] = Counter()  # entities by type, with the reason
        self.other_layers: Counter[str] = Counter()
        self.line_types: Counter[str] = Counter()
        self.blocks: dict[str, str] = {}  # those that were not expanded, and why
        self.heights: set[float] = set()
        self.wide = self.visited = self.points = 0
        self.names: dict[str, str] = {k: v["name"] for k, v in drawing.layers.items()}

    def state(self, layer: str) -> dict[str, Any]:
        return self.drawing.layers.get(layer.casefold(), {})

    def left_out(self, layer: str) -> str | None:
        """Why the entities of a layer are not taken: '' because other layers were asked for."""
        if self.wanted is not None:
            return None if layer.casefold() in self.wanted else ""
        s = self.state(layer)
        return "frozen" if s.get("frozen") else "off" if s.get("off") else None

    def dashes(self, e: Entity, layer: str, outside: str) -> str:
        """The broken line type an entity is drawn with, '' for a continuous line; `outside` is that of the block it belongs to."""
        name = _name(e.text(6, "BYLAYER")).upper()
        if name == "BYLAYER":
            name = self.state(layer).get("line_type", "").upper()
        if name == "BYBLOCK":
            name = outside
        return "" if name in ("", "CONTINUOUS", "BYLAYER") or not self.drawing.line_types.get(name.casefold(), True) else name

    def read(self, entities: Iterable[Entity], frame: _Frame, layer: str | None = None, inside: tuple[str, ...] = (), outside: str = "") -> None:
        """Take what entities draw; those of a block come with the layer and the broken line type it is placed with."""
        for e in entities:
            self.visited += 1
            if self.visited > MAX_VISITED:
                raise SwError(f"it draws more than {MAX_VISITED} entities (counting blocks as often as they are placed), too many for a sketch. "
                              "Save only the outline as a DXF of its own.")
            name = _name(e.text(8, "0")) or "0"
            if name == "0" and layer is not None:  # in a block, layer 0 stands for the layer the block is placed on
                name = layer
            name = self.names.setdefault(name.casefold(), name)
            placed = e.type == "INSERT" and (self.wanted is not None or not self.state(name).get("frozen"))  # what is in it has layers of its own
            hidden = "on a paper sheet" if e.flags(67) else "invisible" if e.flags(60) else ""
            if not placed and (why := self.left_out(name)) is not None:
                self.other_layers[f"{name} ({why})" if why else name] += 1
            elif hidden:
                self.ignored[f"{e.type} ({hidden})"] += 1
            elif placed:
                self.insert(e, frame, name, inside, self.dashes(e, name, outside))
            else:
                self.take(e, frame, name, self.dashes(e, name, outside))

    def take(self, e: Entity, frame: _Frame, layer: str, line_type: str) -> None:
        if id(e) not in self.known:
            try:
                self.known[id(e)] = *_drawn(e), e.type in _IN_PLANE_OF_NORMAL and _facing(e) < 0
            except _Skip as why:
                self.known[id(e)] = str(why)
        found = self.known[id(e)]
        if not isinstance(found, str) and found[2] * abs(frame.k) * self.unit > JOIN:
            found = "not flat"
        if isinstance(found, str):
            self.ignored[f"{e.type} ({found})" if found else e.type] += 1
            return
        parts, z, _, wide, below = found
        self.taken[layer] += 1
        self.points += sum(len(p[3] if p[0] == "spline" else p[1]) for p in parts if p[0] in ("spline", "through"))
        if len(self.parts) + len(self.broken) + len(parts) > MAX_PARTS or self.points > MAX_POINTS:
            raise _too_many(f"splines with more than {MAX_POINTS} points" if self.points > MAX_POINTS else f"more than {MAX_PARTS} segments", self.taken, " so far")
        if below:
            frame = _FROM_BELOW.within(frame)
        to = self.parts
        if line_type:
            self.line_types[line_type] += 1
            to = self.broken
        for kind, *p in parts:
            if kind == "conic":
                to.append((kind, frame.point(p[0]), frame.vector(p[1]), frame.vector(p[2]), p[3], p[4]))
            elif kind == "spline":
                to.append((kind, p[0], p[1], tuple(map(frame.point, p[2])), p[3]))
            else:
                to.append((kind, *map(frame.point, p)) if kind == "line" else (kind, tuple(map(frame.point, p[0]))))
        self.wide += wide
        self.heights.add(round(frame.k * z + frame.h, 6) + 0.0)

    def insert(self, e: Entity, frame: _Frame, layer: str, inside: tuple[str, ...], line_type: str) -> None:
        name = _name(e.text(2))
        key, block = name.casefold(), self.drawing.blocks.get(name.casefold())
        sx, sy, sz = (e.number(c, 1.0) for c in (41, 42, 43))
        nx, ny = max(e.flags(70), 1), max(e.flags(71), 1)
        why = ("not in the file" if block is None else "a drawing of its own that this file only refers to" if block.external and not block.entities else
               "contains itself" if key in inside else f"more than {MAX_DEPTH} blocks deep" if len(inside) >= MAX_DEPTH else
               "placed with a scale of 0" if not sx * sy else "")
        try:
            side = _facing(e)
        except _Skip as tilted:
            why = why or f"placed {tilted}"
        if why:
            self.blocks.setdefault(name, why)
            return
        if not block.entities:  # the count of entities would not end the rows and columns of this one
            return
        if nx * ny > MAX_VISITED:
            raise SwError(f"block {name} is placed {nx} x {ny} times, too many for a sketch.")
        x, y, z = e.point()
        turn = math.radians(e.number(50))
        ca, sa = math.cos(turn), math.sin(turn)
        outer = _FROM_BELOW.within(frame) if side < 0 else frame
        for i in range(nx):
            for j in range(ny):
                dx, dy = i * e.number(44), j * e.number(45)
                at = _Frame(ca, sa, -sa, ca, x + ca * dx - sa * dy, y + sa * dx + ca * dy, 1.0, z)
                scaled = _Frame(sx, 0.0, 0.0, sy, -sx * block.base[0], -sy * block.base[1], sz, -sz * block.base[2])
                self.read(block.entities, scaled.within(at).within(outer), layer, (*inside, key), line_type)


# ---------------------------------------------------------------------------------------------- curves


def _conic(k: float, c: Point, u: Point, v: Point, t0: float, t1: float | None) -> Curve | None:
    """An arc, circle or ellipse in mm; blocks scaled unequally make ellipses of circles. None when it is squeezed flat."""
    (cx, cy), u, v = (c[0] * k, c[1] * k), (u[0] * k, u[1] * k), (v[0] * k, v[1] * k)
    at = lambda t: (cx + u[0] * math.cos(t) + v[0] * math.sin(t), cy + u[1] * math.cos(t) + v[1] * math.sin(t))
    ends = (None, None) if t1 is None else (at(t0), at(t1))
    ccw = u[0] * v[1] - u[1] * v[0] > 0 or t1 is None
    uu, vv, uv = u[0] ** 2 + u[1] ** 2, v[0] ** 2 + v[1] ** 2, u[0] * v[0] + u[1] * v[1]
    if abs(uu - vv) < 2e-7 * uu and abs(uv) < 1e-7 * uu:
        return "arc", (cx, cy), math.sqrt(uu), *ends, ccw
    t = math.atan2(2 * uv, uu - vv) / 2  # u and v need not be square to each other: the axes are where the distance is largest and smallest
    a, b = ((u[0] * p + v[0] * q, u[1] * p + v[1] * q) for p, q in ((math.cos(t), math.sin(t)), (-math.sin(t), math.cos(t))))
    if math.hypot(*b) > math.hypot(*a):
        a, b = b, a
    return ("ellipse", (cx, cy), a, b, *ends, ccw) if math.hypot(*b) > 1e-6 * math.hypot(*a) else None


def _smooth_pieces(s: Curve) -> list[Curve]:
    """A B-spline as pieces that SolidWorks draws: without corners, from its first to its last point, not closed in one."""
    lo, hi = s[2][s[1]], s[2][len(s[3])]
    _, deg, knots, pts, w = shapes.split_spline(shapes.split_spline(s, lo)[-1], hi)[0]  # a periodic one runs on past both ends of its range
    out: list[Curve] = []
    lead, k, i = (), 0, 0  # where the next piece begins: a knot to put before its own, its first knot and its first point
    for u, n in sorted(Counter(u for u in knots if lo < u < hi).items()):
        if n >= deg:  # the curve goes through one of its points here and may have a corner in it
            j = bisect_left(knots, u)
            out.append(("spline", deg, (*lead, *knots[k:j + deg], u), pts[i:j], w and w[i:j]))
            lead, k, i = ((), j + n - deg - 1, j + n - deg - 1) if n > deg else ((u,), j, j - 1)
    out.append(("spline", deg, (*lead, *knots[k:]), pts[i:], w and w[i:]))
    if len(out) == 1 and math.dist(pts[0], pts[-1]) < JOIN:
        out = shapes.split_spline(out[0], (lo + hi) / 2)
    return out


def _plainer(s: Curve) -> Curve:
    """A spline that is really a line or an arc as one: many programs write everything as splines."""
    a, b = s[3][0], s[3][-1]
    size = math.dist(a, b)
    if size > JOIN and max(shapes.dist_to_line(p, a, b) for p in s[3]) < 1e-6 * size:
        return "line", a, b
    if s[4] is None:
        return s
    pts = [shapes.curve_point(s, k / 16) for k in range(17)]
    c = shapes.circle_through(pts[0], pts[7], pts[13])
    if c is None or max(abs(math.dist(p, c) - math.dist(a, c)) for p in pts) > 1e-6 * math.dist(a, c):
        return s
    steps = [(p[0] - c[0]) * (q[1] - c[1]) - (p[1] - c[1]) * (q[0] - c[0]) for p, q in zip(pts, pts[1:])]
    return ("arc", c, math.dist(a, c), a, b, steps[0] > 0) if all(x * steps[0] > 0 for x in steps) else s


def _curves(parts: list[_Part], k: float) -> list[Curve]:
    """The parts in mm; k is one unit of the file in mm."""
    out: list[Curve] = []
    mm = lambda p: (p[0] * k, p[1] * k)
    for kind, *p in parts:
        if kind == "conic":
            if (c := _conic(k, *p)) is not None:
                out.append(c)
        elif kind == "spline":
            out += map(_plainer, _smooth_pieces((kind, p[0], p[1], tuple(map(mm, p[2])), p[3])))
        elif kind == "through":
            pts = tuple(map(mm, p[0]))
            out.append(("line", *pts) if len(pts) == 2 else (kind, pts))
        else:
            out.append(("line", mm(p[0]), mm(p[1])))
    return out


class _Near:
    """Finds what was put at a place before, within a distance; the places are kept in squares of that size."""

    def __init__(self, reach: float):
        self.reach, self.cells = reach, {}

    def _cell(self, p: Point) -> tuple[int, int]:
        return math.floor(p[0] / self.reach), math.floor(p[1] / self.reach)

    def find(self, p: Point) -> list[Any]:
        x, y = self._cell(p)
        return [what for i in (-1, 0, 1) for j in (-1, 0, 1) for q, what in self.cells.get((x + i, y + j), ()) if math.dist(p, q) < self.reach]

    def put(self, p: Point, what: Any) -> None:
        self.cells.setdefault(self._cell(p), []).append((p, what))


def _length_at_most(c: Curve) -> float:
    """No curve is longer than this; it is the exact length of a line."""
    if c[0] in ("arc", "ellipse"):
        return (c[2] if c[0] == "arc" else math.hypot(*c[2])) * shapes.curve_turn(c)
    pts = c[1:3] if c[0] == "line" else c[3] if c[0] == "spline" else c[1]
    return sum(map(math.dist, pts, pts[1:]))


def _longer_steps(curves: list[Curve], counts: Counter[str]) -> list[Curve]:
    """The curves without those shorter than JOIN. Many programs draw a hole or a radius as a run of such short sides: that
    becomes lines of at least JOIN from one of its corners to a later one, so that only what is this small as a whole goes."""
    short = [c for c in curves if _length_at_most(c) < JOIN]
    if not short:
        return curves
    out = [c for c in curves if _length_at_most(c) >= JOIN]
    node = {end: n for n, group in enumerate(_corners(short, shapes.TOUCH)) for end in group}
    sides = {frozenset((node[i, 0], node[i, 1])): i for i, _ in node}  # by the places they join: one that is there twice counts once
    counts["dropped_duplicates"] += len(node) // 2 - len(sides)
    counts["dropped_zero_length"] += len(short) - len(node) // 2
    pieces = list(sides.values())
    for run in shapes.chains([((node[i, 0],), (node[i, 1],)) for i in pieces]) if pieces else []:
        run = [pieces[n] for n in run]
        i, near = run[0], {node[n, k] for n in run[1:2] for k in (0, 1)}
        k = 1 if not near or node[i, 1] in near else 0  # the end of the first side that the run goes on from
        at, pts = node[i, 1 - k], [shapes.curve_ends(short[i])[1 - k]]
        for i in run:
            k = 1 if node[i, 0] == at else 0
            at = node[i, k]
            pts.append(shapes.curve_ends(short[i])[k])
        kept = pts[:1]
        for p in pts:
            if math.dist(p, kept[-1]) >= JOIN:
                kept.append(p)
        while len(kept) > 1 and math.dist(kept[-1], pts[-1]) < JOIN:  # the run ends where it ended
            kept.pop()
        kept.append(pts[-1])
        if len(kept) < (4 if math.dist(kept[0], kept[-1]) < JOIN else 2):  # no triangle is left of a closed one
            counts["dropped_zero_length"] += len(run)
            continue
        counts["merged_short_sides"] += len(run)
        out += [("line", p, q) for p, q in zip(kept, kept[1:])]
    return out


def without_repeats(curves: list[Curve]) -> tuple[list[Curve], Counter[str]]:
    """The curves without those of no length and those that lie on another one (either way round), and how many each were."""
    kept, near, counts = [], _Near(JOIN), Counter()
    for c in _longer_steps(curves, counts):
        marks = shapes.curve_marks(c)
        # kept by a point beside the middle, which many lines may share; the other way round it is the last but one
        if any(kind == c[0] and min(max(map(math.dist, marks, other)), max(map(math.dist, marks, other[::-1]))) < JOIN for p in (marks[1], marks[-2]) for kind, other in near.find(p)):
            counts["dropped_duplicates"] += 1
            continue
        near.put(marks[1], (c[0], marks))
        kept.append(c)
    return kept, counts


def _stiff(c: Curve) -> int:
    """How badly a curve takes it when one of its ends is moved: a line not at all, an ellipse or an almost full circle not without changing."""
    far = c[0] in ("arc", "ellipse") and shapes.curve_turn(c) > math.radians(300)
    return {"line": 0, "arc": 3 if far else 1, "spline": 2, "through": 2, "ellipse": 5 if far else 4}[c[0]]


def _corners(curves: list[Curve], reach: float) -> list[list[tuple[int, int]]]:
    """The ends of the curves (number, 0 or 1) that lie in one place."""
    near, group, places = _Near(reach), {}, set()
    for i, c in enumerate(curves):
        for k, p in enumerate(shapes.curve_ends(c)):
            mine = group[i, k] = [(i, k)]
            for other in near.find(p):
                if group[other] is not mine:
                    joined = group[other]
                    joined += mine
                    for x in mine:
                        group[x] = joined
                    mine = joined
            if p not in places:  # one end finds all the others at exactly the same point
                places.add(p)
                near.put(p, (i, k))
    return list({id(g): g for g in group.values()}.values())


def _to_ends(c: Curve, a: Point, b: Point) -> Curve:
    """A curve with its two ends moved a little."""
    if c[0] == "line":
        return "line", a, b
    if c[0] == "arc":
        centre = shapes.arc_centre(c[1], a, b)
        return "arc", centre, math.dist(centre, a), a, b, c[5]
    if c[0] == "ellipse":  # turned, scaled and shifted as a whole
        p, q = (complex(*e) for e in shapes.curve_ends(c))
        k = (complex(*b) - complex(*a)) / (q - p)
        centre, u, v = complex(*a) + k * (complex(*c[1]) - p), k * complex(*c[2]), k * complex(*c[3])
        return "ellipse", (centre.real, centre.imag), (u.real, u.imag), (v.real, v.imag), a, b, c[6]
    n = 3 if c[0] == "spline" else 1
    return *c[:n], (a, *c[n][1:-1], b), *c[n + 1:]


def joined(curves: list[Curve]) -> tuple[list[Curve], int, float]:
    """Curves whose ends nearly meet, made to meet exactly; also how many corners that closed and the widest gap (mm).
    The curve that takes it worst keeps its end, and the others come to it."""
    curves, closed = list(curves), []
    new: dict[int, list[Point]] = {}
    for group in _corners(curves, JOIN):
        if len({i for i, _ in group}) < max(len(group), 2):  # one curve alone, or both ends of a tiny one
            continue
        i, k = max(group, key=lambda x: _stiff(curves[x[0]]))
        to = shapes.curve_ends(curves[i])[k]
        gaps = [math.dist(to, shapes.curve_ends(curves[i])[k]) for i, k in group]
        closed.append((group, to, max(gaps)))
        for (i, k), gap in zip(group, gaps):
            if gap > 0:
                new.setdefault(i, shapes.curve_ends(curves[i]))[k] = to
    for i, ends in new.items():
        c = _to_ends(curves[i], *ends)
        # an arc whose ends lie close together would swing far out for a small step of one of them
        if _stiff(curves[i]) < 3 or max(math.dist(shapes.curve_point(curves[i], k / 16), shapes.curve_point(c, k / 16)) for k in range(17)) < JOIN:
            curves[i] = c
    # less than 1e-4 mm is how numbers are rounded, not a gap
    widths = [gap for group, to, gap in closed if gap > 1e-4 and all(shapes.curve_ends(curves[i])[k] == to for i, k in group)]
    return curves, len(widths), max(widths, default=0.0)


def joints(curves: list[Curve], limit: int = 10) -> dict[str, Any]:
    """How many closed outlines the curves make, and the points that keep others from being closed: ends that meet nothing,
    and corners of more than two curves."""
    groups = _corners(curves, shapes.TOUCH)
    at = lambda g: [round(v, 4) + 0.0 for v in shapes.curve_ends(curves[g[0][0]])[g[0][1]]]
    node = {end: n for n, g in enumerate(groups) for end in g}
    with_ends = [i for i, c in enumerate(curves) if shapes.curve_ends(c)]
    runs = shapes.chains([((node[i, 0],), (node[i, 1],)) for i in with_ends]) if with_ends else []
    simple = {n for n, g in enumerate(groups) if len(g) == 2}
    closed = sum(all(node[with_ends[i], k] in simple for i in run for k in (0, 1)) for run in runs)
    out: dict[str, Any] = {"closed_outlines": closed + len(curves) - len(with_ends)}
    for key, found in (("open_ends", [g for g in groups if len(g) == 1]), ("branches", [g for g in groups if len(g) > 2])):
        if found:
            out[key] = [at(g) for g in found[:limit]]
            if len(found) > limit:
                out[f"{key}_count"] = len(found)
    return out


# ---------------------------------------------------------------------------------------------- the outline


def unit_of(name: Any) -> tuple[str, float] | None:
    """Name and mm of a unit as the caller gives it; None for 'auto'."""
    text = str(name or "auto").strip().lower()
    text = _SAME.get(text, text)
    if text == "auto":
        return None
    found = next((u for u in UNITS.values() if u[0].lower() == text), None)
    if found is None:
        raise SwError(f"units '{name}' is not known. Use 'auto' (what the file says), 'mm', 'cm', 'm', 'inch', 'ft' or 'mil'.")
    return found


def _listed(counts: Counter[str] | dict[str, int], limit: int = 12) -> str:
    rows = sorted(counts.items(), key=lambda x: -x[1])
    return ", ".join(f"{k} {n}" for k, n in rows[:limit]) + (f" and {len(rows) - limit} more" if len(rows) > limit else "")


def _size(box: tuple[float, float, float, float], k: float = 1.0) -> str:
    return " x ".join(f"{(b - a) * k:.4g}" for a, b in ((box[0], box[2]), (box[1], box[3])))


def outline(drawing: Drawing, layers: list[str] | None = None, units: Any = "auto", scale: float = 1.0, broken_lines: Any = "construction") -> Outline:
    """The curves of a drawing in mm, cleaned up for a sketch profile, and what there is to say about them. Bend, centre and
    hidden lines often lie on the layer of the outline (SolidWorks' own flat patterns have a single layer) and differ from it
    only by their line type, so what is not drawn with a continuous line is kept apart."""
    asked = unit_of(units)
    broken_lines = str(broken_lines or "construction").lower()
    if broken_lines not in ("construction", "skip", "solid"):
        raise SwError("broken_lines says what happens to shapes with a broken line type (bend, centre and hidden lines): 'construction', 'skip' or 'solid'.")
    if not isinstance(scale, (int, float)) or not math.isfinite(scale) or scale <= 0:
        raise SwError("scale is a number above 0.")
    code = drawing.header.get("$INSUNITS")
    given = UNITS.get(int(_float("header", 70, code))) if code else None
    unit, k = asked or given or ("", 1.0)
    reader = _Reader(drawing, layers, k * scale)
    reader.read(drawing.entities, _Frame())
    if layers is not None and (missing := [n for n in layers if n.casefold() not in reader.names]):
        raise SwError(f"it has no layer {', '.join(repr(n) for n in missing)}. Its layers with something on them: {_listed(reader.taken + reader.other_layers) or 'none'}.")
    ignored = dict(reader.ignored.most_common())
    parts, broken, apart = reader.parts, reader.broken, broken_lines
    if broken and (broken_lines == "solid" or broken_lines == "construction" and not parts):  # when nothing else is there, they are the outline
        parts, broken, apart = parts + broken, [], "solid"
    elif broken_lines == "skip":
        broken = []
    if not parts:
        held = [f"on other layers: {_listed(reader.other_layers)}" if reader.other_layers else "", f"not drawn: {_listed(ignored)}" if ignored else "",
                f"skipped for their line type: {_listed(reader.line_types)}" if reader.line_types else "",
                "blocks not expanded: " + "; ".join(f"{k} ({v})" for k, v in list(reader.blocks.items())[:8]) if reader.blocks else ""]
        raise SwError(f"there is nothing to draw{' on ' + ', '.join(layers) if layers else ''} (lines, arcs, circles, polylines, ellipses, splines and blocks of them). "
                      + ("The file holds " + "; ".join(filter(None, held)) + "." if any(held) else "The drawing is empty."))

    if not unit:
        box = shapes.curves_box(_curves(parts, 1.0))
        hint = {"0": "inches", "1": "metric"}.get(drawing.header.get("$MEASUREMENT", ""))
        raise SwError(f"it does not say in which unit it is drawn ($INSUNITS is {'0' if code == '0' else code + ', which is no usable unit' if code else 'missing'}), and that is not guessed: "
                      f"in mm the outline measures {_size(box)} mm, in inches {_size(box, 25.4)} mm. "
                      + (f"Its $MEASUREMENT says {hint}, which is only a hint. " if hint else "")
                      + "Find out or ask how large the part is, then give units:'mm' or units:'inch' (or 'cm', 'm', 'ft').")
    curves, dashes = _curves(parts, k * scale), _curves(broken, k * scale)
    if len(curves) + len(dashes) > MAX_PARTS:
        raise _too_many(f"{len(curves) + len(dashes)} segments", reader.taken)
    (curves, counts), (dashes, more) = without_repeats(curves), without_repeats(dashes)
    if len(curves) + len(dashes) > MAX_CURVES:
        raise _too_many(f"{len(curves) + len(dashes)} segments", reader.taken)
    if not curves:
        raise SwError(f"in {unit} everything in it is smaller than {JOIN} mm; look at units and scale.")
    curves, gaps, widest = joined(curves)
    box = shapes.curves_box(curves)

    r4 = lambda v: round(v, 4) + 0.0
    report: dict[str, Any] = {"units": unit if asked is None else f"{unit} (as asked{', but the file says ' + given[0] if given and given != asked else ''})",
                              "size": [r4(box[2] - box[0]), r4(box[3] - box[1])], "entities": sum(reader.taken.values()), "by_layer": dict(reader.taken.most_common())}
    for key, value in (("ignored", ignored), ("other_layers", dict(reader.other_layers.most_common())), ("blocks_not_expanded", reader.blocks),
                       *((key, counts[key] + more[key]) for key in ("dropped_duplicates", "dropped_zero_length", "merged_short_sides")),
                       ("closed_gaps", {"count": gaps, "widest": round(widest, 5)} if gaps else None), ("line_types", dict(reader.line_types.most_common()))):
        if value:
            report[key] = value
    loose = sum(c[0] == "through" for c in curves)
    levels = sorted(reader.heights)
    levels = [z for i, z in enumerate(levels) if not i or (z - levels[i - 1]) * k * scale > JOIN]
    notes = [text for text, true in (
        (f"the file's shapes lie at {len(levels)} heights ({', '.join(f'{z:g}' for z in levels[:5])}); all are drawn in one plane", len(levels) > 1),
        (f"{reader.wide} polylines are drawn with a width; their centre lines were taken", reader.wide),
        (f"{loose} splines are given only by points they go through; SolidWorks draws its own curve through them", loose),
        ({"construction": "what has a broken line type (bend, centre or hidden lines, as a rule) is construction geometry; broken_lines:'solid' makes it part of the outline, 'skip' leaves it out",
          "skip": "what has a broken line type was left out", "solid": "shapes with a broken line type are part of the outline; often those are bend, centre or hidden lines"}[apart], reader.line_types),
    ) if true]
    if notes:
        report["notes"] = notes
    return Outline(curves, dashes, report, box)


def _too_many(what: str, by_layer: Counter[str], so_far: str = "") -> SwError:
    return SwError(f"it would draw {what}; at most {MAX_CURVES} segments go into a sketch. Choose layers (entities on each{so_far}: {_listed(by_layer)}), or save only the outline as a DXF of its own.")


def pivot(box: tuple[float, float, float, float], origin: Any) -> Point:
    """The point of the drawing (mm) that is placed: its own 0,0, or the middle or lower left corner of the outline."""
    which: dict[str, Callable[[], Point]] = {"file": lambda: (0.0, 0.0), "center": lambda: ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2), "corner": lambda: (box[0], box[1])}
    key = str(origin or "file").strip().lower().replace("centre", "center")
    if key not in which:
        raise SwError("origin is the point of the drawing that goes to at: 'file' (its own 0,0), 'center' (the middle of the outline) or 'corner' (its lower left corner).")
    return which[key]()
