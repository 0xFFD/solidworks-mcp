"""What an STL or 3MF file holds: how many triangles, how large they are together and where they lie."""

from __future__ import annotations

import xml.etree.ElementTree as ET
import zipfile
from array import array
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

_CHUNK = 20000  # facets read at a time


@dataclass
class Mesh:
    triangles: int = 0
    low: list[float] = field(default_factory=lambda: [float("inf")] * 3)
    high: list[float] = field(default_factory=lambda: [float("-inf")] * 3)
    unit: str | None = None  # an STL does not say

    def add(self, axis: int, values: Iterable[float]) -> None:
        self.low[axis] = min(self.low[axis], min(values))
        self.high[axis] = max(self.high[axis], max(values))

    @property
    def size(self) -> list[float]:
        return [b - a for a, b in zip(self.low, self.high)] if self.triangles else [0.0] * 3


def read_mesh(path: Path) -> Mesh:
    return _read_3mf(path) if path.suffix.lower() == ".3mf" else _read_stl(path)


def _read_stl(path: Path) -> Mesh:
    out = Mesh()
    with path.open("rb") as f:
        head = f.read(84)
        count = int.from_bytes(head[80:84], "little")
        if path.stat().st_size != 84 + 50 * count:  # a binary file may begin with 'solid' as well, but has this size
            f.seek(0)
            corners = 0
            for line in f:
                words = line.split()
                if words[:1] == [b"vertex"]:
                    corners += 1
                    for axis in range(3):
                        out.add(axis, (float(words[1 + axis]),))
            out.triangles = corners // 3
            return out
        while data := f.read(50 * _CHUNK):
            n = len(data) // 50
            for corner in range(3):
                for axis in range(3):
                    # the same number of every facet, 50 bytes apart, picked out byte by byte: a mesh can have millions
                    at, column = 12 + 12 * corner + 4 * axis, bytearray(4 * n)
                    for k in range(4):
                        column[k::4] = data[at + k::50]
                    out.add(axis, array("f", bytes(column)))
        out.triangles = count
    return out


def _read_3mf(path: Path) -> Mesh:
    """All objects of the build plate, each where its transforms put it."""
    out = Mesh()
    vertices: dict[str, list[tuple[float, ...]]] = {}
    triangles: dict[str, int] = {}
    parts: dict[str, list[tuple[str, list[float]]]] = {}
    items: list[tuple[str, list[float]]] = []
    name = lambda tag: tag.rpartition("}")[2]
    with zipfile.ZipFile(path) as z, z.open(next(n for n in z.namelist() if n.lower().endswith(".model"))) as f:
        current = ""
        for event, e in ET.iterparse(f, events=("start", "end")):
            tag = name(e.tag)
            if event == "start":
                if tag == "model":
                    out.unit = e.get("unit", "millimeter")
                elif tag == "object":
                    current = e.get("id", "")
                    vertices[current], triangles[current], parts[current] = [], 0, []
                continue
            if tag == "vertex":
                vertices[current].append(tuple(float(e.get(a, 0)) for a in "xyz"))
            elif tag == "triangle":
                triangles[current] += 1
            elif tag in ("component", "item"):
                placed = (e.get("objectid", ""), [float(v) for v in e.get("transform", "1 0 0 0 1 0 0 0 1 0 0 0").split()])
                (items if tag == "item" else parts[current]).append(placed)
            if tag in ("vertex", "triangle"):
                e.clear()

    def place(key: str, transforms: list[list[float]]) -> None:
        out.triangles += triangles.get(key, 0)
        points = vertices.get(key) or []
        for m in transforms:
            points = [tuple(p[0] * m[i] + p[1] * m[3 + i] + p[2] * m[6 + i] + m[9 + i] for i in range(3)) for p in points]
        for axis in range(3 if points else 0):
            out.add(axis, [p[axis] for p in points])
        for child, m in parts.get(key, []):
            place(child, [m, *transforms])

    for key, m in items:
        place(key, [m])
    return out
