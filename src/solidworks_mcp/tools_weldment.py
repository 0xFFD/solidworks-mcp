"""Weldments: structural members from standard profiles along sketch lines.

SolidWorks profiles are library feature parts (.sldlfp) holding one sketch. The standard libraries are an
optional download, so profiles are generated here from their dimensions and kept in the workspace.
"""

from __future__ import annotations

import contextlib
import math
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple

from pydantic import Field

from . import geometry as g
from . import shapes, tables
from .com import SW, mm, rad, to_deg, to_mm
from .errors import SwError
from .registry import READ_ONLY, WRITES, app, tool
from .tools_doc import TEMPLATE_PREFS, checked_marking, write_property
from .tools_features import _along, _discard, _dispatch_array, _last_feature, _new_plane, _sketch_ref, result
from .tools_inspect import _mass_of
from .tools_sheetmetal import (
    _all_or_nothing,
    _blank_size,
    _body_faults,
    _cross,
    _dot,
    _in_plane,
    _is_plane,
    _span,
    _sub_features,
    _unit,
)
from .tools_sketch import SketchFrame, _add, last_sketch

SHAPES = {
    "rect_tube": ("width", "height", "wall"),
    "square_tube": ("width", "wall"),
    "round_tube": ("diameter", "wall"),
    "round_bar": ("diameter",),
    "flat_bar": ("width", "thickness"),
    "angle": ("leg1", "leg2", "thickness"),
    "channel": ("height", "flange", "thickness"),
}
_GENERATOR = "3"  # bump when generated profiles change, so cached ones are rebuilt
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


def _shifted(e: dict, at: list[float]) -> dict:
    """A profile entity moved so that the point `at` of the profile comes to the origin."""
    move = lambda p: [p[0] - at[0], p[1] - at[1]]  # noqa: E731
    return e | ({"points": [move(p) for p in e["points"]]} if "points" in e else {"center": move(e["center"])})


def _profile_file(shape: str, size: list[float], at: list[float] | None = None) -> Path:
    """Library feature part for a profile, generated once and kept in <workspace>/profiles/generated (profiles itself is
    the user's: files there are neither replaced nor taken for generated ones). `at` is the point of the profile that
    follows the sketch line instead of its origin."""
    names = SHAPES.get(shape)
    if names is None:
        raise SwError(f"Unknown profile shape '{shape}'. Use one of {', '.join(SHAPES)}.")
    if len(size) != len(names) or min(size) <= 0:
        raise SwError(f"A {shape} profile needs size = [{', '.join(names)}] in mm, all above 0.")
    folder = app().settings.workspace / "profiles" / "generated"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = folder / ".generator"
    if not stamp.exists() or stamp.read_text().strip() != _GENERATOR:
        # profiles from an older generator may be wrong (rectangular tubes before 2: inner wall distorted; before 3: some
        # rectangles came out square)
        for old in folder.glob("*.sldlfp"):
            old.unlink(missing_ok=True)
        stamp.write_text(_GENERATOR)
    path = folder / f"{shape}_{'x'.join(f'{v:g}' for v in size)}{'_at_{:g}_{:g}'.format(*at) if at and any(at) else ''}.sldlfp"
    if path.exists():
        return path
    entities = [_shifted(e, at or [0.0, 0.0]) for e in _profile_entities(shape, [float(v) for v in size])]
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


_MIRROR = {"horizontal": "swMirrorProfileOrAlignmentAxis_Horizontal", "vertical": "swMirrorProfileOrAlignmentAxis_Vertical"}
_Frame = tuple[list[float], list[float]]  # the profile's x and y in the model


def _turned(v: list[float], a: list[float], b: list[float]) -> list[float]:
    """A vector turned with the shortest turn that brings the unit vector a onto b."""
    c = 1 + _dot(a, b)
    if c < 1e-9:  # straight back: half a turn about the x axis
        return [v[0], -v[1], -v[2]]
    s = [x + y for x, y in zip(a, b)]
    k, m = _dot(s, v) / c, 2 * _dot(a, v)
    return [x - k * y + m * z for x, y, z in zip(v, s, b)]


def _spun(v: list[float], about: list[float], degrees: float) -> list[float]:
    """A vector turned right-handed about a unit vector."""
    c, s, side = math.cos(math.radians(degrees)), math.sin(math.radians(degrees)), _cross(about, v)
    k = _dot(about, v) * (1 - c)
    return [x * c + y * s + z * k for x, y, z in zip(v, side, about)]


def _profile_frame(along: list[float], normal: list[float] | None, mirror: str, angle: float) -> _Frame:
    """The profile's x and y on a member along a unit vector, as SolidWorks places it (measured): in a 2D sketch y is the
    sketch's normal, in a 3D sketch the profile is turned the short way from the model's x-y plane. Then it is mirrored,
    then turned."""
    if normal:
        x, y = _cross(normal, along), list(normal)
    else:
        x, y = (_turned(v, [0.0, 0.0, 1.0], along) for v in ([1.0, 0.0, 0.0], [0.0, 1.0, 0.0]))
    x, y = [-c for c in x] if mirror == "vertical" else x, [-c for c in y] if mirror == "horizontal" else y
    return _spun(x, along, angle), _spun(y, along, angle)


def _line_ends(seg: Any) -> _Frame | None:
    """Start and end (m) of a sketch line in the model, None for a curve."""
    if seg.GetType() != SW.C.swSketchLINE:
        return None
    line, frame = SW.cast(seg, "ISketchLine"), SketchFrame(SW.cast(seg.GetSketch(), "ISketch"))
    a, b = (frame.to_model([p.X, p.Y, p.Z]) for p in (SW.cast(line.GetStartPoint2(), "ISketchPoint"), SW.cast(line.GetEndPoint2(), "ISketchPoint")))
    return a, b


def _round_corner(was: tuple[_Frame, _Frame], line: _Frame) -> _Frame:
    """The profile's x and y on a line that goes on from the one before, `was` (its ends, x and y there): it takes the
    corner by the shortest turn, whichever way the lines were drawn."""
    (a, b), frame = was
    p, q = line
    into = min((math.dist(b, p), a, b, p, q), (math.dist(b, q), a, b, q, p), (math.dist(a, p), b, a, p, q), (math.dist(a, q), b, a, q, p))[1:]
    d0, d1 = (_unit([y - x for x, y in zip(u, v)]) for u, v in (into[:2], into[2:]))
    return _turned(frame[0], d0, d1), _turned(frame[1], d0, d1)


def _facing(doc: Any, feat: Any, groups: list[list[Any]], normal: list[float] | None, mirror: str,
            angles: list[float]) -> tuple[list[tuple[list[float], _Frame] | None], list[tuple[str, _Frame | None]]]:
    """How the profile lies on the members of a structural member feature. Returns for each group the direction of its first
    line and the profile's x and y there, and for each straight member (body name, x and y): what SolidWorks' way of placing
    a profile gives, checked against how far the body reaches to each side; None where the body does not agree."""
    feat = SW.cast(feat, "IFeature")
    data = SW.cast(feat.GetDefinition(), "IStructuralMemberFeatureData")
    bodies = {tuple(SW.cast(seg, "ISketchSegment").GetID()): b for b in g.bodies(doc) if (seg := data.GetPathSegmentAt(b)) is not None}
    size: list[float] | None = None  # the profile's own reach to either side in x and y, from the very first member
    first: list[tuple[list[float], _Frame] | None] = []
    rows: list[tuple[str, _Frame | None]] = []
    for segs, angle in zip(groups, angles):
        was = start = None
        for seg in segs:
            line, body = _line_ends(seg), bodies.get(tuple(seg.GetID()))
            if line is None or body is None:
                was = None
                continue
            along = _unit([y - x for x, y in zip(*line)])
            options = [(along, _round_corner(was, line))] if was else [(d, _profile_frame(d, normal, mirror, angle)) for d in (along, [-c for c in along])]
            if size is None and seg is groups[0][0]:  # here SolidWorks put the profile's sketch
                sketch = next(f for f in _sub_features(feat) if f.GetTypeName2() == "ProfileFeature")
                placed = SketchFrame(SW.cast(sketch.GetSpecificFeature2(), "ISketch"))
                at = placed.to_model([0.0, 0.0, 0.0])
                x, y = ([b - a for a, b in zip(at, placed.to_model(e))] for e in ([1.0, 0.0, 0.0], [0.0, 1.0, 0.0]))
                options = [(_cross(x, y) if mirror == "none" else _cross(y, x), (x, y))]
                size = _reach(body, line[0], (x, y))
            hit = next((o for o in options if size and all(abs(p - q) < 1e-5 for p, q in zip(_reach(body, line[0], o[1]), size))), None)
            start = start or hit
            was = (line, hit[1]) if hit else None
            rows.append((body.Name, hit[1] if hit else None))
        first.append(start)
    return first, rows


def _reach(body: Any, at: list[float], frame: _Frame) -> list[float]:
    """How far (m) a member reaches to either side of a point of its line, along the profile's x and y."""
    return [v - _dot(at, u) for u in frame for v in _span(body, u)]


def _angles_towards(first: list[tuple[list[float], _Frame] | None], target: list[float], angle: float) -> list[float]:
    """The angle for each group that turns the profile's x, now at `angle`, towards a direction and on from there by `angle`."""
    out = []
    for start in first:
        if start is None:
            raise SwError("Could not tell how the profile lies on these members, so align_to cannot turn it; use angle and look at the result.")
        along, (x, _) = start
        across = [c - _dot(target, along) * d for c, d in zip(target, along)]
        if math.hypot(*across) < 0.05 * math.hypot(*target):
            raise SwError(f"align_to {target} runs along a member, so the profile cannot turn to it. Give a direction across the members, or "
                          "put those that need another one into a sketch of their own.")
        out.append(angle + angle + math.degrees(math.atan2(_dot(across, _cross(along, x)), _dot(across, x))))
    return out


def _turn_groups(doc: Any, feat: Any, angles: list[float]) -> None:
    import pythoncom
    from win32com.client import VARIANT

    feat = SW.cast(feat, "IFeature")
    data = SW.cast(feat.GetDefinition(), "IStructuralMemberFeatureData")
    data.AccessSelections(doc, None)  # rolls the part back; ModifyDefinition or ReleaseSelectionAccess rolls it forward
    done = False
    try:
        groups = SW.cast_all(data.Groups, "IStructuralMemberGroup")
        for grp, a in zip(groups, angles, strict=True):
            grp.Angle = rad(a)
        data.Groups = VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, [grp._oleobj_ for grp in groups])
        done = feat.ModifyDefinition(data, doc, None)
    finally:
        if not done:
            data.ReleaseSelectionAccess()
    if not done:
        raise SwError("SolidWorks could not turn the profile.")
    SW.rebuild(doc)


def _axes_rows(rows: list[tuple[str, _Frame | None]]) -> list[dict]:
    """Members by the way their profile faces, for the caller."""
    out: list[dict] = []
    for name, frame in rows:
        where = {k: [round(c, 4) + 0.0 for c in v] for k, v in zip("xy", frame)} if frame else {"unknown": True}
        same = next((r for r in out if {k: v for k, v in r.items() if k != "members"} == where), None)
        if same is None:
            out.append(same := where | {"members": []})
        same["members"].append(name)
    return out


@tool(WRITES)
def structural_member(
    shape: Annotated[Literal["rect_tube", "square_tube", "round_tube", "round_bar", "flat_bar", "angle", "channel"] | None, Field(description="Standard profile shape, generated from size.")] = None,
    size: Annotated[list[float] | None, Field(description=(
        "Profile dimensions in mm: rect_tube [width, height, wall], square_tube [width, wall], round_tube [diameter, wall], "
        "round_bar [diameter], flat_bar [width, thickness], angle [leg1, leg2, thickness], channel [height, flange, thickness]."))] = None,
    profile: Annotated[str | None, Field(description="Or an existing weldment profile file (.sldlfp).")] = None,
    sketch: Annotated[str | None, Field(description="2D or 3D sketch whose lines are the member centrelines; default is the latest sketch.")] = None,
    corner: Annotated[Literal["miter", "butt", "butt_other"], Field(description="Corner treatment where members meet.")] = "miter",
    align_to: Annotated[list[float] | None, Field(min_length=3, max_length=3, description=(
        "Model direction [x, y, z] the profile's x axis turns to, as far as the member allows: the width of rect_tube and flat_bar, leg1 of an angle, "
        "the way a channel opens. Default is SolidWorks' choice (across the line, in the sketch plane)."))] = None,
    mirror: Annotated[Literal["none", "horizontal", "vertical"], Field(description="Mirror the profile about its x axis (horizontal: y changes sides) or its y axis (vertical: x changes sides).")] = "none",
    angle: Annotated[float, Field(description="Turn the profile about the member, degrees, right-handed along the line from its start (90 puts a tube on edge); on top of align_to.")] = 0.0,
    locate: Annotated[list[float] | None, Field(min_length=2, max_length=2, description=(
        "Point [x, y] of the profile, in its own mm, that follows the sketch line; default [0, 0]: the centre of tubes and bars, the corner of an angle, "
        "the middle of a channel's back. E.g. [0, 20] runs the line along the +y side of a tube 40 high. With shape and size."))] = None,
    gap: Annotated[float, Field(ge=0, description="Gap for the weld between members that meet, mm.")] = 0.0,
    profile_config: Annotated[str | None, Field(description="Size to use from a profile file with several: the name of its configuration. Name it: without it SolidWorks takes the size it used last from this file, at first the one the file was saved with. The result says which.")] = None,
) -> dict:
    """Weldment structural members (tubes, bars, angles, channels) along every segment of a sketch: ground
    support equipment, test rigs, equipment racks and frames. The part becomes a weldment with one body per
    member; set_material and mass_properties give the frame mass. Returns the way each member faces (profile_axes: the
    profile's x and y in the model, which are the x and y of member_check); members that must face different ways go
    into sketches of their own."""
    doc = SW.active("part")
    C = SW.C
    if align_to is not None and not math.hypot(*align_to):
        raise SwError("align_to needs a direction, e.g. [0, 0, 1].")
    if profile_config and not profile:
        raise SwError("profile_config picks a size of a profile file; give profile=.")
    taken = profile_config or ""
    if profile:
        if locate:
            raise SwError("locate works with shape and size: in a profile file the sketch's origin follows the line.")
        path = app().path(profile, must_exist=True, suffixes=(".sldlfp",))
        sizes = [str(n) for n in SW.app.GetConfigurationNames(str(path)) or []]
        if len(sizes) > 1 and not profile_config:  # it keeps the file in memory, where each member of another size switches it (measured)
            taken = str(SW.app.GetActiveConfigurationName(str(path)) or "")
        if profile_config and profile_config not in sizes:
            raise SwError(f"{path.name} has no configuration '{profile_config}'. It has: {', '.join(sizes)}.")
    elif shape and size:
        path = _profile_file(shape, size, locate)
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
            grp.GapWithinGroup = grp.GapForOtherGroups = mm(gap)
            grp.Angle = rad(angle)
            if mirror != "none":
                grp.MirrorProfile = True
                grp.MirrorProfileAxis = getattr(C, _MIRROR[mirror])
            groups.append(grp._oleobj_)
        make = lambda config: fm.InsertStructuralWeldment5(str(path), 1, True, VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, groups), config)
        feat = make(profile_config or taken)  # the feature keeps a size it is given, for when a cut takes the member out of its cut list item
        if feat is None and taken and not profile_config:  # it refuses some, such as 'Default', and takes the same one when none is given
            feat = make("")
        out = result(doc, feat, "structural member", "The sketch lines must not overlap and the profile must be a closed sketch." + (
            f" SolidWorks may not offer '{profile_config}' as a size (it refuses a configuration that is called 'Default'): give the configuration "
            "another name in the profile file." if profile_config else ""))
        paths = [[segs[i] for i in chain] for chain in chains]
        frame = None if f.GetTypeName2() == "3DProfileFeature" else SketchFrame(SW.cast(f.GetSpecificFeature2(), "ISketch"))
        normal = frame and [b - a for a, b in zip(frame.to_model([0.0, 0.0, 0.0]), frame.to_model([0.0, 0.0, 1.0]))]
        first, facing = _facing(doc, feat, paths, normal, mirror, [angle] * len(paths))
        if align_to is not None:
            angles = _angles_towards(first, align_to, angle)
            if any(abs(math.remainder(a - angle, 360)) > 1e-6 for a in angles):
                _turn_groups(doc, feat, angles)
                out = result(doc, feat, "structural member")
                first, facing = _facing(doc, feat, paths, normal, mirror, angles)
                if any(abs(math.remainder(a - angle, 360)) > 1e-3 for a in _angles_towards(first, align_to, angle)):  # x is now `angle` past it
                    raise SwError("SolidWorks did not turn the profile as asked; use angle instead.")
    out["members"] = len(g.bodies(doc)) - len(before)
    out["profile"] = str(path)
    out["profile_axes"] = _axes_rows(facing)
    if taken:
        out["profile_config"] = taken
        if not profile_config:
            out["note"] = f"{path.name} has several sizes ({', '.join(sizes)}) and none was named, so SolidWorks took '{taken}'. Give profile_config for another one."
    _describe_new(doc, before, _profile_description(str(path), taken))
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


def _member_axis(body: Any, length: float | None = None, slack: float = 0.0) -> list[float] | None:
    """The direction a body runs along. A structural member can be shorter than it is wide, so it is the one in which the
    member is as long as the cut list says (`length`, and how far that can be off as `slack`, mm); where that does not tell,
    the line it was drawn on. Any other body runs along its longest straight edge, or the axis of a round face."""
    axes = _axes(body)
    if length is not None and axes:
        off = [abs(to_mm(hi - lo) - length) for lo, hi in (_span(body, a) for a in axes)]
        if min(off) <= _length_tolerance(length, slack):
            axes = [a for a, d in zip(axes, off) if d <= max(min(off), slack) + 1e-3]
    if len(axes) > 1:
        for maker in _makers(body):
            if maker.GetTypeName2() == "WeldMemberFeat":
                seg = SW.cast(maker.GetDefinition(), "IStructuralMemberFeatureData").GetPathSegmentAt(body)
                if seg is not None and (line := _line_ends(SW.cast(seg, "ISketchSegment"))) is not None:
                    along = _unit([y - x for x, y in zip(*line)])
                    return next((a for a in axes if abs(_dot(a, along)) > 0.9999), axes[0])
    return next(iter(axes), None)


def _length_tolerance(length: float, slack: float) -> float:
    """How far (mm) a member's body can be from the length the cut list gives and still be the member as listed."""
    return max(0.5, 0.02 * length, slack)


def _member_lengths(doc: Any) -> dict[str, tuple[float, float]]:
    """(cut length, how far its text can be off) in mm of every member, by the name of its body."""
    out = {}
    for f, folder in _cut_list_folders(doc):
        text = _read_props(SW.cast(f.CustomPropertyManager, "ICustomPropertyManager")).get("LENGTH", "")
        if length := _in_system_units(doc, SW.C.swLengthUnit, text):
            out |= {b.Name: (to_mm(length), _rounding(doc, text)) for b in SW.cast_all(folder.GetBodies() or [], "IBody2")}
    return out


def _rounding(doc: Any, text: str) -> float:
    """How far (mm) a length in a property's text can be off for being rounded to the document's display precision."""
    if re.search(r"[/'\"]", text):
        return 1.6  # fractions of an inch are usually shown to 1/16 or finer
    decimals = re.search(r"[.,](\d+)", text)
    return to_mm(_in_system_units(doc, SW.C.swLengthUnit, f"0.{'0' * len(decimals.group(1)) if decimals else ''}5") or 0.0)


def _measure_member(body: Any, about: float | None = None, slack: float = 0.0) -> dict[str, float] | None:
    """Cut length and end-cut angles of a straight member, measured from its body along its axis (see _member_axis), or None.
    SolidWorks' own LENGTH is text, rounded to the document's decimal places: given that as `about`, and how far it can be
    off as `slack` (mm), None is returned when the body is not that long in any direction (a bent member)."""
    try:
        axis = _member_axis(body, about, slack)
        flat = [(list(f.Normal), list(f.GetBox()), f.GetArea()) for f in SW.cast_all(body.GetFaces() or [], "IFace2") if _is_plane(f)]
        hi, lo = body.GetExtremePoint(*axis), body.GetExtremePoint(*[-v for v in axis])
        if not (hi[0] and lo[0]):
            return None
        out = _cut_from_geometry(axis, list(lo[1:4]), list(hi[1:4]), flat)
        return out if about is None or abs(out["length_mm"] - about) <= _length_tolerance(about, slack) else None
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
            write_property(cpm, "DESCRIPTION", description)


def _makers(body: Any) -> list[Any]:
    """The weldment features a body comes from: its structural member, end cap or gusset. A cut or a trim keeps them."""
    return [f for f in SW.cast_all(body.GetFeatures() or [], "IFeature") if f.GetTypeName2() in ("WeldMemberFeat", "EndCap", "Gusset")]


def _profile_description(path: str, config: str = "") -> str:
    """The description of a member by its profile file: of a generated one its shape and size, else the file's name with the
    configuration that gives the size."""
    p = Path(path)
    for shape, names in SHAPES.items():
        size = p.stem.removeprefix(f"{shape}_").partition("_at_")[0].split("x")
        if p.parent.name == "generated" and p.stem.startswith(f"{shape}_") and len(size) == len(names):
            try:
                return _DESCRIBE[shape].format(*[float(v) for v in size])
            except ValueError:
                break
    return f"{p.stem} {config}".strip()


def described_items(doc: Any) -> list[tuple[Any, Any]]:
    """(feature, body folder) of the cut list items, up to date, after describing those that have no description from where
    their bodies come from. SolidWorks puts a member, cap or gusset that is cut or trimmed into an item of its own, which has
    none and would be blank in the cut list of a drawing."""
    known: dict[str, str] = {}
    blank = []
    items = list(_cut_list_folders(doc))
    for f, folder in items:
        cpm = SW.cast(f.CustomPropertyManager, "ICustomPropertyManager")
        makers = _makers(SW.cast_all(folder.GetBodies(), "IBody2")[0])
        if text := _read_props(cpm).get("DESCRIPTION"):
            known.update({m.Name: text for m in makers if m.Name not in known})
        else:
            blank.append((cpm, makers))
    for cpm, makers in blank:
        text = next((known[m.Name] for m in makers if m.Name in known), None)
        if text is None and (member := next((m for m in makers if m.GetTypeName2() == "WeldMemberFeat"), None)) is not None:
            data = SW.cast(member.GetDefinition(), "IStructuralMemberFeatureData")
            text = _profile_description(data.WeldmentProfilePath, data.ConfigurationName or "")
        if text:
            write_property(cpm, "DESCRIPTION", text)
    return items


def _cut_list(doc: Any, stock: bool = False) -> list[dict]:
    """Weldment cut list items: quantity, and for members the cut length (mm) and end-cut angles (degrees); with `stock`
    also what one piece is made of (_stock). Items that split off another get its description."""
    C = SW.C
    items = []
    for f, folder in described_items(doc):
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
        items.append(row | (_stock(doc, folder, "length_mm" in row) if stock else {}))
    return items


def _block_size(body: Any) -> list[float] | None:
    """[length, width, thickness] in mm of the smallest block around a body that lies on its largest flat face: the plate to
    cut a cap or a gusset from. None for a body without flat faces."""
    flat = [f for f in SW.cast_all(body.GetFaces() or [], "IFace2") if _is_plane(f)]
    if not flat:
        return None
    lo, hi = _span(body, _unit(list(max(flat, key=lambda f: f.GetArea()).Normal)))
    return [*_blank_size(body), round(to_mm(hi - lo), 3)]


def _stock(doc: Any, folder: Any, member: bool) -> dict[str, Any]:
    """Material and mass of one piece of a cut list item, and the size of the plate when it is not a member."""
    body = SW.cast_all(folder.GetBodies(), "IBody2")[0]
    out: dict[str, Any] = {}
    if not member:
        if body.IsSheetMetal():
            out["sheet_metal"] = True
        elif size := _block_size(body):
            out["size_mm"] = size
    config = SW.cast(SW.cast(doc.ConfigurationManager, "IConfigurationManager").ActiveConfiguration, "IConfiguration").Name  # a body wants its name
    out["material"] = body.GetMaterialPropertyName(config)[0] or SW.part(doc).GetMaterialPropertyName2("")[0] or None
    out["mass_kg"] = round(_mass_of(doc, [body]).Mass, 4)
    return out


def _saw_plan(members: list[dict], stock: float, kerf: float) -> list[dict]:
    """The bars to buy and how to cut them, for each profile and material of a cut list."""
    groups: dict[tuple, list[dict]] = {}
    for m in members:
        groups.setdefault((m.get("description") or m["item"], m.get("material")), []).append(m)
    out = []
    for (profile, material), rows in groups.items():
        bars, too_long = shapes.cutting_plan([(m["item"], m["length_mm"]) for m in rows for _ in range(m["quantity"])], stock, kerf)
        plan: dict[str, Any] = {"profile": profile, "material": material, "bars": sum(b["bars"] for b in bars), "cutting": [
            {"bars": b["bars"], "cuts": [{"item": c["item"], "length_mm": c["length"], "quantity": c["quantity"]} for c in b["cuts"]],
             "offcut_mm": b["offcut"]} for b in bars]}
        if too_long:
            plan["longer_than_stock"] = [{"item": n, "length_mm": v} for n, v in dict.fromkeys(too_long)]
        out.append(plan)
    return out


def _plain(v: Any) -> Any:
    """A value for a list: whole numbers without decimals, nothing for None."""
    return "" if v is None else int(v) if isinstance(v, float) and v.is_integer() else v


def _write_csv(path: Path, columns: list[str], rows: list[list[Any]]) -> None:
    tables.replace_file(path, tables.csv_bytes([columns, *[[_plain(v) for v in row] for row in rows]], "utf-8-sig"))  # the mark lets Excel see that it is UTF-8


@tool(WRITES)  # it rebuilds the model and regroups the cut list
def cut_list(
    stock_length: Annotated[float | None, Field(gt=0, description="Length of the bars you buy, mm (e.g. 6000): adds a saw plan, the bars needed of each profile and what to cut from each.")] = None,
    kerf: Annotated[float, Field(ge=0, description="Saw plan: width of a saw cut, mm.")] = 3.0,
    save_as: Annotated[str | None, Field(description="Also write the list to this .csv file, the saw plan to <name>_saw_plan.csv and the weld beads to <name>_welds.csv. Files of these names are replaced, and named in replaced.")] = None,
) -> dict:
    """Weldment cut list of the active part: one row per group of identical bodies with quantity, material and mass of one
    piece (mass_kg), and for members (cut to length) cut length and end-cut angles, for plates (caps, gussets, other
    bodies) size_mm [length, width, thickness] of the block they are cut from. For the fabrication BOM, buying and the
    saw. The totals count members and plates apart. The saw plan takes each member at its full (long point) length. welds
    has the weld beads of the part by size, with their total length and the mass of the weld metal (weld_bead)."""
    doc = SW.active("part")
    path = app().path(save_as, suffixes=(".csv",)) if save_as else None
    saws = path.with_name(f"{path.stem}_saw_plan.csv") if path and stock_length else None
    seams = path.with_name(f"{path.stem}_welds.csv") if path and _bead_folders(doc) else None
    mark = checked_marking(doc) if path else ""
    replaced = [p for p in (path, saws, seams) if p and p.exists()]
    for p in replaced:
        tables.check_replaceable(p)
    items, welds = _cut_list(doc, stock=True), _welds(doc)
    if not items and not welds:
        raise SwError("The part has no weldment cut list; add members with structural_member.")
    if stock_length and not items:
        raise SwError("The bodies of this part are in no weldment cut list, so there is nothing to saw; structural_member makes members. Leave out stock_length for its weld beads.")
    members = [i for i in items if "length_mm" in i]
    out = {"items": items} | ({"welds": welds} if welds else {})
    if items:
        out |= {"members": sum(i["quantity"] for i in members), "plates": sum(i["quantity"] for i in items if i not in members),
                "total_length_mm": round(sum(i["length_mm"] * i["quantity"] for i in members), 3),
                "total_mass_kg": round(sum(i["mass_kg"] * i["quantity"] for i in items), 3)}
    else:
        out["note"] = "Only the weld beads are listed: the bodies of this part are in no weldment cut list, which structural_member makes."
    if not all(i["material"] for i in items):
        out["warning"] = "No material assigned; SolidWorks used a default density for the masses. Use set_material."
    plan = _saw_plan(members, stock_length, kerf) if stock_length else []
    if stock_length:
        out["saw_plan"] = plan
        if long := [x["item"] for p in plan for x in p.get("longer_than_stock", [])]:
            out["warning"] = " ".join(filter(None, [out.get("warning"), f"{', '.join(long)}: longer than the stock, not in the plan."]))
    if path:
        out["saved"] = []
        if items:  # a part that is only welded, of bodies that are no weldment, has none
            keys = ["item", "quantity", "description", "material", "length_mm", "angle1_deg", "angle2_deg", "size_mm", "mass_kg"]
            _write_csv(path, [k.replace("size_mm", "size L x W x T mm") for k in keys], [
                [" x ".join(str(_plain(v)) for v in i[k]) if k == "size_mm" and k in i else i.get(k) for k in keys] for i in items])
            out["saved"].append(str(path))
        if saws and plan:
            _write_csv(saws, ["profile", "material", "bars", "stock_mm", "cuts", "offcut_mm"], [
                [p["profile"], p["material"], b["bars"], stock_length, "; ".join(f"{c['quantity']} x {_plain(c['length_mm'])} ({c['item']})" for c in b["cuts"]),
                 b["offcut_mm"]] for p in plan for b in p["cutting"]])
            out["saved"].append(str(saws))
        if seams and welds:
            keys = ["size_mm", "beads", "length_mm", "section_mm2", "mass_kg", "filler", "process"]
            _write_csv(seams, keys, [[w.get(k) for k in keys] for w in welds])
            out["saved"].append(str(seams))
        if there := [p.name for p in replaced if str(p) in out["saved"]]:
            out["replaced"] = there
        if mark:
            out["marking"] = mark
    return out


def _open_ends(doc: Any) -> list[Any]:
    """Tube end faces (planar, with an inner loop, at an end of the body along its axis) that no other body closes off, a
    hidden one included: not mitred or butted against another member and not already capped. Walls and plates with holes in
    them have inner loops as well, but run along that axis."""
    lengths = _member_lengths(doc)
    bodies = g.bodies(doc, hidden=True)
    boxes, shown = [list(b.GetBodyBox()) for b in bodies], {b.Name for b in g.bodies(doc)}
    out = []
    for i, b in enumerate(bodies):
        rings = [f for f in SW.cast_all(b.GetFaces(), "IFace2") if _is_plane(f) and f.GetLoopCount() >= 2] if b.Name in shown else []
        axis = _member_axis(b, *lengths.get(b.Name, ())) if rings else None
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


_BEAD_SIDES = {"one_side": "swCosmeticWeldBeadSide_selection", "both_sides": "swCosmeticWeldBeadSide_bothSides", "all_around": "swCosmeticWeldBeadSide_allAround"}


def _bead_folders(doc: Any) -> list[tuple[Any, list[Any]]]:
    """(weld bead folder, its beads as features): SolidWorks sorts the beads of a part into folders by their size."""
    out = []
    for top in g.iter_features(doc):
        for sub in _sub_features(top) if top.GetTypeName2() == "CosmeticWeldCutList" else ():
            if (folder := sub.GetSpecificFeature2()) is not None:
                out.append((SW.cast(folder, "ICosmeticWeldBeadFolder"), list(_sub_features(sub))))
    return out


def _bead_data(bead: Any) -> Any:
    return SW.cast(bead.GetDefinition(), "ICosmeticWeldBeadFeatureData")


def _bead_line(bead: Any) -> list[Any]:
    """The edges that a bead lies on, cut to its pieces. Their length is the bead's; that of its folder is rounded to the
    document's decimals, in a part in metres to a centimetre."""
    return [e for e in SW.cast_all(_bead_data(bead).GetReferenceEdges() or [], "IEdge") if g.edge_length(e) > 1e-9]


def _bead_length(*beads: Any) -> float:
    return sum(g.edge_length(e) for bead in beads for e in _bead_line(bead))


def _weight_unit(doc: Any) -> float:
    """What a mass per unit of length of 1 in a weld bead folder is in kg/m: the number is in the document's units."""
    C = SW.C
    kg = {C.swUnitsMassPropMass_Milligrams: 1e-6, C.swUnitsMassPropMass_Grams: 1e-3, C.swUnitsMassPropMass_Kilograms: 1.0, C.swUnitsMassPropMass_Pounds: 0.45359237}
    return kg[doc.Extension.GetUserPreferenceInteger(C.swUnitsMassPropMass, 0)] / (_in_system_units(doc, C.swLengthUnit, "1") or 0.001)


def _weld_density(doc: Any, bead: Any) -> float | None:
    """The density in kg/m3 of the body that a bead was laid on: weld metal is taken to weigh the same. None without a material,
    and for a bead that follows a sketch or whose faces are gone."""
    data = _bead_data(bead)
    under = [x for x in [*(data.GetEntitiesWeldFrom()[0] or ()), *(data.GetEntitiesWeldPath() or ())] if x is not None]
    on = next((e for x in under for i in ("IFace2", "IEdge") if (e := SW.try_cast(x, i)) is not None), None)
    body = SW.cast(on.GetBody(), "IBody2") if on is not None else None
    if body is None:
        return None
    config = SW.cast(SW.cast(doc.ConfigurationManager, "IConfigurationManager").ActiveConfiguration, "IConfiguration").Name  # a body wants its name
    material = body.GetMaterialPropertyName(config)[0] or SW.part(doc).GetMaterialPropertyName2("")[0]
    return _mass_of(doc, [body]).Density if material else None


def _weld_section(doc: Any, folder: Any, beads: list[Any]) -> tuple[float | None, list[float | None]]:
    """The cross-section (m2) of the beads of one size, and the density of each bead. It is that of a flat fillet, unless
    SolidWorks has another mass per length than the 1 it starts with."""
    density = [_weld_density(doc, b) for b in beads]
    if (one := next((d for d in density if d is not None), None)) is None:
        return None, density
    weight = folder.MassPerUnitLength
    return _bead_data(beads[0]).BeadSize ** 2 / 2 if weight == 1.0 else weight * _weight_unit(doc) / _weld_reference(doc, beads), [d or one for d in density]


def _weld_reference(doc: Any, beads: list[Any]) -> float | None:
    """The density by which a folder keeps a given section: that of the part's own material, which does not depend on the beads
    that are there and not suppressed; where the part has none, that of the first bead that tells its body's."""
    return _part_density(doc) or next((d for b in sorted(beads, key=lambda b: bool(b.IsSuppressed())) if (d := _weld_density(doc, b)) is not None), None)


def _part_density(doc: Any) -> float | None:
    """The density of the part's own material; None when it has none, or no body goes by it."""
    config = SW.cast(SW.cast(doc.ConfigurationManager, "IConfigurationManager").ActiveConfiguration, "IConfiguration").Name
    if not SW.part(doc).GetMaterialPropertyName2("")[0]:
        return None
    return next((_mass_of(doc, [b]).Density for b in g.bodies(doc, hidden=True) if not b.GetMaterialPropertyName(config)[0]), None)


def _kept_weight(weight: float) -> float:
    """A mass per length as a weld bead folder can keep it. 1 is what it starts with and means that no section was given, so a
    given one that comes to 1 (SolidWorks keeps six decimals) goes a hair beside it."""
    return 1.000001 if round(weight, 6) == 1.0 else weight


@contextlib.contextmanager
def weld_sections_kept(doc: Any) -> Iterator[None]:
    """Around a change of the units or the material of a part: of a cross-section that was given SolidWorks keeps the mass per
    length as a bare number, which would then stand for another section."""

    def told() -> dict[int, tuple[Any, float, float | None]]:
        """The folders with a section of their own by their first bead: their weight in kg/m, and the density it goes by."""
        return {beads[0].GetID(): (folder, folder.MassPerUnitLength * _weight_unit(doc), _weld_reference(doc, beads))
                for folder, beads in _bead_folders(doc) if beads and folder.MassPerUnitLength != 1.0}

    given = told()
    yield
    for bead, (folder, _, density) in (told() if given else {}).items():
        if bead in given:
            _, weight, was = given[bead]
            try:
                _tell_folder(folder, MassPerUnitLength=_kept_weight(weight * (density / was if density and was else 1) / _weight_unit(doc)))
            except SwError as e:
                raise SwError(f"{e} The part has changed all the same, and the mass of the beads of this size, whose section was given, is wrong until it is set there.") from None


def _other_metals(doc: Any) -> str:
    """The configurations of a part and their materials, when these differ."""
    of = {n: SW.part(doc).GetMaterialPropertyName2(n)[0] for n in doc.GetConfigurationNames() or ()}
    return ", ".join(f"{n}: {m or 'none'}" for n, m in of.items()) if len(set(of.values())) > 1 else ""


def _welds(doc: Any) -> list[dict]:
    """The weld beads of a part by size: how many, their total length and what the weld metal weighs. A mass per length that was
    typed into SolidWorks may not fit the units or the material the part has now: the cross-section shown with it tells."""
    out = []
    for folder, beads in _bead_folders(doc):
        beads = [b for b in beads if not b.IsSuppressed()]
        if not beads:
            continue
        length, size, notes = _bead_length(*beads), _bead_data(beads[0]).BeadSize, []
        if lost := [b.Name for b in beads if not _bead_line(b)]:
            notes.append(f"What {' and '.join(lost)} lay on is gone: delete it (feature_action action='delete') and weld the joint again.")
        row: dict[str, Any] = {"size_mm": round(to_mm(size), 3), "beads": len(beads) - len(lost), "length_mm": round(to_mm(length), 2)}
        section, density = _weld_section(doc, folder, beads)
        if section is not None:
            row |= {"section_mm2": round(section * 1e6, 2), "mass_kg": round(section * sum(_bead_length(b) * d for b, d in zip(beads, density)), 5)}
            if folder.MassPerUnitLength != 1.0 and (others := _other_metals(doc)):  # measured: a new material in one configuration changed the section in the other
                notes.append("SolidWorks keeps one mass per length for all configurations, so the section that was given holds only for those of one material: that of the configuration in which it was "
                             f"given or set_material was used last ({others}).")
            if not 0.1 < section / size**2 < 5:
                notes.append(f"section_mm2 does not fit a bead of {row['size_mm']:g} mm: SolidWorks keeps {folder.MassPerUnitLength:g} as the mass per length of this size, also "
                               "when the units or the material change. Set it in the properties of the weld folder, or give section with new beads.")
        row |= {k: v for k, v in (("filler", folder.Material), ("process", folder.Process), ("note", " ".join(notes))) if v and not v.startswith("<")}
        out.append(row | {"features": [b.Name for b in beads]})
    return sorted(out, key=lambda w: w["size_mm"])


def _in_rows(faces: list[Any]) -> list[list[int]]:
    """Faces in groups that hang together over common edges, by their numbers: SolidWorks makes one bead of a group, and without
    a word leaves out the faces that do not hang together with the first."""
    rows: list[list[int]] = []
    edges = [SW.cast_all(f.GetEdges() or [], "IEdge") for f in faces]
    for i in range(len(faces)):
        joined = [r for r in rows if any(SW.app.IsSame(a, b) == 1 for k in r for a in edges[k] for b in edges[i])]
        rows = [r for r in rows if r not in joined] + [sorted([i, *(k for r in joined for k in r)])]
    return sorted(rows)


def _joint(doc: Any, starts: list[Any], ends: list[Any], size: float) -> None:
    """Refuse a bead that SolidWorks would not make, or would hang in the air: between faces of one body, or over a gap."""
    ours, theirs = ({SW.cast(r.obj.GetBody(), "IBody2").Name for r in refs} for refs in (starts, ends))
    if one := ours & theirs:
        raise SwError(f"faces and to are both on {', '.join(sorted(one))}, and a bead between faces joins two bodies. Give the edges along the joint instead "
                      "(edges=), or keep the pieces apart when you build them (extrude with merge=false).")
    for r in starts:
        gap = to_mm(min(doc.ClosestDistance(r.obj, e.obj)[0] for e in ends))
        if gap > size:
            raise SwError(f"{r.label} is {gap:.3g} mm away from the faces in to, more than a bead of {size:g} mm fills.")


def _welded_by(bead: Any, others: list[Any]) -> Any:
    """The one of these beads that a new one lies on: SolidWorks takes a second bead on a joint without a word, and counts both."""
    spots = lambda line: [_along(e, k) for e in line for k in (5, 50, 95)]
    lies_on = lambda points, line: any(math.dist(list(e.GetClosestPointOn(*p))[:3], p) < 1e-6 for e in line for p in points)
    line = _bead_line(bead)
    for other in others:
        there = _bead_line(other)
        if lies_on(spots(line), there) or lies_on(spots(there), line):
            return other
    return None


def _shape_bead(doc: Any, bead: Any, side: str, length: float | None, start: float, from_other_end: bool, intermittent: list[float] | None, staggered: bool) -> None:
    """Set what a new bead starts without: its sides, the part of the joint it covers, and the pieces of a broken weld."""
    want: dict[str, Any] = {} if side == "one_side" else {"Side": getattr(SW.C, _BEAD_SIDES[side])}
    if length is not None:
        want |= {"FromToLength": True, "FromToStartPoint": mm(start), "FromToWeldLength": mm(length), "FromToReverse": from_other_end}
    if intermittent:  # GapOrPitch is true for a gap
        want |= {"IntermittentWeld": True, "GapOrPitch": False, "IntermittentWeldLength": mm(intermittent[0]), "Pitch": mm(intermittent[1]), "Staggered": staggered}
    if not want:
        return
    if length is not None and mm(start + length) > (whole := _bead_length(bead)) + 1e-7:
        raise SwError(f"The joint is {to_mm(whole):.5g} mm long, so a bead of {length:g} mm does not fit" + (f" {start:g} mm from its end." if start else "."))
    data = _bead_data(bead)
    data.AccessSelections(doc, None)
    for k, v in want.items():
        setattr(data, k, v)
    if not bead.ModifyDefinition(data, doc, None):
        data.ReleaseSelectionAccess()
        asked = " with ".join(filter(None, ["" if side == "one_side" else f"side='{side}'", "length" if length is not None else "intermittent" if intermittent else ""]))
        raise SwError(f"SolidWorks did not take {asked} for this bead." + (
            " Right round a piece needs all of its outline on the other one: weld the sides that stand on it, with side='one_side' or 'both_sides'." if side == "all_around" else ""))
    now = _bead_data(bead)
    if wrong := [k for k, v in want.items() if abs(getattr(now, k) - v) > 1e-7]:
        raise SwError(f"SolidWorks did not keep what was given for the bead ({', '.join(wrong)}).")


def _weigh_beads(doc: Any, bead: Any, section: float | None, filler: str | None, process: str | None) -> str | None:
    """Give the folder of the new beads what SolidWorks keeps for all beads of a size: what a length of them weighs when its
    section is given, the filler metal and the process. A flat fillet is left at the 1 that SolidWorks starts with, for _welds
    works it out anew: a number written here would stay when the part gets another material or the document other units.
    Returns what to tell of a section that SolidWorks could only keep roughly."""
    folder, beads = next((f, beads) for f, beads in _bead_folders(doc) if bead.GetID() in {b.GetID() for b in beads})
    weight = None
    if section:  # by the density that _weld_section reads it back with, which need not be that of the body under this bead
        if (density := _weld_reference(doc, beads)) is None:
            raise SwError("The part has no material yet, so the mass of the weld metal is not known: give it one with set_material first, or leave out section.")
        weight = _kept_weight(section * 1e-6 * density / _weight_unit(doc))
    _tell_folder(folder, MassPerUnitLength=weight, Material=filler, Process=process)
    if section and weight and abs((kept := folder.MassPerUnitLength / weight) - 1) > 0.01:
        return (f"SolidWorks keeps the mass per length with six decimals only, which in the units of this document makes {section * kept:.3g} mm2 of the section of {section:g} mm2. "
                "For an exact mass set the units to mmgs (document_settings), delete the bead (feature_action action='delete') and lay it again with section.")
    return None


def _tell_folder(folder: Any, **told: float | str | None) -> None:
    """Set what is given of a weld bead folder's properties, and see that they took."""
    told = {k: v for k, v in told.items() if v}
    before = {k: getattr(folder, k) for k in told}
    try:
        for k, v in told.items():
            setattr(folder, k, v)
        if wrong := [k for k, v in told.items() if (now := getattr(folder, k)) != v and not (isinstance(v, float) and math.isclose(now, v, rel_tol=1e-4, abs_tol=1e-6))]:  # it keeps six decimals
            raise SwError(f"SolidWorks did not keep {', '.join(f'{k} = {told[k]}' for k in wrong)} in the properties of the weld folder.")
    except Exception:  # the beads of this size that were there before go by these as well
        for k, v in before.items():
            with contextlib.suppress(Exception):
                setattr(folder, k, v)
        raise


@tool(WRITES)
def weld_bead(
    size: Annotated[float, Field(gt=0, description="Leg length of the fillet weld, mm.")],
    faces: Annotated[list[str] | None, Field(description="The side faces along the joint of the piece that is welded on ('face@x,y,z' on a plate's side or a tube's wall). Faces that share an edge get one bead round the corner.")] = None,
    to: Annotated[list[str] | None, Field(description="The faces of the other piece that they stand on; it must be another body.")] = None,
    edges: Annotated[list[str] | None, Field(description="Instead of faces and to: the edges the bead runs along, one after the other, for butt joints, seams and joints within one body.")] = None,
    side: Annotated[Literal["one_side", "both_sides", "all_around"], Field(description="With faces: along them only, on the opposite side of the piece as well, or right round it.")] = "one_side",
    length: Annotated[float | None, Field(gt=0, description="Weld only so far, mm (on each side); default is the whole joint.")] = None,
    start: Annotated[float, Field(ge=0, description="With length: where it starts, mm from the end of the joint.")] = 0.0,
    from_other_end: Annotated[bool, Field(description="With length: count start from the other end.")] = False,
    intermittent: Annotated[list[float] | None, Field(min_length=2, max_length=2, description="Broken weld: [length of each piece, pitch from middle to middle], mm.")] = None,
    staggered: Annotated[bool, Field(description="Broken weld on both_sides: the pieces of one side stand opposite the gaps of the other.")] = False,
    section: Annotated[float | None, Field(gt=0, description="Cross-section of the weld metal in mm2, for its mass; default is that of a flat fillet, size x size / 2. It holds for all beads of this size.")] = None,
    filler: Annotated[str | None, Field(description="Filler metal for the weld table of a drawing, e.g. 'ER308L'. It holds for all beads of this size.")] = None,
    process: Annotated[str | None, Field(description="Welding process to note with it, e.g. 'TIG 141'. It holds for all beads of this size.")] = None,
) -> dict:
    """Weld bead where two bodies of a part meet, or along edges. Returns its length, and in welds the total length and mass of the
    weld metal for each size (also in cut_list). SolidWorks draws beads without adding material: views show them with their weld
    symbols, drawing_table(kind='weld') lists them, and mass_properties leaves their mass out."""
    doc = SW.active("part")
    if bool(edges) == bool(faces or to) or bool(faces) != bool(to):
        raise SwError("Give faces of one piece and to, the faces of the other one, or the edges the bead runs along.")
    if edges and side != "one_side":
        raise SwError(f"side='{side}' is for faces; name the edges of every side.")
    if (start or from_other_end) and length is None:
        raise SwError("start and from_other_end go with length.")
    if length is not None and (side == "all_around" or intermittent):
        raise SwError("length is for a bead on one_side or both_sides without intermittent.")
    if staggered and (side != "both_sides" or not intermittent):
        raise SwError("staggered is for intermittent beads on both_sides.")
    if intermittent and not 0 < intermittent[0] < intermittent[1]:
        raise SwError("intermittent is [length of each piece, pitch], and the pitch is longer than the piece.")
    if doc.SketchManager.ActiveSketch is not None:
        doc.SketchManager.InsertSketch(True)
    starts, ends = ([g.resolve(doc, r) for r in refs or []] for refs in (edges or faces, to))
    kind = "edge" if edges else "face"
    if wrong := [r.label for r in starts + ends if r.kind != kind]:
        raise SwError(f"{', '.join(wrong)} is not {'an edge' if edges else 'a face'}.")
    if edges:
        rows = [list(range(len(starts)))]
    else:
        _joint(doc, starts, ends, size)
        rows = _in_rows([r.obj for r in starts])
    every = lambda: [b for _, beads in _bead_folders(doc) for b in beads]
    there = {b.GetID() for b in every()}
    made = lambda: [b for b in every() if b.GetID() not in there]
    try:
        for row in rows:
            known = {b.GetID() for b in made()}
            doc.ClearSelection2(True)
            picked = [g.resolve(doc, (edges or faces)[i]) for i in row]  # the faces are other objects after a feature
            against = [g.resolve(doc, r) for r in to or []]
            for r in picked:
                r.select(doc, mark=0 if edges else 4)
            for r in against:
                r.select(doc, mark=8)
            doc.FeatureManager.InsertCosmeticWeldBead2(
                SW.C.swCosmeticWeldBeadMode_WeldPath if edges else SW.C.swCosmeticWeldBeadMode_WeldGeometry,
                _dispatch_array([r.obj for r in picked]), _dispatch_array([r.obj for r in against]) if against else None, mm(size))
            doc.ClearSelection2(True)
            bead = next((b for b in made() if b.GetID() not in known), None)
            if bead is None:
                raise SwError(f"SolidWorks could not make the bead along {', '.join(r.label for r in picked)}" + (
                    "; the edges must follow one another." if edges else ". Pick the faces that stand on the other piece at the joint."))
            _shape_bead(doc, bead, side, length, start, from_other_end, intermittent, staggered)
            if other := _welded_by(bead, [b for b in every() if b.GetID() != bead.GetID() and not b.IsSuppressed()]):
                along = ", ".join(r.label for r in picked)
                if other.GetID() not in there:  # another face of this call, whose bead is taken out with this one
                    raise SwError(f"side='{side}' of the faces before it welds the joint along {along} as well. Give the faces of one side only, or side='one_side'.")
                raise SwError(f"{other.Name} lies along {along} already, or along a part of it. Give only faces or edges without a bead, or delete that one first "
                              "(feature_action action='delete') to weld the joint differently.")
        new = made()
        run = round(to_mm(_bead_length(*new)), 2)
        if length is not None and abs(run - (want := length * len(rows) * (2 if side == "both_sides" else 1))) > 0.01:
            raise SwError(f"The bead came out {run:g} mm long, not {want:g}. Give another length or start.")
        if not run > 0:
            raise SwError("The bead has no length: the faces do not meet along a line.")
        rounded = _weigh_beads(doc, new[0], section, filler, process)
    except Exception:
        for b in reversed(made()):
            _discard(doc, b)
        raise
    out = {"features": [b.Name for b in new], "size_mm": size, "length_mm": run, "welds": _welds(doc)}
    if not any("mass_kg" in w for w in out["welds"]):
        out["note"] = "The part has no material, so the mass of the weld metal is not known: set_material, then cut_list has it."
    elif rounded:
        out["note"] = rounded
    return out


_PLATES = {"EndCap": ("END CAP", "IEndCapFeatureData"), "Gusset": ("GUSSET", "IGussetFeatureData")}


def describe_plates(doc: Any, *features: str) -> list[str]:
    """Bring the descriptions that end_cap and gusset wrote into the cut list up to date with the thickness the plates have now,
    and describe plates in an item without one: SolidWorks moves those that differ now into an item of their own. Returns what to
    tell of the given features whose plates have a description of the user's own, which stays."""
    now = {}  # what each of these features would be described as
    for f in g.iter_features(doc):
        if f.GetTypeName2() in _PLATES:
            what, iface = _PLATES[f.GetTypeName2()]
            now[f.Name] = f"{what} {to_mm(SW.cast(f.GetDefinition(), iface).Thickness):g} THK"
    notes = []
    for item, folder in list(_cut_list_folders(doc)):
        faces = [x for b in SW.cast_all(folder.GetBodies() or [], "IBody2") for x in SW.cast_all(b.GetFaces() or [], "IFace2")]
        made_by = {SW.cast(m, "IFeature").Name for x in faces if (m := x.GetFeature()) is not None}
        plates = sorted(made_by & set(now), key=lambda n: n not in features)
        if not plates:
            continue
        cpm = SW.cast(item.CustomPropertyManager, "ICustomPropertyManager")
        text, want = _read_props(cpm).get("DESCRIPTION", ""), now[plates[0]]  # the plates of an item are all alike
        if text != want and re.fullmatch(r"((END CAP|GUSSET) \S+ THK)?", text):
            write_property(cpm, "DESCRIPTION", want)
        elif text != want and plates[0] in features:
            notes.append(f"{item.Name} in the cut list keeps its own description '{text}': check that it still fits.")
    return notes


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


class _Wall(NamedTuple):
    """What the end of a member is cut to: a round member (a point on its axis, the axis, its radius) or a flat wall (a point on it, its normal, 0). Metres."""

    at: list[float]
    along: list[float]
    radius: float

    def met(self, x: list[float], n: list[float]) -> float | None:
        """How far (m) from x, along n, a line comes to it first."""
        off = [a - b for a, b in zip(x, self.at)]
        if not self.radius:
            return -_dot(off, self.along) / _dot(n, self.along)
        p, d = ([a - _dot(v, self.along) * u for a, u in zip(v, self.along)] for v in (off, n))
        a, b, c = _dot(d, d), _dot(p, d), _dot(p, p) - self.radius**2
        root = b * b - a * c
        # a line that only touches it, as at the sides of a tube of the same diameter, misses it by rounding: up to 1e-6 m counts as met
        return None if a < 1e-12 or root < -2e-6 * a * self.radius else (-b - math.sqrt(max(root, 0.0))) / a

    def grown(self, gap: float) -> _Wall:
        return self._replace(radius=self.radius + gap) if self.radius else self._replace(at=[a + gap * m for a, m in zip(self.at, self.along)])

    def off_axis(self, x: list[float]) -> float:
        return math.hypot(*_cross([a - b for a, b in zip(x, self.at)], self.along))


class _End(NamedTuple):
    """How a member's end is to be shaped. Metres and degrees."""

    member: str
    n: list[float]  # outward at its square end
    c: list[float]  # the middle of that
    wall: _Wall
    move: float | None  # how far the square end goes out before the cut, None when it stays
    angle: float  # between the two members
    lost: float  # what the cut then takes off, m3
    overhang: float  # how far the section reaches past the flat wall


def _round_member(body: Any, along: list[float] | None = None) -> _Wall | None:
    """The outside of a round tube or bar, None for any other body: a square tube has round faces too, at its corners."""
    found = []
    for f in SW.cast_all(body.GetFaces(), "IFace2"):
        s = SW.cast(f.GetSurface(), "ISurface")
        if s.IsCylinder():
            prm = list(s.CylinderParams)
            found.append(_Wall(prm[:3], _unit(prm[3:6]), prm[6]))
    if along is not None:
        found = [w for w in found if abs(_dot(w.along, along)) > 0.9999]
    wall = max(found, key=lambda w: w.radius, default=None)
    if wall is None or any(abs(hi - lo - 2 * wall.radius) > 1e-6 for lo, hi in (_span(body, d) for d in _in_plane(wall.along))):
        return None
    return wall


def _section(face: Any) -> list[tuple[float, list[list[float]]]]:
    """The triangles (area, corners) that a flat end face is shaded with, metres."""
    t = list(face.GetTessTriangles(True) or ())
    corners = [[t[i:i + 3], t[i + 3:i + 6], t[i + 6:i + 9]] for i in range(0, len(t) - 8, 9)]
    return [(math.hypot(*_cross([q - p for p, q in zip(a, b)], [q - p for p, q in zip(a, c)])) / 2, [a, b, c]) for a, b, c in corners]


def _shaped_end(name: str, n: list[float], c: list[float], area: float, triangles: list[tuple[float, list[list[float]]]], wall: _Wall, gap: float) -> _End:
    """Work out how a member with a square end (outward direction n, middle c, cross-section as triangles) is brought to a wall it does not
    meet squarely. The end is first moved to where all of it lies inside the wall; then what is past the wall is cut off."""
    points = [p for _, t in triangles for p in t]
    cut = wall.grown(gap)
    if wall.radius:
        slant = abs(_dot(n, wall.along))
        if slant > 0.9999:
            raise SwError(f"{name} runs along the member it should be trimmed to.")
        across = _unit([a - _dot(n, wall.along) * b for a, b in zip(n, wall.along)])
        end = -_dot([a - b for a, b in zip(c, wall.at)], across) / _dot(n, across)  # to the crossing of the two axes
        if (reach := max(wall.off_axis([a + end * b for a, b in zip(p, n)]) for p in points)) > cut.radius + 1e-7:
            raise SwError(f"{name} is wider than the round member where they meet (its section reaches {to_mm(reach):.3f} mm from that member's axis, its radius is {to_mm(wall.radius):.3f} mm): "
                          "it cannot be coped onto it. Trim the narrower one to the wider one, or bring their axes closer together.")
        angle, move = math.degrees(math.acos(slant)), end if abs(end) > 1e-7 else None
    else:
        end = max(cut.met(p, n) for p in points) + 1e-3
        angle, move = 90 - math.degrees(math.acos(min(1.0, abs(_dot(n, wall.along))))), end if end > 0 else None
        end = max(end, 0.0)
    # what lies between the wall and the end, over the section: the same share of each triangle as at its middle
    total = sum(a for a, _ in triangles)
    lost = area * sum(a * (end - cut.met([sum(x) / 3 for x in zip(*t)], n)) for a, t in triangles) / total
    return _End(name, n, c, wall, move, angle, lost, 0.0)


def _plan_shape(name: str, body: Any, axis: list[float], boundary: Any, gap: float) -> _End | None:
    """The end of a member that the boundary is nearest to, and how it is shaped to it: to a round member, or to the flat wall that
    the member's axis meets at an angle. None when it meets neither."""
    round_ = _round_member(boundary)
    flat = [] if round_ else [(f, _Wall(p, n, 0.0)) for f, n, p, _ in _flat_ends(boundary)]
    lo, hi = _span(body, axis)
    options = []
    for face, n, c, _ in _flat_ends(body, axis):
        if abs(_dot(c, n) - max(_dot([lo * x for x in axis], n), _dot([hi * x for x in axis], n))) > 1e-6:
            continue  # a step in the member, not its end
        if round_:
            if abs(_dot(n, round_.along)) < 0.9999:
                p = [a - b for a, b in zip(c, round_.at)]
                across = _unit([a - _dot(n, round_.along) * b for a, b in zip(n, round_.along)])
                options.append((-_dot(p, across) / _dot(n, across), face, n, c, round_, 0.0))
            continue
        for f, wall in flat:
            if -0.9999 < _dot(n, wall.along) < -0.05:
                at = wall.met(c, n)
                hit = [a + at * b for a, b in zip(c, n)]
                if math.dist(list(f.GetClosestPointOn(*hit))[:3], hit) < 1e-6:
                    options.append((at, face, n, c, wall, f))
    # the boundary must lie at this end of the member, not at the other one: that is cut to shape already then
    options = [o for o in options if o[0] > -(hi - lo) / 2]
    if not options:
        return None
    at, face, n, c, wall, f = min(options, key=lambda o: (abs(o[0]) if round_ else o[0]))
    triangles = _section(face)
    end = _shaped_end(name, n, c, face.GetArea(), triangles, wall, gap)
    if not wall.radius:
        feet = [[a + wall.met(p, n) * b for a, b in zip(p, n)] for _, t in triangles for p in t]
        end = end._replace(overhang=max(math.dist(list(f.GetClosestPointOn(*q))[:3], q) for q in feet))
    return end


def _cutter(doc: Any, boundary: str, wall: _Wall, gap: float) -> str:
    """What cuts the member: a surface on the outside of a round boundary, or a plane on its flat wall, `gap` (m) off it. Returns the name of the surface body or of the plane."""
    C = SW.C
    if wall.radius:
        had = {s.Name for s in g.surface_bodies(doc, hidden=True)}
        for reverse in (False, True):
            faces = [f for f in SW.cast_all(g.resolve(doc, f"body:{boundary}").obj.GetFaces(), "IFace2") if (s := SW.cast(f.GetSurface(), "ISurface")).IsCylinder()
                     and abs(s.CylinderParams[6] - wall.radius) < 1e-7]
            doc.ClearSelection2(True)
            for f in faces:
                SW.cast(f, "IEntity").Select4(True, None)
            doc.InsertOffsetSurface(gap, reverse)
            doc.ClearSelection2(True)
            new = [s for s in g.surface_bodies(doc) if s.Name not in had]
            if len(new) != 1:
                raise SwError(f"SolidWorks could not lay a surface on the outside of {boundary}.")
            radii = [s.CylinderParams[6] for f in SW.cast_all(new[0].GetFaces(), "IFace2") if (s := SW.cast(f.GetSurface(), "ISurface")).IsCylinder()]
            if radii and all(abs(r - wall.radius - gap) < 1e-7 for r in radii):
                return new[0].Name
            _discard(doc, _last_feature(doc))
        raise SwError(f"SolidWorks did not lay the surface {to_mm(gap):g} mm outside {boundary}.")
    for flip in (0, C.swRefPlaneReferenceConstraint_OptionFlip) if gap else (0,):
        face = next(f for f, n, p, _ in _flat_ends(g.resolve(doc, f"body:{boundary}").obj) if _dot(n, wall.along) > 0.9999 and abs(_dot([a - b for a, b in zip(p, wall.at)], n)) < 1e-7)
        doc.ClearSelection2(True)
        g.Ref(face, "face", f"the wall of {boundary}").select(doc, mark=0)
        made = _new_plane(doc, (C.swRefPlaneReferenceConstraint_Distance | flip, gap, 0, 0, 0, 0) if gap else (C.swRefPlaneReferenceConstraint_Coincident, 0, 0, 0, 0, 0))
        off = _dot([mm(a) - b for a, b in zip(made["plane"]["origin_mm"], wall.at)], wall.along)
        if abs(off - gap) < 1e-6 and abs(_dot(made["plane"]["normal"], wall.along)) > 0.9999:
            return made["feature"]
        _discard(doc, g.feature_by_name(doc, made["feature"]))
    raise SwError(f"SolidWorks did not put a plane on the wall of {boundary}.")


def _move_end(doc: Any, name: str, body: Any, n: list[float], c: list[float], d: float) -> None:
    """Move the square end of a member, looked up by its middle, by d (m) outward."""
    C = SW.C
    face = min(_flat_ends(body, n), key=lambda e: math.dist(e[2], c))[0]
    doc.ClearSelection2(True)
    g.Ref(face, "face", f"end of {name}").select(doc, mark=1)
    feat = doc.FeatureManager.InsertMoveFace3(C.swMoveFaceTypeOffset, d < 0, 0.0, abs(d), None, None, C.swEndCondBlind, 0.0)
    doc.ClearSelection2(True)
    if feat is None:
        raise SwError(f"SolidWorks could not move the end of {name}. No member was moved.")
    SW.rebuild(doc)


def _give_name(doc: Any, row: dict) -> None:
    """Give a member that was cut (its row of the result) its name back for good: cut lists and frame checks go by it. SolidWorks drops one that a
    feature has, and the feature of a single member has its body's: that gets another. Any other keeps it, such as the user's cut in a drilled member."""
    name = row["member"]
    if (used := g.feature_by_name(doc, name)) is not None:
        if used.GetTypeName2() != "WeldMemberFeat":
            return
        used.Name = next(n for i in range(1, 10000) if g.feature_by_name(doc, n := f"{name} drawn" + (f" {i}" if i > 1 else "")) is None)
        row["feature_renamed"] = {name: used.Name}
    next(b for b in g.bodies(doc, hidden=True) if b.Name == row["renamed"]).Name = name
    doc.FeatureManager.UpdateFeatureTree()
    SW.rebuild(doc)
    if any(b.Name == name for b in g.bodies(doc, hidden=True)):
        del row["renamed"]


def _shape_end(doc: Any, end: _End, boundary: str, gap: float) -> dict:
    """Cut a member's end to the wall it meets. Its body goes by another name after that, which the row says for _give_name."""
    others = {b.Name: b.GetMassProperties(1.0)[3] for b in g.bodies(doc, hidden=True) if b.Name != end.member}

    def member() -> Any:  # its name changes with every feature on it
        own = [b for b in g.bodies(doc, hidden=True) if b.Name not in others]
        if len(own) != 1:
            raise SwError(f"SolidWorks cut {end.member} into {len(own)} pieces.")
        return own[0]

    if end.move is not None:
        _move_end(doc, end.member, member(), end.n, end.c, end.move)
    was = member().GetMassProperties(1.0)[3]
    cutter, round_ = _cutter(doc, boundary, end.wall, gap), bool(end.wall.radius)

    def pick() -> Any:
        doc.ClearSelection2(True)
        it = next(s for s in g.surface_bodies(doc) if s.Name == cutter) if round_ else g.feature_by_name(doc, cutter)
        it.Select2(False, None if round_ else 0)
        return it

    lost = None
    for flip in (False, True):
        before = _last_feature(doc).Name
        pick()
        got = doc.FeatureManager.InsertCutSurface(flip, 0, True, False, _dispatch_array([member()]))  # (feature, error code)
        doc.ClearSelection2(True)
        if (cut := got[0] if isinstance(got, tuple) else got) is None:
            continue
        lost = was - member().GetMassProperties(1.0)[3]
        if abs(lost - end.lost) < 0.03 * end.lost + 1e-11:
            break
        _discard(doc, SW.cast(cut, "IFeature"))  # it kept the other piece
        lost = None
        if _last_feature(doc).Name != before:
            break
    if lost is None:
        raise SwError(f"SolidWorks could not cut the end of {end.member} to {boundary} (about {end.lost * 1e9:.0f} mm3 were to go). No member was changed.")
    it = pick()
    it.HideBody(True) if round_ else doc.BlankRefGeom()  # the cut depends on it, so it stays
    doc.ClearSelection2(True)
    if changed := [n for n, v in others.items() if abs(next((b.GetMassProperties(1.0)[3] for b in g.bodies(doc, hidden=True) if b.Name == n), 0.0) - v) > 1e-9 * v]:
        raise SwError(f"SolidWorks changed {', '.join(changed)} as well. No member was changed.")
    out = {"member": end.member, "method": "surface_cut", "angle_deg": round(end.angle, 3), "volume_mm3": round(member().GetMassProperties(1.0)[3] * 1e9, 3)}
    if member().Name != end.member:
        out["renamed"] = member().Name
    if end.overhang > 1e-5:
        out["overhang_mm"] = round(to_mm(end.overhang), 2)
    return out


def _strip_start(n: list[float], wall: _Wall) -> list[float]:
    """The side of a tube, as a direction from its axis, on which the strip of its template begins: the middle of the sharp angle between
    the tube, whose cut end looks along n, and the other member. A square end has none: there it is the way along the other member that
    is positive in its largest coordinate, for the sign of an axis and the rounding of n would turn it round by half."""
    d = wall.along if wall.radius else [-a for a in wall.along]
    lean = _dot(d, n)
    v = [a - lean * b for a, b in zip(d, n)]
    v = _unit(v) if math.hypot(*v) > 1e-9 else _in_plane(n)[0]
    if wall.radius:
        back = lean > 0 if abs(lean) > 1e-5 else v[max(range(3), key=lambda i: round(abs(v[i]), 6))] < 0
        v = [-a for a in v] if back else v
    return v


def _cope_template(radius: float, n: list[float], c: list[float], wall: _Wall, steps: int = 72) -> tuple[list[tuple[float, float]], list[float]]:
    """The cut around a round tube (outside radius in m; its cut end looks along n, and c is on its axis) as (way round the tube, how far it
    is cut back from its longest point), mm: a paper strip with this edge, wrapped round the tube. It begins at _strip_start and goes round
    counterclockwise for one who looks at the cut end. Also the point of the cut (m) where it begins."""
    v = _strip_start(n, wall)
    w = _cross(n, v)
    at = lambda a: [p + radius * (math.cos(a) * x + math.sin(a) * y) for p, x, y in zip(c, v, w)]
    turns = [2 * math.pi * k / steps for k in range(steps + 1)]
    cut = [wall.met(at(a), n) for a in turns]
    if None in cut:
        raise SwError("The tube is wider than the member it is cut to, so there is no template.")
    longest = max(cut)
    return [(round(to_mm(radius * a), 3), round(to_mm(longest - s), 3) + 0.0) for a, s in zip(turns, cut)], [p + cut[0] * x for p, x in zip(at(0.0), n)]


def _end_trim(doc: Any, members: list[str], to: list[str], gap: float = 0.0, template: Path | None = None) -> dict:
    """T-joint end trim. SolidWorks' end trim does nothing through the API, so each member's end face nearest the
    boundary is moved (direct editing) onto the boundary face that faces it; the cut list follows the body. An end that meets a
    round member, or a wall at an angle, is cut to it with a surface or a plane instead."""
    if len(to) != 1:
        raise SwError("An end trim needs one boundary member in to=[...].")
    lengths = _member_lengths(doc)
    boundary = g.resolve(doc, to[0] if to[0].startswith("body:") else f"body:{to[0]}").obj
    main, gap = boundary.Name, mm(gap)
    bbox = list(boundary.GetBodyBox())
    centre = [(bbox[i] + bbox[i + 3]) / 2 for i in range(3)]
    walls = _flat_ends(boundary)
    plan: list[Any] = []  # every member is looked at before the first is moved
    strips = []
    for name in dict.fromkeys(ref.removeprefix("body:") for ref in members):
        body = g.resolve(doc, f"body:{name}").obj
        if name == boundary.Name:
            raise SwError(f"{name} is the boundary itself.")
        axis = _member_axis(body, *lengths.get(name, ()))
        ends = sorted(_flat_ends(body, axis) if axis else [], key=lambda e: math.dist(e[2], centre))
        hit = next(((e, d) for e in ends if (d := _facing_wall(e, walls)) is not None), None)
        if hit is None:
            shaped = _plan_shape(name, body, axis, boundary, gap) if axis else None
            if shaped is None:
                raise SwError(f"{name} does not end at {to[0]}: an end trim needs a member with a square end whose axis meets a flat face of the other one, square or at an angle, or a round tube or bar.")
            plan.append(shaped)
            if template and (tube := _round_member(body, axis)) is not None:
                # round the tube's own axis: the middle of the end face comes from a box that SolidWorks only gives approximately
                n = tube.along if _dot(tube.along, shaped.n) > 0 else [-a for a in tube.along]
                far = _dot([p - q for p, q in zip(shaped.c, tube.at)], n)
                strips.append((name, shaped.angle, *_cope_template(tube.radius, n, [a + far * b for a, b in zip(tube.at, n)], shaped.wall.grown(gap))))
        elif abs(hit[1] - gap) > 1e-7:
            plan.append((name, hit[0][1], hit[0][2], hit[1] - gap))
    if template and not strips:
        raise SwError("template is for round tubes that are cut to a round member or to a wall at an angle, and none of these is.")
    moved = []
    faults = _body_faults(doc) if any(isinstance(p, _End) for p in plan) else 0
    with _all_or_nothing(doc):
        for p in plan:
            if isinstance(p, _End):
                moved.append(_shape_end(doc, p, main, gap))
                continue
            # look the face up again, objects go stale with each move; and move this face object itself: a point on a tube
            # end resolves to a neighbouring wall too easily
            name, n, c, d = p
            _move_end(doc, name, g.resolve(doc, f"body:{name}").obj, n, c, d)
            moved.append({"member": name, "moved_mm": round(d * 1000, 4)})
        if any(isinstance(p, _End) for p in plan) and (now := _body_faults(doc)) > faults:
            raise SwError(f"The body check finds {now - faults} faults after the cut. No member was changed.")
        if template:  # a file that cannot be written (open in Excel) leaves the members as they were
            _write_csv(template, ["member", "angle_deg", "around_mm", "back_mm"], [[name, round(angle, 3), x, y] for name, angle, strip, _ in strips for x, y in strip])
    for row in moved:
        if "renamed" in row:
            with contextlib.suppress(Exception):  # all is cut by now: a name that does not come back is told and no reason to fail
                _give_name(doc, row)
    out: dict[str, Any] = {"members": moved, "cut_list": _cut_list(doc)}
    if not moved:
        out["note"] = "The members already end on the boundary."
    if template:
        out["template"] = {"file": str(template), "wrap": (
            "around_mm 0 goes on the line through start_mm and counts counterclockwise when you look at the cut end: with the cut edge up and the print "
            "outside, left to right, back_mm downwards."), "tubes": [
            {"member": name, "circumference_mm": strip[-1][0], "depth_mm": max(y for _, y in strip), "start_mm": [round(to_mm(x), 3) + 0.0 for x in start]}
            for name, _, strip, start in strips]}
    if long := [m for m in moved if "overhang_mm" in m]:
        out["note"] = f"{', '.join(m['member'] for m in long)}: the section is wider than the flat of {to[0]}, and overhangs it by overhang_mm (over its rounded corner or its end)."
    return out


@tool(WRITES)
def trim_members(
    members: Annotated[list[str], Field(min_length=1, description="Members to trim or extend ('body:Name' from list_bodies).")],
    to: Annotated[list[str], Field(min_length=1, description="Members they meet at the corner ('body:Name').")],
    corner: Annotated[Literal["miter", "butt", "butt_other", "end"], Field(description=(
        "miter: both cut at the bisecting angle; butt: `members` end on the face of `to`, which runs to their far side; "
        "butt_other: the reverse; end: a T-joint, `members` are trimmed or extended to the face of `to`, which is left as it is: "
        "cut square, slanted (diagonal braces) or coped round it when `to` is a round tube (fish-mouth)."))] = "butt",
    gap: Annotated[float, Field(ge=0, le=20, description="corner='end': stop this far short of the other member, mm (a weld gap).")] = 0.0,
    template: Annotated[str | None, Field(description="corner='end', round tubes: also write the outline to cut to this .csv file (one of that name is replaced), one row every 5 degrees: around_mm along the tube's outside, back_mm behind its longest point (a paper strip to wrap round the tube). around_mm begins at the point start_mm of the result, the middle of the side with the sharp angle, and counts counterclockwise when you look at the cut end from outside: on a strip with the cut edge up and the print outside, left to right with back_mm downwards. The other way round the cut is mirrored.")] = None,
) -> dict:
    """Trim or extend weldment members to meet at a corner or a T-joint (members drawn short or overshooting, or
    from separate sketches). Reports the cut list afterwards."""
    if corner != "end" and (gap or template):
        raise SwError("gap and template are for corner='end'.")
    path = app().path(template, suffixes=(".csv",)) if template else None
    doc = SW.active("part")
    if corner == "end":
        mark = checked_marking(doc) if path else ""
        replaced = bool(path and path.exists())
        if path and replaced:
            tables.check_replaceable(path)
        out = _end_trim(doc, members, to, gap, path)
        if path:
            out["template"] |= {**({"replaced": True} if replaced else {}), **({"marking": mark} if mark else {})}
        return out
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


def _loop_points(face: Any) -> list[tuple[list[list[float]], int]]:
    """The outline of a flat face as closed chains of points (m): the outer one with +1, holes with -1. Curves are cut into 180 pieces."""
    out = []
    for loop in SW.cast_all(face.GetLoops() or [], "ILoop2"):
        pieces = []
        for e in SW.cast_all(loop.GetEdges() or [], "IEdge"):
            curve, prm = SW.cast(e.GetCurve(), "ICurve"), SW.cast(e.GetCurveParams3(), "ICurveParamData")
            n = 1 if curve.IsLine() else 180
            pieces.append([list(curve.Evaluate2(prm.UMinValue + (prm.UMaxValue - prm.UMinValue) * k / n, 0))[:3] for k in range(n + 1)])
        chain = pieces.pop(0)
        while pieces:
            gap, i, back = min((math.dist(chain[-1], p[-back]), i, back) for i, p in enumerate(pieces) for back in (0, 1))
            if gap > 1e-6:
                raise SwError("The outline of this face could not be followed.")
            chain += (pieces.pop(i)[::-1] if back else pieces.pop(i))[1:]
        if math.dist(chain[0], chain[-1]) > 1e-6:
            raise SwError("The outline of this face is not closed.")
        out.append((chain[:-1], 1 if loop.IsOuter() else -1))
    return out


def _face_section(doc: Any, ref: str) -> tuple[dict, dict[str, Any], list[list[float]], list[str]]:
    """The cross-section of a member that a flat end face shows: (section as shapes.member_check takes it, its description, the two axes
    of the section and the member's direction in the model, warnings). Principal values and area are SolidWorks' own; the directions come from the outline,
    whose own values must agree with them."""
    r = g.resolve(doc, ref)
    if r.kind != "face" or not _is_plane(r.obj):
        raise SwError(f"{ref} is not a flat face; section takes the end face of a member that is cut square.")
    face = r.obj
    n = list(face.Normal)
    for e in SW.cast_all(face.GetEdges() or [], "IEdge"):
        for side in SW.cast_all(e.GetTwoAdjacentFaces2() or [], "IFace2"):
            s = SW.cast(side.GetSurface(), "ISurface")
            slant = abs(_dot(list(side.Normal), n)) if s.IsPlane() else 1 - abs(_dot(list(s.CylinderParams)[3:6], n)) if s.IsCylinder() else 0.0
            if 1e-3 < slant < 1 - 1e-9:
                raise SwError(f"{ref} is not square to the faces around it (a slanted cut, a chamfer or a taper), so it is larger than the member's cross-section. Pick an end that is cut "
                              "square, or cut the member square in a copy.")
    u = _unit(_cross([1.0, 0.0, 0.0] if abs(n[0]) < 0.9 else [0.0, 1.0, 0.0], n))
    v = _cross(n, u)
    loops = _loop_points(face)
    at = loops[0][0][0]
    flat = [([(to_mm(_dot([a - b for a, b in zip(p, at)], u)), to_mm(_dot([a - b for a, b in zip(p, at)], v))) for p in pts], sign) for pts, sign in loops]
    outer = [pts for pts, sign in flat if sign > 0]
    if len(outer) != 1:
        raise SwError(f"{ref} has no single outline.")
    sec = shapes.outline_properties(outer[0], [pts for pts, sign in flat if sign < 0])
    doc.ClearSelection2(True)
    try:
        own = list(doc.Extension.GetSectionProperties2(_dispatch_array([face])) or [1])
    finally:
        doc.ClearSelection2(True)
    if own[0] != 0:
        raise SwError(f"SolidWorks could not work out the section properties of {ref} (code {own[0]}).")
    area, principal = own[1] * 1e6, sorted((abs(i) * 1e12 for i in own[13:15]), reverse=True)
    if abs(area / sec["area"] - 1) > 2e-3 or any(abs(a / b - 1) > 5e-3 for a, b in zip(principal, (sec["imax"], sec["imin"]))):
        raise SwError(f"The section properties of {ref} by SolidWorks (area {area:.2f} mm2, I {principal[0]:.1f} and {principal[1]:.1f} mm4) and from its outline ({sec['area']:.2f}, "
                      f"{sec['imax']:.1f}, {sec['imin']:.1f}) differ, so neither is used.")
    sec |= {"area": area, "imax": principal[0], "imin": principal[1], "r_min": math.sqrt(principal[1] / area)}
    warnings = []
    body = SW.cast(face.GetBody(), "IBody2")
    lo, hi = _span(body, n)
    fill = body.GetMassProperties(1.0)[3] * 1e9 / (area * to_mm(hi - lo))
    if abs(fill - 1) > 5e-3:
        warnings.append(f"The body has {fill:.1%} of the volume of this section over its whole length ({to_mm(hi - lo):.1f} mm): the section changes along it (holes, cuts, other parts), "
                        "and it can be weaker elsewhere.")
    c, s = math.cos(math.radians(sec["principal_angle"])), math.sin(math.radians(sec["principal_angle"]))
    middle = [a + (sec["centroid"][0] * p + sec["centroid"][1] * q) / 1000 for a, p, q in zip(at, u, v)]
    shown = {"centroid_mm": [round(to_mm(x), 3) + 0.0 for x in middle], "strong_axis": [round(c * p + s * q, 4) + 0.0 for p, q in zip(u, v)],
             "weak_axis": [round(c * q - s * p, 4) + 0.0 for p, q in zip(u, v)]}
    return sec, shown, [u, v, n], warnings


def _load_point(shape: str, d: list[float], load_at: Any, centre: tuple[float, float], centroid: tuple[float, float]) -> tuple[float, float]:
    """The point of the profile that the load's line runs through, in the profile's axes."""
    if load_at == "shear_centre":
        return centre
    if load_at == "centroid":
        return centroid
    if load_at == "web":
        if shape != "channel":
            raise SwError("load_at='web' is for a channel; give a point [x, y] of the profile.")
        return d[2] / 2, 0.0
    if isinstance(load_at, str) or len(load_at) != 2:
        raise SwError("load_at is 'shear_centre', 'web', 'centroid' or a point [x, y] in the profile's axes, in mm.")
    return float(load_at[0]), float(load_at[1])


@tool(READ_ONLY)
def member_check(
    length: Annotated[float, Field(gt=0, description="Span or cantilever length in mm (cut_list gives member lengths).")],
    e_modulus: Annotated[float, Field(gt=0, description="Young's modulus in MPa (e.g. 71000 for 7075-T6).")],
    yield_strength: Annotated[float, Field(gt=0, description="Tensile yield allowable Fty in MPa, from your design allowables.")],
    shape: Annotated[Literal["rect_tube", "square_tube", "round_tube", "round_bar", "flat_bar", "angle", "channel"] | None, Field(description="Profile shape, as in structural_member.")] = None,
    size: Annotated[list[float] | None, Field(description="Profile dimensions in mm, as in structural_member.")] = None,
    section: Annotated[str | None, Field(description="Instead of shape and size: a flat, square-cut end face of any member in the active part ('face@x,y,z'), for extrusions, spars and other sections.")] = None,
    ultimate_strength: Annotated[float | None, Field(gt=0, description="Tensile ultimate allowable Ftu in MPa, for the ultimate margin.")] = None,
    support: Annotated[Literal["cantilever", "simply_supported", "fixed_fixed"], Field(description="End conditions; also set the buckling length (K = 2, 1, 0.5).")] = "simply_supported",
    load_type: Annotated[Literal["point", "distributed"], Field(description="Point load at the tip (cantilever) or mid-span, or a uniform load.")] = "point",
    load: Annotated[float, Field(description="Transverse limit load in N (total for a distributed load).")] = 0.0,
    direction: Annotated[Literal["x", "y"] | list[float], Field(description=(
        "Load direction in the profile's sketch axes: rect tube width and channel flanges along x; angle legs along +x and +y. With section: a direction [x, y, z] in the model."))] = "y",
    load_at: Annotated[Literal["shear_centre", "web", "centroid"] | list[float], Field(description=(
        "Where the load's line runs through the profile: the shear centre (no twist), the middle of a channel's web, the centroid, or a point [x, y] mm in the profile's axes. "
        "Off the shear centre it also twists the member."))] = "shear_centre",
    braced: Annotated[bool, Field(description="The compressed side is held sideways all along (skin, floor), so the member cannot buckle sideways.")] = False,
    axial: Annotated[float, Field(description="Axial limit load in N, positive in tension, negative in compression.")] = 0.0,
    yield_factor: Annotated[float, Field(gt=0, description="Factor on limit load for the yield margin.")] = 1.0,
    ultimate_factor: Annotated[float, Field(gt=0, description="Factor of safety on limit load for the ultimate and buckling margins.")] = 1.5,
    max_deflection: Annotated[float | None, Field(gt=0, description="Allowed deflection in mm, to check against.")] = None,
    shear_strength: Annotated[float | None, Field(gt=0, description="Shear ultimate allowable Fsu in MPa, for the shear margin (short, heavily loaded members).")] = None,
    poisson: Annotated[float, Field(ge=0, lt=0.5, description="Poisson's ratio (0.33 aluminium, 0.3 steel); used for buckling and torsion.")] = 0.33,
) -> dict:
    """Hand-calculation strength check of one straight member (no Simulation licence needed), by shape and size or by an end face
    of the model: section properties, bending, axial and shear stresses (peak VQ/It and average), deflection, buckling and
    margins of safety MS = allowable / stress at the factored loads - 1; the shear margin needs shear_strength. Example:
    member_check(shape='channel', size=[100,50,4], length=1000, support='cantilever', load=500, load_at='web', e_modulus=71000,
    yield_strength=276). The column load is the lower of flexural (Euler, or Johnson for short columns) and torsional-flexural
    buckling (angles, channels, flat bars), reduced where a thin wall buckles at a similar load (mode 'local with ...', or 'local' when the wall
    alone decides); compression makes the bending grow (beam-column); flat bars, angles, channels and rectangular tubes
    bent the strong way can buckle sideways unless braced (load taken on the outer edge, the worst case); thin walls are also checked for the compression
    from bending. Bending of angles is unsymmetric. Stresses are elastic and sharp-cornered. Not covered:
    stress concentrations, joints (joint_check); for frames use frame_check. With section, wall, twist and sideways
    buckling and the peak shear are not known: they are listed in not_checked and ok is null unless something fails, as it is for a twist above
    10 degrees at the factored loads (not of round and square profiles, which bend the same however far they turn).
    For sizing and cross-checking, not a substitute for a released stress analysis."""
    warnings: list[str] = []
    shown: dict[str, Any] = {}
    offset = (0.0, 0.0)
    if (section is None) == (shape is None):
        raise SwError("Give the profile as shape and size, or section='face@x,y,z', one of them.")
    if section is not None:
        if size is not None or load_at != "shear_centre":
            raise SwError("size and load_at go with shape; what a load off the shear centre does to a measured section is not known.")
        way = [float(c) for c in direction] if not isinstance(direction, str) else []
        if load and (len(way) != 3 or not any(way)):
            raise SwError("With section, direction is the load's direction in the model, such as [0, -1, 0].")
        sec, shown, (u, v, n), warnings = _face_section(SW.active("part"), section)
        unit: Any = (1.0, 0.0)
        if load:
            way = _unit(way)
            if abs(_dot(way, n)) > 0.02:
                raise SwError(f"The load must run across the member, whose axis is {[round(c, 4) + 0.0 for c in n]}; give the part along it as axial.")
            across = math.hypot(_dot(way, u), _dot(way, v))
            unit = (_dot(way, u) / across, _dot(way, v) / across)
    else:
        names = SHAPES[shape]
        if size is None or len(size) != len(names) or min(size) <= 0:
            raise SwError(f"A {shape} profile needs size = [{', '.join(names)}] in mm, all above 0.")
        if direction not in ("x", "y"):
            raise SwError("With shape and size, direction is 'x' or 'y' of the profile.")
        unit, d = direction, [float(v) for v in size]
        sec = shapes.section_properties(shape, d)
        centre = sec["torsion"][0] if "torsion" in sec else sec["centroid"]
        at = _load_point(shape, d, load_at, centre, sec["centroid"])
        offset = (at[0] - centre[0], at[1] - centre[1])
    r = shapes.member_check(sec, length, support, load_type, load, unit, axial, e_modulus, yield_strength,
                            ultimate_strength, yield_factor, ultimate_factor, poisson, shear_strength, offset, braced)

    def rnd(v: float | None, n: int = 4) -> float | None:
        return float(f"{v:.{n}g}") if v is not None and math.isfinite(v) else None

    def ms(v: float) -> float | None:
        return round(v, 3) + 0.0 if math.isfinite(v) else None

    out: dict[str, Any] = {
        "section": {"area_mm2": rnd(sec["area"]), "centroid_mm": [round(c, 3) for c in sec["centroid"]],
                    "ixx_mm4": rnd(sec["ixx"]), "iyy_mm4": rnd(sec["iyy"]), "ixy_mm4": rnd(sec["ixy"]) if abs(sec["ixy"]) > 1e-6 * sec["imax"] else 0.0,
                    "imax_mm4": rnd(sec["imax"]), "imin_mm4": rnd(sec["imin"]),
                    "principal_angle_deg": round(sec["principal_angle"], 2), "r_min_mm": rnd(sec["r_min"])},
        "bending_moment_Nmm": rnd(r["bending_moment"]), "bending_stress_MPa": rnd(r["bending_stress"]),
        "axial_stress_MPa": rnd(r["axial_stress"]), "max_stress_MPa": rnd(r["max_stress"]),
        "average_shear_stress_MPa": rnd(r["average_shear_stress"]), "max_shear_stress_MPa": rnd(r["max_shear_stress"]), "deflection_mm": rnd(r["deflection"]),
        "ms_yield": ms(r["ms_yield"]),
    }
    if section is not None:  # its own axes mean nothing to the caller
        out["section"] = {k: v for k, v in out["section"].items() if k in ("area_mm2", "imax_mm4", "imin_mm4", "r_min_mm")} | shown
    if "ms_ultimate" in r:
        out["ms_ultimate"] = ms(r["ms_ultimate"])
    if "ms_shear" in r:
        out["ms_shear"] = ms(r["ms_shear"])
    if "torsion" in sec:
        out["section"]["shear_centre_mm"] = [round(c, 3) for c in sec["torsion"][0]]
    if "amplification" in r:
        out["moment_amplification"] = rnd(r["amplification"])
    if "torque" in r:
        out["torsion"] = {"torque_Nmm": rnd(r["torque"]), "twist_deg": rnd(math.degrees(r["twist"])), "warping_stress_MPa": rnd(r["warping_stress"]),
                          "shear_stress_MPa": rnd(r["torsion_shear"]), "growth_near_buckling": rnd(r["twist_growth"]), "twist_at_factored_loads_deg": rnd(math.degrees(r["twist_factored"]))}
    if "ms_wall" in r:
        out["wall_buckling"] = {"part": r["wall"], "width_over_thickness": rnd(r["wall_ratio"]), "critical_stress_MPa": rnd(r["wall_stress"]),
                                "ms": ms(r["ms_wall"])}
    if "ms_buckling" in r:
        out["buckling"] = {"mode": r["buckling_mode"], "slenderness": rnd(r["slenderness"]),
                           "critical_load_N": rnd(r["critical_load"]), "ms": ms(r["ms_buckling"])}
        if r["buckling_mode"].startswith("local"):
            out["buckling"]["method"] = "Johnson-Euler column curve starting from the wall's buckling stress (USAF Stress Analysis Manual 2.3.2, NASA CR-61287)"
    if "ms_beam_column" in r:
        out["beam_column"] = {"rule": "axial / column load + grown bending stress / yield strength = 1", "ms": ms(r["ms_beam_column"])}
    if "ms_lateral" in r:
        out["lateral_buckling"] = {"critical_moment_Nmm": rnd(r["lateral_moment"]), "with_load_at_shear_centre_Nmm": rnd(r["lateral_moment_centre"]),
                                   "stress_limit_MPa": rnd(r["lateral_stress"]), "ms": ms(r["ms_lateral"])}
    if max_deflection is not None:
        out["deflection_ok"] = r["deflection"] <= max_deflection
    # by the margins themselves, not rounded: right at the buckling load they are shown as 0
    out["ok"] = r["buckles_by"] is None and all(v >= 0 for k, v in r.items() if k.startswith("ms_")) and out.get("deflection_ok", True)
    if load == 0 and axial == 0:
        warnings.append("No load given; only the section properties are meaningful.")
    if r["buckles_by"] is not None:
        warnings.append(("The member buckles below the limit load, so it has no stresses or deflection there." if not math.isfinite(r["max_stress"])
                         else f"The member stands the limit load but buckles before {r['buckles_by']:g} times that.")
                        + " The margins then leave out how bending and twist grow towards buckling, so they are too high to scale the load by: change the member or the load and check again.")
    if "torque" in r and r["buckles_by"] is None and r["twist_factored"] > math.radians(10) and shapes.turning_matters(sec):
        ways = [f"a {'stiffer' if shape == 'rect_tube' else 'closed'} section or a shorter span", *(["bring the load to the shear centre"] if r["torque"] else []),
                *(["hold it sideways (braced)"] if r["twist_of_bending"] else [])]
        warnings.append(f"The member twists by more than 10 degrees at the factored loads ({math.degrees(r['twist_factored']):.0f}), too much for these formulas"
                        + (", as bending about both of its axes twists it" if not r["torque"] else "") + f": use {', or '.join(ways)}.")
        out["ok"] = out["ok"] and None
    if section is not None:
        if load or axial:
            out["not_checked"] = ["wall buckling, torsional buckling" + ("" if braced else ", sideways buckling") + " and the peak shear stress: a measured outline does not give the walls, the torsion "
                                  "constant or the shear centre. The load is taken to act through the shear centre; elsewhere it also twists the member."]
            out["ok"] = out["ok"] and None
    elif load and (note := _beam_note(shape, unit, load_at)):
        out["note"] = note
    if warnings:
        out["warning"] = " ".join(warnings)
    return out


def _beam_note(shape: str, direction: str, load_at: Any) -> str:
    """What the check of a bent member leaves open."""
    if load_at != "shear_centre" or not (shape == "angle" or (shape == "channel" and direction == "y")):
        return ""
    where = "at the corner of the legs" if shape == "angle" else "behind the web"
    return (f"The load is taken through the shear centre, which lies {where} (shear_centre_mm). One that acts elsewhere also twists the {shape}: give load_at"
            + (", 'web' for a load on the web." if shape == "channel" else "."))
