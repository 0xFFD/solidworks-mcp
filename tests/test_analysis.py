"""Hand calculations behind frame_check, member_check, joint_check and plate_check, against closed forms, published values and
equilibrium or energy checks of their own. No SolidWorks."""

from __future__ import annotations

import math
from types import SimpleNamespace

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest

from solidworks_mcp import frame as fr
from solidworks_mcp import joints, plates, shapes
from solidworks_mcp import tools_analysis as ta
from solidworks_mcp import tools_weldment as tw
from solidworks_mcp.errors import SwError

E, NU = 71000.0, 0.33
G = E / 2.66
FIXED = list(fr.DIRECTIONS)
O = [0.0, 0.0, 0.0]  # noqa: E741


def _member(name: str, a: tuple, b: tuple, shape: str, size: list[float], x: tuple) -> fr.Member:
    return ta._given_member({"name": name, "from": a, "to": b, "shape": shape, "size": size, "x_axis": x}, 1)


def _solved(members: list[fr.Member], supports: list, forces: list = (), **options) -> fr.Frame:
    f = fr.Frame(members, E, NU, **options)
    for at, held in supports:
        f.support(list(at), held)
    for at, force, moment in forces:
        f.force(list(at), force, moment)
    f.solve()
    assert f.balance()[1] < 1e-8
    return f


# ------------------------------------------------------------------------------------------- one member

def test_lateral_buckling_against_published_factors():
    """Critical loads of a strip in sqrt(E Iy G J) / L^2 (Timoshenko and Gere, chapter 6), and a uniform moment with warping, which has
    the closed form pi sqrt(E Iy G J (1 + pi^2 E Cw / (G J L^2))) / L."""
    def f(moment, **k):
        return shapes.lateral_buckling(moment, 1.0, 1.0, 1.0, **k)

    assert f(lambda x: 1 - x, free_end=True) == pytest.approx(4.013, rel=1e-3)
    assert f(lambda x: (1 - x) ** 2 / 2, free_end=True) == pytest.approx(12.85, rel=1e-3)
    assert f(lambda x: min(x, 1 - x) / 2) == pytest.approx(16.94, rel=1e-3) and f(lambda x: x * (1 - x) / 2) == pytest.approx(28.3, rel=1e-3)
    assert f(lambda x: 1.0) == pytest.approx(math.pi, rel=1e-4) and f(lambda x: 1.0, free_end=True) == pytest.approx(math.pi / 2, rel=1e-4)
    for warp in (0.1, 1.0, 10.0):
        assert f(lambda x: 1.0, ecw=warp) == pytest.approx(math.pi * math.sqrt(1 + math.pi ** 2 * warp), rel=1e-4)
    # a load above the shear centre: 4.013 (1 - a / L sqrt(E Iy / (G J))) and 16.94 (1 - 1.74 a / L ...) for small a
    assert f(lambda x: 1 - x, free_end=True, point=(1.0, 1.0), height=0.01) == pytest.approx(4.013 * 0.99, rel=1e-3)
    assert f(lambda x: min(x, 1 - x) / 2, point=(0.5, 1.0), height=0.01) == pytest.approx(16.94 * (1 - 0.0174), rel=2e-3)
    # and with warping, the three-factor formula with C1 = 1.348, C2 = 0.630 (NCCI SN003) for a point load at mid-span
    c = 0.63 * 0.1
    assert f(lambda x: min(x, 1 - x) / 2, point=(0.5, 1.0), height=0.1, ecw=0.05) / 4 == pytest.approx(
        1.348 * math.pi ** 2 * (math.sqrt(0.05 + 1 / math.pi ** 2 + c * c) - c), rel=0.03)
    bar = shapes.section_properties("flat_bar", [100, 5])
    for case, critical in ((("cantilever", "point"), 159.2), (("simply_supported", "point"), 672.0), (("simply_supported", "distributed"), 1122.6)):
        edge, centre = shapes._sideways(bar, 1.0, *case, 1500, E, NU)
        assert centre == pytest.approx(critical, rel=1e-3) and 0.94 < edge / centre < 0.98


def test_sideways_buckling_of_profiles_that_are_not_symmetric():
    """AISC 360, table C-F10.1, gives twice the constant of M / G J for angles (inches); a uniform moment then has the closed form pi^2 E Iz / L^2
    (b / 2 + sqrt(b^2 / 4 + (E Cw + G J L^2 / pi^2) / E Iz)), by both of the solutions used here. Angles and wide channels are judged by it."""
    for (a, b), beta in (((8, 6), 3.31), ((8, 4), 5.48), ((6, 4), 3.14), ((5, 3), 2.99), ((4, 3), 1.65), ((3, 2), 1.56), ((4, 4), 0)):
        for legs in ((a, b), (b, a)):
            assert abs(shapes.section_properties("angle", [*legs, 0.25])["wagner"]) == pytest.approx(beta, rel=0.013, abs=1e-9)
    assert shapes.section_properties("channel", [100, 50, 4])["wagner"] == pytest.approx(0, abs=1e-9) and shapes.section_properties("rect_tube", [40, 60, 3])["wagner"] == 0
    length = 2000.0
    for shape, size in (("angle", [60, 40, 5]), ("channel", [20, 60, 4])):
        sec = shapes.section_properties(shape, size)
        side, gj, ecw, b = E * sec["imin"], G * sec["twist"][0], E * sec["torsion"][2], sec["wagner"]
        for sign in (1, -1):
            exact = math.pi ** 2 * side / length ** 2 * (sign * b / 2 + math.sqrt(b * b / 4 + (ecw + gj * length ** 2 / math.pi ** 2) / side))
            assert shapes.lateral_buckling(lambda x, s=sign: s, length, side, gj, ecw, skew=b) == pytest.approx(exact, rel=1e-3)
            held = [[0.0, 0, 0, 0, 0, 0], [0, 1e3, 0, 0, 0, 0], [0.0] * 6, [0.0] * 6, [0, 0, 0, 0, 1e3, 0], [0.0] * 6]  # both ends may turn sideways
            assert fr.twist_buckling([(length / 4, sign, sign, 0.0)] * 4, [0, 4], held, side, gj, ecw, b) == pytest.approx(exact, rel=1e-3)
    # a wide channel, 98.5 N at the tip of 4 m: with its flanges' tips in compression it stands 0.82 times that, with the web in compression 1.35
    # times; and an angle stands more with its short leg in compression
    case = {"supports": [{"at": O, "fix": "fixed"}], "e_modulus": E, "yield_strength": 276, "members": [{"from": O, "to": [4000, 0, 0], "shape": "channel", "size": [20, 60, 4], "x_axis": [0, 1, 0]}]}
    tips, web = (ta.frame_check(loads=[{"at": [4000, 0, 0], "force": [0, f, 0]}], **case) for f in (98.5, -98.5))
    sec = shapes.section_properties("channel", [20, 60, 4])
    factors = [shapes.lateral_buckling(lambda x, s=s: s * 98.5 * 4000 * (1 - x), 4000, E * sec["imin"], G * sec["twist"][0], E * sec["torsion"][2], True, skew=sec["wagner"]) for s in (1, -1)]
    assert [m["members"][0]["ms_buckling"] for m in (tips, web)] == pytest.approx(sorted(f / 1.5 - 1 for f in factors), abs=2e-3)
    assert tips["ok"] is web["ok"] is False
    for shape, size, way in (("angle", [60, 40, 5], "y"), ("channel", [20, 60, 4], "x")):
        r = tw.member_check(shape=shape, size=size, length=4000, support="cantilever", load=200, direction=way, e_modulus=E, yield_strength=276)
        assert r["lateral_buckling"]["ms"] < 0 and r["ok"] is False and "not checked" not in r.get("note", "")
    angle = [tw.member_check(shape="angle", size=[60, 40, 5], length=4000, support="cantilever", load=f, direction="y", e_modulus=E, yield_strength=276)["lateral_buckling"] for f in (60, -60)]
    assert angle[0]["with_load_at_shear_centre_Nmm"] > 1.1 * angle[1]["with_load_at_shear_centre_Nmm"]


def test_compression_makes_bending_grow():
    """Moment factors at half the buckling load (Timoshenko and Gere, chapter 1); the deflection of a mid-span load grows by 3 (tan u - u) / u^3,
    and every factor nears 1 / (1 - P / Pcr) for small loads."""
    ei, length = 1e6, 100.0
    for case, factor in ((("simply_supported", "distributed"), 2.0299), (("simply_supported", "point"), 1.8168), (("cantilever", "point"), 1.8168),
                         (("cantilever", "distributed"), 1.6037), (("fixed_fixed", "distributed"), 1.6359), (("fixed_fixed", "point"), 1.8168)):
        critical = math.pi ** 2 * ei / (shapes._BEAM_CASES[case][3] * length) ** 2
        assert shapes.amplified(*case, critical / 2, length, ei)[0] == pytest.approx(factor, abs=1e-4)
        assert shapes.amplified(*case, 0.0, length, ei) == (1, 1) and shapes.amplified(*case, critical * 1.01, length, ei) == (math.inf, math.inf)
        below, above = (shapes.amplified(*case, critical * p, length, ei) for p in (0.9999e-3, 1.0001e-3))
        assert below == pytest.approx(above, rel=5e-4)  # the switch to the short form
    u = length / 2 * math.sqrt(math.pi ** 2 / (2 * length ** 2))
    assert shapes.amplified("simply_supported", "point", math.pi ** 2 * ei / (2 * length ** 2), length, ei)[1] == pytest.approx(3 * (math.tan(u) - u) / u ** 3)


def test_channel_twisted_by_its_load():
    """100x50x4, 1 m cantilever, 500 N on the web: e = 18.0, a = 439.4 mm, twist 2.687 degrees (4.19 without warping), warping stress 18.76 MPa at the
    flange tips. The sectorial coordinate behind it must do no work with an axial force or with either bending."""
    d = [100.0, 50.0, 4.0]
    sec = shapes.section_properties("channel", d)
    (sx, _), j, cw = sec["torsion"]
    gj, ecw = G * j, E * cw
    a = math.sqrt(ecw / gj)
    assert a == pytest.approx(439.4, abs=0.1) and sx == pytest.approx(-16.0, abs=0.01)
    r = tw.member_check(shape="channel", size=d, length=1000, support="cantilever", load=500, load_at="web", e_modulus=E, yield_strength=276)
    twist = 500 * 18.0 * 1000 / gj * (1 - a / 1000 * math.tanh(1000 / a))
    assert r["torsion"]["twist_deg"] == pytest.approx(math.degrees(twist), rel=1e-3) and math.degrees(twist) == pytest.approx(2.687, abs=2e-3)
    assert r["torsion"]["warping_stress_MPa"] == pytest.approx(18.76, abs=0.01) and r["torsion"]["shear_stress_MPa"] == pytest.approx(500 * 18 * 4 / j, rel=1e-3)
    assert r["bending_stress_MPa"] == pytest.approx(500 * 1000 * 50 / sec["ixx"], rel=1e-3)
    # 75 and 80 N on a thin long one: 9.4 and 10.03 degrees at 1.5 times that, where the formulas end and no verdict but a bad one is given
    far = [tw.member_check(shape="channel", size=[100, 50, 2], length=2000, support="cantilever", load=n, load_at="web", e_modulus=E, yield_strength=fy, braced=True)
           for n, fy in ((75, 900), (80, 900), (80, 10))]
    assert [x["ok"] for x in far] == [True, None, False] and "10 degrees" in far[1]["warning"] and "bring the load to the shear centre" in far[1]["warning"] and "warning" not in far[0]
    assert far[1]["torsion"]["twist_at_factored_loads_deg"] == 10.03 == pytest.approx(1.5 * far[1]["torsion"]["twist_deg"], abs=0.01)
    # sectorial coordinate on the walls' centrelines: integrals of w, w y and w^2 = Cw
    corner, tip = sec["warping"][3], sec["warping"][2]
    flange, web = 48.0, 96.0
    walls = [(corner, tip, flange, 48.0, 48.0), (-corner, -tip, flange, -48.0, -48.0), (-corner, corner, web, -48.0, 48.0)]
    assert sum(4 * n * (p + q) / 2 for p, q, n, _, _ in walls) == pytest.approx(0, abs=1e-6)
    assert sum(4 * n * (2 * p * u + 2 * q * v + p * v + q * u) / 6 for p, q, n, u, v in walls) == pytest.approx(0, abs=1e-6 * cw)
    assert sum(4 * n * (p * p + p * q + q * q) / 3 for p, q, n, _, _ in walls) == pytest.approx(cw, rel=1e-9)
    # with equal and opposite torque the warping stress changes sign but the member is as strong
    other = tw.member_check(shape="channel", size=d, length=1000, support="cantilever", load=-500, load_at="web", e_modulus=E, yield_strength=276)
    assert other["ms_yield"] == r["ms_yield"]
    plain = tw.member_check(shape="channel", size=d, length=1000, support="cantilever", load=500, braced=True, e_modulus=E, yield_strength=276)
    assert "torsion" not in plain and "lateral_buckling" not in plain and plain["ms_yield"] == pytest.approx(276 / (500000 * 50 / sec["ixx"]) - 1, abs=1e-3)


def test_uniform_torque_solves_its_equation():
    """twisted() for an even torque, against a finite-difference solution of E Cw th'''' - G J th'' = m."""
    length, gj, ecw, n = 1000.0, 1.0e8, 2.1e13, 400
    h = length / n
    for support in ("simply_supported", "fixed_fixed"):
        a, b, c = ecw / h ** 4, -4 * ecw / h ** 4 - gj / h ** 2, 6 * ecw / h ** 4 + 2 * gj / h ** 2
        rows = [[0.0] * 5 for _ in range(n - 1)]  # bands of the points 1..n-1; th is 0 at both ends
        for i in range(n - 1):
            rows[i] = [a if i > 1 else 0.0, b if i > 0 else 0.0, c, b if i < n - 2 else 0.0, a if i < n - 3 else 0.0]
        mirror = -1 if support == "simply_supported" else 1  # th'' = 0, or th' = 0
        rows[0][2] += mirror * a
        rows[-1][2] += mirror * a
        x = [2.0] * (n - 1)
        for i in range(n - 1):  # elimination in the band
            for k in (1, 2):
                if i + k < n - 1:
                    f = rows[i + k][2 - k] / rows[i][2]
                    for col in range(3):
                        if 2 - k + col < 5:
                            rows[i + k][2 - k + col] -= f * rows[i][2 + col]
                    x[i + k] -= f * x[i]
        for i in reversed(range(n - 1)):
            x[i] = (x[i] - sum(rows[i][2 + k] * x[i + k] for k in (1, 2) if i + k < n - 1)) / rows[i][2]
        twist, bimoment = shapes.twisted(support, "distributed", 2.0 * length, length, gj, ecw)
        assert twist == pytest.approx(max(x), rel=2e-3)
        middle = ecw * (2 * x[n // 2 - 1] - x[n // 2 - 2] - x[n // 2]) / h ** 2
        end = 2 * ecw * x[0] / h ** 2
        assert bimoment == pytest.approx(middle if support == "simply_supported" else end, rel=2e-2)


def test_member_check_reports_the_new_modes():
    base = {"e_modulus": E, "yield_strength": 276}
    r = tw.member_check(shape="flat_bar", size=[5, 100], length=1500, load=600, **base)  # stands 672 N at the shear centre, 638 N on its edge
    assert r["ok"] is False and r["ms_yield"] > 5 and r["lateral_buckling"]["ms"] == pytest.approx(637.86 / 900 - 1, abs=2e-3)
    assert tw.member_check(shape="flat_bar", size=[5, 100], length=1500, load=600, braced=True, **base)["ok"] is True
    assert tw.member_check(shape="flat_bar", size=[5, 100], length=1500, load=600, direction="x", **base).get("lateral_buckling") is None
    r = tw.member_check(shape="flat_bar", size=[5, 100], length=1500, load=800, **base)
    assert r["max_stress_MPa"] is None and r["deflection_mm"] is None and r["ms_yield"] < 0 and "buckles" in r["warning"]
    # half of the Euler load: the moment is 1.8168 times as large, the axial stress stays apart
    sec = shapes.section_properties("square_tube", [25, 2])
    euler = math.pi ** 2 * E * sec["imin"] / 1000 ** 2
    r = tw.member_check(shape="square_tube", size=[25, 2], length=1000, load=50, axial=-euler / 2, ultimate_factor=1.0, **base)
    assert r["moment_amplification"] == pytest.approx(1.8168, abs=2e-3)
    assert r["max_stress_MPa"] == pytest.approx(1.8168 * r["bending_stress_MPa"] + euler / 2 / sec["area"], rel=2e-3)
    assert r["beam_column"]["ms"] == pytest.approx(1 / (0.5 + 1.8168 * r["bending_stress_MPa"] / 276) - 1, abs=2e-3)
    # the margin is that of the factored loads: at exactly that factor the stress is the allowable
    f = 1.4
    r1 = tw.member_check(shape="square_tube", size=[25, 2], length=1000, load=50 * f, axial=-0.4 * euler * f, yield_factor=1, **base)
    r2 = tw.member_check(shape="square_tube", size=[25, 2], length=1000, load=50, axial=-0.4 * euler, yield_factor=f, **base)
    assert r1["ms_yield"] == r2["ms_yield"]
    # a tube loaded 60 mm off its middle: Bredt, T L / (4 G J) and T / (4 Am t)
    r = tw.member_check(shape="square_tube", size=[25, 2], length=1000, load=50, load_at=[60, 0], **base)
    j = 2 * 23 ** 3 * 2 / 2
    assert r["torsion"]["twist_deg"] == pytest.approx(math.degrees(3000 * 1000 / (4 * G * j)), rel=1e-3)
    assert r["torsion"]["shear_stress_MPa"] == pytest.approx(3000 / (4 * 23 ** 2 * 2), rel=1e-3)
    for bad, says in ((dict(shape="square_tube", size=[25, 2], load_at="web"), "channel"), ({}, "one of them"), (dict(shape="angle", size=[50, 30, 4], direction=[0, 1, 0]), "'x' or 'y'"),
                      (dict(section="face@0,0,0", size=[1]), "go with shape")):
        with pytest.raises(SwError, match=says):
            tw.member_check(length=1000, load=50, **bad, **base)


def test_a_member_past_its_buckling_load_never_passes():
    """A 100x4 tube, 2 m cantilever, 1200 N at the tip, buckles under pi^2 E I / 16 m^2 = 103.5 kN, 1.5 x 69.0 kN. From there on the stresses without growth
    count besides: 1 / (1 + 1.5 x 1200 x 2000 / 47292 / 276) - 1 = -0.216, as in the frame. A round bar 39.7 mm, fixed on both ends, 4141 N and
    261.2 kN: 211.0 + 166.0 MPa against 250."""
    tube = {"shape": "square_tube", "size": [100, 4], "length": 2000, "support": "cantilever", "direction": "x", "e_modulus": E, "yield_strength": 276, "ultimate_strength": 310}
    sec = shapes.section_properties("square_tube", [100, 4])
    critical = math.pi ** 2 * E * sec["imin"] / 4000 ** 2 / 1.5
    assert critical == pytest.approx(69010, abs=10)
    for part in (0.9, 0.999, 1.0001, 1.001, 1.1, 1.6):
        r = tw.member_check(**tube, load=1200, axial=-critical * part)
        assert r["ok"] is False and r["beam_column"]["ms"] < -0.2 and ("buckles" in r.get("warning", "")) is (part > 1)
    r, f = tw.member_check(**tube, load=1200, axial=-69030), ta.frame_check(
        members=[{"from": O, "to": [2000, 0, 0], "shape": "square_tube", "size": [100, 4], "x_axis": [0, 0, 1]}], supports=[{"at": O, "fix": "fixed"}],
        loads=[{"at": [2000, 0, 0], "force": [-69030, 0, 1200]}], e_modulus=E, yield_strength=276, ultimate_strength=310)
    assert r["beam_column"]["ms"] == f["worst"]["ms"] == pytest.approx(1 / (69030 / 69010 + 1800 * 2000 * 50 / sec["imax"] / 276) - 1, abs=2e-3) == pytest.approx(-0.216, abs=1e-3)
    assert "stands the limit load but buckles before 1.5 times" in r["warning"]
    # next to no side load: every margin shows as 0, and the member still does not pass
    r = tw.member_check(**tube, load=1, axial=-critical * 1.0001)
    assert r["ok"] is False and r["ms_ultimate"] == r["buckling"]["ms"] == 0
    r = tw.member_check(shape="round_bar", size=[39.7], length=1970, support="fixed_fixed", load=4141, axial=-261234, e_modulus=200000, yield_strength=250, poisson=0.3)
    assert r["ms_yield"] == pytest.approx(250 / (211.03 + 166.0) - 1, abs=1e-3)


def test_channel_cantilever_carries_its_moment_where_it_does_not_turn():
    """Channels loaded at the web: the largest load that keeps a second-order solution of the same member (E Cw th'''' - G J th'' = M^2 th / E Iz, by Runge-Kutta
    and shooting, stresses with their signs, the load on the upper edge) within the wall's buckling stress at 1.5 times it. The tool stays below,
    but not by half."""
    for size, length, stands in (([100, 50, 4], 1000, 1260), ([100, 50, 4], 2000, 527), ([80, 40, 3], 1000, 535), ([60, 40, 4], 1000, 857)):
        case = {"shape": "channel", "size": size, "length": length, "support": "cantilever", "load_at": "web", "e_modulus": E, "yield_strength": 276}
        for sign in (1, -1):
            assert tw.member_check(load=0.65 * sign * stands, **case)["ok"] is not False and tw.member_check(load=sign * stands, **case)["ok"] is False


def test_member_check_has_no_verdict_where_the_twist_ends_its_formulas():
    """An angle is bent about both its axes, which twists it, whether or not the load runs through the shear centre: 50x50x5, 2.5 m cantilever, load F
    at the tip: G J th'' = -M1 M2 (1 / E I2 - 1 / E I1) with M1 = M2 = F x / sqrt 2 gives F^2 L^4 / 24 (1 / E I2 - 1 / E I1) / G J there."""
    case = {"support": "cantilever", "e_modulus": E}
    angle = case | {"shape": "angle", "size": [50, 50, 5], "length": 2500, "yield_strength": 503}
    sec = shapes.section_properties("angle", [50, 50, 5])
    by_hand = 180 ** 2 * 2500 ** 4 / 24 * (1 / sec["imin"] - 1 / sec["imax"]) / E / (G * sec["twist"][0])
    at_centre, beside, less, held = (tw.member_check(**angle, **more) for more in ({"load": 180}, {"load": 180, "load_at": "centroid"}, {"load": 110}, {"load": 180, "braced": True}))
    turned = at_centre["torsion"]
    assert turned["torque_Nmm"] == 0 and turned["twist_deg"] == pytest.approx(math.degrees(by_hand), rel=1e-3) and beside["torsion"]["twist_deg"] == pytest.approx(turned["twist_deg"] + 2.89, abs=0.01)
    assert at_centre["ok"] is beside["ok"] is None and at_centre["ms_yield"] > 1.5
    assert "both of its axes" in at_centre["warning"] and "shear centre" not in at_centre["warning"] and "shear centre" in beside["warning"]
    assert less["ok"] is True and "warning" not in less and "torsion" not in held
    # frame_check comes to the same verdicts, by a second-order solution: 10 degrees at 1.5 times 140 N, here at 1.5 times 118 N
    x, y = sec["torsion"][0]
    frame = [ta.frame_check(members=[{"from": O, "to": [2500, 0, 0], "shape": "angle", "size": [50, 50, 5], "x_axis": [0, 0, 1]}], supports=[{"at": O, "fix": "fixed"}], e_modulus=E, yield_strength=503,
                            loads=[{"at": [2500, -y, x], "force": [0, -f, 0]}])["ok"] for f in (110, 145, 180)]
    assert frame == [True, None, None]
    # turning does round profiles no harm, in frame_check neither, and an oblong tube is closed already
    lever = case | {"length": 2000, "yield_strength": 276, "load": 20, "load_at": [750, 0]}
    tube = tw.member_check(shape="round_tube", size=[20, 1], **lever)
    assert tube["ok"] is True and tube["torsion"]["twist_deg"] == pytest.approx(11.92, abs=0.01) and "warning" not in tube
    assert tw.member_check(shape="square_tube", size=[20, 1], **lever)["ok"] is True
    oblong = tw.member_check(shape="rect_tube", size=[20, 15, 1], **lever)
    assert oblong["ok"] is None and "stiffer section" in oblong["warning"] and "closed" not in oblong["warning"]


def test_the_side_that_is_pressed_decides_on_wall_buckling():
    """An angle 50x50x2 under 150 N in the middle, with the tips of its legs pulled or pressed (0.183 and -0.162 by the solution at the end); the same in
    frame_check for every support and both kinds of load."""
    fix = {"simply_supported": (["x", "y", "z", "rx"], ["y", "z", "rx"]), "cantilever": (FIXED, None), "fixed_fixed": (FIXED, FIXED)}
    sc = shapes.section_properties("angle", [50, 50, 2])["torsion"][0]

    def both(support: str, spread: bool, load: float) -> tuple[float, float]:
        case = {"e_modulus": E, "yield_strength": 276}
        r = tw.member_check(shape="angle", size=[50, 50, 2], length=1000, support=support, load_type="distributed" if spread else "point", load=load, direction="y", **case)
        spots = [(25 + 50 * i, load / 20) for i in range(20)] if spread else [(1000 if support == "cantilever" else 500, load)]
        f = ta.frame_check(members=[{"from": O, "to": [1000, 0, 0], "shape": "angle", "size": [50, 50, 2], "x_axis": [0, 0, 1]}],
                           supports=[{"at": [x, 0, 0], "fix": held} for x, held in zip((0, 1000), fix[support]) if held],
                           loads=[{"at": [x, -sc[1], sc[0]], "force": [0, -p, 0]} for x, p in spots], **case)
        assert f["members"][0]["buckling_by"] == "wall buckling"
        return r["wall_buckling"]["ms"], f["members"][0]["ms_buckling"]

    assert both("simply_supported", False, 150) == pytest.approx((0.183, 0.183), abs=4e-3) and both("simply_supported", False, -150) == pytest.approx((-0.162, -0.162), abs=7e-3)
    for support in fix:
        for spread in (False, True):
            for load in (120, -120):
                alone, frame = both(support, spread, load)
                assert alone == pytest.approx(frame, abs=0.01)
    # bent about both axes an angle twists, which presses it more: the loads that a nonlinear solution by shooting (G J th'' = -M1 M2 (1/EI2 - 1/EI1) with
    # the moments about the turned axes) keeps within the wall's buckling stress at 1.5 times them. Without the twist 1.08 and 1.18 of them passed
    for size, length, stands in (([50, 50, 3], 2000, 265.5), ([50, 50, 3], 2000, -203.6), ([40, 60, 5], 2000, 787.0), ([40, 60, 5], 2000, -724.3), ([60, 60, 3], 3000, 180.3)):
        case = {"shape": "angle", "size": size, "length": length, "direction": "y", "e_modulus": E, "yield_strength": 276}
        assert [tw.member_check(load=f * stands, **case)["ok"] for f in (0.89, 1.0)] == [True, False]


def test_section_from_an_outline_is_that_of_the_shape():
    d = [50.0, 30.0, 4.0]
    own = shapes.section_properties("angle", d)
    turn = math.radians(37)
    pts = [(x * math.cos(turn) - y * math.sin(turn) + 7, x * math.sin(turn) + y * math.cos(turn) - 3) for x, y in [(0, 0), (0, 30), (4, 30), (4, 4), (50, 4), (50, 0)]]
    sec = shapes.outline_properties(pts, [])
    assert [sec[k] for k in ("area", "imax", "imin", "r_min")] == pytest.approx([own[k] for k in ("area", "imax", "imin", "r_min")])
    way = (-math.sin(turn), math.cos(turn))  # the profile's y
    a, b = (shapes.member_check(s, 300, "cantilever", "point", 200, w, -500, E, 276, None, 1.0, 1.5, braced=True) for s, w in ((own, "y"), (sec, way)))
    for key in ("bending_stress", "max_stress", "deflection", "ms_yield"):
        assert a[key] == pytest.approx(b[key], rel=1e-9)
    ring = [(7 * math.cos(math.radians(2 * k)), 7 * math.sin(math.radians(2 * k))) for k in range(180)]
    tube = shapes.outline_properties(ring, [[(x * 6 / 7, y * 6 / 7) for x, y in ring]])
    assert tube["area"] == pytest.approx(40.84, rel=1e-3) and tube["imax"] == pytest.approx(867.9, rel=1e-3)


# ------------------------------------------------------------------------------------------- frames

def test_frame_beams_have_their_closed_forms():
    size, i = [40, 60, 3], shapes.section_properties("rect_tube", [40, 60, 3])["ixx"]
    c = _member("c", (0, 0, 0), (500, 0, 0), "rect_tube", size, (0, 0, 1))
    f = _solved([c], [((0, 0, 0), FIXED)], [((500, 0, 0), [0, -100, 0], O)])
    assert f.largest_move()[0] == pytest.approx(100 * 500 ** 3 / (3 * E * i))
    assert f.reactions[0] == pytest.approx([0, 100, 0, 0, 0, 50000], abs=1e-6)
    b = _member("b", (0, 0, 0), (1000, 0, 0), "rect_tube", size, (0, 0, 1))
    b.load = [0, -2.0, 0]
    f = _solved([b], [((0, 0, 0), FIXED), ((1000, 0, 0), FIXED)])
    cuts = f.cuts(0, f.ends)
    assert abs(cuts[0].my) == pytest.approx(2e6 / 12) and max(abs(k.my) for k in cuts if abs(k.s - 500) < 1) == pytest.approx(2e6 / 24)
    # an L in the plan, loaded at its tip: bending of both legs and twist of the first
    a, b = 400.0, 300.0
    tube = shapes.section_properties("round_tube", [30, 2])
    legs = [_member("a", (0, 0, 0), (a, 0, 0), "round_tube", [30, 2], (0, 0, 1)), _member("b", (a, 0, 0), (a, b, 0), "round_tube", [30, 2], (0, 0, 1))]
    f = _solved(legs, [((0, 0, 0), FIXED)], [((a, b, 0), [0, 0, -50.0], O)])
    assert f.largest_move()[0] == pytest.approx(50 * ((a ** 3 + b ** 3) / (3 * E * tube["ixx"]) + a * b * b / (G * tube["twist"][0])), rel=1e-9)
    assert f.reactions[0] == pytest.approx([0, 0, 50, 50 * b, -50 * a, 0], abs=1e-6)
    # what goes in at A and is felt at B is felt at A when it goes in at B
    there, back = (_solved([_member(m.name, tuple(m.start), tuple(m.end), "round_tube", [30, 2], (0, 0, 1)) for m in legs], [((0, 0, 0), FIXED)], [(at, way, O)])
                   for at, way in (((a, b, 0), [0, 0, 1.0]), ((200, 0, 0), [0, 1.0, 0])))
    assert _moved(there, (200, 0, 0))[1] == pytest.approx(_moved(back, (a, b, 0))[2], abs=1e-12)


def _moved(f: fr.Frame, p: tuple) -> list[float]:
    [node] = [n for n, q in enumerate(f.nodes) if math.dist(p, q) < 1e-6]
    return [f.u.get((node, d), 0.0) for d in range(3)]


def test_frame_puts_loads_and_sections_where_they_are():
    """The line of a channel runs along the back of its web, 18 mm less half a wall from the shear centre: a load on it twists; an angle
    bends about its principal axes as in member_check."""
    ch = _member("ch", (0, 0, 0), (1000, 0, 0), "channel", [100, 50, 4], (0, 0, -1))
    f = _solved([ch], [((0, 0, 0), FIXED)], [((1000, 0, 0), [0, -500, 0], O)])
    torque = 500 * 16.0
    assert abs(f.cuts(0, f.ends)[0].t) == pytest.approx(torque, rel=1e-3)
    an = _member("an", (0, 0, 0), (1000, 0, 0), "angle", [50, 50, 5], (0, 0, -1))
    f = _solved([an], [((0, 0, 0), FIXED)], [((1000, 2.5, -2.5), [0, -100, 0], O)])
    r = fr.assess(f, 276, None, 1.0, 1.5)["members"][0]
    alone = shapes.member_check(an.sec, 1000, "cantilever", "point", 100, "y", 0, E, 276, None, 1.0, 1.5)
    root = f.cuts(0, f.ends)[0]
    assert max(abs(root.my * z / an.sec["imax"] - root.mz * y / an.sec["imin"]) for y, z in f.spots(0)) == pytest.approx(alone["bending_stress"])
    assert abs(root.t) < 1e-6 and r["stress"] >= alone["bending_stress"]


def test_portal_frame():
    """800 x 500, 60x40x3, fixed feet, 1000 N at a corner. By slope and deflection with rigid axes (k = I2 h / (I1 b) = 0.625) the feet hold
    P h (1 + 3 k) / (2 (1 + 6 k)) = 151 316 N mm; with the members' real lengthening the matrix solution gives 152 983 and 150 120."""
    corners = [(0, 0, 0), (0, 500, 0), (800, 500, 0), (800, 0, 0)]
    members = [{"from": a, "to": b, "shape": "rect_tube", "size": [60, 40, 3], "x_axis": x} for a, b, x in zip(corners, corners[1:], ([1, 0, 0], [0, 1, 0], [1, 0, 0]))]
    parts = [ta._given_member(m, i) for i, m in enumerate(members)]
    for m in parts:
        m.sec = m.sec | {"area": 1e8}
    stiff = _solved(parts, [((0, 0, 0), FIXED), ((800, 0, 0), FIXED)], [((0, 500, 0), [1000, 0, 0], O)])
    k = 500 / 800
    assert [stiff.reactions[n][5] for n in stiff.reactions] == pytest.approx([1000 * 500 * (1 + 3 * k) / (2 * (1 + 6 * k))] * 2, rel=1e-4)
    feet = [{"at": corners[0], "fix": "fixed"}, {"at": corners[3], "fix": "fixed"}]
    r = ta.frame_check(supports=feet, loads=[{"at": corners[1], "force": [1000, 0, 0]}], e_modulus=E, yield_strength=276, members=members, details=["M2"])
    left, right = r["reactions"]
    assert [left["moment_Nmm"][2], right["moment_Nmm"][2]] == pytest.approx([152983, 150120], rel=1e-3)
    assert [left["force_N"][1], right["force_N"][1]] == pytest.approx([-246.12, 246.12], rel=1e-3) and r["max_deflection_mm"] == pytest.approx(0.4435, rel=2e-3)
    assert r["ok"] is True and "free_ends" not in r and r["equilibrium_error"] < 1e-9
    # the beam in equilibrium: its end forces turn about its left end
    one, two = r["end_forces"]["M2"]
    assert one["moment_Nmm"][2] + two["moment_Nmm"][2] + 800 * two["force_N"][1] == pytest.approx(0, abs=100)
    r = ta.frame_check(supports=feet, inertia_g=[0, -1, 0], density=2700, masses=[{"at": [400, 500, 0], "kg": 2}], e_modulus=E, yield_strength=276, members=members)
    assert sum(f["force_N"][1] for f in r["reactions"]) == pytest.approx((564 * 1800 * 2.7e-6 + 2) * 9.80665, rel=1e-3)


def test_pinned_truss_by_the_method_of_joints():
    """A 3-4-5 triangle: 1000 N down at the wall's outer joint puts 1333.3 N of tension in the level bar and 1666.7 N of compression in the other."""
    bars = [{"name": "level", "from": [0, 300, 0], "to": [400, 300, 0], "shape": "round_tube", "size": [20, 1.5]},
            {"name": "strut", "from": [0, 0, 0], "to": [400, 300, 0], "shape": "round_tube", "size": [20, 1.5]}]
    hold = [{"at": p, "fix": "pinned"} for p in ([0, 300, 0], [0, 0, 0])]
    r = ta.frame_check(supports=[*hold, {"at": [400, 300, 0], "fix": ["z"]}], loads=[{"at": [400, 300, 0], "force": [0, -1000, 0]}], joints="pinned", members=bars, e_modulus=E, yield_strength=276)
    axial = {m["member"]: m["axial_N"] for m in r["members"]}
    assert axial == pytest.approx({"level": 1000 * 4 / 3, "strut": -1000 * 5 / 3}, rel=1e-3) and max(m["max_moment_Nmm"] for m in r["members"]) == 0
    strut = next(m for m in r["members"] if m["member"] == "strut")
    sec = shapes.section_properties("round_tube", [20, 1.5])
    assert strut["ms_buckling"] == pytest.approx(shapes.johnson(math.pi ** 2 * E / (500 / sec["r_min"]) ** 2, 276) * sec["area"] / (1.5 * 5000 / 3) - 1, rel=1e-2)
    with pytest.raises(SwError, match="without resistance"):
        ta.frame_check(supports=hold, loads=[{"at": [400, 300, 0], "force": [0, -1000, 0]}], joints="pinned", members=bars, e_modulus=E, yield_strength=276)


def test_members_that_do_not_meet_on_their_lines():
    """An arm that lies 40 mm above a beam needs links; one that ends 12 mm off the line, inside the beam's section, is joined by itself. The
    foot then holds the load with its real lever arm, and the tip moves with the turn of the beam's end times that arm."""
    beam = {"name": "beam", "from": [0, 0, 0], "to": [500, 0, 0], "shape": "round_tube", "size": [30, 2]}
    case = {"supports": [{"at": [0, 0, 0], "fix": "fixed"}], "e_modulus": E, "yield_strength": 276}
    tube = shapes.section_properties("round_tube", [30, 2])
    for z, links in ((40, [[[500, 0, 0], [500, 0, 40]]]), (12, None)):
        arm = {"name": "arm", "from": [500, 0, z], "to": [500, 300, z], "shape": "round_tube", "size": [30, 2]}
        r = ta.frame_check(members=[beam, arm], loads=[{"at": [500, 300, z], "force": [100, 0, 0]}], links=links, **case)
        assert r["reactions"][0]["force_N"] == [-100, 0, 0] and r["reactions"][0]["moment_Nmm"] == pytest.approx([0, -100 * z, 30000], rel=1e-3)
        assert r["joined_over_a_distance"][0]["arm_mm"] == z
        turn_y, turn_z = 100 * z * 500 / (E * tube["ixx"]), 30000 * 500 / (E * tube["ixx"])
        x = 100 * 500 / (E * tube["area"]) + turn_y * z + turn_z * 300 + 100 * 300 ** 3 / (3 * E * tube["ixx"])
        y, down = turn_z * 500 / 2, turn_y * 500 / 2
        assert r["max_deflection_mm"] == pytest.approx(math.sqrt(x * x + y * y + down * down), rel=2e-3)
    with pytest.raises(SwError, match="Nothing holds arm"):
        ta.frame_check(members=[beam, arm | {"from": [500, 0, 40], "to": [500, 300, 40]}], loads=[{"at": [500, 300, 40], "force": [100, 0, 0]}], **case)


def test_crossing_members_are_joined_only_when_asked():
    """An X of two bars, 500 long, crossing in the middle: joined there, both ends' stubs bend and the pair is stiffer."""
    bars = [{"name": n, "from": a, "to": b, "shape": "round_tube", "size": [20, 1.5]} for n, a, b in (("up", [0, 0, 0], [400, 300, 0]), ("down", [0, 300, 0], [400, 0, 0]))]
    case = {"supports": [{"at": p, "fix": "fixed"} for p in ([0, 0, 0], [0, 300, 0])], "loads": [{"at": [400, 300, 0], "force": [0, -100, 0]}], "e_modulus": E, "yield_strength": 276}
    apart = ta.frame_check(members=bars, **case)
    assert "up and down cross at [200, 150, 0]" in " ".join(apart["warnings"]) and [m["axial_N"] for m in apart["members"] if m["member"] == "down"] == [0]
    joined = ta.frame_check(members=bars, links=[[[200, 150, 0], [200, 150, 0]]], **case)
    assert "cross at" not in " ".join(joined["warnings"]) and joined["max_deflection_mm"] < 0.3 * apart["max_deflection_mm"] and "joined_over_a_distance" not in joined


def test_what_a_frame_without_loads_leaves_unchecked():
    case = {"supports": [{"at": [0, 0, 0], "fix": "fixed"}], "members": [{"name": "a", "from": [0, 0, 0], "to": [500, 0, 0], "shape": "round_tube", "size": [30, 2]}],
            "e_modulus": 71000, "yield_strength": 276, "density": 2700, "frequencies": 1}
    assert "ok" not in ta.frame_check(**case)
    r = ta.frame_check(**case, max_deflection=0.001, details=["a"])
    assert r["ok"] is None and r["not_checked"][0].startswith("max_deflection, details: nothing loads the frame") and len(r["frequencies_hz"]) == 1


def test_frame_buckling_and_frequencies():
    """A pinned column: Euler's load; frequencies of a simply supported beam, (n pi / L)^2 sqrt(E I / m) / (2 pi). Bending under compression
    agrees with the closed forms of `amplified`."""
    length, sec = 1500.0, shapes.section_properties("rect_tube", [40, 60, 3])
    f = fr.Frame([_member("col", (0, 0, 0), (0, length, 0), "rect_tube", [40, 60, 3], (1, 0, 0))], E, NU, density=2.8e-9)
    f.support(O, ["x", "y", "z", "ry"])
    f.support([0, length, 0], ["x", "z"])
    f.force([0, length, 0], [0, -1000, 0], O)
    f.solve()
    assert f.buckling() * 1000 == pytest.approx(math.pi ** 2 * E * sec["imin"] / length ** 2, rel=1e-3)
    waves = [(1, sec["imin"]), (1, sec["imax"]), (2, sec["imin"])]
    assert f.frequencies(3) == pytest.approx([math.pi * n * n / 2 / length ** 2 * math.sqrt(E * i / (2.8e-9 * sec["area"])) for n, i in waves], rel=5e-3)
    press, load = 0.5 * math.pi ** 2 * E * sec["imin"] / (2 * length) ** 2, 300.0
    c = _solved([_member("c", (0, 0, 0), (length, 0, 0), "rect_tube", [40, 60, 3], (0, 0, 1))], [(O, FIXED)], [((length, 0, 0), [-press, 0, load], O)])
    assert c.buckling() == pytest.approx(2, rel=1e-3)
    grown = c.cuts(0, c.grown(1.0), 1.0)
    assert max(abs(k.mz) for k in grown) == pytest.approx(1.8168 * load * length, rel=1e-3)
    margins = fr.assess(c, 276, 310, 1.0, 1.5)["members"][0]["margins"]
    alone = shapes.member_check(sec, length, "cantilever", "point", load, "x", -press, E, 276, 310, 1.0, 1.5, braced=True)
    assert margins["yield"] == pytest.approx(alone["ms_yield"], abs=5e-3) and margins["compression with bending"] == pytest.approx(alone["ms_beam_column"], abs=5e-3)
    bar = _solved([_member("b", (0, 0, 0), (1500, 0, 0), "flat_bar", [100, 5], (0, 1, 0))], [(O, FIXED)], [((1500, 0, 0), [0, -100, 0], O)])
    assert fr.assess(bar, 276, None, 1.0, 1.5)["members"][0]["margins"]["sideways buckling"] == pytest.approx(159.2 / 150 - 1, abs=2e-3)


BAR = shapes.section_properties("flat_bar", [100, 8])


def _strip(length: float, right: list[str], *more: tuple[list, list], loads: list, size: tuple = (100, 8), others: tuple = (), left: list[str] = ("x", "y", "z", "rx"), **options) -> dict:
    """A flat bar on edge along x; `more` are supports between its ends."""
    bar = {"name": "bar", "from": O, "to": [length, 0, 0], "shape": "flat_bar", "size": list(size), "x_axis": [0, 1, 0]}
    supports = [{"at": O, "fix": list(left)}, *([{"at": [length, 0, 0], "fix": right}] if right else []), *({"at": a, "fix": f} for a, f in more)]
    r = ta.frame_check(supports=supports, loads=[{"at": a, "force": f} for a, f in loads], members=[bar, *others], e_modulus=E, yield_strength=276, **options)
    return next(m for m in r["members"] if m["member"] == "bar") | {"ok": r["ok"], "warnings": " ".join(r.get("warnings", []))}


def test_only_what_holds_a_member_keeps_it_from_buckling_sideways():
    """A flat bar 100 x 8 on 3 m stands 681 N in the middle, 425 N when one end can twist, and 1790 N with the middle held; two spans of 1.5 m with a
    load in each stand 2388 N when the support between them only carries (finite elements of a separate program, 48 pieces). An arm
    that hangs on the bar holds nothing, nor does a post that turns about its foot along with the bar."""
    down, right = [([1500, 0, 0], [0, -400, 0])], ["y", "z", "rx"]
    post = {"name": "post", "from": [1500, 0, 0], "to": [1500, 100, 0], "shape": "round_bar", "size": [30]}
    bare, stub = _strip(3000, right, loads=down), _strip(3000, right, loads=down, others=(post,))
    assert bare["ms_buckling"] == pytest.approx(681.2 / 600 - 1, abs=2e-3) and stub["ms_buckling"] == bare["ms_buckling"] and bare["buckling_by"] == "sideways buckling"
    assert bare["twist_held_at"] == stub["twist_held_at"] == [[0, 0, 0], [3000, 0, 0]] and "twist_held_partly_at" not in stub
    loose = _strip(3000, ["y", "z"], loads=down)
    assert loose["ms_buckling"] == pytest.approx(425.3 / 600 - 1, abs=2e-3) and loose["twist_held_at"] == [[0, 0, 0]] and loose["ok"] is False and "against twist" in loose["warnings"]
    each = [([x, 0, 0], [0, -1000, 0]) for x in (750, 2250)]
    assert _strip(3000, right, ([1500, 0, 0], ["y"]), loads=each)["ms_buckling"] == pytest.approx(2387.9 / 1500 - 1, abs=3e-3)
    firm = _strip(3000, right, ([1500, 0, 0], ["y", "z", "rx"]), loads=each)
    assert firm["ms_buckling"] > 1.8 and len(firm["twist_held_at"]) == 3
    # a cantilever 100 x 5 with 110 N at the tip, 159.2 N at most, with and without a stub there
    for others in ((), ({"name": "stub", "from": [1500, 0, 0], "to": [1500, 50, 0], "shape": "round_bar", "size": [10]},)):
        assert _strip(1500, [], loads=[([1500, 0, 0], [0, -110, 0])], size=(100, 5), left=FIXED, others=others)["ms_buckling"] == pytest.approx(159.2 / 165 - 1, abs=2e-3)
    # posts under and over the middle, 1000 N there and 500 N at a quarter: the factors of the same program with the posts' stiffness worked out by hand
    for y, d, foot, factor in ((-1500, 40, "pinned", 6.016), (1500, 40, "pinned", 7.329), (-300, 6, "fixed", 5.097), (300, 6, "fixed", 5.256)):
        bar, rod = _member("bar", (0, 0, 0), (3000, 0, 0), "flat_bar", [100, 8], (0, 1, 0)), _member("post", (1500, 0, 0), (1500, y, 0), "round_bar", [d], None)
        f = _solved([bar, rod], [(O, ["x", "y", "z", "rx"]), ([3000, 0, 0], right), ([1500, y, 0], ta._FIX[foot])], [([1500, 0, 0], [0, -1000, 0], O), ([750, 0, 0], [0, -500, 0], O)])
        [part] = fr._twisting_parts(f, 0, G * BAR["twist"][0])
        assert fr.twist_buckling(part.pieces, part.places, part.give, E * BAR["imin"], G * BAR["twist"][0], 0.0) == pytest.approx(factor, rel=6e-3)
    # the factor on yield counts as well: 681 N under 400 N is 1.703 times the load
    r = _strip(3000, right, loads=down, yield_factor=2.0)
    assert r["ms_yield"] == pytest.approx(681.2 / 800 - 1, abs=2e-3) and r["ms_buckling"] == bare["ms_buckling"] and r["ok"] is False and "bar: buckles sideways before 2 times the limit load" in r["warnings"]
    # an arm that rests on something beside the bar: the bar alone keeps itself from turning, by bending, which is not worked out
    arm = {"name": "arm", "from": [1500, 0, 0], "to": [1500, 0, 400], "shape": "round_bar", "size": [30]}
    r = _strip(3000, ["y", "z"], ([1500, 0, 400], ["y"]), loads=[([1500, 0, 0], [0, -50, 0])], others=(arm,), left=["x", "y", "z"])
    assert r["ok"] is None and "is not checked" in r["warnings"]


def test_the_warning_names_what_a_member_buckles_by():
    """A bar that does not twist, columns whose load is on their axis, a tube that twists too far, and several members at once."""
    right, middle = ["y", "z", "rx"], [750, 0, 0]
    # bending and compression together, without any twist; held against turning in the middle it stands them
    both = _strip(1500, right, loads=[(middle, [0, -1500, 0]), ([1500, 0, 0], [-300, 0, 0])])
    assert both["ms_buckling"] == pytest.approx(-0.142, abs=2e-3) and both["twist_deg"] == 0 and "twists so far" not in both["warnings"]
    assert "bar: its bending, with any compression and bending about its weak axis, is more than it stands" in both["warnings"] and "hold it across its weak axis, use a closed profile" in both["warnings"]
    firm = _strip(1500, right, (middle, ["rx"]), loads=[(middle, [0, -1500, 0]), ([1500, 0, 0], [-300, 0, 0])])
    assert firm["ms_buckling"] == pytest.approx(1.305, abs=2e-3) and firm["warnings"] == ""
    # bending sideways as well turns it
    assert "bar twists so far that its load bends it" in _strip(1500, right, loads=[(middle, [0, -1000, 200])])["warnings"]

    def frame(*members: dict, loads: list, fix: list[str] = right, **options) -> tuple[dict, dict, str]:
        rows = [{"name": n, "from": [0, y, 0], "to": [1500, y, 0], "shape": shape, "size": size, "x_axis": [0, 1, 0]} for n, y, shape, size in members]
        held = [{"at": [x, m["from"][1], 0], "fix": f} for m in rows for x, f in ((0, ["x", *right]), (1500, fix))]
        r = ta.frame_check(members=rows, supports=held, loads=[{"at": at, "force": f} for at, f in loads], e_modulus=E, yield_strength=276, **options)
        return r, {m["member"]: m for m in r["members"]}, " ".join(r["warnings"])

    # 1.25 and 1.75 times the load make a column of the closed tube: no hold against twist helps it, one across it does
    tube = ("tube", 0, "rect_tube", [40, 20, 1.5])
    r, rows, said = frame(tube, loads=[([1500, 0, 0], [-2871, 0, 0])])
    assert rows["tube"]["buckling_by"] == "buckling" and rows["tube"]["ms_buckling"] == pytest.approx(1.25 / 1.5 - 1, abs=2e-3) and r["ok"] is False
    assert said == "tube: buckles as a column before 1.5 times the limit load: hold it across its weak axis, shorten the span or take a larger section."
    r, rows, said = frame(tube, loads=[([1500, 0, 0], [-2050, 0, 0])], yield_factor=2.0)
    assert rows["tube"]["ms_buckling"] > 0 > rows["tube"]["ms_yield"] and r["ok"] is False and said.startswith("tube: buckles as a column before 2 times the limit load")
    flat = _strip(1500, right, loads=[([1500, 0, 0], [-900, 0, 0])])
    assert flat["buckling_by"] == "buckling" and flat["ok"] is False and "buckles as a column" in flat["warnings"] and "against twist" not in flat["warnings"]
    # a push beside the load that turns it over does not make a column of it
    assert "bar: buckles sideways before 1.5 times" in _strip(1500, right, loads=[(middle, [0, -2150, 0]), ([1500, 0, 0], [-100, 0, 0])])["warnings"]
    # the worst member is spoken of beside the one that buckles early, and each with its own factor
    said = frame(tube, ("bar", 500, "flat_bar", [100, 8]), loads=[([1500, 0, 0], [-2500, 0, 0]), ([750, 500, 0], [0, -1500, 0]), ([1500, 500, 0], [-900, 0, 0])])[2]
    assert "tube: buckles as a column before 1.5 times" in said and "bar: its bending, with any compression" in said
    r, rows, said = frame(("A", 0, "flat_bar", [100, 8]), ("B", 500, "flat_bar", [100, 8]), loads=[(middle, [0, -1500, 0]), ([750, 500, 0], [0, -2150, 0])], yield_factor=2.0)
    assert rows["A"]["ms_buckling"] > 0 > rows["B"]["ms_buckling"] and "B: buckles sideways before 1.5 times the limit load; A: buckles sideways before 2 times the limit load." in said
    # a tube that twists too far is closed already
    r = ta.frame_check(members=[{"name": "tube", "from": O, "to": [2000, 0, 0], "shape": "rect_tube", "size": [20, 15, 1], "x_axis": [0, 1, 0]}], supports=[{"at": O, "fix": "fixed"}],
                       loads=[{"at": [2000, 0, 0], "force": [0, -5, 0], "moment": [15000, 0, 0]}], e_modulus=E, yield_strength=276)
    assert r["ok"] is None and "too much for these formulas. Take a stiffer section or a shorter span, hold it" in " ".join(r["warnings"]) and "closed profile" not in " ".join(r["warnings"])


def test_moment_that_jumps_at_a_joint():
    """An arm brings 200 N m into a bar that is held against twist there, on 1500 mm to a fixed end: a uniform moment, which it stands
    pi sqrt(E Iz G J) / (L M) times whichever way it turns, and however finely the frame is divided."""
    exact = math.pi * math.sqrt(E * BAR["imin"] * G * BAR["twist"][0]) / 1500 / 2e5
    for many in (0, 50):
        for a, b in ((-500, 1500), (1500, -500)):
            for turn in (2e5, -2e5):
                row = [_member(f"x{i}", (1500 + 10 * i, 0, 0), (1510 + 10 * i, 0, 0), "round_bar", [30], None) for i in range(many)]
                f = _solved([_member("bar", (a, 0, 0), (b, 0, 0), "flat_bar", [100, 8], (0, 1, 0)), *row], [((1500, 0, 0), FIXED), ((0, 0, 0), ["rx"])], [((0, 0, 0), O, [0, 0, turn])])
                assert fr.assess(f, 276, None, 1.0, 1.5)["members"][0]["margins"]["sideways buckling"] == pytest.approx(exact / 1.5 - 1, rel=2e-3)


def test_sideways_buckling_does_not_hang_on_the_last_digit_of_a_place():
    """A flat bar 100 x 8 on 6 m with 100 N at each of two places. Between 977.47 and 3938.68 mm the lengths of its elements add up to
    3938.6799999999994."""
    near, exact = (_strip(6000, ["y", "z", "rx"], loads=[([x, 0, 0], [0, -100, 0]) for x in (a, 3938.68)])["ms_buckling"] for a in (977.47, 977.48))
    assert near == pytest.approx(exact, abs=2e-3)


def test_a_member_without_load_does_not_fail_with_the_frame():
    """A portal pushed by 100 N at both corners, 4000 N on the left one: its beam has no force until the frame leans. The frame buckles
    at 1.92 times the load, and that is the margin."""
    corners = [[0, 0, 0], [0, 800, 0], [600, 800, 0], [600, 0, 0]]
    r = ta.frame_check(members=[{"name": n, "from": a, "to": b, "shape": "round_tube", "size": [30, 2]} for n, a, b in zip(("left", "beam", "right"), corners, corners[1:])],
                       supports=[{"at": corners[0], "fix": "fixed"}, {"at": corners[3], "fix": "fixed"}], e_modulus=E, yield_strength=276,
                       loads=[{"at": corners[1], "force": [100, -4000, 0]}, {"at": corners[2], "force": [100, 0, 0]}])
    assert r["ok"] is True and r["worst"]["ms"] == pytest.approx(r["buckling_factor"] / 1.5 - 1, abs=1e-3) and r["worst"]["by"] == "frame buckling"


def test_channel_column_twists_between_what_holds_it():
    """A pinned channel column: torsional-flexural buckling as in member_check; a free arm at its middle changes nothing. In a metal
    so soft that the walls yield before they buckle."""
    sec = shapes.section_properties("channel", [60, 40, 3])
    col = {"name": "col", "from": O, "to": [0, 900, 0], "shape": "channel", "size": [60, 40, 3], "x_axis": [1, 0, 0]}
    c = sec["centroid"][0]  # on the line of the centroid it is only pressed
    ends = [{"at": O, "fix": ["x", "y", "z", "ry"]}, {"at": [0, 900, 0], "fix": ["x", "z", "ry"]}]
    want = shapes._torsional_buckling(sec, 900, E, NU)
    assert want < 0.9 * math.pi ** 2 * E * sec["imin"] / sec["area"] / 900 ** 2 and shapes.wall_limit(sec, E, NU, 60) is None
    for others in ([], [{"name": "arm", "from": [0, 450, 0], "to": [-100, 450, 0], "shape": "round_bar", "size": [12]}]):
        r = ta.frame_check(members=[col, *others], supports=ends, e_modulus=E, yield_strength=60, loads=[{"at": [0, 900, 0], "force": [0, -500, 0], "moment": [0, 0, -500 * c]}, {"at": O, "moment": [0, 0, 500 * c]}])
        row = next(m for m in r["members"] if m["member"] == "col")
        assert row["buckling_by"] == "torsional buckling" and row["ms_buckling"] == pytest.approx(shapes.johnson(want, 60) * sec["area"] / 750 - 1, rel=1e-3)


def _twisted(f: fr.Frame) -> list[list[float]]:
    """The first member's twist in degrees and its highest and lowest stress along the fibres, for every way its ends may be held against warping."""
    out = []
    for state in fr._turned(f, 0, f.ends, f.u, 1.0)[0]:
        along = [a + b for _, s in fr._stresses(f.members[0], f.spots(0), f.cuts(0, f.ends), E, G, [state]) for a, b in zip(s.strong, s.weak)]
        out.append([math.degrees(state.most), max(along), min(along)])
    return out


def test_open_members_bend_as_they_twist():
    """Twist and stresses of members under loads beside the shear centre, against second-order solutions of the same beams that share nothing with
    frame.py: E Iz v'' = Mz - My th, E Cw th'''' - G J th'' = the torque of the loads and of the bending, stresses with their signs. One load, the arm and
    the angles by Runge-Kutta and shooting, more loads and a support that gives by collocation (solve_bvp of scipy 1.18)."""
    left, right = ["x", "y", "z", "rx"], ["y", "z", "rx"]

    def beam(size: list[float], length: float, loads: list, *others: fr.Member, more: tuple = ()) -> list[float]:
        bar = _member("bar", O, (length, 0, 0), "channel", size, (0, 0, 1))
        return _twisted(_solved([bar, *others], [(O, left), ([length, 0, 0], right), *more], [([x, 0, 0], [0, -down, side], O) for x, down, side in loads]))[0]

    # one load in the middle, on the back of the web
    for size, length, load, exact in (([100, 50, 4], 2500, 1500, (6.1, 49.3, -64.3)), ([100, 50, 4], 2500, 2250, (11.9, 70.3, -112.9)), ([100, 50, 4], 2500, 2700, (19.0, 121.4, -160.6)),
                                      ([80, 40, 4], 1500, 3000, (7.3, 93.4, -129.0)), ([80, 40, 4], 1500, 4500, (16.1, 159.9, -243.9))):
        assert beam(size, length, [(length / 2, load, 0)]) == pytest.approx(exact, rel=0.012)
    assert beam([80, 40, 4], 2500, [(625, 900, 0), (1875, 400, 60)]) == pytest.approx((4.40, 38.96, -47.90), rel=0.02)
    # two spans, held in the middle by a rod that gives
    held = (([2500, 0, 300], FIXED), ([2500, 0, 0], ["y"]))
    for load, side, exact in ((1800, 0, (5.35, 47.55, -57.44)), (1500, 120, (4.61, 41.65, -51.07))):
        rod = _member("rod", (2500, 0, 0), (2500, 0, 300), "round_bar", [20], None)
        assert beam([100, 50, 4], 5000, [(1250, load, side), (3750, 900, 0)], rod, more=held) == pytest.approx(exact, rel=0.015)
    # a cantilever turned by an arm at its end: with the foot held against warping, one of the cases that count
    for size, length, z, load, exact in (([60, 30, 3], 2500, 150, 12.457, (9.54, 12.66, -12.66)), ([100, 50, 3], 1400, -150, 135.73, (18.11, 77.1, -77.1))):
        arm = _member("arm", (length, 0, 0), (length, 0, z), "square_tube", [40, 3], (1, 0, 0))
        f = _solved([_member("bar", O, (length, 0, 0), "channel", size, (0, 0, 1)), arm], [(O, FIXED)], [([length, 0, z], [0, -load, 0], O)])
        assert _twisted(f)[1] == pytest.approx(exact, rel=0.002)
    # angles through their shear centre: bent about both axes, which twists them too
    for size, length, load, exact in (([50, 50, 2], 1000, 225, (0.44, 53.79, -38.13)), ([50, 50, 5], 2000, -674, (1.76, 108.55, -140.62)), ([60, 40, 5], 2000, 395, (0.62, 119.06, -80.64))):
        bar = _member("bar", O, (length, 0, 0), "angle", size, (0, 0, 1))
        x, y = bar.sec["torsion"][0]
        [(turn, *stresses)] = _twisted(_solved([bar], [(O, left), ([length, 0, 0], right)], [([length / 2, -y, x], [0, -load, 0], O)]))
        assert turn == pytest.approx(exact[0], rel=0.05) and stresses == pytest.approx(exact[1:], rel=0.002)


def test_frame_check_fails_a_channel_that_twists_too_far():
    """Channels with a load on the back of the web, in the middle of two supports or at the end of a cantilever: the largest load that keeps the
    second-order solution by shooting (see above) within the wall's buckling stress and yield at 1.5 times it. The frame never allows more, and here
    at most a fourteenth less."""
    def check(size: list[float], length: float, load: float, shape: str = "channel", cantilever: bool = False) -> dict:
        r = ta.frame_check(members=[{"name": "bar", "from": O, "to": [length, 0, 0], "shape": shape, "size": size, "x_axis": [0, 0, 1]}], e_modulus=E, yield_strength=276,
                           supports=[{"at": O, "fix": "fixed"}] if cantilever else [{"at": O, "fix": ["x", "y", "z", "rx"]}, {"at": [length, 0, 0], "fix": ["y", "z", "rx"]}],
                           loads=[{"at": [length if cantilever else length / 2, 0, 0], "force": [0, -load, 0]}])
        return r["members"][0] | {"ok": r["ok"], "warnings": " ".join(r.get("warnings", []))}

    for size, length, stands, cantilever in (([100, 50, 4], 1000, 5418.4, False), ([100, 50, 4], 2500, 1844.6, False), ([80, 40, 4], 1500, 2761.3, False), ([60, 40, 4], 1500, 2081.5, False),
                                             ([50, 40, 3], 1500, 936.7, False), ([120, 60, 4], 3500, 1383.7, False), ([100, 50, 4], 1000, 1771.3, True), ([50, 40, 3], 1500, 317.3, True)):
        assert [check(size, length, f * stands, cantilever=cantilever)["ok"] is not False for f in (0.93, 1.001)] == [True, False]
    # twist_deg is that of the limit load, the warning that of the factored one: 4.3 and 7.6, 6.1 and 11.9, 9.5 and 28.3 degrees
    small, some, much = (check([100, 50, 4], 2500, load) for load in (1150, 1500, 2000))
    assert small["twist_deg"] < 4.6 and small["ok"] and "degrees" not in small["warnings"]
    assert some["twist_deg"] == 6.08 and some["ok"] is None and "bar: twisted by more than 10 degrees at the factored loads (up to 12)" in some["warnings"]
    assert much["ms_buckling"] < -0.2 and "(up to 28)" in much["warnings"] and "bring the load to its shear centre" in much["warnings"]
    # turning does a pipe no harm
    r = ta.frame_check(members=[{"from": O, "to": [1500, 0, 0], "shape": "round_tube", "size": [20, 1]}], supports=[{"at": O, "fix": "fixed"}], e_modulus=E, yield_strength=276,
                       loads=[{"at": [1500, 0, 0], "moment": [40000, 0, 0]}], yield_factor=1.0, ultimate_factor=1.0)
    assert r["members"][0]["twist_deg"] == pytest.approx(math.degrees(40000 * 1500 / (G * math.pi / 2 * (10 ** 4 - 9 ** 4))), abs=0.01) and "degrees" not in " ".join(r["warnings"])


def test_diagonals_that_meet_beside_the_line_of_a_chord():
    """Two diagonals that end at one point 15 mm above the bottom chord's line, still inside its 40 mm: the chord carries them. With the
    point on the line they pull 3780 N each; a little higher that hardly changes."""
    def truss(off: float, joints: str = "rigid", more: tuple = ()) -> dict:
        tube = lambda n, a, b, w=40: {"name": n, "from": a, "to": b, "shape": "square_tube", "size": [w, 2], "x_axis": [0, 0, 1]}  # noqa: E731
        a, b, c, d = [0, 0, 0], [1000, 0, 0], [0, 400, 0], [1000, 400, 0]
        members = [tube("bottom", a, b), tube("top", c, d), tube("left", a, c), tube("right", b, d), tube("one", c, [500, off, 0], 25), tube("two", d, [500, off, 0], 25), *more]
        supports = [{"at": a, "fix": "pinned"}, *({"at": p, "fix": ["y", "z"] if p is b else ["z"]} for p in (b, c, d))]
        return ta.frame_check(members=members, supports=supports, loads=[{"at": [500, 0, 0], "force": [0, -5000, 0]}], joints=joints, e_modulus=E, yield_strength=276)

    straight, beside = truss(0), truss(15)
    pull = [{m["member"]: m["axial_N"] for m in r["members"]} for r in (straight, beside)]
    assert "joined_over_a_distance" not in straight and pull[0]["one"] == pull[0]["two"] == pytest.approx(3780, abs=1)
    assert pull[1]["one"] == pull[1]["two"] == pytest.approx(3860, abs=1) and beside["max_deflection_mm"] == pytest.approx(0.4435, abs=1e-3)
    assert beside["joined_over_a_distance"] == [{"member": "one", "to": "bottom", "at": [500, 15, 0], "arm_mm": 15}] and "warnings" not in beside
    # hinged, by hand: the diagonals share 5000 N over a rise of 385 on 500
    hinged = {m["member"]: m["axial_N"] for m in truss(15, "pinned")["members"]}
    assert hinged["one"] == hinged["two"] == pytest.approx(2500 * math.hypot(500, 385) / 385, rel=0.03)
    # a member that runs through the point takes the ends; that the chord is not joined to it is said
    rod = {"name": "rod", "from": [500, 15, -200], "to": [500, 15, 200], "shape": "round_bar", "size": [10]}
    said = " ".join(truss(15, more=(rod,))["warnings"])
    assert "one ends at [500, 15, 0] inside bottom, 15.0 mm off its line" in said and "links=[[[500, 0, 0], [500, 15, 0]]]" in said


def test_hinged_angles_are_bent_by_their_force():
    """A triangle of angles 50 x 50 x 5 with hinges on their heels: 20 kN on top puts 14142 N through each diagonal, 20.28 mm beside its centroid. The bending is
    N e about the axis across the way to the corner, c = 20.28 mm inside: 156.6 MPa; the force alone is 29.8 MPa."""
    def bars(shape: str, size: list[float]) -> list[dict]:
        return [{"name": n, "from": a, "to": b, "shape": shape, "size": size, "x_axis": [0, 0, 1]} for n, a, b in (("d1", [0, 0, 0], [500, 500, 0]), ("d2", [1000, 0, 0], [500, 500, 0]), ("tie", [0, 0, 0], [1000, 0, 0]))]

    case = {"supports": [{"at": O, "fix": "pinned"}, {"at": [1000, 0, 0], "fix": ["y", "z"]}, {"at": [500, 500, 0], "fix": ["z"]}], "joints": "pinned", "e_modulus": E, "yield_strength": 276}
    top = [{"at": [500, 500, 0], "force": [0, -20000, 0]}]
    sec = shapes.section_properties("angle", [50, 50, 5])
    r = ta.frame_check(members=bars("angle", [50, 50, 5]), loads=top, **case)
    rows = {m["member"]: m for m in r["members"]}
    force, arm = 1e4 * math.sqrt(2), math.hypot(*sec["centroid"])
    assert rows["d1"]["axial_N"] == rows["d2"]["axial_N"] == pytest.approx(-force, rel=1e-3) and rows["tie"]["axial_N"] == pytest.approx(10000, rel=1e-3)
    assert arm == pytest.approx(20.28, abs=0.01) and rows["d1"]["max_moment_Nmm"] == pytest.approx(force * arm, rel=1e-3)
    assert rows["d1"]["max_stress_MPa"] == pytest.approx(force / sec["area"] + force * arm * arm / sec["imin"], rel=2e-3) == pytest.approx(156.6, abs=0.2)
    assert r["ok"] is False and r["equilibrium_error"] < 1e-9 and "heel of an angle" in r["assumptions"][1]
    tube = ta.frame_check(members=bars("square_tube", [40, 2]), loads=top, **case)  # its centroid is on the line
    assert {m["max_moment_Nmm"] for m in tube["members"]} == {0}
    # own weight at the centroid turns each angle about its line: the bolts hold it, and the frame is in balance with that
    heavy = ta.frame_check(members=bars("angle", [50, 50, 5]), inertia_g=[0, -50, 0], density=2700, **case)
    weight = sec["area"] * 2.7e-6 * 9.80665 * 50
    assert heavy["equilibrium_error"] < 1e-9 and f"{weight * 1000 * sec['centroid'][0] / 2:.4g} N mm (tie" in " ".join(heavy["warnings"])


def test_places_very_near_each_other():
    """Two arms that land 0.6 to 4 mm apart on a mast, or a load that near to a joint: solved as if they were at one place, with the arm between."""
    tube = lambda n, a, b: {"name": n, "from": a, "to": b, "shape": "round_tube", "size": [40, 2]}  # noqa: E731
    i = shapes.section_properties("round_tube", [40, 2])["ixx"]
    for height in (1500, 4000):
        for d in (0, 0.6, 1.5, 4, 4.1):
            top = height - 300
            r = ta.frame_check(members=[tube("mast", O, [0, height, 0]), tube("a", [0, top, 0], [300, top, 0]), tube("b", [0, top + d, 0], [0, top + d, 300])], supports=[{"at": O, "fix": "fixed"}],
                               loads=[{"at": [300, top, 0], "force": [0, -100, 0]}, {"at": [0, top + d, 300], "force": [0, -100, 0]}], e_modulus=E, yield_strength=276)
            assert r["reactions"][0]["moment_Nmm"] == pytest.approx([-30000, 0, 30000]) and r["equilibrium_error"] < 1e-7
            # each arm's moment M bends the mast, pressed by P = 200 N: M (1 / cos k h - 1) / P sideways at h, a slope of M k tan(k h) / P above it
            k = math.sqrt(200 / (E * i))
            tip = 30000 / 200 * (1 / math.cos(k * top) - 1 + 300 * k * math.tan(k * top))
            assert r["max_deflection_mm"] == pytest.approx(math.sqrt(2) * tip, rel=5e-3)
    for length, off in ((6000, 2), (12000, 5)):
        r = ta.frame_check(members=[tube("long", O, [length, 0, 0]), tube("arm", [length / 2, 0, 0], [length / 2, 300, 0])], supports=[{"at": O, "fix": "fixed"}],
                           loads=[{"at": [length / 2 + off, 0, 0], "force": [0, -10, 0]}], e_modulus=E, yield_strength=276)
        assert r["ok"] is True and r["reactions"][0]["moment_Nmm"][2] == pytest.approx(10 * (length / 2 + off), rel=1e-4)
    # beside a corner of hinges the member takes the load's lever arm, as it does further away
    bars = [{"name": n, "from": a, "to": [400, 300, 0], "shape": "rect_tube", "size": [20, 30, 2], "x_axis": [0, 0, 1]} for n, a in (("level", [0, 300, 0]), ("strut", O))]
    hold = [{"at": [0, 300, 0], "fix": "pinned"}, {"at": O, "fix": "pinned"}, {"at": [400, 300, 0], "fix": ["z"]}]
    for x in (400, 399, 397, 390):
        r = ta.frame_check(supports=hold, loads=[{"at": [x, 300, 0], "force": [0, -1000, 0]}], joints="pinned", members=bars, e_modulus=E, yield_strength=276)
        assert next(m for m in r["members"] if m["member"] == "level")["max_moment_Nmm"] == pytest.approx(1000 * (400 - x) * x / 400, rel=1e-2, abs=0.1)
    with pytest.raises(SwError, match="every member is hinged"):
        ta.frame_check(supports=hold, loads=[{"at": [400, 300, 0], "moment": [0, 0, 1000]}], joints="pinned", members=bars, e_modulus=E, yield_strength=276)


def test_a_result_out_of_balance_is_not_ok(monkeypatch):
    monkeypatch.setattr(fr.Frame, "balance", lambda self: ([0, -10, 0], 2e-6))
    r = ta.frame_check(members=[{"from": O, "to": [500, 0, 0], "shape": "round_tube", "size": [20, 1]}], supports=[{"at": O, "fix": "fixed"}],
                       loads=[{"at": [500, 0, 0], "force": [0, -10, 0]}], e_modulus=E, yield_strength=276)
    assert r["ok"] is None and "do not use" in " ".join(r["warnings"])


def test_which_way_a_given_angle_faces():
    """x_axis is leg1; leg2 points along (to - from) x x_axis, so it changes sides with the order of the ends, and comes back as y_axis."""
    case = {"supports": [{"at": O, "fix": "fixed"}], "loads": [{"at": [1000, 0, 0], "force": [0, -150, 60]}], "e_modulus": E, "yield_strength": 276}
    there, back = (ta.frame_check(members=[{"from": a, "to": b, "shape": "angle", "size": [60, 40, 5], "x_axis": [0, 1, 0]}], **case)["members"][0] for a, b in ((O, [1000, 0, 0]), ([1000, 0, 0], O)))
    assert (there["y_axis"], back["y_axis"]) == ([0, 0, 1], [0, 0, -1]) and (there["max_stress_MPa"], back["max_stress_MPa"]) == pytest.approx((34.0, 62.95), abs=0.01)


def test_spread_loads_act_through_the_centroid():
    """1000 N spread over a channel, 29.98 mm from its shear centre, and as single loads on its back, 16 mm from there: each as it says."""
    channel = {"name": "ch", "from": O, "to": [1000, 0, 0], "shape": "channel", "size": [100, 50, 4], "x_axis": [0, 0, -1]}
    case = {"members": [channel], "supports": [{"at": O, "fix": "fixed"}], "e_modulus": E, "yield_strength": 276}
    sec = shapes.section_properties("channel", [100, 50, 4])
    even = ta.frame_check(loads=[{"member": "ch", "total": [0, -1000, 0]}], **case)
    points = ta.frame_check(loads=[{"at": [12.5 + 25 * i, 0, 0], "force": [0, -25, 0]} for i in range(40)], **case)
    assert abs(even["members"][0]["torque_Nmm"]) == pytest.approx(1000 * (sec["centroid"][0] - sec["torsion"][0][0]), rel=1e-3)
    assert abs(points["members"][0]["torque_Nmm"]) == pytest.approx(1000 * -sec["torsion"][0][0], rel=1e-3) and "act through its centroid" in " ".join(even["assumptions"])


def test_frame_check_says_what_is_missing():
    tube = {"from": [0, 0, 0], "to": [500, 0, 0], "shape": "round_tube", "size": [20, 1]}
    ok = {"supports": [{"at": [0, 0, 0], "fix": "fixed"}], "loads": [{"at": [500, 0, 0], "force": [0, -10, 0]}], "members": [tube], "e_modulus": E, "yield_strength": 276}
    assert ta.frame_check(**ok)["worst"]["member"] == "M1"
    for change, says in (({"loads": None}, "Nothing loads"), ({"supports": [{"at": [0, 0, 0], "fix": "pinned"}]}, "without resistance"), ({"supports": [{"at": [0, 0, 60], "fix": "fixed"}]}, "nearest is M1"),
                         ({"supports": [{"at": [0, 0, 0], "fix": "welded"}]}, "'fixed', 'pinned'"), ({"members": [tube | {"shape": "square_tube"}]}, "x_axis"),
                         ({"members": [tube | {"size": [20]}]}, "2 numbers"), ({"inertia_g": [0, -1, 0]}, "density"), ({"details": ["M7"]}, "no member 'M7'"),
                         ({"members": [tube, {"member": "A", "shape": "round_tube", "size": [20, 1]}]}, "either every member"),
                         ({"members": [tube, tube | {"from": [0, 0, 90], "to": [500, 0, 90]}]}, "no support")):
        with pytest.raises(SwError, match=says):
            ta.frame_check(**(ok | change))
    free = ta.frame_check(**(ok | {"members": [tube, tube | {"from": [250, 0, 0], "to": [250, 0, 100]}]}))
    assert {tuple(e["at"]) for e in free["free_ends"]} == {(500, 0, 0), (250, 0, 100)}


def test_profile_read_from_its_file_and_body():
    assert ta._profile_size("C:/w/profiles/generated/rect_tube_60x40x3.sldlfp") == ("rect_tube", [60, 40, 3])
    assert ta._profile_size("C:/w/profiles/generated/channel_80x40x4.5_at_10_-2.5.sldlfp") == ("channel", [80, 40, 4.5])
    assert ta._profile_size("C:/w/profiles/rect_tube_60x40x3.sldlfp") is None and ta._profile_size("C:/w/generated/tube 40.sldlfp") is None
    sec = shapes.section_properties("channel", [80, 40, 4])
    assert ta._same_size(sec, [-10, 30, -37.5, 42.5]) == pytest.approx((10, -2.5)) and ta._same_size(sec, [-10, 29, -40, 40]) is None


# ------------------------------------------------------------------------------------------- joints

SQUARE = [[-30, -20], [30, -20], [30, 20], [-30, 20]]


def test_a_member_trimmed_at_its_end_has_its_full_section(monkeypatch):
    """A post of 60x40x3 tube (564 mm2) whose end face was moved to the beam, 470 mm long: 265 080 mm3. With one wall moved in by
    1 mm over 200 mm of its length it has some 60 x 200 = 12 000 mm3 more, and that is not its section any more."""
    monkeypatch.setattr(ta.SW, "cast_all", lambda objs, iface: list(objs))
    area = shapes.section_properties("rect_tube", [60, 40, 3])["area"]

    def whole(volume, *kinds):
        return ta._has_full_section(SimpleNamespace(GetFeatures=lambda: [SimpleNamespace(GetTypeName2=lambda k=k: k) for k in kinds],
                                                    GetMassProperties=lambda density: [0, 0, 0, volume / 1e9]), area, 470)

    post = ("WeldMemberFeat", "WeldCornerFeat")
    assert whole(265080, *post, "MoveFace") and whole(265080, *post) and whole(0, *post)  # without one the volume does not matter: a mitre
    assert not whole(277080, *post, "MoveFace") and not whole(265080, *post, "MoveFace", "ICE") and not whole(265080, "ICE")


def test_bolt_and_weld_groups():
    """1000 N, 100 mm beside a 60 x 40 pattern: J = 4 (30^2 + 20^2) = 5200, the near bolts take hypot(0 + 100000 20 / 5200, 250 + 100000 30 / 5200) = 912.0 N.
    Two 50 mm welds 40 mm apart: Ju = 2 (50^3 / 12 + 50 20^2) = 60 833 mm3, 59.39 N/mm."""
    r = ta.joint_check(kind="bolt_group", points=SQUARE, force=[0, -1000], at=[100, 0], bolt_shear=5000)
    assert sorted(b["shear_N"] for b in r["bolts"]) == pytest.approx([504.8, 504.8, 912.0, 912.0], abs=0.1) and r["polar_mm2"] == 5200
    assert r["ms"]["shear"] == pytest.approx(5000 / (1.5 * 1.15 * 911.99) - 1, abs=1e-3) and r["ok"] is True
    # 50 mm above the plate it also tips: 50 000 N mm over two rows 40 mm apart, two bolts each; that tension has no strength to go with
    r = ta.joint_check(kind="bolt_group", points=SQUARE, force=[0, -1000], at=[100, 0, 50], bolt_shear=5000)
    assert r["max_tension_N"] == pytest.approx(625) and r["ok"] is None and "bolt_tension" in r["not_checked"][0]
    skew = joints.bolt_group([[0.0, 0, 0], [50, 10, 0], [20, 60, 0], [-30, 35, 0], [10, 20, 0]], [0.0, 0, 1], [120.0, -300, 80], [70.0, 15, 40], [500.0, -900, 2000], 1.0)
    # equilibrium of an irregular pattern, whose bolts' forces must come back to the load
    centre, _, load = joints.spread([(1.0, b["at"], [0.0, 0, 0]) for b in skew["bolts"]], [0.0, 0, 1], [120.0, -300, 80], [70.0, 15, 40], [500.0, -900, 2000], "bolt")
    forces = [(b["at"], load(b["at"])) for b in skew["bolts"]]
    assert [sum(f[k] for _, f in forces) for k in range(3)] == pytest.approx([120, -300, 80])
    turned = [sum(c) for c in zip(*(joints._cross(p, f) for p, f in forces))]
    assert turned == pytest.approx([a + b for a, b in zip([500.0, -900, 2000], joints._cross([70.0, 15, 40], [120.0, -300, 80]))])
    with pytest.raises(SwError, match="one line"):
        ta.joint_check(kind="bolt_group", points=[[0, 0], [50, 0]], force=[0, 100], at=[0, 0, 30])
    r = ta.joint_check(kind="weld_group", segments=[[-20, -25, -20, 25], [20, -25, 20, 25]], leg=4, force=[0, -1000], at=[100, 0], weld_strength=140)
    assert r["polar_mm3"] == pytest.approx(60833.3, abs=0.1) and r["line_load_N_per_mm"] == pytest.approx(59.39, abs=0.01) and r["throat_stress_MPa"] == pytest.approx(21.0, abs=0.01)
    ring = ta.joint_check(kind="weld_group", segments=[[0, 0, 30]], leg=3, force=[0, 0, 0], at=[0, 0], moment=[0, 0, 10000])
    assert ring["line_load_N_per_mm"] == pytest.approx(10000 / (2 * math.pi * 15 ** 2), rel=2e-3) and ring["ok"] is None  # T / (2 pi r^2)


def test_bearing_is_on_the_bolt_not_on_its_hole():
    """An M6 bolt in a 6.6 mm hole, 2 mm plate, 1000 N: 83.3 MPa; the hole's diameter would give 75.8."""
    case = {"kind": "bolt_group", "points": [[0, 0]], "force": [1000, 0], "at": [0, 0], "thickness": 2, "bolt_shear": 5000}
    for given in ({"diameter": 6, "hole": 6.6}, {"diameter": 6}, {"diameter": 6.6, "hole": 6}):
        r = ta.joint_check(**case, **given, bearing_strength=500)
        assert (r["bearing_stress_MPa"], r["bearing_diameter_mm"]) == (83.33, 6) and r["ms"]["bearing"] == pytest.approx(500 / (1.725 * 83.333) - 1, abs=1e-3)
        assert r["ok"] is True and "warnings" not in r
    # with the hole alone it is good only when a loose bolt, a fifth thinner, would do as well
    for strength, ok in ((500, True), (150, None), (100, False)):
        r = ta.joint_check(**case, hole=6.6, bearing_strength=strength)
        assert r["bearing_stress_MPa"] == 75.76 and r["ok"] is ok and "give its diameter" in r["warnings"][0] and ("not_checked" in r) == (ok is None)
    with pytest.raises(SwError, match="needs thickness"):
        ta.joint_check(**{k: v for k, v in case.items() if k != "thickness"}, diameter=6)


def test_preloaded_bolt_and_lug():
    """NASA-STD-5020B: 12 N m on a 1/4 in bolt, K 0.2, scatter 25 %: 11 811 N at most, 6732.3 N at least; 3000 N of tension, 15 % of it in the bolt, opens at 13 895 N."""
    r = ta.joint_check(kind="bolted_joint", torque_nm=12, diameter=6.35, nut_factor=0.2, preload_scatter=0.25, tension=3000, load_share=0.15, bolt_tension=17000,
                       ultimate_factor=1.4, fitting_factor=1.0)
    assert (r["max_preload_N"], r["min_preload_N"], r["joint_opens_at_N"]) == pytest.approx((11810, 6732, 13900), abs=6)
    assert r["ms"] == pytest.approx({"separation": 0.870, "ultimate tension": 3.048}, abs=1e-3) and r["ok"] is None and "bolt_yield" in r["not_checked"][0]
    # shear with tension is on the curve when the factored loads are: 0.5^1.2 + t^2 = 1 for threads in the shear plane
    assert joints.combined(0.5, math.sqrt(1 - 0.5 ** 1.2), True) == pytest.approx(0, abs=1e-9) and joints.combined(0.5, (1 - 0.5 ** 2.5) ** (1 / 1.5), False) == pytest.approx(0, abs=1e-9)
    # ASME BTH-1, 40 wide, 20 to the end, 10 thick, hole 13, pin 12.7, Fty 414, Ftu 483
    r = ta.joint_check(kind="lug", width=40, edge_distance=20, thickness=10, hole=13, pin=12.7, tension=20000, yield_strength=414, ultimate_strength=483, fitting_factor=1.0)
    assert list(r["strength_N"].values()) == pytest.approx([70266, 80878, 76072, 65722], rel=1e-3) and r["governs"] == "pin bearing"
    assert r["ms"]["pin bearing"] == pytest.approx(65722.5 / 30000 - 1, abs=1e-3)
    for bad, says in ((dict(kind="lug", width=40), "missing"), (dict(kind="bolt_group", points=SQUARE, force=[0, 1], at=[0, 0], leg=3), "leg is not used"),
                      (dict(kind="bolted_joint", torque_nm=12), "nut_factor"), (dict(kind="bolted_joint", torque_nm=12, preload=9000), "one of them"),
                      (dict(kind="bolt_group", points=SQUARE, force=[0, 1], at=[0, 0], yield_factor=2), "yield_factor is for kind='bolted_joint' only"),
                      (dict(kind="weld_group", segments=[[0, 0, 0, 0]], leg=3, force=[1, 0], at=[0, 0]), "no length")):
        with pytest.raises(SwError, match=says):
            ta.joint_check(**bad)


# ------------------------------------------------------------------------------------------- panels

def test_plates_under_pressure_against_the_tables():
    """Timoshenko, Plates and Shells: a square panel, 0.0444 and 0.2874 (nu 0.3), 2:1 0.1106 and 0.6102; Roark, table 11.4, for held edges."""
    assert plates.supported_plate(100, 100, 0.3) == pytest.approx((0.0444, 0.2874), rel=2e-3) and plates.supported_plate(200, 100, 0.3) == pytest.approx((0.1106, 0.6102), rel=1e-3)
    for ratio, deflection, edge, middle in ((1, 0.0138, 0.3078, 0.1386), (1.4, 0.0226, 0.4356, 0.2094), (2, 0.0277, 0.4974, 0.2472)):
        assert plates.clamped_plate(100 * ratio, 100, 0.3) == pytest.approx((deflection, edge, middle), rel=1e-2)
    r = ta.plate_check(kind="pressure", size=[100, 200], thickness=2, pressure=0.02, e_modulus=E, yield_strength=276, poisson=0.3)
    assert r["max_stress_MPa"] == pytest.approx(0.6102 * 0.02 * 100 ** 2 / 4, rel=1e-3) and r["deflection_mm"] == pytest.approx(0.1106 * 0.02 * 100 ** 4 / (E * 8), rel=1e-3)
    soft = ta.plate_check(kind="pressure", size=[400, 300], thickness=2, pressure=0.02, e_modulus=E, yield_strength=276, max_deflection=1)
    assert soft["ok"] is False and "half the thickness" in soft["warnings"][0]


def test_panel_buckling_against_an_energy_solution():
    """Compression and shear of a simply supported panel: the formulas and their interaction against a Ritz solution with 8 x 8 half waves
    (Timoshenko and Gere, 9.7), which gives 9.33 for a square in shear."""
    def ritz(a: float, press: float, shear: float) -> float:
        """The factor on both (as k values, width 1) at which the panel buckles."""
        best = math.inf
        for even in (0, 1):
            terms = [(m, n) for m in range(1, 9) for n in range(1, 9) if (m + n) % 2 == even]
            stiff = [a / 4 * math.pi ** 2 * (m * m / a / a + n * n) ** 2 - 0.0 for m, n in terms]

            def stands(f: float, terms: list = terms, stiff: list = stiff) -> bool:
                k = [[f * shear * 8 * m * n * p * q / ((m * m - p * p) * (q * q - n * n)) if (m + p) % 2 and (n + q) % 2 else 0.0 for p, q in terms] for m, n in terms]
                for i, (m, _) in enumerate(terms):
                    k[i][i] = stiff[i] - f * press * a / 4 * (m * math.pi / a) ** 2
                return shapes._is_positive(k)

            lo, hi = 0.0, 64.0
            for _ in range(24):
                mid = (lo + hi) / 2
                lo, hi = (mid, hi) if stands(mid) else (lo, mid)
            best = min(best, lo)
        return best

    assert ritz(1, 1, 0) == pytest.approx(4, rel=1e-3) and ritz(1, 0, 1) == pytest.approx(9.33, rel=1e-3)
    for a in (1, 2):
        kc, ks = plates.compression_factor(a, 1)[0], plates.shear_factor(a, 1)
        assert 0.995 < ritz(a, 0.5 * kc, math.sqrt(0.5) * ks) < 1.04  # on the formula's limit, 1 = just as much; more is safe
    r = ta.plate_check(kind="buckling", size=[300, 100], thickness=1, compression=1000, e_modulus=E, yield_strength=276)
    assert r["critical_compression_MPa"] == pytest.approx(4 * math.pi ** 2 * E / (12 * (1 - NU ** 2)) / 1e4, rel=1e-3) and r["half_waves"] == 3
    assert r["ms"]["buckling"] == pytest.approx(r["critical_compression_MPa"] / 15 - 1, abs=1e-3)
    # yielding decides only with factors far apart
    thick = {"kind": "buckling", "size": [100, 100], "thickness": 10, "compression": 165600, "e_modulus": 71000, "yield_strength": 276, "ultimate_strength": 310}
    r = ta.plate_check(**thick)
    assert r["ok"] is True and min(r["ms"], key=r["ms"].get) == "buckling" and r["ms"]["ultimate"] == pytest.approx(310 / 1.5 / 165.6 - 1, abs=1e-3)
    r = ta.plate_check(**thick, yield_factor=2)
    assert r["ok"] is False and r["ms"]["yield"] == pytest.approx(276 / 2 / 165.6 - 1, abs=1e-3)


def test_hole_in_a_strip():
    """Howland: 2.72, 2.51 and 2.16 on the net section for holes of 0.1, 0.2 and 0.5 of the width."""
    assert [plates.hole_factor(k) for k in (0.0, 0.1, 0.2, 0.5)] == pytest.approx([3, 2.72, 2.51, 2.16], abs=0.01)
    r = ta.plate_check(kind="hole", width=50, hole=10, thickness=3, tension=20000, yield_strength=276)
    assert r["net_stress_MPa"] == pytest.approx(20000 / 120, rel=1e-3) and r["peak_stress_MPa"] == pytest.approx(2.506 * 20000 / 120, rel=1e-3) and "peak" in r["warnings"][0]
    with pytest.raises(SwError, match="pressure is not used"):
        ta.plate_check(kind="hole", width=50, hole=10, thickness=3, tension=1, pressure=1, yield_strength=276)
    with pytest.raises(SwError, match="missing"):
        ta.plate_check(kind="pressure", thickness=3, yield_strength=276)
