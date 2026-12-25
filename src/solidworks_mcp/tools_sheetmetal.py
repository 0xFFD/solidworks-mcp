"""Sheet metal: base flanges, edge flanges, flat patterns and flat-pattern DXF export."""

from __future__ import annotations

import contextlib
import math
import os
import re
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple

from pydantic import Field

from . import gauge as gauge_mod
from . import geometry as g
from .com import SW, doc_kind, mm, rad, to_deg, to_mm
from .errors import SwError
from .registry import READ_ONLY, WRITES, _explain, app, tool
from .tools_doc import _active_configuration, _parent_configuration, checked_marking
from .tools_features import (
    LeftBehind,
    _along,
    _curve_pieces,
    _dispatch_array,
    _free_ends,
    _last_feature,
    _select_sketch,
    _volume,
    chamfer,
    feature_error,
    fillet,
    result,
)
from .tools_sketch import SketchFrame, sketch_name

_POSITION = {"material_inside": "swFlangePositionTypeMaterialInside", "material_outside": "swFlangePositionTypeMaterialOutside",
             "bend_outside": "swFlangePositionTypeBendOutside"}


def _sheet_metal_feature(doc: Any) -> Any:
    for f in g.iter_features(doc):
        if f.GetTypeName2() == "SheetMetal":
            return f
    raise SwError("The part has no sheet metal. Start it with sheet_metal_base.")


def _sheet_of(doc: Any, body: Any) -> Any:
    """The sheet metal feature of a body: each body of a part has its own, with its thickness and default radius."""
    every = [f for f in g.iter_features(doc) if f.GetTypeName2() == "SheetMetal"]
    if len(every) < 2:
        return _sheet_metal_feature(doc)
    own = next((f for f in SW.cast_all(body.GetFeatures() or [], "IFeature") if f.GetTypeName2() == "SheetMetal"), None)
    if own is None and len({_sheet_size(f) for f in every}) > 1:
        raise SwError(f"SolidWorks names no sheet metal feature for {body.Name}, and those of this part differ in thickness or bend radius; "
                      "pick an edge or a face of a sheet metal body.")
    return every[0] if own is None else own


def _sheet_under(doc: Any, item: Any) -> Any:
    """The sheet metal feature of the body that a face or an edge belongs to."""
    return _sheet_of(doc, SW.cast(item.GetBody(), "IBody2"))


def _sheet_size(sheet: Any) -> tuple[float, float]:
    """(thickness, default inside bend radius) in mm of a sheet metal feature."""
    data = SW.cast(sheet.GetDefinition(), "ISheetMetalFeatureData")
    return round(to_mm(data.Thickness), 6), round(to_mm(data.BendRadius), 6)


def _flat_patterns(doc: Any) -> list[Any]:
    """The flat pattern features, one for each sheet metal body."""
    found = [f for f in g.iter_features(doc) if f.GetTypeName2() == "FlatPattern"]
    if not found:
        raise SwError("The part has no flat pattern feature.")
    return found


def _is_flat(fp: Any, configuration: str | None = None) -> bool:
    """Whether a flat pattern feature is not suppressed, so that it shows its body flat: in the active configuration or in this one."""
    if configuration is None:
        sup = fp.IsSuppressed2(SW.C.swThisConfiguration, None)
    else:
        from .tools_inspect import _name_array

        sup = fp.IsSuppressed2(SW.C.swSpecifyConfiguration, _name_array([configuration]))
    return not (sup[0] if isinstance(sup, (tuple, list)) else sup)


def _set_flat(doc: Any, fp: Any, flat: bool) -> None:
    C = SW.C
    fp.SetSuppression2(C.swUnSuppressFeature if flat else C.swSuppressFeature, C.swThisConfiguration, None)
    doc.ForceRebuild3(False)


@contextlib.contextmanager
def _unrecorded(doc: Any) -> Iterator[None]:
    """Around flattening a part to measure it and forming it again: the steps stay out of the undo list, where the next undo
    would take back the last of them, and with it leave the part flat."""
    ext = SW.cast(doc.Extension, "IModelDocExtension")
    ext.StartRecordingUndoObject()
    try:
        yield
    finally:
        ext.FinishRecordingUndoObject2("Measure the blank", True)


def _show_flat(doc: Any, fps: list[Any], flat: list[Any]) -> None:
    """Show these of the part's flat patterns flat, and the other bodies formed."""
    for fp in fps:
        if _is_flat(fp) and fp.Name not in [f.Name for f in flat]:
            _set_flat(doc, fp, False)
    for fp in flat:
        if not _is_flat(fp):
            _set_flat(doc, fp, True)


def _unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(c * c for c in v)) or 1.0
    return [c / n for c in v]


def _cross(a: list[float], b: list[float]) -> list[float]:
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _in_plane(n: list[float]) -> tuple[list[float], list[float]]:
    """Two directions square to each other in the plane with normal n."""
    u = _unit(_cross(n, [1.0, 0.0, 0.0] if abs(n[0]) < 0.9 else [0.0, 1.0, 0.0]))
    return u, _cross(n, u)


def _span(body: Any, along: list[float]) -> tuple[float, float]:
    """Lowest and highest position of a body along a unit vector, in metres."""
    ends = []
    for sign in (-1.0, 1.0):
        ok, *p = body.GetExtremePoint(*[sign * c for c in along])
        if not ok:
            raise SwError("SolidWorks could not measure the sheet metal body.")
        ends.append(_dot(p, along))
    return ends[0], ends[1]


def _sub_features(feat: Any) -> Iterator[Any]:
    sub = SW.cast(feat.GetFirstSubFeature(), "IFeature")
    while sub is not None:
        yield sub
        sub = SW.cast(sub.GetNextSubFeature(), "IFeature")


def _is_plane(face: Any) -> bool:
    return bool(SW.cast(face.GetSurface(), "ISurface").IsPlane())


def _ids(doc: Any) -> dict[int, str]:
    """The names of the features by their ids, which stay when a feature gets another name."""
    return {f.GetID(): f.Name for f in g.iter_features(doc)}


def _take_back(doc: Any, before: dict[int, str]) -> list[str]:
    """Delete the features that are not in `before` (_ids), newest first and one at a time (a joint delete misses some), after
    closing an open sketch, and give the others back the names they had. Returns the names of those SolidWorks would not delete.
    The sketches a deleted feature was built on come back into the tree: those made since then go next, the user's own stay."""
    if doc.SketchManager.ActiveSketch is not None:
        doc.SketchManager.InsertSketch(True)
    kept: list[str] = []

    def made() -> list[Any]:  # folders, sheet metal and flat pattern features come and go with the bodies
        return [f for f in g.iter_features(doc) if f.GetID() not in before and f.Name not in kept
                and not f.GetTypeName2().endswith("Folder") and f.GetTypeName2() not in ("SheetMetal", "FlatPattern")]

    while new := made():
        name = new[-1].Name
        g.pick_feature(doc, new[-1])
        doc.Extension.DeleteSelection2(0)
        if g.feature_by_name(doc, name) is not None:
            kept.append(name)
    for f in g.iter_features(doc):
        if before.get(f.GetID(), f.Name) != f.Name and not f.GetTypeName2().endswith("Folder"):
            f.Name = before[f.GetID()]
    doc.ClearSelection2(True)
    return kept


@contextlib.contextmanager
def _all_or_nothing(doc: Any) -> Iterator[None]:
    """Take back every feature made inside when it ends in an error, so that a failed call leaves the part as it was."""
    before = _ids(doc)
    try:
        yield
    except Exception as e:
        first = e.first if isinstance(e, LeftBehind) else e  # what a step inside could not remove may go now
        try:
            left = ", ".join(_take_back(doc, before))
        except Exception as refused:
            if SW.session() is None:  # gone, and the tree with it: only an error of SolidWorks says so
                raise (refused if isinstance(first, SwError) else first) from None
            left = "part of it"
        if left:
            raise LeftBehind(first, left) from e
        if first is not e:
            raise first from None
        raise


@tool(WRITES)
def sheet_metal_base(
    thickness: Annotated[float | None, Field(gt=0, description="Sheet thickness in mm (e.g. 1.0, 1.6, 2.0 for aluminium 2024/5052/6061 sheet); or give gauge.")] = None,
    bend_radius: Annotated[float | None, Field(gt=0, description="Inside bend radius in mm; for aluminium alloys usually 1-3 x thickness depending on temper.")] = None,
    sketch: Annotated[str | None, Field(description="Sketch with a closed outline (a flat tab) or an open profile (an L, U, Z or hat section); default is the latest sketch.")] = None,
    depth: Annotated[float | None, Field(gt=0, description="Open profiles (needed there): how far the section runs, in mm.")] = None,
    midplane: Annotated[bool, Field(description="Open profiles: extrude half the depth each way.")] = False,
    reverse_thickness: Annotated[bool, Field(description="Add the thickness to the other side of the sketch.")] = False,
    gauge: Annotated[str | None, Field(description="Take thickness (and the bend radius if not given) from this gauge of gauge_table, e.g. 'Gauge 14' or '14'.")] = None,
    gauge_table: Annotated[str | None, Field(description="Gauge table: an .xlsx file, or words naming a SolidWorks sample table ('aluminum metric', 'steel').")] = None,
    k_factor: Annotated[float | None, Field(gt=0, lt=1, description="K-factor for the sheet's bends (0.3-0.5; aluminium alloys often 0.4-0.45); default the gauge table's, else for a first sheet SolidWorks' 0.5 and for another one the part's.")] = None,
    bend_deduction: Annotated[float | None, Field(gt=0, description="Instead of k_factor: the shop's bend deduction, mm. It holds for one bend angle and radius, so give bends of another angle their own value.")] = None,
    bend_allowance: Annotated[float | None, Field(gt=0, description="Instead of k_factor: bend allowance, the length of flat sheet in one bend, mm.")] = None,
) -> dict:
    """Start a sheet metal part with a base flange from a sketch: a closed outline gives a flat blank, an
    open profile gives a formed section with the bends. Add edge_flange to fold up edges and flat_pattern
    to flatten it and export the blank. k_factor, bend_deduction or bend_allowance sets the default for every bend
    that does not set its own: the part's with its first sheet, only the new body's with another one."""
    doc = SW.active("part")
    C = SW.C
    value = _one_bend_value(k_factor, bend_deduction, bend_allowance)
    gauge_row = table = None
    if gauge_table and not gauge:
        raise SwError("gauge_table needs a gauge from it (gauge='14'); the gauge_table tool lists them. Leave it out to give thickness and bend_radius.")
    if gauge:
        table = _gauge(gauge_table)
        gauge_row = gauge_mod.find_gauge(table, gauge)
        if thickness is not None and abs(thickness - gauge_row["thickness_mm"]) > 1e-3:
            raise SwError(f"{gauge_row['gauge']} is {gauge_row['thickness_mm']} mm thick, not {thickness}; give one of the two.")
        thickness = gauge_row["thickness_mm"]
        radii = gauge_row["bend_radii_mm"]
        if bend_radius is None:
            bend_radius = min(radii) if radii else thickness
        elif radii and all(abs(bend_radius - r) > 1e-6 for r in radii):
            raise SwError(f"{gauge_row['gauge']} allows bend radii {radii} mm, not {bend_radius}.")
    if not thickness or not bend_radius:
        raise SwError("Give thickness and bend_radius, or a gauge from a gauge_table.")
    name = _select_sketch(doc, sketch)
    f = g.feature_by_name(doc, name.removeprefix("sketch:"))
    if f is not None and f.GetTypeName2() == "ProfileFeature":  # SolidWorks takes either, with 1 mm for the depth or without the depth
        closed = SW.cast(f.GetSpecificFeature2(), "ISketch").GetSketchRegionCount() > 0
        if closed and depth is not None:
            raise SwError(f"{name} is a closed outline, which gives a flat sheet as thick as thickness: leave out depth. For a bent section, sketch "
                          "its open profile (a line for each wall).")
        if not closed and depth is None:
            raise SwError(f"{name} is an open profile: give depth, how far its section runs in mm. For a flat sheet, close the outline.")
    fm = doc.FeatureManager
    data = SW.cast(fm.CreateDefinition(C.swFmBaseFlange), "IBaseFlangeFeatureData")
    earlier = {f.Name for f in g.iter_features(doc) if f.GetTypeName2() == "SheetMetal"}
    # else it changes the thickness of the bodies already there, or takes the bend radius of a sheet that was deleted: the part keeps that in its folder
    if earlier or fm.GetSheetMetalFolder() is not None:
        data.OverrideDefaultSheetMetalParameters = True
    data.Thickness = mm(thickness)
    data.BendRadius = mm(bend_radius)
    data.ReverseThickness = reverse_thickness
    if depth is None:  # a flat tab is thickened along its extrusion, where only this turns it to the other side
        data.ReverseDirection = reverse_thickness
    else:
        data.D1EndConditionType = C.swEndCondBlind
        data.D1EndConditionDistance = mm(depth) / (2 if midplane else 1)
        if midplane:  # SolidWorks takes its end condition for this, but then goes one way all the same
            data.OffsetDirections = 2
            data.D2EndConditionType = C.swEndCondBlind
            data.D2EndConditionDistance = mm(depth) / 2
    with _all_or_nothing(doc):
        f = fm.CreateFeature(data)
        out = result(doc, f, "base flange", f"{name} needs one closed outline, or an open profile with depth=.")
        if value is None and gauge_row and table.get("k_factor") is not None:
            value = "k_factor", table["k_factor"]
        # the part's default holds for all its bodies, so a further one gets a default of its own
        sheet = _sheet_under(doc, SW.cast_all(SW.cast(f, "IFeature").GetFaces(), "IFace2")[0])
        own = sheet if earlier else None
        size = _sheet_size(sheet)
        if own is None and max(abs(size[0] - thickness), abs(size[1] - bend_radius)) > 1e-4:
            raise SwError(f"SolidWorks made the sheet {size[0]:g} mm thick with a bend radius of {size[1]:g} mm, not {thickness:g} and {bend_radius:g}: "
                          "it keeps those of an earlier sheet of this part. Start a new part.")
        if value is not None and own is not None and own.Name in earlier and value != (now := _default_bends(doc, own)):
            raise SwError(f"The sketch joins a sheet that is there, whose bends take {_NAMES[now[0]]} {now[1]:g}, not {_NAMES[value[0]]} {value[1]:g}. "
                          "Leave the value out, and give single bends theirs with edge_flange.")
        by_table = value is None and gauge_row is not None and table.get("kind")
        if value is not None:
            for _, bend in _section_bends(doc, f):  # an open section has its bends already: the value must be one they can have
                _checked_bend(*value, to_deg(bend.BendAngle), to_mm(bend.BendRadius), thickness)
            if value != _default_bends(doc, own):
                _set_default_bends(doc, *value, own)
        kind, now = _default_bends(doc, own)
        if value is None and not by_table and kind != "k_factor":  # the part's deduction, given with an earlier sheet
            for _, bend in _section_bends(doc, f):
                told = _checked_default(kind, now, to_deg(bend.BendAngle), to_mm(bend.BendRadius), (thickness, bend_radius))
                out |= {k: v for k, v in told.items() if k == "warning"}
        out.update(thickness=thickness, bend_radius=bend_radius, k_factor=None)
        out[kind] = round(now, 4)
        if value is not None and (kind != value[0] or abs(now - value[1]) > 1e-9):
            raise SwError(f"SolidWorks kept {_NAMES[kind]} {out[kind]} instead of {_NAMES[value[0]]} {value[1]}.")
        if by_table:
            out["bends"] = _bends_from_table(doc, f, table, gauge_row)
    if gauge_row:
        out["gauge"] = gauge_row["gauge"]
        if value is None and (of := table.get("kind")):  # what holds for one angle and radius is not a default for all bends
            out["note"] = (f"This table gives a {_NAMES[of]} for each bend angle and radius" + (": this section's bends have theirs. " if out["bends"] else ". ")
                           + f"Give edge_flange the same gauge_table for its bends; others are flattened with the default {_NAMES[kind]} {out[kind]}.")
            if not out["bends"]:
                del out["bends"]
    return out


_NAMES = {"k_factor": "K-factor", "bend_deduction": "bend deduction", "bend_allowance": "bend allowance"}


def _one_bend_value(k_factor: float | None, bend_deduction: float | None, bend_allowance: float | None) -> tuple[str, float] | None:
    """The one of these that was given, as (what it is, value)."""
    given = [(n, v) for n, v in (("k_factor", k_factor), ("bend_deduction", bend_deduction), ("bend_allowance", bend_allowance)) if v is not None]
    if len(given) > 1:
        raise SwError(f"Give one of k_factor, bend_deduction and bend_allowance, not {' and '.join(n for n, _ in given)}.")
    return given[0] if given else None


def _checked_bend(kind: str, value: float, angle: float, radius: float, thickness: float) -> float:
    """The K-factor that a bend value comes to (see gauge.as_k_factor), refused when no real bend can have it."""
    k = gauge_mod.as_k_factor(kind, value, angle, radius, thickness)
    if not -0.05 <= k <= 1.05:
        limits = [gauge_mod.bend_length("k_factor", x, angle, radius, thickness) for x in (0.0, 1.0)]
        if kind == "bend_deduction":  # deduction and allowance are each what the other leaves of the two legs to the virtual sharp
            limits = [gauge_mod.bend_length(kind, x, angle, radius, thickness) for x in limits]
        raise SwError(f"A {_NAMES[kind]} of {value:g} cannot belong to a {angle:g} degree bend of radius {radius:g} in {thickness:g} mm sheet, where it is "
                      f"between {min(limits):.3f} and {max(limits):.3f} mm (K-factor 0 to 1). Check that it is in mm and for this angle and radius.")
    return k


def _checked_default(kind: str, value: float, angle: float, radius: float, sheet: tuple[float, float]) -> dict:
    """What a bend without a value of its own comes to when the default is a bend deduction or allowance: SolidWorks takes
    that for every angle and radius, though it holds for one. Refused when no real bend can have it."""
    if kind == "k_factor":
        return {}
    usual = gauge_mod.as_k_factor(kind, value, 90, sheet[1], sheet[0])
    advice = "Give this bend its own k_factor, bend_deduction or bend_allowance" + (
        f" (for 90 degrees and radius {sheet[1]:g} the default is K-factor {usual:.3f})." if 0 < usual < 1 else ".")
    try:
        k = _checked_bend(kind, value, angle, radius, sheet[0])
    except SwError as e:
        raise SwError(f"{e} It is the default for bends that get no value. {advice}") from None
    out = {"k_factor": round(k, 4), kind: value}
    if not 0.2 <= k <= 0.6:
        out["warning"] = (f"The default {_NAMES[kind]} of {value:g} mm comes to a K-factor of {k:.3f} in this bend of {angle:g} degrees, where 0.3 to 0.5 is usual, "
                          f"so it is probably for another angle or radius and the blank wrong. {advice}")
    return out


def _new_bend(doc: Any, sheet: Any, given: tuple[str, float] | None, angle: float, radius: float | None) -> dict:
    """Check the value a new bend gets on this sheet, `given` or the default, and tell what it comes to; `radius` in mm, None
    for the sheet's."""
    size = _sheet_size(sheet)
    if given is None:
        return _checked_default(*_default_bends(doc, sheet), angle, radius or size[1], size)
    k = _checked_bend(*given, angle, radius or size[1], size[0])
    return {"k_factor": given[1] if given[0] == "k_factor" else round(k, 4), given[0]: given[1]}


def _report(out: dict, bend: dict) -> dict:
    """Add what _new_bend tells to a tool's result, next to a warning that is there already."""
    warning = " ".join(w for w in (out.get("warning"), bend.get("warning")) if w)
    out.update(bend)
    return out | {"warning": warning} if warning else out


def _own_bend(doc: Any, given: tuple[str, float] | None) -> Any:
    """The ICustomBendAllowance of a bend with its own value, None for the default."""
    return _give_bend_value(doc.FeatureManager.CreateCustomBendAllowance(), *given) if given else None


def _section_bends(doc: Any, base: Any) -> Iterator[tuple[Any, Any]]:
    """(feature, bend data) of the bends of a base flange, each looked up afresh, since changing one makes the others stale."""
    name = SW.cast(base, "IFeature").Name
    for bend in [f.Name for f in _sub_features(SW.cast(base, "IFeature")) if f.GetTypeName2() == "SketchBend"]:
        f = next(x for x in _sub_features(g.feature_by_name(doc, name)) if x.Name == bend)
        yield f, SW.cast(f.GetDefinition(), "IOneBendFeatureData")


def _bends_from_table(doc: Any, base: Any, table: dict, gauge_row: dict) -> list[dict]:
    """Give every bend of a base flange the value a gauge table has for its angle and radius."""
    out = []
    for f, data in _section_bends(doc, base):
        name = f.Name
        angle, radius = to_deg(data.BendAngle), to_mm(data.BendRadius)
        kind, value = gauge_mod.bend_value(table, gauge_row, angle, radius)
        _checked_bend(kind, value, angle, radius, gauge_row["thickness_mm"])
        data.AccessSelections(doc, None)
        data.UseDefaultBendAllowance = False
        data.SetCustomBendAllowance(_give_bend_value(doc.FeatureManager.CreateCustomBendAllowance(), kind, value))
        if not f.ModifyDefinition(data, doc, None):
            data.ReleaseSelectionAccess()
            raise SwError(f"SolidWorks did not take the {_NAMES[kind]} {value:g} for {name}.")
        out.append({"bend": name, "angle": round(angle, 4), kind: value} | ({} if gauge_mod.in_table(gauge_row, angle, radius) else {"interpolated": True}))
    if out:
        SW.rebuild(doc)
    return out


def _body_faults(doc: Any) -> int:
    """Faults SolidWorks' body check finds in the part's solid bodies (overlapping flanges, a hem running into a
    neighbouring flange)."""
    n = 0
    for b in g.bodies(doc):
        fe = SW.cast(b.Check3, "IFaultEntity")
        n += fe.Count if fe is not None else 0
    return n


def _warn_faults(doc: Any, out: dict, what: str) -> dict:
    if faults := _body_faults(doc):
        out["warning"] = " ".join(filter(None, (out.get("warning"), f"The body check finds {faults} faults after the {what} (it probably runs into a "
                                                                   "neighbouring flange); shorten it, or undo and build it differently.")))
    return out


def _template_sheet_metal(doc: Any) -> Any:
    """The part's template sheet metal feature: its definition holds the defaults every bend falls back on, but for the bends
    of a body whose own sheet metal feature overrides them."""
    folder = doc.FeatureManager.GetSheetMetalFolder()
    if folder is None:
        raise SwError("The part has no sheet metal folder.")
    return SW.cast(SW.cast(folder, "ISheetMetalFolder").GetFeature(), "IFeature")


_BEND_TYPES = {"k_factor": ("swBendAllowanceKFactor", "KFactor", 1.0), "bend_deduction": ("swBendAllowanceDeduction", "BendDeduction", 0.001),
               "bend_allowance": ("swBendAllowanceDirect", "BendAllowance", 0.001)}


def _give_bend_value(custom: Any, kind: str, value: float) -> Any:
    """Fill in an ICustomBendAllowance with a K-factor, or a bend deduction or allowance in mm."""
    custom = SW.cast(custom, "ICustomBendAllowance")
    const, prop, unit = _BEND_TYPES[kind]
    custom.Type = getattr(SW.C, const)
    setattr(custom, prop, value * unit)
    return custom


def _bend_value(custom: Any) -> tuple[str, float] | None:
    """What an ICustomBendAllowance holds, or None when that is a table."""
    custom = SW.cast(custom, "ICustomBendAllowance")
    for kind, (const, prop, unit) in _BEND_TYPES.items():
        if custom.Type == getattr(SW.C, const):
            return kind, round(getattr(custom, prop) / unit, 9)
    return None


def _overrides_bends(data: Any) -> bool:
    """Whether a body's sheet metal feature data hold a bend value of its own instead of following the part."""
    got = data.GetOverrideDefaultParameter2(SW.C.swSheetMetalOverrideDefaultParameters_BendAllowance)  # (error, switch)
    return got[0] == 0 and bool(got[1])


def _default_bends(doc: Any, sheet: Any | None) -> tuple[str, float]:
    """The default for bends on the body of this sheet metal feature, or the part's when that is None: ('k_factor' |
    'bend_deduction' | 'bend_allowance', value)."""
    data = SW.cast(sheet.GetDefinition(), "ISheetMetalFeatureData") if sheet is not None else None
    if data is None or not _overrides_bends(data):
        data = SW.cast(_template_sheet_metal(doc).GetDefinition(), "ISheetMetalFeatureData")
    return _bend_value(data.GetCustomBendAllowance()) or ("k_factor", data.KFactor)


def _set_default_bends(doc: Any, kind: str, value: float, sheet: Any | None) -> None:
    """Set the default for the bends of one body by its sheet metal feature, or with None the part's."""
    f = _template_sheet_metal(doc) if sheet is None else sheet
    data = SW.cast(f.GetDefinition(), "ISheetMetalFeatureData")
    data.AccessSelections(doc, None)  # rolls the part back; ModifyDefinition or ReleaseSelectionAccess rolls it forward
    done = False
    try:
        if sheet is not None:  # without the switch a body's feature ignores the value
            data.SetOverrideDefaultParameter2(SW.C.swSheetMetalOverrideDefaultParameters_BendAllowance, True)
        data.SetCustomBendAllowance(_give_bend_value(data.GetCustomBendAllowance(), kind, value))
        if kind == "k_factor":
            data.KFactor = value
        done = f.ModifyDefinition(data, doc, None)
    finally:
        if not done:
            data.ReleaseSelectionAccess()
    if not done:
        raise SwError(f"SolidWorks rejected the {_NAMES[kind]} {value}.")
    doc.ForceRebuild3(False)


def _gauge(table: str | None) -> dict:
    """A gauge table by file (workspace) or by words naming one of SolidWorks' sample tables."""
    if table and table.lower().endswith(".xlsx"):
        return gauge_mod.parse_gauge_table(gauge_mod.read_xlsx(app().path(table, must_exist=True, suffixes=(".xlsx",))))
    folder = Path(SW.app.GetExecutablePath()) / "lang" / (SW.app.GetCurrentLanguage() or "english") / "Sheet Metal Gauge Tables"
    files = sorted(folder.glob("*.xlsx"), key=lambda f: (not f.stem.startswith("sample table"), f.stem)) if folder.is_dir() else []
    words = (table or "aluminum metric").lower().split()
    pick = [f for f in files if all(w in f.stem.lower() for w in words)]
    if not pick:
        raise SwError(f"No gauge table matching '{table}'. SolidWorks tables: {', '.join(f.stem for f in files) or 'none found'}; "
                      "or give an .xlsx file in the workspace.")
    return gauge_mod.parse_gauge_table(gauge_mod.read_xlsx(pick[0])) | {"file": pick[0].name}


@tool(READ_ONLY)
def gauge_table(
    table: Annotated[str | None, Field(description="An .xlsx gauge table in the workspace, or words naming a SolidWorks sample table ('aluminum metric', 'steel').")] = None,
) -> dict:
    """Gauges of a sheet metal gauge table with thickness and allowed bend radii in mm, read without Excel;
    use a gauge with sheet_metal_base(gauge=...). A table with K-factors, bend allowances or bend deductions (kind) by
    bend angle has them as values {angle: [one per bend radius]}; edge_flange(gauge_table=...) looks them up. unread
    lists gauges whose numbers cannot be read."""
    return _gauge(table)


def _edge_faces(doc: Any, ref: str) -> tuple[Any, Any, Any]:
    """(edge, sheet face, side face) for a straight edge of the sheet. Resolved afresh each time: COM
    objects for faces and edges go stale when a feature is added."""
    edge = g.resolve(doc, ref).obj
    if not SW.cast(edge.GetCurve(), "ICurve").IsLine():
        raise SwError(f"{ref}: edge flanges need straight edges.")
    faces = sorted(SW.cast_all(edge.GetTwoAdjacentFaces2(), "IFace2"), key=lambda f: f.GetArea())
    if len(faces) != 2:
        raise SwError(f"{ref} must lie between a sheet face and the sheet's edge face.")
    return edge, faces[1], faces[0]


def _flange_profile(doc: Any, ref: str, length: float, angle: float, span: tuple[list[float], list[float]] | None) -> Any:
    """Rectangular profile of a flange on this edge, or on the part of it between the two points of `span`, in the sketch
    SolidWorks itself makes for it on the plane of the flange. (With a sketch on a plane of our own, SolidWorks refused many
    edges, or made a flange without any material.)"""
    edge, sheet, _ = _edge_faces(doc, ref)
    prm = SW.cast(edge.GetCurveParams3(), "ICurveParamData")
    a, b = span or (list(prm.StartPoint)[:3], list(prm.EndPoint)[:3])
    n = _unit(list(sheet.Normal))
    skf = SW.cast(doc.InsertSketchForEdgeFlange(edge, rad(angle), False), "IFeature")
    if skf is None:
        raise SwError(f"SolidWorks could not start a flange profile on {ref}.")
    name = skf.Name
    sk = SW.cast(skf.GetSpecificFeature2(), "ISketch")
    frame = SketchFrame(sk)
    square = [y - x for x, y in zip(frame.to_model([0.0, 0.0, 0.0]), frame.to_model([0.0, 0.0, 1.0]))]
    up = _unit(_cross(square, [y - x for x, y in zip(a, b)]))  # in the plane of the flange, away from the edge
    if _dot(up, n) < 0:
        up = [-c for c in up]
    corners = [a, b, *([x + y * mm(length) for x, y in zip(p_, up)] for p_ in (b, a))]
    q = [frame.to_sketch(p_) for p_ in corners]
    sm = doc.SketchManager
    doc.ClearSelection2(True)
    skf.Select2(False, 0)
    doc.EditSketch()
    sm.AddToDB = True
    try:
        for i in range(4):
            sm.CreateLine(q[i][0], q[i][1], 0, q[(i + 1) % 4][0], q[(i + 1) % 4][1], 0)
    finally:
        sm.AddToDB = False
    sm.InsertSketch(True)
    return g.feature_by_name(doc, name)


_RELIEFS = {"rectangular": "swSheetMetalReliefRectangular", "obround": "swSheetMetalReliefObround", "tear": "swSheetMetalReliefTear"}


def _edge_flange_feature(doc: Any, edges: list[str], spans: list[Any], length: float, angle: float, position: str, bend_radius: float | None,
                         bend: tuple[str, float] | None, relief: str) -> Any:
    """One edge flange feature on edges that share no corner; None when SolidWorks refuses it. The profile sketches of a
    flange that fails are for the caller to take back."""
    C = SW.C
    sketches = [_flange_profile(doc, e, length, angle, span) for e, span in zip(edges, spans)]
    # re-resolve: building the sketches can invalidate the edge objects
    objs = [g.resolve(doc, e).obj for e in edges]
    opts = 0 if bend_radius else C.swInsertEdgeFlangeUseDefaultRadius
    # a tear without the clip option also cuts away the edge beside the flange (measured)
    opts |= {"default": C.swInsertEdgeFlangeUseDefaultRelief, "tear": C.swInsertEdgeFlangeTearClip}.get(relief, C.swInsertEdgeFlangeUseReliefRatio)
    custom = _own_bend(doc, bend)
    doc.ClearSelection2(True)
    return doc.FeatureManager.InsertSheetMetalEdgeFlange2(
        _dispatch_array(objs), _dispatch_array(sketches), opts, rad(angle), mm(bend_radius or 0), getattr(C, _POSITION[position]),
        0.0, getattr(C, _RELIEFS.get(relief, _RELIEFS["rectangular"])), 0.5, 0.0, 0.0, C.swFlangeDimTypeInnerVirtualSharp, custom)


def _flange_spans(ends: list[tuple[list[float], list[float]]], labels: list[str], width: float | None,
                  between: list[list[float]] | None) -> list[tuple[list[float], list[float]] | None]:
    """The part of each edge (end points, m) that its flange takes, None for the whole edge."""
    if width is not None and between is not None:
        raise SwError("Give width (centred on each edge) or between (two points on one edge), not both.")
    if between is not None:
        if len(ends) != 1:
            raise SwError("between is for a flange on one edge; use one call for each edge.")
        a, b = ends[0]
        d, whole = _unit([y - x for x, y in zip(a, b)]), math.dist(a, b)
        at = []
        for p in between:
            v = [mm(c) - x for c, x in zip(p, a)]
            s = _dot(v, d)
            if math.dist(v, [c * s for c in d]) > 5e-4 or not -5e-4 <= s <= whole + 5e-4:
                raise SwError(f"{p} is not on {labels[0]}, which runs from {[to_mm(c) for c in a]} to {[to_mm(c) for c in b]}.")
            at.append(min(max(s, 0.0), whole))
        at.sort()
        if at[1] - at[0] < 1e-5:
            raise SwError("The two points of between are the same; give both ends of the flange.")
        return [([x + at[0] * c for x, c in zip(a, d)], [x + at[1] * c for x, c in zip(a, d)])]
    if width is None:
        return [None] * len(ends)
    spans: list[Any] = []
    for (a, b), label in zip(ends, labels):
        whole = math.dist(a, b)
        if mm(width) > whole + 1e-7:
            raise SwError(f"{label} is {to_mm(whole):g} mm long, shorter than the flange width {width:g}.")
        d = [(y - x) / whole for x, y in zip(a, b)]
        spans.append(tuple([(x + y) / 2 + side * mm(width) / 2 * c for x, y, c in zip(a, b, d)] for side in (-1, 1)))
    return spans


@tool(WRITES)
def edge_flange(
    edges: Annotated[list[str], Field(description=(
        "Straight edges of the sheet ('edge@x,y,z'), or one chain of arcs that bulge outward and the straight edges that run on from them without a corner "
        "(rounded plate ends, ribs). The flange rises on the side of the sheet face the edge belongs to (pick the top or bottom edge of the sheet)."))],
    length: Annotated[float, Field(gt=0, description="Flange length in mm, measured from the face the edge lies on (inner virtual sharp).")],
    angle: Annotated[float, Field(gt=0, lt=180, description="Bend angle in degrees (90 for a right-angle flange).")] = 90.0,
    position: Annotated[Literal["material_inside", "material_outside", "bend_outside"], Field(description="Where the flange sits relative to the edge: material_inside keeps the outer size of the blank.")] = "material_inside",
    bend_radius: Annotated[float | None, Field(gt=0, description="Inside bend radius in mm; default is the sheet's.")] = None,
    k_factor: Annotated[float | None, Field(gt=0, lt=1, description="K-factor for these bends (0.3-0.5; aluminium alloys often 0.4-0.45); default is the sheet's.")] = None,
    width: Annotated[float | None, Field(gt=0, description="Width of a tab in mm, centred on each edge; default the whole edge.")] = None,
    between: Annotated[list[list[float]] | None, Field(min_length=2, max_length=2, description="Or run the flange only between these two points of one edge, [[x, y, z], [x, y, z]] model mm (to stop short of a corner or cut-out).")] = None,
    relief: Annotated[Literal["default", "rectangular", "obround", "tear"], Field(description="Relief beside a flange that stops short of the edge's end: a cut half the thickness wide, or tear (a rip without a cut). Default is the part's.")] = "default",
    bend_deduction: Annotated[float | None, Field(gt=0, description="Instead of k_factor: the shop's bend deduction for this angle and radius, mm.")] = None,
    bend_allowance: Annotated[float | None, Field(gt=0, description="Instead of k_factor: bend allowance, the length of flat sheet in the bend, mm.")] = None,
    gauge_table: Annotated[str | None, Field(description="Instead of k_factor: look the bend's value up in this gauge table (see the gauge_table tool) by sheet thickness, angle and bend radius (interpolated between its rows).")] = None,
) -> dict:
    """Fold up flanges along edges of a sheet metal part (box sides, mounting tabs, stiffening lips), along the whole edge
    or part of it (width, between). Flanges that meet at a corner are built one after another so SolidWorks trims them
    there; close the corners with closed_corner. Reports the K-factor a bend deduction or allowance comes to. Along arcs it
    is one swept flange, whose blank leaves out that the metal stretches or shrinks there."""
    doc = SW.active("part")
    _sheet_metal_feature(doc)
    bend = _one_bend_value(k_factor, bend_deduction, bend_allowance)
    if gauge_table and bend:
        raise SwError(f"Give gauge_table or {bend[0]}, not both.")
    table = _gauge(gauge_table) if gauge_table else None
    refs = [g.resolve(doc, e) for e in edges]
    if not refs or any(r.kind != "edge" for r in refs):
        raise SwError("Give one or more straight edges ('edge@x,y,z').")
    values: list[dict] = []
    rows: list[str] = []
    for sheet in {s.Name: s for s in (_sheet_under(doc, r.obj) for r in refs)}.values():
        t, own_radius = _sheet_size(sheet)
        if table:
            gauge_row = gauge_mod.gauge_of_thickness(table, t)
            bend = gauge_mod.bend_value(table, gauge_row, angle, bend_radius or own_radius)
        values.append(_new_bend(doc, sheet, bend, angle, bend_radius))
        if table:
            rows.append(gauge_row["gauge"])
            if not gauge_mod.in_table(gauge_row, angle, bend_radius or own_radius):
                values[-1]["note"] = f"The {_NAMES[bend[0]]} is interpolated between the angles and radii of the table."
    if any(v != values[0] for v in values):  # a K-factor holds for sheet of any thickness, a length for one
        raise SwError("The edges lie on bodies whose bends need different values, for they differ in thickness, bend radius or default: use one call for each body.")
    if not all(SW.cast(r.obj.GetCurve(), "ICurve").IsLine() for r in refs):
        if width is not None or between is not None or relief != "default":
            raise SwError("width, between and relief are for flanges on straight edges; a flange along an arc runs over the whole chain of edges given.")
        out = _report(_swept_flange(doc, refs, length, angle, position, bend_radius, bend), values[0])
        return out | ({"gauge": ", ".join(rows)} if rows else {})
    # flanges that meet at a corner, built in one feature, overlap there (each wall runs the full edge). Built as
    # separate features one after another, SolidWorks trims each later flange against the earlier ones, and the
    # corner can be closed with closed_corner. So the edges go into groups with no shared corner, one feature each,
    # and each on one body, for SolidWorks makes no feature on the edges of two.
    owners = [SW.cast(r.obj.GetBody(), "IBody2").Name for r in refs]
    ends = []
    for r in refs:
        prm = SW.cast(r.obj.GetCurveParams3(), "ICurveParamData")
        ends.append((list(prm.StartPoint)[:3], list(prm.EndPoint)[:3]))
    spans = _flange_spans(ends, [r.label for r in refs], width, between)
    # each feature renumbers the edges and shortens the ones next to it; an edge's middle stays on it
    middles = ["edge@{},{},{}".format(*[to_mm((p_ + q) / 2) for p_, q in zip(a, b)]) for a, b in ends]

    def touch(i: int, j: int) -> bool:
        return any(math.dist(p_, q) < 1e-6 for p_ in spans[i] or ends[i] for q in spans[j] or ends[j])

    groups: list[list[int]] = []
    for i in range(len(edges)):
        for grp in groups:
            if not any(owners[i] != owners[j] or touch(i, j) for j in grp):
                grp.append(i)
                break
        else:
            groups.append([i])
    feats, made = [], []
    with _all_or_nothing(doc):
        for grp in groups:
            was = _volume(doc)
            f = _edge_flange_feature(doc, [middles[i] for i in grp], [spans[i] for i in grp], length, angle, position, bend_radius, bend, relief)
            out = result(doc, f, "edge flange", "Use straight edges on the sheet's top or bottom face, and a length larger than the bend radius.")
            if out.get("volume_mm3") == was:
                raise SwError("SolidWorks made the edge flange without any material; try the edge on the other face of the sheet.")
            feats.append(out["feature"])
            made += [w for i in grp if spans[i] and (w := _flange_width(f, spans[i])) is not None]
    out = _report(_warn_faults(doc, out, "edge flange"), values[0])
    if rows:
        out["gauge"] = ", ".join(rows)
    out["flanges"] = len(edges)
    if made:
        out["widths_mm"] = made
    if len(feats) > 1:
        out["features"] = feats  # flanges meeting at corners, or on other bodies, are built one group after another
    return out


_SWEPT_ERRORS = {1: "the profile is not valid", 2: "the edges are not a valid path", 4: "the flange would cross itself", 8: "the bend radius or the bend value does not fit"}


def _curved_path(refs: list[Any], bend: float) -> tuple[list[int], Any, list[float], list[float]]:
    """What a flange along arcs needs to know of its edges: their order from one end to the other, the sheet's face, the
    point (m) where it begins and the direction away from the sheet there. `bend`: how far from the edge its bend begins, mm."""
    ends, centres, faces = [], [], []
    for r in refs:
        curve = SW.cast(r.obj.GetCurve(), "ICurve")
        if not curve.IsLine() and not curve.IsCircle():
            raise SwError(f"{r.label} is neither straight nor an arc; a flange follows arcs and straight edges.")
        if r.obj.GetStartVertex() is None:
            raise SwError(f"{r.label} runs all the way round. Flanged holes are made with forming_tool (tool_name='extruded hole'); a flange needs an edge with two ends.")
        ends.append([list(SW.cast(v, "IVertex").GetPoint())[:3] for v in (r.obj.GetStartVertex(), r.obj.GetEndVertex())])
        centres.append(None if curve.IsLine() else list(curve.CircleParams)[:3])
        flat = [f for f in SW.cast_all(r.obj.GetTwoAdjacentFaces2(), "IFace2") if _is_plane(f)]
        if not flat:
            raise SwError(f"{r.label} is not an edge of a flat sheet.")
        faces.append(max(flat, key=lambda f: f.GetArea()))
    if any(SW.app.IsSame(f, faces[0]) != 1 for f in faces[1:]):
        raise SwError("The edges must lie on one face of the sheet; pick them all on its top or all on its bottom.")
    n = _unit(list(faces[0].Normal))
    for r, c, (p, _) in zip(refs, centres, ends):
        if c is None:
            continue
        middle = _along(r.obj, 50.0)
        beyond = [a + (a - b) * 1e-4 / math.dist(middle, c) for a, b in zip(middle, c)]
        if math.dist(list(faces[0].GetClosestPointOn(*beyond))[:3], beyond) < 1e-6:
            raise SwError(f"{r.label} curves into the sheet, like the rim of a cut-out; a flange follows arcs that bulge outward only.")
        if to_mm(math.dist(p, c)) <= bend:
            raise SwError(f"{r.label} has a radius of {to_mm(math.dist(p, c)):.3f} mm, and the bend takes {bend:.3f} mm of it; make the arc larger or bend_radius smaller.")
    row = _in_a_row(ends)
    if not row:
        raise SwError("The edges must be one chain that is open, each running on from the last; use one call for each chain.")

    def runs(i: int, p: list[float]) -> list[float]:
        a, b = ends[i]
        return _unit([y - x for x, y in zip(a, b)] if centres[i] is None else _cross(n, [x - y for x, y in zip(p, centres[i])]))

    for (i, back), (j, _) in zip(row, row[1:]):
        p = ends[i][0 if back else 1]
        if math.hypot(*_cross(runs(i, p), runs(j, p))) > 0.01:
            raise SwError(f"{refs[i].label} and {refs[j].label} meet at a corner; a flange along arcs takes edges that run on into each other. Use one call on each side of the corner.")
    if centres[row[0][0]] is not None and centres[row[-1][0]] is None:  # it begins at a straight edge where there is one
        row = [(i, not back) for i, back in reversed(row)]
    first, back = row[0]
    p = ends[first][1 if back else 0]
    away = _outward(refs[first].obj, faces[0]) if centres[first] is None else _unit([a - b for a, b in zip(p, centres[first])])
    return [i for i, _ in row], faces[0], p, away


def _swept_flange(doc: Any, refs: list[Any], length: float, angle: float, position: str, bend_radius: float | None, bend: tuple[str, float] | None) -> dict:
    """One flange along a chain of arcs and straight edges, which the other flange features do not follow."""
    C = SW.C
    t, own_radius = _sheet_size(_sheet_under(doc, refs[0].obj))
    a = math.radians(angle)
    order, sheet, p, away = _curved_path(refs, ((bend_radius or own_radius) + t) * math.tan(a / 2) if position == "material_inside" else 0.0)
    first = refs[order[0]]
    names = ["edge@{},{},{}".format(*[to_mm(c) for c in _along(refs[i].obj, 50.0)]) for i in order]  # the edges are other objects once the plane is there
    n = _unit(list(sheet.Normal))
    # length counts along the inner side from the sheet's face, and the line drawn is the outer side, from the edge
    drawn = length - t / math.tan(a)
    if drawn <= 0:
        raise SwError(f"A flange of {length:g} mm is all bend at {angle:g} degrees; make it longer.")
    top = length * math.sin(a) + max(0.0, -t * math.cos(a))
    was = _volume(doc)
    with _all_or_nothing(doc):
        plane, name = _end_profile(doc, first.obj, first.label, p, n, away, [[0, 0], [drawn * math.cos(a), drawn * math.sin(a)]])
        data = SW.cast(doc.FeatureManager.CreateDefinition(C.swFmSweptFlange), "ISweptFlangeFeatureData")
        data.Path = _dispatch_array([g.resolve(doc, e).obj for e in names])
        data.Profile = g.feature_by_name(doc, name)
        data.FlangePosition = {"material_inside": C.swSweptFlangePositionType_MaterialInside, "material_outside": C.swSweptFlangePositionType_MaterialOutside,
                               "bend_outside": C.swSweptFlangePositionType_BendOutside}[position]
        data.StartOffset = data.EndOffset = 0.0
        data.UseDefaultRadius = bend_radius is None
        if bend_radius:
            data.BendRadius = mm(bend_radius)
        data.UseDefaultBendAllowance = bend is None
        if bend:
            data.SetCustomBendAllowance(_own_bend(doc, bend))
        data.UseDefaultBendRelief = True
        f = doc.FeatureManager.CreateFeature(data)
        if f is None:
            code = data.GetErrorCodes()
            why = "; ".join(text for bit, text in _SWEPT_ERRORS.items() if code & bit) or f"code {code}"
            raise SwError(f"SolidWorks could not make the flange along these edges ({why}). Try a shorter flange or a smaller bend_radius.")
        out = result(doc, f, "swept flange")
        if out.get("volume_mm3") is not None and was is not None and out["volume_mm3"] <= was:
            raise SwError("SolidWorks made the flange without any material; try the edges on the other face of the sheet.")
        f = g.feature_by_name(doc, out["feature"])
        high = max(_dot([x - y for x, y in zip(SW.cast(v, "IVertex").GetPoint(), p)], n) for s in SW.cast_all(f.GetFaces() or [], "IFace2")
                   for e in SW.cast_all(s.GetEdges() or [], "IEdge") for v in (e.GetStartVertex(), e.GetEndVertex()) if v is not None)
        if abs(to_mm(high) - top) > 0.01:
            raise SwError(f"SolidWorks made the flange {to_mm(high):.3f} mm high where a length of {length:g} mm at {angle:g} degrees comes to {top:.3f} mm.")
        if faults := _body_faults(doc):
            raise SwError(f"The flange runs into itself or into another one (the body check finds {faults} faults); make it shorter.")
        plane.Select2(False, 0)
        doc.BlankRefGeom()  # hide the profile plane
        doc.ClearSelection2(True)
        out |= _flat_of(_body_with(g.feature_by_name(doc, out["feature"])))
    return out | {"flanges": 1, "method": "swept_flange",
                  "note": "Along the arcs the blank is as wide as the bent section is long; that the metal stretches or shrinks there when it is formed is left out, so allow for trimming."}


def _flange_width(feat: Any, span: tuple[list[float], list[float]]) -> float | None:
    """Width (mm) of the flange that was made on this part of an edge, measured across its largest flat face."""
    a, b = span
    d, middle = _unit([y - x for x, y in zip(a, b)]), [(x + y) / 2 for x, y in zip(a, b)]
    found = []
    for f in SW.cast_all(SW.cast(feat, "IFeature").GetFaces() or [], "IFace2"):
        if _is_plane(f) and abs(_dot(list(f.Normal), d)) < 1e-6:
            along = [_dot(list(SW.cast(v, "IVertex").GetPoint())[:3], d) for e in SW.cast_all(f.GetEdges() or [], "IEdge")
                     for v in (e.GetStartVertex(), e.GetEndVertex()) if v is not None]
            if along and min(along) - 1e-6 <= _dot(middle, d) <= max(along) + 1e-6:
                found.append((round(f.GetArea(), 9), round(to_mm(max(along) - min(along)), 3)))
    return max(found)[1] if found else None


def _sheet_bodies(doc: Any) -> list[tuple[str, Any, Any]]:
    """(body name, sheet metal feature, flat pattern feature) of each sheet metal body of a formed part: a body lists the
    features it is made of, its sheet metal and flat pattern features among them."""
    out = []
    for b in g.bodies(doc, hidden=True):
        feats = SW.cast_all(b.GetFeatures() or [], "IFeature")
        sm, fp = (next((f for f in feats if f.GetTypeName2() == t), None) for t in ("SheetMetal", "FlatPattern"))
        if fp is not None:
            out.append((b.Name, sm if sm is not None else _sheet_of(doc, b), fp))
    return out


def _named_sheet(doc: Any, body: str) -> tuple[str, Any, Any]:
    """The one of _sheet_bodies that is called `body`."""
    every = _sheet_bodies(doc)
    if (found := next((c for c in every if c[0] == body.removeprefix("body:")), None)) is None:
        raise SwError(f"'{body}' is not a sheet metal body of this part. Those are: {', '.join(n for n, _, _ in every)}.")
    return found


def _blank_size(body: Any) -> list[float]:
    """Length and width in mm of a flat body: the smallest rectangle around it with a side along one of its straight
    edges (a blank without any is turned through a quarter in steps of a degree)."""
    face = max((f for f in SW.cast_all(body.GetFaces(), "IFace2") if _is_plane(f)), key=lambda f: f.GetArea())
    u, v = _in_plane(_unit(list(face.Normal)))
    turned: dict[float, list[float]] = {}  # directions a quarter turn apart are one: rounded angle -> [edge length, angle]
    for e in SW.cast_all(face.GetEdges() or [], "IEdge"):
        if SW.cast(e.GetCurve(), "ICurve").IsLine():
            prm = SW.cast(e.GetCurveParams3(), "ICurveParamData")
            d = [q - p for p, q in zip(list(prm.StartPoint)[:3], list(prm.EndPoint)[:3])]
            t = math.degrees(math.atan2(_dot(d, v), _dot(d, u))) % 90
            turned.setdefault(round(t, 2) % 90, [0.0, t])[0] += math.hypot(*d)
    best: tuple[float, float] = (math.inf, math.inf)
    # the direction of most of the outline first: where another gives the same area, that is the one to report
    for _, t in sorted(turned.values(), reverse=True)[:90] or [(0.0, float(i)) for i in range(90)]:
        c, k = math.cos(math.radians(t)), math.sin(math.radians(t))
        spans = [_span(body, [c * x + k * y for x, y in zip(u, v)]), _span(body, [c * y - k * x for x, y in zip(u, v)])]
        size = (spans[0][1] - spans[0][0], spans[1][1] - spans[1][0])
        if size[0] * size[1] < best[0] * best[1] * (1 - 1e-6):
            best = size
    return [round(to_mm(x), 3) for x in sorted(best, reverse=True)]


def _bend_schedule(bends: list[Any], thickness: float) -> list[dict]:
    """What the press brake needs of each bend of a flattened body: the features under its flat pattern stand for the bends,
    whose own features (their parents) hold the data. A bend that SolidWorks gives no data for is a row with a note, last."""
    out = []
    for f in bends:
        bend = next((d for p in SW.cast_all(f.GetParents() or [], "IFeature")
                     if (d := p.GetDefinition()) is not None and (d := SW.try_cast(d, "IOneBendFeatureData")) is not None), None)
        name = f.Name.partition("<")[2].partition(">")[0] or f.Name
        if bend is None:
            out.append({"name": name, "order": None, "note": "SolidWorks gives no data for this bend; read it off the model."})
            continue
        angle, radius = to_deg(bend.BendAngle), to_mm(bend.BendRadius)
        value = _bend_value(bend.GetCustomBendAllowance()) or ("k_factor", bend.KFactor)
        lines = []
        for seg in SW.cast_all(bend.FlatPatternSketchSegments2 or [], "ISketchSegment"):
            line, frame = SW.cast(seg, "ISketchLine"), SketchFrame(SW.cast(seg.GetSketch(), "ISketch"))
            lines.append([frame.to_model([p.X, p.Y, p.Z]) for p in (SW.cast(line.GetStartPoint2(), "ISketchPoint"), SW.cast(line.GetEndPoint2(), "ISketchPoint"))])
        row = {"name": name, "order": bend.BendOrder, "angle": round(angle, 4),
               "direction": {SW.C.swBendDirection_UP: "up", SW.C.swBendDirection_DOWN: "down"}.get(bend.BendDirection), "radius": round(radius, 4)}
        if value[0] == "bend_deduction":
            row["bend_deduction"] = round(value[1], 4)
        if value[0] != "bend_deduction" or angle < 175:  # towards 180 degrees the legs' virtual sharp, from which a deduction counts, is nowhere
            k = gauge_mod.as_k_factor(*value, angle, radius, thickness)
            row.update(k_factor=round(k, 4), bend_allowance=round(gauge_mod.bend_length(*value, angle, radius, thickness), 4))
            if not -0.05 <= k <= 1.05:
                row["note"] = f"No real bend has this K-factor: its {_NAMES[value[0]]} is for another angle or radius, so the blank is wrong here."
        else:
            row["note"] = "A bend deduction says nothing about a hem's length of sheet; give the hem a k_factor and check the blank."
        out.append(row | {
            "lines": [[[round(to_mm(c), 3) + 0.0 for c in p] for p in line] for line in lines],
            "length": round(to_mm(sum(math.dist(*line) for line in lines)), 3)})
    return sorted(out, key=lambda b: math.inf if b["order"] is None else b["order"])


def _blank(doc: Any, sm: Any, fp: Any, schedule: bool) -> dict[str, Any]:
    """Sheet metal data and flat size of one body, which is left flat; with `schedule` also its bends."""
    d = SW.cast(sm.GetDefinition(), "ISheetMetalFeatureData")
    out: dict[str, Any] = {"thickness": to_mm(d.Thickness), "bend_radius": to_mm(d.BendRadius), "default_k_factor": None}
    kind, value = _default_bends(doc, sm)
    out[f"default_{kind}"] = round(value, 4)
    _set_flat(doc, fp, True)
    if err := feature_error(fp):
        raise SwError(f"The part does not flatten ({err}). Check the flanges with list_features.")
    faces = SW.cast_all(fp.GetFaces() or [], "IFace2")
    out["flat_size_mm"] = _blank_size(SW.cast(faces[0].GetBody(), "IBody2") if faces else g.bodies(doc)[0])
    bends = [sub for sub in _sub_features(fp) if sub.GetTypeName2() == "UiBend"]
    out["bends"] = len(bends)
    if schedule:
        out["bend_schedule"] = _bend_schedule(bends, out["thickness"])
        fixed = SW.cast(SW.cast(fp.GetDefinition(), "IFlatPatternFeatureData").FixedFace2, "IFace2")
        if fixed is not None and bends:
            out["up_is"] = [round(c, 6) + 0.0 for c in _unit(list(fixed.Normal))]
    return out


@tool(WRITES)
def flat_pattern(
    action: Annotated[Literal["info", "flatten", "unfold", "fold"], Field(description=(
        "info: sheet metal data and flat blank size (the model is left as it was); flatten / fold: show the part flat or formed. "
        "unfold: open bends so that a hole, slot or notch across them can be sketched and cut in the flat sheet; fold then closes them again."))] = "info",
    export: Annotated[str | None, Field(description="Also write the flat blank to this .dxf or .dwg file, with bend lines, the lines of cross breaks and forming tool outlines, without the part's sketches (it must be saved first). An older file is replaced once the new one is complete.")] = None,
    body: Annotated[str | None, Field(description="In a part with several sheet metal bodies: the one to report, flatten, unfold, fold and export ('body:Name'; a body takes the name of its last feature, so unfold and fold rename it). Default is all: a row for each, and a file for each blank, named after its body.")] = None,
    bend_schedule: Annotated[bool, Field(description="Also list every bend for the press brake: order, angle (how far it bends from flat), direction, inside radius, K-factor, bend allowance (or deduction) and its lines on the flat blank; and the cross breaks.")] = False,
    bends: Annotated[list[str] | None, Field(min_length=1, description="unfold: the bends to open, by their names in bend_schedule (['EdgeBend1']); default is all.")] = None,
    fixed: Annotated[str | None, Field(description="unfold: the flat face of the sheet that stays in place ('face@x,y,z'); default is the largest of the wall the part was begun with.")] = None,
) -> dict:
    """Sheet metal data (thickness, bend radius, K-factor, bend count) and the flat blank size (the smallest rectangle
    around the blank), flatten or fold the part, and export the flat pattern to DXF/DWG for laser, waterjet or
    punch programming. In the bend schedule 'up' bends fold towards the model direction up_is, the side the flat pattern
    is seen from in drawings, 'down' bends away from it. Cuts across a bend: unfold, sketch and extrude(cut=true) in the
    flat sheet, fold (drawn on the folded part they come out distorted in the blank)."""
    doc = SW.active("part")
    with _unrecorded(doc) if action == "info" else contextlib.nullcontext():
        return _flat_pattern(doc, action, export, body, bend_schedule, bends, fixed)


def _flat_pattern(doc: Any, action: str, export: str | None, body: str | None, bend_schedule: bool, bends: list[str] | None, fixed: str | None) -> dict:
    sm = _sheet_metal_feature(doc)
    if action != "unfold" and (bends or fixed):
        raise SwError("bends and fixed are for action='unfold'; fold closes what was unfolded, with the same face in place.")
    if action == "unfold" and (export or bend_schedule):
        raise SwError("action='unfold' takes bends, fixed and body only; export and bend_schedule show the whole blank, which info gives folded or not.")
    fps = _flat_patterns(doc)
    if export:
        p = app().path(export, suffixes=(".dxf", ".dwg"))
        if not doc.GetPathName():
            raise SwError("Save the part with save_document before exporting its flat pattern.")
        mark = checked_marking(doc)
    was_flat = [fp for fp in fps if _is_flat(fp)]  # one at most: SolidWorks flattens one body at a time
    if action == "unfold" or (action == "fold" and _unfolded(doc)):
        for fp in was_flat:  # nothing can be added after a flat pattern that is shown
            _set_flat(doc, fp, False)
        try:
            if action == "unfold":
                return _unfold(doc, bends, fixed, body)
            wanted = _named_sheet(doc, body) if body else None
            left = _opened_on(doc, wanted[0]) if wanted else _unfolded(doc)
            folded = _fold_back(doc, left) if left else {}
        except Exception:
            for name in [fp.Name for fp in was_flat]:
                _set_flat(doc, g.feature_by_name(doc, name), True)
            raise
        if folded:  # the rest as for a part that was formed already; the fold gave the body another name
            try:
                now = next((f"body:{n}" for n, _, fp in _sheet_bodies(doc) if fp.Name == wanted[2].Name), body) if wanted else None
                return folded | flat_pattern("fold", export, now, bend_schedule)
            except Exception as e:
                raise SwError(f"{_explain('flat_pattern', e)} The part was folded before that and stays so ({', '.join(folded.get('features', [folded['feature']]))}): "
                              "call flat_pattern again for the rest, or delete the fold with feature_action to go back.") from e
    chosen = [("", sm, fps[0])]
    several = len(fps) > 1
    try:
        if several or body:
            for fp in was_flat:  # a flattened body hides the others
                _set_flat(doc, fp, False)
            chosen = [_named_sheet(doc, body)] if body else _sheet_bodies(doc)
            if action == "flatten" and not body:
                raise SwError(f"SolidWorks flattens one body at a time; say which with body=. Sheet metal bodies: {', '.join(n for n, _, _ in chosen)}.")
            elif not chosen:
                raise SwError("SolidWorks does not say which bodies the part's flat patterns belong to.")
        rows, breaks = [], {name: _cross_breaks(doc, name) for name, _, _ in chosen}  # while the walls are where they were creased
        creases = {}
        if export and any(breaks.values()):
            unit = 1000 / SW.cast(doc.GetUserUnit(SW.C.swLengthUnit), "IUserUnit").GetConversionFactor()  # mm in one unit of the document, which the file is in
            creases = {name: [math.dist(*line) / unit for b in there for line in _crease_lines(g.feature_by_name(doc, b["name"]))] for name, there in breaks.items()}
        for name, sheet, fp in chosen:
            rows.append({"body": name} | _blank(doc, sheet, fp, bend_schedule) | ({"cross_breaks": breaks[name]} if bend_schedule and breaks[name] else {}))
            if several:
                _set_flat(doc, fp, False)
    except Exception:
        action = "info"  # leave the part as it was
        raise
    finally:
        _show_flat(doc, fps, {"info": was_flat[:1], "flatten": [chosen[0][2]] if chosen else [], "fold": []}[action])
    if len(rows) == 1:
        out = rows[0] if body else {k: v for k, v in rows[0].items() if k != "body"}
    else:
        out = {"bodies": rows}
    out["state"] = "flat" if any(_is_flat(fp) for fp in fps) else "formed"
    if left := _unfolded(doc):
        out |= {"unfolded": list(left), "warning": f"{_left_open(left)} {_FOLD}"} | ({"state": "unfolded"} if out["state"] == "formed" else {})
    if export:
        try:
            files = _write_blanks(doc, p, [(name, fp) for name, _, fp in chosen], several, creases)
        except Exception:
            _show_flat(doc, fps, was_flat[:1])
            raise
        out["exported"] = files[0] if len(files) == 1 else {"files": [{"body": c[0]} | f for c, f in zip(chosen, files)]}
        if mark:
            out["marking"] = mark
    return out


def _is_bend(feat: Any) -> bool:
    """Whether a feature is a single bend, as they stand under the flange or section that makes them. (UiBend is a bend as the flat pattern shows it.)"""
    kind = feat.GetTypeName2()
    return kind.endswith("Bend") and kind not in ("UiBend", "LoftedBend", "SM3dBend")


def _bends(doc: Any) -> list[tuple[str, Any]]:
    """(name of the feature it belongs to, bend) of every bend of the part, in the order they were made."""
    return [(f.Name, s) for f in g.iter_features(doc) if f.GetTypeName2() not in ("FlatPattern", "UnFold", "Fold") for s in _sub_features(f) if _is_bend(s)]


def _unfolded(doc: Any) -> dict[str, str]:
    """The bends that stand unfolded at the end of the feature tree, each with the Unfold feature that opened it: a Fold after it closes them again."""
    return _not_formed(doc)[1]


def _not_formed(doc: Any, configuration: str | None = None) -> tuple[list[str], dict[str, str]]:
    """What keeps a part from its finished shape, in the active configuration or in this one: the flat patterns that are switched on,
    and the bends that stand unfolded (see _unfolded)."""
    flat: list[str] = []
    out: dict[str, str] = {}
    for f in g.iter_features(doc):
        kind = f.GetTypeName2()
        if kind == "FlatPattern" and _is_flat(f, configuration):
            flat.append(f.Name)
        elif kind in ("UnFold", "Fold") and _is_flat(f, configuration):  # not suppressed
            bends = [p.Name for p in SW.cast_all(f.GetParents() or [], "IFeature") if _is_bend(p)]
            if kind == "UnFold":
                out |= dict.fromkeys(bends or [f.Name], f.Name)
            else:  # one that names no bends closes all, as those that this server makes do
                out = {b: u for b, u in out.items() if bends and b not in bends and b != u}
    return flat, out


_FOLD = "Fold it with flat_pattern(action='fold')."


def _left_open(left: dict[str, str]) -> str:
    opened = ", ".join(b for b, u in left.items() if b != u) or "bends"
    return f"The part is still unfolded: {', '.join(dict.fromkeys(left.values()))} opened {opened}, and no Fold follows, so this is not its finished shape."


def _makers(body: Any) -> set[str]:
    """The names of the features that a sheet metal body is made of."""
    return {f.Name for f in SW.cast_all(body.GetFeatures() or [], "IFeature")}


def _opened_on(doc: Any, name: str) -> dict[str, str]:
    """Those of _unfolded that are on the body of this name; an Unfold feature opens bends of one body only."""
    own = _makers(next(b for b in g.bodies(doc, hidden=True) if b.Name == name))
    bends = {b.Name for o, b in _bends(doc) if o in own}
    return {b: u for b, u in _unfolded(doc).items() if b in bends or u in own}


def unfolded_note(doc: Any) -> str | None:
    """What to tell of a part that is shown flat or was left unfolded, or of an assembly that shows such a part, for the tools that
    pass the shape on; None when everything is as formed."""
    kind = doc_kind(doc)
    if kind == "assembly":
        return _open_components(doc)
    if kind != "part":
        return None
    flat, left = _not_formed(doc)
    if flat:
        said = f"The part is shown flat ({', '.join(flat)}), so this is its blank and not its finished shape."
        active = _active_configuration(doc)
        if (parent := _parent_configuration(doc, active)) != active:  # folded, it would spoil the flat view that it was made for
            return f"{said} The active configuration, {active}, is the one for a flat pattern view; activate {parent} (configurations action='activate')."
        return f"{said} {_left_open(left)} {_FOLD}" if left else f"{said} {_FOLD}"
    return f"{_left_open(left)} {_FOLD}" if left else None


def _open_components(asm: Any) -> str | None:
    """The same of the parts that an assembly shows, each in the configuration in which it is used. One that is used in the
    configuration of a flat pattern view is meant to be flat."""
    found, seen = [], set()
    for c in SW.cast_all(SW.assembly(asm).GetComponents(False) or [], "IComponent2"):
        key = (c.GetPathName().lower(), c.ReferencedConfiguration)
        if key in seen or not key[0].endswith(".sldprt") or c.IsHidden(True):  # True: a suppressed one counts as hidden
            continue
        seen.add(key)
        m, used = SW.cast(c.GetModelDoc2(), "IModelDoc2"), c.ReferencedConfiguration or None
        if m is None:
            continue
        flat, left = _not_formed(m, used)
        if not (flat or left) or used and _parent_configuration(m, used) != used:
            continue
        where = f", configuration {used}" if used and len(m.GetConfigurationNames() or ()) > 1 else ""
        found.append(f"{Path(c.GetPathName()).name}{where} ({'shown flat: ' + ', '.join(flat) if flat else 'left unfolded: ' + ', '.join(dict.fromkeys(left.values()))})")
    if not found:
        return None
    return (f"The assembly shows sheet metal that is not in its finished shape: {'; '.join(found)}. Open the part with open_document, activate that configuration "
            "and fold it with flat_pattern(action='fold').")


def _fixed_face(body: Any) -> Any:
    """The face that stays in place while a body is unfolded: the largest flat one of the wall it was begun with, or of all when
    SolidWorks does not tell which that is."""
    flat = [f for f in SW.cast_all(body.GetFaces(), "IFace2") if _is_plane(f)]
    first = [f for f in flat if (m := f.GetFeature()) is not None and SW.cast(m, "IFeature").GetTypeName2() in ("SMBaseFlange", "SolidToSheetMetal")]
    return max(first or flat, key=lambda f: f.GetArea())


def _face_point(face: Any) -> list[float]:
    """A point inside a flat face, metres."""
    box = list(face.GetBox())
    return g._inner_point(face, [(box[i] + box[i + 3]) / 2 for i in range(3)], True)


def _box_mm(body: Any) -> list[list[float]]:
    spans = [_span(body, [float(i == k) for i in range(3)]) for k in range(3)]
    return [[round(to_mm(s[e]), 3) + 0.0 for s in spans] for e in (0, 1)]


def _turn_bends(doc: Any, what: Literal["Unfold", "Fold"], face: Any, names: list[str]) -> tuple[Any, list[list[float]], str]:
    """Insert an Unfold or a Fold feature for these bends; `face` stays where it is. Returns the feature, the body's box and its name, which is another now."""
    n, p = _unit(list(face.Normal)), _face_point(face)
    was, before = _box_mm(SW.cast(face.GetBody(), "IBody2")), _last_feature(doc).Name
    doc.ClearSelection2(True)
    g.Ref(face, "face", "the fixed face").select(doc, mark=1)
    for _, bend in _bends(doc):
        if bend.Name in names and not bend.Select2(True, 4):
            raise SwError(f"Could not select {bend.Name}.")
    doc.InsertSheetMetalUnfold() if what == "Unfold" else doc.InsertSheetMetalFold()  # they return nothing
    doc.ClearSelection2(True)
    f = _last_feature(doc)
    if f.Name == before or f.GetTypeName2() != {"Unfold": "UnFold", "Fold": "Fold"}[what]:
        raise SwError(f"SolidWorks did not {what.lower()} {', '.join(names)}. Give fixed= a flat face of the sheet, not of its edge, that a bend starts from.")
    if err := feature_error(f):
        raise SwError(f"SolidWorks could not {what.lower()} {', '.join(names)} ({err}).")
    body = SW.cast(_plane_through(doc, n, p).GetBody(), "IBody2")
    now = _box_mm(body)
    if all(math.dist(a, b) < 1e-3 for a, b in zip(was, now)):
        raise SwError(f"SolidWorks made {f.Name}, but {', '.join(names)} did not move.")
    return f, now, body.Name


def _plane_through(doc: Any, n: list[float], p: list[float]) -> Any:
    """The flat face with this normal in the plane through p, the nearest to p: a face that stayed in place while others turned."""
    near, best = math.inf, None
    for f in g.faces(doc):
        if _is_plane(f) and _dot(list(f.Normal), n) > 0.9999:
            off = [a - b for a, b in zip(list(f.GetClosestPointOn(*p))[:3], p)]
            if abs(_dot(off, n)) < 1e-6 and math.hypot(*off) < near:
                near, best = math.hypot(*off), f
    if best is None:
        raise SwError("The face that was fixed while unfolding is not there any more; delete the Unfold feature (feature_action) and unfold again with another fixed face.")
    return best


def _unfold(doc: Any, bends: list[str] | None, fixed: str | None, body: str | None) -> dict:
    """Open bends with an Unfold feature, which later features build on, unlike the flat pattern."""
    every, had = _bends(doc), _unfolded(doc)
    names = [b.removeprefix("feature:") for b in bends or []]
    if unknown := [n for n in names if n not in [b.Name for _, b in every]]:
        raise SwError(f"No bend named {', '.join(unknown)}. Bends of this part: {', '.join(b.Name for _, b in every) or 'none'}.")
    if again := [n for n in names if n in had]:
        raise SwError(f"{', '.join(again)} {'is' if len(again) == 1 else 'are'} unfolded already.")
    face = None
    if fixed:
        ref = g.resolve(doc, fixed)
        if ref.kind != "face" or not _is_plane(ref.obj):
            raise SwError(f"{fixed} is not a flat face; fixed is the face of the sheet that stays in place.")
        face = ref.obj
    sheets = [b for b in g.bodies(doc) if b.IsSheetMetal()]
    if not sheets:
        raise SwError("The part has no visible sheet metal body.")
    if body and body.removeprefix("body:") not in [b.Name for b in sheets]:
        raise SwError(f"'{body}' is not a visible sheet metal body of this part. Those are: {', '.join(b.Name for b in sheets)}.")
    if len(sheets) > 1:
        owners = {o for o, b in every if b.Name in names}
        found = [b for b in sheets if (b.Name == SW.cast(face.GetBody(), "IBody2").Name if face is not None else b.Name == body.removeprefix("body:") if body
                                       else owners and owners <= _makers(b))]
        if len(found) != 1:
            raise SwError(f"The part has several sheet metal bodies ({', '.join(b.Name for b in sheets)}); say which with body= or by a face in fixed=, one at a time.")
        if body and found[0].Name != body.removeprefix("body:"):
            raise SwError(f"{fixed} is a face of {found[0].Name}, not of {body}; give the one that is meant.")
        own = _makers(found[0])
        every = [(o, b) for o, b in every if o in own]
        if other := [n for n in names if n not in [b.Name for _, b in every]]:
            raise SwError(f"{', '.join(other)} is not a bend of {found[0].Name}.")
    else:
        found = sheets
    names = names or [b.Name for _, b in every if b.Name not in had]
    if not names:
        raise SwError(f"There is nothing to unfold: {'all bends are open already' if had else 'the sheet has no bends'}.")
    if doc.SketchManager.ActiveSketch is not None:
        doc.SketchManager.InsertSketch(True)
    with _all_or_nothing(doc):
        face = face if face is not None else _fixed_face(found[0])
        at = "face@{},{},{}".format(*[round(to_mm(c), 4) + 0.0 for c in _face_point(face)])
        f, box, now = _turn_bends(doc, "Unfold", face, names)
        out = result(doc, f, "unfold feature") | ({"body": now} if len(sheets) > 1 else {})
    return out | {"unfolded": names, "fixed": at, "box_mm": box, "state": "unfolded",
                  "next_step": f"The bends lie in the plane of {at}: sketch on that face and cut with extrude(cut=true, end='through_all'), "
                               "then close them with flat_pattern(action='fold')."}


def _fold_back(doc: Any, left: dict[str, str]) -> dict:
    """Close these of the bends that _unfolded tells of, with the face that their Unfold features kept in place."""
    if doc.SketchManager.ActiveSketch is not None:
        doc.SketchManager.InsertSketch(True)
    made = {}
    with _all_or_nothing(doc):
        for unfold in reversed(list(dict.fromkeys(left.values()))):  # the last one first, as they were nested
            names = [b for b, u in left.items() if u == unfold and b != u]
            data = SW.cast(g.feature_by_name(doc, unfold).GetDefinition(), "IFoldsFeatureData")
            if not data.AccessSelections(doc, None):  # rolls the part back, where the faces are those it was made with
                raise SwError(f"SolidWorks does not show what {unfold} was made of.")
            try:
                names = names or [b.Name for b in SW.cast_all(data.Bends or [], "IFeature")]
                fixed = SW.cast(data.FixedFace, "IFace2")
                kept = (_unit(list(fixed.Normal)), _face_point(fixed)) if fixed is not None else None
            finally:
                data.ReleaseSelectionAccess()
            if kept is None or not names:
                raise SwError(f"SolidWorks does not say which face and bends {unfold} was made of. Fold it in SolidWorks (Insert > Sheet Metal > Fold).")
            f, box, _ = _turn_bends(doc, "Fold", _plane_through(doc, *kept), names)
            made[f.Name] = names
        out = result(doc, g.feature_by_name(doc, list(made)[-1]), "fold feature")
        if faults := _body_faults(doc):
            raise SwError(f"The part does not fold up again: the body check finds {faults} faults, probably where a cut meets a bend or a flange.")
        if still := [b for b in _unfolded(doc) if b in left]:
            raise SwError(f"{', '.join(still)} did not fold.")
    if len(made) > 1:
        out["features"] = list(made)
    return out | {"folded": [b for names in made.values() for b in names], "box_mm": box}


def _dxf_entities(lines: list[bytes]) -> Iterator[tuple[int, int, tuple[tuple[bytes, bytes], ...]]]:
    """What is drawn in a DXF file, given as its lines: from which line to which each thing goes, and its values without the handles."""
    codes = [(a.strip(), b.strip()) for a, b in zip(lines[::2], lines[1::2])]
    first = codes.index((b"2", b"ENTITIES")) + 1
    last = codes.index((b"0", b"ENDSEC"), first)
    starts = [i for i in range(first, last) if codes[i][0] == b"0" and codes[i][1] not in (b"VERTEX", b"SEQEND", b"ATTRIB")]  # these belong to the one before
    for i, j in zip(starts, [*starts[1:], last]):
        yield 2 * i, 2 * j, tuple(c for c in codes[i:j] if c[0] not in (b"5", b"330", b"360"))


def _only_creases(whole: bytes, plain: bytes, creases: list[float]) -> tuple[bytes, int, int]:
    """The DXF file of a blank that was written with sketches, brought down to what the plain one has and the lines of the cross
    breaks, known by their lengths. SolidWorks writes every sketch that no feature uses, hidden and suppressed ones too
    (measured), and a laser would cut them. Also how many things were taken out, and how many creases are not in it."""
    lines, left, others = whole.split(b"\n"), list(creases), []
    there = Counter(e for _, _, e in _dxf_entities(plain.split(b"\n")))
    for start, end, e in _dxf_entities(lines):
        if there[e]:
            there[e] -= 1
            continue
        d = dict(e)
        long = math.dist(*([float(d[c]) for c in ends] for ends in ((b"10", b"20"), (b"11", b"21")))) if e[0][1] == b"LINE" and not d.get(b"6", b"Continuous").lower().startswith(b"continuous") else 0.0
        if (one := next((x for x in left if math.isclose(x, long, rel_tol=1e-4)), None)) is not None:
            left.remove(one)
        else:
            others.append((start, end))
    if sum(there.values()):
        raise SwError("SolidWorks wrote the blank in two ways when it was asked for the lines of the cross breaks; suppress those (feature_action) to export it without.")
    for start, end in reversed(others):
        del lines[start:end]
    return b"\n".join(lines), len(others), len(left)


def _write_blanks(doc: Any, path: Path, blanks: list[tuple[str, Any]], select: bool, creases: dict[str, list[float]] | None = None) -> list[dict]:
    """Export the flat patterns, each to a file named after its body when there are several, for SolidWorks puts the second
    blank of a file on a paper sheet, where cutting software does not look. They are written under other names and only take
    the place of older files when all are there: a failed export leaves those as they were. `creases` has the lengths, in the
    unit of the document, of the lines of cross breaks on each body: they come with the sketches only, so the others are taken out."""
    targets: list[Path] = []
    for name, _ in blanks:
        q = path if len(blanks) == 1 else path.with_name(path.stem + "_" + re.sub(r"[^\w.-]+", "_", name) + path.suffix)
        targets.append(q if q not in targets else q.with_name(f"{q.stem}_{len(targets) + 1}{q.suffix}"))
    drafts = [q.with_name(f"{q.stem}~{os.getpid()}{q.suffix}") for q in targets]
    both = [path.with_name(f"{path.stem}~{os.getpid()}{k}.dxf") for k in ("a", "b")]
    files: list[dict] = []
    notes: list[str | None] = []

    def write(fp: Any, to: Path, q: Path, sketches: bool) -> None:
        to.unlink(missing_ok=True)
        doc.ClearSelection2(True)
        if select:  # of several flat patterns the selected one is exported
            fp.Select2(False, 0)
        # flat geometry, bend lines, merge coplanar faces, forming tools; sketches, and with the bit that the help has for hidden ones
        # those of features stay out, the outlines of gussets among them (measured)
        opts = 1 | 4 | 16 | 64 | (8 | 8192 if sketches else 0)
        ok = SW.part(doc).ExportToDWG2(str(to), doc.GetPathName(), SW.C.swExportToDWG_ExportSheetMetal, True, None, False, False, opts, None)
        doc.ClearSelection2(True)
        if not ok or not to.exists():
            raise SwError(f"SolidWorks could not export the flat pattern to {q.name}." + (" The older file is unchanged." if q.exists() else ""))

    try:
        for (name, fp), draft, q in zip(blanks, drafts, targets):
            lengths = (creases or {}).get(name) or []
            others = missing = 0
            if lengths:
                for to, sketches in zip(both, (True, False)):
                    write(fp, to, q, sketches)
                clean, others, missing = _only_creases(*(f.read_bytes() for f in both), lengths)
            if lengths and q.suffix.lower() == ".dxf":
                draft.write_bytes(clean)
            elif others:
                raise SwError("With the lines of the cross breaks SolidWorks writes the sketches of the part, which would be cut out with the blank. "
                              "Export to .dxf, where they are taken out again, or delete them first.")
            else:
                write(fp, draft, q, bool(lengths))
            notes.append(f"{missing} of the {len(lengths)} lines of its cross breaks are not in the file." if missing else None)
        for draft, q, note in zip(drafts, targets, notes):
            older = q.exists()
            try:
                os.replace(draft, q)
            except OSError as e:
                done = f" Already written: {', '.join(Path(f['file']).name for f in files)}." if files else ""
                raise SwError(f"{q.name} could not be replaced ({e.strerror}): close it in the program that has it open, or export to another name.{done}") from None
            files.append({"file": str(q), "bytes": q.stat().st_size} | ({"replaced": True} if older else {}) | ({"note": note} if note else {}))
    finally:
        for draft in [*drafts, *both]:
            draft.unlink(missing_ok=True)
    return files


_HEMS = {"open": "swHemTypeOpen", "closed": "swHemTypeClosed", "teardrop": "swHemTypeTearDrop", "rolled": "swHemTypeRolled", "double": "swHemTypeDouble"}


@tool(WRITES)
def hem(
    edges: Annotated[list[str], Field(description="Straight edges of the sheet to hem ('edge@x,y,z').")],
    kind: Annotated[Literal["closed", "open", "teardrop", "rolled", "double"], Field(description="Hem type: closed (flat, folded back), open (with a gap), teardrop, rolled or double.")] = "closed",
    length: Annotated[float, Field(gt=0, description="Hem length in mm (closed, open, double).")] = 6.0,
    gap: Annotated[float, Field(ge=0, description="Gap in mm (open hems).")] = 0.5,
    radius: Annotated[float, Field(ge=0, description="Radius in mm (teardrop and rolled hems).")] = 1.0,
    angle: Annotated[float, Field(description="Angle in degrees (teardrop and rolled hems).")] = 200.0,
    outside: Annotated[bool, Field(description="Put the hem outside the edge instead of inside the existing outline.")] = False,
    reverse: Annotated[bool, Field(description="Fold to the other side of the sheet than the one the picked edge lies on.")] = False,
    k_factor: Annotated[float | None, Field(gt=0, lt=1, description="K-factor for the hem's bend; default is the sheet's. Give it where that is a bend deduction or allowance, which is for other bends.")] = None,
) -> dict:
    """Hem along sheet edges: stiffens and removes the sharp edge of covers, panels and access doors."""
    doc = SW.active("part")
    C = SW.C
    _sheet_metal_feature(doc)
    before = _last_feature(doc).Name
    refs = [g.resolve(doc, e) for e in edges]
    for ref in refs:
        if ref.kind != "edge":
            raise SwError(f"{ref.label} is not an edge.")
    default = next((d for ref in refs if (d := _default_bends(doc, _sheet_under(doc, ref.obj)))[0] != "k_factor"), None) if k_factor is None else None
    own = _own_bend(doc, ("k_factor", k_factor) if k_factor is not None else None)
    if reverse:  # SolidWorks folds to the side of the picked edge and takes no notice of its own switch
        for ref in refs:
            ref.obj = _other_side(ref.obj, _sheet_size(_sheet_under(doc, ref.obj))[0] / 1000)
            if ref.obj is None:
                raise SwError(f"{ref.label} has no edge across the sheet's thickness from it. Pick the edge on the other side, without reverse.")
    doc.ClearSelection2(True)
    for ref in refs:
        ref.select(doc)
    pos = C.swHemPositionTypeOutside if outside else C.swHemPositionTypeInside
    f = doc.FeatureManager.InsertSheetMetalHem2(getattr(C, _HEMS[kind]), pos, False, mm(length), mm(gap), rad(angle), mm(radius), 0.0, own,
                                                True, 0, 0, False, 0.5, 0.0, 0.0)
    if f is None:
        doc.ClearSelection2(True)
        raise SwError("SolidWorks could not add the hem; use straight edges on the sheet's outline.")
    out = result(doc, f, "hem")
    _warn_faults(doc, out, "hem")
    if out["feature"] == before:
        raise SwError("SolidWorks did not add the hem.")
    out["edges"] = len(edges)
    if k_factor is not None:
        out["k_factor"] = k_factor
    elif default:
        out = _report(out, {"warning": f"The hem is flattened with the default {_NAMES[default[0]]} of {default[1]:g} mm, which is for another bend, so the blank is "
                                       "probably wrong: undo it and give k_factor."})
    return out


@tool(WRITES)
def sketched_bend(
    fixed: Annotated[list[float], Field(description="A point [x, y, z] in mm on the part of the sheet that stays in place.")],
    angle: Annotated[float, Field(gt=0, lt=180, description="Bend angle in degrees.")] = 90.0,
    sketch: Annotated[str | None, Field(description="Sketch on a sheet face holding the bend line(s); default is the latest sketch.")] = None,
    position: Annotated[Literal["centerline", "material_inside", "material_outside", "bend_outside"], Field(description="Where the bend sits relative to the line.")] = "centerline",
    radius: Annotated[float | None, Field(gt=0, description="Inside bend radius in mm; default is the part's.")] = None,
    reverse: Annotated[bool, Field(description="Bend to the other side of the sheet.")] = False,
    k_factor: Annotated[float | None, Field(gt=0, lt=1, description="K-factor for these bends (0.3-0.5; aluminium alloys often 0.4-0.45); default is the sheet's.")] = None,
    bend_deduction: Annotated[float | None, Field(gt=0, description="Instead of k_factor: the shop's bend deduction for this angle and radius, mm.")] = None,
    bend_allowance: Annotated[float | None, Field(gt=0, description="Instead of k_factor: bend allowance, the length of flat sheet in a bend, mm.")] = None,
) -> dict:
    """Bend a sheet metal part along sketched lines (clips, brackets and tabs bent out of a flat blank)."""
    doc = SW.active("part")
    C = SW.C
    _sheet_metal_feature(doc)
    given = _one_bend_value(k_factor, bend_deduction, bend_allowance)
    p = [mm(c) for c in fixed]
    name = _select_sketch(doc, sketch)  # closes an open sketch first, which invalidates earlier face objects
    face = g.resolve(doc, "face@{},{},{}".format(*fixed)).obj
    value = _new_bend(doc, _sheet_under(doc, face), given, angle, radius)
    doc.ClearSelection2(True)
    g.select(doc, name if ":" in name else f"sketch:{name}")
    # the fixed side comes from where the face is picked, so select it at the point like a mouse click
    doc.Extension.SelectByID2("", "FACE", p[0], p[1], p[2], True, 0, None, 0)
    sel = SW.cast(doc.SelectionManager, "ISelectionMgr")
    picked = sel.GetSelectedObject6(sel.GetSelectedObjectCount2(-1), -1)
    if picked is None or SW.app.IsSame(picked, face) != 1:
        doc.ClearSelection2(True)
        raise SwError(f"Could not pick the face at {fixed}; give a point further from edges and holes.")
    data = SW.cast(doc.FeatureManager.CreateDefinition(C.swFmSketchBend), "ISketchedBendFeatureData")
    data.BendAngle = rad(angle)
    data.ReverseDirection = reverse
    data.PositionType = {"centerline": C.swFlangePositionTypeBendCenterLine, "material_inside": C.swFlangePositionTypeMaterialInside,
                         "material_outside": C.swFlangePositionTypeMaterialOutside, "bend_outside": C.swFlangePositionTypeBendOutside}[position]
    if radius:
        data.UseDefaultBendRadius = False
        data.BendRadius = mm(radius)
    if given:
        data.UseDefaultBendAllowance = False
        data.SetCustomBendAllowance(_own_bend(doc, given))
    data.SetFixedFace(p[0], p[1], p[2], face)
    with _all_or_nothing(doc):
        f = doc.FeatureManager.CreateFeature(data)
        out = result(doc, f, "sketched bend", f"{name} needs straight lines on a flat face of the sheet.")
        if not given:  # a new one has a K-factor of its own, 0.5, whatever its definition said
            f = SW.cast(f, "IFeature")
            data = SW.cast(f.GetDefinition(), "ISketchedBendFeatureData")
            data.AccessSelections(doc, None)
            data.UseDefaultBendAllowance = True
            if not f.ModifyDefinition(data, doc, None):
                data.ReleaseSelectionAccess()
                raise SwError("SolidWorks did not give the bend the sheet's default. Give its k_factor.")
            SW.rebuild(doc)
            out = result(doc, f, "sketched bend")
    out["angle"] = angle
    return _report(out, value)


def _wall_behind(face: Any, at: list[float] | None = None) -> float | None:
    """Thickness of the wall that a flat face belongs to, in metres: the distance to the nearest flat face squarely behind
    it, at a point of the face (its middle), or None when there is none."""
    n, box = _unit(list(face.Normal)), list(face.GetBox())
    p = list(face.GetClosestPointOn(*(at or [(box[i] + box[i + 3]) / 2 for i in range(3)])))[:3]
    found = []
    for f in SW.cast_all(SW.cast(face.GetBody(), "IBody2").GetFaces(), "IFace2"):
        if _is_plane(f) and _dot(list(f.Normal), n) < -0.9999:
            depth = -_dot([x - y for x, y in zip(list(f.GetClosestPointOn(*p))[:3], p)], n)
            foot = [x - y * depth for x, y in zip(p, n)]
            if depth > 1e-6 and math.dist(list(f.GetClosestPointOn(*foot))[:3], foot) < 1e-5:
                found.append(depth)
    return min(found, default=None)


def _skins(body: Any, thickness: float) -> list[Any]:
    """The faces that are the two sides of a sheet, not its cut edges: those with another one a sheet's thickness behind
    them, flat walls as well as bends."""
    flat, bent = [], []
    for f in SW.cast_all(body.GetFaces(), "IFace2"):
        surf = SW.cast(f.GetSurface(), "ISurface")
        if surf.IsPlane():
            flat.append((f, _unit(list(f.Normal)), list(f.GetBox())))
        elif surf.IsCylinder():
            prm = list(surf.CylinderParams)
            bent.append((f, prm[:3], _unit(prm[3:6]), prm[6]))
    slack = 1e-7 + 1e-4 * thickness
    reach = thickness + slack  # the two sides of a wall lie just a thickness apart, and rounding must not decide that
    near = lambda a, b: all(a[i] < b[i + 3] + reach and b[i] < a[i + 3] + reach for i in range(3))
    behind = lambda n, a, b: _dot([p - q for p, q in zip(_on(a), _on(b))], n)
    out = [f for f, n, box in flat if any(_dot(n, m) < -0.9999 and near(box, other) and abs(behind(n, f, h) - thickness) < slack for h, m, other in flat)]
    for f, p, axis, r in bent:
        for _, q, other, s in bent:
            if abs(abs(r - s) - thickness) < slack and abs(_dot(axis, other)) > 0.9999 and math.hypot(*_cross([a - b for a, b in zip(p, q)], axis)) < slack:
                out.append(f)
                break
    return out


def _on(face: Any) -> list[float]:
    """Some point of a face, metres."""
    box = list(face.GetBox())
    return list(face.GetClosestPointOn(*[(box[i] + box[i + 3]) / 2 for i in range(3)]))[:3]


def square_walls(feat: Any) -> int:
    """How many walls of a cut meet the sides of the sheet, all of them squarely; an error when one does not, or when there are none to look at."""
    walls = SW.cast_all(feat.GetFaces() or [], "IFace2")
    if not walls:
        raise SwError("The cut left no walls in the sheet to check.")
    skins: dict[str, list[Any]] = {}
    normal = lambda f, p: _unit(list(SW.cast(f.GetSurface(), "ISurface").EvaluateAtPoint(*p))[:3])
    square, worst = 0, 0.0
    for w in walls:
        body = SW.cast(w.GetBody(), "IBody2")
        if body.Name not in skins:
            skins[body.Name] = _skins(body, mm(_sheet_size(_sheet_of(SW.active("part"), body))[0])) if body.IsSheetMetal() else []
        leans = []
        for edge in SW.cast_all(w.GetEdges() or [], "IEdge"):
            for side in SW.cast_all([f for f in edge.GetTwoAdjacentFaces2() or [] if f is not None], "IFace2"):
                if SW.app.IsSame(side, w) != 1 and any(SW.app.IsSame(side, s) == 1 for s in skins[body.Name]):
                    # a slanted round hole is square to the sheet at two places all the same, so look at several
                    leans += [abs(_dot(normal(w, p), normal(side, p))) for p in (_along(edge, k) for k in (15.0, 40.0, 65.0, 90.0))]
        square += bool(leans)
        worst = max(worst, *leans, 0.0)
    if worst > 0.01:
        raise SwError(f"SolidWorks cut the sheet {math.degrees(math.asin(min(1.0, worst))):.1f} degrees off square. Across a bend, unfold it first: flat_pattern(action='unfold').")
    if not square:
        raise SwError("The walls of the cut do not meet the sides of the sheet, so it could not be checked that they are square to it.")
    return square


def _other_side(edge: Any, thickness: float) -> Any:
    """The edge across the cut face of a sheet from this one, on the sheet's other side; None when there is no such edge.
    Metres."""
    ends = lambda e: [list(SW.cast(v, "IVertex").GetPoint())[:3] for v in (e.GetStartVertex(), e.GetEndVertex()) if v is not None]
    if len(at := ends(edge)) < 2:
        return None
    along, mid = _unit([b - a for a, b in zip(*at)]), [(a + b) / 2 for a, b in zip(*at)]
    for f in SW.cast_all(edge.GetTwoAdjacentFaces2(), "IFace2"):
        for e in SW.cast_all(f.GetEdges(), "IEdge") if _is_plane(f) else ():
            if len(to := ends(e)) == 2 and abs(_dot(_unit([b - a for a, b in zip(*to)]), along)) > 0.9999:
                step = [a - m for a, m in zip(to[0], mid)]
                off = _dot(step, along)
                if abs(math.hypot(*(x - off * d for x, d in zip(step, along))) - thickness) < 1e-6:
                    return e
    return None


def _corner_loss(edges: list[Any], thickness: float, radius: float, gap: float) -> float:
    """Material (m3) that the corners between two bends lose: the walls no longer meet, and the sheet is relieved there."""
    at = lambda v: tuple(round(x, 7) for x in list(SW.cast(v, "IVertex").GetPoint())[:3])
    corners: dict[tuple, list[Any]] = {}
    for e in edges:
        for v in (e.GetStartVertex(), e.GetEndVertex()):
            corners.setdefault(at(v), []).append(v)
    loss = 0.0
    for same in corners.values():
        if len(same) < 2:
            continue
        for e in SW.cast_all(SW.cast(same[0], "IVertex").GetEdges(), "IEdge"):
            if not any(SW.app.IsSame(e, bent) == 1 for bent in edges) and e.GetStartVertex() is not None:  # the upright one, where the walls met
                height = math.dist(at(e.GetStartVertex()), at(e.GetEndVertex()))
                loss += (thickness ** 2 + math.sqrt(2) * thickness * gap) * max(0.0, height - thickness - radius) + (radius + 1.5 * thickness) ** 2 * thickness
    return loss


def _rounding_loss(edge: Any, thickness: float, radius: float) -> float:
    """Material (m3) that a sharp corner of a wall loses when it becomes a bend of this inside radius."""
    a, b = (_unit(list(f.Normal)) for f in SW.cast_all(edge.GetTwoAdjacentFaces2(), "IFace2"))
    half = math.acos(max(-1.0, min(1.0, _dot(a, b)))) / 2
    prm = SW.cast(edge.GetCurveParams3(), "ICurveParamData")
    length = math.dist(list(prm.StartPoint)[:3], list(prm.EndPoint)[:3])
    return ((radius + thickness) ** 2 - radius ** 2) * (math.tan(half) - half) * length


@tool(WRITES)
def convert_to_sheet_metal(
    fixed_face: Annotated[str, Field(description="A flat face of the part that stays in place when it is flattened ('face@x,y,z').")],
    bend_edges: Annotated[list[str], Field(description="The sharp outside corner edges where the part bends ('edge@x,y,z'); each becomes a bend.")],
    thickness: Annotated[float, Field(gt=0, description="Wall thickness of the part in mm (checked against the wall behind fixed_face).")],
    bend_radius: Annotated[float, Field(gt=0, description="Inside bend radius in mm.")],
    gap: Annotated[float, Field(ge=0, description="Rip gap in mm at corners without a bend.")] = 0.1,
) -> dict:
    """Turn a solid of uniform thickness (such as an imported STEP bracket) into a sheet metal part with
    bends, so flat_pattern can report and export its blank."""
    doc = SW.active("part")
    C = SW.C
    if any(f.GetTypeName2() == "SheetMetal" for f in g.iter_features(doc)):
        raise SwError("The part is already sheet metal.")
    face, edges = g.resolve(doc, fixed_face), [g.resolve(doc, e) for e in bend_edges]
    if face.kind != "face" or not _is_plane(face.obj):
        raise SwError(f"{fixed_face} is not a flat face.")
    for ref in edges:
        if ref.kind != "edge" or not SW.cast(ref.obj.GetCurve(), "ICurve").IsLine():
            raise SwError(f"{ref.label} is not a straight edge.")
    # SolidWorks builds the walls anew from the picked faces in whatever thickness it is given
    wall = _wall_behind(face.obj)
    if wall is not None and abs(to_mm(wall) - thickness) > 0.01 * thickness:
        raise SwError(f"The wall behind {fixed_face} is {to_mm(wall):.4g} mm thick, not {thickness}; the part would be rebuilt in the wrong "
                      f"thickness. Give thickness={to_mm(wall):.4g}, or a fixed_face on the sheet itself.")
    solid = SW.cast(face.obj.GetBody(), "IBody2").GetMassProperties(1.0)[3]
    expected = solid - sum(_rounding_loss(ref.obj, mm(thickness), mm(bend_radius)) for ref in edges) - _corner_loss([ref.obj for ref in edges], mm(thickness), mm(bend_radius), mm(gap))
    before = _last_feature(doc).Name
    with _all_or_nothing(doc):
        doc.ClearSelection2(True)
        face.select(doc, mark=0)
        for ref in edges:
            ref.select(doc, mark=1)
        # it answers False also when it has made the feature, so look for the feature
        doc.FeatureManager.InsertConvertToSheetMetal2(mm(thickness), False, False, mm(bend_radius), mm(gap), C.swSheetMetalReliefRectangular,
                                                      0.5, 0, 0.5, False)
        doc.ClearSelection2(True)
        if not any(f.GetTypeName2() == "SheetMetal" for f in g.iter_features(doc)) or _last_feature(doc).Name == before:
            raise SwError("SolidWorks could not convert the part; give a flat fixed face and the outside corner edges of the bends "
                          "(or an inner face and the inside corner edges).")
        SW.rebuild(doc)
        info = flat_pattern("info")
    info["feature"] = _last_feature(doc).Name
    made = next(b for b in g.bodies(doc) if b.IsSheetMetal()).GetMassProperties(1.0)[3]
    warnings = []
    if info.get("bends", 0) < len(bend_edges):
        warnings.append(f"{len(bend_edges)} bend edges were given but the flat pattern has {info.get('bends', 0)} bends; check the edges.")
    if abs(made - expected) > 0.02 * expected:
        warnings.append(f"The sheet metal part has {made * 1e9:.0f} mm3 where {expected * 1e9:.0f} mm3 was expected from the solid ({solid * 1e9:.0f} mm3); "
                        "compare it with the original: a wall may be missing (give all bend edges) or have another thickness.")
    if warnings:
        info["warning"] = " ".join(warnings)
    return info


def _free_corners(body: Any, thickness: float, walls: list[Any]) -> list[dict]:
    """The sharp outside corners of a sheet's outline: the middle of the edge through the thickness, by how many degrees the
    outline turns there, and the two sides it lies between, each with its length. `walls`: only the corners of these faces. Metres."""
    skins = [(f, _is_plane(f)) for f in _skins(body, thickness)]
    sides_of = [(f, _unit(list(f.Normal))) for f, flat in skins if flat]
    touches = lambda f, p, off=1e-7: math.dist(list(f.GetClosestPointOn(*p))[:3], p) < off
    out = []
    for e in SW.cast_all(body.GetEdges(), "IEdge"):
        if e.GetStartVertex() is None or not SW.cast(e.GetCurve(), "ICurve").IsLine():
            continue
        a, b = (list(SW.cast(v, "IVertex").GetPoint())[:3] for v in (e.GetStartVertex(), e.GetEndVertex()))
        if abs(math.dist(a, b) - thickness) > 1e-6:
            continue
        through = _unit([y - x for x, y in zip(a, b)])
        sheet = [next((f for f, n in sides_of if abs(_dot(n, through)) > 0.9999 and touches(f, p)), None) for p in (a, b)]
        beside = SW.cast_all([f for f in e.GetTwoAdjacentFaces2() or [] if f is not None], "IFace2")
        if None in sheet or len(beside) != 2 or not all(_is_plane(f) for f in beside):
            continue
        n1, n2 = (_unit(list(f.Normal)) for f in beside)
        turn = math.degrees(math.acos(max(-1.0, min(1.0, _dot(n1, n2)))))
        if turn < 1:
            continue
        step = _unit([x - y for x, y in zip(n1, n2)])
        # there is sheet beside its sides: the corner of a notch or a cut-out, or one between two bends, whose round faces are 1e-6 m off the straight step
        if any(touches(f, [p + way * s for p, s in zip(a, step)], 1e-7 if flat else 1e-6) for way in (2e-5, -2e-5) for f, flat in skins):
            continue
        if walls and not any(touches(w, p) for w in walls for p in (a, b)):
            continue
        sides = []
        for f in beside:
            on = [x for x in SW.cast_all(f.GetEdges(), "IEdge") if (ends := [list(SW.cast(v, "IVertex").GetPoint())[:3] for v in (x.GetStartVertex(), x.GetEndVertex()) if v is not None])
                  and any(math.dist(p, a) < 1e-9 for p in ends) and not any(math.dist(p, b) < 1e-9 for p in ends)]
            sides.append((tuple(round(c, 7) + 0.0 for c in f.GetBox()), g.edge_length(on[0]) if on else 0.0))
        out.append({"at": [(x + y) / 2 for x, y in zip(a, b)], "turn": turn, "sides": sides})
    return out


def _breakable(corners: list[dict], size: float, chamfer: bool) -> tuple[list[dict], float]:
    """The corners whose sides are long enough to be broken with this radius or chamfer distance (m), next to the other
    corners on the same sides, and the area of sheet (m2) they lose."""
    need = lambda c: size if chamfer else size * math.tan(math.radians(c["turn"]) / 2)
    taken: dict[Any, float] = {}
    for c in corners:
        for key, _ in c["sides"]:
            taken[key] = taken.get(key, 0.0) + need(c)
    fit = [c for c in corners if all(taken[key] < length - 1e-7 for key, length in c["sides"])]
    half = [math.radians(c["turn"]) / 2 for c in fit]
    return fit, sum(size**2 * (math.sin(2 * h) / 2 if chamfer else math.tan(h) - h) for h in half)


def _break_corners(doc: Any, body: Any, walls: list[Any], size: float, chamfered: bool) -> dict:
    """Round or chamfer the sharp outside corners of a sheet, with the ordinary fillet and chamfer."""
    t = _sheet_size(_sheet_of(doc, body))[0]
    found = _free_corners(body, mm(t), walls)
    fit, area = _breakable(found, mm(size), chamfered)
    if not found:
        raise SwError("There are no sharp outside corners" + (" on these walls." if walls else " on this sheet."))
    if not fit:
        raise SwError(f"None of the {len(found)} outside corners has room for {size:g} mm beside it; give a smaller size.")
    was = _volume(doc)
    refs = ["edge@{},{},{}".format(*[to_mm(x) for x in c["at"]]) for c in fit]
    with _all_or_nothing(doc):
        out = chamfer(distance=size, distance2=size, edges=refs) if chamfered else fillet(radius=size, edges=refs, tangent_propagation=False)
        gone, expected = was - out["volume_mm3"], area * 1e6 * t
        if "rebuild" in out or abs(gone - expected) > 0.01 * expected + 0.001:
            raise SwError(f"SolidWorks broke the corners differently from what was asked ({gone:.3f} mm3 less where {expected:.3f} was expected); give a smaller size, or the walls with faces=.")
        out |= _flat_of(_body_with(g.feature_by_name(doc, out["feature"])))
    out |= {"corners": len(fit), "removed_mm3": round(gone, 3)}
    if left := [c for c in found if c not in fit]:
        out["left_sharp"] = [[round(to_mm(x), 3) + 0.0 for x in c["at"]] for c in left[:20]]
        out["note"] = f"{len(left)} corners stay sharp: a side beside them is too short for {size:g} mm."
    return out


def _blank_walls(doc: Any, body: str, thickness: float) -> tuple[list[float], list[float]]:
    """What the edge of a sheet metal body's blank is made of, that of its holes too, also where they lie on a bend: the
    radii of the round walls and the lengths of the flat ones, mm."""
    several = len(_flat_patterns(doc)) > 1
    fp = next(f for name, _, f in _sheet_bodies(doc) if name == body) if several else _flat_patterns(doc)[0]
    was = _is_flat(fp)
    with _unrecorded(doc):
        try:
            if not was:
                _set_flat(doc, fp, True)
            faces = SW.cast_all(fp.GetFaces() or [], "IFace2")
            blank = SW.cast_all((SW.cast(faces[0].GetBody(), "IBody2") if faces else g.bodies(doc)[0]).GetFaces(), "IFace2")
            planes = [f for f in blank if _is_plane(f)]
            n = _unit(list(max(planes, key=lambda f: f.GetArea()).Normal))
            rounds = [list(s.CylinderParams) for f in blank if (s := SW.cast(f.GetSurface(), "ISurface")).IsCylinder()]
            return ([to_mm(p[6]) for p in rounds if abs(_dot(_unit(p[3:6]), n)) > 0.9999],
                    [f.GetArea() * 1e6 / thickness for f in planes if abs(_dot(_unit(list(f.Normal)), n)) < 1e-4])
        finally:
            if not was:
                _set_flat(doc, fp, False)


def _meeting_bends(body: Any) -> set[tuple[float, ...]]:
    """The points (m) where two bends of a sheet touch that run in different directions: the corners that a relief takes away."""
    touching: dict[tuple[float, ...], list[list[float]]] = {}
    for f in SW.cast_all(body.GetFaces(), "IFace2"):
        surf = SW.cast(f.GetSurface(), "ISurface")
        if not surf.IsCylinder():
            continue
        prm = list(surf.CylinderParams)
        axis = _unit(prm[3:6])
        walls = [(_unit(list(w.Normal)), _on(w)) for w in _across(f) if _is_plane(w)]
        # a bend runs smoothly into the flat walls beside it, the wall of a hole stands square to them
        if any(abs(_dot(axis, n)) < 1e-6 and abs(abs(_dot([a - b for a, b in zip(prm[:3], at)], n)) - prm[6]) < 1e-7 for n, at in walls):
            for _, p in _ends_along([f], axis):
                touching.setdefault(tuple(round(c, 6) + 0.0 for c in p), []).append(axis)
    return {p for p, axes in touching.items() if any(math.hypot(*_cross(axes[0], a)) > 1e-3 for a in axes)}


def _added(now: list[float], before: list[float]) -> list[float]:
    """The values that are not among those there before, each of which accounts for one."""
    left = list(now)
    for v in before:
        if (k := next((k for k, x in enumerate(left) if abs(x - v) < 1e-3), None)) is not None:
            left.pop(k)
    return left


def _relief_cut(shape: str, size: list[float]) -> tuple[dict[str, Any], str, tuple[int, float, int]]:
    """What SolidWorks is told of a corner relief, what it is called, and the wall that shows it in the blank: (0 for the
    radius of a round one or 1 for the length of a flat one, the value in mm, how many each corner has at least)."""
    C = SW.C
    if not all(math.isfinite(v) and v > 0 for v in size):
        raise SwError("The sizes of a corner relief are larger than 0 mm.")
    if shape == "round":
        # of a round relief SlotWidth is the radius (measured)
        return {"ReliefType": C.swCornerCircularRelief, "SlotWidth": mm(size[0] / 2)}, f"{size[0]:g} mm", (0, size[0] / 2, 1)
    if shape == "square":
        if len(size) not in (1, 2):
            raise SwError("relief_square is [side] or [side, radius of its corners] in mm.")
        side, radius = (size + [0.0])[:2]
        if 2 * radius >= side:
            raise SwError(f"Corners of radius {radius:g} mm leave nothing straight of a side of {side:g} mm; for a round hole give relief_diameter.")
        told = {"ReliefType": C.swCornerSquareRelief, "SlotLength": mm(side), "AddFilletedCorners": radius > 0}
        # SolidWorks starts with a size of its own for the corners, which is a diameter (measured)
        return told | ({"CornerFilletDiameter": mm(2 * radius)} if radius else {}), f"{side:g} x {side:g} mm", (1, side - 2 * radius, 2)
    if len(size) != 2 or size[0] <= size[1]:
        raise SwError("relief_slot is [length, width] in mm, the length over the round ends and larger than the width.")
    return {"ReliefType": C.swCornerObroundRelief, "SlotLength": mm(size[0]), "SlotWidth": mm(size[1])}, f"{size[0]:g} x {size[1]:g} mm", (0, size[1] / 2, 1)


def _relieve_corners(doc: Any, body: Any, shape: str, size: list[float]) -> dict:
    """A hole where two bends of a sheet meet at a corner, at every such corner of the body: round, square or a slot along
    the diagonal, about the point where the bend lines cross."""
    C = SW.C
    told, called, (kind, value, each) = _relief_cut(shape, size)
    larger = f"The hole has to reach past both bends where they meet: give a larger {'diameter' if shape == 'round' else shape}{' (longer)' if shape == 'slot' else ''}."
    name, was, thickness = body.Name, _volume(doc), _sheet_size(_sheet_of(doc, body))[0]
    meeting, held = _meeting_bends(body), _blank_walls(doc, name, thickness)[kind]
    with _all_or_nothing(doc):
        data = SW.cast(doc.FeatureManager.CreateDefinition(C.swFmCornerRelief), "ICornerReliefFeatureData")
        scope = next((b for b in g.bodies(doc) if b.Name == name), None)
        if not data.Initialize(C.swCornerReliefBendType_TwoBend) or data.SetBodyScope(scope) != C.swCornerReliefError_None:
            raise SwError(f"SolidWorks takes no corner reliefs on {name}.")
        code, corners = data.CollectAllCorners(told["ReliefType"])  # an error code, 0 for success
        if code != C.swCornerReliefError_None or not corners:
            raise SwError(f"SolidWorks finds no corner on {name} where two bends meet" + (f" (code {code})." if code else "."))
        for c in SW.cast_all(corners, "ISMCornerReliefData"):
            for key, v in (told | {"RatioToThickness": False, "CenterOnBendLines": True}).items():
                setattr(c, key, v)
        out = result(doc, doc.FeatureManager.CreateFeature(data), "corner relief", larger)
        corners = len(corners)
        if meeting & _meeting_bends(_body_with(g.feature_by_name(doc, out["feature"]))):
            raise SwError(f"The {shape} reliefs of {called} are too small: the bends still touch each other. {larger}")
        walls = _added(_blank_walls(doc, _body_with(g.feature_by_name(doc, out["feature"])).Name, thickness)[kind], held)
        if sum(abs(w - value) < 1e-3 for w in walls) < each * corners:
            found = sorted({round((2 - kind) * w, 3) for w in walls})[:5]
            raise SwError(f"SolidWorks did not make {corners} {shape} reliefs of {called}"
                          + (f": it cut {'holes' if kind == 0 else 'sides'} of {', '.join(f'{w:g}' for w in found)} mm" if found else "") + f". {larger}")
        if "rebuild" in out or not out["volume_mm3"] < was:
            raise SwError(f"The corner relief removes nothing ({out.get('rebuild', 'no change of volume')}).")
        if faults := _body_faults(doc):
            raise SwError(f"The body check finds {faults} faults after the corner relief; give another size.")
        gone = was - out["volume_mm3"]
        out |= _flat_of(_body_with(g.feature_by_name(doc, out["feature"])))
    return out | {"corners": corners, "removed_mm3": round(gone, 3)}


@tool(WRITES)
def closed_corner(
    faces: Annotated[list[str] | None, Field(description=(
        "Without the options below: end faces of flanges at the corners to close ('face@x,y,z'; list_faces near the corner shows the small end faces). "
        "With them: flat faces of the walls meant, or for reliefs one face of the body meant."))] = None,
    break_radius: Annotated[float | None, Field(gt=0, description="Instead: round the sharp outside corners of the sheet (of the walls in faces, default all) with this radius, mm.")] = None,
    break_chamfer: Annotated[float | None, Field(gt=0, description="Instead: cut those corners off this far along both sides, mm.")] = None,
    relief_diameter: Annotated[float | None, Field(gt=0, description="Instead: a round relief hole of this diameter in mm wherever two bends meet at a corner of the body, so that the corners do not tear.")] = None,
    relief_square: Annotated[list[float] | None, Field(description="Instead: a square relief there, [side] or [side, radius of its corners] in mm, with a diagonal along that of the corner: in a square corner its sides run along the bends.")] = None,
    relief_slot: Annotated[list[float] | None, Field(description="Instead: a slot with round ends there, [length over the ends, width] in mm, along the diagonal of the corner.")] = None,
) -> dict:
    """Corners of a sheet metal box or tray. With faces alone: close the gaps where two flanges meet, by extending one
    flange's end face up to the other (sealed avionics enclosures, drip-proof trays). Or break the sharp corners of the
    outline (break_radius=3), or put corner reliefs where the bends meet (round, square or slots, about the crossing of the
    bend lines); the blank and its DXF then have them too."""
    doc = SW.active("part")
    _sheet_metal_feature(doc)
    reliefs = {"round": None if relief_diameter is None else [relief_diameter], "square": relief_square, "slot": relief_slot}
    ways = {"break_radius": break_radius, "break_chamfer": break_chamfer, "relief_diameter": relief_diameter, "relief_square": relief_square, "relief_slot": relief_slot}
    chosen = [k for k, v in ways.items() if v is not None]
    if len(chosen) > 1:
        raise SwError(f"Give one of {' and '.join(chosen)}, and use one call for each.")
    if not chosen and not faces:
        raise SwError("Give faces (the end faces of flanges to extend), or break_radius, break_chamfer, relief_diameter, relief_square or relief_slot.")
    if chosen:
        refs = [g.resolve(doc, f) for f in faces or []]
        if wrong := [r.label for r in refs if r.kind != "face" or not _is_plane(r.obj)]:
            raise SwError(f"{', '.join(wrong)} is not a flat face.")
        sheets = [b for b in g.bodies(doc) if b.IsSheetMetal()]
        named = {SW.cast(r.obj.GetBody(), "IBody2").Name for r in refs}
        found = [b for b in sheets if b.Name in named] if named else sheets
        if len(found) != 1 or len(named) > 1:
            raise SwError(f"Say with faces= which sheet metal body is meant, one at a time: {', '.join(b.Name for b in sheets) or 'none is visible'}.")
        for shape, size in reliefs.items():
            if size is not None:
                return _relieve_corners(doc, found[0], shape, size)
        return _break_corners(doc, found[0], [r.obj for r in refs], break_radius or break_chamfer, bool(break_chamfer))
    before = _last_feature(doc).Name
    doc.ClearSelection2(True)
    for f in faces:
        ref = g.resolve(doc, f)
        if ref.kind != "face":
            raise SwError(f"{f} is not a face.")
        ref.select(doc)
    doc.InsertSheetMetalClosedCorner()
    doc.ClearSelection2(True)
    after = _last_feature(doc)
    if after is None or after.Name == before:
        raise SwError("SolidWorks could not close the corner; select the end face of a flange where it meets another flange.")
    out = result(doc, after, "closed corner")
    if errs := [err for fp in _flat_patterns(doc) if (err := feature_error(fp))]:
        out["warning"] = f"The part no longer flattens cleanly ({errs[0]})."
    return out


def _cross_breaks(doc: Any, body: str = "") -> list[dict]:
    """The cross breaks of a part or of one of its bodies, the suppressed ones left out. Their direction is told as of bends: 'up'
    towards the side the flat pattern is seen from, whichever side of the sheet was picked for them (measured)."""
    out = []
    for f in g.iter_features(doc):
        if f.GetTypeName2() == "CrossBreak" and not f.IsSuppressed():
            d = SW.cast(f.GetDefinition(), "ICrossBreakFeatureData")
            # no body has it among its features, and it names no parents: the wall it is on tells
            if body and (wall := SW.cast(d.Face, "IFace2")) is not None and SW.cast(wall.GetBody(), "IBody2").Name != body:
                continue
            out.append({"name": f.Name, "angle": round(to_deg(d.BreakAngle), 4), "radius": round(to_mm(d.BreakRadius), 4), "direction": "up" if d.ReverseDirection else "down"})
    return out


@tool(WRITES)
def cross_break(
    faces: Annotated[list[str], Field(min_length=1, description="The flat walls to break, a face of each ('face@x,y,z', on either side of the sheet). A wall takes one cross break.")],
    angle: Annotated[float, Field(gt=0, lt=90, description="How far each crease is bent, degrees (usually 1 to 5).")],
    radius: Annotated[float | None, Field(gt=0, description="Inside radius of the creases, mm; default is the sheet's bend radius.")] = None,
    direction: Annotated[Literal["up", "down"], Field(description="Which way it is creased, as flat_pattern tells it of bends: up is towards up_is, the side the flat pattern is seen from.")] = "down",
) -> dict:
    """Cross break: two shallow creases from corner to corner that stiffen a flat panel and keep it from drumming (duct
    walls, covers, access panels). SolidWorks draws them and leaves the solid flat, so mass, size and blank do not change:
    the lines come with drawing views and the flat DXF, and the flat pattern view has the note with angle and radius.
    Break the panel before holes are cut where the lines run."""
    doc = SW.active("part")
    _sheet_metal_feature(doc)
    refs = [g.resolve(doc, f) for f in faces]
    if wrong := [r.label for r in refs if r.kind != "face" or not _is_plane(r.obj)]:
        raise SwError(f"{', '.join(wrong)} is not a flat face.")
    if wrong := [r.label for r in refs if not SW.cast(r.obj.GetBody(), "IBody2").IsSheetMetal()]:
        raise SwError(f"{', '.join(wrong)} is not on a sheet metal body.")
    made = []
    with _all_or_nothing(doc):
        for face in faces:
            ref = g.resolve(doc, face)  # the faces are other objects after a feature
            r = radius or _sheet_size(_sheet_under(doc, ref.obj))[1]
            doc.ClearSelection2(True)
            ref.select(doc, append=False)
            f = doc.FeatureManager.InsertCrossBreak(rad(angle), mm(r))
            out = result(doc, f, "cross break", f"{face}: pick the side of a wall, not the cut edge of the sheet, on a wall that has no cross break yet on either side.")
            f = g.feature_by_name(doc, out["feature"])
            if "rebuild" in out:  # it is made all the same, with lines that end in the air
                raise SwError(f"The lines from corner to corner do not lie on {face} all the way: a hole, a notch or an inside corner is in their way. "
                              "Break the wall before cutting holes, or pick one with a plain outline.")
            if direction == "up":
                data = SW.cast(f.GetDefinition(), "ICrossBreakFeatureData")
                data.AccessSelections(doc, None)
                data.ReverseDirection = True
                if not f.ModifyDefinition(data, doc, None):
                    data.ReleaseSelectionAccess()
                    raise SwError(f"SolidWorks did not turn the cross break of {face} up.")
            now = next(b for b in _cross_breaks(doc) if b["name"] == out["feature"])
            if abs(now["angle"] - angle) > 1e-3 or abs(now["radius"] - r) > 1e-3 or now["direction"] != direction:
                raise SwError(f"SolidWorks made the cross break of {face} with {now['angle']:g} degrees, radius {now['radius']:g} mm, {now['direction']}.")
            made.append(now | {"lines": _crease_lines(g.feature_by_name(doc, out["feature"]))})
    return out | {"cross_breaks": made, "note": "The solid stays flat: SolidWorks only draws the creases."}


def _crease_lines(feat: Any) -> list[list[list[float]]]:
    """Both ends of each line of a cross break, model mm."""
    sketch = next(s for s in _sub_features(feat) if s.GetTypeName2() == "ProfileFeature")
    sk = SW.cast(sketch.GetSpecificFeature2(), "ISketch")
    frame = SketchFrame(sk)
    lines = [SW.cast(s, "ISketchLine") for s in SW.cast_all(sk.GetSketchSegments() or [], "ISketchSegment") if s.GetType() == SW.C.swSketchLINE]
    ends = [[SW.cast(p, "ISketchPoint") for p in (line.GetStartPoint2(), line.GetEndPoint2())] for line in lines]
    return [[[round(to_mm(c), 3) + 0.0 for c in frame.to_model([p.X, p.Y, p.Z])] for p in two] for two in ends]


class _Inside(NamedTuple):
    """The inside of a bend between two flat walls, in metres."""

    axis: list[float]  # a point on the axis of the bend
    along: list[float]  # its direction
    radius: float
    normals: list[list[float]]  # of the two walls, towards the inside
    away: list[list[float]]  # in each wall, square to the bend and away from it
    corner: list[float]  # a point of the line where the planes of the walls would meet
    angle: float  # between the walls, radians

    def at(self, along: float) -> list[float]:
        """The point of the corner line that lies this far along the bend."""
        return [c + (along - _dot(self.corner, self.along)) * d for c, d in zip(self.corner, self.along)]


def _across(face: Any) -> list[Any]:
    """The faces on the other side of a face's edges."""
    return SW.cast_all([f for e in SW.cast_all(face.GetEdges() or [], "IEdge") for f in e.GetTwoAdjacentFaces2() or []
                        if f is not None and SW.app.IsSame(f, face) != 1], "IFace2")


def _inside_of(a: Any, b: Any, thickness: float) -> _Inside:
    """The bend between two flat faces that lie on the same side of the sheet, the inside or the outside of the bend."""
    beyond, normals = _across(b), [_unit(list(f.Normal)) for f in (a, b)]
    round_ = [list(s.CylinderParams) for f in _across(a) if (s := SW.cast(f.GetSurface(), "ISurface")).IsCylinder() and any(SW.app.IsSame(f, x) == 1 for x in beyond)]
    # the round back of a gusset that is there already touches both walls as well, and leans towards them
    prm = next((p for p in round_ if all(abs(_dot(_unit(p[3:6]), n)) < 1e-6 for n in normals)), None)
    if prm is None:
        raise SwError("The two faces do not meet at a bend: pick the flat walls on both sides of one, both on the same side of the sheet.")
    p, along, r = prm[:3], _unit(prm[3:6]), prm[6]
    if _dot([x - y for x, y in zip(p, _on(a))], normals[0]) < 0:  # the axis is behind the outside of a bend
        normals, r = [[-c for c in n] for n in normals], r - thickness
    turn = _dot(*normals)
    if turn < -0.99:
        raise SwError("The walls are folded back on each other, which leaves no room for a gusset.")
    corner = [c - r * (x + y) / (1 + turn) for c, x, y in zip(p, *normals)]
    away = [_unit([c - r * x - v for c, x, v in zip(p, n, corner)]) for n in normals]
    return _Inside(p, along, r, normals, away, corner, math.pi - math.acos(max(-1.0, min(1.0, turn))))


def _inner_faces(body: Any, bend: _Inside, near: list[float]) -> tuple[list[Any], list[Any]]:
    """The faces of a bend's inside, which gussets divide, and the two walls beside it: of several faces in the plane of a wall
    the one nearest to a point."""
    round_, walls = [], [[], []]
    for f in SW.cast_all(body.GetFaces(), "IFace2"):
        surf = SW.cast(f.GetSurface(), "ISurface")
        if surf.IsCylinder():
            prm = list(surf.CylinderParams)
            if abs(prm[6] - bend.radius) < 1e-7 and math.hypot(*_cross([x - y for x, y in zip(prm[:3], bend.axis)], bend.along)) < 1e-7 and math.hypot(*_cross(_unit(prm[3:6]), bend.along)) < 1e-6:
                round_.append(f)
        elif surf.IsPlane():
            for n, wall in zip(bend.normals, walls):
                if _dot(_unit(list(f.Normal)), n) > 0.999999 and abs(_dot([x - y for x, y in zip(_on(f), bend.corner)], n)) < 1e-7:
                    wall.append(f)
    return round_, [min(w, key=lambda f: math.dist(list(f.GetClosestPointOn(*near))[:3], near), default=None) for w in walls]


def _ends_along(faces: list[Any], along: list[float]) -> list[tuple[float, list[float]]]:
    """(how far along, point) of every corner of some faces, in order."""
    points = [list(SW.cast(v, "IVertex").GetPoint())[:3] for f in faces for e in SW.cast_all(f.GetEdges() or [], "IEdge") for v in (e.GetStartVertex(), e.GetEndVertex()) if v is not None]
    return sorted((_dot(p, along), p) for p in points)


def _room_for(bend: _Inside, faces: tuple[list[Any], list[Any]], labels: list[str], legs: list[float], width: float, along: float) -> None:
    """Refuse a gusset that would stand on a hole, an edge or another gusset."""
    round_, walls = faces
    on = lambda f, p: f is not None and math.dist(list(f.GetClosestPointOn(*p))[:3], p) < 1e-6
    where = [round(to_mm(c), 3) + 0.0 for c in bend.at(along)]
    start = bend.radius / math.tan(bend.angle / 2)
    steps = lambda length: [k / n for n in [max(2, min(16, math.ceil(length / 0.0015)))] for k in range(n + 1)]
    for shift in [(k - 0.5) * width for k in steps(width)]:
        foot = bend.at(along + shift)
        axis = [c + (along + shift - _dot(bend.axis, bend.along)) * d for c, d in zip(bend.axis, bend.along)]
        deepest = [c + bend.radius * x for c, x in zip(axis, _unit([x - y for x, y in zip(foot, axis)]))]
        if not any(on(f, deepest) for f in round_):
            raise SwError(f"A gusset {to_mm(width):g} mm wide does not fit at {where}: the bend ends there, or a cut or another gusset is in the way.")
        for wall, away, leg, label in zip(walls, bend.away, legs, labels):
            if not all(on(wall, [c + (start + (leg - start) * k) * x for c, x in zip(foot, away)]) for k in steps(leg - start)):
                raise SwError(f"A gusset at {where} needs {to_mm(leg):g} mm of flat wall from the corner on {label}, {to_mm(width):g} mm wide: "
                              "the wall ends before that, or a hole or another gusset is in the way.")


@tool(WRITES)
def sheet_metal_gusset(
    faces: Annotated[list[str], Field(min_length=2, max_length=2, description="The two flat walls beside the bend, both on the same side of the sheet ('face@x,y,z').")],
    size: Annotated[list[float], Field(min_length=2, max_length=2, description="How far the gusset reaches along the first and the second wall, mm, from the corner where the planes of their inner faces meet.")],
    width: Annotated[float, Field(gt=0, description="Width of the gusset along the bend, mm; more than twice the sheet's thickness.")],
    at: Annotated[list[list[float]] | None, Field(min_length=1, description="Where along the bend: a point [x, y, z] in model mm for the middle of each gusset, anywhere beside it; default is one in the middle of the bend.")] = None,
    back: Annotated[Literal["rounded", "flat"], Field(description="Shape of its back: rounded over the whole width, or flat.")] = "rounded",
) -> dict:
    """Gussets pressed into a bend of the sheet: ribs across the inside of the bend, with the groove of the punch on the outside,
    that stiffen brackets and flanges without added parts. As thick as the sheet. They are pressed after bending: the blank keeps
    its size, and neither the flat DXF nor a flat pattern view shows them, so dimension them in a view of the bent part.
    For a plate between two members of a weldment use gusset."""
    doc = SW.active("part")
    refs = [g.resolve(doc, f) for f in faces]
    if wrong := [r.label for r in refs if r.kind != "face" or not _is_plane(r.obj)]:
        raise SwError(f"{', '.join(wrong)} is not a flat face.")
    if any(len(p) != 3 for p in at or []):
        raise SwError("The places in at are [x, y, z] in model mm.")
    body = SW.cast(refs[0].obj.GetBody(), "IBody2")
    if not body.IsSheetMetal():
        raise SwError(f"{body.Name} is not sheet metal; for a plate between two members of a weldment use gusset.")
    thickness = mm(_sheet_size(_sheet_of(doc, body))[0])
    bend = _inside_of(*(r.obj for r in refs), thickness)
    legs, wide = [mm(v) for v in size], mm(width)
    if wide <= 2 * thickness + 1e-9:
        raise SwError(f"The groove on the outside is two thicknesses narrower than the gusset, so width must be more than {to_mm(2 * thickness):g} mm.")
    # the groove on the outside has to begin beyond the bend as well; it is never shorter than the gusset
    if min(legs) <= (least := (bend.radius + thickness) / math.tan(bend.angle / 2)) + 1e-9:
        raise SwError(f"The gusset has to reach past the bend on both sides: more than {to_mm(least):.3f} mm along each wall here.")
    ends = _ends_along(_inner_faces(body, bend, bend.corner)[0], bend.along)
    spots = sorted(_dot([mm(c) for c in p], bend.along) for p in at) if at else [(ends[0][0] + ends[-1][0]) / 2]
    if any(b - a < wide - 1e-9 for a, b in zip(spots, spots[1:])):
        raise SwError(f"The places in at are less than the width of a gusset ({width:g} mm) apart along the bend.")
    for spot in spots:  # all of them first: what is made and deleted again leaves its outline in the flat pattern
        _room_for(bend, _inner_faces(body, bend, bend.at(spot)), faces, legs, wide, spot)
    if min(spots[0] - ends[0][0], ends[-1][0] - spots[-1]) - wide / 2 < 1e-6:
        raise SwError("With a gusset flush with an end of the bend SolidWorks cannot flatten the part: keep it a little away from there (0.1 mm is enough).")
    end = "vertex@{},{},{}".format(*[to_mm(c) for c in ends[0][1]])
    made: list[str] = []
    with _outlines_told(doc), _all_or_nothing(doc):
        for spot in spots:
            made.append(_press_gusset(doc, body, bend, legs, wide, thickness, back, spot, spot - ends[0][0], end))
            body = _body_with(g.feature_by_name(doc, made[-1]))
        if faults := _body_faults(doc):
            raise SwError(f"The body check finds {faults} faults after the gusset; give another size or place.")
        out = result(doc, g.feature_by_name(doc, made[-1]), "gusset")
        try:
            out |= _flat_of(body)
        except SwError as e:
            raise SwError("The part does not flatten with the gusset in it; keep it clear of the ends of the bend and of cuts, or give another size.") from e
    return out | {"features": made, "centers": [[round(to_mm(c), 3) + 0.0 for c in bend.at(s)] for s in spots], "size": size, "width": width}


@contextlib.contextmanager
def _outlines_told(doc: Any) -> Iterator[None]:
    """Name the outlines of the gussets that a failed call has taken back: SolidWorks keeps them under the flat pattern and
    lets nobody delete them, whether the part is shown flat or formed (measured)."""
    outlines = lambda: [s.Name for fp in _flat_patterns(doc) for s in _sub_features(fp) if s.GetTypeName2() == "ProfileFeature"]
    there = outlines()
    try:
        yield
    except SwError as e:
        if left := [n for n in outlines() if n not in there]:
            raise SwError(f"{e} Of what was tried SolidWorks keeps {', '.join(left)} under the flat pattern, a sketch that cannot be deleted; blank and DXF are as before.") from e
        raise


def _press_gusset(doc: Any, body: Any, bend: _Inside, legs: list[float], width: float, thickness: float, back: str, spot: float, offset: float, end: str) -> str:
    """The name of a new gusset with its middle `spot` along the bend, `offset` from the corner `end` of it. By itself SolidWorks counts from
    the end of the bend or from the edge of a gusset, whose fate the new one would then share."""
    C = SW.C
    called = body.Name
    what = (f"a gusset of {to_mm(legs[0]):g} x {to_mm(legs[1]):g} mm, {to_mm(width):g} wide, at {[round(to_mm(c), 3) + 0.0 for c in bend.at(spot)]}",
            "give another size or place." if back == "flat" else "a rounded back has to be narrow for its depth: give a smaller width, larger legs or back='flat'.")

    def insert(away: float) -> Any:
        doc.ClearSelection2(True)
        for wall in _inner_faces(next(b for b in g.bodies(doc) if b.Name == called), bend, bend.at(spot))[1]:
            g.Ref(wall, "face", "the wall").select(doc)
        f = doc.FeatureManager.InsertSheetMetalGussetFeature3(
            True, away, False, C.swSheetMetalGussetProfileDimType_ProfileDimensions, 0.0, legs[0], False, legs[1], 0.0, False, width, thickness, False, 0.0, False, 0.0, False, 0.0,
            C.swSheetMetalRibGussetType_Flat if back == "flat" else C.swSheetMetalRibGussetType_Rounded, False, 0.0, False, True, True)
        doc.ClearSelection2(True)
        return f

    # it says nowhere from which of these ends it counts, and makes nothing where the gusset does not fit; half of a free length fits from both
    free = [(p[0][0], p[-1][0]) for f in _inner_faces(body, bend, bend.at(spot))[0] if (p := _ends_along([f], bend.along))]
    tries = [offset, *((b - a) / 2 for a, b in free if b - a > width), *(abs(spot - v) for two in free for v in two)]
    f = next((f for away in dict.fromkeys(round(t, 7) for t in tries) if (f := insert(away)) is not None), None)
    if f is None:
        raise SwError(f"SolidWorks could not make {what[0]}; {what[1]}")
    name = SW.cast(f, "IFeature").Name
    f = g.feature_by_name(doc, name)
    data = SW.cast(f.GetDefinition(), "ISMGussetFeatureData")
    data.AccessSelections(doc, None)
    data.ReferencePoint = g.resolve(doc, end).obj
    data.OffsetDistance = offset
    if not f.ModifyDefinition(data, doc, None):
        data.ReleaseSelectionAccess()
        raise SwError(f"SolidWorks could not form {what[0]}; {what[1]}")
    f = g.feature_by_name(doc, name)
    if err := feature_error(f):
        raise SwError(f"SolidWorks could not form {what[0]} ({err}); {what[1]}")
    # the volume says nothing: a wide one takes more off the outside than it adds inside
    found = _ends_along(SW.cast_all(f.GetFaces() or [], "IFace2"), bend.along)
    if not found:
        raise SwError(f"SolidWorks formed nothing for {what[0]}; {what[1]}")
    first, last = found[0][0], found[-1][0]
    if abs((first + last) / 2 - spot) > 1e-6 or abs(last - first - width) > 1e-6:
        raise SwError(f"SolidWorks put the gusset {to_mm((first + last) / 2 - spot):.3f} mm beside its place, {to_mm(last - first):.3f} mm wide.")
    return name


def _outward(edge: Any, face: Any) -> list[float]:
    """Unit vector in the face's plane, square to a straight edge of it, pointing away from the face."""
    a, b = (list(SW.cast(v, "IVertex").GetPoint())[:3] for v in (edge.GetStartVertex(), edge.GetEndVertex()))
    t = _unit([b[i] - a[i] for i in range(3)])
    n = _unit(list(face.Normal))
    s = _unit(_cross(t, n))
    # look which side the sheet is on right at the edge: seen from the middle of an L or a U, an edge can be the other way
    near = [(a[i] + b[i]) / 2 + s[i] * 1e-4 for i in range(3)]
    on_sheet = math.dist(list(face.GetClosestPointOn(*near))[:3], near) < 1e-6
    return [-c for c in s] if on_sheet else s


def _free_vertex(e0: Any, e1: Any | None) -> list[float]:
    """End point of the first edge of a chain that the second edge does not touch (where the profile goes)."""
    ends = [list(SW.cast(v, "IVertex").GetPoint())[:3] for v in (e0.GetStartVertex(), e0.GetEndVertex())]
    if e1 is None:
        return ends[0]
    other = [list(SW.cast(v, "IVertex").GetPoint())[:3] for v in (e1.GetStartVertex(), e1.GetEndVertex())]
    return max(ends, key=lambda p: min(math.dist(p, q) for q in other))


def _end_profile(doc: Any, edge: Any, label: str, p: list[float], n: list[float], out_dir: list[float], outline: list[list[float]]) -> tuple[Any, str]:
    """A plane square to an edge at its end point p, and on it a sketch of lines through these [out, up] points (mm) from p,
    out along out_dir and up along the sheet's normal n. Returns the plane and the sketch's name."""
    C = SW.C
    doc.ClearSelection2(True)
    g.Ref(edge, "edge", label).select(doc, mark=0)
    vertex = next(v for v in (edge.GetStartVertex(), edge.GetEndVertex()) if math.dist(list(SW.cast(v, "IVertex").GetPoint())[:3], p) < 1e-9)
    data = SW.cast(SW.cast(doc.SelectionManager, "ISelectionMgr").CreateSelectData(), "ISelectData")
    data.Mark = 1
    SW.cast(vertex, "IEntity").Select4(True, data)
    before = _last_feature(doc).Name
    doc.FeatureManager.InsertRefPlane(C.swRefPlaneReferenceConstraint_Perpendicular, 0, C.swRefPlaneReferenceConstraint_Coincident, 0, 0, 0)
    plane = _last_feature(doc)
    if plane is None or plane.Name == before:
        raise SwError(f"Could not build the profile plane at the end of {label}.")
    doc.ClearSelection2(True)
    plane.Select2(False, 0)
    sm = doc.SketchManager
    sm.InsertSketch(True)
    sk = SW.cast(sm.ActiveSketch, "ISketch")
    frame = SketchFrame(sk)
    at = [frame.to_sketch([p[i] + n[i] * mm(up) + out_dir[i] * mm(away) for i in range(3)]) for away, up in outline]
    sm.AddToDB = True
    try:
        for a, b in zip(at, at[1:]):
            sm.CreateLine(a[0], a[1], 0, b[0], b[1], 0)
    finally:
        sm.AddToDB = False
    name = sketch_name(doc, sk)
    sm.InsertSketch(True)
    doc.ClearSelection2(True)
    return plane, name


def _cross_at(a: list[float], b: list[float], c: list[float], d: list[float]) -> bool:
    """Whether the lines from a to b and from c to d (2D) touch each other."""
    side = lambda p, q, r: (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    within = lambda p, q, r: all(min(p[i], q[i]) - 1e-9 <= r[i] <= max(p[i], q[i]) + 1e-9 for i in (0, 1))
    s = [side(a, b, c), side(a, b, d), side(c, d, a), side(c, d, b)]
    if s[0] * s[1] < 0 and s[2] * s[3] < 0:
        return True
    return any(abs(x) < 1e-9 and within(*on) for x, on in zip(s, ((a, b, c), (a, b, d), (c, d, a), (c, d, b))))


def _profile_bends(points: list[list[float]], thickness: float, radius: float, inside: bool) -> list[float]:
    """The bend angles (degrees) of a flange drawn as [out, up] points from the edge of the sheet, the bend off the sheet
    first. Refused: what no sheet can be bent to. The points lie on the side of the flange that looks away from the part, so
    a bend towards the part takes (radius + thickness) x tan(angle / 2) off the lines beside it, one away from it radius x
    tan(angle / 2). `inside`: the flange stands within the sheet's outline (material_inside)."""
    if len(points) < 2 or any(len(p) != 2 or not all(math.isfinite(c) for c in p) for p in points) or math.hypot(*points[0]) > 1e-9:
        raise SwError("profile is a list of [out, up] points in mm from the edge of the sheet, the first [0, 0]: [[0, 0], [0, 20], [-12, 20]].")
    name = lambda i: f"the line from {points[i]} to {points[i + 1]}"
    lines = [[b - a for a, b in zip(p, q)] for p, q in zip(points, points[1:])]
    for i, d in enumerate(lines):
        if math.hypot(*d) < 1e-6:
            raise SwError(f"Points {i + 1} and {i + 2} of the profile are the same: {points[i]}.")
    if lines[0][1] <= 1e-9:
        raise SwError(f"The profile has to rise off the sheet first: {name(0)} does not go up. For a flange on the other side, pick the edge on that face of the sheet.")
    turns, before = [], [1.0, 0.0]  # it comes out of the sheet
    for i, d in enumerate(lines):
        turn = math.degrees(math.atan2(before[0] * d[1] - before[1] * d[0], _dot(before, d)))
        if abs(turn) < 0.1:
            raise SwError(f"{points[i]} is no corner: the lines beside it run straight on. Leave it out.")
        if abs(turn) > 179:
            raise SwError(f"The profile turns straight back at {points[i]}; a fold onto itself is made with hem.")
        turns.append(turn)
        before = d
    far = 1.0 + max(abs(c) for p in points for c in p)
    for i in range(len(lines)):
        for j in range(i + 2, len(lines)):
            if _cross_at(points[i], points[i + 1], points[j], points[j + 1]):
                raise SwError(f"The profile crosses itself: {name(i)} and {name(j)}.")
        if i and any(_cross_at(points[i], points[i + 1], [-far, -y], [0.0, -y]) for y in (0.0, thickness)):
            raise SwError(f"The profile runs into the sheet: {name(i)}.")
    for i, d in enumerate(lines):
        taken = 0.0
        for k, turn in enumerate(turns[i:i + 2]):
            a = math.radians(abs(turn))
            taken += (radius + (thickness if turn > 0 and i + k else 0.0)) * math.tan(a / 2) - (thickness / math.tan(a) if inside and not i + k else 0.0)
        if math.hypot(*d) < taken + 1e-6:
            raise SwError(f"There is no room for the bends in {name(i)}: it is {math.hypot(*d):.3f} mm long and they take {taken:.3f} mm of it. Make it longer, or bend_radius smaller.")
    return [abs(t) for t in turns]


def _flat_of(body: Any) -> dict:
    """Blank size and number of bends of this body; an error when it no longer flattens."""
    info = flat_pattern("info", body=body.Name if len(_flat_patterns(SW.active("part"))) > 1 else None)
    return {k: info[k] for k in ("flat_size_mm", "bends")}


def _body_with(feat: Any) -> Any:
    """The body that a new feature is on."""
    faces = SW.cast_all(feat.GetFaces() or [], "IFace2")
    if not faces:
        raise SwError(f"SolidWorks made {feat.Name} without any material.")
    return SW.cast(faces[0].GetBody(), "IBody2")


@tool(WRITES)
def miter_flange(
    edges: Annotated[list[str], Field(min_length=1, description="Connected straight edges of the sheet, in order around the part ('edge@x,y,z' on the top or bottom face).")],
    length: Annotated[float | None, Field(gt=0, description="Flange height in mm, from the sheet face; or give profile.")] = None,
    position: Annotated[Literal["material_inside", "material_outside", "bend_outside"], Field(description="Where the flanges sit relative to the edges.")] = "material_inside",
    bend_radius: Annotated[float | None, Field(gt=0, description="Inside bend radius in mm; default is the part's.")] = None,
    gap: Annotated[float, Field(ge=0, description="Rip gap at the mitred corners, mm.")] = 0.1,
    lip: Annotated[float | None, Field(description=(
        "Return lip at the top of the flange, mm: positive turns out away from the part, negative turns in over it "
        "(Z and C sections, stiffened tray rims). The corner gets the bend radius.") )] = None,
    k_factor: Annotated[float | None, Field(gt=0, lt=1, description="K-factor for these bends (0.3-0.5; aluminium alloys often 0.4-0.45); default is the sheet's.")] = None,
    bend_deduction: Annotated[float | None, Field(gt=0, description="Instead of k_factor: the shop's bend deduction for 90 degrees and this radius, mm.")] = None,
    bend_allowance: Annotated[float | None, Field(gt=0, description="Instead of k_factor: bend allowance, the length of flat sheet in a bend, mm.")] = None,
    profile: Annotated[list[list[float]] | None, Field(min_length=2, description=(
        "Instead of length and lip: any chain of straight lines, as points [out, up] in mm from the edge (out: away from the part, "
        "up: off the sheet face), the first [0, 0], sharp (each corner gets the bend radius), e.g. a stiffened rim "
        "[[0, 0], [0, 20], [-12, 20], [-12, 10]]. They are the side of the flange that looks away from the part; its thickness lies on the part's side."))] = None,
) -> dict:
    """Miter flange: one continuous flange along a chain of edges with mitred corners (trays, enclosures,
    avionics boxes), from a profile generated square to the sheet at the free end of the chain: straight,
    with a return lip, or drawn with profile (hat, joggled and stiffened rims)."""
    if (length is None) == (profile is None):
        raise SwError("Give length (with lip for a return lip) or profile, one of the two.")
    if profile and lip:
        raise SwError("lip goes with length; draw it as the last line of profile.")
    doc = SW.active("part")
    C = SW.C
    _sheet_metal_feature(doc)
    given = _one_bend_value(k_factor, bend_deduction, bend_allowance)
    if any(g.resolve(doc, e).kind != "edge" for e in edges):
        raise SwError("Give straight edges ('edge@x,y,z').")
    e0, sheet, _ = _edge_faces(doc, edges[0])
    under = _sheet_under(doc, e0)
    angles = [90.0]  # the flange, and its lip, stand square
    if profile:
        t, own_radius = _sheet_size(under)
        angles = sorted({round(a, 3) for a in _profile_bends(profile, t, bend_radius or own_radius, position == "material_inside")})
        if len(angles) > 1 and given and given[0] != "k_factor":
            raise SwError(f"One {_NAMES[given[0]]} does not hold for the profile's bends of {', '.join(f'{a:g}' for a in angles)} degrees; give k_factor.")
    values = [_new_bend(doc, under, given, a, bend_radius) for a in angles]
    e1 = g.resolve(doc, edges[1]).obj if len(edges) > 1 else None
    p = _free_vertex(e0, e1)
    outline = profile or [[0, 0], [0, length], *([[lip, length]] if lip else [])]
    out_dir = _outward(e0, sheet) if profile or lip else [0.0] * 3  # now: the edge is another object once the plane is there
    n = _unit(list(sheet.Normal))
    with _all_or_nothing(doc):
        plane, name = _end_profile(doc, e0, edges[0], p, n, out_dir, outline)
        g.feature_by_name(doc, name).Select2(False, 0)
        for e in edges:
            g.resolve(doc, e).select(doc, mark=0)
        f = doc.FeatureManager.InsertSheetMetalMiterFlange(bend_radius is None, mm(bend_radius or 0), mm(gap), True, False, 0.5, 0.0, 0.0,
                                                           C.swSheetMetalReliefRectangular, False, getattr(C, _POSITION[position]), 0.0, 0.0, _own_bend(doc, given))
        out = result(doc, f, "miter flange", "The edges must be connected straight edges on one face of the sheet, listed in order.")
        plane.Select2(False, 0)
        doc.BlankRefGeom()  # hide the profile plane
        doc.ClearSelection2(True)
        if profile:
            if faults := _body_faults(doc):
                raise SwError(f"The flange runs into itself or into another flange (the body check finds {faults} faults); draw a smaller profile.")
            out |= _flat_of(_body_with(g.feature_by_name(doc, out["feature"])))
    out = _report(_warn_faults(doc, out, "miter flange"), values[0])
    for value in values[1:]:  # their K-factors differ only when the default is a deduction, which the warning tells
        out = _report(out, {"warning": value["warning"]} if "warning" in value else {})
    out["edges"] = len(edges)
    return out


def _in_a_row(ends: list[Any]) -> list[tuple[int, bool]]:
    """The pieces of an open line in their order from one end to the other, each as its number and whether it runs
    backwards, from the two end points of every piece; empty when they are closed or not one line."""
    free = _free_ends([p for e in ends for p in e])
    if len(free) != 2 or any(len(e) != 2 for e in ends):
        return []
    row = [(free[0] // 2, free[0] % 2 == 1)]
    while len(row) < len(ends):
        i, back = row[-1]
        at, used = ends[i][0 if back else 1], {r[0] for r in row}
        on = [(j, k == 1) for j, e in enumerate(ends) if j not in used for k in (0, 1) if math.dist(e[k], at) <= 1e-7]
        if len(on) != 1:
            return []
        row += on
    return row


class _Outline(NamedTuple):
    """An open profile (model, m): points on it from one end to the other, and for each the direction to its outside, away from what it
    encloses with the straight line between its ends, and whether a straight line of it is there. No directions when it encloses nothing."""

    points: list[list[float]]
    outer: list[tuple[list[float], list[float], bool]]


def _outline_of(pieces: list[Any], row: list[tuple[int, bool]], frame: Any, n: list[float]) -> _Outline:
    """The outline of the sketch pieces that `row` puts in order (see _in_a_row); `n` is the normal of their plane."""
    walk: list[tuple[list[float], list[float], bool]] = []  # each point with the way the line goes there
    for i, back in row:
        seg, ends = pieces[i]
        kind, (a, b) = seg.GetType(), [p for _, p in ends]
        if kind == SW.C.swSketchLINE:
            along = [(p, _unit([y - x for x, y in zip(a, b)]), True) for p in (a, [(x + y) / 2 for x, y in zip(a, b)], b)]
        elif kind == SW.C.swSketchARC:
            arc = SW.cast(seg, "ISketchArc")
            c = SW.cast(arc.GetCenterPoint2(), "ISketchPoint")
            c, way = frame.to_model([c.X, c.Y, c.Z]), -1.0 if arc.GetRotationDir() == -1 else 1.0
            u = [x - y for x, y in zip(a, c)]
            v = [way * x for x in _cross(n, u)]
            off = [x - y for x, y in zip(b, c)]
            sweep = math.atan2(_dot(off, v), _dot(off, u)) % (2 * math.pi)
            steps = math.ceil(math.degrees(sweep))
            along = [([p + math.cos(t) * x + math.sin(t) * y for p, x, y in zip(c, u, v)], _unit([math.cos(t) * y - math.sin(t) * x for x, y in zip(u, v)]), False)
                     for t in (sweep * k / steps for k in range(steps + 1))]
        else:
            curve = SW.cast(seg.GetCurve(), "ICurve")
            _, t0, t1, _, _ = curve.GetEndParams()
            along = []
            for q in (list(curve.Evaluate2(t0 + (t1 - t0) * k / 200, 1)) for k in range(201)):
                p, on = frame.to_model(q[:3]), frame.to_model([x + d for x, d in zip(q[:3], q[3:6])])
                along.append((p, _unit([y - x for x, y in zip(p, on)]), False))
        walk += [(p, [-x for x in d], straight) for p, d, straight in reversed(along)] if back else along
    points = [p for p, _, _ in walk]
    rays = [[x - y for x, y in zip(p, points[0])] for p in points]
    area = sum(_dot(n, _cross(a, b)) for a, b in zip(rays, rays[1:])) / 2
    if abs(area) < 1e-3 * max(math.hypot(*r) for r in rays) ** 2:
        return _Outline(points, [])
    return _Outline(points, [(p, [math.copysign(1.0, area) * x for x in _cross(d, n)], straight) for p, d, straight in walk])


def _rims(one: _Outline, two: _Outline, apart: float) -> list[tuple[list[float], float, float, bool]]:
    """Where two profiles, whose planes lie `apart` (m), reach furthest out together: the direction (to the outside there), how far they reach in it (m),
    how much further a wall outside them does for each metre of its thickness, since it leans, and whether a straight line is there."""
    found = []
    for mine, other in ((one, two), (two, one)):
        for p, d, straight in mine.outer:
            reach = _dot(p, d)
            step = reach - max(_dot(q, d) for q in other.points)
            if step > -1e-9 and max(_dot(q, d) for q in mine.points) < reach + 1e-9:
                found.append((d, reach, apart / math.hypot(apart, step), straight))
    # each direction once; where a line and an arc have the same, the line counts
    return list({tuple(round(x, 6) + 0.0 for x in r[0]): r for r in sorted(found, key=lambda r: r[3])}.values())


def _past(body: Any, rims: list[tuple[list[float], float, float, bool]], thickness: float) -> list[float]:
    """How much of the wall's thickness (m) lies outside the profiles, seen in each of these directions: about 1, or 0 when the wall is inside them."""
    return [(_span(body, d)[1] - reach) / (thickness * share) for d, reach, share, _ in rims]


def _outside_at_ends(body: Any, outlines: tuple[_Outline, ...], thickness: float) -> bool | None:
    """Whether a wall's thickness (m) lies outside the profiles where they end, at the seam: one corner of the wall is on the end of the profile, the
    next one is through the sheet from it. None when they do not all say the same, or no such corners are there."""
    corners = [list(v.GetPoint())[:3] for v in SW.cast_all(body.GetVertices() or [], "IVertex")]
    sides = set()
    for outline in outlines:
        for p, d, _ in outline.outer[:1] + outline.outer[-1:]:
            if any(math.dist(p, q) < 1e-6 for q in corners):
                sides |= {_dot([a - b for a, b in zip(q, p)], d) > 0 for q in corners if abs(math.dist(p, q) - thickness) < 1e-6}
    return sides.pop() if len(sides) == 1 else None


def _loft_profile(doc: Any, name: str) -> tuple[list[float], list[float], _Outline]:
    """(a point, the normal) of the plane of a sketch for lofted_bend, once it is sure that sheet can be bent along it, and its outline."""
    f = g.feature_by_name(doc, name)
    if f is None or f.GetTypeName2() != "ProfileFeature":
        raise SwError(f"{name} is not a sketch on a plane or face; profiles are the names of two sketches (['Sketch1', 'Sketch2']).")
    frame = SketchFrame(SW.cast(f.GetSpecificFeature2(), "ISketch"))
    at = frame.to_model([0.0, 0.0, 0.0])
    n = [b - a for a, b in zip(at, frame.to_model([0.0, 0.0, 1.0]))]
    try:
        pieces = _curve_pieces(doc, f"sketch:{name}", whole=True)
    except SwError:
        raise SwError(f"{name} has something other than lines, arcs and splines in it, which lofted_bend does not take.") from None
    if not pieces:
        raise SwError(f"{name} has no lines or arcs.")
    ends = [[p for _, p in ps] for _, ps in pieces]
    if not all(ends) or not _free_ends([p for e in ends for p in e]):
        raise SwError(f"{name} is closed, and sheet cannot be bent round without a seam: leave a gap of about 1 mm in the outline where the seam goes, in both profiles on the same side.")
    if not (row := _in_a_row(ends)):
        raise SwError(f"{name} is not one line from end to end; give each profile a sketch with a single open outline.")

    def runs(i: int, p: list[float]) -> list[float] | None:  # along the piece at one of its ends, either way
        seg, e = pieces[i][0], ends[i]
        if seg.GetType() == SW.C.swSketchLINE:
            return _unit([b - a for a, b in zip(*e)])
        if seg.GetType() != SW.C.swSketchARC:
            return None
        c = SW.cast(SW.cast(seg, "ISketchArc").GetCenterPoint2(), "ISketchPoint")
        return _unit(_cross(n, [a - b for a, b in zip(p, frame.to_model([c.X, c.Y, c.Z]))]))

    for (i, back), (j, _) in zip(row, row[1:]):
        p = ends[i][0 if back else 1]
        a, b = runs(i, p), runs(j, p)
        if a and b and math.hypot(*_cross(a, b)) > 0.01:
            raise SwError(f"{name} has a sharp corner at {[round(to_mm(c), 3) + 0.0 for c in p]}; round it (a polyline with radius=, or modify_sketch): sheet has a bend there.")
    return at, _unit(n), _outline_of(pieces, row, frame, _unit(n))


@tool(WRITES)
def lofted_bend(
    profiles: Annotated[list[str], Field(min_length=2, max_length=2, description="Two sketches on parallel planes, each one open outline with rounded corners: leave a gap of about 1 mm where the seam goes, on the same side in both.")],
    thickness: Annotated[float, Field(gt=0, description="Sheet thickness in mm.")],
    method: Annotated[Literal["formed", "bent"], Field(description="formed: rolled to a smooth shape, no bend lines; bent: flat facets with bends for the press brake.")] = "formed",
    bend_radius: Annotated[float | None, Field(gt=0, description="bent (needed there): inside bend radius in mm.")] = None,
    bends_per_corner: Annotated[int | None, Field(ge=1, le=30, description="bent: into how many bends each rounded corner is broken up; default 3.")] = None,
    outside: Annotated[bool, Field(description="Put the thickness on the outside of the profiles, away from what each encloses with the straight line between its ends, whichever way they were drawn; false: inside them.")] = True,
    k_factor: Annotated[float | None, Field(gt=0, lt=1, description="bent: K-factor for its bends (0.3-0.5); default SolidWorks' 0.5, or the part's.")] = None,
) -> dict:
    """Sheet metal transition between two open profiles (round to square, duct reducers, cones, hoppers, fairing cuffs) that
    flattens to a blank, which a loft does not. Example: lofted_bend(profiles=['Sketch1', 'Sketch2'], thickness=1.5,
    method='bent', bend_radius=2). Returns the blank size, the number of bends and the side of the profiles that the thickness was found on."""
    if method == "formed" and (bend_radius or bends_per_corner or k_factor):
        raise SwError("bend_radius, bends_per_corner and k_factor are for method='bent'; a formed transition is rolled, without bend lines.")
    if method == "bent" and not bend_radius:
        raise SwError("method='bent' needs bend_radius, the inside radius of its bends in mm.")
    names = [p.removeprefix("sketch:") for p in profiles]
    if names[0] == names[1]:
        raise SwError("Give two different sketches.")
    doc = SW.active("part")
    C = SW.C
    if doc.SketchManager.ActiveSketch is not None:
        doc.SketchManager.InsertSketch(True)
    (p, n, one), (q, m, two) = (_loft_profile(doc, name) for name in names)
    if abs(_dot(n, m)) < 0.99999:
        raise SwError(f"{names[0]} and {names[1]} are not on parallel planes, which a lofted bend needs (ref_plane mode='offset' makes one).")
    if (apart := abs(_dot([b - a for a, b in zip(p, q)], n))) < 1e-6:
        raise SwError(f"{names[0]} and {names[1]} are on the same plane.")
    earlier = {f.Name for f in g.iter_features(doc) if f.GetTypeName2() == "SheetMetal"}
    others = {b.Name: b.GetMassProperties(1.0)[3] for b in g.bodies(doc, hidden=True)}
    before = _ids(doc)
    # facets lie on the straight lines of a profile, but off its arcs, by more than the thickness when they are few
    rims = [r for r in _rims(one, two, apart) if r[3] or method == "formed"]
    rims = rims[::max(1, len(rims) // 24)]

    def wall() -> Any:
        """The body of the transition, which is a new one: SolidWorks does not say of a rolled cone which faces belong to the feature."""
        if new := [b for b in g.bodies(doc, hidden=True) if b.Name not in others]:
            return new[0]
        raise SwError("It would join what is in the part already: make the transition in a part of its own.")

    def make(way: int) -> tuple[dict, bool | None]:
        """Build it with this direction for the thickness, and look whether that lies outside the profiles (None: they do not tell)."""
        doc.ClearSelection2(True)
        for name in names:
            g.select(doc, f"sketch:{name}", mark=1)
        f = doc.FeatureManager.InsertSheetMetalLoftedBend2(way, mm(thickness), method == "formed", mm(bend_radius or 0), True, C.swBendsPerTransitionSegment,
                                                            0.0, bends_per_corner or 3, 0.0, 0.0)
        out = result(doc, f, "lofted bend", "The gaps of the two profiles must lie on the same side, and the walls between them must not cross." + (
            "" if method == "formed" else f" Bends with the thickness {side} the profiles need larger arcs, a smaller bend_radius or more bends_per_corner (up to 30)"
                                          + (", or profiles drawn for the inside and outside=true." if not outside else ".")))
        if out["type"] != "LoftedBend" or "rebuild" in out:
            raise SwError(f"SolidWorks could not build the lofted bend properly ({out.get('rebuild', out['type'])}).")
        body = wall()
        past = _past(body, rims, mm(thickness))
        if past and not (min(past) < 0.25 and max(past) > 0.5):  # else one profile bulges to where the other is hollow
            return out, max(past) > 0.5
        return out, None if past else _outside_at_ends(body, (one, two), mm(thickness))

    # its help says that 0 is the outside; for a formed one it is the inside (measured, whichever way the profiles were drawn)
    side, way = "outside" if outside else "inside", int(outside == (method == "formed"))
    with _all_or_nothing(doc):
        out, found = make(way)
        if found is not None and found != outside:
            if left := _take_back(doc, before):
                raise SwError(f"Could not remove {', '.join(left)} to put the thickness on the other side.")
            try:
                out, other = make(1 - way)
            except LeftBehind:
                raise
            except SwError as e:
                raise SwError(f"{e} That was with the thickness on the other side, which SolidWorks takes here to put it {side} the profiles.") from e
            if other != outside:
                raise SwError(f"SolidWorks puts the thickness on the same side of these profiles whichever it is told, and not {side} them. Draw both {thickness:g} mm "
                              f"{'larger' if outside else 'smaller'} all round and pass outside={str(not outside).lower()}.")
        now = {b.Name: b.GetMassProperties(1.0)[3] for b in g.bodies(doc, hidden=True)}
        if changed := [b for b, v in others.items() if abs(now.get(b, 0.0) - v) > 1e-6 * v]:
            raise SwError(f"It would change {', '.join(changed)}, which is in the part already: make the transition in a part of its own.")
        sheet = _sheet_of(doc, wall())
        if abs((t := _sheet_size(sheet)[0]) - thickness) > 1e-4:
            raise SwError(f"SolidWorks made it {t:g} mm thick, as the sheet that is in the part already; make the transition in a part of its own.")
        if k_factor:
            own = sheet if earlier else None
            _set_default_bends(doc, "k_factor", k_factor, own)
            if (got := _default_bends(doc, own)) != ("k_factor", k_factor):
                raise SwError(f"SolidWorks kept {_NAMES[got[0]]} {got[1]:g} instead of K-factor {k_factor:g}.")
        if faults := _body_faults(doc):
            raise SwError(f"The walls of the transition run into each other (the body check finds {faults} faults); draw the two shapes closer in size, or further apart.")
        out |= _flat_of(wall())
        if method == "bent" and not out["bends"]:
            raise SwError("SolidWorks made the transition without bends.")
        if (v := _volume(doc)) is not None:
            out["volume_mm3"] = v
    out.update(thickness=thickness, method=method)
    notes = []
    if found is not None:
        out["thickness_side"] = side
    else:
        notes.append("The profiles have no outside in common (straight or S-shaped lines, or bulges to different sides), or no corner of the wall was found at their ends, so it "
                     "was not checked on which side of them the thickness lies: look at it, and pass outside the other way round if it is wrong.")
    if method == "formed":
        notes.append("The blank is how SolidWorks unrolls the shape; where the shape curves both ways that is an approximation, so check it on a first piece.")
    if notes:
        out["note"] = " ".join(notes)
    return out


def _forming_tools() -> dict[str, str]:
    """Forming tools of the SolidWorks design library, by name ('dimple', 'louver', 'extruded hole', ...)."""
    import glob

    roots = [os.path.join(os.environ.get("PROGRAMDATA", r"C:\ProgramData"), "SolidWorks", f"SOLIDWORKS {y}", "design library", "forming tools")
             for y in range(2035, 2017, -1)]
    for root in roots:
        if os.path.isdir(root):
            return {os.path.splitext(os.path.basename(p))[0].lower(): p for p in glob.glob(os.path.join(root, "**", "*.sldftp"), recursive=True)}
    return {}


@tool(WRITES)
def create_forming_tool(
    stopping_face: Annotated[str, Field(description=(
        "Face of the active part that sits on the sheet ('face@x,y,z'): the punch is everything standing off it; the "
        "rest of the part is only a base."))],
    save_as: Annotated[str, Field(description="Forming tool file to write (.sldftp), for forming_tool(tool_name=...).")],
    remove_faces: Annotated[list[str] | None, Field(description="Faces of the punch that become openings in the sheet (lances, extruded holes, vents).")] = None,
    overwrite: Annotated[bool, Field(description="Replace a forming tool file that already has this name.")] = False,
) -> dict:
    """Make a custom forming tool from the active part (model the punch shape on a base block first): stiffening
    beads, joggled tabs, embossed part markings, connector dimples and pierced forms that the design library does
    not have. The part gets a form tool feature and is saved as a .sldftp; place it with forming_tool."""
    doc = SW.active("part")
    C = SW.C
    target = app().path(save_as, suffixes=(".sldftp",), overwrite=overwrite)
    stop = g.resolve(doc, stopping_face)
    if stop.kind != "face" or not SW.cast(stop.obj.GetSurface(), "ISurface").IsPlane():
        raise SwError(f"{stopping_face} must be a planar face.")
    doc.ClearSelection2(True)
    stop.select(doc, mark=0)
    for r in remove_faces or []:
        ref = g.resolve(doc, r)
        if ref.kind != "face":
            raise SwError(f"{r} is not a face.")
        ref.select(doc, mark=1)
    before = _last_feature(doc).Name
    with _all_or_nothing(doc):
        f = doc.FeatureManager.CreateFormTool2(0.0, 0.0)
        doc.ClearSelection2(True)
        if f is None or _last_feature(doc).Name == before:
            raise SwError("SolidWorks could not make the forming tool; the punch must stand off the stopping face on one side.")
        ok, err, _ = doc.Extension.SaveAs3(str(target), 0, C.swSaveAsOptions_Silent | C.swSaveAsOptions_Copy, None, None, 0, 0)
        if not ok or not target.exists():
            raise SwError(f"SolidWorks could not save {target.name} (code {err}).")
    return {"feature": SW.cast(f, "IFeature").Name, "file": str(target), "removed_faces": len(remove_faces or [])}


@tool(WRITES)
def forming_tool(
    tool_name: Annotated[str, Field(description=(
        "Forming tool from the SolidWorks design library by name ('dimple', 'louver', 'extruded hole', 'round flange', "
        "'single rib', 'circular emboss', 'counter sink emboss', 'bridge lance', ...) or a .sldftp file (create_forming_tool makes them)."))],
    position: Annotated[list[float], Field(min_length=3, max_length=3, description="Where on the sheet face it goes, model mm [x, y, z].")],
    angle: Annotated[float, Field(description="Rotation about the face normal, degrees (louvres, ribs, lances).")] = 0.0,
    flip: Annotated[bool, Field(description="Form towards the side position is on, instead of away from it.")] = False,
) -> dict:
    """Forming tool on a sheet metal face: dimples, embosses, flanged (extruded) holes, louvres, lances and stiffening
    ribs, placed exactly. They show in the flat pattern and its DXF as their tool profiles."""
    doc = SW.active("part")
    _sheet_metal_feature(doc)
    lib = _forming_tools()
    if tool_name.lower().endswith(".sldftp"):
        path = str(app().path(tool_name, must_exist=True, suffixes=(".sldftp",)))
    elif tool_name.lower() in lib:
        path = lib[tool_name.lower()]
    else:
        raise SwError(f"No forming tool '{tool_name}'. Available: {', '.join(sorted(lib)) or 'none (the design library is not installed)'}.")
    face = g.resolve(doc, "face@{},{},{}".format(*position))
    if not _is_plane(face.obj):
        raise SwError(f"The face at {position} is not flat; forming tools go on flat faces of the sheet.")
    target = list(face.obj.GetClosestPointOn(*[mm(c) for c in position]))[:3]
    if flip:  # SolidWorks ignores the direction it is given, and always forms away from the face that is picked
        depth = _wall_behind(face.obj, target)
        if depth is None:
            raise SwError(f"There is no face behind {position} to form from; pick a point on the other side of the sheet instead.")
        target = [p_ - n * depth for p_, n in zip(target, _unit(list(face.obj.Normal)))]
        face = g.resolve(doc, "face@{},{},{}".format(*[to_mm(c) for c in target]))
    normal = _unit(list(face.obj.Normal))
    across = _in_plane(normal)
    room = [_span(SW.cast(face.obj.GetBody(), "IBody2"), d) for d in across]
    # the tool goes on the plane through the picked point: a selection without one puts it through the part's origin, off the
    # sheet unless the face happens to lie there
    data = SW.cast(SW.cast(doc.SelectionManager, "ISelectionMgr").CreateSelectData(), "ISelectData")
    data.X, data.Y, data.Z = target
    doc.ClearSelection2(True)
    SW.cast(face.obj, "IEntity").Select4(False, data)
    f = doc.FeatureManager.InsertFormToolFeature(path, False, rad(angle), "", False, False, False, False, True)
    doc.ClearSelection2(True)
    if f is None:
        raise SwError(f"SolidWorks could not place {tool_name}; pick a flat face of the sheet with room for it.")
    f = SW.cast(f, "IFeature")
    # its position sketch's origin is the insertion point and moves with the sketch, so move the sketch until that origin is
    # on the requested point
    sub = SW.cast(f.GetFirstSubFeature(), "IFeature")
    while sub is not None and sub.GetTypeName2() != "ProfileFeature":
        sub = SW.cast(sub.GetNextSubFeature(), "IFeature")
    placed = False
    if sub is not None:
        sk = SW.cast(sub.GetSpecificFeature2(), "ISketch")
        frame = SketchFrame(sk)
        b = frame.to_sketch(target)
        doc.ClearSelection2(True)
        sub.Select2(False, 0)
        doc.EditSketch()
        for s_ in SW.cast_all(sk.GetSketchSegments(), "ISketchSegment"):
            s_.Select4(True, None)
        for p_ in SW.cast_all(sk.GetSketchPoints2(), "ISketchPoint"):
            p_.Select4(True, None)
        doc.Extension.MoveOrCopy(False, 1, False, 0, 0, 0, b[0], b[1], 0)
        doc.SketchManager.InsertSketch(True)
        doc.ClearSelection2(True)
        SW.rebuild(doc)
        # the form must stay on the sheet: across the face the body may not grow (it does along the normal)
        sheet = next((SW.cast(x.GetBody(), "IBody2") for x in SW.cast_all(f.GetFaces() or [], "IFace2")), None)
        inside = sheet is not None and all(lo >= lo0 - 1e-6 and hi <= hi0 + 1e-6 for (lo0, hi0), (lo, hi) in zip(room, (_span(sheet, d) for d in across)))

        def on_target(sketch_feat: Any) -> bool:
            o = SketchFrame(SW.cast(sketch_feat.GetSpecificFeature2(), "ISketch")).to_model([0.0, 0.0, 0.0])
            off = [o[i] - target[i] for i in range(3)]
            along = sum(off[i] * normal[i] for i in range(3))
            return math.dist(off, [along * n for n in normal]) < 1e-6

        # the tool's profile sketch follows the position sketch: its origin must now be on the point
        others = []
        x = SW.cast(f.GetFirstSubFeature(), "IFeature")
        while x is not None:
            if x.GetTypeName2() == "ProfileFeature" and x.Name != sub.Name:
                others.append(x)
            x = SW.cast(x.GetNextSubFeature(), "IFeature")
        placed = inside and any(on_target(o) for o in others) and f.GetErrorCode2()[0] == 0
    if not placed:
        doc.ClearSelection2(True)
        f.Select2(False, 0)
        doc.Extension.DeleteSelection2(SW.C.swDelete_Absorbed)
        raise SwError(f"{tool_name} could not be placed at {position} (it may run off the sheet or over a bend). Nothing was created.")
    out = result(doc, f, "forming tool")
    out.update(tool=Path(path).stem, position=position)
    return out


@tool(WRITES)
def jog(
    line: Annotated[list[list[float]], Field(min_length=2, max_length=2, description="The first bend line on the sheet face, [[x, y, z], [x, y, z]] model mm (the one nearer the fixed side).")],
    fixed: Annotated[list[float], Field(min_length=3, max_length=3, description="A point [x, y, z] on the part of the sheet that stays in place.")],
    offset: Annotated[float, Field(gt=0, description="Jog (joggle) depth: how far the far end moves off the sheet plane, mm.")],
    angle: Annotated[float, Field(gt=0, lt=90, description="Angle of the jog's slope, degrees.")] = 30.0,
    radius: Annotated[float | None, Field(gt=0, description="Inside bend radius in mm; default is the part's.")] = None,
    reverse: Annotated[bool, Field(description="Jog to the other side of the sheet.")] = False,
    k_factor: Annotated[float | None, Field(gt=0, lt=1, description="K-factor for both bends (0.3-0.5; aluminium alloys often 0.4-0.45); default is the sheet's.")] = None,
    bend_deduction: Annotated[float | None, Field(gt=0, description="Instead of k_factor: the shop's bend deduction for this angle and radius, mm.")] = None,
    bend_allowance: Annotated[float | None, Field(gt=0, description="Instead of k_factor: bend allowance, the length of flat sheet in each bend, mm.")] = None,
) -> dict:
    """Jog (joggle) in a sheet: two opposite bends that step the far part of the sheet off its plane by offset and
    keep it parallel, as where a skin or bracket passes over a doubler or flange. Built from two sketched bends
    whose spacing is solved so the measured offset matches."""
    from .tools_sketch import finish_sketch, sketch, start_sketch

    doc = SW.active("part")
    _sheet_metal_feature(doc)
    given = _one_bend_value(k_factor, bend_deduction, bend_allowance)
    face = g.resolve(doc, "face@{},{},{}".format(*[(line[0][i] + line[1][i]) / 2 for i in range(3)]))
    sheet_metal = _sheet_under(doc, face.obj)
    t, r = (mm(x) for x in _sheet_size(sheet_metal))
    r = mm(radius) if radius else r
    value = _new_bend(doc, sheet_metal, given, angle, radius)
    slope = math.radians(angle)
    least = (2 * r + t) * (1 - math.cos(slope))  # what the two bends step on their own, without a straight part between them
    if mm(offset) < least - 1e-9:
        raise SwError(f"Two {angle:g} degree bends of radius {to_mm(r):g} in {to_mm(t):g} mm sheet already step it by {to_mm(least):.3f} mm, more than the "
                      f"offset {offset}; use a smaller angle or radius.")
    a, b = ([mm(c) for c in p] for p in line)
    fx = [mm(c) for c in fixed]
    n = _unit(list(face.obj.Normal))
    face_pt = list(face.obj.GetClosestPointOn(*a))[:3]
    # onto the face: a sketch takes no points off its plane, and the fixed point may be on the other side of the sheet
    a, b, fx = ([x - y * _dot([v - o for v, o in zip(p, face_pt)], n) for x, y in zip(p, n)] for p in (a, b, fx))
    if (off := math.dist(fx, [mm(c) for c in fixed])) > t + 5e-4:
        raise SwError(f"fixed {fixed} is {to_mm(off):.3f} mm off the face the line is on; give a point on that face, on the side that stays.")
    line, fixed = [[to_mm(c) for c in p] for p in (a, b)], [to_mm(c) for c in fx]
    u = _unit(_cross(n, _unit([b[i] - a[i] for i in range(3)])))  # in the face, across the line
    if _dot([fx[i] - a[i] for i in range(3)], u) > 0:
        u = [-c for c in u]  # point away from the fixed side
    flat_bend = mm(gauge_mod.bend_length(*(given or _default_bends(doc, sheet_metal)), angle, to_mm(r), to_mm(t)))  # length of sheet that goes into one bend

    def build(d: float) -> tuple[list[str], float | None]:
        made = []
        far = [[to_mm(p[i] + u[i] * d) for i in range(3)] for p in (a, b)]
        mid = [to_mm((a[i] + b[i]) / 2 + u[i] * d / 2) for i in range(3)]
        for pts, fix, rev in ((far, mid, reverse), (line, fixed, not reverse)):
            start_sketch(on="face@{},{},{}".format(*fixed))
            sketch(coords="model", entities=[{"type": "line", "from": pts[0], "to": pts[1]}])
            finish_sketch()
            made.append(sketched_bend(fixed=list(fix), angle=angle, radius=radius, reverse=rev, **({given[0]: given[1]} if given else {}))["feature"])
        # the offset: how far the sheet just past the far bend is off the fixed part, on the side of the picked face
        rise = least + (d - flat_bend) * math.sin(slope)
        past = (2 * r + t) * math.sin(slope) + (d - flat_bend) * math.cos(slope) - flat_bend / 2 + min(5e-4, r)
        spots = [[(a[i] + b[i]) / 2 + u[i] * past + n[i] * side for i in range(3)] for side in (rise, -rise)]
        sheet = SW.cast(g.resolve(doc, "face@{},{},{}".format(*fixed)).obj.GetBody(), "IBody2")
        return made, _landing_offset(SW.cast_all(sheet.GetFaces(), "IFace2"), n, face_pt, spots, rise / 2)

    before = _ids(doc)
    d = flat_bend + (mm(offset) - least) / math.sin(slope)
    with _all_or_nothing(doc):
        for _ in range(4):
            try:
                made, got = build(d)
            except SwError as e:
                raise SwError(f"The jog did not form: {e} Give a straight line across a flat face of the sheet, with room beyond it.") from e
            if got is None:
                raise SwError("The jog did not form; give a straight line across a flat face of the sheet, with room beyond it.")
            if abs(got - mm(offset)) < 1e-5:
                break
            if left := _take_back(doc, before):
                raise SwError(f"Could not remove {', '.join(left)} to try another spacing.")
            SW.rebuild(doc)
            d += (mm(offset) - got) / math.sin(slope)
        else:
            raise SwError(f"Could not reach a jog offset of {offset} mm (got {to_mm(got):.3f}); try a larger angle or smaller radius.")
    out = result(doc, g.feature_by_name(doc, made[-1]), "jog")
    out.update(features=made, offset=round(to_mm(got), 4), spacing=round(to_mm(d), 4), angle=angle)
    return _report(out, value)


def _landing_offset(faces: list[Any], n: list[float], origin: list[float], spots: list[list[float]], reach: float) -> float | None:
    """How far the face that lies at one of the `spots` is off the plane through `origin` with normal n: the nearest flat
    face with that normal, if it comes within `reach` of a spot. Others with the normal are the fixed sheet itself, the
    edges of flanges and return lips."""
    best: tuple[float, float] | None = None
    for f in faces:
        if _is_plane(f) and _dot(list(f.Normal), n) > 0.9999:
            for spot in spots:
                q = list(f.GetClosestPointOn(*spot))[:3]
                off = math.dist(q, spot)
                if off < reach and (best is None or off < best[0]):
                    best = (off, abs(_dot([x - o for x, o in zip(q, origin)], n)))
    return best[1] if best else None
