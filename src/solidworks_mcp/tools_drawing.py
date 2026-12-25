"""GD&T annotations on the model, and 2D drawings."""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import itertools
import math
import re
import shutil
import tempfile
from collections.abc import Iterable, Iterator
from fractions import Fraction
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Literal

import pywintypes
from pydantic import Field

from . import callout, fits, pmi, shapes, vtable, xpert
from . import geometry as g
from .com import SW, const_name, doc_kind, mm, to_deg, to_mm
from .errors import SwError
from .registry import DESTRUCTIVE, READ_ONLY, WRITES, app, tool
from .tools_doc import export_marking, find_doc, known_as, load_failure, new_drawing, paper_size, save_in_place, template_file

# Symbol codes from the SolidWorks symbol library (gtol.sym); IGtol takes them as text.
GCS = {
    "straightness": "STRAIGHT", "flatness": "FLAT", "circularity": "CIRC", "cylindricity": "CYL",
    "profile_line": "LPROF", "profile_surface": "SPROF", "angularity": "ANGULAR", "perpendicularity": "PERP",
    "parallelism": "PARA", "position": "POSI", "concentricity": "CONC", "symmetry": "SYMMETRY",
    "circular_runout": "SRUN", "total_runout": "TRUN",
}
MC = {"none": "", "mmc": "<MOD-MMC>", "lmc": "<MOD-LMC>"}
# what the characteristics can have, by ASME Y14.5 and ISO 1101 (the material condition of flatness, concentricity and symmetry by one of them)
_ORIENTATION = {"angularity", "perpendicularity", "parallelism"}
_FROM_DATUMS = _ORIENTATION | {"concentricity", "symmetry", "circular_runout", "total_runout"}
_ROUND_ZONE = _ORIENTATION | {"straightness", "position", "concentricity"}
_PROJECTED = _ORIENTATION | {"position"}
_MODIFIED = _PROJECTED | {"straightness", "flatness", "concentricity", "symmetry"}
_DATUM_LETTER_RE = re.compile(r"^[A-HJ-NPR-Z]{1,2}$")
_DATUM_TARGET_RE = re.compile(r"^[A-Z]{1,2}\d{1,2}$", re.I)
_DATUM_RE = re.compile(r"^\s*([A-Z]{1,2}(?:-[A-Z]{1,2})?)\s*(?:[(|]\s*(M|L|S)\s*\)?)?\s*$", re.I)


_LENGTH_UNITS = {0: (1.0, "mm"), 1: (10.0, "cm"), 2: (1000.0, "m"), 3: (25.4, "in"), 4: (304.8, "ft"), 5: (25.4, "in"),
                 6: (1e-7, "Å"), 7: (1e-6, "nm"), 8: (1e-3, "µm"), 9: (0.0254, "mil"), 10: (2.54e-5, "µin")}  # swLengthUnit_e: size in mm, name


def _length_unit(doc: Any) -> tuple[float, str]:
    """The document's length unit: its size in mm and its name (inches for feet and inches, as tolerances are written)."""
    unit = SW.cast(doc.Extension, "IModelDocExtension").GetUserPreferenceInteger(SW.C.swUnitsLinear, 0)
    if unit not in _LENGTH_UNITS:
        raise SwError(f"The document's length unit ({unit}) is not known; set one with document_settings(units=...).")
    return _LENGTH_UNITS[unit]


def _fixed(v: float, places: int) -> str:
    """A number with at most this many decimals, without trailing zeros and never as 1e-05."""
    text = f"{v:.{places}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def _length_text(value: float, unit: tuple[float, str]) -> str:
    """A length in mm as text in a document's unit: feature control frames and target sizes hold text, which SolidWorks
    shows as it is. Inches get four decimals (more for a tolerance that would keep less than two digits) and no zero
    before the point, as in ASME Y14.5."""
    size, name = unit
    v = value / size
    two_digits = 1 - math.floor(math.log10(abs(v))) if v else 0
    text = _fixed(v, max(4 if name == "in" else 6, two_digits))
    return text[1:] if name == "in" and text.startswith("0.") else text


def _delete(doc: Any, *things: Any) -> bool:
    """Take annotations (symbols, frames, tables), sketch segments, drawing or annotation views or features off the document
    again, with what they absorbed: a section view's cutting line, the circle of a detail or a break-out. A thing that is
    gone already is passed over."""
    import pythoncom

    from .tools_features import _dispatch_array

    data = SW.cast(SW.cast(doc.SelectionManager, "ISelectionMgr").CreateSelectData(), "ISelectData")
    doc.ClearSelection2(True)
    for t in things:
        with contextlib.suppress(pythoncom.com_error):
            if (seg := SW.try_cast(t, "ISketchSegment")) is not None:
                seg.Select4(True, None)
            elif (view := SW.try_cast(t, "IView")) is not None:
                doc.Extension.SelectByID2(view.Name, "DRAWINGVIEW", 0, 0, 0, True, 0, None, 0)
            elif SW.try_cast(t, "IAnnotationView") is not None:  # an IFeature too, but one that cannot select, and its Name is a count (see vtable)
                doc.Extension.MultiSelect2(_dispatch_array([t]), True, None)
            elif (feature := SW.try_cast(t, "IFeature")) is not None:
                feature.Select2(True, 0)
            else:
                SW.cast(t, "IAnnotation").Select3(True, data)  # without the data it selects nothing
    ok = bool(doc.Extension.DeleteSelection2(SW.C.swDelete_Absorbed))
    doc.ClearSelection2(True)
    return ok


def _place(ann: Any, face: Any, offset: float = 0.02, xf: Any = None) -> None:
    """Move a model annotation off the face along its normal so it does not sit inside the part. Component
    faces are in the component's coordinates, so `xf` (its placement) maps them into the assembly."""
    try:
        box = face.GetBox
        box = box() if callable(box) else box
        c = [(box[i] + box[i + 3]) / 2 for i in range(3)]
        p = list(face.GetClosestPointOn(*c))[:3]
        n = list(face.Normal) if SW.cast(face.GetSurface(), "ISurface").IsPlane() else [0.0, 0.0, 0.0]
        if xf is not None:
            p, n = xf.point(p), xf.direction(n)
        ann.SetPosition2(p[0] + n[0] * offset, p[1] + n[1] * offset, p[2] + n[2] * offset)
    except Exception:
        pass


@tool(WRITES)
def add_datum(
    face: Annotated[str, Field(description="Datum feature face ('face:N' or 'face@x,y,z').")],
    label: Annotated[str, Field(description="Datum letter, e.g. 'A' (not I, O or Q); each one is used once on a model.")],
) -> dict:
    """Datum feature symbol on a model face (ASME Y14.5 / ISO 5459) of a part, or of a component in an
    assembly ('face@Comp-1/x,y,z'). Carried into drawings by create_drawing and into STEP AP242."""
    doc = _annotated_doc()
    ref = g.resolve(doc, face)
    if ref.kind != "face":
        raise SwError(f"{face} is not a face.")
    letter = label.strip().upper()
    if not _DATUM_LETTER_RE.match(letter):
        raise SwError(f"'{label}' is no datum letter; use one or two letters without I, O and Q, which read as digits.")
    if letter in _datum_letters(doc):  # SolidWorks takes it and the frames then refer to two features
        raise SwError(f"Datum {letter} is on the model already; use another letter.")
    doc.ClearSelection2(True)
    ref.select(doc, append=False)
    dt = doc.InsertDatumTag2()
    doc.ClearSelection2(True)
    if dt is None:
        raise SwError("SolidWorks could not insert the datum symbol.")
    dt = SW.cast(dt, "IDatumTag")
    ann = SW.cast(dt.GetAnnotation(), "IAnnotation")
    if not dt.SetLabel(letter) or dt.GetLabel() != letter:
        got = dt.GetLabel()
        _delete(doc, ann)
        raise SwError(f"SolidWorks did not accept the datum letter {letter} (the symbol read '{got}').")
    _place(ann, ref.obj, xf=g.placement(doc, g.component_of(face)))
    return {"datum": letter, "face": face}


def _datum_tags(doc: Any) -> dict[str, Any]:
    """The datum symbols on a model by the names of their annotations."""
    out = {}
    a = doc.GetFirstAnnotation2()
    while a is not None:
        a = SW.cast(a, "IAnnotation")
        if a.GetType() == SW.C.swDatumTag:
            out[a.GetName()] = SW.cast(a.GetSpecificAnnotation(), "IDatumTag")
        a = a.GetNext3()
    return out


def _datum_letters(doc: Any) -> set[str]:
    return {tag.GetLabel() for tag in _datum_tags(doc).values()}


def _annotated_doc() -> Any:
    doc = SW.active()
    if doc_kind(doc) == "drawing":
        raise SwError("Put datums and tolerances on the part or assembly; create_drawing carries them into the drawing.")
    return doc


@tool(WRITES)
def add_datum_target(
    face: Annotated[str, Field(description="Face carrying the target ('face@x,y,z' or 'face@Comp-1/x,y,z').")],
    at: Annotated[list[float], Field(description="Target location [x, y, z] in model mm, on the face.")],
    label: Annotated[str, Field(description="Target label, datum letter and number, e.g. 'A1'.")],
    shape: Annotated[Literal["point", "circle", "rectangle"], Field(description="Point target, or a circular or rectangular target area.")] = "point",
    size: Annotated[list[float] | None, Field(description="Target area size in mm: [diameter] for circle, [width, height] for rectangle.")] = None,
    far_side: Annotated[bool, Field(description="The target is on the far (hidden) side of the part in the view that shows it: a dashed leader (ASME Y14.5) instead of a solid one.")] = False,
) -> dict:
    """Datum target symbol (ASME Y14.5 / ISO 5459) for parts located on points or small areas, such as
    castings, forgings and sheet metal."""
    doc = _annotated_doc()
    C = SW.C
    ref = g.resolve(doc, face)
    if ref.kind != "face":
        raise SwError(f"{face} is not a face.")
    p = [mm(c) for c in at]
    xf = g.placement(doc, g.component_of(face))
    local = xf.local(p) if xf else p
    q = ref.obj.GetClosestPointOn(*local)
    if q is None or sum((a - b) ** 2 for a, b in zip(local, list(q)[:3])) > 1e-10:
        raise SwError(f"{at} is not on {face}.")
    m = _DATUM_TARGET_RE.match(label.strip())
    if not m:
        raise SwError("The label is a datum letter and target number, e.g. 'A1'.")
    sz = [float(v) for v in (size or [])]
    if shape == "circle" and len(sz) != 1 or shape == "rectangle" and len(sz) != 2:
        raise SwError("size is [diameter] for a circle and [width, height] for a rectangle.")
    area = {"point": C.swDatumTargetAreaPoint, "circle": C.swDatumTargetAreaCircle, "rectangle": C.swDatumTargetAreaRectangle}[shape]
    doc.ClearSelection2(True)
    if not doc.Extension.SelectByID2("", "FACE", p[0], p[1], p[2], False, 0, None, 0):
        ref.select(doc, append=False)
    v1, v2 = (mm(sz[0]) if sz else 0.0), (mm(sz[1]) if len(sz) > 1 else 0.0)
    unit = _length_unit(doc)
    shown = "x".join(_length_text(v, unit) for v in sz)
    s1 = f"<MOD-DIAM>{shown}" if shape == "circle" else shown if shape == "rectangle" else ""
    # the help gives swLeaderStyle_e for the leader line, but 1 (straight there, hidden among line styles) makes it dashed
    line = C.swLineHIDDEN if far_side else C.swLineCONTINUOUS
    dt = doc.Extension.InsertDatumTargetSymbol2(label.upper(), "", "", area, False, v1, v2, s1, "", True, C.swCLOSED_ARROWHEAD,
                                                line, False, shape != "point", True)
    doc.ClearSelection2(True)
    if dt is None:
        raise SwError("SolidWorks could not insert the datum target.")
    _place(SW.cast(SW.cast(dt, "IDatumTargetSym").GetAnnotation(), "IAnnotation"), ref.obj, 0.025, xf)
    out = {"datum_target": label.upper(), "shape": shape, "size": sz or None, "at": at}
    if shape != "point":
        out["size_shown"] = f"{shown} {unit[1]}"
    if far_side:
        out["far_side"] = True
    return out


def _datums(refs: Any, where: str) -> list[str]:
    """Datum references as the three datum texts of a frame segment."""
    refs = [refs] if isinstance(refs, str) else list(refs or [])
    if len(refs) > 3:
        raise SwError(f"{where} takes up to three datum references, not {len(refs)}.")
    return [_datum(str(r)) for r in refs] + [""] * (3 - len(refs))


def _datum(s: str | None) -> str:
    """'B(M)' -> 'B<MOD-MMC>' (datum reference with its material boundary modifier)."""
    if not s:
        return ""
    m = _DATUM_RE.match(s)
    if not m:
        raise SwError(f"Datum reference '{s}' not understood; use e.g. 'A', 'B(M)', 'C|L'.")
    mod = (m.group(2) or "").upper()
    return m.group(1).upper() + {"M": MC["mmc"], "L": MC["lmc"]}.get(mod, "")


@dataclasses.dataclass(frozen=True)
class _Frame:
    """A feature control frame that a standard has: lengths in mm, datum references as the texts of the frame's three cells."""

    characteristic: str
    tolerance: float
    datums: list[str]
    diameter_zone: bool
    condition: str
    lower: tuple[float, list[str], str] | None  # the second segment: tolerance, datum references, material condition
    projected_zone: float | None
    applies_to: str
    ends: list[str]
    unequal: float | None


def _frame(characteristic: str, tolerance: float, datums: Any = None, diameter_zone: bool = False, material_condition: str = "none", composite: dict[str, Any] | None = None,
           projected_zone: float | None = None, applies_to: str = "face", between: list[str] | None = None, unequal: float | None = None) -> _Frame:
    """What add_geometric_tolerance was given, checked."""
    ds = _datums(datums, "A frame")
    if not math.isfinite(tolerance) or tolerance < 0 or tolerance == 0 and material_condition == "none":
        raise SwError("The tolerance must be above 0 (0 needs material_condition mmc or lmc).")
    if characteristic in ("flatness", "straightness", "circularity", "cylindricity") and any(ds):
        raise SwError(f"{characteristic} is a form tolerance and takes no datum references.")
    if characteristic in _FROM_DATUMS and not any(ds):
        raise SwError(f"{characteristic} is measured from a datum and says nothing without one: give datums, e.g. ['A'] (add_datum puts them on the model).")
    lower_condition = str((composite or {}).get("material_condition") or material_condition).lower()
    for option, given, can in (("diameter_zone", diameter_zone, _ROUND_ZONE), ("projected_zone", projected_zone is not None, _PROJECTED),
                               ("material_condition", {material_condition, lower_condition} != {"none"}, _MODIFIED)):
        if given and characteristic not in can:
            raise SwError(f"{option} does not go with {characteristic}; it is for {', '.join(c for c in GCS if c in can)}.")
    if composite and characteristic not in ("position", "profile_surface", "profile_line"):
        raise SwError("Composite frames apply to position and profile tolerances.")
    lower = None
    if composite:
        if unknown := sorted(set(composite) - {"tolerance", "datums", "material_condition"}):
            raise SwError(f"composite takes tolerance, datums and material_condition, not {', '.join(unknown)}.")
        try:
            lower_tol = float(composite.get("tolerance", 0))
        except (TypeError, ValueError):
            raise SwError(f"composite: the tolerance is a number in mm, not {composite.get('tolerance')!r}.") from None
        if lower_condition not in MC:
            raise SwError(f"composite: material_condition is one of {', '.join(MC)}, not '{lower_condition}'.")
        if not (0 < lower_tol <= tolerance or lower_tol == 0 and lower_condition != "none"):
            raise SwError("The composite lower segment needs a tolerance above 0 and no larger than the upper one.")
        lower = lower_tol, _datums(composite.get("datums"), "The composite lower segment"), lower_condition
    if (applies_to != "face" or between) and characteristic not in ("profile_surface", "profile_line"):
        raise SwError("all_around, all_over and between apply to profile tolerances.")
    if unequal is not None and (characteristic not in ("profile_surface", "profile_line") or not 0 <= unequal <= tolerance):
        raise SwError("unequal applies to profile tolerances and must be between 0 and the tolerance.")
    if between is not None and len(between) != 2:
        raise SwError("between needs two point labels, e.g. ['X', 'Y'].")
    if projected_zone is not None and not (math.isfinite(projected_zone) and projected_zone > 0):
        raise SwError("projected_zone is a height in mm, above 0.")
    return _Frame(characteristic, tolerance, ds, diameter_zone, material_condition, lower, projected_zone, applies_to, [str(b).upper() for b in between or []], unequal)


def _fill_frame(doc: Any, gt: Any, ann: Any, f: _Frame) -> dict[str, Any]:
    """Fills an empty frame on the model (IGtol, and its IAnnotation); the answer is what the frame says. When it throws, the
    frame is half filled."""
    unit = _length_unit(doc)

    def text(t: float) -> str:
        return _length_text(t, unit)

    def frame(tol: str, mc: str, datum_texts: list[str]) -> str:
        """A segment as text for the answer: '|position|Ø0.1(M)|A|B(M)'."""
        mod = {"mmc": "(M)", "lmc": "(L)"}
        refs = [d.replace(MC["mmc"], "(M)").replace(MC["lmc"], "(L)") for d in datum_texts if d]
        return f"|{f.characteristic}|{'Ø' if f.diameter_zone else ''}{tol}{mod.get(mc, '')}|" + "|".join(refs)

    def fill(segment: int, tol: str, datum_texts: list[str]) -> None:
        if not gt.SetFrameValues2(segment, tol, "", *datum_texts):  # it then leaves the frame empty
            there = ", ".join(sorted(_datum_letters(doc))) or "none"
            raise SwError("SolidWorks does not take the values of this frame; each datum it refers to must be on the model before it "
                          f"(add_datum). Datums on it now: {there}.")

    def bent() -> bool:
        return ann.GetLeaderStyle() == SW.C.swBENT or bool(ann.GetLeaderPerpendicular())

    def cover() -> bool:
        """What of the part the frame is for, and whether the frame has it: the calls that set it answer nothing."""
        if f.applies_to == "all_around":
            gt.SetAllAroundThisSide(True)
        elif f.applies_to == "all_over":
            gt.SetAllOver(True)
        if f.ends:
            gt.SetBetweenTwoPoints(True, *f.ends)
        around = f.applies_to == "face" or bent() and (gt.GetAllOver() if f.applies_to == "all_over" else gt.GetAllAroundThisSide())
        return bool(around and (not f.ends or gt.GetBetweenTwoPoints() and [gt.GetBetweenTwoPointsText(i) for i in (0, 1)] == f.ends))

    gt.SetFrameSymbols2(1, f"<IGTOL-{GCS[f.characteristic]}>", f.diameter_zone, MC[f.condition], False, "", "", "", "")
    tol = text(f.tolerance)
    out: dict[str, Any] = {"feature_control_frame": frame(tol if f.unequal is None else f"{tol}(U){text(f.unequal)}", f.condition, f.datums), "unit": unit[1]}
    fill(1, tol, f.datums)
    as_data = f.unequal is not None and hasattr(gt, "CanConvertFormat") and bool(gt.CanConvertFormat())  # no for an empty frame
    if f.unequal is not None and not as_data:
        # the GD&T font has no circled U, so it comes from Segoe UI Symbol and the frame font is restored after it
        fmt = SW.cast(ann.GetTextFormat(0), "ITextFormat")
        font = (fmt.TypeFaceName if fmt is not None else "") or "Century Gothic"
        fill(1, f'{tol} <FONT name="Segoe UI Symbol">Ⓤ<FONT name="{font}"> {text(f.unequal)}', f.datums)
    shown = gt.GetFrameSymbols3(1) if hasattr(gt, "GetFrameSymbols3") else None
    if shown is not None and GCS[f.characteristic] not in str(shown):
        raise SwError(f"SolidWorks did not accept the {f.characteristic} symbol (frame reads {shown}).")
    if f.projected_zone:
        height = text(f.projected_zone)
        taken = gt.SetPTZHeight2(1, 1, True, height)
        readable, displayed, got = gt.GetPTZHeight2(1, 1)
        if not taken or readable and not (displayed and got.strip() == height):
            raise SwError(f"SolidWorks did not take the projected zone of {height} {unit[1]} into the frame.")
        out["projected_zone"] = f.projected_zone
    if f.applies_to != "face":
        if f.applies_to == "all_over" and not hasattr(gt, "SetAllOver"):
            raise SwError("all_over needs SOLIDWORKS 2026 SP2 or later; with this one give the profile tolerance to each face, or say it in a note.")
        if not bent():  # the circle stands at the bend; a straight leader has none
            ann.SetLeader3(SW.C.swBENT, SW.C.swLS_SMART, ann.GetSmartArrowHeadStyle(), False, False, False)
        out["applies_to"] = f.applies_to
    if f.ends:
        out["between"] = f.ends
    cover()
    if f.lower:
        lower_tol, lower_ds, lower_condition = f.lower
        gt.SetFrameSymbols2(2, f"<IGTOL-{GCS[f.characteristic]}>", f.diameter_zone, MC[lower_condition], False, "", "", "", "")
        fill(2, text(lower_tol), lower_ds)
        gt.SetCompositeFrame(True)
        if not gt.GetCompositeFrame():
            raise SwError("SolidWorks did not join the two segments into a composite frame.")
        out["composite_lower"] = frame(text(lower_tol), lower_condition, lower_ds)
    if as_data:
        out["unequal_mm"] = round(_set_unequal(gt, text(f.unequal)) * unit[0], 4)
    elif f.unequal is not None:
        out["note"] = "This SolidWorks keeps the unequally disposed zone as text in the frame, not as data."
    if not cover():  # once more, as becoming data changes the frame
        asked = ([f.applies_to.replace("_", " ")] if f.applies_to != "face" else []) + ([f"between {' and '.join(f.ends)}"] if f.ends else [])
        raise SwError(f"SolidWorks did not take '{', '.join(asked)}' into the frame, so the frame was taken off the model again.")
    return out


@tool(WRITES)
def add_geometric_tolerance(
    face: Annotated[str, Field(description="Toleranced feature: a face reference.")],
    characteristic: Annotated[Literal["straightness", "flatness", "circularity", "cylindricity", "profile_line", "profile_surface", "angularity",
                                      "perpendicularity", "parallelism", "position", "concentricity", "symmetry", "circular_runout", "total_runout"], Field(description="Geometric characteristic.")],
    tolerance: Annotated[float, Field(description="Tolerance zone size in mm.")],
    datums: Annotated[list[str] | None, Field(description="Up to three datum references in order of precedence, with an optional material condition: ['A', 'B', 'C(M)']; put the datums on the model first (add_datum).")] = None,
    diameter_zone: Annotated[bool, Field(description="Cylindrical tolerance zone (diameter symbol), typical for position of holes.")] = False,
    material_condition: Annotated[Literal["none", "mmc", "lmc"], Field(description="Material condition modifier on the tolerance.")] = "none",
    composite: Annotated[dict[str, Any] | None, Field(description=(
        "Lower segment of a composite frame (position or profile): {tolerance, datums, material_condition}, e.g. "
        "{tolerance: 0.05, datums: ['A'], material_condition: 'mmc'} for a pattern-locating / feature-relating position."))] = None,
    projected_zone: Annotated[float | None, Field(description="Projected tolerance zone height in mm (P modifier), for position of tapped or press-fit holes.")] = None,
    applies_to: Annotated[Literal["face", "all_around", "all_over"], Field(description="Profile tolerances: just the face, all around this side (circle on the leader), or all over the part.")] = "face",
    between: Annotated[list[str] | None, Field(description="Profile tolerances: limit the zone between two labelled points, e.g. ['X', 'Y'] (shows X <-> Y below the frame).")] = None,
    unequal: Annotated[float | None, Field(ge=0, description=(
        "Profile tolerances: unequally disposed zone (ASME Y14.5-2018 U modifier), the part of the tolerance in mm "
        "that lies outside the true profile (toward adding material); shown as 'tolerance (U) unequal'."))] = None,
) -> dict:
    """Feature control frame on a model face (ASME Y14.5 / ISO 1101) of a part or an assembly component,
    with optional composite lower segment and projected tolerance zone. Carried into drawings and STEP AP242."""
    doc = _annotated_doc()
    ref = g.resolve(doc, face)
    if ref.kind != "face":
        raise SwError(f"{face} is not a face.")
    frame = _frame(characteristic, tolerance, datums, diameter_zone, material_condition, composite, projected_zone, applies_to, between, unequal)
    doc.ClearSelection2(True)
    ref.select(doc, append=False)
    gt = doc.InsertGtol()
    doc.ClearSelection2(True)
    if gt is None:
        raise SwError("SolidWorks could not insert the feature control frame.")
    gt = SW.cast(gt, "IGtol")
    ann = SW.cast(gt.GetAnnotation(), "IAnnotation")
    try:
        out = _fill_frame(doc, gt, ann, frame)
    except Exception:
        _delete(doc, ann)  # no half-filled frame stays on the model
        raise
    _place(ann, ref.obj, 0.03, g.placement(doc, g.component_of(face)))
    return {**{k: out.pop(k) for k in ("feature_control_frame", "unit")}, "face": face, **out}


@tool(WRITES)
def add_surface_finish(
    face: Annotated[str, Field(description="Face reference.")],
    roughness: Annotated[str, Field(description="Maximum roughness text, e.g. 'Ra 1.6' or '63'.")],
    machining: Annotated[Literal["required", "prohibited", "any"], Field(description="Material removal requirement.")] = "required",
    lay: Annotated[Literal["none", "parallel", "perpendicular", "cross", "multi", "circular", "radial"], Field(description="Lay direction symbol.")] = "none",
) -> dict:
    """Surface texture symbol on a model face (ASME Y14.36 / ISO 1302) of a part or an assembly component."""
    doc = _annotated_doc()
    C = SW.C
    ref = g.resolve(doc, face)
    if ref.kind != "face":
        raise SwError(f"{face} is not a face.")
    doc.ClearSelection2(True)
    ref.select(doc, append=False)
    sym = {"required": C.swSFMachining_Req, "prohibited": C.swSFDont_Machine, "any": C.swSFBasic}[machining]
    layv = {"none": C.swSFNone, "parallel": C.swSFParallel, "perpendicular": C.swSFPerp, "cross": C.swSFCross, "multi": C.swSFMultiDir,
            "circular": C.swSFCircular, "radial": C.swSFRadial}[lay]
    xf = g.placement(doc, g.component_of(face))  # a component's faces are in its own coordinates
    p = list(ref.obj.GetClosestPointOn(0.0, 0.0, 0.0))[:3]
    p = xf.point(p) if xf else p
    sf = doc.Extension.InsertSurfaceFinishSymbol3(sym, C.swSTRAIGHT, p[0], p[1], p[2], layv, 0, "", "", "", "", roughness, "", "")
    doc.ClearSelection2(True)
    if not sf:
        raise SwError("SolidWorks could not insert the surface finish symbol.")
    _place(SW.cast(SW.cast(sf, "ISFSymbol").GetAnnotation(), "IAnnotation"), ref.obj, xf=xf)
    return {"surface_finish": roughness, "face": face}


def _segment(gt: Any, number: int) -> Any:
    """A segment of a feature control frame as data, IGtolFrame, which SolidWorks has since 2023; a frame that holds
    texts only is converted first. None where that does not work. It is good only as long as `gt` is held: after that it
    throws, or stands for the frame that was looked at last."""
    if not hasattr(gt, "ConvertFormat") or gt.GetFormat() != SW.C.GTOL_SW2022 and gt.ConvertFormat() != 0:
        return None
    return SW.cast(gt.GetFrame(number), "IGtolFrame")


_OUTSIDE = re.compile(r"<OutsideDisposition>([^<]*)</OutsideDisposition>")


def _with_unequal(xml: str, text: str) -> str:
    """The XML of a frame's segment with the part of a profile's zone that lies outside the true profile; the schema
    (swGtolFrameXmlSchema-2.xsd) has it straight after the tolerance."""
    zone = f"<OffsetZoneInfo><UnequallyDisposedProfile><OutsideDisposition>{text}</OutsideDisposition></UnequallyDisposedProfile></OffsetZoneInfo>"
    return xml.replace("</ToleranceRangeInfo>", f"</ToleranceRangeInfo>{zone}", 1)


def _set_unequal(gt: Any, text: str) -> float:
    """Gives a filled frame an unequally disposed zone; the answer is the part outside as the frame now has it."""
    seg = _segment(gt, 1)
    if seg is None or not seg.SetSymbolXml(_with_unequal(seg.GetSymbolXml(), text)):
        raise SwError("SolidWorks did not take the unequally disposed zone into the frame.")
    got = _OUTSIDE.search(seg.GetSymbolXml() or "")
    if got is None or abs(float(got.group(1) or "nan") - float(text)) > 1e-9:
        raise SwError(f"The frame reads back {got.group(1) if got else 'nothing'} for the zone outside the true profile, not {text}.")
    return float(got.group(1))


def _dimxpert_part(doc: Any, create: bool = True) -> Any:
    """The DimXpert scheme of the active configuration; without `create` None when the part has none, which reading does not change."""
    # re-fetched after every change: DeleteAllTolerances leaves the previous object empty
    cfg = doc.ConfigurationManager.ActiveConfiguration.Name
    mgr = doc.Extension.DimXpertManager(cfg, create)
    part = mgr.DimXpertPart if mgr is not None else None
    if part is None:
        if not create:
            return None
        raise SwError("DimXpert is not available for this part.")
    return SW.cast(part, "IDimXpertPart")


_XPERT_ANGLES = ("AngleBetween", "AngleBetweenCircular", "AngleSize", "ConeAngle", "CounterSinkAngle", "PatternAngleBetween")


def _is_angle(a: Any) -> bool:
    """Whether a DimXpert annotation is an angle. A chamfer has an annotation for its angle and others for its lengths."""
    C, kind = SW.C, a.Type
    if kind == C.swDimXpertDimTol_ChamferDimension:
        return SW.cast(a, "IDimXpertChamferDimTol").ChamferType == C.swDimXpertChamferDimensionType_Angle
    return kind in [getattr(C, f"swDimXpertDimTol_{name}", None) for name in _XPERT_ANGLES]


def _shown_as(a: Any, kind: int) -> Any:
    """The annotation of the model that a DimXpert annotation shows as, None when it has none of this kind."""
    entity = a.GetDisplayEntity()
    ann = SW.try_cast(entity, "IAnnotation") if entity is not None else None
    return ann if ann is not None and ann.GetType() == kind else None


def _xpert_dim(a: Any) -> Any:
    """The model dimension a DimXpert size or location shows as, None when none is shown."""
    ann = _shown_as(a, SW.C.swDisplayDimension)
    return SW.cast(SW.cast(ann.GetSpecificAnnotation(), "IDisplayDimension").GetDimension2(0), "IDimension") if ann is not None else None


# What the lengths in the text of a DimXpert hole, slot or chamfer are, by the type of their annotation: ICalloutVariable's
# VariableType there, 2 for the depth of a hole and 3 for that of a counterbore. Not the numbers of swCalloutVariable_e; seen in SolidWorks 2026.
_IN_TEXT = {"Diameter": (1,), "Depth": (2, 3), "CounterBore": (4,), "CounterSinkDiameter": (5,), "Width": (9,), "ChamferDimension": (16,)}


def _xpert_tolerance(a: Any) -> Any:
    """Where the tolerance of a DimXpert size or location is set: the IDimensionTolerance of the dimension it shows as, or a size
    in a callout, None when it shows in neither, as the width of a blind slot with round ends. The sizes of a countersink are shown
    in one text, and so are those of a counterbore, a blind hole, a slot or a chamfer. The dimension of such a text has the tolerance
    of the one it names, in radians when that is an angle; the others are found in the text by their value, and by what they are
    when two are the same."""
    ann = _shown_as(a, SW.C.swDisplayDimension)
    if ann is None:
        return None
    if ann.GetDimXpertName() in ("", a.Name):
        return SW.cast(_xpert_dim(a).Tolerance, "IDimensionTolerance")
    value, angle = SW.cast(a, "IDimXpertDimensionTolerance").GetNominalValue(), _is_angle(a)
    try:
        sizes = callout.sizes(SW.cast(ann.GetSpecificAnnotation(), "IDisplayDimension"))
    except pywintypes.com_error:  # 'Bad variable type.' of a dimension that is no such text
        return None
    same = [s for s in sizes if s.angle == angle and abs(s.value - (value if angle else mm(value))) < 1e-7]
    if not same:
        return None
    kinds = next((n for kind, n in _IN_TEXT.items() if a.Type == getattr(SW.C, f"swDimXpertDimTol_{kind}", None)), ())
    return next((s for s in same if s.what in kinds), same[-1 if kinds == _IN_TEXT["Depth"] else 0])  # of numbers not known here the diameter comes first


def _tolerance_now(on: Any) -> tuple[int, float, float]:
    """swTolType_e, lower and upper deviation (metres, radians) of what _xpert_tolerance gives."""
    return on.tolerance()[:3] if isinstance(on, callout.Size) else (on.Type, on.GetMinValue(), on.GetMaxValue())


def _limits_now(on: Any) -> tuple[float, float]:
    """Upper and lower deviation of it in mm. A symmetric tolerance has what an earlier one left behind as its lower one."""
    kind, low, high = _tolerance_now(on)
    return to_mm(high), to_mm(-high if kind == SW.C.swTolSYMMETRIC else low)


def _put_tolerance(on: Any, kind: int, low: float, high: float) -> bool:
    """Set it, and whether it is there afterwards."""
    if isinstance(on, callout.Size):
        on.set_tolerance(kind, (low, high), None)
    else:
        on.Type = kind
        on.SetValues(low, high)
    now = _tolerance_now(on)
    return now[0] == kind and abs(now[1] - low) < 1e-12 and abs(now[2] - high) < 1e-12


def _depth_limits(a: Any) -> tuple[float, float] | None:
    """The limits of the depth of a hole as the text has them, None for another size and for a general tolerance. DimXpert itself has a
    tolerance set on the depth of a counterbore for that of the hole under it too, and none that is set on the latter."""
    if a.Type == SW.C.swDimXpertDimTol_Depth and not _is_general(SW.cast(a, "IDimXpertDimensionTolerance")):
        with contextlib.suppress(pywintypes.com_error, SwError, OSError):
            on = _xpert_tolerance(a)
            if isinstance(on, callout.Size) and on.what == 2 and (now := _limits_now(on))[0] > now[1]:
                return now
    return None


def _in_frame(doc: Any, a: Any, segment: int = 1) -> float | None:
    """The tolerance in the frame that a DimXpert annotation shows as, in mm, or in the segment joined to that; None when there is none that can be read."""
    with contextlib.suppress(pywintypes.com_error, SwError, AttributeError, TypeError, ValueError):
        gt = SW.cast(_shown_as(a, SW.C.swGTol).GetSpecificAnnotation(), "IGtol")
        if segment == 1 or gt.GetCompositeFrame2(1):
            return float(gt.GetFrameValues(segment)[0].replace(",", ".")) * _length_unit(doc)[0]
    return None


def _to_degrees(a: Any, nominal: float) -> float:
    """What turns the angles of a DimXpert annotation into degrees. SolidWorks' examples take them for radians, but no page
    says so, and lengths do not come in the API's unit, so the angle that is shown decides; it may be the other one between
    the two sides."""
    shown = 0.0
    with contextlib.suppress(pywintypes.com_error):
        dim = _xpert_dim(a)
        shown = math.degrees(abs(dim.SystemValue)) if dim is not None and dim.GetType() == SW.C.swDimensionParamTypeDoubleAngular else 0.0
    if not shown:
        return math.degrees(1)
    return min((math.degrees(1), 1.0), key=lambda f: min(abs(abs(nominal) * f - s) for s in (shown, abs(180 - shown), 360 - shown)))


def _is_general(d: Any) -> bool:
    """Whether a DimXpert dimension has its limits from the general or block tolerances of the document."""
    return d.DimensionType in (SW.C.swDimXpertDimTolType_BlockTolerance, SW.C.swDimXpertDimTolType_BlockToleranceNoNominal)


def _xpert_limits(d: Any, nominal: float) -> tuple[float, float] | None:
    """How far a DimXpert dimension may be above and (negative) below its nominal, None when it has no limits. One that is
    given by its limits, and one with a general tolerance, has them as upper and lower size; the latter keeps those of its kind
    in the options as plus and minus, which it does not go by."""
    ok, *pair = (False, 0.0, 0.0) if _is_general(d) else d.GetPlusAndMinusTolerance(0.0, 0.0)
    if not ok or pair[0] <= pair[1]:
        ok, *sizes = d.GetUpperAndLowerLimit(0.0, 0.0)
        pair = [size - nominal for size in sizes]
    return (pair[0], pair[1]) if ok and pair[0] > pair[1] else None


def _dims_shown(doc: Any) -> dict[str, list[Any]]:
    """The dimensions of the model by the name of the DimXpert annotation they show; the location of a pattern has several."""
    out: dict[str, list[Any]] = {}
    for ann in SW.cast_all(SW.cast(doc.Extension, "IModelDocExtension").GetAnnotations() or [], "IAnnotation"):
        if ann.GetType() == SW.C.swDisplayDimension and (name := ann.GetDimXpertName()):
            out.setdefault(name, []).append(SW.cast(SW.cast(ann.GetSpecificAnnotation(), "IDisplayDimension").GetDimension2(0), "IDimension"))
    return out


def _spacing_limits(location: Any, dims: list[Any], steps: list[float], own: tuple[float, float]) -> dict[str, float | bool]:
    """The limits of the spacing in a pattern as its dimension shows them, the last of those of the location. DimXpert's own number
    for them stays what the scheme was made with, also when the location gets a tolerance and the shown spacing with it. A general
    tolerance goes by the length, and neither of them says what it comes to for the spacing: that is worked out from what DimXpert
    gives the location, its nominal and limit in mm."""
    if dims := [d for d in dims if any(abs(to_mm(d.SystemValue) - s) < 1e-3 for s in steps)] or dims:
        tolerance = SW.cast(dims[-1].Tolerance, "IDimensionTolerance")
        if tolerance.Type in (SW.C.swTolGeneral, SW.C.swTolBLOCK):
            limits = {xpert.general_like(*own, s) for s in steps} if tolerance.Type == SW.C.swTolGeneral else {None}
            limit = limits.pop() if len(limits) == 1 else None  # one for all, or none is given
            return ({"plus": limit, "minus": -limit} if limit else {}) | {"general": True}
        ok, (plus, minus) = True, _limits_now(tolerance)
    else:
        ok, plus, minus = location.GetPlusAndMinusToleranceIntraFeature(0.0, 0.0)
    return {"plus": round(plus, 4), "minus": round(minus, 4)} if ok and plus > minus else {}


def _spacing(a: Any, location: Any, dims: list[Any], own: tuple[float, float]) -> dict[str, Any] | None:
    """The spacing of the holes of a pattern in the direction of its location, which `dims` show, with its tolerance; None when they
    are in one line across. It is worked out from where the holes are: SolidWorks gives 0 for it, and shows it in dimensions that
    nothing tells from those of the location when both are of one size. For openings that are not round its nominal is None."""
    _, *way = location.GetDirectionVector(0.0, 0.0, 0.0)
    places = []
    for hole in SW.cast_all(SW.cast(a.Feature, "IDimXpertPatternFeature").GetSubFeatures() or [], "IDimXpertFeature"):
        at = []
        for face in SW.cast_all(hole.GetFaces() or [], "IFace2"):
            surface = SW.cast(face.GetSurface(), "ISurface")
            if surface.IsCylinder() or surface.IsCone():
                p = surface.CylinderParams if surface.IsCylinder() else surface.ConeParams  # a point of the axis, and its direction
                if abs(sum(x * y for x, y in zip(p[3:6], way))) < 1e-6:
                    at.append(to_mm(sum(x * y for x, y in zip(p[:3], way))))
        if not at:
            return {"nominal": None, **_spacing_limits(location, dims, [], own)}
        places.append((min(at) + max(at)) / 2)  # of a slot, the middle between its ends
    places.sort()
    steps: list[float] = []
    for step in (round(far - near, 4) for near, far in zip(places, places[1:])):
        if step > 1e-3 and all(abs(step - s) > 1e-3 for s in steps):
            steps.append(step)
    return {"nominal": steps[0] if len(steps) == 1 else steps, **_spacing_limits(location, dims, steps, own)} if steps else None


def _dimxpert_annotations(doc: Any, part: Any) -> list[dict]:
    """The annotations of a DimXpert scheme with their values: lengths in mm, as DimXpert reports them whatever the unit of
    the document, angles in degrees. The location of a pattern has the spacing of its holes in that direction with it, a list
    where they are not evenly spaced. A depth that holes of one pattern do not share is None."""
    out, dims = [], None
    for a in part.GetAnnotations() or []:
        a = SW.cast(a, "IDimXpertAnnotation")
        name = a.Name
        row: dict[str, Any] = {"name": name, "kind": re.sub(r"\d*@.*$", "", name)}
        if (label := re.search(r"\(([A-Z]{1,2})\)$", name)) and row["kind"] == "Datum":
            row["label"] = label.group(1)
        if (d := SW.try_cast(a, "IDimXpertDimensionTolerance")) is not None:
            nominal, angle = d.GetNominalValue(), _is_angle(a)
            f = _to_degrees(a, nominal) if angle else 1.0
            uneven = nominal == 0 and a.Type == SW.C.swDimXpertDimTol_Depth  # what DimXpert has then
            row["nominal"] = round(nominal * f, 4) if not uneven else None
            if not uneven and (limits := _depth_limits(a) or _xpert_limits(d, nominal)):
                row |= {"plus": round(limits[0] * f, 4), "minus": round(limits[1] * f, 4)}
            row["unit"] = "deg" if angle else "mm"
            if d.DimensionType == SW.C.swDimXpertDimTolType_NoTolerance and (dim := _xpert_dim(a)) is not None and SW.cast(dim.Tolerance, "IDimensionTolerance").Type == SW.C.swTolBASIC:
                row["basic"] = True
            if _is_general(d):
                row["general"] = True
            if uneven:
                row["note"] = "DimXpert made one pattern of holes that are not of one depth. A depth shown for the pattern is not that of every hole; state the depths elsewhere."
            location = SW.try_cast(a, "IDimXpertCompositeDistanceBetweenDimTol")
            if location is not None:
                dims = _dims_shown(doc) if dims is None else dims  # one pass for all patterns: it takes seconds in a large part
                if spacing := _spacing(a, location, dims.get(name, []), (nominal, row.get("plus", 0.0))):
                    row["spacing"] = spacing
        elif (t := SW.try_cast(a, "IDimXpertTolerance")) is not None:
            row["tolerance"] = round(t.Tolerance or _in_frame(doc, a) or 0.0, 4)  # DimXpert gives 0 for the profile of a pocket (SolidWorks 2026)
            if (lower := _lower_segment(a)) is not None:
                row["lower"] = round(lower.ToleranceLowerTier, 4)
            elif (joined := _in_frame(doc, a, 2)) is not None:  # only its automatic scheme makes tolerances of two segments: of other frames DimXpert knows the first
                row["lower"] = round(joined, 4)
        out.append(row)
    return out


_FRAME_VALUE = re.compile(r"(<PrimaryToleranceValue>)([^<]*)")


def _with_value(xml: str, text: str) -> str:
    """The XML of a frame's segment with another tolerance; symbol, modifiers and datums stay."""
    return _FRAME_VALUE.sub(lambda m: m.group(1) + text, xml, count=1)


_ONE_SIDE = "or both limits with their sign as upper and lower, e.g. {'upper': 0.015, 'lower': 0.002} when both are on one side."


def _dimxpert_values(name: str, spec: dict[str, Any], kind: str) -> dict[str, float]:
    """The checked values for a DimXpert annotation: {tolerance, lower} of a frame, or {plus, minus} of a dimension, with their
    sign as `list` has them."""
    unit = "mm (degrees for an angle)" if kind == "dimension" else "mm"
    takes = ("plus", "minus", "upper", "lower") if kind == "dimension" else ("tolerance", "lower") if kind == "composite" else ("tolerance",)
    if unknown := sorted(set(spec) - set(takes)):
        what = "a size or location dimension" if kind == "dimension" else "a geometric tolerance"
        example = "{'plus': 0.05, 'minus': 0.02}" if kind == "dimension" else "{'tolerance': 0.1, 'lower': 0.05}" if kind == "composite" else "{'tolerance': 0.1}"
        raise SwError(f"{name} is {what}{' of one segment' if unknown == ['lower'] else ''} and takes {example} in {unit}, not {', '.join(unknown)}.")
    try:
        values = {k: float(v) for k, v in spec.items()}
    except (TypeError, ValueError):
        raise SwError(f"{name}: {' and '.join(takes)} are numbers in {unit}.") from None
    if kind == "dimension":
        plus = values.get("plus", 0.0)
        signed = {"upper", "lower"} & set(values)
        new = {"plus": values.get("upper", math.nan), "minus": values.get("lower", math.nan)} if signed else {"plus": plus, "minus": 0.0 - abs(values.get("minus", plus))}
        if not all(map(math.isfinite, new.values())) or new["plus"] <= new["minus"] or not signed and plus < 0 or signed and signed != set(values):
            raise SwError(f"{name}: give plus (and minus), how far the size may go above and below its nominal, in {unit}, {_ONE_SIDE}")
        return new
    elif not values or not all(math.isfinite(v) and v > 0 for v in values.values()):
        raise SwError(f"{name}: give {' or '.join(takes)} in mm, above 0.")
    return values


def _dimxpert_set_tolerances(doc: Any, tolerances: dict[str, dict[str, float]]) -> dict:
    """Change DimXpert annotations by name: plus and minus of sizes and locations through the model dimension or the size in a
    callout that each one shows as, the value of a geometric tolerance through its frame. All go back when one fails."""
    C = SW.C
    if not tolerances:
        raise SwError("Give tolerances={annotation name: {plus, minus} or {tolerance}}; dimxpert(action='list') gives the names.")
    unit = _length_unit(doc)
    part = _dimxpert_part(doc)
    by_name = {(a := SW.cast(x, "IDimXpertAnnotation")).Name: a for x in part.GetAnnotations() or []}
    was = {r["name"]: r for r in _dimxpert_annotations(doc, part)}

    def text(a: Any) -> str | None:
        with contextlib.suppress(pywintypes.com_error, AttributeError):  # the second when no dimension shows it
            return _shown_as(a, C.swDisplayDimension).GetName()
        return None

    texts = {text(by_name[name]) for name in tolerances if name in by_name} - {None}
    beside = [name for name, a in by_name.items() if name not in tolerances and text(a) in texts]
    jobs = []  # everything is checked before anything is changed
    for name, spec in tolerances.items():
        a = by_name.get(name)
        if a is None:
            raise SwError(f"No DimXpert annotation '{name}'. Annotations: {sorted(by_name)}")
        size = SW.try_cast(a, "IDimXpertDimensionTolerance") is not None
        if not size and SW.try_cast(a, "IDimXpertTolerance") is None:
            raise SwError(f"{name} is a datum and has no tolerance.")
        shown = _xpert_tolerance(a) if size else _shown_as(a, C.swGTol)
        if shown is None:
            raise SwError(f"{name} has no {'dimension' if size else 'frame'} in the model to carry its tolerance.")
        if size:
            conv = math.radians if _is_angle(a) else mm
            values = _dimxpert_values(name, spec, "dimension")
            if was[name].get("basic"):  # with limits it could hold a feature twice, which SolidWorks says in a message box
                raise SwError(f"{name} is a basic dimension, and the frames of its features have the tolerance. For limits remove it and add it again with plus and minus.")
            now = [was[name].get(k, 0.0) for k in ("plus", "minus")]
            if now[0] * now[1] > 0 and "upper" not in spec:  # plus and minus cannot say this, and would move one limit to the other side
                raise SwError(f"{name} has both limits on one side, {now[0]:+g} and {now[1]:+g}: give the new ones with their sign as upper and lower.")
            kind = C.swTolSYMMETRIC if abs(values["plus"] + values["minus"]) < 1e-12 else C.swTolBILAT
            jobs.append((name, values, (shown, kind, conv(values["minus"]), conv(values["plus"])), None))
        else:
            values = _dimxpert_values(name, spec, "composite" if "lower" in was[name] else "frame")
            gt = SW.cast(shown.GetSpecificAnnotation(), "IGtol")
            frames = [(gt, i, _length_text(values[k], unit)) for i, k in ((1, "tolerance"), (2, "lower")) if k in values]
            if any(_segment(gt, i) is None for _, i, _ in frames):
                raise SwError(f"SolidWorks does not give the frame of {name} as data (that needs SOLIDWORKS 2023).")
            values = {k: float(text) * unit[0] for k, (*_, text) in zip(values, frames)}  # as the frame will read
            jobs.append((name, values, None, frames))
    undo = []
    try:
        for name, _, tolerance, frames in jobs:
            if frames is not None:
                for gt, i, text in frames:
                    f = _segment(gt, i)
                    xml = f.GetSymbolXml()
                    undo.append((name, lambda gt=gt, i=i, xml=xml: _segment(gt, i).SetSymbolXml(xml)))
                    if not f.SetSymbolXml(_with_value(xml, text)):
                        raise SwError(f"SolidWorks rejected the tolerance on {name}.")
                continue
            before = _tolerance_now(tolerance[0])
            undo.append((name, lambda on=tolerance[0], before=before: _put_tolerance(on, *before)))
            if not _put_tolerance(*tolerance):
                raise SwError(f"SolidWorks rejected the tolerance on {name}.")
        doc.ForceRebuild3(False)  # DimXpert takes the tolerance over on a rebuild; a changed tolerance alone does not ask for one
        anns = _dimxpert_annotations(doc, _dimxpert_part(doc))
        got = {r["name"]: r for r in anns}
        for name, values, *_ in jobs:
            r = got.get(name, {})
            if any(r.get(k) is None or abs(r[k] - v) > 1e-4 for k, v in values.items()):
                raise SwError(f"{name} reads back as { {k: r.get(k) for k in values} }, not {values}.")
        if other := sorted(name for name in beside if got.get(name) != was[name]):  # another one can have waited for this rebuild
            raise SwError(f"SolidWorks changed {', '.join(other)} with {', '.join(sorted(tolerances))}. If that is meant, give all of them in one call.")
    except Exception as e:
        left = set()
        for name, put_back in reversed(undo):
            try:
                if not put_back():
                    left.add(name)
            except (pywintypes.com_error, SwError, OSError):  # the last two from a size in a callout
                left.add(name)
        doc.ForceRebuild3(False)
        if left:
            raise SwError(f"{e} {', '.join(sorted(left))} could not be put back; see dimxpert(action='list') for what the scheme has now.") from e
        raise
    out: dict[str, Any] = {"changed": sorted(tolerances), "annotations": anns}
    if spaced := [name for name in out["changed"] if "spacing" in got[name]]:
        out["note"] = f"{', '.join(spaced)}: the spacing within the pattern in that direction has the same tolerance now, as SolidWorks keeps one for both."
    return out


def _lower_segment(a: Any) -> Any:
    """A DimXpert tolerance as a composite one, or None when its frame has one segment."""
    for kind in ("Position", "SurfaceProfile", "LineProfile"):
        if (t := SW.try_cast(a, f"IDimXpertComposite{kind}Tolerance")) is not None:
            return t
    return None


# the values a new scheme takes from the document's options: as they are called here, and in swPartDimXpertGeometric...TolValue
_SCHEME_VALUES = {"form": "Primary", "second_plane": "SecondPlaneFeature", "second_size": "SecondFeatureSize", "third_plane": "ThirdPlaneFeature",
                  "third_size": "ThirdFeatureSize", "position": "Position", "profile": "SurfaceProfile", "runout": "Runout"}


def _scheme_values(values: dict[str, Any] | None, tolerance: str) -> dict[str, float]:
    """The checked tolerance values for a new scheme, in mm."""
    if values and tolerance != "geometric":
        raise SwError("values are the geometric tolerances of a scheme; change the sizes and locations of a plus_minus scheme with action='set_tolerance'.")
    if unknown := sorted(set(values or {}) - set(_SCHEME_VALUES)):
        raise SwError(f"values takes {', '.join(_SCHEME_VALUES)} in mm, not {', '.join(unknown)}.")
    out = {}
    for name, v in (values or {}).items():
        try:
            out[name] = float(v)
        except (TypeError, ValueError):
            out[name] = math.nan
        if not (math.isfinite(out[name]) and out[name] > 0):
            raise SwError(f"values: {name} is a number of mm above 0, not {v!r}.")
    return out


def _take_general(doc: Any) -> list[str]:
    """Has the sizes, places and angles of a scheme take the general tolerances: an automatic one gives most of them limits of their
    own, whatever the options say. The names of those that have not taken them."""
    for a in SW.cast_all(_dimxpert_part(doc).GetAnnotations() or [], "IDimXpertAnnotation"):
        d = SW.try_cast(a, "IDimXpertDimensionTolerance")
        if d is None or _is_general(d) or (on := _xpert_tolerance(a)) is None:
            continue
        if isinstance(on, callout.Size):
            on.set_tolerance(SW.C.swTolGeneral, (0.0, 0.0), None)
        else:
            on.Type = SW.C.swTolGeneral
    doc.ForceRebuild3(False)
    return [r["name"] for r in _dimxpert_annotations(doc, _dimxpert_part(doc)) if "plus" in r and not r.get("general")]


def _scheme_option(name: str) -> int:
    return getattr(SW.C, f"swPartDimXpertGeometric{_SCHEME_VALUES[name]}TolValue")


# what has limits of its own kind in the options, as in swPartDimXpert...TolType
_LIMITS_BY_KIND = ("SizeDiameter", "SizeCounterboreDiameter", "SizeCountersinkDiameter", "SizeCountersinkAngle", "SizeLengthSlot", "SizeWidthSlot", "SizeDepth", "SizeFilletRadius",
                   "ChamferDistance", "ChamferAngle", "LocationDistance", "LocationAngle", "ChainPatternLoc", "ChainInner")


def _scheme_settings(values: dict[str, float], general: str | None) -> list[tuple[str, int, float]]:
    """Tolerance values (mm) of a new scheme, and the class of the general tolerances for sizes and places that get no limits, as
    options of the document: what they are, the option, its value."""
    C = SW.C
    out: list[tuple[str, int, float]] = [(f"{name} = {v:g} mm", _scheme_option(name), mm(v)) for name, v in values.items()]
    if general:
        says = f"general tolerances of class {general}"
        out += [(says, C.swPartDimXpertToleranceMethod, C.swPartDimXpertToleranceMethod_GeneralTolerance),
                (says, C.swPartDimXpertGeneralToleranceClass, getattr(C, f"swDimXpertGeneralTolClass_{general.title().replace('_', '')}")),
                *((says, getattr(C, f"swPartDimXpert{kind}TolType"), C.swDimXpertTolType_GeneralOrBlock) for kind in _LIMITS_BY_KIND)]
    return out


@contextlib.contextmanager
def _scheme_options(doc: Any, settings: list[tuple[str, int, float]]) -> Iterator[None]:
    """Puts these into the document's DimXpert options, and the old ones back when what is made with them fails."""
    ext, no = SW.cast(doc.Extension, "IModelDocExtension"), SW.C.swDetailingNoOptionSpecified
    was = []

    def put(option: int, value: float) -> float:
        kind = "Integer" if isinstance(value, int) else "Double"
        getattr(ext, f"SetUserPreference{kind}")(option, no, value)
        return getattr(ext, f"GetUserPreference{kind}")(option, no)

    try:
        for says, option, value in settings:
            was.append((option, (ext.GetUserPreferenceInteger if isinstance(value, int) else ext.GetUserPreferenceDouble)(option, no)))
            if abs(put(option, value) - value) > 1e-9:
                raise SwError(f"SolidWorks did not take {says} into the DimXpert options of the document.")
        yield
    except Exception:
        for option, value in reversed(was):
            put(option, value)
        if was:
            doc.ForceRebuild3(False)  # what has a general tolerance took the new class over
        raise


_LIMITS = ("plus", "minus", "upper", "lower")
_FRAME_KEYS = ("tolerance", "datums", "diameter_zone", "material_condition", "composite")
# The frames that DimXpert was seen to put on each kind of face. Of others it is not known whether it answers with a message box.
_XPERT_FRAMES = {"plane": ("flatness", "profile_surface", "angularity", "perpendicularity", "parallelism"),
                 "round": ("position", "perpendicularity", "cylindricity", "circular_runout")}
_XPERT_NAMES = {"profile_surface": "SurfaceProfile", "profile_line": "LineProfile", "circular_runout": "CircularRunout", "total_runout": "TotalRunout"}


@dataclasses.dataclass(frozen=True)
class _Adding:
    """One thing to be added to a DimXpert scheme, checked; `says` names it in messages."""

    kind: str
    says: str
    faces: list[str]
    refs: list[Any]
    shapes: list[xpert.Shape]
    label: str = ""
    along: str | None = None
    basic: bool = False
    alone: bool = False  # for this hole and not for the pattern of its equals
    limits: dict[str, float] = dataclasses.field(default_factory=dict)
    sizes: dict[str, dict[str, float]] = dataclasses.field(default_factory=dict)  # by the kind of the size
    frame: _Frame | None = None

    @property
    def turn(self) -> int:
        """Datums come before the frames that refer to them, and sizes before places and frames: the size of one hole of several
        makes the pattern that these are then for."""
        return ("datum", "size", "location", "angle").index(self.kind) if self.frame is None else 4


def _adding(doc: Any, spec: Any, number: int) -> _Adding:
    """An entry of `add` as something DimXpert can make: what it would answer with a message box is refused here."""
    kind = spec.get("kind") if isinstance(spec, dict) else None
    says = f"add, entry {number} ({kind})"
    faces = ("from", "to") if kind in ("location", "angle") else ("face",)
    takes = {"datum": ("label", "alone"), "size": (*_LIMITS, "sizes", "alone"), "location": ("along", "basic", *_LIMITS), "angle": ("basic", *_LIMITS)}.get(kind, _FRAME_KEYS if kind in GCS else None)
    if takes is None:
        frames = dict.fromkeys(k for its in _XPERT_FRAMES.values() for k in its)
        raise SwError(f"add, entry {number}: kind is one of datum, size, location, angle, {', '.join(frames)}, not {kind!r}. add_geometric_tolerance puts the other frames on a face, beside the scheme.")
    if unknown := sorted(set(spec) - {"kind", *faces, *takes}):
        raise SwError(f"{says} takes {', '.join((*faces, *takes))}, not {', '.join(unknown)}.")
    if missing := [f for f in faces if not isinstance(spec.get(f), str)]:
        raise SwError(f"{says} needs {' and '.join(missing)}, a face as 'face@x,y,z'.")
    refs = [g.resolve(doc, spec[f]) for f in faces]
    shapes = []
    for f, r in zip(faces, refs):
        s = xpert.shape(r.obj) if r.kind == "face" else None
        if s is None:
            raise SwError(f"{says}: {spec[f]} is neither a plane, a whole hole or boss, a fillet, a chamfer nor a slot with round ends, and DimXpert is not asked about "
                          "others here. add_datum and add_geometric_tolerance put symbols on any face, beside the scheme.")
        shapes.append(s)
    flat = [s.kind in ("plane", "chamfer") for s in shapes]
    limits = {k: spec[k] for k in _LIMITS if spec.get(k) is not None}
    if spec.get("basic") and limits:
        raise SwError(f"{says}: a basic dimension has no limits; the frames that refer to it have the tolerance.")
    if spec.get("alone") and (shapes[0].kind != "hole" or xpert.head(refs[0].obj)):
        raise SwError(f"{says}: alone is for a plain hole that has equals beside it, not for a {shapes[0]}{' with a head' if shapes[0].kind == 'hole' else ''}.")
    out: dict[str, Any] = {"basic": bool(spec.get("basic")), "alone": bool(spec.get("alone")), "limits": _dimxpert_values(says, limits, "dimension") and limits if limits else {}}
    if kind == "datum":
        letter = str(spec.get("label") or "").strip().upper()
        if not _DATUM_LETTER_RE.match(letter):
            raise SwError(f"{says} needs a label, one or two letters without I, O and Q, not {spec.get('label')!r}.")
        if letter == "X":
            raise SwError(f"{says}: a datum with the letter X does not stay in a DimXpert scheme; use another letter.")
        if not (flat[0] or shapes[0].round):
            raise SwError(f"{says}: a datum here is a plane, a hole or a boss, not a {shapes[0]}.")
        out["label"] = letter
    elif kind == "size":
        if shapes[0].kind in ("plane", "floor"):
            raise SwError(f"{says}: {spec['face']} is a {shapes[0]}, which has no size of its own; for a hole or slot give a face of its wall. A thickness or width is {{'kind': 'location', 'from': face, 'to': face}}.")
        sizes = spec.get("sizes") or {}
        if sizes and limits or not isinstance(sizes, dict) or not all(isinstance(v, dict) for v in sizes.values()):
            raise SwError(f"{says}: give plus and minus where there is one size, or sizes={{'Diameter': {{'plus': 0.1, 'minus': 0}}, 'Depth': {{'plus': 0.2, 'minus': 0.2}}}} where there are several.")
        for name, limit in sizes.items():
            _dimxpert_values(f"{says}, {name}", limit, "dimension")
        out["sizes"] = sizes
    elif kind in ("location", "angle"):
        try:
            if SW.app.IsSame(refs[0].obj, refs[1].obj) == 1:
                raise SwError("from and to are one face.")
            if kind == "angle":
                if not all(flat):
                    raise SwError("an angle is between two planes.")
                xpert.angle(*shapes)
            else:
                if bad := next((s for s, is_flat in zip(shapes, flat) if not is_flat and not s.round), None):
                    raise SwError(f"a location is between planes, holes and bosses, not to a {bad}.")
                along = spec.get("along")
                if along is not None and along not in xpert.AXES:
                    raise SwError(f"along is 'x', 'y' or 'z', not {along!r}.")
                if xpert.distance(*shapes, along)[0] < 1e-7:
                    raise SwError(f"the distance{f' along {along}' if along else ''} is 0.")
                out["along"] = along
        except SwError as e:
            raise SwError(f"{says}: {e}") from None
    else:
        try:
            f = _frame(kind, float(spec.get("tolerance", math.nan)), **{k: spec[k] for k in _FRAME_KEYS[1:] if spec.get(k) is not None})
            if any("-" in d.partition("<")[0] for d in (*f.datums, *(f.lower[1] if f.lower else []))):
                raise SwError("two datums in one cell (A-B) are not put into a frame of DimXpert here; add_geometric_tolerance puts such a frame on the face, beside the scheme.")
            unit = _length_unit(doc)
            reads = lambda t: float(_length_text(t, unit)) * unit[0]  # a frame has its numbers as text in the unit of the document: 0.12 mm is .0047 in there, 0.1194 mm
            out["frame"] = dataclasses.replace(f, tolerance=reads(f.tolerance), lower=f.lower and (reads(f.lower[0]), *f.lower[1:]))
        except (TypeError, ValueError):
            raise SwError(f"{says}: tolerance is a number of mm, not {spec.get('tolerance')!r}.") from None
        except SwError as e:
            raise SwError(f"{says}: {e}") from None
        can = _XPERT_FRAMES.get("plane" if flat[0] else "round" if shapes[0].round else "", ())
        if kind not in can:
            raise SwError(f"{says}: for a {shapes[0]} DimXpert is asked for {', '.join(can) or 'no frame'} here, not {kind}. add_geometric_tolerance puts that frame on the face, beside the scheme.")
    return _Adding(kind, says, [spec[f] for f in faces], refs, shapes, **out)


def _xpert_shown(part: Any) -> dict[tuple[str, str], Any]:
    """The annotations of a scheme by what stays the same: a name changes with the letter of a datum, the feature it is on and its value."""
    out = {}
    for a in SW.cast_all(part.GetAnnotations() or [], "IDimXpertAnnotation"):
        entity = a.GetDisplayEntity()
        ann = SW.try_cast(entity, "IAnnotation") if entity is not None else None
        out[ann.GetName() if ann is not None else a.Name, _xpert_kind(a)] = a  # not its type, which depth and angle of a chamfer share in one text
    return out


def _xpert_rows(doc: Any) -> dict[tuple[str, str], dict]:
    """What `list` has of the annotations of a scheme, by the keys of _xpert_shown."""
    part = _dimxpert_part(doc)
    rows = {r["name"]: r for r in _dimxpert_annotations(doc, part)}
    return {k: rows[a.Name] for k, a in _xpert_shown(part).items()}


def _xpert_altered(was: dict[tuple[str, str], dict], now: dict[tuple[str, str], dict]) -> dict[str, dict[str, float]]:
    """The limits that sizes and places of a scheme had and have no more, as set_tolerance takes them. With the size of a tapped hole
    DimXpert gives the one made last before it its usual limits back. A general tolerance goes by the class of the document."""
    says = lambda r: tuple(r.get(k) for k in ("plus", "minus", "general"))
    return {now[k]["name"]: {"upper": r["plus"], "lower": r["minus"]} for k, r in was.items() if "plus" in r and not r.get("general") and k in now and says(now[k]) != says(r)}


def _xpert_kind(a: Any) -> str:
    """Diameter1@Hole Pattern1(6.6) -> Diameter, as in what `list` gives."""
    return re.sub(r"\d*(@.*)?$", "", a.Name)


def _xpert_says(a: Any) -> str:
    """What an annotation of a scheme says of its feature: datum, size, place (a distance or angle with limits), basic (one without),
    form, or zone for the frames that place or turn it."""
    C, kind = SW.C, a.Type
    if kind == C.swDimXpertDatum:
        return "datum"
    if kind in [getattr(C, f"swDimXpertDimTol_{n}") for n in ("DistanceBetween", "CompositeDistanceBetween", "AngleBetween", "PatternAngleBetween", "AngleBetweenCircular")]:
        return "basic" if SW.cast(a, "IDimXpertDimensionTolerance").DimensionType == C.swDimXpertDimTolType_NoTolerance else "place"
    if SW.try_cast(a, "IDimXpertDimensionTolerance") is not None:
        return "size"
    return "form" if _xpert_kind(a).lower() in ("flatness", "straightness", "circularity", "cylindricity") else "zone"


def _xpert_places(part: Any, way: Any) -> list[tuple[str, str, str]]:
    """The distances and angles with limits in a direction: their name, the feature they hold and the one they are measured from.
    `way` is None for an angle, which every one of them can have a part in."""
    out = []
    for x in SW.cast_all(part.GetAnnotations() or [], "IDimXpertAnnotation"):
        if _xpert_says(x) != "place":
            continue
        d = next((d for k in ("CompositeDistanceBetween", "DistanceBetween", "AngleBetween", "AngleBetweenCircular") if (d := SW.try_cast(x, f"IDimXpert{k}DimTol")) is not None), None)
        angle = _is_angle(x)
        origin = None if d is None else d.OriginFeature if angle else d.GetOriginFeature(None, 0)[1]
        across = way is not None and not angle and abs(sum(u * v for u, v in zip(way, d.GetDirectionVector(0.0, 0.0, 0.0)[1:]))) < 1e-6
        if origin is not None and not across:
            out.append((x.Name, SW.cast(x.Feature, "IDimXpertFeature").Name, SW.cast(origin, "IDimXpertFeature").Name))
    return out


def _xpert_same(features: list[Any], names: set[str]) -> set[str]:
    """Features with the patterns they are in and the other holes of these: what places one of them places all."""
    out = set(names)
    for f in features:
        for kind in ("IDimXpertPatternFeature", "IDimXpertCompoundHoleFeature"):
            if (whole := SW.try_cast(f, kind)) is not None:
                group = {f.Name, *(sub.Name for sub in SW.cast_all(whole.GetSubFeatures() or [], "IDimXpertFeature"))}
                out |= group if group & names else set()
    return out


def _xpert_linked(places: list[tuple[str, str, str]], features: list[Any], a: set[str], b: set[str]) -> list[str]:
    """The names of those that say how two features stand to each other already, from one to the next; [] when none do."""
    reached, names = set(a), []
    while more := next((p for p in places if len({*p[1:]} & reached) == 1), None):
        reached |= _xpert_same(features, {*more[1:]})
        names.append(more[0])
        if reached & b:
            return names
    return []


def _xpert_against(part: Any, job: _Adding) -> str | None:
    """Why the scheme does not take something: it has it already, or it would hold a feature twice, which SolidWorks says in a
    message box ('Added tolerance has overconstrained the part'). What was not seen to go without one is refused too."""
    every = SW.cast_all(part.GetFeatures() or [], "IDimXpertFeature")
    features = [f for f in every if SW.try_cast(f, "IDimXpertPatternFeature") is None or f.GetAppliedAnnotationCount() or f.GetAppliedFeatureCount()]  # a pattern stays when what was on it is removed, and holds nothing then
    faces = [(f, SW.cast_all(f.GetFaces() or [], "IFace2")) for f in features]
    owners, on = [], []
    for r in job.refs:
        own = [f for f, its in faces if any(SW.app.IsSame(r.obj, x) == 1 for x in its)]
        owners.append(_xpert_same(features, {f.Name for f in own}))
        on.append({a.Name: (a, _xpert_says(a)) for f in own for a in SW.cast_all(f.GetAppliedAnnotations() or [], "IDimXpertAnnotation")})
    there = [{what: name for name, (_, what) in of.items()} for of in on]  # by what they say, one name of each
    named, wanted = (lambda a: _xpert_kind(a).replace(" ", "").removeprefix("Composite")), _XPERT_NAMES.get(job.kind, job.kind.capitalize())
    if job.kind == "datum":
        same = there[0].get("datum")
        if same is None and (held := next((name for name, feature, _ in _xpert_places(part, None) if feature in owners[0]), None)):
            return (f"{held} holds this already with its limits, and a datum on it would be another hold on what that is measured from. Remove {held}, then place the datum by basic dimensions "
                    "(basic: true) and a frame.")
    elif job.kind == "size":
        same = there[0].get("size")
    elif job.frame is not None:
        same = next((name for name, (a, _) in on[0].items() if named(a) == wanted), None)
    else:
        same = next((name for name, (a, what) in on[0].items() if what in ("place", "basic") and name in on[1] and _xpert_comes_to(a, job)), None)
    if same:
        change = "" if job.kind == "datum" or job.basic else "action='set_tolerance' changes its tolerance, "
        return f"the scheme has {same} for that already; {change}action='remove' takes it off."
    placing = job.frame is not None and job.kind not in ("flatness", "straightness", "circularity", "cylindricity")
    if job.kind == "size" and job.shapes[0].kind == "chamfer" and (other := there[0].get("place") or there[0].get("zone") or there[0].get("datum")):
        return f"{other} takes this face as a plane already, and the sizes of a chamfer would place it again."
    if (placing or job.kind == "datum") and job.shapes[0].kind == "chamfer" and (size := there[0].get("size")):
        return (f"{size} places this face already, and whether a {'datum' if job.kind == 'datum' else f'{job.kind} frame'} goes beside that SolidWorks tells in a message box only, so it is not asked. Remove the sizes of the "
                f"chamfer first, or put the symbol on the face beside the scheme: {'add_datum' if job.kind == 'datum' else 'add_geometric_tolerance'}.")
    if (job.kind in ("datum", "size") or job.frame is not None) and job.shapes[0].round and xpert.has_equals(job.refs[0].obj):
        shape, head = job.shapes[0], xpert.head(job.refs[0].obj)
        whole = any(f.Name in owners[0] and SW.try_cast(f, "IDimXpertPatternFeature") is not None for f in features)
        if job.alone and whole:
            return f"{next(iter(on[0]), 'Another feature')} is on the pattern that this hole belongs to. Leave alone out for a {job.kind} of the pattern, or remove what is on it first."
        counts = ("datum", "size", "place", "zone", *(["basic"] if job.frame is None else []))
        equals = [f for f, its in faces if f.Name not in owners[0] and any((s := xpert.shape(x)) is not None and s.kind == shape.kind and abs(s.size - shape.size) < 1e-7 and xpert.head(x) == head for x in its)]
        others = [a.Name for f in equals for a in SW.cast_all(f.GetAppliedAnnotations() or [], "IDimXpertAnnotation") if _xpert_says(a) in counts]
        if job.frame is None:
            others = [name for name, (_, what) in on[0].items() if what in counts] + others
        elif on[0] and not whole:  # the frame goes on a hole that is in the scheme by itself, but for a pattern that is left
            others = []
            if left := next((f.Name for f in every if f not in features and any(SW.app.IsSame(job.refs[0].obj, x) == 1 for x in f.GetFaces() or [])), None):
                return (f"DimXpert has {left} still from what was removed, and would put the frame on all of its holes. Put the whole scheme on again after action='clear', "
                        "or this frame on the hole beside the scheme: add_geometric_tolerance.")
        if others and not whole and not job.alone:
            of_one = " Remove that, and the pattern can have it." if shape.kind != "hole" or head else f" Give alone: true for a {job.kind} of this hole only." if job.frame is None else (
                f" For a frame on this hole only add a size of its own in the same call: {{'kind': 'size', 'face': '{job.faces[0]}', 'alone': true}}.")
            return f"it makes a pattern of the {shape} and its equals, and {others[0]} is on one of them.{of_one}"
    if job.kind in ("location", "angle"):
        places = _xpert_places(part, xpert.distance(*job.shapes, job.along)[1] if job.kind == "location" else None)
        if held := next((name for name, feature, _ in places if feature in owners[1]), None):  # DimXpert holds the second of two faces from the first
            if held not in on[1]:
                return f"{held} holds another hole of the same pattern with its limits already. For places of single holes give each of them a size of its own, with alone: true, and not one for the pattern."
            return (f"{held} holds the face given as to with its limits already, and a feature is held once in each direction. "
                    "Remove it first, or have the other face held by giving from and to the other way round.")
        if not job.basic and (datum := there[1].get("datum")):
            return f"the face given as to is {datum}, and a datum with limits on its place would be held twice. Measure from it (from: the datum), or give a basic dimension (basic: true)."
    if job.kind in ("location", "angle") and not job.basic:
        if zone := there[1].get("zone"):
            return f"{zone} has the tolerance for where this is; the dimension to it is a basic one, without limits (basic: true)."
        if zone := there[0].get("zone"):
            return (f"{zone} is on the face that this is measured from, and whether limits go beside it SolidWorks tells in a message box only, so it is not asked. Give a basic dimension "
                    "(basic: true) and a position frame, or have that frame beside the scheme: remove it and use add_geometric_tolerance.")
        if size := next((has["size"] for has, s in zip(there, job.shapes) if "size" in has and not s.round), None):
            return f"{size} is a size that this face belongs to, and limits on its place would say the same again."
        if both := next((f for f in features if f.Name in owners[0] & owners[1] and SW.try_cast(f, "IDimXpertPatternFeature") is not None), None):
            return f"both holes are in {both.Name}. For places of single holes give each of them a size of its own, with alone: true, and not one for the pattern."
        if both := sorted(owners[0] & owners[1]):
            return f"both faces belong to {both[0]}, and its sizes say how they stand to each other."
        if chain := _xpert_linked(places, features, *owners):
            return f"{', '.join(chain)} give that already with their limits, and a feature is held once in each direction. Give a basic one (basic: true), or remove one of them."
    if placing and (other := next((name for name, (a, what) in on[0].items() if what == "zone" and {named(a), wanted} != {"Angularity", "SurfaceProfile"}), None)):
        return (f"{other} says already where this is or how it stands, and whether a {job.kind} frame goes beside that SolidWorks tells in a message box only, so it is not asked. "
                "A position or profile with composite={...} has a second, finer tolerance in its own frame; add_geometric_tolerance puts another frame on the face, beside the scheme.")
    if placing and (place := there[0].get("place")):
        if held := ", ".join(name for name, feature, _ in _xpert_places(part, None) if feature in owners[0]):
            return f"{held} has limits for where this is. A feature takes either those or a {job.kind} frame: remove {held} and give the distance again with basic: true."
        return (f"{place} with its limits is measured from this face, and whether a {job.kind} frame goes beside that SolidWorks tells in a message box only, so it is not asked. "
                "add_geometric_tolerance puts the frame on the face, beside the scheme.")
    return None


def _xpert_comes_to(a: Any, job: _Adding) -> bool:
    """Whether a distance or angle of DimXpert is that between the two faces."""
    value = SW.cast(a, "IDimXpertDimensionTolerance").GetNominalValue()
    if job.kind == "angle":
        want, value = xpert.angle(*job.shapes), value * _to_degrees(a, value)
        return _is_angle(a) and min(abs(value - want), abs(180 - value - want)) < 1e-2
    return not _is_angle(a) and abs(value - to_mm(xpert.distance(*job.shapes, job.along)[0])) < 1e-3


def _segment_xml(symbol: str, tolerance: str, diameter_zone: bool, condition: str, datums: list[str]) -> str:
    """A segment of a frame as data, by swGtolFrameXmlSchema-2.xsd; one without a symbol is joined to the one above it."""
    conditions = {MC["mmc"]: "MaximumMaterialCondition", MC["lmc"]: "LeastMaterialCondition"}
    modifier = f"<MaterialCondition><{conditions[MC[condition]]}>true</{conditions[MC[condition]]}></MaterialCondition>" if MC[condition] else ""
    cells = ""
    for d in filter(None, datums):
        letter = d.partition("<")[0]
        boundary = f"<DatumMaterialCondition>{conditions[d[len(letter):]]}</DatumMaterialCondition>" if d != letter else ""
        cells += f"<DatumCompartment><DatumDetail><DatumLetter>{letter}</DatumLetter>{boundary}</DatumDetail></DatumCompartment>"
    return (f"<GtolFrame><ToleranceSymbol>{symbol}</ToleranceSymbol><ToleranceRangeInfo><PrimaryToleranceValue>{tolerance}</PrimaryToleranceValue>"
            f"{'<PrimaryRangeSymbol>phi</PrimaryRangeSymbol>' if diameter_zone else ''}</ToleranceRangeInfo>{modifier}{cells}</GtolFrame>")


def _fill_xpert_frame(doc: Any, gt: Any, f: _Frame, says: str) -> None:
    """Fills an empty frame of DimXpert as data. Filled with texts (_fill_frame) it looks the same, but DimXpert reads 0.12 as 120 mm,
    has no diameter zone or material condition, and makes two frames of a composite one."""
    unit = _length_unit(doc)
    segments = [(f"GTOL-{GCS[f.characteristic]}", f.tolerance, f.condition, f.datums)]
    if f.lower:
        segments.append(("", f.lower[0], f.lower[2], f.lower[1]))
    for i, (symbol, tolerance, condition, datums) in enumerate(segments, 1):
        if i > 1 and not gt.AddFrame() or (seg := _segment(gt, i)) is None:
            raise SwError(f"{says}: SolidWorks does not give the frame as data (that needs SOLIDWORKS 2023).")
        text = _length_text(tolerance, unit)
        taken = seg.SetSymbolXml(_segment_xml(symbol, text, f.diameter_zone, condition, datums))
        now = seg.GetSymbolXml() or ""
        want = [f"<PrimaryToleranceValue>{text}<", *(["<PrimaryRangeSymbol>phi<"] if f.diameter_zone else []), *(["<MaterialCondition>"] if MC[condition] else [])]
        if not taken or any(w not in now for w in want) or re.findall("<DatumLetter>([^<]*)", now) != [d.partition("<")[0] for d in datums if d]:
            raise SwError(f"{says}: SolidWorks did not take the frame; it reads {now}.")


def _xpert_datum(doc: Any, job: _Adding, option: Any) -> None:
    """Has DimXpert make a datum and gives it its letter. DimXpert counts the letters on from the last datum it made. When another one has the
    counted letter by now, both are out of the scheme until the new one is deleted, and the next try gets the letter after that. I, O, Q and X are
    counted too, and with them a datum is not in the scheme until it has another letter."""
    there = _datum_tags(doc)
    taken = {tag.GetLabel() for tag in there.values()}
    in_scheme = lambda name: name in {shown for shown, _ in _xpert_shown(_dimxpert_part(doc))}
    for _ in range(len(there) + 1):
        doc.ClearSelection2(True)
        for r in job.refs:
            r.select(doc)
        _dimxpert_part(doc).InsertDatum(option)
        name, tag = next(((k, t) for k, t in _datum_tags(doc).items() if k not in there), (None, None))
        if tag is None:
            return
        if in_scheme(name) or tag.GetLabel() not in taken:
            break
        _delete(doc, tag.GetAnnotation())
    else:
        return
    if tag.GetLabel() != job.label and tag.SetLabel(job.label) and tag.GetLabel() == job.label:
        doc.ForceRebuild3(False)  # DimXpert knows the new letter only then, and without it the next datum can put this one out of the scheme
        tag = _datum_tags(doc)[name]  # the rebuild disconnects the one from before
    reads = tag.GetLabel()
    if reads != job.label or not in_scheme(name):
        _delete(doc, tag.GetAnnotation())
    if reads != job.label:
        raise SwError(f"{job.says}: SolidWorks did not accept the datum letter {job.label} (the symbol reads '{reads}').")


def _xpert_half(part: Any, ref: g.Ref) -> g.Ref:
    """The half of a bore that is in the scheme, for the other one, which DimXpert would take for another hole."""
    held = [x for f in SW.cast_all(part.GetFeatures() or [], "IDimXpertFeature") if f.GetAppliedAnnotationCount() for x in f.GetFaces() or []]
    here = lambda face: any(SW.app.IsSame(face, x) == 1 for x in held)
    half = None if here(ref.obj) else next(filter(here, xpert.halves(ref.obj)), None)
    return dataclasses.replace(ref, obj=half) if half is not None else ref


def _xpert_insert(doc: Any, job: _Adding, box: Any, line: int) -> list[tuple[str, str]]:
    """Has DimXpert make one thing and says what came of it, by the keys of _xpert_shown, after a look at it: the answers of these
    calls say nothing, most are False for what is there. When it throws, there can be something new."""
    import pythoncom
    from win32com.client import VARIANT

    C, part = SW.C, _dimxpert_part(doc)
    job = dataclasses.replace(job, refs=[_xpert_half(part, g.resolve(doc, face)) for face in job.faces])  # the model can have been rebuilt since they were looked up
    if why := _xpert_against(part, job):
        raise SwError(f"{job.says}: {why}")
    before = _xpert_shown(part)
    option = SW.cast(part.GetDimOption(), "IDimXpertDimensionOption")
    option.FeatureSelectorOptions = VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_I4, [C.swDimXpertFeatureSelectorOption_SimpleHole if job.alone else C.swDimXpertFeatureSelectorOption_Default])
    at = tuple(sum(p) / len(p) for p in zip(*(s.point for s in job.shapes)))
    measured = xpert.distance(*job.shapes, job.along)[1] if job.kind == "location" else None
    clear = xpert.spot(box, at, measured, next((s.way for s in job.shapes if s.round), None), line)
    doc.ClearSelection2(True)
    for r in job.refs:
        r.select(doc)
    if job.kind == "datum":
        option.DatumLength = 0.08 * math.dist(box[:3], box[3:])
        _xpert_datum(doc, job, option)
    elif job.kind == "size":
        part.InsertSizeDimension(option)
    elif job.kind == "location":
        way = job.along.upper() if job.along and all(s.round for s in job.shapes) else "N"  # N is across planes, or straight from axis to axis
        option.DimensionPositionOption2 = getattr(C, f"swDimXpertDimensionPositionOption_{way}")
        (part.InsertBasicDimension if job.basic else part.InsertLocationDimension)(option)
    elif job.kind == "angle":
        option.TextPosition = VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, list(clear))
        (part.InsertBasicDimension if job.basic else part.InsertAngleDimension)(option)
    else:
        part.InsertGtol(getattr(C, f"swDimXpertGtolType_{_XPERT_NAMES.get(job.kind, job.kind.capitalize())}"))
    doc.ClearSelection2(True)
    made = {k: a for k, a in _xpert_shown(_dimxpert_part(doc)).items() if k not in before}
    new = list(made.values())
    if not new:
        raise SwError(f"{job.says}: DimXpert made nothing of it.")
    if job.kind in ("location", "angle") and not (len(new) == 1 and _xpert_comes_to(new[0], job)):
        raise SwError(f"{job.says}: DimXpert made {', '.join(a.Name for a in new)} of it, which is not what is between the two faces.")
    if job.kind == "size" and job.shapes[0].size and not any(abs(SW.cast(a, "IDimXpertDimensionTolerance").GetNominalValue() - to_mm(job.shapes[0].size)) < 1e-3 for a in new):
        raise SwError(f"{job.says}: DimXpert made {', '.join(a.Name for a in new)} of a {job.shapes[0]}.")
    if job.alone and SW.try_cast(new[0].Feature, "IDimXpertPatternFeature") is not None:
        raise SwError(f"{job.says}: DimXpert made {new[0].Name} of it, a size of the pattern of its equals.")
    if new[0].GetDisplayEntity() is None:
        raise SwError(f"{job.says}: DimXpert made {new[0].Name} of it, which shows as nothing in the model.")
    shown = SW.cast(new[0].GetDisplayEntity(), "IAnnotation")
    if job.frame is not None:
        _fill_xpert_frame(doc, SW.cast(shown.GetSpecificAnnotation(), "IGtol"), job.frame, job.says)
    if job.kind not in ("datum", "angle") and job.shapes[0].kind != "chamfer":  # the text of a chamfer is lost: its place reads as nan afterwards
        shown.SetPosition2(*clear)  # DimXpert puts these near the origin; it moves in the plane the text is in
    if job.frame is not None and not set(made) <= set(_xpert_shown(_dimxpert_part(doc))):
        doc.ForceRebuild3(False)  # an orientation or runout frame is out of the scheme from when it is filled to the next rebuild, and what comes next is checked against the scheme
    return list(made)


def _xpert_limits_for(job: _Adding, names: dict[str, str]) -> dict[str, dict[str, float]]:
    """The limits that were given, by the names of the annotations they are for; `names` has these by their kinds."""
    if job.limits and len(names) > 1:
        example = ", ".join(f"'{k}': {job.limits}" for k in names)
        raise SwError(f"{job.says}: a {job.shapes[0]} came out with {len(names)} sizes. Say which limits are for which: sizes={{{example}}}.")
    if unknown := sorted(set(job.sizes) - set(names)):
        raise SwError(f"{job.says}: there is no {', '.join(unknown)}; the sizes are {', '.join(names)}.")
    return {names[k]: v for k, v in job.sizes.items()} or ({name: job.limits for name in names.values()} if job.limits else {})


def _xpert_lost(job: _Adding) -> SwError:
    """For what is not in the scheme any more after a rebuild, with what was missing whenever that was seen."""
    why = ""
    if job.kind == "circular_runout":
        why = " A runout goes round an axis: refer to a datum that is a hole or a boss, not a plane alone."
    elif job.frame is not None and (MC[job.frame.condition] or any("<" in d for d in job.frame.datums)):  # B<MOD-MMC>
        size = f"{{'kind': 'size', 'face': '{job.faces[0]}'}}" if MC[job.frame.condition] else "the size of that hole or boss"
        why = f" A material condition goes by the size of the hole or boss, on a datum by that of the datum, and that size has to be in the scheme: add {size} in the same call."
    return SwError(f"{job.says}: DimXpert took it out of the scheme again when the part was rebuilt.{why}")


def _dimxpert_add(doc: Any, add: list[dict[str, Any]]) -> dict:
    """Adds single datums, dimensions and frames to the DimXpert scheme of the part: all of them, or none when one fails."""
    if not add:
        raise SwError("Give add=[...], e.g. [{'kind': 'datum', 'face': 'face@60,0,-10', 'label': 'A'}, {'kind': 'size', 'face': 'face@65,15,-40', 'plus': 0.05, 'minus': 0}].")
    jobs = sorted((_adding(doc, spec, n) for n, spec in enumerate(add, 1)), key=lambda j: j.turn)
    was, rows = _xpert_shown(_dimxpert_part(doc)), _xpert_rows(doc)
    letters = _datum_letters(doc)
    scheme = {SW.cast(a, "IDimXpertDatum").Identifier for a in was.values() if a.Type == SW.C.swDimXpertDatum}
    for j in jobs:
        if j.label in letters:  # SolidWorks takes it, and the frames then refer to two features
            raise SwError(f"{j.says}: datum {j.label} is on the model already; use another letter.")
        if j.label:
            letters.add(j.label)
            scheme.add(j.label)
        if j.frame is not None:
            texts = [*j.frame.datums, *(j.frame.lower[1] if j.frame.lower else [])]
            if lost := sorted(_frame_letters(texts) - scheme):
                if beside := [letter for letter in lost if letter in letters]:
                    raise SwError(f"{j.says}: {', '.join(beside)} is on the model beside the scheme (add_datum), and DimXpert does not go by that symbol. Give the scheme a datum with another letter in the same call, "
                                  "or have the frame beside the scheme too: add_geometric_tolerance.")
                raise SwError(f"{j.says}: {', '.join(lost)} is no datum of the scheme; add {{'kind': 'datum', 'face': 'face@x,y,z', 'label': '{lost[0]}'}} in the same call.")
    box = SW.part(doc).GetPartBox(True)
    symbols = {a.GetName() for a in pmi.annotations(doc)}
    try:
        made = [_xpert_insert(doc, job, box, line) for line, job in enumerate(jobs)]
        doc.ForceRebuild3(False)  # names follow the letters and features only now, and an annotation from before does not say its new one
        now = _xpert_shown(_dimxpert_part(doc))
        if lost := next((job for job, keys in zip(jobs, made) if not set(keys) <= set(now)), None):
            raise _xpert_lost(lost)
        names = [{kind: now[shown, kind].Name for shown, kind in keys} for keys in made]
        limits = {name: v for job, its in zip(jobs, names) for name, v in _xpert_limits_for(job, its).items()} | _xpert_altered(rows, there := _xpert_rows(doc))
        anns = _dimxpert_set_tolerances(doc, limits)["annotations"] if limits else list(there.values())
        added = sorted(a.Name for k, a in _xpert_shown(_dimxpert_part(doc)).items() if k not in was)
        got = {r["name"]: r for r in anns}
        for job, its in zip(jobs, names):
            r = got.get(next(iter(its.values())), {})
            if job.label and r.get("label") != job.label:
                raise SwError(f"{job.says}: the datum reads back as {r.get('label')}, not {job.label}.")
            if job.frame is not None and not abs(r.get("tolerance", math.inf) - job.frame.tolerance) < 1e-4 or job.basic and not r.get("basic"):
                raise SwError(f"{job.says} reads back as {r}.")
            if job.frame is not None and job.frame.lower and not abs(r.get("lower", math.inf) - job.frame.lower[0]) < 1e-4:
                raise SwError(f"{job.says}: the second segment reads back as {r.get('lower')}.")
    except Exception as e:
        if not was:
            _dimxpert_part(doc).DeleteAllTolerances()  # with the features it found, which deleting the annotations leaves
        new = lambda: [a for a in pmi.annotations(doc) if a.GetName() not in symbols]  # the symbol of what DimXpert took out of the scheme is in the model still
        if extra := new():
            _delete(doc, *extra)
        doc.ForceRebuild3(False)
        why, altered = f"{e}", {}
        with contextlib.suppress(SwError, pywintypes.com_error):
            if altered := _xpert_altered(rows, _xpert_rows(doc)):
                _dimxpert_set_tolerances(doc, altered)
                altered = _xpert_altered(rows, _xpert_rows(doc))
        if altered:
            why += f" {', '.join(sorted(altered))} came to other limits with it, which could not be put back: {altered}."
        if left := sorted(a.Name for k, a in _xpert_shown(_dimxpert_part(doc)).items() if k not in was) or [pmi.label(a) for a in new()]:
            raise SwError(f"{why} {', '.join(left)} could not be taken off again; see dimxpert(action='list') for what the scheme has now.") from e
        raise SwError(f"{why} Nothing was added.") from e
    out: dict[str, Any] = {"added": added, "annotations": anns}
    if joined := [name for job, its in zip(jobs, names) if job.frame is not None and job.frame.lower for name in its.values()]:
        out["note"] = f"{', '.join(joined)}: the second segment is in the frame, and so in this list and in drawings. DimXpert itself has the tolerance as one with the first segment only."
    return out


def _frame_letters(texts: Iterable[str]) -> set[str]:
    """The datum letters that the cells of a frame refer to: A-B<MOD-MMC> -> A, B."""
    return {letter for t in texts for letter in re.findall(r"[A-Z]+", re.sub(r"<[^>]*>", "", t or ""))}


def _refers_to(frame: Any) -> set[str]:
    """The datum letters in a feature control frame on the model (IAnnotation)."""
    gt = SW.cast(frame.GetSpecificAnnotation(), "IGtol")
    return _frame_letters(v for n in (1, 2) for v in list(gt.GetFrameValues(n) or [])[2:5])


def _dimxpert_remove(doc: Any, names: list[str]) -> dict:
    """Takes single annotations off the DimXpert scheme of the part."""
    part = _dimxpert_part(doc, create=False)
    there = {a.Name: a for a in SW.cast_all(part.GetAnnotations() or [], "IDimXpertAnnotation")} if part is not None else {}
    if not names or (unknown := sorted(set(names) - set(there))):
        raise SwError(f"{f'No DimXpert annotation {unknown}' if names else 'Give remove=[annotation names]'}. Annotations: {sorted(there)}")
    shown = {name: _shown_as(a, SW.C.swDisplayDimension) or _shown_as(a, SW.C.swGTol) or _shown_as(a, SW.C.swDatumTag) for name, a in there.items()}
    if bare := sorted(name for name in names if shown[name] is None):
        raise SwError(f"{', '.join(bare)} shows as nothing in the model that could be deleted.")
    texts = {shown[name].GetName() for name in names}
    if shared := sorted(name for name, ann in shown.items() if ann is not None and ann.GetName() in texts and name not in names):
        raise SwError(f"{', '.join(shared)} would go too, being in the text of what is to be removed: name all of them, or change what they say with action='set_tolerance'.")
    letters = {SW.cast(there[name], "IDimXpertDatum").Identifier for name in names if there[name].Type == SW.C.swDimXpertDatum}
    on = lambda name: SW.cast(there[name].Feature, "IDimXpertFeature").Name
    sizes = {on(name): name for name in names if _xpert_says(there[name]) == "size"}
    datums = {SW.cast(a, "IDimXpertDatum").Identifier: on(name) for name, a in there.items() if a.Type == SW.C.swDimXpertDatum}
    for name, ann in shown.items():
        if name not in names and ann is not None and ann.GetType() == SW.C.swGTol:
            f = pmi._frame(there[name]) if sizes else {}
            goes_by = [on(name)] if "(" in f.get("modifiers", "") else []  # Ø(M)
            goes_by += [datums.get(letter) for letter in re.findall(r"([A-Z]+)\(", f.get("datums", ""))]  # A | E(M)
            if size := next((sizes[feature] for feature in goes_by if feature in sizes), None):
                raise SwError(f"{name} has a material condition, which goes by {size}, and DimXpert would take it out of the scheme too. Remove both, or keep the size.")
            if used := sorted(letters & _refers_to(ann)):
                raise SwError(f"{name} refers to datum {', '.join(used)}. Remove it too, or keep the datum.")
    in_scheme = {ann.GetName() for ann in shown.values() if ann is not None}
    lost = {pmi.label(a): used for a in pmi.annotations(doc) if letters and a.GetType() == SW.C.swGTol and a.GetName() not in in_scheme and (used := letters & _refers_to(a))}
    _delete(doc, *{shown[name].GetName(): shown[name] for name in names}.values())
    doc.ForceRebuild3(False)
    anns = _dimxpert_annotations(doc, _dimxpert_part(doc))
    if left := sorted(set(names) & {a["name"] for a in anns}):
        raise SwError(f"SolidWorks did not delete {', '.join(left)}; see dimxpert(action='list') for what the scheme has now.")
    if not anns:
        _dimxpert_part(doc).DeleteAllTolerances()  # the features stay when their annotations go, and a pattern among them stands in the way of its single holes
    out = {"removed": sorted(names), "annotations": anns}
    warnings = []
    if gone := sorted(set(there) - set(names) - {a["name"] for a in anns}):
        warnings.append(f"DimXpert took {', '.join(gone)} out of the scheme too when the part was rebuilt, having gone by what was removed. The symbol is in the model still.")
    if lost:
        warnings.append(f"{', '.join(lost)}, on the model beside the scheme, refers to datum {', '.join(sorted(set().union(*lost.values())))} still. Put a datum with that letter on again, or delete the frame in SolidWorks.")
    if warnings:
        out["warning"] = " ".join(warnings)
    return out


@contextlib.contextmanager
def _copy_of(doc: Any, path: Path | None, configuration: str) -> Iterator[tuple[Any, str]]:
    """A part file, or without `path` the part `doc` as it is now, opened with one configuration from a copy: the file itself can be
    open with another one, and SolidWorks has one document of a name."""
    C = SW.C
    with tempfile.TemporaryDirectory(prefix="solidworks-mcp-", ignore_cleanup_errors=True) as folder:
        copy = str(Path(folder) / f"scheme of {Path(folder).name}.sldprt")
        loaded = doc if path is None else SW.app.GetOpenDocumentByName(str(path))
        if loaded is None:
            shutil.copyfile(path, copy)
        elif not (saved := SW.cast(loaded, "IModelDoc2").Extension.SaveAs3(copy, 0, C.swSaveAsOptions_Silent | C.swSaveAsOptions_Copy, None, None, 0, 0))[0]:
            raise SwError(f"SolidWorks could not write a copy to read the scheme from (error code {saved[1]}).")
        res = SW.app.OpenDoc6(copy, C.swDocPART, C.swOpenDocOptions_Silent | C.swOpenDocOptions_ReadOnly, configuration, 0, 0)
        if res[0] is None:
            raise SwError(f"SolidWorks could not open a copy of {path or 'the part'} (error code {res[1]}).")
        SW.activate(doc)
        try:
            yield SW.cast(res[0], "IModelDoc2"), copy
        finally:
            SW.app.CloseDoc(copy)
            SW.activate(doc)


def _not_in(doc: Any, source: Any, scheme: Any) -> list[str]:
    """The annotations of another part's scheme on faces that `doc` does not have, or has in another place or size. A face is found by
    its lasting reference, which a file has in common with its copies, and a configuration with the others."""
    import pythoncom
    from win32com.client import VARIANT

    theirs, ours = (SW.cast(d.Extension, "IModelDocExtension") for d in (source, doc))
    lost = set()
    for f in SW.cast_all(scheme.GetFeatures() or [], "IDimXpertFeature"):
        names = [a.Name for a in SW.cast_all(f.GetAppliedAnnotations() or [], "IDimXpertAnnotation")]
        for face in (f.GetFaces() or []) if names else ():
            found = ours.GetObjectByPersistReference3(VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_UI1, bytes(theirs.GetPersistReference3(face))))
            here = SW.try_cast(found[0], "IFace2") if found[0] is not None else None
            if here is None or not xpert.same_surface(SW.cast(face, "IFace2"), here):
                lost.update(names)
    return sorted(lost)


def _dimxpert_import(doc: Any, path: str | None, configuration: str | None) -> dict:
    """Takes the DimXpert scheme of another configuration, or of a copy of the part, over into the active configuration."""
    active = doc.ConfigurationManager.ActiveConfiguration.Name
    source = known_as(app().path(path, must_exist=True, suffixes=(".sldprt",))) if path else None
    if source is not None and str(source) == doc.GetPathName():
        source = None
    where = source.name if source else "the part"
    known = list((SW.app.GetConfigurationNames(str(source)) if source else doc.GetConfigurationNames()) or [])
    if configuration is None and source is not None and len(known) == 1:
        configuration = known[0]
    if configuration not in known or source is None and configuration == active:
        raise SwError(f"import_scheme needs configuration, the one whose scheme is taken into {active}, which is active: {', '.join(n for n in known if source or n != active) or 'there is no other'} of {where}.")
    part = _dimxpert_part(doc, create=False)
    if part is not None and part.GetAnnotations():
        raise SwError(f"Configuration {active} has a DimXpert scheme of its own. Delete it with action='clear' first if the other one is to take its place.")
    with _copy_of(doc, source, configuration) as (other, copy):
        scheme = _dimxpert_part(other, create=False)
        theirs = _dimxpert_annotations(other, scheme) if scheme is not None else []
        if not theirs:
            raise SwError(f"Configuration {configuration} of {where} has no DimXpert scheme.")
        if lost := _not_in(doc, other, scheme):
            raise SwError(f"{', '.join(lost)}: configuration {active} does not have the faces these are on, or has them elsewhere or in another size. A scheme is taken over whole, onto "
                          "the same faces in a configuration or a file that is a copy of this one. Put the datums and tolerances on with action='add' instead.")
        if twice := sorted({r["label"] for r in theirs if "label" in r} & _datum_letters(doc)):
            raise SwError(f"Datum {', '.join(twice)} of that scheme is on this model already, beside a scheme (add_datum), and a frame that refers to it would mean two features. Delete that symbol in SolidWorks first.")
        _dimxpert_part(doc).ImportScheme(copy, configuration)
    doc.ForceRebuild3(False)
    anns = _dimxpert_annotations(doc, _dimxpert_part(doc))
    kinds = [sorted(a["kind"] for a in rows) for rows in (anns, theirs)]
    if kinds[0] != kinds[1]:
        _dimxpert_part(doc).DeleteAllTolerances()
        raise SwError(f"SolidWorks took over {len(anns)} of the {len(theirs)} annotations; they were deleted again.")
    out: dict[str, Any] = {"from": f"{where}, configuration {configuration}", "into": active, "annotations": anns}
    says = lambda row: {k: v for k, v in row.items() if k != "name"}  # a name has a number of its own in each scheme
    if other := [r["name"] for r in anns if says(r) not in map(says, theirs)]:
        had = [f"{r['name']} {r['plus']:+g}/{r['minus']:+g}" for r in theirs if "plus" in r and says(r) not in map(says, anns)]
        out["warning"] = (f"{', '.join(other)} came out with other values than in {where}, which has {', '.join(had) or 'others'}. A general tolerance goes by the class in the options of each document; "
                          "action='set_tolerance' gives a size limits of its own.")
    return out


# the parameters of dimxpert that each action goes by
_DIMXPERT_TAKES = {"auto": ("datums", "tolerance", "part_type", "pattern", "values", "general"), "add": ("add", "general"), "remove": ("remove",), "import_scheme": ("path", "configuration"),
                   "list": (), "clear": (), "set_tolerance": ("tolerances",), "export_list": ("path", "overwrite")}


def _check_dimxpert(action: str, given: dict[str, Any]) -> None:
    """Refuse what this action would ignore, above all things to add where the action is left out: that is 'auto', which replaces the scheme."""
    usual = {"tolerance": "geometric", "part_type": "prismatic", "pattern": "linear"}
    if wrong := next((n for n, v in given.items() if v and v != usual.get(n) and n not in _DIMXPERT_TAKES[action]), None):
        home = " or ".join(f"action='{a}'" for a, takes in _DIMXPERT_TAKES.items() if wrong in takes)
        raise SwError(f"{wrong} goes with {home}, not with '{action}'{', which is the default and replaces the whole scheme' if action == 'auto' else ''}. Nothing was changed.")


@tool(WRITES, changes=lambda a: a["action"] != "list")
def dimxpert(
    action: Annotated[Literal["auto", "add", "remove", "import_scheme", "list", "clear", "set_tolerance", "export_list"], Field(description=(
        "auto: apply an automatic dimension scheme; add: put single datums, sizes, locations, angles and geometric tolerances on faces, as a scheme "
        "of their own or beside what is there; remove: take single ones off again, for which undo is not to be relied on; import_scheme: take over the scheme of another configuration or of a "
        "file that is a copy of the part, into the active configuration; list: report the scheme; clear: delete it, which undo does not take back; set_tolerance: change the "
        "tolerances of single annotations by name; export_list: write the scheme as a table for inspection (first article, AS9102 "
        "Form 3): number, feature, type, datums, nominal, limits, and empty columns for the result and the gauge."))] = "auto",
    datums: Annotated[list[str] | None, Field(description="auto: primary, secondary and tertiary datum faces ('face@x,y,z', planar or cylindrical); at least the primary.")] = None,
    tolerance: Annotated[Literal["geometric", "plus_minus"], Field(description="Geometric: datums with flatness, perpendicularity and position tolerances. plus_minus: size and location dimensions.")] = "geometric",
    part_type: Annotated[Literal["prismatic", "turned"], Field(description="Prismatic (machined block) or turned (lathe part).")] = "prismatic",
    pattern: Annotated[Literal["linear", "polar"], Field(description="How hole patterns are located.")] = "linear",
    tolerances: Annotated[dict[str, dict[str, float]] | None, Field(description=(
        "set_tolerance: {annotation name from list: {plus: mm, minus: mm}} for sizes and locations (degrees for angles; minus as a positive number; "
        "equal values give a symmetric tolerance; {upper, lower} with their sign when both limits are on one side of the size; of a pattern "
        "for the distance to it and the spacing in it alike), {tolerance: mm} for geometric tolerances (and lower: mm for the second segment of a "
        "composite frame), e.g. {'Diameter1@Hole Pattern1(6.6)': {'plus': 0.05, 'minus': 0}, 'Position1@Hole Pattern1': {'tolerance': 0.1}}."))] = None,
    values: Annotated[dict[str, float] | None, Field(description=(
        "auto, geometric: the tolerances of the new scheme in mm, e.g. {'form': 0.03, 'second_plane': 0.05, 'third_plane': 0.07, 'position': 0.1}: "
        "form (flatness or cylindricity of the primary datum), second_plane and third_plane, second_size and third_size (orientation of a "
        "secondary or tertiary datum that is a plane, or a hole or boss), position, profile, runout. They stay in the document's DimXpert "
        "options; what is left out keeps the value there."))] = None,
    general: Annotated[Literal["fine", "medium", "coarse", "very_coarse"] | None, Field(description=(
        "auto, add: sizes, places and angles that get no limits here take the general tolerances of ISO 2768-1 in this class (f, m, c, v), which go by the size. It is one class for "
        "the part, which stays in the document's DimXpert options: those that have a general tolerance already change with it. Without it they take the limits in these options."))] = None,
    add: Annotated[list[dict[str, Any]] | None, Field(description=(
        "add: what to put on, all or nothing: {kind: 'datum', face, label}; {kind: 'size', face, plus, minus} for a hole or boss (one that has equals beside it stands for the pattern "
        "of them, as a datum too; alone: true, for a plain hole, is for itself, e.g. two dowel holes as datums B and C), fillet, chamfer or slot, with sizes: {'Diameter': {plus, minus}, 'Depth': {...}} where there are several; {kind: 'location', from, to, along, plus, minus} "
        "between planes, holes and bosses, along 'x', 'y' or 'z' from hole to hole (straight without it), from plane to plane also a thickness or width; {kind: 'angle', from, to, plus, minus} "
        "between two planes; location and angle take basic: true instead of limits; {kind: 'position', 'cylindricity' or 'circular_runout' (holes, bosses; a runout to a datum hole or boss), "
        "'flatness', 'parallelism', 'angularity' or 'profile_surface' (planes) or 'perpendicularity' (both), face, tolerance, datums, diameter_zone, material_condition, composite} "
        "as in add_geometric_tolerance, for what the size of the hole is for, the pattern or itself; a material_condition, and one on a datum ('B(M)'), needs the size of that hole or boss in the scheme. Limits that are left out come from general, or else from the DimXpert options of the document."))] = None,
    remove: Annotated[list[str] | None, Field(description="remove: annotation names from list.")] = None,
    path: Annotated[str | None, Field(description="export_list: the file to write, .xlsx or .csv, e.g. 'brk-1001-characteristics.xlsx'. import_scheme: the part file to take the scheme from; left out, it is this part.")] = None,
    configuration: Annotated[str | None, Field(description="import_scheme: the configuration whose scheme is taken over.")] = None,
    overwrite: Annotated[bool, Field(description="export_list: replace a file of that name; results that somebody wrote into it are lost.")] = False,
) -> dict:
    """DimXpert model-based definition: recognises manufacturing features (planes, holes, patterns) and applies a
    complete datum, size and geometric tolerance scheme to the 3D model for MBD and inspection (ASME Y14.41 style),
    or with action='add' the single datums, dimensions and frames you name. Faces turn green when fully toleranced.
    'auto' replaces any existing DimXpert scheme. Tolerance values come from the DimXpert options of the document
    (default ASME inch), so review them against the drawing's general tolerances: give the geometric ones as values and the
    class of the general ones as general, and adjust any of them one by one with action='set_tolerance'."""
    _check_dimxpert(action, {"datums": datums, "tolerance": tolerance, "part_type": part_type, "pattern": pattern, "values": values, "general": general, "add": add, "remove": remove,
                             "tolerances": tolerances, "path": path, "configuration": configuration, "overwrite": overwrite})
    doc = SW.active("part")
    if action == "clear":
        if (part := _dimxpert_part(doc, create=False)) is not None:
            part.DeleteAllTolerances()
        return {"annotations": []}
    if action == "list":
        part = _dimxpert_part(doc, create=False)
        return {"features": part.GetFeatureCount(), "annotations": _dimxpert_annotations(doc, part)} if part is not None else {"features": 0, "annotations": []}
    if action == "add":
        with _scheme_options(doc, _scheme_settings({}, general)):
            return _dimxpert_add(doc, add or [])
    if action == "remove":
        return _dimxpert_remove(doc, remove or [])
    if action == "import_scheme":
        return _dimxpert_import(doc, path, configuration)
    if action == "set_tolerance":
        return _dimxpert_set_tolerances(doc, tolerances or {})
    if action == "export_list":
        if not path:
            raise SwError("export_list needs path, e.g. 'brk-1001-characteristics.xlsx'.")
        target = app().path(path, suffixes=(".xlsx", ".csv"), overwrite=overwrite)
        part = _dimxpert_part(doc, create=False)
        if part is None:
            raise SwError("The part has no DimXpert scheme to list; dimxpert(action='auto', datums=[...]) applies one.")
        return pmi.write_list(doc, part, _dimxpert_annotations(doc, part), target, export_marking(doc, target.suffix)[0])
    if not datums or len(datums) > 3:
        raise SwError("An automatic scheme needs 1 to 3 datum faces, primary first.")
    given = _scheme_settings(_scheme_values(values, tolerance), general)
    refs = [g.resolve(doc, r) for r in datums]
    for name, r in zip(datums, refs):
        surface = SW.cast(r.obj.GetSurface(), "ISurface") if r.kind == "face" else None
        if surface is None or not (surface.IsPlane() or surface.IsCylinder()):
            raise SwError(f"{name} is not a planar or cylindrical face, which a datum of a scheme has to be. Nothing was changed.")
    earlier = (part := _dimxpert_part(doc, create=False)) is not None and bool(part.GetAnnotations())
    with _scheme_options(doc, given):  # before anything is deleted, so that a value SolidWorks refuses costs no scheme
        _dimxpert_part(doc).DeleteAllTolerances()
        part = _dimxpert_part(doc)
        opt = SW.cast(part.GetAutoDimSchemeOption(), "IDimXpertAutoDimSchemeOption")
        dc = SW.C  # the scheme enums are registered with the other SolidWorks constants once the library is loaded
        opt.PartType = dc.swDimXpertAutoDimSchemePartType_Prismatic if part_type == "prismatic" else dc.swDimXpertAutoDimSchemePartType_Turned
        opt.ToleranceType = dc.swDimXpertAutoDimSchemeToleranceType_Geometric if tolerance == "geometric" else dc.swDimXpertAutoDimSchemeToleranceType_PlusMinus
        opt.PatternType = dc.swDimXpertAutoDimSchemePatternType_Linear if pattern == "linear" else dc.swDimXpertAutoDimSchemePatternType_Polar
        opt.ScopeAllFeature = True
        doc.ClearSelection2(True)
        for i, r in enumerate(refs):  # the datums are taken from selection marks 1, 2 and 3
            r.select(doc, mark=i + 1)
        part.AutoDimensionScheme(opt)  # returns False even when the scheme is applied; judge by the annotations
        doc.ClearSelection2(True)
        own = _take_general(doc) if general else []
        part = _dimxpert_part(doc)
        anns = _dimxpert_annotations(doc, part)
        if not anns:
            raise SwError("DimXpert applied no annotations. Pick planar or cylindrical datum faces of the part's main features." + (
                " The scheme the part had before is gone, with the tolerances changed in it; to have it back, close the part without "
                "saving and open the file again, if it was saved with the scheme." if earlier else ""))
    out = {"features": part.GetFeatureCount(), "annotations": anns}
    if own:
        out["note"] = f"{', '.join(own)} did not take the general tolerance and has limits of its own; action='set_tolerance' changes them where a dimension shows them."
    if tolerance == "geometric":
        ext = SW.cast(doc.Extension, "IModelDocExtension")
        out["values_mm"] = {name: round(to_mm(ext.GetUserPreferenceDouble(_scheme_option(name), dc.swDetailingNoOptionSpecified)), 4) for name in _SCHEME_VALUES}
    return out


_ANN_KINDS = {"swDatumTag": "datum", "swGTol": "feature_control_frame", "swSFSymbol": "surface_finish", "swNote": "note",
              "swDisplayDimension": "dimension", "swDatumTargetSym": "datum_target", "swCThread": "cosmetic_thread"}
_VIEW_DIRS = {"front": "swFrontView", "back": "swBackView", "left": "swLeftView", "right": "swRightView", "top": "swTopView", "bottom": "swBottomView"}


def _annotation_row(a: Any) -> dict:
    a = SW.cast(a, "IAnnotation")
    t = a.GetType()
    kind = next((v for k, v in _ANN_KINDS.items() if getattr(SW.C, k, None) == t), "other")
    row: dict[str, Any] = {"name": a.GetName(), "kind": kind}
    try:
        if kind == "datum":
            row["text"] = SW.cast(a.GetSpecificAnnotation(), "IDatumTag").GetLabel()
        elif kind == "feature_control_frame":
            gt = SW.cast(a.GetSpecificAnnotation(), "IGtol")
            vals = [str(x) for x in gt.GetFrameValues(1) if x]
            if vals and hasattr(gt, "GetFormat") and gt.GetFormat() == SW.C.GTOL_SW2022:  # the values leave the zone out
                if zone := _OUTSIDE.search(SW.cast(gt.GetFrame(1), "IGtolFrame").GetSymbolXml() or ""):
                    vals[0] = f"{vals[0]}(U){zone.group(1)}"
            row["text"] = "|".join(vals)
    except Exception:
        pass
    return row


@tool(WRITES, changes=lambda a: a["action"] != "list")
def annotation_views(
    action: Annotated[Literal["list", "create", "rename"], Field(description="list the model's annotation views and what each holds; create one and move annotations into it; rename one.")] = "list",
    direction: Annotated[Literal["front", "back", "left", "right", "top", "bottom"] | None, Field(description="create: the direction the view looks from.")] = None,
    annotations: Annotated[list[str] | None, Field(description="create: annotation names to move into the new view (from list, e.g. 'DetailItem2').")] = None,
    name: Annotated[str | None, Field(description="create, rename: the view's name in the feature tree, e.g. 'INSPECTION HOLES'; without it SolidWorks names a new one itself.")] = None,
    view: Annotated[str | int | None, Field(description="rename: the view, by its name or index from list, e.g. '*Top'.")] = None,
) -> dict:
    """3D annotation views for model-based definition: group the model's datums, feature control frames and
    notes into named views that each face one direction, so the annotations read flat to the viewer and carry into
    3D PDF and STEP AP242 presentation."""
    doc = SW.active()
    if doc_kind(doc) == "drawing":
        raise SwError("Annotation views belong to parts and assemblies.")
    ext = doc.Extension

    def found() -> list[Any]:
        return [SW.cast(v, "IAnnotationView") for v in ext.AnnotationViews or []]

    def views() -> list[dict]:
        there = found()
        try:
            names: list[Any] = vtable.names(there, doc.FirstFeature())
        except SwError:
            names = [None] * len(there)
        return [{"index": i, "name": n, "unassigned": bool(v.UnassignedView), "annotations": [_annotation_row(a) for a in (v.Annotations or [])]}
                for i, (v, n) in enumerate(zip(there, names))]

    if action == "list":
        return {"views": views()}
    if name is not None:
        name = _free_view_name(doc, name, vtable.names(found(), doc.FirstFeature()))
    if action == "rename":
        if view is None or name is None:
            raise SwError("rename needs view= (its name or index from list) and name=.")
        there = found()
        names = vtable.names(there, doc.FirstFeature())
        i = _which_view(names, view)
        if there[i].UnassignedView:
            raise SwError(f"'{names[i]}' is where SolidWorks keeps annotations that are in no view; it keeps its name.")
        vtable.rename(there[i], name, doc.FirstFeature())
        return {"renamed": names[i], "name": name, "views": views()}
    if not direction:
        raise SwError("create needs direction= (front, back, left, right, top or bottom).")
    by_name = {}
    a = doc.GetFirstAnnotation2()
    while a is not None:
        a = SW.cast(a, "IAnnotation")
        by_name[a.GetName()] = a
        a = a.GetNext3()
    missing = [n for n in annotations or [] if n not in by_name]
    if missing:
        raise SwError(f"No annotation named {', '.join(missing)}. Annotations: {sorted(by_name)}")
    from .tools_features import _dispatch_array

    def held_by(view: Any) -> list[str]:
        return sorted(SW.cast(x, "IAnnotation").GetName() for x in view.Annotations or [])

    wanted = sorted(set(annotations or []))
    were = [(w, held_by(w)) for w in SW.cast_all(ext.AnnotationViews or [], "IAnnotationView")]
    v = ext.InsertAnnotationView(getattr(SW.C, _VIEW_DIRS[direction]), None, False, None, 0)
    if v is None:
        raise SwError("SolidWorks could not create the annotation view.")
    v = SW.cast(v, "IAnnotationView")
    try:
        moved = not wanted or v.MoveAnnotations(_dispatch_array([by_name[n] for n in wanted]))
        doc.GraphicsRedraw2()
        held = held_by(v)
        if not moved or held != wanted:
            stayed = ", ".join(n for n in wanted if n not in held) or "the annotations"
            raise SwError(f"SolidWorks did not move {stayed} into the view from the {direction}: they must face that direction.")
    except Exception as e:
        for w, held in were:  # first the annotations, which would go with the view
            if back := [by_name[n] for n in held if n in wanted]:
                w.MoveAnnotations(_dispatch_array(back))
        _delete(doc, v)
        if len(ext.AnnotationViews or []) > len(were):
            raise SwError(f"{e} The new annotation view could not be deleted and is still on the model.") from e
        raise
    out: dict[str, Any] = {"direction": direction, "annotations": held}
    if name is not None:
        try:
            vtable.rename(v, name, doc.FirstFeature())
            out["name"] = name
        except SwError as e:
            out["warning"] = f"The view was made but not named: {e}"
    return {**out, "views": views()}


def _free_view_name(doc: Any, name: str, views: list[str]) -> str:
    """A name for an annotation view that nothing else in the feature tree has; SolidWorks would give it twice."""
    name = name.strip()
    if not name or not name.isprintable() or any(c in name for c in "@/"):
        raise SwError("name is a text for the feature tree without @ and /, e.g. 'INSPECTION HOLES'.")
    taken = {n.lower() for n in views}
    f = doc.FirstFeature()
    while f is not None:
        f = SW.cast(f, "IFeature")
        taken.add(f.Name.lower())
        f = f.GetNextFeature()
    if name.lower() in taken:
        raise SwError(f"'{name}' is the name of a view or feature in this model already; choose another one.")
    return name


def _which_view(names: list[str], view: str | int) -> int:
    """The index of the annotation view with a name, or with that index where no view has it for a name."""
    at = [i for i, n in enumerate(names) if n == str(view)]
    if len(at) > 1:
        raise SwError(f"{len(at)} annotation views are called '{view}'; give the index instead: {' or '.join(map(str, at))}.")
    if at:
        return at[0]
    if str(view).isdigit() and int(view) < len(names):
        return int(view)
    raise SwError(f"No annotation view '{view}'. Views: {', '.join(names)}.")


@tool(WRITES)
def add_note(
    text: Annotated[str, Field(description="Note text. Use for general notes, e.g. 'UNLESS OTHERWISE SPECIFIED: BREAK SHARP EDGES 0.2-0.5'. Leave out for a flag.")] = "",
    position: Annotated[list[float] | None, Field(description="Drawing: [x, y] in mm from the sheet's lower-left corner; a note with a leader finds a free place by itself. Part: [x, y, z] model mm.")] = None,
    view: Annotated[str | None, Field(description="With attach: the drawing view that shows it (e.g. 'Drawing View1').")] = None,
    attach: Annotated[str | None, Field(description="Drawing: edge or face seen in view that a leader from the note points at ('edge@x,y,z', 'face@x,y,z' in model mm).")] = None,
    flag: Annotated[int | None, Field(ge=1, description="Drawing: a flag note, this number in a triangle, which says that the general note of that number applies here.")] = None,
) -> dict:
    """Note on the active drawing sheet or model: free text (general notes), or on a drawing one with a leader to an edge or
    face, e.g. text='MASK DURING ANODIZE', view='Drawing View1', attach='edge@0,25,10', or a flag that points at it."""
    if bool(text.strip()) == (flag is not None):
        raise SwError("Give text, or flag with the number of a general note; a flag shows its number alone.")
    if bool(view) != bool(attach):
        raise SwError("view and attach go together: the drawing view, and the edge or face seen in it that the leader points at.")
    doc = SW.active()
    if attach or flag is not None:
        if doc_kind(doc) != "drawing":
            raise SwError("Leaders and flags are for notes on a drawing; make its document the active one.")
        return _pointing_note(doc, SW.drawing(doc), text, position, view, attach, flag)
    if doc_kind(doc) == "drawing":
        _to_the_sheet(SW.drawing(doc))  # with a view active the note would belong to it, and move and go with it
    doc.ClearSelection2(True)
    note = doc.InsertNote(text)
    if note is None:
        raise SwError("SolidWorks could not insert the note.")
    note = SW.cast(note, "INote")
    if position:
        ann = SW.cast(note.GetAnnotation(), "IAnnotation")
        p = [mm(c) for c in position] + [0.0] * (3 - len(position))
        ann.SetPosition2(p[0], p[1], p[2])
    return {"note": text[:80]}


@contextlib.contextmanager
def _pointed_at(doc: Any, drw: Any, view: Any, ref: str) -> Iterator[Any]:
    """An edge or face selected in a view, which is active meanwhile: an annotation inserted then gets its leader to it and
    belongs to the view, so that it moves and is deleted with it."""
    with _as_shown(view) as model:
        ent = g.resolve(model, ref)
        if ent.kind not in ("edge", "face"):
            raise SwError(f"{ref} is not an edge or a face.")
        if not drw.ActivateView(view.Name):
            raise SwError(f"Could not activate {view.Name}.")
        try:
            if not _select_at(doc, view, model, ent, ref):
                raise SwError(f"{ref} is not visible in {view.Name}.")
            yield ent
        finally:
            doc.ClearSelection2(True)
            _to_the_sheet(drw)


def _select_at(doc: Any, view: Any, model: Any, ent: Any, ref: str) -> bool:
    """Select an edge or a face in a view at the point that ref gives, or in its middle. Without a point SolidWorks leads an
    arrow to the start of an edge, which for a face is one of its corners."""
    if not view.SelectEntity(ent.obj, False):
        return False
    if m := g._AT_RE.match(ref.strip()):
        at = [float(m.group(i)) for i in (3, 4, 5)]
    else:
        xf = g.placement(model, g.component_of(ref))
        at = g.face_info(ent.obj, 0, xf)["point"] if ent.kind == "face" else g.edge_info(ent.obj, 0, xf)["mid"]
    data = SW.cast(SW.cast(doc.SelectionManager, "ISelectionMgr").CreateSelectData(), "ISelectData")
    data.View = view
    data.X, data.Y = _to_sheet(view, at)
    doc.ClearSelection2(True)
    return SW.cast(ent.obj, "IEntity").Select4(False, data) or view.SelectEntity(ent.obj, False)


def _stand_beside(drw: Any, ann: Any) -> str | None:
    """Stand a new text with a leader in the columns beside its view (see _label_columns), or else in the nearest free place.
    Returns a warning when there is no room, or when it draws nothing to measure it by."""
    standing = _standing(drw)
    new = next((s for s in standing if SW.app.IsSame(s.annotation, ann) == 1), None)
    if new is None or not new.drawn.boxes:
        return "SolidWorks gives nothing to measure it by, so it stands where SolidWorks put it; look at the sheet, and give position=[x, y] if it is in the way."
    area, sheet = _drawing_area(drw), [_outline(v) for v in _sheet_views(drw)] + _fixed_boxes(drw)
    new.points_at = _pointed_place(ann) or new.drawn.place()
    if _label_columns([new], standing, area, sheet):
        return None
    b = new.drawn.text()
    spot = _free_box(area, b[2] - b[0], b[3] - b[1], sheet + [s.keep_clear() for s in standing if s is not new], (b[0], b[3]))
    if spot is None:
        return "There is no free place on the sheet for it; give position=[x, y]."
    new.shift(spot[0] - b[0], spot[1] - b[3])
    return None


def _pointing_note(doc: Any, drw: Any, text: str, position: list[float] | None, view: str | None, attach: str | None, flag: int | None) -> dict:
    """A note with a leader to an edge or a face of a view, or a flag (with or without one)."""
    from .tools_check import note_box

    C = SW.C
    if position is not None and len(position) != 2:
        raise SwError("position is [x, y] in sheet mm.")
    if attach is None and position is None:
        raise SwError("Give the flag a position, or view and attach for what it points at.")
    numbers = {m.group(1) for t in _general_notes(drw) for m in re.finditer(r"(?m)^\s*(\d+)\s*[.):]?\s", t)} if flag is not None else set()
    v = _view(drw, view) if view else None
    if v is None:
        _to_the_sheet(drw)
        doc.ClearSelection2(True)
        note = doc.InsertNote(str(flag))
    else:
        with _pointed_at(doc, drw, v, attach) as ent:
            note = doc.InsertNote(text or str(flag))
    if note is None:
        raise SwError("SolidWorks could not insert the note.")
    note = SW.cast(note, "INote")
    ann = SW.cast(note.GetAnnotation(), "IAnnotation")

    out: dict[str, Any] = {"note": text[:80]} if flag is None else {"flag": flag}
    try:
        if flag is not None:
            note.SetBalloon(C.swBS_FlagTriangle, C.swBF_Tightest)
            if note.GetBalloonStyle() != C.swBS_FlagTriangle:
                raise SwError("SolidWorks did not put the triangle round the number.")
        if v is not None:
            if not ann.GetLeaderCount():
                ann.SetLeader3(C.swBENT, C.swLS_SMART, True, False, False, False)
            if not ann.GetLeaderCount() or _attached(ann) is None:
                raise SwError(f"SolidWorks did not give the note a leader to {attach}.")
            if ent.kind == "face":  # a leader that ends within an outline ends in a dot (ISO 128, ASME Y14.2)
                ann.SetArrowHeadStyleAtIndex(0, C.swDOT_ARROWHEAD)
            out.update(attached_to=attach, view=v.Name, leader=True)
        if position:
            ann.SetPosition2(mm(position[0]), mm(position[1]), 0)
        elif warning := _stand_beside(drw, ann):
            out["warning"] = warning
    except Exception:
        _delete(doc, ann)
        raise
    if flag is not None and str(flag) not in numbers:
        out["warning"] = (out.get("warning", "") + f" The sheet has no general note {flag} for this flag to refer to; add one that starts with '{flag}.' (add_note).").strip()
    out["box_mm"] = [round(to_mm(c), 1) for c in note_box(note, ann)]
    return out


# weld: SolidWorks' symbol in its ISO library (WELD), and in its ANSI (AWS A2.4) one (AWLD). It takes the bare name of one too,
# and gives it back, but draws the symbol only for a tag with the library, <WELD-FILL>
_WELDS = {"fillet": ("FILL", "FILL"), "square": ("BUSQ", "GSQ"), "v": ("BUSV", "GV"), "bevel": ("BUSB", "GBVL"), "v_root": ("BUSVBR", None),
          "bevel_root": ("BUSBR", None), "u": ("BUSU", "GU"), "j": ("BUSJ", "GJ"), "flare_v": (None, "GFLV"), "flare_bevel": (None, "GFLB"),
          "back": ("BACK", "NBACK"), "plug": ("PLUG", "PLUG"), "spot": ("SPOT", "SPOT"), "seam": ("SEAM", "SEAM")}
_CONTOURS = {"none": "swWeldContourNone", "flat": "swWeldContourFlat", "convex": "swWeldContourConvex", "concave": "swWeldContourConcave"}


def _weld_standard(doc: Any) -> int:
    """The standard (swDetailingStandard_e) of a drawing's weld symbols. That section of the drafting standard has a base of its
    own, which can differ from the overall standard."""
    C, ext = SW.C, SW.cast(doc.Extension, "IModelDocExtension")
    own = ext.GetUserPreferenceInteger(C.swDetailingDimensionStandard, C.swDetailingWeldSymbol)
    known = (C.swDetailingStandardANSI, C.swDetailingStandardISO, C.swDetailingStandardDIN, C.swDetailingStandardJIS, C.swDetailingStandardBS,
             C.swDetailingStandardGOST, C.swDetailingStandardGB, C.swDetailingStandardUserDefined)
    return own if own in known else ext.GetUserPreferenceInteger(C.swDetailingDimensionStandard, C.swDetailingNoOptionSpecified)


def _weld_side(iso: bool, weld: str, size: str, length: str, where: str = "") -> tuple[str, str, str]:
    """Checked texts of one side of a weld symbol: before the symbol, the symbol, after it."""
    if weld not in _WELDS:
        raise SwError(f"{where}weld must be one of {', '.join(_WELDS)}, not '{weld}'.")
    symbol = _WELDS[weld][0 if iso else 1]
    if symbol is None:
        raise SwError(f"{where}there is no {weld} weld in the {'ISO' if iso else 'ASME (AWS)'} symbols; use one of "
                      f"{', '.join(k for k, v in _WELDS.items() if v[0 if iso else 1])}.")
    size, length = size.strip(), length.strip()
    if weld == "fillet" and not size:
        raise SwError(f"{where}a fillet weld needs its size, e.g. " + ("'z5' (leg 5 mm) or 'a4' (throat 4 mm)." if iso else "'6' or '1/4' (leg)."))
    if iso and weld == "fillet" and not re.match(r"^s?\d*\.?\d*[az]\s*\d", size, re.I):
        raise SwError(f"{where}an ISO fillet weld says which size it is: 'z{size}' for the leg or 'a{size}' for the throat (ISO 2553); the two differ by a factor of 1.4.")
    if not iso and weld == "fillet" and (m := re.match(r"^(?:s\s*[\d.]+\s*)?([az])\s*(\d.*)$", size, re.I)):
        raise SwError(f"{where}'{size}' is the ISO way to give a fillet weld, and the weld symbols of this drawing follow ASME (AWS A2.4): give the leg alone"
                      + (f", '{m.group(2)}'." if m.group(1).lower() == "z" else f", which is 1.4 times the throat of {m.group(2)}."))
    return size, f"<{'WELD' if iso else 'AWLD'}-{symbol}>", length


def _other_weld(weld: str, size: str, length: str, other: dict[str, str]) -> tuple[str, str, str]:
    """Kind, size and length of the weld on the other side. What `other` does not name is as on the arrow side when the weld is of
    the same kind, for a size alone says nothing about the length; another kind has sizes of its own."""
    kind = str(other.get("weld", weld))
    same = kind == weld
    return kind, str(other.get("size", size if same else "")), str(other.get("length", length if same else ""))


@tool(WRITES)
def add_weld_symbol(
    view: Annotated[str, Field(description="Drawing view that shows the joint (e.g. 'Drawing View1').")],
    edge: Annotated[str, Field(description="Edge (or face) at the joint, seen in view, that the arrow points at ('edge@x,y,z' in model mm).")],
    weld: Annotated[Literal["fillet", "square", "v", "bevel", "v_root", "bevel_root", "u", "j", "flare_v", "flare_bevel", "back", "plug", "spot", "seam"], Field(description="Kind of weld; v_root and bevel_root (with a broad root face) are ISO only, the flare grooves ASME only.")] = "fillet",
    size: Annotated[str, Field(description="Text before the symbol. ISO fillets: 'z5' for a 5 mm leg or 'a4' for a 4 mm throat; ASME fillets: the leg, '6' or '1/4'; others: depth, e.g. '8'.")] = "",
    length: Annotated[str, Field(description="Text after the symbol for welds that do not run all along the joint. ISO: '3x50(100)', three welds of 50 mm with 100 mm between them; ASME: '50-100', length and pitch.")] = "",
    side: Annotated[Literal["arrow", "other", "both"], Field(description="Side of the joint the weld is on: the one the arrow points at, the other one, or both.")] = "arrow",
    other: Annotated[dict[str, str] | None, Field(description="side='both' when the other side differs, e.g. {'weld': 'back'} or {'size': 'z3'}. The same kind of weld takes over the size and length not named here ('' for none); another kind takes over neither.")] = None,
    contour: Annotated[Literal["none", "flat", "convex", "concave"], Field(description="Finished surface of the weld.")] = "none",
    all_around: Annotated[bool, Field(description="Weld all round the joint (circle at the bend of the arrow).")] = False,
    field: Annotated[bool, Field(description="Weld made on site (flag).")] = False,
    process: Annotated[str | None, Field(description="Text at the tail, e.g. '141' (TIG, ISO 4063) or 'GTAW'.")] = None,
    position: Annotated[list[float] | None, Field(description="Symbol position [x, y] in sheet mm; default is free space beside the view.")] = None,
) -> dict:
    """Weld symbol with its arrow on an edge in a drawing view, in the standard the drawing sets for weld symbols: ISO 2553, or
    ASME (AWS A2.4). Example: view='Drawing View1', edge='edge@0,40,0', size='z5', all_around=True, process='141'."""
    doc = SW.active("drawing")
    drw = SW.drawing(doc)
    C = SW.C
    standard = _weld_standard(doc)
    if standard not in (C.swDetailingStandardISO, C.swDetailingStandardANSI):  # the others have symbols and sides of their own
        raise SwError(f"Weld symbols are known here for ISO and ANSI (ASME), and those of this drawing follow {const_name('swDetailingStandard', standard)}. Their standard is set in SolidWorks: "
                      "Document Properties > Annotations > Weld Symbols > Base weld symbol standard; document_settings(drafting_standard='iso' or 'asme') sets that of the whole drawing.")
    iso = standard == C.swDetailingStandardISO
    if position is not None and len(position) != 2:
        raise SwError("position is [x, y] in sheet mm.")
    if other and side != "both":
        raise SwError("other describes the weld on the other side; give side='both' with it.")
    if unknown := sorted(set(other or {}) - {"weld", "size", "length"}):
        raise SwError(f"other takes weld, size and length, not {', '.join(unknown)}.")
    near = _weld_side(iso, weld, size, length)
    far = _weld_side(iso, *_other_weld(weld, size, length, other), where="other: ") if other else near
    v = _view(drw, view)
    with _pointed_at(doc, drw, v, edge):
        made = doc.InsertWeldSymbol3()
    if made is None:
        raise SwError(f"SolidWorks could not put a weld symbol on {edge} in {view}.")
    ws = SW.cast(made, "IWeldSymbol")
    ann = SW.cast(ws.GetAnnotation(), "IAnnotation")
    # the arrow side stands above the line in ISO, where a dashed line below it carries the other side, and below it in ASME
    texts = {iso: near if side != "other" else None, not iso: far if side != "arrow" else None}
    try:
        for above, given in texts.items():
            if given and not ws.SetText(above, *given, "", getattr(C, _CONTOURS[contour])):
                raise SwError(f"SolidWorks did not take the weld {' '.join(t for t in given if t)}.")
        dashed = C.swWeldSymmetric if side == "both" and near == far else C.swWeldDashedLineOnBottom
        if iso:
            ws.SetSymmetric(dashed)
        ws.SetPeripheral(all_around)
        ws.SetFieldWeld(C.swFieldWeldUp if field else C.swFieldWeldNone)
        if process:
            ws.SetProcess(True, process, False)
        shown = {above: tuple((ws.GetText(getattr(C, n + ("Above" if above else "Below"))) or "") for n in ("swWeldLeftText", "swWeldSymbolText", "swWeldRightText"))
                 for above in (True, False)}
        wrong = [f"{shown[above]} for {given}" for above, given in texts.items() if shown[above] != (given or ("", "", ""))]
        if bool(ws.GetPeripheral()) is not all_around or ws.GetFieldWeld() != (C.swFieldWeldUp if field else C.swFieldWeldNone) or process and ws.GetText(C.swWeldProcessText) != process:
            wrong.append("the circle, the flag or the process")
        if iso and ws.GetSymmetric() != dashed:  # it says which text is the arrow side's
            wrong.append("the dashed line")
        data = SW.cast(ann.GetDisplayData(), "IDisplayData")
        drawn = [data.GetTextAtIndex(i) for i in range(data.GetTextCount())]
        wrong += [f"{given[1]} is not drawn" for given in texts.values() if given and given[1] not in drawn]
        if wrong:
            raise SwError(f"The weld symbol did not come out as given: {'; '.join(wrong)}.")
        if not ann.GetLeaderCount() or _attached(ann) is None:
            raise SwError(f"SolidWorks did not lead the arrow to {edge}.")
        warning = None
        if position:
            ann.SetPosition2(mm(position[0]), mm(position[1]), 0)
        else:
            warning = _stand_beside(drw, ann)
    except Exception:
        _delete(doc, ann)
        raise
    out: dict[str, Any] = {"weld_symbol": ann.GetName(), "view": v.Name, "standard": "ISO" if iso else "ASME",
                           **{k: " ".join(t for t in (given[0], weld_name, given[2]) if t) for k, given, weld_name in
                              (("arrow_side", texts[iso], weld), ("other_side", texts[not iso], (other or {}).get("weld", weld))) if given},
                           "position_mm": [round(to_mm(c), 1) for c in list(ann.GetPosition())[:2]]}
    return {**out, "warning": warning} if warning else out


def _general_notes(drw: Any) -> list[str]:
    """Texts of the notes of the sheet itself, without those of its format."""
    notes = SW.cast_all(SW.cast(drw.GetFirstView(), "IView").GetNotes() or [], "INote")
    return [n.GetText() or "" for n in notes if SW.cast(n.GetAnnotation(), "IAnnotation").OwnerType != SW.C.swAnnotationOwner_DrawingTemplate]


# ------------------------------------------------------------------------------------------ drawings


# swStandardViews_e order (1-9). SolidWorks translates these names with its language ('*Isometric' is '*等角投影' in
# Japanese) and only knows a view by the translated name, so the English names never reach the API as they are.
_STANDARD_VIEWS = ("*Front", "*Back", "*Left", "*Right", "*Top", "*Bottom", "*Isometric", "*Trimetric", "*Dimetric")
_ENGLISH_VIEW: dict[str, str] = {}  # translated standard view name -> English, learned from the models seen


def _local_view_names(names: list[str]) -> tuple[str, ...]:
    """The standard views' names as this SolidWorks spells them, in _STANDARD_VIEWS order, from a model's
    GetModelViewNames: '*Normal To', then the nine standard views, then the model's own named views."""
    if "*Front" in names or len(names) < 10:
        return _STANDARD_VIEWS
    local = tuple(names[1:10])
    _ENGLISH_VIEW.update(zip(local, _STANDARD_VIEWS))
    return local


def _model_view_names(model: Any) -> tuple[str, ...]:
    try:
        return _local_view_names([str(n) for n in (SW.cast(model, "IModelDoc2").GetModelViewNames() or [])])
    except Exception:
        return _STANDARD_VIEWS


def _local_view_name(model_path: Path, english: str) -> str:
    """The name to ask SolidWorks for to get a standard view of a loaded model, e.g. '*Isometric'."""
    return _model_view_names(SW.app.GetOpenDocumentByName(str(model_path)))[_STANDARD_VIEWS.index(english)]


# what points right and up on the sheet in each of the six views square to the model
_SIDES = {"*Front": ((1, 0, 0), (0, 1, 0)), "*Back": ((-1, 0, 0), (0, 1, 0)), "*Left": ((0, 0, 1), (0, 1, 0)), "*Right": ((0, 0, -1), (0, 1, 0)),
          "*Top": ((1, 0, 0), (0, 0, -1)), "*Bottom": ((1, 0, 0), (0, 0, 1))}


def _orientation(view: Any) -> str:
    """A drawing view's orientation with standard views under their English names, whatever SolidWorks' language. A projected
    view has no name of its own; it gets the one of the side it shows."""
    name = view.GetOrientationName() or ""
    if not name and view.Type == SW.C.swDrawingProjectedView:
        m = list(SW.cast(view.ModelToViewTransform, "IMathTransform").ArrayData)
        name = next((k for k, axes in _SIDES.items() if all(abs(m[3 * i + j] - axis[i]) < 1e-6 for j, axis in enumerate(axes) for i in range(3))), "")
    if name and name not in _STANDARD_VIEWS and name not in _ENGLISH_VIEW:
        try:
            if (model := view.ReferencedDocument) is not None:
                _model_view_names(model)
        except Exception:
            pass
    return _ENGLISH_VIEW.get(name, name)


def _sheet_views(drw: Any) -> list[Any]:
    """IView for every view on the active sheet, in SolidWorks' order."""
    out = []
    v = drw.GetFirstView()  # the sheet itself
    v = SW.cast(v, "IView").GetNextView() if v is not None else None
    while v is not None:
        out.append(SW.cast(v, "IView"))
        v = out[-1].GetNextView()
    return out


def _views(drw: Any) -> list[dict]:
    out = []
    for v in _sheet_views(drw):
        o = list(v.GetOutline() or [0, 0, 0, 0])
        row = {"name": v.Name, "orientation": _orientation(v) or None, "scale": round(v.ScaleDecimal, 6),
               "outline_mm": [round(to_mm(c), 2) for c in o[:4]]}
        out.append(row)
    return out


def _picture_of(view: Any, views: list[Any]) -> str:
    """Name of the view whose picture a view is a part of. An alternate position is a view of its own to SolidWorks, but drawn over
    the one it was made for: the one of the same model and scale whose origin lies in the same place. Any other view is its own."""
    alternate = SW.C.swDrawingAlternatePositionView
    if view.Type != alternate:
        return view.Name
    others = [v for v in views if v.Type != alternate]

    def place(v: Any) -> list[float]:
        return list(SW.cast(v.ModelToViewTransform, "IMathTransform").ArrayData)[9:11]

    for v in others:
        if v.GetReferencedModelName() == view.GetReferencedModelName() and abs(v.ScaleDecimal - view.ScaleDecimal) < 1e-9 and math.dist(place(v), place(view)) < 1e-4:
            return v.Name
    base = SW.cast(view.GetBaseView(), "IView")
    return base.Name if base is not None and base.Name in [v.Name for v in others] else view.Name


def _picture(drw: Any, name: str) -> set[str]:
    """Names of the views that make one picture with a view: itself and its alternate positions, or the view it is one of."""
    views = _sheet_views(drw)
    pictures = {v.Name: _picture_of(v, views) for v in views}
    return {n for n, p in pictures.items() if p == pictures.get(name)} | {name}


_VIEW_TYPES = {"swDrawingSectionView": "section", "swDrawingDetailView": "detail", "swDrawingProjectedView": "projected",
               "swDrawingAuxiliaryView": "auxiliary", "swDrawingStandardView": "standard", "swDrawingNamedView": "model",
               "swDrawingRelativeView": "relative", "swDrawingDetachedView": "detached", "swDrawingAlternatePositionView": "alternate_position"}
# display name: (SolidWorks' mode, with edges when shaded)
_DISPLAYS = {"wireframe": ("swWIREFRAME", False), "hidden_visible": ("swHIDDEN_GREYED", False), "hidden_removed": ("swHIDDEN", False),
             "shaded": ("swSHADED", False), "shaded_edges": ("swSHADED", True)}
_TANGENTS = {"visible": "swTangentEdgesVisible", "phantom": "swTangentEdgesVisibleAndFonted", "hidden": "swTangentEdgesHidden"}


def _parent(view: Any) -> Any:
    """The view a view was made from, or None. SolidWorks still names one that has been deleted."""
    base = SW.cast(view.GetBaseView(), "IView")
    if base is None:
        return None
    sheet = SW.cast(view.Sheet, "ISheet")
    return base if base.Name in [SW.cast(v, "IView").Name for v in sheet.GetViews() or []] else None


def _display(view: Any) -> str | None:
    mode, edges = view.GetDisplayMode2(), bool(view.GetDisplayEdgesInShadedMode())
    return next((k for k, (name, e) in _DISPLAYS.items() if getattr(SW.C, name) == mode and (e == edges or not k.startswith("shaded"))), None)


def _view_facts(view: Any) -> dict:
    """What a view is and shows, besides its name, orientation, scale and place."""
    C, parent = SW.C, _parent(view)
    row: dict[str, Any] = {"type": next((k for n, k in _VIEW_TYPES.items() if getattr(C, n) == view.Type), "other"),
                           "parent": parent.Name if parent is not None else None}
    if parent is not None:
        row["aligned"] = bool(view.GetAlignment() & C.swViewAligned)
    row.update(model=Path(view.GetReferencedModelName() or "").name or None, configuration=view.ReferencedConfiguration or None, display=_display(view),
               tangent_edges=next((k for k, n in _TANGENTS.items() if getattr(C, n) == view.GetDisplayTangentEdges2()), None))
    row.update({k: True for k, yes in (("exploded", view.IsExploded()), ("broken", view.IsBroken())) if yes})
    return row


def _sheet_size(drw: Any) -> tuple[float, float]:
    sheet = SW.cast(drw.GetCurrentSheet(), "ISheet")
    props = list(sheet.GetProperties2())
    return props[5], props[6]


_FORMAT_STYLES = ("iso", "ansi", "din", "jis", "bsi", "gb")


def _format_file(sheet_format: str, size: str) -> Path:
    """Sheet format file (.slddrt) for a style name and paper size from SolidWorks' format folder, or a given path.
    The file must exist: for a missing one SolidWorks opens its Sheet Format/Size dialog and waits for a click."""
    if sheet_format.lower().endswith(".slddrt"):
        return app().path(sheet_format, must_exist=True, suffixes=(".slddrt",))
    style = sheet_format.strip().lower()
    if style not in _FORMAT_STYLES:
        raise SwError(f"sheet_format must be one of {', '.join(_FORMAT_STYLES)} or a .slddrt file.")
    key = size.strip().upper().replace(" ", "")
    prefix = {"A4V": "a4", "AV": "a"}.get(key, key.lower())
    if key == "A4" and style != "ansi":  # a4 - iso, din, jis, bsi and gb are drawn for an upright sheet
        raise SwError(f"SolidWorks' {style} format for A4 is portrait: use sheet size A4V with it, or sheet_format='ansi' for a "
                      "landscape A4, or pass a .slddrt file of your own.")
    if style == "ansi":
        style = "portrait" if key in ("A4V", "AV") else "landscape"
    folders = [f for f in (SW.app.GetUserPreferenceStringValue(SW.C.swFileLocationsSheetFormat) or "").split(";") if f]
    for folder in folders:
        f = Path(folder) / f"{prefix} - {style}.slddrt"
        if f.exists():
            return f
    have = sorted({x.stem for folder in folders if Path(folder).is_dir() for x in Path(folder).glob(f"{prefix} - *.slddrt")})
    raise SwError(f"No '{style}' sheet format for size {size}" + (f"; available: {', '.join(have)}." if have else ".") +
                  " Pass a .slddrt file instead.")


def _apply_format(doc: Any, drw: Any, fmt: Path, size: str) -> int:
    """Put a sheet format (border, zones, title block) on the active sheet, keeping its size, scale and projection.
    Returns the number of format notes; raises if the format did not load or does not fit the sheet."""
    C = SW.C
    sh = SW.cast(drw.GetCurrentSheet(), "ISheet")
    p = list(sh.GetProperties2())
    if not fmt.exists():  # SolidWorks would ask for one in a dialog
        raise SwError(f"Sheet format {fmt} does not exist.")
    if not drw.SetupSheet5(sh.GetName(), paper_size(size), C.swDwgTemplateCustom, p[2], p[3], bool(p[4]), str(fmt), p[5], p[6], sh.CustomPropertyView or "Default", True):
        raise SwError(f"SolidWorks could not apply the sheet format {fmt.name}.")
    sh.SheetFormatVisible = True
    doc.ForceRebuild3(True)
    drw.__dict__.pop("_sheet_notes", None)
    notes = _sheet_notes(drw)[0]
    if not notes:
        raise SwError(f"The sheet format {fmt.name} did not load.")
    w, h = _sheet_size(drw)
    if any(n[2] > w + 1e-3 or n[3] > h + 1e-3 for n in notes):
        raise SwError(f"The sheet format {fmt.name} is larger than the {size} sheet; choose a format for that size.")
    return len(notes)


def _sheet_notes(drw: Any) -> tuple[list[tuple], list[tuple]]:
    """Extents (x0, y0, x1, y1, metres) of the sheet format's notes (zone labels and title block fields), and of the
    general notes of the sheet itself; SolidWorks lists the two together. It takes hundreds of calls, so they are kept
    with `drw`, a new object in each tool call, while the sheet and its number of notes stay the same."""
    sheet = SW.cast(drw.GetFirstView(), "IView")
    key = sheet.Name, sheet.GetNoteCount()
    kept = drw.__dict__.get("_sheet_notes")
    if kept is None or kept[0] != key:
        by_owner: dict[int, list[tuple]] = {}
        for n in SW.cast_all(sheet.GetNotes() or [], "INote"):
            if e := list(n.GetExtent() or []):
                box = min(e[0], e[3]), min(e[1], e[4]), max(e[0], e[3]), max(e[1], e[4])
                by_owner.setdefault(SW.cast(n.GetAnnotation(), "IAnnotation").OwnerType, []).append(box)
        kept = drw.__dict__["_sheet_notes"] = key, (by_owner.get(SW.C.swAnnotationOwner_DrawingTemplate, []), by_owner.get(SW.C.swAnnotationOwner_DrawingSheet, []))
    return kept[1]


def _drawing_area(drw: Any) -> tuple[float, float, float, float]:
    """Usable part of the sheet (metres): inside the sheet format's border, found from the zone labels that run
    between its frames (ISO formats have a wider binding margin on the left), or 12 mm in from the edges."""
    w, h = _sheet_size(drw)
    x0, y0, x1, y1 = 0.012, 0.012, w - 0.012, h - 0.012
    edge, pad = 0.03, 0.004
    notes = _sheet_notes(drw)[0]

    def labels(cands: list[tuple[float, float]]) -> list[float]:
        """The zone labels of one side: the largest group of notes in a line (same offset from the edge); title
        block fields near an edge sit at assorted offsets and are left out."""
        groups: dict[int, list[float]] = {}
        for key, val in cands:
            groups.setdefault(round(key * 1000), []).append(val)
        best = max(groups.values(), key=len, default=[])
        return best if len(best) >= 2 else []

    left = labels([(n[0], n[2]) for n in notes if n[2] < edge and n[1] > edge and n[3] < h - edge])
    right = labels([(n[0], n[0]) for n in notes if n[0] > w - edge and n[1] > edge and n[3] < h - edge])
    bottom = labels([(n[1], n[3]) for n in notes if n[3] < edge and n[0] > edge and n[2] < w - edge])
    top = labels([(n[1], n[1]) for n in notes if n[1] > h - edge and n[0] > edge and n[2] < w - edge])
    return (max(left) + pad if left else x0, max(bottom) + pad if bottom else y0,
            min(right) - pad if right else x1, min(top) - pad if top else y1)


# a note linked to the drawing's file name; SolidWorks spells the property 'SW-File Name' in English and
# 'SW-ファイル名(File Name)' and the like in its other languages
_FILE_NAME_LINK = re.compile(r'\$PRP:"SW-[^"]*File Name[^"]*"')


_PART_NO_PROPS = ("PartNo", "PartNumber", "Part Number", "Number")


def _part_number_property(model: Any, configuration: str = "") -> str | None:
    """The custom property a model keeps its part number in: one of the configuration's own, else one of the file's."""
    ext = SW.cast(model, "IModelDoc2").Extension
    for cfg in dict.fromkeys((configuration, "")):
        cpm = SW.cast(ext.CustomPropertyManager(cfg), "ICustomPropertyManager")
        names = {n.lower(): n for n in cpm.GetNames() or ()} if cpm is not None else {}
        for key in _PART_NO_PROPS:
            # a configuration's cached: working it out could leave that configuration active
            if (name := names.get(key.lower())) and any(cpm.Get6(name, bool(cfg))[1:3]):
                return name
    return None


def _link_drawing_number(drw: Any, model: Any) -> str | None:
    """Point the title block's drawing number (linked to the file name in SolidWorks' formats) at the model's part
    number property, as drawings are numbered by part number. Returns the property used, or None."""
    if model is None:
        return None
    first = SW.cast(SW.cast(drw.GetFirstView(), "IView").GetNextView(), "IView")
    prop = _part_number_property(model, (first.ReferencedConfiguration or "") if first is not None else "")
    if prop is None:
        return None
    linked = False
    n = SW.cast(drw.GetFirstView(), "IView").GetFirstNote()
    while n is not None:
        n = SW.cast(n, "INote")
        text = str(n.PropertyLinkedText or "")
        if _FILE_NAME_LINK.search(text):
            n.PropertyLinkedText = _FILE_NAME_LINK.sub(lambda _: f'$PRPSHEET:"{prop}"', text)
            linked = True
        n = n.GetNext()
    drw.__dict__.pop("_sheet_notes", None)  # the number may be longer than the name
    return prop if linked else None


def _title_block(drw: Any) -> tuple[float, float, float, float] | None:
    """Box (metres) around the title block: the format notes that are not zone labels along the border."""
    w, h = _sheet_size(drw)
    edge = 0.025
    inner = [n for n in _sheet_notes(drw)[0] if n[0] > edge and n[1] > edge and n[2] < w - edge and n[3] < h - edge]
    if not inner:
        return None
    pad = 0.004
    return (min(n[0] for n in inner) - pad, min(n[1] for n in inner) - pad, max(n[2] for n in inner) + pad, max(n[3] for n in inner) + pad)


def _inherit_settings(drawing_doc: Any, model_path: Path) -> str | None:
    """Give the drawing the model's unit system, precision and drafting standard (drawing templates
    are often inch/ANSI by default while the part is metric). Returns a warning when the units differ after all."""
    model = SW.app.GetOpenDocumentByName(str(model_path))
    if model is None:
        return None
    src = SW.cast(SW.cast(model, "IModelDoc2").Extension, "IModelDocExtension")
    dst = SW.cast(drawing_doc.Extension, "IModelDocExtension")
    C = SW.C
    prefs = [C.swDetailingDimensionStandard, C.swUnitSystem, C.swUnitsLinearDecimalPlaces]
    if src.GetUserPreferenceInteger(C.swUnitSystem, 0) == C.swUnitSystem_Custom:  # says nothing about the units themselves
        prefs[2:2] = [C.swUnitsLinear, C.swUnitsLinearDecimalDisplay, C.swUnitsLinearFractionDenominator, C.swUnitsAngular, C.swUnitsAngularDecimalPlaces]
    for pref in prefs:
        dst.SetUserPreferenceInteger(pref, 0, src.GetUserPreferenceInteger(pref, 0))
    want, got = _length_unit(SW.cast(model, "IModelDoc2"))[1], _length_unit(drawing_doc)[1]
    return None if got == want else f"The drawing shows {got} although the model is in {want}; set it with document_settings."


def _model_path(model: str) -> Path:
    """A saved part or assembly by path, or by the title or file name of an open document (its file can be anywhere)."""
    try:
        return known_as(app().path(model, must_exist=True, suffixes=(".sldprt", ".sldasm")))
    except SwError as not_a_file:
        if Path(model.strip().strip('"')).parent != Path("."):
            raise
        try:
            doc = find_doc(model)
        except SwError:
            raise not_a_file from None
        if doc_kind(doc) == "drawing" or not doc.GetPathName():
            raise not_a_file from None
        return Path(doc.GetPathName())


def _load_model(path: Path) -> None:
    """Views can only be made of a model that is loaded; open it silently when it is not."""
    if SW.app.GetOpenDocumentByName(str(path)) is not None:
        return
    C = SW.C
    kind = C.swDocASSEMBLY if path.suffix.lower() == ".sldasm" else C.swDocPART
    active = SW.app.ActiveDoc
    res = SW.app.OpenDoc6(str(path), kind, C.swOpenDocOptions_Silent, "", 0, 0)
    if (res[0] if isinstance(res, tuple) else res) is None:
        raise SwError(load_failure(path))
    if active is not None:
        SW.activate(active)


def _set_position(view: Any, x: float, y: float) -> None:
    """IView.Position needs an explicit array of doubles; a Python tuple loses the first value."""
    import pythoncom
    from win32com.client import VARIANT

    view.Position = VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, [x, y])


def _view_sketch_xy(view: Any, x: float, y: float) -> tuple[float, float]:
    """Sheet coordinates to the coordinates of the view's own sketch, where geometry drawn in an
    activated view lives (it is relative to the view, not the sheet)."""
    sk = view.GetSketch()
    if sk is None:
        return x, y
    arr = list(SW.cast(SW.cast(sk, "ISketch").ModelToSketchTransform, "IMathTransform").ArrayData)
    r, t, sc = [arr[0:3], arr[3:6], arr[6:9]], arr[9:12], arr[12] or 1.0
    p = [x, y, 0.0]
    return tuple(sc * sum(p[j] * r[j][i] for j in range(3)) + t[i] for i in range(2))  # type: ignore[return-value]


def _outline(view: Any) -> tuple[float, float, float, float]:
    x0, y0, x1, y1 = list(view.GetOutline())[:4]
    return x0, y0, x1, y1


def _move_outline(view: Any, left: float | None = None, right: float | None = None, top: float | None = None, bottom: float | None = None) -> None:
    """Move a view so one side of its outline lands on the given sheet coordinate."""
    x0, y0, x1, y1 = _outline(view)
    px, py = list(view.Position)[:2]
    dx = (left - x0) if left is not None else (right - x1) if right is not None else 0.0
    dy = (top - y1) if top is not None else (bottom - y0) if bottom is not None else 0.0
    _set_position(view, px + dx, py + dy)


def _fit_views(drw: Any, w: float, h: float) -> str | None:
    """Shift every view by the same amount (alignment is kept) so the group lies inside the drawing area (inside the
    sheet format's border) and, where there is room, off the title block."""
    vs = [SW.cast(v, "IView") for v in (SW.cast(drw.GetCurrentSheet(), "ISheet").GetViews() or [])]
    if not vs:
        return None
    ax0, ay0, ax1, ay1 = _drawing_area(drw)

    def shift(dx: float, dy: float) -> None:
        for v in vs:
            px, py = list(v.Position)[:2]
            _set_position(v, px + dx, py + dy)

    boxes = [_outline(v) for v in vs]
    x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    x1, y1 = max(b[2] for b in boxes), max(b[3] for b in boxes)
    dx = (ax0 - x0) if x0 < ax0 else min(0.0, ax1 - x1)
    dy = (ay0 - y0) if y0 < ay0 else min(0.0, ay1 - y1)
    if dx or dy:
        shift(dx, dy)
    if x1 - x0 > ax1 - ax0 or y1 - y0 > ay1 - ay0:
        return "The views do not fit inside the border at this scale; give them a smaller one with edit_view(scale=...), or use a larger sheet."
    tb = _title_block(drw)
    if tb:
        gap = 0.004
        boxes = [_outline(v) for v in vs]
        hit = [b for b in boxes if _overlap(b, tb, gap)]
        if hit:
            x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
            x1, y1 = max(b[2] for b in boxes), max(b[3] for b in boxes)
            up = tb[3] + gap - min(b[1] for b in hit)
            left = max(b[2] for b in hit) - (tb[0] - gap)
            if y1 + up <= ay1:
                shift(0.0, up)
            elif x0 - left >= ax0:
                shift(-left, 0.0)
            else:
                return "A view overlaps the title block at this scale; move it or make it smaller with edit_view, or use a larger sheet."
    return None


_STANDARD_SCALES = ((20, 1), (10, 1), (5, 1), (2, 1), (1, 1), (1, 2), (1, 5), (1, 10), (1, 20), (1, 50), (1, 100), (1, 200))  # ISO 5455


def _auto_scale(doc: Any, drw: Any, sheet: Any, isometric: bool) -> str | None:
    """Pick the largest ISO 5455 scale at which the standard views, with room between and around them for
    dimensions and half the area to spare, fit the drawing area clear of the title block (SolidWorks' own choice is often a size or two
    small), then lay the views out from the bottom left. Returns the scale chosen, or None to keep SolidWorks'."""
    vs = [SW.cast(v, "IView") for v in (sheet.GetViews() or [])]
    if not vs:
        return None
    front = next((v for v in vs if _orientation(v) in ("*Front", "*Back")), vs[0])
    s0 = front.ScaleDecimal
    o0 = {v.Name: _outline(v) for v in vs}
    s1 = s0 * 2
    sheet.SetScale(s1 if s1 >= 1 else 1, 1 if s1 >= 1 else 1 / s1, True, False)
    doc.ForceRebuild3(True)
    o1 = {v.Name: _outline(v) for v in vs}

    def size(v: Any, s: float) -> tuple[float, float]:
        a, b = o0[v.Name], o1[v.Name]
        res = []
        for i in (0, 1):
            ext = ((b[i + 2] - b[i]) - (a[i + 2] - a[i])) / (s1 - s0)  # model extent; the outline adds a fixed pad
            res.append((a[i + 2] - a[i]) + ext * (s - s0))
        return res[0], res[1]

    fx, fy = list(front.Position)[:2]
    row, col = [], []  # views beside the front view (left/right), and above/below it
    for v in vs:
        if v.Name != front.Name:
            px, py = list(v.Position)[:2]
            (row if abs(px - fx) >= abs(py - fy) else col).append((v, px > fx if abs(px - fx) >= abs(py - fy) else py > fy))
    ax0, ay0, ax1, ay1 = _drawing_area(drw)
    aw, ah = ax1 - ax0, ay1 - ay0
    tb = _title_block(drw)
    gap, margin = 0.018, 0.012

    def group(s: float) -> tuple[float, float]:
        fw, fh = size(front, s)
        return (fw + sum(size(v, s)[0] + gap for v, _ in row), fh + sum(size(v, s)[1] + gap for v, _ in col))

    def fits(s: float) -> bool:
        gw, gh = group(s)
        if gw + 2 * margin > aw or gh + 2 * margin > ah or gw > 0.8 * aw or gh > 0.8 * ah or gw * gh > 0.5 * aw * ah:
            return False  # half the area is left for sections, details, tables and notes
        if tb and gw + 2 * margin > tb[0] - ax0 and gh + 2 * margin > ay1 - tb[3]:
            return False  # neither beside nor above the title block
        return not isometric or (aw - gw) >= 0.25 * aw or (ah - gh) >= 0.25 * ah

    chosen = next(((n, d) for n, d in _STANDARD_SCALES if fits(n / d)), None)
    if chosen is None:
        sheet.SetScale(s0 if s0 >= 1 else 1, 1 if s0 >= 1 else 1 / s0, True, False)
        doc.ForceRebuild3(True)
        return None
    n, d = chosen
    s = n / d
    sheet.SetScale(n, d, True, False)
    doc.ForceRebuild3(True)
    gw, gh = group(s)
    fw, fh = size(front, s)
    left = ax0 + margin + sum(size(v, s)[0] + gap for v, right in row if not right)
    bottom = ay0 + margin + sum(size(v, s)[1] + gap for v, up in col if not up)
    if tb and gw + 2 * margin > tb[0] - ax0:  # too wide to sit beside the title block: above it
        bottom = max(bottom, tb[3] + margin + sum(size(v, s)[1] + gap for v, up in col if not up))
    _move_outline(front, left=left)
    _move_outline(front, bottom=bottom)
    x0, y0, x1, y1 = _outline(front)
    for v, right in row:
        _move_outline(v, left=x1 + gap) if right else _move_outline(v, right=x0 - gap)
    for v, up in col:
        _move_outline(v, bottom=y1 + gap) if up else _move_outline(v, top=y0 - gap)
    return f"{n:g}:{d:g}"


def _view_things(drw: Any, own: str | None = None) -> list[tuple[str, tuple]]:
    """The views on the sheet (without `own` and the alternate positions drawn over it) with their sheet boxes (metres)."""
    mine = _picture(drw, own) if own else set()
    return [(v["name"], tuple(mm(c) for c in v["outline_mm"])) for v in _views(drw) if v["name"] not in mine]


def _view_boxes(drw: Any, own: str | None = None) -> list[tuple]:
    return [b for _, b in _view_things(drw, own)]


def _fixed_things(drw: Any, table: Any = None) -> list[tuple[str, tuple]]:
    """What is on the sheet besides the views, with its sheet box (metres): the title block, the general notes and the
    tables (without `table`)."""
    tb = _title_block(drw)
    things: list[tuple[str, tuple]] = ([("the title block", tb)] if tb else []) + [("a note", b) for b in _sheet_notes(drw)[1]]
    sv = SW.cast(drw.GetFirstView(), "IView")
    for t in SW.cast_all(sv.GetTableAnnotations() or [], "ITableAnnotation"):
        if (table is None or SW.app.IsSame(t, table) != 1) and (b := _table_box(t)) is not None:
            things.append(("a table", b))
    return things


def _fixed_boxes(drw: Any, table: Any = None) -> list[tuple]:
    return [b for _, b in _fixed_things(drw, table)]


def _taken_boxes(drw: Any, own: str | None = None) -> list[tuple]:
    """Sheet boxes (metres) a new view must keep clear of: the other views, the title block, the notes and the tables."""
    return _view_boxes(drw, own) + _fixed_boxes(drw)


def _in_the_way(view: Any, drw: Any, gap: float = 0.0) -> list[str]:
    """What a view overlaps: other views by name, 'the title block', 'a note', 'a table', and 'the border' when it runs past it."""
    o, a = _outline(view), _drawing_area(drw)
    hit = [name for name, b in _view_things(drw, view.Name) + _fixed_things(drw) if _overlap(o, b, gap)]
    inside = a[0] <= o[0] + 1e-6 and o[2] <= a[2] + 1e-6 and a[1] <= o[1] + 1e-6 and o[3] <= a[3] + 1e-6
    return list(dict.fromkeys(hit if inside else [*hit, "the border"]))


def _is_clear(view: Any, drw: Any, gap: float = 0.004) -> bool:
    return not _in_the_way(view, drw, gap)


def _place_free(view: Any, drw: Any, goal: tuple[float, float], gap: float = 0.008) -> bool:
    """Move a view (unaligned if need be) to the free spot inside the border nearest goal; False if there is none."""
    x0, y0, x1, y1 = _outline(view)
    spot = _free_box(_drawing_area(drw), x1 - x0, y1 - y0, _taken_boxes(drw, view.Name), goal, gap=gap)
    if spot is None:
        return False
    try:
        view.RemoveAlignment()
    except Exception:
        pass
    _move_outline(view, left=spot[0])
    _move_outline(view, top=spot[1])
    return _is_clear(view, drw, gap / 2)


def _fit_top_right(view: Any, drw: Any, w: float, h: float, area: tuple[float, float, float, float] | None = None, margin: float = 0.015) -> None:
    """Move a view into the upper-right corner of the drawing area, halving its scale until it fits."""
    try:
        for _ in range(4):
            x0, y0, x1, y1 = _outline(view)
            if x1 - x0 <= w * 0.38 and y1 - y0 <= h * 0.4:
                break
            view.ScaleDecimal = view.ScaleDecimal / 2
        right, top = (area[2] - 0.005, area[3] - 0.01) if area else (w - margin, h - 3 * margin)
        _move_outline(view, right=right, top=top)
        for _ in range(3):  # the corner is taken (a wide side view, a table): the nearest free spot, smaller if need be
            if _is_clear(view, drw) or _place_free(view, drw, (right, top)):
                break
            view.ScaleDecimal = view.ScaleDecimal / 2
            _move_outline(view, right=right, top=top)
    except Exception:
        pass


def _first_gap(spans: list[tuple[float, float]], start: float, size: float, limit: float, gap: float) -> float | None:
    """Lowest position >= start where [pos, pos + size] clears every span (with gap) and ends before limit."""
    pos = start
    for a, b in sorted(spans):
        if b + gap <= pos:
            continue
        if pos + size + gap <= a:
            break
        pos = max(pos, b + gap)
    return pos if pos + size <= limit else None


def _place_beside(view: Any, drw: Any, parent: str, direction: str, gap: float = 0.012) -> bool:
    """Put a section view in free space on the sheet, aligned with its parent: in the parent's row for a
    vertical cut (right of the parent, else left), in its column for a horizontal cut (below, else above)."""
    try:
        own = view.Name
        x0, y0, x1, y1 = _outline(view)
        w, h = _sheet_size(drw)
        ax0, ay0, ax1, ay1 = _drawing_area(drw)  # inside the sheet format's border
        others = _taken_boxes(drw, own)
        par = [mm(c) for c in next(v for v in _views(drw) if v["name"] == parent)["outline_mm"]]
        if direction == "vertical":
            row = [(o[0], o[2]) for o in others if o[1] < y1 and o[3] > y0]
            pos = _first_gap(row, par[2] + gap, x1 - x0, ax1, gap)
            if pos is not None:
                _move_outline(view, left=pos)
            else:  # mirror the search to the left of the parent
                mirrored = [(w - b, w - a) for a, b in row]
                pos = _first_gap(mirrored, w - par[0] + gap, x1 - x0, w - ax0, gap)
                _move_outline(view, right=w - pos) if pos is not None else _move_outline(view, left=max(b for _, b in row) + gap)
        else:
            col = [(h - o[3], h - o[1]) for o in others if o[0] < x1 and o[2] > x0]  # measured downwards from the top
            pos = _first_gap(col, h - par[1] + gap, y1 - y0, h - ay0, gap)
            if pos is not None:
                _move_outline(view, top=h - pos)
            else:
                up = [(o[1], o[3]) for o in others if o[0] < x1 and o[2] > x0]
                pos = _first_gap(up, par[3] + gap, y1 - y0, ay1, gap)
                _move_outline(view, bottom=pos) if pos is not None else _move_outline(view, top=min(o[1] for o in others) - gap)
        if _is_clear(view, drw):
            return True
        # no room in line with the parent: the nearest free spot (the view loses its alignment)
        # aimed at the top-left corner the view would have in line with the parent, so it stays as near aligned as it can
        goal = (par[0], par[1] - gap) if direction != "vertical" else (par[2] + gap, par[3])
        return _place_free(view, drw, goal)
    except Exception:
        return False


@tool(READ_ONLY)
def drawing_views() -> dict:
    """Views on the active drawing sheet: type, parent view, model, configuration, display, orientation, scale and
    outline [xmin, ymin, xmax, ymax] in sheet mm. edit_view changes them."""
    doc = SW.active("drawing")
    drw = SW.drawing(doc)
    w, h = _sheet_size(drw)
    return {"sheet": SW.cast(drw.GetCurrentSheet(), "ISheet").GetName(), "sheets": list(drw.GetSheetNames() or []),
            "sheet_mm": [round(to_mm(w), 1), round(to_mm(h), 1)], "views": [{**row, **_view_facts(_view(drw, row["name"]))} for row in _views(drw)]}


@tool(WRITES)
def create_drawing(
    model: Annotated[str | None, Field(description="Saved part or assembly file (a path, or the name of an open document); default is the active document (it must be saved).")] = None,
    sheet: Annotated[str, Field(description="Paper size: A4, A4V, A3, A2, A1, A0, A, AV, B, C, D, E.")] = "A3",
    projection: Annotated[Literal["third", "first"], Field(description="Third angle (ASME, US) or first angle (ISO, Europe).")] = "third",
    isometric: Annotated[bool, Field(description="Add an isometric view.")] = True,
    scale: Annotated[str | None, Field(description=(
        "Sheet scale like '1:2' or '2:1'; default is the largest standard scale (ISO 5455) at which the views and their "
        "dimensions fit the sheet."))] = None,
    annotations: Annotated[bool, Field(description="Import model dimensions, datums, GD&T, surface finish, notes and cosmetic threads into the views.")] = True,
    center_marks: Annotated[bool, Field(description="Add centre marks to holes and slots, and centrelines to the holes and cylinders visible from the side, in the orthographic views.")] = False,
    template: Annotated[str | None, Field(description="Drawing template (.drwdot); a file name from SolidWorks' document template folders works too; default is the SolidWorks default.")] = None,
    sheet_format: Annotated[str | None, Field(description=(
        "Border, zones and title block: a SolidWorks format style for the paper size (iso, ansi, din, jis, bsi, gb) or a "
        ".slddrt file (a company format). The title block fills from the model's custom properties.") )] = None,
    configuration: Annotated[str | None, Field(description="Model configuration to draw in every view (e.g. '-002'); default is the active one.")] = None,
    save_as: Annotated[str | None, Field(description="Save the drawing as this .slddrw.")] = None,
    overwrite: Annotated[bool, Field(description="save_as: replace an existing file of that name.")] = False,
) -> dict:
    """Create a drawing with the three standard views (and isometric) of a part or assembly, with the
    model's dimensions and GD&T inserted. Review and arrange dimensions before release."""
    a = app()
    ratio = _scale(scale)
    target = a.path(save_as, suffixes=(".slddrw",), overwrite=overwrite) if save_as else None
    sw, C = SW.app, SW.C
    paper_size(sheet)  # refuses an unknown size
    before = SW.cast(sw.ActiveDoc, "IModelDoc2") if sw.ActiveDoc is not None else None
    note = None
    if model:
        mpath = _model_path(model)
        _load_model(mpath)
    else:
        src = SW.active()
        if doc_kind(src) == "drawing":
            raise SwError("The active document is a drawing; pass model=<part or assembly path>.")
        if not src.GetPathName():
            raise SwError("Save the model first (save_document) so the drawing can reference it.")
        if src.GetSaveFlag():
            try:
                note = save_in_place(src)[1]
            except SwError as e:  # a model that is open read-only can be drawn all the same
                note = f"The drawing may show changes that the model's file does not hold: {e}"
        mpath = Path(src.GetPathName())
    tpl = template_file("drawing", template)
    fmt = _format_file(sheet_format, sheet) if sheet_format else None
    if configuration:
        configuration = _configuration(sw.GetOpenDocumentByName(str(mpath)), configuration)
    doc = new_drawing(tpl, sheet)
    if doc is None:
        raise SwError("SolidWorks could not create the drawing.")
    doc = SW.cast(doc, "IModelDoc2")
    try:
        out = _fill_drawing(doc, mpath, sheet, projection == "first", isometric, ratio, annotations, fmt, configuration, center_marks)
    except Exception:  # a half-made drawing is of no use, and it would be the active document of the next call
        sw.CloseDoc(doc.GetTitle())
        if before is not None:
            with contextlib.suppress(SwError):
                SW.activate(before)
        raise
    if target:
        ok, err, _ = doc.Extension.SaveAs3(str(target), 0, C.swSaveAsOptions_Silent, None, None, 0, 0)
        if not ok:
            raise SwError(f"The drawing was created and is open, but saving it to {target} failed (code {err}). Save it with save_document.")
        out["drawing"], out["saved"] = doc.GetTitle(), str(target)  # saving renames the document
    if note:
        out["note"] = note
    return out


def _set_projection(drw: Any, first_angle: bool) -> None:
    """The sheet's type of projection, which projected views and new sheets follow."""
    sh = SW.cast(drw.GetCurrentSheet(), "ISheet")
    p = list(sh.GetProperties2())
    if bool(p[4]) != first_angle:
        sh.SetProperties2(int(p[0]), int(p[1]), p[2], p[3], first_angle, p[5], p[6], bool(p[7]))
        if bool(list(sh.GetProperties2())[4]) != first_angle:
            raise SwError(f"SolidWorks did not set the sheet to {'first' if first_angle else 'third'} angle projection.")


def _fill_drawing(doc: Any, mpath: Path, sheet: str, first_angle: bool, isometric: bool, ratio: tuple[float, float] | None,
                  annotations: bool, fmt: Path | None, configuration: str | None = None, center_marks: bool = False) -> dict:
    """The views, settings, annotations and title block of a new drawing of a loaded model."""
    C = SW.C
    drw = SW.drawing(doc)
    _set_projection(drw, first_angle)
    if fmt is not None:
        _apply_format(doc, drw, fmt, sheet)
    w, h = _sheet_size(drw)
    sh = SW.cast(drw.GetCurrentSheet(), "ISheet")

    def set_scale() -> None:
        if not sh.SetScale(*ratio, True, False):
            raise SwError(f"SolidWorks did not accept the sheet scale {ratio[0]:g}:{ratio[1]:g}.")

    if ratio:
        set_scale()
    if not (drw.Create1stAngleViews2 if first_angle else drw.Create3rdAngleViews2)(str(mpath)):
        raise SwError(f"SolidWorks could not create views of {mpath.name}.")
    if configuration:
        for v in SW.cast_all(sh.GetViews() or [], "IView"):
            _show_configuration(v, configuration)
        doc.ForceRebuild3(True)  # the views have this configuration's size from here on
    fit_note = auto = no_iso = None
    if ratio:  # the first views auto-scale the sheet; put the requested scale back and keep the views on the sheet
        set_scale()
        doc.ForceRebuild3(True)
        fit_note = _fit_views(drw, w, h)
    elif auto := _auto_scale(doc, drw, sh, isometric):
        fit_note = _fit_views(drw, w, h)
    units_note = _inherit_settings(doc, mpath)
    if isometric:
        iso = drw.CreateDrawViewFromModelView3(str(mpath), _local_view_name(mpath, "*Isometric"), w * 0.78, h * 0.72, 0)
        if iso is not None:
            if configuration:
                _show_configuration(SW.cast(iso, "IView"), configuration)
                doc.ForceRebuild3(True)
            _fit_top_right(SW.cast(iso, "IView"), drw, w, h, _drawing_area(drw))
        else:
            no_iso = "SolidWorks did not make the isometric view; add it with add_view(orientation='isometric')."
    if annotations:
        types = 0
        for n in ("swInsertDimensionsMarkedForDrawing", "swInsertDatums", "swInsertDatumTargets", "swInsertGTols", "swInsertSFSymbols", "swInsertNotes",
                  "swInsertCThreads", "swInsertHoleWizardProfileDimensions", "swInsertHoleWizardLocationDimensions", "swInsertholeCallout"):
            types |= getattr(C, n)

        def insert(hidden_features: bool) -> None:
            # InsertAllAnnotations also brings the model's annotation views: DimXpert schemes and MBD annotations
            try:
                drw.InsertModelAnnotations4(C.swImportModelItemsFromEntireModel, types, True, True, hidden_features, False, True, False)
            except AttributeError:
                drw.InsertModelAnnotations3(C.swImportModelItemsFromEntireModel, types, True, True, hidden_features, False)

        insert(False)
        # some SolidWorks sessions take every feature for a hidden one, and its dimensions and threads then stay away;
        # a second pass adds what is missing and repeats nothing
        if not any(_view_dims(v) for v in SW.cast_all(sh.GetViews() or [], "IView")):
            insert(True)
    doc.ForceRebuild3(True)
    marks = {}
    if center_marks:
        for v in SW.cast_all(sh.GetViews() or [], "IView"):
            if _orientation(v) not in ("*Isometric", "*Trimetric", "*Dimetric"):
                _add_center_marks(doc, v, ["holes", "slots"])
                _add_centerlines(doc, drw, v, ["all"])
                marks[v.Name] = {"center_marks": len(_center_marks(v)), "centerlines": v.GetCenterLineCount()}
    tidy = _tidy_annotations(doc, drw, hide_copies=True) if annotations else None
    doc.ViewZoomtofit2()
    out: dict[str, Any] = {"drawing": doc.GetTitle(), "model": str(mpath), "projection": "first" if first_angle else "third",
                           "sheet_mm": [round(to_mm(w), 1), round(to_mm(h), 1)], "views": _views(drw)}
    if configuration:
        out["configuration"] = configuration
    if marks:
        out["center_marks"] = marks
    if ratio or auto:
        out["scale"] = f"{ratio[0]:g}:{ratio[1]:g}" if ratio else auto
    if tidy and (tidy["gdt_annotations"] or tidy["moved"] or not tidy["clear"] or tidy.get("crossings")):
        out["annotations"] = tidy
    if fmt is not None:
        out["sheet_format"] = fmt.name
        out["drawing_area_mm"] = [round(to_mm(c), 1) for c in _drawing_area(drw)]
        model_doc = SW.app.GetOpenDocumentByName(str(mpath))
        if prop := _link_drawing_number(drw, model_doc):
            out["drawing_number_from"] = prop
            doc.ForceRebuild3(True)
        tb = _title_block(drw)
        if tb:
            out["title_block_mm"] = [round(to_mm(c), 1) for c in tb]
            if any(_overlap(tuple(mm(c) for c in v["outline_mm"]), tb) for v in out["views"]):
                out["warning"] = "A view overlaps the title block; move it or make it smaller with edit_view, or use a larger sheet."
    if fit_note:
        out["warning"] = fit_note
    for note in (units_note, no_iso, _without_room(tidy)):
        if note:
            out["warning"] = (out.get("warning", "") + " " + note).strip()
    return out


@tool(WRITES)
def section_view(
    view: Annotated[str, Field(description="Parent view name from drawing_views (e.g. 'Drawing View1').")],
    direction: Annotated[Literal["horizontal", "vertical"], Field(description="Orientation of the cutting line on the sheet.")] = "vertical",
    offset: Annotated[float, Field(description="Offset of the cutting line from the view centre, in model mm.")] = 0.0,
    label: Annotated[str | None, Field(description="Section label letter; default is the next letter free on all sheets, from A.")] = None,
    flip: Annotated[bool, Field(description="Look in the opposite direction.")] = False,
    points: Annotated[list[list[float]] | None, Field(description=(
        "Cutting path with corners as model points [[x, y, z], ...] in mm, for half sections (e.g. from beyond the part "
        "along the axis to the centre, then out through the side), offset sections through features that do not line up, and "
        "aligned sections (a leg at an angle, e.g. from the rim to the centre and out through a bolt-circle hole). "
        "The path should start and end outside the part. Overrides direction and offset."))] = None,
    exclude: Annotated[list[str] | None, Field(description=(
        "Assembly: components to show whole instead of cut, as drafting practice wants for shafts, bolts, pins and ribs, by their names in "
        "list_components (['Shaft-1', 'Gearbox-1/Pin-2']; a sub-assembly stands for all its parts)."))] = None,
    exclude_fasteners: Annotated[bool, Field(description="Assembly: also show every fastener whole: Toolbox parts, and parts with the custom property IsFastener = 1.")] = False,
    depth: Annotated[float | None, Field(gt=0, description="Show only what lies up to this far behind the cut, in model mm; default is everything behind it.")] = None,
) -> dict:
    """Section view through a drawing view: a straight full section, or a half, offset or aligned section
    along a path with corners; placed beside the parent view. In an assembly, components can stay uncut."""
    doc = SW.active("drawing")
    drw = SW.drawing(doc)
    C = SW.C
    parent = _view(drw, view)
    label = _new_label(drw, label, "A")
    if points and len(points) < 2:
        raise SwError("A cutting path needs at least two points.")
    whole: list[Any] = []
    if exclude or exclude_fasteners:
        if doc_kind(_view_model(parent)) != "assembly":
            raise SwError(f"{view} does not show an assembly, so there are no components to leave uncut.")
        with _as_shown(parent) as model:
            whole = [g.find_component(model, name) for name in exclude or []]
            if off := [c.Name2 for c in whole if g.is_suppressed(c)]:
                raise SwError(f"{', '.join(off)} is suppressed in the configuration {view} shows; leave it out of exclude.")
    x0, y0, x1, y1 = _outline(parent)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    off = mm(offset) * parent.ScaleDecimal
    pad = 0.005
    if points:
        sheet_pts = [_to_sheet(parent, p) for p in points]
        # the first segment's orientation on the sheet decides where the view goes
        dx, dy = sheet_pts[1][0] - sheet_pts[0][0], sheet_pts[1][1] - sheet_pts[0][1]
        direction = "vertical" if abs(dy) >= abs(dx) else "horizontal"
        path = [_view_sketch_xy(parent, *q) for q in sheet_pts]
    elif direction == "vertical":
        path = [_view_sketch_xy(parent, cx + off, y0 - pad), _view_sketch_xy(parent, cx + off, y1 + pad)]
    else:
        path = [_view_sketch_xy(parent, x0 - pad, cy + off), _view_sketch_xy(parent, x1 + pad, cy + off)]
    place = (x1 + (x1 - x0) * 0.75, cy) if direction == "vertical" else (cx, y0 - (y1 - y0) * 0.75)
    missed = "The cutting line does not pass through material; move it with offset (model mm from the view centre)."
    with _sketching(doc, drw, parent) as made:
        _sketched(doc, made, lambda sm: [sm.CreateLine(a[0], a[1], 0, b[0], b[1], 0) for a, b in zip(path, path[1:])], "cutting line")
        opts = C.swCreateSectionView_ChangeDirection if flip else 0
        sv = drw.CreateSectionViewAt5(place[0], place[1], 0, label, opts, None, mm(depth or 0))
        doc.ClearSelection2(True)
        if sv is None:
            raise SwError("SolidWorks could not create the section view (does the line cross the part?).")
        sv = SW.cast(sv, "IView")
        made.append(sv)
        doc.ForceRebuild3(True)
        hatched = sv.GetFaceHatchCount()
        if not hatched and not _only_surfaces(parent):
            raise SwError(missed)
        if depth and abs(SW.cast(sv.GetSection(), "IDrSection").SectionDepth - mm(depth)) > 1e-6:
            raise SwError(f"SolidWorks did not limit the section to {depth:g} mm behind the cut.")
        cut_before = hatched
        if whole or exclude_fasteners:
            _leave_whole(doc, sv, whole, exclude_fasteners)
            hatched = sv.GetFaceHatchCount()
    placed = _place_beside(sv, drw, view, direction, gap=0.03)  # leave room for the parent view's dimensions
    out = {"section_view": sv.Name, "label": _label(sv) or label, "scale": round(sv.ScaleDecimal, 6),
           "outline_mm": [round(to_mm(c), 2) for c in _outline(sv)], "cut_faces": hatched}
    if depth:
        out["depth"] = depth
    if whole:
        out["excluded"] = [c.Name2 for c in whole]  # read back in _leave_whole
    if exclude_fasteners:
        out["fasteners_excluded"] = True
    if whole or exclude_fasteners:
        out["cut_faces_left_out"] = cut_before - hatched
    if not cut_before:
        out["warning"] = missed
    elif hatched == cut_before and (whole or exclude_fasteners):
        out["warning"] = "The cut does not pass through what was to be left uncut, so the section is the same without it."
    elif not placed:
        out["warning"] = "There is no clear space for the section view on this sheet; move or rescale the views with edit_view, or use a larger sheet."
    return out


def _leave_whole(doc: Any, section: Any, components: list[Any], fasteners: bool) -> None:
    """Show components of an assembly's new section view uncut, and check that SolidWorks has them on its list. A list given
    when the view is made has no effect."""
    from .tools_features import _dispatch_array

    sec = SW.cast(section.GetSection(), "IDrSection")
    if fasteners:
        sec.ExcludeFasteners = True
    if components:
        sec.SetExcludedComponents(_dispatch_array(components))
    doc.ForceRebuild3(True)
    there = [c.Name2 for c in SW.cast_all(sec.GetExcludedComponents() or [], "IComponent2")]
    names = [c.Name2 for c in components]
    own = [sorted(n.split("/")[-1] for n in some) for some in (there, names)]  # one inside a sub-assembly comes back without its path
    if bool(sec.ExcludeFasteners) is not fasteners or own[0] != own[1]:
        raise SwError(f"SolidWorks did not leave {', '.join(names) or 'the fasteners'} uncut in the section (it has {', '.join(there) or 'none'} on its list).")


def _only_surfaces(view: Any) -> bool:
    """Whether a view shows a part of surface bodies alone, which have no cut faces to show in a section."""
    model = _view_model(view)
    return doc_kind(model) == "part" and not g.bodies(model)


@contextlib.contextmanager
def _sketching(doc: Any, drw: Any, view: Any) -> Iterator[list[Any]]:
    """Sketch in a view: it is active meanwhile, and the sheet is again afterwards (a note would go into the active view).
    What is put in the list yielded is deleted when the step fails."""
    if not drw.ActivateView(view.Name):
        raise SwError(f"Could not activate {view.Name}.")
    made: list[Any] = []
    try:
        yield made
    except Exception:
        for thing in reversed(made):
            _delete(doc, thing)
        raise
    finally:
        _to_the_sheet(drw)


def _to_the_sheet(drw: Any) -> None:
    drw.ActivateSheet(SW.cast(drw.GetCurrentSheet(), "ISheet").GetName())


def _sketched(doc: Any, made: list[Any], draw: Any, what: str) -> None:
    """Draw segments in the active view with draw(sketch manager), add them to `made` and select them."""
    sm = doc.SketchManager
    sm.AddToDB = True
    try:
        drawn = draw(sm)
    finally:
        sm.AddToDB = False
    segments = [SW.cast(x, "ISketchSegment") for x in drawn if x is not None]
    made += segments
    if len(segments) < len(drawn):
        raise SwError(f"Could not sketch the {what}.")
    doc.ClearSelection2(True)
    for x in segments:
        x.Select4(True, None)


def _label(view: Any) -> str | None:
    """The letter that identifies a section, detail or auxiliary view."""
    for get, kind in ((view.GetSection, "IDrSection"), (view.GetDetail, "IDetailCircle"), (view.GetProjectionArrow, "IProjectionArrow")):
        if (owner := get()) is not None:
            return SW.cast(owner, kind).GetLabel() or None
    return None


def _new_label(drw: Any, wanted: str | None, first: str) -> str:
    """The letter for a new view, checked against (or, without one, chosen after) those in use on all sheets."""
    used = {}
    for sheet_views in drw.GetViews() or []:
        for v in SW.cast_all(list(sheet_views)[1:], "IView"):  # the first of each sheet is the sheet itself
            if letter := _label(v):
                used.setdefault(letter.upper(), v.Name)
    return _pick_label(used, wanted, first)


def _pick_label(used: dict[str, str], wanted: str | None, first: str) -> str:
    """`wanted` unless a view has it, or the next free letter from `first` on: each section, detail and auxiliary view of a
    drawing has its own (ASME Y14.3). I, O and Q read as digits and are left out; after Z come AA, AB, ..."""
    letters = "ABCDEFGHJKLMNPRSTUVWXYZ"
    free = [n for n in [*letters[letters.index(first):], *letters, *[a + b for a in letters for b in letters]] if n not in used]
    if wanted is None or not wanted.strip():
        return free[0]
    wanted = wanted.strip()
    if wanted.upper() in used:
        raise SwError(f"Label '{wanted}' is in use by {used[wanted.upper()]}; each view needs its own. '{free[0]}' is free.")
    return wanted


# ------------------------------------------------------------------------------------------ more views, sheets, tables

def _view(drw: Any, name: str) -> Any:
    """IView by name on the active sheet."""
    v = SW.cast(drw.GetFirstView(), "IView")
    v = SW.cast(v.GetNextView(), "IView") if v is not None else None
    while v is not None:
        if v.Name == name:
            return v
        v = SW.cast(v.GetNextView(), "IView")
    raise SwError(f"No view named '{name}' on the active sheet. Use drawing_views.")


def _scale(scale: str | None) -> tuple[float, float] | None:
    if not scale:
        return None
    try:
        n, d = (float(x) for x in scale.split(":"))
        if not (0 < n < math.inf and 0 < d < math.inf):
            raise ValueError
    except ValueError:
        raise SwError(f"Scale '{scale}' must look like '1:2' or '2:1', with both numbers above 0.") from None
    return n, d


def _to_sheet(view: Any, p: list[float]) -> list[float]:
    """Model point (mm) to sheet coordinates (metres) through the view's transform."""
    import pythoncom
    from win32com.client import VARIANT

    pt = SW.cast(SW.math().CreatePoint(VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, [mm(c) for c in (list(p) + [0, 0, 0])[:3]])), "IMathPoint")
    return list(SW.cast(pt.MultiplyTransform(SW.cast(view.ModelToViewTransform, "IMathTransform")), "IMathPoint").ArrayData)[:2]


def _view_model(view: Any) -> Any:
    m = view.ReferencedDocument
    if m is None:
        raise SwError(f"{view.Name} does not show a model.")
    return SW.cast(m, "IModelDoc2")


@contextlib.contextmanager
def _as_shown(view: Any) -> Iterator[Any]:
    """The model of a view in the configuration the view shows, for looking up references: they are found on the geometry
    the model has now, which is that of its active configuration. That one is active again afterwards."""
    model = _view_model(view)
    shown = view.ReferencedConfiguration
    active = SW.cast(model.ConfigurationManager.ActiveConfiguration, "IConfiguration").Name
    if not shown or shown == active:
        yield model
        return
    if not model.ShowConfiguration2(shown):
        raise SwError(f"SolidWorks could not switch {model.GetTitle()} to configuration '{shown}', which {view.Name} shows.")
    try:
        yield model
    finally:
        model.ShowConfiguration2(active)


def _free_spot(drw: Any) -> tuple[float, float]:
    """Centre of the emptiest region of the drawing area (inside the format's border), clear of views, tables and
    the title block as far as possible, for a new view without a position. The view's size is not known yet: see
    _settle for after it is made."""
    occupied = _taken_boxes(drw)
    ax0, ay0, ax1, ay1 = _drawing_area(drw)
    candidates = [(ax0 + (ax1 - ax0) * fx, ay0 + (ay1 - ay0) * fy) for fy in (0.8, 0.55, 0.3) for fx in (0.15, 0.4, 0.65, 0.85)]

    def clearance(pt: tuple[float, float]) -> float:
        return min((max(o[0] - pt[0], pt[0] - o[2], o[1] - pt[1], pt[1] - o[3]) for o in occupied), default=1.0)

    return max(candidates, key=clearance)


def _settle(drw: Any, view: Any, position: list[float] | None) -> dict:
    """Now that a new view has its size: move it to free space when it landed on something, or say what is wrong with
    the position it was given."""
    if _is_clear(view, drw, 0.0 if position else 0.004):
        return {}
    if position:
        return {"warning": f"At this position the view overlaps {', '.join(_in_the_way(view, drw))}; move it with edit_view(position=[x, y])."}
    x0, _, _, y1 = _outline(view)
    if _place_free(view, drw, (x0, y1)):
        return {}
    return {"warning": "There is no clear space on the sheet for the view; move or rescale it with edit_view, or use another sheet."}


def _view_result(view: Any) -> dict:
    return {"view": view.Name, "scale": round(view.ScaleDecimal, 6), "outline_mm": [round(to_mm(c), 2) for c in _outline(view)]}


@tool(WRITES)
def add_view(
    orientation: Annotated[Literal["front", "back", "top", "bottom", "left", "right", "isometric", "trimetric", "dimetric", "flat_pattern"], Field(description="Standard model view, or flat_pattern for the flat blank of a sheet metal part (with bend lines and bend notes).")],
    model: Annotated[str | None, Field(description="Saved part or assembly (a path, or the name of an open document); default is the model of the first view on the sheet.")] = None,
    position: Annotated[list[float] | None, Field(description="View centre [x, y] in sheet mm; default is a free area of the sheet.")] = None,
    scale: Annotated[str | None, Field(description="View scale like '1:2'; default is the sheet scale.")] = None,
    configuration: Annotated[str | None, Field(description="Model configuration to show.")] = None,
    exploded: Annotated[bool, Field(description="Show an assembly exploded (its configuration needs an exploded_view).")] = False,
) -> dict:
    """Place a model view, an exploded assembly view or a sheet metal flat pattern view on the active drawing sheet
    (for example on a second sheet made with sheets(action='add'))."""
    doc = SW.active("drawing")
    drw = SW.drawing(doc)
    ratio = _scale(scale)
    mpath = _model_path(model) if model else _sheet_model(drw)
    _load_model(mpath)
    if orientation == "flat_pattern" and mpath.suffix.lower() != ".sldprt":
        raise SwError("A flat pattern view needs a sheet metal part.")
    if exploded and mpath.suffix.lower() != ".sldasm":
        raise SwError(f"{mpath.name} is a part; only an assembly can be shown exploded.")
    if configuration:
        configuration = _configuration(SW.app.GetOpenDocumentByName(str(mpath)), configuration)
    x, y = (mm(position[0]), mm(position[1])) if position else _free_spot(drw)
    if orientation == "flat_pattern":
        v = drw.CreateFlatPatternViewFromModelView3(str(mpath), configuration or "", x, y, 0, False, False)
        if v is None:
            raise SwError(f"SolidWorks could not make a flat pattern view of {mpath.name}; is it sheet metal?")
    else:
        v = drw.CreateDrawViewFromModelView3(str(mpath), _local_view_name(mpath, f"*{orientation.capitalize()}"), x, y, 0)
        if v is None:
            raise SwError(f"SolidWorks could not make a {orientation} view of {mpath.name}.")
    v = SW.cast(v, "IView")
    try:
        if configuration and orientation != "flat_pattern":
            _show_configuration(v, configuration)
        if exploded:
            _explode(v, True)
    except SwError:
        _delete(doc, v)
        raise
    if ratio:
        v.UseSheetScale = False
        v.ScaleDecimal = ratio[0] / ratio[1]
    doc.ForceRebuild3(True)
    note = _settle(drw, v, position)
    out = {**_view_result(v), "model": mpath.name, "configuration": v.ReferencedConfiguration or None, **note}
    return {**out, "exploded": True} if exploded else out


def _configuration(model: Any, wanted: str) -> str:
    """A configuration of a loaded model by name, in the model's own spelling."""
    model = SW.cast(model, "IModelDoc2")
    names = list(model.GetConfigurationNames() or []) if model is not None else []
    found = next((n for n in names if n.lower() == wanted.strip().lower()), None)
    if found is None:
        raise SwError(f"{Path(model.GetPathName()).name if model is not None else 'The model'} has no configuration '{wanted}'. "
                      f"Configurations: {', '.join(names)}.")
    return found


def _explode(view: Any, show: bool) -> None:
    """Show a view of an assembly exploded or collapsed."""
    if show and doc_kind(_view_model(view)) != "assembly":
        raise SwError(f"{view.Name} does not show an assembly, so there is nothing to explode.")
    view.ShowExploded(show)
    if bool(view.IsExploded()) is not show:
        raise SwError(f"SolidWorks did not show {view.Name} {'exploded' if show else 'collapsed'}; configuration '{view.ReferencedConfiguration}' of the "
                      "assembly needs an exploded view for that (activate the assembly and make one with exploded_view).")


def _show_configuration(view: Any, configuration: str) -> None:
    view.ReferencedConfiguration = configuration
    if view.ReferencedConfiguration != configuration:
        raise SwError(f"SolidWorks could not show configuration '{configuration}' in {view.Name}.")


@tool(DESTRUCTIVE)
def edit_view(
    view: Annotated[str, Field(description="View name from drawing_views.")],
    position: Annotated[list[float] | None, Field(description="Move the centre of the view's outline to [x, y] in sheet mm. Views aligned with it move along; a view that is itself aligned only moves in line with its parent, unless aligned=false.")] = None,
    scale: Annotated[str | None, Field(description="'1:2', 'sheet' (follow the sheet scale) or 'parent' (follow the parent view). Projected views and sections that follow this view change too.")] = None,
    configuration: Annotated[str | None, Field(description="Model configuration to show; the views projected or cut from this one follow.")] = None,
    display: Annotated[Literal["hidden_removed", "hidden_visible", "wireframe", "shaded", "shaded_edges"] | None, Field(description="Display style: hidden lines removed or shown dashed, wireframe, shaded without or with edges.")] = None,
    tangent_edges: Annotated[Literal["visible", "phantom", "hidden"] | None, Field(description="Tangent edges (where fillets run out): visible, phantom (thin, dash-dot) or hidden.")] = None,
    exploded: Annotated[bool | None, Field(description="Show an assembly exploded (its configuration needs an exploded_view) or collapsed.")] = None,
    aligned: Annotated[bool | None, Field(description="false: free the view from its parent so that it can go anywhere; true: put it back in line.")] = None,
    center_marks: Annotated[list[Literal["holes", "slots", "fillets"]] | None, Field(description="Add centre marks to what is seen end-on: ['holes', 'slots']. What has one already gets no second one.")] = None,
    centerlines: Annotated[list[str] | None, Field(description="Add centrelines to holes and cylinders seen from the side: ['all'] for the visible ones, or their faces ('face@x,y,z' in model mm), also hidden ones; the other holes of the same feature get theirs too.")] = None,
    alternate_position: Annotated[str | None, Field(description="Assembly: draw a second position over the view in phantom lines (a gear retracted, a door open), as another configuration of the model has it: the name of that configuration.")] = None,
    crop: Annotated[list[float] | list[list[float]] | bool | None, Field(description="Show only a part of the view, in sheet mm where the view stands now: a circle [x, y, radius] or a closed outline [[x, y], [x, y], [x, y], ...]. false shows the whole view again. Not for detail, broken and exploded views, nor for a view that a detail was made from.")] = None,
    delete: Annotated[bool, Field(description="Delete the view, with the sections and details made from it.")] = False,
) -> dict:
    """Change a view that is on the drawing: move, rescale, other configuration, display style, tangent edges, exploded,
    alignment, centre marks and centrelines, alternate position, crop, or delete it. Returns the view as it is now, what it overlaps, and which
    other views changed with it."""
    doc = SW.active("drawing")
    drw = SW.drawing(doc)
    v = _view(drw, view)
    changes = {"position": position, "scale": scale, "configuration": configuration, "display": display, "tangent_edges": tangent_edges, "exploded": exploded, "aligned": aligned,
               "center_marks": center_marks or None, "centerlines": centerlines or None, "alternate_position": alternate_position, "crop": crop}
    given = [k for k, x in changes.items() if x is not None]
    if delete:
        if given:
            raise SwError(f"delete=true removes the view; leave out {', '.join(given)}.")
        return _delete_view(doc, drw, v)
    if not given:
        raise SwError("Nothing to change: give position, scale, configuration, display, tangent_edges, exploded, aligned, center_marks, centerlines, alternate_position, crop or delete.")
    outline = _crop_outline(crop) if crop is not None else None
    if crop is not None and len(given) > 1:
        raise SwError("Crop in a call of its own: its places are those of the view as it stands now.")
    if position is not None and len(position) != 2:
        raise SwError("position is the centre of the view, [x, y] in sheet mm.")
    parent = _parent(v)
    follow = scale.strip().lower() if scale is not None else None
    ratio = _scale(scale) if follow not in ("sheet", "parent") else None
    if scale is not None and follow not in ("sheet", "parent") and ratio is None:
        raise SwError("scale is a ratio like '1:2', 'sheet' or 'parent'.")
    if parent is None and (follow == "parent" or aligned):
        raise SwError(f"{view} was not made from another view on this sheet, so it has no parent to {'take the scale of' if follow == 'parent' else 'align with'}.")
    if configuration:
        configuration = _configuration(_view_model(v), configuration)
    if alternate_position:
        alternate_position = _other_position(v, alternate_position, configuration)
    before = {row["name"]: {**row, **_view_facts(_view(drw, row["name"]))} for row in _views(drw)}
    was_configuration, was_exploded, was_tangent = v.ReferencedConfiguration, bool(v.IsExploded()), v.GetDisplayTangentEdges2()
    other = None
    with _undone(doc) as undo:
        if configuration:
            undo.append(lambda: _show_configuration(v, was_configuration))
            _show_configuration(v, configuration)
        if display:
            _set_display(v, display, undo)
        if tangent_edges:
            undo.append(lambda: v.SetDisplayTangentEdges2(was_tangent))
            v.SetDisplayTangentEdges2(getattr(SW.C, _TANGENTS[tangent_edges]))
            if v.GetDisplayTangentEdges2() != getattr(SW.C, _TANGENTS[tangent_edges]):
                raise SwError(f"SolidWorks did not set the tangent edges of {view} to {tangent_edges}.")
        if exploded is not None:
            undo.append(lambda: v.ShowExploded(was_exploded))
            _explode(v, exploded)
        if follow:
            _set_view_scale(v, follow, ratio, parent, drw, undo)
        if aligned is not None:
            undo.append(v.UseDefaultAlignment if v.GetAlignment() & SW.C.swViewAligned else v.RemoveAlignment)
            v.UseDefaultAlignment() if aligned else v.RemoveAlignment()
            if bool(v.GetAlignment() & SW.C.swViewAligned) is not aligned:
                raise SwError(f"SolidWorks did not {'align' if aligned else 'free'} {view}.")
        doc.ForceRebuild3(True)  # the outline has its new size only now
        if position is not None:
            undo.append(lambda was=list(v.Position)[:2]: _set_position(v, *was))
            _move_centre(v, mm(position[0]), mm(position[1]), parent)
            doc.ForceRebuild3(True)
        left = _crop(doc, drw, v, outline) if crop is not None else None
        if alternate_position:
            other = _show_position(doc, v, alternate_position)
            undo.append(lambda: _delete(doc, other))
        marks = _add_center_marks(doc, v, center_marks) if center_marks else []
        undo.append(lambda: _delete(doc, *marks) if marks else None)
        lines, without = _add_centerlines(doc, drw, v, centerlines) if centerlines else ([], [])
    after = {row["name"]: {**row, **_view_facts(_view(drw, row["name"]))} for row in _views(drw)}
    mine = after.pop(v.Name)  # a detail view has its scale in its name
    out: dict[str, Any] = {"view": mine.pop("name"), **mine}
    hit = _in_the_way(v, drw)
    if other is not None:  # a view of its own to SolidWorks, and it can reach further than the one it lies over
        after.pop(other.Name, None)
        out["alternate_position"] = {"configuration": alternate_position, "view": other.Name}
        hit = [n for n in dict.fromkeys(hit + _in_the_way(other, drw)) if n not in (v.Name, other.Name)]
    if also := [n for n, row in after.items() if before.get(n) != row]:
        out["also_changed"] = also
    if hit:
        out["overlaps"] = hit
        out["warning"] = f"The view overlaps {', '.join(hit)}; move it with position, or give it a smaller scale."
    if left:
        out["warning"] = f"{out['warning']} {left}" if hit else left
    notes = []
    if center_marks:
        out["center_marks"] = {"added": len(marks), "total": len(_center_marks(v))}
    if centerlines:
        out["centerlines"] = {"added": len(lines), "total": v.GetCenterLineCount()}
        if not out["centerlines"]["total"]:
            notes.append("No hole or cylinder is visible from the side in this view; name the face of a hidden one, or show hidden lines first.")
        elif without:
            out["centerlines"]["without"] = without
            notes.append(f"No centreline was made for {', '.join(without)}, not seen from the side in this view.")
        elif not lines:
            notes.append("No centreline was added: these have one already, or are not seen from the side in this view.")
    if mine["scale"] != before[view]["scale"] and _view_dims(v):
        notes.append("The dimensions kept their text size at the new scale; view_dimensions(arrange=true) puts them in order again.")
    if notes:
        out["note"] = " ".join(notes)
    return out


def _crop_outline(crop: Any) -> list[tuple[float, float]] | tuple[float, float, float] | None:
    """A checked crop in metres: the corners of an outline, or the centre and radius of a circle; None to show the view whole."""
    if crop is False:
        return None
    wanted = "crop is a circle [x, y, radius] or a closed outline [[x, y], [x, y], [x, y], ...] in sheet mm, or false."
    if not isinstance(crop, (list, tuple)):
        raise SwError(wanted)
    if len(crop) == 3 and all(isinstance(c, (int, float)) for c in crop):
        if crop[2] <= 0:
            raise SwError("The radius of the crop must be above 0.")
        return mm(crop[0]), mm(crop[1]), mm(crop[2])
    if not all(isinstance(p, (list, tuple)) and len(p) == 2 for p in crop):
        raise SwError(wanted)
    points = [(mm(p[0]), mm(p[1])) for p in crop]
    if len(points) > 3 and math.dist(points[0], points[-1]) < 1e-6:
        points.pop()  # closed by the caller
    if len(points) < 3 or any(math.dist(p, q) < 1e-6 for p, q in zip(points, points[1:] + points[:1])):
        raise SwError(wanted)
    sides = list(zip(points, points[1:] + points[:1]))
    if any(shapes.lines_cross(*a, *b) for i, a in enumerate(sides) for b in sides[:i]):
        raise SwError("The outline of the crop crosses itself.")
    return points


def _crop_meets(outline: list[tuple[float, float]] | tuple[float, float, float], box: tuple[float, float, float, float]) -> bool:
    """Whether a crop (see _crop_outline) has an area in common with a box of the sheet. Its corners, or the centre of its circle,
    can all lie outside: a strip across a shaft is drawn taller than the shaft."""
    from .tools_check import inside, upright

    x0, y0, x1, y1 = box
    if isinstance(outline, tuple):
        x, y, radius = outline
        return math.hypot(x - min(max(x, x0), x1), y - min(max(y, y0), y1)) < radius
    sides = list(zip(outline, outline[1:] + outline[:1]))
    x, y = (x0 + x1) / 2, (y0 + y1) / 2  # with no side in the box, all of it lies in the outline or none
    around = sum((a[1] > y) != (b[1] > y) and x < a[0] + (y - a[1]) * (b[0] - a[0]) / (b[1] - a[1]) for a, b in sides) % 2 == 1
    return around or any(inside(side, upright(*box), 0) > 0 for side in sides)


_REMOVE_CROP = 1389  # swCommands_Tools_Crop_Delete: Crop View, Remove Crop in the menu of a view


def _crop(doc: Any, drw: Any, v: Any, outline: list[tuple[float, float]] | tuple[float, float, float] | None) -> str | None:
    """Show only what lies in an outline of the sheet, or the whole view again (None). Returns a warning."""
    C = SW.C
    if outline is None:
        if not v.IsCropped():
            raise SwError(f"{v.Name} is not cropped; it shows the whole view already.")
        return _uncrop(doc, drw, v)
    if v.IsCropped():
        raise SwError(f"{v.Name} is cropped already; show it whole first with crop=false.")
    # an exploded view is cropped without an error, and shows nothing then
    if kind := "a detail view" if v.Type == C.swDrawingDetailView else "a broken view" if v.IsBroken() else "an exploded view" if v.IsExploded() else None:
        raise SwError(f"SolidWorks cannot crop {kind}: {v.Name}.")
    if v.GetDetailCircleCount():
        raise SwError(f"SolidWorks cannot crop {v.Name}, as a detail view was made from it. Crop a view first, and make the detail from the cropped view.")
    box = _outline(v)
    if not _crop_meets(outline, box):
        raise SwError(f"The crop does not touch {v.Name}, which covers {[round(to_mm(c), 1) for c in box]} on the sheet.")
    points = [(outline[0], outline[1])] if isinstance(outline, tuple) else outline

    def draw(sm: Any) -> list[Any]:
        at = [_view_sketch_xy(v, x, y) for x, y in points]
        if isinstance(outline, tuple):
            return [sm.CreateCircleByRadius(*at[0], 0, outline[2] / v.ScaleDecimal)]
        return [sm.CreateLine(*p, 0, *q, 0) for p, q in zip(at, at[1:] + at[:1])]

    with _sketching(doc, drw, v) as made:
        _sketched(doc, made, draw, "outline of the crop")
        code = v.Crop2(False, False, 3)
        doc.ClearSelection2(True)
        if code != C.swCropViewErrors_NoError or not v.IsCropped():
            raise SwError(f"SolidWorks did not crop {v.Name} ({const_name('swCropViewErrors_', code)}).")
    SW.rebuild(doc)
    return None


def _drawn_in(v: Any) -> list[Any]:
    """The segments of a view's own sketch."""
    sketch = v.GetSketch()
    return SW.cast_all((SW.cast(sketch, "ISketch").GetSketchSegments() if sketch is not None else None) or [], "ISketchSegment")


def _uncrop(doc: Any, drw: Any, v: Any) -> str | None:
    """Show a cropped view whole, and return a warning. The API has no call for it, only the command of the view's menu. That
    leaves the outline of the crop behind, drawn in the view, whose sketch does not tell of it before."""
    before = _drawn_in(v)
    doc.ClearSelection2(True)
    doc.Extension.SelectByID2(v.Name, "DRAWINGVIEW", 0, 0, 0, False, 0, None, 0)
    doc.Extension.RunCommand(_REMOVE_CROP, "")
    doc.ClearSelection2(True)
    if v.IsCropped():
        raise SwError(f"SolidWorks kept the crop of {v.Name}: remove it there (right-click the view, Crop View, Remove Crop).")
    if left := [s for s in _drawn_in(v) if not any(SW.app.IsSame(s, b) == 1 for b in before)]:
        drw.ActivateView(v.Name)
        try:
            _delete(doc, *left)
        finally:
            _to_the_sheet(drw)
    SW.rebuild(doc)
    if len(_drawn_in(v)) > len(before):
        return f"The outline of the crop stayed behind in {v.Name} as drawn lines: delete it in SolidWorks."
    return None


def _other_position(v: Any, wanted: str, configuration: str | None) -> str:
    """The configuration for an alternate position, by its own name. SolidWorks would make a new one for a name it does not
    know, and change the model by that."""
    model = _view_model(v)
    if doc_kind(model) != "assembly":
        raise SwError(f"{v.Name} does not show an assembly; an alternate position is another configuration of one.")
    wanted = _configuration(model, wanted)
    if wanted == (configuration or v.ReferencedConfiguration):
        raise SwError(f"{v.Name} shows configuration '{wanted}' already; name the one with the other position.")
    return wanted


def _show_position(doc: Any, v: Any, configuration: str) -> Any:
    """Draw another configuration over a view in phantom lines; returns the view SolidWorks makes for it."""
    model = _view_model(v)
    before = len(model.GetConfigurationNames() or [])
    doc.ClearSelection2(True)
    if not doc.Extension.SelectByID2(v.Name, "DRAWINGVIEW", 0, 0, 0, False, 0, None, 0):
        raise SwError(f"Could not select {v.Name}.")
    made = v.InsertAlternateView(configuration)
    doc.ClearSelection2(True)
    if made is None:
        raise SwError(f"SolidWorks did not draw {v.Name} in the position of configuration '{configuration}'.")
    made = SW.cast(made, "IView")
    if made.ReferencedConfiguration != configuration or len(model.GetConfigurationNames() or []) != before:
        _delete(doc, made)
        raise SwError(f"SolidWorks did not show configuration '{configuration}' as the other position.")
    return made


_MARKS = {"holes": "swAutoInsertCenterMarkType_Hole", "slots": "swAutoInsertCenterMarkType_Slots", "fillets": "swAutoInsertCenterMarkType_Fillets"}


def _center_marks(view: Any) -> list[tuple[str, tuple[float, float], Any]]:
    """(name, place on the sheet, annotation) of a view's centre marks. IView.GetCenterMarkCount answers 0 for them: it
    counts the marks of old SolidWorks versions, which were no annotations."""
    out = []
    mark = view.GetFirstCenterMark()
    while mark is not None:
        mark = SW.cast(mark, "ICenterMark")
        a = SW.cast(mark.GetAnnotation(), "IAnnotation")
        x, y = list(a.GetPosition())[:2]
        out.append((a.GetName(), (x, y), a))
        mark = mark.GetNext()
    return out


def _add_center_marks(doc: Any, view: Any, kinds: list[str]) -> list[Any]:
    """Centre marks on the holes, slots or fillets seen end-on in a view; returns the annotations added. SolidWorks puts a
    second mark on what has one already (a drawing template can add them by itself), and those are taken off again."""
    C = SW.C
    before = _center_marks(view)
    names, marked = {n for n, _, _ in before}, [(p, _attached(a)) for _, p, a in before]
    types = 0
    for kind in kinds:
        types |= getattr(C, _MARKS[kind])
    view.AutoInsertCenterMarks2(types, C.swCenterMark_ShowNoConnectLines, True, True, True, 0, 0, True, True, 0)
    added, again = [], []
    for name, place, a in _center_marks(view):
        if name not in names:
            edge = _attached(a)
            # by its edge as well as its place: one made before the view got another configuration stands half a millimetre off
            twin = any(math.dist(place, p) < 1e-4 or (edge is not None and e is not None and SW.app.IsSame(edge, e) == 1) for p, e in marked)
            (again if twin else added).append(a)
            marked.append((place, edge))
    if again:
        _delete(doc, *again)
    return added


def _add_centerlines(doc: Any, drw: Any, view: Any, refs: list[str]) -> tuple[list[Any], list[str]]:
    """Centrelines of cylindrical and conical faces seen from the side in a view, or ('all') of every one that is visible;
    returns the annotations added, and the faces named that cannot have one in this view. SolidWorks adds one for each hole of
    the feature a face belongs to, and none twice."""
    def lines() -> dict[str, Any]:
        found = [SW.cast(c.GetAnnotation(), "IAnnotation") for c in SW.cast_all(view.GetCenterLines() or [], "ICenterLine")]
        return {a.GetName(): a for a in found}

    before = lines()
    without = []
    try:
        with _as_shown(view) as model:
            for ref in refs:
                doc.ClearSelection2(True)
                if ref.strip().lower() == "all":
                    doc.Extension.SelectByID2(view.Name, "DRAWINGVIEW", 0, 0, 0, False, 0, None, 0)
                    drw.InsertCenterLine2()
                    continue
                ent = g.resolve(model, ref)
                surface = SW.cast(ent.obj.GetSurface(), "ISurface") if ent.kind == "face" else None
                if surface is None or not (surface.IsCylinder() or surface.IsCone()):
                    raise SwError(f"{ref} is not a cylindrical or conical face, which a centreline needs.")
                if not view.SelectEntity(ent.obj, False):
                    raise SwError(f"{ref} is not in {view.Name}.")
                had = lines()
                if drw.InsertCenterLine2() is not None or len(lines()) > len(had):
                    continue
                axis = list(surface.CylinderParams if surface.IsCylinder() else surface.ConeParams)[3:6]
                xf = g.placement(model, g.component_of(ref))
                if not had or not _from_the_side(view, xf.direction(axis) if xf else axis):  # else it has one, perhaps from another face named here
                    without.append(ref)
        if without and not lines():
            raise SwError(f"SolidWorks made no centreline for {', '.join(without)} in {view.Name}: it must be seen from the side there, not end-on.")
    except Exception:
        if new := [a for n, a in lines().items() if n not in before]:
            _delete(doc, *new)
        raise
    finally:
        doc.ClearSelection2(True)
    return [a for n, a in lines().items() if n not in before], without


def _from_the_side(view: Any, axis: list[float]) -> bool:
    """Whether a direction of the model lies in the plane of a view."""
    turn = list(SW.cast(view.ModelToViewTransform, "IMathTransform").ArrayData)
    return abs(sum(a * turn[3 * i + 2] for i, a in enumerate(axis))) < 1e-3


def _set_display(view: Any, display: str, undo: list[Any]) -> None:
    name, edges = _DISPLAYS[display]
    quality = bool(view.GetFacettedHlrDisplay()), bool(view.GetCThreadQuality())
    was = bool(view.GetUseParentDisplayMode()), view.GetDisplayMode2(), quality[0], bool(view.GetDisplayEdgesInShadedMode()), quality[1]
    undo.append(lambda: view.SetDisplayMode4(*was))
    view.SetDisplayMode4(False, getattr(SW.C, name), quality[0], edges, quality[1])
    if _display(view) != display:
        raise SwError(f"SolidWorks did not set {view.Name} to {display} (it shows {_display(view)}).")


def _set_view_scale(view: Any, follow: str, ratio: tuple[float, float] | None, parent: Any, drw: Any, undo: list[Any]) -> None:
    """Give a view its own scale, or let it follow the sheet's or its parent's."""
    was = view.UseSheetScale, view.UseParentScale, view.ScaleDecimal

    def back() -> None:
        if was[0]:
            view.UseSheetScale = 1
        elif was[1]:
            view.UseParentScale = True
        else:
            view.ScaleDecimal = was[2]

    undo.append(back)
    if follow == "sheet":
        view.UseSheetScale = 1
        n, d = list(SW.cast(drw.GetCurrentSheet(), "ISheet").GetProperties2())[2:4]
        want = n / d
    elif follow == "parent":
        view.UseParentScale = True
        want = parent.ScaleDecimal
    else:
        want = ratio[0] / ratio[1]
        view.ScaleDecimal = want
    if abs(view.ScaleDecimal - want) > 1e-6 * want:
        raise SwError(f"SolidWorks left {view.Name} at scale {view.ScaleDecimal:g} instead of {want:g}.")


@contextlib.contextmanager
def _undone(doc: Any) -> Iterator[list[Any]]:
    """For changes that belong together: what is put in the list yielded is called, the last one first, when one of them fails."""
    undo: list[Any] = []
    try:
        yield undo
    except Exception:
        for step in reversed(undo):
            with contextlib.suppress(Exception):
                step()
        doc.ForceRebuild3(True)
        raise


def _move_centre(view: Any, x: float, y: float, parent: Any) -> None:
    """Put the centre of a view's outline at a point on the sheet (metres)."""
    px, py = list(view.Position)[:2]
    dx, dy = _off_centre(view, x, y)
    _set_position(view, px + dx, py + dy)
    dx, dy = _off_centre(view, x, y)
    if math.hypot(dx, dy) <= 0.001:
        return
    near = [round(to_mm(x - dx), 1), round(to_mm(y - dy), 1)]
    _set_position(view, px, py)
    if view.GetAlignment() & SW.C.swViewAligned and parent is not None:
        raise SwError(f"{view.Name} is aligned with {parent.Name} and moves only in line with it; the nearest place there is {near}. Give that, "
                      f"pass aligned=false to put it anywhere, or move {parent.Name}, which takes it along.")
    raise SwError(f"SolidWorks moved {view.Name} to {near} only, so it was put back; its position may be locked.")


def _delete_view(doc: Any, drw: Any, v: Any) -> dict:
    def on_sheet() -> list[str]:
        return [row["name"] for row in _views(drw)]

    name, before = v.Name, on_sheet()
    tables = len(SW.cast(drw.GetFirstView(), "IView").GetTableAnnotations() or [])
    _delete(doc, v)
    doc.ForceRebuild3(True)
    left = on_sheet()
    if name in left:
        raise SwError(f"SolidWorks did not delete {name}.")
    out: dict[str, Any] = {"deleted": [n for n in before if n not in left], "views": left}
    if gone := tables - len(SW.cast(drw.GetFirstView(), "IView").GetTableAnnotations() or []):
        out["tables_deleted"] = gone
    return out


def _first_model(drw: Any) -> Any:
    """The model in the first view of the active sheet, or of another sheet when that shows none; None without any."""
    current = SW.cast(drw.GetCurrentSheet(), "ISheet").GetName()
    for name in [current] + [n for n in drw.GetSheetNames() or [] if n != current]:
        for v in SW.cast_all(SW.cast(drw.Sheet(name), "ISheet").GetViews() or [], "IView"):
            if v.ReferencedDocument is not None:
                return _view_model(v)
    return None


def _sheet_model(drw: Any) -> Path:
    """File of the first model the drawing shows, looking on the active sheet first."""
    model = _first_model(drw)
    if model is None:
        raise SwError("The drawing shows no model yet; pass model=<part or assembly path>.")
    return Path(model.GetPathName())


@tool(WRITES)
def projected_view(
    view: Annotated[str, Field(description="Parent view name.")],
    direction: Annotated[Literal["left", "right", "above", "below"], Field(description="Where the new view goes relative to the parent; the projection follows the sheet's first or third angle setting.")],
    gap: Annotated[float, Field(description="Gap between the views in sheet mm.")] = 15.0,
) -> dict:
    """Projected view from an existing view, aligned with it."""
    doc = SW.active("drawing")
    drw = SW.drawing(doc)
    parent = _view(drw, view)
    x0, y0, x1, y1 = _outline(parent)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    gp = mm(gap)
    x, y = {"left": (x0 - gp - (x1 - x0) / 2, cy), "right": (x1 + gp + (x1 - x0) / 2, cy),
            "above": (cx, y1 + gp + (y1 - y0) / 2), "below": (cx, y0 - gp - (y1 - y0) / 2)}[direction]
    doc.ClearSelection2(True)
    if not doc.Extension.SelectByID2(view, "DRAWINGVIEW", 0, 0, 0, False, 0, None, 0):
        raise SwError(f"Could not select {view}.")
    v = drw.CreateUnfoldedViewAt3(x, y, 0, False)
    doc.ClearSelection2(True)
    if v is None:
        raise SwError(f"SolidWorks could not project a view from {view}.")
    v = SW.cast(v, "IView")
    def beside(box: tuple) -> None:
        """Move the view, staying aligned, to the gap outside of a box."""
        if direction == "right":
            _move_outline(v, left=box[2] + gp)
        elif direction == "left":
            _move_outline(v, right=box[0] - gp)
        elif direction == "above":
            _move_outline(v, bottom=box[3] + gp)
        else:
            _move_outline(v, top=box[1] - gp)

    beside((x0, y0, x1, y1))  # it was placed as if it had the parent's size
    for _ in range(10):  # slide it further out while it overlaps another view, a table, a note or the title block
        a = _outline(v)
        hits = [b for b in _taken_boxes(drw, v.Name) if _overlap(a, b)]
        if not hits:
            break
        beside((min(b[0] for b in hits), min(b[1] for b in hits), max(b[2] for b in hits), max(b[3] for b in hits)))
    out = _view_result(v)
    o, area = _outline(v), _drawing_area(drw)
    if o[0] < area[0] - 1e-4 or o[1] < area[1] - 1e-4 or o[2] > area[2] + 1e-4 or o[3] > area[3] + 1e-4:
        out["warning"] = "The projected view runs past the border on its projection line; use a smaller gap, move or rescale it or its parent with edit_view, or use a larger sheet."
    return out


@tool(WRITES)
def detail_view(
    view: Annotated[str, Field(description="Parent view name.")],
    center: Annotated[list[float], Field(description="Centre of the detail circle as a model point [x, y, z] in mm (a feature visible in the parent view).")],
    radius: Annotated[float, Field(gt=0, description="Radius of the detail circle in model mm.")],
    scale: Annotated[str, Field(description="Detail view scale, e.g. '2:1' or '5:1'.")] = "2:1",
    label: Annotated[str | None, Field(description="Detail label letter; default is the next letter free on all sheets, from B.")] = None,
    position: Annotated[list[float] | None, Field(description="Detail view centre [x, y] in sheet mm; default is a free area.")] = None,
) -> dict:
    """Enlarged detail view of a circular region of a view (small features, thread runouts, edge breaks)."""
    doc = SW.active("drawing")
    drw = SW.drawing(doc)
    C = SW.C
    parent = _view(drw, view)
    n, d = _scale(scale) or (2.0, 1.0)
    label = _new_label(drw, label, "B")
    sx, sy = _view_sketch_xy(parent, *_region(parent, center, radius))
    x, y = (mm(position[0]), mm(position[1])) if position else _free_spot(drw)
    with _sketching(doc, drw, parent) as made:
        _sketched(doc, made, lambda sm: [sm.CreateCircleByRadius(sx, sy, 0, mm(radius))], "detail circle")  # view-sketch space is model-sized
        v = drw.CreateDetailViewAt4(x, y, 0, C.swDetViewSTANDARD, n, d, label, C.swDetCircleCIRCLE, True, False, False, 5)
        doc.ClearSelection2(True)
        if v is None:
            raise SwError("SolidWorks could not create the detail view; check that the centre lies on the part as seen in the view.")
    v = SW.cast(v, "IView")
    doc.ForceRebuild3(True)
    note = _settle(drw, v, position)
    if not v.GetPolylines7(0, None)[0]:
        blank = f"The detail shows no edge of the part around {center}; delete it with edit_view(delete=true) unless that is what you want."
        note["warning"] = f"{blank} {note.get('warning', '')}".strip()
    return {**_view_result(v), "label": _label(v) or label, **note}


@tool(WRITES)
def auxiliary_view(
    view: Annotated[str, Field(description="Parent view name.")],
    edge: Annotated[str, Field(description="Model edge seen as a line in the parent view; the new view looks perpendicular to it ('edge@x,y,z' in model mm).")],
    label: Annotated[str | None, Field(description="View label letter; default is the next letter free on all sheets, from C.")] = None,
    flip: Annotated[bool, Field(description="Look at the edge from the other side.")] = False,
    position: Annotated[list[float] | None, Field(description="View centre [x, y] in sheet mm (off the projection line the view loses its alignment); default is a free area on that line.")] = None,
) -> dict:
    """Auxiliary view looking square onto an inclined face, perpendicular to an edge in the parent view."""
    doc = SW.active("drawing")
    drw = SW.drawing(doc)
    parent = _view(drw, view)
    label = _new_label(drw, label, "C")
    x, y = (mm(position[0]), mm(position[1])) if position else _free_spot(drw)
    with _as_shown(parent) as model:
        ent = g.resolve(model, edge)
        if ent.kind != "edge":
            raise SwError(f"{edge} is not an edge.")
        doc.ClearSelection2(True)
        if not parent.SelectEntity(ent.obj, False):
            raise SwError(f"{edge} is not visible in {view}.")
        v = drw.CreateAuxiliaryViewAt2(x, y, 0, False, label, True, flip)
        doc.ClearSelection2(True)
    if v is None:
        raise SwError("SolidWorks could not create the auxiliary view; the edge must appear as a straight line in the parent view.")
    v = SW.cast(v, "IView")
    if position:  # SolidWorks keeps the view on its projection line whatever the position is
        out = {}
        dx, dy = _off_centre(v, x, y)
        if math.hypot(dx, dy) > 0.001:
            v.RemoveAlignment()
            dx, dy = _off_centre(v, x, y)
            px, py = list(v.Position)[:2]
            _set_position(v, px + dx, py + dy)
            out["aligned"] = False
        out.update(_settle(drw, v, position))
    else:  # the view stays aligned with its parent, so slide it out along that line until it is clear
        out = _slide_clear(drw, v, parent)
    return {**_view_result(v), **out, "label": _label(v) or label}


def _off_centre(view: Any, x: float, y: float) -> tuple[float, float]:
    """How far the point is from the centre of a view's outline."""
    x0, y0, x1, y1 = _outline(view)
    return x - (x0 + x1) / 2, y - (y0 + y1) / 2


def _slide_clear(drw: Any, v: Any, parent: Any, gap: float = 0.008) -> dict:
    """Move a view aligned to its parent outward along the line between their centres until it overlaps nothing
    on the sheet; warn if that takes it off the sheet."""
    def centre(view: Any) -> tuple[float, float]:
        o = _outline(view)
        return (o[0] + o[2]) / 2, (o[1] + o[3]) / 2

    (px, py), (cx, cy) = centre(parent), centre(v)
    d = math.hypot(cx - px, cy - py)
    if d < 1e-6:
        return {}
    ux, uy = (cx - px) / d, (cy - py) / d
    start = list(v.Position)[:2]
    others, area = _taken_boxes(drw, v.Name), _drawing_area(drw)
    for _ in range(60):
        o = _outline(v)
        if o[0] < area[0] or o[1] < area[1] or o[2] > area[2] or o[3] > area[3]:
            break
        if not any(_overlap(o, b, gap) for b in others):
            return {}
        x, y = list(v.Position)[:2]
        _set_position(v, x + ux * 0.01, y + uy * 0.01)
    # no room along the projection line: break the alignment (as drafting practice allows) and use free space near the parent
    _set_position(v, *start)
    v.RemoveAlignment()
    o = _outline(v)
    vw, vh = o[2] - o[0], o[3] - o[1]
    spot = _free_box(area, vw, vh, others, (cx - vw / 2, cy + vh / 2), gap=gap)
    if spot is None:
        return {"warning": "There is no free space on the sheet for the view; move or rescale the views with edit_view, or use a larger sheet."}
    x, y = list(v.Position)[:2]
    _set_position(v, x + spot[0] - o[0], y + spot[1] - o[3])
    return {"aligned": False, "note": "No room along the projection line, so the view was placed unaligned (its view arrow and label identify it)."}


@tool(WRITES, changes=lambda a: a["action"] != "list")
def sheets(
    action: Annotated[Literal["list", "add", "activate"], Field(description="list the sheets, add one (it becomes active), or activate one.")] = "list",
    name: Annotated[str | None, Field(description="Sheet name (add, activate).")] = None,
    size: Annotated[str, Field(description="Paper size for a new sheet: A4, A4V, A3, A2, A1, A0, A, AV, B, C, D, E.")] = "A3",
    scale: Annotated[str, Field(description="Sheet scale for a new sheet, e.g. '1:1'.")] = "1:1",
    sheet_format: Annotated[str | None, Field(description="add: border and title block, as in create_drawing (iso, ansi, din, jis, bsi, gb or a .slddrt file).")] = None,
) -> dict:
    """Sheets of the active drawing: list, add (for flat patterns, details or parts lists) or activate."""
    doc = SW.active("drawing")
    drw = SW.drawing(doc)
    C = SW.C
    names = list(drw.GetSheetNames() or [])
    if action != "list" and not name:
        raise SwError(f"{action} needs a sheet name.")
    if action == "add":
        if name in names:
            raise SwError(f"A sheet named '{name}' already exists.")
        n, d = _scale(scale) or (1.0, 1.0)
        first_angle = bool(list(SW.cast(drw.GetCurrentSheet(), "ISheet").GetProperties2())[4])
        paper = paper_size(size)
        template = getattr(C, "swDwgTemplate" + const_name("swDwgPaper", paper))
        fmt = _format_file(sheet_format, size) if sheet_format else None
        before = SW.cast(drw.GetCurrentSheet(), "ISheet").GetName()
        if not drw.NewSheet4(name, paper, template, n, d, first_angle, "", 0, 0, "", 0, 0, 0, 0, 0, 0):
            raise SwError(f"SolidWorks could not add sheet '{name}'.")
        drw.ActivateSheet(name)
        if fmt is not None:
            try:
                _apply_format(doc, drw, fmt, size)
            except Exception:  # not a sheet without its format, which would also hold the name
                drw.ActivateSheet(before)
                doc.ClearSelection2(True)
                doc.Extension.SelectByID2(name, "SHEET", 0, 0, 0, False, 0, None, 0)
                doc.Extension.DeleteSelection2(0)
                raise
            model = None
            for sheet_name in drw.GetSheetNames() or []:  # the drawing's model, from any sheet's views
                for v in SW.cast(drw.Sheet(sheet_name), "ISheet").GetViews() or []:
                    model = model or SW.cast(v, "IView").ReferencedDocument
            _link_drawing_number(drw, model)
    elif action == "activate":
        if name not in names:
            raise SwError(f"No sheet named '{name}'. Sheets: {names}")
        drw.ActivateSheet(name)
    w, h = _sheet_size(drw)
    return {"sheets": list(drw.GetSheetNames() or []), "active": SW.cast(drw.GetCurrentSheet(), "ISheet").GetName(),
            "sheet_mm": [round(to_mm(w), 1), round(to_mm(h), 1)]}


def _table_template(name: str) -> str:
    """A table template shipped with SolidWorks (lang/<language>/...)."""
    p = Path(SW.app.GetExecutablePath()) / "lang" / SW.app.GetCurrentLanguage() / name
    if not p.exists():
        raise SwError(f"Table template {p} was not found; pass template= with a path to a table template.")
    return str(p)


def _overlap(a: tuple, b: tuple, gap: float = 0.0) -> bool:
    return a[0] < b[2] + gap and b[0] < a[2] + gap and a[1] < b[3] + gap and b[1] < a[3] + gap


def _table_corner(ta: Any) -> tuple[float, float]:
    """Where a table's position point sits on it, as fractions of its width and height from the bottom left:
    the corner of its anchor type (a revision block is held by its top right, a general table by its top left)."""
    return {1: (0.0, 1.0), 2: (1.0, 1.0), 3: (0.0, 0.0), 4: (1.0, 0.0)}.get(ta.AnchorType, (0.0, 1.0))


def _table_size(ta: Any) -> tuple[float, float]:
    return sum(ta.GetColumnWidth(i) for i in range(ta.ColumnCount)), sum(ta.GetRowHeight(i) for i in range(ta.RowCount))


def _free_box(area: tuple[float, float, float, float], bw: float, bh: float, taken: list[tuple], goal: tuple[float, float],
              gap: float = 0.004, step: float = 0.0025) -> tuple[float, float] | None:
    """Top-left corner (metres) nearest goal for a bw x bh box inside area (x0, y0, x1, y1), clear of the taken boxes."""
    best = None
    x = area[0] + (goal[0] - area[0]) % step  # the grid runs through the goal, so a spot in line with it is exact
    while x + bw <= area[2] + 1e-9:
        y = area[1] + bh + (goal[1] - area[1] - bh) % step
        while y <= area[3] + 1e-9:
            if not any(_overlap((x, y - bh, x + bw, y), t, gap) for t in taken):
                d = math.hypot(x - goal[0], y - goal[1])
                if best is None or d < best[0]:
                    best = (d, x, y)
            y += step
        x += step
    return best[1:] if best else None


def _table_box(ta: Any) -> tuple[float, float, float, float] | None:
    """Sheet box (metres) of a table; None for one held by a sheet format anchor (SolidWorks reports those at 0, 0)."""
    if ta.Anchored:
        return None
    x, y = list(SW.cast(ta.GetAnnotation(), "IAnnotation").GetPosition())[:2]
    w, h = _table_size(ta)
    fx, fy = _table_corner(ta)
    x0, y0 = x - fx * w, y - fy * h
    return (x0, y0, x0 + w, y0 + h)


def _place_table(drw: Any, ta: Any, kind: str) -> tuple[float, float]:
    """Move a table (inserted with its top-left corner as the anchor point) to free space on the sheet: clear of
    views, other tables and the title block, inside the border. Revision blocks go towards the top right, other
    tables towards the bottom right just above the title block. Returns the top-left corner (metres)."""
    box = _table_box(ta)
    tw, th = box[2] - box[0], box[3] - box[1]
    taken = _view_boxes(drw) + _fixed_boxes(drw, table=ta)
    tb = _title_block(drw)
    gap = 0.004
    area = _drawing_area(drw)
    if kind == "revision":
        goal = (area[2] - tw, area[3])
    elif tb:
        goal = (tb[2] - tw, tb[3] + gap + th)
    else:
        goal = (area[2] - tw, area[1] + th)
    spot = _free_box(area, tw, th, taken, goal, gap)
    if spot is None:
        raise SwError(f"There is no free space of {to_mm(tw):.0f} x {to_mm(th):.0f} mm on the sheet for the table; give position=, "
                      "or add a sheet with sheets(action='add').")
    x, y = spot  # top-left corner; the table is moved by its own anchor corner
    fx, fy = _table_corner(ta)
    if not SW.cast(ta.GetAnnotation(), "IAnnotation").SetPosition2(x + fx * tw, y - th + fy * th, 0):
        raise SwError("SolidWorks could not move the table.")
    return x, y


def _annotation_box(a: Any, whole: bool = False) -> tuple[float, float, float, float] | None:
    """Sheet box (metres) of a datum symbol or feature control frame: its texts and the frame lines around them,
    leaving out the leader or stem that runs to the feature. whole=True takes every line as well (a dimension's
    extension and dimension lines and arrows), for an annotation that others must keep clear of."""
    dd = SW.cast(a.GetDisplayData(), "IDisplayData")
    if dd is None or not dd.GetTextCount():
        return None
    import re

    texts = []
    for i in range(dd.GetTextCount()):
        x, y = list(dd.GetTextPositionAtIndex(i))[:2]
        size = dd.GetTextHeightAtIndex(i)
        chars = len(re.sub(r"<[^>]*>", "#", dd.GetTextAtIndex(i) or ""))  # a <SYMBOL> tag draws one glyph
        texts.append((x, y, size, x + max(chars, 1) * 0.62 * size))
    tx0, tx1 = min(t[0] for t in texts), max(t[3] for t in texts)
    ty0, ty1 = min(t[1] for t in texts), max(t[1] + t[2] for t in texts)
    band = 0.004
    xs, ys = [tx0, tx1], [ty0, ty1]
    for i in range(dd.GetLineCount()):
        ln = list(dd.GetLineAtIndex3(i))
        for x, y in ((ln[4], ln[5]), (ln[7], ln[8])):
            if whole or (tx0 - band <= x <= tx1 + band and ty0 - band <= y <= ty1 + band):
                xs.append(x)
                ys.append(y)
    return min(xs), min(ys), max(xs), max(ys)


def _leader_lines(a: Any) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """The straight pieces of an annotation's leaders on the sheet (metres)."""
    points = [list(a.GetLeaderPointsAtIndex(i) or []) for i in range(a.GetLeaderCount())]
    return [((p[k], p[k + 1]), (p[k + 3], p[k + 4])) for p in points for k in range(0, len(p) - 5, 3)]


def _attached(a: Any) -> Any:
    """The model entity an annotation points at, or None."""
    return next((e for e in a.GetAttachedEntities3() or [] if e is not None), None)


def _copies(items: list[tuple[str, str, Any]], same: Any) -> list[int]:
    """Indices of the annotations that repeat one already shown in another view. `items` are (view, type and text, the
    model entity it points at or None), `same` compares two entities. Two features can carry the same text, so a copy is
    told by its entity; without one, the second of a text in one view can only be a copy of the second in another."""
    shown: list[tuple[str, Any, set[str]]] = []  # text, entity, views that have it
    out = []
    for i, (view, text, entity) in enumerate(items):
        twin = next((s for s in shown if s[0] == text and view not in s[2] and
                     (entity is None or s[1] is None or same(entity, s[1]))), None)
        if twin is None:
            shown.append((text, entity, {view}))
        else:
            twin[2].add(view)
            out.append(i)
    return out


def _gdt_annotations(drw: Any) -> list[tuple[Any, Any, str]]:
    """(view, annotation, type and text) for every datum symbol and feature control frame shown on the sheet, in view order."""
    C = SW.C
    out = []
    v = SW.cast(drw.GetFirstView(), "IView").GetNextView()
    while v is not None:
        v = SW.cast(v, "IView")
        for a in SW.cast_all(v.GetAnnotations() or [], "IAnnotation"):
            t = a.GetType()
            if t in (C.swDatumTag, C.swGTol) and a.Visible != C.swAnnotationHidden:
                dd = SW.cast(a.GetDisplayData(), "IDisplayData")
                text = "|".join(dd.GetTextAtIndex(i) for i in range(dd.GetTextCount())) if dd is not None else ""
                out.append((v, a, f"{t}:{text}"))
        v = v.GetNextView()
    return out


def _pointed_place(a: Any) -> tuple[float, float] | None:
    """What an annotation's leader points at, on the sheet (metres): the place of its arrow head, or the middle between the
    two of a diameter; without a head the end of its leader."""
    data = SW.cast(a.GetDisplayData(), "IDisplayData")
    heads = [list(data.GetArrowHeadAtIndex2(i))[:2] for i in range(data.GetArrowHeadCount())] if data is not None else []
    heads = heads or [line[1] for line in _leader_lines(a)[-1:]]
    return (sum(h[0] for h in heads) / len(heads), sum(h[1] for h in heads) / len(heads)) if heads else None


@dataclasses.dataclass
class _Standing:
    """An annotation as it stands on the sheet."""

    view: Any
    annotation: Any
    names: dict[str, str]  # the view's dimensions by the names of their annotations
    drawn: Any  # its texts and lines, as tools_check measures them
    points_at: tuple[float, float] | None = None  # for a text whose leader can come from anywhere: where it ends

    def at(self) -> list[float]:
        return list(self.annotation.GetPosition())[:2]

    def shift(self, dx: float, dy: float) -> bool:
        """Move it on the sheet, and measure it again: a dimension's text re-flows along its leader."""
        from .tools_check import _item

        x, y = self.at()
        if not self.annotation.SetPosition2(x + dx, y + dy, 0):
            return False
        now = _item(self.view.Name, self.annotation, self.names)
        if now is not None and now.boxes:
            self.drawn = now
        return True

    def keep_clear(self) -> tuple[float, float, float, float]:
        """What others leave free: all of a dimension that stays with its rows, and the text of what has a leader."""
        return self.drawn.reach if self.drawn.thin or not self.drawn.boxes else self.drawn.text()

    def title(self) -> str:
        return self.names.get(self.annotation.GetName()) or _shown_text(self.annotation).replace("\n", " ")


def _standing(drw: Any) -> list[_Standing]:
    """The annotations of the views on the sheet that draw something and are not hidden."""
    from .tools_check import _item

    out = []
    for v in _sheet_views(drw):
        names = {SW.cast(dd.GetAnnotation(), "IAnnotation").GetName(): n for n, dd, _ in _view_dims(v)}
        for a in SW.cast_all(v.GetAnnotations() or [], "IAnnotation"):
            if a.Visible != SW.C.swAnnotationHidden and (item := _item(v.Name, a, names)) is not None and item.drawn:
                out.append(_Standing(v, a, names, item))
    return out


def _crossings(labels: list[_Standing], standing: list[_Standing]) -> list[list[str]]:
    """Which leaders of labels cross another leader or a dimension line on the sheet, by name and text."""
    from .tools_check import crossing

    mine = {id(s) for s in labels}
    pairs = [(a, b) for i, b in enumerate(standing) for a in standing[:i] if id(a) in mine or id(b) in mine]
    return [[a.title(), b.title()] for a, b in pairs if any(crossing(s, t) for s in a.drawn.leaders for t in b.drawn.leaders)]


def _label_columns(labels: list[_Standing], standing: list[_Standing], area: tuple, taken: list[tuple]) -> bool:
    """Stand texts with leaders beside their view, in the order of what they point at and where their leaders cross the fewest
    lines (shapes.place_labels), outside the rows of dimensions there. What has no room stays where it is; returns whether all
    have a place."""
    from .tools_check import bounds, upright

    def through(boxes: Iterable[Any]) -> list[tuple]:
        """The diagonals of boxes: a leader that runs through one crosses one of them."""
        return [(b[i], b[i + 2]) for b in boxes for i in (0, 1)]

    def size(s: _Standing, level: bool) -> tuple[float, float]:
        """Width and height of a text, as it is or level."""
        b = s.drawn.text()
        if level:
            (x0, y0), (x1, y1) = s.drawn.boxes[0][:2]  # along the text
            turn = math.atan2(y1 - y0, x1 - x0)
            b = bounds([(x * math.cos(turn) + y * math.sin(turn), y * math.cos(turn) - x * math.sin(turn)) for box in s.drawn.boxes for x, y in box])
        return b[2] - b[0], b[3] - b[1]

    mine = {id(s) for s in labels}
    rest = [s for s in standing if id(s) not in mine]
    lines = [line for s in rest if s.drawn.thin for line in s.drawn.leaders]  # dimension lines
    walls = through(b for s in rest for b in s.drawn.boxes) + [line for s in rest if not s.drawn.thin for line in s.drawn.leaders]
    sheet, taken = taken, taken + [s.keep_clear() for s in rest]
    without = 0
    for view in {s.view.Name: s.view for s in labels}.values():
        here = {str(i): s for i, s in enumerate(labels) if s.view.Name == view.Name}
        o = _outline(view)
        rows = [r for s in rest if s.view.Name == view.Name and s.drawn.kind == "dimension" and s.drawn.thin and (r := s.drawn.reach)[1] < o[3] and r[3] > o[1]]
        grown = min([o[0], *(r[0] for r in rows)]), o[1], max([o[2], *(r[2] for r in rows)]), o[3]
        others = through(upright(*b) for b in sheet if math.dist(b, o) > 1e-6)  # the other views, the title block, the tables
        for level in (True, False):  # ISO writes a text along its leader, steep on the view and nearly level beside it
            items = [(n, s.points_at, *size(s, level)) for n, s in here.items()]
            spots = shapes.place_labels(items, grown, area, taken, lines=lines, walls=walls + others)
            for n, (x, y) in spots.items():
                for _ in range(2):  # the text's own reference point differs by kind, and it re-flows along its leader
                    b = here[n].drawn.text()
                    if math.hypot(x - b[0], y - b[1]) < 2e-4 or not here[n].shift(x - b[0], y - b[1]):
                        break
        without += len(here) - len(spots)
        taken += [s.drawn.text() for s in here.values()]
        walls += through(b for s in here.values() for b in s.drawn.boxes) + [line for s in here.values() for line in s.drawn.leaders]
    return not without


def _tidy_annotations(doc: Any, drw: Any, hide_copies: bool = False, view: str | None = None, only: set[str] | None = None) -> dict:
    """Move texts that overlap or cross something: diameter and radius dimensions and feature control frames to columns beside
    their view (see _label_columns), and what then still lies on a view, on another text, under a line, on the title block or
    outside the drawing area to the nearest free place, datum symbols and balloons too. A text that stands well stays: somebody
    may have put it there. Linear dimensions and notes only move when they are outside the drawing area.

    `view` limits it to the annotations of one view, `only` to those of these names, which are not put in columns. With
    hide_copies (after importing the model's annotations, when SolidWorks puts one in each view that can show it) each is first
    left in one view only, an orthographic one if there is one, and nobody has placed any yet: a view with one label in trouble
    gets all of them in columns."""
    from . import tools_check as tc

    C = SW.C
    found = _gdt_annotations(drw)
    hidden = 0
    if hide_copies:
        iso = {v.Name for v, _, _ in found if _orientation(v) in ("*Isometric", "*Trimetric", "*Dimetric")}
        found.sort(key=lambda r: r[0].Name in iso)  # orthographic views first, sheet order kept
        copies = set(_copies([(v.Name, key, _attached(a)) for v, a, key in found], lambda p, q: SW.app.IsSame(p, q) == 1))
        for i in copies:  # imported model annotations cannot be deleted from a view, only hidden there
            a = found[i][1]
            a.Visible = C.swAnnotationHidden
            hidden += a.Visible == C.swAnnotationHidden
        found = [r for i, r in enumerate(found) if i not in copies]
    area, fixed, views = _drawing_area(drw), _fixed_boxes(drw), _sheet_views(drw)
    outlines = [_outline(v) for v in views]
    model = functools.cache(lambda i: tc.upright(*tc.drawn_box(views[i])))  # an outline has some air round what is drawn

    def off_sheet(s: _Standing) -> bool:
        b = s.drawn.text()
        return b[0] < area[0] - tc.SKIN or b[1] < area[1] - tc.SKIN or b[2] > area[2] + tc.SKIN or b[3] > area[3] + tc.SKIN

    def on_sheet_things(s: _Standing) -> bool:
        return any(tc.depth(b, tc.upright(*f)) > tc.SKIN for b in s.drawn.boxes for f in fixed)

    def trouble(s: _Standing) -> int:
        """2 for a text that is covered or outside, 1 for a leader that crosses something, 0 for a text that stands well."""
        if off_sheet(s) or on_sheet_things(s) or any(_overlap(s.drawn.text(), o) and any(tc.depth(b, model(i)) > tc.SKIN for b in s.drawn.boxes) for i, o in enumerate(outlines)):
            return 2
        return tc.burden(s.drawn, [o.drawn for o in standing if o is not s])

    def score() -> tuple[int, int, int]:
        """Texts that are covered or outside, then leaders that cross another one or a text, and then dimension lines as well."""
        met = [o for s in moving for o in standing if o is not s and tc.meets(s.drawn, o.drawn)]
        return sum(trouble(s) == 2 for s in moving), sum(not o.drawn.thin for o in met), len(met)

    standing = _standing(drw)
    asked = [s for s in standing if s.drawn.boxes and view in (None, s.view.Name) and (only is None or s.annotation.GetName() in only)]
    moving = []
    for s in asked:
        kind = s.annotation.GetType()
        radial = kind == C.swDisplayDimension and SW.cast(s.annotation.GetSpecificAnnotation(), "IDisplayDimension").GetType() in (C.swDiameterDimension, C.swRadialDimension)
        if s.drawn.kind == "label" or radial or s.drawn.kind in ("dimension", "note") and off_sheet(s):
            moving.append(s)
        if (radial or kind == C.swGTol) and only is None and _orientation(s.view) not in ("*Isometric", "*Trimetric", "*Dimetric"):
            s.points_at = _pointed_place(s.annotation)
    start = [(s, s.at()) for s in moving]
    labels = [s for s in moving if s.points_at]
    troubled = [s for s in labels if trouble(s)]
    if hide_copies:
        in_trouble = {s.view.Name for s in troubled}
        troubled = [s for s in labels if s.view.Name in in_trouble]
    if troubled:
        before = score()
        _label_columns(troubled, standing, area, outlines + fixed)
        if score() >= before:  # no better than it was: everything back
            for s, was in start:
                if math.dist(now := s.at(), was) > 1e-9:
                    s.shift(was[0] - now[0], was[1] - now[1])
    for _ in range(3):  # a dimension's text re-flows along its leader when moved, so measure again and retry
        changed = False
        for s in moving:
            if trouble(s) < 2:
                continue
            b = s.drawn.text()
            others = outlines + fixed + [o.keep_clear() for o in standing if o is not s]
            spot = _free_box(area, b[2] - b[0], b[3] - b[1], others, (b[0], b[3]), gap=0.003)
            if spot is not None and s.shift(spot[0] - b[0], spot[1] - b[3]):
                changed = True
        if not changed:
            break
    doc.GraphicsRedraw2()
    movable = {id(s) for s in moving}
    stuck = [s.title() for s in asked if (trouble(s) == 2 if id(s) in movable else on_sheet_things(s))]
    out: dict[str, Any] = {"gdt_annotations": sum(view in (None, v.Name) for v, _, _ in found), "duplicates_removed": hidden,
                           "moved": sum(math.dist(s.at(), was) > 1e-4 for s, was in start), "clear": not stuck}
    if stuck:
        out["no_room"] = stuck
    if labels:
        out["crossings"] = _crossings(labels, standing)
    return out


def _without_room(tidy: dict | None, told: list[str] | None = None) -> str:
    """What to say of the texts that _tidy_annotations found no place for, without those told already."""
    names = [n for n in dict.fromkeys((tidy or {}).get("no_room", [])) if n not in (told or [])]
    if not names:
        return ""
    return (f"There is no free place for {', '.join(names)}: still on a view, on another text or line, on the title block or a table, or past the border. "
            "Move them with view_dimensions(move=...) or in SolidWorks, or make room with a smaller scale or a larger sheet.")


def _table_place_result(drw: Any, ta: Any, kind: str, position: list[float] | None) -> dict:
    if position is None:
        _place_table(drw, ta, kind)
    box = _table_box(ta)
    return {"box_mm": [round(to_mm(c), 1) for c in box]} if box else {}


def _bom_part_number_property(asm: Any, bom_type: str = "parts") -> str | None:
    """The custom property most of the models in a BOM keep their part number in, if they have one."""
    parts = {}  # by file and configuration, as a BOM lists them
    for comp in g.components(asm):
        if bom_type == "top_level" and "/" in comp.Name2:
            continue
        m = comp.GetModelDoc2()
        if m is not None and (bom_type != "parts" or doc_kind(SW.cast(m, "IModelDoc2")) == "part"):
            key = (comp.GetPathName(), comp.ReferencedConfiguration or "")
            if key not in parts:
                parts[key] = _part_number_property(m, key[1])
    found = [p for p in parts.values() if p]
    return max(found, key=found.count) if found else None


def _bom_part_numbers(ta: Any, bt: Any, prop: str) -> dict:
    """Show part numbers from a custom property in the BOM's PART NUMBER column instead of file names, unless most rows
    would be left without one. The built-in column cannot change type, so a property column takes its place. A template can
    have hidden columns: nothing here counts them, as long as Text2 is told not to."""
    C = SW.C
    col = next((c for c in range(ta.ColumnCount) if ta.GetColumnType(c) == C.swBomTableColumnType_PartNumber), None)
    if col is None:  # a template whose column is typed differently: go by its (English) title
        header = [ta.Text2(0, c, False).strip().upper() for c in range(ta.ColumnCount)]
        col = next((i for i, h in enumerate(header) if "PART" in h and "NUMBER" in h), None)
    if col is None:
        return {}
    if not ta.InsertColumn2(C.swTableItemInsertPosition_After, col, ta.Text2(0, col, False), C.swInsertColumn_DefaultWidth):
        return {}
    ta.SetColumnType2(col + 1, C.swBomTableColumnType_CustomProperty, False)
    linked = bool(bt.SetColumnCustomProperty(col + 1, prop))
    rows = [(ta.Text2(r, col, False).strip(), ta.Text2(r, col + 1, False).strip()) for r in range(1, ta.RowCount)]
    without = [name for name, number in rows if name and not number]
    use = linked and 2 * len(without) < len(rows)
    ta.DeleteColumn2(col if use else col + 1, False)
    if not linked:
        return {}
    out: dict[str, Any] = {"part_number_from": prop} if use else {}
    if without:
        named = ", ".join(without[:20]) + (", ..." if len(without) > 20 else "")
        out["warning"] = (f"{len(without)} of {len(rows)} parts have no {prop} property ({named}), so " +
                          ("their part numbers are blank in the table: set it with custom_properties, and the table shows it after a rebuild."
                           if use else "the table lists file names instead of part numbers."))
    return out


def _sub_features(f: Any):
    sub = SW.cast(f.GetFirstSubFeature(), "IFeature")
    while sub is not None:
        yield sub
        sub = SW.cast(sub.GetNextSubFeature(), "IFeature")


_BLOCK_TITLES = {"ZONE": "zone", "REV": "rev", "DESCRIPTION": "description", "DATE": "date", "APPROVED": "approved"}
_BLOCK_WORDS = {"description": "DESCR|BESCHR", "date": r"\bDATE\b|DATUM", "approved": "APPR|GENEHM|FREIG"}  # not CHANGE, nor its translation: the number of the change order has that, too
_NEITHER = re.compile(rf"{_BLOCK_WORDS['date']}|STATUS|(\bNO|NR|NUMBER|NUMMER|\b[DE]C[NOR]|#)$")  # titles of what is neither a description nor a name


def _revision_candidates(ta: Any) -> dict[str, list[int]]:
    """Which columns of a revision table, hidden ones not counted, can be those for zone, rev, description, date and approved: one of
    each when it is clear. The title goes first, as it says to a reader what the text under it is, and then the column type, because
    titles are translated with SolidWorks' language. The type does not tell two columns apart: one that is inserted has that of a
    description, and one whose title was written over keeps its own."""
    C, n = SW.C, ta.ColumnCount
    kinds = {C.swRevisionTableColumnType_Zone: "zone", C.swRevisionTableColumnType_Revision: "rev",
             C.swRevisionTableColumnType_Description: "description", C.swRevisionTableColumnType_Date: "date",
             C.swRevisionTableColumnType_Approved: "approved"}
    typed = [kinds.get(ta.GetColumnType(c)) for c in range(n)]
    titles = [ta.GetColumnTitle(c).strip().rstrip(".").upper() for c in range(n)]
    says = [{key for key, words in _BLOCK_WORDS.items() if re.search(words, t)} for t in titles]
    free, out = [c for c in range(n) if titles[c] not in _BLOCK_TITLES], {}
    for key in kinds.values():
        named = sorted((c for c in range(n) if _BLOCK_TITLES.get(titles[c]) == key), key=lambda c: typed[c] != key)
        own = [c for c in free if typed[c] == key]
        worded = [c for c in free if key in says[c] and not _NEITHER.search(titles[c])]
        right = [c for c in worded if c in own]
        shared = [c for c in own if key in says[c]]  # APPROVED / DATE, and APPROVAL DATE for the date
        others = [c for c in own if key not in _BLOCK_WORDS or not says[c] and not _NEITHER.search(titles[c])]
        out[key] = named[:1] or (right if len(right) == 1 else worded) or shared or others
    return out


def _revision_columns(ta: Any) -> dict[str, int]:
    """Column index of a revision table's zone, rev, description, date and approved columns, those that are clear."""
    return {key: found[0] for key, found in _revision_candidates(ta).items() if len(found) == 1}


def _not_in_block(ta: Any, keys: Iterable[str], block: str) -> list[str]:
    """What to say of the fields that a revision table has no column for, or several that it could be."""
    found = _revision_candidates(ta)
    said = [f"{block} has no column for {', '.join(lost)}, so that is not shown."] if (lost := [k for k in keys if not found[k]]) else []
    return said + [f"{block} has several columns that could be the one for {k} ({', '.join(ta.GetColumnTitle(c).strip() for c in found[k])}), so none is filled in. "
                   f"In SolidWorks, write {k} into its row, or give that column the title {next(t for t, key in _BLOCK_TITLES.items() if key == k)}." for k in keys if len(found[k]) > 1]


def _table_rows(ta: Any, limit: int = 100) -> dict:
    """The table's text, cut off after `limit` rows, with the number of rows it has."""
    out: dict[str, Any] = {"rows": [[ta.Text2(r, c, False) for c in range(ta.ColumnCount)] for r in range(min(ta.RowCount, limit))],
                           "row_count": ta.RowCount}
    if ta.RowCount > limit:
        out["rows_truncated"] = True
    return out


_REVISION_FIELDS = ("rev", "zone", "description", "date", "approved")


def _revision_rows(revisions: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Checked revision rows, with the field names in lower case; symbols are points on the sheet, [[x, y], ...]."""
    rows: list[dict[str, Any]] = []
    for row in revisions or []:
        row = {str(k).strip().lower(): v for k, v in row.items()}
        symbols = row.pop("symbols", None) or []
        if unknown := [k for k in row if k not in _REVISION_FIELDS]:
            raise SwError(f"A revision row has the fields {', '.join(_REVISION_FIELDS)}, not {', '.join(unknown)}.")
        row = {k: str(v) for k, v in row.items() if v not in (None, "")}  # an empty date would take away the one SolidWorks fills in
        row["rev"] = row.get("rev", "").strip()
        if not row["rev"]:
            raise SwError("Each revision row needs a 'rev'.")
        if row["rev"].upper() in [r["rev"].upper() for r in rows]:
            raise SwError(f"Revision {row['rev']} is given twice.")
        try:
            row["symbols"] = [(float(x), float(y)) for x, y in symbols]
        except (TypeError, ValueError):
            raise SwError(f"Revision {row['rev']}: symbols are places on the sheet, [[x, y], ...] in mm.") from None
        rows.append(row)
    return rows


def _tabulated(value: float | None, unit_mm: float | None, places: int) -> str:
    """A configuration's value for a tabulated drawing: a length (unit_mm: the size of the drawing's unit) in the drawing's
    unit, an angle or a count as it is. What ends within four decimals is written out; a conversion that does not is
    rounded to the decimals the drawing's dimensions have."""
    if value is None:
        return "-"
    v = value / (unit_mm or 1.0)
    return _fixed(v, 4 if abs(round(v, 4) - v) < 1e-6 else places)


def _tabulated_cells(doc: Any, model: Any, dimensions: dict[str, str], configurations: list[str] | None) -> list[list[str]]:
    """The rows of a tabulated drawing table: one per configuration of the model, one column per dimension."""
    from .tools_doc import _parent_configuration
    from .tools_inspect import configuration_table

    if odd := [k for k in dimensions if k.startswith("$")]:
        raise SwError(f"dimensions takes the names of dimensions, not {', '.join(odd)}.")
    SW.activate(model)
    try:
        rows = configuration_table(columns=list(dimensions))["configurations"]
        lengths = {k for k in dimensions if SW.cast(model.Parameter(k), "IDimension").GetType() == SW.C.swDimensionParamTypeDoubleLinear}
    finally:
        SW.activate(doc)
    if configurations:
        by_cfg = {r["config"]: r for r in rows}
        if missing := [c for c in configurations if c not in by_cfg]:
            raise SwError(f"No configuration {', '.join(missing)}; the model has {', '.join(by_cfg)}.")
        rows = [by_cfg[c] for c in configurations]
    else:  # what SolidWorks derives for a flat pattern view or a SpeedPak is no dash number
        rows = [r for r in rows if _parent_configuration(model, r["config"]) == r["config"]]
    size = _length_unit(doc)[0]
    places = SW.cast(doc.Extension, "IModelDocExtension").GetUserPreferenceInteger(SW.C.swUnitsLinearDecimalPlaces, 0)
    return [["CONFIG", *dimensions.values()]] + [
        [r["config"], *[_tabulated(r[k], size if k in lengths else None, places if k in lengths else 4) for k in dimensions]] for r in rows]


_ANCHORS = {"top_left": "swBOMConfigurationAnchor_TopLeft", "top_right": "swBOMConfigurationAnchor_TopRight",
            "bottom_left": "swBOMConfigurationAnchor_BottomLeft", "bottom_right": "swBOMConfigurationAnchor_BottomRight"}


@tool(WRITES)
def drawing_table(
    kind: Annotated[Literal["bom", "revision", "hole", "general", "cut_list", "bend", "weld"], Field(description=(
        "bom: parts list of an assembly view (with balloons); revision: revision block; hole: hole table of a face seen in a view; "
        "cut_list: weldment cut list (item, quantity, description, length) of a weldment part's view; "
        "bend: bend table (tag, direction, angle, radius) of a flat pattern view; "
        "weld: weld table (size, symbol, length, filler, quantity) of the weld beads in a view of a part; "
        "general: a table of given cells, or a tabulated (dash-number) table of the model's configurations."))],
    view: Annotated[str | None, Field(description=(
        "bom, hole, cut_list, bend and weld: the view the table belongs to. general with dimensions: a view of the model to tabulate; default is the "
        "model of the first view on the sheet."))] = None,
    position: Annotated[list[float] | None, Field(description="Table corner [x, y] in sheet mm (the corner given by anchor); default is free space clear of views, other tables and the title block.")] = None,
    anchor: Annotated[Literal["top_left", "top_right", "bottom_left", "bottom_right"], Field(description="Which table corner position refers to.")] = "top_right",
    balloons: Annotated[bool, Field(description="bom: add item balloons to the view.")] = True,
    revisions: Annotated[list[dict[str, Any]] | None, Field(description=(
        "revision: rows to add, to the block the sheet has already or to a new one, e.g. [{'rev': 'B', 'description': 'HOLE WAS 6.0', "
        "'approved': 'J. SMITH', 'symbols': [[120, 85]]}]; the date is filled in. symbols puts the revision's symbol at these places "
        "[x, y] in sheet mm, beside what changed."))] = None,
    bom_type: Annotated[Literal["parts", "top_level", "indented"], Field(description=(
        "bom: every part with its total quantity; top_level: the assembly's own components, a sub-assembly as one row; indented: "
        "sub-assemblies with their parts below them (items 1, 1.1, 1.2)."))] = "parts",
    face: Annotated[str | None, Field(description="hole: model face holding the holes ('face@x,y,z'), seen square in the view.")] = None,
    origin: Annotated[str | None, Field(description="hole: model vertex for the X/Y datum, as a point 'x,y,z' in mm (the nearest vertex is used); default is a corner of the face.")] = None,
    template: Annotated[str | None, Field(description="Table template file; defaults: bom-standard, standard revision block, standard hole table--letters.")] = None,
    cells: Annotated[list[list[str]] | None, Field(description="general: the table text, row by row; the first row is the header.")] = None,
    dimensions: Annotated[dict[str, str] | None, Field(description=(
        "general: a tabulated drawing table of the model's configurations instead of cells, {dimension: column heading}, "
        "e.g. {'D1@Sketch1': 'L', 'D1@Boss-Extrude1': 'T'}; one row per configuration."))] = None,
    configurations: Annotated[list[str] | None, Field(description=(
        "general with dimensions: the configurations to tabulate, in order (e.g. ['-001', '-002']); default every one that is no flat pattern or SpeedPak of another."))] = None,
) -> dict:
    """Tables on the active drawing sheet: bill of materials with balloons, revision block with revision
    rows, or a hole table with tags, positions from a datum corner and hole callouts."""
    doc = SW.active("drawing")
    drw = SW.drawing(doc)
    C = SW.C
    _, h = _sheet_size(drw)
    # without a position the table goes in free-standing at the top left and is then moved to free space
    use_anchor = False
    x, y = (mm(position[0]), mm(position[1])) if position else (0.012, h - 0.012)
    anc = getattr(C, _ANCHORS[anchor if position else "top_left"])
    if kind in ("bom", "hole", "cut_list", "bend", "weld") and not view:
        raise SwError(f"A {kind} table needs view=.")
    at = (use_anchor, x, y, anc)
    rows = _revision_rows(revisions)
    if kind == "revision" and (position or template) and SW.cast(drw.GetCurrentSheet(), "ISheet").RevisionTable is not None:
        raise SwError("The sheet has a revision block already, and rows are added to it where it is: leave out position and template.")
    out: dict[str, Any] = {"table": kind}
    made: list[Any] = []  # what is on the sheet already when a later step fails
    try:
        if kind == "general":
            ta = _general_table(doc, drw, at, view, template, cells, dimensions, configurations, out, made)
        elif kind == "bom":
            ta = _bom_table(doc, drw, at, _view(drw, view), template, bom_type, balloons, out, made)
        elif kind == "cut_list":
            ta = _cut_list_table(at, _view(drw, view), template, made)
        elif kind == "bend":
            ta = _bend_table(at, _view(drw, view), template, out, made)
        elif kind == "weld":
            ta = _weld_table(drw, at, _view(drw, view), template, out, made)
        elif kind == "revision":
            ta = _revision_table(doc, drw, at, template, rows, out, made)
        else:
            ta = _hole_table(doc, at, _view(drw, view), template, face, origin, out, made)
        if kind != "general":
            doc.ForceRebuild3(True)
            out.update(_table_rows(ta))
        if out.get("revision_table") == "added":  # it stays where it is, and may have grown over something
            box = _table_box(ta)
            if box and (hit := [n for n, b in _view_things(drw) + _fixed_things(drw, table=ta) if _overlap(box, b)]):
                out["warning"] = (out.get("warning", "") + f" With the new rows the revision block overlaps {', '.join(dict.fromkeys(hit))}; "
                                  "move the view with edit_view.").strip()
            out.update({"box_mm": [round(to_mm(c), 1) for c in box]} if box else {})
        else:
            out.update(_table_place_result(drw, ta, kind, position))
    except Exception:
        if made:
            _delete(doc, *made)
        raise
    if out.get("balloons"):  # auto-balloons land where SolidWorks likes: move any on a view or a dimension, and nothing else
        out["annotations"] = _tidy_annotations(doc, drw, only={SW.cast(a, "IAnnotation").GetName() for a in made})
        if said := _without_room(out["annotations"]):
            out["warning"] = f"{out.get('warning', '')} {said}".strip()
    return out


def _general_table(doc: Any, drw: Any, at: tuple, view: str | None, template: str | None, cells: list[list[str]] | None,
                   dimensions: dict[str, str] | None, configurations: list[str] | None, out: dict, made: list) -> Any:
    if dimensions:
        model = _view_model(_view(drw, view)) if view else _first_model(drw)
        if model is None:
            raise SwError("The drawing shows no model to tabulate; add a view of it with add_view.")
        cells = _tabulated_cells(doc, model, dimensions, configurations)
        out.update(model=Path(model.GetPathName()).name or model.GetTitle(), unit=_length_unit(doc)[1])
    if not cells or not cells[0]:
        raise SwError("A general table needs cells (rows of text) or dimensions (to tabulate configurations).")
    ncol = max(len(r) for r in cells)
    t = drw.InsertTableAnnotation2(*at, str(app().path(template, must_exist=True)) if template else "", len(cells), ncol)
    if t is None:
        raise SwError("SolidWorks could not insert the table.")
    ta = SW.cast(t, "ITableAnnotation")
    made.append(ta.GetAnnotation())
    for r, row in enumerate(cells):
        for col in range(ncol):
            ta.SetText(r, col, str(row[col]) if col < len(row) else "")
    doc.GraphicsRedraw2()
    got = [[ta.DisplayedText2(r, col, False) for col in range(ncol)] for r in range(len(cells))]
    if [[str(v) for v in row] + [""] * (ncol - len(row)) for row in cells] != got:
        raise SwError(f"The table text did not come out as given: {got}")
    out.update(rows=len(cells), columns=ncol, cells=got)
    return ta


_BOM_TYPES = {"parts": "swBomType_PartsOnly", "top_level": "swBomType_TopLevelOnly", "indented": "swBomType_Indented"}


def _bom_table(doc: Any, drw: Any, at: tuple, v: Any, template: str | None, bom_type: str, balloons: bool, out: dict, made: list) -> Any:
    C = SW.C
    if doc_kind(_view_model(v)) != "assembly":
        raise SwError("A bill of materials needs a view of an assembly.")
    tpl = app().path(template, must_exist=True) if template else _table_template("bom-standard.sldbomtbt")
    t = v.InsertBomTable4(*at, getattr(C, _BOM_TYPES[bom_type]), v.ReferencedConfiguration or "", str(tpl), False, C.swNumberingType_Detailed, False)
    if t is None:
        raise SwError("SolidWorks could not insert the bill of materials.")
    ta = SW.cast(t, "ITableAnnotation")
    made.append(ta.GetAnnotation())
    if prop := _bom_part_number_property(_view_model(v), bom_type):
        out.update(_bom_part_numbers(ta, SW.cast(t, "IBomTableAnnotation"), prop))
    if balloons:
        doc.ClearSelection2(True)
        doc.Extension.SelectByID2(v.Name, "DRAWINGVIEW", 0, 0, 0, False, 0, None, 0)
        notes = SW.cast_all(drw.AutoBalloon5(SW.cast(drw.CreateAutoBalloonOptions(), "IAutoBalloonOptions")) or [], "INote")
        doc.ClearSelection2(True)
        made += [n.GetAnnotation() for n in notes]
        out["balloons"] = len(notes)
    return ta


def _cut_list_table(at: tuple, v: Any, template: str | None, made: list) -> Any:
    model = _view_model(v)
    if doc_kind(model) != "part" or not any(sub.GetTypeName2() == "CutListFolder" for feat in g.iter_features(model)
                                             for sub in _sub_features(feat)):
        raise SwError("A cut list table needs a view of a weldment part (structural_member).")
    from .tools_weldment import described_items

    described_items(model)  # members that a cut or trim has split off have no description of their own
    tpl = app().path(template, must_exist=True) if template else _table_template("cut list.sldwldtbt")
    t = v.InsertWeldmentTable(*at, "", str(tpl))  # "" is the view's own configuration
    if t is None:
        raise SwError("SolidWorks could not insert the cut list table.")
    ta = SW.cast(t, "ITableAnnotation")
    made.append(ta.GetAnnotation())
    return ta


def _weld_table(drw: Any, at: tuple, v: Any, template: str | None, out: dict, made: list) -> Any:
    from .tools_inspect import _name_array
    from .tools_weldment import _bead_data, _bead_folders

    model, shown = _view_model(v), v.ReferencedConfiguration
    beads = [b for _, sorted_ in _bead_folders(model) for b in sorted_] if doc_kind(model) == "part" else []
    listed = [b for b in beads if not any(b.IsSuppressed2(SW.C.swSpecifyConfiguration, _name_array([shown])) or [])]
    if not listed:
        raise SwError("A weld table needs a view of a part with weld beads (weld_bead)" + (f"; those of {shown} are suppressed." if beads else "."))
    both = [(b.Name, bool(_bead_data(b).IntermittentWeld)) for b in listed if _bead_data(b).Side == SW.C.swCosmeticWeldBeadSide_bothSides]
    whole, broken = (", ".join(name for name, pieces in both if pieces is k) for k in (False, True))
    notes = [f"SolidWorks gives a bead on both sides two rows, each with the length of both sides together ({whole}): count one of them."] if whole else []  # measured: 160 twice for a web of 80
    if broken:  # measured: 2X20(20){40} twice for 80 mm
        notes.append(f"A broken weld on both sides has a row for the pieces of each side ({broken}): both count.")
    if notes:
        out["note"] = " ".join([*notes, "cut_list has the lengths."])
    tpl = app().path(template, must_exist=True) if template else _table_template("weldtable-standard.sldwldtbt")
    on_sheet = lambda: SW.cast_all(SW.cast(drw.GetFirstView(), "IView").GetTableAnnotations() or [], "ITableAnnotation")
    there = [SW.cast(t.GetAnnotation(), "IAnnotation").GetName() for t in on_sheet()]
    anchored, x, y, corner = at
    # without the weld symbols that belong to no bead; beads that are alike in size and length share a row, with their quantity
    v.InsertWeldTable(anchored, False, False, x, y, corner, v.ReferencedConfiguration, str(tpl))
    ta = next((t for t in on_sheet() if SW.cast(t.GetAnnotation(), "IAnnotation").GetName() not in there), None)  # it only answers whether it worked
    if ta is None:
        raise SwError(f"SolidWorks could not insert the weld table for {v.Name}.")
    made.append(ta.GetAnnotation())
    return ta


def _bend_table(at: tuple, v: Any, template: str | None, out: dict, made: list) -> Any:
    if not v.IsFlatPatternView():
        raise SwError(f"{v.Name} does not show a flat pattern, whose bends the table lists; add such a view with add_view(orientation='flat_pattern').")
    tpl = app().path(template, must_exist=True) if template else _table_template("bendtable-standard.sldbndtbt")
    t = v.InsertBendTable(*at, "A", str(tpl))
    if t is None:
        raise SwError(f"SolidWorks could not insert a bend table for {v.Name}; it takes one for each flat pattern.")
    ta = SW.cast(t, "ITableAnnotation")
    made.append(ta.GetAnnotation())
    out["bends"] = bends = v.GetBendLineCount()
    if bends != ta.RowCount - 1:
        out["warning"] = f"The table has {ta.RowCount - 1} rows for the {bends} bend lines of the view."
    return ta


def _add_revision(rt: Any, rev: str) -> tuple[int, int]:
    """Add a row to a revision table; returns the revision's id and its row. SolidWorks can write the next letter instead
    of the one asked for (after A it makes B of another A); that row is taken off again."""
    ta = SW.cast(rt, "ITableAnnotation")
    rows = ta.RowCount
    rid = rt.AddRevision(rev)
    got = rt.GetRevisionForId(rid) if ta.RowCount == rows + 1 else None
    if got != rev:
        if got:
            rt.DeleteRevision(rid, True)
        raise SwError(f"SolidWorks did not add revision {rev} to the revision table{f', but {got}' if got else ''}.")
    return rid, rt.GetRowNumberForId(rid)


def _revision_feature(rt: Any) -> Any:
    """The feature of a revision table, which can be deleted; SolidWorks does not select the table's annotation."""
    return SW.cast(SW.cast(rt.RevisionTableFeature, "IRevisionTableFeature").GetFeature(), "IFeature")


def _revision_table(doc: Any, drw: Any, at: tuple, template: str | None, rows: list[dict[str, Any]], out: dict, made: list) -> Any:
    sheet = SW.cast(drw.GetCurrentSheet(), "ISheet")
    rt = SW.cast(sheet.RevisionTable, "IRevisionTableAnnotation")
    out["revision_table"] = "added" if rt is not None else "created"
    if rt is None:
        tpl = app().path(template, must_exist=True) if template else _table_template("standard revision block.sldrevtbt")
        rt = SW.cast(sheet.InsertRevisionTable2(*at, str(tpl), SW.C.swRevisionTable_CircleSymbol, True), "IRevisionTableAnnotation")
        if rt is None:
            raise SwError("SolidWorks could not insert the revision table.")
        made.append(_revision_feature(rt))
    ta = SW.cast(rt, "ITableAnnotation")
    cols = _revision_columns(ta)
    if out["revision_table"] == "added":
        if not rows:
            raise SwError("The sheet has a revision block already; give revisions=[...] to add rows to it.")
        there = [ta.Text2(r, cols["rev"], False).strip() for r in range(ta.RowCount)] if "rev" in cols else []
        if again := [row["rev"] for row in rows if row["rev"].upper() in [x.upper() for x in there]]:
            raise SwError(f"Revision {', '.join(again)} is in the sheet's revision block already; give a new revision.")
    added, symbols = [], 0
    try:
        for row in rows:
            rid, r = _add_revision(rt, row["rev"])
            added.append(rid)
            for key, val in row.items():
                if key in cols and key != "rev":
                    ta.SetText(r, cols[key], val)
            for x, y in row["symbols"]:  # each shows the revision that is the last one when it is put on
                note = SW.cast(drw.InsertRevisionSymbol(mm(x), mm(y)), "INote")
                if note is None or note.GetText().strip() != row["rev"]:
                    raise SwError(f"SolidWorks could not put the symbol of revision {row['rev']} at {[x, y]}.")
                symbols += 1
    except Exception:
        for rid in reversed(added):  # with their symbols
            rt.DeleteRevision(rid, True)
        raise
    if symbols:
        out["symbols"] = symbols
    if said := _not_in_block(ta, sorted({k for row in rows for k in _REVISION_FIELDS if row.get(k)}), "The revision block"):
        out["warning"] = " ".join(said)
    return ta


def _hole_table(doc: Any, at: tuple, v: Any, template: str | None, face: str | None, origin: str | None, out: dict, made: list) -> Any:
    if not face:
        raise SwError("A hole table needs face= (the face the holes go through).")
    datum = None
    if origin:
        try:
            datum = [mm(float(c)) for c in re.split("[@/]", origin)[-1].split(",")]
        except ValueError:
            datum = []
        if len(datum) != 3:
            raise SwError(f"origin '{origin}' is a point 'x,y,z' in model mm.")
    tpl = app().path(template, must_exist=True) if template else _table_template("standard hole table--letters.sldholtbt")
    with _as_shown(v) as model:
        fref = g.resolve(model, face)
        if fref.kind != "face":
            raise SwError(f"{face} is not a face.")
        xf = g.placement(model, g.component_of(face))  # a component's corners are in its own coordinates
        verts = []
        for e in SW.cast_all(fref.obj.GetEdges(), "IEdge"):
            for vx in (e.GetStartVertex(), e.GetEndVertex()):
                if vx is not None:
                    p = list(SW.cast(vx, "IVertex").GetPoint())[:3]
                    verts.append((vx, xf.point(p) if xf else p))
        if not verts:
            raise SwError(f"{face} has no corner vertices to use as the datum.")
        if datum:
            vtx, p = min(verts, key=lambda it: math.dist(it[1], datum))
        else:  # lower-left corner as seen in the view
            vtx, p = min(verts, key=lambda it: sum(_to_sheet(v, [to_mm(c) for c in it[1]])))
        doc.ClearSelection2(True)
        if not (v.SelectEntity(vtx, False) and v.SelectEntity(fref.obj, True)):
            raise SwError(f"Could not select {face} in {v.Name}.")
        sm = SW.cast(doc.SelectionManager, "ISelectionMgr")
        sm.SetSelectedObjectMark(1, 1, SW.C.swSelectionMarkSet)  # datum origin
        sm.SetSelectedObjectMark(2, 2, SW.C.swSelectionMarkSet)  # face with the holes
        t = v.InsertHoleTable2(*at, "A", str(tpl))
        doc.ClearSelection2(True)
    if t is None:
        raise SwError("SolidWorks could not insert the hole table.")
    ta = SW.cast(t, "ITableAnnotation")
    made.append(ta.GetAnnotation())
    if ta.RowCount < 2:
        raise SwError(f"The hole table is empty: no holes go through {face} as seen in {v.Name}.")
    out["origin_mm"] = [round(to_mm(c), 4) for c in p]
    return ta


@tool(WRITES)
def drawing_dimension(
    view: Annotated[str, Field(description="View name.")],
    refs: Annotated[list[str], Field(description="Model edges, faces or vertices seen in the view ('edge@x,y,z', 'face@x,y,z', 'vertex@x,y,z' in model mm, in a flat pattern view those of the unfolded part; a face must be seen edge-on as a line). auto: one or two; hole_callout: the round edge or the wall of the hole; ordinate: the zero first, then the vertices, hole edges and lines to locate from it.")],
    position: Annotated[list[float] | None, Field(description="Dimension text position [x, y] in sheet mm; default is above the view, or left of it for a vertical dimension, outside those already there; a hole callout goes to the nearest free space.")] = None,
    orientation: Annotated[Literal["aligned", "horizontal", "vertical"], Field(description="Linear dimension direction on the sheet; ordinate dimensions need horizontal or vertical.")] = "aligned",
    kind: Annotated[Literal["auto", "hole_callout", "ordinate"], Field(description="auto: the dimension that suits the references; hole_callout: diameter, depth and THRU of a hole made with any cut, or the full callout of a Hole Wizard hole (seen end-on); ordinate: distances of many features from one zero, in one row.")] = "auto",
) -> dict:
    """Add a reference dimension to a drawing view between model edges, faces or vertices, for sizes the
    imported model dimensions do not show (overall envelope, hole-to-edge distances), a hole callout, or a row of
    ordinate dimensions. view_dimensions(text=...) adds a quantity such as '4X '."""
    doc = SW.active("drawing")
    drw = SW.drawing(doc)
    v = _view(drw, view)
    if kind == "hole_callout":
        if len(refs) != 1:
            raise SwError("A hole callout takes one reference: the round edge or the wall of the hole.")
        return _hole_callout(doc, drw, v, refs[0], position)
    if kind == "ordinate":
        return _ordinate(doc, drw, v, refs, position, orientation)
    if not 1 <= len(refs) <= 2:
        raise SwError("Give one or two references.")
    if position:
        x, y = mm(position[0]), mm(position[1])
    else:
        x, y = _next_spot(v, orientation == "vertical")
    from .tools_sketch import _no_dim_prompt

    add = {"aligned": doc.AddDimension2, "horizontal": doc.AddHorizontalDimension2, "vertical": doc.AddVerticalDimension2}[orientation]
    with _as_shown(v) as model:
        doc.ClearSelection2(True)
        for i, r in enumerate(refs):
            ent = g.resolve(model, r)
            if ent.kind not in ("edge", "face", "vertex"):
                raise SwError(f"{r} is not an edge, face or vertex.")
            if not v.SelectEntity(ent.obj, i > 0):
                raise SwError(f"{r} is not visible in {view}.")
        dd = _no_dim_prompt(lambda: add(x, y, 0))
        doc.ClearSelection2(True)
    if dd is None:
        doc.SetPickMode()  # a failed add leaves the dimension tool running, and the next dimension would fail too
        raise SwError("SolidWorks could not dimension that selection; use edges seen as lines (or end-on as points) in the view, "
                      "or another view.")
    dd = SW.cast(dd, "IDisplayDimension")
    ann = SW.cast(dd.GetAnnotation(), "IAnnotation")
    if not position and orientation == "aligned" and _is_vertical(ann):  # it turned out to be one: its line would run through the view
        ann.SetPosition2(*_next_spot(v, True, leave_out=dd), 0.0)
    d = SW.cast(dd.GetDimension2(0), "IDimension")
    angular = d.GetType() == SW.C.swDimensionParamTypeDoubleAngular
    val = d.SystemValue
    return {"dimension": "@".join(d.FullName.split("@")[:2]), "value": round(to_deg(val), 4) if angular else round(to_mm(val), 4),
            "unit": "deg" if angular else "mm", "position_mm": [round(to_mm(c), 2) for c in list(ann.GetPosition())[:2]]}


def _hole_callout(doc: Any, drw: Any, v: Any, ref: str, position: list[float] | None) -> dict:
    chamfer = None  # the one whose rim or cone was given, as SolidWorks writes it
    sides: list[_Side] = []
    with _as_shown(v) as model:
        ent = g.resolve(model, ref)
        edges, hole = _open_ends(ent, ref)
        if of_cone := ent.kind == "face" and SW.cast(ent.obj.GetSurface(), "ISurface").IsCone():
            own = [e for e in edges if any(SW.app.IsSame(f, ent.obj) == 1 for f in _beside(e))]
            wide = max(own or edges, key=lambda e: _circle(e)[6])
            edges = [wide, *(e for e in edges if e is not wide)]
        bore = _bore(edges)
        chamfered = bool(bore) and len(bore) < len(edges)
        asked = chamfered and 0 not in bore and (of_cone or ent.kind == "edge")
        if asked:
            chamfer = _sink(doc, edges[0])
        with contextlib.suppress(Exception):  # of an odd shape: what SolidWorks writes stays, and the answer says so
            sides = _sides(model, hole, edges, bore)
        if sides:
            edges = [e for e in edges if any(_circle_key(e) in s.rims for s in sides)]
            bore = _bore(edges)
        side = sides[0] if sides else None
        closed, goes_through = bool(side and side.closed), bool(side and side.closed is False)
        mouth = len(edges)
        if closed:  # from the bore's own edge farthest in SolidWorks writes the bore alone
            edges, bore = [*edges, side.hole.alike(side.first, side.step)[-1]], [*bore, mouth]
        xf = g.placement(model, g.component_of(ref))  # the edges of a component are in its own coordinates
        dd, best, found_in = None, (False,), None
        for i, edge in enumerate(edges):  # of the two ends of a hole that goes through, one that can be seen
            if i == mouth and best[0] and (best[1] or found_in is not None):
                break
            doc.ClearSelection2(True)
            if not v.SelectEntity(edge, False):
                continue
            centre = _circle(edge)[:3]
            x, y = (mm(position[0]), mm(position[1])) if position else _to_sheet(v, [to_mm(c) for c in (xf.point(centre) if xf else centre)])
            made = SW.cast(drw.AddHoleCallout2(x, y, 0), "IDisplayDimension")
            if made is None:
                doc.SetPickMode()  # a failed add leaves its tool running
                continue
            # What SolidWorks writes depends on the edge. From one end of a hole that goes through it may be how deep it is and
            # from the other THRU (through a boss and its plate). Under a chamfer the depth begins where the bore does (19.30 for
            # 20.00); from the outer rim it is right and the chamfer is written as well, but a thread is not. The rim at the end
            # where the drill came out gives the chamfer alone, Ø11.40↧0.70. A blind hole with a groove inside reads THRU from
            # most of them, and a hole that goes on through the floor of a wider one the thickness of the part. What is right as
            # written is best, as it follows the model; in a callout of several lines above the value nothing else can be, as SolidWorks
            # writes its own lines again with the next rebuild. The callout from the bore's own rim has the bore as its value, which
            # a tolerance goes on.
            text = _shown_text(SW.cast(made.GetAnnotation(), "IAnnotation"))
            wizard, through = not made.ShowDimensionValue, "↧" not in text
            of_hole = wizard or not bore or i in bore or "⌵" in text
            if i == 0 and asked and (found := re.search(r"⌵[^\n]*", text)):
                chamfer = found[0].strip()
            radius = round(_circle(edge)[6], 7)
            called_out, faults = made.IsHoleCallout(), None
            if called_out and not wizard:
                with contextlib.suppress(Exception):
                    faults = _faults(doc, made, next((s for s in sides if _circle_key(edge) in s.rims), side), radius)
            wrong = sum(text is not None for _, text, _ in faults or ())
            rank = (True, wizard, of_hole, faults is not None, through is not closed, -wrong, -radius if goes_through else radius) if called_out else (False,)
            if dd is None or rank > best:
                dd, made, best, found_in = made, dd, rank, faults
            if made is not None:
                _delete(doc, SW.cast(made.GetAnnotation(), "IAnnotation"))
            if best[0] and through and of_hole and not closed and not wrong and (wizard or not goes_through or i in bore):
                break
        doc.ClearSelection2(True)
    if dd is None:
        raise SwError(f"SolidWorks could not add a hole callout to {ref} in {v.Name}; the hole must be seen end-on there.")
    ann = SW.cast(dd.GetAnnotation(), "IAnnotation")
    name = next(n for n, d, _ in _view_dims(v) if SW.app.IsSame(d, dd) == 1)
    if not dd.IsHoleCallout():
        _delete(doc, ann)
        raise SwError(f"SolidWorks made an ordinary dimension instead of a hole callout of {ref}, so it was taken off again.")
    written = [(part, text) for part, text, _ in found_in or () if text is not None]
    for part, text in written:
        dd.SetText(part, text)
    if any(dd.GetText(part) != text for part, text in written):
        _delete(doc, ann)
        raise SwError(f"SolidWorks writes the callout of {ref} wrongly and did not take the right text ({', '.join(_as_shown_text(text).strip() for _, text in written)}), so it was taken off again; "
                      "dimension the hole with kind='auto' and add that with view_dimensions(text=...).")
    if not position:
        _move_clear(drw, v, name, ann)
    out = {"dimension": name, "hole_callout": True, "text": _shown_text(ann), "position_mm": [round(to_mm(c), 2) for c in list(ann.GetPosition())[:2]]}
    notes = [says for *_, says in found_in or ()]
    if written:
        notes.append("Look at it again whenever the hole changes: that text does not follow the model.")
    if found_in is None and not best[1]:
        notes.append("The depth and THRU in this callout were not checked against the hole or could not be put right: compare them with the model.")
    if chamfer and "⌵" not in out["text"]:
        notes.append(f"This callout does not give the chamfer {chamfer}. If no dimension on the sheet does, add it with view_dimensions(text={{name: {{below: ...}}}}); "
                     "that text does not follow the model.")
    if notes:
        out["note"] = " ".join(notes)
    return out


def _bore(edges: list[Any]) -> list[int]:
    """Which of the open ends of a hole are those of its bore, by their places in the list; the others are rims of chamfers."""
    return [i for i, e in enumerate(edges) if any(map(_is_bore, _beside(e)))]


def _is_bore(face: Any) -> bool:
    return bool(_is_wall(face)) and SW.cast(face.GetSurface(), "ISurface").IsCylinder()


def _sink(doc: Any, edge: Any) -> str | None:
    """The chamfer at whose rim a round edge is, written as SolidWorks does."""
    cones = [s for f in _beside(edge) if (s := SW.cast(f.GetSurface(), "ISurface")).IsCone()]
    if not cones:
        return None
    width, angle = to_mm(2 * _circle(edge)[6]), 2 * math.degrees(cones[0].ConeParams[7])
    return f"⌵Ø{f'{width / 25.4:.3f}' if _in_inches(doc) else f'{width:.2f}'} X {round(angle, 2):g}°"


_FIGURE = r"(?:(?:\d+[ -])?\d+/\d+|\d*[.,]?\d+)\"?"  # a number, or a fraction of an inch; with its mark in feet and inches
_DEPTH = rf"\s*<HOLE-DEPTH>\s*{_FIGURE}(?:\s*\[[^\]\r\n]*\])?"  # and in a second unit
_THRU = r"\s*\bTHRU(?: ALL)?\b"


_HOLE_END = re.compile(f"{_DEPTH}|{_THRU}")
_HOLE_SIZE = re.compile(rf"<MOD-DIAM>\s*(?P<size>{_FIGURE})(?P<end>{_DEPTH}|{_THRU})?")


def _length(doc: Any, dd: Any, text: str) -> tuple[float, float]:
    """A size in the text of a callout, and by how much it can be rounded there (metres)."""
    text = text.rstrip('"')
    if unit := _written_in(doc, dd, False):
        whole = mm(unit[0])
    else:  # fractions of an inch, as decimals where they do not come out
        whole = mm(25.4)
        if "." not in text:
            own = not dd.GetUseDocUnits()
            parts = dd.GetFractionValue() if own else SW.cast(doc.Extension, "IModelDocExtension").GetUserPreferenceInteger(SW.C.swUnitsLinearFractionDenominator, 0)
            return float(sum(Fraction(n) for n in re.split("[ -]", text))) * whole, 0.5 / parts * whole
    places = len(re.split("[.,]", text + ".")[1])  # of the text: after a change of the dimension's it has the old ones until the next forced rebuild
    if not places or SW.cast(doc.Extension, "IModelDocExtension").GetUserPreferenceInteger(SW.C.swDetailingDimTrailingZero, 0) == SW.C.swDimRemoveTrailingZeroes:
        places = max(places, _places(doc, dd))  # 20 is 20.00 there
    return float(text.replace(",", ".")) * whole, 0.5 / 10**places * whole


def _places(doc: Any, dd: Any) -> int:
    """The decimals of a length in a dimension."""
    places = dd.GetPrimaryPrecision2()  # below 0 it follows the document
    return places if places >= 0 else SW.cast(doc.Extension, "IModelDocExtension").GetUserPreferenceInteger(SW.C.swUnitsLinearDecimalPlaces, 0)


def _figure(doc: Any, dd: Any, length: float) -> str:
    """A length (metres) as the numbers of a dimension are written."""
    unit = _written_in(doc, dd, False)
    return f"{to_mm(length) / unit[0]:.{_places(doc, dd)}f}" if unit else f'{to_mm(length) / 25.4:.3f}"'


def _circle(edge: Any) -> list[float] | None:
    """Centre, axis and radius of a round edge (metres), None for others."""
    curve = SW.cast(edge.GetCurve(), "ICurve")
    if curve is not None and curve.IsCircle():
        return list(curve.CircleParams)[:7]
    if curve is None or curve.IsLine():
        return None
    # where a cut that goes both ways starts, SolidWorks keeps the rim of a hole as a curve on its wall; it is round where
    # that is a cylinder square to the plane on the other side
    beside = [(f, SW.cast(f.GetSurface(), "ISurface")) for f in _beside(edge)]
    wall, flat = (next((list(getattr(s, params)) for _, s in beside if getattr(s, kind)()), None) for kind, params in (("IsCylinder", "CylinderParams"), ("IsPlane", "PlaneParams")))
    if wall is None or flat is None:
        return None
    on_axis, axis, normal, on_plane = wall[:3], wall[3:6], flat[:3], flat[3:6]
    along = sum(a * n for a, n in zip(axis, normal))
    if abs(along) < 1 - 1e-9:
        return None
    t = sum((p - q) * n for p, q, n in zip(on_plane, on_axis, normal)) / along
    return [*(q + a * t for q, a in zip(on_axis, axis)), *axis, wall[6]]


def _round_edges(face: Any) -> list[Any]:
    return [e for e in SW.cast_all(face.GetEdges() or [], "IEdge") if _circle(e)]


def _circle_key(edge: Any, circle: list[float] | None = None) -> tuple[float, ...]:
    """The same for the two halves of a round edge that comes in two."""
    x, y, z, _, _, _, radius = circle or _circle(edge)
    return tuple(round(c, 7) for c in (x, y, z, radius))


def _along_axis(rim: list[float], circle: list[float]) -> float | None:
    """How far a round edge is from another one along its axis (metres), None when it is on another axis; of their _circle."""
    x, y, z, *axis, _ = rim
    a, b, c, *other, _ = circle
    way = (a - x, b - y, c - z)
    far = sum(p * q for p, q in zip(way, axis))
    apart = math.dist(way, [far * p for p in axis])
    return far if apart < 1e-7 and abs(sum(p * q for p, q in zip(axis, other))) > 1 - 1e-9 else None


_SAME = 1e-7  # metres: places and radii that are one


@dataclasses.dataclass(frozen=True)
class _Rim:
    """A round edge on the axis of a hole, and where it is along that (metres); `key` is its _circle_key."""
    edge: Any
    at: float
    radius: float
    key: tuple[float, ...]


class _Hole:
    """A round hole in section, read from one of its round edges (`here`): all on its axis (`rims`) in the order its walls, steps, grooves
    and chamfers join them, what the faces before, between and behind them are (`over`: '' for one that is no plane, cylinder or
    cone), and whether it is open at either end (`ends`), None where that cannot be told."""

    def __init__(self, rim: Any):
        circle = _circle(rim)
        here = _Rim(rim, 0.0, circle[6], _circle_key(rim, circle))
        (before, front, start), (after, back, end) = (self._way(here, circle, f) for f in _beside(rim))
        self.here, self.rims, self.over, self.ends = len(before), [*before[::-1], here, *after], [*front[::-1], *back], (start, end)
        self.bores = {r.radius for i, r in enumerate(self.rims) if "cylinder" in self.over[i:i + 2]}

    @staticmethod
    def _way(rim: _Rim, first: list[float], face: Any) -> tuple[list[_Rim], list[str], bool | None]:
        """The round edges and the faces that a face beside one leads to, and whether the hole is open there."""
        known, rims, over = {rim.key}, [], []
        while True:
            surface, own, centre = SW.cast(face.GetSurface(), "ISurface"), SW.cast_all(face.GetEdges() or [], "IEdge"), [c + rim.at * a for c, a in zip(first, first[3:6])]
            over.append(kind := next((k for k, yes in (("plane", surface.IsPlane), ("cylinder", surface.IsCylinder), ("cone", surface.IsCone)) if yes()), ""))
            inside = kind in ("plane", "cone") and math.dist(centre, list(face.GetClosestPointOn(*centre))[:3]) < rim.radius - 1e-6
            if kind == "cylinder" and not face.FaceInSurfaceSense():  # the inner side of a groove round the hole
                over[-1] = "boss"
            around = kind == "plane" and not inside and len(own) > 8  # the face around the hole, with all that is in it: that takes long to read
            more = {} if around else {k: _Rim(e, at, c[6], k) for e in own if (c := _circle(e)) and (k := _circle_key(e, c)) not in known and (at := _along_axis(first, c)) is not None}
            if not more:
                return rims, over, not inside if kind == "plane" else False if inside else None
            new = min(more.values(), key=lambda r: abs(r.radius - rim.radius))
            on = [f for f in _beside(new.edge) if SW.app.IsSame(f, face) != 1]
            if new.radius > rim.radius + _SAME and on and _is_wall(on[0]) is False:  # the outside of a boss or a turned part
                return rims, over, True
            if len(on) != 1 or kind != "plane" and len(more) > 1:
                return rims, over, None
            rim, face = new, on[0]
            known.add(new.key)
            rims.append(new)

    def reach(self, i: int, step: int, radius: float) -> tuple[bool | None, float, float]:
        """Whether a hole of this radius, from one of the round edges on (step 1 or -1), is open at its end; where along the axis it
        ends, and how wide the section is there. Where a cone or a rounded corner closes it, that is where its wall ends."""
        while 0 <= i + step < len(self.rims):
            now, then = self.rims[i], self.rims[i + step]
            if then.radius < radius - _SAME:
                return False, (then if self.over[i + (step > 0)] == "plane" else now).at, now.radius
            i += step
        return self.ends[step > 0], self.rims[i].at, self.rims[i].radius

    def alike(self, i: int, step: int) -> list[Any]:
        """A round edge and those of its radius that a plug of that size comes past from there on: across grooves, not through a step."""
        radius = self.rims[i].radius
        return [r.edge for r in itertools.takewhile(lambda r: r.radius > radius - _SAME, self.rims[i::step]) if r.radius < radius + _SAME]


@dataclasses.dataclass(frozen=True)
class _Side:
    """An end of a hole that it can be called out from."""
    hole: _Hole
    rims: set[tuple]  # the keys of its round edges there: of the bore, and of a chamfer
    first: int  # the place of the bore's in the section
    step: int  # the way in from there, 1 or -1
    mouth: float  # where a depth is measured from, along the axis
    beyond: float | None  # where the hole ends when it goes on in the same size across a gap

    @property
    def closed(self) -> bool | None:
        """Whether the bore ends inside; None where that cannot be told."""
        return True if self.beyond is not None else self.ends(self.hole.rims[self.first].radius)[0]

    def ends(self, radius: float) -> tuple[bool | None, float, float | None]:
        """Whether a hole of this radius ends inside, how deep, and when it opens into a wider space that is closed, how deep that is."""
        is_open, at, wide = self.hole.reach(self.first, self.step, radius)
        deep, chamber = abs(at - self.mouth), is_open is False and wide > 1.5 * radius  # wider than a groove or a relief at its end
        return None if is_open is None else not is_open and not chamber, deep, deep if chamber else None


def _sides(model: Any, hole: _Hole, edges: list[Any], bore: list[int]) -> list[_Side]:
    """The ends of a hole, of its open rims and the places of those of its bore among them: both when it goes through, none when it
    cannot be told. The rims at a groove inside are at neither."""
    keys = [r.key for r in hole.rims]
    places, radius, out = [keys.index(_circle_key(e)) for e in edges], hole.rims[hole.here].radius, []
    own = [places[i] for i in bore]
    for first, step in ((min(own), 1), (max(own), -1)):
        outside = hole.reach(first, -step, radius)[0]
        if hole.over[first + (step > 0)] != "cylinder" or outside is False:
            continue
        rims = [i for i in places if i * step <= first * step]
        i = min(rims, key=lambda i: i * step)
        while 0 <= i - step < len(keys) and not hole.over[i + (step < 0)] and hole.rims[i - step].radius > hole.rims[i].radius:  # a rounded mouth
            i -= step
        beyond = _across_gap(model, hole, step, radius) if hole.reach(first, step, radius)[0] else None
        out.append(((beyond is not None, bool(outside)), _Side(hole, {keys[i] for i in rims}, first, step, hole.rims[i].at, beyond)))
    return [s for sure, s in out if sure == max(out, key=lambda x: x[0])[0]]


def _across_gap(model: Any, hole: _Hole, step: int, radius: float) -> float | None:
    """Where a hole that is open at its end is closed across a gap by the end of one of the same size, along its axis."""
    from .tools_select import ray_hits

    rim, (first, *_, last) = hole.rims[hole.here].edge, [r.at for r in hole.rims[::step]]
    *centre, i, j, k, _ = circle = _circle(rim)
    axis, odd = (i, j, k), (1, 1.3, 1.95)  # off the planes of the model, where two halves of a face meet: an edge there tells nothing
    off = [o - a * sum(p * q for p, q in zip(odd, axis)) for o, a in zip(odd, axis)]
    start = [c + last * a + 0.95 * radius * o / math.hypot(*off) for c, a, o in zip(centre, axis, off)]  # just inside the wall, where a step is met as well
    hits = [(far, face) for _, at, face in ray_hits(model, [SW.cast(rim.GetBody(), "IBody2")], [(start, [math.copysign(1, last - first) * a for a in axis])]) if (far := math.dist(at, start)) > _SAME]
    if not hits:
        return None
    face = SW.try_cast(min(hits, key=lambda h: h[0])[1], "IFace2")
    if face is None:
        raise SwError("An edge was met, which does not say what is there.")
    return next((at for e in _round_edges(face) if abs((c := _circle(e))[6] - radius) < 1e-6 and (at := _along_axis(circle, c)) is not None and any(map(_is_wall, _beside(e)))), None)


def _faults(doc: Any, dd: Any, side: _Side, radius: float) -> list[tuple[int, str | None, str]] | None:
    """What is wrong in the callout of a hole made with a cut, which SolidWorks writes as plain text and from the round edge given, not from
    the hole: in which text, what that should be (None where only something is to be said) and what to say. None when it cannot be
    told or put right. `radius` is that of the round edge."""
    C, out, below = SW.C, [], math.inf
    above, behind = (dd.GetText(part) or "" for part in (C.swDimensionTextCalloutAbove, C.swDimensionTextSuffix))
    lines = [(C.swDimensionTextCalloutAbove, m.end("size"), m["end"] or "", _length(doc, dd, m["size"])) for m in _HOLE_SIZE.finditer(above)]
    alone = len(lines) == 1
    if "<HOLE-SINK>" not in (dd.GetText(C.swDimensionTextPrefix) or ""):  # the value is no chamfer
        lines.append((C.swDimensionTextSuffix, 0, found[0] if (found := _HOLE_END.match(behind)) else "", (2 * radius, 0.0)))
    for part, start, was, (width, rounded) in reversed(lines):
        bore = min(side.hole.bores, key=lambda r: abs(2 * r - width))
        if abs(2 * bore - width) > rounded + 1e-6 or bore > below - _SAME:  # a size that is not there, or the wide hole on the other side of a narrow one
            return None
        name, below = f"Ø{_figure(doc, dd, 2 * bore)}", bore
        if side.beyond is not None and abs(bore - side.hole.rims[side.first].radius) < _SAME:
            out.append((part, None, f"The hole goes on beyond a gap and ends {_figure(doc, dd, abs(side.beyond - side.mouth))} from where it begins; "
                                    "the callout has what SolidWorks writes for the part before the gap."))
            continue
        closed, depth, chamber = side.ends(bore)
        if closed is None:
            return None
        if chamber:
            out.append((part, None, f"{name} opens into a wider space that ends {_figure(doc, dd, chamber)} from where it begins."))
        number = re.search(_FIGURE, was)
        there, near = _length(doc, dd, number[0]) if number else (math.inf, 0.0)
        if abs(there - depth) > near + 1e-6 if closed else "THRU" not in was:
            old = above if part == C.swDimensionTextCalloutAbove else behind
            if part == C.swDimensionTextCalloutAbove and not alone or old[start + len(was):].strip():  # it would not stay, or there is more than was read
                return None
            wrote = f"SolidWorks wrote {f'the depth {number[0]}' if number else 'THRU' if was else 'neither a depth nor THRU'} for {name}"
            though, text = "The hole goes through, though " if not closed else "" if number else "The hole is blind, though ", _figure(doc, dd, depth)
            out.append((part, old[:start] + (f"<HOLE-DEPTH>{text}" if closed else " THRU") + old[start + len(was):], f"{though}{wrote}; {f'the depth {text}' if closed else 'THRU'} stands in its place."))
    if more := [r.radius for r in side.hole.rims[side.first::side.step] if r.radius in side.hole.bores and r.radius < below - _SAME]:
        out.insert(0, (0, None, f"Behind it is a hole of Ø{_figure(doc, dd, 2 * max(more))}, which is not in this callout: call it out from its own edge."))
    if side.closed and (front := abs(side.hole.rims[::side.step][0].at - side.mouth)) > _SAME:
        out.insert(0, (0, None, f"The depth is from the floor of the wider hole in front of it, which is {_figure(doc, dd, front)} deep."))
    return out[::-1]


def _beside(edge: Any) -> list[Any]:
    return SW.cast_all([f for f in edge.GetTwoAdjacentFaces2() or [] if f is not None], "IFace2")


def _is_wall(face: Any) -> bool | None:
    """Whether a face is the wall of a hole; False for that of a boss, None for one that is neither a cylinder nor a cone."""
    surface = SW.cast(face.GetSurface(), "ISurface")
    return bool(face.FaceInSurfaceSense()) if surface.IsCylinder() or surface.IsCone() else None


def _is_open(edge: Any) -> bool:
    """Whether a hole is open at a round edge of its wall. Where it ends, its bottom, a drill point or the floor of a
    counterbore comes nearer to the centre than the edge is."""
    x, y, z, _, _, _, radius = _circle(edge)
    faces = [(_is_wall(f), math.dist((x, y, z), list(f.GetClosestPointOn(x, y, z))[:3]) < radius - 1e-6) for f in _beside(edge)]
    return not any(near and wall for i, (_, near) in enumerate(faces) for j, (wall, _) in enumerate(faces) if i != j)


def _open_ends(ent: Any, ref: str) -> tuple[list[Any], _Hole | None]:
    """The round edges at the open ends of a hole, whichever edge or face of it is given; an edge given comes first. Then the hole in
    section, None when it has an odd shape. SolidWorks calls a hole out from any round edge: a blind one as THRU from the edge
    around its bottom, and a boss or a rounded corner as if it were a hole."""
    rims = _round_edges

    def walls(edge: Any) -> list[Any]:
        return [f for f in _beside(edge) if _is_wall(f)]

    def on(edges: list[Any]) -> tuple[list[Any], _Hole | None]:
        """These and all others: from the chamfer over the bore, also across a groove in it, to the one at its other end."""
        edges = list({_circle_key(e): e for e in reversed(edges)}.values())[::-1]  # a wall in two halves has each rim twice
        known, hole, across = {_circle_key(e) for e in edges}, None, []
        for rim in edges:  # it grows
            if hole is None and any(map(_is_bore, walls(rim))):
                with contextlib.suppress(Exception):  # of an odd shape: those that its walls have
                    hole = _Hole(rim)
                    across = [e for step in (1, -1) for e in hole.alike(hole.here, step) if walls(e)]
            for e in (e for e in (*(e for f in walls(rim) for e in rims(f)), *across) if _circle_key(e) not in known and _is_open(e)):
                known.add(_circle_key(e))
                edges.append(e)
        return edges, hole

    def narrower(edge: Any) -> list[Any]:
        """The open rims of the hole that a groove inside it belongs to, of one of its round edges."""
        with contextlib.suppress(Exception):  # none for an odd shape
            hole = _Hole(edge)
            ahead = [r for way in (hole.rims[hole.here::-1], hole.rims[hole.here:]) if (r := next((r for r in way if r.radius < way[0].radius - _SAME), None)) and walls(r.edge) and _is_open(r.edge)]
            return [r.edge for r in ahead if r.radius == max(r.radius for r in ahead)]  # not the smaller hole behind the floor of a seat
        return []

    no_hole = SwError(f"{ref} is not a hole; give its round edge or the wall inside it.")
    if ent.kind == "edge":
        edge = SW.cast(ent.obj, "IEdge")
        if _circle(edge) is None or not walls(edge) and any(_is_wall(f) is False for f in _beside(edge)):
            raise no_hole
        found = walls(edge) or [f for corner in _beside(edge) if not SW.cast(corner.GetSurface(), "ISurface").IsPlane() for e in rims(corner) for f in walls(e)]  # that of a rounded corner
        if not found or walls(edge) and _is_open(edge):  # without a round wall SolidWorks has to know
            return on([edge])
    elif ent.kind == "face" and _is_wall(ent.obj):
        found = [ent.obj]
        if not any(_is_open(e) for e in rims(ent.obj)):  # a drill point: its hole
            found = [f for e in rims(ent.obj) for f in walls(e)]
    elif ent.kind == "face" and SW.cast(ent.obj.GetSurface(), "ISurface").IsPlane():
        holes = [e for e in rims(ent.obj) if walls(e)]
        holes = [e for e in holes if not _is_open(e)] or holes  # the one it is the bottom of, or the floor of its counterbore
        if not holes:
            raise no_hole
        if len({tuple(round(c, 6) for c in _circle(e)[:3]) for e in holes}) > 1:
            raise SwError(f"{ref} is a flat face with several holes in it; give the round edge or the wall of the one you mean.")
        found = [f for e in holes for f in walls(e)]
    else:
        raise no_hole
    mouths = [e for f in found for e in rims(f) if _is_open(e)]
    if not mouths and found:  # a groove inside: its hole
        mouths = [m for e in rims(found[0])[:1] for m in narrower(e)]
    edges, hole = on(mouths)
    if not edges:
        raise SwError(f"The hole of {ref} has no round edge at an open end, which a hole callout needs; dimension it with kind='auto' and add "
                      "the depth with view_dimensions(text=...).")
    return edges, hole


def _ordinate_place(v: Any, ent: Any, ref: str, xf: Any, axis: int) -> float:
    """Where a reference is on the sheet, across (axis 0) or up (1), in metres: a vertex, the centre of a round edge, or a
    straight edge that runs square to that direction."""
    if ent.kind == "vertex":
        points = [list(SW.cast(ent.obj, "IVertex").GetPoint())[:3]]
    elif ent.kind == "edge":
        edge = SW.cast(ent.obj, "IEdge")
        ends = [x for x in (edge.GetStartVertex(), edge.GetEndVertex()) if x is not None]
        points = ([circle[:3]] if (circle := _circle(edge)) else [list(SW.cast(x, "IVertex").GetPoint())[:3] for x in ends]
                  if SW.cast(edge.GetCurve(), "ICurve").IsLine() else [])
    else:
        points = []
    if not points:
        raise SwError(f"{ref}: an ordinate dimension goes to a vertex, a round edge or a straight one.")
    places = [_to_sheet(v, [to_mm(c) for c in (xf.point(p) if xf else p)])[axis] for p in points]
    if max(places) - min(places) > 1e-6:
        raise SwError(f"{ref} is not square to the direction of these ordinate dimensions in {v.Name}; give one of its vertices, or the other orientation.")
    return places[0]


def _ordinate(doc: Any, drw: Any, v: Any, refs: list[str], position: list[float] | None, orientation: str) -> dict:
    from .tools_sketch import _no_dim_prompt

    if orientation == "aligned":
        raise SwError("Ordinate dimensions need orientation='horizontal' or 'vertical'; call once for each.")
    if len(refs) < 2:
        raise SwError("Ordinate dimensions need the zero and at least one more reference.")
    vertical = orientation == "vertical"
    if position:
        x, y = mm(position[0]), mm(position[1])
    else:
        x, y = _next_spot(v, vertical)
    kind = SW.C.swVerticalOrdinate if vertical else SW.C.swHorizontalOrdinate
    before = {n for n, _, _ in _view_dims(v)}
    chosen: list[tuple[str, Any, float]] = []
    same: list[str] = []
    with _as_shown(v) as model:
        for ref in refs:
            ent = g.resolve(model, ref)
            at = _ordinate_place(v, ent, ref, g.placement(model, g.component_of(ref)), 1 if vertical else 0)
            if any(abs(at - other) < 1e-6 for _, _, other in chosen):  # two holes in line need one dimension
                same.append(ref)
            else:
                chosen.append((ref, ent.obj, at))
        if len(chosen) < 2:
            raise SwError(f"All of these are in line in the {orientation} direction, so there is nothing to locate; try the other orientation.")
        drw.ActivateView(v.Name)  # the dimensions belong to the view only when it is active
        try:
            doc.ClearSelection2(True)
            for i, (ref, obj, _) in enumerate(chosen):
                if not v.SelectEntity(obj, i > 0):
                    raise SwError(f"{ref} is not visible in {v.Name}.")

            def add() -> int:
                with SW.unbatched():  # this command needs SolidWorks' idle work: in a batch it takes 20 s, or does not come back
                    return doc.Extension.AddOrdinateDimension(kind, x, y, 0)

            error = _no_dim_prompt(add)
            doc.SetPickMode()  # further selections would go on adding to the row
        finally:
            doc.ClearSelection2(True)
            _to_the_sheet(drw)
    new = [(n, dd, dim) for n, dd, dim in _view_dims(v) if n not in before]
    want = sorted(abs(at - chosen[0][2]) / v.ScaleDecimal for _, _, at in chosen)
    got = sorted(abs(dim.SystemValue) for _, _, dim in new)
    if error or len(got) != len(want) or any(abs(a - b) > 1e-6 for a, b in zip(got, want)):
        if new:
            _delete(doc, *[dd.GetAnnotation() for _, dd, _ in new])
        why = const_name("swCreateOrdDimErr_", error) if error else f"it wrote {[round(to_mm(a), 3) for a in got]} for {[round(to_mm(b), 3) for b in want]} mm"
        raise SwError(f"SolidWorks did not add these ordinate dimensions ({why}), and none was left. Give another position, or fewer references.")
    rows = [{"dimension": n, "value": round(to_mm(dim.SystemValue), 4) + 0.0, "position_mm": [round(to_mm(c), 2) for c in list(SW.cast(dd.GetAnnotation(), "IAnnotation").GetPosition())[:2]]}
            for n, dd, dim in new]
    return {"ordinate": orientation, "unit": "mm", "dimensions": sorted(rows, key=lambda r: r["value"]), **({"in_line_with_another": same} if same else {})}


def _move_clear(drw: Any, v: Any, name: str, ann: Any) -> None:
    """Move the text of a view's dimension `name` to the nearest place clear of the views, the title block, the notes, the
    tables and the view's other dimensions."""
    b = _annotation_box(ann)
    others = [_annotation_box(SW.cast(d.GetAnnotation(), "IAnnotation")) for n, d, _ in _view_dims(v) if n != name]
    if b is None:
        return
    spot = _free_box(_drawing_area(drw), b[2] - b[0], b[3] - b[1], _taken_boxes(drw) + [o for o in others if o is not None], (b[0], b[3]), gap=0.004)
    if spot is not None:
        x, y = list(ann.GetPosition())[:2]
        ann.SetPosition2(x + spot[0] - b[0], y + spot[1] - b[3], 0)


def _with_ordinates(outline: tuple, rows: list[tuple[float, float, float, float]]) -> tuple[float, float, float, float]:
    """Outline of a view grown by its rows of ordinate dimensions, given as (x, y) of each text and how far that reaches
    out above or below the view, and beside it: the texts stand square to the row, so they need more than one row's room."""
    x0, y0, x1, y1 = outline
    a0, b0, a1, b1 = outline
    for x, y, up, across in rows:
        if y > y1:
            b1 = max(b1, y + up)
        elif y < y0:
            b0 = min(b0, y - up)
        elif x < x0:
            a0 = min(a0, x - across)
        elif x > x1:
            a1 = max(a1, x + across)
    return a0, b0, a1, b1


def _ordinates(v: Any) -> list[tuple[float, float, float, float]]:
    C = SW.C
    out = []
    for _, dd, _ in _view_dims(v):
        if dd.GetType() in (C.swOrdinateDimension, C.swHorOrdinateDimension, C.swVertOrdinateDimension):
            ann = SW.cast(dd.GetAnnotation(), "IAnnotation")
            x, y = list(ann.GetPosition())[:2]
            out.append((x, y, _text_depth(ann, False), _text_depth(ann, True)))
    return out


def _outside(at: tuple[float, float], outline: tuple, grown: tuple, vertical: bool) -> tuple[float, float]:
    """A dimension's place beside the view, moved out of the ordinate row it sits in; one on the view stays there."""
    i = 0 if vertical else 1
    c = at[i]
    if c > outline[i + 2]:
        c = max(c, grown[i + 2] + 0.001)
    elif c < outline[i]:
        c = min(c, grown[i] - 0.001)
    return (c, at[1]) if vertical else (at[0], c)


def _next_spot(v: Any, vertical: bool, leave_out: Any = None) -> tuple[float, float]:
    """Text position for a new dimension of a view, outside the dimensions (without leave_out) it has."""
    there = [tuple(list(SW.cast(dd.GetAnnotation(), "IAnnotation").GetPosition())[:2]) for _, dd, _ in _view_dims(v)
             if leave_out is None or SW.app.IsSame(dd, leave_out) != 1]
    o = _outline(v)
    grown = _with_ordinates(o, _ordinates(v))
    return _dimension_spot((grown[0], o[1], grown[2], o[3]) if vertical else (o[0], grown[1], o[2], grown[3]), there, vertical)


def _dimension_spot(outline: tuple, there: list[tuple], vertical: bool) -> tuple[float, float]:
    """Text position for a new dimension without one: above the view, or left of it for a vertical dimension, a row (8 mm)
    further out than the dimensions with their text at `there` on that side."""
    x0, y0, x1, y1 = outline
    if vertical:
        rows = [x0 - x for x, y in there if x < x0 and y0 <= y <= y1]
        return x0 - max([0.012] + [d + 0.008 for d in rows]), (y0 + y1) / 2
    rows = [y - y1 for x, y in there if y > y1 and x0 <= x <= x1]
    return (x0 + x1) / 2, y1 + max([0.012] + [d + 0.008 for d in rows])


@tool(WRITES)
def broken_view(
    view: Annotated[str, Field(description="View name.")],
    start: Annotated[list[float], Field(description="Model point [x, y, z] in mm where the removed section begins.")],
    end: Annotated[list[float], Field(description="Model point [x, y, z] in mm where it ends; the part between the two is cut out of the view.")],
    style: Annotated[Literal["zigzag", "small_zigzag", "straight", "curve", "jagged"], Field(description="Break line style.")] = "zigzag",
) -> dict:
    """Broken view: shorten a long part (spar, stringer, tube, rail) by cutting out a uniform middle
    section between two model points. The break runs across the direction in which the points differ most
    on the sheet."""
    doc = SW.active("drawing")
    drw = SW.drawing(doc)
    C = SW.C
    v = _view(drw, view)
    before = [round(to_mm(c), 2) for c in _outline(v)]
    a, b = _to_sheet(v, start), _to_sheet(v, end)
    px, py = list(v.Position)[:2]
    horizontal_gap = abs(b[0] - a[0]) >= abs(b[1] - a[1])
    if max(abs(b[0] - a[0]), abs(b[1] - a[1])) < 1e-4:
        raise SwError("start and end are at the same place in this view.")
    # break positions are offsets from the view's position on the sheet
    p1, p2 = sorted((a[0] - px, b[0] - px) if horizontal_gap else (a[1] - py, b[1] - py))
    orient = C.swBreakLineVertical if horizontal_gap else C.swBreakLineHorizontal
    styles = {"zigzag": C.swBreakLine_ZigZag, "small_zigzag": C.swBreakLine_SmallZigZag, "straight": C.swBreakLine_Straight,
              "curve": C.swBreakLine_Curve, "jagged": C.swBreakLine_Jagged}
    breaks = SW.cast_all(v.GetBreakLines() or [], "IBreakLine")
    for other in breaks:  # SolidWorks adds none over another, and returns nothing or a break line that is on no view
        q1, q2 = sorted(other.GetPosition(i) for i in (0, 1))
        if other.Orientation == orient and p1 < q2 and q1 < p2:
            raise SwError(f"The part of {view} between start and end overlaps a break that the view has already. Give points clear of that one.")
    doc.ClearSelection2(True)
    doc.Extension.SelectByID2(view, "DRAWINGVIEW", 0, 0, 0, False, 0, None, 0)
    line = v.InsertBreak3(orient, p1, p2, styles[style], 1, False)
    doc.ClearSelection2(True)
    if line is None or len(v.GetBreakLines() or []) == len(breaks):
        raise SwError(f"SolidWorks added no break to {view}; both points must lie within the view and clear of its other breaks.")
    # in a view that is broken already the new break shows at once, and IsBroken says nothing about it
    for _ in range(2):  # BreakView can leave the view whole, with the break lines drawn across it
        doc.Extension.SelectByID2(view, "DRAWINGVIEW", 0, 0, 0, False, 0, None, 0)
        drw.BreakView()
        doc.ClearSelection2(True)
        doc.ForceRebuild3(True)
        if v.IsBroken():
            break
    else:
        SW.cast(line, "IBreakLine").Select(False, None)
        gone = doc.Extension.DeleteSelection2(0)
        doc.ClearSelection2(True)
        raise SwError(f"SolidWorks did not break {view}; {'its break lines were taken off again' if gone else 'its break lines are still on it'}. "
                      "Call again, or choose other points.")
    out = _view_result(v)
    out["outline_before_mm"] = before
    return out


@tool(WRITES)
def breakout_section(
    view: Annotated[str, Field(description="View name.")],
    center: Annotated[list[float], Field(description="Centre of the cut-away region as a model point [x, y, z] in mm.")],
    radius: Annotated[float, Field(gt=0, description="Radius of the circular cut-away region in model mm.")],
    depth: Annotated[float, Field(gt=0, description="How deep to cut, in model mm from the front of the part as seen in the view (reach the bore, pocket or thread to show).")],
) -> dict:
    """Break-out section: cut away a circular region of a view to a depth, showing an internal bore, pocket
    or insert without a separate section view. cut_faces counts the flat faces it cut."""
    doc = SW.active("drawing")
    drw = SW.drawing(doc)
    v = _view(drw, view)
    sx, sy = _view_sketch_xy(v, *_region(v, center, radius))
    before, sections = _cut_faces(v), len(v.GetBreakOutSections() or [])
    missed = "The break-out cut no material; increase depth or move the centre onto the part."
    with _sketching(doc, drw, v) as made:
        _sketched(doc, made, lambda sm: [sm.CreateCircleByRadius(sx, sy, 0, mm(radius))], "break-out region")
        ok = drw.CreateBreakOutSection(mm(depth))
        doc.ClearSelection2(True)
        made += list(v.GetBreakOutSections() or [])[sections:]
        doc.ForceRebuild3(True)
        if not ok:
            raise SwError("SolidWorks could not create the break-out section; the region must overlap the part in the view.")
        after = _cut_faces(v)
        new = _new_faces(before, after)
        nothing = _same_areas(before, after)
        if nothing and not _only_surfaces(v):
            raise SwError(missed)
    out = _view_result(v)
    out["cut_faces"] = sum(flat for flat, _ in new)  # none where the depth ends inside a bore, which is open to the viewer then
    if nothing:
        out["warning"] = missed
    return out


def _region(view: Any, center: list[float], radius: float) -> list[float]:
    """The centre on the sheet (metres) of a circle to draw on a view. Beside the part SolidWorks makes an empty detail or
    break-out of one, and reports success."""
    x, y = _to_sheet(view, center)
    r = mm(radius) * view.ScaleDecimal
    # the ends of a broken view are drawn nearer to each other, but places in it are still those of the whole part
    if not view.IsBroken() and not _overlap((x - r, y - r, x + r, y + r), _outline(view)):
        raise SwError(f"The region around {center} lies outside {view.Name}; give a centre on the part as seen in the view.")
    return [x, y]


def _cut_faces(view: Any) -> list[tuple[bool, list[float]]]:
    """The hatched faces of a view: whether each is flat (SolidWorks hatches the round wall of a break-out as well), and its
    box and area."""
    out = []
    hatches = SW.cast_all(view.GetFaceHatches() or [], "IFaceHatch")  # held to the end: a face is gone with the hatch it came from
    for h in hatches:
        if h is None or (face := SW.cast(h.Face, "IFace2")) is None:
            continue
        box = face.GetBox
        out.append((bool(SW.cast(face.GetSurface(), "ISurface").IsPlane()), [*(box() if callable(box) else box), face.GetArea()]))
    return out


def _new_faces(before: list[tuple[bool, list[float]]], after: list[tuple[bool, list[float]]]) -> list[tuple[bool, list[float]]]:
    """The faces that were not there before, told by their place and size."""
    return [f for f in after if not any(max(abs(a - b) for a, b in zip(f[1], was[1])) < 1e-7 for was in before)]


def _same_areas(before: list[tuple[bool, list[float]]], after: list[tuple[bool, list[float]]]) -> bool:
    """Whether a break-out left the hatched faces as they were. The faces themselves do not tell: one inside an earlier
    break-out may only divide the faces of that, and a deeper one over it can have fewer."""
    return all(math.isclose(*(sum(f[6] for flat, f in faces if flat == kind) for faces in (before, after)), rel_tol=1e-7, abs_tol=1e-9) for kind in (True, False))


def _room(outline: tuple, area: tuple, taken: list[tuple]) -> dict[str, float]:
    """Free distance on each side of a view up to what lies beside it (another view, the title block, a table, a note),
    or up to the border (metres)."""
    x0, y0, x1, y1 = outline
    room = {"top": area[3] - y1, "bottom": y0 - area[1], "right": area[2] - x1, "left": x0 - area[0]}
    for a0, b0, a1, b1 in taken:
        if a0 < x1 and a1 > x0:  # overlaps across: above or below
            if b0 >= y1:
                room["top"] = min(room["top"], b0 - y1)
            elif b1 <= y0:
                room["bottom"] = min(room["bottom"], y0 - b1)
        if b0 < y1 and b1 > y0:  # beside
            if a0 >= x1:
                room["right"] = min(room["right"], a0 - x1)
            elif a1 <= x0:
                room["left"] = min(room["left"], x0 - a1)
    return {k: max(0.0, v - 0.002) for k, v in room.items()}


def _beyond(box: tuple, outline: tuple) -> list[tuple]:
    """The parts of a box below, above, left and right of a view's outline: _room passes over a box that reaches into that."""
    (a0, b0, a1, b1), (x0, y0, x1, y1) = box, outline
    parts = (a0, b0, a1, min(b1, y0)), (a0, max(b0, y1), a1, b1), (a0, b0, min(a1, x0), b1), (max(a0, x1), b0, a1, b1)
    return [p for p in parts if p[0] < p[2] and p[1] < p[3]]


def _text_depth(ann: Any, vertical: bool) -> float:
    """How far a dimension's text reaches across its row (sheet metres): its height, or its width when the
    text reads horizontally on a vertical dimension (ASME unidirectional)."""
    data = SW.cast(ann.GetDisplayData(), "IDisplayData")
    best = 0.0
    for i in range(data.GetTextCount() if data is not None else 0):
        h = data.GetTextHeightAtIndex(i)
        across_is_width = vertical == (abs(math.sin(data.GetTextAngleAtIndex(i))) < 0.5)
        best = max(best, len(data.GetTextAtIndex(i) or "") * h * 0.8 if across_is_width else h)
    return best


def _along(ann: Any, vertical: bool) -> tuple[float, float, tuple[float, float]] | None:
    """How long a linear dimension is on the sheet, where its text goes along the line, and from where to where the two take up
    its row. A text far beyond the extension lines (SolidWorks puts those of a sketch it dimensioned by itself there) comes back
    between them, or right beside them when it is wider than that. None when it draws no text or not both arrows."""
    from .tools_check import _texts, bounds

    data = SW.cast(ann.GetDisplayData(), "IDisplayData")
    boxes = _texts(data) if data is not None else []
    if not boxes or data.GetArrowHeadCount() < 2:
        return None
    i = 1 if vertical else 0
    ends = [list(data.GetArrowHeadAtIndex2(k))[i] for k in range(data.GetArrowHeadCount())]
    size, middle = max(ends) - min(ends), (max(ends) + min(ends)) / 2
    b = bounds([p for box in boxes for p in box])
    width, at = b[i + 2] - b[i], list(ann.GetPosition())[i] - middle  # the position is the middle of the text
    beside = (size + width) / 2 + 0.005
    if abs(at) > beside + 0.005:
        at = 0.0 if width + 0.006 <= size else math.copysign(beside, at)
    return size, middle + at, (middle + min(-size / 2, at - width / 2), middle + max(size / 2, at + width / 2))


def _is_vertical(ann: Any) -> bool | None:
    """Whether a linear dimension measures vertically on the sheet, from its first extension line (which runs
    across the measured direction); None for aligned dimensions."""
    data = SW.cast(ann.GetDisplayData(), "IDisplayData")
    if data is None or data.GetLineCount() < 1:
        return None
    line = list(data.GetLineAtIndex3(0))
    dx, dy = abs(line[7] - line[4]), abs(line[8] - line[5])
    if min(dx, dy) > 0.02 * max(dx, dy, 1e-12):
        return None
    return dx > dy


def _dim_names(full: list[str]) -> list[str]:
    """Names for the dimensions of a view from their full names ('D1@Sketch1@bracket.Part'): without the part where that
    is enough, as parts have the same default names, and numbered where one dimension is shown twice."""
    short = ["@".join(n.split("@")[:2]) for n in full]
    names = [s if short.count(s) == 1 else n for s, n in zip(short, full)]
    return [n if names.count(n) == 1 else f"{n} #{names[:i + 1].count(n)}" for i, n in enumerate(names)]


def _view_dims(v: Any) -> list[tuple[str, Any, Any]]:
    """(name, IDisplayDimension, IDimension) for every dimension shown in a view."""
    out = []
    dd = v.GetFirstDisplayDimension5()
    while dd is not None:
        dd = SW.cast(dd, "IDisplayDimension")
        dim = SW.cast(dd.GetDimension2(0), "IDimension")
        if dim is not None:
            out.append((dd, dim))
        dd = dd.GetNext5()
    return [(name, *pair) for name, pair in zip(_dim_names([dim.FullName for _, dim in out]), out)]


def _find_dim(names: dict[str, str], name: str, view: str) -> str:
    """The listed name of a dimension given by that name or by its full name; `names` maps the first to the second."""
    if name in names:
        return name
    if full := [n for n, f in names.items() if f == name]:
        return full[0]
    if several := sorted(n for n in names if n.startswith((name + "@", name + " #"))):
        raise SwError(f"{view} shows '{name}' of several parts; name the one you mean: {', '.join(several)}.")
    raise SwError(f"No dimension '{name}' in {view}. Dimensions: {sorted(names)}")


# symbols of the drawing font: as they are written here, and as SolidWorks keeps them in a text
_SYMBOLS = {"Ø": "<MOD-DIAM>", "↧": "<HOLE-DEPTH>", "⌴": "<HOLE-SPOT>", "⌵": "<HOLE-SINK>", "°": "<MOD-DEG>", "±": "<MOD-PM>"}
_TEXT_PARTS = {"prefix": "swDimensionTextPrefix", "suffix": "swDimensionTextSuffix", "above": "swDimensionTextCalloutAbove", "below": "swDimensionTextCalloutBelow"}
_DIAMETER = re.compile(r"<MOD-DIAM>\s*$")
_RADIUS = re.compile(r"S?R\s*$")
_RADIUS_ALONE = re.compile(r"(?:(?<![^\W\d_])|(?<=\d[xX]))S?R\s*$")  # 'R', '4X R' and '4XR', not 'OUTER'


def _tagged(text: str) -> str:
    text = text.replace("⌀", "Ø")
    for symbol, tag in _SYMBOLS.items():
        text = text.replace(symbol, tag)
    return text


def _as_shown_text(text: str) -> str:
    """A text as SolidWorks keeps it, with its symbols as they are drawn."""
    for symbol, tag in _SYMBOLS.items():
        text = text.replace(tag, symbol)
    return re.sub(r"<[^>]*>", "", text)


def _text_lines(pieces: list[tuple[str, float, float, float, float]]) -> str:
    """The text an annotation shows, line by line, from the pieces SolidWorks draws: (text, x, y, height, angle)."""
    lines: list[list[Any]] = []  # how far down the line is, its text
    for text, x, y, height, angle in pieces:
        text = _as_shown_text(text)
        down = x * math.sin(angle) - y * math.cos(angle)
        if line := next((n for n in lines if abs(n[0] - down) < 0.5 * height), None):  # a stacked tolerance comes sign by sign
            line[1] += text
        else:
            lines.append([down, text])
    return "\n".join(s for _, text in lines if (s := " ".join(text.split())))


def _shown_text(ann: Any) -> str:
    data = SW.cast(ann.GetDisplayData(), "IDisplayData")
    return _text_lines([(data.GetTextAtIndex(i) or "", *list(data.GetTextPositionAtIndex(i))[:2], data.GetTextHeightAtIndex(i), data.GetTextAngleAtIndex(i))
                        for i in range(data.GetTextCount() if data is not None else 0)])


def _text_spec(name: str, spec: dict[str, str]) -> dict[str, str]:
    """Checked texts of a dimension, by part, with the symbols as SolidWorks keeps them."""
    if unknown := sorted(set(spec) - set(_TEXT_PARTS)):
        raise SwError(f"{name}: a dimension's text has the parts {', '.join(_TEXT_PARTS)}, not {', '.join(unknown)}.")
    if not spec:
        raise SwError(f"{name}: give prefix, suffix, above or below.")
    return {part: re.sub(r"\r\n?|\n", "\r\n", _tagged(str(text))) for part, text in spec.items()}  # with a \n alone all of it comes onto one line


def _prefixed(text: str, was: str, round_size: bool) -> str:
    """A new prefix; the Ø or R of the size stands in the same place and stays behind it. Only the dimension of a diameter or
    radius (round_size) has an R there: a length can have a prefix that ends in one, such as 'OVER'."""
    if size := _DIAMETER.search(was):
        own = _DIAMETER
    elif round_size and (size := _RADIUS.search(was)):  # the last thing there, also behind a text without a space: '4XR'
        own = _RADIUS_ALONE
    return text if size is None or own.search(text) else text + size.group(0)


_LINE = rf"<MOD-DIAM>\s*{_FIGURE}(?:{_DEPTH}|{_THRU})"
_HOLE, _BARE_HOLE = (re.compile(rf"(?:(?P<above>.*?)\r?\n)??(?P<prefix>[^\r\n]*?)(?P<hole>{lines})(?P<suffix>.*)", re.DOTALL)
                     for lines in (rf"{_LINE}(?:\r?\n{_LINE})*", rf"<MOD-DIAM>\s*{_FIGURE}"))  # a stepped hole has several lines


def _value_of(dd: Any) -> str:
    """What the value in the callout of a hole made with a cut is when that has a chamfer or a counterbore: 'countersink diameter' or
    'counterbore diameter', with the hole as text above it. '' for one that has the hole as its value, and for other dimensions."""
    if not dd.IsHoleCallout() or not dd.ShowDimensionValue:
        return ""
    prefix = dd.GetText(SW.C.swDimensionTextPrefix) or ""
    return "countersink diameter" if "<HOLE-SINK>" in prefix else "counterbore diameter" if "<HOLE-SPOT>" in prefix else ""


def _hole_above(dd: Any) -> re.Match[str] | None:
    """The lines of the hole above such a value, with the texts around them; None where there are none."""
    text = dd.GetText(SW.C.swDimensionTextCalloutAbove) or "" if _value_of(dd) else ""
    return _HOLE.fullmatch(text) or _BARE_HOLE.fullmatch(text)


def sizes_written(doc: Any, dd: Any, dim: Any) -> list[tuple[str, float, float]]:
    """The sizes in the callout of a hole that was cut: 'diameter' or 'length', the value and by how much it can be rounded (metres).
    The first is that of the dimension, the others are read from the text."""
    texts = [dd.GetText(part) or "" for part in (SW.C.swDimensionTextCalloutAbove, SW.C.swDimensionTextSuffix)]
    return [("diameter", abs(dim.SystemValue), 0.0), *((kind, *_length(doc, dd, n)) for kind, tag in (("diameter", "<MOD-DIAM>"), ("length", "<HOLE-DEPTH>"))
                                                       for text in texts for n in re.findall(rf"{tag}\s*({_FIGURE})", text))]


def _in_callout(name: str, dd: Any, part: str, text: str) -> tuple[str, str] | None:
    """Which part of a cut hole's callout a text goes into and what that part then holds: the size, depth and THRU of the hole
    are text there as well and stay. None where the text is the whole part."""
    if part == "below" or not dd.IsHoleCallout() or not dd.ShowDimensionValue:
        return None
    if _value_of(dd):
        if (line := _hole_above(dd)) is None:
            raise SwError(f"The size of the hole is not found in the callout {name}, so {part} could write over it. Put the text into below.")
        if part == "prefix" and "\n" in text or re.search(_LINE, text):
            raise SwError(f"{name}: " + ("the prefix is on the line of the hole; lines above that go into above." if part == "prefix" else
                                         f"a size with a depth or THRU in {part} would be taken for that of the hole. Put it into below."))
        if part == "suffix" and "\n" in line["hole"] and _HOLE_END.search(text):
            raise SwError(f"{name} has the sizes of a stepped hole in several lines, which SolidWorks writes itself: no depth or THRU can be put into them.")
        now = {k: v if v and not v.isspace() else "" for k, v in line.groupdict().items()}
        now[part] = _DIAMETER.sub("", text) if part == "prefix" else text  # the line has its Ø
        if part == "suffix" and _HOLE_END.search(text):  # another depth, or THRU, instead of the one there
            now["hole"] = re.sub(rf"(?:{_DEPTH}|{_THRU})\Z", "", now["hole"])
        ahead = f"{now['above']}\r\n" * bool(now["above"]) + now["prefix"]
        # when the model changes SolidWorks writes the line anew, and drops what stands behind it unless something is in front too
        return "above", (ahead or " " * bool(now["suffix"])) + now["hole"] + now["suffix"]
    if part == "suffix" and not _HOLE_END.search(text) and (own := _HOLE_END.match(dd.GetText(SW.C.swDimensionTextSuffix) or "")):
        return part, own[0] + text
    return None


def _holding(dd: Any) -> list[tuple[str, str]]:
    """The numbers in front of the hole's line in a callout that keep SolidWorks from bringing that line up to date when the model changes, each
    with the size it is taken for. Measured: one that is a size of the line without its zeros, 2 for 20.00 and 1 for 10.00."""
    line = _hole_above(dd)
    if line is None or "\n" in line["hole"]:  # several lines are written anew whatever stands there
        return []
    sizes = [n for n in re.findall(rf">\s*({_FIGURE})", line["hole"]) if "/" not in n]
    return [(n, size) for n in dict.fromkeys(re.findall(r"\d+(?:[.,]\d+)?", f"{line['above'] or ''} {line['prefix']}")) for size in sizes
            if n == size.rstrip("0.,") and float(n) != float(size.replace(",", "."))]


def _present_depth(dd: Any) -> str:
    """The suffix that writes the depth anew into the hole's line of a callout, with what stands behind it."""
    line = _hole_above(dd)
    return f"{' THRU' if 'THRU' in line['hole'] else '↧<depth now>'}{_as_shown_text(line['suffix'])}"


def _left_behind(name: str, dd: Any) -> str:
    """What to say of a callout in which SolidWorks will not keep the sizes, or the texts, when the model changes."""
    line = _hole_above(dd)
    if holding := _holding(dd):
        numbers = {n for n, _ in holding}
        moved = {part: _as_shown_text(text) for part in ("above", "prefix") if numbers & set(re.findall(r"\d+(?:[.,]\d+)?", text := line[part] or ""))}
        call = {**dict.fromkeys(moved, ""), "below": "\n".join(t.strip() for t in (*moved.values(), _as_shown_text(dd.GetText(SW.C.swDimensionTextCalloutBelow) or "")) if t), "suffix": _present_depth(dd)}
        return (f"SolidWorks does not bring the size and depth of this hole up to date when the model changes, because it takes the {' and the '.join(f'{n} in front for {size}' for n, size in holding)}. "
                f"Move that text below. If the model has changed since it was put there, the depth here is the old one: write the present one in the same call, text={{'{name}': {call}}}. "
                "If the diameter has changed too, delete the callout in SolidWorks and make a new one.")
    if line and "\n" in line["hole"] and line["suffix"].strip():
        return f"SolidWorks drops '{_as_shown_text(line['suffix']).strip()}' behind the lines of this stepped hole with the next rebuild. Put it into prefix, above or below."
    return ""


def _set_texts(texts: list[tuple[str, Any, dict[str, str]]], undo: list[Any]) -> None:
    """Put checked texts on (name, IDisplayDimension, texts); what puts the old ones back goes on the list `undo`."""
    C = SW.C
    round_sizes = C.swRadialDimension, C.swDiameterDimension, C.swRadialLinearDimension, C.swDiametricLinearDimension
    for name, dd, parts in texts:
        for part, text in parts.items():
            inside = _in_callout(name, dd, part, text)
            part, text = inside or (part, text)
            which = getattr(C, _TEXT_PARTS[part])
            old = dd.GetText(which)
            undo.append(partial(dd.SetText, which, old))
            if part == "prefix":
                text = _prefixed(text, old, dd.GetType() in round_sizes)
            dd.SetText(which, text)
            if dd.GetText(which) != text:
                raise SwError(f"SolidWorks did not take the {part} of {name}: it reads '{dd.GetText(which)}'.")


_TOLERANCES = {"none": "swTolNONE", "basic": "swTolBASIC", "symmetric": "swTolSYMMETRIC", "bilateral": "swTolBILAT", "limit": "swTolLIMIT",
               "min": "swTolMIN", "max": "swTolMAX", "fit": "swTolFIT", "fit_with_tolerance": "swTolFITWITHTOL",
               "fit_tolerance_only": "swTolFITTOLONLY"}
_WITH_LIMITS = ("symmetric", "bilateral", "limit", "fit_with_tolerance", "fit_tolerance_only")  # the sheet gives their deviations as numbers


def _tolerance_spec(name: str, spec: dict[str, Any]) -> tuple[str, tuple[float, float] | None, tuple[str, str] | None]:
    """A checked tolerance: its type, the lower and upper deviation (in the units given) and the hole and shaft fits."""
    if unknown := sorted(set(spec) - {"type", "plus", "minus", "upper", "lower", "hole", "shaft"}):
        raise SwError(f"{name}: a tolerance takes type, plus, minus, upper, lower, hole and shaft, not {', '.join(unknown)}.")
    try:
        plus, minus, upper, lower = (float(spec[k]) if spec.get(k) is not None else None for k in ("plus", "minus", "upper", "lower"))
    except (TypeError, ValueError):
        raise SwError(f"{name}: plus, minus, upper and lower are numbers.") from None
    if not all(math.isfinite(v) for v in (plus, minus, upper, lower) if v is not None):
        raise SwError(f"{name}: plus, minus, upper and lower are numbers, not nan or inf.")
    signed = upper is not None or lower is not None
    kind = str(spec.get("type") or ("bilateral" if signed or minus not in (None, plus) else "symmetric")).lower()
    if kind not in _TOLERANCES:
        raise SwError(f"{name}: tolerance type must be one of {', '.join(_TOLERANCES)}.")
    classes = str(spec.get("hole") or "").strip(), str(spec.get("shaft") or "").strip()
    if any(classes) and not kind.startswith("fit"):
        raise SwError(f"{name}: hole and shaft classes go with type fit (H7), fit_with_tolerance (H7 and its limits) or fit_tolerance_only (the limits), not with {kind}.")
    if (kind.startswith("fit") or kind in ("none", "basic", "min", "max")) and any((plus, minus, upper, lower)):
        raise SwError(f"{name}: type {kind} takes no plus, minus, upper or lower{', as the class gives the limits' if kind.startswith('fit') else ''}; "
                      "limits of your own go with symmetric, bilateral or limit.")
    if kind.startswith("fit"):
        if not any(classes):
            raise SwError(f"{name}: a fit needs hole (e.g. 'H7') and/or shaft (e.g. 'g6') classes.")
        if kind == "fit_tolerance_only" and all(classes):
            raise SwError(f"{name}: with a hole and a shaft class SolidWorks writes no limits, so of fit_tolerance_only nothing would be left on the sheet; "
                          "use type fit, or give one class.")
        for text, hole in zip(classes, (True, False)):
            if text:
                try:
                    fits.parse(text, hole)
                except SwError as e:
                    raise SwError(f"{name}: {e}") from None
        return kind, None, classes
    if kind in ("none", "basic", "min", "max"):
        return kind, None, None
    if signed:
        if upper is None or lower is None or plus is not None or minus is not None:
            raise SwError(f"{name}: give both upper and lower (deviations with their sign), or plus and minus.")
    else:
        plus, minus = plus or 0.0, (plus if kind == "symmetric" and minus is None else minus) or 0.0
        if minus < 0:
            raise SwError(f"{name}: minus is how far the size may go below nominal. For two limits on the same side give them "
                          f"with their sign as upper and lower, e.g. upper: {plus:g}, lower: {-minus:g}.")
        if plus <= 0 and minus <= 0:
            raise SwError(f"{name}: give plus (and minus) tolerance values above 0.")
        upper, lower = plus, -minus
    if lower >= upper:
        raise SwError(f"{name}: the lower deviation {lower:g} is not below the upper one {upper:g}.")
    if kind == "symmetric" and abs(upper + lower) > 1e-9:
        raise SwError(f"{name}: a symmetric tolerance has equal plus and minus; use type bilateral.")
    return kind, (lower, upper), None


def _sizes_of(dd: Any) -> list[callout.Size]:
    """The sizes inside a hole callout; none for another dimension, or when SolidWorks does not let them be read."""
    if not dd.IsHoleCallout():
        return []
    try:
        return callout.sizes(dd)
    except (SwError, pywintypes.com_error, OSError):  # an OSError is a call at a place in memory that is not the function's
        return []


def _toleranced(name: str, dd: Any, dim: Any, of: str | None, kind: str) -> Any:
    """What a tolerance of a kind goes on: the dimension, or the size meant in a hole callout, which SolidWorks keeps apart."""
    sizes = _sizes_of(dd)
    if sizes:
        return sizes[callout.choose([s.name for s in sizes], of)]
    if dd.IsHoleCallout() and not dd.ShowDimensionValue:
        raise SwError(f"{name} is the callout of a Hole Wizard hole whose sizes cannot be read here, and a tolerance on the whole of it does not come onto the "
                      "sheet. Write it with text: {below: ...}, or dimension the hole with drawing_dimension and put it there.")
    if value := _value_of(dd):
        if kind == "none" or value.startswith(" ".join((of or "").lower().replace("_", " ").split()) or "-"):
            return dim
        hole = _as_shown_text((_hole_above(dd) or {"hole": "above it"})["hole"]).replace("\r\n", ", ")
        raise SwError(f"The value of {name} is {'the chamfer' if 'sink' in value else 'the counterbore'}, and the hole ({hole}) is text in it, which takes no tolerance. "
                      "Dimension the hole with drawing_dimension(kind='auto') on the round edge of its bore and put the tolerance there. "
                      f"For a tolerance on the value itself give of: '{value}'.")
    if of:
        raise SwError(f"{name} is not a hole callout with several sizes; leave out 'of'.")
    return dim


def _written_in(doc: Any, dd: Any, angular: bool) -> tuple[float, str] | None:
    """The unit a dimension's numbers have on the sheet: its size in mm (or degrees) and its name; None when they are no
    plain decimals (fractions, feet and inches, degrees with minutes)."""
    C, ext = SW.C, SW.cast(doc.Extension, "IModelDocExtension")
    own = not dd.GetUseDocUnits()
    unit = dd.GetUnits() if own else ext.GetUserPreferenceInteger(C.swUnitsAngular if angular else C.swUnitsLinear, 0)
    if angular:
        return (1.0, "deg") if unit == C.swDEGREES else None
    if (dd.GetFractionBase() if own else ext.GetUserPreferenceInteger(C.swUnitsLinearDecimalDisplay, 0)) == C.swFRACTION or unit == C.swFEETINCHES:
        return None
    return _LENGTH_UNITS.get(unit)


def _places_for(values: list[float]) -> int | None:
    """The fewest decimals that write these numbers out, None when six do not (0.1 mm in inches)."""
    return next((n for n in range(7) if all(abs(round(v, n) - v) < 1e-9 for v in values)), None)


def _written(size: float, deviations: list[float], as_sizes: bool) -> list[float]:
    """The numbers that decimals have to write out for a tolerance: its two limits of size when it is given by them (as_sizes),
    unless the size itself cannot be written out (100/3); then, as for the other types, the deviations."""
    sizes = [size + d for d in deviations]
    return sizes if as_sizes and _places_for(sizes) is not None else deviations


_NUMBER = re.compile(r"\d*[.,]?\d+")


def _rounded(text: str, size: float, deviations: tuple[float, float], as_sizes: bool, unit: str) -> str | None:
    """What to say when a text gives a tolerance with too few decimals (0.015 reads 0.02 with two of them), None when it does
    not or the numbers are not in it. `as_sizes`: it is written as the two limits of size."""
    wrong, exact = [], _written(size, list(deviations), as_sizes)
    for d, given in zip(deviations, exact):
        value, found = size + d if as_sizes else abs(d), []
        for number in _NUMBER.findall(text):
            places = len(re.split("[.,]", number)[1]) if not number.isdigit() else 0
            if abs(float(number.replace(",", ".")) - value) <= 0.5 / 10**places + 1e-9:
                found.append((places, number))
        if found and abs(round(given, max(found)[0]) - given) > 1e-9:
            wrong.append(f"{_fixed(value, 6)} reads {max(found)[1]}")
    if not wrong:
        return None
    n = _places_for(exact)
    return (f"On the sheet {' and '.join(dict.fromkeys(wrong))} {unit}: "
            + (f"set decimals to {n} to write it out." if n is not None else "no number of decimals writes it out; set a tolerance that is a round one in this unit."))


def _dimension_tolerance(tol: Any) -> tuple[int, float, float, str, str]:
    """The tolerance of a model dimension (IDimensionTolerance) in the form of callout.Size.tolerance()."""
    C = SW.C
    kind = tol.Type if tol is not None else C.swTolNONE
    if kind == C.swTolNONE:
        return kind, 0.0, 0.0, "", ""
    if kind in (C.swTolBLOCK, getattr(C, "swTolGeneral", None)):  # GetMaxValue would give what an earlier tolerance left behind
        return kind, tol.GetMinValue2()[1], tol.GetMaxValue2()[1], "", ""
    return kind, tol.GetMinValue(), tol.GetMaxValue(), tol.GetHoleFitValue() or "", tol.GetShaftFitValue() or ""


_TENTH = 0.00254  # mm, 0.0001 in: the step of the limits of fits in inches


def _in_inches(doc: Any) -> bool:
    return SW.cast(doc.Extension, "IModelDocExtension").GetUserPreferenceInteger(SW.C.swUnitsLinear, 0) in (3, 5)  # swINCHES, swFEETINCHES


def _tenths(limits: tuple[float, float]) -> tuple[float, float]:
    """Limits in mm as whole 0.0001 in."""
    low, high = (round(round(v / _TENTH) * _TENTH, 6) + 0.0 for v in limits)
    return low, high


def _tolerance_row(doc: Any, dd: Any, held: tuple[int, float, float, str, str], size: float, angular: bool, text: str) -> dict[str, Any] | None:
    """A tolerance as view_dimensions lists it, None when there is none; `held` and `size` are in metres or radians, and
    `text` is what the sheet says."""
    C = SW.C
    kind, low, high, hole, shaft = held
    if kind == C.swTolNONE:
        return None
    # block and general come from the document's tables: they can be read, not set
    types = {getattr(C, c): k for k, c in _TOLERANCES.items()} | {C.swTolBLOCK: "block", getattr(C, "swTolGeneral", None): "general"}
    name = types.get(kind) or const_name("swTol", kind).lower()
    row: dict[str, Any] = {"type": name}
    if name.startswith("fit"):
        row.update(hole=hole or None, shaft=shaft or None)
        if not angular:
            row.update(fits.describe(hole, shaft, to_mm(abs(size))))
        iso, written, said = row.get("fit_limits_mm", {}), (to_mm(low), to_mm(high)), None
        if hole and shaft or not dd.IsHoleCallout() or dd.ShowDimensionValue:  # the last: a hole that was cut, whose diameter is the value
            said = _fit_limits_shown(name, hole, shaft, iso, written, _in_inches(doc))
        elif name != "fit" and (own := iso.get("hole" if hole else "shaft")) and _in_inches(doc):  # one class in a callout holds what was written into it; _outdated_fit
            apart = lambda limits: max(abs(v - w) for v, w in zip(written, limits))
            if apart(_tenths(own)) < 1e-5 < apart(own):
                said = "note", "These are the limits of ISO 286 in whole 0.0001 in; on a dimension SolidWorks writes those of its own table, which can differ."
        if said:
            row[said[0]] = " ".join(filter(None, (row.get(said[0]), said[1])))
        if hole and shaft:  # what it holds then is not on the sheet
            return row
    if name in ("basic", "fit", "min", "max") or not (low or high):
        return row
    if name == "symmetric":  # only its plus side counts
        low = -high
    back = to_deg if angular else to_mm
    row.update(plus=round(back(high), 4) + 0.0, minus=round(-back(low), 4) + 0.0)
    if name in _WITH_LIMITS and (unit := _written_in(doc, dd, angular)) is not None:
        k = math.degrees(1) if angular else 1 / mm(unit[0])
        if said := _rounded(text, abs(size) * k, (high * k, low * k), name == "limit", unit[1]):
            row["warning"] = " ".join(filter(None, (row.get("warning"), said)))
    return row


def _outdated_fit(size: callout.Size, held: tuple) -> str | None:
    """What to say of a fit in a hole callout when the limits written with it are not those of its class: they are numbers there
    (see _set_tolerances) and stay when the hole changes its size. With two classes the sheet has no limits. `held` is the size's
    tolerance()."""
    if held[0] not in (SW.C.swTolFITWITHTOL, SW.C.swTolFITTOLONLY) or size.angle or all(held[3:]):
        return None
    _, low, high, hole, shaft = held
    at, written = to_mm(abs(size.value)), (to_mm(low), to_mm(high))
    try:
        limits = fits.limits(hole or shaft, at, bool(hole))
    except SwError:  # no class of ISO 286, which the listing says
        return None
    if limits is None or any(max(abs(a - b) for a, b in zip(written, right)) < 1e-4 for right in (limits, _tenths(limits))):
        return None

    def said(pair: tuple[float, float]) -> str:
        return "/".join(f"{v:+g}" if (v := round(d, 4)) else "0" for d in reversed(pair))

    return f"the limits {said(written)} for {hole or shaft}, which are {said(limits)} at {at:g} mm"


def _fit_limits_shown(kind: str, hole: str, shaft: str, iso: dict[str, list[float]], written: tuple[float, float], inches: bool) -> tuple[str, str] | None:
    """What to say (a warning or a note) of the limits a sheet gives for a fit: `iso` are those of ISO 286, `written` those
    SolidWorks writes, all in mm. Its table has a few other numbers than the standard, and lacks classes, for which it writes 0.
    An ASME document in inches (`inches`: any in that unit) has a table of its own. That is told by its numbers, which are in
    whole 0.00001 in; for the limits of an inch part in a drawing in mm the step is 0.00005 in, as other tables come near the finer one."""
    if kind == "fit":  # the class alone
        return None
    if hole and shaft:
        return "warning", f"With two classes SolidWorks writes {'nothing of the fit' if kind == 'fit_tolerance_only' else 'no limits'} on the sheet; fit_limits_mm has them."
    if (own := iso.get("hole" if hole else "shaft")) is None or max(abs(v - w) for v, w in zip(written, own)) < 1e-5:
        return None
    step = 0.000254 if inches else 0.00127
    if any(written) and all(abs(v - round(v / step) * step) < 1e-5 for v in written):
        places = max(4, _places_for([v / 25.4 for v in written]) or 5)
        low, high = (f"{v / 25.4:+.{places}f}" if v else "0" for v in written)
        return "note", f"The sheet gives the limits of the inch table in SolidWorks, {high}/{low} in; fit_limits_mm are those of ISO 286."
    low, high = _tenths((own[0], own[1])) if inches else own
    return "warning", (f"The sheet gives {written[1]:+g} and {written[0]:+g} mm for {hole or shaft}, but ISO 286 has {own[1]:+g} and {own[0]:+g}. Use type fit, which writes the "
                       f"class alone, or bilateral with upper={high:g} and lower={low:g}.")


def _callout_sizes(doc: Any, dd: Any, text: str) -> list[dict[str, Any]]:
    """The sizes inside a hole callout with their tolerances, as view_dimensions lists them."""
    out = []
    for s in callout.sizes(dd):
        row: dict[str, Any] = {"name": s.name, "value": round((to_deg if s.angle else to_mm)(s.value), 4), "unit": "deg" if s.angle else "mm"}
        if tolerance := _tolerance_row(doc, dd, held := s.tolerance(), s.value, s.angle, text):
            row["tolerance"] = tolerance
            if said := _outdated_fit(s, held):
                tolerance["warning"] = " ".join(filter(None, (tolerance.get("warning"), f"The sheet gives {said}: set the fit again.")))
        out.append(row)
    return out


def _set_tolerances(doc: Any, tolerances: list[tuple[str, Any, tuple]], undo: list[Any]) -> None:
    """Put checked tolerances on (name, IDimension or callout.Size, spec); what puts the old ones back goes on the list `undo`.
    Where the document is in inches, limits of ISO 286 are written in whole 0.0001 in, which its decimals can write out."""
    C = SW.C

    def iso(code: str, size: float, hole: bool) -> tuple[float, float] | None:
        found = fits.limits(code, to_mm(abs(size)), hole)
        return _tenths(found) if found and _in_inches(doc) else found

    def back(tol: Any, kind: int, limits: tuple[float, float], fits: tuple[str, str]) -> None:
        tol.Type = kind
        if any(fits):
            tol.SetFitValues(*fits)
        elif any(limits):
            tol.SetValues(*limits)

    for name, dim, (kind, limits, codes) in tolerances:
        if isinstance(dim, callout.Size):
            was, low, high, *old = dim.tolerance()
            undo.append(partial(dim.set_tolerance, was, *((None, None) if was == C.swTolNONE else ((low, high), tuple(old)))))
            conv = math.radians if dim.angle else mm
            # SolidWorks works out the limits of a class for a dimension, but writes +0/0 in a callout; those of two classes are on neither
            if codes and kind != "fit" and not all(codes):
                code, hole = (codes[0], True) if codes[0] else (codes[1], False)
                if (limits := iso(code, dim.value, hole)) is None:
                    raise SwError(f"ISO 286 has no limits for {code} at {to_mm(abs(dim.value)):g} mm, the {dim.name} of {name}; use another class, or type fit.")
            wanted = (conv(limits[0]), conv(limits[1])) if limits else None
            dim.set_tolerance(getattr(C, _TOLERANCES[kind]), wanted, codes)
            now = dim.tolerance()
            if now[0] != getattr(C, _TOLERANCES[kind]) or codes and now[3:] != codes or wanted and max(abs(a - b) for a, b in zip(now[1:3], wanted)) > 1e-9:
                raise SwError(f"SolidWorks did not take the tolerance on the {dim.name} of {name}.")
            continue
        tol = SW.cast(dim.Tolerance, "IDimensionTolerance")
        undo.append(partial(back, tol, tol.Type, (tol.GetMinValue(), tol.GetMaxValue()), (tol.GetHoleFitValue(), tol.GetShaftFitValue())))
        tol.Type = getattr(C, _TOLERANCES[kind])
        if codes and not tol.SetFitValues(*codes):
            raise SwError(f"SolidWorks rejected the fit {'/'.join(f for f in codes if f)} on {name}.")
        if codes and kind != "fit" and not all(codes) and not (tol.GetMinValue() or tol.GetMaxValue()):  # and it takes no others
            low, high = iso(codes[0] or codes[1], dim.SystemValue, bool(codes[0])) or (0.0, 0.0)
            raise SwError(f"SolidWorks has no limits for {codes[0] or codes[1]} at this size and would write 0 on the sheet for {name}. Use type fit, which writes the class "
                          f"alone, or {f'bilateral with upper={high:g} and lower={low:g}' if low or high else 'another class'}.")
        if limits:
            conv = math.radians if dim.GetType() == C.swDimensionParamTypeDoubleAngular else mm
            if not tol.SetValues(*[conv(v) for v in limits]):
                raise SwError(f"SolidWorks rejected the tolerance on {name}.")


def _set_decimals(precision: list[tuple[str, Any, int]], undo: list[Any]) -> None:
    """Give (name, IDisplayDimension, places) their decimals; what puts the old ones back goes on the list `undo`."""
    keep = SW.C.swDoNotChangePrecisionSetting
    for name, dd, places in precision:
        undo.append(partial(dd.SetPrecision3, dd.GetPrimaryPrecision2(), keep, dd.GetPrimaryTolPrecision2(), keep))
        dd.SetPrecision3(places, keep, places, keep)
        if dd.GetPrimaryPrecision2() != places:
            raise SwError(f"SolidWorks did not set {name} to {places} decimals.")


def _write_out(doc: Any, tolerances: list[tuple[str, Any, Any, tuple]], given: dict[str, int], undo: list[Any]) -> dict[str, int]:
    """Give the tolerances that were set, (name, IDisplayDimension, IDimension or callout.Size, spec), the decimals they need
    on the sheet where the call gives none; with the usual two, 0.015 would read 0.02. Returns the decimals by name. Whether
    the sheet has them is seen when the dimension is listed; what puts the old ones back goes on the list `undo`."""
    C, ext = SW.C, SW.cast(doc.Extension, "IModelDocExtension")
    keep, out = C.swDoNotChangePrecisionSetting, {}
    for name, dd, dim, (kind, limits, codes) in tolerances:
        inside = isinstance(dim, callout.Size)
        angular = dim.angle if inside else dim.GetType() == C.swDimensionParamTypeDoubleAngular
        unit = _written_in(doc, dd, angular)
        if kind not in _WITH_LIMITS or unit is None or (angular if inside else name in given):  # an angle in a callout has no such setting
            continue
        size = abs(dim.value if inside else dim.SystemValue) * (math.degrees(1) if angular else 1 / mm(1))  # not rounded: thirds stay thirds
        if limits is None:
            if all(codes):  # the sheet has none
                continue
            tol = dim.tolerance() if inside else _dimension_tolerance(SW.cast(dim.Tolerance, "IDimensionTolerance"))
            limits = [v / mm(1) for v in tol[1:3]]  # those it holds: a document in inches has others than ISO 286
        if (need := given.get(name, _places_for(_written(size / unit[0], [v / unit[0] for v in limits], kind == "limit")))) is None:
            continue
        read = dim.places if inside else lambda dd=dd: (dd.GetPrimaryPrecision2(), dd.GetPrimaryTolPrecision2())
        write = dim.set_places if inside else lambda of_size, of_tolerance, dd=dd: dd.SetPrecision3(of_size, keep, of_tolerance, keep)
        try:
            size_was, was = read()
            of_size = size_was if size_was >= 0 else ext.GetUserPreferenceInteger(C.swUnitsAngularDecimalPlaces if angular else C.swUnitsLinearDecimalPlaces, 0)
            # below 0 the tolerance follows the size or the document
            have = was if was >= 0 else max(of_size, ext.GetUserPreferenceInteger(C.swDetailingAngularTolPrecision if angular else C.swDetailingLinearTolPrecision, 0))
            if need <= have and name not in given:
                continue
            undo.append(partial(write, size_was, was))
            if unit[1] == "in":  # there the size has as many decimals as its tolerance (ASME Y14.5)
                need = max(need, of_size)
                write(need, need)
            else:
                write(size_was, need)
            if name not in given and read()[1] == need:
                out[name] = need
        except SwError:  # from a callout; the tolerance is on it all the same
            continue
    return out


def _arrange(doc: Any, drw: Any, v: Any, dims: list[tuple[str, Any, Any]], spacing: float) -> tuple[dict[str, tuple[float, float]], list[str], dict]:
    """Stack the linear ones of a view's dimensions in rows around it. Returns where they went, which of them found no room,
    and what _tidy_annotations did with the rest."""
    k = v.ScaleDecimal or 1.0
    linear = []
    for n, dd, dim in dims:
        if dd.GetType() != SW.C.swLinearDimension:
            continue
        ann = SW.cast(dd.GetAnnotation(), "IAnnotation")
        vertical = _is_vertical(ann)
        if vertical is not None:
            size, (x, y) = abs(dim.SystemValue) * k, list(ann.GetPosition())[:2]
            size, to, span = _along(ann, vertical) or (size, (c := y if vertical else x), (c - size / 2, c + size / 2))
            linear.append((n, size, (x, to) if vertical else (to, y), vertical, _text_depth(ann, vertical), span))
    area = _drawing_area(drw)
    o = _outline(v)
    grown = _with_ordinates(o, _ordinates(v))  # rows of ordinate dimensions stay, and the others go outside them
    linear = [(n, size, _outside((x, y), o, grown, vertical), vertical, depth, span) for n, size, (x, y), vertical, depth, span in linear]
    taken = _taken_boxes(drw, v.Name)
    room = _room(grown, area, taken)
    # a side takes over what does not fit on the other one only where that is clear of the dimensions and texts of other views
    spare = _room(grown, area, taken + [b for s in _standing(drw) if s.view.Name != v.Name for b in _beyond(s.keep_clear(), grown)])
    # chained dimensions touch and share a row
    arranged = shapes.arrange_dimensions(linear, grown, spacing, clearance=mm(2), room=room, spare=spare)
    for name, dd, _ in dims:
        if name in arranged:
            SW.cast(dd.GetAnnotation(), "IAnnotation").SetPosition2(*arranged[name], 0.0)
    tidy = _tidy_annotations(doc, drw, view=v.Name)  # diameter and radius dimensions, datums and frames off the views
    x0, y0, x1, y1 = grown
    off = sorted(n for n, (x, y) in arranged.items()
                 if not (area[0] < x < area[2] and area[1] < y < area[3]) or y - y1 > room["top"] + 1e-6 or y0 - y > room["bottom"] + 1e-6
                 or x - x1 > room["right"] + 1e-6 or x0 - x > room["left"] + 1e-6)
    return arranged, off, tidy


def _on_other_views(drw: Any, view: str, names: Iterable[str]) -> str:
    """What to say of the dimensions of a view, of those named, that lie on one of another view or run into it."""
    from .tools_check import clashes

    standing, met = _standing(drw), []
    others = [s for s in standing if s.view.Name != view and s.drawn.kind == "dimension"]
    for s in standing:
        if s.view.Name == view and s.title() in names and (o := next((o for o in others if clashes([o.drawn, s.drawn])), None)):
            met.append(f"{s.title()} meets {o.title()} of {o.view.Name}")
    return f"{', '.join(met)}: arrange that view as well, make room between the two with edit_view, or move one of them." if met else ""


@tool(WRITES, changes=lambda a: bool(a["move"] or a["text"] or a["tolerance"] or a["decimals"] or a["arrange"]))
def view_dimensions(
    view: Annotated[str, Field(description="View name.")],
    move: Annotated[dict[str, list[float]] | None, Field(description="Dimensions to move: {name: [x, y]} with the new text position in sheet mm (names as listed, e.g. 'D1@Sketch1').")] = None,
    text: Annotated[dict[str, dict[str, str]] | None, Field(description=(
        "Text around the value: {name: {prefix, suffix, above, below}}, e.g. {'D1@Sketch2': {prefix: '4X ', suffix: ' THRU', below: "
        "'BOTH SIDES'}}; written as given, spaces included, and '' takes a text away. The Ø or R of the size stays, and in a hole callout its sizes, depth and THRU: "
        "with a chamfer in it, prefix, suffix and above go to the line of the hole. Symbols: Ø ↧ ⌴ ⌵ ° ±."))] = None,
    tolerance: Annotated[dict[str, dict[str, Any]] | None, Field(description=(
        "Tolerances: {name: {type, plus, minus}} in mm (degrees for angles). Types: none, basic (boxed theoretically exact), "
        "symmetric (± plus), bilateral (+plus / -minus), limit (shown as upper and lower size), min and max (only MIN or MAX "
        "after the size, no values); block and general, from the tables of the document, are listed but not set here. For two limits on the same side give {type, upper, lower} as signed deviations, e.g. "
        "upper: 0.05, lower: 0.02. ISO fits with {type: fit | fit_with_tolerance | fit_tolerance_only, hole: 'H7', shaft: 'g6'}; the "
        "classes are checked against ISO 286, and the answer gives their limits and the clearance (fit_limits_mm). "
        "In a hole callout it goes on the first diameter, or on the size named with of: 'counterbore depth' (its sizes are listed); in that of a "
        "cut with a chamfer or counterbore only on of: 'countersink diameter' or 'counterbore diameter'."))] = None,
    decimals: Annotated[dict[str, int] | None, Field(description=(
        "Decimal places per dimension, {name: 0 to 8}; the tolerance uses the same. Without it a tolerance set here that needs more than the "
        "sheet has gets them (tolerance_decimals in the answer)."))] = None,
    arrange: Annotated[bool, Field(description=(
        "Stack the linear dimensions around the view in rows by size, shortest nearest the part, spacing apart, and move "
        "those diameter and radius dimensions, datums, tolerance frames and balloons of this view that overlap something or "
        "whose leaders cross a line; labels that stand clear stay (run before move)."))] = False,
    spacing: Annotated[float, Field(gt=0, description="arrange: distance between rows in sheet mm.")] = 8.0,
) -> dict:
    """List the dimensions shown in a drawing view with their values, the full text on the sheet, tolerances and text
    positions (sheet mm); move them to tidy crowded annotations, add text (4X, TYP, REF, THRU), and set tolerances
    (±, bilateral, limits, basic) and precision."""
    doc = SW.active("drawing")
    drw = SW.drawing(doc)
    C = SW.C
    v = _view(drw, view)
    dims = _view_dims(v)
    by_name = {n: (dd, dim) for n, dd, dim in dims}
    names = {n: dim.FullName for n, _, dim in dims}
    # everything is checked before anything is changed
    moves = {_find_dim(names, n, view): (n, pos) for n, pos in (move or {}).items()}
    for n, pos in moves.values():
        if len(pos) < 2:
            raise SwError(f"{n}: the position is [x, y] in sheet mm.")
    tolerances = [(n := _find_dim(names, given, view), by_name[n][0], _toleranced(given, *by_name[n], spec.get("of"), checked[0]), checked)
                  for given, spec in (tolerance or {}).items() for checked in [_tolerance_spec(given, {k: x for k, x in spec.items() if k != "of"})]]
    for n, _, dim, (_, _, classes) in tolerances:
        if classes and (dim.angle if isinstance(dim, callout.Size) else dim.GetType() == C.swDimensionParamTypeDoubleAngular):
            raise SwError(f"{n} is an angle, and ISO fits are for lengths; use type symmetric or bilateral.")
    texts = [(n, by_name[_find_dim(names, n, view)][0], _text_spec(n, spec)) for n, spec in (text or {}).items()]
    for n, dd, parts in texts:
        if dd.IsHoleCallout() and not dd.ShowDimensionValue and {"prefix", "above"} & set(parts):
            raise SwError(f"{n} is the callout of a Hole Wizard hole, which writes its quantity and sizes itself; add suffix or below to it.")
    held = {_find_dim(names, n, view) for n, dd, parts in texts if _holding(dd) and not _HOLE_END.search(parts.get("suffix", ""))}
    precision = {_find_dim(names, n, view): int(places) for n, places in (decimals or {}).items()}
    for n, places in precision.items():
        if not 0 <= places <= 8:
            raise SwError(f"{n}: decimals is a number of places from 0 to 8, not {places}.")
    arranged: dict[str, Any] = {}
    with _undone(doc) as undo:
        _set_decimals([(n, by_name[n][0], places) for n, places in precision.items()], undo)
        _set_tolerances(doc, [(n, dim, spec) for n, _, dim, spec in tolerances], undo)
        written_out = _write_out(doc, tolerances, precision, undo) if tolerances else {}
        _set_texts(texts, undo)
        if arrange:
            doc.GraphicsRedraw2()  # the room a dimension takes is that of its new text
            arranged, off, tidy = _arrange(doc, drw, v, dims, mm(spacing))
        for name, (given, pos) in moves.items():
            ann = SW.cast(by_name[name][0].GetAnnotation(), "IAnnotation")
            undo.append(partial(ann.SetPosition2, *list(ann.GetPosition())[:3]))
            if not ann.SetPosition2(mm(pos[0]), mm(pos[1]), 0.0):
                raise SwError(f"SolidWorks could not move {given}, so nothing was changed{' but the arrangement' if arrange else ''}.")
    if move or text or tolerance or decimals or arranged:
        SW.rebuild(doc)
        doc.GraphicsRedraw2()
    ext = SW.cast(doc.Extension, "IModelDocExtension")
    rows = []
    for name, dd, dim in _view_dims(v):
        angular = dim.GetType() == C.swDimensionParamTypeDoubleAngular
        val = dim.SystemValue  # in the configuration the view shows, whichever the model has active
        places = dd.GetPrimaryPrecision2()
        if places < 0:  # it follows the document
            places = ext.GetUserPreferenceInteger(C.swUnitsAngularDecimalPlaces if angular else C.swUnitsLinearDecimalPlaces, 0)
        ann = SW.cast(dd.GetAnnotation(), "IAnnotation")
        row = {"name": name, "value": round(to_deg(val), 4) if angular else round(to_mm(val), 4), "unit": "deg" if angular else "mm", "decimals": places,
               "text": (shown := _shown_text(ann)), "position_mm": [round(to_mm(c), 2) for c in list(ann.GetPosition())[:2]]}
        whole = True  # the tolerance of the dimension is the one on the sheet
        if dd.IsHoleCallout():  # there the sizes have their own
            try:
                sizes = _callout_sizes(doc, dd, shown)
            except (SwError, pywintypes.com_error, OSError):
                sizes = []
            whole = not sizes and bool(dd.ShowDimensionValue)
            if sizes:
                row["sizes"] = sizes
            elif not whole:
                row["warning"] = "The sizes in this callout cannot be read here, nor the tolerances on them; the text has what the sheet says."
            elif said := _left_behind(name, dd):
                row["warning"] = said
            elif name in held:
                row["warning"] = ("SolidWorks did not bring the size and depth of this hole up to date because of the text that stood in front of them. If the model has changed since, the depth here is the old one: "
                                  f"write the present one, text={{'{name}': {{'suffix': '{_present_depth(dd)}'}}}}. If the diameter has changed too, delete the callout in SolidWorks and make a new one.")
        if whole and (tol := _tolerance_row(doc, dd, _dimension_tolerance(SW.cast(dim.Tolerance, "IDimensionTolerance")), val, angular, shown)):
            row["tolerance"] = {**({"of": of} if (of := _value_of(dd)) else {}), **tol}
        rows.append(row)
    out: dict[str, Any] = {"view": view, "outline_mm": [round(to_mm(c), 2) for c in _outline(v)], "dimensions": rows}
    if written_out:
        out["tolerance_decimals"] = written_out
    if move:
        out["moved"] = sorted(move)
    if arrange:
        out["arranged"] = sorted(arranged)
        out["annotations"] = tidy
        if off:
            out["warning"] = (f"{', '.join(off)} did not fit between the view and its neighbours, the title block, a table or the border; "
                              "use a smaller spacing, move or rescale a view with edit_view, or use a larger sheet.")
        if said := _without_room(tidy, off):
            out["warning"] = f"{out.get('warning', '')} {said}".strip()
        if arranged and (said := _on_other_views(drw, v.Name, set(arranged) - set(off))):
            out["warning"] = f"{out.get('warning', '')} {said}".strip()
    return out
