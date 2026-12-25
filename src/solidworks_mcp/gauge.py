"""Sheet metal gauge tables (.xlsx) read without Excel.

SolidWorks reads its gauge tables through Microsoft Excel, so on machines without Excel they cannot be used
in the part. The files are plain Office Open XML, so the values are read here directly and applied as the
sheet thickness and bend radius.
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from .errors import SwError

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_TO_MM = {"millimeters": 1.0, "millimetres": 1.0, "millimeter": 1.0, "millimetre": 1.0, "mm": 1.0, "inches": 25.4, "inch": 25.4, "in": 25.4, '"': 25.4}
_KINDS = {"kfactor": "k_factor", "bendallowance": "bend_allowance", "benddeduction": "bend_deduction"}


def _first_sheet(z: zipfile.ZipFile) -> str:
    """The part of the first tab that is a worksheet. The tab order is in the workbook; sheet1.xml is the tab that was
    made first, which may have been moved or deleted since."""
    try:
        rels = {r.get("Id"): r for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))}
        for tab in ET.fromstring(z.read("xl/workbook.xml")).iter(f"{_NS}sheet"):
            rel = rels.get(tab.get(_REL_ID))
            if rel is not None and (rel.get("Type") or "").endswith("/worksheet"):  # not a chart sheet
                target = rel.get("Target") or ""
                return target.lstrip("/") if target.startswith("/") else f"xl/{target}"
    except KeyError:  # no workbook part
        pass
    return "xl/worksheets/sheet1.xml"


def read_xlsx(path: str | Path) -> list[dict[str, str]]:
    """Rows of the first worksheet as {column letter: text}."""
    try:
        z = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as e:
        raise SwError(f"Could not read {path} as an .xlsx file: {e}") from None
    with z:
        names = z.namelist()
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(f"{_NS}si"):
                shared.append("".join(t.text or "" for t in si.iter(f"{_NS}t")))
        sheet = _first_sheet(z)
        if sheet not in names:
            raise SwError(f"{path} has no first worksheet.")
        rows = []
        for r in ET.fromstring(z.read(sheet)).iter(f"{_NS}row"):
            row = {}
            for c in r.iter(f"{_NS}c"):
                v = c.find(f"{_NS}v")
                if v is not None and v.text is not None:
                    text = shared[int(v.text)] if c.get("t") == "s" else v.text
                else:
                    inline = c.find(f"{_NS}is")
                    text = "".join(t.text or "" for t in inline.iter(f"{_NS}t")) if inline is not None else ""
                m = re.match(r"[A-Z]+", c.get("r") or "")
                if m and text.strip():
                    row[m.group(0)] = text.strip()
            rows.append(row)
        return rows


def _number(text: str) -> float | None:
    """A cell's number, also when it was typed as text with a decimal comma or as a fraction ('7/64', '1 1/2'); None when it is not one."""
    t = (text or "").strip().replace(",", ".")
    if m := re.fullmatch(r"(?:(\d+)[ -]+)?(\d+)/([1-9]\d*)", t):
        return int(m.group(1) or 0) + int(m.group(2)) / int(m.group(3))
    return float(t) if re.fullmatch(r"[+-]?(\d+\.?\d*|\.\d+)(e[+-]?\d+)?", t, re.I) else None


def _radii(text: str, comma_decimal: bool) -> list[float] | None:
    """Radii listed in one cell: '1.0; 2.0', '1,2,3', or '0,5;1,0' where the comma is the decimal mark."""
    parts = text.split(";") if ";" in text or comma_decimal else text.split(",")
    values = [_number(x) for x in parts if x.strip()]
    return None if None in values else values  # type: ignore[return-value]


def _key(row: dict[str, str]) -> str:
    return row.get("A", "").rstrip(":").strip().lower()


def _plain(text: str) -> str:
    """A header's words as they are compared: 'K-Factor', 'K factor' and 'KFactor' are one."""
    return re.sub(r"[\s_-]+", "", text).lower()


def parse_gauge_table(rows: list[dict[str, str]]) -> dict:
    """A SolidWorks gauge table: header lines (Type, Process, K-Factor or Bend Type, Unit), then the gauges in one of
    two layouts. Either one row each with name, thickness and available bend radii; or, where the bend values depend
    on the angle, a block each with name, thickness, and a grid of K-factors, bend allowances or bend deductions over
    radius and angle, given as 'values' {angle: [one per bend radius]}. Lengths are returned in mm. Gauges whose numbers
    cannot be read are listed as 'unread'."""
    rows = [r for r in rows if r]
    start = next((i for i, r in enumerate(rows) if _key(r).startswith("gauge")), len(rows))
    head = {_plain(_key(r)): r["B"] for r in rows[:start] if _key(r) and r.get("B")}
    named = head.get("unit") or head.get("units")
    unit = _TO_MM.get(named.strip().rstrip(".").lower()) if named else 1.0
    if unit is None:
        raise SwError(f"Unknown gauge table unit '{named}'; expected millimeters or inches.")
    k = None
    if "kfactor" in head:
        k = _number(head["kfactor"])
        if k is None or not 0 < k <= 1:
            raise SwError(f"The gauge table's K-factor '{head['kfactor']}' is not a number between 0 and 1.")
    out = {"type": head.get("type"), "process": head.get("process"), "k_factor": k}
    if start + 1 < len(rows) and _key(rows[start + 1]).startswith("thickness"):
        kind = _KINDS.get(_plain(head.get("bendtype", "")))
        if kind is None:
            raise SwError(f"Unknown bend type '{head.get('bendtype')}' in the gauge table; expected K-Factor, Bend Allowance or Bend Deduction.")
        out |= {"kind": kind, "gauges": _angle_blocks(rows[start:], unit, 1.0 if kind == "k_factor" else unit)}
    else:
        out |= _gauge_rows(rows[start + 1:], unit, "," in head.get("kfactor", ""))
    if not named:  # 0.0747 is a gauge in inches and a foil in millimetres
        raise SwError("The gauge table does not say its unit: put a row 'Unit:' with 'millimeters' or 'inches' next to it above the gauges.")
    return out


def _gauge_rows(rows: list[dict[str, str]], unit: float, comma_decimal: bool) -> dict:
    """The gauges of a table with one row each: name, thickness and bend radii."""
    gauges, unread = [], []
    comma_decimal = comma_decimal or any(
        "," in r.get("B", "") or ("," in r.get("C", "") and ";" in r.get("C", "")) or re.match(r"0,\d", r.get("C", "")) for r in rows)
    for row in rows:
        if _key(row).startswith(("gauge no", "thickness", "angle")):
            raise SwError("The gauge table mixes two layouts; use one of the SolidWorks sample tables as the pattern.")
        a, thickness, radii = row.get("A", ""), _number(row.get("B", "")), _radii(row.get("C", ""), comma_decimal)
        if a and thickness is not None and radii is not None:
            gauges.append({"gauge": " ".join(a.split()), "thickness_mm": round(thickness * unit, 4), "bend_radii_mm": [round(r * unit, 4) for r in radii]})
        elif a and row.get("B"):  # a remark or a footer has no second cell
            unread.append({"gauge": " ".join(a.split()), "thickness": row["B"], "bend_radii": row.get("C", "")})
    if not gauges:
        raise SwError("The table has no gauge rows (expected 'Gauge No.' followed by gauge, thickness and bend radii)." + _unread_text(unread))
    return {"gauges": gauges} | ({"unread": unread} if unread else {})


def _unread_text(unread: list[dict]) -> str:
    """What to say about gauges whose numbers cannot be read."""
    rows = "; ".join(f"{g['gauge']} (thickness '{g['thickness']}', radii '{g['bend_radii']}')" for g in unread)
    return f" These rows are not plain numbers in the table's unit: {rows}." if rows else ""


def _angle_blocks(rows: list[dict[str, str]], unit: float, value_unit: float) -> list[dict]:
    """The gauges of a table that has a grid over radius and angle for each: 'Gauge No.', 'Thickness' and
    'Angle | Radius' rows, a row with the radii, then a row for each angle."""
    starts = [i for i, r in enumerate(rows) if _key(r).startswith("gauge")] + [len(rows)]
    gauges = []
    for i, end in zip(starts, starts[1:]):
        block = rows[i:end]
        name = " ".join(block[0].get("B", "").split())
        bad = SwError(f"The block of '{name or 'a gauge'}' in the gauge table is not laid out as expected: 'Gauge No.', 'Thickness' and "
                      "'Angle | Radius' rows, a row of radii, then one row of values for each angle.")
        if not name or len(block) < 5 or not _key(block[1]).startswith("thickness") or _key(block[2]) != "angle" or _key(block[3]):
            raise bad
        thickness = _number(block[1].get("B", ""))
        columns = sorted(block[3], key=lambda c: (len(c), c))
        radii = [_number(block[3][c]) for c in columns]
        values = {}
        for row in block[4:]:
            angle, line = _number(row.get("A", "")), [_number(row.get(c, "")) for c in columns]
            if angle is None or None in line:
                raise bad
            values[f"{angle:g}"] = [round(v * value_unit, 4) for v in line]
        if thickness is None or None in radii:
            raise bad
        gauges.append({"gauge": name, "thickness_mm": round(thickness * unit, 4), "bend_radii_mm": [round(r * unit, 4) for r in radii], "values": values})
    return gauges


def _gauge_number(text: str) -> str | None:
    """'14' from '14', 'Gauge 14', '14 ga.' or '#14'; None for anything else ('1/4' is a size in inches)."""
    m = re.fullmatch(r"(?:(?:gauge|gage|ga|no)\.?|#)?\s*(\d+(?:\.\d+)?)\s*(?:(?:gauge|gage|ga)\.?)?", text)
    return m.group(1) if m else None


def find_gauge(table: dict, gauge: str) -> dict:
    """The row for a gauge given as 'Gauge 14', '14 Gauge' or just '14'."""
    want = " ".join(str(gauge).split()).lower()
    num = _gauge_number(want)
    names = [g["gauge"].lower() for g in table["gauges"]]
    for match in (lambda n: n == want, lambda n: num is not None and _gauge_number(n) == num):
        for name, g in zip(names, table["gauges"]):
            if match(name):
                return g
        for g in table.get("unread", []):
            if match(g["gauge"].lower()):
                raise SwError(f"The gauge '{gauge}' in the table cannot be read." + _unread_text([g]))
    raise SwError(f"No gauge '{gauge}' in the table. Gauges: {', '.join(g['gauge'] for g in table['gauges'])}")


def gauge_of_thickness(table: dict, thickness: float) -> dict:
    """The gauge a sheet of this thickness (mm) is, within 1 %."""
    best = min(table["gauges"], key=lambda g: abs(g["thickness_mm"] - thickness))
    if abs(best["thickness_mm"] - thickness) > 0.01 * thickness:
        sizes = ", ".join(f"{g['gauge']} ({g['thickness_mm']:g} mm)" for g in table["gauges"])
        raise SwError(f"The gauge table has no gauge {thickness:g} mm thick, as the sheet is. It has {sizes}." + _unread_text(table.get("unread", [])))
    return best


def _between(at: float, grid: list[float], what: str) -> tuple[int, int, float]:
    """The grid values around `at` (their indices) and how far it is from the first to the second."""
    for i, v in enumerate(grid):
        if abs(at - v) < 1e-3:
            return i, i, 0.0
    order = sorted(range(len(grid)), key=grid.__getitem__)
    for i, k in zip(order, order[1:]):
        if grid[i] < at < grid[k]:
            return i, k, (at - grid[i]) / (grid[k] - grid[i])
    raise SwError(f"The gauge table has no value for {what} {at:g}; it goes from {min(grid):g} to {max(grid):g}.")


def bend_value(table: dict, gauge: dict, angle: float, radius: float) -> tuple[str, float]:
    """What a gauge table gives for a bend of this angle (degrees) and inside radius (mm): ('k_factor' | 'bend_allowance' |
    'bend_deduction', the value). Between the angles and radii of a grid K-factors and allowances are interpolated in straight
    lines, deductions between angles by the allowances they stand for: with one K-factor an allowance grows evenly with the
    angle, a deduction with the tangent of half of it."""
    if "values" not in gauge:
        if table.get("k_factor") is None:
            raise SwError("The gauge table gives no K-factor, bend allowance or bend deduction; give one of them yourself.")
        if gauge["bend_radii_mm"] and all(abs(radius - r) > 1e-3 for r in gauge["bend_radii_mm"]):
            raise SwError(f"{gauge['gauge']} allows bend radii {gauge['bend_radii_mm']} mm, not {radius:g}.")
        return "k_factor", table["k_factor"]
    rows, angles, kind, t = list(gauge["values"].values()), [float(a) for a in gauge["values"]], table["kind"], gauge["thickness_mm"]
    a0, a1, fa = _between(angle, angles, "a bend angle of")
    r0, r1, fr = _between(radius, gauge["bend_radii_mm"], "an inside radius of")
    low, high = (rows[a][r0] + (rows[a][r1] - rows[a][r0]) * fr for a in (a0, a1))
    by_length = kind == "bend_deduction" and a0 != a1
    if by_length:
        if max(angles[a0], angles[a1]) > 179:
            raise SwError(f"The gauge table has no bend deduction for a bend of {angle:g} degrees, only for {angles[a0]:g} and {angles[a1]:g}, and nothing between "
                          "them can be worked out: towards 180 degrees a deduction grows without limit. Give k_factor or bend_allowance yourself.")
        low, high = bend_length(kind, low, angles[a0], radius, t), bend_length(kind, high, angles[a1], radius, t)
    value = low + (high - low) * fa
    return kind, round(bend_length(kind, value, angle, radius, t) if by_length else value, 6)  # the deduction for a length, as the length for one


def in_table(gauge: dict, angle: float, radius: float) -> bool:
    """Whether a gauge's own value holds for this bend, rather than one worked out between those of its grid."""
    return "values" not in gauge or all(any(abs(at - v) < 1e-3 for v in grid) for at, grid in (
        (angle, [float(a) for a in gauge["values"]]), (radius, gauge["bend_radii_mm"])))


def bend_length(kind: str, value: float, angle: float, radius: float, thickness: float) -> float:
    """Length of flat sheet (mm) that goes into a bend, its allowance, from a K-factor, a bend allowance or a bend deduction.
    A deduction is what the two legs, measured to their outer virtual sharp, are longer than the sheet."""
    a = math.radians(angle)
    if kind == "k_factor":
        return a * (radius + value * thickness)
    return value if kind == "bend_allowance" else 2 * math.tan(a / 2) * (radius + thickness) - value


def as_k_factor(kind: str, value: float, angle: float, radius: float, thickness: float) -> float:
    """The K-factor that gives a bend the same flat length: between 0 (the inside of the bend) and 1 (its outside) for any
    real one, about 0.3 to 0.5 for most."""
    return (bend_length(kind, value, angle, radius, thickness) / math.radians(angle) - radius) / thickness
