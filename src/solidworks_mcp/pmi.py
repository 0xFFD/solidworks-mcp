"""Datums, tolerances and finishes on the model itself (PMI): whether an exported file still has them, and the list of
characteristics an inspection starts from (AS9102 Form 3)."""

from __future__ import annotations

import contextlib
import re
import zipfile
import zlib
from pathlib import Path
from typing import Any

import pywintypes

from .com import SW, doc_kind
from .errors import SwError
from .tables import csv_bytes, replace_file, xlsx_bytes

HEADER = ["No.", "feature", "type", "datum references", "nominal", "lower", "upper", "unit", "result", "gauge"]
_STEP_PMI = re.compile(r"\b(?:GEOMETRIC_TOLERANCE|DIMENSIONAL_SIZE|DIMENSIONAL_LOCATION|DATUM_FEATURE|DRAUGHTING_CALLOUT|\w*ANNOTATION_OCCURRENCE)\b")
_HEAD, _MOST = 4000, 50_000_000  # where in an entry its data starts at the latest, and how much of it is unpacked


def in_step(text: str) -> bool:
    """Whether a STEP file holds tolerances or datums, as data or as drawn annotations."""
    return _STEP_PMI.search(text) is not None


def in_edrawings(path: Path) -> bool | None:
    """Whether annotations of the model are in an eDrawings file (.eprt, .easm). None when it could not be looked at: the
    format is not documented. It is a zip archive whose entry eModel holds a zlib stream, and in there every annotation of
    a model has an annotdimcategory, which is 3 for datums and tolerances and 2 for the dimensions of a feature."""
    try:
        with zipfile.ZipFile(path) as z:
            models = [z.read(i) for i in z.infolist() if "emodel" in i.filename.lower() and i.file_size < _MOST]
    except (OSError, zipfile.BadZipFile, RuntimeError, NotImplementedError, zlib.error):
        return None
    read = False
    for data in models:
        for at in range(min(len(data), _HEAD)):
            if data[at] != 0x78:  # how a zlib stream begins
                continue
            try:
                text = zlib.decompressobj().decompress(data[at:], _MOST)
            except zlib.error:
                continue
            if len(text) > 1000:  # a few bytes can pass for a stream by chance
                read = True
                if re.search(rb"annotdimcategory=(?:\d*:)*3\b", text):
                    return True
    return False if read else None


def _symbols() -> dict[int, str]:
    """The annotations that say something of the tolerances of a face, in words."""
    C = SW.C
    return {C.swDatumTag: "datum", C.swDatumTargetSym: "datum target", C.swGTol: "feature control frame", C.swSFSymbol: "surface finish", C.swWeldSymbol: "weld symbol"}


def annotations(doc: Any) -> list[Any]:
    """The annotations of a part or assembly that say more than its shape: datums, tolerances, finishes, weld symbols, and
    dimensions that are not those of a sketch or feature (which are named D1, D2, ...)."""
    kinds, dimension = _symbols(), SW.C.swDisplayDimension
    found = SW.cast_all(SW.cast(doc.Extension, "IModelDocExtension").GetAnnotations() or [], "IAnnotation")
    return [a for a in found if (t := a.GetType()) in kinds or t == dimension and not re.fullmatch(r"D\d+", a.GetName() or "")]


def label(annotation: Any) -> str:
    """What an annotation of a model is, for somebody who does not know it as DetailItem1: datum A (DetailItem1)."""
    kind = _symbols().get(annotation.GetType(), "dimension")
    if annotation.GetType() == SW.C.swDatumTag:
        kind += f" {SW.cast(annotation.GetSpecificAnnotation(), 'IDatumTag').GetLabel()}"
    return f"{kind} ({annotation.GetName()})"


def on_drawing(ddoc: Any) -> bool:
    """Whether a drawing shows a datum, a tolerance, a finish or a weld symbol, or a dimension with limits of its own."""
    C, kinds = SW.C, _symbols()
    for sheet_views in SW.drawing(ddoc).GetViews() or []:  # the first of each sheet is the sheet itself
        for a in (a for v in SW.cast_all(list(sheet_views), "IView") for a in SW.cast_all(v.GetAnnotations() or [], "IAnnotation")):
            t = a.GetType()
            if a.Visible == C.swAnnotationHidden or t not in kinds and t != C.swDisplayDimension:
                continue
            if t in kinds:
                return True
            dim = SW.cast(SW.cast(a.GetSpecificAnnotation(), "IDisplayDimension").GetDimension2(0), "IDimension")
            tol = SW.cast(dim.Tolerance, "IDimensionTolerance") if dim is not None else None
            if tol is not None and tol.Type not in (C.swTolNONE, C.swTolBASIC):
                return True
    return False


def numbers_left(doc: Any) -> str | None:
    """What to say after the length unit of a document changed: the numbers of a feature control frame are text and stay."""
    if doc_kind(doc) == "drawing":
        found = [a for views in SW.drawing(doc).GetViews() or [] for v in SW.cast_all(list(views), "IView") for a in SW.cast_all(v.GetAnnotations() or [], "IAnnotation")]
    else:
        found = annotations(doc)
    n = sum(a.GetType() == SW.C.swGTol for a in found)
    if not n:
        return None
    return (f"The numbers of {'the feature control frame' if n == 1 else f'the {n} feature control frames'} here did not change with the unit, so they now "
            "mean something else (0.4 mm would read as 0.4 in). Change the unit back, or make the frames again.")


def carried(doc: Any) -> dict[str, int]:
    """How many of them a model has, by file: an assembly's own and those of the parts in it."""
    models = {doc.GetPathName() or doc.GetTitle(): doc}
    if doc_kind(doc) == "assembly":
        for c in SW.cast_all(SW.assembly(doc).GetComponents(False) or [], "IComponent2"):
            if c.GetPathName() not in models and (m := c.GetModelDoc2()) is not None:
                models[c.GetPathName()] = SW.cast(m, "IModelDoc2")
    return {Path(name).name: n for name, m in models.items() if (n := len(annotations(m)))}


def left_out(doc: Any, protocol: str) -> str | None:
    """What to say when a STEP file came out without the annotations of its model."""
    have = {}
    with contextlib.suppress(Exception):  # the file is written; a count that fails does not change that
        have = carried(doc)
    if not have:
        return None
    parts = doc_kind(doc) == "assembly" and set(have) - {_file_of(doc)}
    return (f"The datums, tolerances and other annotations of {_whose(have)} are not in this file: SolidWorks writes only the shape into {protocol}. Whoever works from it does not see "
            f"them. Send a drawing or an eDrawings file ({'an .eprt of each part, as an .easm has only those of the assembly itself' if parts else '.easm' if doc_kind(doc) == 'assembly' else '.eprt'}) with it.")


def _file_of(doc: Any) -> str:
    return Path(doc.GetPathName() or doc.GetTitle()).name


def _whose(have: dict[str, int]) -> str:
    return ", ".join(f"{name} ({n})" for name, n in sorted(have.items())[:10]) + (" and others" if len(have) > 10 else "")


def shown(doc: Any, path: Path) -> dict[str, str]:
    """What an eDrawings file says of the annotations of its model, {} when that has none."""
    have = {}
    with contextlib.suppress(Exception):
        have = carried(doc)
    own = have.pop(_file_of(doc), 0) if have else 0
    out, notes = {}, []
    if own:
        out["pmi"] = "present" if in_edrawings(path) else "not confirmed"
        if out["pmi"] != "present":
            notes.append(f"The model has annotations ({own}), but whether they are in this file could not be read back. Open it in eDrawings before it goes out.")
    if have:  # the parts of an assembly
        notes.append(f"The datums, tolerances and other annotations of {_whose(have)} are not in this file, which has only those of the assembly itself. Export these parts to .eprt as well.")
    return {**out, **({"pmi_note": " ".join(notes)} if notes else {})}


# ------------------------------------------------------------------------------------------ inspection list


def _words(kind: str) -> str:
    """DistanceBetween as Distance between."""
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", kind).capitalize()


def characteristics(annotated: list[dict], more: dict[str, dict]) -> list[list[Any]]:
    """The rows under HEADER for what dimxpert(action='list') gives, in its order; `more` has the datum references, the
    modifiers and the second feature by annotation name. The second segment of a composite frame is a row of its own, and so
    is the spacing within a pattern."""
    rows: list[list[Any]] = []

    def add(*cells: Any) -> None:
        rows.append([len(rows) + 1, *cells, None, None])

    def limits(size: dict) -> list[float | None]:
        return [round(size["nominal"] + size[k], 4) if k in size else None for k in ("minus", "plus")]

    for a in annotated:
        extra = more.get(a["name"], {})
        own = re.sub(r"\([^()]*\)$", "", a["name"].partition("@")[2]) or a["name"]
        feature = f"{extra['from']} to {own}" if extra.get("from") else own
        kind = " ".join(filter(None, (_words(a["kind"]), extra.get("modifiers"))))
        if "nominal" in a:
            add(feature, kind, None, a["nominal"], *limits(a), a["unit"])
            if spacing := a.get("spacing"):
                add(own, f"{kind}, spacing in the direction of No. {len(rows)}", None, spacing["nominal"], *limits(spacing), a["unit"])
        elif "tolerance" in a:
            add(feature, kind, extra.get("datums"), None, None, a["tolerance"], "mm")
            if "lower" in a:
                add(feature, f"{kind}, lower segment", extra.get("lower_datums"), None, None, a["lower"], "mm")
        else:
            add(feature, kind, a.get("label"), None, None, None, None)
    return rows


def _frame(annotation: Any) -> dict[str, str]:
    """The datum references of a DimXpert tolerance, primary first, and its zone and material condition. The datums are read
    from the frame that shows it: IDimXpertTolerance counts none, also for a tolerance that has them."""
    C, out = SW.C, {}
    sign = {C.swDimXpertMCM_MMC: "(M)", C.swDimXpertMCM_LMC: "(L)"}
    if SW.try_cast(annotation, "IDimXpertTolerance") is not None:
        shown = SW.cast(SW.cast(annotation.GetDisplayEntity(), "IAnnotation").GetSpecificAnnotation(), "IGtol")
        letters, signs = shown.GetFrameValues(1)[2:5], shown.GetFrameSymbols3(1)[3:6]  # after the tolerances, and the symbols of these
        cells = [d + "".join(f"({m[0]})" for m in ("MMC", "LMC") if m in s) if d else "" for d, s in zip(letters, signs)]
        out["datums"] = " | ".join(filter(None, cells))
        for kind in ("Position", "SurfaceProfile", "LineProfile"):
            if (c := SW.try_cast(annotation, f"IDimXpertComposite{kind}Tolerance")) is not None:
                again = (c.PrimaryInLowerTier, c.SecondaryInLowerTier, c.TertiaryInLowerTier)
                out["lower_datums"] = " | ".join(cell for cell, there in zip(cells, again) if cell and there)
        for iface, round_zone in (("IDimXpertPositionTolerance", C.swDimXpertPositionZoneType_CylindricalPosition),
                                  ("IDimXpertStraightnessTolerance", C.swDimXpertStraightnessZoneType_Cylindrical),
                                  ("IDimXpertOrientationTolerance", C.swDimXpertOrientationZoneType_Cylindrical)):
            if (p := SW.try_cast(annotation, iface)) is not None:
                out["modifiers"] = ("Ø" if p.ZoneType == round_zone else "") + sign.get(p.Modifier, "")
        return out
    for kind in ("DistanceBetween", "CompositeDistanceBetween", "AngleBetween", "AngleBetweenCircular"):  # composite: that of a pattern
        if (d := SW.try_cast(annotation, f"IDimXpert{kind}DimTol")) is not None:
            origin = d.OriginFeature if "Angle" in kind else d.GetOriginFeature(None, 0)[1]  # 'Type mismatch' when they are left out
            if origin is not None:
                out["from"] = SW.cast(origin, "IDimXpertFeature").Name
                break
    return out


def write_list(doc: Any, part: Any, annotated: list[dict], path: Path, mark: str) -> dict[str, Any]:
    """Write the characteristics of a DimXpert scheme as .csv or .xlsx, under the export-control marking of the part.
    Returns what is in the file and what is not."""
    if not annotated:
        raise SwError("The part has no DimXpert scheme to list. dimxpert(action='auto', datums=[...]) makes one.")
    more, unread, drawn = {}, [], set()
    for a in SW.cast_all(part.GetAnnotations() or [], "IDimXpertAnnotation"):
        try:
            more[a.Name] = _frame(a)
        except (pywintypes.com_error, AttributeError):
            unread.append(a.Name)
        with contextlib.suppress(pywintypes.com_error, AttributeError):
            drawn.add(SW.cast(a.GetDisplayEntity(), "IAnnotation").GetName())
    rows = characteristics(annotated, more)
    if path.suffix.lower() == ".csv":
        table = [[*HEADER, "marking"], *([*r, mark] for r in rows)] if mark else [HEADER, *rows]
        replace_file(path, csv_bytes(table, "utf-8-sig"))  # with the mark by which Excel knows UTF-8
    else:
        title = f"Characteristics of {Path(doc.GetPathName() or doc.GetTitle()).stem}, configuration {doc.ConfigurationManager.ActiveConfiguration.Name}{f' - {mark}' if mark else ''}"
        replace_file(path, xlsx_bytes([[title], HEADER, *rows], [1, 2, 3, 7, 8, 9]))
    out: dict[str, Any] = {"file": str(path), "characteristics": len(rows), "rows": [{k: v for k, v in zip(HEADER, r) if v not in (None, "")} for r in rows]}
    if mark:
        out["marking"] = mark
    if unread:
        out["datums_not_read"] = unread
    if bare := [a["name"] for a in annotated if not {"nominal", "tolerance", "label"} & a.keys()]:
        out["without_values"] = bare
    if free := [a["name"] for a in annotated if any("nominal" in size and "plus" not in size for size in (a, a.get("spacing", {})))]:
        out["without_limits"] = free
    if other := [a.GetName() for a in annotations(doc) if a.GetName() not in drawn]:
        out["not_listed"] = other
    out["note"] = ("These are the DimXpert annotations of the part, in mm and degrees; upper is the zone of a geometric tolerance, and a row for a hole pattern stands for every hole in it. "
                   "Projected zones, notes and general tolerances are not in the list" + ("; nor are the annotations in not_listed, which were placed one by one. Add them." if other else "."))
    return out
