"""Sheet metal, weldment and gauge table code that runs without SolidWorks. Reference values are worked by hand."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import zipfile
from pathlib import Path

import guard
import pytest
from test_sheetx import AREA, MAIN, _tree
from test_sheetx import _ring as _annulus

from solidworks_mcp import com, gauge, registry, shapes, tools_dfm, tools_features, tools_inspect
from solidworks_mcp import geometry as g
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


SHOP = """
{head}
Gauge No. | Thickness | Radius
14 | 0.0747 | 0.06, 0.09
12 | 7/64 | 1/8; 1 1/2
11 | 0.12 in | 1/8
10 | 0.1345 | see note
Sheets above 3 mm are cut by the supplier
"""


def test_gauge_table_headers_and_rows_are_not_dropped_in_silence():
    for head in ("Units: | inches\nK Factor: | 0.42", "UNIT | in.\nK-factor | 0.42", "Unit : | Inch\nKfactor | 0.42"):
        t = gauge.parse_gauge_table(_rows(SHOP.format(head=head)))
        assert t["k_factor"] == 0.42 and [x["gauge"] for x in t["gauges"]] == ["14", "12"]
        assert t["gauges"][0] == {"gauge": "14", "thickness_mm": 1.8974, "bend_radii_mm": [1.524, 2.286]}
        assert t["gauges"][1] == {"gauge": "12", "thickness_mm": 2.7781, "bend_radii_mm": [3.175, 38.1]}
        assert [x["gauge"] for x in t["unread"]] == ["11", "10"]
    with pytest.raises(SwError, match="'gauge 11' in the table cannot be read.*thickness '0.12 in'"):
        gauge.find_gauge(t, "gauge 11")
    with pytest.raises(SwError, match="no gauge 3.05 mm thick.*not plain numbers.*11"):
        gauge.gauge_of_thickness(t, 3.05)
    for head in ("K-Factor | 0.42", "Unit: |\nK-Factor | 0.42"):
        with pytest.raises(SwError, match="does not say its unit"):
            gauge.parse_gauge_table(_rows(SHOP.format(head=head)))
    with pytest.raises(SwError, match="Unknown gauge table unit 'thou'"):
        gauge.parse_gauge_table(_rows(SHOP.format(head="Unit: | thou")))
    with pytest.raises(SwError, match="does not say its unit"):
        gauge.parse_gauge_table(_rows(ANGLES.format(kind="K Factor", unit="", t5="1")))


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
    commas = gauge.parse_gauge_table(_rows("Unit: | mm\nGauge No. | Thickness | Radius\n14 | 2 | 1,2,3\n16 | 1.5 | 1.0; 1.5\n18 | 1 | 1.5, 2.5\n"))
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
    assert gauge.bend_value(t, row, 90, 3) == ("bend_deduction", 5.0)  # at one angle a deduction grows evenly with the radius
    # the middle of the grid: 2.5 at 60 and 5 at 90 degrees leave 2 tan(30) 5 - 2.5 = 3.2735 and 5 mm of sheet, so 4.1367 at 75, and
    # 2 tan(37.5) 5 - 4.1367 = 3.5366 is the deduction, not the 3.75 halfway
    assert gauge.bend_value(t, row, 75, 3)[1] == pytest.approx(3.5366, abs=1e-4)
    assert [gauge.in_table(row, *at) for at in ((90, 2), (90, 3), (75, 2))] == [True, False, False]
    with pytest.raises(SwError, match="bend angle of 120; it goes from 60 to 90"):
        gauge.bend_value(t, row, 120, 2)
    with pytest.raises(SwError, match="inside radius of 1; it goes from 2 to 4"):
        gauge.bend_value(t, row, 90, 1)
    with pytest.raises(SwError, match=r"no gauge 1.5 mm thick.*Gauge 14 \(2 mm\)"):
        gauge.gauge_of_thickness(t, 1.5)
    plain = gauge.parse_gauge_table(_rows("K-Factor | 0.42\nUnit: | mm\nGauge No. | Thickness | Radius\nGauge 5 | 1 | 1; 2\n"))
    assert gauge.bend_value(plain, plain["gauges"][0], 33, 2) == ("k_factor", 0.42) and gauge.in_table(plain["gauges"][0], 33, 2)
    with pytest.raises(SwError, match=r"allows bend radii \[1.0, 2.0\] mm, not 5"):
        gauge.bend_value(plain, plain["gauges"][0], 33, 5)


def test_deductions_between_the_angles_of_a_table():
    """A table worked out from one K-factor gives that K-factor back at every angle and radius between its rows."""
    def deduction(angle: float, radius: float) -> float:
        a = math.radians(angle)
        return 2 * math.tan(a / 2) * (radius + 2) - a * (radius + 0.432 * 2)

    def table(*angles: float) -> tuple[dict, dict]:
        row = {"gauge": "Gauge 14", "thickness_mm": 2.0, "bend_radii_mm": [2.0, 4.0], "values": {f"{a:g}": [deduction(a, r) for r in (2, 4)] for a in angles}}
        return {"kind": "bend_deduction", "gauges": [row]}, row

    for angles in ((90, 120, 150), (90, 135), (30, 60, 170)):
        t = table(*angles)
        for angle in (min(angles), 105, 112.5, 130, 135, max(angles)):
            for radius in (2, 2.5, 4):
                assert gauge.bend_value(*t, angle, radius)[1] == pytest.approx(deduction(angle, radius), abs=1e-5)
    # straight lines between 90 and 120, and 120 and 150 degrees would give 5.68 and 12.69
    assert deduction(105, 2) == pytest.approx(5.177, abs=1e-3) and deduction(130, 2) == pytest.approx(10.656, abs=2e-3)
    # 2 tan(90) has no value, so nothing can be worked out next to a row for 180 degrees; the row itself still counts
    t, row = table(90, 150)
    row["values"]["180"] = [9.0, 13.0]
    assert gauge.bend_value(t, row, 180, 3) == ("bend_deduction", 11.0) and gauge.bend_value(t, row, 120, 2)[1] == pytest.approx(deduction(120, 2), abs=1e-5)
    with pytest.raises(SwError, match="bend of 170 degrees, only for 150 and 180"):
        gauge.bend_value(t, row, 170, 2)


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
    assert shapes._torsional_buckling(sec, 600, 71000, 0.33) == pytest.approx(f, rel=1e-6)
    # the twist and the buckling of a leg (45.1 MPa) are one mode, so the twist is not reduced for it; bending about the weak axis is,
    # and at 166.4 MPa that leaves 45.1 (1 - 45.1 / (4 * 166.4)) = 42.0
    leg, weak = 0.43 * math.pi**2 * 71000 / (12 * (1 - 0.33**2)) / 25**2, math.pi**2 * 71000 * sec["imin"] / 196 / 600**2
    assert leg == pytest.approx(45.1, abs=0.1) and r["critical_load"] == pytest.approx(leg * (1 - leg / (4 * weak)) * 196, rel=0.01)
    assert r["ms_buckling"] < 0
    _, r = _check("angle", [50, 50, 2], 200, axial=-10000)  # shorter: the twist alone
    assert r["buckling_mode"] == "torsional-flexural" and r["critical_load"] == pytest.approx(44.3 * 196, rel=5e-3)


def test_wall_and_column_buckling_add_up():
    """Square tube 100 x 2: at 3.2 m the walls and the column both buckle at 109 MPa, and together at about three quarters of it."""
    got = {}
    for length in (1000, 2000, 2800, 3200, 4000, 6000):
        sec, r = _check("square_tube", [100, 2], length, axial=-50000)
        got[length] = r["buckling_mode"], r["critical_load"]
        wall, column = 4 * math.pi**2 * 71000 / (12 * (1 - 0.33**2)) / 49**2, math.pi**2 * 71000 / (length / sec["r_min"]) ** 2
        assert r["critical_load"] == pytest.approx((column if column < wall / 2 else wall * (1 - wall / (4 * column))) * 784)
    assert got[1000][0] == "local" and got[3200] == ("local with flexural", pytest.approx(64270, abs=20)) and got[6000][0] == "euler"
    # AISC 360 E7 lets the wall carry on after it has buckled: 105.0, 89.6, 72.9, 63.8 and 48.0 kN
    for length, aisc in ((1000, 105.0), (2000, 89.6), (2800, 72.9), (3200, 63.8)):
        assert 0.79 * aisc < got[length][1] / 1000 < 1.01 * aisc
    # AISC design example E.10: HSS 12 x 8 x 3/16 (0.174 in), 46 ksi, KL 24 ft, nominal strength 142 / 0.9 = 158 kips (steel: nu 0.3)
    hss = shapes.section_properties("rect_tube", [304.8, 203.2, 4.42])
    r = shapes.member_check(hss, 7315, "simply_supported", "point", 0, "y", -1e5, 199950, 317.2, None, 1, 1.5, 0.3)
    assert r["slenderness"] == pytest.approx(86, abs=0.5) and 0.8 * 158 < r["critical_load"] / 4448 < 158
    # NASA CR-61287, section V: aluminium channel 6 x 4 x 1/4 in that cripples at 308,000 lb. Its figure 4 starts from there, reads
    # about 270,000 lb at 20 in, leaves the parabola at half the crippling load at 40 to 43 in and reads about 65,000 lb at 70 in
    nasa = {"area": 3.5, "imax": 22.5, "imin": 6.05, "centroid": (0.0, 0.0), "principal_angle": 0.0, "torsion": ((-2.74, 0.0), 0.073, 38.4)}
    loads = {}
    for length in (1, 20, 43, 70):
        twist = shapes._torsional_buckling(nasa, length, 10.5e6, 10.5 / 8 - 1)
        loads[length] = shapes.column_limit(nasa, math.pi**2 * 10.5e6 * 6.05 / 3.5 / length**2, twist, ("flange", 15, 88000.0), 1e9)[1] * 3.5
    assert loads == {1: pytest.approx(308000, rel=1e-3), 20: pytest.approx(270000, rel=0.02), 43: pytest.approx(154000, rel=0.06),
                     70: pytest.approx(65000, rel=0.05)}
    # torsional-flexural stress of a published angle, Zureick, Engineering Journal 1993: L5x3x1/4, 9 ft, 9.98 ksi (with fillets)
    angle = shapes.section_properties("angle", [76.2, 127, 6.35])
    assert shapes._torsional_buckling(angle, 2743.2, 199950, 29000 / 22400 - 1) / 6.895 == pytest.approx(9.98, rel=0.015)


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
    assert r["buckling_mode"] == "local" and r["critical_load"] == pytest.approx(wall * 396, rel=3e-3) and r["wall_ratio"] == pytest.approx(99)
    assert r["ms_wall"] == pytest.approx(wall * 396 / 15000 - 1) and r["ms_wall"] - 3e-3 < r["ms_buckling"] < r["ms_wall"]
    # bending presses on a wall as well: 4 kN in the middle of 1 m gives 77 MPa
    _, b = _check("square_tube", [100, 1], 1000, load=4000)
    assert "ms_buckling" not in b and b["ms_yield"] > 0 and b["ms_wall"] == pytest.approx(wall / (1.5 * b["bending_stress"]) - 1)
    # a cylinder, 200 x 1: 0.612 E t / R = 437 MPa for a perfect one, NASA SP-8007 takes 0.573 of it, Johnson the rest
    _, t = _check("round_tube", [200, 1], 2000, axial=-10000)
    gamma = 1 - 0.901 * (1 - math.exp(-math.sqrt(99.5) / 16))
    elastic = gamma * 71000 / math.sqrt(3 * (1 - 0.33**2)) / 99.5
    assert gamma == pytest.approx(0.582, abs=1e-3) and elastic == pytest.approx(254, abs=5)
    assert t["buckling_mode"] == "local with flexural" and t["wall_stress"] == pytest.approx(240 * (1 - 240 / (4 * elastic)))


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
    assert r["ok"] is False and r["buckling"]["mode"] == "local with flexural" and r["wall_buckling"]["part"] == "leg"
    assert "Stress Analysis Manual" in r["buckling"]["method"]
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
    monkeypatch.setattr(com.SolidWorks, "cast_all", lambda self, objs, iface: list(objs or []))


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
    monkeypatch.setattr(tw, "_member_lengths", lambda doc: {})
    here = [plate, post]
    assert [f.Normal for f in tw._open_ends(None)] == [up]
    here = [plate, post, _box((-20, 200, -15), (20, 200.5, 15))]  # a cap thinner than a millimetre closes the top
    assert tw._open_ends(None) == []
    here = [post, _box((-300, 201, -300), (300, 210, 300))]  # something 1 mm above does not
    assert [f.Normal for f in tw._open_ends(None)] == [down, up]
    cap = _box((-20, 200, -15), (20, 204, 15))  # a cap that is hidden still closes the top, and is not capped itself
    plate.Name, post.Name, cap.Name = "plate", "post", "cap"
    monkeypatch.setattr(tw.g, "bodies", lambda doc, hidden=False: [plate, post, cap] if hidden else [plate, post])
    assert tw._open_ends(None) == []


def test_a_cut_member_keeps_its_name(monkeypatch):
    """SolidWorks drops the name of a body that a feature has as well, and a member drawn by itself has its feature's."""
    tree, body = [Obj(Name=n, GetTypeName2=lambda k=k: k) for n, k in (("tube (1)", "WeldMemberFeat"), ("tube (1) drawn", "Cut"), ("SurfaceCut1", "SurfCut"))], Obj(Name="SurfaceCut1")

    def rebuild(self, doc):
        if body.Name in [f.Name for f in tree]:
            body.Name = tree[-1].Name

    monkeypatch.setattr(tw.g, "feature_by_name", lambda doc, name: next((f for f in tree if f.Name == name), None))
    monkeypatch.setattr(tw.g, "bodies", lambda doc, hidden=False: [body])
    monkeypatch.setattr(com.SolidWorks, "rebuild", rebuild)
    doc = Obj(FeatureManager=Obj(UpdateFeatureTree=lambda: None))
    for told in ({"feature_renamed": {"tube (1)": "tube (1) drawn 2"}}, {}):  # one end, and then the other
        tw._give_name(doc, row := {"member": "tube (1)", "renamed": body.Name})
        assert row == {"member": "tube (1)", **told}
        assert body.Name == "tube (1)" and [f.Name for f in tree] == ["tube (1) drawn 2", "tube (1) drawn", "SurfaceCut1"]
        body.Name = "SurfaceCut2"
    tw._give_name(doc, row := {"member": "tube (1) drawn", "renamed": "SurfaceCut2"})  # a drilled member, named after the user's cut: that is left alone
    assert row["renamed"] == body.Name == "SurfaceCut2" and tree[1].Name == "tube (1) drawn"


def _member(length: float, holes: tuple = ((1.0, 0.0, 0.0), (-1.0, 0.0, 0.0)), at: float = 0.0, line: list | None = None) -> Obj:
    """A square tube of 60 x 60 along x, made by a structural member feature on the line given as its direction (default x)."""
    body = _box((at, -30, -30), (at + length, 30, 30), holes=holes)
    segment = Obj(line=([0.0, 0.0, 0.0], line or [1.0, 0.0, 0.0]))
    data = Obj(GetPathSegmentAt=lambda b: segment if b is body else None, WeldmentProfilePath="square_tube_60x3.sldlfp", ConfigurationName="")
    body.Name, body.GetFeatures = f"stub {length:g}", lambda: [Obj(Name="Structural Member1", GetTypeName2=lambda: "WeldMemberFeat", GetDefinition=lambda: data)]
    return body


def test_members_shorter_than_they_are_wide(plain_objects, monkeypatch):
    """The longest edge of a stub runs across it: its ends were skipped, and its drilled walls taken for them."""
    monkeypatch.setattr(tw, "_line_ends", lambda seg: seg.line)
    lengths: dict[str, tuple[float, float]] = {}
    monkeypatch.setattr(tw, "_member_lengths", lambda doc: lengths)
    ends, walls = ((1.0, 0.0, 0.0), (-1.0, 0.0, 0.0)), ((0.0, 1.0, 0.0), (0.0, -1.0, 0.0))
    for known in (False, True):  # by the line it was drawn on, and by the length in the cut list
        for length in (200, 61, 60, 59, 50):
            body = _member(length, holes=ends + walls)
            lengths.clear()
            if known:
                lengths[body.Name] = (float(length), 0.005)
            monkeypatch.setattr(tw.g, "bodies", lambda doc, hidden=False, body=body: [body])
            assert sorted(f.Normal for f in tw._open_ends(None)) == sorted(ends), (known, length)
    # turned a quarter by a later feature, the line no longer tells; the cut list does
    turned = _member(300, line=[0.0, 1.0, 0.0])
    assert [abs(c) for c in tw._member_axis(turned, 300.0, 0.005)] == [1, 0, 0]
    # a copy of a stub (a mirror or a pattern) has no line, but stands in the same cut list item
    copy = _member(50)
    copy.GetFeatures = lambda: []
    assert [abs(c) for c in tw._member_axis(copy, 50.0, 0.005)] == [1, 0, 0] and [abs(c) for c in tw._member_axis(copy)] == [0, 1, 0]
    # as wide as it is long to the precision of the text (2 3/8 in): both fit, and the line decides
    assert [abs(c) for c in tw._member_axis(_member(59.5), 60.325, 1.6)] == [1, 0, 0]
    assert tw._measure_member(_member(50)) == {"length_mm": 50.0, "angle1_deg": 0.0, "angle2_deg": 0.0}  # a cut list without a LENGTH known here


def test_end_trim_of_a_stub(plain_objects, monkeypatch):
    """Its side walls were taken for its ends: one that ran past the post's face was to be moved 160 mm sideways, or refused."""
    monkeypatch.setattr(tw, "_line_ends", lambda seg: seg.line)
    monkeypatch.setattr(tw, "_member_lengths", lambda doc: {})
    monkeypatch.setattr(tw, "_all_or_nothing", lambda doc: contextlib.nullcontext())
    monkeypatch.setattr(tw, "_cut_list", lambda doc: [])
    monkeypatch.setattr(com.SolidWorks, "rebuild", lambda self, doc: None)
    monkeypatch.setattr(SW, "_C", Obj(swMoveFaceTypeOffset=0, swEndCondBlind=0))
    stub, post = _member(50, at=80), _box((100, -100, -20), (140, 100, 20))
    post.Name = "post"
    parts = {"body:stub": stub, "body:post": post}
    monkeypatch.setattr(tw.g, "resolve", lambda doc, ref: g.Ref(parts[ref], "body", ref))
    picked, moves = [], []
    monkeypatch.setattr(g.Ref, "select", lambda self, doc, append=True, mark=0: picked.append(self.obj.Normal))
    doc = Obj(ClearSelection2=lambda all_: None, FeatureManager=Obj(InsertMoveFace3=lambda *a: moves.append(a) or Obj()))
    # it runs 30 mm past the post's near face, x = 100
    assert tw._end_trim(doc, ["stub"], ["post"])["members"] == [{"member": "stub", "moved_mm": -30.0}]
    assert picked == [(1.0, 0.0, 0.0)] and moves[0][1] is True and moves[0][3] == pytest.approx(0.03)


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
    class Mass:  # IMassProperty2: hidden bodies weigh nothing until they are to be included, and Recalculate says whether it could
        SelectedItems: list = []
        IncludeHiddenBodiesOrComponents = False
        Recalculate = lambda self: self.IncludeHiddenBodiesOrComponents  # noqa: E731
        Mass = property(lambda self: sum(b.volume for b in self.SelectedItems) * 2700)

    doc = Obj(ForceRebuild3=lambda top: True, ClearSelection2=lambda all_: cleared.append(1), cleared=(cleared := []), GetUserUnit=lambda kind: units[kind], GetMaterialPropertyName2=lambda config: ("6061", "db"),
              Extension=Obj(CreateMassProperty2=Mass, CustomPropertyManager=lambda name: None), ConfigurationManager=Obj(ActiveConfiguration=Obj(Name="Default")), GetType=lambda: 1)
    monkeypatch.setattr(tools_inspect, "_dispatch_array", list)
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
    assert cut_list_part[0].cleared  # weighing leaves the body selected, and later volumes would cover only that


def test_volume_covers_the_part_when_a_body_is_selected(plain_objects, monkeypatch):
    monkeypatch.setattr(SW, "_C", Obj(swSelSOLIDBODIES=76))
    picked: list[int] = []
    part = Obj(SelectionManager=Obj(GetSelectedObjectCount2=lambda mark: len(picked), GetSelectedObjectType3=lambda i, mark: picked[i - 1]),
               ClearSelection2=lambda all_: picked.clear(), Extension=Obj(CreateMassProperty2=lambda: Obj(Volume=1e-6 if 76 in picked else 3e-6)))
    for kind, kept in ((76, False), (2, True)):  # a body; a face, which the tool that picked it still needs
        picked[:] = [kind]
        assert tools_features._volume(part) == 3000 and bool(picked) == kept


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
    assert "replaced" not in out and "marking" not in out
    (tmp_path / "other.csv").write_text("another job")
    (tmp_path / "other_saw_plan.csv").write_text("another job")
    assert tw.cut_list(save_as="other.csv")["replaced"] == ["other.csv"] and (tmp_path / "other_saw_plan.csv").read_text() == "another job"
    (tmp_path / "other_saw_plan.csv").chmod(0o444)
    try:  # one of the two cannot be written: neither is
        (tmp_path / "other.csv").write_text("kept")
        with pytest.raises(SwError, match="other_saw_plan.csv could not be written .*read-only or open in another program"):
            tw.cut_list(stock_length=500, save_as="other.csv")
        assert (tmp_path / "other.csv").read_text() == "kept"
    finally:
        (tmp_path / "other_saw_plan.csv").chmod(0o666)
    monkeypatch.setattr(registry, "APP", registry.App(Settings(workspace=tmp_path, audit_enabled=False, require_marking=True)))
    with pytest.raises(SwError, match="Export blocked: the document has no 'ExportControl'"):
        tw.cut_list(save_as="unmarked.csv")
    assert not (tmp_path / "unmarked.csv").exists() and tw.cut_list()["members"] == 2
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


# ------------------------------------------------------------------------------------------ a part with two sheet metal bodies


def _custom(kind: str = "k_factor", value: float = 0.5) -> Obj:
    return sm._give_bend_value(Obj(Type=0, KFactor=0.5, BendDeduction=0.0, BendAllowance=0.0), kind, value)


class _SheetData:
    """ISheetMetalFeatureData: changes count when ModifyDefinition takes them; the template refuses the switch."""

    def __init__(self, feature, t, r):
        self.feature, self.Thickness, self.BendRadius, self.KFactor, self.custom, self.switch = feature, t / 1000, r / 1000, 0.5, _custom(), False

    def GetCustomBendAllowance(self):
        return Obj(**vars(self.custom))

    def SetCustomBendAllowance(self, custom):
        self.custom = custom

    def GetOverrideDefaultParameter2(self, parameter):
        return (2, False) if self.feature.Name == "Sheet-Metal" else (0, self.switch and parameter == 1)

    def SetOverrideDefaultParameter2(self, parameter, on):
        assert parameter == 1 and self.feature.Name != "Sheet-Metal"
        self.switch = on
        return 0

    def AccessSelections(self, doc, component):
        return True


def _sheet_feature(name: str, t: float, r: float) -> Obj:
    f = Obj(Name=name, GetID=lambda: name, GetTypeName2=lambda: "SheetMetal", ModifyDefinition=lambda data, doc, component: True)
    data = _SheetData(f, t, r)
    f.GetDefinition = lambda: data
    return f


@pytest.fixture
def two_sheets(plain_objects, monkeypatch):
    """A part with a sheet of 1 mm, R1, along x = 0 and one of 3 mm, R3, along x = 100; edges and faces 'thin' and 'thick'."""
    monkeypatch.setattr(SW, "_C", Obj(swBendAllowanceKFactor=2, swBendAllowanceDirect=3, swBendAllowanceDeduction=4, swBendAllowanceBendTable=1,
                                      swSheetMetalOverrideDefaultParameters_BendAllowance=1, swHemPositionTypeInside=0, swHemTypeClosed=1,
                                      swFmBaseFlange=1, swEndCondBlind=0))
    part = Obj(features=[_sheet_feature("Sheet-Metal1", 1, 1), _sheet_feature("Sheet-Metal2", 3, 3)], passed=[], refs={}, SketchManager=Obj(ActiveSketch=None))
    template = _sheet_feature("Sheet-Metal", 1, 1)
    for name, sheet, x in (("thin", part.features[0], 0.0), ("thick", part.features[1], 0.1)):
        body = Obj(Name=name, GetFeatures=lambda sheet=sheet: [sheet])
        ends = Obj(StartPoint=(x, 0, 0, 0), EndPoint=(x, 0, 0.05, 0))
        part.refs[name] = g.Ref(Obj(GetBody=lambda body=body: body, GetCurve=lambda: Obj(IsLine=lambda: True), GetCurveParams3=lambda ends=ends: ends), "edge", name)
        part.refs[f"face at {name}"] = g.Ref(part.refs[name].obj, "face", name)
    part.ForceRebuild3 = lambda top: True
    part.ClearSelection2 = lambda all_: True
    part.FeatureManager = Obj(GetSheetMetalFolder=lambda: Obj(GetFeature=lambda: template), CreateCustomBendAllowance=_custom)
    part.template = template.GetDefinition()
    part.default = lambda kind, value: template.GetDefinition().SetCustomBendAllowance(_custom(kind, value))
    monkeypatch.setattr(com.SolidWorks, "active", lambda self, kind=None: part)
    monkeypatch.setattr(sm.g, "iter_features", lambda doc: iter(list(part.features)))
    monkeypatch.setattr(sm.g, "resolve", lambda doc, ref: part.refs[ref if "@" not in ref else "face at thin"])
    monkeypatch.setattr(g.Ref, "select", lambda self, doc, append=True, mark=0: None)
    monkeypatch.setattr(sm, "result", lambda doc, f, what, hint="": {"feature": "New", "volume_mm3": 1})
    monkeypatch.setattr(sm, "_volume", lambda doc: 0)
    monkeypatch.setattr(sm, "_body_faults", lambda doc: 0)
    monkeypatch.setattr(sm, "_last_feature", lambda doc: Obj(Name="Old"))
    monkeypatch.setattr(sm, "_edge_flange_feature", lambda doc, edges, spans, length, angle, position, radius, bend, *rest: part.passed.append(bend))
    return part


def test_flanges_take_the_sheet_they_are_on(two_sheets, monkeypatch):
    """A 3 mm body behind a 1 mm one was given the gauge, bend radius and limits of the first."""
    rows = [{"gauge": f"Gauge {n}", "thickness_mm": t, "bend_radii_mm": [t], "values": {"90": [v], "120": [2 * v]}} for n, t, v in ((18, 1.0, 1.75), (10, 3.0, 5.25))]
    monkeypatch.setattr(sm, "_gauge", lambda table: {"kind": "bend_deduction", "gauges": rows})
    out = sm.edge_flange(edges=["thick"], length=25, gauge_table="shop.xlsx")
    assert two_sheets.passed == [("bend_deduction", 5.25)] and out["gauge"] == "Gauge 10" and "note" not in out
    assert out["k_factor"] == pytest.approx((2 * 6 - 5.25 - math.pi / 2 * 3) / (math.pi / 2 * 3), abs=1e-4)  # 0.432
    assert "interpolated" in sm.edge_flange(edges=["thin"], length=25, angle=100, gauge_table="shop.xlsx")["note"]
    assert sm.edge_flange(edges=["thick"], length=25, bend_deduction=5.25)["k_factor"] == out["k_factor"]
    with pytest.raises(SwError, match="5.25 cannot belong to a 90 degree bend of radius 1 in 1 mm"):
        sm.edge_flange(edges=["thin"], length=25, bend_deduction=5.25)
    # both at once: a K-factor or the default fits any thickness, a table's value does not
    with pytest.raises(SwError, match="one call for each body"):
        sm.edge_flange(edges=["thin", "thick"], length=25, gauge_table="shop.xlsx")
    del two_sheets.passed[:]
    out = sm.edge_flange(edges=["thin", "thick"], length=25, k_factor=0.42)  # SolidWorks makes no edge flange on two bodies, so each gets one
    assert out["k_factor"] == 0.42 and two_sheets.passed == [("k_factor", 0.42)] * 2 and len(out["features"]) == 2
    monkeypatch.setattr(sm, "_gauge", lambda table: {"k_factor": 0.4, "gauges": [{k: v for k, v in r.items() if k != "values"} for r in rows]})
    out = sm.edge_flange(edges=["thin", "thick"], length=25, gauge_table="plain.xlsx")
    assert out["k_factor"] == 0.4 and out["gauge"] == "Gauge 18, Gauge 10"
    assert "k_factor" not in sm.edge_flange(edges=["thin", "thick"], length=25)
    # two 45 degree bends of the thin sheet step it by 3 (1 - cos 45) = 0.879 mm, not by the 2.636 mm of the thick one
    with pytest.raises(SwError, match="radius 1 in 1 mm sheet already step it by 0.879 mm"):
        sm.jog(line=[[0, 0, 0], [0, 0, 50]], fixed=[0, 0, 0], offset=0.5, angle=45)
    two_sheets.refs["thick"].obj.GetBody = lambda: Obj(Name="Imported1", GetFeatures=lambda: [])
    with pytest.raises(SwError, match="no sheet metal feature for Imported1"):
        sm.edge_flange(edges=["thick"], length=25)


def test_default_deduction_is_checked_for_every_bend(two_sheets, monkeypatch):
    """3.5 mm is right for 90 degrees in 2 mm sheet with R2; the bends that fall back on it can be others."""
    for sheet in two_sheets.features:
        sheet.GetDefinition().Thickness = sheet.GetDefinition().BendRadius = 0.002
    assert "k_factor" not in sm.edge_flange(edges=["thin"], length=25, angle=60)
    two_sheets.default("bend_deduction", 3.5)
    out = sm.edge_flange(edges=["thin"], length=25)
    assert out["bend_deduction"] == 3.5 and out["k_factor"] == pytest.approx(0.4324, abs=1e-4) and "warning" not in out and two_sheets.passed[-1] is None
    with pytest.raises(SwError, match=r"3.5 cannot belong to a 60 degree bend.*0.430 and 2.524 mm.*default.*for 90 degrees and radius 2 the default is K-factor 0.432"):
        sm.edge_flange(edges=["thin"], length=25, angle=60)
    out = sm.edge_flange(edges=["thin"], length=25, angle=75)  # possible, but no steel or aluminium bends like that
    assert out["k_factor"] == pytest.approx(0.008, abs=1e-3) and "0.3 to 0.5 is usual" in out["warning"]
    assert sm.edge_flange(edges=["thin"], length=25, angle=60, k_factor=0.432)["k_factor"] == 0.432
    monkeypatch.setattr(sm, "_select_sketch", lambda doc, sketch: "sketch:Sketch2")
    with pytest.raises(SwError, match="cannot belong to a 45 degree bend.*its own k_factor"):
        sm.sketched_bend(fixed=[0, 0, 0], angle=45)
    with pytest.raises(SwError, match="cannot belong to a 30 degree bend.*its own k_factor"):
        sm.jog(line=[[0, 0, 0], [0, 0, 50]], fixed=[0, 0, 0], offset=5)
    # a hem turns past the virtual sharps from which a deduction counts, so it is made and the blank is doubted
    got = []
    two_sheets.FeatureManager.InsertSheetMetalHem2 = lambda *a: got.append(a[8]) or Obj()
    assert "give k_factor" in sm.hem(edges=["thin"])["warning"] and got[-1] is None
    out = sm.hem(edges=["thin"], k_factor=0.42)
    assert out["k_factor"] == 0.42 and "warning" not in out and (got[-1].Type, got[-1].KFactor) == (2, 0.42)


def test_second_sheet_keeps_its_bend_value_to_itself(two_sheets, monkeypatch):
    """The part's default is what the bends of every body fall back on, so another base flange must not change it."""
    thin, thick = two_sheets.features
    two_sheets.features[:] = [thin]
    two_sheets.default("bend_deduction", 1.75)
    monkeypatch.setattr(sm, "_select_sketch", lambda doc, sketch: "sketch:Sketch2")
    monkeypatch.setattr(sm.g, "feature_by_name", lambda doc, name: None)
    monkeypatch.setattr(sm, "_section_bends", lambda doc, f: iter([]))
    monkeypatch.setattr(sm, "_take_back", lambda doc, before: [])
    two_sheets.FeatureManager.CreateDefinition = lambda kind: Obj()

    def create(data):
        assert data.OverrideDefaultSheetMetalParameters
        two_sheets.features[:] = [thin, thick]
        return Obj(GetFaces=lambda: [two_sheets.refs["thick"].obj])

    two_sheets.FeatureManager.CreateFeature = create
    assert sm.sheet_metal_base(thickness=3, bend_radius=3)["bend_deduction"] == 1.75 and not thick.GetDefinition().switch  # as the part
    two_sheets.features[:] = [thin]
    out = sm.sheet_metal_base(thickness=3, bend_radius=3, bend_deduction=5.25)
    assert out["bend_deduction"] == 5.25 and out["k_factor"] is None
    assert sm._default_bends(two_sheets, thick) == ("bend_deduction", 5.25)
    assert sm._default_bends(two_sheets, thin) == sm._default_bends(two_sheets, None) == ("bend_deduction", 1.75)
    # a base after the only sheet was deleted: SolidWorks gives it the bend radius that the part's folder still has, unless it is told not to
    def again(data):
        two_sheets.features[:] = [_sheet_feature("Sheet-Metal3", 1000 * data.Thickness, 1000 * (data.BendRadius if getattr(data, "OverrideDefaultSheetMetalParameters", False) else two_sheets.template.BendRadius))]
        two_sheets.refs["thin"].obj.GetBody = lambda: Obj(Name="thin", GetFeatures=lambda: two_sheets.features)
        return Obj(GetFaces=lambda: [two_sheets.refs["thin"].obj])

    two_sheets.FeatureManager.CreateFeature = again
    two_sheets.features[:] = []
    assert sm.sheet_metal_base(thickness=1.6, bend_radius=3)["bend_radius"] == 3 == sm._sheet_size(two_sheets.features[0])[1]
    two_sheets.features[:] = []
    two_sheets.FeatureManager.CreateFeature = lambda data: again(Obj(Thickness=data.Thickness))
    with pytest.raises(SwError, match="1.6 mm thick with a bend radius of 1 mm, not 1.6 and 3.*Start a new part"):
        sm.sheet_metal_base(thickness=1.6, bend_radius=3)
    two_sheets.FeatureManager.CreateFeature = create
    # a release that does not take the switch: refused, naming both values
    thick.GetDefinition().switch, thick.GetDefinition().SetOverrideDefaultParameter2 = False, lambda parameter, on: 1
    two_sheets.features[:] = [thin]
    with pytest.raises(SwError, match="kept bend deduction 1.75 instead of K-factor 0.42"):
        sm.sheet_metal_base(thickness=3, bend_radius=3, k_factor=0.42)


def test_bend_schedule_of_hems_and_bends_without_data(plain_objects, monkeypatch):
    monkeypatch.setattr(SW, "_C", Obj(swBendAllowanceKFactor=2, swBendAllowanceDirect=3, swBendAllowanceDeduction=4, swBendDirection_UP=1, swBendDirection_DOWN=2))
    monkeypatch.setattr(com.SolidWorks, "try_cast", lambda self, obj, iface: obj)

    def bend(name: str, order: int, angle: float, kind: str, value: float) -> Obj:
        data = Obj(BendAngle=math.radians(angle), BendRadius=0.002, BendOrder=order, BendDirection=1, FlatPatternSketchSegments2=None,
                   KFactor=0.5, GetCustomBendAllowance=lambda: _custom(kind, value))
        return Obj(Name=f"Flat-<{name}>1", GetParents=lambda: [Obj(GetDefinition=lambda: data)])

    lost = Obj(Name="Flat-<Hem2>1", GetParents=lambda: [Obj(GetDefinition=lambda: None)])
    rows = sm._bend_schedule([lost, bend("Hem1", 3, 180, "bend_deduction", 3.5), bend("Edge", 1, 90, "bend_deduction", 3.5), bend("Lip", 2, 180, "k_factor", 0.42),
                              bend("Low", 4, 60, "bend_deduction", 3.5)], 2.0)
    assert [r["name"] for r in rows] == ["Edge", "Lip", "Hem1", "Low", "Hem2"]
    assert (rows[0]["k_factor"], rows[0]["bend_allowance"], rows[0]["bend_deduction"]) == (0.4324, 4.5, 3.5) and "note" not in rows[0]
    assert rows[1]["bend_allowance"] == pytest.approx(math.pi * 2.84, abs=1e-4) and "bend_deduction" not in rows[1]  # 8.922
    assert rows[2]["bend_deduction"] == 3.5 and "k_factor" not in rows[2] and "bend_allowance" not in rows[2] and "k_factor" in rows[2]["note"]
    assert "No real bend" in rows[3]["note"] and rows[4]["order"] is None and "no data" in rows[4]["note"]


def test_blank_replaces_an_older_file_only_when_it_is_complete(plain_objects, monkeypatch, tmp_path: Path):
    """The older file used to be deleted before SolidWorks had written the new one."""
    fails = []

    def export(path, *rest):
        if fails and fails[0] in Path(path).name:
            return False
        Path(path).write_text("new")
        return True

    doc = Obj(ExportToDWG2=export, GetPathName=lambda: "x.sldprt", ClearSelection2=lambda all_: None)
    monkeypatch.setattr(com.SolidWorks, "part", lambda self, d: d)
    monkeypatch.setattr(SW, "_C", Obj(swExportToDWG_ExportSheetMetal=1))
    fp, p = Obj(Select2=lambda append, mark: True), tmp_path / "blank.dxf"
    assert sm._write_blanks(doc, p, [("", fp)], False) == [{"file": str(p), "bytes": 3}]
    p.write_text("older")
    assert sm._write_blanks(doc, p, [("", fp)], False) == [{"file": str(p), "bytes": 3, "replaced": True}] and p.read_text() == "new"
    p.write_text("older")
    fails.append("blank")
    with pytest.raises(SwError, match="blank.dxf. The older file is unchanged"):
        sm._write_blanks(doc, p, [("", fp)], False)
    assert p.read_text() == "older" and list(tmp_path.iterdir()) == [p]
    # several bodies: none is replaced when one cannot be written; names that come out alike stay apart
    fails[0] = "_B"
    (tmp_path / "blank_A_1.dxf").write_text("older")
    with pytest.raises(SwError, match="blank_B.dxf"):
        sm._write_blanks(doc, p, [("A/1", fp), ("B", fp)], True)
    assert (tmp_path / "blank_A_1.dxf").read_text() == "older" and len(list(tmp_path.iterdir())) == 2
    fails.clear()
    names = [Path(f["file"]).name for f in sm._write_blanks(doc, p, [("A/1", fp), ("B", fp), ("A 1", fp)], True)]
    assert names == ["blank_A_1.dxf", "blank_B.dxf", "blank_A_1_3.dxf"]
    with open(p) as held:  # as in a program that shows it
        assert held and pytest.raises(SwError, sm._write_blanks, doc, p, [("", fp)], False).match("could not be replaced.*close it in the program")
    assert p.read_text() == "older" and len(list(tmp_path.iterdir())) == 4


def _dxf(*entities: list) -> bytes:
    """A DXF file the way SolidWorks writes it, with these things in it, each with a handle of its own."""
    body = [x for k, e in enumerate(entities) for x in [("0", e[0]), ("5", f"{100 + k + len(entities) * 16:X}"), ("330", "1F"), ("8", "0"), *e[1:]]]
    codes = [("0", "SECTION"), ("2", "HEADER"), ("0", "ENDSEC"), ("0", "SECTION"), ("2", "ENTITIES"), *body, ("0", "ENDSEC"), ("0", "EOF")]
    return "".join(f"{a:>3}\r\n{b}\r\n" for a, b in codes).encode()


def _drawn(kind: str, ax: float, ay: float, bx: float, by: float) -> list:
    return ["LINE", ("6", kind), ("62", "7"), ("10", f"{ax}"), ("20", f"{ay}"), ("11", f"{bx}"), ("21", f"{by}")]


def test_of_all_sketches_only_the_creases_are_in_the_blank(monkeypatch, tmp_path: Path):
    """With the lines of cross breaks SolidWorks writes every sketch that no feature uses, hidden ones as well."""
    outline = [_drawn("Continuous", *p) for p in ((0, 0, 100, 0), (100, 0, 100, 60), (100, 60, 0, 60), (0, 60, 0, 0))]
    creases = [_drawn("CENTERX2", 0, 0, 100, 60), _drawn("CENTERX2", 100, 0, 0, 60)]
    layout = [["CIRCLE", ("6", "Continuous"), ("40", "3.0")], _drawn("Continuous", 0, 0, 100, 60), _drawn("CENTERX2", 0, 30, 100, 30),
              ["POLYLINE", ("66", "1"), ("0", "VERTEX"), ("10", "1.0"), ("0", "VERTEX"), ("10", "1.0"), ("0", "SEQEND")]]
    whole = [layout[0], outline[0], creases[0], *layout[1:3], *outline[1:], layout[3], creases[1]]

    def export(path, model, action, one, align, x, y, opts, views):
        Path(path).write_bytes(_dxf(*(whole if opts & 8 else outline)))
        return True

    doc = Obj(ExportToDWG2=export, GetPathName=lambda: "x.sldprt", ClearSelection2=lambda all_: None)
    monkeypatch.setattr(com.SolidWorks, "part", lambda self, d: d)
    monkeypatch.setattr(SW, "_C", Obj(swExportToDWG_ExportSheetMetal=1))
    p, lengths = tmp_path / "panel.dxf", [116.619, 116.619]
    write = lambda q=p, lengths=lengths: sm._write_blanks(doc, q, [("", None)], False, {"": lengths})[0]
    entities = lambda data: [e for _, _, e in sm._dxf_entities(data.split(b"\n"))]
    assert "note" not in write() and entities(p.read_bytes()) == entities(_dxf(outline[0], creases[0], *outline[1:], creases[1])) and p.read_bytes().endswith(b"  0\r\nEOF\r\n")
    assert write(lengths=[116.619, 116.619, 50.0])["note"] == "1 of the 3 lines of its cross breaks are not in the file."
    write(lengths=[])
    assert entities(p.read_bytes()) == entities(_dxf(*outline))
    with pytest.raises(SwError, match="writes the sketches of the part, which would be cut out with the blank. Export to .dxf"):
        write(tmp_path / "panel.dwg")
    whole = [*outline, *creases]
    assert write(tmp_path / "panel.dwg")["bytes"] == len(_dxf(*whole)) and sorted(f.name for f in tmp_path.iterdir()) == ["panel.dwg", "panel.dxf"]
    whole = [*outline[1:], *creases]
    with pytest.raises(SwError, match="wrote the blank in two ways"):
        write()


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
    with pytest.raises(guard.Refused, match="tried to connect"):  # it goes on to make the profile
        tw._profile_file("angle", [50, 50, 5])
    assert all(f.exists() for f in own) and not old.exists()  # a generated one without the current stamp is made again


@pytest.mark.parametrize("active, named, given", [("60x30", None, ["60x30", ""]), ("60x30", "50x25", ["50x25"])])
def test_a_member_keeps_the_size_that_was_taken_for_it(monkeypatch, plain_objects, tmp_path: Path, active, named, given):
    """Without it, the cut list calls a member that a cut puts into an item of its own just 'bar', whatever its size. One that SolidWorks refuses is left to it."""
    (tmp_path / "bar.sldlfp").write_text("")
    line, seen = Obj(ConstructionGeometry=False, GetType=lambda: 0), []
    fm = Obj(CreateStructuralMemberGroup=lambda: Obj(_oleobj_=None), InsertStructuralWeldment5=lambda *a: seen.append(a[4]))
    part = Obj(FeatureManager=fm, SketchManager=Obj(ActiveSketch=None), ClearSelection2=lambda all_: None)
    monkeypatch.setattr(SW, "_C", Obj(swSketchARC=1, swSolidworksWeldmentEndCondition_MiterEndCondition=1, **{v: 1 for v in tw._CORNERS.values()}))
    monkeypatch.setattr(com.SolidWorks, "active", lambda self, kind=None: part)
    monkeypatch.setattr(com.SolidWorks, "app", Obj(GetConfigurationNames=lambda p: ["Default", "50x25", "60x30"], GetActiveConfigurationName=lambda p: active))
    monkeypatch.setattr(tw.g, "feature_by_name", lambda doc, name: Obj(GetTypeName2=lambda: "ProfileFeature", GetSpecificFeature2=lambda: Obj(GetSketchSegments=lambda: [line])))
    monkeypatch.setattr(tw.g, "iter_features", lambda doc: [Obj(Name="Weldment", GetID=lambda: 1, GetTypeName2=lambda: "Weldment")])
    for name, new in {"_sketch_ref": lambda *_: "Sketch1", "_segment_ends": lambda s: ((0, 0, 0), (1, 0, 0)), "_dispatch_array": lambda x: x, "app": lambda: Obj(path=lambda p, **_: tmp_path / p)}.items():
        monkeypatch.setattr(tw, name, new)
    monkeypatch.setattr(tw.g, "bodies", lambda doc, hidden=False: [])
    with pytest.raises(SwError, match="could not create the structural member"):
        tw.structural_member(profile="bar.sldlfp", profile_config=named)
    assert seen == given


# ------------------------------------------------------------------------------------------ folding and unfolding one of several sheets


@pytest.fixture
def open_pair(monkeypatch, plain_objects):
    """A part with two unfolded sheets, of two bends and of one. A body has the name of its last feature, as in SolidWorks."""
    tree = [("Sheet-Metal1", "SheetMetal"), ("Edge-Flange1", "EdgeFlange", ["EdgeBend1", "EdgeBend2"]), ("Sheet-Metal2", "SheetMetal"), ("Edge-Flange2", "EdgeFlange", ["EdgeBend3"]),
            ("Unfold1", "UnFold", ["EdgeBend1", "EdgeBend2"]), ("Unfold2", "UnFold", ["EdgeBend3"]), ("Cut-Extrude1", "ICE"), ("Flat-Pattern1", "FlatPattern"), ("Flat-Pattern2", "FlatPattern")]
    of = [["Sheet-Metal1", "Edge-Flange1", "Unfold1", "Cut-Extrude1", "Flat-Pattern1"], ["Sheet-Metal2", "Edge-Flange2", "Unfold2", "Flat-Pattern2"]]
    shown = set()
    monkeypatch.setattr(SW, "_C", Obj(swThisConfiguration=1))

    def sheet(own):
        return Obj(Name=[n for n in own if not n.startswith("Flat")][-1], IsSheetMetal=lambda: True, GetFeatures=lambda: [Obj(Name=n, GetTypeName2=lambda k=k: k) for n, k, *_ in tree if n in own])

    def turn(doc, what, face, names):
        kind = {"Unfold": "UnFold", "Fold": "Fold"}[what]
        name = f"{what}{1 + sum(f[1] == kind for f in tree)}"
        tree.insert(-2, (name, kind, names))
        own = next(o for o in of if any(set(names) <= set(rest[0]) for n, _, *rest in tree if n in o and rest))
        own.insert(-1, name)
        return Obj(Name=name), [[0, 0, 0], [1, 1, 1]], name

    data = Obj(AccessSelections=lambda *_: True, ReleaseSelectionAccess=lambda: None, FixedFace=Obj(Normal=[0, 1, 0]), Bends=[])
    part = Obj(FirstFeature=lambda: _tree(*tree).FirstFeature(), GetType=lambda: 1, SketchManager=Obj(ActiveSketch=None), GetPathName=lambda: "two.sldprt", tree=tree, shown=shown, steps=[])
    part.Extension = Obj(StartRecordingUndoObject=lambda: part.steps.append("start"), FinishRecordingUndoObject2=lambda *a: part.steps.append(a))
    monkeypatch.setattr(com.SolidWorks, "active", lambda self, kind=None: part)
    monkeypatch.setattr(sm.g, "bodies", lambda doc, hidden=False: [sheet(o) for o in of])
    monkeypatch.setattr(sm.g, "feature_by_name", lambda doc, name: Obj(Name=name, GetDefinition=lambda: data))
    monkeypatch.setattr(sm.g, "resolve", lambda doc, ref: Obj(kind="face", obj=Obj(GetBody=lambda: sheet(of[int(ref[-1])]))))
    for name, new in {"_turn_bends": turn, "_plane_through": lambda *_: None, "_face_point": lambda face: [0, 0, 0], "_fixed_face": lambda body: None, "_is_plane": lambda face: True,
                      "result": lambda doc, f, what: {"feature": f.Name}, "_body_faults": lambda doc: 0, "_blank": lambda *_: {"flat_size_mm": [100, 60]}, "checked_marking": lambda doc: "",
                      "_is_flat": lambda f, *_: f.GetTypeName2() != "FlatPattern" or f.Name in shown, "app": lambda: Obj(path=lambda p, suffixes: Path(p)),
                      "_set_flat": lambda doc, f, flat: (shown.add if flat else shown.discard)(f.Name)}.items():
        monkeypatch.setattr(sm, name, new)
    return part


def test_a_fold_closes_the_body_that_was_asked_for(open_pair, monkeypatch):
    was = list(open_pair.tree)
    with pytest.raises(SwError, match="'body:Tary' is not a sheet metal body of this part. Those are: Cut-Extrude1, Unfold2"):
        sm.flat_pattern(action="fold", body="body:Tary")
    assert open_pair.tree == was  # looked at before anything is folded
    made = sm.flat_pattern(action="fold", body="body:Cut-Extrude1")  # the fold gives it another name
    assert made["feature"] == made["body"] == "Fold1" and made["folded"] == ["EdgeBend1", "EdgeBend2"] and made["flat_size_mm"] == [100, 60]
    assert made["unfolded"] == ["EdgeBend3"] and "Unfold2 opened EdgeBend3" in made["warning"]  # the other sheet is as it was
    again = sm.flat_pattern(action="fold", body="Fold1")
    assert "folded" not in again and again["body"] == "Fold1" and len(open_pair.tree) == len(was) + 1
    rest = sm.flat_pattern(action="fold")
    assert rest["feature"] == "Fold2" and rest["folded"] == ["EdgeBend3"] and [b["body"] for b in rest["bodies"]] == ["Fold1", "Fold2"] and "unfolded" not in rest


def test_what_a_failed_call_leaves_flat_or_folded(open_pair, monkeypatch):
    def locked(*_, **__):
        raise SwError("two.dxf could not be replaced.")

    monkeypatch.setattr(sm, "_write_blanks", locked)
    with pytest.raises(SwError, match=r"two.dxf could not be replaced. The part was folded before that and stays so \(Fold1, Fold2\): call flat_pattern again for the rest"):
        sm.flat_pattern(action="fold", export="two.dxf")
    assert sm._unfolded(open_pair) == {} and not open_pair.shown
    with pytest.raises(SwError, match="could not be replaced.$"):
        sm.flat_pattern(action="flatten", body="body:Fold1", export="two.dxf")
    assert not open_pair.shown  # formed, as before the call
    monkeypatch.setattr(sm, "_write_blanks", lambda *_, **__: [{"file": "two.dxf"}])
    assert sm.flat_pattern(action="flatten", body="body:Fold1", export="two.dxf")["state"] == "flat" and open_pair.shown == {"Flat-Pattern2"}  # the last unfold is closed first


def test_unfold_goes_by_the_body_that_is_named(open_pair, monkeypatch):
    sm.flat_pattern(action="fold")
    was = list(open_pair.tree)
    for given, says in (({"body": "body:Nope"}, "'body:Nope' is not a visible sheet metal body of this part. Those are: Fold2, Fold1"),
                        ({"body": "body:Fold1", "fixed": "face:0"}, "face:0 is a face of Fold2, not of body:Fold1")):
        with pytest.raises(SwError, match=says):
            sm.flat_pattern(action="unfold", **given)
    assert open_pair.tree == was
    made = sm.flat_pattern(action="unfold", body="body:Fold1", fixed="face:1")
    assert made["unfolded"] == ["EdgeBend3"] and made["body"] == made["feature"] == "Unfold3"
    one = sm.g.bodies(None)[:1]  # with a single sheet the name was not looked at
    monkeypatch.setattr(sm.g, "bodies", lambda doc, hidden=False: one)
    with pytest.raises(SwError, match="'body:Nope' is not a visible sheet metal body"):
        sm.flat_pattern(action="unfold", body="body:Nope")


def test_cross_breaks_belong_to_the_body_they_are_on(open_pair, monkeypatch):
    sm.flat_pattern(action="fold")
    crease = Obj(Name="Cross Break1", GetTypeName2=lambda: "CrossBreak", IsSuppressed=lambda: False,
                 GetDefinition=lambda: Obj(Face=Obj(GetBody=lambda: Obj(Name="Fold1")), BreakAngle=math.radians(3), BreakRadius=0.002, ReverseDirection=False))
    tree, wrote = sm.g.iter_features, []
    monkeypatch.setattr(sm.g, "iter_features", lambda doc: [*tree(doc), crease])
    monkeypatch.setattr(sm, "_crease_lines", lambda feat: [[[0, 0, 0], [100, 60, 0]]] * 2)
    monkeypatch.setattr(SW, "_C", Obj(swThisConfiguration=1, swLengthUnit=0))
    open_pair.GetUserUnit = lambda kind: Obj(GetConversionFactor=lambda: 1000 / 25.4)  # a part in inches, and so is its file
    monkeypatch.setattr(sm, "_write_blanks", lambda doc, p, blanks, select, creases: wrote.append(creases) or [{"file": p.name}] * len(blanks))
    out = sm.flat_pattern(body="Fold1", bend_schedule=True, export="one.dxf")
    assert out["cross_breaks"] == [{"name": "Cross Break1", "angle": 3.0, "radius": 2.0, "direction": "down"}] and wrote[-1] == {"Fold1": [pytest.approx(116.619 / 25.4, abs=1e-4)] * 2}
    assert "cross_breaks" not in sm.flat_pattern(body="Fold2", bend_schedule=True, export="two.dxf") and not any(wrote[-1].values())
    both = sm.flat_pattern(bend_schedule=True, export="both.dxf")
    assert ["cross_breaks" in b for b in both["bodies"]] == [False, True] and "cross_breaks" not in both and [len(v) for v in wrote[-1].values()] == [0, 2]


def test_measuring_a_blank_stays_out_of_the_undo_list(open_pair):
    sm.flat_pattern(action="fold")
    open_pair.steps.clear()
    sm.flat_pattern()
    assert open_pair.steps == ["start", ("Measure the blank", True)]
    sm.flat_pattern(action="flatten", body="Fold1")  # what was asked for can be undone
    with pytest.raises(SwError, match="'Nope' is not a sheet metal body"):
        sm.flat_pattern(body="Nope")
    assert len(open_pair.steps) == 4


def test_an_unfolded_sheet_is_not_measured(open_pair, monkeypatch):
    monkeypatch.setattr(tools_dfm, "_is_flat", lambda f: False)
    with pytest.raises(SwError, match="Unfold1, Unfold2 opened EdgeBend1, EdgeBend2, EdgeBend3.*cannot be measured"):
        tools_dfm._check_sheet(open_pair, sm.g.bodies(None), {}, None, None, None)


# ------------------------------------------------------------------------------------------ the side of a lofted bend


def _ring(r: float, ccw: bool = True, start: float = -89.0, sweep: float = 358.0) -> list[tuple]:
    """An open circle as a piece of a sketch: (from, to, centre, rotation), mm."""
    a, b = ([r * math.cos(math.radians(x)), r * math.sin(math.radians(x))] for x in (start, start + sweep))
    return [(a, b, (0, 0), 1) if ccw else (b, a, (0, 0), -1)]


@pytest.fixture
def loft(monkeypatch, plain_objects):
    """lofted_bend between two outlines 80 mm apart, whose wall SolidWorks puts past(outside, direction) mm outside the profiles there. As measured, direction
    type 0 is the inside of a formed one and the outside of a bent one, whichever way the profiles were drawn; `outer` says it otherwise (None: that type
    builds nothing). Returns the result and on which side the wall was in each attempt."""

    def make(one, two, past, reach, outer=None, corners=True, **given):
        side: list[bool] = []
        height = {"Sketch1": 0.0, "Sketch2": 0.08}
        outer = outer or ((True, False) if given.get("method") == "bent" else (False, True))

        def pieces(doc, name, whole=False):
            z = height[name.removeprefix("sketch:")]
            m = lambda p: [p[0] / 1000, p[1] / 1000, z]  # noqa: E731
            out = []
            for a, b, *c in one if z == 0 else two:
                arc = {"GetCenterPoint2": lambda c=c: Obj(X=c[0][0] / 1000, Y=c[0][1] / 1000, Z=0.0), "GetRotationDir": lambda c=c: c[1]} if c else {}
                out.append((Obj(GetType=lambda c=c: int(bool(c)), **arc), [(None, m(a)), (None, m(b))]))
            return out

        def extreme(*d):
            far = (reach(d) + past(side[-1], d)) / 1000
            return (True, *[far * x for x in d])

        def vertices():  # at the seam: a corner on the end of the profile, and the one through the sheet from it, along its leaning first facet
            out = []
            for z, line in ((0.0, one), (0.08, two)):
                p = [line[0][0][0] / 1000, line[0][0][1] / 1000, z]
                n = [1.5e-3 * x * (1 if side[-1] else -1) for x in (0.6 * p[1] / 0.05, -0.8, 0.0)] if line[0][0][1] < 0 else [0.0, 0.0, 1.5e-3]
                k = 1.5e-3 / math.hypot(*n)
                out += [p, [a + k * b for a, b in zip(p, n)]] if corners else []
            return [Obj(GetPoint=lambda p=p: p) for p in out]

        # the wall is a new body, and of a rolled cone SolidWorks gives the feature no faces
        body = Obj(Name="Lofted Bend1", GetExtremePoint=extreme, GetVertices=vertices, GetMassProperties=lambda density: [0.0, 0.0, 0.0, 3e-5])
        made = Obj(GetFaces=lambda: None, GetTypeName2=lambda: "ProfileFeature")
        part = Obj(SketchManager=Obj(ActiveSketch=None), ClearSelection2=lambda all_: None,
                   FeatureManager=Obj(InsertSheetMetalLoftedBend2=lambda way, *_: side.append(outer[way]) or (made if outer[way] is not None else None)))
        monkeypatch.setattr(SW, "_C", Obj(swSketchLINE=0, swSketchARC=1, swBendsPerTransitionSegment=1))
        monkeypatch.setattr(com.SolidWorks, "active", lambda self, kind=None: part)
        monkeypatch.setattr(sm.g, "feature_by_name", lambda doc, name: Obj(GetTypeName2=lambda: "ProfileFeature", GetSpecificFeature2=lambda: name) if name in height else made)
        for name, new in {"iter_features": lambda doc: [], "bodies": lambda doc, hidden=False: [body] if side else [], "select": lambda *_, **__: []}.items():
            monkeypatch.setattr(sm.g, name, new)

        def result(doc, feat, what, hint=""):
            if feat is None:
                raise SwError(f"SolidWorks could not create the {what}. {hint}")
            return {"feature": "Lofted Bend1", "type": "LoftedBend"}

        for name, new in {"SketchFrame": lambda name: Obj(to_model=lambda p: [p[0], p[1], p[2] + height[name]]), "_curve_pieces": pieces, "_take_back": lambda doc, before: [],
                          "result": result, "_sheet_of": lambda doc, body: None, "_sheet_size": lambda sheet: (1.5, 2.0),
                          "_body_faults": lambda doc: 0, "_flat_of": lambda f: {"flat_size_mm": [200, 100], "bends": 3}, "_volume": lambda doc: 1.0}.items():
            monkeypatch.setattr(sm, name, new)
        return sm.lofted_bend(profiles=["Sketch1", "Sketch2"], thickness=1.5, **given), side

    return make


LEAN = 80 / math.hypot(80, 20)  # a wall from radius 50 to 30, 80 high: how much of its thickness lies outward


@pytest.mark.parametrize("ccw", [True, False])
@pytest.mark.parametrize("outside", [True, False])
def test_thickness_on_the_side_that_was_asked_for(loft, ccw, outside):
    """One build is enough whichever way the outline was drawn, and where the wall is gets measured."""
    cone, said = (_ring(50, ccw), _ring(30, ccw)), "outside" if outside else "inside"
    made, sides = loft(*cone, lambda out, d: 1.5 * LEAN if out else 0.0, lambda d: 50.0, outside=outside)
    assert sides == [outside] and made["thickness_side"] == said
    # bends cut the corners of the rings by more than the sheet is thick, so the side is looked up at the seam
    made, sides = loft(*cone, lambda out, d: (1.5 - 2 if out else -3.5) * LEAN, lambda d: 50.0, outside=outside, method="bent", bend_radius=2)
    assert sides == [outside] and made["thickness_side"] == said
    # an L with a rounded corner, its facet on the line; and should SolidWorks take the types the other way round, it is built again
    ell = [((0, 0), (30, 0)), ((30, 0), (40, 10), (30, 10), 1), ((40, 10), (40, 50))]
    ell = ell if ccw else [(b, a, *([c[0], -1] if c else [])) for a, b, *c in ell]
    for outer in (None, (False, True)):
        made, sides = loft(ell, ell, lambda out, d: 1.5 if out else 0.0, lambda d: max(40 * d[0], 0) + max(50 * d[1], 0), outer, outside=outside, method="bent", bend_radius=2)
        assert sides[-1] is outside and len(sides) == (1 if outer is None else 2) and made["thickness_side"] == said


def test_thickness_that_stays_on_one_side_or_has_no_outside(loft):
    cone = _ring(50), _ring(30)
    past = lambda out, d: 1.5 * LEAN if out else 0.0  # noqa: E731
    with pytest.raises(SwError, match="same side of these profiles.*Draw both 1.5 mm larger all round and pass outside=false"):
        loft(*cone, past, lambda d: 50.0, (False, False))
    with pytest.raises(SwError, match="could not create the lofted bend.*on the other side"):
        loft(*cone, past, lambda d: 50.0, (None, False))
    # bent rings with the thickness inside are what SolidWorks refuses first: one attempt, and what to change
    with pytest.raises(SwError, match="thickness inside the profiles need larger arcs.*outside=true"):
        loft(*cone, past, lambda d: 50.0, (True, None), outside=False, method="bent", bend_radius=2)
    # a straight wall, an arch over a trough, and a wall without a corner at the seam: nothing to go by, and the result says so
    flat = [((0, 0), (40, 0))]
    arch, trough = _ring(50, start=30, sweep=120), _ring(50, start=210, sweep=120)
    for one, two, how in ((flat, flat, {}), (arch, trough, {}), (*cone, {"corners": False, "method": "bent", "bend_radius": 2})):
        made, sides = loft(one, two, lambda out, d: 1.5 if (d[1] > 0) == out else 0.0, lambda d: 50.0, **how)
        assert len(sides) == 1 and "thickness_side" not in made and "no outside in common" in made["note"] and ("first piece" in made["note"]) == (not how)


# ------------------------------------------------------------------------------------------ cope templates


@pytest.mark.parametrize("off", [0.0, 1e-12, 1e-9, 5e-8, 1e-7])
def test_template_of_tubes_of_one_diameter(off):
    """40 on 40: the lines at the sides only touch the other tube, and rounding decides whether they meet it."""
    down = [0.0, -1.0, 0.0]
    assert tw._shaped_end("Post", down, [0, 0, off], AREA, _annulus((0, 0, off * 1000), down, 20, 18), MAIN, 0.0).move is None
    back = [y for _, y in tw._cope_template(0.020, down, [0.0, 0.0, off], MAIN)[0]]
    assert [back[k] for k in (0, 18, 36, 54)] == pytest.approx([20, 0, 20, 0], abs=0.1)  # half its width, to the axis of the other
    for r, z in ((0.020, 1e-5), (0.0201, 0.0)):
        with pytest.raises(SwError, match="wider than the member"):
            tw._cope_template(r, down, [0.0, 0.0, z], MAIN)


@pytest.mark.parametrize("lean", [90.0, 60.0])
def test_a_template_wraps_one_way_round(lean):
    """The strip of a 30 mm tube, 3 mm off the axis of the 40 mm one, put back round the tube from its start: counterclockwise its edge lies on the big tube, clockwise it does not."""
    n = [-math.cos(math.radians(lean)), -math.sin(math.radians(lean)), 0.0]
    strip, start = tw._cope_template(0.015, n, [0.0, 0.0, 0.003], MAIN)
    out = sm._unit([a - sm._dot(start, n) * b - c for a, b, c in zip(start, n, [0, 0, 0.003])])

    def off(way: float) -> float:
        side, worst = [way * x for x in sm._cross(n, out)], 0.0
        for x, back in strip:
            a = x / 15
            p = [s + 0.015 * ((math.cos(a) - 1) * u + math.sin(a) * v) - (back - strip[0][1]) / 1000 * m for s, u, v, m in zip(start, out, side, n)]
            worst = max(worst, abs(math.hypot(p[1], p[2]) * 1000 - 20))
        return worst

    assert off(1.0) < 2e-3 and off(-1.0) > 3
    if lean < 90:  # it begins where the angle between the two is sharp: towards the way in which the big tube and this one run together
        assert sm._dot(out, [math.sin(math.radians(lean)), -math.cos(math.radians(lean)), 0.0]) == pytest.approx(1)


def test_a_square_template_begins_at_one_place():
    """Which way SolidWorks gives an axis, and how a direction is rounded, turned the start round by half."""
    at = lambda axis, n: tw._cope_template(0.015, n, [0.0, 0.0, 0.003], tw._Wall([0.0, 0.0, 0.0], axis, 0.020))  # noqa: E731
    wanted, start = at([1.0, 0.0, 0.0], [0.0, -1.0, 0.0])
    assert start == pytest.approx([0.015, math.sqrt(0.020**2 - 0.003**2), 0.003])
    for axis in ([1.0, 0.0, 0.0], [-1.0, 0.0, 0.0]):
        for e in (0.0, 1e-12, -1e-12, 1e-9, -1e-9):
            strip, there = at(axis, [e, -1.0, 0.0])
            assert there == pytest.approx(start, abs=1e-7) and [y for _, y in strip] == pytest.approx([y for _, y in wanted], abs=2e-3)
    slanted = [tw._strip_start([0.0, 0.0, 1.0], tw._Wall([0.0] * 3, sm._unit([s, -s * (1 + e), 0.0]), 0.020)) for s in (1, -1) for e in (0.0, 1e-12, -1e-12)]
    assert all(v == pytest.approx([0.5**0.5, -(0.5**0.5), 0.0]) for v in slanted)


def test_template_goes_round_the_tubes_own_axis(monkeypatch, tmp_path):
    """The middle of the end face comes from a box that SolidWorks calls approximate: 0.02 mm off, a tube as wide as the other one was refused."""
    post, written = tw._Wall([0.0, 0.5, 0.0], [0.0, 1.0, 0.0], 0.020), []
    end = tw._End("Post", [0.0, -1.0, 0.0], [0.0, 0.01, 2e-5], MAIN, None, 90.0, 1e-6, 0.0)
    monkeypatch.setattr(tw.g, "resolve", lambda doc, ref: Obj(obj=Obj(Name=ref.removeprefix("body:"), GetBodyBox=lambda: [0.0] * 6)))
    monkeypatch.setattr(tw.g, "iter_features", lambda doc: [])
    for name, new in {"_member_lengths": lambda doc: {}, "_member_axis": lambda *_: [0.0, 1.0, 0.0], "_flat_ends": lambda *_: [], "_plan_shape": lambda *_: end, "_round_member": lambda *_: post,
                      "_shape_end": lambda *_: {"member": "Post"}, "_body_faults": lambda doc: 0, "_cut_list": lambda doc: [], "_write_csv": lambda *a: written.append(a)}.items():
        monkeypatch.setattr(tw, name, new)
    told = tw._end_trim(None, ["Post"], ["Main"], 0.0, tmp_path / "cope.csv")["template"]
    assert told["tubes"] == [{"member": "Post", "circumference_mm": 125.664, "depth_mm": 20.0, "start_mm": [20.0, 20.0, 0.0]}]
    assert "counterclockwise when you look at the cut end" in told["wrap"] and "left to right, back_mm downwards" in told["wrap"]
    _, head, rows = written[0]
    assert head == ["member", "angle_deg", "around_mm", "back_mm"] and len(rows) == 73 and rows[0] == ["Post", 90.0, 0.0, 20.0] and rows[18][3] == 0.0
