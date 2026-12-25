"""GD&T without SolidWorks: ISO 286 fits, names of annotation views, DimXpert values, frames as data."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from solidworks_mcp import fits, vtable
from solidworks_mcp import tools_drawing as td
from solidworks_mcp.errors import SwError

# class, sizes it was looked up at, lower and upper deviation in micrometres: ISO 286-2:1988 (tables 9, 17 and 28 read
# in the standard, the others in the copy of its tables that SolidWorks has)
PUBLISHED = """
A11 3.5 6 270 345 | B9 31 40 170 232 | C11 18.5 30 110 240 | CD8 7 10 56 78 | D9 51 80 100 174 | D10 19 30 65 149 | E8 31 50 50 89
E8 501 630 145 255 | EF6 3.5 6 14 22 | F7 19 30 20 41 | F8 251 315 56 137 | FG7 7 10 8 23 | G7 19 30 7 28 | G6 401 500 20 60
H7 18.001 30 0 21 | H7 6.001 10 0 15 | H8 51 80 0 46 | H11 3.5 6 0 75 | H1 401 500 0 8 | H18 3.5 6 0 1800 | JS9 19 30 -26 26 | JS5 7 10 -3 3
J6 1 3 -4 2 | J7 19 30 -9 12 | J8 401 500 -31 66 | K6 19 30 -11 2 | K7 31 50 -18 7 | K8 81 120 -38 16 | K9 1 3 -25 0
M3 3.5 6 -5.5 -3 | M4 19 30 -12 -6 | M5 401 500 -43 -16 | M6 251 315 -41 -9 | M7 51 80 -30 0 | M8 7 10 -21 1 | M9 31 50 -71 -9 | M8 501 630 -136 -26
N6 121 180 -45 -20 | N7 19 30 -28 -7 | N8 401 500 -103 -6 | N9 1.5 3 -29 -4 | N9 51 80 -74 0 | N9 2501 3150 -675 -135
P7 19 30 -35 -14 | P9 19 30 -74 -22 | P6 251 315 -79 -47 | R7 51 65 -60 -30 | R8 51 65 -87 -41 | R6 801 900 -266 -210 | S6 19 30 -44 -31 | S7 19 30 -48 -27
T7 25 30 -54 -33 | U7 19 24 -54 -33 | U8 451 500 -637 -540 | U7 2801 3150 -3410 -3200 | V6 15 18 -47 -36 | X7 11 14 -51 -33 | Y7 19 24 -76 -55
Z8 3.5 6 -53 -35 | ZA8 101 120 -454 -400 | ZB9 7 10 -103 -67 | ZC10 451 500 -2850 -2600
a9 2 3 -295 -270 | a11 3.5 6 -345 -270 | a13 316 355 -2090 -1200 | b8 251 280 -561 -480 | b12 19 30 -370 -160 | c8 51 65 -186 -140 | c12 1.5 3 -160 -60
cd8 7 10 -78 -56 | d9 51 80 -174 -100 | e7 121 180 -125 -85 | ef6 3.5 6 -22 -14 | f7 31 50 -50 -25 | f7 1001 1250 -203 -98 | f8 251 315 -137 -56 | fg7 7 10 -23 -8
g6 18.001 30 -20 -7 | g5 121 180 -32 -14 | h6 19 30 -13 0 | h9 251 315 -130 0 | js6 51 80 -9.5 9.5 | js7 19 30 -10.5 10.5
j5 19 30 -4 5 | j6 31 50 -5 11 | j7 401 500 -32 31 | j8 1 3 -6 8 | k6 19 30 2 15 | k5 51 80 2 15 | k8 19 30 0 33 | m6 31 50 9 25
n6 19 30 15 28 | n7 2501 3150 135 345 | p6 19 30 22 35 | p7 401 500 68 131 | r6 51 65 41 60 | r6 81 100 51 73
s3 3.5 6 19 21.5 | s4 11 18 28 33 | s6 66 80 59 78 | s8 66 80 59 105 | s7 2801 3150 1400 1610 | t6 25 30 41 54 | u6 19 24 41 54 | u8 451 500 540 637 | u7 2801 3150 3200 3410
v7 15 18 39 57 | x7 11 14 40 58 | y7 19 24 63 84 | z8 3.5 6 35 53 | za8 101 120 400 454 | zb9 7 10 67 103 | zc10 451 500 2600 2850
"""


def test_fit_limits_are_the_published_ones():
    rows = [r.split() for r in PUBLISHED.replace("\n", "|").split("|") if r.strip()]
    assert {r[0].rstrip("0123456789") for r in rows} == {f(c) for c in fits._LETTERS for f in (str.upper, str.lower)}  # every letter
    for cls, low, high, *um in rows:
        for size in (float(low), float(high)):  # just above the lower end of its range, and at the upper one
            assert fits.limits(cls, size, cls[0].isupper()) == pytest.approx([float(v) / 1000 for v in um], abs=1e-9), (cls, size)


def test_fit_tables_are_whole():
    """One number for every size range, tolerances that grow with grade and size, and the values of table 5 (IT01, IT0)."""
    assert all(len(r) in (13, 21) for r in fits._IT.values()) and len(fits._SIZES) == 21 and len(fits._FINE) == 41
    assert {len(r) for r in (*fits._BELOW.values(), *fits._ABOVE.values(), fits._K)} == {3, 25, 41}
    grades = list(fits._IT.values())
    assert all(a[i] < b[i] for a, b in zip(grades, grades[1:]) for i in range(len(a)))
    assert all(x <= y for r in (*grades, *fits._BELOW.values(), *fits._ABOVE.values()) for x, y in zip(r, r[1:]) if None not in (x, y))
    assert set(fits._SIZES) <= set(fits._FINE)
    assert fits.limits("H01", 500, True) == (0, 0.004) and fits.limits("h0", 10, False) == (-0.0006, 0)


@pytest.mark.parametrize("cls, size, hole", [
    ("T6", 24, True), ("t6", 10, False), ("v5", 14, False), ("y7", 18, False), ("a9", 1, False), ("B9", 0.5, True), ("H14", 1, True), ("N9", 1, True),
    ("K9", 4, True), ("j8", 4, False), ("a9", 501, False), ("z6", 501, False), ("H01", 501, True), ("P2", 20, True), ("H7", 3151, True), ("H7", 0, True)])
def test_classes_without_limits_at_a_size(cls, size, hole):
    assert fits.limits(cls, size, hole) is None


def test_fit_limits_at_a_size_read_from_a_model():
    assert fits.limits("H7", 50.0000000001, True) == (0, 0.025) and fits.limits("H7", 50.001, True) == (0, 0.03)


@pytest.mark.parametrize("text, hole", [(t, True) for t in ("H7", "JS9", "ZC11", "H01", "CD10", "J6")] + [(t, False) for t in ("g6", "js5", "zc7", "h18", "j5")])
def test_fit_classes_taken(text, hole):
    assert "".join(fits.parse(text, hole)) == text


@pytest.mark.parametrize("text, hole, says", [
    ("QQ9", True, "not an ISO 286 class"), ("H99", True, "not an ISO 286 class"), ("H19", True, "grade 01, 0 or 1 to 18"), ("I7", True, "not an ISO 286"),
    ("L6", True, "not an ISO 286"), ("O7", True, "not an ISO 286"), ("Q9", True, "not an ISO 286"), ("W7", True, "not an ISO 286"), ("7H", True, "not an ISO 286"),
    ("", True, "not an ISO 286"), ("H7/g6", True, "not an ISO 286"), ("H07", True, "not an ISO 286"), ("h7", True, "class for a shaft"),
    ("H7", False, "class for a hole"), ("Js7", True, "mixes"), ("J9", True, "grades 6 to 8"), ("j4", False, "grades 5 to 8")])
def test_fit_classes_refused(text, hole, says):
    with pytest.raises(SwError, match=says):
        fits.parse(text, hole)


def test_a_fit_described():
    assert fits.describe("H7", "g6", 20) == {"fit_limits_mm": {"hole": [0, 0.021], "shaft": [-0.02, -0.007], "clearance": [0.007, 0.041]}}
    assert fits.describe("H7", "s6", 60)["fit_limits_mm"]["clearance"] == [-0.072, -0.023]  # pressed
    out = fits.describe("T6", "h6", 10)
    assert "no limits for T6 at 10 mm" in out["warning"] and out["fit_limits_mm"] == {"shaft": [-0.009, 0]}
    assert list(fits.describe("QQ9", "", 10)) == ["warning"]  # one that is on a drawing already


def test_a_mistyped_fit_stops_the_call():
    with pytest.raises(SwError, match="D1: 'QQ9' is not an ISO 286 class"):
        td._tolerance_spec("D1", {"type": "fit", "hole": "QQ9"})
    with pytest.raises(SwError, match="D1: 'G6' is a class for a hole"):
        td._tolerance_spec("D1", {"type": "fit", "hole": "H7", "shaft": "G6"})


def feature(name, after=None):
    return SimpleNamespace(Name=name, GetNextFeature=lambda: after)


def test_names_for_annotation_views(monkeypatch):
    monkeypatch.setattr(td.SW, "cast", lambda obj, iface: obj)
    doc = SimpleNamespace(FirstFeature=lambda: feature("Comments", feature("Sketch1")))
    views = ["Unassigned Items", "*Front", "OP10"]
    assert td._free_view_name(doc, "  INSPECTION HOLES ", views) == "INSPECTION HOLES"
    for name, says in (("", "is a text"), (" ", "is a text"), ("A@B", "is a text"), ("A/B", "is a text"), ("A\nB", "is a text"),
                       ("op10", "already"), ("Sketch1", "already"), ("unassigned items", "already")):
        with pytest.raises(SwError, match=says):
            td._free_view_name(doc, name, views)
    names = ["Unassigned Items", "*Top", "*Top", "7"]
    assert td._which_view(names, "Unassigned Items") == 0 and td._which_view(names, 2) == 2 and td._which_view(names, "7") == 3
    for view, says in (("*Top", "give the index instead: 1 or 2"), ("*Left", "No annotation view"), (4, "No annotation view")):
        with pytest.raises(SwError, match=says):
            td._which_view(names, view)


def test_a_name_that_reads_otherwise_stops_the_naming(monkeypatch):
    """The names go through a function table; when an ordinary feature's name differs there, nothing is written."""
    monkeypatch.setattr(vtable.SW, "cast", lambda obj, iface: obj)
    monkeypatch.setattr(vtable, "_read", lambda obj: "something else")
    monkeypatch.setattr(vtable, "_write", lambda obj, name: pytest.fail("written"))
    with pytest.raises(SwError, match="cannot be named"):
        vtable.rename(object(), "OP10", feature("Comments"))
    with pytest.raises(SwError, match="cannot be named"):
        vtable.names([object()], feature("Comments"))


COMPOSITE = ("<GtolFrame><ToleranceSymbol>GTOL-POSI</ToleranceSymbol><ToleranceRangeInfo><PrimaryToleranceValue>0.508</PrimaryToleranceValue>"
             "<PrimaryRangeSymbol>phi</PrimaryRangeSymbol></ToleranceRangeInfo><MaterialCondition><MaximumMaterialCondition>true</MaximumMaterialCondition>"
             "</MaterialCondition><DatumCompartment><DatumDetail><DatumLetter>A</DatumLetter></DatumDetail></DatumCompartment></GtolFrame>")


def test_the_value_in_a_frame_and_nothing_else():
    new = td._with_value(COMPOSITE, "0.1")
    assert new == COMPOSITE.replace("0.508", "0.1") and td._with_value(new, ".0039") == COMPOSITE.replace("0.508", ".0039")


def test_an_unequal_zone_stands_after_the_tolerance():
    xml = td._with_unequal(COMPOSITE, "0.1")
    zone = "<OffsetZoneInfo><UnequallyDisposedProfile><OutsideDisposition>0.1</OutsideDisposition></UnequallyDisposedProfile></OffsetZoneInfo>"
    assert xml.replace(zone, "") == COMPOSITE and f"</ToleranceRangeInfo>{zone}<MaterialCondition>" in xml
    assert td._OUTSIDE.search(xml).group(1) == "0.1" and td._OUTSIDE.search(COMPOSITE) is None


@pytest.mark.parametrize("spec, kind, values", [
    ({"tolerance": 0.1}, "frame", {"tolerance": 0.1}), ({"tolerance": "0.1", "lower": 0.05}, "composite", {"tolerance": 0.1, "lower": 0.05}),
    ({"lower": 0.05}, "composite", {"lower": 0.05}), ({"plus": 0.1}, "dimension", {"plus": 0.1, "minus": 0.1}),
    ({"plus": 0.05, "minus": 0}, "dimension", {"plus": 0.05, "minus": 0}), ({"minus": -0.02}, "dimension", {"plus": 0, "minus": 0.02})])
def test_dimxpert_values(spec, kind, values):
    assert td._dimxpert_values("X", spec, kind) == values


@pytest.mark.parametrize("spec, kind, says", [
    ({"plus": 0.1}, "frame", "is a geometric tolerance and takes {'tolerance': 0.1} in mm, not plus"), ({"lower": 0.1}, "frame", "of one segment"),
    ({"tolerance": 0.1}, "dimension", "size or location dimension and takes {'plus'"), ({}, "frame", "above 0"), ({}, "dimension", "give plus"),
    *(({"tolerance": v}, "frame", "above 0") for v in (0, -1, "nan", "inf")), ({"tolerance": "abc"}, "frame", "are numbers"), ({"tolerance": None}, "frame", "are numbers"),
    ({"tolerance": 0.1, "lower": 0}, "composite", "above 0"), ({"plus": -0.1}, "dimension", "give plus"), ({"plus": "inf"}, "dimension", "give plus")])
def test_dimxpert_values_refused(spec, kind, says):
    with pytest.raises(SwError) as e:
        td._dimxpert_values("X", spec, kind)
    assert says in str(e.value)


def test_values_for_a_scheme():
    assert td._scheme_values({"form": 0.03, "position": "0.1"}, "geometric") == {"form": 0.03, "position": 0.1}
    assert td._scheme_values(None, "plus_minus") == td._scheme_values({}, "plus_minus") == {}
    for values, kind, says in (({"flatness": 0.1}, "geometric", "values takes form"), ({"form": 0}, "geometric", "form is a number"), ({"form": "x"}, "geometric", "form is a number"),
                               ({"form": None}, "geometric", "form is a number"), ({"form": 0.1}, "plus_minus", "set_tolerance")):
        with pytest.raises(SwError, match=says):
            td._scheme_values(values, kind)
