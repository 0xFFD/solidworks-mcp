"""Dash-number tables in .xlsx and .csv files, read and written without Excel.

The layout is the one of a SolidWorks design table: a title in A1, below it a row of headers from column B on that say
what each column drives ('D1@Sketch1', '$STATE@Fillet1', '$PRP@PartNo'), and below that a row for each configuration
with its name in column A. The CSV files of configuration_table(export_csv=...), with 'config' in A1, are read as well.

A spreadsheet changes what people type (-003 becomes the number -3, 3-4 becomes a date), so whatever could have been
meant otherwise is refused by the name of its cell and never guessed.
"""

from __future__ import annotations

import csv
import io
import locale
import math
import os
import re
import tempfile
import xml.etree.ElementTree as ET
import zipfile
import zlib
from bisect import bisect_left, bisect_right
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.parsers import expat
from xml.sax.saxutils import escape

from .errors import SwError

UNITS = {"mm": 1.0, "cm": 10.0, "m": 1000.0, "in": 25.4, "ft": 304.8}  # mm in one of each
UNIT_NAMES = {"mm": "millimetres", "cm": "centimetres", "m": "metres", "in": "inches", "ft": "feet"}
_UNIT_WORDS = {w: u for u, words in {"mm": "mm millimetre millimetres millimeter millimeters", "cm": "cm centimetre centimetres centimeter centimeters",
                                     "m": "m metre metres meter meters", "in": "in inch inches", "ft": "ft foot feet"}.items() for w in words.split()}
_LIMIT = 20_000_000  # bytes a file may have, and may unpack to
_MOST = 5000  # rows and columns of a table, far more than a family has
_TITLE = "Design Table for:"


# ------------------------------------------------------------------------------------------------ cells of a file


@dataclass(frozen=True)
class Cell:
    value: str | float | bool
    kind: str = "text"  # text, number, bool, date, error, or uncalculated (a formula whose result is not in the file)
    formula: bool = False
    format: str = ""  # how Excel shows a number, unless it shows it as it is


@dataclass
class Sheet:
    name: str = ""
    cells: dict[tuple[int, int], Cell] = field(default_factory=dict)  # by row and column, counted from 1; no blank ones
    others: list[str] = field(default_factory=list)  # the tabs that were not read
    hidden: list[int] = field(default_factory=list)  # hidden rows
    hidden_columns: list[tuple[int, int]] = field(default_factory=list)  # first and last of each run of them
    merged: list[tuple[int, int, int, int]] = field(default_factory=list)  # first row and column, last row and column
    comma: bool = False  # numbers written with a decimal comma
    note: str = ""
    csv: bool = False


def letters(column: int) -> str:
    """The letters of a column counted from 1."""
    out = ""
    while column:
        column, rest = divmod(column - 1, 26)
        out = chr(65 + rest) + out
    return out


def _place(ref: str) -> tuple[int, int] | None:
    m = re.fullmatch(r"([A-Z]{1,3})(\d{1,7})", ref)
    if not m:
        return None
    column = 0
    for c in m[1]:
        column = column * 26 + ord(c) - 64
    return int(m[2]), column


class _AtRoot(Exception):
    pass


def _xml(data: bytes, what: str) -> ET.Element:
    """An XML part, its names without their namespaces (Excel's 'Strict' files use others). One with a DOCTYPE, which no
    Office file has, is refused before anything in it is used: its entities can expand without end."""
    def doctype(*_: Any) -> None:
        raise SwError(f"{what} holds a DOCTYPE, which no Excel file has; it was not read.")

    def root(*_: Any) -> None:
        raise _AtRoot

    look = expat.ParserCreate()
    look.StartDoctypeDeclHandler, look.StartElementHandler = doctype, root
    try:
        look.Parse(data, True)
    except _AtRoot:
        pass
    except expat.ExpatError as e:
        raise SwError(f"{what} is damaged ({e}).") from None
    try:
        tree = ET.fromstring(data)
    except ET.ParseError as e:
        raise SwError(f"{what} is damaged ({e}).") from None
    for el in tree.iter():
        el.tag = el.tag.rpartition("}")[2]
    return tree


class _Package:
    """The parts of an .xlsx file. What they unpack to is counted while it is read: a small file can hold gigabytes."""

    def __init__(self, path: Path):
        self.path, self.left = path, _LIMIT
        self.calculated = True  # whether the results of its formulas can be used; known after `tabs`
        try:
            if path.stat().st_size > _LIMIT:
                raise SwError(f"{path.name} is larger than {_LIMIT // 1_000_000} MB; a table of configurations is not.")
            self._zip = zipfile.ZipFile(path)
        except (OSError, zipfile.BadZipFile) as e:
            raise SwError(f"Could not read {path} as an .xlsx file: {e}. An .xls file or one with a password has to be saved as a plain .xlsx file first.") from None
        self.names = self._zip.namelist()

    def __enter__(self) -> _Package:
        return self

    def __exit__(self, *_: Any) -> None:
        self._zip.close()

    def xml(self, name: str) -> ET.Element | None:
        """A part, or None when the file does not have it."""
        if name not in self.names:
            return None
        try:
            with self._zip.open(name) as f:
                data = f.read(self.left + 1)
        except (OSError, RuntimeError, NotImplementedError, zipfile.BadZipFile, zlib.error) as e:
            raise SwError(f"Could not read {name} in {self.path.name}: {e}") from None
        self.left -= len(data)
        if self.left < 0:
            raise SwError(f"{self.path.name} unpacks to more than {_LIMIT // 1_000_000} MB; it was not read.")
        return _xml(data, f"{name} in {self.path.name}")

    def tabs(self) -> list[tuple[str, str, bool]]:
        """Name, part and visibility of each worksheet, in tab order: sheet1.xml is the tab that was made first, which may
        have been moved or deleted since."""
        book, rels = self.xml("xl/workbook.xml"), self.xml("xl/_rels/workbook.xml.rels")
        out = []
        if book is not None and (calc := book.find("calcPr")) is not None:
            self.calculated = calc.get("fullCalcOnLoad") not in ("1", "true")  # programs that write formulas without calculating them ask for it, and store 0
        if book is not None and rels is not None:
            by_id = {r.get("Id"): r for r in rels}
            for tab in book.iter("sheet"):
                rel = by_id.get(next((v for k, v in tab.items() if k.endswith("}id")), None))
                if rel is not None and (rel.get("Type") or "").endswith("/worksheet"):  # not a chart sheet
                    target = rel.get("Target") or ""
                    out.append((tab.get("name") or "", target.lstrip("/") if target.startswith("/") else f"xl/{target}", not tab.get("state", "visible").lower().endswith("hidden")))
        return out or [("", "xl/worksheets/sheet1.xml", True)]


def _plain(text: str) -> str:
    """The text of a cell: characters XML cannot hold are written as _x0007_."""
    return re.sub(r"_x([0-9A-Fa-f]{4})_", lambda m: chr(int(m[1], 16)), text).replace("\r\n", "\n")


def _text(el: ET.Element | None) -> str:
    """The text of a string item: plain, or in runs of their own format, without the reading aids of East Asian text."""
    if el is None:
        return ""
    return _plain("".join(t.text or "" for x in el for t in ([x] if x.tag == "t" else x.findall("t") if x.tag == "r" else [])))


# the formats a file names by number only; which of them are dates is told by that number
_BUILT_IN = {0: "", 49: "", 1: "0", 2: "0.00", 3: "#,##0", 4: "#,##0.00", 9: "0%", 10: "0.00%", 11: "0.00E+00", 12: "# ?/?", 13: "# ??/??", 37: "#,##0;(#,##0)", 38: "#,##0;(#,##0)",
             39: "#,##0.00;(#,##0.00)", 40: "#,##0.00;(#,##0.00)", 41: "#,##0", 43: "#,##0.00", 48: "##0.0E+0"}
_BUILT_IN |= dict.fromkeys((5, 6, 7, 8, 42, 44), "currency") | dict.fromkeys([*range(14, 23), *range(27, 37), *range(45, 48), *range(50, 59), *range(71, 82)], "date")


def _formats(styles: ET.Element | None) -> list[str]:
    """How each cell style shows a number: '' for as it is (General, Text), otherwise the format code."""
    if styles is None:
        return []
    known = _BUILT_IN | {int(f.get("numFmtId") or 0): f.get("formatCode") or "" for f in styles.iter("numFmt")}
    xfs = styles.find("cellXfs")
    codes = [known.get(n := int(xf.get("numFmtId") or 0), f"number format {n}") for xf in xfs] if xfs is not None else []
    return ["" if c.lower() == "general" else c for c in codes]


def _is_date(code: str) -> bool:
    """Whether a number format shows a date or a time: it has y, m, d, h or s outside quoted text, colours, conditions, and
    the letters that only stand for a space of their width (_x) or fill the cell (*x)."""
    if code == "date" or code.startswith("number format ") or code == "currency":
        return code == "date"
    return bool(re.search(r"[ymdhs]", re.sub(r'"[^"]*"|\\.|[_*].|\[(?!h+\]|m+\]|s+\])[^\]]*\]|general', "", code.lower())))


def _cell(c: ET.Element, shared: list[str], formats: list[str], calculated: bool) -> Cell | None:
    kind, v = c.get("t") or "n", c.find("v")
    formula = c.find("f") is not None
    text = v.text if v is not None else None
    if formula and not calculated:
        return Cell("", "uncalculated", True)
    if kind == "inlineStr":
        text = _text(c.find("is"))
    elif kind == "s" and text is not None:
        try:
            text = shared[int(text)]
        except (ValueError, IndexError):
            return Cell("a text that is not in the file", "error")
    elif text is None and formula and kind != "str":
        return Cell("", "uncalculated", True)
    elif kind == "str" and text is not None:
        text = _plain(text)
    if text is None or not text.strip():
        return None
    if kind == "n":
        try:
            number = float(text)
        except ValueError:
            return Cell(text, "error", formula)
        style = int(c.get("s") or 0)
        code = formats[style] if style < len(formats) else ""
        return Cell(number, "date" if _is_date(code) else "number", formula, "" if code == "0" and number.is_integer() else code)
    if kind == "b":
        return Cell(text.strip() == "1", "bool", formula)
    return Cell(text, {"e": "error", "d": "date"}.get(kind, "text"), formula)


def read_xlsx(path: str | Path) -> Sheet:
    """The cells of the first visible worksheet, a formula with the result that was saved with it."""
    path = Path(path)
    with _Package(path) as z:
        try:
            return _sheet(z)
        except ValueError as e:  # a number of a row, a style or a format that is none
            raise SwError(f"{path.name} is damaged ({e}).") from None


def _sheet(z: _Package) -> Sheet:
    tabs = z.tabs()
    name, part, _ = next((t for t in tabs if t[2]), tabs[0])
    strings, formats = z.xml("xl/sharedStrings.xml"), _formats(z.xml("xl/styles.xml"))
    shared = [_text(si) for si in strings.iter("si")] if strings is not None else []
    sheet = z.xml(part)
    if sheet is None:
        raise SwError(f"{z.path} has no first worksheet.")
    out = Sheet(name, others=[t[0] for t in tabs if t[1] != part])
    for col in [*sheet.iter("col")][:16384]:  # a sheet has no more columns
        if col.get("hidden") in ("1", "true"):
            out.hidden_columns.append((int(col.get("min") or 0), int(col.get("max") or 0)))
    for merge in sheet.iter("mergeCell"):
        first, last = (_place(x) for x in (merge.get("ref") or "").partition(":")[::2])
        if first and last:
            out.merged.append((*first, *last))
    row, arrays, single = 0, [], set()
    for r in sheet.iter("row"):
        row = int(r.get("r") or row + 1)
        if r.get("hidden") in ("1", "true"):
            out.hidden.append(row)
        column = 0
        for c in r.iter("c"):
            place = _place(c.get("r") or "") or (row, column + 1)  # the reference may be left out
            column = place[1]
            if cell := _cell(c, shared, formats, z.calculated):
                out.cells[place] = cell
            if (f := c.find("f")) is not None:
                single.add(place)
                if cell and cell.kind == "uncalculated" and f.get("ref") and f.get("t") != "shared":
                    arrays.append(f.get("ref"))
    room = 100_000
    for ref in arrays:  # one formula for several cells stands in the first of them; the others hold 0, or are not in the file
        first, last = (_place(x) for x in ref.partition(":")[::2])
        if first and last:
            room -= max(0, last[0] - first[0] + 1) * max(0, last[1] - first[1] + 1)
            if room < 0:
                raise SwError(f"{z.path.name} has array formulas ({ref}) whose results are not in the file; open the file in Excel and save it.")
            for place in ((i, j) for i in range(first[0], last[0] + 1) for j in range(first[1], last[1] + 1)):
                if place not in single:
                    out.cells[place] = Cell("", "uncalculated", True)
    return out


def text_of(cell: Cell) -> str:
    """A cell's text, a number as the file holds it."""
    return number_text(cell.value) if isinstance(cell.value, float) else str(cell.value)


def _read_csv(path: Path) -> Sheet:
    """The cells of a .csv file as text. Which of , ; and tab separates them is told by the header row, as Excel's own files
    follow the settings of the computer: with a semicolon, the decimal mark is a comma."""
    if path.stat().st_size > _LIMIT:
        raise SwError(f"{path.name} is larger than {_LIMIT // 1_000_000} MB; a table of configurations is not.")
    data, note = path.read_bytes(), ""
    try:
        text = data.decode("utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig")
    except UnicodeDecodeError:
        page = locale.getpreferredencoding(False)
        page = page if page.lower().replace("-", "") != "utf8" else "cp1252"
        text = data.decode(page, "replace")
        note = f"The file is not in UTF-8 and was read in the code page {page}: check letters outside A-Z in names and texts."
    best = Sheet(note=note, csv=True)
    for separator in ",;\t":
        try:
            rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"), newline=""), delimiter=separator))
        except csv.Error as e:
            raise SwError(f"{path.name} is damaged: {e}") from None
        if sum(map(len, rows)) > 1_000_000:  # 20 MB can hold ten million of them, which take gigabytes as cells
            raise SwError(f"{path.name} holds more than a million values; a table of configurations does not.")
        cells = {(i, j): Cell(v.replace("\r\n", "\n")) for i, row in enumerate(rows, 1) for j, v in enumerate(row, 1) if v.strip()}
        one = Sheet(cells=cells, comma=separator == ";", note=note, csv=True)
        if len(_headers(one)[1]) > len(_headers(best)[1]) or not best.cells:
            best = one
    return best


# ------------------------------------------------------------------------------------------------ the table in it


@dataclass(frozen=True)
class Column:
    """What a column drives: dimension, state (of a feature), component (its state), property, description, part_number,
    parent or material."""

    kind: str
    name: str = ""

    @property
    def header(self) -> str:
        if self.kind == "component":
            return "$STATE@" + re.sub(r"-(\d+)$", r"<\1>", self.name)  # Bolt-1 is written Bolt<1> there
        return {"dimension": "", "state": "$STATE@", "property": "$PRP@", "material": "$LIBRARY:MATERIAL@", "description": "$DESCRIPTION",
                "part_number": "$PARTNUMBER", "parent": "$PARENT"}[self.kind] + self.name


@dataclass
class Table:
    path: Path
    columns: dict[Column, str] = field(default_factory=dict)  # with the letters of the column in the file
    rows: dict[str, dict[Column, Any]] = field(default_factory=dict)  # by configuration: numbers, 'S' or 'U', text; no blank cells
    lines: dict[str, int] = field(default_factory=dict)  # the row of each configuration in the file
    unit: str | None = None  # of lengths, when the file says 'lengths in ...'
    named: dict[str, str] = field(default_factory=dict)  # units it names in other words, each with the cell that does
    exported: bool = False  # laid out as export_csv writes it, which has no title to state a unit in
    ignored_columns: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def cell(self, config: str, column: Column) -> str:
        return f"{self.columns[column]}{self.lines[config]}"


_WORDS = {"$DESCRIPTION": "description", "$PARTNUMBER": "part_number", "$PARENT": "parent"}
_NOT_READ = {"$COLOR", "$COMMENT", "$USER_NOTES", "$SW-MASS", "$SW-COG"}  # looks, remarks and results: nothing in the geometry follows them
_STATES = {"s": "S", "suppressed": "S", "u": "U", "unsuppressed": "U", "r": "U", "resolved": "U"}
HEADERS = ("'D1@Sketch1' (a dimension), '$STATE@Fillet1' (S or U), '$PRP@PartNo' (a property), '$DESCRIPTION', '$PARTNUMBER', "
           "'$PARENT' or '$LIBRARY:MATERIAL@Part1'; '$USER_NOTES' marks a column for people")


def parse_header(text: str) -> Column | None:
    """What a header stands for; None for one that is left alone. Not case sensitive, as in SolidWorks."""
    word, _, name = (x.strip() for x in text.partition("@"))
    word = word.upper()
    if not text.startswith("$"):
        if word and name:
            return Column("dimension", text)
    elif word in _NOT_READ:
        return None
    elif word in _WORDS and not name:
        return Column(_WORDS[word])
    elif name and word in ("$STATE", "$PRP", "$LIBRARY:MATERIAL"):
        return Column({"$STATE": "state", "$PRP": "property"}.get(word, "material"), name)
    raise SwError(f"'{text}' is not a header that can be applied. Headers are {HEADERS}")


_LENGTHS_IN = re.compile(r"\blengths?(?: are)? in\W{1,3}([a-z]+)", re.I)
# a word that can only be a unit; one that is not part of a size (10 mm, 19-inch) or of a part number (CM-100); and one that
# means other things as well, where a unit stands: (in), units: in, in feet
_NAMED_UNIT = re.compile(r"""(?:
    (?<![a-z\d])(inches|(?:milli|centi|micro)met(?:er|re)s?|mils|microns|yards)
  | (?<![a-z\d])(?<!\d[\s-])(inch|mm|cm)(?![\s-]?\d)
  | (?:[(\[:=]\s*|\bin\s+|\bunits?\s+)(in|ft|feet|(?-i:m)|met(?:er|re)s)(?=\s*(?:[)\],;.]|$))
)(?![a-z\d])""", re.I | re.X)


def _units_named(text: str) -> list[str]:
    """The units a text names, as UNITS has them; one that is not there by its word."""
    words = [next(filter(None, m.groups())).lower() for m in _NAMED_UNIT.finditer(text)]
    return [_UNIT_WORDS.get(w, w) for w in words]


def _headers(sheet: Sheet) -> tuple[int, dict[int, str]]:
    """The header row and its texts by column. In a design table it is row 2; rows above it are free text."""
    found: dict[int, dict[int, str]] = {}
    for (r, c), cell in sheet.cells.items():
        found.setdefault(r, {})[c] = str(cell.value).strip()
    fits = [r for r, row in sorted(found.items()) if row.get(1, "").lower() == "config" or any(c > 1 and ("@" in t or t.startswith("$")) for c, t in row.items())]
    if not fits:
        return 0, {}

    def reads(r: int) -> bool:
        """Whether the cells from B on are headers, up to an empty one."""
        row = found.get(r, {})
        texts = [row[c] for c in range(2, next(c for c in range(2, len(row) + 3) if c not in row))]
        try:
            for t in texts:
                parse_header(t)
        except SwError:
            return False
        return bool(texts)

    corner = found.get(1, {}).get(1, "").lower()
    untitled = not corner and found.get(2, {}).get(1) and reads(1) and not reads(2)  # row 2 is a configuration then, with a value such as $C
    r = 2 if 2 in fits and corner != "config" and not untitled else fits[0]
    return r, {c: t for c, t in sorted(found[r].items()) if c > 1 and t}


def _number(cell: Cell, comma: bool) -> float:
    value = cell.value
    if cell.kind == "text":
        text = str(value).strip()
        if comma:
            if re.fullmatch(r"[+-]?\d{1,3}(\.\d{3})+", text):
                raise ValueError(f"'{text}' could be a decimal number or one with thousands marked; write it with a decimal comma")
            text = text.replace(",", ".")
        if not re.fullmatch(r"[+-]?(\d+\.?\d*|\.\d+)(e[+-]?\d+)?", text, re.I):
            raise ValueError(f"'{value}' is not a number")
        value = float(text)
    elif cell.kind != "number":
        raise ValueError(f"{value} is not a number")
    elif "%" in cell.format:
        raise ValueError(f"{value * 100:g} % is a percentage; type the plain number")
    if not math.isfinite(value):
        raise ValueError("the number is too large")
    return float(value)


def number_text(value: float) -> str:
    """A number as Excel shows it in a cell that has no format of its own: 0.30000000000000004 is 0.3."""
    return str(int(value)) if value.is_integer() and abs(value) < 1e15 else f"{value:.15g}"


def unreadable(cell: Cell) -> str | None:
    """Why what was typed in a cell cannot be told from the file, or None."""
    if cell.kind == "uncalculated":
        return "a formula whose result is not in the file; open the file in Excel and save it"
    if cell.kind == "error":
        return f"{cell.value} is an error"
    if cell.kind == "date":
        return "a date, which Excel makes of entries such as 3-4 or 1.5; set the cell's format to Text (General for a dimension) and type it again"
    return None


def _no_number(what: str, cell: Cell, example: str, where: str) -> None:
    """Refuse a name or a part number that is a number by now."""
    if cell.kind == "number":
        raise ValueError(f"the {what} is stored as the number {number_text(cell.value)}, so zeros in front of it are lost (Excel turns {example} into {int(example)}). "
                         f"Set the format of {where} to Text, or type an apostrophe first, and type the {what.split()[-1]} again")


def _value(cell: Cell, kind: str, comma: bool) -> Any:
    """What a cell of the table means, or a ValueError that says why it cannot be told."""
    if why := unreadable(cell):
        raise ValueError(why)
    if kind == "dimension":
        return _number(cell, comma)
    if kind == "state":
        state = _STATES.get(str(cell.value).strip().lower())
        if state is None or cell.kind != "text":
            raise ValueError(f"'{cell.value}' is neither S (suppressed) nor U (unsuppressed)")
        return state
    if cell.kind == "bool":
        return str(cell.value).upper()
    if cell.kind == "number":
        if cell.format:
            raise ValueError(f"the number {number_text(cell.value)}, which Excel shows in the format {cell.format}; make the cell Text and type it as it should read")
        if kind in ("part_number", "parent"):
            _no_number("part number" if kind == "part_number" else "parent's name", cell, "007" if kind == "part_number" else "-003", "the cell")
        if "e" in (text := number_text(cell.value)):
            raise ValueError(f"the number {text}: Excel keeps 15 digits of a number and shortens it; make the cell Text and type it as it should read")
        return text
    return cell.value


def _name(cell: Cell | None) -> str:
    if cell is None or cell.kind == "text" and not str(cell.value).strip():
        raise ValueError("no configuration name although the row has values")
    _no_number("configuration name", cell, "-003", "column A")
    if cell.kind != "text":
        _value(cell, "property", False)
        raise ValueError(f"{cell.value} is not a configuration name")
    name = str(cell.value).strip()
    if "/" in name or "@" in name:
        raise ValueError(f"'{name}': SolidWorks allows no / or @ in a configuration name")
    return name


def read_table(path: str | Path, blank: bool = False) -> Table:
    """The configurations of a file and what it gives for them. Everything wrong with it is reported at once, by cell. One
    without any configuration is refused, unless `blank` ones are fine."""
    path = Path(path)
    sheet = _read_csv(path) if path.suffix.lower() == ".csv" else read_xlsx(path)
    top, headers = _headers(sheet)
    if not top:
        raise SwError(f"{path.name} has no header row{f' on its sheet {sheet.name}' if sheet.name else ''}: below the title in A1, the cells from B2 on say what each column drives. Headers are {HEADERS}.")
    corner = str(sheet.cells[top, 1].value).strip().lower() if (top, 1) in sheet.cells else ""
    out, bad = Table(path, exported=corner == "config", notes=[sheet.note] if sheet.note else []), []
    body: dict[int, dict[int, Cell]] = {}
    for (r, c), cell in sorted(sheet.cells.items()):
        if r > top:
            body.setdefault(r, {})[c] = cell
        elif (r < top or c == 1) and cell.kind == "text":
            stated = [u for w in _LENGTHS_IN.findall(cell.value) if (u := _UNIT_WORDS.get(w.lower()))]
            out.unit = out.unit or (stated[-1] if stated else None)  # the last: a title may start with the name of the part
            for u in _units_named(cell.value):
                out.named.setdefault(u, f"{letters(c)}{r} says '{cell.value.strip()}'")
    used = {c for cells in body.values() for c in cells}
    numbers: dict[int, Column] = {}
    columns = sorted(({*headers} | used) - {1})
    if len(columns) > _MOST:
        raise SwError(f"{path.name} has {len(columns)} columns; a table of configurations takes up to {_MOST}.")
    gap = next(c for c in range(2, len(headers) + 3) if c not in headers)
    twins: dict[tuple[str, str], str] = {}
    for c in columns:
        text, apart = headers.get(c, ""), c > gap  # after an empty header: a column of its own beside the table
        if (head := sheet.cells.get((top, c))) and head.kind == "uncalculated":
            bad.append(f"{letters(c)}{top}: {unreadable(head)}.")
            continue
        try:
            column = parse_header(text) if text and not (apart and "@" not in text and not text.startswith("$")) else None
        except SwError as e:
            bad.append(f"{letters(c)}{top}: {e}.")
            continue
        if column is None:
            out.ignored_columns.append(text or f"column {letters(c)}, which has no header")
        elif twin := twins.get((column.kind, column.name.lower())):
            bad.append(f"{letters(c)}{top}: '{text}' is also the header of column {twin}.")
        else:
            numbers[c] = column
            out.columns[column] = twins[column.kind, column.name.lower()] = letters(c)
    last, names, as_numbers, shortened = top, {}, [], []
    for r, cells in body.items():
        values = {c: cell for c, cell in cells.items() if c in numbers}
        if not values and 1 not in cells:
            continue
        if r > last + 1:
            out.notes.append(f"Row {r} and what follows it stand below an empty row and were not read.")
            break
        if r > top + _MOST:
            raise SwError(f"{path.name} has more than {_MOST} rows below its headers; a table of configurations takes up to that many.")
        last = r
        try:
            name = _name(cells.get(1))
            if twin := names.get(name.lower()):
                raise ValueError(f"'{name}' is the name in row {twin} as well")
        except ValueError as e:
            bad.append(f"A{r}: {e}.")
            continue
        out.lines[name] = names[name.lower()] = r
        row = out.rows.setdefault(name, {})
        for c, cell in values.items():
            kind, place = numbers[c].kind, f"{letters(c)}{r}"
            try:
                value = _value(cell, kind, sheet.comma)
            except ValueError as e:
                bad.append(f"{place}: {e}.")
                continue
            if value != "":
                row[numbers[c]] = value
            if kind == "dimension":
                shown = re.findall(r'"([^"]*)"|\\(")', cell.format)
                for u in filter(None, (_UNIT_WORDS.get("in" if mark else word.strip(" .").lower()) for word, mark in shown)):
                    out.named.setdefault(u, f"{place} is shown in the format {cell.format}")
            elif cell.kind == "number":
                as_numbers.append(place)
            elif sheet.csv and kind in ("part_number", "property", "description") and re.fullmatch(r"[+-]?\d([.,]\d+)?E\+\d+", str(value)):
                shortened.append(f"{place} ({value})")
    bad[:0] = _merged(sheet, top, last, numbers, used)
    if bad:
        raise SwError(f"{path.name} cannot be applied as it is. " + " ".join(bad[:12]) + (f" And {len(bad) - 12} more." if len(bad) > 12 else ""))
    if not out.rows and not blank:
        raise SwError(f"{path.name} has headers in row {top}, but no configuration name in column A right below them.")
    if sheet.others:
        out.notes.append(f"Only the sheet {sheet.name} was read, not {', '.join(sheet.others)}.")
    hidden_rows = set(sheet.hidden)
    if hidden := [n for n, r in out.lines.items() if r in hidden_rows]:
        out.notes.append(f"Hidden rows count as well: {', '.join(hidden)}.")
    if hidden := [f"{letters(c)} ({column.header})" for c, column in numbers.items() if any(a <= c <= b for a, b in sheet.hidden_columns)]:
        out.notes.append(f"Hidden columns count as well: {', '.join(hidden)}.")
    if as_numbers:
        out.notes.append(f"Stored as numbers, so any zeros typed in front of them or at the end of a decimal are gone: {_some(as_numbers)}. Where they matter, make the cell Text and type it again.")
    if shortened:
        out.notes.append(f"Excel writes long numbers to a .csv file like this, with digits missing: {_some(shortened)}. Check them.")
    if path.with_name(f"~${path.name}").exists():
        out.notes.append("The file seems to be open in Excel: what is not saved there was not read.")
    return out


def _some(items: list[str], most: int = 5) -> str:
    return ", ".join(items[:most]) + (f" and {len(items) - most} more" if len(items) > most else "")


def _merged(sheet: Sheet, top: int, last: int, numbers: Iterable[int], used: Iterable[int]) -> list[str]:
    """Merged cells of the table. Excel keeps one value for all of them, in the first, so the others would count as empty:
    below the headers those of a column that is read, in the header row those above any values."""
    read, filled = sorted((1, *numbers)), sorted({*used} - {1})
    out = []
    for r1, c1, r2, c2 in sheet.merged:
        within = lambda columns, a=c1, b=c2: columns[bisect_left(columns, a):bisect_right(columns, b)]
        rows, columns = range(max(r1, top + 1), min(r2, last) + 1), within(read)
        others = len(rows) * len(columns) - (r1 in rows and c1 in columns)
        if others > 0 or r1 <= top <= r2 and any((top, c) != (r1, c1) for c in within(filled)):
            out.append(f"{letters(c1)}{r1}:{letters(c2)}{r2} are merged, and only the first of them holds the value; unmerge them and give each cell its own.")
    return out


def same(kind: str, a: Any, b: Any) -> bool:
    """Whether a value of the file is the one of the model; numbers in mm or degrees, to a millionth."""
    if a is None or b is None:
        return a is b
    if kind == "dimension":
        return abs(a - b) <= 1e-6
    return str(a).replace("\r\n", "\n") == str(b).replace("\r\n", "\n") if kind != "material" else str(a).lower() == str(b).lower()


def parents_first(parents: dict[str, str | None], known: Iterable[str]) -> list[str]:
    """The configurations in an order in which each is made after its parent."""
    order, there, left = [], set(known), dict(parents)
    while left:
        ready = [n for n, p in left.items() if p is None or p in there]
        if not ready:
            n, p = next(iter(left.items()))
            raise SwError(f"The parent '{p}' of '{n}' is neither in the model nor in the table" + (", or they are parents of each other." if p in left else "."))
        order += ready
        there.update(ready)
        for n in ready:
            del left[n]
    return order


# ------------------------------------------------------------------------------------------------ writing


def replace_file(path: Path, data: bytes) -> None:
    """Write a file under a temporary name beside it and put it in place in one step, so that a failure leaves the old one
    whole and nobody reads half a file."""
    fd, name = tempfile.mkstemp(prefix=f"~{path.stem}-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(name, path)
    except PermissionError:
        raise SwError(f"{path} could not be written: it is open in another program (Excel keeps its files to itself) or read-only. Close it there and try again.") from None
    except OSError as e:
        raise SwError(f"{path} could not be written: {e}") from None
    finally:
        Path(name).unlink(missing_ok=True)


def check_replaceable(path: Path) -> None:
    """Says that a file is locked or read-only before work is done whose result could not be written."""
    try:
        path.open("r+b").close()
    except OSError as e:
        raise SwError(f"{path} could not be written ({e.strerror}): it is read-only or open in another program (Excel keeps its files to itself). "
                      "Close it there or give another name.") from None


def csv_bytes(rows: list[list[Any]], encoding: str = "utf-8") -> bytes:
    text = io.StringIO(newline="")
    csv.writer(text).writerows(rows)
    return text.getvalue().encode(encoding)


_NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
_XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG = "http://schemas.openxmlformats.org/package/2006"
_TYPE = "application/vnd.openxmlformats-officedocument"


def xlsx_bytes(rows: list[list[Any]], text_columns: Iterable[int] = ()) -> bytes:
    """A workbook with one sheet. Text cells, column A and `text_columns` (from 0) have the format Text, so that -003 typed
    there later stays -003 and 007 stays 007."""
    def cell(r: int, c: int, v: Any) -> str:
        if v is None or v == "":
            return ""
        ref = f"{letters(c + 1)}{r}"
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return f'<c r="{ref}"><v>{v!r}</v></c>'
        if len(v := str(v)) > 32767:
            raise SwError(f"{ref} would hold {len(v)} characters; a cell takes 32767.")
        v = re.sub(r"_(?=x[0-9A-Fa-f]{4}_)", "_x005F_", v.replace("\r\n", "\n"))
        v = re.sub(r"[\x00-\x08\x0b-\x1f\ufffe\uffff]", lambda m: f"_x{ord(m[0]):04X}_", v)
        return f'<c r="{ref}" s="1" t="inlineStr"><is><t xml:space="preserve">{escape(v)}</t></is></c>'

    width, as_text = max(map(len, rows)), {0, *text_columns}
    cols = "".join(f'<col min="{i + 1}" max="{i + 1}" width="{18 if i else 24}" style="{int(i in as_text)}" customWidth="1"/>' for i in range(width))
    body = "".join(f'<row r="{i}">{"".join(cell(i, j, v) for j, v in enumerate(row))}</row>' for i, row in enumerate(rows, 1))
    parts = {
        "[Content_Types].xml": f'<Types xmlns="{_PKG}/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>' + "".join(f'<Override PartName="/{p}" ContentType="{_TYPE}.{t}+xml"/>' for p, t in (
            ("xl/workbook.xml", "spreadsheetml.sheet.main"), ("xl/worksheets/sheet1.xml", "spreadsheetml.worksheet"), ("xl/styles.xml", "spreadsheetml.styles"),
            ("docProps/app.xml", "extended-properties"))) + "</Types>",
        "_rels/.rels": f'<Relationships xmlns="{_PKG}/relationships"><Relationship Id="rId1" Type="{_REL}/officeDocument" Target="xl/workbook.xml"/>'
        f'<Relationship Id="rId2" Type="{_REL}/extended-properties" Target="docProps/app.xml"/></Relationships>',
        "docProps/app.xml": '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"><Application>solidworks-mcp</Application></Properties>',
        "xl/workbook.xml": f'<workbook {_NS} xmlns:r="{_REL}"><sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="{_PKG}/relationships"><Relationship Id="rId1" Type="{_REL}/worksheet" Target="worksheets/sheet1.xml"/>'
        f'<Relationship Id="rId2" Type="{_REL}/styles" Target="styles.xml"/></Relationships>',
        "xl/styles.xml": f'<styleSheet {_NS}><fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts><fills count="2"><fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill></fills><borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="49" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/></cellXfs></styleSheet>',
        "xl/worksheets/sheet1.xml": f'<worksheet {_NS}><sheetViews><sheetView workbookViewId="0"><pane xSplit="1" ySplit="2" topLeftCell="B3" activePane="bottomRight" state="frozen"/>'
        f"</sheetView></sheetViews><cols>{cols}</cols><sheetData>{body}</sheetData></worksheet>",
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, xml in parts.items():
            z.writestr(name, _XML + xml)
    return out.getvalue()


def write_table(path: Path, title: str, unit: str, columns: list[Column], rows: dict[str, dict[Column, Any]]) -> None:
    """A table file; the lengths in `rows` are in `unit` already."""
    grid: list[list[Any]] = [[f"{_TITLE} {title} (lengths in {UNIT_NAMES[unit]}, angles in degrees)"], [None, *(c.header for c in columns)]]
    grid += [[name, *(values.get(c) for c in columns)] for name, values in rows.items()]
    if path.suffix.lower() == ".csv":
        replace_file(path, csv_bytes(grid, "utf-8-sig"))  # with the mark by which Excel knows UTF-8
    else:
        replace_file(path, xlsx_bytes(grid, [i for i, c in enumerate(columns, 1) if c.kind != "dimension"]))


# what a sheet can have besides its cells: kept by a rewrite or of no weight, and the names of the rest
_KEPT = {"sheetPr", "dimension", "sheetViews", "sheetFormatPr", "cols", "sheetData", "pageMargins", "pageSetup", "printOptions", "phoneticPr", "ignoredErrors"}
_EXTRAS = {"mergeCells": "merged cells", "conditionalFormatting": "conditional formatting", "dataValidations": "data validation", "hyperlinks": "links", "autoFilter": "a filter",
           "sheetProtection": "sheet protection", "headerFooter": "a header or footer", "legacyDrawing": "comments", "drawing": "pictures or charts", "tableParts": "an Excel table"}
_PARTS = re.compile(r"\[Content_Types\]\.xml|_rels/\.rels|docProps/(app|core|thumbnail)\.\w+|docMetadata/.*|xl/(workbook|styles|sharedStrings|calcChain|metadata)\.xml|"
                    r"xl/(_rels|theme|printerSettings)/.*|xl/worksheets/.*|.*/")


def _plain_styles(styles: ET.Element | None) -> set[int]:
    """The cell styles that show nothing but the file's normal look, with the number format General or Text."""
    if styles is None:
        return {0}

    def group(tag: str) -> list[str]:
        el = styles.find(tag)
        return [ET.tostring(x, encoding="unicode") for x in el] if el is not None else []

    fonts, fills, borders = group("fonts"), group("fills"), group("borders")
    pick = lambda items, i: items[i] if i < len(items) else ""
    out = set()
    for i, xf in enumerate(xfs if (xfs := styles.find("cellXfs")) is not None else ()):
        n = {k: int(xf.get(k) or 0) for k in ("numFmtId", "fontId", "fillId", "borderId")}
        if (n["numFmtId"] in (0, 49) and pick(fonts, n["fontId"]) == pick(fonts, 0) and not re.search(r'patternType="(?!none")|gradient', pick(fills, n["fillId"]))
                and "style=" not in pick(borders, n["borderId"]) and not len(xf)):
            out.add(i)
    return out


def lost_by_replacing(path: Path) -> list[str]:
    """What a file holds that `write_table` would not write again: a file made by it has nothing of the kind, also after
    someone edited its values in Excel. Only the widths of the columns do not count."""
    lost = []
    if path.suffix.lower() != ".csv":
        with _Package(path) as z:
            tabs, plain = z.tabs(), _plain_styles(z.xml("xl/styles.xml"))
            if len(tabs) > 1:
                lost.append(f"{len(tabs)} sheets")
            if (book := z.xml("xl/workbook.xml")) is not None and book.find("definedNames") is not None:
                lost.append("named cells")
            strings = z.xml("xl/sharedStrings.xml")
            if strings is not None and any(x.tag == "r" for si in strings.iter("si") for x in si):
                lost.append("text with formats inside a cell")
            for name, part, _ in tabs:
                sheet = z.xml(part)
                if sheet is None:
                    continue
                where = f" on {name}" if len(tabs) > 1 else ""
                cells = list(sheet.iter("c"))
                if formulas := [c.get("r") or "?" for c in cells if c.find("f") is not None]:
                    lost.append(f"formulas{where} ({', '.join(formulas[:5])}{', ...' if len(formulas) > 5 else ''})")
                if marked := [c.get("r") or "?" for c in cells if int(c.get("s") or 0) not in plain]:
                    lost.append(f"cell formats{where} ({', '.join(marked[:5])}{', ...' if len(marked) > 5 else ''})")
                lost += dict.fromkeys(_EXTRAS.get(x.tag, x.tag) + where for x in sheet if x.tag not in _KEPT)
            if extra := [n for n in z.names if not _PARTS.fullmatch(n)]:
                lost.append(f"other content ({', '.join(extra[:3])}{', ...' if len(extra) > 3 else ''})")
    sheet = _read_csv(path) if path.suffix.lower() == ".csv" else read_xlsx(path)
    top, headers = _headers(sheet)
    if not top:
        return [*lost, "cells that are not a table of configurations"]
    if above := [f"{letters(c)}{r}" for (r, c), v in sorted(sheet.cells.items()) if r < top and not str(v.value).startswith(_TITLE)]:
        lost.append(f"text above the table ({', '.join(above[:5])})")

    def kept(text: str) -> bool:
        try:
            return parse_header(text) is not None
        except SwError:
            return False

    columns = {c for c, text in headers.items() if kept(text)} | {1}
    if notes := [headers.get(c) or f"column {letters(c)}" for c in sorted({c for r, c in sheet.cells if r >= top} - columns)]:
        lost.append(f"columns of notes ({', '.join(notes[:5])})")
    rows = sorted({r for r, _ in sheet.cells if r >= top})
    if gap := next((b for a, b in zip(rows, rows[1:]) if b > a + 1), None):
        lost.append(f"what stands below the table (from row {gap})")
    return lost
