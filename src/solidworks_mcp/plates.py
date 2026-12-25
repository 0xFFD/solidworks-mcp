"""Hand calculations for flat panels in plain Python, for plate_check: pressure, buckling and holes (mm, N, MPa).

Nothing here talks to SolidWorks, so it is unit tested directly. All of it is linear theory of thin plates."""

from __future__ import annotations

import math

from .shapes import johnson


def supported_plate(a: float, b: float, poisson: float) -> tuple[float, float]:
    """A rectangle on simple supports under even pressure q: (alpha, beta) with the deflection alpha q b^4 / (E t^3) and the stress beta
    q b^2 / t^2 in the middle, b the shorter side. Navier's double sine series (Timoshenko and Woinowsky-Krieger, Theory of Plates
    and Shells, 2nd ed., section 30); at a / b = 2 and nu = 0.3 0.1106 and 0.6102 (Roark, table 11.4: 0.1110 and 0.6102)."""
    a, b = max(a, b), min(a, b)
    w = along = across = 0.0
    r = b / a
    last = 2 * round(30 * max(1.0, a / b)) + 1
    for m in range(1, last + 1, 2):
        for n in range(1, 62, 2):
            p, q = (m * r) ** 2, n * n  # b^2 (m / a)^2 and b^2 (n / b)^2
            sign = -1 if (m + n) % 4 == 0 else 1  # sin(m pi / 2) sin(n pi / 2)
            c = 16 * sign / (math.pi ** 2 * m * n * (p + q) ** 2)
            w += c / math.pi ** 4
            along += c / math.pi ** 2 * (p + poisson * q)
            across += c / math.pi ** 2 * (q + poisson * p)
    return 12 * (1 - poisson ** 2) * w, 6 * max(along, across)


def clamped_plate(a: float, b: float, poisson: float) -> tuple[float, float, float]:
    """The same with clamped edges: (alpha, beta at the middle of the long edges, beta in the middle). Energy method (Ritz) with
    w = (1 - x^2)^2 (1 - y^2)^2 times a polynomial in x^2 and y^2 on -1..1 in both directions, which is within 0.2 % of
    Roark's table 11.4 (all edges fixed) up to a / b = 2. A longer plate takes the values of an endless strip where they are higher."""
    a, b = max(a, b), min(a, b)
    r = min(a / b, 3.0)
    n = 5

    def one_way(i: int) -> tuple[list[float], list[float]]:
        """x^(2 i) (1 - x^2)^2 as coefficients of the even powers, and its second derivative."""
        f = [0.0] * (i + 3)
        f[i], f[i + 1], f[i + 2] = 1.0, -2.0, 1.0
        return f, [(2 * k + 2) * (2 * k + 1) * f[k + 1] for k in range(i + 2)]

    def area(p: list[float], q: list[float]) -> float:
        return sum(2 * c * d / (2 * (i + j) + 1) for i, c in enumerate(p) for j, d in enumerate(q))

    f = [one_way(i) for i in range(n)]
    s0 = [[area(f[i][0], f[j][0]) for j in range(n)] for i in range(n)]
    s1 = [[area(f[i][1], f[j][0]) for j in range(n)] for i in range(n)]
    s2 = [[area(f[i][1], f[j][1]) for j in range(n)] for i in range(n)]
    terms = [(i, j) for i in range(n) for j in range(n)]
    # x runs along a, scaled by a / 2, y along b: w'''' terms times (b / 2)^4 / D
    lhs = [[s2[i][k] * s0[j][m] / r ** 4 + (s1[i][k] * s1[m][j] + s1[k][i] * s1[j][m]) / r ** 2 + s0[i][k] * s2[j][m] for k, m in terms] for i, j in terms]
    rhs = [area(f[i][0], [1.0]) * area(f[j][0], [1.0]) for i, j in terms]
    c = _solve(lhs, rhs)
    w = sum(v for v, (i, j) in zip(c, terms) if i == j == 0) / 16  # q b^4 / D
    middle = sum(v * (f[j][1][0] * (i == 0) + poisson * f[i][1][0] * (j == 0) / r ** 2) for v, (i, j) in zip(c, terms))
    edge = sum(v * sum(f[j][1]) for v, (i, j) in zip(c, terms) if i == 0)
    # moment = D (w,yy + nu w,xx) = q (b / 2)^4 (2 / b)^2 x sum = q b^2 / 4 x sum; stress = 6 moment / t^2
    alpha, at_edge, at_middle = 12 * (1 - poisson ** 2) * w, 6 / 4 * abs(edge), 6 / 4 * abs(middle)
    if a / b > 2:  # nearly a strip: q b^2 / 12 at the edges, q b^2 / 24 in the middle, q b^4 / (384 D)
        alpha, at_edge, at_middle = max(alpha, 12 * (1 - poisson ** 2) / 384), max(at_edge, 0.5), max(at_middle, 0.25)
    return alpha, at_edge, at_middle


def _solve(m: list[list[float]], b: list[float]) -> list[float]:
    """Gaussian elimination with the largest pivot of the column."""
    rows = [[*r, v] for r, v in zip(m, b)]
    n = len(rows)
    for i in range(n):
        p = max(range(i, n), key=lambda k: abs(rows[k][i]))
        rows[i], rows[p] = rows[p], rows[i]
        for k in range(i + 1, n):
            f = rows[k][i] / rows[i][i]
            rows[k] = [x - f * y for x, y in zip(rows[k], rows[i])]
    x = [0.0] * n
    for i in range(n - 1, -1, -1):
        x[i] = (rows[i][n] - sum(rows[i][j] * x[j] for j in range(i + 1, n))) / rows[i][i]
    return x


def compression_factor(a: float, b: float) -> tuple[float, int]:
    """k of a simply supported rectangle pressed along a: (k, half waves), sigma = k pi^2 E / (12 (1 - nu^2)) (t / b)^2 with b the
    loaded width: the least of (m b / a + a / (m b))^2 (Timoshenko and Gere, Theory of Elastic Stability, 9.2)."""
    ratio = a / b
    return min(((m / ratio + ratio / m) ** 2, m) for m in range(1, max(2, math.ceil(ratio) + 1) + 1))


def shear_factor(a: float, b: float) -> float:
    """k of a simply supported rectangle in shear, tau = k pi^2 E / (12 (1 - nu^2)) (t / b)^2 with b the shorter side: 5.35 + 4 (b / a)^2
    (Timoshenko and Gere, 9.7)."""
    a, b = max(a, b), min(a, b)
    return 5.35 + 4 * (b / a) ** 2


def hole_factor(ratio: float) -> float:
    """Stress concentration at a round hole in the middle of a strip in tension, on the net section, for hole / width: Roark's Formulas
    for Stress and Strain, table 17.1 (a fit to Howland's theory, which goes up to 0.5)."""
    return 3 - 3.14 * ratio + 3.667 * ratio ** 2 - 1.527 * ratio ** 3


def panel_buckling(a: float, b: float, t: float, press: float, shear: float, e: float, poisson: float, fty: float) -> dict:
    """A simply supported a x b panel with a stress along a (positive presses) and a shear stress: the limits of each alone, and
    the factor on both together at which it buckles: press / limit + (shear / limit)^2 = 1 (Timoshenko and Gere, 9.7; Bruhn,
    Analysis and Design of Flight Vehicle Structures, C5). Johnson's parabola takes yielding into account."""
    unit = math.pi ** 2 * e / (12 * (1 - poisson ** 2)) * t * t
    k1, waves = compression_factor(a, b)
    k2 = shear_factor(a, b)
    limits = johnson(k1 * unit / b ** 2, fty), johnson(k2 * unit / min(a, b) ** 2, fty / math.sqrt(3))
    r1, r2 = press / limits[0], shear / limits[1]
    factor = 2 / (r1 + math.sqrt(r1 * r1 + 4 * r2 * r2)) if r1 or r2 else math.inf
    return {"press": press, "shear": shear, "press_limit": limits[0], "shear_limit": limits[1], "k_press": k1, "waves": waves, "k_shear": k2, "factor": factor}
