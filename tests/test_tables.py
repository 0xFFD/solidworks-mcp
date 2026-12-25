"""Dash-number tables in files: reading, writing and matching them with a model, without SolidWorks and without Excel."""

from __future__ import annotations

import json
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest

from solidworks_mcp import gauge, registry, tables, tools_assembly, tools_doc, tools_drawing
from solidworks_mcp import tools_inspect as ti
from solidworks_mcp.com import SW
from solidworks_mcp.config import Settings
from solidworks_mcp.errors import SwError
from solidworks_mcp.tables import Column

NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
# style 1 is Text, 2 shows 007, 3 is a date, 4 is bold, 5 a percentage, 6 a length with its unit
STYLES = (f'<styleSheet {NS}><numFmts count="2"><numFmt numFmtId="164" formatCode="000"/><numFmt numFmtId="165" formatCode="0.00&quot; mm&quot;"/></numFmts>'
          '<fonts><font><sz val="11"/></font><font><b/><sz val="11"/></font></fonts><fills><fill><patternFill patternType="none"/></fill></fills><borders><border><left/></border></borders><cellXfs>'
          + "".join(f'<xf numFmtId="{n}" fontId="{f}" fillId="0" borderId="0"/>' for n, f in ((0, 0), (49, 0), (164, 0), (14, 0), (0, 1), (9, 0), (165, 0))) + "</cellXfs></styleSheet>")


def book(path: Path, rows: list[list[str]], sheets: tuple[str, ...] = ("Sheet1",), before: str = "", after: str = "", calc: str = "", **parts: str) -> Path:
    """A workbook as Excel writes it. A cell is given as the XML inside <c r=".." ...>, 'attributes|content', or as plain text."""
    shared: list[str] = []

    def cell(r: int, c: int, v: str) -> str:
        if not v:
            return ""
        if "|" not in v:
            shared.append(v.replace("&", "&amp;").replace("<", "&lt;"))
            v = f't="s"|<v>{len(shared) - 1}</v>'
        attributes, content = v.split("|", 1)
        return f'<c r="{tables.letters(c + 1)}{r}" {attributes}>{content}</c>'

    body = "".join(f'<row r="{i}">{"".join(cell(i, j, v) for j, v in enumerate(row))}</row>' for i, row in enumerate(rows, 1))
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/workbook.xml", f'<workbook {NS}><sheets>' + "".join(f'<sheet name="{n}" sheetId="{i}" r:id="rId{i}"/>' for i, n in enumerate(sheets, 1)) + f"</sheets>{calc}</workbook>")
        z.writestr("xl/_rels/workbook.xml.rels", "<Relationships>" + "".join(f'<Relationship Id="rId{i}" Type="{REL}/worksheet" Target="worksheets/sheet{i}.xml"/>' for i in range(1, len(sheets) + 1)) + "</Relationships>")
        z.writestr("xl/styles.xml", STYLES)
        z.writestr("xl/sharedStrings.xml", f"<sst {NS}>" + "".join(s if s.startswith("<si>") else f"<si><t>{s}</t></si>" for s in shared) + "</sst>")
        z.writestr("xl/worksheets/sheet1.xml", f"<worksheet {NS}>{before}<sheetData>{body}</sheetData>{after}</worksheet>")
        for i in range(2, len(sheets) + 1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", f"<worksheet {NS}><sheetData/></worksheet>")
        for name, xml in parts.items():
            z.writestr(name.replace("__", "/"), xml)
    return path


HEAD = [["Design Table for: BRK-1001"], ["", "D1@Boss", "$STATE@Hole", "$PRP@PartNo"]]
D, S, P = Column("dimension", "D1@Boss"), Column("state", "Hole"), Column("property", "PartNo")


def refused(path: Path) -> str:
    with pytest.raises(SwError) as e:
        tables.read_table(path)
    return str(e.value)


# ------------------------------------------------------------------------------------------------ reading


def test_workbook_as_excel_saves_it(tmp_path: Path):
    f = book(tmp_path / "t.xlsx", [*HEAD, ["-001", "|<v>10</v>", "s", "007"], ["-002", "|<f>B3+2.5</f><v>12.5</v>", "Unsuppressed", "|<v>4</v>"]])
    t = tables.read_table(f)
    assert t.columns == {D: "B", S: "C", P: "D"} and t.unit is None and t.cell("-002", S) == "C4"
    assert len(t.notes) == 1 and "Stored as numbers" in t.notes[0] and ": D4. " in t.notes[0]  # typed as 04 perhaps
    assert t.rows == {"-001": {D: 10.0, S: "S", P: "007"}, "-002": {D: 12.5, S: "U", P: "4"}}
    # an empty cell is no value, 1.0000000000000001E-5 is what Excel writes for 1e-05, and 0.3 is what it shows for this sum
    f = book(tmp_path / "t.xlsx", [*HEAD, ["-001", "|<v>1.0000000000000001E-5</v>", "", "|<v>0.30000000000000004</v>"], ["-002", 't="str"|<f>""</f><v></v>', "", "s=\"6\"|"]])
    assert tables.read_table(f).rows == {"-001": {D: pytest.approx(1e-5, abs=1e-20), P: "0.3"}, "-002": {}}


def test_what_excel_changed_is_refused_by_cell(tmp_path: Path):
    f = book(tmp_path / "t.xlsx", [*HEAD, ["|<v>-3</v>", "|<v>5</v>"], ["-004", 't="e"|<v>#REF!</v>', "maybe", 's="2"|<v>7</v>'], ["-005", "|<f>B3*2</f>", 't="b"|<v>1</v>', 's="3"|<v>46143</v>'],
                                  ["-006", 's="3"|<v>46143</v>', "", 't="b"|<v>1</v>'], ["-007", 's="5"|<v>0.5</v>'], ["-008", "7,5"], ["-009", 't="b"|<v>1</v>'], ["-004", "x"], ["", "|<v>1</v>"], ["a/b"]])
    said = refused(f)
    for text in ("A3: the configuration name is stored as the number -3", "to Text, or type an apostrophe first", "B4: #REF! is an error", "C4: 'maybe' is neither S", "D4: the number 7, which Excel shows in the format 000",
                 "B5: a formula whose result is not in the file", "C5: 'True' is neither", "D5: a date", "B6: a date", "B7: 50 % is a percentage", "B8: '7,5' is not a number", "And 2 more"):
        assert text in said, text
    f = book(tmp_path / "t.xlsx", [*HEAD, ["-001"], ["-001"], ["", "|<v>1</v>"], ["a/b"], ["-1e", "|<v>1e999</v>"]])
    said = refused(f)
    assert "A4: '-001' is the name in row 3 as well" in said and "A5: no configuration name although" in said and "A6: 'a/b': SolidWorks allows no /" in said and "B7: the number is too large" in said
    # a length shown with its unit is still that length
    t = tables.read_table(book(tmp_path / "t.xlsx", [*HEAD, ["-001", 's="6"|<v>7.5</v>']]))
    assert t.rows["-001"][D] == 7.5 and list(t.named) == ["mm"]
    # what a number cell has kept of a name, a part number or a long number
    f = book(tmp_path / "t.xlsx", [["t"], ["", "$PARTNUMBER", "$PRP@Lot", "$PARENT"], ["-003A", "|<v>7</v>", "|<v>1234567890123456789</v>", "|<v>-3</v>"], ["-004", "|<v>10.5</v>", "|<v>0.00001</v>"]])
    said = refused(f)
    for text in ("B3: the part number is stored as the number 7, so zeros in front", "C3: the number 1.23456789012346e+18: Excel keeps 15 digits", "D3: the parent's name is stored as the number -3", "B4: the part number", "C4: the number 1e-05"):
        assert text in said, text


def test_number_formats_that_are_no_dates(tmp_path: Path, monkeypatch):
    """A format that Excel has built in stands in the file as a number, without its code."""
    f, styles = tmp_path / "t.xlsx", STYLES
    for n in (*range(1, 14), *range(37, 45), 48, *range(14, 23), *range(45, 48)):
        monkeypatch.setattr(sys.modules[__name__], "STYLES", styles.replace('numFmtId="9"', f'numFmtId="{n}"'))
        book(f, [*HEAD, ["-001", 's="5"|<v>1250.5</v>']])
        if n in range(14, 23) or n in range(45, 48):
            assert "B3: a date" in refused(f), n
        elif n in (9, 10):
            assert "is a percentage" in refused(f), n
        else:
            assert tables.read_table(f).rows["-001"][D] == 1250.5, n
    monkeypatch.setattr(sys.modules[__name__], "STYLES", styles.replace('numFmtId="9"', 'numFmtId="13"'))
    assert "D3: the number 0.25, which Excel shows in the format # ??/??; make the cell Text" in refused(book(f, [*HEAD, ["-001", "", "", 's="5"|<v>0.25</v>']]))
    dates = ("d\\-mmm", "[h]:mm", "[$-409]d", "yyyy", "h:mm AM/PM")
    assert [c for c in (*dates, '_-* #,##0.00\\ "\u20ac"_-', "#,##0.00\\ _D_M", "* 0.00_m", "[Red]0.00", '0.00" mm"', "General") if tables._is_date(c)] == list(dates)


def test_merged_and_hidden_cells(tmp_path: Path):
    f = tmp_path / "t.xlsx"
    merged = lambda *refs: "<mergeCells>" + "".join(f'<mergeCell ref="{r}"/>' for r in refs) + "</mergeCells>"
    rows = [["Family", "", "of J."], ["", "D1@Boss", "$STATE@Hole", "$USER_NOTES", "$COLOR"], ["-001", "|<v>50</v>", "S", "x", "y"], ["-002"], ["-003"], [], ["made by J."]]
    # the value of B3 would count for -001 only; a state for the column beside it; and one name for two rows, one header for two columns
    for ref in ("B3:B5", "C3:D5", "A4:A5", "B2:C2", "A1:C2"):
        assert f"{ref} are merged, and only the first" in refused(book(f, rows, after=merged(ref))), ref
    # the title, notes, what stands below the table, and a value that reaches over an empty cell of notes or below the last row
    book(f, rows, after=merged("A1:C1", "D3:D5", "A7:E7", "C5:D5", "B5:B6", "A1:A2"))
    assert tables.read_table(f).rows == {"-001": {D: 50.0, S: "S"}, "-002": {}, "-003": {}}
    book(f, rows, before='<cols><col min="1" max="1" width="9"/><col min="2" max="4" hidden="1"/></cols>')
    assert "Hidden columns count as well: B (D1@Boss), C ($STATE@Hole)." in tables.read_table(f).notes


def test_formulas_nobody_has_calculated(tmp_path: Path):
    """A program that writes formulas without calculating them stores 0 as their results and asks Excel for the rest."""
    f = tmp_path / "t.xlsx"
    rows = [*HEAD, ["-001", "|<f>2.5*2</f><v>0</v>", "S", '|<f>"A"&amp;1</f><v>0</v>'], ["-002", "|<v>6</v>"]]
    asks = '<calcPr calcId="1" fullCalcOnLoad="%s"/>'
    book(f, rows, calc=asks % 1)
    assert refused(f).count("a formula whose result is not in the file; open the file in Excel and save it") == 2 and "B3: " in refused(f) and "D3: " in refused(f)
    book(f, rows, calc=asks % 0)
    assert tables.read_table(f).rows["-001"] == {D: 0.0, S: "S", P: "0"}
    book(f, [*HEAD[:1], ["", "|<f>B9</f><v>0</v>", "$STATE@Hole"], ["-001", "|<v>5</v>"]], calc=asks % 1)
    assert "B2: a formula whose result is not in the file" in refused(f)
    # one formula for B3:B5, which stands in B3: the other cells hold 0 or are not there
    array = [*HEAD, ["-001", '|<f t="array" ref="B3:B5">E3:E5*2</f><v>0</v>'], ["-002", "|<v>0</v>"], ["-003", "", "S"], ["-004", "|<v>7</v>"]]
    book(f, array, calc=asks % 1)
    assert all(f"B{i}: a formula whose result is not in the file" in refused(f) for i in (3, 4, 5)) and "B6" not in refused(f)
    book(f, array, calc=asks % 0)
    assert tables.read_table(f).rows["-002"] == {D: 0.0}
    book(f, [*HEAD, ["-001", '|<f t="array" ref="B3:B4">E3:E4*2</f>'], ["-002"]])
    assert "B3: " in refused(f) and "B4: " in refused(f)
    book(f, [*HEAD, ["-001", '|<f t="shared" ref="B3:B4" si="0">2</f>'], ["-002", "|<v>5</v>"]])
    assert "B3: " in refused(f) and "B4" not in refused(f)  # a number typed over a filled-down formula
    book(f, [*HEAD, ["-001", '|<f t="array" ref="B3:XFD1048576">1</f>']])
    assert "array formulas (B3:XFD1048576) whose results are not in the file" in refused(f)


def test_large_tables_take_no_time(tmp_path: Path):
    f, start = tmp_path / "t.csv", time.perf_counter()
    f.write_text(",D1@Boss" + "," * 18000 + "x\n" + "".join(f"c{i},1\n" for i in range(5000)))
    assert len(tables.read_table(f).rows) == 5000 and time.perf_counter() - start < 5  # minutes, when every row looked at every column and name
    f.write_text(",D1@Boss\n" + "".join(f"c{i},1\n" for i in range(5001)))
    assert "more than 5000 rows" in refused(f)
    f.write_text("," + ",".join(f"D{i}@Boss" for i in range(5001)) + "\n-001,1\n")
    assert "5001 columns" in refused(f)
    f.write_text(",D1@Boss\n-001," + "1," * 1_000_000)
    assert "more than a million values" in refused(f)


def test_headers(tmp_path: Path):
    head = ["", "D1@Sketch1", "$state@Fillet 1", "$Description", "$COLOR", "$PARTNUMBER", "$parent", "$LIBRARY:MATERIAL@BRK-1001"]
    t = tables.read_table(book(tmp_path / "t.xlsx", [["for a@b.c"], head, ["-001", "|<v>1</v>", "", "Short", "|<v>255</v>", "$C", "", "lib:6061"]]))
    assert [c.header for c in t.columns] == ["D1@Sketch1", "$STATE@Fillet 1", "$DESCRIPTION", "$PARTNUMBER", "$PARENT", "$LIBRARY:MATERIAL@BRK-1001"] and t.ignored_columns == ["$COLOR"]
    # without the title row, and what stands beside and below the table
    f = book(tmp_path / "t.xlsx", [["", "D1@Sketch1", "", "Mass", "D2@Sketch1"], ["-001", "|<v>1</v>", "remark", "|<v>0.2</v>", "|<v>3</v>"], ["-002"], [], ["made by J."]])
    t = tables.read_table(f)
    assert t.rows == {"-001": {Column("dimension", "D1@Sketch1"): 1.0, Column("dimension", "D2@Sketch1"): 3.0}, "-002": {}}
    assert t.ignored_columns == ["column C, which has no header", "Mass"] and "Row 5 and what follows it" in t.notes[0]
    for header, why in (("Length", "'Length' is not a header"), ("$TOLERANCE@D1@Sketch1", "is not a header"), ("$PRP@", "is not a header"), ("@Sketch1", "is not a header"), ("d1@SKETCH1", "also the header of column B")):
        assert why in refused(book(tmp_path / "t.xlsx", [["x"], ["", "D1@Sketch1", header], ["-001"]]))
    assert "has no header row on its sheet Sheet1" in refused(book(tmp_path / "t.xlsx", [["x"], ["-001", "|<v>1</v>"]]))
    assert "no configuration name in column A" in refused(book(tmp_path / "t.xlsx", HEAD)) and tables.read_table(tmp_path / "t.xlsx", blank=True).columns == {D: "B", S: "C", P: "D"}
    # without a title, and a first configuration whose value looks like a header
    f = book(tmp_path / "t.xlsx", [["", "$PARTNUMBER", "D1@Boss", "", "Mass"], ["-001", "$C", "|<v>5</v>", "", "|<v>1</v>"]])
    assert tables.read_table(f).rows == {"-001": {Column("part_number"): "$C", D: 5.0}}
    f = book(tmp_path / "t.xlsx", [["", "mail j@x.com"], ["", "D1@Boss"], ["-001", "|<v>5</v>"]])
    assert tables.read_table(f).rows == {"-001": {D: 5.0}}


def test_sheet_that_is_read(tmp_path: Path):
    f = book(tmp_path / "t.xlsx", [*HEAD, ["-001"]], sheets=("Family", "Loads"))
    (tmp_path / "~$t.xlsx").write_bytes(b"")
    assert tables.read_table(f).notes == ["Only the sheet Family was read, not Loads.", "The file seems to be open in Excel: what is not saved there was not read."]
    # a text in pieces of their own format, without the reading aid; escaped characters; a strict file has other namespaces
    with zipfile.ZipFile(f, "w") as z:
        z.writestr("xl/sharedStrings.xml", '<sst xmlns="http://purl.oclc.org/ooxml/spreadsheetml/main"><si><r><rPr><b/></rPr><t>D1@</t></r><r><t xml:space="preserve">My Sketch</t></r><rPh><t>x</t></rPh></si><si><t>a_x000D_b_x005F_x0041_</t></si></sst>')
        z.writestr("xl/worksheets/sheet1.xml", '<worksheet xmlns="http://purl.oclc.org/ooxml/spreadsheetml/main"><sheetData><row><c/><c t="s"><v>0</v></c></row><row hidden="1"><c t="s"><v>1</v></c></row></sheetData></worksheet>')
    sheet = tables.read_xlsx(f)
    assert {k: c.value for k, c in sheet.cells.items()} == {(1, 2): "D1@My Sketch", (2, 1): "a\rb_x0041_"} and sheet.hidden == [2]
    assert gauge.read_xlsx(f) == [{"B": "D1@My Sketch"}, {"A": "a\rb_x0041_"}]


def test_hostile_files_are_refused(tmp_path: Path, monkeypatch):
    f = tmp_path / "t.xlsx"
    laughs = '<!DOCTYPE x [<!ENTITY a "ha"><!ENTITY b "&a;&a;&a;">]>' + f"<worksheet {NS}><sheetData><row><c t=\"str\"><v>&b;</v></c></row></sheetData></worksheet>"
    for data in (laughs.encode(), laughs.encode("utf-16")):
        with zipfile.ZipFile(f, "w") as z:
            z.writestr("xl/worksheets/sheet1.xml", data)
        with pytest.raises(SwError, match="DOCTYPE"):
            tables.read_xlsx(f)
    with zipfile.ZipFile(f, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/worksheets/sheet1.xml", b" " * (tables._LIMIT + 1))
    assert f.stat().st_size < 100_000
    for read in (tables.read_xlsx, gauge.read_xlsx, tables.lost_by_replacing):
        with pytest.raises(SwError, match="unpacks to more than 20 MB"):
            read(f)
    monkeypatch.setattr(tables, "_LIMIT", 100)
    with pytest.raises(SwError, match="larger than"):
        tables.read_xlsx(f)
    with pytest.raises(SwError, match="larger than"):
        tables._read_csv(f)
    monkeypatch.undo()
    f.write_bytes(b"\xd0\xcf\x11\xe0 an old .xls or one with a password")
    assert "saved as a plain .xlsx file first" in refused(f)
    for damaged in ("<worksheet><sheetData>", '<worksheet><sheetData><row r="x"/></sheetData></worksheet>'):
        with zipfile.ZipFile(f, "w") as z:
            z.writestr("xl/worksheets/sheet1.xml", damaged)
        assert "is damaged" in refused(f)


def test_csv_files(tmp_path: Path):
    f = tmp_path / "t.csv"

    def rows(text: str, encoding: str = "utf-8") -> dict:
        f.write_bytes(text.encode(encoding))
        return {n: {c.header: v for c, v in cells.items()} for n, cells in tables.read_table(f).rows.items()}

    assert rows("config,D1@Boss,D2@Boss\r\nDefault,5,\r\n-001,7.25,1e1\r\n") == {"Default": {"D1@Boss": 5}, "-001": {"D1@Boss": 7.25, "D2@Boss": 10}}  # as export_csv writes it
    # Excel where the decimal mark is a comma, in the code page of the computer, and its 'Unicode text'
    assert rows('Family;;\r\n;D1@Boss;$DESCRIPTION\r\n-001;7,25;"K\u0131sa; 5 mm"\r\n', "utf-8-sig") == {"-001": {"D1@Boss": 7.25, "$DESCRIPTION": "K\u0131sa; 5 mm"}}
    assert rows("\tD1@Boss\r\n-001\t7.25\r\n", "utf-16") == {"-001": {"D1@Boss": 7.25}}
    assert rows(";D1@Boss\r\n-001;7.5\r\n") == {"-001": {"D1@Boss": 7.5}}
    rows(";$DESCRIPTION\r\n-001;\xd8 5\r\n", "latin-1")
    assert "not in UTF-8 and was read in the code page" in tables.read_table(f).notes[0]
    f.write_text(";D1@Boss\n-001;1.250\n")
    assert "B2: '1.250' could be a decimal number or one with thousands" in refused(f)
    f.write_text(',D1@Boss\n-001,"1,250"\n')
    assert "B2: '1,250' is not a number" in refused(f)
    f.write_text(",$PRP@Lot,$PARTNUMBER\n-001,1.23457E+18,007\n")
    assert tables.read_table(f).notes == ["Excel writes long numbers to a .csv file like this, with digits missing: B2 (1.23457E+18). Check them."]


def test_units_a_text_names():
    """Words that can only be a unit, but not a size or a part number; short ones only where a unit stands."""
    for text, units in (("All dimensions in inches", ["in"]), ("BRK-1001 (INCHES)", ["in"]), ("UNITS: IN", ["in"]), ("dims [in]", ["in"]), ("Units in mm", ["mm"]), ("Inch version", ["in"]), ("heights in feet, else mm", ["ft", "mm"]),
                        ("dims in m", ["m"]), ("Millimeters", ["mm"]), ("all in mils", ["mils"]), ("Plate 10 mm", []), ("10mm", []), ("19-inch rack", []), ("1/4 inch bolt", []), ("CM-1001", []), ("Size: M", []), ("(in stock)", []),
                        ("Rubber feet", []), ("Flow meter in a box", []), ("Fits in M6", []), ("Pinch bracket", [])):
        assert tables._units_named(text) == units, text


# ------------------------------------------------------------------------------------------------ writing


FULL = [Column("description"), D, S, P, Column("component", "Bolt-2")]
ROWS = {"-001": {FULL[0]: 'SHORT, 2" <A&B>\nsecond line', D: 1e-05, S: "S", P: "007", FULL[4]: "U"}, "1": {FULL[0]: "\u00d6L\u00c7\u00dc \u00d86.6 _x0041_ \x07", D: 120.125, P: "=1+1"}}


@pytest.mark.parametrize("name", ["t.xlsx", "t.csv"])
def test_what_is_written_reads_back(tmp_path: Path, name: str):
    f = tmp_path / name
    tables.write_table(f, "BRK-1001", "in", FULL, ROWS)
    t = tables.read_table(f)
    assert t.unit == "in" and [c.header for c in t.columns] == ["$DESCRIPTION", "D1@Boss", "$STATE@Hole", "$PRP@PartNo", "$STATE@Bolt<2>"]
    assert {n: {c.header: v for c, v in cells.items()} for n, cells in t.rows.items()} == {n: {c.header: v for c, v in cells.items()} for n, cells in ROWS.items()}
    assert tables.lost_by_replacing(f) == [] and [p.name for p in tmp_path.iterdir()] == [name]
    if name == "t.xlsx":
        with zipfile.ZipFile(f) as z:  # the names, the texts and the cells to come below them have the format Text; dimensions have not
            sheet = z.read("xl/worksheets/sheet1.xml").decode()
        assert '<c r="A3" s="1" t="inlineStr">' in sheet and '<c r="C3"><v>1e-05</v></c>' in sheet
        assert [f'style="{s}"' in x for x, s in zip(sheet.split("<col ")[1:], "110111")] == [True] * 6


def test_nothing_is_lost_by_replacing(tmp_path: Path):
    f, plain = tmp_path / "t.xlsx", [*HEAD, ["-001", "|<v>5</v>", "S", "007"]]
    lost = lambda rows=plain, **more: "; ".join(tables.lost_by_replacing(book(f, rows, **more)))
    assert lost() == ""  # saved by Excel, but with nothing in it that is not written again
    assert lost([*HEAD, ["-001", "|<f>2+3</f><v>5</v>"]]) == "formulas (B3)"
    assert lost([*HEAD, ["-001", 's="4"|<v>5</v>']]) == "cell formats (B3)" and "cell formats (B3)" in lost([*HEAD, ["-001", 's="6"|<v>5</v>']])
    assert lost(sheets=("Family", "Loads")) == "2 sheets"
    assert lost(after='<mergeCells/><drawing r:id="rId1"/>', **{"xl__drawings__drawing1.xml": "<x/>"}) == "merged cells; pictures or charts; other content (xl/drawings/drawing1.xml)"
    assert lost([["Family of J."], *plain[1:]]) == "text above the table (A1)"
    assert lost([[HEAD[0][0]], [*HEAD[1], "$USER_NOTES", "", "Mass"], [*plain[2], "do not use", "", "|<v>2</v>"]]) == "columns of notes ($USER_NOTES, Mass)"
    assert lost([*plain, [], ["see drawing"]]) == "what stands below the table (from row 5)"
    assert "not a table of configurations" in lost([["Shopping"], ["milk", "|<v>2</v>"]])
    (tmp_path / "t.csv").write_text("a,b\n1,2\n")
    assert "not a table" in tables.lost_by_replacing(tmp_path / "t.csv")[0]


def test_replacing_a_file_is_all_or_nothing(tmp_path: Path, monkeypatch):
    f = tmp_path / "t.xlsx"
    f.write_bytes(b"old")

    def locked(a, b):
        raise PermissionError(13, "used by another process")

    monkeypatch.setattr(tables.os, "replace", locked)
    with pytest.raises(SwError, match="open in another program"):
        tables.replace_file(f, b"new")
    assert f.read_bytes() == b"old" and [p.name for p in tmp_path.iterdir()] == ["t.xlsx"]
    monkeypatch.undo()
    tables.replace_file(f, b"new")
    assert f.read_bytes() == b"new"


def test_parents_come_first():
    assert tables.parents_first({"c": "b", "a": None, "b": "a", "d": "Default"}, ["Default"]) == ["a", "d", "b", "c"]
    with pytest.raises(SwError, match="'x' of 'a' is neither in the model nor in the table"):
        tables.parents_first({"a": "x"}, [])
    with pytest.raises(SwError, match="parents of each other"):
        tables.parents_first({"a": "b", "b": "a"}, [])


# ------------------------------------------------------------------------------------------------ with a model


C = SimpleNamespace(swDimensionParamTypeDoubleLinear=0, swDimensionParamTypeDoubleAngular=1, swDimensionParamTypeInteger=2, swDimensionDriven=1, swThisConfiguration=1, swSpecifyConfiguration=3,
                    swAllConfiguration=2, swSetValue_InAllConfigurations=2, swSetValue_InSpecificConfigurations=3, swSetValue_InThisConfiguration=1, swSuppressFeature=0, swUnSuppressFeature=1, swUnitsLinear=9,
                    swMM=0, swCM=1, swMETER=2, swINCHES=3, swFEET=4, swBOMPartNumber_DocumentName=1, swBOMPartNumber_ConfigurationName=2, swBOMPartNumber_ParentName=4, swBOMPartNumber_UserSpecified=8,
                    swConfiguration_SheetMetal=3, swConfiguration_SpeedPak=4)


class Configuration:
    Type = 0

    def __init__(self, name, parent=None):
        self.Name, self.Description, self.parent, self.source, self.AlternateName, self.UseAlternateNameInBOM = name, name, parent, 2, "", False
        self.dims, self.off, self.props, self.material = {}, set(), {}, ("", "")

    @property
    def BOMPartNoSource(self): return self.source

    @BOMPartNoSource.setter
    def BOMPartNoSource(self, v):
        self.source = v
        if v != 8:
            self.AlternateName = ""

    def IsDerived(self): return self.parent is not None
    def GetParent(self): return self.parent
    def Get6(self, name, cached): return (0, self.props.get(name, ""), self.props.get(name, ""), True, False)
    def GetNames(self): return tuple(self.props)


class Dimension:
    def __init__(self, part, name, kind=0, driven=False):
        self.part, self.name, self.kind, self.DrivenState, self.FullName = part, name, kind, 1 if driven else 2, f"{name}@Fake.Part"

    def GetType(self): return self.kind
    def GetSystemValue3(self, option, names): return tuple(self.part.configs[n].dims[self.name] for n in names or [self.part.active.Name])

    def GetValue3(self, option, names): return self.GetSystemValue3(option, names)

    def SetSystemValue3(self, value, where, names):
        if value > 100:
            return 2
        for n in names or self.part.configs:
            if (self.name, n) not in self.part.held:
                self.part.configs[n].dims[self.name] = value
        return 0


class Hole:
    def __init__(self, part, name): self.part, self.Name = part, name
    def GetTypeName2(self): return "ICE"
    def GetErrorCode2(self): return (1, False) if self.part.active.dims["D1@Boss"] > 0.05 else (0, False)
    def IsSuppressed2(self, where, names): return tuple(self.Name in self.part.configs[n].off for n in names)
    def GetChildren(self): return ()

    def SetSuppression2(self, action, where, names):
        for n in names:
            (self.part.configs[n].off.discard if action else self.part.configs[n].off.add)(self.Name)
        return True


class Part:
    """A part with a hole, two dimensions, an angle, a count and a driven dimension, and what a table can set in its configurations."""

    def __init__(self, unit=0):
        self.unit, self.held, self.rebuilt = unit, set(), []
        self.active = Configuration("Default")
        self.active.dims = {"D1@Boss": 0.005, "D1@Sketch1": 0.02, "D1@Draft": 0.0, "D1@Pattern": 4, "D3@Sketch1": 0.001}
        self.configs = {"Default": self.active}
        self.dims = {n: Dimension(self, n, k, d) for n, k, d in (("D1@Boss", 0, False), ("D1@Sketch1", 0, False), ("D1@Draft", 1, False), ("D1@Pattern", 2, False), ("D3@Sketch1", 0, True))}
        self.hole = Hole(self, "Hole")
        self.SketchManager = SimpleNamespace(ActiveSketch=None)
        self.ConfigurationManager = self.Extension = self

    ActiveConfiguration = property(lambda self: self.active)
    def GetType(self): return 1
    def GetTitle(self): return "Fake.SLDPRT"
    def FirstFeature(self): return None
    def FeatureByName(self, name): return self.hole if name == "Hole" else None
    def Parameter(self, name): return self.dims.get(name)
    def GetConfigurationNames(self): return tuple(self.configs)
    def GetConfigurationByName(self, name): return self.configs.get(name)
    def CustomPropertyManager(self, name): return self.configs.get(name)  # '': the file has no properties
    def GetUserPreferenceInteger(self, option, scope): return self.unit
    def GetMaterialPropertyName2(self, name): return self.configs[name].material
    def GetEquationMgr(self): return SimpleNamespace(GetCount=lambda: 1, Equation=lambda i: '"D1@Sketch1" = "D1@Boss" * 4')
    def ClearSelection2(self, everything): pass

    def ShowConfiguration2(self, name):
        """As in SolidWorks, False for the one that is active already."""
        was, self.active = self.active, self.configs[name]
        return was is not self.active

    def AddConfiguration2(self, name, comment, alternate, options, parent, description, rebuild):
        new = self.configs[name] = Configuration(name, self.configs.get(parent))
        new.dims, new.off, new.Description = dict(self.active.dims), set(self.active.off), description or name
        return new


@pytest.fixture
def part(monkeypatch, tmp_path):
    def use(unit=0):
        doc = Part(unit)
        monkeypatch.setattr(SW, "active", lambda kind=None: doc)
        monkeypatch.setattr(ti.g, "iter_features", lambda d: iter([doc.hole]))
        monkeypatch.setattr(ti, "dimensions", lambda: {"dimensions": {"all": [{"name": d.FullName, **({"driven": True} if d.DrivenState == 1 else {})} for d in doc.dims.values()]}})
        return doc

    monkeypatch.setattr(registry, "APP", registry.App(Settings(workspace=tmp_path, audit_enabled=False)))
    monkeypatch.setattr(SW, "_C", C)
    monkeypatch.setattr(SW, "cast", lambda obj, iface: obj)
    monkeypatch.setattr(SW, "part", lambda doc: doc, raising=False)
    monkeypatch.setattr(SW, "rebuild", lambda doc: doc.rebuilt.append(doc.active.Name) or True)
    monkeypatch.setattr(ti, "_name_array", list)
    monkeypatch.setattr(ti, "_volume", lambda doc: round(doc.active.dims["D1@Boss"] * 1e6))
    monkeypatch.setattr(tools_doc, "custom_properties", lambda set, configuration: SW.active().configs[configuration].props.update(set))
    monkeypatch.setattr(tools_doc, "materials", lambda: [{"name": "6061-T6 (SS)", "database": "solidworks materials"}])
    monkeypatch.setattr(tools_doc, "set_material", lambda name, database, configuration: setattr(SW.active().configs[configuration], "material", (name, database)))
    return use


def family(path: Path, rows: dict, unit: str = "mm") -> None:
    columns = list(dict.fromkeys(tables.parse_header(h) for cells in rows.values() for h in cells))
    tables.write_table(path, "Fake", unit, columns, {n: {tables.parse_header(h): v for h, v in cells.items()} for n, cells in rows.items()})


def test_file_is_compared_applied_and_written_back(part, tmp_path: Path):
    doc, f = part(), tmp_path / "family.xlsx"
    family(f, {"Default": {"D1@Boss": 5, "$STATE@Hole": "U", "$DESCRIPTION": "Base"}, "-002": {"D1@Boss": 12.5, "D1@Draft": 3, "D1@Pattern": 6, "$PARENT": "-001", "$PARTNUMBER": "$C"},
               "-001": {"D1@Boss": 10, "$STATE@Hole": "S", "$PRP@PartNo": "BRK-1", "$PARTNUMBER": "BRK-1001-001", "$LIBRARY:MATERIAL@Fake": "6061-T6 (SS)"}})
    assert ti.configuration_table(from_file="family.xlsx", compare=True) == {
        "active": "Default", "units": "mm", "changes": [{"config": "Default", "column": "$DESCRIPTION", "model": "Default", "file": "Base"}], "new_configurations": ["-002", "-001"], "not_in_table": []}
    assert list(doc.configs) == ["Default"] and not doc.rebuilt
    out = ti.configuration_table(from_file="family.xlsx")
    assert out["applied"] == 3 and out["rebuilt"] == [{"config": "Default", "volume_mm3": 5000}, {"config": "-001", "volume_mm3": 10000}, {"config": "-002", "volume_mm3": 12500}]
    one, two = doc.configs["-001"], doc.configs["-002"]
    assert (one.dims["D1@Boss"], one.off, one.props, one.source, one.AlternateName, one.UseAlternateNameInBOM, one.material) == (
        0.01, {"Hole"}, {"PartNo": "BRK-1"}, 8, "BRK-1001-001", True, ("6061-T6 (SS)", "solidworks materials"))
    assert two.parent is one and two.source == 2 and two.dims["D1@Pattern"] == 6 and two.dims["D1@Draft"] == pytest.approx(0.0523599, abs=1e-7) and doc.active.Name == "Default"
    assert out["configurations"][1]["$STATE@Hole"] == "S" and out["configurations"][2]["D1@Boss"] == 12.5
    doc.rebuilt.clear()
    again = ti.configuration_table(from_file="family.xlsx")
    assert again["changes"] == [] and again["applied"] == 0 and not doc.rebuilt
    # written again: what differs, without the dimension an equation sets, a parent before what is derived from it
    out = ti.configuration_table(save_as="again.xlsx")
    assert out["saved_columns"] == ["$DESCRIPTION", "$PARTNUMBER", "$PARENT", "D1@Boss", "D1@Draft", "D1@Pattern", "$STATE@Hole", "$PRP@PartNo", "$LIBRARY:MATERIAL@Fake"]
    t = tables.read_table(tmp_path / "again.xlsx")
    assert list(t.rows) == ["Default", "-001", "-002"] and t.rows["-002"][Column("dimension", "D1@Boss")] == 12.5 and Column("description") not in t.rows["-001"]
    assert ti.configuration_table(from_file="again.xlsx", compare=True)["changes"] == []
    # one value changed in the file is one change in the model
    family(f, {"-002": {"D1@Boss": 12}})
    out = ti.configuration_table(from_file="family.xlsx", compare=True)
    assert out["changes"] == [{"config": "-002", "column": "D1@Boss", "model": 12.5, "file": 12.0}] and out["not_in_table"] == ["Default", "-001"] and two.dims["D1@Boss"] == 0.0125
    assert ti.configuration_table(columns=["$PartNumber", "D1@Boss"])["configurations"][1] == {"config": "-001", "$PartNumber": "BRK-1001-001", "D1@Boss": 10}


def test_file_that_does_not_fit_changes_nothing(part, tmp_path: Path):
    doc = part()
    for cells, why in (({"D9@Nowhere": 4}, "Column B, D9@Nowhere: the model has no such dimension. It has: D1@Boss, D1@Draft, D1@Pattern"), ({"D3@Sketch1": 4}, "driven"), ({"$STATE@Cut9": "S"}, "no such feature. It has: Hole"),
                       ({"D1@Pattern": 4.5}, "B3: D1@Pattern is a number of instances, not 4.5"), ({"$LIBRARY:MATERIAL@Fake": "Unobtainium"}, "B3: no material 'Unobtainium'"), ({"$PARENT": "-009"}, "parent '-009' of '-001' is neither")):
        family(tmp_path / "t.xlsx", {"-001": cells})
        with pytest.raises(SwError) as e:
            ti.configuration_table(from_file="t.xlsx")
        assert why in str(e.value)
    family(tmp_path / "t.xlsx", {"default": {"D1@Boss": 4}})
    with pytest.raises(SwError, match="A3: 'default' and the model's 'Default' differ only in capitals"):
        ti.configuration_table(from_file="t.xlsx")
    family(tmp_path / "t.xlsx", {"-001": {"d1@boss": 4, "$state@HOLE": "S"}})  # headers are not case sensitive, as in SolidWorks
    ti.configuration_table(from_file="t.xlsx", compare=True)
    assert list(doc.configs) == ["Default"] and doc.active.dims["D1@Boss"] == 0.005 and not doc.rebuilt
    for args, why in (({"rows": [{"config": "a"}], "from_file": "t.xlsx"}, "not both"), ({"compare": True}, "needs from_file"), ({"from_file": "t.xlsx", "compare": True, "save_as": "u.xlsx"}, "only lists the differences"),
                      ({"units": "in"}, "everything else is in mm"), ({"save_as": "t.xls"}, "expected one of"), ({"save_as": "t.xlsx"}, "already exists"), ({"export_csv": "a.csv", "save_as": "b.csv"}, "not both"),
                      ({"columns": ["$COLOR"]}, "is not read from the model"), ({"rows": [{"config": "a", "parent": "b"}]}, "no configuration 'b'"), ({"rows": [{"config": "a", "material": "x"}]}, "no material 'x'"),
                      ({"from_file": "none.xlsx"}, "does not exist")):
        with pytest.raises(SwError, match=why):
            ti.configuration_table(**args)
    assert list(doc.configs) == ["Default"]


def test_units_of_a_file(part, tmp_path: Path):
    doc, inch = part(), tmp_path / "inch.csv"
    inch.write_text(",D1@Boss\n-001,0.5\n")
    assert ti.configuration_table(from_file="inch.csv")["configurations"][1]["D1@Boss"] == 0.5  # a model in mm
    doc = part(unit=3)
    with pytest.raises(SwError, match=r"model is in inches, and the file does not say.*units='in'"):
        ti.configuration_table(from_file="inch.csv")
    out = ti.configuration_table(from_file="inch.csv", units="in")
    assert out["units"] == "in" and doc.configs["-001"].dims["D1@Boss"] == pytest.approx(0.0127) and out["configurations"][1]["D1@Boss"] == 12.7
    out = ti.configuration_table(save_as="out.csv", columns=["D1@Boss"])  # in the document's unit, and it says so
    assert out["units"] == "in" and "Excel reads names such as -001" in out["note"] and tables.read_table(tmp_path / "out.csv").unit == "in"
    assert ti.configuration_table(from_file="out.csv", compare=True)["changes"] == []
    with pytest.raises(SwError, match="says that its lengths are in inches, not millimetres"):
        ti.configuration_table(from_file="out.csv", units="mm")
    inch.write_text(",$PRP@PartNo\n-001,A\n")  # no lengths, no question
    assert "units" not in ti.configuration_table(from_file="inch.csv", units="mm")
    # what export_csv writes is in mm whatever the model is in
    ti.configuration_table(columns=["D1@Boss"], export_csv="fam.csv")
    with pytest.raises(SwError, match="export_csv wrote are in mm: pass units='mm'"):
        ti.configuration_table(from_file="fam.csv")
    assert ti.configuration_table(from_file="fam.csv", units="mm", compare=True)["changes"] == []
    # another unit in the words of the file is asked about, the model's own is not
    for unit, text, said in ((0, "All dimensions in inches", r"model is in millimetres, and in t.csv A1 says 'All dimensions in inches'\. .*units='in' or units='mm'"), (0, "in mils", "Convert its lengths to mm"),
                             (3, "All in mm", "units='mm' or units='in'"), (0, "All in mm", None), (3, "(inches)", None), (0, "Stock lengths in 6061 bar", None), (0, "Lengths in (inches)", None)):
        part(unit)
        (tmp_path / "t.csv").write_text(f"{text}\n,D1@Boss\n-001,0.5\n")
        if said:
            with pytest.raises(SwError, match=said):
                ti.configuration_table(from_file="t.csv", compare=True)
        assert ti.configuration_table(from_file="t.csv", compare=True, units="in" if said else None)["units"] == ("mm" if text in ("All in mm", "Stock lengths in 6061 bar") and not said else "in"), text
    part()
    book(tmp_path / "t.xlsx", [["Family"], ["", "D1@Boss"], ["-001", 's="6"|<v>0.5</v>']])
    assert ti.configuration_table(from_file="t.xlsx", compare=True)["units"] == "mm"
    part(3)
    with pytest.raises(SwError, match='B3 is shown in the format 0.00" mm"'):
        ti.configuration_table(from_file="t.xlsx")


def test_values_the_model_does_not_take_are_reported(part, tmp_path: Path):
    doc = part()
    doc.held.add(("D1@Boss", "-001"))
    family(tmp_path / "t.xlsx", {"-001": {"D1@Boss": 9}})
    with pytest.raises(SwError, match="did not take every value of the file: -001 D1@Boss is 5.0 instead of 9.0"):
        ti.configuration_table(from_file="t.xlsx")
    doc = part()
    family(tmp_path / "t.xlsx", {"-001": {"D1@Boss": 60}, "-002": {"D1@Boss": 200000}})
    with pytest.raises(SwError, match=r"Row -002: .*Rows applied before it: -001. Correct the file and apply it again; -002 exists by now"):
        ti.configuration_table(from_file="t.xlsx")
    family(tmp_path / "t.xlsx", {"-001": {"D1@Boss": 70}})  # taken, but the hole cannot be built with it
    assert ti.configuration_table(from_file="t.xlsx")["rebuilt"][0]["rebuild_errors"][0]["feature"] == "Hole"
    show = doc.ShowConfiguration2
    doc.ShowConfiguration2 = lambda name: name != "-001" and show(name)  # its volume is not that of the one that stayed active
    family(tmp_path / "t.xlsx", {"-001": {"D1@Boss": 8}, "-002": {"D1@Boss": 9}})
    assert ti.configuration_table(from_file="t.xlsx")["rebuilt"] == [{"config": "-001", "error": "SolidWorks could not activate the configuration '-001'. Its volume and rebuild errors are not known."}, {"config": "-002", "volume_mm3": 9000}]


def test_derived_configuration_that_follows_its_parent(part, tmp_path: Path):
    """Its value was right before the parent's was changed, and has to be set again after it."""
    doc, own = part(), set()

    class Linked(Dimension):
        def SetSystemValue3(self, value, where, names):
            for n in names:
                own.add(n)
                for c in self.part.configs.values():
                    if c.Name == n or c.parent is self.part.configs[n] and c.Name not in own:
                        c.dims[self.name] = value
            return 0

    ti.configuration_table(rows=[{"config": "-001", "dimensions": {"D1@Boss": 6}}, {"config": "-001A", "parent": "-001"}])
    doc.dims["D1@Boss"] = Linked(doc, "D1@Boss")
    family(tmp_path / "t.xlsx", {"-001": {"D1@Boss": 7}, "-001A": {"D1@Boss": 6}})
    out = ti.configuration_table(from_file="t.xlsx")
    assert out["applied"] == 2 and out["rebuilt"] == [{"config": "-001", "volume_mm3": 7000}, {"config": "-001A", "volume_mm3": 6000}]


def test_rows_with_keys_that_nothing_reads_are_refused(part):
    doc = part()
    with pytest.raises(SwError, match=r"rows\[1\] does not take dimension, supress \(did you mean dimensions, suppress\?\); it takes config, .*Nothing was changed"):
        ti.configuration_table(rows=[{"config": "-001"}, {"config": "-002", "dimension": {"D1@Boss": 6}, "supress": ["Hole"]}])
    assert list(doc.configs) == ["Default"]


def test_a_table_file_needs_the_marking_of_every_configuration(part, tmp_path: Path, monkeypatch):
    doc = part()
    monkeypatch.setattr(registry, "APP", registry.App(Settings(workspace=tmp_path, audit_enabled=False, require_marking=True)))
    row = {"config": "-001", "dimensions": {"D1@Boss": 6}, "properties": {"ExportControl": "EAR99"}}
    for out in ({"export_csv": "t.csv"}, {"save_as": "t.xlsx"}):
        with pytest.raises(SwError, match="Export blocked: .* and Default has no 'ExportControl'"):
            ti.configuration_table(rows=[row], **out)
    assert list(doc.configs) == ["Default"] and not list(tmp_path.iterdir())  # said before anything is changed
    doc.configs["Default"].props["ExportControl"] = "CUI"
    out = ti.configuration_table(rows=[row], export_csv="t.csv")
    assert out["marking"] == "CUI, EAR99" and (tmp_path / "t.csv").exists()
    assert "marking" not in ti.configuration_table(columns=["D1@Boss"])


def test_configurations_that_go_on_following_their_parents(part, tmp_path: Path):
    """Each stands above the one it is derived from, and takes its value again whenever that one is set."""
    doc = part()

    class Linked(Dimension):
        def SetSystemValue3(self, value, where, names):
            for n in names:
                self.part.configs[n].dims[self.name] = value
                if below := [c.Name for c in self.part.configs.values() if c.parent is self.part.configs[n]]:
                    self.SetSystemValue3(value, where, below)
            return 0

    ti.configuration_table(rows=[{"config": "-001"}, {"config": "-001A", "parent": "-001"}, {"config": "-001B", "parent": "-001A"}])
    doc.dims["D1@Boss"] = Linked(doc, "D1@Boss")
    sizes = {"-001B": 3, "-001A": 4, "-001": 6}
    out = ti.configuration_table(rows=[{"config": n, "dimensions": {"D1@Boss": v}} for n, v in sizes.items()])
    assert {t["config"]: t["D1@Boss"] for t in out["configurations"] if t["config"] != "Default"} == sizes
    family(tmp_path / "t.xlsx", {n: {"D1@Boss": v + 10} for n, v in sizes.items()})
    out = ti.configuration_table(from_file="t.xlsx")
    assert {t["config"]: t["D1@Boss"] for t in out["configurations"] if t["config"] != "Default"} == {n: v + 10 for n, v in sizes.items()}


def test_mates_that_differ_between_configurations(part, tmp_path: Path, monkeypatch):
    """They are not in the tree itself. One that is out only because a component of it is says nothing of its own."""
    doc = part()
    monkeypatch.setattr(sys.modules[__name__].C, "swMateLOCK", 16, raising=False)
    ti.configuration_table(rows=[{"config": n} for n in ("-001", "-002")])
    gone = {"Bolt-1": {"-002"}, "Plate-1": set()}

    def mate(name: str, *parts: str) -> Hole:
        f = Hole(doc, name)
        f.IsSuppressed2 = lambda where, names: tuple(name in doc.configs[n].off or any(n in gone[p] for p in parts) for n in names)
        return f

    mates = {m.Name: (m, parts) for m, parts in ((mate("Distance1", "Plate-1"), {"Plate-1"}), (mate("Coincident1", "Bolt-1", "Plate-1"), {"Bolt-1", "Plate-1"}), (mate("Coincident2", "Bolt-1"), {"Bolt-1"}))}
    doc.GetType, doc.GetTitle, features = lambda: 2, lambda: "Fake.SLDASM", {"Hole": doc.hole} | {n: m for n, (m, _) in mates.items()}
    monkeypatch.setattr(ti.g, "feature_by_name", lambda d, name: features.get(name))
    monkeypatch.setattr(ti.g, "mates", lambda d: [m for m, _ in mates.values()])
    monkeypatch.setattr(ti.g, "components", lambda d: [SimpleNamespace(Name2=n) for n in gone])
    monkeypatch.setattr(tools_assembly, "_mate_row", lambda f: ({"name": f.Name}, mates[f.Name][1]))
    monkeypatch.setattr(Configuration, "GetComponentSuppressionState", lambda self, name: self.Name in gone[name], raising=False)
    ti.feature_action(features=["Distance1", "Coincident1"], action="suppress", configurations=["-001"])
    assert ti.configuration_table(columns=["$STATE@distance1"])["configurations"][1] == {"config": "-001", "$STATE@distance1": "S"}
    states = ["$STATE@Bolt<1>", "$STATE@Distance1", "$STATE@Coincident1"]
    assert ti.configuration_table(save_as="a.xlsx")["saved_columns"][-3:] == states  # Coincident2 follows the bolt
    t = tables.read_table(tmp_path / "a.xlsx")
    assert {n: [cells.get(tables.parse_header(h)) for h in states] for n, cells in t.rows.items()} == {"Default": ["U", "U", "U"], "-001": ["U", "S", "S"], "-002": ["S", "U", None]}
    ti.configuration_table(columns=states, export_csv="a.csv")
    assert (tmp_path / "a.csv").read_text().splitlines() == ["config," + ",".join(states), "Default,U,U,U", "-001,U,S,S", "-002,S,U,"]
    assert ti.configuration_table(from_file="a.xlsx", compare=True)["changes"] == []


def test_columns_and_names_that_mean_the_same(part, tmp_path: Path, monkeypatch):
    doc = part()
    for headers, cells in ((["$LIBRARY:MATERIAL@Fake", "$LIBRARY:MATERIAL@Old name"], ["6061-T6 (SS)", "6061-T6 (SS)"]), (["D1@Boss", "D1@Boss@Fake.Part"], ["|<v>5</v>", "|<v>6</v>"])):
        doc.Parameter = lambda name: doc.dims.get("@".join(name.split("@")[:2]))
        book(tmp_path / "t.xlsx", [["t"], ["", *headers], ["-001", *cells]])
        with pytest.raises(SwError, match="Column C, .*: column B sets the same in the model"):
            ti.configuration_table(from_file="t.xlsx", compare=True)
    # a table made for another model: all of its columns are looked for, and the tree is read once
    read = []
    monkeypatch.setattr(ti, "_driving_dimensions", lambda d: read.append(d) or ["D1@Boss"])
    book(tmp_path / "t.xlsx", [["t"], ["", *(f"D{i}@Other" for i in range(20))], ["-001"]])
    with pytest.raises(SwError, match="Column B, D0@Other: the model has no such dimension.*And 8 more"):
        ti.configuration_table(from_file="t.xlsx", compare=True)
    assert len(read) == 1
    # a .csv file that Excel has saved: -001 became -1
    ti.configuration_table(rows=[{"config": n, "dimensions": {"D1@Boss": 6}} for n in ("-001", "-002")])
    f = tmp_path / "fam.csv"
    f.write_text("config,D1@Boss\nDefault,5\n-1,6\n-2,8\n")
    with pytest.raises(SwError, match="A3: '-1' is what Excel makes of the model's '-001'.* A4: '-2'"):
        ti.configuration_table(from_file="fam.csv")
    f.write_text("config,D1@Boss\n-1,6\n-001,6\n5,6\n")  # both are meant here, and 5 is nothing else
    assert ti.configuration_table(from_file="fam.csv", compare=True)["new_configurations"] == ["-1", "5"]
    family(tmp_path / "t.xlsx", {"-1": {"D1@Boss": 6}})  # somebody typed that as a text
    assert ti.configuration_table(from_file="t.xlsx", compare=True)["new_configurations"] == ["-1"]


def test_replacing_a_table_file(part, tmp_path: Path):
    doc = part()
    f = book(tmp_path / "t.xlsx", [*HEAD, ["-001", "|<f>2+3</f><v>5</v>"]])
    was = f.read_bytes()
    with pytest.raises(SwError, match=r"formulas \(B3\).*Nothing was changed; save under another name"):
        ti.configuration_table(rows=[{"config": "-001"}], save_as="t.xlsx", overwrite=True)
    assert f.read_bytes() == was and list(doc.configs) == ["Default"]
    book(f, [*HEAD, ["-001", "|<v>5</v>"]])
    out = ti.configuration_table(rows=[{"config": "-001", "dimensions": {"D1@Boss": 6}, "suppress": ["Hole"], "material": "6061-T6 (SS)"}], save_as="t.xlsx", overwrite=True)
    assert out["replaced"] is True and out["saved_columns"] == ["$LIBRARY:MATERIAL@Fake", "D1@Boss", "$STATE@Hole"]
    assert tables.read_table(f).rows["-001"] == {D: 6.0, S: "S", Column("material", "Fake"): "solidworks materials:6061-T6 (SS)"}
    assert "replaced" not in ti.configuration_table(columns=["D1@Boss"], export_csv="a.csv")
    assert ti.configuration_table(columns=["D1@Boss"], export_csv="a.csv")["replaced"] is True
    assert (tmp_path / "a.csv").read_bytes() == b"config,D1@Boss\r\nDefault,5.0\r\n-001,6.0\r\n" and sorted(p.name for p in tmp_path.iterdir()) == ["a.csv", "t.xlsx"]


def test_replacing_a_file_that_is_ahead_of_the_model(part, tmp_path: Path):
    """What was typed into it and not applied yet is in no model, so it would be gone."""
    doc = part()
    f, c = tmp_path / "t.xlsx", tmp_path / "t.csv"
    book(f, [*HEAD, ["Default", "|<v>5</v>"], ["-001", "|<v>10</v>", "S", "BRK-1"], ["-002"]])
    c.write_text("config,D1@Boss,D9@Gone\nDefault,5,\n-001,6,3\n")
    for args, what in (({"save_as": "t.xlsx", "overwrite": True}, "the row -001"), ({"rows": [{"config": "-009", "dimensions": {"D1@Boss": 1}}], "save_as": "t.xlsx", "overwrite": True}, "the row -001"),
                       ({"export_csv": "t.csv"}, "the row -001, column C, D9@Gone")):
        was = (f.read_bytes(), c.read_bytes())
        with pytest.raises(SwError, match=f"holds values that this model does not have: {what}\\. Nothing was changed\\. Apply the file with from_file first"):
            ti.configuration_table(**args)
        assert (f.read_bytes(), c.read_bytes()) == was and list(doc.configs) == ["Default"]
    # applied and written over itself; written over again: its columns stay, also those that are the same everywhere
    out = ti.configuration_table(from_file="t.xlsx", save_as="t.xlsx", overwrite=True)
    assert out["replaced"] is True and list(tables.read_table(f).rows) == ["Default", "-001", "-002"]
    ti.feature_action(features=["Hole"], action="suppress", configurations=["Default", "-002"])
    out = ti.configuration_table(save_as="t.xlsx", overwrite=True)
    assert out["saved_columns"] == ["D1@Boss", "$STATE@Hole", "$PRP@PartNo"] and "note" not in out
    out = ti.configuration_table(columns=["D1@Boss"], save_as="t.xlsx", overwrite=True)
    assert out["saved_columns"] == ["D1@Boss"] and "The replaced file also had $STATE@Hole, $PRP@PartNo; name them in columns" in out["note"]
    # a layout without configurations is filled in; what cannot be read is not replaced
    out = ti.configuration_table(save_as=str(book(f, HEAD)), overwrite=True)
    assert out["saved_columns"] == ["D1@Boss", "$STATE@Hole", "$PRP@PartNo"] and tables.read_table(f).rows["-001"] == {D: 10.0, S: "S", P: "BRK-1"}
    book(f, [*HEAD, ["|<v>-1</v>", "|<v>5</v>"]])
    with pytest.raises(SwError, match="was not replaced, because what it holds cannot be told.*stored as the number -1.*Nothing was changed"):
        ti.configuration_table(save_as="t.xlsx", overwrite=True)


def test_table_without_columns(part, tmp_path: Path):
    """Reading and exporting give what differs between the configurations, not their names alone."""
    doc = part()
    ti.configuration_table(rows=[{"config": "-001", "dimensions": {"D1@Boss": 12.7}}])
    assert ti.configuration_table() == {"active": "Default", "configurations": [{"config": "Default", "D1@Boss": 5.0}, {"config": "-001", "D1@Boss": 12.7}]}
    ti.configuration_table(rows=[{"config": "-001", "suppress": ["Hole"], "properties": {"PartNo": "7"}}], export_csv="fam.csv")
    was = (tmp_path / "fam.csv").read_text()
    assert was.splitlines() == ["config,$STATE@Hole,$PRP@PartNo,D1@Boss", "Default,U,,5.0", "-001,S,7,12.7"]
    out = ti.configuration_table(export_csv="fam.csv")
    assert out["replaced"] is True and (tmp_path / "fam.csv").read_text() == was and "drops their zeros" in out["note"]
    (tmp_path / "fam.csv").write_text(was.replace("D1@Boss", "D1@Boss,$USER_NOTES").replace("12.7", "12.7,keep"))
    with pytest.raises(SwError, match=r"columns of notes \(\$USER_NOTES\)"):
        ti.configuration_table(export_csv="fam.csv")
    # too many values to list: the names, and how to read some of them
    for i in range(300):
        doc.AddConfiguration2(f"x{i}", "", "", 0, "", "", True).off = {"Hole"}
    out = ti.configuration_table()
    assert out["configurations"][1] == {"config": "-001"} and len(out["configurations"]) == 302 and "906 values of the table are not listed here" in out["note"]


def test_what_solidworks_derives_is_no_variant(part, tmp_path: Path, monkeypatch):
    """The configuration of a flat pattern view: the same part with its flat pattern on, and none that anybody could order."""
    doc = part()
    ti.configuration_table(rows=[{"config": "-001", "dimensions": {"D1@Boss": 6}}])
    flat = doc.AddConfiguration2("-001SM-FLAT-PATTERN", "", "", 0, "-001", "", True)
    flat.Type, flat.off, flat.dims = 3, {"Hole"}, dict(doc.configs["-001"].dims)
    doc.active = doc.configs["Default"]
    assert [t["config"] for t in ti.configuration_table(columns=["D1@Boss"])["configurations"]] == ["Default", "-001", "-001SM-FLAT-PATTERN"]  # to read, all of them
    out = ti.configuration_table(export_csv="a.csv")  # no $PARENT and no $STATE@Hole, which only that one has
    assert (tmp_path / "a.csv").read_text().splitlines() == ["config,D1@Boss", "Default,5.0", "-001,6.0"]
    assert "Not in the file: -001SM-FLAT-PATTERN, which SolidWorks derives for flat pattern views" in out["note"]
    assert ti.configuration_table(save_as="a.xlsx")["saved_columns"] == ["D1@Boss"] and list(tables.read_table(tmp_path / "a.xlsx").rows) == ["Default", "-001"]
    monkeypatch.setattr(registry, "APP", registry.App(Settings(workspace=tmp_path, audit_enabled=False, require_marking=True)))
    for n in ("Default", "-001"):
        doc.configs[n].props["ExportControl"] = "EAR99"
    assert ti.configuration_table(columns=["D1@Boss"], export_csv="b.csv")["marking"] == "EAR99"  # nobody marks the derived one
    del doc.configs["-001"].props["ExportControl"], doc.configs["Default"].props["ExportControl"]
    monkeypatch.setattr(registry, "APP", registry.App(Settings(workspace=tmp_path, audit_enabled=False)))
    out = ti.configuration_table(rows=[{"config": flat.Name, "dimensions": {"D1@Boss": 6}}], export_csv="c.csv")  # asked for by name
    assert (tmp_path / "c.csv").read_text().splitlines()[-1] == "-001SM-FLAT-PATTERN,6.0" and "Not in the file" not in out["note"]
    # nor is it a dash number on a drawing
    monkeypatch.setattr(tools_drawing.SW, "activate", lambda d: None)
    monkeypatch.setattr(tools_drawing, "_length_unit", lambda d: tools_drawing._LENGTH_UNITS[0])
    sheet = SimpleNamespace(Extension=SimpleNamespace(GetUserPreferenceInteger=lambda *a: 1))
    monkeypatch.setattr(sys.modules[__name__].C, "swUnitsLinearDecimalPlaces", 47, raising=False)
    cells = lambda *names: [r[0] for r in tools_drawing._tabulated_cells(sheet, doc, {"D1@Boss": "L"}, list(names) or None)]
    assert cells() == ["CONFIG", "Default", "-001"] and cells("-001SM-FLAT-PATTERN") == ["CONFIG", "-001SM-FLAT-PATTERN"]


def test_reading_properties_leaves_the_active_configuration(part, monkeypatch):
    """Working out a property of a configuration that was never active can leave that one active, as the help page of Get6 warns."""
    doc = part()
    ti.configuration_table(rows=[{"config": "-001", "properties": {"PartNo": "7"}}])
    get, asked = Configuration.Get6, []

    def wandering(self, name, cached):
        asked.append(cached)
        if not cached:
            doc.active = self
        return get(self, name, cached)

    monkeypatch.setattr(Configuration, "Get6", wandering)
    assert ti.configuration_table(columns=["$PRP@PartNo"]) == {"active": "Default", "configurations": [{"config": "Default", "$PRP@PartNo": None}, {"config": "-001", "$PRP@PartNo": "7"}]}
    assert doc.active.Name == "Default" and asked == [False, False]
    doc.configs[""] = Configuration("")
    assert tools_drawing._part_number_property(doc, "-001") == "PartNo" and doc.active.Name == "Default"
    monkeypatch.setattr(Configuration, "Get6", lambda self, name, cached: (0, "7", "", False, False))  # not worked out yet
    assert tools_drawing._part_number_property(doc, "-001") == "PartNo"


def test_gauges_the_file_does_not_tell(tmp_path: Path):
    """1/16 typed into a cell is a date, and a formula nobody calculated has no value: neither a gauge of 1.17 km nor none."""
    f = tmp_path / "g.xlsx"
    head = [["Type:", "Steel"], ["Revised:", 's="3"|<v>46143</v>'], ["Unit:", "Inches"], ["K-Factor:", "|<v>0.5</v>"], ["Gauge No.", "Gauge (Thickness)", "Available Bend Radius", "Remarks"]]
    good = ["Gauge 12", "|<v>0.1</v>", "0.1; 0.2", 't="e"|<v>#N/A</v>']
    assert gauge.parse_gauge_table(gauge.read_xlsx(book(f, [*head, good])))["gauges"] == [{"gauge": "Gauge 12", "thickness_mm": 2.54, "bend_radii_mm": [2.54, 5.08]}]
    book(f, [*head, good, ["Gauge 16", 's="3"|<v>46038</v>', "0.1"], ["Gauge 14", "|<f>1/14</f>", "0.1"], ["Gauge 10", "|<v>0.13</v>", 't="e"|<v>#REF!</v>'], ["See the standard"]])
    with pytest.raises(SwError, match="B7: a date, .* B8: a formula whose result is not in the file; .* C9: #REF! is an error"):
        gauge.read_xlsx(f)
    with pytest.raises(SwError, match="B4: a formula"):
        gauge.read_xlsx(book(f, [*head[:3], ["K-Factor:", "|<f>1/2</f>"], head[4], good]))
    grid = [["Gauge No.", "Gauge 5"], ["Thickness", "|<v>1</v>"], ["Angle", "Radius"], ["", "|<v>1</v>", "|<v>2</v>", "|<v>3</v>", "|<v>4</v>"], ["|<v>90</v>", "|<v>0.4</v>", "|<v>0.4</v>", "|<v>0.4</v>", 's="3"|<v>46038</v>']]
    with pytest.raises(SwError, match="E10: a date"):
        gauge.read_xlsx(book(f, [["Bend Type:", "K-Factor"], ["Unit:", "mm"], [], [], [], *grid]))


def test_comparing_works_in_read_only_mode(part, tmp_path: Path, monkeypatch):
    doc = part()
    monkeypatch.setattr(registry, "APP", registry.App(Settings(workspace=tmp_path, audit_enabled=False, read_only=True)))
    monkeypatch.setattr(SW, "_app", SimpleNamespace(RevisionNumber=lambda: "34.0.0", ActiveDoc=None, CommandInProgress=False))
    family(tmp_path / "t.xlsx", {"-001": {"D1@Boss": 9}})
    tool = next(f for f, _ in registry.TOOLS if f.__name__ == "configuration_table")
    assert json.loads(tool(from_file="t.xlsx", compare=True))["new_configurations"] == ["-001"]
    for args in ({"from_file": "t.xlsx"}, {"save_as": "u.xlsx"}, {"rows": [{"config": "a"}]}, {"from_file": "t.xlsx", "compare": True, "export_csv": "a.csv"}):
        with pytest.raises(SwError, match="read-only mode"):
            tool(**args)
    assert list(doc.configs) == ["Default"]


def test_drawing_tables_take_dimensions_only():
    with pytest.raises(SwError, match=r"names of dimensions, not \$PRP@PartNo"):
        tools_drawing._tabulated_cells(None, None, {"D1@Boss": "L", "$PRP@PartNo": "PART NO"}, None)
