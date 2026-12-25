"""Sheet metal, weldment and gauge table code that runs without SolidWorks. Reference values are worked by hand."""

from __future__ import annotations

import asyncio
import json
import math
import zipfile
from pathlib import Path

import pytest

from solidworks_mcp import com, gauge, registry, shapes
from solidworks_mcp import tools_sheetmetal as sm
from solidworks_mcp import tools_weldment as tw
from solidworks_mcp.com import SW
from solidworks_mcp.config import Settings
from solidworks_mcp.errors import SwError

# ------------------------------------------------------------------------------------------ gauge tables


def _rows(text: str) -> list[dict[str, str]]:
    """Worksheet rows from lines with cells separated by '|'."""
    return [{chr(65 + i): c.strip() for i, c in enumerate(line.split("|")) if c.strip()} for line in text.strip().splitlines()]


ANGLES = """
Type: | Steel Gauge Table
Process | Steel Air Bending
Bend Type: | {kind}
Unit: | {unit}

Gauge No. | Gauge 5
Thickness: | {t5}
Angle | Radius
 | 1 | 2 | 3
15 | 0.6 | 0.61 | 0.62
90 | 0.63 | 0.64 | 0.65

Gauge No. | Gauge 14
Thickness: | 2
Angle | Radius
 | 1 | 2 | 3
90 | 0.4 | 0.41 | 0.42
"""


def test_gauge_table_by_angle_and_radius():
    """SolidWorks' K-factor, bend allowance and bend deduction tables: a block for each gauge, not a row."""
    k = gauge.parse_gauge_table(_rows(ANGLES.format(kind="K-Factor", unit="millimeters", t5="1")))
    assert k["kind"] == "k_factor" and k["k_factor"] is None and [x["gauge"] for x in k["gauges"]] == ["Gauge 5", "Gauge 14"]
    five = gauge.find_gauge(k, "5")
    assert five == {"gauge": "Gauge 5", "thickness_mm": 1.0, "bend_radii_mm": [1.0, 2.0, 3.0],
                    "values": {"15": [0.6, 0.61, 0.62], "90": [0.63, 0.64, 0.65]}}
    with pytest.raises(SwError, match="Gauges: Gauge 5, Gauge 14"):
        gauge.find_gauge(k, "15")  # a bend angle, not a gauge
    # allowances and deductions are lengths, so they take the table's unit; K-factors do not
    inch = gauge.parse_gauge_table(_rows(ANGLES.format(kind="Bend Deduction", unit="inches", t5="0.2092")))
    assert inch["kind"] == "bend_deduction" and inch["gauges"][0]["thickness_mm"] == pytest.approx(0.2092 * 25.4, abs=1e-4)
    assert inch["gauges"][0]["bend_radii_mm"] == [25.4, 50.8, 76.2] and inch["gauges"][0]["values"]["15"][0] == pytest.approx(15.24)
    assert gauge.parse_gauge_table(_rows(ANGLES.format(kind="K-Factor", unit="inches", t5="0.2")))["gauges"][0]["values"]["15"][0] == 0.6


def test_gauge_table_layout_not_recognised():
    with pytest.raises(SwError, match="Unknown bend type 'Bend Table'"):
        gauge.parse_gauge_table(_rows(ANGLES.format(kind="Bend Table", unit="mm", t5="1")))
    with pytest.raises(SwError, match="'Gauge 5'.*not laid out as expected"):
        gauge.parse_gauge_table(_rows(ANGLES.format(kind="K-Factor", unit="mm", t5="1").replace("0.61", "n/a")))
    with pytest.raises(SwError, match="mixes two layouts"):
        gauge.parse_gauge_table(_rows("Gauge No. | Thickness | Radius\nGauge 5 | 1 | 1; 2\nGauge No. | Gauge 6\nThickness: | 2\n"))
    with pytest.raises(SwError, match="K-factor '45'"):
        gauge.parse_gauge_table(_rows("K-Factor | 45\nGauge No. | Thickness | Radius\nGauge 5 | 1 | 1; 2\n"))


def test_every_installed_gauge_table_is_read():
    folder = Path(r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\lang\english\Sheet Metal Gauge Tables")
    files = sorted(folder.glob("*.xlsx"))
    if not files:
        pytest.skip("SolidWorks gauge tables not installed")
    for f in files:
        t = gauge.parse_gauge_table(gauge.read_xlsx(f))
        assert all("gauge" in x["gauge"].lower() and 0.4 < x["thickness_mm"] < 7 and min(x["bend_radii_mm"]) > 0 for x in t["gauges"]), f.name
        assert ("sample table" in f.name) == ("kind" not in t), f.name


def test_find_gauge_matches_whole_numbers():
    table = {"gauges": [{"gauge": "Gauge 14"}, {"gauge": "Gauge 26"}, {"gauge": "16 Gauge"}, {"gauge": "Gauge 316"}, {"gauge": "3/16"}]}
    for given, row in (("14", "Gauge 14"), ("gauge  14", "Gauge 14"), ("16 ga.", "16 Gauge"), ("#26", "Gauge 26"), ("no. 26", "Gauge 26"), ("3/16", "3/16")):
        assert gauge.find_gauge(table, given)["gauge"] == row
    for given in ("1/4", "1-4", "2/6", "1.4", "14 mm", ""):
        with pytest.raises(SwError, match="No gauge"):
            gauge.find_gauge(table, given)


def test_gauge_table_with_decimal_commas():
    t = gauge.parse_gauge_table(_rows("K-Factor | 0,45\nUnit: | mm\nGauge No. | Thickness | Radius\n14 | 2 | 0,5;1,0\n16 | 1,5 | 0,8\n18 | 1,0 | 1\n"))
    assert t["k_factor"] == 0.45
    assert [(x["thickness_mm"], x["bend_radii_mm"]) for x in t["gauges"]] == [(2.0, [0.5, 1.0]), (1.5, [0.8]), (1.0, [1.0])]
    commas = gauge.parse_gauge_table(_rows("Gauge No. | Thickness | Radius\n14 | 2 | 1,2,3\n16 | 1.5 | 1.0; 1.5\n18 | 1 | 1.5, 2.5\n"))
    assert [x["bend_radii_mm"] for x in commas["gauges"]] == [[1.0, 2.0, 3.0], [1.0, 1.5], [1.5, 2.5]]


def test_bend_values_from_a_gauge_table():
    """The value for a bend's angle and radius, interpolated inside the grid and refused outside it."""
    grid = """
Bend Type: | Bend Deduction
Unit: | mm
Gauge No. | Gauge 14
Thickness: | 2
Angle | Radius
 | 2 | 4
60 | 2 | 3
90 | 4 | 6
"""
    t = gauge.parse_gauge_table(_rows(grid))
    row = gauge.gauge_of_thickness(t, 2.01)
    assert gauge.bend_value(t, row, 90, 2) == ("bend_deduction", 4.0)
    assert gauge.bend_value(t, row, 75, 3)[1] == pytest.approx((2 + 3 + 4 + 6) / 4)  # the middle of the grid
    assert gauge.bend_value(t, row, 80, 4)[1] == pytest.approx(3 + 3 * 20 / 30)
    with pytest.raises(SwError, match="bend angle of 120; it goes from 60 to 90"):
        gauge.bend_value(t, row, 120, 2)
    with pytest.raises(SwError, match="inside radius of 1; it goes from 2 to 4"):
        gauge.bend_value(t, row, 90, 1)
    with pytest.raises(SwError, match=r"no gauge 1.5 mm thick.*Gauge 14 \(2 mm\)"):
        gauge.gauge_of_thickness(t, 1.5)
    plain = gauge.parse_gauge_table(_rows("K-Factor | 0.42\nGauge No. | Thickness | Radius\nGauge 5 | 1 | 1; 2\n"))
    assert gauge.bend_value(plain, plain["gauges"][0], 33, 2) == ("k_factor", 0.42)
    with pytest.raises(SwError, match=r"allows bend radii \[1.0, 2.0\] mm, not 5"):
        gauge.bend_value(plain, plain["gauges"][0], 33, 5)


def _workbook(path: Path, tabs: list[tuple[str, str, str]], cells: dict[str, str]) -> None:
    """tabs: (name, relationship type, target) in tab order; cells: text of A1 by target."""
    ns, rel = "http://schemas.openxmlformats.org/spreadsheetml/2006/main", "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("xl/workbook.xml", f'<workbook xmlns="{ns}" xmlns:r="{rel}"><sheets>' + "".join(
            f'<sheet name="{n}" sheetId="{i + 1}" r:id="rId{i + 1}"/>' for i, (n, _, _) in enumerate(tabs)) + "</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' + "".join(
            f'<Relationship Id="rId{i + 1}" Type="{rel}/{t}" Target="{target}"/>' for i, (_, t, target) in enumerate(tabs)) + "</Relationships>")
        for target, text in cells.items():
            z.writestr("xl/" + target.removeprefix("/xl/"), f'<worksheet xmlns="{ns}"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>{text}</t></is></c></row>'
                       "</sheetData></worksheet>")


def test_first_tab_of_a_workbook_is_read(tmp_path: Path):
    f = tmp_path / "moved.xlsx"
    _workbook(f, [("Gauges", "worksheet", "worksheets/sheet3.xml"), ("Notes", "worksheet", "worksheets/sheet1.xml")],
              {"worksheets/sheet1.xml": "notes", "worksheets/sheet3.xml": "gauges"})
    assert gauge.read_xlsx(f) == [{"A": "gauges"}]
    _workbook(f, [("Chart", "chartsheet", "chartsheets/sheet1.xml"), ("Gauges", "worksheet", "/xl/worksheets/sheet2.xml")],
              {"worksheets/sheet2.xml": "gauges"})
    assert gauge.read_xlsx(f) == [{"A": "gauges"}]


# ------------------------------------------------------------------------------------------ member check


def _check(shape: str, size: list[float], length: float, axial: float = 0.0, load: float = 0.0, e: float = 71000, fty: float = 240,
           support: str = "simply_supported", direction: str = "y") -> tuple[dict, dict]:
    sec = shapes.section_properties(shape, size)
    return sec, shapes.member_check(sec, length, support, "point", load, direction, axial, e, fty, None, 1.0, 1.5)


def test_thin_angle_buckles_by_twisting():
    """Angle 50 x 50 x 2, 600 mm, 10 kN: flexural buckling alone (32.6 kN) would pass it."""
    sec, r = _check("angle", [50, 50, 2], 600, axial=-10000)
    # equal angle, symmetric about the axis u through the corner: only bending about u couples with the twist, so
    # F = (Fu + Fz) / 2H (1 - sqrt(1 - 4 Fu Fz H / (Fu + Fz)^2)), H = 1 - (u0 / r0)^2
    u0 = (sec["centroid"][0] - 1) * math.sqrt(2)  # shear centre at the corner of the centrelines, (1, 1)
    r0_2 = u0**2 + (sec["imax"] + sec["imin"]) / 196
    fu = math.pi**2 * 71000 * sec["imax"] / 196 / 600**2
    fz = 71000 / 2.66 * (98 * 8 / 3) / (196 * r0_2)  # G J / Ip
    h = 1 - u0**2 / r0_2
    f = (fu + fz) / (2 * h) * (1 - math.sqrt(1 - 4 * fu * fz * h / (fu + fz) ** 2))
    assert fu == pytest.approx(779.3, abs=0.1) and fz == pytest.approx(44.45, abs=0.01) and f == pytest.approx(43.49, abs=0.01)
    assert r["buckling_mode"] == "torsional-flexural" and r["critical_load"] == pytest.approx(f * 196, rel=1e-6)
    assert r["critical_load"] == pytest.approx(8520, abs=20) and r["ms_buckling"] < 0


def test_thin_channel_torsion_uses_shear_centre_and_warping():
    sec, r = _check("channel", [80, 40, 2], 2000, axial=-1000)
    # centrelines: web 78, flanges 39. e = 3 b^2 / (6 b + h) = 14.625 behind the web's centreline at x = 1
    (sx, sy), j, cw = sec["torsion"]
    assert (sx, sy) == pytest.approx((1 - 14.625, 0)) and j == pytest.approx((78 + 2 * 39) * 8 / 3)
    assert cw == pytest.approx(2 * 39**3 * 78**2 / 12 * (3 * 39 + 2 * 78) / (6 * 39 + 78))  # Timoshenko's channel: 5.26e7 mm6
    assert sec["centroid"][0] == pytest.approx(10.744, abs=1e-3)  # so a load at the centroid is 24.4 mm off the shear centre
    # symmetric about x: flexure about y is on its own, flexure about x couples with the twist
    a, x0 = sec["area"], sec["centroid"][0] - sx
    r0_2 = x0**2 + (sec["ixx"] + sec["iyy"]) / a
    fx, fy = (math.pi**2 * 71000 * i / a / 2000**2 for i in (sec["ixx"], sec["iyy"]))
    fz = (71000 / 2.66 * j + math.pi**2 * 71000 * cw / 2000**2) / (a * r0_2)
    h = 1 - x0**2 / r0_2
    ft = (fx + fz) / (2 * h) * (1 - math.sqrt(1 - 4 * fx * fz * h / (fx + fz) ** 2))
    assert shapes._torsional_buckling(sec, 2000, 71000, 0.33) == pytest.approx(min(fy, ft), rel=1e-6)
    assert r["critical_load"] == pytest.approx(min(fy, ft) * a, rel=1e-6)


def test_thin_walls_buckle_before_the_column():
    """Square tube 100 x 1: the walls buckle at 4 pi^2 E / (12 (1 - nu^2)) (t / b)^2 = 26.7 MPa, the column at 237 MPa."""
    _, r = _check("square_tube", [100, 1], 600, axial=-10000)
    wall = 4 * math.pi**2 * 71000 / (12 * (1 - 0.33**2)) / 99**2
    assert wall == pytest.approx(26.74, abs=0.01)
    assert r["buckling_mode"] == "local" and r["critical_load"] == pytest.approx(wall * 396) and r["wall_ratio"] == pytest.approx(99)
    assert r["ms_buckling"] == pytest.approx(wall * 396 / 15000 - 1) and r["ms_wall"] == pytest.approx(r["ms_buckling"])
    # bending presses on a wall as well: 4 kN in the middle of 1 m gives 77 MPa
    _, b = _check("square_tube", [100, 1], 1000, load=4000)
    assert "ms_buckling" not in b and b["ms_yield"] > 0 and b["ms_wall"] == pytest.approx(wall / (1.5 * b["bending_stress"]) - 1)
    # a cylinder, 200 x 1: 0.612 E t / R = 437 MPa for a perfect one, NASA SP-8007 takes 0.573 of it, Johnson the rest
    _, t = _check("round_tube", [200, 1], 2000, axial=-10000)
    gamma = 1 - 0.901 * (1 - math.exp(-math.sqrt(99.5) / 16))
    elastic = gamma * 71000 / math.sqrt(3 * (1 - 0.33**2)) / 99.5
    assert gamma == pytest.approx(0.582, abs=1e-3) and elastic == pytest.approx(254, abs=5)
    assert t["buckling_mode"] == "local" and t["wall_stress"] == pytest.approx(240 * (1 - 240 / (4 * elastic)))


def test_wide_thin_bar_buckles_by_twisting():
    # flat bar 100 x 2, short: 4 G (t / w)^2 = 42.7 MPa less the ends' share, below the flexural 93.4 MPa
    _, r = _check("flat_bar", [100, 2], 50, axial=-1000)
    assert r["buckling_mode"] == "torsional-flexural"
    assert r["critical_load"] == pytest.approx(200 * 4 * 71000 / 2.66 * (2 / 100) ** 2, rel=0.02)
    assert shapes.section_properties("flat_bar", [20, 20])["torsion"][1] == pytest.approx(0.1406 * 20**4, rel=2e-3)  # a square bar


def test_stocky_members_are_judged_as_before():
    for shape, size in (("square_tube", [40, 3]), ("round_tube", [25, 1.5]), ("round_bar", [20])):
        sec, r = _check(shape, size, 1000, axial=-1000, load=100, e=70000, fty=270)
        slender = 1000 / sec["r_min"]
        euler = math.pi**2 * 70000 / slender**2
        assert r["critical_load"] == pytest.approx((euler if euler < 135 else 270 * (1 - 270 / (4 * euler))) * sec["area"])
        assert r["buckling_mode"] in ("euler", "johnson") and "ms_wall" not in r
    # an elastic stress above yield is never credited: short thick angle
    sec, r = _check("angle", [50, 50, 8], 100, axial=-1000)
    assert r["critical_load"] < 240 * sec["area"]


def test_member_check_reports_wall_buckling_and_what_is_left_out():
    r = tw.member_check(shape="angle", size=[50, 50, 2], length=600, e_modulus=71000, yield_strength=240, axial=-10000)
    assert r["ok"] is False and r["buckling"]["mode"] == "torsional-flexural" and r["wall_buckling"]["part"] == "leg"
    assert r["section"]["shear_centre_mm"] == [1.0, 1.0]
    r = tw.member_check(shape="square_tube", size=[100, 1], length=1000, e_modulus=71000, yield_strength=240, load=4000)
    assert r["ok"] is False and r["ms_yield"] > 0 and r["wall_buckling"]["ms"] < 0 and "note" not in r
    r = tw.member_check(shape="channel", size=[80, 40, 5], length=600, e_modulus=71000, yield_strength=240, load=200)
    assert "shear centre" in r["note"]


def test_peak_shear_by_shape():
    """V Q / (I t) at the neutral axis, over the average V / A."""
    def over_average(shape: str, size: list[float]) -> tuple[float, float]:
        sec = shapes.section_properties(shape, size)
        return sec["shear"]["x"] * sec["area"], sec["shear"]["y"] * sec["area"]

    assert over_average("round_bar", [20]) == pytest.approx((4 / 3, 4 / 3)) and over_average("flat_bar", [40, 5]) == pytest.approx((1.5, 1.5))
    assert over_average("round_tube", [100, 0.1]) == pytest.approx((2, 2), rel=1e-4)
    # thin square tube, side a, centrelines: Q = a t a/2 + 2 t a^2/8, I = 2/3 t a^3 -> V Q / (2 t I) = 9/16 V / (a t), 2.25 times V / A
    assert over_average("square_tube", [100, 0.1]) == pytest.approx((2.25, 2.25), rel=5e-3)
    # thin equal angle, load along a leg: the stress is zero 0.4 a from the corner and the shear peaks there at 1.35 V / (a t)
    assert over_average("angle", [100, 100, 0.1]) == pytest.approx((2.7, 2.7), rel=5e-3)
    # thin channel h = 2 b, along the web: Q = b t b + t b^2/2, I = 8/3 t b^3; along the flanges: centroid b/4 off the web, I = 5/12 t b^3
    assert over_average("channel", [200, 100, 0.1]) == pytest.approx((4 * 27 / 40, 4 * 9 / 16), rel=5e-3)

    # a short, heavily loaded beam: bending passes, shear does not
    r = tw.member_check(shape="flat_bar", size=[5, 40], length=40, e_modulus=71000, yield_strength=240, load=30000, shear_strength=150)
    assert r["max_shear_stress_MPa"] == pytest.approx(1.5 * 15000 / 200, rel=1e-3) and r["average_shear_stress_MPa"] == 75
    assert r["ms_yield"] > 0 and r["ms_shear"] == pytest.approx(150 / (1.5 * 112.5) - 1, abs=1e-3) and r["ok"] is False
    r = tw.member_check(shape="flat_bar", size=[5, 40], length=40, e_modulus=71000, yield_strength=240, load=30000)
    assert "ms_shear" not in r and r["ok"] is True
    stiff, soft = (tw.member_check(shape="square_tube", size=[100, 1], length=500, e_modulus=71000, yield_strength=240, axial=-100, poisson=nu)
                   ["wall_buckling"]["critical_stress_MPa"] for nu in (0.33, 0.0))
    assert stiff == pytest.approx(soft / (1 - 0.33**2), rel=2e-3)


def test_cutting_plan():
    # 2 x 2500 leaves 994 after two 3 mm cuts, room for the 990; 1000 fits only beside 2 x 2000
    bars, too_long = shapes.cutting_plan([("a", 2500)] * 2 + [("b", 2000)] * 2 + [("c", 1000), ("d", 990), ("e", 7000)], 6000, 3)
    assert bars == [{"bars": 1, "cuts": [{"item": "a", "length": 2500, "quantity": 2}, {"item": "d", "length": 990, "quantity": 1}], "offcut": 1},
                    {"bars": 1, "cuts": [{"item": "b", "length": 2000, "quantity": 2}, {"item": "c", "length": 1000, "quantity": 1}], "offcut": 991}]
    assert too_long == [("e", 7000)]
    # four pieces and three cuts use up a bar exactly; with a wider cut they do not fit
    assert shapes.cutting_plan([("a", 100)] * 8, 409, 3)[0] == [{"bars": 2, "cuts": [{"item": "a", "length": 100, "quantity": 4}], "offcut": 0}]
    assert [b["bars"] for b in shapes.cutting_plan([("a", 100)] * 8, 409, 3.1)[0]] == [2, 1]


def test_circle_is_a_chain_of_its_own():
    circle = ((0, 0, 0), (0, 0, 0))
    assert shapes.chains([circle]) == [[0]]
    lines = [((1, 0, 0), (2, 0, 0)), ((2, 0, 0), (2, 1, 0))]
    assert sorted(sorted(c) for c in shapes.chains([circle, *lines])) == [[0], [1, 2]]
    assert sorted(sorted(c) for c in shapes.chains([circle, ((0, 0, 0), (1, 0, 0)), *lines])) == [[0], [1, 2, 3]]


# ------------------------------------------------------------------------------------------ measuring, with stand-ins for SolidWorks


@pytest.fixture
def plain_objects(monkeypatch):
    """Let the stand-ins below pass where the code casts COM objects."""
    monkeypatch.setattr(com.SolidWorks, "cast", lambda self, obj, iface: obj)


class Obj:
    def __init__(self, **values):
        self.__dict__.update(values)


def _turn(p, about_x: float, about_y: float):
    x, y, z = p
    c, s = math.cos(math.radians(about_y)), math.sin(math.radians(about_y))
    x, z = c * x + s * z, -s * x + c * z
    c, s = math.cos(math.radians(about_x)), math.sin(math.radians(about_x))
    return x, c * y - s * z, s * y + c * z


def _sheet(outline: list[tuple[float, float]], turn=(0.0, 0.0), straight: bool = True, t: float = 2.0) -> Obj:
    """A flat body with this outline (mm, in x and z) and thickness t in y, turned about y and then about x."""
    at = [_turn((x / 1000, y, z / 1000), *turn) for x, z in outline for y in (0.0, -t / 1000)]
    top = at[::2]

    def extreme(x, y, z):
        p = max(at, key=lambda q: q[0] * x + q[1] * y + q[2] * z)
        return True, *p

    curve = Obj(IsLine=lambda: straight)
    edges = [Obj(GetCurve=lambda: curve, GetCurveParams3=lambda a=a, b=b: Obj(StartPoint=a, EndPoint=b)) for a, b in zip(top, top[1:] + top[:1])]
    face = Obj(GetSurface=lambda: Obj(IsPlane=lambda: True), GetArea=lambda: 1.0, Normal=_turn((0, 1, 0), *turn), GetEdges=lambda: edges)
    return Obj(GetFaces=lambda: [face], GetExtremePoint=extreme)


@pytest.mark.parametrize("turn", [(0, 0), (30, 0), (45, 0), (0, 25), (40, 25)])
def test_blank_size_does_not_depend_on_where_the_blank_lies(plain_objects, turn):
    assert sm._blank_size(_sheet([(0, 0), (100, 0), (100, 60), (0, 60)], turn)) == pytest.approx([100, 60])


def test_blank_size_of_other_outlines(plain_objects):
    # a right triangle: beside its legs (100 x 60) and beside its long side (116.6 x 51.4) the area is the same
    assert sm._blank_size(_sheet([(0, 0), (100, 0), (0, 60)], (20, 35))) == pytest.approx([100, 60])
    # a slanted strip is not reported in the direction of its short cut ends
    assert sm._blank_size(_sheet([(0, 0), (10, 0), (110, 100), (100, 100)])) == pytest.approx([(110 + 100) / 2**0.5, 10 / 2**0.5], abs=1e-3)
    round_ = [(40 * math.cos(math.radians(a / 4)), 40 * math.sin(math.radians(a / 4))) for a in range(1440)]
    assert sm._blank_size(_sheet(round_, (15, 0), straight=False)) == pytest.approx([80, 80], abs=0.01)


def test_lip_turns_away_from_the_sheet_at_the_edge(plain_objects):
    """The edge of a notch looks the other way than the outline, seen from the middle of the sheet."""
    inside = lambda x, z: 0 <= x <= 100 and 0 <= z <= 100 and not (x > 40 and z > 40)  # noqa: E731 - an L

    def closest(x, y, z):
        if inside(x * 1000, z * 1000):
            return [x, 0.0, z]
        return [min(x, 0.04) if z > 0.04 else x, 0.0, min(z, 0.04) if x > 0.04 else z]

    face = Obj(Normal=(0, 1, 0), GetClosestPointOn=closest)

    def edge(a, b):
        return Obj(GetStartVertex=lambda: Obj(GetPoint=lambda: a), GetEndVertex=lambda: Obj(GetPoint=lambda: b))

    for a, b in (((0.04, 0, 0.04), (0.04, 0, 0.1)), ((0.04, 0, 0.1), (0.04, 0, 0.04))):  # whichever way the edge runs
        assert sm._outward(edge(a, b), face) == pytest.approx([1, 0, 0])
    assert sm._outward(edge((0.04, 0, 0.04), (0.1, 0, 0.04)), face) == pytest.approx([0, 0, 1])


def _flat_face(y: float, x0: float, x1: float, normal=(0, 1, 0)) -> Obj:
    """A strip from x0 to x1 (mm) at height y, 40 wide in z."""
    clamp = lambda v, lo, hi: max(lo, min(hi, v))  # noqa: E731
    return Obj(GetSurface=lambda: Obj(IsPlane=lambda: True), Normal=normal,
               GetClosestPointOn=lambda x, _y, z: [clamp(x, x0 / 1000, x1 / 1000), y / 1000, clamp(z, -0.02, 0.02)])


def test_jog_offset_is_read_at_the_landing(plain_objects):
    """A 5 mm jog in a strip with a 15 mm flange on its far end and a wide return lip on that: the landing is measured, not
    the highest or the largest face."""
    fixed, landing, flange_top, lip = _flat_face(0, -60, 0), _flat_face(5, 8, 36), _flat_face(20, 38, 40), _flat_face(20, 0, 40)
    spots = [[0.0085, h, 0.0] for h in (0.0052, -0.0052)]
    n, origin = [0.0, 1.0, 0.0], [0.0, 0.0, 0.0]
    assert sm._landing_offset([fixed, flange_top, lip, landing], n, origin, spots, 0.0026) == pytest.approx(0.005)
    assert sm._landing_offset([fixed, _flat_face(-5, 8, 36)], n, origin, spots, 0.0026) == pytest.approx(0.005)  # jogged down
    assert sm._landing_offset([fixed, flange_top], n, origin, spots, 0.0026) is None  # nothing there: it did not form


def test_wall_behind_a_face(plain_objects):
    """The wall of a 60 x 40 bracket is its 2 mm, from either side, not the distance to the end of the other leg."""
    faces = [_flat_face(0, 0, 60, (0, -1, 0)), _flat_face(2, 2, 60), _flat_face(40, 0, 2)]
    body = Obj(GetFaces=lambda: faces)
    for f, y, x0 in ((faces[0], 0, 0), (faces[1], 0.002, 0.002)):
        f.GetBody, f.GetBox = lambda: body, lambda y=y, x0=x0: [x0, y, -0.02, 0.06, y, 0.02]
        assert sm._wall_behind(f) == pytest.approx(0.002)
    del faces[1]
    faces[0].GetBox = lambda: [0.0, 0.0, -0.02, 0.06, 0.0, 0.02]
    assert sm._wall_behind(faces[0]) is None  # nothing squarely behind its middle


def test_rounding_loss(plain_objects):
    # a sharp 90 degree corner of 2 mm wall made a bend of 2 mm radius, 30 mm long: (1 - pi/4)(4^2 - 2^2) x 30 = 77.26 mm3
    edge = Obj(GetTwoAdjacentFaces2=lambda: [Obj(Normal=(0, -1, 0)), Obj(Normal=(-1, 0, 0))],
               GetCurveParams3=lambda: Obj(StartPoint=(0, 0, 0), EndPoint=(0, 0, 0.03)))
    assert sm._rounding_loss(edge, 0.002, 0.002) * 1e9 == pytest.approx((1 - math.pi / 4) * 12 * 30)


def _box(lo: tuple, hi: tuple, holes: tuple = ()) -> Obj:
    """A block (mm) whose faces with these normals have an opening (an inner loop)."""
    lo, hi = [c / 1000 for c in lo], [c / 1000 for c in hi]
    clamp = lambda p, a, b: [max(x, min(y, v)) for v, x, y in zip(p, a, b)]  # noqa: E731
    line = Obj(IsLine=lambda: True)
    faces, edges = [], []
    for k in range(3):
        for sign, at in ((-1.0, lo[k]), (1.0, hi[k])):
            n = tuple(sign if i == k else 0.0 for i in range(3))
            a, b = [at if i == k else lo[i] for i in range(3)], [at if i == k else hi[i] for i in range(3)]
            faces.append(Obj(GetSurface=lambda: Obj(IsPlane=lambda: True, IsCylinder=lambda: False), Normal=n, GetBox=lambda a=a, b=b: [*a, *b],
                             GetClosestPointOn=lambda x, y, z, a=a, b=b: clamp((x, y, z), a, b), GetLoopCount=lambda n=n: 2 if n in holes else 1,
                             GetLoops=lambda: [], GetEdges=lambda: [], GetArea=lambda k=k: math.prod(hi[i] - lo[i] for i in range(3) if i != k)))
        p, q = list(lo), [hi[i] if i == k else lo[i] for i in range(3)]
        edges.append(Obj(GetCurve=lambda: line, GetStartVertex=lambda p=p: Obj(GetPoint=lambda: p), GetEndVertex=lambda q=q: Obj(GetPoint=lambda: q)))
    return Obj(Name="?", GetFaces=lambda: faces, GetEdges=lambda: edges, GetBodyBox=lambda: [*lo, *hi], IsSheetMetal=lambda: False,
               GetMaterialPropertyName=lambda config: ("", ""), GetFeatures=lambda: [], volume=math.prod(b - a for a, b in zip(lo, hi)),
               GetExtremePoint=lambda x, y, z: (True, *[hi[i] if d > 0 else lo[i] for i, d in enumerate((x, y, z))]))


def test_open_ends_are_tube_ends_not_drilled_walls(plain_objects, monkeypatch):
    up, down, side = (0.0, 1.0, 0.0), (0.0, -1.0, 0.0), (1.0, 0.0, 0.0)
    plate = _box((-150, -5, -150), (150, 0, 150), holes=(up, down))
    post = _box((-20, 0, -15), (20, 200, 15), holes=(up, down, side))  # stands on the plate, with a hole in one side
    monkeypatch.setattr(tw.g, "bodies", lambda doc, hidden=False: here)
    here = [plate, post]
    assert [f.Normal for f in tw._open_ends(None)] == [up]
    here = [plate, post, _box((-20, 200, -15), (20, 200.5, 15))]  # a cap thinner than a millimetre closes the top
    assert tw._open_ends(None) == []
    here = [post, _box((-300, 201, -300), (300, 210, 300))]  # something 1 mm above does not
    assert [f.Normal for f in tw._open_ends(None)] == [down, up]


def test_end_trim_measures_from_the_members_middle(plain_objects):
    """A 60 x 40 post centred on a 30 mm wide beam meets it, though its walls lie beside the beam."""
    beam = _box((0, -15, -15), (300, 15, 15))
    post = _box((120, 40, -30), (180, 200, 30))
    walls = tw._flat_ends(beam)
    ends = {tuple(e[1]): tw._facing_wall(e, walls) for e in tw._flat_ends(post, [0.0, 1.0, 0.0])}
    assert set(ends) == {(0.0, 1.0, 0.0), (0.0, -1.0, 0.0)}  # only the faces square to the post's length
    assert ends[(0.0, -1.0, 0.0)] == pytest.approx(0.025)  # 25 mm short of the beam's top
    through = tw._flat_ends(_box((120, -60, -30), (180, 200, 30)), [0.0, 1.0, 0.0])
    assert next(tw._facing_wall(e, walls) for e in through if e[1][1] < 0) == pytest.approx(-0.075)
    beside = tw._flat_ends(_box((400, 40, -30), (460, 200, 30)), [0.0, 1.0, 0.0])
    assert all(tw._facing_wall(e, walls) is None for e in beside)


class _Props:
    """A cut list item's properties, as ICustomPropertyManager gives them."""

    def __init__(self, **values: str):
        self.values = values

    def GetNames(self):
        return list(self.values)

    def Get6(self, name, _cached):
        return 2, self.values[name], self.values[name], True, False

    def Add3(self, name, _kind, value, _how):
        self.values[name] = value
        return 0


@pytest.fixture
def cut_list_part(plain_objects, monkeypatch):
    """A part in inches with four cut list items: two tubes, a plate, a cap and one SolidWorks keeps without bodies."""
    def item(name, kind, bodies, **props):
        folder = Obj(GetBodyCount=lambda: len(bodies), GetBodies=lambda: bodies, GetCutListType=lambda: kind)
        return Obj(Name=name, GetTypeName2=lambda: "CutListFolder", CustomPropertyManager=_Props(**props), GetSpecificFeature2=lambda: folder)

    def body(name, *box):
        b = _box(*box)
        b.Name = name
        return b

    items = [item("Item1", 3, [body("tube (1)", (0, 0, 0), (300, 40, 40)), body("tube (2)", (0, 100, 0), (300, 140, 40))],
                  LENGTH="11.81", ANGLE1="0", ANGLE2="45", QUANTITY="7", DESCRIPTION="TUBE"),
             item("Item2", 1, [body("plate", (0, 0, 0), (300, 5, 300))]), item("Item3", 1, [body("cap", (0, 0, 0), (40, 4, 40))]),
             item("Item4", 3, [], LENGTH="11.81", QUANTITY="1")]
    for a, b in zip(items, [*items[1:], None]):
        a.GetNextSubFeature = lambda b=b: b
    solids = Obj(GetTypeName2=lambda: "SolidBodyFolder", GetSpecificFeature2=lambda: Obj(UpdateCutList=lambda: True), GetFirstSubFeature=lambda: items[0])
    # GetUserUnit(0) is the length unit, (1) the angle unit; SolidWorks turns the whole text into metres or radians
    units = {0: Obj(ConvertToSystemValue=lambda t, _: (True, float(t) * 0.0254) if t else (False, 0.0)),
             1: Obj(ConvertToSystemValue=lambda t, _: (True, math.radians(float(t))) if t else (False, 0.0))}
    class Mass:
        SelectedItems: list = []
        Recalculate = lambda self: True  # noqa: E731
        Mass = property(lambda self: sum(b.volume for b in self.SelectedItems) * 2700)

    doc = Obj(ForceRebuild3=lambda top: True, GetUserUnit=lambda kind: units[kind], GetMaterialPropertyName2=lambda config: ("6061", "db"),
              Extension=Obj(CreateMassProperty2=Mass), ConfigurationManager=Obj(ActiveConfiguration=Obj(Name="Default")))
    monkeypatch.setattr(tw, "_dispatch_array", list)
    monkeypatch.setattr(tw.g, "iter_features", lambda doc: iter([solids]))
    monkeypatch.setattr(com.SolidWorks, "active", lambda self, kind=None: doc)
    monkeypatch.setattr(SW, "_C", Obj(swWeldmentCutlist=3, swLengthUnit=0, swAngleUnit=1, swCustomInfoText=30, swCustomPropertyReplaceValue=1,
                                       swCustomInfoAddResult_AddedOrChanged=0, swCustomInfoDate=64))
    return doc, items


def test_cut_list_in_mm_whatever_the_documents_units(cut_list_part):
    out = tw.cut_list()
    # 11.81 in is 299.97 mm; the tube is 300, and its text only rounded. Two bodies, whatever the quantity property says
    assert out["items"][0] == {"item": "Item1", "quantity": 2, "length_mm": 300.0, "angle1_deg": 0.0, "angle2_deg": 45.0, "description": "TUBE",
                               "material": "6061", "mass_kg": 1.296}
    assert out["items"][1] == {"item": "Item2", "quantity": 1, "size_mm": [300.0, 300.0, 5.0], "material": "6061", "mass_kg": 1.215}
    assert [i["item"] for i in out["items"]] == ["Item1", "Item2", "Item3"]  # not the one without bodies
    assert out["members"] == 2 and out["plates"] == 2 and out["total_length_mm"] == 600.0 and "saw_plan" not in out
    assert out["total_mass_kg"] == pytest.approx(2 * 1.296 + 1.215 + 0.04 * 0.04 * 0.004 * 2700, abs=1e-3)


def test_measured_length_only_when_it_is_the_length(cut_list_part):
    tube = cut_list_part[1][0].GetSpecificFeature2().GetBodies()[0]
    assert tw._measure_member(tube, 299.974)["length_mm"] == 300.0
    assert tw._measure_member(tube, 40.1)["length_mm"] == 40.0  # a piece shorter than its section is wide: not its longest edge
    assert tw._measure_member(tube, 628.3) is None  # a bent member, longer than it reaches
    assert tw._measure_member(tube, 310.0, slack=12.0)["length_mm"] == 300.0
    assert tw._rounding(cut_list_part[0], "11.81") == pytest.approx(0.005 * 25.4) and tw._rounding(cut_list_part[0], "12") == pytest.approx(12.7)
    assert tw._rounding(cut_list_part[0], "11 13/16") == 1.6


def test_only_new_cut_list_items_are_described(cut_list_part):
    doc, items = cut_list_part
    tw._describe_new(doc, {"tube (1)", "tube (2)", "plate"}, "END CAP 4 THK")
    assert [i.CustomPropertyManager.values.get("DESCRIPTION") for i in items] == ["TUBE", None, "END CAP 4 THK", None]


def test_saw_plan_and_csv(cut_list_part, monkeypatch, tmp_path: Path):
    monkeypatch.setattr(registry, "APP", registry.App(Settings(workspace=tmp_path, audit_enabled=False)))
    out = tw.cut_list(stock_length=500, save_as="cuts.csv")
    cuts = [{"bars": 2, "cuts": [{"item": "Item1", "length_mm": 300.0, "quantity": 1}], "offcut_mm": 197.0}]
    assert out["saw_plan"] == [{"profile": "TUBE", "material": "6061", "bars": 2, "cutting": cuts}]
    items, saws = (Path(p).read_text(encoding="utf-8-sig").splitlines() for p in out["saved"])
    assert items[1] == "Item1,2,TUBE,6061,300,0,45,,1.296" and items[2] == "Item2,1,,6061,,,,300 x 300 x 5,1.215"
    assert saws == ["profile,material,bars,stock_mm,cuts,offcut_mm", "TUBE,6061,2,500,1 x 300 (Item1),197"]
    tw._write_csv(tmp_path / "x.csv", ["a", "b", "c"], [[1234.567, None, 6000.0]])  # no digit is lost, none is added
    assert (tmp_path / "x.csv").read_text(encoding="utf-8-sig").splitlines() == ["a,b,c", "1234.567,,6000"]
    long = tw.cut_list(stock_length=250)
    assert long["saw_plan"][0]["bars"] == 0 and "Item1: longer than the stock" in long["warning"]


def test_items_that_split_off_are_described(cut_list_part):
    """A cut puts a member into an item of its own without a description: it takes that of the others from the same feature, or
    the profile's when no item has one left."""
    doc, items = cut_list_part
    tube = (r"C:\w\profiles\generated\rect_tube_40x30x3_at_0_15.sldlfp", "")
    made_of = {"profile": tube}
    member = Obj(Name="Structural Member1", GetTypeName2=lambda: "WeldMemberFeat",
                 GetDefinition=lambda: Obj(WeldmentProfilePath=made_of["profile"][0], ConfigurationName=made_of["profile"][1]))
    for item in items[:2]:
        for b in item.GetSpecificFeature2().GetBodies():
            b.GetFeatures = lambda: [Obj(Name="Cut1", GetTypeName2=lambda: "Cut"), member]
    texts = lambda: [i.CustomPropertyManager.values.get("DESCRIPTION") for i in items]  # noqa: E731
    tw._cut_list(doc)
    assert texts() == ["TUBE", "TUBE", None, None]  # the cap comes from no weldment feature here
    for given, text in ((tube, "RECTANGULAR TUBE 40 X 30 X 3"), ((r"C:\lib\C80x8.sldlfp", ""), "C80x8"), ((r"C:\lib\rhs.sldlfp", "60x30"), "rhs 60x30")):
        made_of["profile"] = given
        for i in items[:2]:
            i.CustomPropertyManager.values.pop("DESCRIPTION", None)
        tw._cut_list(doc)
        assert texts() == [text, text, None, None]


# ------------------------------------------------------------------------------------------ how a profile lies on its member


def _near(frame, x, y) -> bool:
    return frame[0] == pytest.approx(x, abs=1e-4) and frame[1] == pytest.approx(y, abs=1e-4)


def test_profile_frames_as_solidworks_places_them():
    """x and y of profiles as read from SolidWorks: by the plane of a 2D sketch, by the shortest turn in a 3D sketch."""
    front = [0.0, 0.0, 1.0]
    at = lambda d, **k: tw._profile_frame([float(c) for c in d], k.get("normal", front), k.get("mirror", "none"), k.get("angle", 0))  # noqa: E731
    assert _near(at([1, 0, 0]), [0, 1, 0], [0, 0, 1]) and _near(at([0, 1, 0]), [-1, 0, 0], [0, 0, 1])
    assert _near(at([1, 0, 0], angle=30), [0, 0.8660, 0.5], [0, -0.5, 0.8660])
    assert _near(at([1, 0, 0], mirror="horizontal"), [0, 1, 0], [0, 0, -1])
    assert _near(at([1, 0, 0], mirror="vertical", angle=90), [0, 0, -1], [0, -1, 0])
    assert _near(at([1, 0, 0], normal=[0.0, 1.0, 0.0]), [0, 0, -1], [0, 1, 0])  # on the Top plane
    skew = [c / 0.2291288 for c in (0.1, 0.2, 0.05)]
    assert _near(at(skew, normal=None), [0.8436, -0.3127, -0.4364], [-0.3127, 0.3746, -0.8729])
    # round the corners of a 3D chain, also with the last line drawn against the others
    was = ([0, 0, 0], [3, 0, 0]), at([1, 0, 0], normal=None)
    up = tw._round_corner(was, ([3, 0, 0], [3, 2, 0]))
    assert _near(up, [0, 0, -1], [-1, 0, 0])
    for last in (([3, 2, 0], [3, 2, -2]), ([3, 2, -2], [3, 2, 0])):
        assert _near(tw._round_corner((([3, 0, 0], [3, 2, 0]), up), last), [0, -1, 0], [-1, 0, 0])


def test_angles_that_turn_a_profile_towards_a_direction():
    front = [0.0, 0.0, 1.0]
    for along in ([1.0, 0.0, 0.0], [0.0, 1.0, 0.0]):
        for mirror in ("none", "vertical"):
            for now, more in ((0.0, 0.0), (20.0, 20.0)):
                first = [(along, tw._profile_frame(along, front, mirror, now))]
                angle, = tw._angles_towards(first, [1.0, 1.0, 1.0], more)
                x, _ = tw._profile_frame(along, front, mirror, angle)
                goal = tw._unit([c - sum(p * q for p, q in zip([1.0, 1.0, 1.0], along)) * d for c, d in zip([1.0, 1.0, 1.0], along)])
                assert x == pytest.approx(tw._spun(goal, along, more), abs=1e-9)
    with pytest.raises(SwError, match="runs along a member"):
        tw._angles_towards([([1.0, 0.0, 0.0], tw._profile_frame([1.0, 0.0, 0.0], front, "none", 0))], [-2.0, 0.0, 0.0], 0)
    with pytest.raises(SwError, match="use angle"):
        tw._angles_towards([None], [1.0, 0.0, 0.0], 0)


# ------------------------------------------------------------------------------------------ bends and partial flanges


def test_bend_lengths_agree():
    """The same bend by K-factor, allowance and deduction, against blanks SolidWorks made (2 mm sheet, radius 2)."""
    for angle, by_allowance, by_deduction in ((90, 84.0, 84.0), (60, 85.381, 82.0), (120, 80.762, 86.619)):  # allowance 5, deduction 3
        other = gauge.bend_length("bend_deduction", 3, angle, 2, 2)
        assert other - 5 == pytest.approx(by_deduction - by_allowance, abs=1e-3)
        k = gauge.as_k_factor("bend_deduction", 3, angle, 2, 2)
        assert gauge.bend_length("k_factor", k, angle, 2, 2) == pytest.approx(other)
    assert sm._checked_bend("bend_deduction", 3.5, 90, 2, 2) == pytest.approx((4.5 / (math.pi / 2) - 2) / 2)
    with pytest.raises(SwError, match=r"cannot belong to a 90 degree bend.*between 1.717 and 4.858 mm"):
        sm._checked_bend("bend_deduction", 0.14, 90, 2, 2)  # inches
    with pytest.raises(SwError, match="Give one of.*k_factor and bend_allowance"):
        sm._one_bend_value(0.4, None, 5)


def test_part_of_an_edge_for_a_flange():
    edge = [([0.0, 0.0, 0.01], [0.1, 0.0, 0.01])]
    assert sm._flange_spans(edge * 2, ["a", "b"], None, None) == [None, None]
    (a, b), = sm._flange_spans(edge, ["a"], 40, None)
    assert a == pytest.approx([0.03, 0, 0.01]) and b == pytest.approx([0.07, 0, 0.01])
    (a, b), = sm._flange_spans(edge, ["a"], None, [[100.3, 0.1, 10], [20, 0, 10]])  # a point just past the end counts as the end
    assert a == pytest.approx([0.02, 0, 0.01]) and b == pytest.approx([0.1, 0, 0.01])
    for bad, text in (({"width": 100.1}, "100 mm long, shorter"), ({"between": [[0, 0, 10], [50, 2, 10]]}, "is not on a"), ({"between": [[5, 0, 10]] * 2}, "are the same"),
                      ({"width": 5, "between": [[0, 0, 10], [50, 0, 10]]}, "not both")):
        with pytest.raises(SwError, match=text):
            sm._flange_spans(edge, ["a"], bad.get("width"), bad.get("between"))
    with pytest.raises(SwError, match="one edge"):
        sm._flange_spans(edge * 2, ["a", "b"], None, [[0, 0, 10], [50, 0, 10]])


# ------------------------------------------------------------------------------------------ values that would be ignored


def test_values_that_would_be_ignored_are_refused(monkeypatch, tmp_path: Path):
    part = Obj(SketchManager=Obj(ActiveSketch=None))
    monkeypatch.setattr(com.SolidWorks, "active", lambda self, kind=None: part)
    monkeypatch.setattr(SW, "_C", object())
    with pytest.raises(SwError, match="needs a gauge"):
        sm.sheet_metal_base(thickness=2, bend_radius=2, gauge_table="steel")
    monkeypatch.setattr(sm, "_gauge", lambda table: {"gauges": [{"gauge": "Gauge 14", "thickness_mm": 2.0, "bend_radii_mm": [2.0]}]})
    with pytest.raises(SwError, match="Gauge 14 is 2.0 mm thick, not 3"):
        sm.sheet_metal_base(thickness=3, gauge="14")
    with pytest.raises(SwError, match="triangle gusset has no end_length"):
        tw.gusset(faces=["face:1", "face:2"], size=[50, 50], end_length=10)


def test_bend_radius_zero_is_refused():
    """A radius of 0 was taken as 'not given' by some tools and passed on by others."""
    from solidworks_mcp import server

    tools = {t.name: t.input_schema["properties"] for t in asyncio.run(server.mcp.list_tools())}
    for tool, field in (("edge_flange", "bend_radius"), ("miter_flange", "bend_radius"), ("sketched_bend", "radius"), ("jog", "radius")):
        assert '"exclusiveMinimum": 0' in json.dumps(tools[tool][field]), tool


def test_generated_profiles_leave_the_users_own_alone(monkeypatch, tmp_path: Path):
    """The generator's clean-up used to delete files in the user's profiles folder whose names began like its own."""
    monkeypatch.setattr(registry, "APP", registry.App(Settings(workspace=tmp_path, audit_enabled=False)))
    own = [tmp_path / "profiles" / n for n in ("channel_special.sldlfp", "angle_50x50x5.sldlfp")]
    old = tmp_path / "profiles" / "generated" / "angle_50x50x5.sldlfp"
    old.parent.mkdir(parents=True)
    for f in (*own, old):
        f.write_text("x")
    with pytest.raises(SwError, match="unit test tried to connect"):  # it goes on to make the profile
        tw._profile_file("angle", [50, 50, 5])
    assert all(f.exists() for f in own) and not old.exists()  # a generated one without the current stamp is made again
