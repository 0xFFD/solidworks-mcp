"""Weldments: structural members from standard profiles along sketch lines.

SolidWorks profiles are library feature parts (.sldlfp) holding one sketch. The standard libraries are an
optional download, so profiles are generated here from their dimensions and kept in the workspace.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from . import geometry as g
from . import shapes
from .com import SW, mm, to_deg, to_mm
from .errors import SwError
from .registry import READ_ONLY, WRITES, app, tool
from .tools_doc import TEMPLATE_PREFS
from .tools_features import _dispatch_array, _sketch_ref, result
from .tools_sheetmetal import _all_or_nothing, _is_plane, _span
from .tools_sketch import _add, last_sketch

SHAPES = {
    "rect_tube": ("width", "height", "wall"),
    "square_tube": ("width", "wall"),
    "round_tube": ("diameter", "wall"),
    "round_bar": ("diameter",),
    "flat_bar": ("width", "thickness"),
    "angle": ("leg1", "leg2", "thickness"),
    "channel": ("height", "flange", "thickness"),
}
_GENERATOR = "2"  # bump when generated profiles change, so cached ones are rebuilt
_CORNERS = {"miter": "swEndConditionMiter", "butt": "swEndConditionButt1", "butt_other": "swEndConditionButt2"}


def _profile_entities(shape: str, d: list[float]) -> list[dict]:
    """Closed profile sketch entities (mm) centred on the origin, which becomes the pierce point."""
    if shape in ("rect_tube", "square_tube"):
        w, h, t = (d[0], d[1], d[2]) if shape == "rect_tube" else (d[0], d[0], d[1])
        if 2 * t >= min(w, h):
            raise SwError("The tube wall is too thick for its size.")
        return [{"type": "center_rectangle", "center": [0, 0], "size": [w, h]}, {"type": "center_rectangle", "center": [0, 0], "size": [w - 2 * t, h - 2 * t]}]
    if shape == "round_tube":
        if 2 * d[1] >= d[0]:
            raise SwError("The tube wall is too thick for its diameter.")
        return [{"type": "circle", "center": [0, 0], "diameter": d[0]}, {"type": "circle", "center": [0, 0], "diameter": d[0] - 2 * d[1]}]
    if shape == "round_bar":
        return [{"type": "circle", "center": [0, 0], "diameter": d[0]}]
    if shape == "flat_bar":
        return [{"type": "center_rectangle", "center": [0, 0], "size": [d[0], d[1]]}]
    if shape == "angle":
        a, b, t = d
        if t >= min(a, b):
            raise SwError("The angle's thickness must be less than both legs.")
        pts = [[0, 0], [a, 0], [a, t], [t, t], [t, b], [0, b]]
    else:  # channel, opening towards +x
        h, b, t = d
        if 2 * t >= h or t >= b:
            raise SwError("The channel's thickness must be less than its flange and half its height.")
        pts = [[0, 0], [b, 0], [b, t], [t, t], [t, h - t], [b, h - t], [b, h], [0, h]]
        pts = [[x, y - h / 2] for x, y in pts]
    return [{"type": "polyline", "closed": True, "points": pts}]


def _profile_file(shape: str, size: list[float]) -> Path:
    """Library feature part for a profile, generated once and kept in <workspace>/profiles/generated (profiles itself is
    the user's: files there are neither replaced nor taken for generated ones)."""
    names = SHAPES.get(shape)
    if names is None:
        raise SwError(f"Unknown profile shape '{shape}'. Use one of {', '.join(SHAPES)}.")
    if len(size) != len(names) or min(size) <= 0:
        raise SwError(f"A {shape} profile needs size = [{', '.join(names)}] in mm, all above 0.")
    folder = app().settings.workspace / "profiles" / "generated"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = folder / ".generator"
    if not stamp.exists() or stamp.read_text().strip() != _GENERATOR:
        # profiles from an older generator may be wrong (rectangular tubes before 2: inner wall distorted)
        for old in folder.glob("*.sldlfp"):
            old.unlink(missing_ok=True)
        stamp.write_text(_GENERATOR)
    path = folder / f"{shape}_{'x'.join(f'{v:g}' for v in size)}.sldlfp"
    if path.exists():
        return path
    entities = _profile_entities(shape, [float(v) for v in size])
    sw, C = SW.app, SW.C
    active = sw.ActiveDoc
    tpl = sw.GetUserPreferenceStringValue(getattr(C, TEMPLATE_PREFS["part"]))
    pdoc = sw.NewDocument(tpl, 0, 0, 0)
    if pdoc is None:
        raise SwError("SolidWorks could not create the profile part.")
    pdoc = SW.cast(pdoc, "IModelDoc2")
    try:
        pdoc.ClearSelection2(True)
        g.select(pdoc, "plane:Front")
        pdoc.SketchManager.InsertSketch(True)
        sm = pdoc.SketchManager
        sm.AddToDB = True
        try:
            for e in entities:
                _add(pdoc, sm, e)
        finally:
            sm.AddToDB = False
        name = last_sketch(pdoc)
        sm.InsertSketch(True)
        pdoc.ClearSelection2(True)
        g.select(pdoc, f"sketch:{name}")
        ok, err, _ = pdoc.Extension.SaveAs3(str(path), 0, C.swSaveAsOptions_Silent | C.swSaveAsOptions_Copy, None, None, 0, 0)
        if not ok or not path.exists():
            raise SwError(f"SolidWorks could not save the profile {path.name} (code {err}).")
    finally:
        sw.CloseDoc(pdoc.GetPathName() or pdoc.GetTitle())
        if active is not None:
            SW.activate(active)
    return path


def _segment_ends(seg: Any) -> tuple[tuple, tuple]:
    """End points of a sketch segment, rounded to 1 µm so shared points compare equal."""
    t = seg.GetType()
    if t == SW.C.swSketchLINE:
        x = SW.cast(seg, "ISketchLine")
        a, b = x.GetStartPoint2(), x.GetEndPoint2()
    elif t == SW.C.swSketchARC:
        x = SW.cast(seg, "ISketchArc")
        a, b = x.GetStartPoint2(), x.GetEndPoint2()
    else:
        pts = SW.cast(seg, "ISketchSpline").GetPoints2() if t == SW.C.swSketchSPLINE else None
        if not pts:
            return (id(seg), 0), (id(seg), 1)
        a, b = pts[0], pts[-1]

    def key(p: Any) -> tuple:
        p = SW.cast(p, "ISketchPoint")
        return round(p.X, 6), round(p.Y, 6), round(p.Z, 6)

    return key(a), key(b)


@tool(WRITES)
def structural_member(
    shape: Annotated[Literal["rect_tube", "square_tube", "round_tube", "round_bar", "flat_bar", "angle", "channel"] | None, Field(description="Standard profile shape, generated from size.")] = None,
    size: Annotated[list[float] | None, Field(description=(
        "Profile dimensions in mm: rect_tube [width, height, wall], square_tube [width, wall], round_tube [diameter, wall], "
        "round_bar [diameter], flat_bar [width, thickness], angle [leg1, leg2, thickness], channel [height, flange, thickness]."))] = None,
    profile: Annotated[str | None, Field(description="Or an existing weldment profile file (.sldlfp).")] = None,
    sketch: Annotated[str | None, Field(description="2D or 3D sketch whose lines are the member centrelines; default is the latest sketch.")] = None,
    corner: Annotated[Literal["miter", "butt", "butt_other"], Field(description="Corner treatment where members meet.")] = "miter",
) -> dict:
    """Weldment structural members (tubes, bars, angles, channels) along every segment of a sketch: ground
    support equipment, test rigs, equipment racks and frames. The part becomes a weldment with one body per
    member; set_material and mass_properties give the frame mass."""
    doc = SW.active("part")
    C = SW.C
    if profile:
        path = app().path(profile, must_exist=True, suffixes=(".sldlfp",))
    elif shape and size:
        path = _profile_file(shape, size)
    else:
        raise SwError("Give shape and size, or a profile file.")
    name = _sketch_ref(doc, sketch).removeprefix("sketch:")
    f = g.feature_by_name(doc, name)
    if f is None or f.GetTypeName2() not in ("ProfileFeature", "3DProfileFeature"):
        raise SwError(f"'{name}' is not a sketch.")
    if doc.SketchManager.ActiveSketch is not None:
        doc.SketchManager.InsertSketch(True)
    segs = [s for s in SW.cast_all(SW.cast(f.GetSpecificFeature2(), "ISketch").GetSketchSegments(), "ISketchSegment") if not s.ConstructionGeometry]
    if not segs:
        raise SwError(f"{name} has no segments to put members on.")
    if any(s.GetType() == C.swSketchARC and SW.cast(s, "ISketchArc").IsCircle() for s in segs):
        raise SwError(f"{name} has a full circle, which SolidWorks does not take as a member's path: draw it as two arcs that meet end to end.")
    # a member group must be a simple chain, so branches and T joints become groups of their own
    chains = shapes.chains([_segment_ends(s) for s in segs])
    import pythoncom
    from win32com.client import VARIANT

    before = {b.Name for b in g.bodies(doc)}
    fm = doc.FeatureManager
    with _all_or_nothing(doc):
        if not any(x.GetTypeName2() == "WeldMemberFeat" or x.GetTypeName2() == "Weldment" for x in g.iter_features(doc)):
            fm.InsertWeldmentFeature()
        groups = []
        for chain in chains:
            grp = SW.cast(fm.CreateStructuralMemberGroup(), "IStructuralMemberGroup")
            grp.Segments = _dispatch_array([segs[i] for i in chain])
            grp.ApplyCornerTreatment = True
            grp.CornerTreatmentType = getattr(C, _CORNERS[corner])
            groups.append(grp._oleobj_)
        feat = fm.InsertStructuralWeldment5(str(path), 1, True, VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, groups), "")
        out = result(doc, feat, "structural member", "The sketch lines must not overlap and the profile must be a closed sketch.")
    out["members"] = len(g.bodies(doc)) - len(before)
    out["profile"] = str(path)
    _describe_new(doc, before, path.stem if profile else _DESCRIBE[shape].format(*[float(v) for v in size]))
    out["cut_list"] = _cut_list(doc)
    return out


# SolidWorks names a cut list item's own properties in its language ('LENGTH' is 'LÄNGE' in German), but links each
# to an expression that starts with a keyword: "LENGTH@@@<item>@<file>", "ANGLE1@@@...", "QUANTITY@@@...".
_LINKED = re.compile(r'^"([^"@]+)@@@')


def _item_props(entries: list[tuple[str, str, str]]) -> dict[str, str]:
    """A cut list item's property values by what they hold (LENGTH, ANGLE1, ANGLE2, QUANTITY, DESCRIPTION, ...), from
    (name, expression, value) of each property: by the keyword of a linked expression, else by the property's name."""
    props: dict[str, str] = {}
    for _name, expr, value in entries:
        if m := _LINKED.match(expr or ""):
            props.setdefault(m.group(1).strip().upper(), value)
    for name, _expr, value in entries:
        props.setdefault(name.strip().upper(), value)
    return props


def _read_props(cpm: Any) -> dict[str, str]:
    entries = []
    for n in cpm.GetNames() or []:
        r = cpm.Get6(n, False)  # (found, expression, evaluated value, resolved, linked)
        entries.append((str(n), str(r[1] or ""), str(r[2] or "")))
    return _item_props(entries)


def _is_member(folder: Any) -> bool:
    """A cut list item of structural members (cut to length), not of plates or other bodies."""
    try:
        return folder.GetCutListType() == SW.C.swWeldmentCutlist
    except Exception:
        return False


def _cut_from_geometry(axis: list[float], lo: list[float], hi: list[float],
                       faces: list[tuple[list[float], list[float], float]]) -> dict[str, float]:
    """Cut length and end-cut angles of a straight member from its body: the extent between its extreme points `lo`
    and `hi` along `axis`, and at each end the angle of the largest flat face there to a square cut. `faces` are the
    flat faces as (normal, bounding box, area), in metres."""
    def along(p: list[float]) -> float:
        return sum(a * b for a, b in zip(p, axis))

    a, b = along(lo), along(hi)
    a, b = min(a, b), max(a, b)
    out = {"length_mm": round((b - a) * 1000, 2)}
    ends: dict[int, tuple[float, float]] = {}  # end (0 at the low end, 1 at the high end) -> (area, angle)
    for normal, box, area in faces:
        c = abs(along(normal))
        if c < 1e-6:
            continue  # a side face: it runs along the member
        corners = [along([box[i], box[j], box[k]]) for i in (0, 3) for j in (1, 4) for k in (2, 5)]
        for end, reaches in ((0, min(corners) <= a + 1e-5), (1, max(corners) >= b - 1e-5)):
            if reaches and area > ends.get(end, (0.0, 0.0))[0]:
                ends[end] = (area, math.degrees(math.acos(min(1.0, c))))
    for end, key in ((0, "angle1_deg"), (1, "angle2_deg")):
        if end in ends:
            out[key] = round(ends[end][1], 2)
    return out


def _axes(body: Any) -> list[list[float]]:
    """Directions a body can run along: of its straight edges, the longest first, then of its round faces."""
    edges, round_ = [], []
    for e in SW.cast_all(body.GetEdges() or [], "IEdge"):
        if SW.cast(e.GetCurve(), "ICurve").IsLine() and e.GetStartVertex() is not None and e.GetEndVertex() is not None:
            p, q = (list(SW.cast(v, "IVertex").GetPoint())[:3] for v in (e.GetStartVertex(), e.GetEndVertex()))
            if (d := math.dist(p, q)) > 0:
                edges.append((d, [(q[i] - p[i]) / d for i in range(3)]))
    for f in SW.cast_all(body.GetFaces() or [], "IFace2"):
        s = SW.cast(f.GetSurface(), "ISurface")
        if s.IsCylinder():
            round_.append(list(s.CylinderParams)[3:6])
    out: list[list[float]] = []
    for u in [u for _, u in sorted(edges, key=lambda e: -e[0])] + round_:
        if not any(abs(sum(x * y for x, y in zip(u, v))) > 0.999999 for v in out):
            out.append(u)
    return out


def _rounding(doc: Any, text: str) -> float:
    """How far (mm) a length in a property's text can be off for being rounded to the document's display precision."""
    if re.search(r"[/'\"]", text):
        return 1.6  # fractions of an inch are usually shown to 1/16 or finer
    decimals = re.search(r"[.,](\d+)", text)
    return to_mm(_in_system_units(doc, SW.C.swLengthUnit, f"0.{'0' * len(decimals.group(1)) if decimals else ''}5") or 0.0)


def _measure_member(body: Any, about: float | None = None, slack: float = 0.0) -> dict[str, float] | None:
    """Cut length and end-cut angles of a straight member, measured from its body, or None. SolidWorks' own LENGTH is text,
    rounded to the document's decimal places: given that as `about`, and how far it can be off as `slack` (mm), the
    direction whose extent is nearest to it is the member's axis, and None is returned when none comes near (a bent
    member). Without it the axis is taken to be the longest straight edge, or the axis of a round member."""
    try:
        axes = _axes(body)
        flat = []
        for f in SW.cast_all(body.GetFaces() or [], "IFace2"):
            if _is_plane(f):
                flat.append((list(f.Normal), list(f.GetBox()), f.GetArea()))
        found = []
        for axis in axes if about is not None else axes[:1]:
            hi, lo = body.GetExtremePoint(*axis), body.GetExtremePoint(*[-v for v in axis])
            if hi[0] and lo[0]:
                found.append(_cut_from_geometry(axis, list(lo[1:4]), list(hi[1:4]), flat))
        if about is not None:
            found = sorted(found, key=lambda m: abs(m["length_mm"] - about))
            found = [m for m in found[:1] if abs(m["length_mm"] - about) <= max(0.5, 0.02 * about, slack)]
        return found[0] if found else None
    except Exception:
        return None


def _in_system_units(doc: Any, unit_type: int, text: str) -> float | None:
    """A property's text ('11 13/16', '1'-6"', '22,5°') as SolidWorks reads it in the document's units: metres or radians."""
    r = SW.cast(doc.GetUserUnit(unit_type), "IUserUnit").ConvertToSystemValue(text or "", 0.0)
    return float(r[1]) if r[0] else None


_DESCRIBE = {
    "rect_tube": "RECTANGULAR TUBE {0:g} X {1:g} X {2:g}", "square_tube": "SQUARE TUBE {0:g} X {0:g} X {1:g}",
    "round_tube": "ROUND TUBE OD {0:g} X {1:g}", "round_bar": "ROUND BAR DIA {0:g}", "flat_bar": "FLAT BAR {0:g} X {1:g}",
    "angle": "ANGLE {0:g} X {1:g} X {2:g}", "channel": "CHANNEL {0:g} X {1:g} X {2:g}",
}


def _cut_list_folders(doc: Any) -> Iterator[tuple[Any, Any]]:
    """(feature, body folder) of every cut list item, brought up to date first. SolidWorks keeps folders whose bodies
    have moved to another item, without showing them; they are left out."""
    doc.ForceRebuild3(False)
    for f in g.iter_features(doc):
        if f.GetTypeName2() == "SolidBodyFolder":
            SW.cast(f.GetSpecificFeature2(), "IBodyFolder").UpdateCutList()
    for f in g.iter_features(doc):
        sub = SW.cast(f.GetFirstSubFeature(), "IFeature")
        while sub is not None:
            if sub.GetTypeName2() == "CutListFolder":
                folder = SW.cast(sub.GetSpecificFeature2(), "IBodyFolder")
                if folder.GetBodyCount():
                    yield sub, folder
            sub = SW.cast(sub.GetNextSubFeature(), "IFeature")


def _describe_new(doc: Any, before: set[str], description: str) -> None:
    """Give the cut list items of the bodies made since `before` (body names) their description, for the cut list table and
    the fabrication BOM. Items that have one keep it, and other bodies without one are not touched."""
    for f, folder in list(_cut_list_folders(doc)):
        cpm = SW.cast(f.CustomPropertyManager, "ICustomPropertyManager")
        if any(b.Name not in before for b in SW.cast_all(folder.GetBodies() or [], "IBody2")) and not _read_props(cpm).get("DESCRIPTION"):
            cpm.Add3("DESCRIPTION", SW.C.swCustomInfoText, description, SW.C.swCustomPropertyReplaceValue)


def _cut_list(doc: Any) -> list[dict]:
    """Weldment cut list items: quantity, and for members the cut length (mm) and end-cut angles (degrees)."""
    C = SW.C
    items = []
    for f, folder in _cut_list_folders(doc):
        props = _read_props(SW.cast(f.CustomPropertyManager, "ICustomPropertyManager"))
        row: dict[str, Any] = {"item": f.Name, "quantity": folder.GetBodyCount()}
        length = _in_system_units(doc, C.swLengthUnit, props.get("LENGTH", ""))
        if length or _is_member(folder):
            bodies = SW.cast_all(folder.GetBodies() or [], "IBody2")
            measured = (_measure_member(bodies[0], to_mm(length), _rounding(doc, props["LENGTH"])) if length else _measure_member(bodies[0])) or {}
            if length:
                row["length_mm"] = measured.get("length_mm") or round(to_mm(length), 2)
                for key, name in (("ANGLE1", "angle1_deg"), ("ANGLE2", "angle2_deg")):
                    if (v := _in_system_units(doc, C.swAngleUnit, props.get(key, ""))) is not None:
                        row[name] = round(to_deg(v), 4)
            else:  # its properties go by names not known here
                row.update(measured)
        if props.get("DESCRIPTION"):
            row["description"] = props["DESCRIPTION"]
        items.append(row)
    return items


@tool(WRITES)  # it rebuilds the model and regroups the cut list
def cut_list() -> dict:
    """Weldment cut list of the active part: one row per group of identical bodies with quantity and, for members (cut
    to length), cut length and end-cut angles, for the fabrication BOM and saw schedule. The totals count members and
    plates (caps, gussets, other bodies) apart."""
    doc = SW.active("part")
    items = _cut_list(doc)
    if not items:
        raise SwError("The part has no weldment cut list; add members with structural_member.")
    members = [i for i in items if "length_mm" in i]
    return {"items": items, "members": sum(i["quantity"] for i in members), "plates": sum(i["quantity"] for i in items if i not in members),
            "total_length_mm": round(sum(i["length_mm"] * i["quantity"] for i in members), 3)}


def _open_ends(doc: Any) -> list[Any]:
    """Tube end faces (planar, with an inner loop, at an end of the body along its longest edge) that no other body
    closes off: not mitred or butted against another member and not already capped. Walls and plates with holes in
    them have inner loops as well, but run along that edge."""
    bodies = g.bodies(doc)
    boxes = [list(b.GetBodyBox()) for b in bodies]
    out = []
    for i, b in enumerate(bodies):
        rings = [f for f in SW.cast_all(b.GetFaces(), "IFace2") if _is_plane(f) and f.GetLoopCount() >= 2]
        axis = next(iter(_axes(b)), None) if rings else None
        if axis is None:
            continue
        lo, hi = _span(b, axis)
        for f in rings:
            box = list(f.GetBox())
            reach = [sum(x * y for x, y in zip((box[p], box[q], box[r]), axis)) for p in (0, 3) for q in (1, 4) for r in (2, 5)]
            if abs(sum(x * y for x, y in zip(f.Normal, axis))) < 1e-3 or (min(reach) > lo + 1e-5 and max(reach) < hi - 1e-5):
                continue
            spots = _ring_points(f, box)
            if not any(j != i and _touches(o, boxes[j], spots) for j, o in enumerate(bodies)):
                out.append(f)
    return out


def _ring_points(face: Any, box: list[float]) -> list[list[float]]:
    """Points on the wall of a tube's end: nearest to its middle, and halfway along the straight edges of the opening."""
    spots = [list(face.GetClosestPointOn(*[(box[k] + box[k + 3]) / 2 for k in range(3)]))[:3]]
    for loop in SW.cast_all(face.GetLoops() or [], "ILoop2"):
        if not loop.IsOuter():
            for e in SW.cast_all(loop.GetEdges() or [], "IEdge"):
                if SW.cast(e.GetCurve(), "ICurve").IsLine():
                    prm = SW.cast(e.GetCurveParams3(), "ICurveParamData")
                    spots.append([(x + y) / 2 for x, y in zip(list(prm.StartPoint)[:3], list(prm.EndPoint)[:3])])
    return spots


def _touches(body: Any, box: list[float], spots: list[list[float]]) -> bool:
    """Whether a body has a face at one of the points."""
    tol = 1e-6
    near = [p for p in spots if all(box[k] - tol <= p[k] <= box[k + 3] + tol for k in range(3))]
    return bool(near) and any(math.dist(list(f.GetClosestPointOn(*p))[:3], p) < tol for f in SW.cast_all(body.GetFaces(), "IFace2") for p in near)


def _new_bodies(doc: Any, before: set[str]) -> list[dict]:
    return [{"name": b.Name, "volume_mm3": round(b.GetMassProperties(1.0)[3] * 1e9, 3)} for b in g.bodies(doc) if b.Name not in before]


# InsertEndCapFeature3's thickness direction: 0 on the end, 1 into it, 2 inset into the tube without shortening it (measured;
# the type library's swEndCapThicknessDirection_e has every value one higher, and is wrong)
_CAP_ON_END, _CAP_INTO_END = 0, 1


@tool(WRITES)
def end_cap(
    faces: Annotated[list[str] | None, Field(description="Tube end faces to cap ('face@x,y,z' on the tube wall). Omit to cap every open tube end of the weldment.")] = None,
    thickness: Annotated[float, Field(gt=0, description="Cap plate thickness, mm.")] = 3.0,
    offset: Annotated[float, Field(ge=0, description="Inset of the cap edge from the tube outline, mm (room for the fillet weld).")] = 0.0,
    inward: Annotated[bool, Field(description="Set the cap into the tube end (the member is shortened by the thickness) instead of on it.")] = False,
    corner_chamfer: Annotated[float, Field(ge=0, description="Chamfer on the cap corners, mm (rectangular tubes).")] = 0.0,
) -> dict:
    """Weldment end caps closing tube ends: keeps water and debris out of ground support equipment and
    frames and gives a clean finish. Each cap is its own body and joins the cut list."""
    doc = SW.active("part")
    if doc.SketchManager.ActiveSketch is not None:
        doc.SketchManager.InsertSketch(True)
    doc.ClearSelection2(True)
    if faces:
        targets = [r.obj for r in g.select(doc, faces, mark=1)]
    else:
        targets = _open_ends(doc)
        if not targets:
            raise SwError("No open tube ends found; give the end faces with faces=[...].")
        sm = SW.cast(doc.SelectionManager, "ISelectionMgr")
        for f in targets:
            data = SW.cast(sm.CreateSelectData(), "ISelectData")
            data.Mark = 1
            if not SW.cast(f, "IEntity").Select4(True, data):
                raise SwError("Could not select a tube end face.")
    before = {b.Name for b in g.bodies(doc)}

    feat = doc.FeatureManager.InsertEndCapFeature3(mm(thickness), True, corner_chamfer > 0, mm(offset), 0.5, mm(corner_chamfer),
                                                   corner_chamfer > 0, 0.0, False, _CAP_INTO_END if inward else _CAP_ON_END)
    out = result(doc, feat, "end cap", "Pick the planar end face of a tube or closed profile, on the wall material.")
    caps = _new_bodies(doc, before)
    if len(caps) != len(targets):
        out["warning"] = f"{len(targets)} end faces were selected but {len(caps)} caps were made."
    out["caps"] = caps
    _describe_new(doc, before, f"END CAP {thickness:g} THK")
    return out


_GUSSET_AT = {"start": 0, "middle": 1, "end": 2}
_GUSSET_SIDE = {"one_side": 0, "centred": 1, "other_side": 2}


@tool(WRITES)
def gusset(
    faces: Annotated[list[str], Field(min_length=2, max_length=2, description="The two planar faces of the corner, one on each member ('face@x,y,z').")],
    size: Annotated[list[float], Field(min_length=2, max_length=2, description="Leg lengths [d1, d2] along the first and second face, mm.")],
    thickness: Annotated[float, Field(gt=0, description="Plate thickness, mm.")] = 5.0,
    shape: Annotated[Literal["triangle", "polygon"], Field(description="Triangle, or polygon with straight ends of end_length along each face before the diagonal.")] = "triangle",
    end_length: Annotated[float, Field(ge=0, description="Polygon gusset: length of the straight ends, mm.")] = 0.0,
    at: Annotated[Literal["start", "middle", "end"], Field(description="Where along the corner the plate sits.")] = "middle",
    side: Annotated[Literal["one_side", "centred", "other_side"], Field(description="Thickness direction from the location.")] = "centred",
) -> dict:
    """Weldment gusset plate stiffening the corner between two members (frames, stands and racks)."""
    doc = SW.active("part")
    if doc.SketchManager.ActiveSketch is not None:
        doc.SketchManager.InsertSketch(True)
    if shape == "polygon" and end_length <= 0:
        raise SwError("A polygon gusset needs end_length above 0.")
    if shape == "triangle" and end_length > 0:
        raise SwError("A triangle gusset has no end_length; use shape='polygon' for straight ends, or leave it out.")
    if end_length >= min(size):
        raise SwError("end_length must be shorter than both legs.")

    doc.ClearSelection2(True)
    picked = [r.obj for r in g.select(doc, faces)]
    before = {b.Name for b in g.bodies(doc)}
    # the polygon's diagonal is set by its angle, which SolidWorks does not derive from the legs
    angle = math.atan2(size[0] - end_length, size[1] - end_length) if shape == "polygon" else 0.0
    feat = doc.FeatureManager.InsertGussetFeature2(
        mm(thickness), _GUSSET_SIDE[side], _GUSSET_AT[at], shape == "polygon", mm(size[0]), mm(size[1]), mm(end_length), angle, 0.0,
        False, 0.0, 0, False, False, False, _dispatch_array(picked))
    out = result(doc, feat, "gusset", "The two faces must be planar faces of different members that meet at a corner, and the legs must fit on them.")
    out["plates"] = _new_bodies(doc, before)
    _describe_new(doc, before, f"GUSSET {thickness:g} THK")
    return out


_TRIM_CORNER = {"miter": 1, "butt": 2, "butt_other": 3}  # weldment trim/extend corner types (measured)


def _flat_ends(body: Any, along: list[float] | None = None) -> list[tuple[Any, list[float], list[float], list[float]]]:
    """Planar faces of a body as (face, normal, middle, box), or only those square to `along`. The middle is that of the
    face's box, brought into its plane: at the end of a tube it lies in the opening, on the member's axis."""
    out = []
    for f in SW.cast_all(body.GetFaces(), "IFace2"):
        if _is_plane(f) and (along is None or abs(sum(x * y for x, y in zip(f.Normal, along))) > 0.9999):
            n, box = list(f.Normal), list(f.GetBox())
            c = [(box[i] + box[i + 3]) / 2 for i in range(3)]
            off = sum((c[i] - p) * n[i] for i, p in enumerate(list(f.GetClosestPointOn(*c))[:3]))
            out.append((f, n, [c[i] - off * n[i] for i in range(3)], box))
    return out


def _facing_wall(end: tuple, walls: list[tuple]) -> float | None:
    """Distance from a member's end (positive outwards) to the wall that faces it across the member's middle, or None."""
    _, n, c, _ = end
    best = None
    for _, bn, bp, bb in walls:
        if sum(x * y for x, y in zip(n, bn)) > -0.9999:
            continue
        if not all(bb[i] - 1e-6 <= c[i] <= bb[i + 3] + 1e-6 for i in range(3) if abs(n[i]) < 0.5):
            continue
        d = sum((bp[i] - c[i]) * n[i] for i in range(3))
        # the boundary's outer face is the first one met coming from the member's far end (smallest d),
        # not the inner wall of a tube behind it
        if best is None or d < best:
            best = d
    return best


def _end_trim(doc: Any, members: list[str], to: list[str]) -> dict:
    """T-joint end trim. SolidWorks' end trim does nothing through the API, so each member's end face nearest the
    boundary is moved (direct editing) onto the boundary face that faces it; the cut list follows the body."""
    if len(to) != 1:
        raise SwError("An end trim needs one boundary member in to=[...].")
    boundary = g.resolve(doc, to[0] if to[0].startswith("body:") else f"body:{to[0]}").obj
    bbox = list(boundary.GetBodyBox())
    centre = [(bbox[i] + bbox[i + 3]) / 2 for i in range(3)]
    walls = _flat_ends(boundary)
    plan = []  # every member is looked at before the first is moved
    for name in dict.fromkeys(ref.removeprefix("body:") for ref in members):
        body = g.resolve(doc, f"body:{name}").obj
        if name == boundary.Name:
            raise SwError(f"{name} is the boundary itself.")
        axis = next(iter(_axes(body)), None)
        ends = sorted(_flat_ends(body, axis) if axis else [], key=lambda e: math.dist(e[2], centre))
        hit = next(((e, d) for e in ends if (d := _facing_wall(e, walls)) is not None), None)
        if hit is None:
            raise SwError(f"No face of {to[0]} lies square across the end of {name}; end trims need the member to meet a flat face.")
        if abs(hit[1]) > 1e-7:
            plan.append((name, hit[0][1], hit[0][2], hit[1]))
    C = SW.C
    moved = []
    with _all_or_nothing(doc):
        for name, n, c, d in plan:
            # look the face up again, objects go stale with each move; and move this face object itself: a point on a tube
            # end resolves to a neighbouring wall too easily
            face = min(_flat_ends(g.resolve(doc, f"body:{name}").obj, n), key=lambda e: math.dist(e[2], c))[0]
            doc.ClearSelection2(True)
            g.Ref(face, "face", f"end of {name}").select(doc, mark=1)
            feat = doc.FeatureManager.InsertMoveFace3(C.swMoveFaceTypeOffset, d < 0, 0.0, abs(d), None, None, C.swEndCondBlind, 0.0)
            doc.ClearSelection2(True)
            if feat is None:
                raise SwError(f"SolidWorks could not move the end of {name}. No member was moved.")
            SW.rebuild(doc)
            moved.append({"member": name, "moved_mm": round(d * 1000, 4)})
    out: dict[str, Any] = {"members": moved, "cut_list": _cut_list(doc)}
    if not moved:
        out["note"] = "The members already end on the boundary."
    return out


@tool(WRITES)
def trim_members(
    members: Annotated[list[str], Field(min_length=1, description="Members to trim or extend ('body:Name' from list_bodies).")],
    to: Annotated[list[str], Field(min_length=1, description="Members they meet at the corner ('body:Name').")],
    corner: Annotated[Literal["miter", "butt", "butt_other", "end"], Field(description=(
        "miter: both cut at the bisecting angle; butt: `members` end on the face of `to`, which runs to their far side; "
        "butt_other: the reverse; end: a T-joint, `members` are trimmed or extended to the face of `to`, which is left as it is."))] = "butt",
) -> dict:
    """Trim or extend weldment members to meet at a corner or a T-joint (members drawn short or overshooting, or
    from separate sketches). Reports the cut list afterwards."""
    doc = SW.active("part")
    if corner == "end":
        return _end_trim(doc, members, to)
    picked = []
    for r in members + to:
        ref = g.resolve(doc, r if r.startswith("body:") else f"body:{r}")
        if ref.kind != "body":
            raise SwError(f"{r} is not a body.")
        picked.append(ref.obj)
    before = {b.Name: round(b.GetMassProperties(1.0)[3] * 1e9, 3) for b in g.bodies(doc)}
    doc.ClearSelection2(True)
    # without the weld gap option SolidWorks uses the gap last entered in its own dialog
    f = doc.FeatureManager.InsertWeldmentTrimFeature2(_TRIM_CORNER[corner], SW.C.swWeldmentTrimExtendOption_WeldGap, 0.0,
                                                     _dispatch_array(picked[:len(members)]), _dispatch_array(picked[len(members):]))
    out = result(doc, f, "trim/extend", "The members must meet at a corner, as two ends that touch or would touch if extended.")
    after = {b.Name: round(b.GetMassProperties(1.0)[3] * 1e9, 3) for b in g.bodies(doc)}
    if sorted(after.values()) == sorted(before.values()):
        doc.ClearSelection2(True)
        SW.cast(f, "IFeature").Select2(False, 0)
        doc.Extension.DeleteSelection2(SW.C.swDelete_Absorbed)
        raise SwError("The trim/extend changed nothing; the members must meet at a corner (end to end, not a T-joint).")
    out["bodies"] = [{"name": n, "volume_mm3": v} for n, v in after.items()]
    out["cut_list"] = _cut_list(doc)
    return out


_BEAM_NOTE = {
    "flat_bar": "A flat bar bent about its strong axis can buckle sideways, which is not checked: support it sideways along its length.",
    "angle": "A load that does not pass through the shear centre (the corner of the legs, shear_centre_mm) also twists the angle, and an unsupported "
             "angle can buckle sideways; neither is checked.",
    "channel": "A load in y that does not pass through the shear centre (behind the web, shear_centre_mm) also twists the channel, and an unsupported "
               "channel can buckle sideways; neither is checked.",
}


@tool(READ_ONLY)
def member_check(
    shape: Annotated[Literal["rect_tube", "square_tube", "round_tube", "round_bar", "flat_bar", "angle", "channel"], Field(description="Profile shape, as in structural_member.")],
    size: Annotated[list[float], Field(description="Profile dimensions in mm, as in structural_member.")],
    length: Annotated[float, Field(gt=0, description="Span or cantilever length in mm (cut_list gives member lengths).")],
    e_modulus: Annotated[float, Field(gt=0, description="Young's modulus in MPa (e.g. 71000 for 7075-T6).")],
    yield_strength: Annotated[float, Field(gt=0, description="Tensile yield allowable Fty in MPa, from your design allowables.")],
    ultimate_strength: Annotated[float | None, Field(gt=0, description="Tensile ultimate allowable Ftu in MPa, for the ultimate margin.")] = None,
    support: Annotated[Literal["cantilever", "simply_supported", "fixed_fixed"], Field(description="End conditions; also set the buckling length (K = 2, 1, 0.5).")] = "simply_supported",
    load_type: Annotated[Literal["point", "distributed"], Field(description="Point load at the tip (cantilever) or mid-span, or a uniform load.")] = "point",
    load: Annotated[float, Field(description="Transverse limit load in N (total for a distributed load), acting through the shear centre.")] = 0.0,
    direction: Annotated[Literal["x", "y"], Field(description=(
        "Load direction in the profile's sketch axes: rect tube width and channel flanges along x; angle legs along +x and +y."))] = "y",
    axial: Annotated[float, Field(description="Axial limit load in N, positive in tension, negative in compression.")] = 0.0,
    yield_factor: Annotated[float, Field(gt=0, description="Factor on limit load for the yield margin.")] = 1.0,
    ultimate_factor: Annotated[float, Field(gt=0, description="Factor of safety on limit load for the ultimate and buckling margins.")] = 1.5,
    max_deflection: Annotated[float | None, Field(gt=0, description="Allowed deflection in mm, to check against.")] = None,
) -> dict:
    """Hand-calculation strength check of a structural member (no Simulation licence needed): section
    properties of the profile, bending, axial and average shear stresses, deflection, buckling and margins of
    safety MS = allowable / (factor x stress) - 1. The column load is the lowest of flexural (Euler, or Johnson
    for short columns), torsional-flexural (angles, channels, flat bars) and wall buckling; thin walls are also
    checked for the compression from bending. Bending of angles is unsymmetric (about both principal axes).
    Stresses are elastic and sharp-cornered; axial and bending are superposed without beam-column amplification,
    so keep compression well below the buckling load. Not covered: twist from loads off the shear centre, sideways
    (lateral-torsional) buckling of deep beams without side support, and joints."""
    names = SHAPES[shape]
    if len(size) != len(names) or min(size) <= 0:
        raise SwError(f"A {shape} profile needs size = [{', '.join(names)}] in mm, all above 0.")
    sec = shapes.section_properties(shape, [float(v) for v in size])
    r = shapes.member_check(sec, length, support, load_type, load, direction, axial, e_modulus, yield_strength,
                            ultimate_strength, yield_factor, ultimate_factor)

    def rnd(v: float, n: int = 4) -> float:
        return float(f"{v:.{n}g}") if math.isfinite(v) else v

    out: dict[str, Any] = {
        "section": {"area_mm2": rnd(sec["area"]), "centroid_mm": [round(c, 3) for c in sec["centroid"]],
                    "ixx_mm4": rnd(sec["ixx"]), "iyy_mm4": rnd(sec["iyy"]), "ixy_mm4": rnd(sec["ixy"]) if abs(sec["ixy"]) > 1e-6 * sec["imax"] else 0.0,
                    "imax_mm4": rnd(sec["imax"]), "imin_mm4": rnd(sec["imin"]),
                    "principal_angle_deg": round(sec["principal_angle"], 2), "r_min_mm": rnd(sec["r_min"])},
        "bending_moment_Nmm": rnd(r["bending_moment"]), "bending_stress_MPa": rnd(r["bending_stress"]),
        "axial_stress_MPa": rnd(r["axial_stress"]), "max_stress_MPa": rnd(r["max_stress"]),
        "average_shear_stress_MPa": rnd(r["average_shear_stress"]), "deflection_mm": rnd(r["deflection"]),
        "ms_yield": round(r["ms_yield"], 3) if math.isfinite(r["ms_yield"]) else None,
    }
    if "ms_ultimate" in r:
        out["ms_ultimate"] = round(r["ms_ultimate"], 3) if math.isfinite(r["ms_ultimate"]) else None
    if "torsion" in sec:
        out["section"]["shear_centre_mm"] = [round(c, 3) for c in sec["torsion"][0]]
    if "ms_wall" in r:
        out["wall_buckling"] = {"part": r["wall"], "width_over_thickness": rnd(r["wall_ratio"]), "critical_stress_MPa": rnd(r["wall_stress"]),
                                "ms": round(r["ms_wall"], 3)}
    if "ms_buckling" in r:
        out["buckling"] = {"mode": r["buckling_mode"], "slenderness": rnd(r["slenderness"]),
                           "critical_load_N": rnd(r["critical_load"]), "ms": round(r["ms_buckling"], 3)}
    if max_deflection is not None:
        out["deflection_ok"] = r["deflection"] <= max_deflection
    margins = [m for m in (out["ms_yield"], out.get("ms_ultimate"), out.get("buckling", {}).get("ms"), out.get("wall_buckling", {}).get("ms"))
               if m is not None]
    out["ok"] = all(m >= 0 for m in margins) and out.get("deflection_ok", True)
    if load == 0 and axial == 0:
        out["warning"] = "No load given; only the section properties are meaningful."
    elif load and "torsion" in sec:
        out["note"] = _BEAM_NOTE[shape]
    return out
