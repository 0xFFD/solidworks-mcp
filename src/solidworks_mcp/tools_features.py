"""Feature tools: boss/cut features, dress-up features, holes, patterns and reference geometry."""

from __future__ import annotations

import contextlib
import math
import re
from collections.abc import Iterator
from typing import Annotated, Any, Literal

from pydantic import Field

from . import geometry as g
from .com import SW, const_name, doc_kind, mm, rad, to_deg, to_mm
from .errors import SwError
from .registry import DESTRUCTIVE, WRITES, _explain, tool
from .tools_sketch import SketchFrame, _doubles, last_sketch

END = {"blind": "swEndCondBlind", "through_all": "swEndCondThroughAll", "through_all_both": "swEndCondThroughAllBoth",
       "midplane": "swEndCondMidPlane", "up_to_next": "swEndCondUpToNext"}

Refs = Annotated[list[str], Field(description="Entity references: 'face:N', 'edge:N' (from list_faces/list_edges), 'face@x,y,z', 'edge@x,y,z', or feature/plane/axis names.")]


# ------------------------------------------------------------------------------------------ helpers


def feature_error(f: Any) -> str | None:
    try:
        r = f.GetErrorCode2()
        code, warn = (r if isinstance(r, tuple) else (r, False))
    except Exception:
        return None
    if not code:
        return None
    return f"{'warning' if warn else 'error'}: {const_name('swFeatureError', code)}"


def _errors_after(doc: Any, name: str) -> dict[str, str]:
    """The rebuild errors of the features that come after the named one in the tree, and of weld beads, which stand before all others."""
    out, after = {}, False
    for f in g.tree_features(doc):
        if (after or f.GetTypeName2() == "CosmeticWeldBead") and (err := feature_error(f)):
            out[f.Name] = err
        after = after or f.Name == name
    return out


def _last_feature(doc: Any) -> Any:
    """Newest feature in the tree. Sheet metal parts keep their flat patterns last, one per body, so they are skipped."""
    i = 0
    while (f := doc.FeatureByPositionReverse(i)) is not None:
        f = SW.cast(f, "IFeature")
        if f.GetTypeName2() not in ("FlatPattern", "TemplateFlatPattern"):
            return f
        i += 1
    return None


def _discard(doc: Any, feat: Any) -> None:
    """Take a feature out again, with the sketches only it uses."""
    doc.ClearSelection2(True)
    feat.Select2(False, 0)
    doc.Extension.DeleteSelection2(SW.C.swDelete_Absorbed)
    doc.ClearSelection2(True)


def _discard_keeping_sketch(doc: Any, feat: Any) -> None:
    """Take the newest feature out again and leave its sketch, which was there before."""
    name = feat.Name
    doc.ClearSelection2(True)
    feat.Select2(False, 0)
    doc.Extension.DeleteSelection2(0)
    doc.ClearSelection2(True)
    if (now := _last_feature(doc)) is not None and now.Name == name:
        raise SwError(f"{name} did not come out as it should, and SolidWorks would not take it back: it is still in the tree. Delete it with feature_action.")


class LeftBehind(SwError):
    """A failure that could not be undone, so that the model is not as it was. Whoever tries another way after an SwError has to
    let this one pass."""

    def __init__(self, first: Exception, left: str):
        super().__init__(f"{_explain('this call', first)} What it had made could not be removed: {left} is still in the tree; delete it with feature_action.")
        self.first = first  # what went wrong before the undoing did
        self.left = left


@contextlib.contextmanager
def _or_nothing(doc: Any) -> Iterator[None]:
    """All or nothing: when something inside fails, the features it had already made are deleted again, so that the
    call can be repeated on the model as it was. Raises LeftBehind when they cannot be."""
    mark = _tree_end(doc)
    try:
        yield
    except BaseException as e:
        first = e.first if isinstance(e, LeftBehind) else e  # what a step inside could not remove may go now
        try:
            left = _discard_after(doc, mark)
        except Exception as refused:
            if SW.session() is None:  # gone, and the tree with it: only an error of SolidWorks says so
                raise (refused if isinstance(first, SwError) else first) from None
            left = "part of it"
        if left and isinstance(first, Exception):
            raise LeftBehind(first, left) from e
        if first is not e:
            raise first from None
        raise


def _tree_end(doc: Any) -> tuple[str, int]:
    """Where the tree ends now, for `_discard_after`: its newest feature and how many there are."""
    return _last_feature(doc).Name, doc.GetFeatureCount()


def _discard_after(doc: Any, mark: tuple[str, int]) -> str | None:
    """Delete the features made since `mark`, newest first, and never more than were added. Returns the name of one that
    would not go."""
    last, count = mark
    if doc.SketchManager.ActiveSketch is not None:
        doc.SketchManager.InsertSketch(True)
    while doc.GetFeatureCount() > count and (f := _last_feature(doc)) is not None and f.Name != last:
        name = f.Name
        _discard(doc, f)
        now = _last_feature(doc)
        if now is not None and now.Name == name:
            return name
    return None


def _made_since(doc: Any, mark: tuple[str, int]) -> list[str]:
    """The names of the features made since `mark`, oldest first."""
    last, count = mark
    if doc.GetFeatureCount() <= count:
        return []
    made = []
    while (f := doc.FeatureByPositionReverse(len(made))) is not None and (f := SW.cast(f, "IFeature")).Name != last:
        made.append(f)
    return [f.Name for f in reversed(made) if f.GetTypeName2() not in ("FlatPattern", "TemplateFlatPattern")]


def _volume(doc: Any) -> float | None:
    """Volume of the part, mm3. Mass properties cover only the selected bodies when there are any, so those are deselected first;
    picked faces and edges, which the calling tool may still need, stay."""
    try:
        sel = SW.cast(doc.SelectionManager, "ISelectionMgr")
        if any(sel.GetSelectedObjectType3(i + 1, -1) == SW.C.swSelSOLIDBODIES for i in range(sel.GetSelectedObjectCount2(-1))):
            doc.ClearSelection2(True)
        mp = SW.cast(doc.Extension.CreateMassProperty2(), "IMassProperty2")
        return round(mp.Volume * 1e9, 3)
    except Exception:
        return None


def result(doc: Any, feat: Any, what: str, hint: str = "") -> dict:
    doc.ClearSelection2(True)
    if feat is None:
        raise SwError(f"SolidWorks could not create the {what}." + (f" {hint}" if hint else ""))
    f = SW.cast(feat, "IFeature")
    out: dict[str, Any] = {"feature": f.Name, "type": f.GetTypeName2()}
    if err := feature_error(f):
        out["rebuild"] = err
    if (v := _volume(doc)) is not None:
        out["volume_mm3"] = v
    return out


def created_since(doc: Any, before: str | None, what: str, hint: str = "") -> dict:
    """For API calls that do not return the feature: compare the last tree item before and after."""
    f = _last_feature(doc)
    if f is None or f.Name == before:
        doc.ClearSelection2(True)
        raise SwError(f"SolidWorks could not create the {what}." + (f" {hint}" if hint else ""))
    return result(doc, f, what)


def _sketch_ref(doc: Any, sketch: str | None) -> str:
    """The named sketch, or the latest one. The latest is refused when another feature already uses it: a sketch
    that failed or came out empty leaves an older, consumed sketch as the latest, and building on it is a mistake."""
    if sketch:
        return sketch
    name = last_sketch(doc)
    f = g.feature_by_name(doc, name)
    users = [SW.cast(c, "IFeature").Name for c in (f.GetChildren() or [])] if f is not None else []
    if users:
        raise SwError(f"The latest sketch, {name}, is already used by {', '.join(users)}. Draw a new sketch first "
                      f"(the last one may have failed or been empty), or name the sketch to reuse it (sketch='{name}').")
    return name


def _select_sketch(doc: Any, sketch: str | None, mark: int = 0) -> str:
    name = _sketch_ref(doc, sketch)
    if doc.SketchManager.ActiveSketch is not None:
        doc.SketchManager.InsertSketch(True)
    doc.ClearSelection2(True)
    g.select(doc, name if ":" in name else f"sketch:{name}", mark=mark)
    return name


def _sketch_of(doc: Any, name: str) -> Any:
    return SW.cast(g.resolve(doc, name if ":" in name else f"sketch:{name}").obj.GetSpecificFeature2(), "ISketch")


def _redefine(doc: Any, feat: Any, data: Any, refused: str) -> None:
    """Apply an edited definition. Editing one rolls the model back, and a refused edit leaves it there until the
    access to the definition is given up."""
    ok = False
    try:
        ok = feat.ModifyDefinition(data, doc, None)
    finally:
        if not ok:
            _let_go(data)
            SW.rebuild(doc)
    if not ok:
        raise SwError(refused)


def _let_go(data: Any) -> None:
    if release := getattr(data, "ReleaseSelectionAccess", None):  # a helix has no selections and nothing to give up
        release()


def _edges_from(doc: Any, edges: list[str] | None, faces: list[str] | None) -> list[Any]:
    out: list[Any] = []
    for r in edges or []:
        ref = g.resolve(doc, r)
        if ref.kind != "edge":
            raise SwError(f"{r} is not an edge.")
        out.append(ref.obj)
    for r in faces or []:
        ref = g.resolve(doc, r)
        if ref.kind != "face":
            raise SwError(f"{r} is not a face.")
        out += SW.cast_all(ref.obj.GetEdges(), "IEdge")
    if not out:
        raise SwError("Give at least one edge or face.")
    return out


def _curve_ref(ref: str) -> str:
    """A profile, path or guide as a reference: a bare name is a sketch's."""
    return ref if ":" in ref or ref.strip().lower().startswith(("edge@", "face@")) else f"sketch:{ref}"


# ------------------------------------------------------------------------------------------ boss / cut


_THIN = {"outside": 0, "inside": 1, "middle": 2}  # the API's thin feature types, on a closed outline
ThinSide = Annotated[Literal["middle", "outside", "inside"], Field(description=(
    "With thin: where the wall lies. middle: half on each side of the profile; outside: the profile is its inner face; inside: its outer face. "
    "The outside of an open profile is that of its corner or curve (extrude), or away from the axis (revolve); of one straight line, its right as drawn."))]


def _outline(sk: Any) -> list[list[float]]:
    """Points on the outline of a 2D sketch, its corners and extremes among them (sketch coordinates, metres)."""
    from .tools_sketch import _reach

    out: list[list[float]] = []
    for seg in SW.cast_all(sk.GetSketchSegments(), "ISketchSegment"):
        if seg.ConstructionGeometry or seg.GetType() == SW.C.swSketchTEXT:
            continue
        pts = _reach(seg)
        out += pts[::max(1, len(pts) // 10)]
    return out


def _outward(sk: Any, axis: tuple[list[float], list[float]] | None = None) -> tuple[list[float], list[float]] | None:
    """A point on an open profile and the direction to its outside there (sketch coordinates): away from the axis (a point on
    it and its direction) when there is one, else away from the middle between its two ends. None for a closed outline."""
    from .tools_sketch import _item_points, _item_xyz

    segs = [x for x in SW.cast_all(sk.GetSketchSegments(), "ISketchSegment") if not x.ConstructionGeometry]
    ends: list[list[float]] = []
    at = []  # the middle of each segment, and the normal to its right
    for seg in segs:
        points = _item_points(seg)
        if len(points) != (3 if seg.GetType() == SW.C.swSketchELLIPSE else 1):  # circles and whole ellipses have none
            ends += points[-2:]
        mid = _item_xyz(seg)
        curve = SW.cast(seg.GetCurve(), "ICurve")
        tx, ty = list(curve.Evaluate2(curve.GetClosestPointOn(*mid)[3], 1))[3:5]
        at.append((mid[:2], [ty / math.hypot(tx, ty), -tx / math.hypot(tx, ty)]))
    free = [ends[i] for i in _free_ends(ends)]
    if len(free) != 2:
        return None

    def out(mid: list[float], n: list[float]) -> float:
        """How far the segment lies to its right from the axis or the middle of the ends."""
        d = [m - (a + b) / 2 for m, a, b in zip(mid, *free)]
        if axis:
            d = [m - c for m, c in zip(mid, axis[0])]
            along = sum(x * y for x, y in zip(d, axis[1]))
            d = [x - along * y for x, y in zip(d, axis[1])]
        return sum(x * y for x, y in zip(d, n))

    mid, n = max(at, key=lambda x: round(abs(out(*x)), 9))
    return mid, [-c for c in n] if out(mid, n) < -1e-9 else n


def _wall_is_outside(feat: Any, frame: Any, at: tuple[list[float], list[float]], thick: float, height: float = 0.0) -> bool:
    """Whether the wall of a thin feature lies in the given direction from the given point of its profile (`_outward`),
    `height` above the sketch plane. SolidWorks goes by the way the lines were drawn, not all of them the same way."""
    faces = SW.cast_all(feat.GetFaces(), "IFace2")

    def far(sign: int) -> float:
        p = frame.to_model([at[0][i] + sign * thick * at[1][i] for i in range(2)] + [height])
        return min((math.dist(p, list(q)[:3]) for f in faces if (q := f.GetClosestPointOn(*p)) is not None), default=0.0)

    return far(1) <= far(-1)


def _met_from(ref: g.Ref, p: list[float], n: list[float]) -> list[float]:
    """How far along n from p a face, plane, body or point lies (metres, below 0 behind p); empty when it is not in line."""
    if ref.kind == "feature" and ref.obj.GetTypeName2() == "RefPlane":
        at = list(SW.cast(SW.cast(ref.obj.GetSpecificFeature2(), "IRefPlane").Transform, "IMathTransform").ArrayData)
        planes = [(at[9:12], at[6:9])]
    elif ref.kind in ("feature", "vertex"):  # a point is reached when level with it, wherever it is
        at = ref.obj.GetPoint() if ref.kind == "vertex" else SW.cast(SW.cast(ref.obj.GetSpecificFeature2(), "IRefPoint").GetRefPoint(), "IMathPoint").ArrayData
        planes = [(list(at)[:3], n)]
    elif ref.kind == "face" and (surf := SW.cast(ref.obj.GetSurface(), "ISurface")).IsPlane():  # SolidWorks goes on beyond the edges of a flat face
        prm = list(surf.PlaneParams)
        planes = [(prm[3:6], prm[0:3])]
    else:
        mu = SW.math()
        out = []
        for face in SW.cast_all(ref.obj.GetFaces(), "IFace2") if ref.kind == "body" else [ref.obj]:
            for sign in (1, -1):
                q = face.GetProjectedPointOn(mu.CreatePoint(_doubles(p)), mu.CreateVector(_doubles([sign * c for c in n])))
                if q is not None:
                    out.append(sign * math.dist(p, list(SW.cast(q, "IMathPoint").ArrayData)[:3]))
        return out
    return [sum((o - c) * k for o, c, k in zip(at, p, m)) / d for at, m in planes if abs(d := sum(x * y for x, y in zip(n, m))) > 1e-9]


def _way_to(met: list[list[float]], sign: int) -> tuple[int, float] | None:
    """Which way (1 along the sketch's normal, -1 against it) meets the target from every point of the outline, the given one
    first, and the shortest distance there. None when neither does. `met` has the distances at which each point meets it."""
    for s in (sign, -sign):
        ways = [min((abs(d) for d in ds if d * s > -1e-9), default=None) for ds in met]
        if None not in ways:
            return s, min(ways)
    return None


def _aim(doc: Any, sketch: Any, up_to: str, ref: g.Ref, offset: float, start_offset: float, cut: bool, reverse: bool) -> tuple[int, bool]:
    """The end condition of an extrusion of `sketch` (ISketch) that stops at the thing `up_to` names, and the direction it
    then has to have. Refuses what SolidWorks would make something else of without a word: a profile the target does not
    cover, and offsets that put the end before the start."""
    C = SW.C
    kind = ref.obj.GetTypeName2() if ref.kind == "feature" else ref.kind
    if kind not in ("face", "RefPlane", "body", "vertex", "RefPoint"):
        raise SwError(f"up_to takes a face, a plane, a body or a corner ('face@x,y,z', 'plane:Name', 'body:Name', 'vertex@x,y,z'), not {up_to}.")
    flat = kind in ("face", "RefPlane")
    if offset and not flat:
        raise SwError(f"offset is measured from a face or a plane; {up_to} is a {'body' if kind == 'body' else 'point'}.")
    end = (C.swEndCondOffsetFromSurface if offset else C.swEndCondUpToSurface) if flat else C.swEndCondUpToBody if kind == "body" else C.swEndCondUpToVertex
    if sketch.Is3D():
        return end, reverse
    frame = SketchFrame(sketch)
    pts = [frame.to_model(p[:2] + [0.0]) for p in _outline(sketch)] + _text_points(sketch)
    if not pts:
        return end, reverse
    o = frame.to_model([0.0, 0.0, 0.0])
    n = [a - b for a, b in zip(frame.to_model([0.0, 0.0, 1.0]), o)]
    sign = 1 if cut == reverse else -1  # bosses go along the sketch's normal unless reversed, cuts against it
    way = _way_to([_met_from(ref, p, n) for p in pts], sign)
    if way is None:
        raise SwError(f"{up_to} does not cover the whole profile, seen square to the sketch, so there is nothing to stop part of it. "
                      + ("Use a plane or a larger body." if kind == "body" else "Use a plane, a larger face, or the body it belongs to (up_to='body:Name')."))
    if mm(start_offset + offset) >= way[1] - 1e-9 and (offset or start_offset):
        raise SwError(f"{up_to} is {to_mm(way[1]):.6g} mm from the sketch where it is nearest, so with start_offset {start_offset:g} and offset {offset:g} "
                      "the end would come before the start.")
    return end, (way[0] > 0) == cut


def _has_bend(feat: Any, radius: float) -> bool:
    surfaces = [SW.cast(f.GetSurface(), "ISurface") for f in SW.cast_all(feat.GetFaces(), "IFace2")]
    return any(s.IsCylinder() and abs(s.CylinderParams[6] - radius) < 1e-7 for s in surfaces)


def _other_bodies(doc: Any, bodies: list[str]) -> dict[str, float]:
    """The volumes (m3) of the solid bodies that are not among the given ones, which have to be solid bodies."""
    chosen = set()
    for r in bodies:
        b = _body(doc, r)
        if b.GetType() != SW.C.swSolidBody:
            raise SwError(f"{r} is a surface body; bodies= takes solid ones.")
        chosen.add(b.Name)
    return {b.Name: b.GetMassProperties(1.0)[3] for b in g.bodies(doc, hidden=True) if b.Name not in chosen}


def _not_sheet_metal(doc: Any, bodies: list[str] | None) -> dict[str, float]:
    """The volumes (m3) of the solid bodies that are not sheet metal, for a cut that only sheet metal can have."""
    every = g.bodies(doc, hidden=True)
    if not any(b.IsSheetMetal() for b in every):
        raise SwError("normal_to_sheet needs a sheet metal part (sheet_metal_base, convert_to_sheet_metal). To cut square to a face of any other part, sketch on that face.")
    if solid := [r for r in bodies or [] if not _body(doc, r).IsSheetMetal()]:
        raise SwError(f"{', '.join(solid)} is not sheet metal, which normal_to_sheet needs.")
    return {b.Name: b.GetMassProperties(1.0)[3] for b in every if not b.IsSheetMetal()}


def _square_walls(feat: Any) -> int:
    from .tools_sheetmetal import square_walls

    return square_walls(feat)


@tool(WRITES)
def extrude(
    depth: Annotated[float, Field(description="Depth in mm (total depth for 'midplane'; ignored for through-all and up-to ends).")] = 10.0,
    sketch: Annotated[str | None, Field(description="Sketch name; default is the latest sketch.")] = None,
    cut: Annotated[bool, Field(description="Remove material instead of adding it.")] = False,
    end: Annotated[Literal["blind", "through_all", "through_all_both", "midplane", "up_to_next", "up_to"], Field(description="End condition; up_to stops at the face, plane, body or corner given in up_to.")] = "blind",
    reverse: Annotated[bool, Field(description="Extrude to the other side of the sketch plane.")] = False,
    depth2: Annotated[float | None, Field(ge=0, description="Also extrude this far in the opposite direction (blind); not with midplane or through_all_both.")] = None,
    draft: Annotated[float, Field(description="Draft angle in degrees (0 for none; negative drafts the other way, as draft_outward does).")] = 0.0,
    draft_outward: Annotated[bool, Field(description="With draft: the walls lean outward, so the end is larger than the sketch.")] = False,
    merge: Annotated[bool, Field(description="Merge with existing bodies (bosses only).")] = True,
    up_to: Annotated[str | None, Field(description="Where to stop: 'face@x,y,z' (flat or curved), 'plane:Name', 'body:Name' or 'vertex@x,y,z'. A face or body has to cover the whole profile. Sets end='up_to'.")] = None,
    offset: Annotated[float, Field(description="With up_to a face or plane: stop this far short of it, mm; negative goes that far past it (a constant floor under a curved skin).")] = 0.0,
    start_offset: Annotated[float, Field(description="Start this far from the sketch plane, mm, on the side it extrudes to (negative: on the other side).")] = 0.0,
    bodies: Annotated[list[str] | None, Field(description="Multibody parts: cut, or merge with, only these solid bodies ('body:Name'); default is every body it meets.")] = None,
    thin: Annotated[float | None, Field(gt=0, description="Wall thickness in mm: makes walls along the profile's lines instead of filling it. The profile may then be open (an L or U for a bracket, a line for a rib or, with cut, a slot).")] = None,
    thin_side: ThinSide = "middle",
    bend_radius: Annotated[float | None, Field(gt=0, description="With thin and an open profile: round the sharp corners with this inside radius, mm.")] = None,
    normal_to_sheet: Annotated[bool, Field(description="With cut, in sheet metal: make the walls square to the sheet, as a laser or water jet cuts them, wide enough for the drawn outline to pass (holes through inclined flanges).")] = False,
) -> dict:
    """Extruded boss or cut from a closed sketch profile, or from an open one with thin. A cut that finds no material in the
    requested direction is retried once in the opposite direction (reported in 'note')."""
    if up_to is not None and end == "blind":
        end = "up_to"
    if (up_to is None) == (end == "up_to"):
        raise SwError("end='up_to' needs up_to: the face, plane, body or corner to stop at." if up_to is None else f"up_to does not apply to end='{end}'; leave one of them out.")
    if offset and up_to is None:
        raise SwError("offset is the distance from the face or plane in up_to: give that as well (start_offset moves the start).")
    if depth2 and end in ("midplane", "through_all_both"):
        raise SwError(f"depth2 does not apply to end='{end}', which already goes both ways" + (" (depth is the total)." if end == "midplane" else ".")
                      + " Leave it out, or use end='blind' with depth and depth2.")
    if not thin and thin_side != "middle":
        raise SwError("thin_side is for thin walls: give their thickness with thin.")
    if bend_radius and not thin:
        raise SwError("bend_radius is for thin walls: give thin as well, or round the edges with fillet.")
    if bodies and not cut and not merge:
        raise SwError("bodies= names what a boss merges with, so it does not go with merge=false.")
    if normal_to_sheet and (not cut or thin or draft):
        raise SwError("normal_to_sheet is for cuts from a closed profile (cut=true, without thin and draft): it says itself how the walls stand.")
    if draft < 0:
        draft, draft_outward = -draft, not draft_outward
    doc = SW.active("part")
    C = SW.C
    target = g.resolve(doc, up_to) if up_to else None
    stop = _as_points(doc, [up_to] if up_to else None)  # an index may mean something else after the first attempt
    others = _other_bodies(doc, bodies) if bodies else {}
    solid = _not_sheet_metal(doc, bodies) if normal_to_sheet else {}
    name = _select_sketch(doc, sketch)
    fm = doc.FeatureManager
    if end == "through_all_both":
        # both directions through all: two-sided feature with through-all on each side
        two, t1, t2 = True, C.swEndCondThroughAll, C.swEndCondThroughAll
    else:
        two = bool(depth2)
        t1, t2 = None if target else getattr(C, END[end]), C.swEndCondBlind
    if target:
        t1, reverse = _aim(doc, _sketch_of(doc, name), up_to, target, offset, start_offset, cut, reverse)
    d1, d2 = mm(abs(offset) if target else depth), mm(depth2 or 0)
    has_draft = draft > 0
    past = offset < 0

    def attempt(rev: bool, side: int) -> Any:
        doc.ClearSelection2(True)
        g.select(doc, name if ":" in name else f"sketch:{name}", mark=0)
        if target:
            target.select(doc, mark=1)
        for b in bodies or []:
            g.Ref(_body(doc, b), "body", b).select(doc, mark=8)
        ends = (not two, False, rev, t1, t2, d1, d2, has_draft, has_draft and two, draft_outward, draft_outward, rad(draft), rad(draft), past, past, False, False)
        scope = (True, not bodies)
        # SolidWorks measures the start along the plane's normal, whichever way the extrusion goes
        start = (C.swStartOffset if start_offset else C.swStartSketchPlane, mm(abs(start_offset)), (start_offset < 0) != (rev != cut))
        if thin:
            wall = (mm(thin), 0.0, 0.0, side, 0, bool(bend_radius), mm(bend_radius))
            return fm.FeatureCutThin2(*ends, *wall, *scope, *start) if cut else fm.FeatureExtrusionThin2(*ends, merge, *wall, *scope, *start)
        if cut:
            return fm.FeatureCut4(*ends, normal_to_sheet, *scope, True, True, False, *start, normal_to_sheet)
        return fm.FeatureExtrusion3(*ends, merge, *scope, *start)

    side = _THIN[thin_side]
    f = attempt(reverse, side)
    flipped = False
    if f is None and cut and not two and end not in ("midplane", "up_to"):
        f, flipped = attempt(not reverse, side), True
    if f is not None and thin and thin_side != "middle" and (out_at := _outward(sk := _sketch_of(doc, name))):
        up = 1 if cut == (reverse != flipped) else -1  # the way it goes, seen from the sketch's normal
        if _wall_is_outside(SW.cast(f, "IFeature"), SketchFrame(sk), out_at, mm(thin), up * mm(start_offset)) != (thin_side == "outside"):
            _discard_keeping_sketch(doc, SW.cast(f, "IFeature"))
            if target:  # what the first wall touched is dead, although the wall is gone again
                target = g.resolve(doc, stop[0])
            f = attempt(reverse != flipped, 1 - side)
    what = "cut" if cut else "extrusion"
    if thin:
        hint = f"Check {name} (one chain of lines, or a closed outline)" + (", that bend_radius fits its lines" if bend_radius else "") + (" and that it overlaps the body." if cut else ".")
    else:
        hint = (f"Check that {name} has a closed profile (finish_sketch reports closed_regions; thin= makes walls from an open one)"
                + (" and, for a cut, that it overlaps the body." if cut else "."))
    out = result(doc, f, what, hint)
    if bend_radius and not _has_bend(SW.cast(f, "IFeature"), mm(bend_radius)):
        _discard_keeping_sketch(doc, SW.cast(f, "IFeature"))  # SolidWorks leaves the corners sharp then, and does not say so
        raise SwError(f"The corners could not be rounded with bend_radius {bend_radius:g}: that takes an open profile with corners, and lines longer than the bend. Nothing was made.")
    now = {b.Name: b.GetMassProperties(1.0)[3] for b in g.bodies(doc, hidden=True)}
    if missed := [n for n, v in others.items() if abs(now.get(n, 0.0) - v) > 1e-9 * v]:
        _discard_keeping_sketch(doc, SW.cast(f, "IFeature"))
        raise SwError(f"SolidWorks changed {', '.join(missed)} as well, although only {', '.join(bodies or [])} was asked for, so the {what} was taken out again.")
    if normal_to_sheet:
        try:
            if missed := [n for n, v in solid.items() if abs(now.get(n, 0.0) - v) > 1e-9 * v]:
                raise SwError(f"The cut also meets {', '.join(missed)}, which is not sheet metal; name the sheet metal bodies with bodies=.")
            out["square_walls"] = _square_walls(SW.cast(f, "IFeature"))
        except SwError as e:
            _discard_keeping_sketch(doc, SW.cast(f, "IFeature"))
            raise SwError(f"{e} The cut was taken out again.") from e
    if flipped:
        out["note"] = "The cut found no material in the requested direction and was made in the opposite direction."
    out["solid_bodies"] = len(now)
    return out


@tool(WRITES)
def revolve(
    angle: Annotated[float, Field(description="Revolve angle in degrees.")] = 360.0,
    sketch: Annotated[str | None, Field(description="Sketch name; default is the latest sketch.")] = None,
    axis: Annotated[str | None, Field(description="Axis reference ('axis:Axis1', 'edge:N'); omit when the sketch contains one centerline.")] = None,
    cut: Annotated[bool, Field(description="Remove material instead of adding it.")] = False,
    midplane: Annotated[bool, Field(description="Revolve half the angle each way.")] = False,
    reverse: Annotated[bool, Field(description="Turn the other way about the axis.")] = False,
    merge: Annotated[bool, Field(description="Merge with existing bodies (bosses only).")] = True,
    thin: Annotated[float | None, Field(gt=0, description="Wall thickness in mm: makes a shell of revolution along the profile's lines instead of filling it. The profile may then be open.")] = None,
    thin_side: ThinSide = "middle",
) -> dict:
    """Revolved boss or cut (shafts, bushings, nozzles, bodies of revolution), or a shell of revolution with thin (ducts, domes)."""
    if not thin and thin_side != "middle":
        raise SwError("thin_side is for thin walls: give their thickness with thin.")
    doc = SW.active("part")
    C = SW.C
    name = _select_sketch(doc, sketch)
    t = C.swEndCondMidPlane if midplane else C.swEndCondBlind

    def attempt(side: int) -> Any:
        doc.ClearSelection2(True)
        g.select(doc, name if ":" in name else f"sketch:{name}", mark=0)
        if axis:
            g.select(doc, axis, mark=4)
        return doc.FeatureManager.FeatureRevolve2(True, True, bool(thin), cut, reverse, False, t, C.swEndCondBlind, rad(angle), 0.0,
                                                  False, False, 0.0, 0.0, side, mm(thin), 0.0, merge, True, True)

    at = None
    if thin and thin_side != "middle":  # before the wall is there: it can take the axis' edge away, or its index
        sk = _sketch_of(doc, name)
        frame = SketchFrame(sk)
        at = _outward(sk, _axis_in(doc, sk, frame, axis))
        axis = _as_points(doc, [axis])[0] if axis else None
    f = attempt(_THIN[thin_side] if thin else 0)
    if f is not None and at and _wall_is_outside(SW.cast(f, "IFeature"), frame, at, mm(thin)) != (thin_side == "outside"):
        _discard_keeping_sketch(doc, SW.cast(f, "IFeature"))
        f = attempt(1 - _THIN[thin_side])
    out = result(doc, f, "revolve", ("The profile" + (" must be one chain of lines or a closed outline," if thin else " must be closed (thin= makes a wall from an open one)")
                                     + " and lie entirely on one side of the axis; add a centerline or pass axis=."))
    out["solid_bodies"] = len(g.bodies(doc, hidden=True))
    return out


def _axis_in(doc: Any, sk: Any, frame: Any, axis: str | None) -> tuple[list[float], list[float]] | None:
    """The axis of a revolve in sketch coordinates, a point and a direction: the one given, or the sketch's centerline."""
    if axis is None:
        ends = next(([[p.X, p.Y] for p in SW.cast_all([x.GetStartPoint2(), x.GetEndPoint2()], "ISketchPoint")]
                     for seg in SW.cast_all(sk.GetSketchSegments(), "ISketchSegment") if seg.ConstructionGeometry and (x := SW.try_cast(seg, "ISketchLine"))), None)
    else:
        ref = g.resolve(doc, axis)
        if ref.kind == "edge":
            ends = [SW.cast(v, "IVertex").GetPoint() for v in (ref.obj.GetStartVertex(), ref.obj.GetEndVertex()) if v is not None]
        elif ref.kind == "feature" and ref.obj.GetTypeName2() == "RefAxis":
            prm = list(SW.cast(ref.obj.GetSpecificFeature2(), "IRefAxis").GetRefAxisParams())
            ends = [prm[:3], prm[3:6]]
        else:
            ends = []
        ends = [frame.to_sketch(list(p)[:3])[:2] for p in ends]
    if not ends or len(ends) != 2 or (n := math.dist(*ends)) < 1e-9:
        return None
    return ends[0], [(b - a) / n for a, b in zip(*ends)]


@tool(WRITES)
def sweep(
    path: Annotated[str, Field(description="Path: a sketch name, or an edge ('edge@x,y,z', 'edge:N').")],
    profile: Annotated[str | None, Field(description="Profile: a closed sketch or a planar face ('face@x,y,z'). Omit and give circular_diameter for a round section (tubes, ducts, harness runs).")] = None,
    circular_diameter: Annotated[float | None, Field(description="Diameter in mm of a circular profile swept along the path.")] = None,
    guides: Annotated[list[str] | None, Field(description="Optional guide curves (sketch names or edges).")] = None,
    cut: Annotated[bool, Field(description="Remove material along the path instead of adding it.")] = False,
    twist: Annotated[float, Field(description="Constant twist along the path, degrees.")] = 0.0,
    thin: Annotated[float | None, Field(gt=0, description="With circular_diameter: hollow, with this wall thickness in mm inside the diameter (a tube). edit_feature(diameter=) then sets the bore.")] = None,
    merge: Annotated[bool, Field(description="Merge with the bodies it touches (bosses only).")] = True,
) -> dict:
    """Swept boss or cut along a path."""
    if profile is not None and circular_diameter is not None:
        raise SwError("profile and circular_diameter are two sections: give the sketch, or the diameter of a round one.")
    if guides and profile is None:
        raise SwError("guides shape a drawn profile, and a section made with circular_diameter does not follow them: draw the circle and give it as profile.")
    if thin and (profile is not None or cut or not circular_diameter):
        raise SwError("thin makes a hollow boss of a round section: give it with circular_diameter, without profile and cut.")
    if thin and thin >= circular_diameter / 2:
        raise SwError(f"A wall of {thin:g} mm leaves no bore in a diameter of {circular_diameter:g} mm: leave thin out for a solid section.")
    doc = SW.active("part")
    C = SW.C
    if doc.SketchManager.ActiveSketch is not None:
        doc.SketchManager.InsertSketch(True)
    doc.ClearSelection2(True)
    circular = profile is None
    if circular and not circular_diameter:
        raise SwError("Give a profile sketch or circular_diameter.")
    if not circular:
        g.select(doc, _curve_ref(profile), mark=1)
    g.select(doc, _curve_ref(path), mark=4)
    for gd in guides or []:
        g.select(doc, _curve_ref(gd), mark=2)
    twist_opt = C.swTwistControlConstantTwistAlongPath if twist else C.swTwistControlFollowPath
    fm = doc.FeatureManager
    d = mm(circular_diameter or 0)
    if cut:
        f = fm.InsertCutSwept5(False, True, twist_opt, False, False, 0, 0, False, 0.0, 0.0, 0, 0, True, True, rad(twist), True, True, True, False, circular, d, 0)
    else:
        wall = (bool(thin), mm(thin), 0.0, C.swThinWallOneDirection)  # it grows outwards, so SolidWorks is given the bore
        f = fm.InsertProtrusionSwept4(False, True, twist_opt, False, False, 0, 0, *wall, 0, merge, True, True, rad(twist), True, circular, d - 2 * mm(thin), 0)
    return result(doc, f, "sweep", "The profile should be perpendicular to the path start and the path must not self-intersect.")


@tool(WRITES)
def helix(
    pitch: Annotated[float | None, Field(description="Distance between turns in mm.")] = None,
    revolutions: Annotated[float | None, Field(description="Number of turns.")] = None,
    height: Annotated[float | None, Field(description="Total height in mm. Give two of pitch, revolutions and height.")] = None,
    sketch: Annotated[str | None, Field(description="Sketch holding exactly one circle (its diameter is the helix diameter); default is the latest sketch.")] = None,
    clockwise: Annotated[bool, Field(description="Turn the other way round the circle. By itself this makes a left-hand thread instead of the usual right-hand one (hand in the result says which); reverse=true swaps the two.")] = False,
    reverse: Annotated[bool, Field(description="Grow the helix to the other side of the sketch plane.")] = False,
    start_angle: Annotated[float, Field(description="Angle in degrees where the helix starts on the circle (0 = sketch +X on the Front plane; other planes can differ, start_point in the result says where it is).")] = 0.0,
    taper_angle: Annotated[float, Field(description="Taper in degrees for a conical helix (0 for none).")] = 0.0,
    taper_outward: Annotated[bool, Field(description="With taper_angle: the helix gets wider instead of narrower.")] = False,
    spiral: Annotated[bool, Field(description="Flat spiral in the sketch plane instead (pitch = radial growth per turn).")] = False,
) -> dict:
    """Helix or spiral curve from a sketched circle, used as a sweep path for springs, coils, augers
    and modelled threads (sweep(path='Helix/Spiral1', profile=...) with the profile sketched on a plane
    through the helix start point)."""
    if spiral and (height or taper_angle):
        raise SwError(f"A spiral is flat, so it has no {'height' if height else 'taper'}: give pitch (its radial growth per turn) and revolutions.")
    if pitch and revolutions and height and abs(height - pitch * revolutions) > 1e-6 * abs(height):
        raise SwError(f"Give two of pitch, revolutions and height: {revolutions:g} turns of {pitch:g} mm are {pitch * revolutions:g} mm high, not {height:g}.")
    doc = SW.active("part")
    C = SW.C
    if spiral:
        if not (pitch and revolutions):
            raise SwError("A spiral needs pitch and revolutions.")
        mode = C.swHelixDefinedBySpiral
    elif pitch and revolutions:
        mode = C.swHelixDefinedByPitchAndRevolution
    elif height and revolutions:
        mode = C.swHelixDefinedByHeightAndRevolution
    elif height and pitch:
        mode = C.swHelixDefinedByHeightAndPitch
    else:
        raise SwError("Give two of pitch, revolutions and height.")
    if not height:
        height = (pitch or 0) * (revolutions or 0)
    if not pitch:
        pitch = height / revolutions
    if not revolutions:
        revolutions = height / pitch
    name = _select_sketch(doc, sketch)
    before = _last_feature(doc).Name
    doc.InsertHelix(reverse, clockwise, bool(taper_angle), taper_outward, mode, mm(height), mm(pitch), float(revolutions), rad(taper_angle), rad(start_angle))
    out = created_since(doc, before, "helix", f"{name} must contain exactly one circle.")
    out.pop("volume_mm3", None)
    out.update(pitch=pitch, revolutions=revolutions, height=None if spiral else height)
    try:
        out.update(_helix_ends(g.feature_by_name(doc, out["feature"]), revolutions))
        out["hint"] = ("Sketch the sweep profile centred on start_point, on a plane through the helix axis and start_point "
                       "(a default plane when start_point lies on one; otherwise ref_plane).")
    except Exception:
        pass
    return out


def _helix_ends(feat: Any, turns: float) -> dict[str, Any]:
    """Where the curve starts and which way it leaves, so the sweep profile can be placed there, and whether it winds like a
    right-hand thread: then the box of the steps between four points of its first part of a turn has a positive volume."""
    edge = SW.cast(SW.cast(feat.GetSpecificFeature2(), "IReferenceCurve").GetFirstSegment(), "IEdge")
    prm = SW.cast(edge.GetCurveParams3(), "ICurveParamData")
    curve = SW.cast(edge.GetCurve(), "ICurve")
    tan = list(curve.Evaluate2(prm.UMinValue, 1))[3:6]
    at = [list(curve.Evaluate2(prm.UMinValue + (prm.UMaxValue - prm.UMinValue) * k * min(0.1 / turns, 1 / 3), 0))[:3] for k in range(4)]
    a, b, c = ([q - p for p, q in zip(at[0], x)] for x in at[1:])
    box = sum(x * y for x, y in zip(a, (b[1] * c[2] - b[2] * c[1], b[2] * c[0] - b[0] * c[2], b[0] * c[1] - b[1] * c[0])))
    flat = abs(box) < 1e-6 * math.hypot(*a) * math.hypot(*b) * math.hypot(*c)  # a spiral has no hand
    n = math.sqrt(sum(c * c for c in tan)) or 1.0
    return {"start_point": [round(to_mm(c), 4) + 0.0 for c in list(prm.StartPoint)[:3]],
            "end_point": [round(to_mm(c), 4) + 0.0 for c in list(prm.EndPoint)[:3]],
            "start_tangent": [round(c / n, 4) + 0.0 for c in tan], **({} if flat else {"hand": "right" if box > 0 else "left"})}


def _helix_facts(feat: Any) -> dict[str, Any]:
    data = SW.cast(feat.GetDefinition(), "IHelixFeatureData")
    out: dict[str, Any] = {"pitch": round(to_mm(data.Pitch), 6), "revolutions": round(data.Revolution, 6),
                           "height": None if data.DefinedBy == SW.C.swHelixDefinedBySpiral else round(to_mm(data.Height), 6)}
    return {**out, **_helix_ends(feat, data.Revolution)}


_End = Literal["free", "normal", "tangent"]


def _check_ends(closed: bool, ends: tuple[str, str], lengths: tuple[float, float], surface: bool = False) -> bool:
    """Whether a loft has ends to shape; refuses what does not go together."""
    for which, how, length in zip(("start", "end"), ends, lengths):
        if length != 1 and (how == "free" or surface):
            raise SwError(f"{which}_length does not apply to a surface." if surface else
                          f"{which}_length is how far the {which} keeps its direction; give {which}='normal' or 'tangent' with it.")
    if closed and ends != ("free", "free"):
        raise SwError("A closed loft has no ends; leave start and end out.")
    return ends != ("free", "free")


@tool(WRITES)
def loft(
    profiles: Annotated[list[str], Field(description="Two or more profile sketches (or planar faces, 'face@x,y,z') in order.")],
    guides: Annotated[list[str] | None, Field(description="Optional guide curves (sketch names or edges).")] = None,
    cut: Annotated[bool, Field(description="Remove material between the profiles instead of adding it.")] = False,
    closed: Annotated[bool, Field(description="Close the loft back to the first profile.")] = False,
    start: Annotated[_End, Field(description=(
        "How it leaves the first profile: 'free'; 'normal': square to the profile's plane; 'tangent': on from the walls round it without a crease "
        "(the profile is then a face, 'face@x,y,z')."))] = "free",
    end: Annotated[_End, Field(description="How it meets the last profile, the same way.")] = "free",
    start_length: Annotated[float, Field(ge=0.1, le=10, description="How far the start keeps its direction; 2 is twice as far as SolidWorks' own choice.")] = 1.0,
    end_length: Annotated[float, Field(ge=0.1, le=10, description="The same for the end.")] = 1.0,
) -> dict:
    """Lofted boss or cut between profiles (fairings, transitions, blade sections). start and end make it go on smoothly from a tube
    or fuselage: loft(profiles=['face@0,100,0', 'Sketch3'], start='tangent'); the angle left there is measured and returned."""
    if len(profiles) < 2:
        raise SwError("A loft needs at least two profiles.")
    shaped = _check_ends(closed, (start, end), (start_length, end_length))
    doc = SW.active("part")
    if doc.SketchManager.ActiveSketch is not None:
        doc.SketchManager.InsertSketch(True)
    if shaped:
        from .tools_surface import smooth_loft

        feat, angles = smooth_loft(doc, "lofted cut" if cut else "loft", profiles, guides or [], (start, end), (start_length, end_length))
        return {**result(doc, feat, "loft"), **angles}
    doc.ClearSelection2(True)
    for p in profiles:
        g.select(doc, _curve_ref(p), mark=1)
    for gd in guides or []:
        g.select(doc, _curve_ref(gd), mark=2)
    fm = doc.FeatureManager
    before = _last_feature(doc).Name
    if cut:
        f = fm.InsertCutBlend(closed, True, False, 1.0, 0, 0, False, 0.0, 0.0, 0, True, True)
    else:
        f = fm.InsertProtrusionBlend2(closed, True, False, 1.0, 0, 0, 1.0, 1.0, False, False, False, 0.0, 0.0, 0, True, True, True, 0)
    if f is not None:
        return result(doc, f, "loft")
    # The FeatureManager call rejects some profiles (single closed curves such as ellipses) that the
    # older ModelDoc2 call accepts; reselect and try it before giving up.
    doc.ClearSelection2(True)
    for p in profiles:
        g.select(doc, _curve_ref(p), mark=1)
    for gd in guides or []:
        g.select(doc, _curve_ref(gd), mark=2)
    if cut:
        doc.InsertCutBlend(closed)
    else:
        doc.InsertProtrusionBlend2(closed, True, False)
    return created_since(doc, before, "loft", "Profiles should not cross each other; give them the same number of segments where possible.")


# ------------------------------------------------------------------------------------------ dress-up


def _setback_corners(edges: list[Any], setback: list[dict[str, Any]]) -> list[tuple[Any, float]]:
    """The corners of the filleted edges that setback names, each with its distance (metres)."""
    out = []
    for i, sb in enumerate(setback):
        p = [mm(c) for c in sb.get("vertex") or []]
        if len(p) != 3 or not sb.get("distance") or float(sb["distance"]) <= 0:
            raise SwError(f"setback[{i}] needs vertex [x, y, z] and a distance above 0.")
        v = next((SW.cast(x, "IVertex") for e in edges for x in (e.GetStartVertex(), e.GetEndVertex())
                  if x is not None and math.dist(list(SW.cast(x, "IVertex").GetPoint())[:3], p) < 1e-5), None)
        if v is None:
            raise SwError(f"setback[{i}]: {sb['vertex']} is not a corner of the filleted edges.")
        out.append((v, mm(float(sb["distance"]))))
    return out


def _apply_setback(doc: Any, f: Any, setback: list[dict[str, Any]]) -> None:
    """Add setback corners to a constant fillet. SolidWorks only takes them with tangent propagation off."""
    refused = (f"SolidWorks refused the setback on {f.Name} (removed): each vertex needs three or more filleted edges, "
               "and the setback plus the radius must fit on the edges.")
    data = SW.cast(f.GetDefinition(), "ISimpleFilletFeatureData2")
    data.AccessSelections(doc, None)
    try:
        edges = SW.cast_all(data.Edges, "IEdge")
        verts = _setback_corners(edges, setback)  # the feature's own vertex objects
        data.SetSetbackVertices(_dispatch_array([v for v, _ in verts]))
        for v, dist in verts:
            got = data.GetSetbackVertexDistance(v)
            at = SW.cast_all(got[1], "IEdge") if isinstance(got, tuple) and len(got) > 1 and got[1] else edges
            data.SetSetbackVertexDistance(v, _dispatch_array(at), _doubles([dist] * len(at)))
    except BaseException:
        data.ReleaseSelectionAccess()
        raise
    _redefine(doc, f, data, refused)
    SW.rebuild(doc)
    if SW.cast(f.GetDefinition(), "ISimpleFilletFeatureData2").GetSetbackVerticesCount() != len(verts):
        raise SwError(refused)


def _swallowed(across: float) -> str:
    """The warning for a fillet that is wider than the flat face _fillet_overflow found, this many mm across."""
    return (f"The radius is wider than the flat face beside the edge ({across:.2f} mm across), so the fillet "
            "swallows that face instead of rounding the edge; check the radius.")


def _fillet_overflow(edges: list[Any], r: float) -> float | None:
    """Narrowest flat face beside a straight edge that a fillet of radius r would swallow (metres across, measured
    from the edge), or None when every face is wider than r."""
    worst = None
    for e in edges:
        e = SW.cast(e, "IEdge")
        curve = SW.cast(e.GetCurve(), "ICurve")
        a, b = e.GetStartVertex(), e.GetEndVertex()
        if not curve.IsLine() or a is None or b is None:
            continue
        p0, p1 = (list(SW.cast(v, "IVertex").GetPoint())[:3] for v in (a, b))
        d = [p1[i] - p0[i] for i in range(3)]
        n = math.sqrt(sum(c * c for c in d)) or 1.0
        d = [c / n for c in d]
        for f in e.GetTwoAdjacentFaces2() or []:
            f = SW.cast(f, "IFace2")
            if f is None or not SW.cast(f.GetSurface(), "ISurface").IsPlane():
                continue
            width = 0.0  # farthest the face reaches from the edge's line
            for fe in SW.cast_all(f.GetEdges() or [], "IEdge"):
                for v in (fe.GetStartVertex(), fe.GetEndVertex()):
                    if v is None:
                        continue
                    q = [list(SW.cast(v, "IVertex").GetPoint())[i] - p0[i] for i in range(3)]
                    t = sum(q[i] * d[i] for i in range(3))
                    width = max(width, math.sqrt(max(0.0, sum(c * c for c in q) - t * t)))
            if 0 < width < r - 1e-7 and (worst is None or width < worst):
                worst = width
    return to_mm(worst) if worst is not None else None


def _variable_overflow(edges: list[Any], ends: list[tuple[list[float], float]], points: list[tuple[int, list[float], float]]) -> float | None:
    """The same for a variable fillet, with the radii (mm) at its vertices and at its control points: each edge with its largest."""
    out = []
    for n, e in enumerate(edges):
        corners = [list(SW.cast(v, "IVertex").GetPoint())[:3] for v in (e.GetStartVertex(), e.GetEndVertex()) if v is not None]
        radii = [r for at, r in ends if any(math.dist(at, p) < 1e-7 for p in corners)] + [r for i, _, r in points if i == n]
        out.append(_fillet_overflow([e], mm(max(radii, default=0.0))))
    return min((w for w in out if w is not None), default=None)


def _with_tangent_edges(edges: list[Any]) -> list[Any]:
    """The edges, and those that run on from them without a corner, as tangent propagation takes them."""
    known = lambda e, others: any(SW.app.IsSame(e, x) == 1 for x in others)  # noqa: E731
    out, seen = list(edges), []
    for e in edges:
        if not known(e, seen):
            chain = SW.cast_all(e.GetTangentEdges() or [], "IEdge")  # all of the chain, not only the next edges
            seen += chain
            out += [n for n in chain if not known(n, edges) and not _is_smooth(n)]
    return out


def _is_smooth(edge: Any) -> bool:
    """Whether the two faces of an edge run into each other there, so that there is nothing to round."""
    faces = [SW.cast(f, "IFace2") for f in edge.GetTwoAdjacentFaces2() or [] if f is not None]
    if len(faces) != 2:
        return False
    p = _along(edge, 50.0)
    a, b = ([(-c if f.FaceInSurfaceSense() else c) for c in list(SW.cast(f.GetSurface(), "ISurface").EvaluateAtPoint(*p))[:3]] for f in faces)
    return math.dist(a, b) < 2e-3  # 0.1 degrees


def _along(edge: Any, percent: float) -> list[float]:
    """The point (m) of an edge this many percent of the way from its start to its end."""
    curve, prm = SW.cast(edge.GetCurve(), "ICurve"), SW.cast(edge.GetCurveParams3(), "ICurveParamData")
    (start, end), k = g.edge_ends(edge, prm), percent / 100
    if curve.IsLine():
        return [a + (b - a) * k for a, b in zip(start, end)]
    u0, u1 = prm.UMinValue, prm.UMaxValue
    for evaluate in (edge.Evaluate2, curve.Evaluate2):  # the curve can run against the edge
        first, last, there, back = (list(evaluate(u0 + (u1 - u0) * x, 0) or [])[:3] for x in (0.0, 1.0, k, 1 - k))
        if min(map(len, (first, last, there, back))) < 3:
            continue
        p = there if math.dist(first, start) <= math.dist(last, start) + 1e-9 else back  # its parameters can begin at the edge's end
        if (q := edge.GetClosestPointOn(*p)) is not None and math.dist(p, list(q)[:3]) < 1e-7:
            return p
    raise SwError("Could not find a point along the edge; give the point itself as at: [x, y, z].")


def _control_points(doc: Any, edges: list[Any], wanted: list[dict[str, Any]]) -> list[tuple[int, list[float], float]]:
    """The control points of a variable fillet: the number of the edge each is on, where (m) and its radius (mm), edge by
    edge, because SolidWorks takes the radii in the order in which the points are selected."""
    out = []
    for i, cp in enumerate(wanted):
        if unknown := set(cp) - {"at", "edge", "position", "radius"}:
            raise SwError(f"control_points[{i}] has no {', '.join(sorted(unknown))}: give at or edge and position, and radius.")
        r = float(cp.get("radius") or 0)
        if r <= 0 or ("at" in cp) == ("position" in cp):
            raise SwError(f"control_points[{i}] needs a radius above 0, and where it is: at [x, y, z] on a filleted edge, or edge and position (percent of the way from the edge's start to its end).")
        if "at" in cp:
            p = [mm(c) for c in cp["at"]]
            n, d = g._nearest(edges, p) if len(p) == 3 else (0, 1.0)
            if d > 1e-5:
                raise SwError(f"control_points[{i}]: {cp['at']} is not on the filleted edges; list_edges gives where they run.")
            p = list(edges[n].GetClosestPointOn(*p))[:3]
        else:
            if not 0 < float(cp["position"]) < 100:
                raise SwError(f"control_points[{i}]: position is a percentage between 0 and 100; the ends of an edge have the radii of radii or vertex_radii.")
            ref = _edges_from(doc, [cp["edge"]], None)[0] if cp.get("edge") else edges[0] if len(edges) == 1 else None
            n = next((k for k, e in enumerate(edges) if ref is not None and SW.app.IsSame(e, ref) == 1), None)
            if n is None:
                raise SwError(f"control_points[{i}]: " + (f"{cp['edge']} is not one of the filleted edges." if ref is not None else "say on which of the edges (edge='edge@x,y,z')."))
            p = _along(edges[n], float(cp["position"]))
        out.append((n, p, r))
    return sorted(out, key=lambda c: c[0])


def _control_points_now(doc: Any, feat: Any) -> list[dict[str, Any]]:
    """The control points a variable fillet has: how far along their edge, where that is, and their radii."""
    data = SW.cast(feat.GetDefinition(), "IVariableFilletFeatureData2")
    data.AccessSelections(doc, None)  # the edges are there only while it is open
    try:
        out = []
        for i in range(data.GetControlPointsCount()):
            r, percent, edge = data.GetControlPointRadiusAtIndex(i)
            at = _along(SW.cast(edge, "IEdge"), percent)
            out.append({"index": i, "at": [round(to_mm(c), 3) + 0.0 for c in at], "position": round(percent, 3), "radius": round(to_mm(r), 4)})
        return out
    finally:
        data.ReleaseSelectionAccess()


@tool(WRITES)
def fillet(
    radius: Annotated[float, Field(description="Radius in mm (constant and face fillets).")] = 0.0,
    edges: Annotated[list[str] | None, Field(description="Edges to round ('edge:N', 'edge@x,y,z'). Variable: one edge, or several with vertex_radii.")] = None,
    faces: Annotated[list[str] | None, Field(description="Constant: round every edge of these faces. Face fillet: the first face set. Full round: [side face, centre face, side face].")] = None,
    kind: Annotated[Literal["constant", "variable", "face", "full_round"], Field(description=(
        "constant: one radius on edges; variable: radius changing along one edge from radii[0] at its start to radii[1] at its end, "
        "or along a chain of connected edges with vertex_radii, and through control_points between them; "
        "face: blend between two face sets (faces and faces2) that need not share an edge; full_round: replace the centre face "
        "with a full round between two side faces (rib and boss ends). radii or vertex_radii set it to variable, faces2 to face."))] = "constant",
    radii: Annotated[list[float] | None, Field(description="Variable fillet: [radius at start, radius at end] in mm (list_edges gives the edge's start and end).")] = None,
    vertex_radii: Annotated[list[dict[str, Any]] | None, Field(description=(
        "Variable fillet along a chain of edges: the radius at every vertex of the chain, [{vertex: [x, y, z], radius: mm}] "
        "(the blend varies smoothly between them; fairings, transitions, cast blends).") )] = None,
    control_points: Annotated[list[dict[str, Any]] | None, Field(description=(
        "Variable fillet: the radius at points between the ends, [{at: [x, y, z], radius: mm}] with a point on an edge, or "
        "[{edge: 'edge@x,y,z', position: 25, radius: mm}] with the percentage of the way from the edge's start to its end (edge can be left out when there is one)."))] = None,
    transition: Annotated[Literal["smooth", "straight"], Field(description="Variable fillet: how the radius changes between two given ones, easing in and out (smooth) or evenly (straight).")] = "smooth",
    faces2: Annotated[list[str] | None, Field(description="Face fillet: the second face set.")] = None,
    distance2: Annotated[float | None, Field(description="Constant: makes an asymmetric fillet with legs radius and distance2 (mm).")] = None,
    conic_rho: Annotated[float | None, Field(gt=0, lt=1, description="Constant: conic profile with this rho instead of a circular arc (0.5 is a parabola, below is flatter, above is fuller).")] = None,
    tangent_propagation: Annotated[bool, Field(description="Go on along the edges that run on tangentially.")] = True,
    setback: Annotated[list[dict[str, Any]] | None, Field(description=(
        "Constant: setback corners where three or more filleted edges meet, [{vertex: [x, y, z], distance: mm}]; the blend "
        "starts that far back along each edge for a smoother corner (castings, machined pockets). SolidWorks takes them without tangent "
        "propagation, so with tangent_propagation the edges that run on tangentially are looked up now and added (edges_used)."))] = None,
) -> dict:
    """Fillets: constant radius on edges (optionally asymmetric, with a conic profile or setback corners), variable
    radius along an edge or chain of edges, face fillets between face sets, and full round fillets."""
    if kind == "constant" and (faces2 or radii or vertex_radii):  # these say which kind is meant
        kind = "face" if faces2 else "variable"
    if kind != "variable" and (control_points or transition != "smooth"):
        raise SwError(f"{'control_points' if control_points else 'transition'} goes with kind='variable'.")
    doc = SW.active("part")
    C = SW.C
    fm = doc.FeatureManager
    for name, value, kinds in (("edges", edges, ("constant", "variable")), ("faces", faces, ("constant", "face", "full_round")), ("faces2", faces2, ("face",)),
                               ("radii", radii, ("variable",)), ("vertex_radii", vertex_radii, ("variable",)), ("distance2", distance2, ("constant",)),
                               ("conic_rho", conic_rho, ("constant",)), ("setback", setback, ("constant",))):
        if value not in (None, []) and kind not in kinds:
            raise SwError(f"{name} does not go with a {kind.replace('_', ' ')} fillet, only with kind={' or '.join(map(repr, kinds))}; leave it out or make two fillets.")
    if radii and vertex_radii:
        raise SwError("Give radii for one edge or vertex_radii for a chain of them, not both.")

    def face_objs(refs: list[str] | None, what: str) -> list[Any]:
        out = []
        for r in refs or []:
            ref = g.resolve(doc, r)
            if ref.kind != "face":
                raise SwError(f"{what}: {r} is not a face.")
            out.append(ref.obj)
        return out

    if kind == "constant":
        if radius <= 0:
            raise SwError("Give a radius above 0.")
        data = SW.cast(fm.CreateDefinition(C.swFmFillet), "ISimpleFilletFeatureData2")
        data.Initialize(C.swConstRadiusFillet)
        data.DefaultRadius = mm(radius)
        if distance2 is not None:
            data.AsymmetricFillet = True
            data.DefaultDistance = mm(distance2)
        if conic_rho is not None:
            data.ConicTypeForCrossSectionProfile = C.swFeatureFilletConicRho
            data.DefaultConicRhoOrRadius = float(conic_rho)
        data.PropagateToTangentFaces = tangent_propagation and not setback
        edge_objs = _edges_from(doc, edges, faces)
        too_wide = _fillet_overflow(edge_objs, mm(max(radius, distance2 or 0)))
        given = len(edge_objs)
        if setback:
            _setback_corners(edge_objs, setback)  # a mistyped corner is told before anything is made
            if tangent_propagation:
                edge_objs = _with_tangent_edges(edge_objs)
        data.Edges = _dispatch_array(edge_objs)
        with _or_nothing(doc):
            out = result(doc, fm.CreateFeature(data), "fillet", "The radius may be too large for the adjacent faces.")
            if setback:
                made = g.feature_by_name(doc, out["feature"])
                _apply_setback(doc, made, setback)
                out = result(doc, made, "fillet")
                out["setback"] = setback
                out["edges_used"] = len(edge_objs)
                if len(edge_objs) > given:
                    out["note"] = (f"{len(edge_objs) - given} edges that run on tangentially were added to the {given} given. The set is fixed now: "
                                   "edges that join the chain later are not rounded with it (tangent_propagation=false takes the given edges only).")
        if too_wide:
            out["warning"] = _swallowed(too_wide)
        return out
    # variable, face and full round fillets go through FeatureFillet3 with the selection marks it expects
    before = _volume(doc)
    doc.ClearSelection2(True)
    radii_arr = point_arr = too_wide = None
    chain_verts: list[tuple[list[float], Any, float]] = []
    points: list[tuple[int, list[float], float]] = []
    if kind == "variable":
        if vertex_radii:
            if not edges:
                raise SwError("A variable fillet needs its edges.")
            edge_objs = _edges_from(doc, edges, None)
            verts: list[tuple[list[float], Any]] = []
            for e in edge_objs:
                for v in (SW.cast(e, "IEdge").GetStartVertex(), SW.cast(e, "IEdge").GetEndVertex()):
                    if v is not None:
                        pt = list(SW.cast(v, "IVertex").GetPoint())[:3]
                        if all(math.dist(pt, q) > 1e-7 for q, _ in verts):
                            verts.append((pt, v))
            for pt, v in verts:  # every vertex of the chain needs its radius
                got = [vr for vr in vertex_radii if math.dist([mm(c) for c in vr.get("vertex", [])] or [1e9] * 3, pt) < mm(0.05)]
                if not got:
                    raise SwError(f"vertex_radii has no radius for the chain vertex at {[round(to_mm(c), 3) for c in pt]}; "
                                  f"the chain's vertices are {[[round(to_mm(c), 3) for c in q] for q, _ in verts]}.")
                r = float(got[0].get("radius", 0))
                if r <= 0:
                    raise SwError("Every vertex radius must be above 0.")
                chain_verts.append((pt, v, r))
            for e in edge_objs:
                SW.cast(e, "IEntity").Select4(True, None)
            radius = chain_verts[0][2]
            ftyp, radii_arr = C.swFeatureFilletType_VariableRadius, _doubles([mm(radius)] * len(chain_verts))
        else:
            if not edges or len(edges) != 1 or not radii or len(radii) != 2 or min(radii) <= 0:
                raise SwError("A variable fillet needs one edge and radii=[start, end], both above 0, or edges with vertex_radii.")
            edge_objs = _edges_from(doc, edges, None)
            chain_verts = [(list(SW.cast(v, "IVertex").GetPoint())[:3], v, r) for v, r in zip((edge_objs[0].GetStartVertex(), edge_objs[0].GetEndVertex()), radii) if v is not None]
            SW.cast(edge_objs[0], "IEntity").Select4(True, None)
            radius, ftyp, radii_arr = radii[0], C.swFeatureFilletType_VariableRadius, _doubles([mm(radii[0]), mm(radii[1])])
        if control_points:
            points = _control_points(doc, edge_objs, control_points)
            if missed := [p for _, p, _ in points if not doc.Extension.SelectByID2("", "POINTREF", *p, True, 256, None, 0)]:
                doc.ClearSelection2(True)
                raise SwError(f"SolidWorks could not pick the edge at {[[round(to_mm(c), 3) for c in p] for p in missed]}; put the control points somewhere else on it.")
            point_arr = _doubles([mm(r) for _, _, r in points])
        too_wide = _variable_overflow(edge_objs, [(at, r) for at, _, r in chain_verts], points)  # now: the fillet takes the edges away
    elif kind == "face":
        a, b = face_objs(faces, "faces"), face_objs(faces2, "faces2")
        if not a or not b or radius <= 0:
            raise SwError("A face fillet needs faces (first set), faces2 (second set) and a radius.")
        for f in a:
            g.Ref(f, "face", "face set 1").select(doc, mark=2)
        for f in b:
            g.Ref(f, "face", "face set 2").select(doc, mark=4)
        ftyp = C.swFeatureFilletType_Face
    else:
        fs = face_objs(faces, "faces")
        if len(fs) != 3:
            raise SwError("A full round fillet needs faces=[side face, centre face, side face].")
        for f, mark in zip(fs, (2, 512, 4)):
            g.Ref(f, "face", "full round face").select(doc, mark=mark)
        radius, ftyp = 0.001, C.swFeatureFilletType_FullRound
    opts = (C.swFeatureFilletPropagate if tangent_propagation else 0) | (C.swFeatureFilletVarRadiusType if transition == "straight" else 0)
    what = f"{kind.replace('_', ' ')} fillet"
    with _or_nothing(doc):
        f = fm.FeatureFillet3(opts, mm(radius), 0.0, 0.0, ftyp, C.swFilletOverFlowType_Default, 0, radii_arr, None, None, None, point_arr, None, None)
        out = result(doc, f, what, "The radius may be too large for the adjacent faces.")
        if chain_verts:
            feat = g.feature_by_name(doc, out["feature"])
            ends = [{"vertex": [round(to_mm(c), 3) + 0.0 for c in pt], "radius": r} for pt, _, r in chain_verts]
            if vertex_radii or _other_radii(_vertex_radii_now(doc, feat), ends):
                _set_vertex_radii(doc, feat, len(edges or []), chain_verts)
                out = result(doc, feat, what)
            out["vertex_radii"] = ends
        if points:
            out["control_points"] = _control_points_now(doc, g.feature_by_name(doc, out["feature"]))
            want = [([to_mm(c) for c in p], r) for _, p, r in points]
            if len(want) != len(out["control_points"]) or any(not any(math.dist(p, c["at"]) < 0.02 and abs(r - c["radius"]) < 1e-3 for c in out["control_points"]) for p, r in want):
                raise SwError(f"The control points came out as {out['control_points']}, not as given, so the fillet was removed again.")
        if before is not None and out.get("volume_mm3") == before:
            raise SwError(f"The {what} did not change the part; check the faces (sides and centre for a full round) and the radius.")
    if too_wide:
        out["warning"] = _swallowed(too_wide)
    return out


def _fillet_vertices(data: Any, n_edges: int) -> list[tuple[list[float], Any]]:
    """The vertices of a variable fillet's edges as the feature holds them, with where they are (m)."""
    own = []
    for i in range(n_edges):
        e = SW.cast(data.GetFilletEdgeAtIndex(i), "IEdge")
        for v in (e.GetStartVertex(), e.GetEndVertex()) if e is not None else ():
            if v is not None:
                own.append((list(SW.cast(v, "IVertex").GetPoint())[:3], v))
    return own


def _set_vertex_radii(doc: Any, feat: Any, n_edges: int, chain: list[tuple[list[float], Any, float]]) -> None:
    """Set each vertex's radius on a variable fillet itself: SolidWorks orders the radii it is created with its own way."""
    data = SW.cast(feat.GetDefinition(), "IVariableFilletFeatureData2")
    data.AccessSelections(doc, None)
    try:
        own = _fillet_vertices(data, n_edges)  # matched to the given ones by position
        verts = [(min(own, key=lambda o, pt=pt: math.dist(o[0], pt))[1] if own else v, r) for pt, v, r in chain]
        for v, r in verts:
            data.SetRadius(v, mm(r))
    except BaseException:
        data.ReleaseSelectionAccess()
        raise
    _redefine(doc, feat, data, "SolidWorks rejected the vertex radii; a radius may be too large for the faces there. Nothing was changed.")
    SW.rebuild(doc)
    data = SW.cast(feat.GetDefinition(), "IVariableFilletFeatureData2")
    data.AccessSelections(doc, None)
    try:
        got = [round(to_mm(data.GetRadius(v)), 4) for v, _ in verts]
    finally:
        data.ReleaseSelectionAccess()
    if any(abs(a - r) > 1e-3 for a, (_, r) in zip(got, verts)):
        raise SwError(f"The vertex radii came out as {got}, not as given, so the fillet was removed again.")


@tool(WRITES)
def chamfer(
    distance: Annotated[float, Field(description="Chamfer distance in mm.")],
    edges: Annotated[list[str] | None, Field(description="Edges to chamfer.")] = None,
    faces: Annotated[list[str] | None, Field(description="Chamfer every edge of these faces.")] = None,
    angle: Annotated[float | None, Field(description="Angle in degrees for a distance x angle chamfer (default 45).")] = 45.0,
    distance2: Annotated[float | None, Field(description="Second distance for a distance x distance chamfer (overrides angle).")] = None,
    flip: Annotated[bool, Field(description="Swap the two faces, when the sides of the chamfer differ (an angle other than 45, or distance2).")] = False,
) -> dict:
    """Edge chamfer: distance x angle, or distance x distance."""
    doc = SW.active("part")
    C = SW.C
    targets = _edges_from(doc, edges, faces)
    doc.ClearSelection2(True)
    for e in targets:
        SW.cast(e, "IEntity").Select4(True, None)
    opts = C.swFeatureChamferTangentPropagation | (C.swFeatureChamferFlipDirection if flip else 0)
    if distance2 is not None:
        f = doc.FeatureManager.InsertFeatureChamfer(opts, C.swChamferDistanceDistance, mm(distance), 0.0, mm(distance2), 0, 0, 0)
    else:
        f = doc.FeatureManager.InsertFeatureChamfer(opts, C.swChamferAngleDistance, mm(distance), rad(angle or 45.0), 0.0, 0, 0, 0)
    return result(doc, f, "chamfer")


@tool(WRITES)
def shell(
    thickness: Annotated[float, Field(description="Wall thickness in mm.")],
    remove_faces: Annotated[list[str] | None, Field(description="Faces to open up; omit for a closed hollow body.")] = None,
    outward: Annotated[bool, Field(description="Add the wall on the outside, so that the solid becomes the hollow and the outside grows.")] = False,
) -> dict:
    """Hollow the part with a uniform wall."""
    doc = SW.active("part")
    doc.ClearSelection2(True)
    for r in remove_faces or []:
        g.select(doc, r, mark=1)
    before = _last_feature(doc).Name
    doc.InsertFeatureShell(mm(thickness), outward)
    return created_since(doc, before, "shell", "The wall may be thicker than the smallest local radius of curvature.")


@tool(WRITES)
def rib(
    thickness: Annotated[float, Field(gt=0, description="Thickness in mm, all of it (side='both' puts half on either side of the sketch).")],
    sketch: Annotated[str | None, Field(description="Sketch with the rib's open outline, e.g. one line from wall to wall; ends that stop short are extended to the walls. Default is the latest sketch.")] = None,
    side: Annotated[Literal["both", "one", "other"], Field(description="Where the thickness goes: both sides of the sketch plane, one: all to the side its normal points to (sketch X cross Y), other: all to the opposite side. With direction='normal': of the lines, within the sketch plane.")] = "both",
    draft: Annotated[float, Field(ge=0, lt=45, description="Draft angle of either side in degrees (cast and moulded parts): thickness is then the one at the sketch line, and the rib gets thicker towards its root.")] = 0.0,
    direction: Annotated[Literal["in_plane", "normal"], Field(description=(
        "in_plane: the material fills from the line to the walls within the sketch plane (a gusset between two walls); normal: from the "
        "sketch plane down to what is below it (a grid of ribs in a tray, drawn as lines on a plane at their top)."))] = "in_plane",
    reverse: Annotated[bool, Field(description="Fill the other side of the line (in_plane), or go the other way from the sketch plane (normal).")] = False,
) -> dict:
    """Rib: a thin wall that stiffens the walls and floors it runs into, from an open sketch line. It follows when those walls move."""
    doc = SW.active("part")
    name = _select_sketch(doc, sketch)
    before, start = _volume(doc) or 0.0, _last_feature(doc).Name
    for turned in (False, True):  # SolidWorks makes nothing, or an empty rib, when there are no walls on the side it fills
        if turned:
            _select_sketch(doc, name)
        doc.FeatureManager.InsertRib(side == "both", side == "other", mm(thickness), 0, reverse != turned, draft > 0, draft > 0, rad(draft), direction == "normal", False)
        f = _last_feature(doc)
        if f.Name == start:
            continue
        if feature_error(f) is None and (_volume(doc) or 0.0) > before + 1e-3:
            break
        _discard_keeping_sketch(doc, f)
    else:
        raise SwError(f"SolidWorks could not make the rib. {name} must be an open outline whose ends, extended along their own direction, meet walls of the part"
                      + (", with a floor or wall below all of it." if direction == "normal" else ", on a plane that runs through these walls."))
    out = result(doc, f, "rib")
    out["added_mm3"] = round(out["volume_mm3"] - before, 3)
    if turned:
        out["note"] = f"There were no walls to meet with reverse={str(reverse).lower()}, so the rib goes the other way."
    return out


@tool(WRITES)
def dome(
    face: Annotated[str, Field(description="Face to put the dome on ('face@x,y,z'), usually a flat one.")],
    height: Annotated[float, Field(gt=0, description="Height of the dome above the middle of the face, mm.")],
    concave: Annotated[bool, Field(description="Hollow the face out instead.")] = False,
    elliptical: Annotated[bool, Field(description="Round and elliptical faces: half an ellipsoid, which leaves the rim square to the face (tank ends), instead of a shallow cap.")] = False,
) -> dict:
    """Dome on a face, over its whole outline (pressure caps, buttons, bosses). SolidWorks makes it as a spline surface: on a round face
    it is within 0.02 % of the volume of the spherical cap or half ellipsoid, but not exactly one."""
    doc = SW.active("part")
    ref = g.resolve(doc, face)
    if ref.kind != "face":
        raise SwError(f"{face} is not a face.")
    before, start = _volume(doc) or 0.0, _last_feature(doc).Name
    doc.ClearSelection2(True)
    ref.select(doc, mark=1)
    with _or_nothing(doc):
        doc.InsertDome(mm(height), concave, elliptical)
        out = created_since(doc, start, "dome", "The face must be one that can bulge as a whole; elliptical needs a round or elliptical face.")
        out["added_mm3"] = round(out["volume_mm3"] - before, 3)
        if (out["added_mm3"] >= 0) if concave else (out["added_mm3"] <= 0):
            raise SwError(f"The dome changed the volume by {out['added_mm3']:g} mm3, so it was taken out again: "
                          + ("the part must be deeper than height below the face." if concave else "check the face and the height."))
    return out


@tool(WRITES)
def draft(
    angle: Annotated[float, Field(description="Draft angle in degrees.")],
    neutral: Annotated[str, Field(description="Neutral plane or face.")],
    faces: Annotated[list[str], Field(description="Faces to draft.")],
    reverse: Annotated[bool, Field(description=(
        "Lean the faces the other way. By default the part narrows in the direction of the neutral plane's normal (a block on plane:Top gets "
        "narrower upwards), and that of a neutral face points out of the part: away from it, a block gets wider and a pocket narrower."))] = False,
) -> dict:
    """Neutral-plane draft on faces (castings, forgings, moulded parts). volume_change_mm3 tells which way it went: above 0 when material was added."""
    doc = SW.active("part")
    before = _volume(doc)
    doc.ClearSelection2(True)
    g.select(doc, neutral, mark=1)
    for r in faces:
        g.select(doc, r, mark=2)
    f = doc.FeatureManager.InsertMultiFaceDraft(rad(angle), reverse, False, 0, False, False)
    out = result(doc, f, "draft")
    if before is not None and "volume_mm3" in out:
        out["volume_change_mm3"] = round(out["volume_mm3"] - before, 3)
    return out


# ------------------------------------------------------------------------------------------ holes

_FASTENERS = {
    "iso": {"clearance": "ISOScrewClearances", "drill": "ISODrillSizes", "tap_drill": "ISOTapDrills", "dowel": "ISODowelHole",
            "socket_head": "ISOSocketHeadCap", "hex_bolt": "ISOHexBolt", "flat_head": "ISOSocketCTSKFlatHead", "tapped": "ISOTappedHole"},
    "ansi_metric": {"clearance": "AnsiMetricScrewClearances", "drill": "AnsiMetricDrillSizes", "tap_drill": "AnsiMetricTapDrills",
                    "dowel": "AnsiMetricDowelHole", "socket_head": "AnsiMetricSocketHeadCapScrew", "hex_bolt": "AnsiMetricHexBolt",
                    "flat_head": "AnsiMetricFlatHead82", "tapped": "AnsiMetricTappedHole", "bottoming_tapped": "AnsiMetricBottomingTappedHole"},
    "ansi_inch": {"clearance": "AnsiInchScrewClearances", "drill": "AnsiInchFractionalDrillSizes", "number_drill": "AnsiInchNumberDrillSizes",
                  "letter_drill": "AnsiInchLetterDrillSizes", "all_drill": "AnsiInchAllDrillSizes", "tap_drill": "AnsiInchTapDrills",
                  "dowel": "AnsiInchDowelHole", "socket_head": "AnsiInchSocketCapScrew", "hex_bolt": "AnsiInchHexBolt",
                  "flat_head": "AnsiInchFlatHead82", "flat_head_100": "AnsiInchFlatHead100", "tapped": "AnsiInchTappedHole",
                  "bottoming_tapped": "AnsiInchBottomingTappedHole"},
}
_DEFAULT_FASTENER = {"simple": "clearance", "counterbore": "socket_head", "countersink": "flat_head", "tapped": "tapped"}
_STANDARD = {"iso": "swStandardISO", "ansi_metric": "swStandardAnsiMetric", "ansi_inch": "swStandardAnsiInch"}
_HOLE_TYPE = {"simple": "swWzdHole", "counterbore": "swWzdCounterBore", "countersink": "swWzdCounterSink", "tapped": "swWzdTap"}
_FIT = {"close": 0, "normal": 1, "loose": 2}
_DRILL_ANGLE = math.radians(118)
# a hole's definition keeps a measure under one name for each hole type and end; the others are 0 or refuse to be read
_HOLE_DIAMETER = ("HoleDiameter", "ThruHoleDiameter", "TapDrillDiameter", "ThruTapDrillDiameter")
_HOLE_DEPTH = ("HoleDepth", "ThruHoleDepth", "TapDrillDepth", "ThruTapDrillDepth")


def _hole_data(f: Any) -> Any:
    return SW.cast(f.GetDefinition(), "IWizardHoleFeatureData2")


def _used(data: Any, names: tuple[str, ...]) -> list[str]:
    """Those of `names` under which this hole keeps its measure."""
    out = []
    for n in names:
        try:
            if getattr(data, n) > 0:
                out.append(n)
        except Exception:
            pass
    return out


def _first_used(data: Any, names: tuple[str, ...]) -> str | None:
    """The first of `names` under which this hole keeps its measure. The later ones are not read: SolidWorks fails inside
    (an access violation, which it survives) when a definition without a feature is asked for its tap drill."""
    return next((n for n in names if _used(data, (n,))), None)


def _hole_measure(data: Any, names: tuple[str, ...]) -> float | None:
    """The drilled diameter or depth of a hole's definition, mm."""
    name = _first_used(data, names)
    return round(to_mm(getattr(data, name)), 4) if name else None


def _drill_size(size: str) -> tuple[float | None, list[str]]:
    """The diameter (mm) a drill size names, and the spellings SolidWorks may know it by. Its tables write whole sizes with a
    decimal ('Ø4.0', 'Ø10.0'), and 'Ø4' is then quietly taken as Ø0.4; but on some curved faces only 'Ø4' works. So whoever
    uses a spelling compares the diameter that comes of it."""
    m = re.fullmatch(r"[Øø⌀]\s*(\d+(?:\.\d+)?)", size.strip())
    if m is None:
        return None, [size]
    want = float(m.group(1))
    return want, list(dict.fromkeys([f"Ø{want:g}" + ("" if "." in f"{want:g}" else ".0"), f"Ø{want:g}", f"Ø{want:.2f}"]))


def _is_size(data: Any, want: float | None) -> bool:
    return want is None or abs((_hole_measure(data, _HOLE_DIAMETER) or 0) - want) < 1e-3


def _placement_sketch(feat: Any) -> tuple[Any, Any]:
    """The hole's position sketch: the sub-sketch with points and no segments."""
    sub = SW.cast(feat.GetFirstSubFeature(), "IFeature")
    while sub is not None:
        if sub.GetTypeName2() in ("ProfileFeature", "3DProfileFeature"):
            sk = SW.cast(sub.GetSpecificFeature2(), "ISketch")
            if sk is not None and not sk.GetSketchSegments() and sk.GetSketchPoints2():
                return sub, sk
        sub = SW.cast(sub.GetNextSubFeature(), "IFeature")
    raise SwError("Could not find the hole position sketch to place the holes exactly.")


def _place_on_curved(doc: Any, feat: Any, sub: Any, sk: Any, p: list[float], raw: list[float]) -> None:
    """Move the 3D placement point of a hole on a curved face to `p` and check the hole is drilled there,
    square to the surface."""
    doc.ClearSelection2(True)
    sub.Select2(False, 0)
    doc.EditSketch()
    sm = doc.SketchManager
    sm.AddToDB = True
    try:
        SW.cast(sk.GetSketchPoints2()[0], "ISketchPoint").SetCoords(*p)
    finally:
        sm.AddToDB = False
        sm.InsertSketch(True)
    SW.rebuild(doc)
    placed = False
    for f in g.faces(doc):
        ff = f.GetFeature()
        surf = SW.cast(f.GetSurface(), "ISurface")
        if ff is None or SW.cast(ff, "IFeature").Name != feat.Name or not surf.IsCylinder():
            continue
        cp = list(surf.CylinderParams)
        o, a = cp[0:3], cp[3:6]
        d = [p[i] - o[i] for i in range(3)]
        t = sum(d[i] * a[i] for i in range(3))
        if math.dist(p, [o[i] + a[i] * t for i in range(3)]) < 1e-5:
            placed = True
            break
    if not placed:
        raise SwError(f"The hole at {raw} did not end up on that point of the curved face. Nothing was created.")


def _place_on_plane(doc: Any, sub: Any, sk: Any, pts: list[list[float]], positions: list[list[float]]) -> None:
    """Move the placement point of a hole on a flat face to the first of `pts` and add the rest."""
    frame = SketchFrame(sk)
    off_plane = [raw for p, raw in zip(pts, positions) if abs(frame.to_sketch(p)[2]) > 1e-6]
    if off_plane:
        raise SwError(f"Hole Wizard placed the holes on a different face than requested; positions {off_plane} are not on its plane. "
                      "Nothing was created. Pass face= explicitly.")
    doc.ClearSelection2(True)
    sub.Select2(False, 0)
    doc.EditSketch()
    sm = doc.SketchManager
    sm.AddToDB = True
    try:
        first = SW.cast(sk.GetSketchPoints2()[0], "ISketchPoint")
        q = frame.to_sketch(pts[0])
        first.SetCoords(q[0], q[1], 0.0)
        for p in pts[1:]:
            q = frame.to_sketch(p)
            sm.CreatePoint(q[0], q[1], 0.0)
    finally:
        sm.AddToDB = False
        sm.InsertSketch(True)
    SW.rebuild(doc)


_TRIAL_STAYED = "SolidWorks would not take back the hole that was made only to read the table's diameter."
_NOT_AT_NEXT = ("SolidWorks did not let the hole end at the next face, so nothing was created. "
                "Cut it from a sketched circle instead: extrude(cut=true, end='up_to_next').")


def _face_at(p: list[float]) -> str:
    """The reference of the face at a point (m)."""
    return "face@" + ",".join(f"{to_mm(c):.6f}" for c in p)


def _outer_normal(face: Any, p: list[float]) -> list[float]:
    """The way a face looks at p (m), out of its body; zeros at the tip of a cone or of a turned free form, where SolidWorks tells none."""
    s = SW.cast(face.GetSurface(), "ISurface")
    if s.IsPlane():
        return list(face.Normal)[:3]
    n = s.EvaluateAtPoint(*p) or [0.0] * 3
    return [(-c if face.FaceInSurfaceSense() else c) for c in list(n)[:3]]


def _leaving(bodies: list[Any], q: list[float], way: list[float]) -> list[Any]:
    """The faces at q (m) through which something that goes along `way` leaves these bodies. A body that only touches there begins
    behind it, so its face looks the other way. A tip counts: that of another hole, which the drill meets head-on."""
    near = [f for b in bodies for f in SW.cast_all(b.GetFaces(), "IFace2") if (n := f.GetClosestPointOn(*q)) is not None and math.dist(q, list(n)[:3]) < 1e-6]
    return [f for f in near if not any(n := _outer_normal(f, q)) or sum(a * b for a, b in zip(n, way)) > 1e-6]


def _way_out(doc: Any, face: Any, p: list[float], raw: list[float]) -> tuple[tuple, Any]:
    """Where a drill that goes into a face at p (m), square to it, comes out of the body first: a point in the material just under
    p, the direction, the place, and those where it would meet the body again; and the face at that place."""
    from .tools_surface import _LIFT, _hits

    way = [-c for c in _outer_normal(face, p)]
    base = [a + _LIFT * b for a, b in zip(p, way)]
    own = [SW.cast(face.GetBody(), "IBody2")]
    met = sorted((q for _, q in _hits(doc, own, [base], [way])), key=lambda q: math.dist(q, base))
    for k, q in enumerate(met):
        # while the faces of a deleted countersink are still held, rays meet its cone too, where there is nothing any more
        out = _leaving(own, q, way)
        if any(not _same_surface(_surface_of(f), _surface_of(out[0])) for f in out[1:]):
            raise SwError(f"A drill at {raw} comes out on an edge, where two faces meet, so there is no one face for the hole to end at. Give depth instead, or move it.")
        if out:
            return (base, way, q, met[k + 1:]), out[0]
        if _leaving(own, q, [-c for c in way]):  # it cannot go in again before it came out
            break
    raise SwError(f"It could not be told where a drill at {raw} comes out. Give depth instead, or leave out end to go through everything.")


def _depth_through(doc: Any, leaves: Any, out: tuple, r: float) -> float:
    """How deep (m) a drill of radius r must go to come out of a curved face all round, `out` being its way as _way_out gives it.
    Refused when part of it comes out elsewhere, or its tip would reach what is behind."""
    from .tools_surface import _LIFT, _cross, _hits

    base, way, at, _ = out
    flat = min(range(3), key=lambda k: abs(way[k]))
    u = _cross(way, [float(k == flat) for k in range(3)])
    u = [c / math.hypot(*u) for c in u]
    v = _cross(way, u)
    turns = [math.radians(5 * k) for k in range(72)]
    starts = [base, *([b + r * (math.cos(t) * x + math.sin(t) * y) for b, x, y in zip(base, u, v)] for t in turns)]
    deep = lambda q: sum((a - b) * w for a, b, w in zip(q, base, way)) + _LIFT
    body, surface = SW.cast(leaves.GetBody(), "IBody2"), _surface_of(leaves)
    parts = [f for f in SW.cast_all(body.GetFaces(), "IFace2") if _same_surface(_surface_of(f), surface)] or [leaves]  # a bore from a STEP file comes in halves
    met: list[list[tuple[float, bool]]] = [[] for _ in starts]
    for n, q in _hits(doc, [body], starts, [way] * len(starts)):
        met[n].append((deep(q), any((near := f.GetClosestPointOn(*q)) is not None and math.dist(q, list(near)[:3]) < 1e-6 for f in parts)))
    ends, behind = [], []
    for places in met:
        own = [d for d, on in places if on]  # a tube is left where the ray meets its inside first, and entered again there
        if not own:
            raise SwError("The face where the drill comes out is curved, and part of the drill comes out beside it, so it could not be told how deep "
                          "the hole must go. Nothing was created; give depth instead.")
        ends.append(min(own, key=lambda d: abs(d - deep(at))))
        behind += [d for d, _ in places if d > ends[-1] + 1e-6]
    # between two rays it is hardly deeper; then on to the next 0.01 mm, so that no skin is left
    depth = (math.floor((max(ends) + 0.002 * (max(ends) - min(ends))) * 1e5) + 1) / 1e5
    others = [b for b in g.bodies(doc) if b.Name != body.Name]
    touched = [d for n, q in _hits(doc, others, starts, [way] * len(starts)) if (d := deep(q)) > ends[n] - 1e-6] if others else []  # one that touches begins at the end
    tip = depth + r / math.tan(_DRILL_ANGLE / 2)
    for what, places in (("another body", touched), ("more of the same body", behind)):
        if (begins := min(places, default=math.inf)) <= tip:
            raise SwError(f"The hole comes out of a curved face, where the Hole Wizard makes only a blind one, and its tip would go {to_mm(tip):.2f} mm deep into "
                          f"{what}, which begins at {to_mm(begins):.2f} mm. Nothing was created. Cut it from a sketched circle on a plane instead: "
                          "extrude(cut=true, bodies=['body:Name']) has no tip and cuts one body only.")
    return depth


def _stop_at_next(doc: Any, feat: Any, outs: list[tuple], stop: tuple) -> None:
    """Let a through hole end at the flat face where its drill first comes out, `stop` as _surface_of gives it. The Hole Wizard has
    an end of that name as well, and says that it took it, but then drills through everything."""
    from .tools_surface import _hits

    C = SW.C
    data = _hole_data(feat)
    if not data.AccessSelections(doc, None):  # before the hole, so that the face is whole
        raise SwError("SolidWorks would not open the hole to let it end at the next face, so nothing was created. Give depth instead.")
    ok = False
    try:
        data.EndCondition = C.swEndCondUpToSurface
        face = next((f for f in _leaving(g.bodies(doc), outs[0][2], outs[0][1]) if _same_surface(_surface_of(f), stop)), None)
        if face is not None:
            data.SetEndConditionReference(face)
            ok = feat.ModifyDefinition(data, doc, None)
    finally:
        if not ok:
            data.ReleaseSelectionAccess()
    now: dict[int, list[list[float]]] = {}
    for n, q in _hits(doc, g.bodies(doc), [o[0] for o in outs], [o[1] for o in outs]):
        now.setdefault(n, []).append(q)
    gone = any(not any(math.dist(q, x) < 1e-6 for x in now.get(n, ())) for n, (*_, behind) in enumerate(outs) for q in behind)
    if not ok or gone or _hole_data(feat).EndCondition != C.swEndCondUpToSurface:
        raise SwError(_NOT_AT_NEXT)
    left = (stop[0], stop[1], [-c for c in stop[2]], stop[3])  # the bottom of a hole in the plane of the face it is to come out of
    if stuck := next((f for f in SW.cast_all(feat.GetFaces(), "IFace2") if _same_surface(_surface_of(f), left)), None):
        at = min((o[2] for o in outs), key=lambda q: math.dist(q, list(stuck.GetClosestPointOn(*q))[:3]))
        raise SwError(f"Where the drill comes out at {[round(to_mm(c), 3) + 0.0 for c in at]} the wall is thicker under one side of it than under its middle (a fillet or a step "
                      "behind it), so the hole would stay partly closed. Nothing was created. Give depth instead, enough to come out all round, or move it.")


def _floors(feat: Any, data: Any) -> int:
    """How many bottoms the holes of a feature have: cones of the drill's angle, each once in however many pieces a bore across cuts
    it, or flat faces where the drill has no angle. A hole that comes out of the body all round has none."""
    tip = data.DrillAngle
    surfaces = [SW.cast(f.GetSurface(), "ISurface") for f in SW.cast_all(feat.GetFaces(), "IFace2")]
    if tip > 0:
        return len({tuple(round(c, 6) for c in s.ConeParams[:3]) for s in surfaces if s.IsCone() and abs(2 * s.ConeParams[7] - tip) < 1e-4})
    return sum(s.IsPlane() for s in surfaces)


def _own_hole_sizes(feat: Any, countersunk: bool, diameter: float | None, head_diameter: float | None, head_angle: float | None) -> str | None:
    """What a hole has instead of the sizes asked for, read from its walls; None when it has them."""
    faces = [(f, SW.cast(f.GetSurface(), "ISurface")) for f in SW.cast_all(feat.GetFaces(), "IFace2")]
    round_ones = sorted({round(2 * to_mm(s.CylinderParams[6]), 4) for _, s in faces if s.IsCylinder()})
    cones = sorted({round(2 * math.degrees(s.ConeParams[7]), 3) for _, s in faces if s.IsCone()})
    for want in (diameter, None if countersunk else head_diameter):
        if want is not None and not any(abs(want - d) < 1e-3 for d in round_ones):
            return f"walls of Ø{', Ø'.join(f'{d:g}' for d in round_ones) or '-'} instead of Ø{want:g}"
    if head_angle is not None and not any(abs(head_angle - a) < 0.01 for a in cones):
        return f"cones of {', '.join(f'{a:g}' for a in cones) or 'no'} degrees instead of {head_angle:g}"
    if countersunk and head_diameter is not None:  # its rim is a circle only in a flat face; in a round one it is not measured
        edges = [e for f, s in faces if s.IsCone() for e in SW.cast_all(f.GetEdges() or [], "IEdge")]  # a curve is gone as soon as its edge is
        rims = sorted({round(2 * to_mm(c.CircleParams[6]), 4) for e in edges if (c := SW.cast(e.GetCurve(), "ICurve")).IsCircle()})
        if len(rims) > 1 and not any(abs(head_diameter - d) < 1e-3 for d in rims):
            return f"a head of Ø{rims[-1]:g} instead of Ø{head_diameter:g}"
    return None


@tool(WRITES)
def hole(
    size: Annotated[str, Field(description="Fastener or drill size from the Hole Wizard tables, e.g. 'M6', 'M5', '#10', '1/4', '1/4-20', 'Ø6.6'.")],
    positions: Annotated[list[list[float]], Field(description="Hole centres [[x, y, z], ...] in model mm on planar or curved faces (radial holes in tubes and shafts are drilled square to the surface); positions on different faces, and each position on a curved face, give their own hole feature. Placed exactly.")],
    kind: Annotated[Literal["simple", "counterbore", "countersink", "tapped"], Field(description="Hole type.")] = "simple",
    standard: Annotated[Literal["iso", "ansi_metric", "ansi_inch"], Field(description="Hole standard.")] = "iso",
    fastener: Annotated[str | None, Field(description="Fastener/hole table. Defaults: simple=clearance (drill for a size with Ø), counterbore=socket_head, countersink=flat_head, tapped=tapped. Others: drill, tap_drill, dowel, hex_bolt, bottoming_tapped; ansi_inch also number_drill, letter_drill, all_drill, flat_head_100 (100 degree aerospace countersink).")] = None,
    face: Annotated[str | None, Field(description="Face to drill; default is the face under the first position.")] = None,
    depth: Annotated[float | None, Field(description="Hole (or tap drill) depth in mm; omit for through all.")] = None,
    thread_depth: Annotated[float | None, Field(description="Tapped holes: thread depth in mm (default: from the standard in a blind hole, all the way in a through one).")] = None,
    fit: Annotated[Literal["close", "normal", "loose"], Field(description="Clearance fit for clearance, counterbore and countersink holes.")] = "normal",
    cosmetic_thread: Annotated[bool, Field(description="Tapped holes: add a cosmetic thread with callout.")] = True,
    diameter: Annotated[float | None, Field(gt=0, description="A drilled diameter of your own in mm instead of the table's, not for tapped holes: size='M6', diameter=7.3.")] = None,
    head_diameter: Annotated[float | None, Field(gt=0, description="Counterbore, countersink: head diameter in mm instead of the table's.")] = None,
    head_depth: Annotated[float | None, Field(gt=0, description="Counterbore: depth in mm instead of the table's.")] = None,
    head_angle: Annotated[float | None, Field(gt=0, lt=180, description="Countersink: full angle in degrees instead of the table's, e.g. 100.")] = None,
    end: Annotated[Literal["through_all", "up_to_next"], Field(description="Without depth: through everything, or up_to_next to stop where the drill first comes out (one lug of a clevis, one wall of a tube or box).")] = "through_all",
) -> dict:
    """Hole Wizard holes from standard tables (plain, counterbore, countersink, tapped), with every
    centre placed exactly at the given model coordinates. Sizes of your own replace the table's."""
    doc = SW.active("part")
    C = SW.C
    if not positions:
        raise SwError("Give at least one position.")
    pts = [[mm(c) for c in p] for p in positions]
    if any(len(p) != 3 for p in pts):
        raise SwError("Positions are [x, y, z] in model mm.")
    table = _FASTENERS[standard]
    want, spellings = _drill_size(size)
    if fastener in ("tapped", "bottoming_tapped") and kind == "simple":
        kind = "tapped"  # a tapped table only makes sense for a tapped hole
    elif kind == "tapped" and fastener and "tapped" not in fastener:
        raise SwError(f"A tapped hole needs a tapped table (tapped or bottoming_tapped), not '{fastener}'.")
    if want is not None and kind != "simple":
        raise SwError(f"{size} is a drill size, for a plain hole; a {kind} hole takes the size of its fastener, e.g. 'M6'.")
    fname = fastener or (_DEFAULT_FASTENER[kind] if want is None else "drill")
    if fname not in table:
        raise SwError(f"Fastener '{fname}' is not available for {standard}. Choose from {sorted(table)}.")
    if thread_depth and kind != "tapped":
        raise SwError(f"thread_depth is for tapped holes, not for a {kind} one; give kind='tapped' or leave it out.")
    if thread_depth and depth and thread_depth > depth:
        raise SwError(f"The thread ({thread_depth:g} mm) is deeper than the hole ({depth:g} mm); a tap needs some drill depth below its thread.")
    if fit != "normal" and (kind == "tapped" or kind == "simple" and fname != "clearance"):
        raise SwError(f"fit='{fit}' is for clearance, counterbore and countersink holes; a hole from the {fname} table has one diameter.")
    own = {k: v for k, v in (("diameter", diameter), ("head_diameter", head_diameter), ("head_depth", head_depth), ("head_angle", head_angle)) if v is not None}
    takes = {"simple": ("diameter",), "counterbore": ("diameter", "head_diameter", "head_depth"), "countersink": ("diameter", "head_diameter", "head_angle"), "tapped": ()}
    if stray := [k for k in own if k not in takes[kind]]:
        raise SwError(f"A {kind} hole takes no {' or '.join(stray)} of its own" + (": its drill goes by the thread." if kind == "tapped" else "."))
    if diameter and fit != "normal":
        raise SwError("diameter says how wide the hole is, so it does not go with fit; leave one of them out.")
    if diameter and head_diameter and head_diameter <= diameter:
        raise SwError(f"The head (Ø{head_diameter:g}) must be wider than the hole (Ø{diameter:g}).")
    if depth and end != "through_all":
        raise SwError(f"depth says where the hole ends, so it does not go with end='{end}'; leave one of them out.")
    if depth and head_depth and head_depth >= depth:
        raise SwError(f"The counterbore ({head_depth:g} mm) is as deep as the hole ({depth:g} mm) or deeper.")
    fast = getattr(C, "swStandard" + table[fname])
    std = getattr(C, _STANDARD[standard])
    htype = getattr(C, _HOLE_TYPE[kind])
    end_t = C.swEndCondBlind if depth else C.swEndCondThroughAll
    given = g.resolve(doc, face) if face else None
    if given is not None and given.kind != "face":
        raise SwError(f"{face} is not a face.")
    # one Hole Wizard feature per planar face, and per hole on a curved face (its placement is a 3D sketch
    # point bound to the surface, so points added to it drill nothing); a hole that ends at a face has one such face
    groups: list[tuple[Any, list[list[float]], Any]] = []
    outs = []
    for p, raw in zip(pts, positions):
        ref = given or g.resolve(doc, "face@{},{},{}".format(*raw))
        q = ref.obj.GetClosestPointOn(*p)
        if q is None or math.dist(p, list(q)[:3]) > 1e-5:
            raise SwError(f"Position {raw} is not on the selected face.")
        curved = not SW.cast(ref.obj.GetSurface(), "ISurface").IsPlane()
        stop = None
        if end == "up_to_next":
            out, leaves = _way_out(doc, ref.obj, p, raw)
            outs.append(out)
            stop = _surface_of(leaves)
        for other, members, last in groups:
            if not curved and SW.app.IsSame(other.obj, ref.obj) == 1 and (stop is None or stop[0] == "plane" and _same_surface(stop, last)):
                members.append(raw)
                break
        else:
            groups.append((ref, [raw], stop))
    if len(groups) > 1:
        done: list[dict] = []
        with _or_nothing(doc):
            for _, members, _ in groups:
                # by position, not by `face`: the holes before may have taken away the point, or changed the index, it was given by
                done.append(hole(size, members, kind, standard, fastener, None, depth, thread_depth, fit, cosmetic_thread, end=end, **own))
        out = {"features": [d["feature"] for d in done], "holes": sum(d["holes"] for d in done), "faces": len(groups),
               "table": done[0]["table"], "diameter_mm": done[0]["diameter_mm"], "volume_mm3": done[-1].get("volume_mm3")}
        if own:
            out["own_sizes"] = own
        if bad := {d["feature"]: d["rebuild"] for d in done if d.get("rebuild")}:
            out["rebuild"] = bad
        if notes := list(dict.fromkeys(d["note"] for d in done if d.get("note"))):
            out["note"] = " ".join(notes)
        return out
    if outs and stop[0] != "plane":  # the Hole Wizard ends a hole at a flat face only, so here it is a blind one, just deep enough
        wide = diameter or want
        if wide is None:  # the table's, which is known of a hole that is there
            with _or_nothing(doc):
                mark = _tree_end(doc)
                wide = hole(size, positions, kind, standard, fastener, None, fit=fit, cosmetic_thread=False)["diameter_mm"]
                if _discard_after(doc, mark):
                    raise SwError(_TRIAL_STAYED)
            leaves = _way_out(doc, g.resolve(doc, face or _face_at(pts[0])).obj, pts[0], positions[0])[1]  # that from before is dead
        if not wide:
            raise SwError(f"SolidWorks does not tell how wide {size} is, and so not how deep the hole must go. Nothing was created; give depth instead.")
        deep = round(to_mm(_depth_through(doc, leaves, outs[0], mm(wide) / 2)), 2)
        if thread_depth and thread_depth > deep:
            raise SwError(f"The thread ({thread_depth:g} mm) is deeper than the wall it is in; leave thread_depth out for a thread all the way through.")
        out = hole(size, positions, kind, standard, fastener, None, deep, thread_depth or (deep if kind == "tapped" else None), fit, cosmetic_thread, **own)
        note = (f"SolidWorks ends no Hole Wizard hole at a curved face, so this one is blind and {deep:g} mm deep, just through the wall. "
                f"When the wall gets thicker or the hole wider, it needs more: edit_feature(depth=...{', thread_depth=...' if kind == 'tapped' else ''}).")
        out["note"] = " ".join([note, *([out["note"]] if out.get("note") else [])])
        return out
    fm = doc.FeatureManager

    def pick() -> None:
        # Select the face entity itself: a pick by coordinates can land on a neighbouring face. It is looked up each time,
        # because a hole made and taken out again leaves the entity dead. Hole Wizard places the hole at the selection
        # point, then we fix it.
        doc.ClearSelection2(True)
        g.resolve(doc, face or "face@{},{},{}".format(*positions[0])).select(doc, append=False)

    def define(size_text: str, end_t: int, deep: float | None) -> Any:
        data = SW.cast(fm.CreateDefinition(C.swFmHoleWzd), "IWizardHoleFeatureData2")
        data.InitializeHole(htype, std, fast, size_text, end_t)
        if deep:
            data.HoleDepth = mm(deep)
        return data

    def fitted() -> float:
        """The table's diameter (m) for another fit. SolidWorks makes every plain hole with the normal fit and only
        tells the diameter of the others on a blind hole that exists, so one is made for the question."""
        mark = _tree_end(doc)
        pick()
        made = fm.CreateFeature(define(size, C.swEndCondBlind, depth or 1))
        if made is None:
            raise SwError(rejected)
        made = SW.cast(made, "IFeature")
        data = _hole_data(made)
        if not data.AccessSelections(doc, None):
            raise SwError(f"SolidWorks did not tell the {fit} fit of {size}; give the diameter as a drill size instead, e.g. 'Ø7'.")
        try:
            data.HoleFit = _FIT[fit]
            wide = data.HoleDiameter
        finally:
            data.ReleaseSelectionAccess()
            SW.rebuild(doc)
        if _discard_after(doc, mark):
            raise SwError(_TRIAL_STAYED)
        return wide

    def make(size_text: str) -> Any:
        if kind == "simple":
            data = define(size_text, end_t, depth)
            name = _first_used(data, _HOLE_DIAMETER[:2])  # the others are for tapped holes
            got = round(to_mm(getattr(data, name)), 4) if name else None
            if want is not None and got is not None and abs(got - want) >= 1e-3:
                offered.append(got)
                return None
            if fit != "normal" or diameter:
                if name is None:
                    raise SwError("SolidWorks tells no diameter for this hole, so it cannot be changed. Cut the hole from a sketched circle instead: extrude(cut=true).")
                setattr(data, name, mm(diameter) if diameter else fitted())
            pick()
            return fm.CreateFeature(data)
        v = [-1.0] * 12
        if head_diameter:
            v[0] = mm(head_diameter)
        if head_depth or head_angle:
            v[1] = mm(head_depth) if head_depth else rad(head_angle)
        if kind == "counterbore":
            v[3] = _FIT[fit]
            if depth:
                v[4] = _DRILL_ANGLE
        elif kind == "countersink":
            v[3] = _FIT[fit]
            if depth:
                v[4] = _DRILL_ANGLE
        elif kind == "tapped":
            v[0] = mm(thread_depth) if thread_depth else -1.0
            v[5] = _DRILL_ANGLE if depth else -1.0
            v[6] = C.swCosmeticThreadWithCallout if cosmetic_thread else C.swCosmeticThreadNone
            v[7] = C.swEndThreadTypeBLIND if depth or thread_depth else C.swEndThreadTypeTHROUGH_NEXT if end == "up_to_next" else C.swEndThreadTypeTHROUGH_ALL
        pick()
        # a thread of its own depth in a through hole is only made with some hole depth given, which the end then overrules
        deep = depth or thread_depth
        return fm.HoleWizard5(htype, std, fast, size_text, end_t, mm(diameter) if diameter else -1.0, mm(deep) if deep else -1.0, -1.0, *v,
                              "", False, True, True, True, True, False)

    offered: list[float | None] = []  # diameters SolidWorks takes a spelling of the drill size for
    rejected = (f"Hole Wizard rejected {kind} '{size}' ({standard}, {fname}). The size string must match the Hole Wizard table, "
                "e.g. 'M6' for metric clearance/counterbore/tapped, '#10' or '1/4' for inch, 'Ø6.6' for ISO drill sizes.")
    with _or_nothing(doc):
        feat = next((SW.cast(f, "IFeature") for f in map(make, spellings) if f is not None), None)
        if feat is None:
            doc.ClearSelection2(True)
            if offered:
                raise SwError(f"SolidWorks would not make a {spellings[0]} hole from {standard}/{fname} here and offered Ø{offered[0]:g} instead, "
                              f"so nothing was created. Try {'a neighbouring table size' if fname == 'drill' else 'fastener=' + repr('drill')}, "
                              "or cut the hole from a sketched circle.")
            raise SwError(rejected)
        sub, sk = _placement_sketch(feat)
        curved = sk.Is3D()
        if curved:  # the single placement point moves in model coordinates
            _place_on_curved(doc, feat, sub, sk, pts[0], positions[0])
        else:
            _place_on_plane(doc, sub, sk, pts, positions)
        if outs:
            _stop_at_next(doc, feat, outs, stop)
        if own and (other := _own_hole_sizes(feat, kind == "countersink", diameter, head_diameter, head_angle)):
            raise SwError(f"SolidWorks did not take these sizes over and made {other}, so nothing was created. Cut the hole from sketched circles instead.")
        if own:  # named after a screw it would mislead
            name = f"Ø{diameter:g} Hole" if kind == "simple" else f"{kind.capitalize()} {' x '.join(f'{v:g}' for v in own.values())} Hole"
            feat.Name = next(n for i in range(1, 10000) if g.feature_by_name(doc, n := f"{name}{i}") is None)
        if kind == "tapped" and not cosmetic_thread:  # HoleWizard5 draws one whatever it is told
            data = _hole_data(feat)
            data.AccessSelections(doc, None)
            data.CosmeticThreadType = C.swCosmeticThreadNone
            if not feat.ModifyDefinition(data, doc, None):
                data.ReleaseSelectionAccess()
                raise SwError("SolidWorks did not leave out the cosmetic thread, so nothing was created.")
        out = result(doc, feat, "hole")
    if kind == "tapped":
        out["cosmetic_thread"] = _hole_data(feat).CosmeticThreadType != C.swCosmeticThreadNone
    if own:
        out["own_sizes"] = own
    out["holes"] = len(pts)
    out["table"] = f"{standard}/{fname}"
    out["diameter_mm"] = _hole_measure(_hole_data(feat), _HOLE_DIAMETER)
    if curved and str(out.get("rebuild", "")).startswith("warning") and kind == "tapped":
        out["note"] = ("SolidWorks flags tapped holes that start on a curved face with a rebuild warning; the hole is cut "
                       "square to the surface. Spot-face the boss (a counterbore) if the thread start must be flat.")
    return out


def _check_thread(size: float, hole: bool, diameter: float) -> None:
    """Refuse the wrong one of a thread's two diameters (mm) for a hole or shaft of the given size."""
    if hole and diameter <= size + 1e-6:
        raise SwError(f"The hole is Ø{size:g}; the thread in it is drawn at its major (nominal) diameter, which is larger. "
                      f"Got {diameter:g}: give the nominal size, e.g. 8 for M8.")
    if not hole and diameter >= size - 1e-6:
        raise SwError(f"The shaft is Ø{size:g}; the thread on it is drawn at its minor diameter, which is smaller. "
                      f"Got {diameter:g}: give the minor diameter, e.g. 6.647 for M8x1.25.")


@tool(WRITES)
def cosmetic_thread(
    edge: Annotated[str, Field(description="Circular edge at the start of the thread (hole or shaft end).")],
    note: Annotated[str, Field(description="Thread callout shown on drawings, e.g. 'M8x1.25-6H' or '1/4-28 UNF-3B'.")],
    diameter: Annotated[float, Field(gt=0, description="Diameter of the thread's drawn circle, mm: in a hole the major (nominal) diameter (8 for M8), on a shaft the minor diameter (6.647 for M8x1.25). The hole or shaft itself has the other one.")],
    depth: Annotated[float | None, Field(description="Thread length in mm; omit for through.")] = None,
) -> dict:
    """Cosmetic thread with a drawing callout on a cylindrical feature."""
    doc = SW.active("part")
    C = SW.C
    doc.ClearSelection2(True)
    ref = g.resolve(doc, edge)
    if ref.kind != "edge":
        raise SwError(f"{edge} is not an edge.")
    for f in SW.cast_all([x for x in ref.obj.GetTwoAdjacentFaces2() or [] if x is not None], "IFace2"):
        surf = SW.cast(f.GetSurface(), "ISurface")
        if surf.IsCylinder():
            _check_thread(to_mm(surf.CylinderParams[6]) * 2, bool(f.FaceInSurfaceSense()), diameter)
    ref.select(doc, append=False)
    end_t = C.swEndConditionBlind if depth else C.swEndConditionThrough
    f = doc.FeatureManager.InsertCosmeticThread3(C.swStandardType_StandardNone, "", "", mm(diameter), end_t, mm(depth or 0), note)
    return result(doc, f, "cosmetic thread")


# ------------------------------------------------------------------------------------------ patterns


_WRAP = {"engrave": "swWrapSketchType_Engrave", "emboss": "swWrapSketchType_Emboss", "scribe": "swWrapSketchType_Scribe"}


@tool(WRITES)
def wrap(
    faces: Annotated[list[str], Field(description="The face or faces to wrap onto ('face@x,y,z'), e.g. a cylinder, on the side the sketch is on.")],
    kind: Annotated[Literal["engrave", "emboss", "scribe"], Field(description="engrave: cut into the face; emboss: raise from it; scribe: only split the face along the outlines.")] = "engrave",
    depth: Annotated[float | None, Field(gt=0, description="Engrave/emboss: how deep or how high, in mm.")] = None,
    sketch: Annotated[str | None, Field(description="Sketch with the text or the closed outlines, on a plane in front of the face (ref_plane, offset); default is the latest sketch.")] = None,
    direction: Annotated[str | None, Field(description="Engrave/emboss: a plane, flat face, line or linear edge whose direction the side walls keep, as for a mould; without it they stand square to the face.")] = None,
) -> dict:
    """Wrap a flat sketch round a face, keeping its lengths: part numbers and scales on a shaft, a logo on a cone, cam
    grooves. The sketch stays and can be wrapped again elsewhere."""
    if (depth is None) != (kind == "scribe"):
        raise SwError("scribe only splits the face, so it takes no depth." if kind == "scribe" else f"{kind} needs depth in mm.")
    if direction and kind == "scribe":
        raise SwError("direction is for the side walls of engrave and emboss; scribe has none.")
    if not faces:
        raise SwError("Give the face to wrap onto, e.g. faces=['face@0,30,20'].")
    doc = SW.active("part")
    name = _select_sketch(doc, sketch, mark=4)
    how, mesh = SW.C.swWrapMethods_Analytical, 1
    for r in faces:
        ref = g.resolve(doc, r)
        if ref.kind != "face":
            raise SwError(f"{r} is not a face.")
        surf = SW.cast(ref.obj.GetSurface(), "ISurface")
        if not (surf.IsCylinder() or surf.IsPlane()):  # the exact way makes nothing of a cone or a sphere
            how, mesh = SW.C.swWrapMethods_SplineSurface, 5
        ref.select(doc, mark=1)
    if direction:
        g.select(doc, direction, mark=2)
    if long := _runs_into_itself(doc, name, faces):
        doc.ClearSelection2(True)
        raise SwError(long)
    was, n_faces = _volume(doc), len(g.faces(doc))
    f = doc.FeatureManager.InsertWrapFeature2(getattr(SW.C, _WRAP[kind]), mm(depth or 0.1), False, how, mesh)
    hint = (f"{name} must hold closed outlines or text only and lie on a plane in front of the face, facing it, with nothing "
            "reaching past the ends of the face" + ("." if kind == "scribe" else ", and the depth must fit the face."))
    out = result(doc, f, "wrap", hint)
    now = out.get("volume_mm3")
    done = len(g.faces(doc)) > n_faces and (kind == "scribe" or was is None or (now < was if kind == "engrave" else now > was))
    if not done or str(out.get("rebuild", "")).startswith("error"):  # SolidWorks keeps a wrap that came to nothing
        _discard_keeping_sketch(doc, SW.cast(f, "IFeature"))
        raise SwError(f"SolidWorks made nothing of the {kind} and it was removed again. {hint}")
    out["faces_added"] = len(g.faces(doc)) - n_faces
    return out


def _runs_into_itself(doc: Any, sketch: str, faces: list[str]) -> str | None:
    """What is wrong when a sketch is longer than a shaft or cone is round: SolidWorks wraps it over itself, and what
    overlaps cancels out."""
    feat = g.resolve(doc, sketch if ":" in sketch else f"sketch:{sketch}").obj
    sk = SW.cast(feat.GetSpecificFeature2(), "ISketch")
    if sk.Is3D():
        return f"{sketch} is a 3D sketch; wrap takes a flat one."
    frame = SketchFrame(sk)
    o = frame.to_model([0.0, 0.0, 0.0])
    n = [a - b for a, b in zip(frame.to_model([0.0, 0.0, 1.0]), o)]
    box = feat.GetBox(None)[1]  # a little too large, which tells at once that most sketches fit
    points: list[list[float]] = []
    for r in faces:
        face = g.resolve(doc, r).obj
        surf = SW.cast(face.GetSurface(), "ISurface")
        if surf.IsCylinder():
            a, radius = list(surf.CylinderParams)[3:6], surf.CylinderParams[6]
        elif surf.IsCone():
            edges = SW.cast_all(face.GetEdges(), "IEdge")  # a curve goes when its edge is let go
            a, radius = list(surf.ConeParams)[3:6], max((c.CircleParams[6] for e in edges if (c := SW.cast(e.GetCurve(), "ICurve")).IsCircle()), default=0.0)
        else:
            continue
        t = [a[1] * n[2] - a[2] * n[1], a[2] * n[0] - a[0] * n[2], a[0] * n[1] - a[1] * n[0]]  # round the face, as the sketch sees it
        size, way = math.hypot(*t), 2 * math.pi * radius
        if size < 1e-3 or not way or sum(abs(c) * (hi - lo) for c, lo, hi in zip(t, box, box[3:])) / size <= way:
            continue
        points = points or [frame.to_model(p[:2] + [0.0]) for p in _outline(sk)] + _text_points(sk)
        along = [sum(c * k for c, k in zip(t, p)) / size for p in points]
        if along and max(along) - min(along) > way + 1e-7:
            return (f"{sketch} is {to_mm(max(along) - min(along)):.1f} mm long and {r} is only {to_mm(way):.1f} mm round, so it would "
                    "run into itself. Make it shorter (a smaller text height), or turn it to run along the axis.")
    return None


def _text_points(sk: Any) -> list[list[float]]:
    """Points on the letters of a sketch (model coordinates, metres)."""
    out = []
    for seg in SW.cast_all(sk.GetSketchSegments(), "ISketchSegment"):
        if seg.GetType() == SW.C.swSketchTEXT:
            for e in SW.cast_all(SW.cast(seg, "ISketchText").GetEdges2(), "IEdge"):
                prm = SW.cast(e.GetCurveParams3(), "ICurveParamData")
                out += [list(prm.StartPoint)[:3], list(prm.EndPoint)[:3]]
    return out


def _seed_ref(name: str) -> str:
    return name if ":" in name else f"feature:{name}"


def _select_seeds(doc: Any, features: list[str], mark: int) -> bool:
    """Select pattern/mirror seeds: features with `mark`, bodies ('body:Name') with the body mark 256.
    Returns True when bodies were given."""
    has_bodies = False
    for n in features:
        if n.lower().startswith("body:"):
            g.select(doc, n, mark=256)
            has_bodies = True
        else:
            g.select(doc, _seed_ref(n), mark=mark)
    return has_bodies


Skip = Annotated[list[Any] | None, Field(description=(
    "Instances to leave out, counted from 1 with the seed as the first: [3, 4], or [[i, j], ...] with a second direction "
    "(i along direction 1, j along direction 2; the seed is [1, 1])."))]


def _skipped(skip: list[Any], count: int, count2: int | None = None) -> list[int]:
    """The instances to leave out as SolidWorks numbers them: from 0, along direction 2 first."""
    out = set()
    for x in skip:
        at = list(x) if isinstance(x, (list, tuple)) else [x]
        if len(at) == 1 and count2 is None:
            at.append(1)
        if len(at) != 2 or any(isinstance(v, bool) or not isinstance(v, (int, float)) or v != int(v) for v in at):
            raise SwError(f"skip: {x!r} is not an instance; give " + ("[i, j] with whole numbers, i along direction 1 and j along direction 2." if count2 else "whole numbers, e.g. [3]."))
        i, j = int(at[0]), int(at[1])
        if not (1 <= i <= count and 1 <= j <= (count2 or 1)):
            raise SwError(f"skip: there is no instance {x!r}; the pattern has {count}" + (f" by {count2}." if count2 else "."))
        if i == j == 1:
            raise SwError("skip: the first instance is the seed itself; suppress or move that feature instead.")
        out.add((count2 or 1) * (i - 1) + j - 1)
    return sorted(out)


def _skipped_around(skip: list[Any], count: int, side: int | None) -> list[int]:
    """The same for a circular pattern; `side` is how many of its instances, the seed among them, stand on its own side
    when it goes to both. SolidWorks ignores the others."""
    items = _skipped(skip, count)
    if side is not None and items and items[-1] >= side:
        raise SwError(f"skip: of a pattern to both sides SolidWorks leaves out instances on its own side only, here 2 to {side}. "
                      "Turn it round with reverse, or make a pattern for each side.")
    return items


def _skip_instances(doc: Any, feat: Any, iface: str, items: list[int]) -> None:
    """Leave these instances out of a pattern that has been made."""
    data = SW.cast(feat.GetDefinition(), iface)
    data.AccessSelections(doc, None)
    try:
        data.SkippedItemArray = _skip_array(items)
    except BaseException:
        data.ReleaseSelectionAccess()
        raise
    _redefine(doc, feat, data, f"SolidWorks would not leave out those instances of {feat.Name}.")
    SW.rebuild(doc)
    if (got := _skipped_now(feat, iface)) != items:
        raise SwError(f"SolidWorks left out {len(got)} instances of {feat.Name} instead of the {len(items)} asked for.")


def _skipped_now(feat: Any, iface: str) -> list[int]:
    return sorted(SW.cast(feat.GetDefinition(), iface).SkippedItemArray or [])


def _as_skip(items: list[int], count2: int | None = None) -> list[Any]:
    """The instances left out as the skip argument gives them, from how SolidWorks numbers them."""
    return [[i // count2 + 1, i % count2 + 1] for i in sorted(items)] if count2 else [i + 1 for i in sorted(items)]


def _skip_array(items: list[int]) -> Any:
    import pythoncom
    from win32com.client import VARIANT

    # SolidWorks takes an empty list for no change; the seed, which it never leaves out, clears the old ones
    return VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_I4, items or [0])


def _missed(doc: Any, feat: Any, seeds: list[str], copies: int, turn: str = "") -> str | None:
    """SolidWorks leaves out copies that miss the part and says nothing: what to tell when there are too few faces for all."""
    if any(n.lower().startswith("body:") for n in seeds):
        return None
    seed = sum(g.resolve(doc, _seed_ref(n)).obj.GetFaceCount() for n in seeds)
    made = SW.cast(feat, "IFeature").GetFaceCount()
    if made >= seed * copies:
        return None
    return (f"The {copies} copies should have {seed * copies} faces and have {made}: some may have missed the part "
            + (f"(then turn a direction round with {turn}) " if turn else "") + "or run into each other.")


@tool(WRITES)
def linear_pattern(
    features: Annotated[list[str], Field(description="Feature names to pattern, or bodies ('body:Name' from list_bodies) for a body pattern.")],
    direction: Annotated[str, Field(description="Direction: a linear edge, axis, or plane/planar face (its normal).")],
    count: Annotated[int, Field(ge=2, description="Instances in direction 1, including the seed.")],
    spacing: Annotated[float, Field(description="Spacing in mm.")],
    reverse: Annotated[bool, Field(description="Go the other way along direction.")] = False,
    direction2: Annotated[str | None, Field(description="Optional second direction.")] = None,
    count2: Annotated[int, Field(ge=1, description="Instances in direction 2, including the seed.")] = 1,
    spacing2: Annotated[float, Field(description="Spacing in direction 2, mm.")] = 0.0,
    reverse2: Annotated[bool, Field(description="Go the other way along direction2.")] = False,
    skip: Skip = None,
) -> dict:
    """Linear (or rectangular) pattern of features or bodies, with instances left out where skip says."""
    if count2 > 1 and direction2 is None:
        raise SwError("count2 is for a second direction: give direction2 (an edge, an axis, or a plane or face for its normal) and spacing2 as well.")
    if count2 > 1 and spacing2 <= 0:
        raise SwError("count2 needs spacing2 above 0 (reverse2 goes the other way).")
    if count2 == 1 and (direction2 is not None or spacing2 or reverse2):
        raise SwError("direction2, spacing2 and reverse2 are for a second direction: give count2, the instances along it, as well.")
    left_out = _skipped(skip, count, count2 if count2 > 1 else None) if skip else []
    doc = SW.active("part")

    def attempt(rev: bool) -> Any:
        doc.ClearSelection2(True)
        _select_seeds(doc, features, 4)
        g.select(doc, direction, mark=1)
        if direction2:
            g.select(doc, direction2, mark=2)
        return doc.FeatureManager.FeatureLinearPattern5(count, mm(spacing), count2, mm(spacing2), rev, reverse2, "", "",
                                                        False, False, False, False, False, False, False, False, False, False, 0.0, 0.0, False, False)

    with _or_nothing(doc):
        f = attempt(reverse)
        flipped = False
        if f is None:
            # The edge's own direction may point off the part; SolidWorks then refuses the pattern.
            f, flipped = attempt(not reverse), True
        hint = "Check the direction reference and that every instance stays on the part."
        out = result(doc, f, "linear pattern", hint)
        if left_out:
            _skip_instances(doc, SW.cast(f, "IFeature"), "ILinearPatternFeatureData", left_out)
            out = result(doc, f, "linear pattern", hint)
    out["instances"] = count * count2 - len(left_out)
    notes = ["Direction 1 was reversed so the instances land on the part."] if flipped else []
    if short := _missed(doc, f, features, out["instances"] - 1, "reverse or reverse2"):
        notes.append(short)
    if notes:
        out["note"] = " ".join(notes)
    return out


@tool(WRITES)
def circular_pattern(
    features: Annotated[list[str], Field(description="Feature names to pattern, or bodies ('body:Name') for a body pattern.")],
    axis: Annotated[str, Field(description="Axis, cylindrical face or circular edge.")],
    count: Annotated[int, Field(ge=2, description="Total instances including the seed.")],
    angle: Annotated[float, Field(description="Total angle in degrees when equal_spacing, otherwise the angle between instances.")] = 360.0,
    equal_spacing: Annotated[bool, Field(description="true: the instances share angle evenly (at 360 without one on top of the seed); false: angle is the step from one instance to the next.")] = True,
    reverse: Annotated[bool, Field(description="Go round the axis the other way.")] = False,
    skip: Annotated[list[int] | None, Field(description="Instances to leave out, counted from 1 with the seed as the first, e.g. [3]. With symmetric only on the side the pattern turns to: 2 to (count+1)/2.")] = None,
    symmetric: Annotated[bool, Field(description="Put the seed in the middle, with as many instances on either side of it (count is odd then): count=5, angle=80 stands at -40, -20, 0, 20 and 40 degrees.")] = False,
) -> dict:
    """Circular pattern of features or bodies (bolt circles, flanges, spokes, rotor arms), all the way round, over an arc,
    or to both sides of the seed, with instances left out where skip says."""
    if symmetric and count % 2 == 0:
        raise SwError(f"symmetric needs an odd count, the seed in the middle and as many on either side; {count} is even.")
    left_out = _skipped_around(skip, count, (count + 1) // 2 if symmetric else None) if skip else []
    if symmetric:
        between = angle / (count - 1) if equal_spacing else angle  # SolidWorks then keeps this one, for either side
        if between * (count - 1) >= 360:
            raise SwError("The symmetric pattern goes all the way round and would meet itself; give a smaller angle, or leave symmetric out for a full circle.")
        n, turn, even, other = (count + 1) // 2, rad(between), False, (True, True, (count + 1) // 2, rad(between))
    else:
        n, turn, even, other = count, rad(angle), equal_spacing, (False, False, 1, 0.0)
    doc = SW.active("part")
    doc.ClearSelection2(True)
    _select_seeds(doc, features, 4)
    g.select(doc, axis, mark=1)
    with _or_nothing(doc):
        f = doc.FeatureManager.FeatureCircularPattern5(n, turn, reverse, "", False, even, False, False, *other, "", False)
        out = result(doc, f, "circular pattern")
        if left_out:
            _skip_instances(doc, SW.cast(f, "IFeature"), "ICircularPatternFeatureData", left_out)
            out = result(doc, f, "circular pattern")
    out["instances"] = count - len(left_out)
    if symmetric:
        out.update(_spread(SW.cast(SW.cast(f, "IFeature").GetDefinition(), "ICircularPatternFeatureData")))
    if short := _missed(doc, f, features, out["instances"] - 1):
        out["note"] = short
    return out


def _spread(data: Any) -> dict[str, float]:
    """Of a circular pattern to both sides of its seed: the angle between its instances and from the first to the last."""
    n = data.TotalInstances - 1  # on either side
    between = math.degrees(data.Spacing) / (n if n and data.EqualSpacing else 1)
    return {"angle_between": round(between, 4), "angle_total": round(2 * n * between, 4)}


@tool(WRITES)
def driven_pattern(
    features: Annotated[list[str], Field(description="Feature names to pattern.")],
    points: Annotated[list[list[float]] | None, Field(description="Table-driven: model points [[x, y, z], ...] in mm for the copies (on one face or plane); a point sketch is made for them.")] = None,
    on: Annotated[str | None, Field(description="Table-driven: face or plane for the point sketch; default is the face under the first point.")] = None,
    sketch: Annotated[str | None, Field(description="Sketch-driven: an existing sketch whose points place the copies.")] = None,
    curve: Annotated[str | None, Field(description="Curve-driven: an edge or sketch the copies follow ('edge@x,y,z', 'sketch:Sketch3'), without sharp corners.")] = None,
    count: Annotated[int, Field(ge=2, description="Curve-driven: instances including the seed.")] = 2,
    spacing: Annotated[float | None, Field(description="Curve-driven: spacing along the curve in mm; omit to divide the whole curve evenly (the seed then belongs at the start of an open curve: the last copy is all of it away).")] = None,
    reverse: Annotated[bool, Field(description="Curve-driven: go the other way along the curve.")] = False,
) -> dict:
    """Pattern features at arbitrary positions (table-driven, from a coordinate list), at the points of a
    sketch, or along a curve (fastener rows that follow an edge, rivet lines, lightening holes)."""
    doc = SW.active("part")
    modes = [m for m, v in (("points", points), ("sketch", sketch), ("curve", curve)) if v]
    if len(modes) != 1:
        raise SwError("Give exactly one of points, sketch or curve.")
    if stray := [n for n, v in (("on", on and not points), ("spacing", spacing is not None and not curve), ("reverse", reverse and not curve)) if v]:
        raise SwError(f"{', '.join(stray)} does not apply to a pattern by {modes[0]}: on goes with points; spacing and reverse go with curve.")
    if points and any(len(p) != 3 for p in points):
        raise SwError("Points are [x, y, z] in model mm.")
    if spacing is not None and spacing <= 0:
        raise SwError(f"spacing must be above 0, got {spacing:g}; reverse goes the other way along the curve.")
    for n in features:  # a wrong name is told before the point sketch is made
        g.resolve(doc, _seed_ref(n))
    if curve:
        _check_curve_seeds(doc, features)
        if spacing is None:  # SolidWorks has equal spacing of its own, which has hung it for good
            length, closed = _curve_length(doc, curve)
            spacing = to_mm(length / (count if closed else count - 1))
    with _or_nothing(doc):
        if points:
            sketch = _point_sketch(doc, points, on)
        before = _last_feature(doc).Name
        doc.ClearSelection2(True)
        _select_seeds(doc, features, 4)
        if curve:
            g.select(doc, _curve_ref(curve), mark=1)
            doc.FeatureCurvePattern(count, mm(spacing), 1, 0.0, reverse, False, False, False, True, False, False, False)
            out = created_since(doc, before, "curve pattern", "It follows a curve only as long as that runs on without a corner: round it (a polyline with radius=), or place the "
                                "copies with points=[...]. Otherwise check that the curve runs past the seed and that every instance stays on the part.")
            out["instances"], out["spacing"] = count, round(spacing, 4)
            if short := _missed(doc, g.feature_by_name(doc, out["feature"]), features, count - 1, "reverse"):
                out["note"] = short
            return out
        g.select(doc, _curve_ref(sketch), mark=64)
        f = doc.FeatureManager.FeatureSketchDrivenPattern(True, False)
        out = result(doc, f, "sketch-driven pattern", "Every sketch point must leave the copy on the part.")
    copies = _user_points(doc, sketch)
    out["instances"] = copies + 1  # the seed as well
    if short := _missed(doc, f, features, copies):
        out["note"] = short
    return out


def _user_points(doc: Any, sketch: str) -> int:
    """How many copies a sketch places: one for every point drawn as one, not for the ends of lines and the centres of circles."""
    return sum(p.Type == SW.C.swSketchPointType_User for p in SW.cast_all(_sketch_of(doc, sketch).GetSketchPoints2(), "ISketchPoint"))


def _check_curve_seeds(doc: Any, seeds: list[str], own: str = "") -> None:
    """Refuse what a curve pattern other than `own` copies already: SolidWorks has gone into an endless calculation on a second
    curve pattern of the same feature, and only its user can end that."""
    names = [n.removeprefix("feature:") for n in seeds]
    for f in g.iter_features(doc):
        if f.GetTypeName2() == "CurvePattern" and f.Name != own:
            copied = [x.Name for x in SW.cast_all(SW.cast(f.GetDefinition(), "ICurveDrivenPatternFeatureData").PatternFeatureArray, "IFeature")]
            if twice := [n for n in names if n in copied]:
                raise SwError(f"{f.Name} copies {', '.join(twice)} along a curve already, and SolidWorks can hang for good on a second curve pattern of the same feature. "
                              "Place these copies with points=[...] or a sketch of points, or make a feature of its own to copy.")


def _point_sketch(doc: Any, points: list[list[float]], on: str | None) -> str:
    """A sketch with a point at each of the model points (mm), on the given face or plane or the face under the first."""
    from .tools_sketch import _add, start_sketch

    name = start_sketch(on or "face@{},{},{}".format(*points[0]))["sketch"]
    sm = doc.SketchManager
    frame = SketchFrame(SW.cast(sm.ActiveSketch, "ISketch"))
    at = [frame.to_sketch([mm(c) for c in p]) for p in points]
    if off := [p for p, q in zip(points, at) if abs(q[2]) > 1e-6]:
        raise SwError(f"{off} are not on the sketch face or plane; give on= or points on one face.")
    sm.AddToDB = True
    try:
        for q in at:
            _add(doc, sm, {"type": "point", "at": [q[0] * 1000, q[1] * 1000]})
    finally:
        sm.AddToDB = False
    sm.InsertSketch(True)
    return name


@tool(WRITES)
def mirror(
    plane: Annotated[str, Field(description="Mirror plane or planar face.")],
    features: Annotated[list[str] | None, Field(description="Features to mirror, or bodies ('body:Name').")] = None,
    bodies: Annotated[bool, Field(description="Mirror every solid body instead of features.")] = False,
    merge: Annotated[bool, Field(description="Merge mirrored bodies with the originals.")] = True,
) -> dict:
    """Mirror features or bodies about a plane."""
    if bodies and features:
        raise SwError("bodies=true mirrors every solid body, whatever features names. Leave one of them out; to mirror some bodies, name them in features ('body:Name').")
    doc = SW.active("part")
    doc.ClearSelection2(True)
    if bodies:
        for b in g.bodies(doc):
            g.Ref(b, "body", b.Name).select(doc, mark=256)
    elif features:
        bodies = _select_seeds(doc, features, 1)
    else:
        raise SwError("Give features to mirror or set bodies=true.")
    g.select(doc, plane, mark=2)
    f = doc.FeatureManager.InsertMirrorFeature2(bodies, False, bodies and merge, False, 0)
    return result(doc, f, "mirror")


# ------------------------------------------------------------------------------------------ bodies

_COMBINE = {"add": "SWBODYADD", "subtract": "SWBODYCUT", "common": "SWBODYINTERSECT"}


def _body(doc: Any, ref: str) -> Any:
    return g.resolve(doc, ref if ref.lower().startswith("body:") else f"body:{ref}").obj


@tool(WRITES)
def combine(
    operation: Annotated[Literal["add", "subtract", "common"], Field(description="add: union; subtract: remove the tool bodies from the main body; common: keep only the overlap.")],
    main: Annotated[str, Field(description="Main body ('body:Name' or the name from list_bodies).")],
    tools: Annotated[list[str], Field(description="Tool bodies combined with the main body; they are consumed.")],
) -> dict:
    """Boolean combination of solid bodies in a multibody part (build bodies with extrude(merge=false),
    import_file or move_body, then combine them)."""
    doc = SW.active("part")
    if not tools:
        raise SwError("Give at least one tool body.")
    m = _body(doc, main)
    ts = [_body(doc, t) for t in tools]
    doc.ClearSelection2(True)
    if operation == "subtract":
        f = doc.FeatureManager.InsertCombineFeature(SW.C.SWBODYCUT, m._oleobj_, _dispatch_array(ts))
    else:  # add and common take every body as a tool and no main body
        f = doc.FeatureManager.InsertCombineFeature(getattr(SW.C, _COMBINE[operation]), None, _dispatch_array([m, *ts]))
    out = result(doc, f, "combine", "The bodies must touch or overlap (common and subtract need an overlap).")
    out["bodies"] = [b.Name for b in g.bodies(doc)]
    return out


@tool(WRITES)
def indent(
    target: Annotated[str, Field(description="Solid body that is formed ('body:Name'): a tray, lid, housing wall or sheet.")],
    tool_face: Annotated[str, Field(description=(
        "A face of the body that is pressed into it ('face@x,y,z'), on the side of the target that is to bulge out: the target closes round the part of the tool with this face."))],
    clearance: Annotated[float, Field(ge=0, description="Gap left between the tool body and the target, mm.")],
    thickness: Annotated[float, Field(ge=0, description="Wall thickness of the bulge, mm. Not needed with cut.")] = 0.0,
    cut: Annotated[bool, Field(description="Only cut an opening for the tool, wider by the clearance on all sides, and form no wall.")] = False,
) -> dict:
    """Press one body of a part into another, which gets a pocket of its shape with an even clearance and wall: inserts and blisters for
    packaging, a housing that bulges over a motor or battery. The tool body has to pass through the target inside its outline, and stays
    (delete_body removes it). The sizes stay editable: set_dimensions takes the names returned. Example:
    indent(target='body:Lid', tool_face='face@0,0,-10', clearance=0.5, thickness=2)."""
    from .heal import faults

    if cut and thickness:
        raise SwError("thickness is the wall of the bulge, and cut makes none: leave one of them out.")
    if not cut and not thickness:
        raise SwError("Give the wall thickness of the bulge, or cut=true for an opening without one.")
    doc = SW.active("part")
    form, ref = _body(doc, target), g.resolve(doc, tool_face)
    if ref.kind != "face":
        raise SwError(f"{tool_face} is not a face.")
    press = SW.cast(ref.obj.GetBody(), "IBody2")
    for b, name in ((form, target), (press, tool_face)):
        if b.GetType() != SW.C.swSolidBody:
            raise SwError(f"{name} belongs to a surface body; indent takes solid bodies (thicken makes one of a surface).")
    if press.Name == form.Name:
        raise SwError(f"{tool_face} belongs to {target} itself. Name a face of the body that is pressed into it.")
    named = tool_face.split("@", 1)[1].split(",") if "@" in tool_face else g.face_info(ref.obj, 0)["point"]
    at = list(ref.obj.GetClosestPointOn(*(mm(float(c)) for c in named)))[:3]  # a reference may be a little off its face
    tool, target_name, count, whole = press.Name, form.Name, len(g.bodies(doc, hidden=True)), form.GetMassProperties(1.0)[3]
    hint = (f"The body with {tool_face} has to pass through {target} (touching it is not enough) and to stay inside its outline, clearance and wall included; "
            "a thinner wall or a smaller clearance may fit.")
    with _or_nothing(doc):
        doc.ClearSelection2(True)
        g.Ref(form, "body", target).select(doc, mark=1)
        ref.select(doc, mark=4)
        f = doc.FeatureManager.InsertIndent(mm(1.0 if cut else thickness), mm(clearance), False, True, cut, False)
        out = result(doc, f, "indent", hint)
        if out.get("rebuild", "").startswith("error"):  # made with a wall over the edge of the target, and formed nothing
            raise SwError(f"SolidWorks could not create the indent. {hint}")
        now = {b.Name: b for b in g.bodies(doc, hidden=True)}
        made = now.get(out["feature"], now.get(target_name))  # it takes the name of the feature, but not when it was given one or came from a file
        if made is None or tool not in now or len(now) != count:
            raise SwError(f"The indent did not leave {target} and the body pressed into it as one body each.")
        change = (made.GetMassProperties(1.0)[3] - whole) * 1e9
        if abs(change) < 1e-3:
            raise SwError("The indent changed nothing.")
        if faults(made)[0]:
            raise SwError("SolidWorks made an indent with faulty faces. Another thickness or clearance may give a sound one.")
        near = [math.dist(at, list(q)[:3]) for face in SW.cast_all(made.GetFaces(), "IFace2") if (q := face.GetClosestPointOn(*at)) is not None]
        if not cut and min(near) > mm(clearance) + 1e-6:
            raise SwError(f"{target} bulged out on the other side of {tool_face}: that face goes through the target and lies on both sides of it. Name a face of the tool that lies on one side.")
        gap = doc.ClosestDistance(made, now[tool])[0]
        out.update(body=f"body:{made.Name}", body_volume_mm3=round(made.GetMassProperties(1.0)[3] * 1e9, 3), volume_change_mm3=round(change, 3), tool=f"body:{tool}")
        if gap >= 0:
            out["clearance_mm"] = round(to_mm(gap), 4)
        out["dimensions"] = {} if cut else {"thickness": f"D1@{out['feature']}"}
        out["dimensions"]["clearance"] = f"D2@{out['feature']}"
    return out


@tool(WRITES)
def move_body(
    bodies: Annotated[list[str], Field(description="Bodies to move or copy ('body:Name').")],
    translate: Annotated[list[float], Field(description="Translation [dx, dy, dz] in mm.")] = [0.0, 0.0, 0.0],  # noqa: B006
    rotate: Annotated[list[float], Field(description="Rotation [about X, about Y, about Z] in degrees, applied about center (about Z first, then Y, then X), before the translation.")] = [0.0, 0.0, 0.0],  # noqa: B006
    center: Annotated[list[float], Field(description="Centre of rotation [x, y, z] in mm.")] = [0.0, 0.0, 0.0],  # noqa: B006
    copy: Annotated[bool, Field(description="Keep the originals and create copies.")] = False,
    count: Annotated[int, Field(ge=1, le=100, description="Number of copies (each one step further) when copy is set.")] = 1,
) -> dict:
    """Move, rotate or copy bodies in a multibody part. A move that both turns and shifts makes two features, the rotation
    first, because SolidWorks takes only one of them per feature."""
    t = [mm(v) for v in (list(translate) + [0, 0, 0])[:3]]
    c = [mm(v) for v in (list(center) + [0, 0, 0])[:3]]
    r = [rad(v) for v in (list(rotate) + [0, 0, 0])[:3]]
    both = any(t) and any(r)
    if count > 1 and not copy:
        raise SwError("count is the number of copies: give copy=true with it, or leave it out to move the bodies themselves.")
    if both and copy and count > 1:
        raise SwError("Copies that turn and shift at once are made one call at a time: repeat with count=1 and the next step's translate and rotate.")
    doc = SW.active("part")
    objs = [_body(doc, b) for b in bodies]

    def step(what: list[Any], t: list[float], r: list[float], copy: bool, count: int) -> dict:
        doc.ClearSelection2(True)
        for b in what:
            g.Ref(b, "body", b.Name).select(doc, mark=1)
        return result(doc, doc.FeatureManager.InsertMoveCopyBody2(*t, 0.0, *c, *r, copy, count), "move/copy body")

    with _or_nothing(doc):
        if both:
            before = {b.Name for b in _all_bodies(doc)}
            turned = step(objs, [0.0] * 3, r, copy, 1)["feature"]
            objs = [b for b in _all_bodies(doc) if b.Name not in before]  # moved and copied bodies take the feature's name
            out = step(objs, t, [0.0] * 3, False, 1)
            out["features"] = [turned, out["feature"]]
        else:
            out = step(objs, t, r, copy, count if copy else 1)
    out["bodies"] = [b.Name for b in g.bodies(doc)]
    return out


def _all_bodies(doc: Any) -> list[Any]:
    return g.bodies(doc) + g.surface_bodies(doc)


@tool(WRITES)
def split_body(
    tools: Annotated[list[str], Field(description="Cutting planes, faces, sketches or surface bodies ('plane:Plane1', 'face@x,y,z', 'sketch:Sketch3', 'body:Surface-Extrude1').")],
) -> dict:
    """Split the part's solid bodies with planes, faces or sketches into separate bodies (machining blanks,
    sections of a long part, master-model splits). The new bodies keep their volumes and can be combined,
    moved, patterned or deleted with the other body tools."""
    import pythoncom
    from win32com.client import VARIANT

    doc = SW.active("part")
    fm = doc.FeatureManager
    doc.ClearSelection2(True)
    for t in tools:
        g.select(doc, t if ":" in t or "@" in t else f"feature:{t}")
    existing = len(g.bodies(doc))
    pieces = fm.PreSplitBody2()  # every resulting body, the untouched ones included
    solid_pieces = [b for b in SW.cast_all(pieces, "IBody2") if b.GetType() == SW.C.swSolidBody]
    if len(solid_pieces) <= existing:
        doc.ClearSelection2(True)
        raise SwError("The tools do not cut any body into pieces; they must pass right through it.")
    bs = SW.cast_all(pieces, "IBody2")
    f = fm.PostSplitBody2(_dispatch_array(bs), False, VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, [None] * len(bs)),
                          VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_BSTR, [""] * len(bs)), "")
    out = result(doc, f, "split")
    out["bodies"] = [b.Name for b in g.bodies(doc)]
    return out


@tool(DESTRUCTIVE)
def delete_body(
    bodies: Annotated[list[str], Field(description="Bodies ('body:Name').")],
    keep: Annotated[bool, Field(description="Keep these bodies and delete all the others instead.")] = False,
) -> dict:
    """Delete solid bodies from a multibody part, or keep only the given ones (as a feature, so it can be
    suppressed or deleted later)."""
    doc = SW.active("part")
    doc.ClearSelection2(True)
    for b in bodies:
        g.Ref(_body(doc, b), "body", b).select(doc)
    f = doc.FeatureManager.InsertDeleteBody2(keep)
    out = result(doc, f, "body delete")
    out["bodies"] = [b.Name for b in g.bodies(doc)]
    return out


# ------------------------------------------------------------------------------------------ surfaces


def _surfaces(doc: Any) -> list[str]:
    return [b.Name for b in g.surface_bodies(doc)]


# what each kind of surface() takes besides start and end
_SURFACE_TAKES = {
    "extrude": ("sketch", "depth", "reverse"), "revolve": ("sketch", "angle", "axis", "reverse"), "planar": ("sketch",), "loft": ("profiles", "closed"),
    "offset": ("faces", "distance", "reverse"), "boundary": ("profiles", "profiles2"), "sweep": ("profiles", "path"),
    "ruled": ("edges", "distance", "direction", "reverse"), "extend": ("edges", "distance", "direction"), "untrim": ("body", "edges"),
}


def _check_surface(kind: str, given: dict[str, Any]) -> None:
    """Refuse what this kind of surface would ignore."""
    usual, takes = {"depth": 10.0, "angle": 360.0}, _SURFACE_TAKES[kind]
    if wrong := next((n for n, v in given.items() if v and v != usual.get(n) and n not in takes), None):
        other = {"depth": "distance", "distance": "depth"}.get(wrong)
        raise SwError(f"{wrong} does not apply to kind='{kind}', which takes {', '.join(takes)}" + (f"; give its length as {other}." if other in takes else "; leave it out."))


@tool(WRITES)
def surface(
    kind: Annotated[Literal["extrude", "revolve", "loft", "planar", "offset", "boundary", "sweep", "ruled", "extend", "untrim"], Field(description=(
        "extrude: a sketch (open or closed) pulled into a surface; revolve: a sketch about its centerline or axis; "
        "loft: through two or more profile sketches (skins, fairings); planar: fill a closed sketch; offset: copy faces at a distance; "
        "boundary: through curves one way, or a net of curves both ways (profiles, profiles2); sweep: a profile along a path; "
        "ruled: a straight strip out from edges (run-off strips, flanges); extend: lengthen a surface body past its edges; untrim: close holes in a surface body, all of them or single ones."))],
    sketch: Annotated[str | None, Field(description="extrude, revolve, planar: the sketch; default is the latest sketch.")] = None,
    profiles: Annotated[list[str] | None, Field(description="loft: profile sketches in order; boundary: the curves of the first direction (sketches or edges); sweep: the one profile.")] = None,
    faces: Annotated[list[str] | None, Field(description="offset: the faces to offset.")] = None,
    depth: Annotated[float, Field(description="extrude: depth in mm.")] = 10.0,
    angle: Annotated[float, Field(description="revolve: angle in degrees.")] = 360.0,
    axis: Annotated[str | None, Field(description="revolve: axis reference when the sketch has no centerline.")] = None,
    distance: Annotated[float, Field(description="offset: distance in mm (0 copies the faces). ruled, extend: length of the strip or extension.")] = 0.0,
    reverse: Annotated[bool, Field(description="extrude, revolve, offset, ruled: go the other way.")] = False,
    closed: Annotated[bool, Field(description="loft: close the loft back to the first profile.")] = False,
    edges: Annotated[list[str] | None, Field(description=(
        "ruled: edges the strip starts from; extend: open edges of the surface body ('edge@x,y,z'); untrim: one edge of each hole to close, instead of body."))] = None,
    body: Annotated[str | None, Field(description="untrim: the surface body ('body:Name') of which every hole is closed.")] = None,
    path: Annotated[str | None, Field(description="sweep: the path (sketch, edge or 'feature:Curve1').")] = None,
    profiles2: Annotated[list[str] | None, Field(description="boundary: the curves of the second direction, crossing the others.")] = None,
    direction: Annotated[str | None, Field(description=(
        "ruled: 'normal' (default, square to the surface at the edge), 'tangent' (straight on), or a plane it runs parallel to; "
        "extend: 'tangent' (default, straight on) or 'curved' (goes on in the surface's own curve)."))] = None,
    start: Annotated[_End, Field(description="loft: how it leaves the first profile: 'free', 'normal' (square to its plane) or 'tangent' (on from the surface whose edge, 'edge@x,y,z', is the profile).")] = "free",
    end: Annotated[_End, Field(description="loft: how it meets the last profile, the same way.")] = "free",
) -> dict:
    """Surface bodies: skins and fairings, cutting and splitting tools (split_body(tools=['body:Surface-Extrude1'])), parting
    faces. list_bodies lists them; trim_surface, fill_surface, knit_surfaces, thicken and replace_face work on them.
    Example: surface(kind='extend', edges=['edge@20,0,0'], distance=10)."""
    _check_surface(kind, {"sketch": sketch, "profiles": profiles, "faces": faces, "depth": depth, "angle": angle, "axis": axis, "distance": distance, "reverse": reverse,
                          "closed": closed, "edges": edges, "body": body, "path": path, "profiles2": profiles2, "direction": direction})
    if _check_ends(closed, (start, end), (1.0, 1.0)) and kind != "loft":
        raise SwError("start and end shape the ends of kind='loft'; leave them out.")
    doc = SW.active("part")
    angles: dict[str, float] = {}
    if kind in ("boundary", "sweep", "ruled", "extend", "untrim"):
        from .tools_surface import more_surface

        return more_surface(doc, kind, profiles or [], distance, reverse, edges, body, path, profiles2, direction)
    C = SW.C
    fm = doc.FeatureManager
    before = _last_feature(doc).Name
    n0 = len(_surfaces(doc))
    if kind in ("extrude", "revolve", "planar"):
        name = _select_sketch(doc, sketch)
        if kind == "extrude":
            fm.FeatureExtruRefSurface3(True, reverse, 0, 0.0, C.swEndCondBlind, C.swEndCondBlind, mm(depth), 0.0, False, False, False, False,
                                       0.0, 0.0, False, False, False, False, False, False, False, False)
        elif kind == "revolve":
            if axis:
                g.select(doc, axis, mark=4)
            fm.InsertRevolvedRefSurface(rad(angle), reverse, 0.0, 0)
        else:
            doc.InsertPlanarRefSurface()
        hint = f"Check {name}" + (" (a planar surface needs one closed outline)." if kind == "planar" else ".")
    elif kind == "loft":
        if not profiles or len(profiles) < 2:
            raise SwError("A loft surface needs at least two profiles.")
        if (start, end) != ("free", "free"):
            from .tools_surface import smooth_loft

            angles = smooth_loft(doc, "lofted surface", profiles, [], (start, end), (1.0, 1.0))[1]
        else:
            doc.ClearSelection2(True)
            for p in profiles:
                g.select(doc, _curve_ref(p), mark=1)
            doc.InsertLoftRefSurface2(closed, True, False, 1.0, 0, 0)
        hint = "Profiles should not cross each other."
    else:
        if not faces:
            raise SwError("An offset surface needs faces.")
        doc.ClearSelection2(True)
        for f in faces:
            g.select(doc, f)
        doc.InsertOffsetSurface(mm(distance), reverse)
        hint = "The offset may be larger than the smallest radius of curvature."
    out = created_since(doc, before, f"{kind} surface", hint)
    out.pop("volume_mm3", None)
    out["surfaces"] = _surfaces(doc)
    if len(out["surfaces"]) <= n0:
        out["note"] = "No new surface body was reported; the surface may have joined an existing one."
    return {**out, **angles}


# ------------------------------------------------------------------------------------------ editing

_DEFINITIONS = {
    "Extrusion": "IExtrudeFeatureData2", "Boss": "IExtrudeFeatureData2", "Cut": "IExtrudeFeatureData2", "ICE": "IExtrudeFeatureData2",
    "BaseBody": "IExtrudeFeatureData2", "Revolution": "IRevolveFeatureData2", "RevCut": "IRevolveFeatureData2",
    "BaseRevolve": "IRevolveFeatureData2", "ExtruThin": "IExtrudeFeatureData2", "BossThin": "IExtrudeFeatureData2", "CutThin": "IExtrudeFeatureData2",
    "RevolutionThin": "IRevolveFeatureData2", "RevCutThin": "IRevolveFeatureData2", "Fillet": "ISimpleFilletFeatureData2", "Chamfer": "IChamferFeatureData2",
    "Shell": "IShellFeatureData", "LPattern": "ILinearPatternFeatureData", "CirPattern": "ICircularPatternFeatureData",
    "HoleWzd": "IWizardHoleFeatureData2", "Draft": "IDraftFeatureData2", "Sweep": "ISweepFeatureData", "SweepCut": "ISweepFeatureData",
    "Blend": "ILoftFeatureData", "BlendCut": "ILoftFeatureData", "RefPlane": "IRefPlaneFeatureData",
    "RefAxis": "IRefAxisFeatureData", "Helix": "IHelixFeatureData", "MoveCopyBody": "IMoveCopyBodyFeatureData",
    "VarFillet": "IVariableFilletFeatureData2", "Scale": "IScaleFeatureData", "Emboss": "IWrapSketchFeatureData",
    "MirrorPattern": "IMirrorPatternFeatureData", "MirrorSolid": "IMirrorSolidFeatureData", "SketchPattern": "ISketchPatternFeatureData",
    "CurvePattern": "ICurveDrivenPatternFeatureData", "Rib": "IRibFeatureData2", "Dome": "IDomeFeatureData2", "CurveInFile": "IFreePointCurveFeatureData",
    "EdgeFlange": "IEdgeFlangeFeatureData", "Hem": "IHemFeatureData", "SMBaseFlange": "IBaseFlangeFeatureData", "SM3dBend": "ISketchedBendFeatureData",
    "SMMiteredFlange": "IMiterFlangeFeatureData", "Thicken": "IThickenFeatureData", "OffsetRefSurface": "ISurfaceOffsetFeatureData",
    "ExtruRefSurface": "ISurfExtrudeFeatureData", "Gusset": "IGussetFeatureData", "EndCap": "IEndCapFeatureData",
    "CombineBodies": "ICombineBodiesFeatureData", "MoveFace": "IMoveFaceFeatureData",
}
# Kinds that are one number of their definition for each measure: the parameter of edit_feature, and what SolidWorks calls it.
_MEASURES = {
    "IRibFeatureData2": {"thickness": "Thickness"}, "IDomeFeatureData2": {"height": "Height"}, "IHemFeatureData": {"length": "Length"},
    "IEdgeFlangeFeatureData": {"length": "OffsetDistance", "angle": "BendAngle", "radius": "BendRadius"},
    "ISketchedBendFeatureData": {"angle": "BendAngle", "radius": "BendRadius"}, "IMiterFlangeFeatureData": {"radius": "BendRadius"},
    "IBaseFlangeFeatureData": {"thickness": "Thickness", "radius": "BendRadius", "depth": "D1OffsetDistance"},
    "IThickenFeatureData": {"thickness": "Thickness"}, "ISurfaceOffsetFeatureData": {"distance": "Distance"},
    "IGussetFeatureData": {"thickness": "Thickness"}, "IEndCapFeatureData": {"thickness": "Thickness"},
    "ICurveDrivenPatternFeatureData": {"spacing": "D1Spacing"},
}
_TURNED_ROUND = {"ISketchedBendFeatureData": "ReverseDirection", "ISurfaceOffsetFeatureData": "Flip", "ISurfExtrudeFeatureData": "ReverseDirection",
                 "ICurveDrivenPatternFeatureData": "D1ReverseDirection", "IMoveFaceFeatureData": "ReverseDirection"}
_COPIES = ("IMirrorPatternFeatureData", "IMirrorSolidFeatureData", "ISketchPatternFeatureData", "ICurveDrivenPatternFeatureData",
           "ILinearPatternFeatureData", "ICircularPatternFeatureData")
_OPERATIONS = ("add", "subtract", "common")  # in the order of swCombineBodiesOperationType_e
_HOLE_STANDARDS = {"ISO": "iso", "ANSI METRIC": "ansi_metric", "ANSI INCH": "ansi_inch"}


def _hole_table(data: Any, standard: str | None, fastener: str | None) -> tuple[int, int, str, str]:
    """Standard and fastener enums for a Hole Wizard redefinition: given, or inferred from the feature."""
    C = SW.C
    std = standard
    if std is None:  # by enum where SolidWorks gives one: the names are translated with its language
        try:
            std = next((k for k, n in _STANDARD.items() if getattr(C, n) == data.Standard2), None)
        except Exception:
            std = None
        std = std or _HOLE_STANDARDS.get(str(data.Standard).strip().upper())
    if std not in _FASTENERS:
        raise SwError(f"Unknown hole standard '{data.Standard}'; pass standard=.")
    table = _FASTENERS[std]
    if fastener is None:
        try:
            kind = data.FastenerType2  # -1 for some tables (inch screw clearances)
        except Exception:
            kind = -1
        fastener = next((k for k, v in table.items() if kind != -1 and getattr(C, "swStandard" + v, None) == kind), None)
    if fastener is None:
        text = str(data.FastenerType).replace(" ", "").lower()
        fastener = next((k for k, v in table.items() if v.lower().endswith(text) or text.endswith(v.lower().removeprefix(std.replace("_", "")))), None)
        if fastener is None:
            raise SwError(f"Could not tell which hole table '{data.FastenerType}' is; pass fastener= (one of {sorted(table)}).")
    if fastener not in table:
        raise SwError(f"Fastener '{fastener}' is not available for {std}. Choose from {sorted(table)}.")
    return getattr(SW.C, _STANDARD[std]), getattr(SW.C, "swStandard" + table[fastener]), std, fastener


def _dispatch_array(objs: list[Any]) -> Any:
    import pythoncom
    from win32com.client import VARIANT

    return VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, [o._oleobj_ for o in objs])


def _dimension_with_value(f: Any, value: float, skip: list[str]) -> str:
    """Name of the feature's linear dimension that currently has `value` (metres)."""
    C = SW.C
    found = []
    dd = f.GetFirstDisplayDimension()
    while dd is not None:
        d = SW.cast(SW.cast(dd, "IDisplayDimension").GetDimension2(0), "IDimension")
        name = "@".join(d.FullName.split("@")[:2])
        v = d.GetSystemValue3(C.swThisConfiguration, None)
        v = v[0] if isinstance(v, (tuple, list)) else v
        if d.GetType() == C.swDimensionParamTypeDoubleLinear and abs(v - value) < 1e-9 and name not in skip:
            found.append(name)
        dd = f.GetNextDisplayDimension(dd)
    if not found:
        raise SwError(f"Could not find the spacing dimension of {f.Name}; use dimensions() and set_dimensions instead.")
    return found[0]


def _sketch_feature(doc: Any, name: str) -> Any:
    name = name.strip().removeprefix("sketch:")
    f = g.feature_by_name(doc, name)
    if f is None or f.GetTypeName2() not in ("ProfileFeature", "3DProfileFeature"):
        raise SwError(f"'{name}' is not a sketch.")
    return f


def _as_points(doc: Any, refs: list[str] | None) -> list[str]:
    """Index references ('edge:7', 'face:3') as points on what they mean now. A feature is edited with the model rolled
    back to before it, and there the same index is another edge or face."""
    out = []
    for r in refs or []:
        if re.match(r"\s*(face|edge):", r, re.I):
            ref = g.resolve(doc, r)
            r = f"{ref.kind}@" + ",".join(map(str, g.edge_info(ref.obj, 0)["mid"] if ref.kind == "edge" else g.face_info(ref.obj, 0)["point"]))
        out.append(r)
    return out


def _there(doc: Any, feature: str, given: list[str], points: list[str]) -> list[str]:
    """The references `_as_points` made, once each is known to be in the rolled back model too."""
    for r, p in zip(given, points):
        if p == r:
            continue
        at = [mm(float(c)) for c in p.partition("@")[2].split(",")]
        try:
            near = g.resolve(doc, p).obj.GetClosestPointOn(*at)
        except SwError:
            near = None
        if near is None or math.dist(at, list(near)[:3]) > 1e-6:
            kind = p.partition("@")[0]
            raise SwError(f"{r} is not there yet where {feature} stands in the tree, so {feature} cannot use it. "
                          f"Give one of the model before {feature}, as '{kind}@x,y,z'.")
    return points


# what defines a helix, by swHelixDefinedBy_e; the third measure follows
_HELIX = {0: ("pitch", "revolutions"), 1: ("revolutions", "height"), 2: ("pitch", "height"), 3: ("pitch", "revolutions")}


def _helix_measures(kind: int, now: dict[str, float], given: dict[str, float]) -> tuple[int, dict[str, Any]]:
    """A helix's definition once the `given` ones of pitch, revolutions and height (mm, turns) are changed: what defines
    it (swHelixDefinedBy_e) and all three. A single one keeps the other one the helix was made with."""
    spiral = kind == 3
    if spiral and "height" in given:
        raise SwError("A spiral is flat, so it has no height: give pitch (its growth per turn) and revolutions.")
    m: dict[str, Any] = {**now, **given}
    if len(given) == 3:
        if abs(m["height"] - m["pitch"] * m["revolutions"]) > 1e-6 * m["height"]:
            raise SwError(f"Give two of pitch, revolutions and height: {m['revolutions']:g} turns of {m['pitch']:g} mm are "
                          f"{m['pitch'] * m['revolutions']:g} mm high, not {m['height']:g}.")
        pair = _HELIX[0]
    elif len(given) == 2:
        pair = tuple(given)
    else:
        one, made_with = next(iter(given)), _HELIX[kind]
        pair = made_with if one in made_with else (one, made_with[0])
    if "height" not in pair:
        m["height"] = None if spiral else m["pitch"] * m["revolutions"]
    elif "pitch" not in pair:
        m["pitch"] = m["height"] / m["revolutions"]
    else:
        m["revolutions"] = m["height"] / m["pitch"]
    return 3 if spiral else next(k for k, v in _HELIX.items() if set(v) == set(pair)), m


def _change_vertex_radii(feature: str, data: Any, wanted: list[dict[str, Any]]) -> None:
    """Give the named vertices of a variable fillet, whose definition is open, another radius."""
    own = _fillet_vertices(data, data.FilletEdgeCount)
    for vr in wanted:
        at, r = [mm(c) for c in vr.get("vertex", [])], float(vr.get("radius", 0))
        if r <= 0:
            raise SwError("Every vertex radius must be above 0.")
        hits = [v for pt, v in own if len(at) == 3 and math.dist(pt, at) < mm(0.05)]
        if not hits:
            there = {tuple(round(to_mm(c), 3) for c in pt): round(to_mm(data.GetRadius(v)), 4) for pt, v in own}
            raise SwError(f"{feature} has no vertex at {vr.get('vertex')}; its vertices and radii are {', '.join(f'{list(k)}: {v:g}' for k, v in there.items())}.")
        for v in hits:
            data.SetRadius(v, mm(r))


def _vertex_radii_now(doc: Any, feat: Any) -> list[dict[str, Any]]:
    data = SW.cast(feat.GetDefinition(), "IVariableFilletFeatureData2")
    data.AccessSelections(doc, None)
    try:
        found = {tuple(round(to_mm(c), 3) + 0.0 for c in pt): round(to_mm(data.GetRadius(v)), 4) for pt, v in _fillet_vertices(data, data.FilletEdgeCount)}
    finally:
        data.ReleaseSelectionAccess()
    return [{"vertex": list(at), "radius": r} for at, r in found.items()]


def _other_radii(now: list[dict[str, Any]], wanted: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Those of the wanted vertex radii (mm) that a fillet does not have, by what `_vertex_radii_now` says."""
    return [w for w in wanted if not any(math.dist(w["vertex"], n["vertex"]) < 0.05 and abs(float(w["radius"]) - n["radius"]) < 1e-3 for n in now)]


def _move_control_points(feature: str, data: Any, wanted: list[dict[str, Any]]) -> None:
    """Give control points of a variable fillet, whose definition is open, another radius or place along their edge."""
    n = data.GetControlPointsCount()
    for cp in wanted:
        i = cp.get("index")
        if i not in range(n) or not {"position", "radius"} & set(cp) or set(cp) - {"index", "position", "radius"}:
            raise SwError(f"{feature} has {n} control points" + (f", index 0 to {n - 1}: give index and the new position (percent along its edge), radius or both." if n else "; delete it and make it again with control_points."))
        r, percent, _ = data.GetControlPointRadiusAtIndex(i)
        percent, r = float(cp.get("position", percent)), mm(cp["radius"]) if "radius" in cp else r
        if r <= 0 or not 0 < percent < 100:
            raise SwError("A control point needs a radius above 0 and a position between 0 and 100 percent.")
        data.SetControlPointRadiusAtIndex(i, percent, r)


def _overflow_now(data: Any, vertex_radii: list[dict[str, Any]], control_points: list[dict[str, Any]]) -> float | None:
    """_variable_overflow of a variable fillet whose definition is open, with the radii it has just been given: until it is
    given back, it answers those it had."""
    edges = [SW.cast(data.GetFilletEdgeAtIndex(i), "IEdge") for i in range(data.FilletEdgeCount)]
    points = [data.GetControlPointRadiusAtIndex(i) for i in range(data.GetControlPointsCount())]
    new = [([mm(c) for c in vr["vertex"]], float(vr["radius"])) for vr in vertex_radii]
    moved = {cp["index"]: float(cp["radius"]) for cp in control_points if "radius" in cp}
    ends = [(at, next((r for pt, r in reversed(new) if math.dist(pt, at) < mm(0.05)), to_mm(data.GetRadius(v)))) for at, v in _fillet_vertices(data, len(edges))]
    return _variable_overflow(edges, ends, [(n, [], moved.get(i, to_mm(r))) for i, (r, _, e) in enumerate(points) for n, x in enumerate(edges) if SW.app.IsSame(e, x) == 1])


def _instances(feat: Any, iface: str) -> int:
    """How many instances a pattern has, the seed among them and the skipped ones not."""
    data = SW.cast(feat.GetDefinition(), iface)
    n = data.D1TotalInstances * (_second_count(data) or 1) if iface == "ILinearPatternFeatureData" else _around(data)
    return n - sum(1 for i in data.SkippedItemArray or [] if i < n)  # those a smaller count left behind stay on the list


def _second_count(data: Any) -> int | None:
    """The instances of a linear pattern along its second direction, None when it goes one way only."""
    return data.D2TotalInstances if data.IsDirection2Specified() and data.D2TotalInstances > 1 else None


def _pattern_now(data: Any, iface: str) -> dict[str, Any]:
    """The counts, spacings and angle of a linear or circular pattern, and what it leaves out, each as edit_feature takes it."""
    if iface == "ILinearPatternFeatureData":
        second, n = _second_count(data), data.D1TotalInstances * (_second_count(data) or 1)
        out = {"count": data.D1TotalInstances, "spacing": to_mm(data.D1Spacing), "reverse": bool(data.D1ReverseDirection)}
        if data.IsDirection2Specified():
            out |= {"count2": data.D2TotalInstances, "spacing2": to_mm(data.D2Spacing)}
    else:
        second, n, both = None, _around(data), data.Direction2 and data.Symmetric
        out = {"count": n if both else data.TotalInstances, "angle": _spread(data)["angle_total"] if both else to_deg(data.Spacing), "reverse": bool(data.ReverseDirection)}
    return {**out, "skip": _as_skip([i for i in data.SkippedItemArray or [] if 0 < i < n], second)}


def _around(data: Any) -> int:
    """The instances of a circular pattern, those of its second direction included."""
    second = (data.TotalInstances if data.Symmetric else data.TotalInstances2) - 1 if data.Direction2 else 0
    return data.TotalInstances + second


def _own_sketch(feat: Any) -> Any:
    """The sketch (ISketch) a feature is made from."""
    sub = SW.cast(feat.GetFirstSubFeature(), "IFeature")
    while sub is not None and sub.GetTypeName2() not in ("ProfileFeature", "3DProfileFeature"):
        sub = SW.cast(sub.GetNextSubFeature(), "IFeature")
    if sub is None:  # a sketch that several features share is under none of them
        sub = next((p for p in SW.cast_all(feat.GetParents() or [], "IFeature") if p.GetTypeName2() in ("ProfileFeature", "3DProfileFeature")), None)
    if sub is None:
        raise SwError(f"Could not find the sketch of {feat.Name}.")
    return SW.cast(sub.GetSpecificFeature2(), "ISketch")


def _edit_wall(data: Any, thickness: float, unsupported: Any) -> str:
    if not data.IsThinFeature():
        raise unsupported("thickness (it is solid, not made with thin)")
    data.SetWallThickness(True, mm(thickness))
    return "thickness"


def _is_cut(data: Any) -> bool:
    return not (data.IsBossFeature() or data.IsBaseExtrude())  # the first extrusion of a part is a base, not a boss


def _end_ref(feat: Any, data: Any) -> g.Ref | None:
    """The face, plane, corner or body an extrusion, whose definition is open, stops at now."""
    obj = data.GetEndConditionReference(True)[0]
    for iface, kind in (("IFace2", "face"), ("IVertex", "vertex"), ("IBody2", "body")):
        if (it := SW.try_cast(obj, iface)) is not None:
            return g.Ref(it, kind, f"the {'corner' if kind == 'vertex' else kind} it ends at")
    if (plane := SW.try_cast(obj, "IRefPlane")) is None:
        return None
    # a plane comes without its feature, which is one of those this one depends on
    at = list(SW.cast(plane.Transform, "IMathTransform").ArrayData)[:12]
    for f in SW.cast_all(feat.GetParents() or [], "IFeature"):
        if f.GetTypeName2() == "RefPlane":
            its = list(SW.cast(SW.cast(f.GetSpecificFeature2(), "IRefPlane").Transform, "IMathTransform").ArrayData)[:12]
            if math.dist(at, its) < 1e-9:
                return g.Ref(f, "feature", f"plane:{f.Name}")
    return None


def _has_target(end: int) -> bool:
    """Whether an end condition stops at a face, plane, body or corner, which then says which way the feature goes."""
    C = SW.C
    return end in (C.swEndCondUpToSurface, C.swEndCondOffsetFromSurface, C.swEndCondUpToBody, C.swEndCondUpToVertex)


def _edit_ends(doc: Any, feat: Any, data: Any, up_to: str | None, offset: float | None, start_offset: float | None, reverse: bool | None) -> list[str]:
    """Change where an extrusion stops (at `up_to`, at an offset from it or from the face it stops at now) and where it
    starts, in its definition. Returns what was changed."""
    C = SW.C
    cut, was, end = _is_cut(data), bool(data.ReverseDirection), data.GetEndCondition(True)
    rev = was if reverse is None else reverse
    start = 0.0
    if start_offset is not None:
        start = start_offset
    elif data.FromType == C.swStartOffset:
        start = to_mm(data.FromOffsetDistance) * (1 if bool(data.FromOffsetReverse) == (was != cut) else -1)
    if offset is not None and not up_to and end not in (C.swEndCondUpToSurface, C.swEndCondOffsetFromSurface):
        raise SwError(f"{feat.Name} does not end at a face or plane, so there is nothing to measure offset from; give up_to as well.")
    if up_to or _has_target(end):
        ref = g.resolve(doc, up_to) if up_to else _end_ref(feat, data)
        if ref is None:
            if offset is not None or reverse is not None:
                raise SwError(f"Could not tell what {feat.Name} ends at; give up_to as well" + (" (and leave reverse out)." if reverse is not None else "."))
        else:
            by = offset
            if by is None:  # the offset it has now stays, unless it goes to something else
                by = 0.0 if up_to or end != C.swEndCondOffsetFromSurface else to_mm(data.GetDepth(True)) * (-1 if data.GetReverseOffset(True) else 1)
            end, rev = _aim(doc, _own_sketch(feat), up_to or ref.label, ref, by, start, cut, rev)
            data.SetEndCondition(True, end)
            data.SetEndConditionReference(True, ref.obj)
            if by:
                data.SetDepth(True, mm(abs(by)))
                data.SetReverseOffset(True, by < 0)
            if reverse is not None and rev != reverse:
                raise SwError(f"{feat.Name} cannot be turned round: {ref.label} lies on the side it goes to now. "
                              "Give another end with reverse, such as depth, or up_to alone.")
            data.ReverseDirection = rev
    if start_offset is not None or data.FromType == C.swStartOffset:
        data.FromType = C.swStartOffset if start else C.swStartSketchPlane
        if start:
            data.FromOffsetDistance = mm(abs(start))
            data.FromOffsetReverse = (start < 0) != (rev != cut)
    return (["end", "up_to"] if up_to else []) + (["offset"] if offset is not None else []) + (["start_offset"] if start_offset is not None else [])


def _definition_now(feat: Any, iface: str) -> dict[str, Any]:
    """What edit_feature can change in the kinds of _MEASURES, _TURNED_ROUND and _COPIES, as the feature has it."""
    data = SW.cast(feat.GetDefinition(), iface)
    out: dict[str, Any] = {n: (to_deg if n == "angle" else to_mm)(getattr(data, prop)) for n, prop in _MEASURES.get(iface, {}).items()}
    if iface in _TURNED_ROUND:
        out["reverse"] = bool(getattr(data, _TURNED_ROUND[iface]))
    if iface == "IBaseFlangeFeatureData" and _half_each_way(data):
        out["depth"] *= 2
    if iface == "ISurfExtrudeFeatureData":
        out["depth"] = to_mm(data.GetDepth(True))
    if iface == "ICurveDrivenPatternFeatureData":
        out["count"] = data.D1InstanceCount
    if iface in ("ILinearPatternFeatureData", "ICircularPatternFeatureData"):
        out |= _pattern_now(data, iface)
    if iface in _COPIES and (seeds := data.PatternFeatureArray if iface != "IMirrorSolidFeatureData" else None):  # none when it copies bodies
        out["features"] = [x.Name for x in SW.cast_all(seeds, "IFeature")]
    if iface == "ISketchPatternFeatureData" and (points := data.Sketch) is not None:
        out["path"] = SW.cast(points, "IFeature").Name
    if iface == "ICombineBodiesFeatureData":
        out["operation"] = _OPERATIONS[data.OperationType]
    if iface == "IMoveFaceFeatureData" and data.MoveType == SW.C.swMoveFaceTypeOffset:
        out["distance"] = to_mm(SW.cast(feat.Parameter("D1"), "IDimension").SystemValue)
    return out


def _check_edit(doc: Any, feat: Any, iface: str, asked: dict[str, Any], was: dict[str, Any], shape: list[Any]) -> tuple[dict[str, Any], str | None]:
    """Whether an edit did something: SolidWorks answers that it worked when it has left the definition as it was, and when
    the new one changes nothing. Returns what the feature has now, and a remark."""
    now = _definition_now(feat, iface)
    plain = lambda v: sorted(x.removeprefix("feature:") if isinstance(x, str) else x for x in v) if isinstance(v, list) else v.removeprefix("sketch:") if isinstance(v, str) else v  # noqa: E731
    left = [n for n, v in asked.items() if n in now and (abs(now[n] - v) > 1e-3 if isinstance(v, (int, float)) else plain(now[n]) != plain(v))]
    if left:
        raise SwError(f"SolidWorks took the change of {feat.Name} but left {', '.join(f'{n} at {now[n]}' for n in left)}. Take it back with undo, or make the feature again.")
    if all(n in now for n in asked) and now.keys() == was.keys() and all(plain(now[n]) == plain(was[n]) for n in now):  # seeds in another order are the same
        return now, f"{feat.Name} was like that before: nothing has changed."
    if _shape(doc) != shape:
        return now, None
    if iface == "IBaseFlangeFeatureData" and set(asked) == {"radius"}:
        return now, "No bend has changed: the radius is for bends without one of their own, and for those made from now on."
    raise SwError(f"SolidWorks took the change of {feat.Name} ({', '.join(asked)}), but the part has the same volume and size as before and no face of it "
                  "has moved: it has no meaning for this feature, what it adds misses the part, or a later feature takes it away again. Take it back with undo.")


def _set_measures(iface: str, data: Any, given: dict[str, float]) -> list[str]:
    """Set those of a kind's measures that are given, in its open definition."""
    names = [n for n in _MEASURES[iface] if n in given]
    for n in names:
        if given[n] <= 0 or n == "angle" and given[n] >= 180:
            raise SwError(f"{n} must be above 0{' and below 180 degrees' if n == 'angle' else ''}, got {given[n]:g}." + (" reverse goes the other way." if iface in _TURNED_ROUND else ""))
        if n == "radius" and iface != "IBaseFlangeFeatureData":  # the base flange has the part's own radius
            data.UseDefaultBendRadius = False
        if n == "depth" and iface == "IBaseFlangeFeatureData" and _half_each_way(data):
            data.D1OffsetDistance = data.D2OffsetDistance = mm(given[n]) / 2
            continue
        setattr(data, _MEASURES[iface][n], (rad if n == "angle" else mm)(given[n]))
    return names


def _half_each_way(data: Any) -> bool:
    """Whether a sheet metal base goes the same way out to both sides of its sketch (sheet_metal_base(midplane=true))."""
    return data.OffsetDirections == 2 and abs(data.D1OffsetDistance - data.D2OffsetDistance) < 1e-9


def _check_earlier(doc: Any, feat: Any, names: list[str]) -> None:
    """A pattern or mirror is made from what stands before it in the tree. SolidWorks takes a later feature without a word,
    also one that needs the pattern itself."""
    tree = [f.Name for f in g.iter_features(doc)]
    if late := [n for n in names if n in tree and tree.index(n) >= tree.index(feat.Name)]:
        raise SwError(f"{', '.join(late)} {'comes' if len(late) == 1 else 'come'} after {feat.Name} in the tree, so {feat.Name} cannot use "
                      f"{'it' if len(late) == 1 else 'them'}. Make a pattern or mirror of {'its' if len(late) == 1 else 'their'} own.")


def _set_seeds(doc: Any, feature: str, iface: str, data: Any, names: list[str]) -> None:
    """Give a pattern or mirror, whose definition is open, other features or bodies to copy."""
    bodies = iface == "IMirrorSolidFeatureData" or iface != "IMirrorPatternFeatureData" and data.BodyPattern
    if not names or any(n.lower().startswith("body:") != bodies for n in names):
        raise SwError(f"{feature} copies {'bodies' if bodies else 'features'}: give all it is to copy, " + ("as 'body:Name'." if bodies else "by their names in the tree."))
    objs = [g.resolve(doc, _seed_ref(n)).obj for n in names]
    setattr(data, "PatternBodyArray" if bodies else "PatternFeatureArray", _dispatch_array(objs))


def _set_operation(data: Any, operation: str) -> str | None:
    """Give a combine feature, whose definition is open, another operation. Only subtract tells a main body from the others."""
    main, tools = data.MainBody, SW.cast_all(data.BodiesToCombine or [], "IBody2")
    data.OperationType = _OPERATIONS.index(operation)  # first, because only a subtraction has a main body to set
    if operation != "subtract" or main is not None:
        return None
    main, *tools = tools
    data.MainBody, data.BodiesToCombine = main, _dispatch_array(tools)
    return f"{', '.join(b.Name for b in tools)} {'is' if len(tools) == 1 else 'are'} cut out of {main.Name}; for another main body delete this feature and use combine again."


def _curve_through(points: list[list[float]]) -> list[float]:
    """The points of a curve as SolidWorks takes them: one flat list, in metres."""
    if len(points) < 2 or any(len(p) != 3 for p in points):
        raise SwError("points are the curve's points in order, two or more [x, y, z] in mm.")
    if twice := next((list(p) for p, q in zip(points, points[1:]) if math.dist(p, q) < 1e-6), None):
        raise SwError(f"points has {twice} twice in a row.")
    return [mm(c) for p in points for c in p]


def _shape(doc: Any) -> list[Any]:
    """What an edit of a feature shows in: the volume, the box of every body, and that of each of its faces, because equal
    holes that move inside a plate change nothing else. Hidden bodies count: a surface is often hidden once it is used."""
    box = lambda x: tuple(round(c * 1e6) for c in x)  # noqa: E731
    bodies = g.bodies(doc, hidden=True) + g.surface_bodies(doc, hidden=True)
    return [_volume(doc), *([box(b.GetBodyBox()), *sorted(box(f.GetBox()) for f in SW.cast_all(b.GetFaces(), "IFace2"))] for b in bodies)]


@tool(WRITES)
def edit_feature(
    feature: Annotated[str, Field(description="Feature name from list_features.")],
    end: Annotated[Literal["blind", "through_all", "through_all_both", "midplane", "up_to_next", "up_to"] | None, Field(description="Extrude/cut: new end condition.")] = None,
    depth: Annotated[float | None, Field(description="Extrude/cut: depth in mm (direction 1; makes a through or up-to end blind, midplane keeps the total). Hole: hole or tap drill depth (makes it blind). Wrap: depth or height. Extruded surface, sheet metal base from an open profile: how deep.")] = None,
    depth2: Annotated[float | None, Field(description="Extrude/cut: blind depth in the second direction; 0 removes the second direction.")] = None,
    reverse: Annotated[bool | None, Field(description="Extrude/cut/revolve: flip direction 1. Reference plane: put it on the other side of its reference. Curve pattern, sketched bend, extruded or offset surface, moved face: go the other way (moved face: true is into the part).")] = None,
    flip_side_to_cut: Annotated[bool | None, Field(description="Cut: remove the material outside the profile instead.")] = None,
    merge: Annotated[bool | None, Field(description="Boss, revolve, loft, sweep: merge with the existing bodies.")] = None,
    angle: Annotated[float | None, Field(description="Degrees. Revolve: angle; draft: draft angle; chamfer: angle; circular pattern: total angle (equal spacing, or to both sides of the seed: from the first instance to the last) or angle between instances; angled reference plane: its angle (negative: the flipped way, as in ref_plane); edge flange, sketched bend: bend angle.")] = None,
    radius: Annotated[float | None, Field(description="Fillet: radius in mm. Edge or miter flange, sketched bend: its inside bend radius; sheet metal base: that of every bend without its own.")] = None,
    distance: Annotated[float | None, Field(description="Chamfer: distance in mm. Offset reference plane: offset in mm on the side it is on now (negative: on the flipped side, as in ref_plane). Offset surface, moved face: its distance.")] = None,
    thickness: Annotated[float | None, Field(description="Shell, or extrude/revolve made with thin: wall thickness in mm. Rib, thickened surface, gusset, end cap: its thickness; sheet metal base: that of the sheet.")] = None,
    edges: Annotated[list[str] | None, Field(description="Fillet/chamfer: replace the edges it rounds ('edge@x,y,z' on the model as it is before this feature; 'edge:N' for an edge that is there before and after it).")] = None,
    count: Annotated[int | None, Field(ge=1, description="Pattern: instances in direction 1 (including the seed). Move/copy body: number of copies.")] = None,
    spacing: Annotated[float | None, Field(description="Linear or curve pattern: spacing in mm.")] = None,
    count2: Annotated[int | None, Field(ge=1, description="Linear pattern: instances in direction 2.")] = None,
    spacing2: Annotated[float | None, Field(description="Linear pattern: spacing in direction 2, mm.")] = None,
    size: Annotated[str | None, Field(description="Hole: new size from the Hole Wizard table, e.g. 'M6' (keeps the hole type, positions and depths, and the fit of a counterbore or countersink; a plain hole gets the normal fit).")] = None,
    thread_depth: Annotated[float | None, Field(gt=0, description="Tapped hole: new thread depth in mm. A new depth= alone shortens a thread that would be deeper than the hole.")] = None,
    standard: Annotated[Literal["iso", "ansi_metric", "ansi_inch"] | None, Field(description="Hole: standard for size= (default: the hole's own).")] = None,
    fastener: Annotated[str | None, Field(description="Hole: table for size= such as clearance, tapped or socket_head (default: the hole's own).")] = None,
    diameter: Annotated[float | None, Field(description="Sweep with a circular profile: new diameter in mm.")] = None,
    twist: Annotated[float | None, Field(description="Sweep: twist angle along the path in degrees.")] = None,
    profiles: Annotated[list[str] | None, Field(description="Loft: the profile sketches in order (replace, add or reorder sections). Sweep: [the new profile sketch].")] = None,
    path: Annotated[str | None, Field(description="Sweep: a new path sketch. Sketch-driven pattern: another sketch whose points place the copies.")] = None,
    close: Annotated[bool | None, Field(description="Loft: close the loft back to its first profile (three or more profiles).")] = None,
    skip: Annotated[list[Any] | None, Field(description="Pattern: the instances to leave out from now on, as in linear_pattern and circular_pattern ([3], or [[2, 1]] with a second direction); [] brings all of them back.")] = None,
    distance2: Annotated[float | None, Field(description="Chamfer: second distance in mm (distance x distance).")] = None,
    vertex_radii: Annotated[list[dict[str, Any]] | None, Field(description="Variable fillet: new radius at the named vertices, [{vertex: [x, y, z], radius: mm}], the vertices as fillet returned them; the others keep theirs.")] = None,
    pitch: Annotated[float | None, Field(gt=0, description="Helix: distance between turns in mm. Of pitch, revolutions and height, give two; one alone keeps the other one the helix was made with.")] = None,
    revolutions: Annotated[float | None, Field(gt=0, description="Helix: number of turns.")] = None,
    height: Annotated[float | None, Field(gt=0, description="Helix: total height in mm. Dome: its height.")] = None,
    start_angle: Annotated[float | None, Field(description="Helix: angle in degrees where it starts on the circle (start_point in the result says where that is).")] = None,
    translate: Annotated[list[float] | None, Field(description="Move/copy body: new shift [dx, dy, dz] in mm, from where the body was before the feature.")] = None,
    rotate: Annotated[list[float] | None, Field(description="Move/copy body: new turn [about X, about Y, about Z] in degrees, about the same centre.")] = None,
    scale: Annotated[float | None, Field(gt=0, description="Scale feature: new factor, e.g. 1.005 for 0.5 % shrinkage.")] = None,
    refs: Annotated[list[str] | None, Field(description=(
        "Reference plane: new references in the same order as it was made (e.g. ['face@0,10,0'] to re-base an offset plane "
        "on a datum face, or [plane, edge] for an angled plane). Reference axis: its new references (a cylindrical face, "
        "a linear edge, two planes or two points).") )] = None,
    up_to: Annotated[str | None, Field(description="Extrude/cut: stop at this face, plane, body or corner ('face@x,y,z', 'plane:Name', 'body:Name', 'vertex@x,y,z' of the model before this feature), as in extrude.")] = None,
    offset: Annotated[float | None, Field(description="Extrude/cut: stop this far short of the face or plane in up_to, mm (negative: past it). For a feature that ends at a face it can be given alone.")] = None,
    start_offset: Annotated[float | None, Field(description="Extrude/cut: start this far from the sketch plane, mm, on the side it goes to (negative: on the other side; 0: at the sketch).")] = None,
    features: Annotated[list[str] | None, Field(description="Pattern or mirror: all it is to copy from now on, features by name (['Cut-Extrude1', 'Cut-Extrude2'], each before the pattern in the tree) or, where it copies bodies, 'body:Name'.")] = None,
    length: Annotated[float | None, Field(gt=0, description="Edge flange, hem: length in mm, measured as when it was made.")] = None,
    points: Annotated[list[list[float]] | None, Field(description="Curve through points: all its points in order, [[x, y, z], ...] in mm.")] = None,
    control_points: Annotated[list[dict[str, Any]] | None, Field(description="Variable fillet: change its control points, [{index: 0, position: 80, radius: 10}], by the index in its result; position (percent along the edge) or radius alone keeps the other.")] = None,
    operation: Annotated[Literal["add", "subtract", "common"] | None, Field(description="Combine: do this with the bodies instead.")] = None,
) -> dict:
    """Change how an existing feature is defined without rebuilding it from scratch: an extrude's end
    condition (blind to through-all or up to a face, and back), depth, start, direction and second side; revolve angle; fillet
    radius or edges; chamfer distance and angle; shell thickness; pattern counts, spacing and angle (that of a circular
    pattern to both sides goes from its first instance to its last, and a new count alone keeps the one between two); Hole Wizard
    size, depth and end condition; draft angle; sweep diameter and twist; helix pitch, turns and height; how far a body
    is moved, turned or scaled; wrap depth; a reference plane's references, offset, angle and side; a reference axis's
    references; which features a pattern or mirror copies; how bodies are combined; how far faces are moved; rib, dome, thickened and offset surface, gusset and end cap sizes; sheet
    metal thickness, bend angles and radii, flange and hem lengths; the points of a curve. Later features the change breaks are listed in broken_later. Plain driving dimensions can also be changed
    with set_dimensions."""
    if up_to is not None and end is None:
        end = "up_to"
    if up_to is None and end == "up_to" or up_to is not None and end != "up_to":
        raise SwError("end='up_to' needs up_to: the face, plane, body or corner to stop at." if up_to is None else f"up_to does not apply to end='{end}'; leave one of them out.")
    if depth is not None and end in ("through_all", "through_all_both", "up_to_next", "up_to"):
        raise SwError(f"depth does not apply to end='{end}'; leave one of them out.")
    if depth2 and end in ("midplane", "through_all_both"):
        raise SwError(f"depth2 does not apply to end='{end}', which already goes both ways; leave one of them out.")
    if depth is not None and offset is not None:
        raise SwError("depth and offset are two ends: give depth for a blind feature, or offset for one that stops at a face.")
    if offset is not None and end not in (None, "up_to"):
        raise SwError(f"offset is measured from the face or plane a feature stops at, so it does not go with end='{end}'; leave one of them out.")
    if size is None and (standard or fastener):
        raise SwError("standard and fastener say which table size= is taken from: give size as well.")
    if up_to and reverse is not None:
        raise SwError("up_to says which way the feature goes; leave reverse out.")
    if distance is not None and distance < 0 and reverse is not None:
        raise SwError("Give a positive distance with reverse, or a negative distance without it.")
    if depth and thread_depth and thread_depth > depth:
        raise SwError(f"The thread ({thread_depth:g} mm) is deeper than the hole ({depth:g} mm).")
    for name, value in (("radius", radius), ("thickness", thickness), ("diameter", diameter), ("distance2", distance2)):
        if value is not None and value <= 0:  # SolidWorks takes some of these, says it worked and changes nothing
            raise SwError(f"{name} must be above 0, got {value:g}. To take the feature out, use feature_action with delete or suppress.")
    through = _curve_through(points) if points is not None else []
    doc = SW.active("part")
    C = SW.C
    f = g.feature_by_name(doc, feature)
    if f is None:
        raise SwError(f"No feature named '{feature}'. Use list_features to see names.")
    t = f.GetTypeName2()
    iface = _DEFINITIONS.get(t)
    if iface is None:
        raise SwError(f"edit_feature does not support {t} features yet. Change their dimensions with set_dimensions, or delete and recreate them.")
    if features is not None and iface in _COPIES:
        _check_earlier(doc, f, [n.removeprefix("feature:") for n in features])
        if t == "CurvePattern":
            _check_curve_seeds(doc, features, f.Name)
    if path is not None and t == "SketchPattern":
        _check_earlier(doc, f, [path.removeprefix("sketch:")])
    broken = _errors_after(doc, f.Name)  # before the edit, to tell what it broke
    checked = iface in (*_MEASURES, *_TURNED_ROUND, *_COPIES[:4], "ICombineBodiesFeatureData") or features is not None  # by what the part looks like afterwards
    was, shape = (_definition_now(f, iface), _shape(doc)) if checked else ({}, [])
    data = SW.cast(f.GetDefinition(), iface)
    floors = (_floors(f, data), data.EndCondition) if iface == "IWizardHoleFeatureData2" else (0, None)
    new_edges, new_refs, new_stop = _as_points(doc, edges), _as_points(doc, refs), _as_points(doc, [up_to] if up_to else None)
    if iface not in ("IHelixFeatureData", "IFreePointCurveFeatureData") and not data.AccessSelections(doc, None):  # rolls the model back to before the feature
        raise SwError(f"SolidWorks would not open {feature} for editing.")
    changed: list[str] = []
    notes: list[str] = []
    spacing_dims: list[tuple[str, float]] = []
    seeds: list[str] = []
    rounded: list[Any] = []
    too_wide: float | None = None

    def unsupported(name: str) -> SwError:
        return SwError(f"{name} does not apply to a {t} feature.")

    try:
        if iface == "IExtrudeFeatureData2":
            if data.GetEndCondition(True) not in (C.swEndCondBlind, C.swEndCondMidPlane):  # the other ends take no depth
                if depth is not None and end is None:
                    end = "blind"
                elif depth is None and end in ("blind", "midplane"):  # what SolidWorks holds as its depth is not one anybody gave
                    raise SwError(f"{feature} has no depth of its own as it ends now: give depth with end='{end}'.")
            if depth2 and end is None and data.GetEndCondition(True) == C.swEndCondMidPlane:
                raise SwError(f"{feature} is a midplane feature, which already goes both ways; give end='blind' and depth with depth2.")
            if end not in (None, "up_to"):
                if end == "through_all_both":
                    data.BothDirections = True
                    data.SetEndCondition(True, C.swEndCondThroughAll)
                    data.SetEndCondition(False, C.swEndCondThroughAll)
                else:
                    data.SetEndCondition(True, getattr(C, END[end]))
                    if data.BothDirections and depth2 is None:
                        # the second half of through_all_both goes with it; a second depth of its own stays
                        if end == "midplane" or data.GetEndCondition(False) == C.swEndCondThroughAll:
                            data.BothDirections = False
                        else:
                            notes.append("The second direction was kept; depth2=0 removes it.")
                changed.append("end")
            if up_to or offset is not None or start_offset is not None or reverse is not None and _has_target(data.GetEndCondition(True)):
                changed += _edit_ends(doc, f, data, _there(doc, feature, [up_to], new_stop)[0] if up_to else None, offset, start_offset, reverse)
                if up_to and data.BothDirections and depth2 is None:
                    if data.GetEndCondition(False) == C.swEndCondThroughAll:
                        data.BothDirections = False
                    else:
                        notes.append("The second direction was kept; depth2=0 removes it.")
            if depth is not None:
                data.SetDepth(True, mm(depth))
                changed.append("depth")
            if depth2 is not None:
                data.BothDirections = depth2 > 0
                if depth2 > 0:
                    data.SetEndCondition(False, C.swEndCondBlind)
                    data.SetDepth(False, mm(depth2))
                changed.append("depth2")
            if reverse is not None:
                data.ReverseDirection = reverse
                changed.append("reverse")
            if flip_side_to_cut is not None:
                if not _is_cut(data):
                    raise unsupported("flip_side_to_cut")
                data.FlipSideToCut = flip_side_to_cut
                changed.append("flip_side_to_cut")
            if merge is not None:
                if _is_cut(data):
                    raise unsupported("merge (it is a cut)")
                data.Merge = merge
                changed.append("merge")
            if thickness is not None:
                changed.append(_edit_wall(data, thickness, unsupported))
        elif iface == "IRevolveFeatureData2":
            if angle is not None:
                data.SetRevolutionAngle(True, rad(angle))
                changed.append("angle")
            if reverse is not None:
                data.ReverseDirection = reverse
                changed.append("reverse")
            if merge is not None:
                if t.startswith("RevCut"):
                    raise unsupported("merge (it is a cut)")
                data.Merge = merge
                changed.append("merge")
            if thickness is not None:
                changed.append(_edit_wall(data, thickness, unsupported))
        elif iface == "ISimpleFilletFeatureData2":
            if radius is not None:
                if data.Type == C.swFullRoundFillet:
                    raise unsupported("radius (a full round has that of its faces)")
                data.DefaultRadius = mm(radius)
                changed.append("radius")
        elif iface == "IChamferFeatureData2":
            if distance2 is not None:
                if angle is not None:
                    raise SwError("A chamfer has a second distance or an angle, not both; leave distance2 or angle out.")
                data.Type = C.swChamferDistanceDistance  # first: SolidWorks sets both distances alike with it
                data.SetEdgeChamferDistance(1, mm(distance2))
                changed.append("distance2")
            if distance is not None:
                data.SetEdgeChamferDistance(0, mm(distance))
                changed.append("distance")
        elif iface == "IShellFeatureData":
            if thickness is not None:
                data.Thickness = mm(thickness)
                changed.append("thickness")
        elif iface == "ILinearPatternFeatureData":
            if (count2 is not None or spacing2 is not None) and not data.IsDirection2Specified():
                raise SwError(f"{feature} has one direction only; delete it and make it again with direction2, count2 and spacing2.")
            for name, val, prop in (("count", count, "D1TotalInstances"), ("count2", count2, "D2TotalInstances")):
                if val is not None:
                    setattr(data, prop, int(val))
                    changed.append(name)
            # ModifyDefinition rejects new spacings; they are changed through the pattern's dimensions below
            for name, val, prop in (("spacing", spacing, "D1Spacing"), ("spacing2", spacing2, "D2Spacing")):
                if val is not None:
                    # linear pattern dimensions are named D1/D2 (counts) and D3/D4 (spacings of direction 1 and 2)
                    by_name = f"{'D3' if prop == 'D1Spacing' else 'D4'}@{f.Name}"
                    dim_name = by_name if doc.Parameter(by_name) is not None else _dimension_with_value(f, getattr(data, prop), [n for n, _ in spacing_dims])
                    spacing_dims.append((dim_name, mm(val)))
                    changed.append(name)
            if reverse is not None:
                data.D1ReverseDirection = reverse
                changed.append("reverse")
            if skip is not None:
                left_out = _skipped(skip, data.D1TotalInstances, _second_count(data))
                data.SkippedItemArray, skip = _skip_array(left_out), _as_skip(left_out, _second_count(data))
                changed.append("skip")
        elif iface == "ICircularPatternFeatureData":
            both = data.Direction2 and data.Symmetric  # the counts and the angle are then those of either side
            if count is not None:
                if both and (count % 2 == 0 or count < 3):
                    raise SwError(f"{feature} is symmetric about its seed, so its count is odd and 3 or more, not {count}.")
                data.TotalInstances = (count + 1) // 2 if both else int(count)
                changed.append("count")
            if angle is not None:
                step = angle
                if both:  # given from the first instance to the last, as in circular_pattern; SolidWorks holds that of one side, or the one between two
                    step = angle / 2 if data.EqualSpacing else angle / max(_around(data) - 1, 1)
                data.Spacing = rad(step)
                changed.append("angle")
            if both and (angle is not None or count is not None and not data.EqualSpacing) and (total := _spread(data)["angle_total"]) >= 360:
                raise SwError(f"{feature} would go over {total:g} degrees from its first instance to its last and meet itself; give a smaller angle.")
            if reverse is not None:
                data.ReverseDirection = reverse
                changed.append("reverse")
            if skip is not None:
                left_out = _skipped_around(skip, _around(data), data.TotalInstances if data.Direction2 else None)
                data.SkippedItemArray, skip = _skip_array(left_out), _as_skip(left_out)
                changed.append("skip")
        elif iface == "IWizardHoleFeatureData2":
            tapped = data.ThreadEndCondition >= 0  # -1 for the other hole types
            was_deep = _hole_measure(data, _HOLE_DEPTH)
            was_thread = to_mm(data.ThreadDepth) if tapped and data.ThreadEndCondition == C.swEndThreadTypeBLIND else None
            if size is not None:
                std_e, fast_e, std, fastener = _hole_table(data, standard, fastener)
                want, spellings = _drill_size(size)
                stop = data.EndCondition
                stop_at = data.GetEndConditionReference()[0] if stop == C.swEndCondUpToSurface else None
                fit = data.HoleFit if data.HoleFit in (_FIT["close"], _FIT["loose"]) else None
                if fit is not None:  # a new size comes with the normal diameter, whatever fit is named
                    tip = data.DrillAngle
                    data.HoleFit = _FIT["normal"]
                if stop not in (C.swEndCondBlind, C.swEndCondThroughAll):  # with any other end the size is taken and stays what it was
                    data.EndCondition = C.swEndCondThroughAll
                if not any(data.ChangeStandard(std_e, fast_e, text) and _is_size(data, want) for text in spellings):
                    raise SwError(f"Hole Wizard has no size '{size}' in {std}/{fastener}.")
                if fit is not None and fastener != "clearance":
                    data.HoleFit = fit
                elif fit is not None:  # a plain hole does not follow its fit, and loses its tip angle with it
                    if data.EndCondition == C.swEndCondBlind:
                        data.DrillAngle = tip or _DRILL_ANGLE
                    notes.append("The hole has the normal fit of the new size now; for another fit delete it and make it with hole(fit=...).")
                if data.EndCondition != stop:  # through one wall it stays through that wall
                    data.EndCondition = stop
                if stop_at is not None:
                    data.SetEndConditionReference(stop_at)
                changed.append("size")
            was_through = data.EndCondition != C.swEndCondBlind
            if end is not None:
                if end not in ("blind", "through_all"):
                    raise unsupported(f"end='{end}'")
                if end == "blind" and was_through and depth is None:
                    raise SwError(f"{feature} goes through and has no depth of its own: give depth with end='blind'.")
                data.EndCondition = getattr(C, END[end])
                changed.append("end")
            if depth is not None:
                data.EndCondition = C.swEndCondBlind
                changed.append("depth")
            deep = depth or (was_deep if size is not None and tapped and data.EndCondition == C.swEndCondBlind else None)
            if deep is not None:  # a tapped hole takes the depths of its new size from the table unless it is told its own again
                for n in _used(data, _HOLE_DEPTH):  # which one counts goes by the hole type and by the end it was made with
                    setattr(data, n, mm(deep))
            thread = thread_depth
            if thread is not None:
                if not tapped:
                    raise unsupported("thread_depth")
                if data.EndCondition == C.swEndCondBlind and depth is None and was_deep and thread > was_deep + 1e-6:
                    raise SwError(f"The thread ({thread:g} mm) would be deeper than the hole ({was_deep:g} mm); give depth as well.")
                changed.append("thread_depth")
            elif depth is not None and tapped and (was_thread is None or was_thread > depth):
                thread = depth
                notes.append(f"The thread was deeper than the new hole; it is {depth:g} mm deep now, all of the hole. thread_depth sets another depth.")
            elif was_thread is not None and (depth is not None or size is not None):
                thread = was_thread
                if was_deep and depth is not None and depth > was_deep:
                    notes.append(f"The thread stays {thread:.2f} mm deep; thread_depth takes it further.")
            if thread is not None:
                data.ThreadEndCondition = C.swEndThreadTypeBLIND
                data.ThreadDepth = mm(thread)
            if reverse is not None:
                data.ReverseDirection = reverse
                changed.append("reverse")
        elif iface == "IDraftFeatureData2":
            if angle is not None:
                data.Angle = rad(angle)
                changed.append("angle")
            if reverse is not None:
                data.ReverseDirection = reverse
                changed.append("reverse")
        elif iface == "ILoftFeatureData":
            if profiles is not None:
                if len(profiles) < 2:
                    raise SwError("A loft needs two or more profiles.")
                data.Profiles = _dispatch_array([_sketch_feature(doc, x) for x in profiles])
                changed.append("profiles")
            if close is not None:
                data.Close = close
                changed.append("close")
            if merge is not None:
                if t == "BlendCut":
                    raise unsupported("merge (it is a cut)")
                data.Merge = merge
                changed.append("merge")
        elif iface == "ISweepFeatureData":
            if profiles is not None:
                if data.CircularProfile or len(profiles) != 1:
                    raise unsupported("profiles (give one sketch, for a sweep with a sketched profile)")
                data.Profile = _sketch_feature(doc, profiles[0])
                changed.append("profiles")
            if path is not None:
                data.Path = _sketch_feature(doc, path)
                changed.append("path")
            if diameter is not None:
                if not data.CircularProfile:
                    raise unsupported("diameter (the sweep has a sketched profile; edit the sketch)")
                data.CircularProfileDiameter = mm(diameter)
                changed.append("diameter")
            if twist is not None:
                data.TwistControlType = C.swTwistControlConstantTwistAlongPath if twist else C.swTwistControlFollowPath
                data.SetTwistAngle(rad(twist))
                changed.append("twist")
            if merge is not None:
                if t == "SweepCut":
                    raise unsupported("merge (it is a cut)")
                data.Merge = merge
                changed.append("merge")
        elif iface == "IRefPlaneFeatureData":
            first = data.Constraint(0)
            if refs is not None:
                n = sum(1 for i in range(3) if data.Constraint(i))  # GetSelectionsCount is write-only here
                if len(refs) != n:
                    raise SwError(f"{feature} has {n} reference(s); give that many refs in the same order (replacing a reference keeps its role).")
                for i, r in enumerate(_there(doc, feature, refs, new_refs)):
                    data.SetReference(i, g.resolve(doc, r).obj)
                changed.append("refs")
            if distance is not None:
                if not first & C.swRefPlaneReferenceConstraint_Distance:
                    raise unsupported("distance (the plane is not an offset plane)")
                data.SetAngleOrDistance(0, mm(abs(distance)))
                if distance < 0:
                    data.SetConstraint(0, first | C.swRefPlaneReferenceConstraint_OptionFlip)
                changed.append("distance")
            if angle is not None:
                if not first & C.swRefPlaneReferenceConstraint_Angle:
                    raise unsupported("angle (the plane is not an angled plane)")
                data.SetAngleOrDistance(0, rad(abs(angle)))
                if angle < 0:
                    data.SetConstraint(0, first | C.swRefPlaneReferenceConstraint_OptionFlip)
                changed.append("angle")
            if reverse is not None:
                flip = C.swRefPlaneReferenceConstraint_OptionFlip
                data.SetConstraint(0, (first & ~flip) | (flip if reverse else 0))
                changed.append("reverse")
        elif iface == "IVariableFilletFeatureData2":
            if radius is not None:
                raise SwError(f"{feature} has a radius at each vertex: give vertex_radii.")
            if vertex_radii:
                _change_vertex_radii(feature, data, vertex_radii)
                changed.append("vertex_radii")
            if control_points:
                _move_control_points(feature, data, control_points)
                changed.append("control_points")
            too_wide = _overflow_now(data, vertex_radii or [], control_points or [])
        elif iface == "IHelixFeatureData":
            measures = {k: float(v) for k, v in (("pitch", pitch), ("revolutions", revolutions), ("height", height)) if v is not None}
            if measures:
                if data.VariablePitch:
                    raise unsupported(f"{', '.join(measures)} (its pitch varies along it)")
                now = {"pitch": to_mm(data.Pitch), "revolutions": data.Revolution, "height": to_mm(data.Height)}
                data.DefinedBy, m = _helix_measures(data.DefinedBy, now, measures)
                data.Pitch, data.Revolution = mm(m["pitch"]), m["revolutions"]
                if m["height"] is not None:
                    data.Height = mm(m["height"])
                changed += list(measures)
            if start_angle is not None:
                data.StartingAngle = rad(start_angle % 360 or 360)  # SolidWorks takes 0 for no change
                changed.append("start_angle")
            if reverse is not None:
                data.ReverseDirection = reverse
                changed.append("reverse")
        elif iface == "IMoveCopyBodyFeatureData":
            turns = data.TransformType == 2  # 1 is a shift; SolidWorks has no constants for them
            for name, vec, factor in (("translate", translate, mm), ("rotate", rotate, rad)):
                if vec is None:
                    continue
                if turns != (name == "rotate"):
                    raise SwError(f"{feature} only {'turns' if turns else 'shifts'} its bodies, so {name} does not apply. move_body makes the "
                                  f"{'shift' if turns else 'turn'} a feature of its own, next to this one: edit that, or add one with move_body.")
                if len(vec) != 3 or not any(vec):
                    raise SwError(f"{name} needs three numbers that are not all 0; to undo the move, delete or suppress {feature} with feature_action.")
                data.TransformX, data.TransformY, data.TransformZ = (factor(v) for v in vec)
                changed.append(name)
            if count is not None:
                if not data.Copy:
                    raise unsupported("count (it moves the bodies and makes no copies)")
                data.NumberOfCopies = int(count)
                changed.append("count")
        elif iface == "IScaleFeatureData":
            if scale is not None:
                data.IsUniform = True
                data.ScaleUniform = float(scale)
                changed.append("scale")
        elif iface == "IWrapSketchFeatureData":
            if depth is not None:
                if data.Type == C.swWrapSketchType_Scribe:
                    raise unsupported("depth (a scribed wrap only splits the face)")
                if depth <= 0:
                    raise SwError(f"depth must be above 0, got {depth:g}.")
                data.Thickness = mm(depth)
                changed.append("depth")
        elif iface == "IRefAxisFeatureData":
            if refs is not None:  # SolidWorks works out the axis type from the new references
                data.SetSelections(_dispatch_array([g.resolve(doc, r).obj for r in _there(doc, feature, refs, new_refs)]))
                changed.append("refs")
        elif iface == "ISketchPatternFeatureData":
            if path is not None:
                data.Sketch = _sketch_feature(doc, path).GetSpecificFeature2()
                changed.append("path")
        elif iface == "ICurveDrivenPatternFeatureData":
            if data.D1IsEqualSpaced:
                raise SwError(f"{feature} spreads its copies evenly over the curve with SolidWorks' own equal spacing, which can hang SolidWorks for good: delete it "
                              "and make it again with driven_pattern, which works the spacing out and leaves a pattern that can be changed.")
            if count is not None:
                data.D1InstanceCount = int(count)
                changed.append("count")
        elif iface == "ISurfExtrudeFeatureData":
            if depth is not None:
                data.SetDepth(True, mm(depth))
                changed.append("depth")
        elif iface == "IFreePointCurveFeatureData":
            if points is not None:
                data.PointArray = _doubles(through)
                changed.append("points")
        elif iface == "ICombineBodiesFeatureData":
            if operation is not None:
                notes += [cut] if (cut := _set_operation(data, operation)) else []
                changed.append("operation")
        elif iface == "IMoveFaceFeatureData":
            if distance is not None:
                if data.MoveType != C.swMoveFaceTypeOffset:
                    raise unsupported("distance (it shifts or turns faces and does not offset them; change its dimensions with set_dimensions)")
                if distance <= 0:
                    raise SwError(f"distance must be above 0, got {distance:g}. reverse goes the other way (true: into the part).")
                spacing_dims.append((f"D1@{f.Name}", mm(distance)))  # SolidWorks does not take it from the definition
                changed.append("distance")
        if iface in _MEASURES:
            numbers = dict(length=length, angle=angle, radius=radius, thickness=thickness, height=height, depth=depth, distance=distance, spacing=spacing)
            changed += _set_measures(iface, data, {k: v for k, v in numbers.items() if v is not None})
        if reverse is not None and iface in _TURNED_ROUND:
            setattr(data, _TURNED_ROUND[iface], reverse)
            changed.append("reverse")
        if features is not None and iface in _COPIES:
            _set_seeds(doc, feature, iface, data, features)
            changed.append("features")
        if iface == "IChamferFeatureData2" and angle is not None:
            data.Type = C.swChamferAngleDistance  # a chamfer with two distances takes an angle and does not use it
            data.EdgeChamferAngle = rad(angle)
            changed.append("angle")
        if edges is not None:
            if iface not in ("ISimpleFilletFeatureData2", "IChamferFeatureData2"):
                raise unsupported("edges")
            if iface == "ISimpleFilletFeatureData2" and data.Type != C.swConstRadiusFillet:
                raise unsupported("edges (it goes between faces)")
            rounded = _edges_from(doc, _there(doc, feature, edges, new_edges), None)
            data.Edges = _dispatch_array(rounded)
            changed.append("edges")
        if iface == "ISimpleFilletFeatureData2" and (radius is not None or rounded) and data.Type == C.swConstRadiusFillet:
            now = mm(radius) if radius is not None else data.DefaultRadius  # which answers the old radius until the definition is given back
            too_wide = _fillet_overflow(rounded or SW.cast_all(data.Edges, "IEdge"), max(now, data.DefaultDistance if data.AsymmetricFillet else 0.0))
        given = {k for k, v in dict(end=end, depth=depth, depth2=depth2, reverse=reverse, flip_side_to_cut=flip_side_to_cut, merge=merge, angle=angle,
                                    radius=radius, distance=distance, thickness=thickness, count=count, spacing=spacing, count2=count2,
                                    spacing2=spacing2, size=size, thread_depth=thread_depth, diameter=diameter, twist=twist, profiles=profiles, path=path,
                                    close=close, refs=refs, up_to=up_to, offset=offset, start_offset=start_offset, skip=skip, distance2=distance2,
                                    vertex_radii=vertex_radii, pitch=pitch, revolutions=revolutions, height=height, start_angle=start_angle,
                                    translate=translate, rotate=rotate, scale=scale, features=features, length=length, points=points,
                                    control_points=control_points, operation=operation).items() if v is not None}
        if ignored := sorted(given - set(changed)):
            raise unsupported(", ".join(ignored))
        if not changed:
            raise SwError("Nothing to change: give at least one new value.")
        if iface in ("ILinearPatternFeatureData", "ICircularPatternFeatureData") and not data.BodyPattern:
            seeds = [x.Name for x in SW.cast_all(data.PatternFeatureArray, "IFeature")]
    except BaseException:
        _let_go(data)
        raise
    if len(changed) > len(spacing_dims):
        _redefine(doc, f, data, f"SolidWorks rejected the new definition of {feature}; the old one is kept.")
    else:
        _let_go(data)
    for name, value in spacing_dims:
        dim = SW.cast(doc.Parameter(name), "IDimension")
        if dim.SetSystemValue3(value, C.swSetValue_InAllConfigurations, None) not in (0, None):
            done = [c for c in changed if c not in ("spacing", "spacing2", "distance")]
            raise SwError(f"SolidWorks rejected the new value of {name}." + (f" Changed before that: {', '.join(done)}." if done else ""))
    SW.rebuild(doc)
    out = result(doc, f, "feature")
    out["changed"] = changed
    if checked:
        asked = {k: v for k, v in dict(length=length, angle=angle, radius=radius, thickness=thickness, height=height, depth=depth, distance=distance, spacing=spacing,
                                       count=count, count2=count2, spacing2=spacing2, skip=skip, reverse=reverse, features=features, path=path, operation=operation).items() if k in changed}
        now, remark = _check_edit(doc, f, iface, asked, was, shape)
        out["now"] = now
        notes += [remark] if remark else []
        if iface == "ISketchPatternFeatureData" and (points_of := now.get("path") or path):
            out["instances"] = _user_points(doc, points_of) + 1  # the seed as well
        if iface in _COPIES[:4] and "features" in now and ("instances" in out or iface != "ISketchPatternFeatureData"):  # linear and circular ones are counted below, whatever has changed
            copies = out.get("instances", now.get("count", 2)) - 1  # a mirror makes one
            notes += [short] if (short := _missed(doc, f, now["features"], copies, "reverse" if "count" in now else "")) else []
        if iface in ("IEndCapFeatureData", "IGussetFeatureData"):
            from .tools_weldment import describe_plates

            notes += describe_plates(doc, f.Name)
    elif iface == "IFreePointCurveFeatureData":
        got = list(SW.cast(f.GetDefinition(), iface).PointArray)
        if len(got) != len(through) or math.dist(got, through) > 1e-7:
            raise SwError(f"SolidWorks took the change of {f.Name} but its points are now {[[to_mm(c) for c in got[i:i + 3]] for i in range(0, len(got), 3)]}. Take it back with undo.")
        out["points"] = len(points or [])
    if broke := {n: e for n, e in _errors_after(doc, f.Name).items() if broken.get(n) != e}:
        out["broken_later"] = broke  # the tool has done what was asked, so it is told and not taken back
        notes.append("The change left errors in the features listed in broken_later: edit those as well, or take this change back.")
    if notes:
        out["note"] = " ".join(notes)
    if too_wide:
        out["warning"] = _swallowed(too_wide)
    if iface == "IWizardHoleFeatureData2":
        data = _hole_data(f)
        out["diameter_mm"] = _hole_measure(data, _HOLE_DIAMETER)
        if depth is not None and abs((deep := _hole_measure(data, _HOLE_DEPTH) or 0) - depth) > 1e-3:
            raise SwError(f"SolidWorks took the change of {f.Name} but left it {deep:g} mm deep. Take it back with undo, or delete the hole and make it again.")
        if data.EndCondition == floors[1] != C.swEndCondThroughAll and _floors(f, data) > floors[0]:  # through all, only a counterbore's floor can be new
            out["warning"] = f"{f.Name} came out of the body before and does not any more, or not all round: give it a depth= that is enough now, or take the change back with undo."
        if was_through and data.EndCondition == C.swEndCondBlind and data.DrillAngle <= 0:  # and it does not take one afterwards
            flat = "The hole was made through and keeps a flat bottom as a blind one. For a drill tip, delete it and make it with hole(depth=...)."
            out["note"] = f"{out['note']} {flat}" if "note" in out else flat
    elif iface in ("ILinearPatternFeatureData", "ICircularPatternFeatureData"):
        out["instances"] = _instances(f, iface)
        if iface == "ICircularPatternFeatureData" and (data := SW.cast(f.GetDefinition(), iface)).Direction2 and data.Symmetric:
            out.update(_spread(data))
        if (short := _missed(doc, f, seeds, out["instances"] - 1)) and short not in out.get("note", ""):
            out["note"] = f"{out['note']} {short}" if "note" in out else short
    elif iface == "IHelixFeatureData":
        out.pop("volume_mm3", None)
        out.update(_helix_facts(f))
    elif iface == "IVariableFilletFeatureData2":
        out["vertex_radii"] = _vertex_radii_now(doc, f)
        if off := _other_radii(out["vertex_radii"], vertex_radii or []):
            raise SwError(f"SolidWorks took the change of {f.Name} but did not give it these radii: {off}. Take it back with undo.")
        if at := _control_points_now(doc, f):
            out["control_points"] = at
            if any(abs(at[cp["index"]][k] - cp[k]) > 1e-3 for cp in control_points or [] for k in ("position", "radius") if k in cp):
                raise SwError(f"SolidWorks took the change of {f.Name} but its control points are now {at}. Take it back with undo.")
    elif iface == "IMoveCopyBodyFeatureData":
        out["bodies"] = [b.Name for b in g.bodies(doc)]
    elif t == "RefPlane":
        out["plane"] = _plane_at(f)
    elif t == "RefAxis":
        ax = [round(to_mm(v), 4) + 0.0 for v in SW.cast(f.GetSpecificFeature2(), "IRefAxis").GetRefAxisParams()]
        out["axis"] = {"start_mm": ax[:3], "end_mm": ax[3:6]}
    return out


# ------------------------------------------------------------------------------------------ reference geometry


@tool(WRITES)
def ref_plane(
    mode: Annotated[Literal["offset", "angle", "midplane", "normal_to_curve", "three_points", "tangent", "parallel_at_point"], Field(description=(
        "offset: parallel at a distance from refs[0]; angle: through refs[1] (edge/axis) at an angle to refs[0]; midplane: halfway between refs[0] and refs[1]; "
        "normal_to_curve: square to the curve refs[0] (an edge, 'sketch:Path' or 'Helix/Spiral1') at its start, at the point refs[1] or at a distance along it, "
        "for sweep profiles; three_points: through three points; tangent: touching the cylinder refs[0] on the side of its face@x,y,z point, parallel to the "
        "plane or flat face refs[1] (or at angle to it), or touching the cylinder or cone refs[0] at the point refs[1] on it (keyways, flats and bosses on tubes); parallel_at_point: parallel to refs[0] through the point refs[1]."))],
    refs: Annotated[list[str], Field(description="Reference planes, faces, edges or axes; points are 'vertex@x,y,z' (a corner of the model, or the end of the curve) or 'point:Name'.")],
    distance: Annotated[float, Field(description="Offset distance in mm (negative: on the other side, as with flip). normal_to_curve: how far along the curve from its start.")] = 0.0,
    angle: Annotated[float, Field(description="Angle in degrees (negative: the other way, as with flip).")] = 0.0,
    flip: Annotated[bool, Field(description="Put the plane on the other side.")] = False,
) -> dict:
    """Reference plane for sketches, mirrors and sections. Returns where it is (plane: origin_mm and normal)."""
    if distance and mode not in ("offset", "normal_to_curve") or angle and mode not in ("angle", "tangent"):
        raise SwError(f"{'distance' if distance and mode not in ('offset', 'normal_to_curve') else 'angle'} does not apply to mode='{mode}'; leave it out.")
    if flip and mode not in ("offset", "angle", "tangent"):
        raise SwError(f"flip does not apply to mode='{mode}', where there is only one such plane; leave it out.")
    doc = SW.active("part")
    C = SW.C
    doc.ClearSelection2(True)
    if mode in _PLANE_REFS:
        least, most, needs = _PLANE_REFS[mode]
        if not least <= len(refs) <= most:
            raise SwError(f"{mode} needs {needs}, got {len(refs)} reference(s).")
        if mode == "normal_to_curve":
            return _plane_on_curve(doc, refs, distance)
        if mode == "tangent":
            return _tangent_plane(doc, refs, angle, flip)
        for i, r in enumerate(refs):
            ref = g.resolve(doc, r)
            if mode == "three_points" or i == 1:
                _need_point(ref)
            ref.select(doc, mark=i)
        on = C.swRefPlaneReferenceConstraint_Coincident
        return _new_plane(doc, (on, 0, on, 0, on, 0) if mode == "three_points" else (C.swRefPlaneReferenceConstraint_Parallel, 0, on, 0, 0, 0),
                          "The points must not lie on one line." if mode == "three_points" else f"{refs[0]} must be a plane or a flat face.")
    # SolidWorks takes the side from the flip option; a negative offset or angle it takes as 0
    if (distance if mode == "offset" else angle) < 0:
        distance, angle, flip = abs(distance), abs(angle), not flip
    fl = C.swRefPlaneReferenceConstraint_OptionFlip if flip else 0
    for i, r in enumerate(refs[:3]):
        g.select(doc, r, mark=i)
    if mode == "offset":
        return _new_plane(doc, (C.swRefPlaneReferenceConstraint_Distance | fl, mm(distance), 0, 0, 0, 0))
    if mode == "angle":
        if len(refs) < 2:
            raise SwError("angle mode needs a plane and an edge or axis.")
        return _new_plane(doc, (C.swRefPlaneReferenceConstraint_Angle | fl, rad(angle), C.swRefPlaneReferenceConstraint_Coincident, 0, 0, 0))
    if len(refs) < 2:
        raise SwError("midplane mode needs two planes or faces.")
    return _new_plane(doc, (C.swRefPlaneReferenceConstraint_MidPlane, 0, C.swRefPlaneReferenceConstraint_MidPlane, 0, 0, 0))


# how many references the modes made of constraints take, and which
_PLANE_REFS = {
    "normal_to_curve": (1, 2, "a curve, and a point if the plane is not to be at its start"),
    "three_points": (3, 3, "three points"),
    "tangent": (2, 2, "a cylindrical or conical face, and a plane it is parallel to or a point on it"),
    "parallel_at_point": (2, 2, "a plane or flat face, and a point"),
}


def _new_plane(doc: Any, constraints: tuple, hint: str = "") -> dict:
    """Make the plane from what is selected, and say where it is."""
    before = _last_feature(doc).Name
    doc.FeatureManager.InsertRefPlane(*constraints)
    out = created_since(doc, before, "reference plane", hint)
    out["plane"] = _plane_at(g.feature_by_name(doc, out["feature"]))
    return out


def _is_point(ref: g.Ref) -> bool:
    return ref.kind == "vertex" or ref.kind == "feature" and ref.obj.GetTypeName2() == "RefPoint"


def _need_point(ref: g.Ref) -> None:
    if not _is_point(ref):
        raise SwError(f"{ref.label} is not a point; give a corner as 'vertex@x,y,z' (list_edges gives them) or a reference point as 'point:Name'.")


def _pick(doc: Any, obj: Any, mark: int) -> None:
    """Select an edge or vertex, a sketch segment or point, or a reference point."""
    sm = SW.cast(doc.SelectionManager, "ISelectionMgr")
    data = SW.cast(sm.CreateSelectData(), "ISelectData")
    data.Mark = mark
    feature = SW.try_cast(obj, "IFeature")
    if not (feature.Select2(True, mark) if feature is not None else (SW.try_cast(obj, "IEntity") or obj).Select4(True, data)):
        raise SwError("SolidWorks would not select the curve or the point on it.")


def _curve_pieces(doc: Any, name: str, whole: bool = False) -> list[tuple[Any, list[tuple[Any, list[float]]]]]:
    """A curve (an edge, a sketch, or a helix or another curve feature) as its pieces, each with its ends: the start and the
    end point, and where they are (model metres). A closed piece has none. With `whole`, a sketch
    with something else in it is refused instead of leaving that out."""
    ref = g.resolve(doc, f"feature:{name}" if ":" not in name and g.feature_by_name(doc, name) is not None else _curve_ref(name))
    if ref.kind == "feature" and ref.obj.GetTypeName2() in ("ProfileFeature", "3DProfileFeature"):
        sk = SW.cast(ref.obj.GetSpecificFeature2(), "ISketch")
        put = list if sk.Is3D() else SketchFrame(sk).to_model
        out = []
        for seg in SW.cast_all(sk.GetSketchSegments(), "ISketchSegment"):
            kind = {SW.C.swSketchLINE: "ISketchLine", SW.C.swSketchARC: "ISketchArc", SW.C.swSketchSPLINE: "ISketchSpline"}.get(seg.GetType())
            if whole and kind is None and not seg.ConstructionGeometry:
                raise SwError(f"{name} has something other than lines, arcs and splines in it, so its length is not known here: give spacing.")
            if seg.ConstructionGeometry or kind is None:
                continue
            x = SW.cast(seg, kind)
            pts = list(x.GetPoints2() or []) if kind == "ISketchSpline" else [] if kind == "ISketchArc" and x.IsCircle() else [x.GetStartPoint2(), x.GetEndPoint2()]
            out.append((seg, [(p, put([p.X, p.Y, p.Z])) for p in SW.cast_all(pts[:1] + pts[-1:], "ISketchPoint")]))
        return out
    curve = SW.try_cast(ref.obj.GetSpecificFeature2(), "IReferenceCurve") if ref.kind == "feature" else None
    edges = SW.cast_all(curve.GetSegments(), "IEdge") if curve is not None else [ref.obj] if ref.kind == "edge" else []
    if not edges:
        raise SwError(f"{name} is not a curve; give an edge ('edge@x,y,z'), a sketch ('sketch:Name') or a helix by its name.")
    ends = [SW.cast_all([v for v in (e.GetStartVertex(), e.GetEndVertex()) if v is not None], "IVertex") for e in edges]
    return [(e, [(v, list(v.GetPoint())[:3]) for v in vs]) for e, vs in zip(edges, ends)]


def _free_ends(points: list[list[float]]) -> list[int]:
    """Which of the end points of the pieces of a chain no other piece shares: its two ends, or none when it is closed."""
    return [i for i, p in enumerate(points) if all(j == i or math.dist(p, q) > 1e-7 for j, q in enumerate(points))]


def _curve_length(doc: Any, name: str) -> tuple[float, bool]:
    """How long a curve is, all of its pieces together (m), and whether it is closed."""
    pieces = _curve_pieces(doc, name, whole=True)
    ends = [[at for _, at in ps] for _, ps in pieces]
    points = [p for e in ends for p in e]
    met, free = {0}, _free_ends(points)
    while more := [i for i, e in enumerate(ends) if i not in met and any(math.dist(p, q) <= 1e-7 for p in e for k in met for q in ends[k])]:
        met.update(more)
    forks = any(sum(math.dist(p, q) <= 1e-7 for q in points) > 2 for p in points)
    if len(met) != len(pieces) or len(free) not in (0, 2) or forks:
        raise SwError(f"{name} is not one line from end to end, so its length does not say how far apart the copies go: give spacing.")
    return sum(x.GetLength() if getattr(x, "GetLength", None) else g.edge_length(x) for x, _ in pieces), not free


def _plane_on_curve(doc: Any, refs: list[str], along: float) -> dict:
    """A plane square to a curve: at its start, at a point of it, or `along` (mm) from its start."""
    if along and len(refs) > 1:
        raise SwError("Give the point as refs[1] or as a distance along the curve, not both.")
    if along < 0:
        raise SwError("distance runs along the curve from its start, so it cannot be negative.")
    C = SW.C
    pieces = _curve_pieces(doc, refs[0])
    if not pieces:
        raise SwError(f"{refs[0]} has no lines, arcs or splines.")
    ends = [(i, piece, k, p, at) for i, (piece, ps) in enumerate(pieces) for k, (p, at) in enumerate(ps)]
    free = [ends[i] for i in _free_ends([e[4] for e in ends])] or ends
    piece = pieces[0][0]
    point: Any = None
    if len(refs) > 1:
        m = re.fullmatch(r"\s*vertex@([^,/]+),([^,]+),([^,]+)", refs[1], re.I)  # an end of the curve; that of a sketch is no vertex of the model
        want = [mm(float(c)) for c in m.groups()] if m and all(_is_number(c) for c in m.groups()) else None
        if at := next((e for e in ends if want and math.dist(e[4], want) < 1e-5), None):
            piece, point = at[1], at[3]
        elif len(pieces) > 1:
            raise SwError(f"{refs[1]} is not at an end of one of the pieces of {refs[0]}, which has several.")
        else:
            _need_point(ref := g.resolve(doc, refs[1]))
            point = ref.obj
    elif along and len(pieces) > 1:
        raise SwError(f"{refs[0]} has several pieces, and distance runs along one; give the end of a piece as refs[1] ('vertex@x,y,z').")
    elif not along:
        if not free:
            raise SwError(f"{refs[0]} is closed, so it has no start: give a point on it as refs[1], or a distance along it.")
        # of a sketch the end a line was started from, before one it was drawn to; of a curve feature its first one, as curve() tells it
        _, piece, _, point, _ = free[0] if SW.try_cast(piece, "IEdge") is not None else min(free, key=lambda e: e[2])

    def make() -> dict:
        doc.ClearSelection2(True)
        _pick(doc, piece, 0)
        _pick(doc, point, 1)
        runs = _runs_along(piece, point)  # now: an edge may be gone once the plane is made
        out = _new_plane(doc, (C.swRefPlaneReferenceConstraint_Perpendicular, 0, C.swRefPlaneReferenceConstraint_Coincident, 0, 0, 0))
        n = out["plane"]["normal"]
        off = math.degrees(math.acos(min(1.0, abs(sum(a * b for a, b in zip(runs, n))) / (math.hypot(*runs) * math.hypot(*n))))) if runs else 0.0
        if off > 0.1:
            raise SwError(f"SolidWorks made the plane {off:.1f} degrees off square to {refs[0]} at that point, so it was removed again. Give the edge or the sketch "
                          "the curve was made from as refs[0] instead.")
        return out

    with _or_nothing(doc):
        if not along:
            return make()
        doc.ClearSelection2(True)
        _pick(doc, piece, 0)
        made = doc.FeatureManager.InsertReferencePoint(C.swRefPointAlongCurve, C.swRefPointAlongCurveDistance, mm(along), 1)
        if not made or made[0] is None:
            raise SwError(f"SolidWorks could not go {along:g} mm along {refs[0]}; it may be shorter than that.")
        point = SW.cast(made[0], "IFeature")
        out = make()
    out["point"] = point.Name
    return out


def _runs_along(piece: Any, point: Any) -> list[float] | None:
    """The direction of an edge at a point of it (a vertex or a reference point), to compare a plane square to it with. None for
    a piece of a sketch: SolidWorks keeps the pieces of a curve feature as edges of their own, and those it can mistake."""
    if (edge := SW.try_cast(piece, "IEdge")) is None:
        return None
    vertex = SW.try_cast(point, "IVertex")
    at = vertex.GetPoint() if vertex is not None else SW.cast(SW.cast(SW.cast(point, "IFeature").GetSpecificFeature2(), "IRefPoint").GetRefPoint(), "IMathPoint").ArrayData
    curve = SW.cast(edge.GetCurve(), "ICurve")
    return list(curve.Evaluate2(curve.GetClosestPointOn(*list(at)[:3])[3], 1))[3:6]


def _is_number(text: str) -> bool:
    try:
        return math.isfinite(float(text))
    except ValueError:
        return False


def _tangent_plane(doc: Any, refs: list[str], angle: float, flip: bool) -> dict:
    C = SW.C
    face, other = (g.resolve(doc, r) for r in refs)
    surf = SW.cast(face.obj.GetSurface(), "ISurface") if face.kind == "face" else None
    if surf is None or not (surf.IsCylinder() or surf.IsCone()):
        raise SwError(f"{refs[0]} is not a cylindrical or conical face.")
    touch = C.swRefPlaneReferenceConstraint_Tangent
    if _is_point(other):
        if angle or flip:
            raise SwError("angle and flip go with a plane in refs[1]; at a point there is one tangent plane.")
        face.select(doc, mark=0)
        other.select(doc, mark=1)
        return _new_plane(doc, (touch, 0, C.swRefPlaneReferenceConstraint_Coincident, 0, 0, 0), f"{refs[1]} must lie on the face.")
    if surf.IsCone():  # SolidWorks makes one parallel to the axis then, which cuts through the cone
        raise SwError(f"A plane that touches a cone is given by a point on it: put 'vertex@x,y,z' or 'point:Name' in place of {refs[1]} "
                      "(normal_to_curve with a distance along its rim makes such a point).")
    second = ((C.swRefPlaneReferenceConstraint_Angle | (C.swRefPlaneReferenceConstraint_OptionFlip if angle < 0 else 0), rad(abs(angle))) if angle
              else (C.swRefPlaneReferenceConstraint_Parallel, 0))
    side = 0

    def make() -> dict:
        doc.ClearSelection2(True)
        face.select(doc, mark=0)
        other.select(doc, mark=1)
        return _new_plane(doc, (touch | side, 0, *second, 0, 0), f"{refs[1]} must be a plane or flat face that a plane touching {refs[0]} can be {'at that angle' if angle else 'parallel'} to.")

    out = make()
    # there are two such planes, one on each side: the face was given by a point, so the one nearer to that is meant
    if refs[0].strip().lower().startswith("face@"):
        p = [float(c) for c in refs[0].partition("@")[2].split(",")]
        prm = list(surf.CylinderParams)
        d = sum((a - to_mm(b)) * c for a, b, c in zip(p, prm[:3], out["plane"]["normal"]))
        o = sum((a - to_mm(b)) * c for a, b, c in zip(out["plane"]["origin_mm"], prm[:3], out["plane"]["normal"]))
        flip = flip != (d * o < -1e-9)
    if flip:
        _discard(doc, g.feature_by_name(doc, out["feature"]))
        side = C.swRefPlaneReferenceConstraint_OptionReferenceFlip
        out = make()
    return out


def _plane_at(f: Any) -> dict:
    arr = list(SW.cast(SW.cast(f.GetSpecificFeature2(), "IRefPlane").Transform, "IMathTransform").ArrayData)
    return {"origin_mm": [round(to_mm(v), 4) + 0.0 for v in arr[9:12]], "normal": [round(v, 6) + 0.0 for v in arr[6:9]]}


@tool(WRITES)
def ref_axis(
    refs: Annotated[list[str], Field(description="A cylindrical face, a linear edge, or two planes.")],
) -> dict:
    """Reference axis (for circular patterns, revolves and angled planes)."""
    doc = SW.active("part")
    doc.ClearSelection2(True)
    before = _last_feature(doc).Name
    for r in refs:
        g.select(doc, r)
    doc.InsertAxis2(True)
    return created_since(doc, before, "reference axis")


AxisRef = Annotated[str | None, Field(description="Axis from geometry: along this straight edge or axis, or square to this flat face (out of the part) or plane.")]


@tool(WRITES)
def coordinate_system(
    origin: Annotated[list[float] | str, Field(description="[x, y, z] in mm, or a point it stays with when the part changes: a corner ('vertex@x,y,z') or 'point:Name'.")] = [0.0, 0.0, 0.0],  # noqa: B006
    rotate: Annotated[list[float] | None, Field(description="Axes by numbers: turned [about X, about Y, about Z] in degrees from the part's (about Z first, then Y, then X, as in move_body). Origin by numbers only.")] = None,
    x: AxisRef = None,
    y: AxisRef = None,
    z: AxisRef = None,
    flip: Annotated[list[Literal["x", "y", "z"]] | None, Field(description="Turn these of the axes given by geometry round (an edge can point either way; the result says which).")] = None,
    name: Annotated[str | None, Field(description="Name in the tree, e.g. 'CNC zero'.")] = None,
) -> dict:
    """Coordinate system: a named frame, e.g. the datums of a fixture. It changes no other result by itself: name it in
    mass_properties(coordinate_system=...) for the inertia in it, or in export(coordinate_system=...) for a file with its origin and
    axes; other tools go on in the model's own frame. Its axes come from numbers (rotate) or, in a part, from one or two of x, y and
    z, e.g. origin='vertex@0,0,0', x='edge@20,0,0', z='face@20,10,0'. Returns where it is and which way its axes point."""
    axes = {k: v for k, v in (("x", x), ("y", y), ("z", z)) if v}
    if len(axes) > 2:
        raise SwError("Two axes say it all (the third is square to both): leave one of x, y and z out.")
    if axes and rotate:
        raise SwError("Give the axes by rotate or by x, y and z, not both.")
    if stray := [k for k in flip or [] if k not in axes]:
        raise SwError(f"flip turns axes given by geometry round, and {', '.join(stray)} is not one of them.")
    at = None if isinstance(origin, str) else [float(c) for c in origin]
    if at is not None and len(at) != 3 or rotate is not None and len(rotate) != 3:
        raise SwError("origin is [x, y, z] in mm and rotate three angles in degrees, [about X, about Y, about Z].")
    if at is None and rotate:
        raise SwError("rotate goes with an origin in numbers; with a point of the model give the axes by x, y or z.")
    doc = SW.active()
    if doc_kind(doc) == "drawing" or (axes or at is None) and doc_kind(doc) != "part":
        raise SwError("A coordinate system needs a part or an assembly." if doc_kind(doc) == "drawing"
                      else "In an assembly a coordinate system is given by numbers: origin=[x, y, z] and rotate.")
    if name and g.feature_by_name(doc, name) is not None:
        raise SwError(f"There is already a feature named '{name}'.")
    if axes or at is None:
        point = g.resolve(doc, origin if at is None else "vertex@" + ",".join(map(str, at)))
        _need_point(point)
        given = {k: _direction(doc, r) for k, r in axes.items()}
        if len(given) == 2:
            (a, u), (b, v) = ((k, d) for k, (_, d) in given.items())
            if abs(dot := sum(p * q for p, q in zip(u, v))) > 1e-5:
                raise SwError(f"{axes[a]} and {axes[b]} are at {math.degrees(math.acos(max(-1.0, min(1.0, dot)))):.3f} degrees, and two axes are "
                              f"at 90. Give one of them, or another edge or face for {b}.")
        entities = [_dispatch_array([given[k][0]]) if k in given else None for k in "xyz"]
        make = lambda: doc.FeatureManager.CreateCoordinateSystem(point.obj, *entities)  # noqa: E731
        want = {k: d for k, (_, d) in given.items()}
    else:
        turn = [rad(a % 360) for a in rotate or [0.0] * 3]
        make = lambda: doc.FeatureManager.CreateCoordinateSystemUsingNumericalValues(True, *(mm(c) for c in at), True, *turn)  # noqa: E731
        want = dict(zip("xyz", _turned_axes(rotate or [0.0] * 3)))
    doc.ClearSelection2(True)
    with _or_nothing(doc):
        made = make()
        out = result(doc, made, "coordinate system", "The origin must be a corner or point, and the axes straight edges, axes, flat faces or planes.")
        f = SW.cast(made, "IFeature")
        now = _frame_at(f)
        for k in flip or []:
            data = SW.cast(f.GetDefinition(), "ICoordinateSystemFeatureData")
            data.AccessSelections(doc, None)
            setattr(data, f"{k.upper()}Flipped", not getattr(data, f"{k.upper()}Flipped"))
            _redefine(doc, f, data, f"SolidWorks would not turn the {k} axis round.")
            was, now = now, _frame_at(f)
            if math.dist(now[f"{k}_axis"], [-c for c in was[f"{k}_axis"]]) > 1e-4:
                raise SwError(f"SolidWorks did not turn the {k} axis round.")
        # an edge gives a line, not a way along it, so an axis from geometry may come out as its opposite
        off = [k for k, d in want.items() if min(math.dist(now[f"{k}_axis"], d), math.dist(now[f"{k}_axis"], [-c for c in d]) if axes else 9.0) > 1e-4]
        if off or at is not None and math.dist(now["origin_mm"], at) > 1e-3:
            raise SwError(f"The coordinate system came out as {now}, not as asked, so it was removed again.")
        if name:
            f.Name = name
            if f.Name != name:
                raise SwError(f"SolidWorks would not name it '{name}' (it made that '{f.Name}'); choose another name.")
    return {"feature": f.Name, "type": out["type"], **now}


def _turned_axes(rotate: list[float]) -> list[list[float]]:
    """The X, Y and Z axes of a frame turned by these degrees about the part's Z, then its Y, then its X."""
    (sx, cx), (sy, cy), (sz, cz) = ((math.sin(rad(a)), math.cos(rad(a))) for a in rotate)
    out = []
    for x, y, z in ([1, 0, 0], [0, 1, 0], [0, 0, 1]):
        x, y = x * cz - y * sz, x * sz + y * cz
        x, z = x * cy + z * sy, z * cy - x * sy
        y, z = y * cx - z * sx, y * sx + z * cx
        out.append([x, y, z])
    return out


def _frame_at(f: Any) -> dict[str, list[float]]:
    m = list(SW.cast(SW.cast(f.GetDefinition(), "ICoordinateSystemFeatureData").Transform, "IMathTransform").ArrayData)
    axes = {f"{k}_axis": [round(c, 6) + 0.0 for c in m[3 * i:3 * i + 3]] for i, k in enumerate("xyz")}
    return {"origin_mm": [round(to_mm(c), 4) + 0.0 for c in m[9:12]], **axes}


def _direction(doc: Any, ref: str) -> tuple[Any, list[float]]:
    """A straight edge, an axis, a flat face or a plane, with the direction it gives: along it, or square to it."""
    it = g.resolve(doc, ref)
    if it.kind == "edge" and (curve := SW.cast(it.obj.GetCurve(), "ICurve")).IsLine():
        return it.obj, list(curve.LineParams)[3:6]
    if it.kind == "face" and SW.cast(it.obj.GetSurface(), "ISurface").IsPlane():
        return it.obj, list(it.obj.Normal)[:3]
    kind = it.obj.GetTypeName2() if it.kind == "feature" else ""
    if kind == "RefPlane":
        return it.obj, _plane_at(it.obj)["normal"]
    if kind == "RefAxis":
        p = list(SW.cast(it.obj.GetSpecificFeature2(), "IRefAxis").GetRefAxisParams())
        return it.obj, [(b - a) / math.dist(p[:3], p[3:6]) for a, b in zip(p[:3], p[3:6])]
    raise SwError(f"{ref} gives no direction; give a straight edge ('edge@x,y,z'), an axis, a flat face or a plane.")


def _select_bodies(doc: Any, refs: list[str] | None, mark: int) -> list[Any]:
    """Select bodies (all surface bodies when refs is None) with the given mark; SolidWorks' knit and thicken
    only see bodies selected with mark 1."""
    objs = [g.resolve(doc, r if r.startswith("body:") else f"body:{r}").obj for r in refs] if refs else g.surface_bodies(doc)
    if not objs:
        raise SwError("There are no surface bodies; make them with surface().")
    names = [SW.cast(b, "IBody2").Name for b in objs]
    if twice := sorted({n for n in names if names.count(n) > 1}):
        raise SwError(f"Named more than once: {', '.join(twice)}.")
    doc.ClearSelection2(True)
    sm = SW.cast(doc.SelectionManager, "ISelectionMgr")
    for b in objs:
        data = SW.cast(sm.CreateSelectData(), "ISelectData")
        data.Mark = mark
        if not SW.cast(b, "IBody2").Select2(True, data):
            raise SwError(f"Could not select {SW.cast(b, 'IBody2').Name}.")
    return objs


_KNIT_TOLERANCE = 0.0025  # mm


@tool(WRITES)
def knit_surfaces(
    bodies: Annotated[list[str] | None, Field(description="Surface bodies to knit ('body:Name' from list_bodies); default all of them.")] = None,
    form_solid: Annotated[bool, Field(description="Make a solid when the surfaces close a volume (a skin around a bay, a fairing).")] = False,
    tolerance: Annotated[float, Field(ge=0.0001, le=0.1, description="Knit tolerance, mm: edges closer than this are joined. SolidWorks knits gaps up to 0.1 mm; close wider ones with fill_surface.")] = _KNIT_TOLERANCE,
) -> dict:
    """Knit surface bodies along their shared edges into one surface, or into a solid when they enclose a volume."""
    doc = SW.active("part")
    with _or_nothing(doc):
        out = _knit(doc, bodies, form_solid, tolerance)
        if form_solid and not out["solid"]:
            raise SwError("The knit did not close into a solid; check for gaps or a missing face (list_bodies). The surfaces are "
                          "as they were: add what is missing, or knit without form_solid.")
    return out


def _knit(doc: Any, bodies: list[str] | None, form_solid: bool, tolerance: float) -> dict:
    """Join surface bodies (all of them when none are named), into a solid when that is wanted and they close a volume:
    'solid' in the result tells."""
    before_s, before_solid = len(g.surface_bodies(doc)), len(g.bodies(doc))
    picked = _select_bodies(doc, bodies, 1)
    if len(picked) < 2 and not form_solid:
        raise SwError("Knit needs two or more surface bodies.")
    # without the gap filters the tolerance counts for nothing (any gap up to 0.1 mm is closed) and no solid is formed; with
    # them faces in one plane are merged into one unless that is switched off
    f = doc.FeatureManager.InsertSewRefSurface(True, form_solid, form_solid, mm(tolerance), mm(tolerance))
    out = result(doc, f, "surface knit", "The surfaces must meet along shared edges (within the tolerance).")
    after_s, after_solid = len(g.surface_bodies(doc)), len(g.bodies(doc))
    out.update(surface_bodies=after_s, solid_bodies=after_solid, solid=after_solid > before_solid)
    if not out["solid"] and len(picked) > 1 and after_s >= before_s:
        raise SwError(f"The surfaces were not joined; {'each of them must share an edge with another' if len(picked) > 2 else 'they must share an edge'} within the tolerance ({tolerance:g} mm)"
                      + (", as SolidWorks joins all of them or none" if len(picked) > 2 else "") + "." + (" tolerance=0.1 closes the widest gaps that SolidWorks knits." if tolerance < 0.1 else ""))
    return out


@tool(WRITES)
def thicken(
    body: Annotated[str, Field(description="Surface body to thicken ('body:Name' from list_bodies).")],
    thickness: Annotated[float, Field(gt=0, description="Thickness in mm (each side when side='both').")],
    side: Annotated[Literal["normal", "reverse", "both"], Field(description="Grow along the surface normal, against it, or both ways.")] = "normal",
    merge: Annotated[bool, Field(description="Merge with solids it touches.")] = True,
) -> dict:
    """Thicken a surface into a solid: skins, fairings and panels modelled as surfaces, made solid for mass
    properties, drawings and manufacture."""
    doc = SW.active("part")
    before = _volume(doc) or 0.0
    _select_bodies(doc, [body], 1)
    with _or_nothing(doc):
        f = doc.FeatureManager.FeatureBossThicken(mm(thickness), {"normal": 0, "reverse": 1, "both": 2}[side], 0, False, merge, True, True)
        out = result(doc, f, "thicken", "The surface may curve too tightly for that thickness.")
        if (out.get("volume_mm3") or 0.0) <= before:
            raise SwError("The thicken added no material (it may lie inside a solid it merges with), so it was removed again.")
    return out


def _with_split_halves(faces: list[Any]) -> list[Any]:
    """Add the other pieces of split round faces (STEP and IGES imports split each cylinder, cone, sphere and torus into halves),
    so a hole or its countersink is selected whole: SolidWorks moves no half. The pieces are found across their shared edges: a
    hole on the same axis elsewhere is another hole."""
    out = list(faces)
    for f in out:  # grows while it is walked
        if (a := _surface_of(f))[0] not in ("cylinder", "cone", "sphere", "torus"):
            continue
        for e in SW.cast_all(f.GetEdges() or [], "IEdge"):
            for n in SW.cast_all([x for x in e.GetTwoAdjacentFaces2() or [] if x is not None], "IFace2"):
                if not any(SW.app.IsSame(n, x) == 1 for x in out) and _same_surface(a, _surface_of(n)):
                    out.append(n)
    return out


def _faces_from(doc: Any, refs: list[str]) -> list[Any]:
    out = []
    for r in refs:
        ref = g.resolve(doc, r)
        if ref.kind != "face":
            raise SwError(f"{r} is not a face.")
        out.append(ref.obj)
    return out


def _hole_cavity(doc: Any, faces: list[Any], cones: bool = False) -> list[Any]:
    """Grow a selection that holds a hole's bore into the whole hole: coaxial cylinders (counterbores), cones
    (countersinks, drill points) and planar faces bounded only by circles (counterbore floors, blind hole bottoms)
    that touch it, repeated until nothing more joins; `cones`: also from a countersink. Other selections are returned unchanged."""
    def axis_of(f: Any) -> tuple[list[float], list[float]] | None:
        s = SW.cast(f.GetSurface(), "ISurface")
        if s.IsCylinder():
            p = list(s.CylinderParams)
            return p[0:3], p[3:6]
        if s.IsCone():
            p = list(s.ConeParams)
            return p[0:3], p[3:6]
        return None

    def coaxial(a: tuple, b: tuple) -> bool:
        (o1, d1), (o2, d2) = a, b
        if abs(abs(sum(d1[i] * d2[i] for i in range(3))) - 1) > 1e-7:
            return False
        v = [o2[i] - o1[i] for i in range(3)]
        t = sum(v[i] * d1[i] for i in range(3))
        return math.dist(o2, [o1[i] + d1[i] * t for i in range(3)]) < 1e-6

    def hole_wall(f: Any) -> bool:  # a concave cylinder or cone on the bore's axis
        ax = axis_of(f)
        return ax is not None and bool(f.FaceInSurfaceSense()) and any(coaxial(b, ax) for b in bores)

    def floor(f: Any, chosen: list[Any]) -> bool:
        """A planar face ringed by circles whose every neighbour is a hole wall or already chosen (a counterbore
        floor or a blind hole's bottom; a boss top has its convex outside wall as a neighbour and stays)."""
        edges = SW.cast_all(f.GetEdges() or [], "IEdge")
        if not edges or not all(SW.cast(e.GetCurve(), "ICurve").IsCircle() for e in edges):
            return False
        for e in edges:
            for n in SW.cast_all(e.GetTwoAdjacentFaces2() or [], "IFace2"):
                if SW.app.IsSame(n, f) != 1 and not any(SW.app.IsSame(n, x) == 1 for x in chosen) and not hole_wall(n):
                    return False
        return True

    out = list(faces)
    bores = [a for f in out if (a := axis_of(f)) is not None and (cones or SW.cast(f.GetSurface(), "ISurface").IsCylinder()) and f.FaceInSurfaceSense()]
    if not bores:
        return out
    grown = True
    while grown:
        grown = False
        for f in list(out):
            for e in SW.cast_all(f.GetEdges() or [], "IEdge"):
                for n in SW.cast_all(e.GetTwoAdjacentFaces2() or [], "IFace2"):
                    if any(SW.app.IsSame(n, x) == 1 for x in out):
                        continue
                    surf = SW.cast(n.GetSurface(), "ISurface")
                    if hole_wall(n) or (surf.IsPlane() and floor(n, out)):
                        out.append(n)
                        grown = True
    return out


@tool(WRITES)
def delete_faces(
    faces: Annotated[list[str], Field(min_length=1, description=(
        "Faces to remove ('face@x,y,z'). For a hole one bore face is enough: the rest of the hole (other halves of a split "
        "cylinder, counterbore, countersink, floor) is added automatically."))],
    patch: Annotated[bool, Field(description="Heal the gap by extending the neighbouring faces (removes holes, pockets, fillets and bosses); false leaves an open surface.")] = True,
) -> dict:
    """Direct editing: delete faces and heal the body, to remove holes, pockets, fillets or logos from any body,
    including imported STEP and IGES parts that have no feature history (defeaturing supplier models)."""
    doc = SW.active("part")
    picked = _with_split_halves(_hole_cavity(doc, _with_split_halves(_faces_from(doc, faces))))
    before_faces, before_vol = len(g.faces(doc)), _volume(doc)
    doc.ClearSelection2(True)
    for f in picked:
        g.Ref(f, "face", "face").select(doc, mark=1)
    with _or_nothing(doc):
        ok = doc.InsertDeleteFace2(1 if patch else 0)
        doc.ClearSelection2(True)
        SW.rebuild(doc)
        if not ok or len(g.faces(doc)) >= before_faces:
            raise SwError("SolidWorks could not delete and heal those faces; include every face of the feature (all walls and the floor).")
    out: dict[str, Any] = {"deleted_faces": len(picked)}
    if (v := _volume(doc)) is not None:
        out["volume_mm3"] = v
        if before_vol is not None:
            out["volume_change_mm3"] = round(v - before_vol, 3)
    return out


def _surface_of(face: Any) -> tuple[str, list[list[float]], list[float], list[float]]:
    """What a face lies on, as (kind, points, direction, sizes) in metres, so that it can be found again after a move. The
    points of a plane or a cylinder say only where it is, not where the face begins; of a free-form face there is one on it."""
    s = SW.cast(face.GetSurface(), "ISurface")
    if s.IsPlane():
        return "plane", [list(s.PlaneParams)[3:6]], list(face.Normal)[:3], []
    side = [float(bool(face.FaceInSurfaceSense()))]
    if s.IsCylinder():
        p = list(s.CylinderParams)
        return "cylinder", [p[:3]], p[3:6], [p[6], *side]
    if s.IsCone():
        p = list(s.ConeParams)
        reach = p[6] / math.tan(p[7])  # its axis points at the tip
        return "cone", [[a + b * reach for a, b in zip(p, p[3:6])]], p[3:6], [p[7], *side]
    if s.IsSphere():
        p = list(s.SphereParams)
        return "sphere", [p[:3]], [], [p[3], *side]
    if s.IsTorus():
        p = list(s.TorusParams)
        return "torus", [p[:3]], p[3:6], [*p[6:8], *side]
    box = face.GetBox
    box = list(box() if callable(box) else box)
    return "other", [list(face.GetClosestPointOn(*[(box[k] + box[k + 3]) / 2 for k in range(3)]))[:3]], [], []


def _same_surface(a: tuple, b: tuple, tol: float = 2e-7) -> bool:
    """Whether two answers of _surface_of are one surface: a plane that looks the same way, or a round one of the same size about
    the same axis. Lengths may differ by `tol` metres."""
    (kind, (p,), d, sizes), (kind2, (q,), d2, sizes2) = a, b
    if kind != kind2 or kind == "other" or any(abs(x - y) > tol for x, y in zip(sizes, sizes2)):
        return False
    away = [y - x for x, y in zip(p, q)]
    if kind == "sphere":
        return math.hypot(*away) < tol
    along = sum(x * y for x, y in zip(d, d2))
    if (along if kind in ("plane", "cone") else abs(along)) < 1 - 1e-10:
        return False
    t = sum(x * y for x, y in zip(away, d))
    if kind == "plane":
        return abs(t) < tol
    if kind == "cylinder":
        return math.hypot(*(x - t * y for x, y in zip(away, d))) < tol
    return math.hypot(*away) < tol


def _turned(v: list[float], axis: list[float], angle: float) -> list[float]:
    """A vector turned about a direction by the right-hand rule."""
    c, s, along = math.cos(angle), math.sin(angle), sum(x * y for x, y in zip(v, axis))
    across = [axis[1] * v[2] - axis[2] * v[1], axis[2] * v[0] - axis[0] * v[2], axis[0] * v[1] - axis[1] * v[0]]
    return [x * c + y * s + z * along * (1 - c) for x, y, z in zip(v, across, axis)]


def _shifted(surface: tuple, by: list[float]) -> tuple:
    kind, points, d, sizes = surface
    return kind, [[x + y for x, y in zip(p, by)] for p in points], d, sizes


def _swung(surface: tuple, at: list[float], axis: list[float], angle: float) -> tuple:
    kind, points, d, sizes = surface
    turned = [[x + y for x, y in zip(at, _turned([a - b for a, b in zip(p, at)], axis, angle))] for p in points]
    return kind, turned, _turned(d, axis, angle) if d else d, sizes


def _axis_line(doc: Any, ref: str) -> tuple[g.Ref, list[float], list[float]]:
    """A straight edge or reference axis to turn about: (it, a point on it in metres, its direction). An edge runs from its start to
    its end as list_edges gives them, an axis as ref_axis gives them."""
    r = g.resolve(doc, ref)
    ends = None
    if r.kind == "edge":
        info = g.edge_info(r.obj, 0)
        ends = ([mm(c) for c in info["start"]], [mm(c) for c in info["end"]]) if info["type"] == "line" else None
    elif r.kind == "feature" and (axis := SW.try_cast(r.obj.GetSpecificFeature2(), "IRefAxis")) is not None:
        p = list(axis.GetRefAxisParams())
        ends = p[:3], p[3:6]
    if ends is None:
        raise SwError(f"{ref} is no straight edge or reference axis to turn about; ref_axis makes one, for example through a hole.")
    d = [b - a for a, b in zip(*ends)]
    n = math.hypot(*d)
    return r, ends[0], [c / n for c in d]


def _offset(face: Any, surface: tuple, by: float) -> tuple | None:
    """Where the surface of a face lies when the face moves by so much along its outward normal; None for a round one that
    would shrink to nothing, or when SolidWorks does not tell the normal of a free-form one."""
    kind, (p,), d, sizes = surface
    if kind == "other":
        n = SW.cast(face.GetSurface(), "ISurface").EvaluateAtPoint(*p)
        if not n:
            return None
        d = [-c if face.FaceInSurfaceSense() else c for c in list(n)[:3]]
    if kind in ("plane", "other"):
        return kind, [[a + by * b for a, b in zip(p, d)]], surface[2], sizes
    out = -by if sizes[-1] else by  # away from the axis or centre: the material of a hole is outside
    if kind == "cone":  # the angle stays, so its tip moves along the axis, which points at it
        return kind, [[a + out / math.sin(sizes[0]) * b for a, b in zip(p, d)]], d, sizes
    *more, r, side = sizes
    return (kind, [p], d, [*more, r + out, side]) if r + out > 1e-7 else None


def _missing_after(doc: Any, wanted: list[tuple]) -> int:
    """How many of the surfaces that faces were to lie on after a move are not there."""
    there = [_surface_of(f) for f in g.faces(doc)]
    return sum(not (_on_a_face(doc, w[1][0]) if w[0] == "other" else any(_same_surface(w, s) for s in there)) for w in wanted)


def _on_a_face(doc: Any, p: list[float]) -> bool:
    return any((q := f.GetClosestPointOn(*p)) is not None and math.dist(p, list(q)[:3]) < 1e-6 for f in g.faces(doc))


@tool(WRITES)
def move_faces(
    faces: Annotated[list[str], Field(min_length=1, description=(
        "Faces to move ('face@x,y,z'). One bore or countersink face of a hole is enough: the other halves of a split cylinder or cone go with it, and with translate or angle the whole hole "
        "(counterbore, countersink, floor). Of a pocket give all walls and the floor (`faces` in recognize_features)."))],
    distance: Annotated[float | None, Field(description="Offset along each face's outward normal, mm (negative moves inward; a hole gets wider).")] = None,
    translate: Annotated[list[float] | None, Field(description="Instead: shift the faces by [dx, dy, dz] mm and keep their size, e.g. [4, 0, 0] to move a hole, a boss or a wall.")] = None,
    about: Annotated[str | None, Field(description="Instead: turn the faces about this straight edge or axis ('edge@x,y,z', 'axis:Name'), together with angle.")] = None,
    angle: Annotated[float | None, Field(gt=-180, lt=180, description="Degrees to turn by, right-handed about the direction of the edge (from its start to its end in list_edges) or axis; the result gives that direction.")] = None,
) -> dict:
    """Direct editing: offset, shift or tilt faces of any body, including imported parts with no feature history. Offset thickens a
    wall, lengthens a boss or opens up a clearance: move_faces(faces, distance=-0.5). Shift moves a hole or boss to another place:
    move_faces(faces=['face@-50,10,33'], translate=[4, 0, 2]). Tilt turns a wall about one of its edges: about='edge@60,0,0', angle=5.
    The neighbouring faces are extended or trimmed to meet the moved ones. It is checked that the faces are where they
    were to go, and what could not be checked is said in `note`; a move that cannot be made leaves nothing behind."""
    if (about is None) != (angle is None):
        raise SwError("To turn faces give both about (a straight edge or an axis) and angle.")
    if sum(x is not None for x in (distance, translate, angle)) != 1:
        raise SwError("Give one of distance (offset), translate (shift) or about with angle (turn).")
    if distance == 0 or angle == 0 or translate is not None and len(translate) == 3 and not any(translate):
        raise SwError(f"A {'turn' if angle == 0 else 'move'} of 0 changes nothing; give {'an angle in degrees' if angle == 0 else 'a distance in mm'}.")
    if translate is not None and len(translate) != 3:
        raise SwError("translate is [dx, dy, dz] in mm.")
    doc = SW.active("part")
    C = SW.C
    before = _volume(doc)
    what, by = "offset" if distance is not None else "turn" if about else "shift", [mm(c) for c in translate or []]
    _, at, along = _axis_line(doc, about) if about else (None, [], [])

    def moving() -> list[Any]:
        """The faces to move: those given, and with a shift or a turn all of a hole."""
        picked = _with_split_halves(_faces_from(doc, faces))
        return picked if distance is not None else _with_split_halves(_hole_cavity(doc, picked, cones=True))

    picked = moving()
    was = [_surface_of(f) for f in picked]
    free: list[tuple[tuple, tuple]] = []  # free-form faces of an offset: the point looked at, before and after
    if distance is not None:
        goals = [_offset(f, s, mm(distance)) for f, s in zip(picked, was)]
        free = [(s, w) for s, w in zip(was, goals) if w and w[0] == "other"]
        wanted = [w for w in goals if w and w[0] != "other"]
    else:
        wanted = [_swung(s, at, along, rad(angle)) if about else _shifted(s, by) for s in was]
    if distance is None and all(_same_surface(s, w) for s, w in zip(was, wanted)):
        raise SwError(f"These faces {'turn' if about else 'slide'} within themselves, so the part would stay as it is. "
                      f"{'Take another axis' if about else 'Give a direction across them'}, or all faces of the feature.")
    solids = len(g.bodies(doc))

    def make(reverse: bool) -> dict:
        # looked up each time: a feature made and taken out again leaves the faces held before dead
        doc.ClearSelection2(True)
        for f in moving():
            g.Ref(f, "face", "face").select(doc, mark=1)
        if about:
            g.select(doc, about, mark=4)
            feat = doc.FeatureManager.InsertMoveFace3(C.swMoveFaceTypeRotate, reverse, rad(abs(angle)), 0.0, None, None, C.swEndCondBlind, 0.0)
        elif distance is not None:
            feat = doc.FeatureManager.InsertMoveFace3(C.swMoveFaceTypeOffset, distance < 0, 0.0, mm(abs(distance)), None, None, C.swEndCondBlind, 0.0)
        else:
            feat = doc.FeatureManager.InsertMoveFace3(C.swMoveFaceTypeTranslate, False, 0.0, 0.0, _doubles(by), None, C.swEndCondBlind, 0.0)
        out = result(doc, feat, "move face", f"The faces must be on a solid, and the {what} must not collapse a neighbouring face."
                     + ("" if distance is not None else " Faces cannot be moved right out of the body."))
        if distance is not None and before is not None and out.get("volume_mm3") == before:
            raise SwError("The face move changed nothing, so it was removed again.")
        wrong, notes = None, []
        # the point of a free-form face can be trimmed off on its way; it has not moved when that is still where it was
        unseen = [s for s, w in free if not _on_a_face(doc, w[1][0])]
        stuck = sum(_on_a_face(doc, s[1][0]) for s in unseen)
        if missing := _missing_after(doc, wanted) + stuck:
            wrong = f"{missing} of the {len(picked)} faces did not end up where they were to go"
        elif str(out.get("rebuild", "")).startswith("error"):
            wrong = f"the feature has an {out['rebuild']}"
        elif (now := len(g.bodies(doc))) != solids and distance is None:
            wrong = f"it leaves {now} solid bodies instead of {solids}"
        elif now != solids:  # a slot widened until the part falls in two: that can be what is wanted
            notes.append(f"The part is in {now} solid bodies now instead of {solids}; delete {out['feature']} with feature_action if that was not meant.")
        if unchecked := len(unseen) + len(picked) - len(wanted) - len(free):
            notes.append(f"Whether {unchecked} of the {len(picked)} faces moved by {distance:g} mm could not be checked (free-form, or a radius that shrinks to nothing); measure them.")
        if notes:
            out["note"] = " ".join(notes)
        if wrong:
            raise SwError(f"SolidWorks made the {what}, but {wrong}, so it was removed again. Look at what the faces meet on their way "
                          "(screenshot, list_faces), or move them less far.")
        return out

    # Which way SolidWorks counts an angle goes by the edge, so it is told from where the faces end up.
    for reverse in (False, True) if about else (False,):
        try:
            with _or_nothing(doc):
                out = make(reverse)
            break
        except LeftBehind:  # the other way would begin from a part that is not as it was
            raise
        except SwError:
            if reverse or not about:
                raise
    out["moved_faces"] = len(picked)
    if distance is not None:
        out["dimensions"] = [f"D1@{out['feature']}"]
        return out
    out.update({"turned": {"about": about, "direction": [round(c, 6) + 0.0 for c in along], "angle": angle}} if about else {"moved_by": [float(c) for c in translate or []]})
    if before is not None and "volume_mm3" in out:
        out["volume_change_mm3"] = round(out["volume_mm3"] - before, 3)
    from .tools_inspect import _dims_of

    if dims := [d["name"].rsplit("@", 1)[0] for d in _dims_of(g.feature_by_name(doc, out["feature"]))]:
        out["dimensions"] = dims
    return out


@tool(WRITES)
def fill_surface(
    edges: Annotated[list[str], Field(min_length=1, description="Closed loop of boundary edges to fill ('edge@x,y,z'), of solids or surfaces.")],
    knit: Annotated[bool, Field(description="Knit the patch to the surface bodies it borders (and those they border in turn), and make a solid if that closes a volume (knit.solid in the result).")] = False,
    continuity: Annotated[Literal["contact", "tangent"], Field(description="contact: the patch meets its neighbours at any angle; tangent: it goes on from them without a crease (a domed end on a tube).")] = "contact",
) -> dict:
    """Patch a surface across a closed loop of edges: close openings in skins, cap ducts and fairings, repair
    missing faces of imported models."""
    doc = SW.active("part")
    objs = _edges_from(doc, edges, None)
    owners = {b.Name: b for b in SW.cast_all([e.GetBody() for e in objs], "IBody2")} if knit else {}
    if solid := [n for n, b in owners.items() if b.GetType() != SW.C.swSheetBody]:
        raise SwError(f"knit joins the patch to surface bodies, but these edges belong to the solid {solid[0]}. Call without knit.")
    with _or_nothing(doc):
        out, patch = _patch(doc, objs, continuity == "tangent")
        if knit:
            out["knit"] = _knit(doc, _bordering(doc, [*owners, patch.Name]), True, _KNIT_TOLERANCE)
    return out


def _patch(doc: Any, edges: list[Any], tangent: bool = False) -> tuple[dict, Any]:
    """A surface across a closed loop of edges: what fill_surface returns, and the new body."""
    import pythoncom
    from win32com.client import VARIANT

    from .tools_surface import kink, ways_on

    ways = ways_on(edges) if tangent else []
    before = {b.Name for b in g.surface_bodies(doc)}
    doc.ClearSelection2(True)
    feat = doc.FeatureManager.InsertFillSurface2(1, 0, _dispatch_array(edges), VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_I4, [int(tangent)] * len(edges)), None, None)
    out = result(doc, feat, "fill surface", "The edges must form one closed loop.")

    def patch() -> Any:
        if not (new := [b for b in g.surface_bodies(doc) if b.Name not in before]):
            raise SwError("The fill made no surface; the edges must form one closed loop.")
        return new[0]

    if tangent:
        def left() -> float | None:
            return kink(SW.cast_all(patch().GetFaces(), "IFace2"), ways)

        no = "SolidWorks could not make the patch go on smoothly from its neighbours{}. Use continuity='contact', or fill it in smaller steps."
        if (angle := left()) is not None and angle > 1:  # a dome that folds back into its tube is as tangent to it, and SolidWorks takes that side
            feat = SW.cast(feat, "IFeature")
            data = SW.cast(feat.GetDefinition(), "IFillSurfaceFeatureData")
            data.AccessSelections(doc, None)
            data.ReverseSurface = not data.ReverseSurface
            _redefine(doc, feat, data, no.format(""))
            out, angle = result(doc, feat, "fill surface"), left()
        if angle is None or angle > 1:
            raise SwError(no.format(f": a kink of {angle:.1f} degrees was left" if angle else ""))
    body = patch()
    out["patch"] = {"name": body.Name, "area_mm2": _area_mm2(body)} | ({"edge_angle_deg": round(angle, 3)} if tangent else {})
    return out, body


def _area_mm2(body: Any) -> float:
    return round(sum(f.GetArea() for f in SW.cast_all(body.GetFaces(), "IFace2")) * 1e6, 3)


def _bordering(doc: Any, names: list[str]) -> list[str]:
    """The named surface bodies with those that meet them along an open edge, and so on: what a knit can join, without
    the other surfaces of the part (a parting surface, a cutting tool)."""
    rims = {}
    for b in g.surface_bodies(doc):
        rim = [e for e in SW.cast_all(b.GetEdges() or [], "IEdge") if None in (list(e.GetTwoAdjacentFaces2() or []) + [None])[:2]]
        rims[b.Name] = [(e, [mm(c) for c in g.edge_info(e, 0)["mid"]]) for e in rim]

    def on(p: list[float], e: Any) -> bool:
        q = e.GetClosestPointOn(*p)
        return q is not None and math.dist(p, list(q)[:3]) < 1e-5

    out = list(names)
    for n in out:  # grows while it is walked
        out += [m for m in rims if m not in out and any(on(p, f) or on(q, e) for e, p in rims.get(n, []) for f, q in rims[m])]
    return out


@tool(WRITES)
def trim_surface(
    target: Annotated[str, Field(description="Surface body to trim ('body:Name').")],
    tool_body: Annotated[str, Field(description="Surface body that cuts it ('body:Name').")],
    keep: Annotated[list[float], Field(min_length=3, max_length=3, description="A point [x, y, z] mm on the piece of the target to keep.")],
) -> dict:
    """Trim a surface body with another surface and keep one piece: cut skins to a boundary, open windows and
    access panels in fairings, shape surfaces before knitting them into a solid."""
    doc = SW.active("part")
    fm = doc.FeatureManager
    p = [mm(c) for c in keep]

    def spot(body: Any) -> list[float] | None:
        """The point to keep, where it lies on this piece."""
        near = [list(q)[:3] for f in SW.cast_all(body.GetFaces(), "IFace2") if (q := f.GetClosestPointOn(*p)) is not None]
        return next((q for q in near if math.dist(p, q) < 1e-5), None)

    def select(body: Any, mark: int, at: list[float] | None = None) -> None:
        data = SW.cast(SW.cast(doc.SelectionManager, "ISelectionMgr").CreateSelectData(), "ISelectData")
        data.Mark = mark
        if at:
            data.X, data.Y, data.Z = at
        body.Select2(True, data)

    def pieces_of(remove: bool) -> list[Any]:
        """The target divided, as SolidWorks shows it before it is asked which pieces to keep, or to remove."""
        doc.SetPickMode()  # ends a division that was shown and not used: the next one would come to nothing
        doc.ClearSelection2(True)
        select(tl, 1)
        select(tgt, 2)
        return SW.cast_all(fm.GetPreTrimmedBodies(tgt) or [], "IBody2") if fm.PreTrimSurface(False, False, False, remove) else []

    def on_first(piece: Any) -> list[float] | None:
        """A point of the piece on the first face of the target. SolidWorks goes by the point that a piece is picked at, and it sees no other face:
        with a point elsewhere it keeps another piece or opens a message box, and without one it keeps any piece."""
        for face in SW.cast_all(piece.GetFaces(), "IFace2"):
            box = face.GetBox()
            at = g._inner_point(face, [(a + b) / 2 for a, b in zip(box[:3], box[3:])], False)
            if (q := first.GetClosestPointOn(*at)) is not None and math.dist(at, q[:3]) < 1e-7:
                return at
        return None

    tgt, tl = _body(doc, target), _body(doc, tool_body)
    first = SW.cast(tgt.GetFaces()[0], "IFace2")
    # asked first, because SolidWorks opens a message box when they do not meet, and waits there
    copies = [SW.cast(b.Copy(), "IBody2") for b in (tgt, tl)]  # held, because their edges are gone when they are
    met = SW.cast_all(copies[0].GetIntersectionEdges(copies[1]) or [], "IEdge")[::2]  # each of them on both bodies
    if not met:
        raise SwError(f"{tool_body} does not cross {target}, so it cannot trim it. Make the tool surface longer, or move it.")
    short = _ends_inside(tgt, met)
    del met, copies
    with _or_nothing(doc):
        pieces = pieces_of(remove=False)
        there = [x for x in pieces if spot(x)]
        no = None
        if len(pieces) < 2:
            no = "The tool surface must cut the target into two pieces or more."
        elif not there:
            no = f"{keep} is not on any piece of the target."
        elif len(there) > 1:
            no = f"{keep} lies on the cut itself: give a point inside the piece to keep."
        elif at := on_first(there[0]):
            select(there[0], 2, at)
        else:
            rest = [(x, on_first(x)) for x in pieces_of(remove=True) if not spot(x)]
            if not rest or not all(at for _, at in rest):
                no = (f"SolidWorks cannot tell the piece at {keep} from the others, because the target is made of several faces. Make the tool surface "
                      "smaller, so that it cuts only this piece off.")
            else:
                for x, at in rest:
                    select(x, 2, at)
        if no:
            doc.SetPickMode()
            doc.ClearSelection2(True)
            raise SwError(no)
        feat = SW.cast(fm.PostTrimSurface(False), "IFeature")
        doc.ClearSelection2(True)
        kept = [x for x in g.surface_bodies(doc) if x.Name == feat.Name] if feat is not None else []
        if not kept or spot(kept[0]) is None:
            raise SwError(f"SolidWorks could not trim the surface so that the piece at {keep} stays; nothing was changed.")
        out = result(doc, feat, "surface trim")
        out["area_mm2"] = _area_mm2(kept[0])
        if short:
            out["note"] = (f"{tool_body} ends inside {target}, at {[round(to_mm(c), 3) for c in short]}, and SolidWorks went on with the cut from there to an edge in a way of "
                           "its own. Check the shape, or undo it and make the tool surface longer.")
        return out


def _ends_inside(sheet: Any, cut: list[Any]) -> list[float] | None:
    """A place (m) where a line across a surface body ends before it comes to an edge of it, or None."""
    ends = [list(prm[k:k + 3]) for e in cut if e.GetCurve() is not None and (prm := e.GetCurveParams2()) for k in (0, 3)]  # GetCurve comes first, says SolidWorks' help
    loose = [p for i, p in enumerate(ends) if not any(math.dist(p, q) < 1.1e-4 for j, q in enumerate(ends) if j != i)]  # knitted faces can be 0.1 mm apart
    rim = [e for e in SW.cast_all(sheet.GetEdges() or [], "IEdge") if None in (list(e.GetTwoAdjacentFaces2() or []) + [None])[:2]]
    return next((p for p in loose if not any((q := e.GetClosestPointOn(*p)) is not None and math.dist(p, list(q)[:3]) < 1e-5 for e in rim)), None)


def _reach(body: Any, frame: Any) -> tuple[float, float]:
    """How far a body reaches on the normal side of a sketch plane, and on the other side (mm)."""
    o = frame.to_model([0.0, 0.0, 0.0])
    n = [p - q for p, q in zip(frame.to_model([0.0, 0.0, 1.0]), o)]
    out = []
    for sign in (1.0, -1.0):
        found, *p = body.GetExtremePoint(*[sign * c for c in n])
        if not found:
            raise SwError("Could not measure the part against the parting plane.")
        out.append(to_mm(sign * frame.to_sketch(p)[2]))
    return out[0], out[1]


def _shrink(doc: Any, body: Any, surface_ref: str | None, plane: str, k: float) -> tuple[Any, str | None, list[float]]:
    """Scale the part, and the parting surface with it so that the two still line up, by k about the point of the parting
    plane in line with the part's centroid. Returns the scaled body and surface, and that point (metres)."""
    from .tools_sketch import start_sketch

    mark = _tree_end(doc)
    start_sketch(on=plane)
    frame = SketchFrame(SW.cast(doc.SketchManager.ActiveSketch, "ISketch"))
    _discard_after(doc, mark)
    q = frame.to_sketch(list(body.GetMassProperties(1.0))[:3])
    fixed = frame.to_model([q[0], q[1], 0.0])
    before = {b.Name for b in _all_bodies(doc)}
    doc.ClearSelection2(True)
    for b in [body] + ([_body(doc, surface_ref)] if surface_ref else []):
        g.Ref(b, "body", b.Name).select(doc, mark=1)
    result(doc, doc.FeatureManager.InsertScale(SW.C.swScaleAboutOrigin, True, k, k, k), "scale for the shrinkage")
    shift = [to_mm(c * (1 - k)) for c in fixed]  # scaling about the origin moved that point; put it back
    if math.dist(shift, [0.0] * 3) > 1e-6:
        move_body(bodies=[f"body:{b.Name}" for b in _all_bodies(doc) if b.Name not in before], translate=shift)
    solid = [b for b in g.bodies(doc) if b.Name not in before]
    sheet = [b.Name for b in g.surface_bodies(doc) if b.Name not in before]
    if len(solid) != 1 or len(sheet) != (1 if surface_ref else 0):
        raise SwError("SolidWorks could not scale the part for shrinkage.")
    return solid[0], f"body:{sheet[0]}" if sheet else None, fixed


def _split_by_surface(doc: Any, up: str, down: str, surface_ref: str, frame: Any) -> tuple[str, str]:
    """Join the two blocks, copy the result, and cut each copy with the parting surface so one keeps each side.
    Returns (cavity body, core body): the cavity is the piece on the parting plane's normal side."""
    srf_name = _body(doc, surface_ref).Name
    whole = combine(operation="add", main=f"body:{up}", tools=[f"body:{down}"])["feature"]
    before = {x.Name for x in g.bodies(doc)}
    move_body(bodies=[f"body:{whole}"], copy=True)
    other = [x.Name for x in g.bodies(doc) if x.Name not in before]
    if len(other) != 1:
        raise SwError("Could not copy the mould block.")
    pieces = []
    for name, flip in ((whole, False), (other[0], True)):
        doc.ClearSelection2(True)
        sm = SW.cast(doc.SelectionManager, "ISelectionMgr")
        data = SW.cast(sm.CreateSelectData(), "ISelectData")
        data.Mark = 0
        SW.cast(g.resolve(doc, f"body:{srf_name}").obj, "IBody2").Select2(False, data)  # the surface body itself, not its faces
        before = {x.Name for x in g.bodies(doc)}
        res = doc.FeatureManager.InsertCutSurface(flip, 0, True, False, _dispatch_array([g.resolve(doc, f"body:{name}").obj]))
        doc.ClearSelection2(True)
        if (res[0] if isinstance(res, tuple) else res) is None:
            raise SwError("The parting surface does not cut the mould block in two; it must run right across the block (it may need extending).")
        new = [x for x in g.bodies(doc) if x.Name not in before and x.Name != name] or [x for x in g.bodies(doc) if x.Name not in before]
        if len(new) != 1:
            raise SwError("The parting surface cut a block into more than two pieces; it must run right across it once.")
        pieces.append(new[0])

    def height(b: Any) -> float:  # centroid along the parting plane's normal
        c = list(SW.cast(b, "IBody2").GetMassProperties(1.0))[:3]
        return frame.to_sketch(c)[2]

    cavity, core = sorted(pieces, key=height, reverse=True)
    return cavity.Name, core.Name


@tool(WRITES)
def mould_split(
    parting_plane: Annotated[str, Field(description="Plane (or planar face) of a flat parting line, e.g. 'plane:Top'.")],
    margin: Annotated[float, Field(gt=0, description="Mould block wall around the part, mm.")] = 20.0,
    above: Annotated[float, Field(gt=0, description="Block height on the plane's normal side (cavity), mm; more than the part reaches there.")] = 30.0,
    below: Annotated[float, Field(gt=0, description="Block depth on the other side (core), mm; more than the part reaches there.")] = 30.0,
    shrinkage: Annotated[float, Field(ge=0, lt=10, description="Scale the part (and the parting surface with it) up by this percentage first (moulding or casting shrinkage); what lies on the parting plane stays on it.")] = 0.0,
    part: Annotated[str | None, Field(description="The part body ('body:Name'); default the only solid body.")] = None,
    parting_surface: Annotated[str | None, Field(description=(
        "For a stepped or curved parting line: a surface body ('body:Name', e.g. from surface() or knit_surfaces) that runs "
        "through the part along its parting line and right across the mould block; the halves split along it instead "
        "of the plane, which then only sets the block's orientation and extent."))] = None,
    parting: Annotated[Literal["auto"] | None, Field(description=(
        "'auto' finds the parting line on the part (stepped or curved too), runs the parting surface out from it, closes through holes, and splits "
        "along that; the plane then only sets the direction the mould opens in. Undercuts are refused by name. Default: the flat plane, or parting_surface."))] = None,
    walls: Annotated[Literal["cavity", "core"], Field(description="parting='auto': the half that forms walls without draft that either half could form; the parting line runs along their other edge.")] = "cavity",
) -> dict:
    """Mould or layup tool halves: a cavity block on one side of the parting line and a core block on the other,
    each with the part's shape cut out (composite layup tools, cast and moulded parts). The parting line is flat
    (the parting plane), follows a parting surface, or is found on the part (parting='auto'). parting.opens tells whether the halves come
    apart square to the plane, and a warning where they catch. draft_check compares the directions first (both_halves are the faces the
    parting line has to cross); it does not judge the plane given here. The part is left as it is (scaled by the shrinkage, if any)."""
    if parting and parting_surface:
        raise SwError("Give parting='auto' or a parting_surface, not both.")
    if walls != "cavity" and not parting:
        raise SwError("walls goes with parting='auto'; a flat plane or a parting_surface already says which half forms them.")
    doc = SW.active("part")
    solids = g.bodies(doc)
    body = _body(doc, part) if part else (solids[0] if len(solids) == 1 else None)
    if body is None:
        raise SwError("The part has several bodies; name the one to mould with part='body:Name'.")
    if parting_surface and _body(doc, parting_surface).GetType() != SW.C.swSheetBody:  # check before anything is built
        raise SwError(f"{parting_surface} is not a surface body.")
    with _or_nothing(doc):
        return _mould_halves(doc, body, parting_plane, margin, above, below, shrinkage, parting_surface, walls if parting else None)


def _mould_halves(doc: Any, body: Any, plane: str, margin: float, above: float, below: float, shrinkage: float, surface_ref: str | None,
                  auto: str | None = None) -> dict:
    """The halves of a mould; `auto` is the half that forms walls either could, when the parting line is to be found on the part."""
    from .tools_sketch import finish_sketch, sketch, start_sketch
    from .tools_surface import auto_halves, opening_facts

    plane = _as_points(doc, [plane])[0]  # a face's index changes with the first feature
    k, fixed = 1 + shrinkage / 100, [0.0] * 3
    if shrinkage:
        body, surface_ref, fixed = _shrink(doc, body, surface_ref, plane, k)
    name = body.Name
    # the part's outline on the parting plane, from its box corners in the plane's sketch coordinates
    block_sketch = start_sketch(on=plane)["sketch"]
    frame = SketchFrame(SW.cast(doc.SketchManager.ActiveSketch, "ISketch"))
    b = list(body.GetBodyBox())
    pts = [frame.to_sketch([x, y, z]) for x in (b[0], b[3]) for y in (b[1], b[4]) for z in (b[2], b[5])]
    lo = [min(p[i] for p in pts) * 1000 - margin for i in range(2)]
    hi = [max(p[i] for p in pts) * 1000 + margin for i in range(2)]
    up_to, down_to = _reach(body, frame)
    if up_to >= above - 1e-6 or down_to >= below - 1e-6:
        raise SwError(f"The part reaches {max(up_to, 0):.6g} mm above the parting plane and {max(down_to, 0):.6g} mm below it, but the block only "
                      f"{above:g} and {below:g} mm. Give more than that with above= and below=, with room for the mould's floor.")
    sketch(entities=[{"type": "rectangle", "corner1": lo, "corner2": hi}])
    finish_sketch()
    if auto:
        corners = [[mm(x), mm(y)] for x in (lo[0], hi[0]) for y in (lo[1], hi[1])]
        as_was = lambda p: [q + (c - q) / k for c, q in zip(p, fixed)]  # noqa: E731
        return {**auto_halves(doc, name, plane, frame, corners, block_sketch, above, below, auto, as_was), "shrinkage_percent": shrinkage}
    before = {x.Name for x in g.bodies(doc)}
    extrude(depth=above, merge=False, sketch=block_sketch)
    up = [x for x in g.bodies(doc) if x.Name not in before]
    before = {x.Name for x in g.bodies(doc)}
    extrude(depth=below, merge=False, sketch=block_sketch, reverse=True)
    down = [x for x in g.bodies(doc) if x.Name not in before]
    if len(up) != 1 or len(down) != 1:
        raise SwError("Could not build the two mould blocks.")
    up_name, down_name = up[0].Name, down[0].Name
    block = sum(x.GetMassProperties(1.0)[3] for x in (up[0], down[0]))
    if surface_ref:
        up_name, down_name = _split_by_surface(doc, up_name, down_name, surface_ref, frame)
    part_vol = g.resolve(doc, f"body:{name}").obj.GetMassProperties(1.0)[3]
    before = {x.Name for x in g.bodies(doc)}
    move_body(bodies=[f"body:{name}"], copy=True, count=2)
    copies = [x.Name for x in g.bodies(doc) if x.Name not in before]
    if len(copies) != 2:
        raise SwError("Could not copy the part to cut it from the blocks.")
    halves = {}
    for side, blk, cp in (("cavity", up_name, copies[0]), ("core", down_name, copies[1])):
        halves[side] = combine(operation="subtract", main=f"body:{blk}", tools=[f"body:{cp}"])["feature"]  # the result takes the feature's name
    vols = {k: g.resolve(doc, f"body:{v}").obj.GetMassProperties(1.0)[3] for k, v in halves.items()}
    if abs(sum(vols.values()) + part_vol - block) > 1e-9 * max(block, 1e-9) + 1e-12:
        raise SwError("The mould halves and the part do not add up to the block; check the part lies within the block.")
    return {"part": name, "cavity": {"body": halves["cavity"], "volume_mm3": round(vols["cavity"] * 1e9, 3)},
            "core": {"body": halves["core"], "volume_mm3": round(vols["core"] * 1e9, 3)},
            "block_mm3": round(block * 1e9, 3), "shrinkage_percent": shrinkage,
            **opening_facts(doc, halves["cavity"], halves["core"], name, frame)}
