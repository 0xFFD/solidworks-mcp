"""Assembly tools."""

from __future__ import annotations

import contextlib
import math
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from . import geometry as g
from . import shapes
from .com import SW, const_name, doc_kind, mm, rad, to_mm
from .errors import SwError
from .registry import READ_ONLY, WRITES, app, tool
from .tools_doc import NATIVE, load_failure
from .tools_features import _dispatch_array, _doubles, feature_error

MATES = {"coincident": "swMateCOINCIDENT", "concentric": "swMateCONCENTRIC", "perpendicular": "swMatePERPENDICULAR",
         "parallel": "swMatePARALLEL", "tangent": "swMateTANGENT", "distance": "swMateDISTANCE", "angle": "swMateANGLE", "lock": "swMateLOCK",
         "cam": "swMateCAMFOLLOWER"}
ALIGN = {"aligned": "swMateAlignALIGNED", "anti_aligned": "swMateAlignANTI_ALIGNED", "closest": "swMateAlignCLOSEST"}


@tool(READ_ONLY)
def list_components() -> dict:
    """Components of the active assembly with file, position, fixed/suppressed/lightweight/hidden state and mate status:
    constrained is 'fully' when the mates leave a component no movement, 'under' when it can still move, 'over' when they
    contradict each other. Components of a sub-assembly are placed by it and have none."""
    doc = SW.active("assembly")
    status = {SW.C.swUnderConstrained: "under", SW.C.swFullyConstrained: "fully", SW.C.swOverConstrained: "over",
              SW.C.swNoSolution: "no solution", SW.C.swInvalidSolution: "invalid"}
    exploded = bool(doc.IsExploded())
    rows = []
    for c in g.components(doc):
        row = {"name": c.Name2, "file": c.GetPathName()}
        if (cfg := c.ReferencedConfiguration) and cfg != "Default":
            row["configuration"] = cfg
        try:
            row["origin_mm"] = [round(to_mm(v), 3) for v in _pose(c)[1]]
            if exploded and (home := [round(to_mm(v), 3) for v in g.Placement(c, assembled=True).T]) != row["origin_mm"]:
                row["assembled_mm"] = home
        except Exception:
            pass
        if c.IsFixed():
            row["fixed"] = True
        if g.is_suppressed(c):
            row["suppressed"] = True
        elif "/" not in c.Name2 and not c.IsFixed():
            row["constrained"] = status.get(c.GetConstrainedStatus(), "unknown")
        if c.GetSuppression2() in (SW.C.swComponentLightweight, SW.C.swComponentFullyLightweight):
            row["lightweight"] = True
        if c.IsHidden(False):
            row["hidden"] = True
        rows.append(row)
    out: dict[str, Any] = {"assembly": doc.GetTitle(), "components": rows}
    if exploded:
        out["exploded"] = True
        out["note"] = ("origin_mm is where a component is shown in the exploded view, and assembled_mm where its mates hold it; "
                       "exploded_view(show=False) collapses the view.")
    return out


def _transform(arr: list[float]) -> Any:
    return SW.math().CreateTransform(_doubles(arr))


@tool(WRITES)
def insert_component(
    path: Annotated[str, Field(description="Part or sub-assembly file to insert.")],
    position: Annotated[list[float], Field(description="Where the component origin goes, assembly mm [x, y, z]. Orientation is unchanged; use mates to orient and constrain it.")] = [0.0, 0.0, 0.0],  # noqa: B006
    fix: Annotated[bool, Field(description="Fix the component in place (usually the first, base component).")] = False,
) -> dict:
    """Insert a part or sub-assembly into the active assembly."""
    a = app()
    doc = SW.active("assembly")
    asm = SW.assembly(doc)
    p = a.path(path, must_exist=True, suffixes=(".sldprt", ".sldasm"))
    C = SW.C
    # the referenced document has to be loaded before AddComponent5
    was_open = any(d.GetPathName() and Path(d.GetPathName()).resolve() == p.resolve()
                   for d in SW.cast_all(SW.app.GetDocuments() or [], "IModelDoc2"))
    res = SW.app.OpenDoc6(str(p), NATIVE[p.suffix.lower()], C.swOpenDocOptions_Silent, "", 0, 0)
    loaded = res[0] if isinstance(res, tuple) else res
    if loaded is None:
        raise SwError(load_failure(p))
    SW.activate(doc)
    x, y, z = (mm(v) for v in (list(position) + [0, 0, 0])[:3])
    comp = asm.AddComponent5(str(p), C.swAddComponentConfigOptions_CurrentSelectedConfig, "", False, "", x, y, z)
    if not was_open:  # close the window opened for the insert: the assembly holds the part, and releases it on close
        SW.app.CloseDoc(str(p))
        SW.activate(doc)
    if comp is None:
        raise SwError(f"SolidWorks could not insert {p.name}.")
    comp = SW.cast(comp, "IComponent2")
    # AddComponent5 centres the component's bounding box on the point; move its origin there instead
    # so positions mean the same thing as in the part.
    arr = list(SW.cast(comp.Transform2, "IMathTransform").ArrayData)
    arr[9:12] = [x, y, z]
    comp.Transform2 = _transform(arr)
    SW.rebuild(doc)
    if fix:
        doc.ClearSelection2(True)
        comp.Select4(False, None, False)
        asm.FixComponent()
    elif comp.IsFixed():
        doc.ClearSelection2(True)
        comp.Select4(False, None, False)
        asm.UnfixComponent()
    doc.ClearSelection2(True)
    return {"component": comp.Name2, "file": str(p), "fixed": bool(comp.IsFixed())}


ADVANCED = ("limit_distance", "limit_angle", "width", "symmetric", "gear", "slot", "hinge", "rack_pinion", "screw", "universal_joint")


def _entities(doc, refs: list[str]):
    return _dispatch_array([g.resolve(doc, r).obj for r in refs])


def _start_value(given: float | None, minimum: float, maximum: float, what: str) -> float:
    """Where a limit mate starts. SolidWorks accepts a value outside the limits and leaves the mate there."""
    if given is None:
        return min(max(0.0, minimum), maximum)
    if not minimum - 1e-9 <= given <= maximum + 1e-9:
        raise SwError(f"{what} {given:g} is outside the limits {minimum:g} to {maximum:g}; give a starting value inside them, or leave it out.")
    return given


def _advanced_mate(doc, asm, type: str, refs: list[str], distance: float | None, angle: float | None, alignment: str, flip: bool,
                   minimum: float | None, maximum: float | None, plane: str | None, tab: list[str] | None, ratio: list[float] | None,
                   faces: list[str] | None, slot_position: str, percent: float | None, made: list[str]) -> None:
    C = SW.C
    if type in ("limit_distance", "limit_angle"):
        if minimum is None or maximum is None or minimum > maximum:
            raise SwError(f"A {type} mate needs minimum <= maximum.")
        if type == "limit_distance":
            data = SW.cast(asm.CreateMateData(C.swMateDISTANCE), "IDistanceMateFeatureData")
            data.Distance, data.MinimumDistance, data.MaximumDistance = mm(_start_value(distance, minimum, maximum, "distance")), mm(minimum), mm(maximum)
        else:
            data = SW.cast(asm.CreateMateData(C.swMateANGLE), "IAngleMateFeatureData")
            data.Angle, data.MinimumAngle, data.MaximumAngle = rad(_start_value(angle, minimum, maximum, "angle")), rad(minimum), rad(maximum)
        data.IsAdvancedMate = True
        data.FlipDimension = flip
        data.MateAlignment = getattr(C, ALIGN[alignment])
        data.EntitiesToMate = _entities(doc, refs)
    elif type == "width":
        if len(refs) != 2 or not tab or len(tab) not in (1, 2):
            raise SwError("A width mate needs refs = the two width faces of one component and tab = two faces (or one cylinder) of the other.")
        data = SW.cast(asm.CreateMateData(C.swMateWIDTH), "IWidthMateFeatureData")
        data.WidthSelection = _entities(doc, refs)
        data.TabSelection = _entities(doc, tab)
        data.ConstraintType = C.swMateWidth_Centered
    elif type == "symmetric":
        if not plane:
            raise SwError("A symmetric mate needs plane= (the symmetry plane).")
        data = SW.cast(asm.CreateMateData(C.swMateSYMMETRIC), "ISymmetricMateFeatureData")
        data.EntitiesToMate = _entities(doc, refs)
        data.SymmetryPlane = g.resolve(doc, plane).obj
        data.MateAlignment = getattr(C, ALIGN[alignment])
    elif type == "slot":
        data = SW.cast(asm.CreateMateData(C.swMateSLOT), "ISlotMateFeatureData")
        data.EntitiesToMate = _entities(doc, refs)
        data.Constraint = {"free": C.swSlotMateConstraintOption_Free, "center": C.swSlotMateConstraintOption_Centered,
                           "distance": C.swSlotMateConstraintOption_Distance, "percent": C.swSlotMateConstraintOption_Percent}[slot_position]
        if slot_position == "distance":
            data.Distance = mm(distance)
        elif slot_position == "percent":
            data.Percent = float(percent if percent is not None else 50.0) / 100.0
    elif type == "rack_pinion":
        if not distance or distance <= 0:
            raise SwError("A rack and pinion mate needs distance= (the pinion pitch diameter in mm).")
        data = SW.cast(asm.CreateMateData(C.swMateRACKPINION), "IRackPinionMateFeatureData")
        data.SetEntitiesToMate(C.swRackPinionMateEntityType_Rack, g.resolve(doc, refs[0]).obj)
        data.SetEntitiesToMate(C.swRackPinionMateEntityType_Pinion, g.resolve(doc, refs[1]).obj)
        data.DiameterType = C.swPinionPitchDiameter
        data.DiameterVal = mm(distance)
        data.Reverse = flip
    elif type == "screw":
        if not distance or distance <= 0:
            raise SwError("A screw mate needs distance= (the lead: travel per revolution in mm).")
        data = SW.cast(asm.CreateMateData(C.swMateSCREW), "IScrewMateFeatureData")
        data.EntitiesToMate = _entities(doc, refs)
        data.RevolutionType = C.swDistancePerRevolution
        data.RevolutionVal = mm(distance)
        data.Reverse = flip
    elif type == "universal_joint":
        data = SW.cast(asm.CreateMateData(C.swMateUNIVERSALJOINT), "IUniversalJointMateFeatureData")
        data.EntitiesToMate = _entities(doc, refs)
    elif type == "hinge":
        if not faces or len(faces) != 2:
            raise SwError("A hinge mate needs refs = two cylindrical faces (the pivot) and faces = two planar faces that stay in contact.")
        data = SW.cast(asm.CreateMateData(C.swMateHINGE), "IHingeMateFeatureData")
        data.SetEntitiesToMate(C.swHingeMateEntityType_Concentric, _entities(doc, refs))
        data.SetEntitiesToMate(C.swHingeMateEntityType_Coincident, _entities(doc, faces))
    else:  # gear
        if not ratio or len(ratio) != 2 or min(ratio) <= 0:
            raise SwError("A gear mate needs ratio=[teeth or pitch diameter of the first, of the second].")
        data = SW.cast(asm.CreateMateData(C.swMateGEAR), "IGearMateFeatureData")
        data.EntitiesToMate = _entities(doc, refs)
        data.GearRatioNumerator, data.GearRatioDenominator = float(ratio[0]), float(ratio[1])
        data.Reverse = flip
    doc.ClearSelection2(True)
    if asm.CreateMate(data) is None:
        raise SwError(f"SolidWorks could not add the {type} mate. Check that the entities suit this mate type.")
    made.append(_last_mate(doc))
    if type in ("screw", "rack_pinion"):
        # the lead / pitch diameter in the mate data is replaced by a default; it lives in the mate's dimension
        SW.rebuild(doc)
        dim = doc.Parameter(f"D1@{made[-1]}")
        if dim is not None:
            SW.cast(dim, "IDimension").SetSystemValue3(mm(distance), C.swSetValue_InAllConfigurations, None)


def _segment_points(seg: Any) -> list[list[float]]:
    """Points along a sketch segment from its start to its end (the curve itself is unbounded)."""
    t = seg.GetType()
    if t == SW.C.swSketchSPLINE:
        pts = SW.cast_all(SW.cast(seg, "ISketchSpline").GetPoints2(), "ISketchPoint")
        a, b = pts[0], pts[-1]
    else:
        x = SW.cast(seg, "ISketchArc" if t == SW.C.swSketchARC else "ISketchLine")
        a, b = SW.cast(x.GetStartPoint2(), "ISketchPoint"), SW.cast(x.GetEndPoint2(), "ISketchPoint")
    a, b = [a.X, a.Y, a.Z], [b.X, b.Y, b.Z]
    tp = list(SW.cast(seg.GetCurve(), "ICurve").GetTessPts(1e-5, 5e-4, _doubles(a), _doubles(b)) or [])
    return [tp[i:i + 3] for i in range(0, len(tp), 3)] or [a, b]


def _chain_spline(doc: Any, segs: list[Any], made: list[str]) -> tuple[Any, float, str]:
    """A 3D sketch spline through a chain of sketch curves, resampled every 0.5 mm; returns it, its largest
    deviation from the chain (mm) and the new sketch's name, which is added to `made` as well."""
    from .tools_sketch import sketch_name

    pieces = [_segment_points(s) for s in segs]
    order = shapes.order_chain([(tuple(p[0]), tuple(p[-1])) for p in pieces], tol=1e-7)
    chain: list[list[float]] = []
    for i, rev in order:
        pts = pieces[i][::-1] if rev else pieces[i]
        chain += pts if not chain else pts[1:]
    dense = [chain[0]]
    for a, b in zip(chain, chain[1:]):
        n = max(1, int(math.dist(a, b) / 0.0005))
        dense += [[a[k] + (b[k] - a[k]) * j / n for k in range(3)] for j in range(1, n + 1)]
    sm = doc.SketchManager
    sm.Insert3DSketch(True)
    sm.AddToDB = True
    try:
        spline = sm.CreateSpline2(_doubles([c for p in dense for c in p]), True)
    finally:
        sm.AddToDB = False
    name = sketch_name(doc, SW.cast(sm.ActiveSketch, "ISketch"))
    made.append(name)
    sm.Insert3DSketch(True)
    if spline is None:
        raise SwError("Could not fit a spline along the path.")
    spline = SW.cast(spline, "ISketchSegment")
    curve = SW.cast(spline.GetCurve(), "ICurve")
    dev = max(math.dist(p, list(curve.GetClosestPointOn(*p))[:3]) for q in pieces for p in q)
    return spline, to_mm(dev), name


def _square_faces(comp: Any) -> list[tuple[Any, str]]:
    """Two planar faces of a component that are square to different assembly axes, each with the plane it faces."""
    planes = {0: "plane:Right", 1: "plane:Top", 2: "plane:Front"}
    out: dict[int, Any] = {}
    place = g.Placement(comp)
    for b in SW.cast_all(comp.GetBodies2(0), "IBody2"):
        for f in SW.cast_all(b.GetFaces(), "IFace2"):
            if not SW.cast(f.GetSurface(), "ISurface").IsPlane():
                continue
            n = place.direction(f.Normal)
            axis = max(range(3), key=lambda i: abs(n[i]))
            if abs(abs(n[axis]) - 1) <= 1e-6 and axis not in out:
                out[axis] = f
                if len(out) == 2:
                    return [(face, planes[k]) for k, face in out.items()]
    raise SwError(f"{comp.Name2} needs two flat faces square to the assembly axes to lock its orientation; path_orientation='free' "
                  "works without them.")


def _path_mate(doc, asm, refs: list[str], orientation: str, made: list[str]) -> dict:
    """A path mate as a point-on-curve coincidence: SolidWorks' own path mate has no API (no path mate data in the
    type library, and AddMate5 makes nothing), but a vertex coincident with a curve follows it the same way.
    What it creates is added to `made`."""
    import re

    m = re.match(r"^vertex@\s*([^/]+)/\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*$", refs[0].strip())
    if not m:
        raise SwError("A path mate needs refs[0] = 'vertex@Comp-1/x,y,z' (the component corner nearest that point).")
    comp = g.find_component(doc, m.group(1))
    xf = g.Placement(comp)
    target = [mm(float(m.group(k))) for k in (2, 3, 4)]
    verts = [v for b in SW.cast_all(comp.GetBodies2(0), "IBody2") for v in SW.cast_all(b.GetVertices(), "IVertex")]
    if not verts:
        raise SwError(f"{m.group(1)} has no vertices to put on the path.")
    vtx = min(verts, key=lambda v: math.dist(xf.point(v.GetPoint()), target))
    locks = _square_faces(comp) if orientation == "fixed" else []  # pitch, yaw and roll held by two parallel mates
    path = refs[1].strip()
    out: dict[str, Any] = {"mate": None, "type": "path"}
    doc.ClearSelection2(True)
    sel = SW.cast(doc.SelectionManager, "ISelectionMgr")
    data = SW.cast(sel.CreateSelectData(), "ISelectData")
    data.Mark = 1
    SW.cast(vtx, "IEntity").Select4(True, data)
    if path.startswith("edge"):
        g.select(doc, path, mark=1)
    else:
        f = g.feature_by_name(doc, path.removeprefix("sketch:"))
        if f is None or f.GetTypeName2() not in ("ProfileFeature", "3DProfileFeature"):
            raise SwError(f"{path} is not a sketch of the assembly.")
        segs = [x for x in SW.cast_all(SW.cast(f.GetSpecificFeature2(), "ISketch").GetSketchSegments(), "ISketchSegment") if not x.ConstructionGeometry]
        if not segs:
            raise SwError(f"{path} holds no curves.")
        if len(segs) > 1:  # a chain: one spline fitted closely through it, since a point-on-curve mate takes one curve
            doc.ClearSelection2(True)
            curve, deviation, fitted = _chain_spline(doc, segs, made)
            out.update(path_fitted=fitted, fit_deviation_mm=round(deviation, 5))
            SW.cast(vtx, "IEntity").Select4(True, data)
            segs = [curve]
        data2 = SW.cast(sel.CreateSelectData(), "ISelectData")
        data2.Mark = 1
        segs[0].Select4(True, data2)
    C = SW.C
    res = asm.AddMate5(C.swMateCOINCIDENT, C.swMateAlignCLOSEST, False, 0, 0, 0, 0.001, 0.001, 0, 0, 0, False, False, 0, 0)
    mate, err = (res if isinstance(res, tuple) else (res, 0))
    doc.ClearSelection2(True)
    if mate is None:
        raise SwError(f"SolidWorks could not put the vertex on the path ({const_name('swAddMateError_', err)}).")
    out["mate"] = _last_mate(doc)
    made.append(out["mate"])
    SW.rebuild(doc)
    for face, plane in locks:
        doc.ClearSelection2(True)
        g.Ref(face, "face", "face").select(doc, mark=1)
        g.select(doc, plane, mark=1)
        res = asm.AddMate5(C.swMatePARALLEL, C.swMateAlignCLOSEST, False, 0, 0, 0, 0.001, 0.001, 0, 0, 0, False, False, 0, 0)
        doc.ClearSelection2(True)
        if (res[0] if isinstance(res, tuple) else res) is None:
            raise SwError(f"Could not lock the orientation of {m.group(1)} to {plane}.")
        made.append(_last_mate(doc))
        out.setdefault("orientation_mates", []).append(made[-1])
    if locks:
        SW.rebuild(doc)
    at = g.Placement(comp).point(vtx.GetPoint())  # the component has moved onto the path
    out["vertex_at_mm"] = [round(to_mm(c), 4) for c in at]
    return out


def _check_cam(doc, ref: str) -> None:
    """A cam mate on a single closed face (a plain or eccentric cylinder) crashes SolidWorks, so refuse it."""
    face = g.resolve(doc, ref).obj
    if not hasattr(face, "GetEdges"):
        raise SwError("The cam (refs[0]) must be a face of the cam profile.")
    edges = SW.cast_all(face.GetEdges(), "IEdge")
    if edges and all(SW.cast(e.GetCurve(), "ICurve").IsCircle() and e.GetStartVertex() is None for e in edges):
        raise SwError("A cam needs a profile of several tangent faces (lines and arcs); for a round or eccentric disc use a tangent mate.")


def _broken_mates(doc: Any) -> dict[str, str]:
    return {m.Name: e for m in g.mates(doc) if (e := feature_error(m))}


@contextlib.contextmanager
def _undone_on_failure(doc: Any) -> Iterator[list[str]]:
    """A mate that turns out not to work is no use in the assembly, and a retry would add to it: when the body fails, the
    features it named in the yielded list are deleted and the components go back to where they were."""
    made: list[str] = []
    collapsed = not doc.IsExploded()  # a component cannot be put back by its exploded position
    poses = [(c, list(SW.cast(c.Transform2, "IMathTransform").ArrayData)) for c in g.components(doc) if collapsed and "/" not in c.Name2]
    try:
        yield made
    except Exception:
        for name in reversed(made):
            f = g.feature_by_name(doc, name)
            if f is not None:
                f.Select2(False, 0)
                doc.Extension.DeleteSelection2(SW.C.swDelete_Absorbed)
        doc.ClearSelection2(True)
        for c, was in poses:
            if max(abs(a - b) for a, b in zip(was, SW.cast(c.Transform2, "IMathTransform").ArrayData)) > 1e-9:
                c.Transform2 = _transform(was)
        SW.rebuild(doc)
        raise


def _check_mates(doc: Any, made: list[str], before: dict[str, str], type: str) -> str | None:
    """Raise when the new mates are in error or have put others in error, which AddMate5 and CreateMate do not refuse;
    a warning when the assembly had broken mates before."""
    broken = _broken_mates(doc)
    if new := {n: e for n, e in broken.items() if n in made or n not in before}:
        clash = [n for n in new if n not in made]
        raise SwError(f"The {type} mate does not work with the others and was taken out again: "
                      + "; ".join(f"{n} {e}" for n, e in new.items())
                      + (f". It contradicts {', '.join(clash)}" if clash else "")
                      + ". Check that both entities can meet as asked (hole spacing, distances), or remove the mate that already decides this.")
    if broken:
        return f"The assembly already had mates in error: {'; '.join(f'{n} {e}' for n, e in broken.items())}. Repair them, or later mates cannot be judged."
    return None


@tool(WRITES)
def add_mate(
    type: Annotated[Literal["coincident", "concentric", "perpendicular", "parallel", "tangent", "distance", "angle", "lock",
                            "limit_distance", "limit_angle", "width", "symmetric", "gear", "slot", "hinge", "rack_pinion", "screw",
                            "universal_joint", "cam", "path"], Field(description=(
        "Mate type. limit_distance / limit_angle allow travel between minimum and maximum (control surface stops, slides); "
        "width centres a tab between two faces; symmetric places two entities symmetric about plane; gear couples rotation "
        "of two cylindrical faces or circular edges by ratio; slot keeps a pin (cylinder or axis) in a slot face; hinge is a "
        "concentric pivot (refs) plus coincident faces (faces) in one mate; rack_pinion couples a linear edge (refs[0]) "
        "to a rotating cylinder (refs[1]) with distance = pitch diameter; screw couples rotation and travel of two "
        "cylindrical faces with distance = lead per revolution (jackscrews, actuators); universal_joint couples two shafts; "
        "cam keeps a follower (refs[1]: a face, edge or vertex) on a cam (refs[0]: any face of the cam's closed chain of "
        "tangent faces, such as an extruded lobe of lines and arcs); path keeps a component vertex (refs[0]: 'vertex@Comp-1/x,y,z', "
        "the corner nearest that point) on a curve (refs[1]: an assembly sketch holding one line, arc or spline, or an edge), "
        "for carriages, cable runs and flap tracks."))],
    refs: Annotated[list[str], Field(description="Two references on different components: 'face:Comp-1/N', 'edge:Comp-1/N', 'face@Comp-1/x,y,z', plane names, or 'comp:Name' for lock. Width: the two width faces.")],
    distance: Annotated[float | None, Field(description="Distance in mm (distance mates; for limit_distance where it starts, default 0 or the limit nearest to it).")] = None,
    angle: Annotated[float | None, Field(description="Angle in degrees (angle mates; for limit_angle where it starts, default 0 or the limit nearest to it).")] = None,
    alignment: Annotated[Literal["aligned", "anti_aligned", "closest"], Field(description="Normal alignment.")] = "closest",
    flip: Annotated[bool, Field(description="Flip the dimension side (distance/angle mates) or reverse a gear.")] = False,
    minimum: Annotated[float | None, Field(description="limit_distance (mm) / limit_angle (deg): lower limit.")] = None,
    maximum: Annotated[float | None, Field(description="limit_distance (mm) / limit_angle (deg): upper limit.")] = None,
    plane: Annotated[str | None, Field(description="symmetric: the symmetry plane.")] = None,
    tab: Annotated[list[str] | None, Field(description="width: the tab's two faces (or one cylindrical face) on the other component.")] = None,
    ratio: Annotated[list[float] | None, Field(description="gear: [first, second] teeth counts or pitch diameters.")] = None,
    faces: Annotated[list[str] | None, Field(description="hinge: the two planar faces that stay in contact.")] = None,
    slot_position: Annotated[Literal["free", "center", "distance", "percent"], Field(description="slot: free along the slot, centred, at distance (mm from the slot end) or at percent.")] = "free",
    percent: Annotated[float | None, Field(description="slot: position along the slot in percent (slot_position='percent').")] = None,
    path_orientation: Annotated[Literal["free", "fixed"], Field(description=(
        "path: free lets the component turn as it moves; fixed keeps its orientation (pitch, yaw and roll locked) with "
        "parallel mates to the assembly planes, as for a carriage that translates along a track."))] = "free",
) -> dict:
    """Mate two entities of different components, including limit, width, symmetric and gear mates. A mate that
    over-defines the assembly or cannot be solved is refused, and the assembly stays as it was."""
    if len(refs) != 2:
        raise SwError("A mate needs exactly two references.")
    doc = SW.active("assembly")
    asm = SW.assembly(doc)
    before = _broken_mates(doc)
    with _undone_on_failure(doc) as made:
        if type in ADVANCED:
            _advanced_mate(doc, asm, type, refs, distance, angle, alignment, flip, minimum, maximum, plane, tab, ratio, faces, slot_position, percent, made)
            out: dict[str, Any] = {"mate": made[-1], "type": type}
        elif type == "path":
            out = _path_mate(doc, asm, refs, path_orientation, made)
        else:
            _plain_mate(doc, asm, type, refs, distance, angle, alignment, flip, made)
            out = {"mate": made[-1], "type": type}
        SW.rebuild(doc)
        if warning := _check_mates(doc, made, before, type):
            out["warning"] = warning
    return out


def _plain_mate(doc, asm, type: str, refs: list[str], distance: float | None, angle: float | None, alignment: str, flip: bool, made: list[str]) -> None:
    C = SW.C
    if type == "cam":
        _check_cam(doc, refs[0])
    doc.ClearSelection2(True)
    for r in refs:
        g.select(doc, r, mark=1)
    d, ang = mm(distance), rad(angle)
    res = asm.AddMate5(getattr(C, MATES[type]), getattr(C, ALIGN[alignment]), flip, d, d, d, 0.001, 0.001, ang, ang, ang, False, False, 0, 0)
    mate, err = (res if isinstance(res, tuple) else (res, 0))
    doc.ClearSelection2(True)
    if mate is None:
        raise SwError(f"SolidWorks could not add the {type} mate ({const_name('swAddMateError_', err)}). Check that the entities suit this mate type.")
    made.append(_last_mate(doc))


_AXES = {"x": 0, "y": 1, "z": 2}
_ROT_AXES = {"x": 1, "y": 2, "z": 0}  # rotation ring index of the explode triad for each assembly axis (measured)


def _explode_plan(doc: Any, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The steps with their defaults, every one of them checked before the first is added to the model."""
    plan = []
    for i, st in enumerate(steps):
        comps = [str(c).strip().removeprefix("comp:").strip() for c in st.get("components") or []]
        dist, angle = float(st.get("distance") or 0), float(st.get("rotate") or 0)
        if not comps or not (dist or angle):
            raise SwError(f"steps[{i}] needs components and a distance or a rotation.")
        for c in comps:
            g.find_component(doc, c)
        step: dict[str, Any] = {"components": comps, "distance": dist, "rotate": angle, "radial": bool(st.get("radial")), "ref": None}
        direction = str(st.get("direction") or "y").strip()
        if step["radial"]:
            if len(comps) < 2 or dist <= 0:
                raise SwError(f"steps[{i}]: a radial step needs two or more components and a distance above 0.")
            if angle:
                raise SwError(f"steps[{i}]: a radial step only moves; rotate in a step of its own about x, y or z.")
        elif direction.lstrip("-+").lower() not in _AXES:
            if "@" not in direction and ":" not in direction:
                raise SwError(f"steps[{i}]: direction must be x, y, z, -x, -y, -z, or an edge, axis or planar face reference.")
            if angle:
                raise SwError(f"steps[{i}]: a step along a reference only moves; rotate in a step of its own about x, y or z.")
            step["ref"] = g.resolve(doc, direction)
        else:
            direction = direction.lower()
            step["axis"] = str(st.get("axis") or direction.lstrip("-+")).lower()
            if step["axis"] not in _ROT_AXES:
                raise SwError(f"steps[{i}]: axis must be x, y or z.")
        plan.append({**step, "direction": direction})
    return plan


def _explode_step(doc: Any, cfg: Any, i: int, st: dict[str, Any], added: list[str]) -> dict:
    """Add one checked step; its name goes to `added` as soon as it exists."""
    comps, dist, angle, direction = st["components"], st["distance"], st["rotate"], st["direction"]
    doc.ClearSelection2(True)
    for c in comps:
        g.select(doc, f"comp:{c}", mark=1)
    if st["radial"]:  # SolidWorks takes the axis through the centre of the ring, square to its plane
        res = cfg.AddRadialExplodeStep(mm(dist), 0.0, False)
    elif st["ref"]:
        res = cfg.AddExplodeStep2(mm(abs(dist)), 0, False, 0.0, 0, False, False, False)
    else:  # the direction index picks an axis of the move triad, which starts aligned with the assembly axes
        res = cfg.AddExplodeStep2(mm(abs(dist)), _AXES[direction.lstrip("-+")], direction.startswith("-") != (dist < 0), math.radians(abs(angle)),
                                  _ROT_AXES[st["axis"]], angle < 0, False, False)
    step, err = (res if isinstance(res, tuple) else (res, 0))
    doc.ClearSelection2(True)
    if step is None:
        what = "radial step" if st["radial"] else "explode step"
        raise SwError(f"steps[{i}]: SolidWorks could not add the {what} ({const_name('swCreateExplodeStepError_', err)}).")
    step = SW.cast(step, "IExplodeStep")
    added.append(step.Name)
    if st["radial"]:
        return {"components": comps, "radial": True, "distance": dist}
    if st["ref"]:  # the reference sets the step triad's Z axis (index 2): along an edge, or a face's normal
        step.SetExplodeDirection(st["ref"].obj, 2)
        step.ReverseTranslationDirection = dist < 0
    return {"components": comps, "direction": direction, "distance": dist, **({"rotate": angle, "axis": st["axis"]} if angle else {})}


@tool(WRITES)
def exploded_view(
    steps: Annotated[list[dict[str, Any]] | None, Field(description=(
        "Explode steps in order: {components: ['Bracket-1', ...], direction: 'x' | 'y' | 'z' | '-x' | '-y' | '-z' "
        "(assembly axes), distance: mm, rotate: degrees (optional), axis: 'x' | 'y' | 'z' (rotation axis, default the "
        "direction axis)}. direction may also be a reference: along an edge or axis ('edge@Comp-1/x,y,z', from its start "
        "to its end) or square to a planar face ('face@Comp-1/x,y,z', along its normal); a negative distance reverses it "
        "(the result reports how far each component moved). A step may only rotate (distance 0). "
        "{components, radial: true, distance} moves a ring of parts "
        "(bolts around a flange, fasteners around a bulkhead) straight out from their common centre axis. Omit steps to "
        "just show or hide the exploded view."))] = None,
    show: Annotated[bool, Field(description="Show the assembly exploded (true) or collapsed (false) afterwards.")] = True,
) -> dict:
    """Exploded view of the active assembly for assembly instructions, manuals and drawings (an isometric
    drawing view of the assembly shows it once the view is set to exploded in SolidWorks)."""
    doc = SW.active("assembly")
    asm = SW.assembly(doc)
    cfg = SW.cast(doc.ConfigurationManager.ActiveConfiguration, "IConfiguration")
    plan = _explode_plan(doc, steps or [])
    moved_names = sorted({c for st in plan for c in st["components"]})
    done = []
    if plan:
        if not list(asm.GetExplodedViewNames() or []):
            asm.ShowExploded2(False, "")
            if not asm.CreateExplodedView():
                raise SwError("SolidWorks could not create an exploded view.")
            # a new exploded view starts with an automatic chain step that moves every component; drop it
            for k in reversed(range(cfg.GetNumberOfExplodeSteps())):
                cfg.DeleteExplodeStep(SW.cast(cfg.GetExplodeStep(k), "IExplodeStep").Name)
        added: list[str] = []
        try:
            for i, st in enumerate(plan):
                done.append(_explode_step(doc, cfg, i, st, added))
        except Exception:  # a retry would add the steps before it a second time
            for name in reversed(added):
                cfg.DeleteExplodeStep(name)
            asm.ShowExploded2(False, list(asm.GetExplodedViewNames() or [""])[0])
            SW.rebuild(doc)
            raise
    names = list(asm.GetExplodedViewNames() or [])
    if not names:
        raise SwError("The assembly has no exploded view yet; give steps.")
    out: dict[str, Any] = {"exploded_view": names[0], "steps_added": done, "exploded": show}
    if moved_names:  # how far each component of these steps sits from its assembled position
        def origins() -> dict[str, list[float]]:
            return {n: _pose(g.find_component(doc, n))[1] for n in moved_names}

        asm.ShowExploded2(False, names[0])
        SW.rebuild(doc)
        home = origins()
        asm.ShowExploded2(True, names[0])
        SW.rebuild(doc)
        away = origins()
        out["moved_mm"] = {n: [round(to_mm(a - b), 3) + 0.0 for a, b in zip(away[n], home[n])] for n in moved_names}
    asm.ShowExploded2(show, names[0])
    SW.rebuild(doc)
    return out


def _last_mate(doc) -> str | None:
    """Name of the newest mate (AddMate5 returns an IMate2, which carries no feature name)."""
    mates = g.mates(doc)
    return mates[-1].Name if mates else None


def _prop(model, name: str, configuration: str = "") -> str:
    """A custom property of a configuration, or of the file where the configuration does not have it."""
    for cfg in dict.fromkeys((configuration, "")):
        try:
            r = SW.cast(model.Extension.CustomPropertyManager(cfg), "ICustomPropertyManager").Get6(name, False)
        except Exception:
            continue
        if value := (r[2] or r[1] or "").strip():
            return value
    return ""


@tool(READ_ONLY)
def bom(
    top_level_only: Annotated[bool, Field(description="Only direct children of the assembly (sub-assemblies count as one line); false lists the parts of every level instead.")] = True,
) -> dict:
    """Bill of materials with a mass budget: quantity, configuration, part number, description, material and mass of
    each part in the active assembly, plus totals. Each configuration of a file has a line of its own; suppressed
    components are not counted, and envelopes and those excluded from the bill are named in excluded."""
    doc = SW.active("assembly")
    asm = SW.assembly(doc)
    if asm.GetLightWeightComponentCount():
        asm.ResolveAllLightWeightComponents(False)  # they give no properties or material
    mass = SW.cast(doc.Extension.CreateMassProperty2(), "IMassProperty2") if g.components(doc) else None
    if mass is not None:
        mass.UseSystemUnits = True
    whole = mass.Mass * 1000 if mass is not None else 0.0
    rows: dict[tuple[str, str], dict] = {}
    bare: dict[tuple[str, str], str] = {}  # parts without a material, also inside sub-assemblies
    excluded, unread = [], []
    for c in sorted(g.components(doc), key=lambda c: c.Name2.count("/")):  # a sub-assembly comes before what it holds
        name = c.Name2
        if g.is_suppressed(c) or any(name.startswith(n + "/") for n in excluded):
            continue
        if c.IsEnvelope() or c.ExcludeFromBOM:
            excluded.append(name)
            continue
        path, cfg = c.GetPathName(), c.ReferencedConfiguration
        key, is_part = (path.lower(), cfg), path.lower().endswith(".sldprt")
        model = SW.cast(c.GetModelDoc2(), "IModelDoc2")
        material = None
        if is_part and model is not None:
            m = SW.part(model).GetMaterialPropertyName2(cfg)
            material = (m[0] if isinstance(m, tuple) else m) or None
            if not material:
                bare[key] = Path(path).name
        if not (is_part or top_level_only) or (top_level_only and "/" in name):
            continue
        if key in rows:
            rows[key]["qty"] += 1
            continue
        row: dict[str, Any] = {"qty": 1, "file": Path(path).name, "configuration": cfg}
        if model is not None:
            row["part_no"] = _prop(model, "PartNo", cfg) or _prop(model, "PartNumber", cfg) or None
            row["description"] = _prop(model, "Description", cfg) or None
            if is_part:
                row["material"] = material
        try:  # from the assembly: the part's own document gives the mass of whichever configuration is active in it
            mass.SelectedItems = _dispatch_array([c])
            if not mass.Recalculate():
                raise ValueError
            row["unit_mass_g"] = round(mass.Mass * 1000, 2)
        except Exception:
            unread.append(name)
        if model is None and name not in unread:
            unread.append(name)
        rows[key] = row
    doc.ClearSelection2(True)  # weighing a component leaves it selected
    lines = sorted(rows.values(), key=lambda r: (-(r.get("unit_mass_g") or 0) * r["qty"]))
    for i, r in enumerate(lines, 1):
        r["item"] = i
        if r.get("unit_mass_g") is not None:
            r["total_mass_g"] = round(r["unit_mass_g"] * r["qty"], 2)
    total = round(sum(r.get("total_mass_g", 0) for r in lines), 2)
    out: dict[str, Any] = {"assembly": doc.GetTitle(), "lines": lines, "parts": sum(r["qty"] for r in lines), "total_mass_g": total}
    warnings = []
    if excluded:
        out["excluded"] = excluded
    if bare:
        warnings.append(f"No material on {sorted(set(bare.values()))}: their mass uses a default density.")
    if unread:
        out["not_loaded"] = unread
        warnings.append(f"SolidWorks could not read the properties or the mass of {', '.join(unread)}, so these are missing here.")
    elif not excluded and abs(whole - total) > 0.01 + 0.005 * out["parts"] + 0.002 * whole:  # unit masses are rounded
        warnings.append(f"The assembly itself weighs {whole:.2f} g: a mass set by hand, a feature of the assembly or weld beads make the difference.")
    if warnings:
        out["warning"] = " ".join(warnings)
    return out


@tool(READ_ONLY)
def interference_check(
    coincident_as_interference: Annotated[bool, Field(description="Report touching faces as interference.")] = False,
    treat_subassemblies_as_components: Annotated[bool, Field(description=(
        "Take each sub-assembly as one component, so clashes between its own parts are not reported."))] = False,
    bodies_within_parts: Annotated[bool, Field(description="Also report overlaps between the bodies of one multibody part.")] = False,
) -> dict:
    """Find interfering components in the active assembly, those inside sub-assemblies included, with the interference
    volume. An exploded assembly is checked as assembled."""
    doc = SW.active("assembly")
    asm = SW.assembly(doc)
    mgr = SW.cast(asm.InterferenceDetectionManager, "IInterferenceDetectionMgr")
    mgr.TreatCoincidenceAsInterference = coincident_as_interference
    mgr.TreatSubAssembliesAsComponents = treat_subassemblies_as_components
    mgr.IncludeMultibodyPartInterferences = bodies_within_parts
    try:
        items = mgr.GetInterferences() or []
        rows = []
        for it in items:
            it = SW.cast(it, "IInterference")
            comps = [SW.cast(c, "IComponent2").Name2 for c in (it.Components or [])]
            rows.append({"components": comps, "volume_mm3": round(it.Volume * 1e9, 4)})
    finally:
        mgr.Done()
    return {"interferences": len(rows), "items": rows}


def _boxes(doc) -> list[tuple[float, ...]]:
    """Sorted world bounding boxes of every part instance, to check a restructure moved nothing."""
    out = []
    for c in g.components(doc):
        if SW.cast(c.GetModelDoc2(), "IModelDoc2") is not None and doc_kind(SW.cast(c.GetModelDoc2(), "IModelDoc2")) == "part":
            box = c.GetBox(False, False)
            if box:
                out.append(tuple(round(v * 1000, 3) for v in list(box)[:6]))
    return sorted(out)


@tool(WRITES)
def subassembly(
    action: Annotated[Literal["form", "dissolve", "save_out"], Field(description=(
        "form: move components into a new sub-assembly (stored inside the assembly until saved out); "
        "dissolve: move a sub-assembly's components up into its parent and remove it; "
        "save_out: save a virtual (in-assembly) sub-assembly or part to its own file, which the assembly then references."))],
    components: Annotated[list[str] | None, Field(description="form: the components to group, e.g. ['Bolt-1', 'Nut-1'].")] = None,
    name: Annotated[str | None, Field(description=(
        "form: name of the new sub-assembly (e.g. 'Hinge-Kit'). dissolve, save_out: the sub-assembly (or virtual part).") )] = None,
    path: Annotated[str | None, Field(description="save_out: file to save to (.sldasm, or .sldprt for a virtual part); default <name>.sldasm in the workspace.")] = None,
    overwrite: Annotated[bool, Field(description="save_out: replace the file if it exists.")] = False,
) -> dict:
    """Restructure an assembly's tree for the build and the indented BOM: group components into a new
    sub-assembly (a kit, an installation), dissolve one, or save a virtual one out to its own file for release.
    Components keep their positions."""
    doc = SW.active("assembly")
    asm = SW.assembly(doc)
    before = _boxes(doc)
    if action == "form":
        if not components:
            raise SwError("Give the components to group.")
        comps = [g.find_component(doc, c) for c in components]
        existing = {c.Name2 for c in g.components(doc)}
        doc.ClearSelection2(True)
        asm.InsertNewAssembly("")  # an empty virtual sub-assembly, saved inside this assembly
        new = [c for c in g.components(doc) if c.Name2 not in existing]
        if len(new) != 1:
            raise SwError("SolidWorks could not create the sub-assembly.")
        sub = new[0]
        if not asm.ReorganizeComponents(_dispatch_array(comps), sub):
            doc.ClearSelection2(True)
            sub.Select4(False, None, False)
            doc.Extension.DeleteSelection2(SW.C.swDelete_Absorbed)
            raise SwError("SolidWorks could not move the components into the new sub-assembly (they must be top-level components).")
        if name:
            sub.Name2 = name
        SW.rebuild(doc)
        label = sub.Name2
    else:
        if not name:
            raise SwError(f"Give the sub-assembly to {action.replace('_', ' ')} (name=).")
        # a virtual sub-assembly is named 'Name^Parent-1'; accept the plain name too
        sub = next((c for c in g.components(doc) if "/" not in c.Name2 and c.Name2.split("^")[0] == name), None) or g.find_component(doc, name)
        label = sub.Name2
    if action == "save_out":
        if not sub.IsVirtual:
            raise SwError(f"{label} is already saved in its own file ({sub.GetPathName()}).")
        suffix = ".sldprt" if sub.GetPathName().lower().endswith(".sldprt") else ".sldasm"
        target = app().path(path or f"{label.split('^')[0]}{suffix}", suffixes=(suffix,), overwrite=overwrite)
        if SW.app.GetOpenDocumentByName(str(target)) is not None:
            raise SwError(f"{target.name} is open in SolidWorks, by itself or in an assembly, so it cannot be replaced; close it or give another path.")
        if not sub.SaveVirtualComponent(str(target)) or not target.exists():
            raise SwError(f"SolidWorks could not save {label} to {target}.")
        SW.rebuild(doc)
        saved = next((c for c in g.components(doc) if not c.IsVirtual and Path(c.GetPathName()).resolve() == target.resolve()), None)
        if saved is None:
            raise SwError(f"{target.name} was written but the assembly does not reference it.")
        if _boxes(doc) != before:
            raise SwError("Saving out moved components; undo it in SolidWorks.")
        return {"action": action, "subassembly": saved.Name2, "file": str(target),
                "components": [c.Name2 for c in g.components(doc)], "note": "Save the parent assembly to keep the new reference."}
    if action == "dissolve":
        doc.ClearSelection2(True)
        sub.Select4(False, None, False)
        if not asm.DissolveSubAssembly():
            doc.ClearSelection2(True)
            raise SwError(f"SolidWorks could not dissolve {name}.")
        SW.rebuild(doc)
    doc.ClearSelection2(True)
    after = _boxes(doc)
    if after != before:
        raise SwError("The restructure moved components; undo it in SolidWorks and check the mates of the moved components.")
    return {"action": action, "subassembly": label, "components": [c.Name2 for c in g.components(doc)]}


def _pose(comp: Any) -> tuple[list[list[float]], list[float]]:
    arr = list(SW.cast(comp.Transform2, "IMathTransform").ArrayData)
    return [arr[0:3], arr[3:6], arr[6:9]], arr[9:12]


def _relative_rotation(r0: list[list[float]], r1: list[list[float]]) -> tuple[float, list[float]]:
    """Angle (0 to 180 deg) and axis of the rotation taking orientation r0 to r1 (rows are the rotated axes)."""
    m = [[sum(r1[k][i] * r0[k][j] for k in range(3)) for j in range(3)] for i in range(3)]  # r1^T r0 in row form
    v = [m[2][1] - m[1][2], m[0][2] - m[2][0], m[1][0] - m[0][1]]  # the axis times 2 sin(angle)
    n = math.hypot(*v)
    ang = math.atan2(n, m[0][0] + m[1][1] + m[2][2] - 1)
    if ang > math.pi / 2:  # v fades out towards half a turn; there the symmetric part gives the axis, and v its sense
        k = max(range(3), key=lambda i: m[i][i])
        a = [(m[i][k] + m[k][i]) / 2 - (math.cos(ang) if i == k else 0.0) for i in range(3)]
        size = math.copysign(math.hypot(*a), sum(x * y for x, y in zip(a, v)) if n > 1e-9 else 1.0)
        return math.degrees(ang), [round(x / size, 4) + 0.0 for x in a]
    return math.degrees(ang), ([round(x / n, 4) + 0.0 for x in v] if n > 1e-9 else [0.0, 0.0, 0.0])


def _turned(path: list[list[list[float]]]) -> tuple[float, list[float], float]:
    """How far a part has turned along a series of orientations, whole turns included: the angle (deg), its axis, and the
    largest step between two of them (half a turn or more in one step cannot be told from a turn the other way). A part
    that turns about more than one axis has no such count: for that the turn from the first orientation to the last."""
    net, axis = _relative_rotation(path[0], path[-1])
    total, about, largest, last = 0.0, None, 0.0, path[0]
    for r in path[1:]:
        step, ax = _relative_rotation(last, r)
        if step < 1:  # too little for a reliable axis: it counts with the next ones
            continue
        about, largest, last = about or ax, max(largest, step), r
        along = sum(a * b for a, b in zip(ax, about))
        if abs(along) < 0.999:
            return net, axis, 0.0
        total += math.copysign(step, along)
    if about is None:
        return net, axis, 0.0
    net = math.copysign(net, sum(a * b for a, b in zip(axis, about)))
    turned = net + 360 * round((total - net) / 360)
    return abs(turned), ([-a + 0.0 for a in about] if turned < 0 else about), largest


@tool(WRITES)
def motion_study(
    motors: Annotated[list[dict[str, Any]], Field(min_length=1, description=(
        "Motors: {face: 'face@Comp-1/x,y,z' (a cylindrical face for rotary, a planar face for linear), kind: 'rotary' | 'linear', "
        "rpm (rotary, at most 120: Basic Motion turns no faster) or speed (linear, mm/s), reverse}."))],
    duration: Annotated[float, Field(gt=0, description="Study length in seconds.")] = 1.0,
    times: Annotated[list[float] | None, Field(description="Times (s) to report the components at; default the end.")] = None,
) -> dict:
    """Motion study of the active assembly driven by motors (mechanisms, actuators, control surface linkages):
    calculates it and reports how far every component has moved and turned at the given times, to check travel,
    ratios and clearances. turned_deg counts whole turns: 450 is a turn and a quarter about axis. The study stays in the
    assembly for playback and video; one that fails is taken out again."""
    doc = SW.active("assembly")
    C = SW.C
    for t in times or []:
        if not 0 < t <= duration:
            raise SwError(f"Time {t} is outside the study (0 to {duration} s].")
    if doc.IsExploded():
        raise SwError("The assembly is shown exploded, and its parts would move from there: collapse it first with exploded_view(show=False).")
    comps = [c for c in g.components(doc) if "/" not in c.Name2]
    start = {c.Name2: _pose(c) for c in comps}
    mgr = SW.cast(doc.Extension.GetMotionStudyManager(), "IMotionStudyManager")
    for i, m in enumerate(motors):
        kind = str(m.get("kind", "rotary")).lower()
        if kind not in ("rotary", "linear") or not m.get("face"):
            raise SwError(f"motors[{i}] needs face and kind 'rotary' or 'linear'.")
        try:
            speed = float(m.get("rpm" if kind == "rotary" else "speed") or 0)
        except (TypeError, ValueError):
            speed = 0.0
        if not speed:
            raise SwError(f"motors[{i}]: a {kind} motor needs {'rpm' if kind == 'rotary' else 'speed (mm/s)'}, a number other than 0.")
        g.resolve(doc, m["face"])  # a wrong reference is reported before there is a study to put it in
    import time as _time

    def build(st: Any, length: float) -> None:
        st.Activate()  # motors only go on the active study
        # Basic Motion: a time-stepped solve that drives the motors at constant speed (an animation study eases
        # in and out, so its positions do not follow the motor speed)
        st.StudyType = C.swMotionStudyTypePhysicalSimulation
        st.SetDuration(float(length))
        for i, m in enumerate(motors):
            kind = str(m.get("kind", "rotary")).lower()
            md = SW.cast(st.CreateDefinition(C.swFmAEMRotationalMotor if kind == "rotary" else C.swFmAEMLinearMotor), "ISimulationMotorFeatureData")
            face = g.resolve(doc, m["face"]).obj
            md.Location = face
            md.DirectionReference = face
            speed = float(m["rpm"]) * 2 * math.pi / 60 if kind == "rotary" else mm(float(m["speed"]))  # rad/s or m/s
            md.ReverseDirection = bool(m.get("reverse", False)) != (speed < 0)  # a negative speed is not taken as given
            md.ConstantSpeedMotor(abs(speed))
            if st.CreateFeature(md) is None:
                raise SwError(f"motors[{i}]: SolidWorks could not add the motor on {m['face']} (rotary needs a cylindrical or circular "
                              "reference, linear a planar face or straight edge).")

    def solve(st: Any, length: float) -> float:
        """Solve to `length` and return the time it stopped at (the solver may end on its own step). Calculate
        returns at once and solves in the background, so this waits until it has stopped and stayed stopped."""
        st.SetDuration(float(length))
        if not st.Calculate():
            raise SwError("The motion study did not calculate; check the mates (an over-constrained or unmated assembly fails).")
        t0 = _time.time()
        last, steady = None, 0
        while steady < 10:
            if _time.time() - t0 > max(120.0, 30 * length):
                raise SwError("The motion study did not finish calculating in time.")
            _time.sleep(0.15)
            now = st.GetTime()
            steady = steady + 1 if (now == last and now > 0 and not st.IsPlaying) else 0
            last = now
        return float(last)

    # Basic Motion cannot solve an assembly with limit mates: nothing moves at all. They are switched off for the
    # study and reported with their ranges, so the travel can be checked against them.
    limits = [f for f in g.mates(doc) if "Limit" in f.GetTypeName2() and not f.IsSuppressed()]
    limit_info = []
    for f in limits:
        mate = SW.try_cast(f.GetSpecificFeature2(), "IMate2")
        angular = "Angle" in f.GetTypeName2()
        conv = math.degrees if angular else to_mm
        row = {"mate": f.Name, "unit": "deg" if angular else "mm"}
        if mate is not None:
            row.update(minimum=round(conv(mate.MinimumVariation), 4), maximum=round(conv(mate.MaximumVariation), 4))
            names = []
            for k in range(mate.GetMateEntityCount()):
                comp = SW.try_cast(SW.cast(mate.MateEntity(k), "IMateEntity2").ReferenceComponent, "IComponent2")
                if comp is not None and "/" not in comp.Name2:
                    names.append(comp.Name2)
            row["_components"] = names
        limit_info.append(row)
    try:
        for f in limits:
            f.SetSuppression2(C.swSuppressFeature, C.swThisConfiguration, None)
        if limits:
            SW.rebuild(doc)
        return _run_study(doc, mgr, build, solve, comps, start, duration, times, limit_info, motors)
    finally:  # on the Model tab again: on a study's tab this would change the study
        for f in limits:
            f.SetSuppression2(C.swUnSuppressFeature, C.swThisConfiguration, None)
        if limits:
            SW.rebuild(doc)


def _frames(motors: list[dict[str, Any]], duration: float) -> list[float]:
    """Times at which to look at a solved study, close enough together to follow the motors round (10 deg of the fastest)."""
    fastest = max(min(abs(float(m.get("rpm") or 0)), 120) * 6 for m in motors)  # deg/s
    n = min(400, max(24, math.ceil(fastest * duration / 10)))
    return [duration * k / n for k in range(1, n + 1)]


# SolidWorks only takes the Model tab by its label, which it translates with its language ('Model' is 'モデル' in
# Japanese). A label it does not know does nothing, so each is tried until the study reports it is no longer active.
_MODEL_TABS = ("Model", "モデル", "Modell", "Modèle", "Modelo", "Modello", "模型", "모델", "Модель")


def _to_model_tab(mgr: Any, study: Any) -> bool:
    """Leave a motion study for the Model tab; False when SolidWorks stayed on the study."""
    for label in _MODEL_TABS:
        try:
            if mgr.ActivateMotionStudy(label) and not study.IsActive:
                return True
        except Exception:
            continue
    try:
        return not study.IsActive
    except Exception:
        return True


def _drop_study(mgr: Any, st: Any) -> str:
    """Take a failed study out of the assembly and go back to the Model tab; what is left behind, if anything."""
    name = st.Name
    with contextlib.suppress(Exception):
        st.SetTime(0.0)  # the components go back to where they started
    on_model = _to_model_tab(mgr, st)
    with contextlib.suppress(Exception):
        st.Name = name = f"{name} failed"  # a new study given the name of a deleted one never gets anywhere: no motion, time 0
        if mgr.DeleteMotionStudy(name) and name not in list(mgr.GetMotionStudyNames() or []):
            return ""
    return f" {name} is left in the assembly: delete it in SolidWorks" + ("." if on_model else ", and click the Model tab before editing further.")


def _run_study(doc: Any, mgr: Any, build: Any, solve: Any, comps: list[Any], start: dict, duration: float,
               times: list[float] | None, limit_info: list[dict], motors: list[dict[str, Any]]) -> dict:
    st = SW.cast(mgr.CreateMotionStudy(), "IMotionStudy")
    if st is None:
        raise SwError("SolidWorks could not create a motion study.")
    try:
        build(st, duration)
        # each time is the end state of a solve to that time: Basic Motion stores coarse frames, and scrubbing to a
        # time in between shows the frame before it
        ends = []
        for t in sorted(times or [duration]):
            solved = solve(st, t)
            doc.GraphicsRedraw2()
            ends.append((t, solved, {c.Name2: _pose(c) for c in comps}))
        if abs(st.GetTime() - duration) > 1e-6:
            solve(st, duration)  # leave the whole study calculated for playback and video
        # an end state does not tell 90 degrees from 450: the stored frames, coarse as they are, show the turns up to it
        paths: dict[str, list] = {c.Name2: [] for c in comps if not c.IsFixed()}
        for t in _frames(motors, duration):
            st.SetTime(t)
            for c in comps:
                if c.Name2 in paths:
                    paths[c.Name2].append((t, _pose(c)[0]))
    except Exception as e:
        left = _drop_study(mgr, st)
        if left and isinstance(e, SwError):
            raise SwError(f"{e}{left}") from e
        raise
    rows, unsure, slow = [], set(), {}
    for t, solved, poses in ends:
        at: dict[str, Any] = {}
        for name, (r1, p1) in poses.items():
            r0, p0 = start[name]
            ang, axis, step = _turned([r0, *(r for s, r in paths.get(name, []) if s <= t), r1])
            move = [round(to_mm(p1[k] - p0[k]), 4) + 0.0 for k in range(3)]
            if ang > 1e-3 or any(abs(v) > 1e-4 for v in move):
                at[name] = {"moved_mm": move, "turned_deg": round(ang, 3), "axis": axis}
            if step > 120:
                unsure.add(name)
            for i, m in enumerate(motors):
                asked = abs(float(m.get("rpm") or 0)) * 6 * solved
                if g.component_of(m["face"]) == name and ang < 0.95 * asked - 1 and (step or ang < 1):
                    slow[i] = f"motors[{i}] turned {name} by {ang:.1f} deg in {t:g} s, not by the {asked:.1f} deg its rpm asks for"
        rows.append({"time_s": t, **({"solved_time_s": round(solved, 6)} if abs(solved - t) > 1e-6 else {}), "components": at})
    st.SetTime(0.0)  # put the components back where they started, so the model reads as before
    # back to the Model tab: left on the study, later mates and edits would go into the study, not the model
    on_model = _to_model_tab(mgr, st)
    doc.GraphicsRedraw2()
    back = [c.Name2 for c in comps if max(abs(a - b) for a, b in zip(_pose(c)[1], start[c.Name2][1])) > 1e-7]
    out = {"study": st.Name, "duration_s": duration, "results": rows}
    if limit_info:
        for lim in limit_info:  # an angle limit is passed when a component it ties turns further than the range allows
            names = lim.pop("_components", [])
            if lim["unit"] == "deg" and "maximum" in lim:
                reach = max(abs(lim["minimum"]), abs(lim["maximum"]))
                over = [r["time_s"] for r in rows for n in names if r["components"].get(n, {}).get("turned_deg", 0) > reach + 1e-6]
                if over:
                    lim["exceeded_at_s"] = min(over)
        out["limit_mates_off"] = limit_info
        out["note"] = ("Basic Motion cannot solve with limit mates, so they were off during the study (and are back on now). "
                       "exceeded_at_s marks an angle limit passed, counting from the start position as the mate's nominal angle.")
    if slow:
        out["motor_note"] = ("; ".join(slow.values()) + ". Basic Motion turns no motor faster than 120 rpm: a lower rpm over a longer duration "
                             "shows the same turns and ratios. At a lower rpm, look for a mate that holds the part back.")
    if unsure:
        out["turned_note"] = (f"{', '.join(sorted(unsure))} turns too fast to count from the frames SolidWorks stores: its turned_deg may be "
                              "whole turns off. A shorter study at a lower motor speed gives the ratio.")
    if back:
        out["warning"] = f"{', '.join(back)} did not return to the start; check list_components before editing further."
    if not on_model:
        out["warning"] = (out.get("warning", "") + f" SolidWorks is still on the tab of {st.Name}: click the Model tab before "
                          "editing further, or mates and edits go into the study instead of the model.").strip()
    return out
