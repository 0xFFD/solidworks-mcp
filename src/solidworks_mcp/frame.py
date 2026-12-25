"""Linear analysis of three-dimensional frames in plain Python, for frame_check: mm, N, MPa, tonnes and seconds.

Nothing here talks to SolidWorks, so it is unit tested directly. A frame is a set of straight members with constant sections
that are rigidly joined (or hinged) where their lines meet. Each member is a chain of Euler-Bernoulli beam elements with
twelve freedoms (Przemieniecki, Theory of Matrix Structural Analysis, chapters 5, 11 and 15: stiffness, consistent mass, geometric
stiffness). Axial force acts at the centroid, shear and torque at the shear centre, and members whose centroid is off
their line are attached with rigid arms. In the frame torsion is Saint-Venant's, without the resistance to warping. How far
an open profile twists between what holds it, with that resistance and with the bending that the twist adds, is worked out
afterwards for each member by itself (see _turned).
"""

from __future__ import annotations

import math
import sys
from collections import deque
from dataclasses import dataclass, field
from functools import cached_property, lru_cache
from operator import mul
from typing import Any

from . import shapes
from .errors import SwError

Vec = list[float]
GRAVITY = 9806.65  # mm/s2
DIRECTIONS = ("x", "y", "z", "rx", "ry", "rz")
_MEET = 0.5  # mm: ends and points this near to each other are one
_SLACK = 1.0  # mm beyond a member's surface that still counts as on it
# From 3.12 on Python's sum keeps the digits that adding floats one by one loses. A long slender member needs them: without, the reactions of a 12 m
# tube missed its loads by more than frame_check allows.
_sum = sum if sys.version_info >= (3, 12) else math.fsum


def _add(a: Vec, b: Vec, f: float = 1.0) -> Vec:
    return [x + f * y for x, y in zip(a, b)]


def _dot(a: Vec, b: Vec) -> float:
    return _sum(map(mul, a, b))


def _dot_row(row: dict[tuple, float] | None, u: dict[tuple, float]) -> float:
    """A movement that is given from the frame's freedoms."""
    return sum(v * u.get(k, 0.0) for k, v in (row or {}).items())


def _cross(a: Vec, b: Vec) -> Vec:
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _unit(v: Vec) -> Vec:
    n = math.hypot(*v)
    return [c / n for c in v]


# ---------------------------------------------------------------------------------------------- equations


class Mechanism(Exception):
    """The equations have no solution: the frame moves without resistance. `shape` is the movement, by equation."""

    def __init__(self, shape: list[float]):
        super().__init__("mechanism")
        self.shape = shape


class Skyline:
    """A symmetric matrix kept by rows, from each row's first entry to the diagonal, and its factors L D L^T."""

    def __init__(self, first: list[int]):
        self.first = first
        self.rows = [[0.0] * (i - f + 1) for i, f in enumerate(first)]
        self.full: list[tuple[list[int], list[float]]] | None = None

    def add(self, i: int, j: int, v: float) -> None:
        """j <= i"""
        self.rows[i][j - self.first[i]] += v

    def plus(self, other: Skyline, factor: float) -> Skyline:
        out = Skyline(self.first)
        out.rows = [[a + factor * b for a, b in zip(r, s)] for r, s in zip(self.rows, other.rows)]
        return out

    def times(self, x: list[float]) -> list[float]:
        if self.full is None:  # the entries that are not zero, of whole rows
            self.full = [([], []) for _ in self.rows]
            for i, (f, row) in enumerate(zip(self.first, self.rows)):
                for j, v in enumerate(row, f):
                    if v:
                        for p, q in {(i, j), (j, i)}:
                            self.full[p][0].append(q)
                            self.full[p][1].append(v)
        return [_sum([v * x[j] for j, v in zip(*row)]) for row in self.full]

    def factor(self, indefinite: bool = False, known: Factors | None = None, start: int = 0, zero: float = 1e-10) -> Factors:
        """The factors; a pivot of zero (beside its diagonal) raises Mechanism. With `indefinite` negative pivots are taken as well. `known` are those of
        a matrix whose rows are the same as here before row `start`."""
        n, first = len(self.rows), self.first
        low = [*known.low[:start], *map(list, self.rows[start:])] if known else [list(r) for r in self.rows]
        d = [*known.d[:start], *[0.0] * (n - start)] if known else [0.0] * n
        for i in range(start, n):
            row, f = low[i], first[i]
            own = abs(row[-1])
            for j in range(f, i):
                other, fj = low[j], first[j]
                k = max(f, fj)
                if k < j:
                    row[j - f] -= _sum(map(mul, row[k - f:j - f], other[k - fj:j - fj]))
            pivot = row[-1]
            for j in range(f, i):
                v = row[j - f]
                if v:
                    row[j - f] = v / d[j]
                    pivot -= row[j - f] * v
            if abs(pivot) <= zero * own or own == 0 or (pivot < 0 and not indefinite):
                if indefinite:
                    pivot = -1e-10 * max(own, 1e-30)
                else:
                    raise Mechanism(_null_vector(low, first, i))
            d[i] = pivot
            row[-1] = 1.0
        return Factors(low, d, first)


class Factors:
    def __init__(self, low: list[list[float]], d: list[float], first: list[int]):
        self.low, self.d, self.first = low, d, first
        self.negative = sum(1 for v in d if v < 0)

    def solve(self, b: list[float]) -> list[float]:
        x = list(b)
        for i, (f, row) in enumerate(zip(self.first, self.low)):
            if f < i:
                x[i] -= _sum(map(mul, row[:-1], x[f:i]))
        x = [v / d for v, d in zip(x, self.d)]
        _back(self.low, self.first, x, len(x) - 1)
        return x


def _back(low: list[list[float]], first: list[int], x: list[float], last: int) -> None:
    for i in range(last, -1, -1):
        if xi := x[i]:
            f = first[i]
            x[f:i] = [a - xi * b for a, b in zip(x[f:i], low[i])]


def _null_vector(low: list[list[float]], first: list[int], i: int) -> list[float]:
    """The movement that meets no resistance, when the pivot of row i is zero."""
    x = [0.0] * len(low)
    x[i] = 1.0
    row, f = low[i], first[i]
    x[f:i] = [-v for v in row[:-1]]
    _back(low, first, x, i - 1)
    return x


def _jacobi(m: list[list[float]]) -> tuple[list[float], list[list[float]]]:
    """Eigenvalues of a small symmetric matrix and its eigenvectors as rows."""
    n = len(m)
    a = [list(r) for r in m]
    v = [[float(i == j) for j in range(n)] for i in range(n)]
    for _ in range(60):
        off = sum(a[i][j] ** 2 for i in range(n) for j in range(i))
        if off <= 1e-26 * sum(a[i][i] ** 2 for i in range(n)):
            break
        for p in range(n):
            for q in range(p + 1, n):
                if a[p][q] == 0:
                    continue
                t = (a[q][q] - a[p][p]) / (2 * a[p][q])
                t = math.copysign(1.0, t) / (abs(t) + math.sqrt(t * t + 1))
                c = 1 / math.sqrt(t * t + 1)
                s = t * c
                for k in range(n):
                    a[k][p], a[k][q] = c * a[k][p] - s * a[k][q], s * a[k][p] + c * a[k][q]
                a[p], a[q] = [c * x - s * y for x, y in zip(a[p], a[q])], [s * x + c * y for x, y in zip(a[p], a[q])]
                v[p], v[q] = [c * x - s * y for x, y in zip(v[p], v[q])], [s * x + c * y for x, y in zip(v[p], v[q])]
    return [a[i][i] for i in range(n)], v


def largest_modes(k: Factors, b: Skyline, sign: float, count: int) -> list[tuple[float, list[float]]]:
    """The largest positive mu, with their vectors, of sign * B x = mu K x, by subspace iteration (Bathe, Finite Element
    Procedures, chapter 11): 1 / mu are the lowest natural (square of the circular) frequencies for the mass matrix B, or buckling factors."""
    n = len(k.d)
    size = min(n, max(2 * count, count + 8))
    state = 12345  # any vectors do that are not alike; the same ones every time
    xs = []
    for _ in range(size):
        x = []
        for _ in range(n):
            state = (1103515245 * state + 12345) % 2 ** 31
            x.append(state / 2 ** 30 - 1)
        xs.append(x)
    was: list[float] = []
    out: list[tuple[float, list[float]]] = []
    zs = [[sign * v for v in b.times(x)] for x in xs]
    for _ in range(60):
        basis: list[tuple[list[float], list[float]]] = []  # y and K y, orthonormal in K
        for z in zs:
            y = k.solve(z)
            size0 = _dot(y, z)
            for _ in range(2):
                for q, kq in basis:
                    c = _dot(y, kq)
                    y, z = _add(y, q, -c), _add(z, kq, -c)
            norm = _dot(y, z)
            if norm > 1e-14 * abs(size0) and norm > 0:
                r = 1 / math.sqrt(norm)
                basis.append(([v * r for v in y], [v * r for v in z]))
        if not basis:
            return []
        by = [[sign * v for v in b.times(y)] for y, _ in basis]
        values, vectors = _jacobi([[_dot(basis[i][0], by[j]) if j <= i else _dot(basis[j][0], by[i]) for j in range(len(basis))] for i in range(len(basis))])
        order = sorted(range(len(values)), key=lambda i: -values[i])
        xs = [[_dot(vectors[i], col) for col in zip(*(y for y, _ in basis))] for i in order]
        zs = [[_dot(vectors[i], col) for col in zip(*by)] for i in order]
        out = [(values[i], x) for i, x in zip(order, xs)][:count]
        out = [(v, x) for v, x in out if v > 1e-12 * max(map(abs, values))]
        now = [v for v, _ in out]
        if len(now) == len(was) and all(abs(p - q) <= 1e-9 * abs(p) for p, q in zip(now, was)):
            break
        was = now
    return out


# ---------------------------------------------------------------------------------------------- elements

# local freedoms at each end: along the member at the centroid, the two across it at the shear centre, turns about the three axes
_PLANES = ((1, 5, 1.0), (2, 4, -1.0))  # bending in x-y and in x-z: (movement, turn, sign of the turn)


def _symmetric(entries: list[tuple[int, int, float]]) -> list[tuple[int, int, float]]:
    return entries + [(j, i, v) for i, j, v in entries if i != j]


def stiffness(e: float, g: float, area: float, iy: float, iz: float, j: float, length: float) -> list[tuple[int, int, float]]:
    out = []
    for a, i in ((e * area / length, 0), (g * j / length, 3)):
        out += [(i, i, a), (i + 6, i + 6, a), (i + 6, i, -a)]
    for inertia, (v, r, s) in zip((iz, iy), _PLANES):
        a, b, c = 12 * e * inertia / length ** 3, s * 6 * e * inertia / length ** 2, 4 * e * inertia / length
        out += [(v, v, a), (v + 6, v + 6, a), (v + 6, v, -a), (r, v, b), (r + 6, v, b), (v + 6, r, -b), (r + 6, v + 6, -b),
                (r, r, c), (r + 6, r + 6, c), (r + 6, r, c / 2)]
    return _symmetric(out)


def _spread(into: Skyline, index: dict[tuple, int], freedoms: list[dict[tuple, float]], matrix: list[tuple[int, int, float]], factor: float = 1.0) -> None:
    """Adds an element's matrix, given in its own freedoms, to that of the frame."""
    rows = [[(index[k], factor * v, v) for k, v in r.items() if k in index] for r in freedoms]
    for a, b, value in matrix:
        for i, va, _ in rows[a]:
            for j, _, vb in rows[b]:
                if j <= i:
                    into.add(i, j, va * vb * value)


def mass(per_length: float, polar: float, length: float) -> list[tuple[int, int, float]]:
    """Consistent mass matrix; per_length in t/mm, polar the rotary inertia about the member's axis per length."""
    out = []
    for m, i in ((per_length * length / 6, 0), (polar * length / 6, 3)):
        out += [(i, i, 2 * m), (i + 6, i + 6, 2 * m), (i + 6, i, m)]
    q = per_length * length / 420
    for v, r, s in _PLANES:
        out += [(v, v, 156 * q), (v + 6, v + 6, 156 * q), (v + 6, v, 54 * q), (r, v, s * 22 * length * q), (r + 6, v, -s * 13 * length * q),
                (v + 6, r, s * 13 * length * q), (r + 6, v + 6, -s * 22 * length * q), (r, r, 4 * length ** 2 * q),
                (r + 6, r + 6, 4 * length ** 2 * q), (r + 6, r, -3 * length ** 2 * q)]
    return _symmetric(out)


def geometric(tension: float, length: float) -> list[tuple[int, int, float]]:
    """How an axial force stiffens (tension) or weakens (compression) an element against movement across it."""
    q = tension / (30 * length)
    out = []
    for v, r, s in _PLANES:
        out += [(v, v, 36 * q), (v + 6, v + 6, 36 * q), (v + 6, v, -36 * q), (r, v, s * 3 * length * q), (r + 6, v, s * 3 * length * q),
                (v + 6, r, -s * 3 * length * q), (r + 6, v + 6, -s * 3 * length * q), (r, r, 4 * length ** 2 * q),
                (r + 6, r + 6, 4 * length ** 2 * q), (r + 6, r, -length ** 2 * q)]
    return _symmetric(out)


def _hermite(x: float, length: float) -> tuple[list[float], list[float], list[float]]:
    """The cubics that belong to the movement and the slope at both ends of an element, their slopes and curvatures at x = 0..1."""
    return ([1 - 3 * x * x + 2 * x ** 3, length * (x - 2 * x * x + x ** 3), 3 * x * x - 2 * x ** 3, length * (x ** 3 - x * x)],
            [(6 * x * x - 6 * x) / length, 1 - 4 * x + 3 * x * x, (6 * x - 6 * x * x) / length, 3 * x * x - 2 * x],
            [(12 * x - 6) / length ** 2, (6 * x - 4) / length, (6 - 12 * x) / length ** 2, (6 * x - 2) / length])


_GAUSS = [(0.5 - r / 2, w / 2) for r, w in ((-0.861136311594053, 0.347854845137454), (-0.339981043584856, 0.652145154862546),
                                             (0.339981043584856, 0.652145154862546), (0.861136311594053, 0.347854845137454))]


@lru_cache(maxsize=4)
def _holding(give: tuple[tuple[float, ...], ...], own: tuple[float, float, float]) -> list[list[float]]:
    """The stiffness with which the frame holds a member at its places, from how far it gives there; `own` is how far the member itself gives, by v, v' and
    th. Kept, as it takes long for many places and is the same for every size of the load."""
    n = len(give)
    scale = [math.sqrt(own[i % 3]) for i in range(n)]
    # what the frame gives has large and tiny parts (free, held), so its inverse is taken by its eigenvalues, up to 1e7 times the member's own stiffness
    values, vectors = _jacobi([[give[i][j] / scale[i] / scale[j] for j in range(n)] for i in range(n)])
    return [[sum(v[i] * v[j] / max(c, 1e-7) for c, v in zip(values, vectors)) / scale[i] / scale[j] for j in range(n)] for i in range(n)]


class Twisting:
    """The equations of a member, or a part of one, that moves sideways by v and twists by th: half the integral over the length of
    E Iz v''^2 + G J th'^2 + E Cw th''^2 (`stiff`) and of 2 M th v'' + (M skew - press) th'^2 (`load`, for the loads as given), Trahair,
    Flexural-Torsional Buckling of Structures. Both are cubics on every piece; v is that of the shear centre.

    `pieces` are (length, moment about the strong axis at the start, at the end, load per mm across it); `places` are the points
    between them, counted from 0, where the frame holds the member, and `give` how far it gives there (see Frame.grips). `skew` is
    shapes.wagner, and `press` for every piece a compressive force and the same times the polar radius of gyration squared, which bow the
    member between its places and twist it by itself. With `kinks` the twist may turn sharply between two pieces, as at a torque on a member without resistance to warping."""

    def __init__(self, pieces: list[tuple[float, float, float, float]], places: list[int], give: list[list[float]], ei: float, gj: float, ecw: float,
                 skew: float = 0.0, press: list[tuple[float, float]] | None = None, kinks: bool = False):
        self.pieces, self.ei, self.gj, self.ecw, self.skew, self.press = pieces, ei, gj, ecw, skew, press or [(0.0, 0.0)] * len(pieces)
        self.wide = wide = 5 if kinks else 4  # freedoms at a point: v, v', th, and th' before and after it, or one for both
        self.size = size = wide * (len(pieces) + 1)
        self.spots = spots = [wide * p + d for p in places for d in range(3)]
        first = [max(0, i // wide * wide - wide) for i in range(size)]
        for i in spots:
            first[i] = min(first[i], spots[0])
        self.stiff, self.load = stiff, load = Skyline(first), Skyline(first)
        for n, ((length, m0, m1, q), (side, turn)) in enumerate(zip(pieces, self.press)):
            v, t = self.of(n)
            for x, w in _GAUSS:
                f, d, c = _hermite(x, length)
                w *= length
                m = _along_piece(x, length, m0, m1, -q)
                for a in range(4):
                    for b in range(4):
                        if b <= a:
                            stiff.add(v[a], v[b], w * ei * c[a] * c[b])
                            stiff.add(t[a], t[b], w * (gj * d[a] * d[b] + ecw * c[a] * c[b]))
                            load.add(t[a], t[b], w * (m * skew - turn) * d[a] * d[b])
                            if side:
                                load.add(v[a], v[b], -w * side * d[a] * d[b])
                        i, j = t[a], v[b]
                        load.add(max(i, j), min(i, j), w * m * f[a] * c[b])
        for a, b in zip(places, places[1:]):  # that the places move is a matter of the whole frame, so the force only acts on the bow between them
            span = sum(p[0] for p in pieces[a:b])
            if side := sum(p[0] * s for p, (s, _) in zip(pieces[a:b], self.press[a:b])) / span ** 2:
                for i, j, v in ((a, a, side), (b, b, side), (b, a, -side)):
                    load.add(wide * i, wide * j, v)
        if kinks:  # there is no twist before the start or after the end
            stiff.add(3, 3, 1.0)
            stiff.add(size - 1, size - 1, 1.0)
        self.length = length = sum(p[0] for p in pieces)
        self.own = own = (length ** 3 / ei, length / ei, length / gj)
        self.hold = _holding(tuple(map(tuple, give)), own)
        for i, p in enumerate(spots):
            for j, q in enumerate(spots[:i + 1]):
                stiff.add(p, q, self.hold[i][j])

    def of(self, n: int) -> tuple[list[int], list[int]]:
        """The freedoms of a piece: v and v' at its start and end, and th and th'."""
        a, b = self.wide * n, self.wide * (n + 1)
        return [a, a + 1, b, b + 1], [a + 2, b - 1, b + 2, b + 3]

    def is_held(self) -> bool:
        """Whether something keeps it from turning as a whole."""
        try:
            for n in (0, len(self.pieces)):  # nothing may hold it sideways, which does not matter for the twist
                self.stiff.add(self.wide * n, self.wide * n, 1e-6 / self.own[0])
            return self.stiff.factor().solve([float(i == 2) for i in range(self.size)])[2] <= 100 * self.own[2]
        except Mechanism:
            return False

    def stands(self, f: float) -> bool:
        return self.stiff.plus(self.load, f).factor(indefinite=True).negative == 0

    def moves(self, torques: list[float], even: list[Vec], f: float) -> tuple[list[float], Factors] | None:
        """How the loaded member moves, by its freedoms, and the factors for `unwarped`; None when it does not stand f times its loads. `torques` are the
        forces on the freedoms in `spots`, `even` for every piece the torque per mm along it, at the points of _GAUSS."""
        force = [0.0] * self.size
        for i, v in zip(self.spots, torques):
            force[i] += v
        for n, ((length, *_), load) in enumerate(zip(self.pieces, even)):
            for (x, w), q in zip(_GAUSS, load):
                if q:
                    for i, c in zip(self.of(n)[1], _hermite(x, length)[0]):
                        force[i] += w * length * q * c
        try:
            k = self.stiff.plus(self.load, f).factor()
        except Mechanism:
            return None
        return k.solve(force), k

    def unwarped(self, u: list[float], k: Factors, place: int) -> list[float]:
        """The movements `u` when besides the section cannot warp at a point between two pieces."""
        i = self.wide * place + 3
        push = k.solve([float(j == i) for j in range(self.size)])
        return _add(u, push, -u[i] / push[i])

    def taken(self, u: list[float], n: int, load: Vec, f: float) -> tuple[Vec, Vec, Vec, Vec]:
        """At the start and the end of a piece: the twist, its slope, the moment that the sideways movement brings about the weak axis of the section as it
        was before, and the bimoment E Cw th''. The last two are what the ends take, which is closer than the curvature there."""
        (length, m0, m1, q), (side, turn) = self.pieces[n], self.press[n]
        v, t = ([u[i] for i in where] for where in self.of(n))
        across, bimoment = [0.0, 0.0], [0.0, 0.0]
        for (x, w), even in zip(_GAUSS, load):
            h, d, c = _hermite(x, length)
            w *= length
            m = f * _along_piece(x, length, m0, m1, -q)
            bow, slope = _dot(v, c), _dot(t, d)
            for i, a, sign in ((0, 1, -w), (1, 3, w)):
                across[i] += sign * ((self.ei * bow + m * _dot(t, h)) * c[a] - f * side * _dot(v, d) * d[a])
                if self.ecw:
                    bimoment[i] += sign * ((self.gj + m * self.skew - f * turn) * slope * d[a] + self.ecw * _dot(t, c) * c[a] + (m * bow - even) * h[a])
        return [t[0], t[2]], [t[1], t[3]], across, bimoment


def _along_piece(x: float, length: float, m0: float, m1: float, q: float) -> float:
    """A moment at x = 0..1 of a piece, from those at its ends and an even load."""
    return m0 * (1 - x) + m1 * x + q * length ** 2 * x * (x - 1) / 2


def twist_buckling(pieces: list[tuple[float, float, float, float]], places: list[int], give: list[list[float]], ei: float, gj: float, ecw: float,
                   skew: float = 0.0, press: float = 0.0) -> float | None:
    """By what factor the loads on a member may grow until it moves sideways and twists (see Twisting); `press` is an axial stress times the polar
    radius of gyration squared times the area. None when nothing keeps the member from turning as a whole."""
    member = Twisting(pieces, places, give, ei, gj, ecw, skew, [(0.0, press)] * len(pieces))
    if not member.is_held():
        return None
    low, high = 0.0, 1.0
    while member.stands(high):
        low, high = high, high * 4
        if high > 1e12:
            return math.inf
    while high - low > 1e-6 * high:
        mid = (low + high) / 2
        low, high = (mid, high) if member.stands(mid) else (low, mid)
    return low


# ---------------------------------------------------------------------------------------------- the frame


@dataclass
class Station:
    """A place on a member where something happens: `s` mm from its start, held by `node` over the rigid arm from there."""
    s: float
    node: int
    arm: Vec
    joint: bool = False  # another member or a support holds it, not only a load
    hinge: bool = False


@dataclass
class Member:
    name: str
    start: Vec  # of the line that its profile follows
    end: Vec
    x: Vec  # the profile's axes in the model
    y: Vec
    sec: dict
    label: str = ""
    at: tuple[float, float] = (0.0, 0.0)  # the point of the profile that follows the line
    real: tuple[Vec | None, Vec | None] = (None, None)  # where the body ends, used when the line's end meets nothing
    load: Vec = field(default_factory=lambda: [0.0, 0.0, 0.0])  # N/mm, spread evenly
    stations: list[Station] = field(default_factory=list)

    @property
    def length(self) -> float:
        return math.dist(self.start, self.end)

    @property
    def along(self) -> Vec:
        return _unit(_add(self.end, self.start, -1.0))

    def point(self, s: float) -> Vec:
        return _add(self.start, self.along, s)

    def in_model(self, p: tuple[float, float]) -> Vec:
        """A vector of the profile's plane."""
        return [p[0] * a + p[1] * b for a, b in zip(self.x, self.y)]

    @property
    def to_centroid(self) -> Vec:
        c = self.sec["centroid"]
        return self.in_model((c[0] - self.at[0], c[1] - self.at[1]))

    def reach(self, way: Vec) -> float:
        """How far the section reaches from the member's line in a direction."""
        c = self.to_centroid
        return max(_dot(_add(c, self.in_model(f)), way) for f in self.sec["fibres"])

    @cached_property
    def depth(self) -> float:
        return max(math.dist(p, q) for p in self.sec["fibres"] for q in self.sec["fibres"])

    @property
    def merge(self) -> float:
        """Places on the member that are this near to each other share a station: a piece that short is so much stiffer than the
        rest of the frame that the equations lose their digits, and would then be taken for a mechanism."""
        return max(_MEET, min(self.depth / 10, 5.0, self.length / 10))

    def nearest(self, p: Vec) -> tuple[float, float]:
        """(distance, s) of the point of the line nearest to p."""
        s = min(self.length, max(0.0, _dot(_add(p, self.start, -1.0), self.along)))
        return math.dist(p, self.point(s)), s

    def holds(self, p: Vec) -> tuple[float, float] | None:
        """(distance, s) when p lies in the member or on its surface."""
        d, s = self.nearest(p)
        if d <= _MEET:
            return d, s
        return (d, s) if d <= self.reach(_unit(_add(p, self.point(s), -1.0))) + _SLACK else None


@dataclass
class Element:
    member: int
    s: tuple[float, float]
    length: float
    axes: list[Vec]  # local x (along), y (the strong axis: Iy = Imax) and z in the model
    ends: list[list[dict[tuple, float]]]  # the twelve local freedoms, at the shear centre, from the frame's
    middle: list[dict[tuple, float]]  # the same at the centroid
    k: list[tuple[int, int, float]]
    push: Vec  # equivalent end loads
    q: Vec  # local load per mm


@dataclass
class Forces:
    """What acts on a cut: tension, shear along the profile's x and y, torque about the shear centre and moments about the strong and the weak axis."""
    s: float
    n: float
    vx: float
    vy: float
    t: float
    my: float
    mz: float
    within: float  # the middle of its element, which says on which side of a joint the cut is


def _where(p: Vec) -> str:
    return "[" + ", ".join(f"{round(c, 1) + 0.0:g}" for c in p) + "]"


def _exact(p: Vec) -> str:
    return "[" + ", ".join(f"{round(c, 3) + 0.0:.10g}" for c in p) + "]"


class Frame:
    """Members, joined on construction; then supports, loads and masses are put on, and `solve` works the frame out."""

    def __init__(self, members: list[Member], e: float, poisson: float, density: float = 0.0, pinned: bool = False, links: list[tuple[Vec, Vec]] | None = None):
        self.members, self.e, self.poisson, self.density, self.pinned = members, e, poisson, density, pinned
        self.nodes: list[Vec] = []
        self.host: dict[int, tuple[int, Vec]] = {}  # a node that is rigidly held by another one
        self.fixed: dict[int, set[int]] = {}
        self.forces: list[tuple[int, Vec, Vec, Vec, tuple[int, int] | None]] = []  # node, arm, force, moment, the member's end it is on (see _at)
        self.lumps: list[tuple[int, Vec, float, tuple[int, int] | None]] = []  # node, arm, tonnes, the same
        self.notes: list[str] = []
        self.free_ends: list[dict] = []
        self.offsets: list[dict] = []
        for m in members:
            if m.length < 1e-3:
                raise SwError(f"{m.name} has no length.")
        self._join()
        for a, b in links or []:
            self._link(a, b)

    # ---- joining

    def _node(self, p: Vec) -> int:
        for i, q in enumerate(self.nodes):
            if math.dist(p, q) <= _MEET:
                return i
        self.nodes.append(list(p))
        return len(self.nodes) - 1

    def held(self, node: int) -> tuple[int, Vec]:
        """The node that carries this one, and the arm from there."""
        arm = [0.0, 0.0, 0.0]
        while node in self.host:
            node, more = self.host[node]
            arm = _add(arm, more)
        return node, arm

    def _station(self, m: Member, s: float, node: int | None = None, arm: Vec | None = None, joint: bool = False) -> Station:
        """The station at s, made when there is none; one very near to it serves for both, over the piece of the member between
        them as a rigid arm. `arm` leads from the node to the member's line at s."""
        st = min(m.stations, key=lambda t: abs(t.s - s), default=None)
        if st is not None and abs(st.s - s) <= m.merge:
            if s in (0.0, m.length) and st.s not in (0.0, m.length):  # a member ends where it ends
                st.arm, st.s = _add(st.arm, m.along, s - st.s), s
            st.joint = st.joint or joint
            if node is not None and node != st.node:  # two nodes at one place: this one is carried by the other
                a, arm_a = self.held(st.node)
                b, arm_b = self.held(node)
                if a != b:
                    way = _add(_add(arm_a, st.arm), m.along, s - st.s)
                    self.host[b] = (a, [p - q - r for p, q, r in zip(way, arm or [0.0] * 3, arm_b)])
            return st
        p = m.point(s)
        st = Station(s, self._node(p) if node is None else node, arm or [0.0, 0.0, 0.0], joint)
        m.stations.append(st)
        m.stations.sort(key=lambda t: t.s)
        return st

    def _meets(self, m: Member, p: Vec) -> tuple[list[tuple[Member, float]], tuple[Member, float] | None]:
        """Members whose line goes through p, and of the others that p lies in the one whose line is nearest."""
        on, near = [], None
        for o in self.members:
            if o is m:
                continue
            d, s = o.nearest(p)
            if d <= _MEET:
                on.append((o, s))
            elif abs(_dot(o.along, m.along)) < 0.98 and o.holds(p) and (near is None or d < near[0]):
                near = (d, o, s)
        return on, near[1:] if near else None

    def _join(self) -> None:
        for m in self.members:  # a member that was trimmed or extended ends where its body does
            for end, name in enumerate(("start", "end")):
                if m.real[end] is not None and self._meets(m, getattr(m, name)) == ([], None) and math.dist(m.real[end], getattr(m, name)) > _MEET:
                    setattr(m, name, list(m.real[end]))
        for m in self.members:
            for s in (0.0, m.length):
                p = m.point(s)
                on, near = self._meets(m, p)
                if on:
                    node = self._node(p)
                    self._station(m, s, node, joint=True)
                    for o, so in on:
                        self._station(o, so, node, joint=True)
                    if near and not any(o.merge < so < o.length - o.merge for o, so in on):
                        self._carry(m, p, node, *near)  # only ends meet here, inside a member that runs past them
                elif near:
                    o, so = near
                    host = self._station(o, so, joint=True)
                    self._station(m, s, host.node, _add(host.arm, _add(p, o.point(host.s), -1.0)), joint=True)
                    self.offsets.append({"member": m.name, "to": o.name, "end": p, "arm_mm": math.dist(p, o.point(so))})
                else:
                    self._station(m, s)
                    self.free_ends.append({"member": m.name, "at": p})

    def _carry(self, m: Member, p: Vec, node: int, o: Member, so: float) -> None:
        """Ends that meet at `node`, off the line of the member o but in its section, are carried by o over a rigid arm."""
        host = self._station(o, so, joint=True)
        a, arm_a = self.held(host.node)
        b, arm_b = self.held(node)
        if a != b:
            self.host[b] = (a, [u + v + w - x for u, v, w, x in zip(arm_a, host.arm, _add(p, o.point(host.s), -1.0), arm_b)])
            self.offsets.append({"member": m.name, "to": o.name, "end": p, "arm_mm": math.dist(p, o.point(so))})

    def _link(self, a: Vec, b: Vec) -> None:
        ma, sa = self._find(a, "links")
        mb, sb = self._find(b, "links", but=ma)
        first = self._station(ma, sa, joint=True)
        arm = _add(_add(mb.point(sb), ma.point(first.s), -1.0), first.arm)
        self._station(mb, sb, first.node, arm, joint=True)
        self.offsets.append({"member": mb.name, "to": ma.name, "end": mb.point(sb), "arm_mm": math.dist(mb.point(sb), ma.point(sa))})
        self._taken(ma.point(sa), mb.point(sb))

    def _taken(self, *points: Vec) -> None:
        """Ends that a support or a link holds are not open."""
        self.free_ends = [f for f in self.free_ends if all(math.dist(f["at"], p) > _MEET for p in points)]

    def _find(self, p: Vec, what: str, but: Member | None = None) -> tuple[Member, float]:
        """The member that a point given by the caller is on."""
        best = None
        for m in self.members:
            if m is but:
                continue
            d, s = m.nearest(p)
            hit = m.holds(p) is not None
            if best is None or (not hit, d) < best[0]:
                best = (not hit, d), m, s
        if best is None or best[0][0]:
            near = f" The nearest is {best[1].name}, at {_where(best[1].point(best[2]))}, {best[0][1]:.1f} mm away." if best else ""
            raise SwError(f"{what}: no {'other ' if but else ''}member at {_where(p)}.{near}")
        return best[1], best[2]

    def _at(self, p: Vec, what: str, joint: bool = False) -> tuple[int, Vec, tuple[int, int] | None]:
        """The node for a point on a member: (node, arm from the node to the point, and for a point at or beside a member's end, which one: (member, 0 or 1))."""
        m, s = self._find(p, what)
        st = self._station(m, s, joint=joint)
        node, arm = self.held(st.node)
        beside = st.s in (0.0, m.length) and math.dist(p, m.point(st.s)) <= m.merge
        return node, _add(p, self.nodes[node], -1.0), (self.members.index(m), int(st.s > 0)) if beside else None

    # ---- supports and loads

    def support(self, p: Vec, held: list[str]) -> None:
        node, arm, _ = self._at(p, "supports", joint=True)
        if math.hypot(*arm) > _MEET:
            self.notes.append(f"The support at {_where(p)} acts at {_where(self.nodes[node])}, on the member's line.")
        self.fixed.setdefault(node, set()).update(DIRECTIONS.index(d) for d in held)
        self._taken(p, self.nodes[node])

    def force(self, p: Vec, force: Vec, moment: Vec) -> None:
        node, arm, end = self._at(p, "loads")
        self.forces.append((node, arm, list(force), list(moment), end))

    def lump(self, p: Vec, kg: float) -> None:
        node, arm, end = self._at(p, "masses")
        self.lumps.append((node, arm, kg / 1000, end))

    def inertia(self, g: Vec) -> None:
        """Own weight and the lumped masses under a body force, in g."""
        for m in self.members:
            m.load = _add(m.load, g, self.density * m.sec["area"] * GRAVITY)
        for node, arm, t, end in self.lumps:
            self.forces.append((node, arm, [t * GRAVITY * c for c in g], [0.0, 0.0, 0.0], end))

    # ---- the equations

    def _crossings(self) -> None:
        """Members that pass through each other without an end there are not joined, which must be said."""
        for i, m in enumerate(self.members):
            for o in self.members[:i]:
                c = _dot(m.along, o.along)
                if 1 - c * c < 1e-6:
                    continue
                gap = _add(o.start, m.start, -1.0)
                s, t = ((_dot(gap, m.along) - c * _dot(gap, o.along)) / (1 - c * c), (c * _dot(gap, m.along) - _dot(gap, o.along)) / (1 - c * c))
                if not (_MEET < s < m.length - _MEET and _MEET < t < o.length - _MEET):
                    continue
                p, q = m.point(s), o.point(t)
                if (math.dist(p, q) <= _MEET or m.holds(q) or o.holds(p)) and not {self.held(k.node)[0] for k in m.stations} & {self.held(k.node)[0] for k in o.stations}:
                    self.notes.append(f"{o.name} and {m.name} cross at {_where(p)} without an end there, and are taken as not joined. If they are, add links=[[{_exact(q)}, {_exact(p)}]].")

    def _unjoined(self) -> None:
        """The same for an end that lies inside a member it is not joined to, there or a little further on."""
        for m in self.members:
            for st in (m.stations[0], m.stations[-1]):
                p, node = m.point(st.s), self.held(st.node)[0]
                around = {node}
                for o in self.members:
                    for t in [t for t in o.stations if self.held(t.node)[0] == node]:
                        around |= {self.held(k.node)[0] for k in o.stations if abs(k.s - t.s) <= max(o.depth, m.depth)}
                for o in self.members:
                    if o is not m and (at := o.holds(p)) and not around & {self.held(k.node)[0] for k in o.stations}:
                        self.notes.append(f"{m.name} ends at {_where(p)} inside {o.name}, {at[0]:.1f} mm off its line, and is taken as not joined to it. If it is, add "
                                          f"links=[[{_exact(o.point(at[1]))}, {_exact(p)}]].")

    def _elements(self) -> list[Element]:
        self._crossings()
        self._unjoined()
        held = {n for m in self.members for n in [st.node for st in m.stations]}
        links: dict[int, set[int]] = {n: set() for n in {self.held(n)[0] for n in held}}
        for m in self.members:
            ids = [self.held(st.node)[0] for st in m.stations]
            for a, b in zip(ids, ids[1:]):
                links[a].add(b)
                links[b].add(a)
        seen: set[int] = set()
        for start in links:
            if start in seen:
                continue
            group, queue = {start}, deque([start])
            while queue:
                for n in links[queue.popleft()] - group:
                    group.add(n)
                    queue.append(n)
            seen |= group
            if not any(self.fixed.get(n) for n in group):
                names = [m.name for m in self.members if self.held(m.stations[0].node)[0] in group]
                raise SwError(f"Nothing holds {', '.join(names[:8])}{' and more' if len(names) > 8 else ''}: no support, and no joint with a member that has "
                              f"one. {self._open_ends()}")
        if self.pinned:
            for m in self.members:
                for st in (m.stations[0], m.stations[-1]):
                    others = [t for o in self.members if o is not m for t in o.stations if self.held(t.node)[0] == self.held(st.node)[0]]
                    st.hinge = bool(others)
            for m in self.members:  # a corner where every member is hinged cannot take an arm
                for st in (m.stations[0], m.stations[-1]):
                    if st.hinge and self._all_hinged(node := self.held(st.node)[0]):
                        st.arm = [0.0, 0.0, 0.0]
                        for n in [n for n in self.host if self.held(n)[0] == node]:
                            self.host[n] = (node, [0.0, 0.0, 0.0])
        spans = sum(len(m.stations) - 1 for m in self.members)
        self.parts = 4 if spans <= 80 else 3 if spans <= 160 else 2
        out: list[Element] = []
        self.runs: list[tuple[int, int, int]] = []  # member, and the first and the last element of each piece between two stations
        for number, m in enumerate(self.members):
            spin = m.stations[0] if m.stations[0].hinge else m.stations[-1]
            spins = spin.hinge and not any(self._holds_twist(m, st) for st in m.stations)
            for a, b in zip(m.stations, m.stations[1:]):
                ends = [(node, _add(arm, st.arm), m.to_centroid) for st in (a, b) for node, arm in [self.held(st.node)]]
                pa, pb = (_add(_add(self.nodes[n], arm), c) for n, arm, c in ends)
                parts = self.parts if b.s - a.s > m.depth else 1  # a short piece hardly bends, and dividing it costs digits
                inner = []
                for k in range(1, parts):
                    self.nodes.append([p + (q - p) * k / parts for p, q in zip(pa, pb)])
                    inner.append((len(self.nodes) - 1, [0.0] * 3, [0.0] * 3))
                chain = [ends[0], *inner, ends[1]]
                for k, (i, j) in enumerate(zip(chain, chain[1:])):
                    s = (a.s + (b.s - a.s) * k / parts, b.s if k == parts - 1 else a.s + (b.s - a.s) * (k + 1) / parts)  # a station is found again by its s
                    out.append(self._element(number, s, i, j, a.hinge and k == 0, b.hinge and k == parts - 1, spins and (a is spin or b is spin)))
                self.runs.append((number, len(out) - parts, len(out) - 1))
        return out

    def _all_hinged(self, node: int) -> bool:
        return all(t.hinge for o in self.members for t in o.stations if self.held(t.node)[0] == node)

    def _holds_twist(self, m: Member, st: Station) -> bool:
        """Whether a station keeps a member from spinning about its own line: by a support, or by a member that is rigid there."""
        node = self.held(st.node)[0]
        return not st.hinge and (any(d >= 3 and abs(m.along[d - 3]) > 0.05 for d in self.fixed.get(node, ()))
                                 or any(not t.hinge for o in self.members if o is not m for t in o.stations if self.held(t.node)[0] == node))

    def _element(self, number: int, s: tuple[float, float], i: tuple[int, Vec, Vec], j: tuple[int, Vec, Vec], loose_i: bool, loose_j: bool, holds_twist: bool) -> Element:
        """An element between two ends given as (node, arm to the member's line, from there to the centroid)."""
        m = self.members[number]
        sec = m.sec
        pi, pj = (_add(_add(self.nodes[n], arm), c) for n, arm, c in (i, j))
        length = math.dist(pi, pj)
        ex = _unit(_add(pj, pi, -1.0))
        a = math.radians(sec["principal_angle"])
        strong = m.in_model((math.cos(a), math.sin(a)))
        ez = _unit(_cross(ex, strong))
        axes = [ex, _cross(ez, ex), ez]
        middle: list[dict[tuple, float]] = []
        for end, ((node, arm, c), loose) in enumerate(((i, loose_i), (j, loose_j))):
            pin = [("hinge", number, len(self._hinges), k) for k in range(3)]
            for r in axes:  # movement of the end: that of the node and its turn times the arm; beyond a hinge the member's own turn
                row = {(node, k): r[k] for k in range(3) if r[k]}
                row.update({(node, 3 + k): v for k, v in enumerate(_cross(arm if loose else _add(arm, c), r)) if abs(v) > 1e-12})
                if loose:
                    row.update({pin[k]: v for k in range(3) if abs(v := _dot(axes[k], _cross(c, r))) > 1e-12})
                middle.append(row)
            if loose:
                middle += [{key: 1.0} for key in pin]
                self.pins[(number, end)] = pin, axes
                if holds_twist:  # the hinge turns freely, but its bolts hold a member that nothing else keeps from spinning about its line
                    self.bolts[pin[0]] = (number, _add(self.nodes[node], arm), ex)
                holds_twist = False
                self._hinges.append(node)
            else:
                middle += [{(node, 3 + k): r[k] for k in range(3) if r[k]} for r in axes]
        sc = sec["torsion"][0] if "torsion" in sec else sec["centroid"]
        off = m.in_model((sc[0] - sec["centroid"][0], sc[1] - sec["centroid"][1]))
        ys, zs = _dot(off, axes[1]), _dot(off, axes[2])
        ends = [dict(r) for r in middle]
        for e in (0, 6):  # from the centroid to the shear centre, across the member
            for row, f in ((1, -zs), (2, ys)):
                if abs(f) > 1e-9:
                    for key, v in middle[e + 3].items():
                        ends[e + row][key] = ends[e + row].get(key, 0.0) + f * v
        q = [_dot(m.load, r) for r in axes]
        turn = zs * q[1] - ys * q[2]  # the load goes through the centroid
        half = [q[0] * length / 2, q[1] * length / 2, q[2] * length / 2, turn * length / 2]
        push = [*half, -q[2] * length ** 2 / 12, q[1] * length ** 2 / 12, *half, q[2] * length ** 2 / 12, -q[1] * length ** 2 / 12]
        k = stiffness(self.e, shapes.shear_modulus(self.e, self.poisson), sec["area"], sec["imax"], sec["imin"], sec["twist"][0], length)
        return Element(number, s, length, axes, ends, middle, k, push, [*q, turn])

    def _number(self) -> None:
        """Equations for the freedoms that are used and not held, numbered so that connected ones are near each other
        (reverse Cuthill-McKee)."""
        groups: dict[Any, set[tuple]] = {}
        near: dict[Any, set] = {}
        of = lambda key: ("hinge", key[2]) if key[0] == "hinge" else key[0]  # noqa: E731
        keys = [{k for row in e.ends + e.middle for k in row} for e in self.elements]
        for used in keys:
            around = {of(k) for k in used}
            for k in used:
                groups.setdefault(of(k), set()).add(k)
            for a in around:
                near.setdefault(a, set()).update(around - {a})
        order: list = []
        done: set = set()
        for start in sorted(near, key=lambda n: (len(near[n]), str(n))):
            if start in done:
                continue
            done.add(start)
            queue = deque([start])
            while queue:
                n = queue.popleft()
                order.append(n)
                for o in sorted(near[n] - done, key=lambda n: (len(near[n]), str(n))):
                    done.add(o)
                    queue.append(o)
        held = {(n, d) for n, ds in self.fixed.items() for d in ds} | set(self.bolts)
        self.free = [k for n in reversed(order) for k in sorted(groups[n], key=str) if k not in held]
        self.used = set().union(*keys)
        self.index = {k: i for i, k in enumerate(self.free)}
        self.first = list(range(len(self.free)))
        for used in keys:
            rows = [self.index[k] for k in used if k in self.index]
            if rows:
                low = min(rows)
                for r in rows:
                    self.first[r] = min(self.first[r], low)

    def _assemble(self, matrices: list[list[tuple[int, int, float]]], centroid: bool = False) -> Skyline:
        out = Skyline(self.first)
        for e, m in zip(self.elements, matrices):
            _spread(out, self.index, e.middle if centroid else e.ends, m)
        return out

    def _moves(self, e: Element, u: dict[tuple, float]) -> list[float]:
        return [_dot_row(r, u) for r in e.ends]

    def solve(self) -> None:
        """Movements at the limit load and what follows from them: reactions, forces in the members and how far they balance."""
        self._hinges: list[int] = []
        self.pins: dict[tuple[int, int], tuple[list[tuple], list[Vec]]] = {}  # the turns of a hinged end (member, 0 or 1) and their axes
        self._grips: dict[int, list[list[float]]] = {}
        self.bolts: dict[tuple, tuple[int, Vec, Vec]] = {}  # turns of hinged ends that are held all the same: member, place, axis
        self.elements = self._elements()
        self._number()
        self.stiff = self._assemble([e.k for e in self.elements])
        self.given: dict[tuple, float] = {}
        for node, arm, force, moment, end in self.forces:
            turn = _add(moment, _cross(arm, force))
            pull = [((node, k), v) for k, v in enumerate(force)]
            if end in self.pins and not any((node, 3 + k) in self.used for k in range(3)) and (math.hypot(*arm) > _MEET or not any(moment)):
                # beside a corner of hinges the member itself takes the moment
                keys, axes = self.pins[end]
                pull += [(key, _dot(turn, r)) for key, r in zip(keys, axes)]
            else:
                pull += [((node, 3 + k), v) for k, v in enumerate(turn)]
            for key, v in pull:
                if not v:
                    continue
                if key not in self.used:
                    if key[1] >= 3 and abs(v) > 1e-6 * max(1.0, math.hypot(*force)):
                        raise SwError(f"The load at {_where(_add(self.nodes[node], arm))} turns a joint where every member is hinged, so nothing carries its moment. Load the member "
                                      "itself, or use joints='rigid'.")
                    continue
                self.given[key] = self.given.get(key, 0.0) + v
        self.load = [0.0] * len(self.free)
        for key, v in self.given.items():
            if key in self.index:
                self.load[self.index[key]] += v
        for e in self.elements:
            for r, f in zip(e.ends, e.push):
                if f:
                    for key, v in r.items():
                        if key in self.index:
                            self.load[self.index[key]] += v * f
        try:
            self.factors = self.stiff.factor()
        except Mechanism as err:
            raise SwError(self._loose(err.shape)) from None
        x = self.factors.solve(self.load)
        # once more on what is left over, which takes out the rounding of the first solution
        x = _add(x, self.factors.solve(_add(self.load, self.stiff.times(x), -1.0)))
        self.u = {k: v for k, v in zip(self.free, x)}
        self.ends = [self._end_forces(e, self.u) for e in self.elements]
        self.reactions = self._reactions(self.ends)
        self.twists = self._bolt_twists()

    def _loose(self, shape: list[float]) -> str:
        """Names the movement that nothing resists."""
        moves = {k: v for k, v in zip(self.free, shape) if k[0] != "hinge"}
        slides = {k: v for k, v in moves.items() if k[1] < 3}
        top = max(slides, key=lambda k: abs(slides[k]), default=None)
        turns = {k: v for k, v in moves.items() if k[1] >= 3}
        turn = max(turns, key=lambda k: abs(turns[k]), default=None)
        if top is not None and (turn is None or abs(slides[top]) > 1e-3 * abs(turns[turn])):
            what = f"it can move along {'xyz'[top[1]]} at {_where(self.nodes[top[0]])}"
        elif turn is not None:
            what = f"it can turn about {'xyz'[turn[1] - 3]} at {_where(self.nodes[turn[0]])}"
        else:
            what = "a member can turn at its hinges"
        return f"The frame is not held: {what} without resistance. Add a support there, fix more directions, or join members that should meet. {self._open_ends()}"

    def _open_ends(self) -> str:
        if not self.free_ends:
            return "Every member end meets another member."
        return "Ends that meet no other member: " + ", ".join(f"{f['member']} at {_where(f['at'])}" for f in self.free_ends[:12]) + "."

    def _end_forces(self, e: Element, u: dict[tuple, float], factor: float = 1.0, weaken: list[tuple[int, int, float]] | None = None) -> Vec:
        move = self._moves(e, u)
        p = [-factor * f for f in e.push]
        for i, j, v in e.k:
            p[i] += v * move[j]
        for i, j, v in weaken or []:
            p[i] += factor * v * move[j]
        return p

    def _reactions(self, ends: list[Vec]) -> dict[int, Vec]:
        out = {n: [0.0] * 6 for n in self.fixed}
        for e, p in zip(self.elements, ends):
            for r, f in zip(e.ends, p):
                for (node, *rest), v in r.items():
                    if node in out and rest[0] in self.fixed[node]:
                        out[node][rest[0]] += v * f
        for (node, *rest), v in self.given.items():
            if node in out and rest[0] in self.fixed[node]:
                out[node][rest[0]] -= v
        return out

    def _bolt_twists(self) -> dict[tuple, float]:
        """The moment about its own line with which the bolts of a hinged end must keep a member from spinning, by the key in `bolts`."""
        out = dict.fromkeys(self.bolts, 0.0)
        for e, p in zip(self.elements, self.ends):
            for r, f in zip(e.ends, p):
                for key in r.keys() & out.keys():
                    out[key] += r[key] * f
        out = {key: v - self.given.get(key, 0.0) for key, v in out.items()}
        force = [0.0] * len(self.members)
        for e, p in zip(self.elements, self.ends):
            force[e.member] = max(force[e.member], *map(abs, p[:3]))
        turned = {n: (abs(v), n, at) for key, v in out.items() for n, at, _ in [self.bolts[key]] if abs(v) > 1e-6 * max(1.0, force[n] * self.members[n].depth)}
        if turned:
            v, n, at = max(turned.values())
            names = [self.members[k].name for k in turned]
            self.notes.append(f"{', '.join(names[:10])}{' and others' if len(names) > 10 else ''}: the loads act beside the member's own line and turn it about that. Only the bolts of its hinged "
                              f"ends hold it, with up to {v:.4g} N mm ({self.members[n].name} at {_where(at)}), which is not in the stresses of the members they are bolted to.")
        return out

    def balance(self) -> tuple[Vec, float]:
        """The sum of the loads, and what loads and reactions leave over: the larger of the force and of the moment (over the
        frame's size), as a part of the loads."""
        force, turn, size = [0.0] * 3, [0.0] * 3, 0.0
        total = [0.0] * 3

        def act(p: Vec, f: Vec, m: Vec, load: bool) -> None:
            nonlocal force, turn, size, total
            force, turn = _add(force, f), _add(_add(turn, m), _cross(p, f))
            size += math.hypot(*f)
            if load:
                total = _add(total, f)

        for node, arm, f, m, _ in self.forces:
            act(_add(self.nodes[node], arm), f, m, True)
        for m in self.members:
            if any(m.load):
                act(_add(m.point(m.length / 2), m.to_centroid), [v * m.length for v in m.load], [0.0] * 3, True)
        for node, r in self.reactions.items():
            act(self.nodes[node], r[:3], r[3:], False)
        for key, v in self.twists.items():
            act(self.bolts[key][1], [0.0] * 3, [v * c for c in self.bolts[key][2]], False)
        span = max(math.dist(p, q) for p in self.nodes[:200] for q in self.nodes[:200]) or 1.0
        size = max([size] + [math.hypot(*m) / span for _, _, _, m, _ in self.forces])  # a frame can be loaded by moments alone
        return total, max(math.hypot(*force), math.hypot(*turn) / span) / size if size else 0.0

    # ---- forces in the members

    def cuts(self, number: int, ends: list[Vec], factor: float = 1.0) -> list[Forces]:
        """The forces on cuts along a member: at the ends of its elements and where a shear force passes through zero."""
        m = self.members[number]
        out = []
        for e, p in zip(self.elements, ends):
            if e.member != number:
                continue
            q = [factor * v for v in e.q]
            stops = {0.0, e.length}
            for i in (1, 2):
                if q[i] and 0 < (x := -p[i] / q[i]) < e.length:
                    stops.add(x)
            ey, ez = e.axes[1:]
            for x in sorted(stops):
                n, v, w, t = (-p[i] - q[i] * x for i in range(4))
                part = x / e.length
                my = -p[4] * (1 - part) + p[10] * part - q[2] * x * (x - e.length) / 2
                mz = -p[5] * (1 - part) + p[11] * part + q[1] * x * (x - e.length) / 2
                shear = [v * a + w * b for a, b in zip(ey, ez)]
                out.append(Forces(e.s[0] + x, n, _dot(shear, m.x), _dot(shear, m.y), t, my, mz, sum(e.s) / 2))
        return out

    def spots(self, number: int) -> list[tuple[float, float]]:
        """The section's outer fibres along the local y (the strong axis) and z of the member's elements."""
        m = self.members[number]
        e = next(e for e in self.elements if e.member == number)
        return [(_dot(v, e.axes[1]), _dot(v, e.axes[2])) for v in map(m.in_model, m.sec["fibres"])]

    # ---- what the rest of the frame does for one of its members

    @cached_property
    def roads(self) -> dict[int, list[tuple[int, int]]]:
        """For every node the next ones along the members there: (node, member)."""
        out: dict[int, list[tuple[int, int]]] = {}
        for i, m in enumerate(self.members):
            ids = [self.held(st.node)[0] for st in m.stations]
            for a, b in zip(ids, ids[1:]):
                out.setdefault(a, []).append((b, i))
                out.setdefault(b, []).append((a, i))
        return out

    def _others(self, number: int, node: int) -> tuple[bool, set[int]]:
        """Whether other members or a support are at a node, and the nodes that can be reached from there without passing through this member."""
        seen, queue = {node}, deque([node])
        while queue:
            for n, i in self.roads[queue.popleft()]:
                if i != number and n not in seen:
                    seen.add(n)
                    queue.append(n)
        return bool(self.fixed.get(node)) or any(i != number for _, i in self.roads[node]), seen

    def stiff_joints(self, number: int) -> list[int]:
        """The stations of a member that may hold its section against warping: joints and supports that keep it from turning across its line."""
        m = self.members[number]
        out = []
        for i, st in enumerate(m.stations):
            node = self.held(st.node)[0]
            if not st.hinge and (any(d >= 3 and abs(m.along[d - 3]) < 0.95 for d in self.fixed.get(node, ())) or any(o != number for _, o in self.roads[node])):
                out.append(i)
        return out

    def leaning(self, number: int) -> list[float]:
        """Where a member leans on something: supports, and joints but those with a part that hangs on this member alone."""
        m = self.members[number]
        ids = [self.held(st.node)[0] for st in m.stations]
        out = []
        for st, node in zip(m.stations, ids):
            some, seen = self._others(number, node)
            if some and (any(self.fixed.get(n) for n in seen) or any(n in seen for n in ids if n != node)):
                out.append(st.s)
        return out

    @cached_property
    def pieces(self) -> list[tuple[int, list[dict[tuple, float]], list[tuple[int, int, float]]]]:
        """Every piece of a member between two stations as one element: (member, freedoms, stiffness). They move at the stations as the divided ones do."""
        out = []
        for number, i, j in self.runs:
            s = self.members[number].sec
            length = sum(e.length for e in self.elements[i:j + 1])
            k = stiffness(self.e, shapes.shear_modulus(self.e, self.poisson), s["area"], s["imax"], s["imin"], s["twist"][0], length)
            out.append((number, self.elements[i].ends[:6] + self.elements[j].ends[6:], k))
        return out

    @cached_property
    def places(self) -> dict[tuple, int]:
        """The equations of the stations alone, in the order of those of the frame."""
        used = {k for _, rows, _ in self.pieces for r in rows for k in r}
        return {k: i for i, k in enumerate(k for k in self.free if k in used)}

    @cached_property
    def joint_stiffness(self) -> tuple[Skyline, Factors]:
        """The stiffness between the stations and its factors, with a trace of a spring to the ground everywhere, for the parts that nothing holds
        once a member is taken away."""
        first = list(range(len(self.places)))
        for _, rows, _ in self.pieces:
            ids = [self.places[k] for r in rows for k in r if k in self.places]
            for i in ids:
                first[i] = min(first[i], *ids)
        out = Skyline(first)
        for _, rows, k in self.pieces:
            _spread(out, self.places, rows, k)
        for row in out.rows:
            row[-1] *= 1 + 1e-11
        return out, out.factor(zero=1e-13)

    def ways(self, number: int) -> list[dict[tuple, float] | None]:
        """Three movements at each of a member's stations, from the frame's freedoms: across the member at its shear centre (along the profile's strong
        axis), the turn sideways and the twist. The bolts of a hinged end hold the twist, but not the turn (None)."""
        m = self.members[number]
        ex, ey, ez = next(e for e in self.elements if e.member == number).axes
        centre = m.sec["torsion"][0] if "torsion" in m.sec else m.sec["centroid"]
        to_centre = m.in_model((centre[0] - m.at[0], centre[1] - m.at[1]))
        out: list[dict[tuple, float] | None] = []
        for st in m.stations:
            node, arm = self.held(st.node)
            bolted = st.hinge and self._all_hinged(node)
            turn = _cross(_add(_add(arm, st.arm), to_centre), ey)
            out.append({(node, k): ey[k] for k in range(3)} | ({} if bolted else {(node, 3 + k): turn[k] for k in range(3)}))
            out.append(None if st.hinge else {(node, 3 + k): ez[k] for k in range(3)})
            out.append({} if bolted else {(node, 3 + k): ex[k] for k in range(3)})
        return out

    def grips(self, number: int) -> list[list[float]]:
        """How far the rest of the frame, without this member and without load, gives at the member's stations: rows and columns are those of `ways`,
        for a unit force or moment of each kind."""
        if number in self._grips:
            return self._grips[number]
        m = self.members[number]
        whole, known = self.joint_stiffness
        own = [(rows, k) for n, rows, k in self.pieces if n == number]
        start = min((self.places[k] for rows, _ in own for r in rows for k in r if k in self.places), default=0)
        rest = Skyline(whole.first)
        rest.rows = [*whole.rows[:start], *map(list, whole.rows[start:])]
        for rows, k in own:
            _spread(rest, self.places, rows, k, -1.0)
        factors = rest.factor(known=known, start=start, zero=1e-13)
        ways = self.ways(number)
        out = [[0.0] * len(ways) for _ in ways]
        loose = 1e6 * m.length / (self.e * m.sec["imin"])
        for i, way in enumerate(ways):
            if way is None:
                out[i][i] = loose
                continue
            b = [0.0] * len(self.places)
            for key, v in way.items():
                if key in self.places:
                    b[self.places[key]] = v
            x = factors.solve(b)
            for j, other in enumerate(ways):
                if other:
                    out[i][j] = sum(v * x[self.places[key]] for key, v in other.items() if key in self.places)
        self._grips[number] = out
        return out

    # ---- stability and vibration

    def _weaken(self) -> list[list[tuple[int, int, float]]]:
        """Geometric stiffness of every element for its axial force at the limit load."""
        return [geometric((p[6] - p[0]) / 2, e.length) for e, p in zip(self.elements, self.ends)]

    def buckling(self) -> float:
        """By what factor all loads together may grow until the frame buckles elastically by bending, infinite when they press on nothing."""
        self.weaken = self._weaken()
        self.geometry = self._assemble(self.weaken)
        self._grown: dict[float, dict[tuple, float] | None] = {}
        top = largest_modes(self.factors, self.geometry, -1.0, 1)
        guess = 1 / top[0][0] if top else math.inf
        stands = lambda f: self.stiff.plus(self.geometry, f).factor(indefinite=True).negative == 0  # noqa: E731
        # the number of negative pivots is that of the buckling factors below f (Sturm), so this proves that none was missed
        probe = min(guess, 1e6)
        if stands(0.9999 * probe):
            return guess if guess <= 1e6 else math.inf
        low, high = 0.0, 0.9999 * probe
        while high - low > 1e-3 * high:
            mid = (low + high) / 2
            low, high = (mid, high) if stands(mid) else (low, mid)
        return low

    def grown_moves(self, factor: float) -> dict[tuple, float] | None:
        """Movements at `factor` times the limit load on the deflected frame (second order), None when it has buckled."""
        if factor not in self._grown:
            k = self.stiff.plus(self.geometry, factor).factor(indefinite=True)
            self._grown[factor] = None if k.negative else dict(zip(self.free, k.solve([factor * v for v in self.load])))
        return self._grown[factor]

    def grown(self, factor: float) -> list[Vec] | None:
        """End forces that belong to `grown_moves`."""
        u = self.grown_moves(factor)
        return None if u is None else [self._end_forces(e, u, factor, w) for e, w in zip(self.elements, self.weaken)]

    def frequencies(self, count: int) -> list[float]:
        """Lowest natural frequencies (Hz) of the unloaded frame with its own and the lumped masses."""
        weight = self._assemble([mass(self.density * s["area"], self.density * (s["imax"] + s["imin"]), e.length)
                                 for e in self.elements for s in [self.members[e.member].sec]], centroid=True)
        for node, arm, t, _ in self.lumps:
            rows = []
            for d in range(3):
                axis = [float(k == d) for k in range(3)]
                row = {(node, d): 1.0, **{(node, 3 + k): v for k, v in enumerate(_cross(arm, axis)) if v}}
                rows.append([(self.index[k], v) for k, v in row.items() if k in self.index])
            for row in rows:
                for i, a in row:
                    for j, b in row:
                        if j <= i:
                            weight.add(i, j, a * b * t)
        return [math.sqrt(1 / mu) / (2 * math.pi) for mu, _ in largest_modes(self.factors, weight, 1.0, count)]

    def grown_deflection(self, factor: float) -> float | None:
        """Largest movement of a node at `factor` times the limit load on the deflected frame."""
        u = self.grown_moves(factor)
        return None if u is None else self.largest_move(u)[0]

    def most_turn(self, number: int, u: dict[tuple, float]) -> float:
        """How far a member turns about its own line at most (rad)."""
        return max(abs(_dot_row(e.ends[i], u)) for e in self.elements if e.member == number for i in (3, 9))

    def largest_move(self, u: dict[tuple, float] | None = None) -> tuple[float, Vec]:
        """(mm, place) of what moves most: the joints on the members' lines, and the middle of the section there and where the members are divided."""
        u = self.u if u is None else u
        moved: dict[int, list[float]] = {}
        for (node, *rest), v in u.items():
            if node != "hinge" and rest[0] < 3:
                moved.setdefault(node, [0.0] * 3)[rest[0]] = v
        top = max(((math.hypot(*v), self.nodes[n]) for n, v in moved.items()), key=lambda t: t[0], default=(0.0, self.nodes[0]))
        for e in self.elements:
            for rows, s in ((e.middle[:3], e.s[0]), (e.middle[6:9], e.s[1])):
                far = math.hypot(*(sum(v * u.get(k, 0.0) for k, v in r.items()) for r in rows))
                if far > top[0] * (1 + 1e-9):
                    top = far, self.members[e.member].point(s)
        return top

    def end_loads(self, number: int) -> list[dict]:
        """What the joint at each end puts on a member at the limit load: force and moment in the model's axes, about the joint."""
        own = [i for i, e in enumerate(self.elements) if e.member == number]
        out = []
        for i, half in ((own[0], 0), (own[-1], 6)):
            e, p = self.elements[i], self.ends[i]
            at: dict[int, list[float]] = {}
            for r, f in zip(e.ends[half:half + 6], p[half:half + 6]):
                for (node, *rest), v in r.items():
                    if node != "hinge":
                        at.setdefault(node, [0.0] * 6)[rest[0]] += v * f
            [(node, f)] = at.items()
            out.append({"at": self.nodes[node], "force": f[:3], "moment": f[3:]})
        return out


# ---------------------------------------------------------------------------------------------- margins


@dataclass
class Stress:
    """Stresses on a cut (MPa): at every fibre those of bending about the strong axis, those of bending about the weak one with the warping, and the most
    that warping can add where it is not known, and over the cut the axial, the highest shear, and the highest direct one with the shear by
    von Mises, as if both were at one point."""
    strong: list[float]
    weak: list[float]
    warp: list[float]
    axial: float
    shear: float

    @property
    def bending(self) -> float:
        return max(abs(a + b) + w for a, b, w in zip(self.strong, self.weak, self.warp))

    @property
    def press(self) -> float:
        return max(w - a - b for a, b, w in zip(self.strong, self.weak, self.warp)) - self.axial

    @property
    def total(self) -> float:
        direct = max(abs(self.axial + a + b) + w for a, b, w in zip(self.strong, self.weak, self.warp))
        return math.sqrt(direct ** 2 + 3 * self.shear ** 2)


Cut = tuple[Forces, Stress]


class Turned:
    """How a member twists under its loads: by the middle of each of the frame's elements the pieces there, as (start, end, *Twisting.taken)."""

    def __init__(self) -> None:
        self.pieces: dict[float, list[tuple]] = {}

    @property
    def most(self) -> float:
        return max(abs(v) for some in self.pieces.values() for p in some for v in p[2])

    def at(self, f: Forces) -> Vec:
        """Twist, slope, moment and bimoment on a cut."""
        near = self.pieces[f.within]
        a, b, *values = next((p for p in near if f.s <= p[1]), near[-1])
        x = (f.s - a) / (b - a)
        return [v[0] * (1 - x) + v[1] * x for v in values]


def _turned(frame: Frame, number: int, ends: list[Vec], moves: dict[tuple, float], f: float) -> tuple[list[Turned], float, bool] | None:
    """How a member twists and moves sideways when its loads act on the twisted member (second order), on top of the frame's own movements and end
    forces at f times the limit load, and what part of these loads it stands before it buckles sideways: 1, or less, and then the twist does not grow in
    the result. The rest of the frame holds it as in Frame.grips, and the loads act at the shear centre. The first result leaves its section free to
    warp. How far a joint or a support holds a channel against that is not known, so for each of them there is one more for the parts beside it, as if it
    did so altogether. Last, whether the axial force alone buckles it, as in a column. None when nothing keeps the member from turning as a whole."""
    m, sec = frame.members[number], frame.members[number].sec
    ei, gj = frame.e * sec["imin"], shapes.shear_modulus(frame.e, frame.poisson) * sec["twist"][0]
    centre, _, cw = sec.get("torsion", (sec["centroid"], 0.0, 0.0))
    ecw = frame.e * cw
    polar = (sec["imax"] + sec["imin"]) / sec["area"] + math.dist(centre, sec["centroid"]) ** 2
    pieces, press, even, where, places = [], [], [], [], [0]
    torque = [0.0] * len(m.stations)  # that the rest of the frame and the loads put on the member at its stations
    for station, (i, j) in enumerate((i, j) for n, i, j in frame.runs if n == number):
        torque[station] += ends[i][3]
        torque[station + 1] += ends[j][9]
        for el, p in zip(frame.elements[i:j + 1], ends[i:j + 1]):
            many = -(-8 // (j - i + 1)) if j > i else 1  # a part between two stations that is one element is short
            if ecw:  # the warping fades within sqrt(E Cw / G J) of where it comes from
                many = min(16, max(many, math.ceil(el.length / math.sqrt(ecw / gj))))
            length, q, push = el.length / many, [f * v for v in el.q], max(0.0, (p[0] - p[6]) / 2)
            strong = [_along_piece(k / many, el.length, -p[4], p[10], -q[2]) for k in range(many + 1)]
            for k in range(many):
                pieces.append((length, strong[k], strong[k + 1], q[2]))
                press.append((push, push * polar))
                # bent about both axes, a member twists by the moment about each and the curvature about the other
                both = [_along_piece((k + x) / many, el.length, -p[4], p[10], -q[2]) * _along_piece((k + x) / many, el.length, -p[5], p[11], q[1]) for x, _ in _GAUSS]
                even.append([q[3] - v * (1 / ei - 1 / (frame.e * sec["imax"])) for v in both])
                where.append((sum(el.s) / 2, *(el.s[0] + (el.s[1] - el.s[0]) * v / many for v in (k, k + 1))))
        places.append(len(pieces))
    member = Twisting(pieces, places, frame.grips(number), ei, gj, ecw, sec.get("wagner", 0.0), press, kinks=not ecw)
    if not member.is_held():
        return None
    there = [_dot_row(way, moves) if i % 3 == 2 else 0.0 for i, way in enumerate(frame.ways(number))]
    push = [_dot(row, there) + (torque[i // 3] if i % 3 == 2 else 0.0) for i, row in enumerate(member.hold)]
    part, grows, column = 1.0, 1.0, False
    if (found := member.moves(push, even, 1.0)) is None:
        alone = Twisting([(p[0], 0.0, 0.0, 0.0) for p in pieces], places, frame.grips(number), ei, gj, ecw, press=press, kinks=not ecw)
        column = alone.is_held() and not alone.stands(1.0)
        part, high, grows = 0.0, 1.0, 0.0
        while high - part > 1e-3:
            mid = (part + high) / 2
            part, high = (mid, high) if member.stands(mid) else (part, mid)
        found = member.moves(push, even, 0.0)
    u, k = found
    out = []
    held = [(u, 0, len(pieces))] + [(member.unwarped(u, k, places[i]), places[max(0, i - 1)], places[min(i + 1, len(places) - 1)]) for i in (frame.stiff_joints(number) if ecw else [])]
    for u, first, last in held:
        turned = Turned()
        for n in range(first, last):
            middle, a, b = where[n]
            turned.pieces.setdefault(middle, []).append((a, b, *member.taken(u, n, even[n], grows)))
        out.append(turned)
    return out, part, column


def _stresses(m: Member, spots: list[tuple[float, float]], cuts: list[Forces], e: float, g: float, turned: list[Turned] | None = None) -> list[Cut]:
    """The stresses on cuts along one member, for every way that it may be `turned`. Where that is not known, for the warping of a channel that of the
    highest torque in a member whose ends cannot warp is added everywhere: B = T a tanh(L / a), a = sqrt(E Cw / G J) (see shapes.twisted)."""
    sec, gj = m.sec, g * m.sec["twist"][0]
    warp = [0.0] * len(spots)
    cw = sec["torsion"][2] if "warping" in sec else 0.0
    if cw and not turned:
        a = math.sqrt(e * cw / gj)
        b = max(abs(f.t) for f in cuts) * a * math.tanh(m.length / a)
        warp = [b * abs(w) / cw for w in sec["warping"]]
    out = []
    for f in cuts:
        shear = abs(f.vx) * sec["shear"]["x"] + abs(f.vy) * sec["shear"]["y"]
        for t in turned or [None]:
            if t and f.within not in t.pieces:
                continue
            th, slope, side, b = t.at(f) if t else (0.0, 0.0, 0.0, 0.0)
            my, mz, torque = f.my + (f.mz + side) * th, f.mz + side - f.my * th, max(abs(f.t), gj * abs(slope))
            strong, weak = [my * z / sec["imax"] for _, z in spots], [-mz * y / sec["imin"] for y, _ in spots]
            if b:
                weak = [v - b * w / cw for v, w in zip(weak, sec["warping"])]
            out.append((f, Stress(strong, weak, warp, f.n / sec["area"], shear + torque * sec["twist"][1])))
    return out


def _scaled(cuts: list[Forces], f: float) -> list[Forces]:
    return [Forces(c.s, *(f * v for v in (c.n, c.vx, c.vy, c.t, c.my, c.mz)), c.within) for c in cuts]


def assess(frame: Frame, fty: float, ftu: float | None, yield_factor: float, ultimate_factor: float) -> dict:
    """Stresses and margins of every member of a solved frame.

    The forces are first order; the margins use the larger of these and of the forces on the deflected frame at the factored
    loads. What the twist of a member does to its bending is worked out on the twisted member (see _turned). Between its joints a
    member is checked as a column with its ends held in place (K = 1; 2 when one end is free), alone and with its bending (AISC
    360, chapter C: with second-order forces K is 1), and for wall buckling, as in shapes.member_check; the frame as a whole by
    its buckling factor for bending, with Johnson's reduction for yielding or thin walls. Sideways buckling is worked out for
    every member with the hold that the rest of the frame really gives it at its joints and supports (see Frame.grips)."""
    g, most = shapes.shear_modulus(frame.e, frame.poisson), max(yield_factor, ultimate_factor)
    critical = frame.buckling()
    grown = {f: frame.grown(f) for f in {1.0, yield_factor, ultimate_factor}}
    moves = {f: frame.grown_moves(f) or {k: f * v for k, v in frame.u.items()} for f in grown}
    out: dict[str, Any] = {"members": [], "critical": critical, "short": [], "loose": [], "twist_held": {}}
    for number, m in enumerate(frame.members):
        spots = frame.spots(number)
        first = frame.cuts(number, frame.ends)
        turned, part, column = {}, {}, {}  # by the factor, and what of its loads at that factor a member stands before it buckles sideways, or as a column
        if weak := shapes.turning_matters(m.sec):
            for f in grown:
                if t := _turned(frame, number, grown[f] or [[f * v for v in p] for p in frame.ends], moves[f], f):
                    turned[f], part[f], column[f] = t
        limit = _stresses(m, spots, first, frame.e, g, turned.get(1.0))
        cuts = {f: _stresses(m, spots, _scaled(first, f), frame.e, g, turned.get(f)) + (_stresses(m, spots, frame.cuts(number, grown[f], f), frame.e, g, turned.get(f)) if grown[f] else [])
                for f in (yield_factor, ultimate_factor)}
        twist = {f: max(t.most for t in turned[f]) if f in turned else frame.most_turn(number, moves[f]) for f in (1.0, most)}
        margins: dict[str, float] = {}

        def least(name: str, value: float, margins: dict[str, float] = margins) -> None:
            margins[name] = min(margins.get(name, math.inf), value)

        for name, allowable, f in (("yield", fty, yield_factor), ("ultimate", ftu, ultimate_factor)):
            if allowable:
                stress = max(s.total for _, s in cuts[f])
                least(name, allowable / stress - 1 if stress > 0 else math.inf)
                if grown[f] is None:  # buckled before that
                    least(name, critical / f - 1)
                if part.get(f, 1.0) < 1:
                    least(name, part[f] - 1)
        if part.get(ultimate_factor, 1.0) < 1 and not column[ultimate_factor]:  # a column has margins of its own below
            least("sideways buckling", part[ultimate_factor] - 1)
        _between_joints(frame, number, limit, cuts[ultimate_factor], ultimate_factor, critical, fty, least, out)
        top, stress = max(limit, key=lambda c: c[1].total)
        out["members"].append({
            "name": m.name, "number": number, "held": out["twist_held"].get(m.name, {}), "section": m.label, "length": m.length, "axial": max((f.n for f in first), key=abs), "moment": max(math.hypot(f.my, f.mz) for f in first),
            "shear": max(math.hypot(f.vx, f.vy) for f in first), "torque": max((f.t for f in first), key=abs), "stress": stress.total, "at": m.point(top.s),
            "twist": twist[1.0], "sideways_by": min((f for f, v in part.items() if v < 1 and not column[f]), default=None), "column_by": min((f for f in column if column[f]), default=None),
            "twist_factored": twist[most] if weak else 0.0, "margins": margins})  # a round or square profile bends the same whichever way it is turned
    return out


def _between_joints(frame: Frame, number: int, limit: list[Cut], cuts: list[Cut], factor: float, critical: float, fty: float, least: Any, out: dict[str, Any]) -> None:
    """The buckling margins of the parts of a member between the joints and supports that hold it: `limit` at the limit load, `cuts` at
    `factor` times that."""
    m, e = frame.members[number], frame.e
    sec, area, gj = m.sec, m.sec["area"], shapes.shear_modulus(frame.e, frame.poisson) * m.sec["twist"][0]
    wall = shapes.wall_limit(sec, e, frame.poisson, fty)
    start = shapes.johnson(wall[2], fty) if wall else fty  # of the column curve, see shapes.column_limit
    if wall and (press := max(s.press for _, s in cuts)) > 0:
        least("wall buckling", shapes.johnson(wall[2], fty) / press - 1)
    within = lambda what, a, b: [c for c in what if a < c[0].within < b]  # noqa: E731
    bends = shapes.may_buckle_sideways(sec) and max(max(map(abs, s.strong)) for _, s in limit) > 1e-6 * fty
    ecw = e * sec["torsion"][2] if "torsion" in sec else 0.0
    pressed = max(-f.n for f, _ in cuts) > 1e-9 * fty * area
    parts = _twisting_parts(frame, number, gj) if bends or (ecw and pressed) else []
    twist = []  # where a profile whose twist also depends on its length twists under compression, as a stress
    if ecw and pressed:
        (sx, sy), (cx, cy) = sec["torsion"][0], sec["centroid"]
        polar = sec["imax"] + sec["imin"] + area * ((sx - cx) ** 2 + (sy - cy) ** 2)
        for part in parts:
            still = [(length, 0.0, 0.0, 0.0) for length, *_ in part.pieces]
            twist.append((part, twist_buckling(still, part.places, part.give, 1e-6 * e * sec["imin"], gj, ecw, press=polar) or gj / polar))
    held = [st.s for st in m.stations if st.joint or frame.fixed.get(frame.held(st.node)[0])]
    stops = sorted({*held, 0.0, m.length})
    leans = frame.leaning(number) if pressed and shapes.twists_as_it_bends(sec) else []
    columns = []  # what the parts carry of their column load
    for a, b in zip(stops, stops[1:]):
        free = any(s not in held for s in (a, b))
        here, now = within(cuts, a, b), within(limit, a, b)
        span = b - a
        if span < 5 * m.depth and m.name not in out["short"]:
            out["short"].append(m.name)
        press = max(0.0, max(-f.n for f, _ in here))
        if press <= 1e-9 * fty * area:
            continue
        k = 2.0 if free else 1.0
        bow = k * span  # with the twist it also bows past a joint that holds nothing, which the frame's own buckling does not know
        if leans:
            ends = [max((s for s in leans if s <= a + 1e-6), default=None), min((s for s in leans if s >= b - 1e-6), default=None)]
            bow = max(bow, ((ends[1] if ends[1] is not None else m.length) - (ends[0] or 0.0)) * (2.0 if None in ends else 1.0))
        alone = min((s for part, s in twist if part.start < b and a < part.end), default=None)
        euler = math.pi ** 2 * e / (k * span / sec["r_min"]) ** 2
        torsional = shapes._torsional_buckling(sec, bow, e, frame.poisson, alone)
        elastic = min(euler, torsional or euler, wall[2] if wall else euler)
        way, crit = shapes.column_limit(sec, euler, torsional, wall, fty)
        mode = "wall buckling" if way.startswith("local") else "torsional buckling" if way == "torsional-flexural" else "buckling"
        used = press / (crit * area)
        columns.append((a, b, used))
        least(mode, 1 / used - 1)
        if press > shapes.SLIGHT_COMPRESSION * elastic * area:
            least("compression with bending", 1 / (used + max(s.bending for _, s in here) / fty) - 1)
        first = max(-f.n for f, _ in now)
        if first > 1e-9 * fty * area and critical < math.inf:  # the whole frame buckles when the first-order force in this member is critical times this
            least("frame buckling", shapes.johnson(critical * first / area, start) * area / (factor * first) - 1)
    for part in parts if bends else []:
        here, now = within(cuts, part.start, part.end), within(limit, part.start, part.end)
        bent = max(max(map(abs, s.strong)) for _, s in now)
        if bent <= 1e-6 * fty:
            continue
        grow = twist_buckling(part.pieces, part.places, part.give, e * sec["imin"], gj, ecw, sec["wagner"])
        if grow is None:
            out["loose"] += [m.name] if m.name not in out["loose"] else []
            continue
        if shapes.yields_before_sideways(sec, grow * bent, fty):
            continue
        allowable = shapes.johnson(grow * bent, fty)
        used = max((u for a, b, u in columns if a < part.end and part.start < b), default=0.0)
        # the stresses of both axes with their signs at each point (AISC 360, H2), but no less than the bending about the strong axis alone
        least("sideways buckling", 1 / (used + max(max(abs(p) / allowable, abs(p / allowable + q / fty)) + w / fty for _, s in here
                                                   for p, q, w in zip(s.strong, s.weak, s.warp))) - 1)
        out["twist_held"].setdefault(m.name, {}).update({s: firm for s, firm in part.holds})


@dataclass
class TwistingPart:
    """A part of a member that twists by itself, for twist_buckling."""
    start: float
    end: float
    pieces: list[tuple[float, float, float, float]]
    places: list[int]
    give: list[list[float]]
    holds: list[tuple[float, bool]]  # where the frame resists its twist at all, and whether as good as rigidly


def _twisting_parts(frame: Frame, number: int, gj: float) -> list[TwistingPart]:
    """The parts of a member between the places where the frame holds it so firmly against twist that they do not feel each other."""
    m = frame.members[number]
    give = frame.grips(number)
    at = [st.s for st in m.stations]
    near = [min(abs(s - t) for t in at if t != s) for s in at]
    stiff = [near[i] / gj / max(give[3 * i + 2][3 * i + 2], 1e-30) for i in range(len(at))]  # beside the member's own over the shorter piece there
    out = []
    ends = [i for i in range(len(at)) if i in (0, len(at) - 1) or stiff[i] >= 50]
    for i, j in zip(ends, ends[1:]):
        pieces, places, s = [], [], at[i]
        for e, p in zip(frame.elements, frame.ends):
            if e.member != number or not at[i] < sum(e.s) / 2 < at[j]:
                continue
            if s in at:
                places.append(len(pieces))
            if e.length < 2 * m.depth or frame.parts > 3:
                pieces.append((e.length, -p[4], p[10], e.q[2]))
            else:  # a large frame is divided coarsely
                middle = (p[10] - p[4]) / 2 + e.q[2] * e.length ** 2 / 8
                pieces += [(e.length / 2, -p[4], middle, e.q[2]), (e.length / 2, middle, p[10], e.q[2])]
            s = e.s[1]
        places.append(len(pieces))
        rows = [3 * k + d for k in range(i, j + 1) for d in range(3)]
        out.append(TwistingPart(at[i], at[j], pieces, places, [[give[a][b] for b in rows] for a in rows], [(at[k], stiff[k] >= 50) for k in range(i, j + 1) if stiff[k] > 0.1]))
    return out
