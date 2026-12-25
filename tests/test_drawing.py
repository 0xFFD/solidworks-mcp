"""Drawing and GD&T logic that needs no SolidWorks."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from solidworks_mcp import registry
from solidworks_mcp import tools_drawing as td
from solidworks_mcp.com import SW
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
    ({"plus": 0.1, "tol": 0.1}, "not tol")])
def test_tolerances_refused(spec, message):
    with pytest.raises(SwError, match=message):
        td._tolerance_spec("D1", spec)


class Tolerance:
    def __init__(self, takes=True):
        self.Type, self.limits, self.fits, self.takes = 1, (-0.1, 0.1), ("", ""), takes

    def GetMinValue(self): return self.limits[0]
    def GetMaxValue(self): return self.limits[1]
    def GetHoleFitValue(self): return self.fits[0]
    def GetShaftFitValue(self): return self.fits[1]

    def SetValues(self, low, high):
        if self.takes:
            self.limits = (low, high)
        return self.takes

    def SetFitValues(self, hole, shaft):
        self.fits = (hole, shaft)
        return True


def test_a_refused_tolerance_puts_the_others_back(monkeypatch):
    """Two dimensions in one call, the second refused: both are what they were."""
    consts = SimpleNamespace(**{name: i for i, name in enumerate(td._TOLERANCES.values())}, swDimensionParamTypeDoubleAngular=1)
    monkeypatch.setattr(SW, "_C", consts)
    monkeypatch.setattr(SW, "cast", lambda obj, iface: obj)
    good, bad = Tolerance(), Tolerance()
    dims = [SimpleNamespace(Tolerance=t, GetType=lambda: 2) for t in (good, bad)]
    spec = td._tolerance_spec("D", {"type": "bilateral", "plus": 0.2, "minus": 0.05})
    td._set_tolerances([("D1", dims[0], spec)])
    assert good.Type == consts.swTolBILAT and good.limits == pytest.approx((-0.00005, 0.0002))
    good.Type, good.limits = 1, (-0.1, 0.1)
    bad.takes = False
    with pytest.raises(SwError, match="rejected the tolerance on D2"):
        td._set_tolerances([("D1", dims[0], spec), ("D2", dims[1], spec)])
    assert (good.Type, good.limits, bad.Type, bad.limits) == (1, (-0.1, 0.1), 1, (-0.1, 0.1))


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


def test_long_tables_say_so():
    table = SimpleNamespace(RowCount=130, ColumnCount=1, Text2=lambda r, c, _: str(r))
    out = td._table_rows(table)
    assert len(out["rows"]) == 100 and out["row_count"] == 130 and out["rows_truncated"] is True
    table.RowCount = 45
    out = td._table_rows(table)
    assert len(out["rows"]) == 45 == out["row_count"] and "rows_truncated" not in out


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
    assert td._prefixed("4X ", "<MOD-DIAM>") == "4X <MOD-DIAM>" == td._prefixed("4X ", "2X <MOD-DIAM>") == td._prefixed("4X <MOD-DIAM>", "<MOD-DIAM>")
    assert td._prefixed("2X ", "R") == "2X R" and td._prefixed("", "3X <MOD-DIAM>") == "<MOD-DIAM>" and td._prefixed("M", "") == "M"


class Shown:
    """A display dimension; `takes` is what it accepts."""

    def __init__(self, takes=lambda text: True):
        self.texts, self.takes = {1: "<MOD-DIAM>", 2: ""}, takes

    def GetText(self, which): return self.texts[which]

    def SetText(self, which, text):
        if self.takes(text):
            self.texts[which] = text


def test_a_refused_text_puts_the_others_back(monkeypatch):
    monkeypatch.setattr(SW, "_C", SimpleNamespace(swDimensionTextPrefix=1, swDimensionTextSuffix=2))
    good, bad = Shown(), Shown(lambda text: text != " TYP")
    td._set_texts([("D1", good, {"prefix": "4X ", "suffix": " THRU"})])
    assert good.texts == {1: "4X <MOD-DIAM>", 2: " THRU"}
    with pytest.raises(SwError, match="did not take the suffix of D2: it reads ''"):
        td._set_texts([("D1", good, {"prefix": "6X "}), ("D2", bad, {"prefix": "2X ", "suffix": " TYP"})])
    assert good.texts == {1: "4X <MOD-DIAM>", 2: " THRU"} and bad.texts == {1: "<MOD-DIAM>", 2: ""}


def test_edit_view_is_known_to_delete():
    import asyncio

    from solidworks_mcp import server

    tools = {t.name: t.annotations for t in asyncio.run(server.mcp.list_tools())}
    assert tools["edit_view"].destructive_hint is True and tools["edit_view"].read_only_hint is False
    assert tools["drawing_views"].read_only_hint is True
