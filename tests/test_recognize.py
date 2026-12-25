"""Features read from geometry, picks in a picture and the selection: what can be tested without SolidWorks."""

from __future__ import annotations

import itertools
import math
import random
from types import SimpleNamespace

import guard
import pytest

from solidworks_mcp import geometry as g
from solidworks_mcp import registry
from solidworks_mcp import tools_inspect as ti
from solidworks_mcp import tools_recognize as rec
from solidworks_mcp import tools_select as sel
from solidworks_mcp.com import SW
from solidworks_mcp.config import Settings
from solidworks_mcp.errors import SwError
from solidworks_mcp.tools_recognize import Edge, Face, bolt_circle, fits, grouped, holes, outlines, unexplained


class Block:
    """A plate 200 x 100, 20 thick, top at y = 20, with faces and edges as they come out of SolidWorks. With halves=True
    round walls come in two halves, as in a STEP import."""

    def __init__(self, halves: bool = False):
        self.halves, self.faces, self.edges = halves, [], {}
        self.top = self.face("plane", [0, 20, 0], [0, 1, 0])
        self.bottom = self.face("plane", [0, 0, 0], [0, -1, 0])
        self.sides = self.walls([(-100, -50), (100, -50), (100, 50), (-100, 50)], 20, 0, self.top, self.bottom)

    def face(self, kind, point, axis=None, **more) -> int:
        self.faces.append(Face(kind, [float(c) for c in point], [float(c) for c in axis or []], **more))
        return len(self.faces) - 1

    def edge(self, kind, start, end, *faces, **info) -> int:
        k = len(self.edges)
        self.edges[k] = Edge(kind, [float(c) for c in start], [float(c) for c in end], list(faces), info=info)
        for f in set(faces):
            self.faces[f].edges.append(k)
        return k

    def walls(self, corners, y0, y1, above, below, inward=False) -> list[int]:
        """Flat faces round a rectangle in x, z, from the face above at y0 down to the one below at y1; `inward` for those
        of a pocket."""
        pairs = list(zip(corners, corners[1:] + corners[:1]))
        s = -1 if inward else 1
        out = [self.face("plane", [a[0], y1, a[1]], [s * (b[1] - a[1]) / math.dist(a, b), 0, s * (a[0] - b[0]) / math.dist(a, b)]) for a, b in pairs]
        for (a, b), w, before in zip(pairs, out, out[-1:] + out[:-1]):
            self.edge("line", [a[0], y0, a[1]], [b[0], y0, b[1]], above, w)
            self.edge("line", [a[0], y1, a[1]], [b[0], y1, b[1]], below, w)
            self.edge("line", [a[0], y0, a[1]], [a[0], y1, a[1]], before, w)
        return out

    def ring(self, x, z, y, r, above, below, inner_of=None) -> None:
        """The circle where two walls, or a wall and a flat face, meet. A wall is a list of its halves."""
        keys = []
        for n in range(2 if self.halves else 1):
            s = -1 if n else 1
            mid = [x, y, z + s * r] if self.halves else [x - r, y, z]
            end = [x - r, y, z] if self.halves else [x + r, y, z]
            keys.append(self.edge("circle", [x + r, y, z], end, above[n % len(above)], below[n % len(below)],
                                  center=[x, y, z], axis=[0, 1, 0], radius=r, mid=mid))
        for f in [inner_of] if inner_of is not None else []:
            self.faces[f].inner.append(keys)

    def wall(self, x, z, y0, r0, y1, r1, concave=True) -> list[int]:
        """A bore or cone about the vertical axis at (x, z), from (y0, r0) down to (y1, r1)."""
        n = 2 if self.halves else 1
        cone = abs(r0 - r1) > 1e-9
        out = [self.face("cone" if cone else "cylinder", [x, 0, z], [0, 1, 0], concave=concave, radius=0 if cone else r0,
                         slope=(r0 - r1) / (y0 - y1), span=2 * math.pi / n, ends=((y1, r1), (y0, r0))) for _ in range(n)]
        if n == 2:
            for s in (1, -1):
                self.edge("line", [x + s * r0, y0, z], [x + s * r1, y1, z], *out)
        return out

    def hole(self, x, z, *profile) -> list[int]:
        """A hole along (y, radius) points from the top face down; it is open at the bottom when it ends at y = 0."""
        above, made, opening = [self.top], [], self.top
        for (y0, r0), (y1, r1) in itertools.pairwise(profile):
            if y0 == y1:  # a step: the ring is made with the wall above and the wall below
                step = self.face("plane", [x, y0, z], [0, 1, 0])
                self.ring(x, z, y0, r0, above, [step])
                above, opening = [step], step
                continue
            w = self.wall(x, z, y0, r0, y1, r1)
            self.ring(x, z, y0, r0, above, w, opening)
            above, opening = w, None
            made += w
        y, r = profile[-1]
        if y == 0:
            self.ring(x, z, 0, r, above, [self.bottom], self.bottom)
        elif r > 0:
            floor = self.face("plane", [x, y, z], [0, 1, 0])
            self.ring(x, z, y, r, above, [floor])
        return made

    def prism(self, outline, y, up=False, end=None, rim=None) -> int:
        """Walls along a closed outline of (kind, start, end, info) in x, z from the top face (or `rim`) to height y, and
        the flat face there; none when it goes through. Returns that face."""
        rim = self.top if rim is None else rim
        y0 = self.faces[rim].point[1]
        end = self.face("plane", [0, y, 0], [0, 1, 0]) if end is None else end
        walls = []
        for kind, a, b, info in outline:
            if kind == "line":
                d = [b[0] - a[0], b[1] - a[1]]
                n = math.hypot(*d) * (1 if up else -1)
                walls.append(self.face("plane", [a[0], y, a[1]], [d[1] / n, 0, -d[0] / n]))
            else:
                walls.append(self.face("cylinder", [info["c"][0], 0, info["c"][1]], [0, 1, 0], concave=not up and "bulge" not in info, radius=info["r"],
                                       span=info.get("span", math.pi / 2),
                                       ends=((min(y, y0), info["r"]), (max(y, y0), info["r"]))))
        rings = {h: [] for h in (y0, y)}
        for (kind, a, b, info), w in zip(outline, walls):
            for h, f in ((y0, rim), (y, end)):
                more = {"center": [info["c"][0], h, info["c"][1]], "radius": info["r"], "axis": [0, 1, 0], "mid": [info["m"][0], h, info["m"][1]]} if info else {}
                rings[h].append(self.edge(kind, [a[0], h, a[1]], [b[0], h, b[1]], f, w, **more))
        for (_, _, b, _), w, v in zip(outline, walls, walls[1:] + walls[:1]):
            if w != v:
                self.edge("line", [b[0], y0, b[1]], [b[0], y, b[1]], w, v)
        self.faces[rim].inner.append(rings[y0])
        if end == self.bottom:
            self.faces[end].inner.append(rings[y])
        return end

    def read(self):
        return holes(self.faces, self.edges)

    def shapes(self):
        found, _ = self.read()
        return outlines(self.faces, self.edges, {f for h in found for f in h["own"]})

    def left(self):
        """What belongs to no feature and is not the plain outside: [(faces, first words of the reason)]."""
        found, skipped = self.read()
        pockets, bosses, unclear = self.shapes()
        used = {f for h in found for f in h["own"]} | {f for r in pockets + bosses for f in r["faces"]}
        return [(s["faces"], s["why"][:11]) for s in unexplained(self.faces, self.edges, used, {f for s in skipped + unclear for f in s["faces"]}, bosses)]


class Bricks(Block):
    """A body made of those boxes of a grid whose middle is in `solid`; flat faces only. Boxes may not meet in an edge alone."""

    def __init__(self, xs, ys, zs, solid):
        at = (xs, ys, zs)
        full = {c for c in itertools.product(*(range(len(v) - 1) for v in at)) if solid(*((v[i] + v[i + 1]) / 2 for v, i in zip(at, c)))}
        squares = {}
        for c, k, s in itertools.product(full, range(3), (0, 1)):
            if tuple(i + (2 * s - 1) * (n == k) for n, i in enumerate(c)) not in full:
                u, v = (n for n in range(3) if n != k)
                ring = [tuple(c[n] + {k: s, u: a, v: b}[n] for n in range(3)) for a, b in ((0, 0), (1, 0), (1, 1), (0, 1))]
                squares[k, s, ring[0]] = {frozenset(p) for p in zip(ring, ring[1:] + ring[:1])}
        self.faces, self.edges = [], {}
        while squares:
            (k, s, c), border = squares.popitem()
            while more := next((q for q, lines in squares.items() if q[:2] == (k, s) and q[2][k] == c[k] and lines & border), None):
                border ^= squares.pop(more)
            loops = []
            while border:
                loop = {border.pop()}
                while more := {e for e in border if any(e & o for o in loop)}:
                    loop |= more
                    border -= more
                loops.append(sorted(loop, key=sorted))
            loops.sort(key=lambda loop: -sum(max(p[n] for e in loop for p in e) - min(p[n] for e in loop for p in e) for n in range(3)))
            place = lambda p: [float(v[i]) for v, i in zip(at, p)]
            f = self.face("plane", place(c), [(2 * s - 1) * (n == k) for n in range(3)], edges=[e for loop in loops for e in loop], inner=loops[1:])
            for e in self.faces[f].edges:
                self.edges.setdefault(e, Edge("line", *map(place, sorted(e)))).faces.append(f)


def rounded(x0, z0, x1, z1, r):
    """The outline of a rectangle with rounded corners."""
    s = r * (1 - math.sqrt(0.5))
    corner = lambda a, b, c, m: ("circle", a, b, {"c": c, "r": r, "m": m})
    return [
        ("line", (x0 + r, z0), (x1 - r, z0), {}), corner((x1 - r, z0), (x1, z0 + r), (x1 - r, z0 + r), (x1 - s, z0 + s)),
        ("line", (x1, z0 + r), (x1, z1 - r), {}), corner((x1, z1 - r), (x1 - r, z1), (x1 - r, z1 - r), (x1 - s, z1 - s)),
        ("line", (x1 - r, z1), (x0 + r, z1), {}), corner((x0 + r, z1), (x0, z1 - r), (x0 + r, z1 - r), (x0 + s, z1 - s)),
        ("line", (x0, z1 - r), (x0, z0 + r), {}), corner((x0, z0 + r), (x0 + r, z0), (x0 + r, z0 + r), (x0 + s, z0 + s)),
    ]


def polygon(*pts):
    return [("line", a, b, {}) for a, b in zip(pts, pts[1:] + pts[:1])]


@pytest.mark.parametrize("halves", [False, True])
def test_holes_as_a_machinist_would_give_them(halves):
    b = Block(halves)
    b.hole(10, 0, (20, 5.5), (13.6, 5.5), (13.6, 3.3), (0, 3.3))  # counterbore 11 x 6.4 on 6.6 through
    b.hole(30, 0, (20, 2.5), (8, 2.5), (8 - 2.5 / math.tan(math.radians(59)), 0))  # 5 x 12 with a drill point
    b.hole(50, 0, (20, 6), (16.75, 2.75), (0, 2.75))  # countersink 12 x 90 deg on 5.5: (12 - 5.5) / 2 = 3.25 deep
    b.hole(70, 0, (20, 4), (15, 4))
    found, skipped = b.read()
    assert skipped == [] and len(found) == 4
    cb, blind, csk, flat = found
    assert all(h["direction"] == pytest.approx([0, -1, 0]) for h in found)
    assert [cb["kind"], cb["through"]] == ["counterbore", True] and cb["at"] == pytest.approx([10, 20, 0])
    assert [cb["diameter"], cb["head_diameter"], cb["head_depth"], cb["depth"]] == pytest.approx([6.6, 11, 6.4, 20])
    assert [blind["kind"], blind["through"], blind["bottom"]] == ["plain", False, "118 deg point"]
    assert [blind["diameter"], blind["depth"]] == pytest.approx([5, 12])
    assert csk["kind"] == "countersink" and [csk["diameter"], csk["head_diameter"], csk["head_angle"], csk["depth"]] == pytest.approx([5.5, 12, 90, 20])
    assert [flat["kind"], flat["through"], flat["bottom"]] == ["plain", False, "flat"] and flat["depth"] == pytest.approx(5)
    assert [len(h["faces"]) for h in found] == [n * (2 if halves else 1) for n in (2, 2, 2, 1)]
    assert b.shapes() == ([], [], [])  # no hole is a pocket as well


def test_broken_edges_steps_and_tapers():
    b = Block()
    b.hole(0, 0, (20, 6), (19, 5), (1, 5), (0, 6))  # 1 mm chamfers at both ends are no screw heads
    b.hole(30, 0, (20, 8), (16, 8), (16, 5), (10, 5), (10, 3), (0, 3))
    b.hole(60, 0, (20, 7), (0, 6))
    b.hole(90, 0, (20, 4), (18, 4), (18, 5), (16, 5), (16, 4), (4, 4))  # a groove for a retaining ring in a blind bore
    found, _ = b.read()
    plain, stepped, tapered, grooved = found
    assert plain["kind"] == "plain" and plain["chamfer"] == pytest.approx({"diameter": 12, "angle": 90}) == plain["far_chamfer"]
    assert plain["diameter"] == pytest.approx(10) and plain["through"] is True
    assert stepped["kind"] == "stepped" and [list(s.values()) for s in stepped["steps"]] == [pytest.approx(v) for v in ([16, 0, 4], [10, 4, 10], [6, 10, 20])]
    assert tapered["kind"] == "tapered" and [tapered["diameter"], tapered["head_diameter"]] == pytest.approx([12, 14])
    assert tapered["head_angle"] == pytest.approx(2 * math.degrees(math.atan(1 / 20)))
    assert grooved["kind"] == "stepped" and grooved["through"] is False and grooved["depth"] == pytest.approx(16)
    assert grooved["steps"][1] == pytest.approx({"diameter": 10, "from": 2, "to": 4})


def test_what_is_no_hole():
    b = Block()
    b.prism(rounded(-40, -10, -10, 10, 3), 14)  # its corners are quarter cylinders
    b.wall(50, 0, 20, 8, 0, 8, concave=False)  # a shaft
    cavity = b.wall(80, 0, 15, 5, 5, 5)
    for y, n in ((15, -1), (5, 1)):
        b.ring(80, 0, y, 5, cavity, [b.face("plane", [80, y, 0], [0, n, 0])])
    found, skipped = b.read()
    assert found == [] and [s["why"][:20] for s in skipped] == ["a cavity inside the "]


def test_a_keyway_leaves_the_bore_a_hole():
    b = Block()
    b.faces[(w := b.hole(0, 0, (20, 10), (0, 10))[0])].span = math.radians(325)
    b.edge("line", [9.5, 20, 3], [9.5, 0, 3], w, b.face("plane", [9.5, 0, 3], [0, 0, -1]))  # its side joins both rims, and is no rim itself
    (h,), _ = b.read()
    assert h["wall_deg"] == pytest.approx(325) and h["through"] is True and h["depth"] == pytest.approx(20)
    b.faces[w].span = math.pi  # the end of a slot
    assert b.read() == ([], [])


def test_ring_groove_round_a_hole():
    """An O-ring groove is concentric with the hole in its middle and opens into the same face; it is a feature of its own."""
    b = Block()
    b.hole(0, 0, (20, 3), (0, 3))
    outer = b.wall(0, 0, 20, 15, 17.6, 15)
    inner = b.wall(0, 0, 20, 12, 17.6, 12, concave=False)
    floor = b.face("plane", [0, 17.6, 0], [0, 1, 0])
    b.ring(0, 0, 20, 15, [b.top], outer, b.top)
    b.ring(0, 0, 17.6, 15, outer, [floor])
    b.ring(0, 0, 17.6, 12, inner, [floor], floor)
    b.ring(0, 0, 20, 12, [b.top], inner)
    plain, groove = b.read()[0]
    assert plain["kind"] == "plain" and plain["diameter"] == pytest.approx(6)
    assert groove["kind"] == "ring_groove" and [groove["diameter"], groove["inner_diameter"], groove["depth"]] == pytest.approx([30, 24, 2.4])
    assert groove["faces"] == [*outer, *inner] and b.shapes() == ([], [], [])


def test_fillets_at_the_floor_and_at_the_mouth():
    b = Block()
    w = b.wall(0, 0, 19, 10, 12, 10)  # 20 wide, 10 deep, R2 in the corner and R1 at the mouth
    mouth, corner = (b.face("torus", [0, y, 0], [0, 1, 0], radius=big, minor=r, concave=c) for y, big, r, c in ((19, 11, 1, False), (12, 8, 2, True)))
    floor = b.face("plane", [0, 10, 0], [0, 1, 0])
    b.ring(0, 0, 20, 11, [b.top], [mouth], b.top)
    b.ring(0, 0, 19, 10, [mouth], w)
    b.ring(0, 0, 12, 10, w, [corner])
    b.ring(0, 0, 10, 8, [corner], [floor])
    (h,), _ = b.read()
    assert [h["kind"], h["through"], h["bottom"]] == ["plain", False, "rounded"]
    assert [h["diameter"], h["depth"], h["corner_radius"], h["edge_radius"]] == pytest.approx([20, 10, 2, 1]) and h["at"] == pytest.approx([0, 20, 0])


def test_holes_in_round_and_slanted_faces():
    """A radial hole through one wall of a tube 40 x 5: its depth is the wall thickness, measured on its axis."""
    b = Block()
    tube = [b.face("cylinder", [0, 0, 0], [0, 0, 1], radius=20), b.face("cylinder", [0, 0, 0], [0, 0, 1], radius=15, concave=True, span=2 * math.pi, ends=((-50, 15), (50, 15)))]
    low = [math.sqrt(r * r - 16) for r in (20, 15)]  # where the rim of a hole of 8 is lowest on each surface
    w = b.face("cylinder", [0, 0, 0], [0, 1, 0], concave=True, radius=4, span=2 * math.pi, ends=((low[1], 4), (20, 4)))
    for y, f in zip(low, tube):
        b.edge("other", [4, y, 0], [4, y, 0], f, w)
    under = b.face("cylinder", [0, 0, 0], [0, 1, 0], concave=True, radius=3, span=2 * math.pi, ends=((-20, 3), (-math.sqrt(15**2 - 9), 3)))
    for r, f in zip((20, 15), tube):
        b.edge("other", [3, -math.sqrt(r * r - 9), 0], [3, -math.sqrt(r * r - 9), 0], f, under)
    slanted = b.face("plane", [100, 20, 0], [math.sin(0.2), math.cos(0.2), 0])
    v = b.wall(100, 0, 20 + 5 * math.tan(0.2), 5, 0, 5)
    b.edge("other", [105, 20 - 5 * math.tan(0.2), 0], [105, 20 - 5 * math.tan(0.2), 0], slanted, v[0])
    b.ring(100, 0, 0, 5, v, [b.bottom], b.bottom)
    found = {round(h["diameter"]): h for h in b.read()[0]}
    assert found[8]["through"] is True and found[8]["at"] == pytest.approx([0, 20, 0]) and found[8]["depth"] == pytest.approx(5)
    assert [*found[6]["at"], *found[6]["direction"]] == pytest.approx([0, -20, 0, 0, 1, 0]) and found[6]["depth"] == pytest.approx(5)  # from below, not from inside
    # a through hole of one width is given from its upper end, here the slanted face, where its axis goes through it
    assert found[10]["at"] == pytest.approx([100, 20, 0]) and found[10]["depth"] == pytest.approx(20)


def test_pockets_slots_and_bosses():
    b = Block()
    floor = b.prism(rounded(-60, -10, -20, 10, 3), 12)
    b.prism(polygon((0, -5), (24, -5), (24, 9), (0, 9)), 0, end=b.bottom)
    b.prism([("line", (45, 4), (65, 4), {}), ("circle", (65, 4), (65, -4), {"c": (65, 0), "r": 4, "m": (69, 0)}),
             ("line", (65, -4), (45, -4), {}), ("circle", (45, -4), (45, 4), {"c": (45, 0), "r": 4, "m": (41, 0)})], 15)
    ring = [("circle", (90, 0), (90, 0), {"c": (84, 0), "r": 6, "m": (78, 0), "span": 2 * math.pi})]
    b.prism(ring, 29, up=True)
    b.prism(polygon((-50, -4), (-40, -4), (-40, 2), (-46, 2), (-46, 4), (-50, 4)), 18, up=True, rim=floor)  # an island in the first pocket
    pockets, bosses, skipped = b.shapes()
    assert skipped == [] and [p["shape"] for p in pockets] == ["rectangle", "rectangle", "slot"] and [p["shape"] for p in bosses] == ["circle", "other"]
    first, window, slot = pockets
    assert first["size"] == pytest.approx([40, 20]) and [first["corner_radius"], first["depth"]] == pytest.approx([3, 8])
    assert first["through"] is False and first["end_face"] == floor and first["centre"] == pytest.approx([-40, 20, 0]) and len(first["faces"]) == 9
    assert window["through"] is True and window["end_face"] is None and window["corner_radius"] == 0 and window["centre"] == pytest.approx([12, 20, 2])
    assert slot["size"] == pytest.approx([28, 8]) and slot["depth"] == pytest.approx(5) and slot["centre"] == pytest.approx([55, 20, 0])
    assert bosses[0]["diameter"] == pytest.approx(12) and bosses[0]["height"] == pytest.approx(9) and "size" not in bosses[0]
    assert bosses[1]["size"] == pytest.approx([10, 8]) and bosses[1]["height"] == pytest.approx(6) and bosses[1]["rim_face"] == floor


def test_groups_and_bolt_circles():
    b = Block()
    for x, z in ((50, 30), (50, -30), (-50, 30), (-50, -30)):
        b.hole(x, z, (20, 3.3), (0, 3.3))
    b.hole(0, 0, (20, 3.3), (10, 3.3))
    four, one = grouped(b.read()[0])
    assert len(four["holes"]) == 4 and len(one["holes"]) == 1 and one["size"]["through"] is False
    assert bolt_circle([h["at"] for h in four["holes"]]) is None  # one radius, but sides of 60 and 100
    six = [[25 * math.cos(math.radians(60 * n + 7)) + 3, 20, 25 * math.sin(math.radians(60 * n + 7))] for n in range(6)]
    assert bolt_circle(six)["diameter"] == pytest.approx(50) and bolt_circle(six)["centre"] == pytest.approx([3, 20, 0])
    assert bolt_circle(six[:5]) is None and bolt_circle(six[:2]) is None
    assert bolt_circle([six[n] for n in (0, 2, 4)])["diameter"] == pytest.approx(50)


def test_usual_screws_for_a_hole():
    assert fits(6.6) == ["M6 clearance, normal"] and fits(5.0) == ["M6 tap drill"] and fits(7.35) == []
    assert fits(3.302) == ["M4 tap drill"]


def test_arcs_are_measured_all_the_way_round():
    half = Edge("circle", [5.0, 0, 0], [-5.0, 0, 0], info={"center": [0, 0, 0], "axis": [0, 1, 0], "radius": 5, "mid": [0, 0, 5]})
    assert max(p[2] for p in half.points()) == pytest.approx(5) and min(p[2] for p in half.points()) == pytest.approx(0)
    whole = Edge("circle", [5.0, 0, 0], [5.0, 0, 0], info={"center": [0, 0, 0], "axis": [0, 1, 0], "radius": 5, "mid": [-5, 0, 0]})
    assert [f(p[2] for p in whole.points()) for f in (min, max)] == pytest.approx([-5, 5])


def test_an_edge_of_a_circle_reaches_as_far_as_its_side():
    arc = Edge("circle", [3.0, 0, 4.0], [3.0, 0, -4.0], info={"center": [0, 0, 0], "axis": [0, 1, 0], "radius": 5, "mid": [5, 0, 0]})
    assert arc.reach([1, 0, 0]) == pytest.approx((3, 5)) and arc.reach([0, 0, 1]) == pytest.approx((-4, 4))
    over = arc.reach([0.6, 0, 0.8])  # from the start, which lies right in that direction, to the other end
    assert over == pytest.approx((3 * 0.6 - 4 * 0.8, 5), abs=1e-12)


def slanting(b, wall, y, deg, r=2.0, first=0, bore=10.0):
    """A hole of radius r that leaves the bore of `wall` (about x = z = 0) at height y and rises at `deg`; its mouth is
    read from point `first` of 72 on. It goes on into the solid and has a flat floor there."""
    c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    mouth = []
    for n in range(73):
        t = (n + first) * math.pi / 36
        x, z = math.sqrt(bore**2 - (r * math.sin(t)) ** 2), r * math.sin(t)
        along = (x - bore + r * math.cos(t) * s) / c
        mouth.append([x, y + along * s + r * math.cos(t) * c, z])
    w = b.face("cylinder", [bore, y, 0], [c, s, 0], concave=True, radius=r, span=2 * math.pi, ends=((0, r), (20, r)))
    b.edge("other", mouth[0], mouth[0], wall, w, points=mouth)
    end = [bore + 20 * c, y + 20 * s, 0]
    b.edge("circle", [*end[:2], r], [*end[:2], r], w, b.face("plane", end, [-c, -s, 0]), center=end, axis=[c, s, 0], radius=r, mid=[*end[:2], -r])


@pytest.mark.parametrize("deg", [30, 45, 60, -45])
def test_an_oil_hole_does_not_change_the_bore(deg):
    """The axis of the bore goes through the surface of the oil hole beyond the end of the bore, which is not where it ends."""
    for first, through in itertools.product((0, 18, 40), (True, False)):
        b = Block()
        (w,) = b.hole(0, 0, (20, 10), (0 if through else 5, 10))
        slanting(b, w, 16 if deg < 0 else 9, deg, first=first)
        bore = next(h for h in b.read()[0] if h["diameter"] == 20)
        assert [bore["depth"], bore["through"], bore["at"]] == [pytest.approx(20 if through else 15), through, pytest.approx([0, 20, 0])]


def test_a_floor_that_another_hole_cuts_into():
    b = Block()
    (w,) = b.hole(0, 0, (20, 10), (12, 10))
    floor = b.faces[-1]
    cross = b.face("cylinder", [0, 12, 9], [1, 0, 0], concave=True, radius=2, span=math.pi, ends=((-4, 2), (4, 2)))
    k = floor.edges.pop()  # the round line at the floor: now an arc, and a curve over the wall of the other hole
    x, z = math.sqrt(100 - 49), 7
    b.faces[w].edges.remove(k)
    del b.edges[k]
    b.edges[k] = Edge("circle", [x, 12, z], [-x, 12, z], [w, len(b.faces) - 2], info={"center": [0, 12, 0], "axis": [0, 1, 0], "radius": 10, "mid": [0, 12, -10]})
    b.edges["over"] = Edge("other", [-x, 12, z], [x, 12, z], [w, cross], info={"points": [[-x, 12, z], [0, 14, 10], [x, 12, z]]})
    for f, keys in ((b.faces[w], [k, "over"]), (floor, [k]), (b.faces[cross], ["over"])):
        f.edges += keys
    (h,) = [h for h in b.read()[0] if h["diameter"] == 20]
    assert [h["through"], h["bottom"], h["depth"]] == [False, "flat", pytest.approx(8)]


def relieved(x, z, r):
    """The outline of a rectangle 2x by 2z with round reliefs about its corners, as a cutter leaves them."""
    out, last = [], (-x + r, -z)
    for n, (sx, sz) in enumerate([(1, -1), (1, 1), (-1, 1), (-1, -1)]):
        c = (sx * x, sz * z)
        a, b = ((c[0] - sx * r, c[1]), (c[0], c[1] - sz * r))[:: -1 if n % 2 else 1]
        out += [("line", last, a, {}), ("circle", a, b, {"c": c, "r": r, "m": (c[0] + sx * r * math.sqrt(0.5), c[1] + sz * r * math.sqrt(0.5)), "span": 1.5 * math.pi})]
        last = b
    return out


def bent_slot(big, width, start, turn):
    """The outline of a slot along an arc about (0, 0), angles in deg."""
    at = lambda r, deg: (r * math.cos(math.radians(deg)), r * math.sin(math.radians(deg)))
    far, h = start + turn, width / 2
    end = lambda deg, side: {"c": at(big, deg), "r": h, "span": math.pi, "m": tuple(p + q for p, q in zip(at(big, deg), at(h, deg + side)))}
    side = lambda r, **more: {"c": (0, 0), "r": r, "span": math.radians(turn), "m": at(r, start + turn / 2)} | more
    return [("circle", at(big + h, start), at(big + h, far), side(big + h)), ("circle", at(big + h, far), at(big - h, far), end(far, 90)),
            ("circle", at(big - h, far), at(big - h, start), side(big - h, bulge=True)), ("circle", at(big - h, start), at(big + h, start), end(start, -90))]


def test_pockets_whose_corners_are_round_enough_for_holes():
    """They are listed as pockets and as holes, and the pocket says so."""
    b = Block()
    b.prism(relieved(20, 10, 2), 12)
    q = math.sqrt(27)  # a keyhole: 12 across, with a slot of 6 to x = 33
    b.prism([("line", (q, -3), (30, -3), {}), ("circle", (30, -3), (30, 3), {"c": (30, 0), "r": 3, "m": (33, 0), "span": math.pi}), ("line", (30, 3), (q, 3), {}),
             ("circle", (q, 3), (q, -3), {"c": (0, 0), "r": 6, "m": (-6, 0), "span": math.radians(300)})], 14)
    found, skipped = b.read()
    assert skipped == [] and [[round(h["diameter"], 6), round(h["wall_deg"], 6), round(h["depth"], 6)] for h in found] == [[4, 270, 8]] * 4 + [[12, 300, 6]]
    (bone, key), bosses, _ = b.shapes()
    assert bosses == [] and all("listed as one too" in p["note"] and p["shape"] == "other" and p["through"] is False for p in (bone, key))
    assert [*bone["size"], bone["depth"], *key["size"], key["depth"]] == pytest.approx([44, 24, 8, 39, 12, 6])
    assert key["centre"] == pytest.approx([13.5, 20, 0]) and b.left() == []


def test_a_bore_that_keyways_cut_apart():
    b, q = Block(), math.sqrt(91)
    turn = 180 - 2 * math.degrees(math.asin(0.3))
    arc = lambda s: ("circle", (s * q, s * 3), (-s * q, s * 3), {"c": (0, 0), "r": 10, "m": (0, s * 10), "span": math.radians(turn)})
    b.prism([arc(1), *polygon((-q, 3), (-12.5, 3), (-12.5, -3), (-q, -3))[:3], arc(-1), *polygon((q, -3), (12.5, -3), (12.5, 3), (q, 3))[:3]], 0, end=b.bottom)
    (h,), skipped = b.read()
    assert [h["diameter"], h["depth"], h["wall_deg"], h["through"]] == pytest.approx([20, 20, 2 * turn, True]) and skipped == [] and len(h["faces"]) == 2
    (p,) = b.shapes()[0]
    assert sorted(p["size"]) == pytest.approx([20, 25]) and "listed as one too" in p["note"]


@pytest.mark.parametrize("slots", [[(0, 80), (120, 80), (240, 80)], [(0, 200)], [(90, 300)]])
def test_slots_along_an_arc_are_pockets(slots):
    """Their outer walls lie on one cylinder and can go round almost fully, but what lies in the middle is material."""
    b = Block()
    for start, turn in slots:
        b.prism(bent_slot(30, 8, start, turn), 14)
    assert b.read() == ([], [])
    pockets, bosses, skipped = b.shapes()
    assert [[p["shape"], round(p["depth"], 6)] for p in pockets] == [["other", 6]] * len(slots) and bosses == skipped == b.left() == []


def test_a_hole_with_a_flat_side():
    b = Block()
    b.prism([("circle", (8, 6), (8, -6), {"c": (0, 0), "r": 10, "m": (-10, 0), "span": 2 * math.pi - 2 * math.acos(0.8)}), ("line", (8, -6), (8, 6), {})], 0, end=b.bottom)
    (h,), _ = b.read()
    assert [h["diameter"], h["nearest_wall"], h["wall_deg"]] == pytest.approx([20, 8, 360 - 2 * math.degrees(math.acos(0.8))]) and "D-shaped" in h["note"]


def test_a_recess_with_a_hole_through_its_wall():
    """A recess of 18 x 4 and a hole of 8 right through, 7 mm beside its middle: nothing stands in the recess."""
    b = Block()
    x = (81 - 16 + 49) / 14  # where the two circles meet
    z = math.sqrt(81 - x * x)
    span = 2 * math.pi - 2 * math.acos(x / 9)
    recess = b.face("cylinder", [0, 0, 0], [0, 1, 0], concave=True, radius=9, span=span, ends=((16, 9), (20, 9)))
    hole = b.face("cylinder", [7, 0, 0], [0, 1, 0], concave=True, radius=4, span=2 * math.pi, ends=((0, 4), (20, 4)))
    floor = b.face("plane", [0, 16, 0], [0, 1, 0])
    arc = lambda y, s, c, r, far, *between: b.edge("circle", [x, y, s * z], [x, y, -s * z], *between, center=[c, y, 0], axis=[0, 1, 0], radius=r, mid=[far, y, 0])
    b.faces[b.top].inner.append([arc(20, 1, 0, 9, -9, b.top, recess), arc(20, -1, 7, 4, 11, b.top, hole)])
    arc(16, 1, 0, 9, -9, floor, recess)
    arc(16, -1, 7, 4, 3, floor, hole)
    for s in (-1, 1):
        b.edge("line", [x, 20, s * z], [x, 16, s * z], recess, hole)
    b.ring(7, 0, 0, 4, [hole], [b.bottom], b.bottom)
    (wide, narrow), skipped = b.read()
    assert [wide["diameter"], wide["depth"], wide["wall_deg"], narrow["diameter"], narrow["depth"]] == pytest.approx([18, 4, math.degrees(span), 8, 20])
    assert [wide["through"], narrow["through"]] == [False, True] and "nearest_wall" not in wide and skipped == [] and b.shapes() == ([], [], [])


def test_a_post_that_stands_out_of_its_groove():
    b = Block()
    outer, inner = b.wall(0, 0, 20, 15, 17.6, 15), b.wall(0, 0, 30, 12, 17.6, 12, concave=False)
    floor, top = b.face("plane", [0, 17.6, 0], [0, 1, 0]), b.face("plane", [0, 30, 0], [0, 1, 0])
    b.ring(0, 0, 20, 15, [b.top], outer, b.top)
    b.ring(0, 0, 17.6, 15, outer, [floor])
    b.ring(0, 0, 17.6, 12, inner, [floor], floor)
    b.ring(0, 0, 30, 12, inner, [top])
    (h,), _ = b.read()
    assert [h["kind"], h["diameter"], h["inner_diameter"], h["depth"]] == ["ring_groove", *(pytest.approx(v) for v in (30, 24, 2.4))]
    assert "rises 10 mm above" in h["note"]
    pockets, (post,), _ = b.shapes()
    assert pockets == [] and [post["diameter"], post["height"]] == pytest.approx([24, 12.4]) and b.left() == []


def test_a_hole_with_a_ball_end():
    b = Block()
    w = b.wall(0, 0, 20, 5, 10, 5)
    b.ring(0, 0, 20, 5, [b.top], w, b.top)
    b.ring(0, 0, 10, 5, w, [b.face("sphere", [0, 10, 0], radius=5, concave=True)])
    (h,), _ = b.read()
    assert [h["bottom"], h["through"]] == ["ball", False] and [h["diameter"], h["depth"], h["ball_radius"]] == pytest.approx([10, 10, 5]) and "corner_radius" not in h


def test_floors_at_several_heights():
    xs, zs = (-50, -20, 0, 20, 50), (-30, -10, 10, 30)
    b = Bricks(xs, (0, 8, 15, 20), zs, lambda x, y, z: not (abs(x) < 20 and abs(z) < 10 and y > (15 if x < 0 else 8)))
    ((p,), bosses, skipped), left = b.shapes(), b.left()
    assert [*sorted(p["size"]), p["depth"]] == pytest.approx([20, 40, 12]) and p["levels"] == [5, 12] and p["through"] is False and "note" not in p
    assert bosses == skipped == left == []
    b = Bricks((-50, -10, 0, 10, 50), (0, 20, 30, 50), zs, lambda x, y, z: y < 20 or abs(z) < 10 and (-10 < x < 0 and y < 30 or 0 < x < 10))
    _, (boss,), _ = b.shapes()
    assert boss["height"] == pytest.approx(30) and boss["levels"] == [10, 30] and boss["odd"] == b.left() == []


def test_a_rounded_corner_at_the_floor_of_a_pocket():
    b = Block()
    floor = b.face("plane", [0, 8, 0], [0, 1, 0])
    ends = {x: b.face("plane", [x, 8, 0], [-x / 20, 0, 0]) for x in (-20, 20)}
    rim = []
    for s in (-1, 1):  # the long walls, z = -10 and 10, with a fillet of 3 at the floor
        wall, fillet = b.face("plane", [0, 11, 10 * s], [0, 0, -s]), b.face("cylinder", [0, 11, 7 * s], [1, 0, 0], concave=True, radius=3, span=math.pi / 2, ends=((-20, 3), (20, 3)))
        rim.append(b.edge("line", [-20, 20, 10 * s], [20, 20, 10 * s], b.top, wall))
        b.edge("line", [-20, 11, 10 * s], [20, 11, 10 * s], wall, fillet)
        b.edge("line", [-20, 8, 7 * s], [20, 8, 7 * s], fillet, floor)
        for x, end in ends.items():
            b.edge("line", [x, 20, 10 * s], [x, 11, 10 * s], wall, end)
            b.edge("circle", [x, 11, 10 * s], [x, 8, 7 * s], fillet, end, center=[x, 11, 7 * s], axis=[1, 0, 0], radius=3, mid=[x, 11 - 3 * math.sqrt(0.5), (7 + 3 * math.sqrt(0.5)) * s])
    for x, end in ends.items():
        rim.append(b.edge("line", [x, 20, -10], [x, 20, 10], b.top, end))
        b.edge("line", [x, 8, -7], [x, 8, 7], floor, end)
    b.faces[b.top].inner.append(rim)
    (p,), _, _ = b.shapes()
    assert [*p["size"], p["depth"], p["floor_radius"]] == pytest.approx([40, 20, 12, 3]) and p["shape"] == "rectangle" and not {"note", "levels"} & p.keys()


@pytest.mark.parametrize(("down", "half"), [(False, 15), (True, 15), (False, 5)])
def test_a_pocket_that_widens_below_its_opening_is_not_open_at_both_ends(down, half):
    """With half = 5 two walls of the opening go on down to the floor of the chamber."""
    wide = lambda x, y, z: 8 < y < 15 and abs(x) < 20 and abs(z) < half
    b = Bricks((-50, -20, -10, 10, 20, 50), (0, 8, 15, 20) if not down else (0, 5, 12, 20), (-40, -15, -5, 5, 15, 40),
               lambda x, y, z: not (wide(x, y if not down else 20 - y, z) or (y > 14 if not down else y < 6) and abs(x) < 10 and abs(z) < 5))
    (p,), bosses, skipped = b.shapes()
    assert p["through"] is False and [*p["size"], p["depth"]] == pytest.approx([20, 10, 5]) and "closed chamber that goes down to 12 mm" in p["note"]
    ((chamber, why),) = b.left()  # its floor, ceiling and four walls, or its floor, two ceilings and two walls
    assert len(chamber) == (6 if half == 15 else 5) and not set(chamber) & set(p["faces"]) and why == "a step, an " and bosses == skipped == []


def test_what_is_cut_into_the_side_of_a_boss():
    """A notch from y = 30 to 40 in a boss from 20 to 50: its floor is no second top of the boss."""
    b = Bricks((-50, -10, 10, 50), (0, 20, 30, 40, 50), (-40, -10, 5, 10, 40), lambda x, y, z: y < 20 or abs(x) < 10 and abs(z) < 10 and not (30 < y < 40 and z > 5))
    _, (boss,), _ = b.shapes()
    ((*notch,),) = boss["odd"]
    assert sorted(b.faces[f].axis for f in notch) == [[0, -1, 0], [0, 0, 1], [0, 1, 0]] and boss["height"] == pytest.approx(30)
    assert "levels" not in boss and "3 of its faces are sloped" in boss["note"]


def test_every_face_is_accounted_for():
    count = lambda b: [len(faces) for faces, _ in b.left()]
    assert count(Block()) == [] and count(Bricks((0, 1), (0, 1), (0, 1), lambda *q: True)) == []
    corner = Bricks((0, 5, 50), (0, 5, 40), (0, 20), lambda x, y, z: x < 5 or y < 5)
    ((faces, _),) = corner.left()
    assert sorted((corner.faces[f].axis, corner.faces[f].point[k]) for f, k in zip(faces, (0, 1) if corner.faces[faces[0]].axis[0] else (1, 0))) == [([0, 1, 0], 5), ([1, 0, 0], 5)]
    assert count(Bricks((0, 100), (0, 12, 20), (0, 35, 45, 80), lambda x, y, z: y < 12 or not 35 < z < 45)) == [3]  # a slot open at both ends
    assert count(Bricks((0, 10, 20, 30), (0, 10, 20, 30), (0, 10, 20, 30), lambda *q: any(not 10 < c < 20 for c in q))) == [6]  # a void
    mouth = lambda x, y, z: not (y > 15 and abs(x) < 5 or 8 < y < 15 and abs(x) < 10)  # a T-slot: also the sides of its mouth
    assert count(Bricks((-50, -10, -5, 5, 10, 50), (0, 8, 15, 20), (0, 40), mouth)) == [7]
    b = Block()  # a pin on a shaft: the shaft is plain outside, the pin is said to be there
    shaft = b.face("cylinder", [0, 0, 200], [1, 0, 0], radius=15)
    low = math.sqrt(15**2 - 6**2)
    pin = b.face("cylinder", [40, 0, 200], [0, 1, 0], radius=6)
    b.edge("other", [46, 15, 200], [46, 15, 200], shaft, pin, points=[[46, 15, 200], [40, low, 206], [34, 15, 200], [40, low, 194], [46, 15, 200]])
    for x, n in ((0, -1), (80, 1)):
        b.edge("circle", [x, 15, 200], [x, 15, 200], shaft, b.face("plane", [x, 0, 200], [n, 0, 0]), center=[x, 0, 200], axis=[1, 0, 0], radius=15, mid=[x, -15, 200])
    b.edge("circle", [46, 25, 200], [46, 25, 200], pin, b.face("plane", [40, 25, 200], [0, 1, 0]), center=[40, 25, 200], axis=[0, 1, 0], radius=6, mid=[34, 25, 200])
    assert b.left() == [([pin], "something r")]


def test_where_a_hole_ends_when_two_faces_meet_there():
    """A slanting hole whose axis leaves a plate through its side, 1 mm above the lower edge: it ends at the side."""
    c, s = math.cos(math.radians(50)), math.sin(math.radians(50))
    x, low, z = 100 - 19 * c / s, 100 + c / s - 2 / s, math.sqrt(4 - c * c)  # the edge lies c from the axis, so it is cut at +-z
    b = Block()
    w = b.face("cylinder", [x, 20, 0], [c, -s, 0], concave=True, radius=2, span=2 * math.pi, ends=((-2, 2), (30, 2)))
    for (start, middle, end), flat in ((([x + 2 / s, 20, 0], [x - 2 / s, 20, 0], [x + 2 / s, 20, 0]), b.top), (([100, 0, z], [100, 1 + 2 / c, 0], [100, 0, -z]), b.sides[1]),
                                       (([100, 0, -z], [low, 0, 0], [100, 0, z]), b.bottom)):
        b.edge("other", start, end, flat, w, points=[start, middle, end])
    (h,), _ = b.read()
    assert [h["depth"], *h["at"]] == pytest.approx([19 / s, x, 20, 0]) and h["through"] is True


def test_an_axis_through_a_cone():
    cone = Face("cone", [0.0, 2, 0], [0.0, 1, 0], radius=2, slope=1.0)  # its tip is at (0, 0, 0): as wide as it is high
    assert cone.crossing([10.0, 5, 3], [-1.0, 0, 0], 0) == pytest.approx(6) and cone.crossing([10.0, 5, 3], [-1.0, 0, 0], 20) == pytest.approx(14)
    assert cone.crossing([3.0, 20, 0], [0.0, -1, 0], 25) == pytest.approx(17)  # and not the cone below the tip, at 23
    assert cone.crossing([10.0, 5, 6], [-1.0, 0, 0], 0) is None


# ---------------------------------------------------------------------------------------------- reading from SolidWorks


def sw_edge(start, end, turn=None, at=None):
    """A line, or a circle of `turn` rad with its middle at `at`, in m."""
    curve = SimpleNamespace(IsLine=lambda: turn is None, IsCircle=lambda: turn is not None, Evaluate2=lambda t, n: [*at, 0, 0, 0])
    return SimpleNamespace(GetCurve=lambda: curve, GetCurveParams2=lambda: [*start, *end, 0.0, turn or math.dist(start, end), 0, 0, 0])


def sw_plane(y, up, outer, *inner):
    loops = [SimpleNamespace(GetEdges=lambda e=e: e, IsOuter=lambda n=n: n == 0) for n, e in enumerate((outer, *inner))]
    return SimpleNamespace(GetSurface=lambda: SimpleNamespace(Identity=lambda: 1, PlaneParams=[0, up, 0, 0, y, 0]), Normal=[0, up, 0], GetLoops=lambda: loops)


def sw_body(y0, y1, to):
    """A square plate from y0 to y1 with a hole of 6 mm from the top down to `to`."""
    ring = lambda y: sw_edge([0.003, y, 0], [0.003, y, 0], 2 * math.pi, [-0.003, y, 0])
    square = lambda y: [sw_edge([a, y, b], [-b, y, a]) for a, b in ((0.05, 0.05), (-0.05, 0.05), (-0.05, -0.05), (0.05, -0.05))]
    top, low = ring(y1), ring(to)
    wall = SimpleNamespace(Identity=lambda: 2, CylinderParams=[0, 0, 0, 0, 1, 0, 0.003], Evaluate=lambda u, v, a, b: [0.003 * math.cos(u), v, 0.003 * math.sin(u)])
    faces = [sw_plane(y1, 1, square(y1), [top]), SimpleNamespace(GetSurface=lambda: wall, FaceInSurfaceSense=lambda: True, GetUVBounds=lambda: [0, 2 * math.pi, to, y1], GetEdges=lambda: [top, low])]
    faces += [sw_plane(y0, -1, square(y0), [low])] if to == y0 else [sw_plane(y0, -1, square(y0)), sw_plane(to, 1, [low])]
    return SimpleNamespace(GetFaces=lambda: faces)


@pytest.fixture
def sw_types(monkeypatch):
    monkeypatch.setattr(SW, "_C", SimpleNamespace(PLANE_TYPE=1, CYLINDER_TYPE=2, CONE_TYPE=3, SPHERE_TYPE=4, TORUS_TYPE=5))
    monkeypatch.setattr(SW, "cast", lambda obj, kind: obj)
    monkeypatch.setattr(SW, "cast_all", lambda objs, kind: list(objs or ()))


def test_holes_of_bodies_that_touch_stay_apart(sw_types):
    """The circle where the hole goes from one body into the next is an edge of each of them."""
    found, skipped = holes(*rec._read([sw_body(0.010, 0.020, 0.010), sw_body(0, 0.010, 0.002)], None))
    assert skipped == [] and [[h["body"], h["through"], round(h["depth"], 6), round(h["at"][1], 6)] for h in found] == [[0, True, 10, 20], [1, False, 8, 10]]
    b = Block()
    for x in (0, 30, 60):
        b.hole(x, 0, (20, 3), (0, 3))
    b.faces[-1].body = 1
    assert [(len(o["holes"]), o["size"]["body"]) for o in grouped(b.read()[0])] == [(2, 0), (1, 1)]


def test_two_edges_between_the_same_points(sw_types):
    a, b = [0.003, 0.01, 0], [-0.003, 0.01, 0]
    disc = [sw_edge(a, b, math.pi, [0, 0.01, s * 0.003]) for s in (1, -1)]
    faces, edges = rec._read([SimpleNamespace(GetFaces=lambda: [sw_plane(0.01, 1, disc), sw_plane(0.01, -1, disc)])], None)
    assert len(edges) == 2 and [e.faces for e in edges.values()] == [[0, 1], [0, 1]]


def test_points_along_a_free_curve(monkeypatch):
    """A curve goes on beyond its edge, so points that SolidWorks gives for the wrong part of it are not taken."""
    monkeypatch.setattr(rec, "_doubles", list)
    monkeypatch.setattr(g, "edge_info", lambda e, i: {"mid": [5, 1, 0]})
    right, wrong = ([[x / 1000, y, 0] for x in range(11)] for y in (0, 0.02))
    edge = SimpleNamespace(GetClosestPointOn=lambda x, y, z: [x, 0, 0, 0, 0])
    for given, expected in (({0: right}, right), ({0: wrong, 0.01: right}, right), ({0: wrong}, [[0, 0, 0], [0.005, 0.001, 0], [0.01, 0, 0]])):
        curve = SimpleNamespace(GetTessPts=lambda chord, length, a, b, given=given: [c for p in given.get(a[0], []) for c in p] or None)
        assert rec._traced(edge, curve, [0, 0, 0], [0.01, 0, 0]) == [pytest.approx(p) for p in expected]


def test_counts_and_reasons_in_the_answer(monkeypatch):
    """A plate with a stepped pocket, a boss with a notch, and a step at its end."""
    b = Bricks((-80, -50, -20, 0, 20, 50, 60), (0, 8, 15, 20, 30, 40, 50), (-40, -10, 5, 10, 40),
               lambda x, y, z: (y < 20 and not (-50 < x < -20 and abs(z) < 10 and y > (8 if z < 5 else 15)) or 0 < x < 20 and abs(z) < 10 and not (30 < y < 40 and z > 5) and y < 50)
               and not (x > 50 and y > 8))
    monkeypatch.setattr(SW, "active", lambda: None)
    monkeypatch.setattr(g, "placement", lambda doc, component: None)
    monkeypatch.setattr(g, "bodies", lambda doc, component: [None])
    monkeypatch.setattr(g, "face_info", lambda obj, i, xf: {"point": obj.point})
    for f in b.faces:
        f.obj = f
    monkeypatch.setattr(rec, "_read", lambda bodies, xf: (b.faces, b.edges))
    out = rec.recognize_features(near=[0, 20, 0])
    assert out["holes"] == [] and out["pockets"][0]["levels"] == [5, 12] and out["bosses"][0]["height"] == 30 and "odd" not in out["bosses"][0]
    assert sum(v for k, v in out["face_counts"].items() if k != "all") == out["face_counts"]["all"] == len(b.faces)
    assert [s["face_count"] for s in out["skipped"]] == [2, 3] and out["face_counts"]["not_recognised"] == 5
    assert out["skipped"][1]["why"].startswith("sloped, curved or undercut faces of the boss at 10,20,0,")
    only = rec.recognize_features(kinds=["pockets"])
    assert only["pocket_count"] == 1 and not {"holes", "bosses", "skipped", "face_counts"} & only.keys()


# ---------------------------------------------------------------------------------------------- pictures


def view_of(rotation, scale=7000.0, at=(873.0, 451.0)) -> list[float]:
    """The 16 numbers of a view transform. The rows of the rotation say where the model's axes go in the window."""
    return [*(c for row in rotation for c in row), at[0], at[1], 0.0, scale, 0.0, 0.0, 0.0]


FRONT = [[1.0, 0.0, 0.0], [0.0, -1.0, 0.0], [0.0, 0.0, -1.0]]  # x to the right, y up (pixels count down), z to the viewer


def picture(view, captured=(2749, 1400), box=None, size=None) -> sel.Picture:
    box = box or (0, 0, *captured)
    return sel.Picture("a.sldprt", {"view": view}, captured, box, size or captured, (1520, 774))


def test_pixels_of_a_crop_of_the_window():
    p = picture(view_of(FRONT, at=(760.0, 387.0)))
    assert p._scale() == pytest.approx(1.80879, abs=1e-5) and p.pixel([0, 0, 0]) == pytest.approx((1374.5, 700))
    half = picture(view_of(FRONT, at=(760.0, 387.0)), box=(500, 200, 1500, 900), size=(500, 350))
    assert half.pixel([0, 0, 0]) == pytest.approx((437.25, 250))
    # captures as SolidWorks 2026 made them from a window of 1520 x 774: high ones show a letter page of the window's height
    for size, scale in (((1000, 700), 0.9044), ((2000, 1400), 1.8088), ((1400, 1400), 1.3977), ((700, 1400), 0.6989)):
        assert picture(view_of(FRONT), captured=size)._scale() == pytest.approx(scale, abs=1e-4)


def test_a_line_of_sight_goes_through_its_pixel():
    rng = random.Random(5)
    for _ in range(20):
        turn = g.rotation([rng.uniform(-180, 180) for _ in range(3)])
        p = picture(view_of(turn), box=(300, 100, 2300, 1300), size=(1000, 600))
        point = [rng.uniform(-0.2, 0.2) for _ in range(3)]
        start, into = p.ray(*p.pixel(point))
        t = sum((a - b) * c for a, b, c in zip(point, start, into))
        assert [a + t * c for a, c in zip(start, into)] == pytest.approx(point, abs=1e-12)
        assert t == pytest.approx(sel.BACK, abs=0.5)  # it starts well in front of the model


def test_what_makes_a_picture_out_of_date():
    then = {"configuration": "Default", "stamp": 7, "view": [1.0], "frame": [10, 10], "perspective": False, "section": False,
            "shown": {"A-1": True, "B-1": True}, "places": {"A-1": [0.0], "B-1": [1.0]}, "parts": {"A-1": [3, "Default"], "B-1": [4, "Default"]}}
    assert sel.what_changed(then, dict(then)) is None
    for change, said in (({"configuration": "Long"}, "configuration is now 'Long'"), ({"view": [2.0]}, "turned, moved or zoomed"), ({"stamp": 8}, "model was changed"),
                         ({"shown": {"A-1": True, "B-1": False}}, "hidden or shown (B-1)"), ({"places": {"A-1": [0.5], "B-1": [1.0]}}, "moved (A-1)"),
                         ({"parts": {"A-1": [3, "Default"], "B-1": [5, "Default"]}}, "model was changed"), ({"section": True}, "section view")):
        assert said in sel.what_changed(then, then | change)


def test_number_boxes_do_not_cover_each_other():
    points = [(100.0, 100.0)] * 5 + [(1.0, 1.0)]
    places = sel.spread(points, 20, 16, 300, 200)
    assert places[0] == (100, 100) and places[-1] == (10, 8)  # inside the picture
    assert all(abs(a[0] - b[0]) > 20 or abs(a[1] - b[1]) > 16 for a, b in itertools.combinations(places, 2))
    assert all(math.dist(p, (100, 100)) < 60 for p in places[:5])


def test_lines_that_miss_a_box():
    box = [0, 0, 0, 1, 2, 3]
    assert sel.meets_box([0.5, 0.5, -9], [0, 0, 1], box) and sel.meets_box([-1, -1, -1], [1, 1, 1], box)
    assert not sel.meets_box([1.5, 0.5, -9], [0, 0, 1], box) and not sel.meets_box([-1, 3, 1], [1, 0.2, 0], box)


class Brick:
    """A box 0.1 x 0.06 x 0.02 m, seen by SolidWorks calls: as a document, its extension and its only body."""

    lo, hi = [0.0, 0.0, 0.0], [0.1, 0.06, 0.02]

    def __init__(self):
        self.Extension = self
        self._oleobj_ = None
        self.faces = [SimpleNamespace(axis=i, side=s, kind="IFace2") for i in range(3) for s in (0, 1)]
        for f in self.faces:
            f.GetEdges = lambda f=f: [self.line(f, k, s) for k in range(3) if k != f.axis for s in (0, 1)]

    def line(self, f, k, side):
        """The edge of face f on that side of axis k."""
        (free,) = {0, 1, 2} - {f.axis, k}
        at = {f.axis: (self.lo, self.hi)[f.side][f.axis], k: (self.lo, self.hi)[side][k]}
        nearest = lambda *p: [at.get(i, min(max(p[i], self.lo[i]), self.hi[i])) for i in range(3)]
        corner = lambda s: SimpleNamespace(GetPoint=lambda: [at.get(i, (self.lo, self.hi)[s][i]) for i in range(3)], kind="IVertex", free=free)
        return SimpleNamespace(GetClosestPointOn=nearest, at=at, kind="IEdge", GetStartVertex=lambda: corner(0), GetEndVertex=lambda: corner(1))

    def RayIntersections(self, bodies, starts, ways, options, radius, offset, precise):  # noqa: N802
        self.points, self.met = [], []
        for n in range(len(starts) // 3):
            p, d = starts[3 * n:3 * n + 3], ways[3 * n:3 * n + 3]
            for f in self.faces[::-1]:  # in no order of depth, as nothing says which one comes first
                wall = (self.lo, self.hi)[f.side][f.axis]
                if abs(d[f.axis]) < 1e-12:
                    continue
                t = (wall - p[f.axis]) / d[f.axis]
                q = [a + t * b for a, b in zip(p, d)]
                if t > 0 and all(self.lo[i] - 1e-12 <= q[i] <= self.hi[i] + 1e-12 for i in range(3)):
                    self.points += [0.0, float(n), 1.0, *q]
                    self.met.append(f)
        return len(self.met)

    def GetRayIntersectionsPoints(self):  # noqa: N802
        return self.points

    def GetRayIntersectionsTopology(self):  # noqa: N802
        return self.met


@pytest.fixture
def brick(monkeypatch):
    brick = Brick()
    monkeypatch.setattr(SW, "_C", SimpleNamespace(swRayPtsOptsTOPOLS=2))
    monkeypatch.setattr(SW, "cast", lambda obj, kind: obj)
    monkeypatch.setattr(SW, "try_cast", lambda obj, kind: obj if obj.kind == kind else None)
    monkeypatch.setattr(SW, "_app", SimpleNamespace(RevisionNumber=lambda: "34", IsSame=lambda a, b: int(a is b), CommandInProgress=False))
    monkeypatch.setattr(sel, "_seen_bodies", lambda doc: [([brick], None, None)])
    monkeypatch.setattr(sel, "_doubles", list)
    monkeypatch.setattr(sel, "_described", lambda doc, kind, obj, component: {"obj": obj})
    return brick


def test_picking_faces_edges_and_corners(brick):
    """From the front of a box: its front face in the middle, nothing beside it, and never an edge behind it."""
    p = picture(view_of(FRONT, scale=5000, at=(500.0, 500.0)))
    at = lambda *q: [round(c) for c in p.pixel(list(q))]
    middle, beside = sel._faces_at(brick, p, [at(0.05, 0.03, 0.02), at(0.15, 0.03, 0.02)], "face")
    assert middle["obj"] is brick.faces[5] and middle["point"][2] == 20 and beside is None  # the side of z = 20 mm
    x, y = at(0.05, 0.06, 0.02)
    edge, too_far = sel._borders_at(brick, p, [[x, y + 3], [x, y + 9]], "edge")
    assert edge["obj"].at == {2: 0.02, 1: 0.06} and edge["pixels_away"] == pytest.approx(3, abs=0.6) and too_far is None
    (corner,) = sel._borders_at(brick, p, [[c + 2 for c in at(0.1, 0.06, 0.02)]], "vertex")
    assert corner["obj"].GetPoint() == [0.1, 0.06, 0.02]


def test_only_what_is_seen_gets_a_number(brick):
    from PIL import Image

    im = Image.new("RGB", (1000, 700), (200, 200, 200))
    p = picture(view_of(FRONT, scale=5000, at=(500.0, 500.0)), captured=im.size)
    labels = [sel.Label({"reference": name}, spots) for name, spots in {
        "back": [[0.05, 0.03, 0.0]], "front": [[0.05, 0.03, 0.02]], "second spot": [[0.05, 0.03, 0.01], [0.09, 0.05, 0.02]], "far away": [[5.0, 0.0, 0.02]]}.items()]
    out = sel.put_labels(brick, p, im, labels)
    assert out["labels"] == {"1": {"reference": "front"}, "2": {"reference": "second spot"}}
    assert out["not_labelled"]["references"] == ["back", "far away"] and out["not_labelled"]["count"] == 2
    x, y = p.pixel([0.05, 0.03, 0.02])
    assert im.getpixel((round(x) + 7, round(y))) != (200, 200, 200) == im.getpixel((5, 5))


def test_selection_refuses_before_it_does_anything(monkeypatch):
    for args, said in (({"refs": ["face:1"]}, "refs and zoom belong to action='show'"), ({"action": "show"}, "needs refs"), ({"points": [[1, 2]]}, "belongs to action='pick'"),
                       ({"action": "pick"}, "needs points"), ({"action": "pick", "points": [[1, 2, 3]]}, "needs points")):
        with pytest.raises(SwError, match=said):
            sel.selection(**args)
    doc = SimpleNamespace(GetPathName=lambda: "", GetTitle=lambda: "Part1")
    monkeypatch.setattr(sel, "LAST", None)
    with pytest.raises(SwError, match="Take a screenshot first"):
        sel._pick(doc, [[1, 2]], "face")
    old = picture(view_of(FRONT), size=(1000, 700))
    monkeypatch.setattr(sel, "LAST", old)
    with pytest.raises(SwError, match="shows a.sldprt, but Part1 is active"):
        sel._pick(doc, [[1, 2]], "face")
    old.document = "Part1"
    old.state |= {"configuration": "Default", "frame": [1, 1], "shown": {}, "stamp": 1, "perspective": False, "section": False}
    monkeypatch.setattr(sel, "state_of", lambda doc: old.state | {"stamp": 2})
    with pytest.raises(SwError, match="out of date: the model was changed"):
        sel._pick(doc, [[1, 2]], "face")
    monkeypatch.setattr(sel, "state_of", lambda doc: old.state)
    with pytest.raises(SwError, match="outside the last screenshot, which is 1000 x 700"):
        sel._pick(doc, [[1, 2], [1001, 2]], "face")
    for key, said in (("perspective", "in perspective"), ("section", "section view is open")):
        old.state[key] = True
        with pytest.raises(SwError, match=said):
            sel._pick(doc, [[1, 2]], "face")
        old.state[key] = False


def test_words_for_selected_things(monkeypatch):
    numbers = {"swSelFACES": 2, "swSelEXTSKETCHSEGS": 24, "swSelHELIX": 26, "swSelREFERENCECURVES": 26, "swSelectionMarkAction": 2}
    monkeypatch.setattr(sel, "const_names", lambda prefix, n: sorted(k for k, v in numbers.items() if v == n))
    assert [sel.selected_kind(n) for n in (2, 24, 26, 999)] == ["face", "sketch_segment", "helix", "type 999"]


def test_an_odd_item_does_not_hide_the_others(monkeypatch):
    monkeypatch.setattr(SW, "cast", lambda obj, kind: obj)
    monkeypatch.setattr(sel, "selected_kind", {1: "feature", 2: "component", 3: "gtol"}.get)
    monkeypatch.setattr(g, "resolve", lambda doc, ref: ref)

    def broken(i, mark):
        raise OSError("gone") if i == 2 else AttributeError

    manager = SimpleNamespace(
        GetSelectedObjectCount2=lambda mark: 3, GetSelectedObjectType3=lambda i, mark: i, GetSelectedObject6=lambda i, mark: SimpleNamespace(Name="Boss1"),
        GetSelectionSpecification=lambda i: (True, "", "", i, 0.0, 0.0, 0.0), GetSelectedObjectsComponent4=lambda i, mark: broken(i, mark) if i == 2 else None)
    doc = SimpleNamespace(SelectionManager=manager, GetTitle=lambda: "Part1")
    rows = sel._selected(doc)["items"]
    assert rows[0] == {"kind": "feature", "reference": "feature:Boss1", "name": "Boss1"} and "gone" in rows[1]["note"]
    assert rows[2] == {"kind": "gtol", "reference": None}
    manager.GetSelectedObjectCount2 = lambda mark: 0
    assert "Ask the user" in sel._selected(doc)["hint"]


def test_references_are_written_out_in_full():
    assert sel.numbers([1234.5678, -50.0, 0.0001]) == "1234.5678,-50,0.0001"


def test_picking_only_looks(tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "APP", registry.App(Settings(workspace=tmp_path, read_only=True, audit_enabled=False)))
    for name in ("selection", "recognize_features"):
        with pytest.raises(guard.Refused, match="tried to connect"):  # not refused in read-only mode: it goes on to SolidWorks
            next(t for t, _ in registry.TOOLS if t.__name__ == name)()


class Views:
    """A model window that a section view can be opened in."""

    def __init__(self, cuts=True, stays=False):
        self.cuts, self.stays, self.open = cuts, stays, None

    def GetSectionViewData(self, name):
        return self.open

    def CreateSectionView(self, data):
        self.open = data  # also without a valid cut
        return self.cuts

    def RemoveSectionView(self):
        self.open = self.open if self.stays else None
        return not self.stays


def test_a_section_view_is_taken_away_again(monkeypatch):
    """Whatever happens while the picture is taken, the window is as before, or the caller is told."""
    monkeypatch.setattr(ti.SW, "cast", lambda obj, name: obj)
    monkeypatch.setattr(ti, "doc_kind", lambda doc: "part")
    doc = lambda **k: SimpleNamespace(ModelViewManager=Views(**k), GraphicsRedraw2=lambda: None)
    d = doc()
    with ti._cut_open(d, "cut", "plane:Front"):
        assert d.ModelViewManager.open == "cut"
    assert d.ModelViewManager.open is None
    with pytest.raises(ValueError), ti._cut_open(d, "cut", "plane:Front"):
        raise ValueError
    assert d.ModelViewManager.open is None
    d = doc(cuts=False)
    with pytest.raises(SwError, match="could not cut"), ti._cut_open(d, "cut", "plane:Front"):
        pass
    assert d.ModelViewManager.open is None
    with pytest.raises(SwError, match="did not take"), ti._cut_open(doc(stays=True), "cut", "plane:Front"):
        pass
    d = doc()
    d.ModelViewManager.open = "the user's"
    with pytest.raises(SwError, match="already open"):
        ti._section_data(d, "plane:Front", 0, False)
    with ti._cut_open(d, None, None):
        pass
    assert d.ModelViewManager.open == "the user's"
    d = doc()
    d.ModelViewManager.CreateSectionViewData = SimpleNamespace
    named = lambda kind, what: monkeypatch.setattr(ti.g, "resolve", lambda doc, ref: SimpleNamespace(kind=kind, obj=what, component=None))
    a_plane = SimpleNamespace(GetTypeName2=lambda: "RefPlane", GetSpecificFeature2=lambda: SimpleNamespace(Transform=SimpleNamespace(ArrayData=[1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0.004])))
    box = lambda z0, z1: SimpleNamespace(GetExtremePoint=lambda x, y, z: (True, 0.0, 0.0, z1 if z > 0 else z0))
    shown = [(box(-0.03, 0.0), None), (box(-0.01, 0.03), None)]
    monkeypatch.setattr(ti, "_visible_bodies", lambda doc, out, assembled: (shown if not assembled else [], [], [], []))  # where an exploded view shows them
    named("feature", a_plane)  # what 'plane:Front' resolves to
    assert ti._section_data(d, "plane:Front", 5, True).FirstPlane is a_plane
    for offset in (26, -34, 50):
        with pytest.raises(SwError, match=f"moved by {offset} mm does not cut the model, which lies from -34 to 26 mm along"):
            ti._section_data(d, "plane:Front", offset, False)
    shown.append((box(0.1, 0.11), SimpleNamespace(R=[[1, 0, 0], [0, 1, 0], [0, 0, 1]], point=lambda p: [p[0], p[1], p[2] + 0.05])))  # a cover pulled off
    assert ti._section_data(d, "plane:Front", 150, False).FirstOffset == pytest.approx(0.15)
    with pytest.raises(SwError, match="lies from -34 to 26 mm, 146 to 156 mm along"):  # between the two nothing is cut
        ti._section_data(d, "plane:Front", 60, False)
    named("face", SimpleNamespace(GetSurface=lambda: SimpleNamespace(IsPlane=lambda: False)))
    with pytest.raises(SwError, match="neither"):
        ti._section_data(d, "face@0,0,0", 0, False)
    named("feature", SimpleNamespace(GetTypeName2=lambda: "Fillet"))
    with pytest.raises(SwError, match="neither"):
        ti._section_data(d, "feature:Fillet1", 0, False)
    for wrong in ({"section_offset": 5.0}, {"section_flip": True}, {"section": "plane:Front", "labels": "faces"}):
        with pytest.raises(SwError, match="section"):
            ti.screenshot(**wrong)
