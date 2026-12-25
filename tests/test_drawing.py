"""Drawing and GD&T logic that needs no SolidWorks."""

from __future__ import annotations

import ast
import contextlib
import math
import re
from pathlib import Path
from types import SimpleNamespace

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest
import pywintypes

from solidworks_mcp import registry, tools_features, tools_select
from solidworks_mcp import tools_drawing as td
from solidworks_mcp.com import SW, SolidWorks
from solidworks_mcp.config import Settings
from solidworks_mcp.errors import SwError

MM, INCH, METRE = td._LENGTH_UNITS[0], td._LENGTH_UNITS[3], td._LENGTH_UNITS[2]


@pytest.mark.parametrize("mm, unit, text", [
    (0.1, MM, "0.1"), (0.05, MM, "0.05"), (12.0, MM, "12"), (1234.567, MM, "1234.567"), (0.00001, MM, "0.00001"),
    (2.54, INCH, ".1"), (0.1, INCH, ".0039"), (0.001, INCH, ".000039"), (10, INCH, ".3937"), (25.4, INCH, "1"), (50.8, INCH, "2"),
    (0.05, METRE, "0.00005"), (0, INCH, "0"), (0, MM, "0")])
def test_lengths_as_text_in_the_documents_unit(mm, unit, text):
    """Frames hold text: 0.1 mm on an inch part is .0039, not 0.1 (which would be read as 2.54 mm)."""
    assert td._length_text(mm, unit) == text


def test_every_solidworks_length_unit_is_known():
    assert set(td._LENGTH_UNITS) == set(range(11))  # swLengthUnit_e has 0 to 10


def test_datums_of_a_segment():
    assert td._datums(["A", "B(M)"], "A frame") == ["A", "B<MOD-MMC>", ""]
    assert td._datums(None, "A frame") == ["", "", ""] and td._datums("A", "A frame") == ["A", "", ""]
    with pytest.raises(SwError, match="up to three datum references, not 4"):
        td._datums(["A", "B", "C", "D"], "A frame")
    with pytest.raises(SwError, match="not understood"):
        td._datums(["A(P)"], "The composite lower segment")


@pytest.mark.parametrize("bad", ["half", "0.5", "1:0", "0:1", "-1:2", "1:2:3", "1:inf", "nan:1", ":"])
def test_scales_that_are_none(bad, tmp_path: Path):
    with pytest.raises(SwError, match="must look like"):
        td._scale(bad)
    registry.configure(Settings(workspace=tmp_path, audit_enabled=False))
    with pytest.raises(SwError, match="must look like"):  # before a drawing is made (this test would be refused SolidWorks)
        td.create_drawing(model="x.sldprt", scale=bad)


def test_scale_values():
    assert td._scale("1:2") == (1, 2) and td._scale("2.5:1") == (2.5, 1) and td._scale(None) is None and td._scale("") is None


def test_drawing_file_is_checked_before_the_drawing_is_made(tmp_path: Path):
    registry.configure(Settings(workspace=tmp_path, audit_enabled=False))
    with pytest.raises(SwError, match="expected one of .slddrw"):
        td.create_drawing(model="x.sldprt", save_as="bracket.pdf")
    (tmp_path / "bracket.slddrw").write_text("issued")
    with pytest.raises(SwError, match="already exists.*overwrite=true"):
        td.create_drawing(model="x.sldprt", save_as="bracket.slddrw")


@pytest.mark.parametrize("style", ["iso", "din", "jis", "bsi", "gb"])
def test_a4_formats_are_portrait(style):
    with pytest.raises(SwError, match="A4V"):
        td._format_file(style, "A4")


def test_copies_are_told_by_what_they_point_at():
    top, bottom = object(), object()
    same = lambda a, b: a is b  # noqa: E731
    flat = "13:flatness|0.05"
    # two faces with the same frame, both seen in two views: one of each stays
    assert td._copies([("Front", flat, top), ("Front", flat, bottom), ("Right", flat, bottom), ("Right", flat, top)], same) == [2, 3]
    assert td._copies([("Front", flat, top), ("Right", flat, bottom)], same) == []  # each seen in one view only
    assert td._copies([("Front", flat, top), ("Right", "13:flatness|0.1", top)], same) == []
    # nothing to go by but the text: the second in one view is a copy of the second in another
    assert td._copies([("Front", flat, None), ("Front", flat, None), ("Right", flat, None)], same) == [2]
    assert td._copies([("Front", flat, None), ("Right", flat, None), ("Right", flat, None), ("Top", flat, None), ("Top", flat, None)], same) == [1, 3, 4]
    assert td._copies([("Front", flat, top), ("Front", flat, top)], same) == []  # placed twice by hand: not a copy of SolidWorks'


def test_room_around_a_view_ends_at_the_border_and_the_title_block():
    area = (0.02, 0.01, 0.41, 0.287)
    room = td._room((0.25, 0.12, 0.35, 0.18), area, [(0.23, 0.01, 0.41, 0.07), (0.05, 0.12, 0.2, 0.2)])
    assert room == pytest.approx({"top": 0.105, "bottom": 0.048, "right": 0.058, "left": 0.048})  # 2 mm kept free on each side
    assert td._room((0.25, 0.12, 0.42, 0.18), area, [])["right"] == 0  # it runs past the border already


def test_dimension_names_of_several_parts():
    full = ["D1@Sketch1@bracket.Part", "D1@Sketch1@lug.Part", "D2@Sketch1@lug.Part", "RD1@Drawing View1@Draw1.Drawing"]
    names = td._dim_names(full)
    assert names == ["D1@Sketch1@bracket.Part", "D1@Sketch1@lug.Part", "D2@Sketch1", "RD1@Drawing View1"]
    listed = dict(zip(names, full))
    assert td._find_dim(listed, "D2@Sketch1", "V") == "D2@Sketch1" == td._find_dim(listed, "D2@Sketch1@lug.Part", "V")
    with pytest.raises(SwError, match="of several parts.*bracket.Part, D1@Sketch1@lug.Part"):
        td._find_dim(listed, "D1@Sketch1", "V")
    with pytest.raises(SwError, match="No dimension 'D9@Sketch1' in V"):
        td._find_dim(listed, "D9@Sketch1", "V")
    assert td._dim_names(["D1@S@a.Part"] * 2) == ["D1@S@a.Part #1", "D1@S@a.Part #2"]  # one dimension shown twice


@pytest.mark.parametrize("spec, kind, limits", [
    ({"plus": 0.1}, "symmetric", (-0.1, 0.1)),
    ({"type": "symmetric", "plus": 0.1, "minus": 0.1}, "symmetric", (-0.1, 0.1)),
    ({"plus": 0.1, "minus": 0.02}, "bilateral", (-0.02, 0.1)),
    ({"type": "bilateral", "plus": 0, "minus": 0.02}, "bilateral", (-0.02, 0)),
    ({"type": "bilateral", "plus": -0.02, "minus": 0.05}, "bilateral", (-0.05, -0.02)),
    ({"type": "bilateral", "upper": 0.05, "lower": 0.02}, "bilateral", (0.02, 0.05)),
    ({"upper": -0.02, "lower": -0.05}, "bilateral", (-0.05, -0.02)),
    ({"type": "Limit", "plus": 0.1}, "limit", (0, 0.1)),
    ({"type": "max"}, "max", None), ({"type": "min"}, "min", None), ({"type": "basic"}, "basic", None), ({"type": "none", "plus": 0}, "none", None)])
def test_tolerances(spec, kind, limits):
    assert td._tolerance_spec("D1", spec) == (kind, limits, None)


def test_fits():
    assert td._tolerance_spec("D1", {"type": "fit", "hole": "H7", "shaft": "g6"}) == ("fit", None, ("H7", "g6"))


@pytest.mark.parametrize("spec, message", [
    ({"type": "bilateral"}, "above 0"), ({"type": "fit"}, "needs hole"), ({"type": "loose", "plus": 1}, "must be one of"),
    ({"type": "bilateral", "plus": 0.05, "minus": -0.02}, "upper: 0.05, lower: 0.02"),  # not +0.05/-0.02
    ({"type": "bilateral", "upper": 0.05}, "both upper and lower"), ({"upper": 0.02, "lower": 0.05}, "not below"),
    ({"type": "symmetric", "plus": 0.1, "minus": 0.02}, "use type bilateral"), ({"plus": "tight"}, "are numbers"),
    ({"plus": 0.1, "tol": 0.1}, "not tol"), *((s, "not nan or inf") for s in ({"plus": "nan"}, {"plus": float("inf")}, {"upper": "nan", "lower": 0})),
    # what would be left out of the tolerance
    *((s, "go with type fit .H7., fit_with_tolerance .* or fit_tolerance_only") for s in (
        {"hole": "H7"}, {"hole": "H7", "plus": 0.02, "minus": 0.01}, {"type": "symmetric", "plus": 0.1, "shaft": "g6"}, {"type": "basic", "hole": "ZZ99"})),
    *(({"type": t, "hole": "H7", "plus": 0.5, "minus": 0.5}, "takes no plus.*the class gives the limits") for t in ("fit", "fit_with_tolerance", "fit_tolerance_only")),
    *(({"type": t, **v}, f"type {t} takes no plus") for t, v in (("basic", {"plus": 0.1}), ("none", {"minus": 0.1}), ("max", {"plus": 0.1}), ("min", {"upper": 0.1, "lower": 0})))])
def test_tolerances_refused(spec, message):
    with pytest.raises(SwError, match=message):
        td._tolerance_spec("D1", spec)


class Tolerance:
    def __init__(self, takes=True):
        self.Type, self.limits, self.fits, self.takes = 1, (-0.1, 0.1), ("", ""), takes

    def GetMinValue(self): return self.limits[0]
    def GetMaxValue(self): return self.limits[1]
    def GetMinValue2(self): return 0, self.general[0]
    def GetMaxValue2(self): return 0, self.general[1]
    def GetHoleFitValue(self): return self.fits[0]
    def GetShaftFitValue(self): return self.fits[1]

    def SetValues(self, low, high):
        if self.takes:
            self.limits = (low, high)
        return self.takes

    def SetFitValues(self, hole, shaft):
        """SolidWorks takes any text; the limits come from its own table, the hole's when there are two, and 0 for what is not in it."""
        self.fits = (hole, shaft)
        self.limits = {"H7": (0.0, 21e-6), "c8": (-188e-6, -140e-6)}.get(hole or shaft, (0.0, 0.0))  # 20 mm, 60 mm
        return True


class Shown:
    """A display dimension of a diameter with its annotation; `takes` is what it accepts as text, `moves` whether it moves."""

    def __init__(self, takes=lambda text: True, moves=True, kind=6):
        self.texts, self.takes, self.moves, self.kind = {1: "<MOD-DIAM>", 2: ""}, takes, moves, kind
        self.places, self.most, self.at, self.callout, self.ShowDimensionValue = (-2, -3), 8, (0.1, 0.2, 0.0), False, True

    def GetType(self): return self.kind
    def GetUseDocUnits(self): return True
    def IsHoleCallout(self): return self.callout
    def GetAnnotation(self): return self
    def GetPosition(self): return self.at
    def GetText(self, which): return self.texts[which]
    def GetPrimaryPrecision2(self): return self.places[0]
    def GetPrimaryTolPrecision2(self): return self.places[1]

    def SetText(self, which, text):
        if self.takes(text):
            self.texts[which] = text

    def SetPrecision3(self, places, _dual, tolerance, _dual_tolerance):
        if max(places, tolerance) <= self.most:
            self.places = tuple(was if new == -1 else new for was, new in zip(self.places, (places, tolerance)))

    def SetPosition2(self, *at):
        if self.moves:
            self.at = at
        return self.moves


@pytest.fixture
def two_dimensions(monkeypatch):
    """A view that shows two diameters, D1@S and D2@S, for view_dimensions to change; the document as SolidWorks has it."""
    consts = SimpleNamespace(**{name: i for i, name in enumerate(td._TOLERANCES.values())}, swTolBLOCK=10, swTolGeneral=11, swDimensionParamTypeDoubleAngular=1,
                             swUnitsLinear=47, swUnitsLinearDecimalDisplay=48, swUnitsLinearDecimalPlaces=49, swUnitsAngular=51, swUnitsAngularDecimalPlaces=52,
                             swDetailingLinearTolPrecision=25, swDetailingAngularTolPrecision=29, swDEGREES=0, swFRACTION=2, swFEETINCHES=5,
                             swDimensionTextPrefix=1, swDimensionTextSuffix=2, swRadialDimension=5, swDiameterDimension=6,
                             swRadialLinearDimension=14, swDiametricLinearDimension=15, swDoNotChangePrecisionSetting=-1)
    monkeypatch.setattr(SW, "_C", consts)
    monkeypatch.setattr(SW, "cast", lambda obj, iface: obj)
    settings = {47: 0, 48: 1, 49: 2, 25: -3}  # millimetres, as decimals, two of them, and a tolerance has as many
    doc = SimpleNamespace(ForceRebuild3=lambda _: True, GraphicsRedraw2=lambda: None, settings=settings,
                          Extension=SimpleNamespace(GetUserPreferenceInteger=lambda option, _: settings.get(option, 0)))
    dims = [(f"D{i}@S", Shown(), SimpleNamespace(FullName=f"D{i}@S@p.Part", GetType=lambda: 2, SystemValue=0.02, Tolerance=Tolerance())) for i in (1, 2)]
    monkeypatch.setattr(SW, "active", lambda kind: doc)
    monkeypatch.setattr(SW, "drawing", lambda doc: None)
    monkeypatch.setattr(td, "_view", lambda drw, name: None)
    monkeypatch.setattr(td, "_view_dims", lambda view: dims)
    return dims


def test_what_solidworks_refuses_of_a_dimension_changes_none(two_dimensions):
    """Whatever cannot be set on the second dimension, both are what they were: value text, tolerance, decimals and place."""
    (_, one, dim), (_, two, other) = two_dimensions

    def state():
        return [(dict(d.texts), d.places, d.at, x.Tolerance.Type, x.Tolerance.limits) for _, d, x in two_dimensions]

    was = state()
    asked = {"text": {n: {"prefix": "4X ", "suffix": " TYP"} for n in ("D1@S", "D2@S")}, "decimals": {"D1@S": 3, "D2@S": 1},
             "tolerance": {n: {"plus": 0.2, "minus": 0.05} for n in ("D1@S", "D2@S")}, "move": {"D1@S": [50, 60], "D2@S": [50, 70]}}
    for refuse, back, message in (
            (lambda: setattr(two, "most", 0), lambda: setattr(two, "most", 8), "did not set D2@S to 1 decimals"),
            (lambda: setattr(other.Tolerance, "takes", False), lambda: setattr(other.Tolerance, "takes", True), "rejected the tolerance on D2@S"),
            (lambda: setattr(two, "takes", lambda text: text != " TYP"), lambda: setattr(two, "takes", lambda text: True), "suffix of D2@S: it reads ''"),
            (lambda: setattr(two, "moves", False), lambda: setattr(two, "moves", True), "could not move D2@S, so nothing was changed")):
        refuse()
        with pytest.raises(SwError, match=message):
            td.view_dimensions("V", **asked)
        back()
        assert state() == was
    undo = []
    td._set_decimals([("D1@S", one, 3)], undo)
    td._set_tolerances(None, [("D1@S", dim, td._tolerance_spec("D1@S", {"plus": 0.2, "minus": 0.05}))], undo)
    td._set_texts([("D1@S", one, {"prefix": "4X ", "suffix": " TYP"})], undo)
    assert one.texts == {1: "4X <MOD-DIAM>", 2: " TYP"} and one.places == (3, 3) and dim.Tolerance.limits == pytest.approx((-0.00005, 0.0002))


HOLE = "<MOD-DIAM>10.00<HOLE-DEPTH>20.00"
SINK = {1: "<HOLE-SINK><MOD-DIAM>", 2: " X 90°", 3: HOLE, 4: ""}  # recorded, as the two below
STEPPED = {**SINK, 3: "<MOD-DIAM>15.00 THRU\r\n<MOD-DIAM>20.00<HOLE-DEPTH>20.00"}


@pytest.mark.parametrize("texts, given, left", [
    ({1: "<MOD-DIAM>", 2: "<HOLE-DEPTH>20.00", 3: "", 4: ""}, {"prefix": "4X ", "suffix": " TYP"}, {1: "4X <MOD-DIAM>", 2: "<HOLE-DEPTH>20.00 TYP"}),
    ({1: "<MOD-DIAM>", 2: "<HOLE-DEPTH>20.00 TYP", 3: "", 4: ""}, {"suffix": ""}, {2: "<HOLE-DEPTH>20.00"}),
    ({1: "<MOD-DIAM>", 2: "<HOLE-DEPTH>20.00 4 PLACES", 3: "", 4: ""}, {"suffix": " 3 PLACES"}, {2: "<HOLE-DEPTH>20.00 3 PLACES"}),
    ({1: "<MOD-DIAM>", 2: "<HOLE-DEPTH>1 1/2", 3: "", 4: ""}, {"suffix": " TYP"}, {2: "<HOLE-DEPTH>1 1/2 TYP"}),
    ({1: "<MOD-DIAM>", 2: "<HOLE-DEPTH>20.00", 3: "", 4: ""}, {"suffix": "↧18 MIN"}, {2: "<HOLE-DEPTH>18 MIN"}),  # another depth
    ({1: "<MOD-DIAM>", 2: " THRU", 3: "", 4: ""}, {"suffix": " TYP", "above": "NOTE 1"}, {2: " THRU TYP", 3: "NOTE 1"}),
    ({1: "<MOD-DIAM>", 2: " THRU", 3: "", 4: ""}, {"suffix": " THRU BOTH LUGS"}, {2: " THRU BOTH LUGS"}),
    (SINK, {"prefix": "4X "}, {3: "4X <MOD-DIAM>10.00<HOLE-DEPTH>20.00"}), (SINK, {"prefix": "4X Ø"}, {3: "4X <MOD-DIAM>10.00<HOLE-DEPTH>20.00"}),
    (SINK, {"above": "NOTE 1", "suffix": " TYP", "below": "BOTH SIDES", "prefix": "2X "}, {3: "NOTE 1\r\n2X <MOD-DIAM>10.00<HOLE-DEPTH>20.00 TYP", 4: "BOTH SIDES"}),
    (SINK, {"below": "A\nB\r\nC"}, {4: "A\r\nB\r\nC"}),  # SolidWorks draws a \n alone as nothing, all on one line
    ({**SINK, 3: "NOTE 1\r\nNOTE 2\r\n2X <MOD-DIAM>10.00 THRU TYP"}, {"above": "", "prefix": "", "suffix": ""}, {3: "<MOD-DIAM>10.00 THRU"}),
    (SINK, {"suffix": " TYP"}, {3: " <MOD-DIAM>10.00<HOLE-DEPTH>20.00 TYP"}),  # measured: without the space TYP goes when the depth changes
    ({**SINK, 3: " <MOD-DIAM>10.00<HOLE-DEPTH>20.00 TYP"}, {"suffix": ""}, {3: "<MOD-DIAM>10.00<HOLE-DEPTH>20.00"}),
    ({**SINK, 3: "<MOD-DIAM>.394 THRU"}, {"suffix": "↧.75"}, {3: " <MOD-DIAM>.394<HOLE-DEPTH>.75"}),
    # lines behind the hole's, also with a size of their own; one before it has none that ends like a hole's
    *(({**SINK, 3: f" {HOLE} TYP\r\n{more}"}, given, {3: left.format(f"{HOLE} TYP\r\n{more}")}) for more in ("NOTE A", "TO SUIT <MOD-DIAM>9.9 PIN")
      for given, left in (({"prefix": "4X "}, "4X {}"), ({"above": "SEE NOTE B"}, "SEE NOTE B\r\n{}"))),
    ({**SINK, 3: f" {HOLE} TYP\r\nTO SUIT <MOD-DIAM>9.9 PIN"}, {"suffix": ""}, {3: HOLE}), ({**SINK, 3: f"SUITS <MOD-DIAM>9.9 PIN\r\n{HOLE}"}, {"prefix": "4X "}, {3: f"SUITS <MOD-DIAM>9.9 PIN\r\n4X {HOLE}"}),
    (SINK, {"suffix": " TYP\nNOTE A", "prefix": "4X "}, {3: f"4X {HOLE} TYP\r\nNOTE A"}),
    # the lines of a stepped hole stay together
    (STEPPED, {"prefix": "4X ", "above": "NOTE 1"}, {3: "NOTE 1\r\n4X " + STEPPED[3]}),
    ({**SINK, 1: "<HOLE-SPOT><MOD-DIAM>", 2: "<HOLE-DEPTH>8.00", 3: "<MOD-DIAM>10.00 THRU"}, {"prefix": "4X "}, {3: "4X <MOD-DIAM>10.00 THRU"})])
def test_texts_on_the_callout_of_a_cut_hole_leave_its_sizes(two_dimensions, texts, given, left):
    """The depth or THRU of a hole that was cut is text; with a chamfer the value is that of the chamfer, and the hole is text as well."""
    one = two_dimensions[0][1]
    td.SW.C.swDimensionTextCalloutAbove, td.SW.C.swDimensionTextCalloutBelow = 3, 4
    one.callout, one.texts, undo = True, dict(texts), []
    td._set_texts([("D1@S", one, td._text_spec("D1@S", given))], undo)
    assert one.texts == {**texts, **left}
    for back in reversed(undo):
        back()
    assert one.texts == texts


@pytest.mark.parametrize("given, says", [({"prefix": "NOTE A\n4X "}, "lines above that go into above"), ({"above": "REAM Ø9.9 THRU"}, "taken for that of the hole"), ({"suffix": "\nØ9.9↧3"}, "taken for that")])
def test_texts_that_would_hide_the_size_of_a_hole_are_refused(two_dimensions, given, says):
    one = two_dimensions[0][1]
    td.SW.C.swDimensionTextCalloutAbove = 3
    one.callout, one.texts = True, dict(SINK)
    with pytest.raises(SwError, match=says):
        td._set_texts([("D1@S", one, td._text_spec("D1@S", given))], [])
    one.texts[3] = "SEE NOTE B"  # no hole there: its size is not found, and nothing is written over it
    for part in ("prefix", "suffix", "above"):
        with pytest.raises(SwError, match="not found in the callout D1@S.*into below"):
            td._set_texts([("D1@S", one, {part: "X"})], [])
    assert one.texts == {**SINK, 3: "SEE NOTE B"}
    one.texts = dict(STEPPED)
    with pytest.raises(SwError, match="a stepped hole in several lines"):  # SolidWorks adds its own last line again
        td._set_texts([("D1@S", one, td._text_spec("D1@S", {"suffix": "↧24.00 TYP"}))], [])


@pytest.mark.parametrize("ahead, deep, number", [
    ("2X ", 20, "2"), ("4X ", 40, "4"), ("3X ", 30, "3"), ("NOTE 1\r\n", 21, "1"), ("1X ", 23, "1"), ("1 1/2 ", 24, "1"), ("2 HOLES ", 20, "2"), ("4 HOLES ", 40, "4"), ("NOTE 1\r\n4X ", 22, "1"), ("NOTE 1 4X ", 22, "1"),
    *((ahead, deep, None) for ahead, deep in (("", 20), ("4X ", 20), ("NOTE 2\r\n4X ", 21), ("NOTE 2\r\n4X ", 15), ("NOTE 2\r\n23X ", 23), ("NOTE 10\r\n4X ", 23), ("10X ", 23), ("NOTE 24\r\n", 24), ("20X ", 20), ("2X ", 25),
                                              ("2.5 ", 24), ("NOTE 7\r\n8X ", 24), ("4X ", 43), ("3 HOLES ", 33)))])
def test_a_number_in_front_of_a_hole_can_hold_its_depth(two_dimensions, ahead, deep, number):
    """Measured on a chamfered hole that was made 1 mm deeper. The callout of a plain one keeps its texts apart from its sizes. The
    call that the warning gives is taken at its word."""
    one = two_dimensions[0][1]
    td.SW.C.swDimensionTextCalloutAbove, td.SW.C.swDimensionTextCalloutBelow = 3, 4
    one.callout, one.texts = True, {**SINK, 3: f"{ahead}<MOD-DIAM>10.00<HOLE-DEPTH>{deep}.00 TYP", 4: "BOTH SIDES"}
    said = td._left_behind("D1@S", one)
    assert bool(said) is bool(number)
    if number:
        size = "10.00" if number == "1" else f"{deep}.00"
        assert f"takes the {number} in front for {size}" in said and "the depth here is the old one" in said
        call = ast.literal_eval(re.search(r"text=(\{.*?\}\})", said)[1].replace("<depth now>", "26.00"))
        td._set_texts([(n, one, td._text_spec(n, texts)) for n, texts in call.items()], [])
        assert re.fullmatch(r"( |4X )<MOD-DIAM>10.00<HOLE-DEPTH>26.00 TYP", one.texts[3]) and one.texts[4] == f"{ahead.splitlines()[0].strip()}\r\nBOTH SIDES" and not td._left_behind("D1@S", one)
    one.texts = {**SINK, 3: f"{ahead}<MOD-DIAM>10.00 THRU TYP"}
    assert ("'suffix': ' THRU TYP'" in td._left_behind("D1@S", one)) is (number == "1")
    one.texts = {1: f"{ahead}<MOD-DIAM>", 2: f"<HOLE-DEPTH>{deep}.00", 3: "", 4: ""}
    assert td._left_behind("D1@S", one) == ""


def test_texts_at_a_stepped_hole(two_dimensions):
    """Measured: its lines are written anew whatever number is in front of them, but what stands behind them is dropped."""
    one = two_dimensions[0][1]
    td.SW.C.swDimensionTextCalloutAbove = 3
    one.callout, one.texts = True, {**STEPPED, 3: "2X " + STEPPED[3]}
    assert td._left_behind("D1@S", one) == ""
    one.texts[3] += " TYP"
    assert "drops 'TYP' behind the lines" in td._left_behind("D1@S", one)


def test_a_depth_that_was_held_is_named_once_more(sheet, two_dimensions, monkeypatch):
    """Without the number that held it, nothing shows that the depth on the sheet is an old one."""
    one = two_dimensions[0][1]
    td.SW.C.swDimensionTextCalloutAbove, td.SW.C.swDimensionTextCalloutBelow = 3, 4
    monkeypatch.setattr(td.callout, "sizes", unreadable)

    def warned(**texts):
        return td.view_dimensions("V", text={"D1@S@p.Part": texts})["dimensions"][0].get("warning", "")

    for texts, says in (({"above": "", "below": "NOTE 1"}, "is the old one: write the present one, text={'D1@S': {'suffix': '↧<depth now> TYP'}}"), ({"above": "", "suffix": "↧24.00 TYP"}, ""), ({"below": "X"}, "takes the 1 in front")):
        one.callout, one.texts = True, {**SINK, 3: f"NOTE 1\r\n4X {HOLE} TYP"}
        assert says in warned(**texts) and bool(says) is bool(td.view_dimensions("V")["dimensions"][0].get("warning") or says)
    one.texts = {**SINK, 3: f"4X {HOLE}"}
    assert warned(prefix="6X ") == ""


def unreadable(dd):
    raise SwError("no sizes")


@pytest.mark.parametrize("own, unit, text, length, slack", [
    (True, 1.0, "20.00", 0.02, 0.005e-3), (True, 1.0, "9,5", 0.0095, 0.05e-3), (True, 1.0, "8", 0.008, 0.005e-3), (True, 25.4, ".313", 0.313 * 0.0254, 0.0005 * 0.0254),
    (True, 25.4, '.75"', 0.75 * 0.0254, 0.005 * 0.0254), (True, None, '1 9/16"', 1.5625 * 0.0254, 0.0254 / 128), (True, None, '0.799"', 0.799 * 0.0254, 0.0005 * 0.0254),
    (True, None, "5/16", 5 / 16 * 0.0254, 0.0254 / 128), (False, None, "1 3/8", 1.375 * 0.0254, 0.0254 / 32), (True, None, "1-3/8", 1.375 * 0.0254, 0.0254 / 128),
    (True, None, "2", 0.0508, 0.0254 / 128), (True, None, ".313", 0.313 * 0.0254, 0.0005 * 0.0254)])
def test_a_size_in_the_text_of_a_callout(monkeypatch, own, unit, text, length, slack):
    monkeypatch.setattr(td, "_written_in", lambda doc, dd, angular: unit and (unit, "in"))
    monkeypatch.setattr(SW, "cast", lambda obj, iface: obj)
    monkeypatch.setattr(SW, "_C", SimpleNamespace(swUnitsLinearFractionDenominator=50, swDetailingDimTrailingZero=15, swDimRemoveTrailingZeroes=2))
    settings = {50: 16, 15: 1}
    dd = SimpleNamespace(GetUseDocUnits=lambda: not own, GetFractionValue=lambda: 64, GetPrimaryPrecision2=lambda: 2)
    doc = SimpleNamespace(Extension=SimpleNamespace(GetUserPreferenceInteger=lambda which, option: settings[which]))
    assert td._length(doc, dd, text) == pytest.approx((length, slack))
    settings[15] = 2  # without the zeros behind the point 9.5 is 9.50
    assert td._length(doc, dd, text) == pytest.approx((length, min(slack, 5e-6 * (unit or 25.4)) if unit or "." in text else slack))


def test_a_tolerance_goes_on_the_hole_and_not_on_its_chamfer(sheet, two_dimensions, monkeypatch):
    """Unless it is meant for the chamfer, or takes one off that."""
    one, dim = two_dimensions[0][1:]
    td.SW.C.swDimensionTextCalloutAbove = 3
    monkeypatch.setattr(td.callout, "sizes", unreadable)
    one.callout = True
    assert td._toleranced("RD1", one, dim, None, "symmetric") is dim  # the diameter of a plain one is its value
    for prefix, what, value in (("<HOLE-SINK><MOD-DIAM>", "the chamfer", "countersink diameter"), ("<HOLE-SPOT><MOD-DIAM>", "the counterbore", "counterbore diameter")):
        one.texts = {**SINK, 1: prefix}
        for of in (None, " ", "diameter", "hole diameter"):
            with pytest.raises(SwError, match=rf"RD1 is {what}, and the hole \(Ø10.00↧20.00\) is text .*kind='auto'.*of: '{value}'"):
                td._toleranced("RD1", one, dim, of, "symmetric")
        row = td.view_dimensions("V", tolerance={"D1@S": {"plus": 0.2, "of": value.replace(" ", "_")}})["dimensions"][0]
        assert row["tolerance"] == {"of": value, "type": "symmetric", "plus": 0.2, "minus": 0.2}
        assert "tolerance" not in td.view_dimensions("V", tolerance={"D1@S": {"type": "none"}})["dimensions"][0]


@pytest.fixture
def sheet(two_dimensions, monkeypatch):
    """The two diameters of 20 mm without a tolerance, and what the sheet says of them: SolidWorks rounds a tolerance to the
    decimals it has there (recorded: '10.00 h7 -0.02 0.00' for one of 0.015)."""
    doc = SW.active("drawing")

    def text(dd):
        dim = next(dim for _, one, dim in two_dimensions if one is dd)
        size, tol = (p if p >= 0 else doc.settings[49] for p in dd.places)
        tol = size if dd.places[1] < 0 else tol
        per = 0.001 * td._LENGTH_UNITS[doc.settings[47]][0]
        low, high = (v / per for v in dim.Tolerance.limits)
        said = {0: "", 2: f" ±{high:.{tol}f}", 3: f" {high:+.{tol}f}\n{low:+.{tol}f}"}.get(dim.Tolerance.Type, "")
        if dim.Tolerance.Type == 4:
            return f"{dim.SystemValue / per + high:.{tol}f}\n{dim.SystemValue / per + low:.{tol}f}"
        return f"Ø{dim.SystemValue / per:.{size}f}{said}"

    for _, _, dim in two_dimensions:
        dim.Tolerance.Type, dim.Tolerance.limits = 0, (0.0, 0.0)
    monkeypatch.setattr(td, "_shown_text", text)
    monkeypatch.setattr(td, "_outline", lambda v: [0, 0, 0, 0])
    monkeypatch.setattr(SW, "rebuild", lambda doc: True)
    return doc


def test_a_fine_tolerance_gets_the_decimals_it_needs(sheet, two_dimensions):
    """A tolerance is written out on the sheet, or the answer says what stands there instead."""
    one = two_dimensions[0][1]

    def ask(spec, **more):
        one.places = (-2, -3)
        out = td.view_dimensions("V", tolerance={"D1@S": spec}, **more)
        row = out["dimensions"][0]
        return out.get("tolerance_decimals", {}).get("D1@S"), one.places, row["text"], row["tolerance"].get("warning", "")

    assert ask({"plus": 0.2}) == (None, (-2, -3), "Ø20.00 ±0.20", "")
    assert ask({"plus": 0.015}) == (3, (-2, 3), "Ø20.00 ±0.015", "")
    assert ask({"plus": 0.0125, "minus": 0}) == (4, (-2, 4), "Ø20.00 +0.0125\n-0.0000", "")
    assert ask({"type": "limit", "plus": 0.015, "minus": 0.02}) == (3, (-2, 3), "20.015\n19.980", "")
    dim = two_dimensions[0][2]
    for size, places, says in ((0.012345, 3, "12.445\n12.245"), (1 / 30, None, "33.43\n33.23")):  # the two sizes are written out; thirds cannot be
        dim.SystemValue = size
        assert ask({"type": "limit", "plus": 0.1, "minus": 0.1}) == (places, (-2, places or -3), says, "")
    dim.SystemValue = 0.02
    assert ask({"type": "fit_with_tolerance", "hole": "H7"})[:2] == (3, (-2, 3))  # +0.021
    assert ask({"type": "fit", "hole": "H7"})[:2] == (None, (-2, -3))  # the class alone
    assert ask({"plus": 0.015}, decimals={"D1@S@p.Part": 2}) == (None, (2, 2), "Ø20.00 ±0.01", "On the sheet 0.015 reads 0.01 mm: set decimals to 3 to write it out.")
    assert "20.015 reads 20.0" in ask({"type": "limit", "plus": 0.015, "minus": 0.02}, decimals={"D1@S": 2})[3]
    one.most = 2  # SolidWorks does not take the decimals: the tolerance stays, with a warning
    assert ask({"plus": 0.02, "minus": 0.004})[3] == "On the sheet 0.004 reads 0.00 mm: set decimals to 3 to write it out."


def test_limits_of_a_fit_that_are_not_those_of_iso_286(sheet, two_dimensions, monkeypatch):
    """The table of SolidWorks has other limits for some classes and none for others, and it takes none from outside."""
    one, dim = two_dimensions[0][1:3]

    def ask(**spec):
        return td.view_dimensions("V", tolerance={"D1@S": spec})["dimensions"][0]["tolerance"]

    assert "warning" not in ask(type="fit_with_tolerance", hole="H7")
    dim.SystemValue = 0.06  # ISO 286: c8 -0.140/-0.186, f10 -0.030/-0.150
    assert "warning" not in ask(type="fit", shaft="c8")
    for kind in ("fit_with_tolerance", "fit_tolerance_only"):
        tol = ask(type=kind, shaft="c8")
        assert tol["warning"].startswith("The sheet gives -0.14 and -0.188 mm for c8, but ISO 286 has -0.14 and -0.186. Use type fit")
        assert "upper=-0.14 and lower=-0.186" in tol["warning"] and tol["fit_limits_mm"] == {"shaft": [-0.186, -0.14]}
        before = (dim.Tolerance.Type, dim.Tolerance.fits)
        with pytest.raises(SwError, match="no limits for f10 at this size and would write 0 on the sheet for D1@S.*bilateral with upper=-0.03 and lower=-0.15"):
            ask(type=kind, shaft="f10")
        assert (dim.Tolerance.Type, dim.Tolerance.fits) == before
    assert ask(type="fit", shaft="f10")["fit_limits_mm"] == {"shaft": [-0.15, -0.03]}
    dim.SystemValue = 0.02
    assert "SolidWorks writes no limits on the sheet" in ask(type="fit_with_tolerance", hole="H7", shaft="g6")["warning"]
    # an ASME document in inches has a table of its own in whole 0.0001 in, which lacks other classes
    td.SW.active("drawing").settings[47] = 3
    tables = Tolerance.SetFitValues
    monkeypatch.setattr(Tolerance, "SetFitValues", lambda self, hole, shaft: tables(self, hole, shaft) and (setattr(self, "limits", (0.0, 20.32e-6)) if hole == "H7" else None, True)[1])
    tol = ask(type="fit_with_tolerance", hole="H7")
    assert tol["note"] == "The sheet gives the limits of the inch table in SolidWorks, +0.0008/0 in; fit_limits_mm are those of ISO 286." and tol["fit_limits_mm"] == {"hole": [0, 0.021]}
    assert "warning" not in tol and one.places == (4, 4)  # decimals for .0008, not for the 0.021 mm of ISO 286
    dim.SystemValue = 0.0127  # g6 at 1/2 in, in steps of 0.00005 in there
    monkeypatch.setattr(Tolerance, "SetFitValues", lambda self, hole, shaft: tables(self, hole, shaft) and (setattr(self, "limits", (-16.51e-6, -6.35e-6) if shaft == "g6" else (0.0, 0.0)), True)[1])
    tol = ask(type="fit_with_tolerance", shaft="g6")
    assert "warning" not in tol and tol["note"].startswith("The sheet gives the limits of the inch table in SolidWorks, -0.00025/-0.00065 in")
    dim.Tolerance.fits, dim.Tolerance.limits = ("", "s8"), (0.0, 0.0)  # a class that this table lacks, found on the sheet
    said = td.view_dimensions("V")["dimensions"][0]["tolerance"]["warning"]
    assert "ISO 286 has +0.055 and +0.028" in said and "upper=0.05588 and lower=0.02794" in said
    dim.SystemValue = 0.02
    with pytest.raises(SwError, match=r"no limits for s8 at this size .* bilateral with upper=0.06858 and lower=0.03556"):  # 0.0027 and 0.0014 in; ISO 286: 0.068 and 0.035
        ask(type="fit_with_tolerance", shaft="s8")
    with pytest.raises(SwError, match="nothing would be left on the sheet"):
        ask(type="fit_tolerance_only", hole="H7", shaft="g6")


def test_break_outs_over_one_another_are_told_by_the_area_they_cut():
    """The faces SolidWorks has after break-outs at one place of a bar: radius 14 to 25 mm deep, then to 15 mm, which only divides the wall."""
    floor, wall = (True, [0.186, 0.001, -0.025, 0.214, 0.029, -0.025, 615.8e-6]), (False, [0.186, 0.001, -0.025, 0.214, 0.029, 0, 1778.2e-6])
    parts = [(False, [0.186, 0.001, -0.025, 0.214, 0.029, -0.0145, 669.2e-6]), (False, [0.186, 0.001, -0.0155, 0.214, 0.029, 0, 1109.0e-6])]
    assert td._same_areas([wall, floor], [*parts, floor]) and td._same_areas([], [])
    assert not td._same_areas([], [wall, floor]) and not td._same_areas([wall, floor], [wall])  # the first one; one through the bar
    deeper = [(False, [0.186, 0.001, -0.03, 0.214, 0.029, 0, 2218.0e-6]), (True, [0.186, 0.001, -0.03, 0.214, 0.029, -0.03, 615.8e-6])]
    assert not td._same_areas([wall, floor], deeper)  # the same floor, lower


def test_a_tolerance_in_inches_has_the_decimals_of_its_size(sheet, two_dimensions):
    one = two_dimensions[0][1]
    sheet.settings[47] = 3
    out = td.view_dimensions("V", tolerance={"D1@S": {"plus": 0.127}})
    assert out["tolerance_decimals"] == {"D1@S": 3} and one.places == (3, 3) and out["dimensions"][0]["text"].endswith("±0.005")
    one.places = (-2, -3)
    out = td.view_dimensions("V", tolerance={"D1@S": {"plus": 0.1}})  # 0.003937...
    assert one.places == (-2, -3) and "0.003937 reads 0.00 in: no number of decimals writes it out" in out["dimensions"][0]["tolerance"]["warning"]
    one.places = (4, 2)
    td.view_dimensions("V", tolerance={"D1@S": {"plus": 0.127}})
    assert one.places == (4, 4)
    sheet.settings[48] = 2  # fractions are left alone
    one.places = (-2, -3)
    out = td.view_dimensions("V", tolerance={"D1@S": {"plus": 0.127}})
    assert one.places == (-2, -3) and "warning" not in out["dimensions"][0]["tolerance"]


@pytest.mark.parametrize("text, size, deviations, as_sizes, says", [
    ("Ø 20,00 ±0,13", 20, (0.127, -0.127), False, "0.127 reads 0,13"), (".787 ±.004", 0.7874, (0.0035, -0.0035), False, "0.0035 reads .004"),
    ("40 ±0", 40, (0.1, -0.1), False, "0.1 reads 0"), ("9.99\n9.96", 10, (-0.015, -0.04), True, "9.985 reads 9.99"),
    ("20 H7 +0.021\n0", 20, (0.021, 0), False, None), ("20.00 ±.005", 20, (0.005, -0.005), False, None), ("4X Ø5.50 THRU", 5.5, (0.127, -0.127), False, None),
    ("12.45\n12.25", 12.345, (0.1, -0.1), True, "12.445 reads 12.45 and 12.245 reads 12.25"), ("12.445\n12.245", 12.345, (0.1, -0.1), True, None),
    ("33.43\n33.23", 100 / 3, (0.1, -0.1), True, None)])  # the size is rounded there, not its tolerance
def test_numbers_that_a_sheet_rounds(text, size, deviations, as_sizes, says):
    said = td._rounded(text, size, deviations, as_sizes, "mm")
    assert said is None if says is None else f"On the sheet {says} mm" in said


def test_tolerances_from_the_tables_of_the_document_are_listed(sheet, two_dimensions):
    """Block and general tolerances can be read, not set; what an earlier tolerance left behind is not theirs."""
    (_, _, one), (_, _, two) = two_dimensions
    one.Tolerance.Type, one.Tolerance.limits, one.Tolerance.general = 10, (-0.1, 0.1), (-0.000254, 0.000254)
    two.Tolerance.Type, two.Tolerance.limits, two.Tolerance.general = 11, (-0.1, 0.1), (0.0, 0.0)
    assert [r["tolerance"] for r in td.view_dimensions("V")["dimensions"]] == [{"type": "block", "plus": 0.254, "minus": 0.254}, {"type": "general"}]
    with pytest.raises(SwError, match="must be one of none, basic"):
        td.view_dimensions("V", tolerance={"D1@S": {"type": "block"}})


class Variable:
    """The tolerance of a size in a hole callout as SolidWorks keeps it: a fit, be it an empty one, sets the limits to 0."""

    names = "ToleranceType", "ToleranceMin", "ToleranceMax", "HoleFit", "ShaftFit"

    def __init__(self): self.on = dict(zip(self.names, (0, 0.0, 0.0, "", "")))
    def integer(self, name): return self.on[name]
    number = text = integer

    def put(self, name, value):
        self.on |= {name: value, **({"ToleranceMin": 0.0, "ToleranceMax": 0.0} if name.endswith("Fit") else {})}


class Size(td.callout.Size):
    def __init__(self, name, value, angle=False):
        self.name, self.value, self.angle, self.decimals, self._face = name, value, angle, (2, 2), Variable()

    held = property(lambda s: s.tolerance(), lambda s, values: s._face.on.update(zip(Variable.names, values)))
    def places(self): return self.decimals
    def set_places(self, size, tolerance): self.decimals = size, tolerance


def test_the_tolerances_of_a_hole_callout(sheet, two_dimensions, monkeypatch):
    """They are on its sizes: one on the whole of it does not come onto the sheet, so it is neither listed nor set there."""
    _, dd, dim = two_dimensions[0]
    dd.callout, dd.ShowDimensionValue, dim.Tolerance.Type, dim.Tolerance.limits = True, False, 2, (-0.0001, 0.0001)
    bore, depth = sizes = [Size("counterbore diameter", 0.01), Size("counterbore depth", 0.0054)]
    monkeypatch.setattr(td.callout, "sizes", lambda dd: sizes)
    texts = ["Ø10.00 ↧ 5.40"]
    monkeypatch.setattr(td, "_shown_text", lambda ann: texts[-1])
    row = td.view_dimensions("V")["dimensions"][0]
    assert "tolerance" not in row and not any("tolerance" in s for s in row["sizes"])
    texts.append("Ø10.00 ↧ 5.40 ±0.01")
    out = td.view_dimensions("V", tolerance={"D1@S": {"plus": 0.0125, "of": "depth"}})
    assert out["tolerance_decimals"] == {"D1@S": 4} and depth.decimals == (2, 4) and bore.held[0] == 0 and dim.Tolerance.limits == (-0.0001, 0.0001)
    said = out["dimensions"][0]["sizes"][1]["tolerance"]
    assert (said["type"], said["plus"], said["minus"]) == ("symmetric", 0.0125, 0.0125) and "0.0125 reads 0.01 mm" in said["warning"]  # read on the sheet, not taken from the setting
    td.view_dimensions("V", tolerance={"D1@S": {"plus": 0.0125, "of": "depth"}}, decimals={"D1@S": 3})
    assert depth.decimals == (2, 3)
    r = td.view_dimensions("V", tolerance={"D1@S": {"type": "fit_with_tolerance", "hole": "H7"}})["dimensions"][0]  # SolidWorks would write H7 +0/0
    assert bore.held[1:] == (pytest.approx(0), pytest.approx(0.000015), "H7", "") and r["sizes"][0]["tolerance"]["plus"] == 0.015
    r = td.view_dimensions("V", tolerance={"D1@S": {"type": "fit_with_tolerance", "hole": "H7", "shaft": "g6"}})["dimensions"][0]["sizes"][0]["tolerance"]
    assert "plus" not in r and r["warning"].startswith("With two classes SolidWorks writes no limits on the sheet")
    bore.held = (*bore.held[:1], -0.000014, -0.000005, *bore.held[3:])  # those of the shaft, which SolidWorks was seen to put there
    assert "set the fit again" not in td.view_dimensions("V")["dimensions"][0]["sizes"][0]["tolerance"]["warning"]
    td.SW.active("drawing").settings[47] = 3
    r = td.view_dimensions("V", tolerance={"D1@S": {"type": "fit_with_tolerance", "hole": "H7"}})["dimensions"][0]["sizes"][0]["tolerance"]
    assert bore.held[1:3] == (0, pytest.approx(0.00001524)) and "set the fit again" not in r.get("warning", "")  # 0.0006 in
    assert r["note"].startswith("These are the limits of ISO 286 in whole 0.0001 in; on a dimension SolidWorks writes those of its own table")
    td.SW.active("drawing").settings[47] = 0
    bore.value = 0.0005
    with pytest.raises(SwError, match="no limits for H14 at 0.5 mm, the counterbore diameter of D1@S"):
        td.view_dimensions("V", tolerance={"D1@S": {"type": "fit_tolerance_only", "hole": "H14"}})
    bore.value, bore.held = 0.01, (0, 0.0, 0.0, "", "")
    monkeypatch.setattr(Size, "places", lambda self: SW.refuse())  # the tolerance is set all the same
    monkeypatch.setattr(SW, "refuse", lambda: (_ for _ in ()).throw(SwError("not in the way this server knows")), raising=False)
    assert "tolerance_decimals" not in td.view_dimensions("V", tolerance={"D1@S": {"plus": 0.0375}}) and bore.held[1:3] == pytest.approx((-0.0000375, 0.0000375))
    wrong_place = lambda dd: (_ for _ in ()).throw(OSError("access violation reading 0x0"))
    for unreadable in (lambda dd: [], lambda dd: SW.refuse(), wrong_place):
        monkeypatch.setattr(td.callout, "sizes", unreadable)
        first, other = td.view_dimensions("V")["dimensions"]  # the rest of the view is listed all the same
        assert "cannot be read here" in first["warning"] and "tolerance" not in first and "warning" not in other
        with pytest.raises(SwError, match="does not come onto the sheet"):
            td.view_dimensions("V", tolerance={"D1@S": {"plus": 0.05}})
        assert dim.Tolerance.limits == (-0.0001, 0.0001)
        dd.ShowDimensionValue = True  # the callout of a plain hole shows the dimension itself
        texts.append("Ø20.00 ±0.05")
        assert td.view_dimensions("V", tolerance={"D1@S": {"plus": 0.05}})["dimensions"][0]["tolerance"] == {"type": "symmetric", "plus": 0.05, "minus": 0.05}
        dd.ShowDimensionValue, dim.Tolerance.limits = False, (-0.0001, 0.0001)


def test_a_fit_in_a_hole_callout_has_the_limits_of_its_size(sheet, two_dimensions, monkeypatch):
    """They are numbers there, and stay when the hole is made larger. SolidWorks works out those of an ordinary dimension itself."""
    _, dd, _ = two_dimensions[0]
    dd.callout, dd.ShowDimensionValue = True, False
    bore = Size("thru hole diameter", 0.0055)
    monkeypatch.setattr(td.callout, "sizes", lambda dd: [bore])
    monkeypatch.setattr(td, "_shown_text", lambda ann: "")
    said = lambda: td.view_dimensions("V")["dimensions"][0]["sizes"][0]["tolerance"].get("warning")
    td.view_dimensions("V", tolerance={"D1@S": {"type": "fit_with_tolerance", "hole": "H7"}})
    assert said() is None
    bore.value = 0.011
    assert said() == "The sheet gives the limits +0.012/0 for H7, which are +0.018/0 at 11 mm: set the fit again."
    td.view_dimensions("V", tolerance={"D1@S": {"type": "fit_tolerance_only", "shaft": "g6"}})
    assert said() is None
    bore.held = (*bore.held[:1], 0.0, 0.0, *bore.held[3:])  # what SolidWorks itself writes
    assert said() == "The sheet gives the limits 0/0 for g6, which are -0.006/-0.017 at 11 mm: set the fit again."
    for value, code in ((0.01, "T6"), (0.01, "Q9")):  # no such limits, no such class: the listing says so already
        bore.value, bore.held = value, (bore.held[0], 0.0, 0.00001, code, "")
        assert "set the fit again" not in said()
    bore.held = (3, -0.00001, 0.00001, "H7", "")  # limits of one's own, with a class that an earlier tolerance left behind
    assert said() is None
    (_, _, dim) = two_dimensions[1]
    dim.Tolerance.Type, dim.Tolerance.limits, dim.Tolerance.fits = SW.C.swTolFITWITHTOL, (0.0, 0.00002), ("H7", "")  # its table has other numbers here and there
    assert td.view_dimensions("V")["dimensions"][1]["tolerance"]["warning"].startswith("The sheet gives +0.02 and +0 mm for H7, but ISO 286 has +0.021 and +0. Use type fit")


class AnnotationView:
    """An annotation view that takes the annotations named in `fit`, and says it moved the others as well."""

    UnassignedView = False

    def __init__(self, name, fit):
        self.called, self.fit, self.Annotations = name, fit, []

    @property
    def Name(self): return len(self.Annotations)  # what IFeature.Name of one gives through IDispatch

    def MoveAnnotations(self, annotations):
        for a in annotations:
            if a.name in self.fit:
                if a.view:
                    a.view.Annotations.remove(a)
                a.view = self
                self.Annotations.append(a)
        return True


class Annotated:
    """A model (and its extension) with the datums A, on top, and B, on a side, in one annotation view."""

    def __init__(self, deletes):
        self.Extension = self.SelectionManager = self
        self.deletes, self.AnnotationViews, self.picked = deletes, [AnnotationView("*Front", "AB")], []
        b = SimpleNamespace(name="B", view=None, GetName=lambda: "B", GetType=lambda: 0, GetNext3=lambda: None)
        self.first = SimpleNamespace(name="A", view=None, GetName=lambda: "A", GetType=lambda: 0, GetNext3=lambda: b)
        self.AnnotationViews[0].MoveAnnotations([self.first, b])

    def GetFirstAnnotation2(self): return self.first
    def FirstFeature(self): return None
    def GraphicsRedraw2(self): pass
    def CreateSelectData(self): pass
    def ClearSelection2(self, _): self.picked = []

    def InsertAnnotationView(self, *_):
        self.AnnotationViews = [*self.AnnotationViews, AnnotationView("*Top", "A")]
        return self.AnnotationViews[-1]

    def SelectByID2(self, name, kind, *_):
        self.picked += [v for v in self.AnnotationViews if v.called == name and kind == "ANNVIEW"]

    def MultiSelect2(self, objects, append, _):
        self.picked = [*(self.picked if append else []), *objects]

    def DeleteSelection2(self, _):
        self.AnnotationViews = [v for v in self.AnnotationViews if not (self.deletes and v in self.picked)]


def test_a_break_over_another_is_refused(monkeypatch):
    """The view of a 400 mm bar at 1:2, broken from 40 to 140 and from 260 to 360 mm: SolidWorks holds these as offsets from the
    middle of the view, and adds no break that meets one of them."""
    lines = [SimpleNamespace(Orientation=1, GetPosition=lambda i, at=at: at[i]) for at in ((-0.08, -0.03), (0.08, 0.03))]
    asked = []
    view = SimpleNamespace(Position=(0.9, 0.6), GetBreakLines=lambda: lines, InsertBreak3=lambda *a: asked.append(a[:3]))
    doc = SimpleNamespace(ClearSelection2=lambda all_: None, Extension=SimpleNamespace(SelectByID2=lambda *a: True))
    monkeypatch.setattr(td.SW, "_C", SimpleNamespace(swBreakLineVertical=1, swBreakLineHorizontal=0, swBreakLine_ZigZag=2, swBreakLine_SmallZigZag=3,
                                                     swBreakLine_Straight=4, swBreakLine_Curve=5, swBreakLine_Jagged=6))
    monkeypatch.setattr(td.SW, "active", lambda kind=None: doc)
    monkeypatch.setattr(td.SW, "drawing", lambda d: d)
    monkeypatch.setattr(td.SW, "cast_all", lambda objs, iface: list(objs))
    monkeypatch.setattr(td, "_view", lambda drw, name: view)
    monkeypatch.setattr(td, "_outline", lambda v: (0.8, 0.59, 1.0, 0.61))
    monkeypatch.setattr(td, "_to_sheet", lambda v, p: (0.8 + p[0] / 2000, 0.6 + p[1] / 2000))
    for start, end in ((60, 200), (200, 60), (20, 60), (60, 100), (20, 380), (300, 390)):
        with pytest.raises(SwError, match="overlaps a break"):
            td.broken_view("V", [start, 0, 0], [end, 0, 0])
    assert not asked
    for start, end in ((150, 250), (0, 30)):  # clear of both: SolidWorks is asked, which here adds none
        with pytest.raises(SwError, match="added no break"):
            td.broken_view("V", [start, 0, 0], [end, 0, 0])
    with pytest.raises(SwError, match="added no break"):  # across the other direction
        td.broken_view("V", [100, -5, 0], [100, 5, 0])
    assert [round(p * 1000, 6) for a in asked for p in a[1:]] == [-25, 25, -100, -85, -2.5, 2.5]


def test_annotations_that_do_not_fit_a_new_view_stay_in_theirs(monkeypatch):
    """A datum on a side face does not go into a view from the top: the other goes back, and the new view is deleted."""
    monkeypatch.setattr(SW, "_C", SimpleNamespace(swTopView=5, swDelete_Absorbed=2))
    monkeypatch.setattr(SW, "cast", lambda obj, iface: obj)
    monkeypatch.setattr(SW, "try_cast", lambda obj, iface: obj if type(obj).__name__ == iface[1:] else None)
    monkeypatch.setattr(td, "doc_kind", lambda doc: "part")
    monkeypatch.setattr(tools_features, "_dispatch_array", list)
    monkeypatch.setattr(td.vtable, "names", lambda views, feature: [v.called for v in views])

    def create(model, names):
        monkeypatch.setattr(SW, "active", lambda: model)
        return td.annotation_views(action="create", direction="top", annotations=names)

    def held(model):
        return [(v.called, sorted(a.name for a in v.Annotations)) for v in model.AnnotationViews]

    model = Annotated(deletes=True)
    with pytest.raises(SwError, match="did not move B into the view from the top: they must face that direction.$"):
        create(model, ["A", "B"])
    assert held(model) == [("*Front", ["A", "B"])]
    assert create(model, ["A"])["annotations"] == ["A"] and held(model) == [("*Front", ["B"]), ("*Top", ["A"])]
    model = Annotated(deletes=False)
    with pytest.raises(SwError, match="did not move B .* could not be deleted and is still on the model"):
        create(model, ["A", "B"])
    assert held(model) == [("*Front", ["A", "B"]), ("*Top", [])]


def test_view_labels():
    used = {"A": "Section View A-A", "B": "Detail View B", "D": "Section View D-D"}
    assert td._pick_label(used, None, "A") == "C" and td._pick_label(used, None, "B") == "C" and td._pick_label({}, None, "B") == "B"
    assert td._pick_label(used, "F", "A") == "F"
    with pytest.raises(SwError, match="in use by Section View A-A.*'C' is free"):
        td._pick_label(used, "a", "A")
    assert td._pick_label({c: "x" for c in "ABCDEFGH"}, None, "A") == "J"  # no I
    assert td._pick_label({c: "x" for c in "ABCDEFGHJKLMNPRSTUVWXYZ"}, None, "C") == "AA"


def test_revision_rows():
    rows = td._revision_rows([{"Rev": " A ", "DESCRIPTION": "INITIAL RELEASE"}, {"rev": "B", "symbols": [[120, 85.5]]}])
    assert rows == [{"rev": "A", "description": "INITIAL RELEASE", "symbols": []}, {"rev": "B", "symbols": [(120, 85.5)]}]
    assert td._revision_rows(None) == []
    # a field without a value is left to SolidWorks, which fills in the date
    assert td._revision_rows([{"rev": "B", "zone": None, "description": "HOLE WAS 6.0", "approved": None, "date": "", "symbols": None}]) == [
        {"rev": "B", "description": "HOLE WAS 6.0", "symbols": []}]
    with pytest.raises(SwError, match="needs a 'rev'"):
        td._revision_rows([{"rev": None, "description": "x"}])
    with pytest.raises(SwError, match="Revision a is given twice"):
        td._revision_rows([{"rev": "A"}, {"rev": "a"}])
    with pytest.raises(SwError, match=r"Revision A: symbols are places on the sheet, \[\[x, y\], ...\]"):
        td._revision_rows([{"rev": "A", "symbols": [120, 85]}])
    with pytest.raises(SwError, match="needs a 'rev'"):
        td._revision_rows([{"rev": "A"}, {"description": "x"}])
    with pytest.raises(SwError, match="rev, zone, description, date, approved, not desc, approved_by"):
        td._revision_rows([{"rev": "A", "desc": "x", "approved_by": "y"}])


@pytest.mark.parametrize("value, unit, places, text", [
    (50.8, 25.4, 3, "2"), (30, 25.4, 3, "1.181"), (1.5875, 25.4, 3, "0.0625"),
    (1234.567, 1, 2, "1234.567"), (1250.125, 1, 2, "1250.125"), (80, 1, 2, "80"), (0, 1, 2, "0"),
    (12, None, 4, "12"), (22.5, None, 4, "22.5"), (None, 25.4, 3, "-")])
def test_tabulated_values(value, unit, places, text):
    """A dash number table is in the drawing's unit, and says no less than the model."""
    assert td._tabulated(value, unit, places) == text


def test_dimensions_go_outside_ordinate_rows():
    view = (0.1, 0.1, 0.2, 0.15)
    # a row above whose upright texts are 16 mm long, and one on the left whose level texts are 12 mm long
    rows = [(0.11, 0.162, 0.016, 0.003), (0.19, 0.162, 0.01, 0.003), (0.088, 0.12, 0.003, 0.012)]
    grown = td._with_ordinates(view, rows)
    assert grown == pytest.approx((0.076, 0.1, 0.2, 0.178)) and td._with_ordinates(view, []) == view
    assert td._outside((0.15, 0.17), view, grown, False) == pytest.approx((0.15, 0.179))  # it was among the texts
    assert td._outside((0.15, 0.19), view, grown, False) == (0.15, 0.19) and td._outside((0.15, 0.12), view, grown, False) == (0.15, 0.12)
    assert td._outside((0.08, 0.12), view, grown, True) == pytest.approx((0.075, 0.12))


def test_dimension_spots_go_outwards():
    view = (0.1, 0.1, 0.2, 0.15)
    assert td._dimension_spot(view, [], False) == pytest.approx((0.15, 0.162))
    assert td._dimension_spot(view, [], True) == pytest.approx((0.088, 0.125))  # beside the view, not through it
    there = [(0.15, 0.162), (0.088, 0.125), (0.15, 0.12), (0.3, 0.19)]
    assert td._dimension_spot(view, there, False) == pytest.approx((0.15, 0.17))
    assert td._dimension_spot(view, there, True) == pytest.approx((0.08, 0.125))


class Bom:
    """A BOM whose built-in PART NUMBER column shows file names; `numbers` are the values of the property column."""

    def __init__(self, names, numbers):
        self.numbers = numbers
        self.cols = [["ITEM", *map(str, range(1, len(names) + 1))], ["PART NUMBER", *names], ["QTY", *["1"] * len(names)]]
        self.kinds = ["item", "part", "qty"]

    ColumnCount = property(lambda self: len(self.cols))
    RowCount = property(lambda self: len(self.cols[0]))
    def GetColumnType(self, c): return self.kinds[c]
    def Text2(self, r, c, _): return self.cols[c][r]
    def SetColumnType2(self, c, kind, _): self.kinds[c] = kind

    def InsertColumn2(self, _, c, title, _w):
        self.cols.insert(c + 1, [title] + [""] * (self.RowCount - 1))
        self.kinds.insert(c + 1, "user")
        return True

    def SetColumnCustomProperty(self, c, prop):
        self.cols[c][1:] = self.numbers
        return True

    def DeleteColumn2(self, c, _):
        del self.cols[c], self.kinds[c]


@pytest.mark.parametrize("numbers, shown, used", [
    (["P-1", "P-2", "P-3"], ["P-1", "P-2", "P-3"], True),
    (["P-1", "P-2", ""], ["P-1", "P-2", ""], True),  # most have one: the gap is named in a warning
    (["P-1", "", ""], ["a", "b", "screw"], False)])  # one part with a number does not blank the others
def test_bom_part_numbers(monkeypatch, numbers, shown, used):
    monkeypatch.setattr(SW, "_C", SimpleNamespace(swBomTableColumnType_PartNumber="part", swBomTableColumnType_CustomProperty="prop",
                                                  swTableItemInsertPosition_After=0, swInsertColumn_DefaultWidth=0))
    bom = Bom(["a", "b", "screw"], numbers)
    out = td._bom_part_numbers(bom, bom, "PartNo")
    assert bom.cols[1] == ["PART NUMBER", *shown] and len(bom.cols) == 3
    assert ("part_number_from" in out) is used
    assert ("screw" in out.get("warning", "")) is ("" in numbers)
    bom = Bom(["a", "b", "screw"], numbers)  # from a template with a hidden column before the others
    bom.Text2 = lambda r, c, hidden: (["CONFIGURATION", "", "", ""], *bom.cols)[c if hidden else c + 1][r]
    assert td._bom_part_numbers(bom, bom, "PartNo") == out and bom.cols[1] == ["PART NUMBER", *shown] and len(bom.cols) == 3


def test_long_tables_say_so():
    table = SimpleNamespace(RowCount=130, ColumnCount=1, Text2=lambda r, c, _: str(r))
    out = td._table_rows(table)
    assert len(out["rows"]) == 100 and out["row_count"] == 130 and out["rows_truncated"] is True
    table.RowCount = 45
    out = td._table_rows(table)
    assert len(out["rows"]) == 45 == out["row_count"] and "rows_truncated" not in out


def test_a_hidden_column_is_not_read(monkeypatch):
    """SolidWorks counts the columns without the hidden ones, and Text2 with them if its last argument is True."""
    cells = [["ZONE", "REV", "DESCRIPTION"], ["C4", "B", "HOLE WAS 6.0"]]
    table = SimpleNamespace(RowCount=2, ColumnCount=2, Text2=lambda r, c, hidden: cells[r][c if hidden else c + 1])
    assert td._table_rows(table)["rows"] == [["REV", "DESCRIPTION"], ["B", "HOLE WAS 6.0"]]
    monkeypatch.setattr(SW, "cast", lambda obj, iface: obj)
    monkeypatch.setattr(td, "_revision_columns", lambda ta: {"rev": 0, "description": 1})
    table.RevisionTable = table
    with pytest.raises(SwError, match="Revision B is in the sheet's revision block already"):
        td._revision_table(None, SimpleNamespace(GetCurrentSheet=lambda: table), (0, 0), None, [{"rev": "B", "symbols": []}], {}, [])
    # nor does a general table from a template with one: SetText counts as Text2 does with False
    table.DisplayedText2, table.SetText, table.GetAnnotation = table.Text2, lambda r, c, text: cells[r].__setitem__(c + 1, text), lambda: None
    drw, doc = SimpleNamespace(InsertTableAnnotation2=lambda *a: table), SimpleNamespace(GraphicsRedraw2=lambda: None)
    td._general_table(doc, drw, (False, 0, 0, 1), None, None, [["A", "B"]], None, None, out := {}, [])
    assert out["cells"] == [["A", "B"]] and cells[0] == ["ZONE", "A", "B"]


class Revisions:
    """A revision table that writes `writes` whatever it is asked for, or does nothing."""

    def __init__(self, writes):
        self.writes, self.rows = writes, ["", "REV", "A"]

    RowCount = property(lambda self: len(self.rows))
    def GetRevisionForId(self, rid): return self.rows[rid]
    def GetRowNumberForId(self, rid): return rid
    def DeleteRevision(self, rid, _symbols): del self.rows[rid]

    def AddRevision(self, rev):
        if self.writes is not None:
            self.rows.append(self.writes or rev)
        return len(self.rows) - 1


def test_the_revision_written_is_the_one_asked_for(monkeypatch):
    monkeypatch.setattr(SW, "cast", lambda obj, iface: obj)
    assert td._add_revision(Revisions(""), "B") == (3, 3)
    for writes, message in (("C", "did not add revision B to the revision table, but C"), (None, r"did not add revision B to the revision table\.")):
        table = Revisions(writes)
        with pytest.raises(SwError, match=message):
            td._add_revision(table, "B")
        assert table.rows == ["", "REV", "A"]  # the other letter is taken off again


def test_dimension_text_as_shown():
    """The pieces of a counterbore callout, as SolidWorks draws them, and of a dimension standing upright."""
    pieces = [("2 x ", 0.1, 0.2, 0.0035, 0), ("<MOD-DIAM>", 0.105, 0.2, 0.0035, 0), (" 6.60 THRU ALL", 0.108, 0.2, 0.0035, 0),
              ("<HOLE-SPOT>", 0.1, 0.194, 0.0035, 0), ("<MOD-DIAM>", 0.104, 0.194, 0.0035, 0), (" 11.00 ", 0.108, 0.194, 0.0035, 0),
              ("<HOLE-DEPTH>", 0.12, 0.194, 0.0035, 0), (" 6.40", 0.124, 0.194, 0.0035, 0)]
    assert td._text_lines(pieces) == "2 x Ø 6.60 THRU ALL\n⌴Ø 11.00 ↧ 6.40"
    up = [("ABOVE", 0.1, 0.2, 0.0035, 1.5707963), (' <FONT name="Arial">100.00 ', 0.106, 0.19, 0.0035, 1.5707963), (" THRU", 0.106, 0.21, 0.0035, 1.5707963)]
    assert td._text_lines(up) == "ABOVE\n100.00 THRU" and td._text_lines([]) == ""


def test_dimension_text_parts():
    assert td._text_spec("D1", {"prefix": "4X Ø", "below": "⌴⌀11 ↧6"}) == {"prefix": "4X <MOD-DIAM>", "below": "<HOLE-SPOT><MOD-DIAM>11 <HOLE-DEPTH>6"}
    with pytest.raises(SwError, match="prefix, suffix, above, below, not after"):
        td._text_spec("D1", {"after": "TYP"})
    with pytest.raises(SwError, match="give prefix"):
        td._text_spec("D1", {})
    # SolidWorks keeps the symbol of the size in the prefix: it stays behind the text, once
    assert td._prefixed("4X ", "<MOD-DIAM>", True) == "4X <MOD-DIAM>" == td._prefixed("4X ", "2X <MOD-DIAM>", False) == td._prefixed("4X <MOD-DIAM>", "<MOD-DIAM>", True)
    assert td._prefixed("", "3X <MOD-DIAM>", True) == "<MOD-DIAM>" and td._prefixed("M", "", False) == "M"


@pytest.mark.parametrize("round_size, prefixes", [
    # each given in turn, and the prefix it leaves
    (True, [("<MOD-DIAM>", "<MOD-DIAM>"), ("OUTER ", "OUTER <MOD-DIAM>"), ("4X FOR ", "4X FOR <MOD-DIAM>"), ("", "<MOD-DIAM>")]),
    (True, [("R", "R"), ("OUTER ", "OUTER R"), ("4X", "4XR"), ("2X R", "2X R"), ("3XR", "3XR"), ("", "R")]),
    (True, [("SR", "SR"), ("2X ", "2X SR"), ("R", "R")]),
    (False, [("OVER ", "OVER "), ("2X ", "2X "), ("REAR", "REAR"), ("", "")])])  # a length has no symbol to keep
def test_the_symbol_of_a_size_is_no_letter_of_a_word(round_size, prefixes):
    now = ""
    for given, left in prefixes:
        now = td._prefixed(given, now, round_size)
        assert now == left


class Face:
    """A flat face at a height with round openings [(x, y, radius)], or a round wall (x, y, radius) that is a hole's or a boss's;
    `point` makes it a drill point. Edges are (x, y, radius, height), each between two faces."""

    def __init__(self, z=0.0, holes=(), wall=None, inside=True, point=False):
        self.z, self.holes, self.wall, self.inside, self.point, self.edges = z, holes, wall, inside, point, []

    def GetSurface(self): return SimpleNamespace(IsCylinder=lambda: bool(self.wall) and not self.point, IsCone=lambda: self.point, IsPlane=lambda: not self.wall,
                                                ConeParams=(0, 0, 0, 0, 0, 1, 0, math.pi / 4))
    def FaceInSurfaceSense(self): return self.inside
    def GetEdges(self): return self.edges

    def GetClosestPointOn(self, x, y, z):
        radius = self.wall[2] * (0.86 if self.point else 1) if self.wall else next((r for a, b, r in self.holes if (a, b) == (x, y)), 0)
        return (x + radius, y, z)


def rim(x, y, radius, z, *faces):
    circle = SimpleNamespace(IsCircle=lambda: True, CircleParams=(x, y, z, 0, 0, 1, radius))
    edge = SimpleNamespace(GetCurve=lambda: circle, GetTwoAdjacentFaces2=lambda: faces, at=(x, z))
    for f in faces:
        f.edges.append(edge)
    return edge


def test_a_hole_is_called_out_from_its_open_end(monkeypatch):
    """A plate with a hole through it, a blind one, a drilled one and a boss with a hole of its own."""
    monkeypatch.setattr(SW, "cast", lambda obj, iface: obj)
    monkeypatch.setattr(SW, "cast_all", lambda objs, iface: list(objs or []))
    monkeypatch.setattr(SolidWorks, "app", SimpleNamespace(IsSame=lambda a, b: int(a is b)))
    top, under = Face(20, [(12, 0, 4), (30, 0, 2.5), (50, 0, 3), (80, 0, 15)]), Face(0, [(12, 0, 4), (80, 0, 5)])
    through, blind, drilled, boss, bore = (Face(wall=w) for w in ((12, 0, 4), (30, 0, 2.5), (50, 0, 3), (80, 0, 15), (80, 0, 5)))
    boss.inside = False
    floor, tip, boss_top = Face(10), Face(wall=(50, 0, 3), point=True), Face(30, [(80, 0, 5)])
    ends = [rim(12, 0, 4, 0, through, under), rim(12, 0, 4, 20, through, top)]
    bottom, mouth = rim(30, 0, 2.5, 10, blind, floor), rim(30, 0, 2.5, 20, blind, top)
    tip_edge, drilled_mouth = rim(50, 0, 3, 10, tip, drilled), rim(50, 0, 3, 20, drilled, top)
    boss_foot, boss_rim = rim(80, 0, 15, 20, boss, top), rim(80, 0, 15, 30, boss, boss_top)
    bores = [rim(80, 0, 5, 0, bore, under), rim(80, 0, 5, 30, bore, boss_top)]

    def called(kind, obj):
        return td._open_ends(SimpleNamespace(kind=kind, obj=obj), "it")[0]

    assert called("face", through) == ends == called("edge", ends[0]) and called("edge", ends[1]) == ends[::-1]  # the one given first
    assert called("face", blind) == called("edge", bottom) == called("face", floor) == called("edge", mouth) == [mouth]  # from the bottom it reads THRU
    assert called("face", drilled) == called("face", tip) == called("edge", tip_edge) == [drilled_mouth]
    assert called("face", boss_top) == bores  # the one hole in it
    # a chamfer at the mouth of a blind hole is one more edge to ask, whatever is given
    plate, sunk, cone = Face(20, [(100, 0, 5.7)]), Face(wall=(100, 0, 5)), Face(wall=(100, 0, 5.7), point=True)
    cone.GetClosestPointOn = lambda x, y, z: (x + (5 if z < 20 else 5.7), y, z)
    rim(100, 0, 5, 0, sunk, Face(0))
    inner, outer = rim(100, 0, 5, 19.3, sunk, cone), rim(100, 0, 5.7, 20, cone, plate)
    assert called("face", sunk) == [inner, outer] == called("edge", inner) and set(map(id, called("edge", outer))) == set(map(id, called("face", cone))) == {id(inner), id(outer)}
    # a hole that goes through with a chamfer at both ends: only the edge of the bore at one of them reads THRU, so all are asked
    pipe, upper, lower = Face(wall=(120, 0, 5)), Face(wall=(120, 0, 5.7), point=True), Face(wall=(120, 0, 5.7), point=True)
    upper.GetClosestPointOn = lambda x, y, z: (x + (5 if z < 20 else 5.7), y, z)
    lower.GetClosestPointOn = lambda x, y, z: (x + (5 if z > 0 else 5.7), y, z)
    four = [rim(120, 0, 5.7, 20, upper, Face(20, [(120, 0, 5.7)])), rim(120, 0, 5, 19.3, upper, pipe), rim(120, 0, 5, 0.7, pipe, lower), rim(120, 0, 5.7, 0, lower, Face(0, [(120, 0, 5.7)]))]
    for kind, obj in (*(("edge", e) for e in four), ("face", pipe), ("face", upper), ("face", lower), ("face", four[3].GetTwoAdjacentFaces2()[1])):
        found = called(kind, obj)
        assert len(found) == 4 and set(map(id, found)) == set(map(id, four)) and (kind == "face" or found[0] is obj)
        assert {id(found[i]) for i in td._bore(found)} == {id(four[1]), id(four[2])}  # it goes through, and has chamfers
    assert len(td._bore([inner, outer])) == 1 and td._bore(ends) == [0, 1]
    inches = False
    monkeypatch.setattr(td, "_in_inches", lambda doc: inches)
    assert td._sink(None, rim(0, 0, 0.0057, 0, upper, plate)) == "⌵Ø11.40 X 90°" and td._sink(None, ends[0]) is None
    inches = True
    assert td._sink(None, rim(0, 0, 0.0057, 0, upper, plate)) == "⌵Ø0.449 X 90°"
    for kind, obj in (("face", boss), ("edge", boss_rim), ("edge", boss_foot)):
        with pytest.raises(SwError, match="it is not a hole"):
            called(kind, obj)
    for flat in (top, under):
        with pytest.raises(SwError, match="several holes in it"):
            called("face", flat)


@pytest.mark.parametrize("wall, flat, circle", [
    ((0.03, 0.05, -0.03, 0, -1, 0, 0.005), (0, 1, 0, 0.1, 0.03, 0.2), [0.03, 0.03, -0.03, 0, -1, 0, 0.005]),  # a hole down from y = 30
    ((0.03, 0.05, -0.03, 0, 1, 0, 0.005), (0.6, 0.8, 0, 0, 0, 0), None),  # an ellipse on a slope
    (None, (0, 1, 0, 0, 0, 0), None), ((0, 0, 0, 0, 1, 0, 0.005), None, None)])
def test_the_rim_a_cut_both_ways_starts_from_is_round(monkeypatch, wall, flat, circle):
    """SolidWorks keeps it as a curve on the wall of the hole, not as a circle."""
    monkeypatch.setattr(SW, "cast", lambda obj, iface: obj)
    monkeypatch.setattr(SW, "cast_all", lambda objs, iface: list(objs))

    def face(cylinder, plane):
        surface = SimpleNamespace(IsCylinder=lambda: cylinder is not None, IsPlane=lambda: plane is not None, CylinderParams=cylinder, PlaneParams=plane)
        return SimpleNamespace(GetSurface=lambda: surface)

    curve = SimpleNamespace(IsCircle=lambda: False, IsLine=lambda: False)
    edge = SimpleNamespace(GetCurve=lambda: curve, GetTwoAdjacentFaces2=lambda: (face(None, flat), face(wall, None)))
    assert td._circle(edge) == (circle if circle is None else pytest.approx(circle))


class Turned:
    """A face round the axis z of a hole, from (radius, z) to (radius, z) in mm; `ball` makes it the hollow end of a ball cutter."""

    ConeParams = (0, 0, 0, 0, 0, 1, 0, math.radians(45))

    def __init__(self, a, b, ball=False):
        self.a, self.b, self.ball, self.edges = a, b, ball, []

    def GetSurface(self): return self
    def IsCylinder(self): return self.a[0] == self.b[0]
    def IsPlane(self): return self.a[1] == self.b[1]
    def IsCone(self): return not self.ball and not self.IsCylinder() and not self.IsPlane()
    def FaceInSurfaceSense(self): return True
    def GetEdges(self): return self.edges

    def GetClosestPointOn(self, x, y, z):  # to a point of the axis
        (r, h), (r2, h2) = self.a, self.b
        if self.ball:
            return (r / 1000, 0, h / 1000) if z * 1000 >= h else (0, 0, (h - r) / 1000)
        way = (r2 - r, h2 - h)
        k = max(0, min(1, (-r * way[0] + (z * 1000 - h) * way[1]) / (way[0] ** 2 + way[1] ** 2)))
        return ((r + k * way[0]) / 1000, 0, (h + k * way[1]) / 1000)

    def crossed(self, r):
        """At which height a line beside the axis goes through."""
        (r1, h1), (r2, h2) = self.a, self.b
        return h1 + (r - r1) / (r2 - r1) * (h2 - h1) if r1 != r2 and min(r1, r2) <= r <= max(r1, r2) else None


def turned(points, ball=False, halves=False):
    """The faces of a hole given by its section, from the flat face around its mouth inwards; the last one can be a ball end, and
    the round ones can come in two halves."""
    rows = []
    for _ in range(1 + halves):
        rows.append([Turned(a, b, ball and i == len(points) - 2) for i, (a, b) in enumerate(zip(points, points[1:]))])
        rows[-1] = [rows[0][i] if f.IsPlane() else f for i, f in enumerate(rows[-1])]
        for (r, h), f, g in zip(points[1:], rows[-1], rows[-1][1:]):
            circle = SimpleNamespace(IsCircle=lambda: True, CircleParams=(0, 0, h / 1000, 0, 0, 1, r / 1000))
            edge = SimpleNamespace(GetCurve=lambda circle=circle: circle, GetTwoAdjacentFaces2=lambda f=f, g=g: (f, g), GetBody=lambda: "body", at=(r, h))
            f.edges.append(edge)
            g.edges.append(edge)
    return list(dict.fromkeys(f for row in rows for f in row))


MOUTH, PLAIN = [(30, 30), (5.7, 30), (5, 29.3)], [(30, 30), (5, 30)]
GROOVE = [(5, 27), (5.5, 27), (5.5, 25.9), (5, 25.9)]
AWAY = [(5, 0.7), (5.7, 0), (30, 0)]


@pytest.fixture
def bored(monkeypatch):
    """Calls out a hole made of such faces, given one of them or a rim by its (radius, height); what SolidWorks writes from
    each rim that can be seen is a table, line / line, and the answer has the text on the sheet. `call.made` counts them."""
    monkeypatch.setattr(SW, "cast", lambda obj, iface: obj)
    monkeypatch.setattr(SW, "try_cast", lambda obj, iface: obj if obj != "edge" else None)
    monkeypatch.setattr(SW, "cast_all", lambda objs, iface: list(objs or []))
    monkeypatch.setattr(SolidWorks, "app", SimpleNamespace(IsSame=lambda a, b: int(a is b)))
    monkeypatch.setattr(SolidWorks, "C", SimpleNamespace(swDimensionTextCalloutAbove="above", swDimensionTextPrefix="prefix", swDimensionTextSuffix="suffix", swDetailingDimTrailingZero=15, swDimRemoveTrailingZeroes=2))
    monkeypatch.setattr(td, "_as_shown", lambda v: contextlib.nullcontext("model"))
    monkeypatch.setattr(td, "_in_inches", lambda doc: False)
    monkeypatch.setattr(td, "_written_in", lambda doc, dd, angular: call.unit)
    monkeypatch.setattr(td.g, "component_of", lambda ref: None)
    monkeypatch.setattr(td.g, "placement", lambda model, component: None)
    monkeypatch.setattr(td, "_shown_text", lambda ann: ann.text())
    there, picked = [], []
    monkeypatch.setattr(td, "_delete", lambda doc, ann: there.remove(ann))
    monkeypatch.setattr(td, "_view_dims", lambda v: [("RD1", d, None) for d in there])

    class Callout:
        """In parts as SolidWorks keeps it: the last line is the value with what stands around it, the others are text above."""

        def __init__(self, written):
            *above, last = td._tagged(written).split(" / ")
            before, self.value, after = re.fullmatch(r"(\D*)([\d.]+)(.*)", last).groups()
            self.parts = {"above": "\r\n".join(above), "prefix": before, "suffix": after}
            self.ShowDimensionValue = " THRU ALL" not in written and " ↧" not in written  # those of the Hole Wizard have spaces
            there.append(self)
            call.made += 1

        def text(self): return td._as_shown_text(self.parts["above"].replace("\r\n", "\n") + "\n" * bool(self.parts["above"]) + self.parts["prefix"] + self.value + self.parts["suffix"])
        def GetText(self, part): return self.parts[part]
        def SetText(self, part, text):
            assert part != "above" or "\r\n" not in self.parts[part]  # SolidWorks would write its own again
            self.parts[part] = text if call.takes else ""

        def GetPrimaryPrecision2(self): return 2
        def GetUseDocUnits(self): return False
        def GetFractionValue(self): return 64
        def IsHoleCallout(self): return "<MOD-DIAM>" in self.parts["prefix"]
        def GetAnnotation(self): return self
        def GetPosition(self): return (0.1, 0.2, 0.0)

    def call(faces, given, writes, hits=None):
        def meets(doc, bodies, rays):
            for i, (start, way) in enumerate(rays):
                for f in faces:
                    at = f.crossed(math.hypot(*start[:2]) * 1000)
                    if at is not None and (at / 1000 - start[2]) * way[2] > 0:
                        yield i, [*start[:2], at / 1000], f

        monkeypatch.setattr(tools_select, "ray_hits", hits or meets)
        there.clear()
        call.made = 0
        obj, kind = (given, "face") if isinstance(given, Turned) else (next(e for f in faces for e in f.edges if e.at == given), "edge")
        monkeypatch.setattr(td.g, "resolve", lambda model, ref: SimpleNamespace(kind=kind, obj=obj))
        doc = SimpleNamespace(ClearSelection2=lambda all: True, SetPickMode=lambda: None, Extension=SimpleNamespace(GetUserPreferenceInteger=lambda which, option: call.zeros))
        view = SimpleNamespace(Name="V", SelectEntity=lambda e, append: e.at in writes and not picked.append(e.at))
        try:
            out = td._hole_callout(doc, SimpleNamespace(AddHoleCallout2=lambda x, y, z: Callout(writes[picked[-1]])), view, "it", [100, 200])
        except SwError:
            assert not there
            raise
        assert len(there) == 1
        return {**out, "text": out["text"].replace("\n", " / ")}

    call.unit, call.zeros, call.takes = (1.0, "mm"), 1, True
    return call


SUNK = " / ⌵Ø11.40 X 90°"


@pytest.mark.parametrize("points, given, writes, text, notes, made", [
    # through a boss and its plate SolidWorks writes THRU from one end and a depth from the other
    ([*PLAIN, (5, 0), (30, 0)], (5, 30), {(5, 30): "Ø10.00↧30.00", (5, 0): "Ø10.00 THRU"}, "Ø10.00 THRU", [], 2), ([*PLAIN, (5, 0), (30, 0)], (5, 30), {(5, 30): "Ø10.00 THRU", (5, 0): "Ø10.00↧30.00"}, "Ø10.00 THRU", [], 1),
    ([*PLAIN, (5, 0), (30, 0)], (5, 30), {(5, 30): "Ø10.00↧30.00"}, "Ø10.00 THRU", ["the depth 30.00 for Ø10.00; THRU stands in its place"], 1),
    ([*PLAIN, (5, 20), (0, 20)], (5, 30), {(5, 30): "Ø10.00↧10.00"}, "Ø10.00↧10.00", [], 1), ([*PLAIN, (5, 0), (30, 0)], (5, 30), dict.fromkeys([(5, 30), (5, 0)], "Ø6.6 THRU ALL ⌴Ø11.00 ↧6.40"), "Ø6.6 THRU ALL ⌴Ø11.00 ↧6.40", [], 2),
    # a chamfer at the mouth, as SolidWorks was seen to write it: the outer rim has the depth of the hole, but no thread
    ([*MOUTH, (5, 10), (0, 10)], (5, 29.3), {(5, 29.3): "Ø10.00↧19.30", (5.7, 30): f"Ø10.00↧20.00{SUNK}"}, "Ø10.00↧20.00" + SUNK, [], 2),
    ([*MOUTH, (5, 10), (0, 10)], (5, 29.3), {(5, 29.3): "Ø10.00↧19.30"}, "Ø10.00↧20.00", ["wrote the depth 19.30 for Ø10.00; the depth 20.00 stands"], 1),
    ([*MOUTH, (5, 10), (0, 10)], (5.7, 30), {(5, 29.3): "Ø5.00 ↧12.00 M6 - 6H ↧12.00", (5.7, 30): "Ø5.00↧12.00 / ⌵Ø6.40 X 90°"}, "Ø5.00 ↧12.00 M6 - 6H ↧12.00", ["does not give the chamfer ⌵Ø6.40 X 90°"], 2),
    ([*MOUTH, (5, 10), (0, 10)], (5.7, 30), {(5.7, 30): "7.00", (5, 29.3): "Ø10.00↧20.00"}, "Ø10.00↧20.00", ["does not give the chamfer ⌵Ø11.40 X 90°"], 2),
    # what SolidWorks was seen to write for a hole of 10 mm through a plate of 30: from the rim of its chamfer, from the edge below that ...
    *(([*MOUTH, (5, 0), (30, 0)], given, {(5.7, 30): f"Ø10.00↧30.00{SUNK}", (5, 29.3): "Ø10.00 THRU", (5, 0): "Ø10.00↧29.30"}, "Ø10.00 THRU", notes, made)
      for given, notes, made in (((5.7, 30), ["does not give the chamfer ⌵Ø11.40 X 90°"], 2), ((5, 29.3), [], 1), ((5, 0), [], 2))),
    # ... with the chamfer where the drill came out ...
    *(([*PLAIN, *AWAY], given, {(5.7, 0): "Ø11.40↧0.70", (5, 30): "Ø10.00 THRU", (5, 0.7): "Ø10.00↧29.30"}, "Ø10.00 THRU", notes, made)
      for given, notes, made in (((5.7, 0), ["does not give the chamfer ⌵Ø11.40 X 90°"], 3), ((5, 0.7), [], 2))),
    # ... and at both ends, where none of the four reads THRU
    *(([*MOUTH, *AWAY], given, {(5.7, 30): f"Ø10.00↧29.30{SUNK}", (5, 29.3): "Ø10.00↧28.60", (5, 0.7): "Ø10.00↧28.60", (5.7, 0): "Ø11.40↧0.70"}, "Ø10.00 THRU", ["depth 28.60", *notes], 4)
      for given, notes in (((5.7, 30), ["does not give the chamfer ⌵Ø11.40 X 90°"]), ((5.7, 0), ["does not give the chamfer ⌵Ø11.40 X 90°"]), ((5, 29.3), []))),
    # a tapped one keeps its thread, and the text of a Hole Wizard hole is SolidWorks' own
    ([*MOUTH, (5, 0), (30, 0)], (5.7, 30), {(5.7, 30): "Ø5.00↧30.00 / ⌵Ø6.40 X 90°", (5, 29.3): "Ø5.00 THRU ALL M6 - 6H THRU ALL", (5, 0): "Ø5.00 THRU ALL M6 - 6H THRU ALL"}, "Ø5.00 THRU ALL M6 - 6H THRU ALL",
     ["does not give the chamfer ⌵Ø6.40 X 90°"], 2),
    ([*MOUTH, (5, 0), (30, 0)], (5, 29.3), {(5.7, 30): "Ø5.00↧30.00 / ⌵Ø6.40 X 90°", (5, 29.3): "Ø5.00 ↧29.30 M6 - 6H ↧29.30", (5, 0): "Ø5.00 ↧29.30 M6 - 6H ↧29.30"}, "Ø5.00 ↧29.30 M6 - 6H ↧29.30", [], 3)])
def test_the_callout_that_stays(bored, points, given, writes, text, notes, made):
    """Of what SolidWorks writes from the rims of a hole one callout stays, the best there is, and what is wrong in it is put right."""
    out = bored(turned(points), given, writes)
    assert out["text"] == text and bored.made == made, (out, bored.made)
    assert all(n in out["note"] for n in notes) if notes else "note" not in out, out
    assert ("stands in its place" in out.get("note", "")) is any("depth" in n for n in notes)


RING, RELIEF = [(10, 37), (10.5, 37), (10.5, 35.9), (10, 35.9)], [(10, 22), (10.5, 22), (10.5, 20)]
SEAT, SEAT_MOUTH, STEP = [(30, 40), (10, 40)], [(30, 40), (10.7, 40), (10, 39.3)], [(7.5, 20), (7.5, 0), (30, 0)]
SUNK_20, LOOK = " / ⌵Ø21.40 X 90°", "Look at it again whenever the hole changes: that text does not follow the model."
WALL = {(5, 40): "Ø10.00 THRU", (5, 30): "Ø10.00 THRU", (15, 30): "Ø30.00↧15.00", (15, 15): "Ø10.00↧25.00 / ⌴Ø30.00↧15.00"}


@pytest.mark.parametrize("points, given, writes, text, notes", [  # as recorded from every rim of a plate 40 thick
    # a seat for a bearing over a smaller hole: SolidWorks gives that the thickness of the plate as its depth, and in the callout that has
    # the chamfer as well it does so again with every rebuild
    ([*SEAT_MOUTH, (10, 20), *STEP], [(10.7, 40), (10, 39.3), (10, 20), 1, 2, 3], (seat := {(10.7, 40): f"Ø15.00↧40.00 / Ø20.00↧20.00{SUNK_20}", (10, 39.3): "Ø15.00↧39.30 / ⌴Ø20.00↧19.30",
      (7.5, 20): "Ø15.00 THRU", (10, 20): "Ø20.00↧19.30", (7.5, 0): "Ø15.00"}), "Ø15.00 THRU / ⌴Ø20.00↧20.00", ["goes through, though SolidWorks wrote the depth 39.30 for Ø15.00; THRU", "depth 19.30 for Ø20.00", LOOK]),
    ([*SEAT_MOUTH, (10, 20), *STEP], [(7.5, 20), (7.5, 0), 4], seat, "Ø15.00 THRU", []),
    # with a second step no callout with all of them can be put right, and each hole has its own
    (steps := [(30, 40), (12.7, 40), (12, 39.3), (12, 35), (9, 35), (9, 25), (5, 25), (5, 0), (30, 0)], [(12.7, 40), (12, 35), 2, 3], (three := {(12.7, 40): "Ø10.00↧40.00 / Ø18.00↧15.00 / Ø24.00↧5.00 / ⌵Ø25.40 X 90°",
      (12, 39.3): "Ø10.00↧39.30 / Ø18.00↧14.30 / ⌴Ø24.00↧4.30", (12, 35): "Ø24.00↧4.30", (9, 35): "Ø10.00↧35.00 / ⌴Ø18.00↧10.00", (9, 25): "Ø18.00↧10.00", (5, 25): "Ø10.00 THRU", (5, 0): "Ø10.00"}),
     "Ø24.00↧5.00", ["depth 4.30 for Ø24.00", "a hole of Ø18.00, which is not in this callout"]),
    (steps, [(9, 35), 4, 5], three, "Ø10.00 THRU / ⌴Ø18.00↧10.00", ["depth 35.00 for Ø10.00", "from the floor of the wider hole in front of it, which is 5.00 deep"]), (steps, [(5, 0), 6], three, "Ø10.00 THRU", []),
    # the same with a groove for a ring, without a chamfer, and with a relief at the shoulder
    ([*SEAT_MOUTH, *RING, (10, 20), *STEP], [(10.7, 40), (10, 39.3), (10, 37), (10.5, 37), (10.5, 35.9), (10, 35.9), (10, 20), *range(1, 8)], {(10.7, 40): f"Ø20.00 THRU{SUNK_20}", (10, 39.3): "Ø20.00 THRU", (10, 37): "Ø20.00↧2.30",
      (10.5, 37): "Ø15.00↧37.00 / Ø20.00↧17.00 / ⌴Ø21.00↧1.10", (10, 35.9): "Ø15.00↧35.90 / ⌴Ø20.00↧15.90", (10.5, 35.9): "Ø20.00↧3.40 / ⌴Ø21.00↧1.10", (7.5, 20): "Ø15.00 THRU", (10, 20): "Ø20.00", (7.5, 0): "Ø15.00"},
     f"Ø20.00↧20.00{SUNK_20}", ["The hole is blind, though SolidWorks wrote THRU for Ø20.00; the depth 20.00", LOOK, "a hole of Ø15.00, which is not in this callout"]),
    ([*SEAT, *RING, (10, 20), *STEP], [(10, 40), (10, 20), 1, 5, 6], {(10, 40): "Ø20.00 THRU", (10, 37): "Ø20.00 THRU", (10, 35.9): "Ø15.00↧35.90 / ⌴Ø20.00↧15.90", (7.5, 20): "Ø15.00 THRU", (10, 20): "Ø20.00"}, "Ø20.00↧20.00", ["blind"]),
    ([*SEAT_MOUTH, *RELIEF, *STEP], [(10.7, 40), (10, 39.3), (10, 22), (10.5, 22), (10.5, 20), 1, 2, 3, 4, 5], {(10.7, 40): f"Ø20.00 THRU{SUNK_20}", (10, 39.3): "Ø20.00 THRU", (10, 22): "Ø20.00↧17.30", (7.5, 20): "Ø15.00 THRU"},
     f"Ø20.00↧20.00{SUNK_20}", ["blind"]),
    ([*SEAT_MOUTH, *RELIEF, (0, 20)], [(10.7, 40), (10, 22), 2, 4, 5], {(10.7, 40): f"Ø20.00 THRU{SUNK_20}", (10, 39.3): "Ø20.00 THRU", (10, 22): "Ø20.00↧17.30"}, f"Ø20.00↧20.00{SUNK_20}", ["blind"]),
    # and with a blind hole in its floor
    ([*SEAT_MOUTH, *RING, (10, 20), (4, 20), (4, 12), (0, 12)], [(10.7, 40), 2, 6], {(10.7, 40): f"Ø20.00 THRU{SUNK_20}", (10, 39.3): "Ø20.00 THRU", (10, 35.9): "Ø8.00↧23.90 / ⌴Ø20.00↧15.90"}, f"Ø20.00↧20.00{SUNK_20}", ["blind", "a hole of Ø8.00, which"]),
    ([*SEAT_MOUTH, *RING, (10, 20), (4, 20), (4, 12), (0, 12)], [(4, 20), (4, 12), 8, 9], {(4, 20): "Ø8.00↧8.00", (4, 12): "Ø8.00"}, "Ø8.00↧8.00", ["in front of it, which is 20.00 deep"]),
    # two equal seats, one from either side: from below SolidWorks takes the far one for a hole of its own
    ([*SEAT_MOUTH, (10, 30), (7.5, 30), (7.5, 10), (10, 10), (10, 0.7), (10.7, 0), (30, 0)], [(10.7, 40), (10, 39.3), (10, 30), 1, 2, 3], (both := {(10.7, 40): f"Ø15.00 THRU / Ø20.00↧10.00{SUNK_20}", (10, 39.3): "Ø15.00 THRU / ⌴Ø20.00↧9.30",
      (7.5, 30): "Ø15.00 THRU", (7.5, 10): "Ø15.00", (10, 10): "Ø20.00↧9.30", (10, 0.7): "Ø20.00↧38.60 / Ø15.00↧29.30 / ⌴Ø20.00↧9.30", (10.7, 0): "Ø21.40↧0.70"}), f"Ø15.00 THRU / Ø20.00↧10.00{SUNK_20}", []),
    ([*SEAT_MOUTH, (10, 30), (7.5, 30), (7.5, 10), (10, 10), (10, 0.7), (10.7, 0), (30, 0)], [(10.7, 0), (10, 0.7), (10, 10), 6], both, "Ø20.00↧10.00", ["depth 9.30", "a hole of Ø15.00, which is not in this callout"]),
    # a counterbore
    ([(30, 40), (9.7, 40), (9, 39.3), (9, 32), (5, 32), (5, 0), (30, 0)], [(9.7, 40), (9, 39.3), 2, 3], {(9.7, 40): "Ø10.00↧40.00 / Ø18.00↧8.00 / ⌵Ø19.40 X 90°", (9, 39.3): "Ø10.00↧39.30 / ⌴Ø18.00↧7.30", (5, 32): "Ø10.00 THRU"},
     "Ø10.00 THRU / ⌴Ø18.00↧8.00", ["depth 39.30 for Ø10.00", "depth 7.30 for Ø18.00"]),
    ([(30, 40), (9, 40), (9, 32), (5, 32), (5, 0), (30, 0)], [(9, 40), (9, 32), 1, 2], {(9, 40): "Ø10.00↧40.00 / ⌴Ø18.00↧8.00", (5, 32): "Ø10.00 THRU", (9, 32): "Ø18.00 THRU", (5, 0): "Ø10.00"}, "Ø10.00 THRU / ⌴Ø18.00↧8.00", ["depth 40.00 for Ø10.00"]),
    # through a wall into a closed chamber, which is no depth of that hole, but a relief at its end is
    ([(30, 40), (5, 40), (5, 30), (15, 30), (15, 15), (0, 15)], [(5, 40), (5, 30), 1], WALL, "Ø10.00 THRU", ["opens into a wider space that ends 25.00 from"]),
    ([(30, 40), (5.7, 40), (5, 39.3), (5, 30), (15, 30), (15, 15), (0, 15)], [(5.7, 40), (5, 39.3), (5, 30), 2], {**WALL, (5.7, 40): f"Ø10.00 THRU{SUNK}", (5, 39.3): "Ø10.00 THRU", (5, 30): "Ø10.00↧9.30"}, "Ø10.00 THRU", ["ends 25.00 from"]),
    ([(30, 40), (5, 40), (5, 22), (5.5, 22), (5.5, 20), (0, 20)], [(5, 40), (5, 22), 1, 3], {(5, 40): "Ø10.00 THRU", (5, 22): "Ø10.00 THRU", (5.5, 22): "Ø11.00↧2.00", (5.5, 20): "Ø10.00↧20.00 / ⌴Ø11.00↧2.00"}, "Ø10.00↧20.00", ["blind"])])
def test_stepped_and_relieved_holes(bored, points, given, writes, text, notes):
    for halves in (False, True):
        faces = turned(points, halves=halves)
        for it in given:  # a rim, or the number of a face
            out = bored(faces, faces[it] if isinstance(it, int) else it, writes)
            assert out["text"] == text and all(n in out.get("note", "") for n in notes) and ("stands in its place" in out.get("note", "")) is any(w in n for n in notes for w in ("depth", "blind")), (halves, it, out)


@pytest.mark.parametrize("points, writes, text, says", [
    # recorded: with a groove inside, SolidWorks writes THRU for a blind hole from its mouth, and other depths from the groove
    ([*MOUTH, *GROOVE, (5, 10), (0, 10)], {(5.7, 30): "Ø10.00 THRU / ⌵Ø11.40 X 90°", (5, 29.3): "Ø10.00 THRU", (5, 27): "Ø10.00↧2.30", (5, 25.9): "Ø10.00↧15.90"},
     "Ø10.00↧20.00 / ⌵Ø11.40 X 90°", "hole is blind"),
    ([*PLAIN, *GROOVE, (5, 10), (0, 10)], {(5, 30): "Ø10.00 THRU", (5, 27): "Ø10.00 THRU", (5, 25.9): "Ø10.00↧15.90"}, "Ø10.00↧20.00", "hole is blind"),
    ([*PLAIN, *GROOVE, (5, 10), (0, 7)], {(5, 30): "Ø10.00 THRU", (5, 27): "Ø10.00 THRU", (5, 25.9): "Ø10.00↧15.90"}, "Ø10.00↧20.00", "hole is blind"),  # to where the point begins
    ([*MOUTH, *GROOVE, *AWAY], {(5.7, 30): "Ø10.00 THRU / ⌵Ø11.40 X 90°", (5, 29.3): "Ø10.00 THRU", (5, 27): "Ø10.00↧2.30", (5, 25.9): "Ø10.00↧25.20", (5.7, 0): "Ø11.40↧0.70"},
     "Ø10.00 THRU", ""),
    ([*PLAIN, *GROOVE, (5, 0), (30, 0)], {(5, 27): "Ø10.00↧2.30", (5, 25.9): "Ø10.00↧25.90", (5, 0): "Ø10.00 THRU"}, "Ø10.00 THRU", ""),  # seen from below
    # recorded for a blind hole with a chamfer: right from the outer rim
    ([*MOUTH, (5, 10), (0, 10)], {(5.7, 30): "Ø10.00↧20.00 / ⌵Ø11.40 X 90°", (5, 29.3): "Ø10.00↧19.30", (5, 10): "Ø10.00↧19.30"}, "Ø10.00↧20.00 / ⌵Ø11.40 X 90°", ""),
    ([*MOUTH, (5, 13), (5.5, 13), (5.5, 10), (0, 10)], {(5.7, 30): "Ø10.00↧20.00 / ⌵Ø11.40 X 90°", (5, 29.3): "Ø10.00↧19.30", (5, 13): "Ø10.00 THRU"}, "Ø10.00↧20.00 / ⌵Ø11.40 X 90°", ""),
    # and for one that goes through with chamfers at both ends
    ([*MOUTH, *AWAY], {(5.7, 30): "Ø10.00↧29.30 / ⌵Ø11.40 X 90°", (5, 29.3): "Ø10.00↧28.60", (5, 0.7): "Ø10.00↧28.60", (5.7, 0): "Ø11.40↧0.70"}, "Ø10.00 THRU", "depth 28.60")])
def test_a_hole_reads_the_same_from_all_its_faces(bored, points, writes, text, says):
    """Whichever face or edge of a hole is given, the sheet has its depth from the mouth when it is blind, and THRU when it is not."""
    for halves in (False, True):
        faces = turned(points, halves=halves)
        inside = [f for f in faces if f.IsCylinder() or f.IsCone()] + [f for f in faces if f.IsPlane() and f.a[0] < 6 and f.b[0] < 6]
        for given in [*inside, *(p for p in points[1:-1])]:
            out = bored(faces, given, writes)
            assert out["text"] == text and says in out.get("note", ""), (halves, getattr(given, "a", given), out)
            assert ("stands in its place" in out.get("note", "")) is bool(says), out


def test_the_depth_ends_where_the_wall_does(bored):
    """As SolidWorks has it for a floor with a rounded corner, but from the top of a rounded mouth, where it has it from the wall."""
    corner = turned([*PLAIN, (5, 11), (4, 10), (0, 10)])
    corner[2].IsCone = lambda: False
    for given in (corner[1], (5, 30), (5, 11), (4, 10)):
        out = bored(corner, given, {(5, 30): "Ø10.00↧19.00", (5, 11): "Ø10.00 THRU", (4, 10): "Ø8.00"})
        assert out["text"] == "Ø10.00↧19.00" and "note" not in out, given
    for through in (False, True):
        mouth = turned([(30, 30), (6, 30), (5, 29), *([(5, 1), (6, 0), (30, 0)] if through else [(5, 10), (0, 10)])])
        for f in mouth:
            f.IsCone = lambda: False
        for given in (mouth[2], (6, 30), (5, 29)):  # its outer rim is no hole to SolidWorks
            out = bored(mouth, given, {(6, 30): "12.00", (5, 29): "Ø10.00↧28.00" if through else "Ø10.00↧19.00", (5, 1): "Ø10.00↧28.00", (5, 10): "Ø10.00↧19.00", (6, 0): "12.00"})
            assert out["text"] == ("Ø10.00 THRU" if through else "Ø10.00↧20.00") and "stands in its place" in out["note"], given


@pytest.mark.parametrize("unit, zeros, points, writes, text, says", [  # as recorded, but for the depth in feet
    # without the zeros the 20 from the chamfer's inner rim is 20.00, and no rounded 20.30
    ((1.0, "mm"), 2, (seat := [(30, 40), (10.3, 40), (10, 39.7), (10, 19.7), (7.5, 19.7), (7.5, 0), (30, 0)]), {(10.3, 40): "Ø15↧40 / Ø20↧20.3 / ⌵Ø20.6 X 90°", (10, 39.7): "Ø15↧39.7 / ⌴Ø20↧20"}, "Ø15 THRU / ⌴Ø20↧20.30", "depth 20 for Ø20.00"),
    (None, 1, seat, {(10.3, 40): 'Ø19/32"↧1 37/64" / Ø25/32"↧51/64" / ⌵Ø0.81 X 90°', (10, 39.7): 'Ø19/32"↧1 9/16" / ⌴Ø0.79↧25/32"'}, 'Ø19/32" THRU / ⌴Ø0.79↧0.799"', 'depth 1 9/16" for Ø0.591"'),
    (None, 1, [*PLAIN, (5, 10), (0, 10)], {(5, 30): 'Ø0.39↧25/32"'}, 'Ø0.39↧25/32"', ""), (None, 1, [*PLAIN, (5, -300), (0, -300)], {(5, 30): "Ø0.39↧1'-1\""}, "Ø0.39↧1'-1\"", "were not checked"),
    ((1.0, "mm"), 1, [*PLAIN, (5, 10), (0, 10)], {(5, 30): "Ø10.00↧20.00[0.79]"}, "Ø10.00↧20.00[0.79]", ""), ((1.0, "mm"), 1, [*PLAIN, (5, 0), (30, 0)], {(5, 30): "Ø10.00↧30.00[1.18]"}, "Ø10.00 THRU", "depth 30.00 for")])
def test_depths_in_other_units_and_forms(bored, unit, zeros, points, writes, text, says):
    bored.unit, bored.zeros = unit, zeros
    out = bored(turned(points), points[1], writes)
    assert out["text"] == text and says in out.get("note", "") and bool(says) is ("note" in out), out


def test_a_callout_that_stays_wrong_is_taken_off(bored):
    bored.takes = False
    with pytest.raises(SwError, match=r"did not take the right text \(THRU\), so it was taken off again"):
        bored(turned([*PLAIN, (5, 0), (30, 0)]), (5, 30), {(5, 30): "Ø10.00↧30.00"})


def test_edges_beside_a_hole(bored):
    """The rounded edge of a boss is none of the hole in it, the island in a groove is no hole behind it, and a wall can have no round edge."""
    boss = turned([(30, 20), (15, 20), (15, 29), (14, 30), (5, 30), (5, 0), (30, 0)])
    boss[1].FaceInSurfaceSense = boss[2].IsCone = lambda: False
    for given, message in (((14, 30), "ordinary dimension instead of a hole callout"), ((15, 29), "is not a hole")):
        with pytest.raises(SwError, match=message):
            bored(boss, given, {(14, 30): "28.00", (15, 29): "Ø30.00↧9.00", (5, 30): "Ø10.00 THRU"})
    ring = turned([(30, 40), (13, 40), (13, 38), (11, 38), (11, 40), (0, 40)])
    ring[3].FaceInSurfaceSense = lambda: False
    assert "note" not in bored(ring, (13, 40), {(13, 40): "Ø26.00↧2.00"})
    across = Turned((5, 30), (5, 0))  # through a round bar
    with pytest.raises(SwError, match="no round edge at an open end"):
        td._open_ends(SimpleNamespace(kind="face", obj=across), "it")


def test_what_else_is_in_the_plate_is_not_read(bored):
    """Reading all edges of the face around a hole takes minutes on a plate with many."""
    faces = turned([*PLAIN, (5, 0), (30, 0)])
    for face in (faces[0], faces[-1]):
        face.edges += [SimpleNamespace(GetCurve=refused)] * 50
    assert bored(faces, faces[1], {(5, 30): "Ø10.00↧30.00", (5, 0): "Ø10.00 THRU"})["text"] == "Ø10.00 THRU"


def refused(*args):
    raise pywintypes.com_error(-2147467259, "no", None, None)


def test_the_ends_of_a_hole(bored, monkeypatch):
    """A ball end closes a hole; one that crosses a gap ends in the part behind it, but a hole of another size there is its own;
    what is behind a hole does not close it."""
    ball = turned([*PLAIN, (5, 15), (0, 10)], ball=True)
    out = bored(ball, ball[1], {(5, 30): "Ø10.00↧20.00", (5, 15): "Ø10.00 THRU"})
    assert out["text"] == "Ø10.00↧20.00" and "were not checked" in out["note"]
    lug = [*MOUTH, (5, 18), (30, 18)]
    writes = {(5.7, 30): "Ø10.00↧12.00 / ⌵Ø11.40 X 90°", (5, 29.3): "Ø10.00 THRU", (5, 18): "Ø10.00↧11.30"}  # as recorded
    for behind, text, note in (([(30, 12), (5, 12), (5, 5), (0, 5)], "Ø10.00↧12.00 / ⌵Ø11.40 X 90°", "beyond a gap and ends 25.00 from"), ([(30, 12), (2, 12), (2, 5), (0, 5)], "Ø10.00 THRU", ""),
                               ([(30, 12), (5, 12), (5, 0), (30, 0)], "Ø10.00 THRU", ""), ([(30, 12), (0, 12)], "Ø10.00 THRU", "")):
        faces = turned(lug)
        for given in (faces[2], (5, 18), (5, 29.3)):
            out = bored([*faces, *turned(behind)], given, writes)
            assert out["text"] == text and note in out.get("note", "") and ("note" in out) is bool(note), (behind, out)

    faces = turned([*PLAIN, (5, 0), (30, 0)])  # what cannot be told ends no call: what SolidWorks wrote stays, with a word on that
    for hits, broken in ((refused, None), (lambda *a: [(0, [1, 1, 1], "edge")], None), (None, (td._Hole, "_way")), (None, (td, "_figure"))):
        with monkeypatch.context() as odd:
            if broken:
                odd.setattr(*broken, refused)
            out = bored(faces, (5, 30), {(5, 30): "Ø10.00↧30.00"}, hits)
        assert out["text"] == "Ø10.00↧30.00" and "were not checked" in out["note"]


def test_edit_view_is_known_to_delete():
    import asyncio

    from solidworks_mcp import server

    tools = {t.name: t.annotations for t in asyncio.run(server.mcp.list_tools())}
    assert tools["edit_view"].destructive_hint is True and tools["edit_view"].read_only_hint is False
    assert tools["drawing_views"].read_only_hint is True
