"""Inspection and editing of the model: tree, topology, dimensions, physical properties, images."""

from __future__ import annotations

import io
import math
import time
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Image
from pydantic import Field

from . import geometry as g
from . import shapes
from .com import SW, doc_kind, mm, to_deg, to_mm
from .errors import SwError
from .registry import DESTRUCTIVE, READ_ONLY, WRITES, app, tool
from .tools_features import _dispatch_array, feature_error

# Folder-like tree items that carry no geometry.
_HIDDEN_TYPES = {
    "CommentsFolder", "FavoriteFolder", "HistoryFolder", "SelectionSetFolder", "SensorFolder", "DocsFolder", "DetailCabinet",
    "SurfaceBodyFolder", "SolidBodyFolder", "EnvFolder", "InkMarkupFolder", "EqnFolder", "MaterialFolder", "MateReferenceGroupFolder",
    "AmbientLight", "DirectionLight", "SpotLight", "PointLight", "CameraFolder", "BlockFolder", "GridDetailFolder", "LiveSectionFolder",
    "DisplayStateFolder", "ProfileFeatureFolder", "RefAxisFolder", "CutListFolder", "SubWeldFolder", "MateGroup",
}


def rebuild_errors(doc: Any) -> list[dict]:
    """Features with rebuild errors or warnings, including the mates of an assembly: they are not in the tree itself, and
    their group only says that something in it is wrong."""
    feats = []
    for f in g.iter_features(doc):
        if f.GetTypeName2() != "MateGroup":
            feats.append(f)
        elif feature_error(f):
            feats += [m for m in g.mates(doc) if feature_error(m)] or [f]
    return [{"feature": f.Name, "rebuild": e} for f in feats if (e := feature_error(f))]


@tool(READ_ONLY)
def list_features(include_reference: Annotated[bool, Field(description="Include planes, axes and origin.")] = True) -> dict:
    """Feature tree of the active document with type, suppression state and rebuild errors. An assembly's mates are
    listed when they are broken or over-define it."""
    doc = SW.active()
    rows = []
    errors = 0
    for f in g.iter_features(doc):
        t = f.GetTypeName2()
        if t == "MateGroup" and feature_error(f):
            bad = [{"name": m.Name, "type": m.GetTypeName2(), "rebuild": e} for m in g.mates(doc) if (e := feature_error(m))]
            rows += bad or [{"name": f.Name, "type": t, "rebuild": feature_error(f)}]
            errors += len(bad) or 1
        if t in _HIDDEN_TYPES:
            continue
        if not include_reference and t in ("RefPlane", "RefAxis", "OriginProfileFeature", "CoordSys"):
            continue
        row: dict[str, Any] = {"name": f.Name, "type": t}
        try:
            sup = f.IsSuppressed2(1, None)
            if sup and any(sup):
                row["suppressed"] = True
        except Exception:
            pass
        if err := feature_error(f):
            row["rebuild"] = err
            errors += 1
        if t in ("ProfileFeature", "3DProfileFeature"):
            sk = SW.cast(f.GetSpecificFeature2(), "ISketch")
            if sk is not None:
                from .tools_sketch import sketch_status

                row["status"] = sketch_status(sk)
        rows.append(row)
    out: dict[str, Any] = {"document": doc.GetTitle(), "features": rows, "rebuild_errors": errors}
    if doc_kind(doc) != "drawing":
        out["configuration"] = SW.cast(doc.ConfigurationManager.ActiveConfiguration, "IConfiguration").Name
        if len(names := _config_names(doc)) > 1:
            out["configurations"] = names
    return out


def _distance_from(near: list[float], xf: g.Placement | None):
    """A function giving how far (mm) a face or edge is from a point in assembly or part coordinates: to the entity
    itself, since the point describing a large face can be far from where it was asked for."""
    if len(near) != 3:
        raise SwError("near must be [x, y, z] in mm.")
    p = [mm(v) for v in near]
    p = xf.local(p) if xf else p

    def distance(entity: Any) -> float:
        q = entity.GetClosestPointOn(*p)
        return math.inf if q is None else round(to_mm(math.dist(p, list(q)[:3])), 4)

    return distance


@tool(READ_ONLY)
def list_faces(
    component: Annotated[str | None, Field(description="Assembly component name (e.g. 'Bracket-1'); default is the active part.")] = None,
    feature: Annotated[str | None, Field(description="Only faces created by this feature.")] = None,
    type: Annotated[Literal["plane", "cylinder", "cone", "sphere", "torus", "freeform"] | None, Field(description="Only faces of this surface type.")] = None,
    near: Annotated[list[float] | None, Field(description="Sort by distance to this [x, y, z] point (mm); distance_mm says how far each is.")] = None,
    limit: Annotated[int, Field(ge=1, le=2000)] = 200,
) -> dict:
    """Faces of the solid bodies with index, surface type, outward normal (planes), radius and axis
    (cylinders, 'hole': true for bores), area and a point on the face. Use 'face:<i>' to reference them."""
    doc = SW.active()
    rows = []
    xf = g.placement(doc, component)
    distance = _distance_from(near, xf) if near else None
    for i, f in enumerate(g.faces(doc, component)):
        info = g.face_info(f, i, xf)
        if feature and info.get("feature") != feature:
            continue
        if type and info["type"] != type:
            continue
        if distance:
            info["distance_mm"] = distance(f)
        rows.append(info)
    if near:
        rows.sort(key=lambda r: r["distance_mm"])
    prefix = f"face:{component}/" if component else "face:"
    return {"reference": prefix + "<i>", "count": len(rows), "faces": rows[:limit]}


def _face_of_component(face: str, component: str | None) -> tuple[str, str | None]:
    """A face reference and a component that belong together: 'face:3' with component='Bracket-1' means
    'face:Bracket-1/3', and a face that names its component stands for it."""
    face = face.strip()
    named = g.component_of(face)
    if component and named is None and face[:5].lower() in ("face:", "face@"):
        return f"{face[:5]}{component}/{face[5:].strip()}", component
    return face, component or named


@tool(READ_ONLY)
def list_edges(
    component: Annotated[str | None, Field(description="Assembly component name; default is the active part.")] = None,
    face: Annotated[str | None, Field(description="Only edges bounding this face ('face:N' or 'face@x,y,z', of the component when one is given).")] = None,
    type: Annotated[Literal["line", "circle", "arc", "ellipse", "spline"] | None, Field(description="Only edges of this curve type.")] = None,
    near: Annotated[list[float] | None, Field(description="Sort by distance to this [x, y, z] point (mm); distance_mm says how far each is.")] = None,
    limit: Annotated[int, Field(ge=1, le=2000)] = 200,
) -> dict:
    """Edges with index, curve type, length, mid point, end points (open edges) and centre/radius
    (circles and arcs). Use 'edge:<i>' to reference them."""
    doc = SW.active()
    if face:
        face, component = _face_of_component(face, component)
    all_edges = g.edges(doc, component)
    xf = g.placement(doc, component)
    mids = None
    if face:
        ref = g.resolve(doc, face)
        if ref.kind != "face":
            raise SwError(f"{face} is not a face.")
        mids = [g.edge_info(e, 0, xf)["mid"] for e in SW.cast_all(ref.obj.GetEdges(), "IEdge")]
    distance = _distance_from(near, xf) if near else None
    rows = []
    for i, e in enumerate(all_edges):
        info = g.edge_info(e, i, xf)
        if mids is not None and not any(math.dist(info["mid"], m) < 1e-6 for m in mids):
            continue
        if type and info["type"] != type:
            continue
        if distance:
            info["distance_mm"] = distance(e)
        rows.append(info)
    if near:
        rows.sort(key=lambda r: r["distance_mm"])
    prefix = f"edge:{component}/" if component else "edge:"
    return {"reference": prefix + "<i>", "count": len(rows), "edges": rows[:limit]}


def _extent(bodies: list[tuple[Any, g.Placement | None]]) -> tuple[list[float], list[float]] | None:
    """Exact extent (m) of bodies along the model axes, each with its component's placement, or None without bodies.
    The boxes SolidWorks keeps itself are approximate: they enclose the control points of a curved face, not the face,
    and were a third too large on a turned part with a spline profile."""
    lo, hi = [math.inf] * 3, [-math.inf] * 3
    for b, xf in bodies:
        for i in range(3):
            along = [xf.R[j][i] if xf else float(i == j) for j in range(3)]  # this model axis in the body's coordinates
            for sign in (-1.0, 1.0):
                found, *p = b.GetExtremePoint(*(sign * v for v in along))
                if found:
                    v = (xf.point(p) if xf else p)[i]
                    lo[i], hi[i] = min(lo[i], v), max(hi[i], v)
    return (lo, hi) if all(map(math.isfinite, lo + hi)) else None


@tool(READ_ONLY)
def list_bodies() -> dict:
    """Solid and surface bodies of the active part with volume (or area) and bounding box, named for
    'body:Name' references (combine, move_body, split_body, delete_body, patterns, mirror). Hidden bodies are
    marked: they count for mass, but have no face or edge indices."""
    doc = SW.active("part")

    def row(b: Any, **size: float) -> dict:
        lo, hi = _extent([(b, None)]) or ([0.0] * 3, [0.0] * 3)
        return {"name": b.Name, **size, "faces": b.GetFaceCount(), "box_min": [round(to_mm(v), 3) + 0.0 for v in lo],
                "box_max": [round(to_mm(v), 3) + 0.0 for v in hi], **({} if b.Visible else {"hidden": True})}

    rows = [row(b, volume_mm3=round(b.GetMassProperties(1.0)[3] * 1e9, 3)) for b in g.bodies(doc, hidden=True)]
    surfaces = [row(b, area_mm2=round(sum(f.GetArea() for f in SW.cast_all(b.GetFaces(), "IFace2")) * 1e6, 3))
                for b in g.surface_bodies(doc, hidden=True)]
    out: dict[str, Any] = {"reference": "body:<name>", "count": len(rows), "bodies": rows}
    if surfaces:
        out["surfaces"] = surfaces
    return out


def _dims_of(f: Any) -> list[dict]:
    out = []
    C = SW.C
    dd = f.GetFirstDisplayDimension()
    while dd is not None:
        dd = SW.cast(dd, "IDisplayDimension")
        d = SW.cast(dd.GetDimension2(0), "IDimension")
        if d is not None:
            v = d.GetSystemValue3(C.swThisConfiguration, None)
            v = v[0] if isinstance(v, (tuple, list)) else v
            kind = d.GetType()
            ang = kind == C.swDimensionParamTypeDoubleAngular
            lin = kind == C.swDimensionParamTypeDoubleLinear
            row = {"name": d.FullName, "value": to_deg(v) if ang else (to_mm(v) if lin else v), "unit": "deg" if ang else ("mm" if lin else "count")}
            if d.DrivenState == C.swDimensionDriven:
                row["driven"] = True
            out.append(row)
        dd = f.GetNextDisplayDimension(dd)
    return out


@tool(READ_ONLY)
def dimensions(
    feature: Annotated[str | None, Field(description="Feature or sketch name; omit for every feature.")] = None,
) -> dict:
    """Dimensions that drive features and sketches, with full names (e.g. 'D1@Boss-Extrude1') for set_dimensions."""
    doc = SW.active()
    out = {}
    feats = [g.feature_by_name(doc, feature)] if feature else list(g.iter_features(doc))
    if feature and feats[0] is None:
        raise SwError(f"No feature named '{feature}'.")
    seen: set[str] = set()  # a sketch's dimensions also show under the feature built on it: list each once
    for f in feats:
        dims = _dims_of(f)
        sub = SW.cast(f.GetFirstSubFeature(), "IFeature")
        while sub is not None:
            dims += _dims_of(sub)
            sub = SW.cast(sub.GetNextSubFeature(), "IFeature")
        dims = [d for d in dims if not (d["name"] in seen or seen.add(d["name"]))]
        if dims:
            out[f.Name] = dims
    return {"dimensions": out}


@tool(WRITES)
def set_dimensions(
    values: Annotated[dict[str, float], Field(description="Full dimension name to new value: mm for lengths, degrees for angles, plain numbers for counts, e.g. {'D1@Boss-Extrude1': 12.5}.")],
    configurations: Annotated[list[str] | None, Field(description="Only change these configurations (names from configurations()); default is all.")] = None,
) -> dict:
    """Change driving dimensions (in all configurations unless some are named) and rebuild."""
    doc = SW.active()
    C = SW.C
    where, names = _config_scope(doc, configurations, C.swSetValue_InAllConfigurations, C.swSetValue_InSpecificConfigurations)
    dims = {n: SW.cast(doc.Parameter(n), "IDimension") for n in values}
    if missing := [n for n, d in dims.items() if d is None]:
        raise SwError(f"No dimension named {', '.join(repr(n) for n in missing)}. Use dimensions() to list them. Nothing was changed.")
    changed = {}
    before: list[tuple[Any, str | None, float]] = []  # what was set, to put it back when a later one is refused
    for name, val in values.items():
        d = dims[name]
        kind = d.GetType()
        sysval = val * math.pi / 180 if kind == C.swDimensionParamTypeDoubleAngular else (mm(val) if kind == C.swDimensionParamTypeDoubleLinear else val)
        was = [(d, cfg, _value_in(d, cfg)) for cfg in configurations or _config_names(doc) or [None]]
        r = d.SetSystemValue3(sysval, where, names)
        if r not in (0, None):
            why = {1: "it failed", 2: "the value is invalid, for example outside a limit mate's range", 3: "it is a driven dimension",
                   5: "the feature is frozen"}.get(r, f"code {r}")
            for dim, cfg, old in reversed(before):
                if cfg is None:
                    dim.SetSystemValue3(old, C.swSetValue_InThisConfiguration, None)
                else:
                    dim.SetSystemValue3(old, C.swSetValue_InSpecificConfigurations, _name_array([cfg]))
            if before:
                SW.rebuild(doc)
            raise SwError(f"SolidWorks rejected {name} = {val}: {why}. Nothing was changed.")
        before += was
        changed[name] = val
    if doc.SketchManager.ActiveSketch is not None:
        doc.GraphicsRedraw2()  # a rebuild would close the open sketch; it solves on its own
        return {"changed": changed, "note": "The open sketch was updated; features update when it is closed."}
    SW.rebuild(doc)
    return {"changed": changed, "rebuild_errors": rebuild_errors(doc)}


@tool(DESTRUCTIVE)
def feature_action(
    features: Annotated[list[str], Field(description="Feature names.")],
    action: Annotated[Literal["suppress", "unsuppress", "delete"], Field(description=(
        "suppress also suppresses what depends on the feature; unsuppress brings back the named features (and what they depend "
        "on) only, and still_suppressed lists what is left; delete also removes the feature's absorbed sketches."))],
    configurations: Annotated[list[str] | None, Field(description="Suppress/unsuppress only in these configurations; default is all.")] = None,
) -> dict:
    """Suppress, unsuppress or delete features, or assembly components (suppression per configuration makes
    part and assembly variants, e.g. a build without an optional bracket)."""
    doc = SW.active()
    C = SW.C
    where, names = _config_scope(doc, configurations, C.swAllConfiguration, C.swSpecifyConfiguration)
    done, comp_names = [], []
    if doc_kind(doc) == "assembly" and action != "delete":
        comps = {c.Name2 for c in g.components(doc)}
        comp_names = [n for n in features if n in comps]
        features = [n for n in features if n not in comps]
    if missing := [n for n in features if g.feature_by_name(doc, n) is None]:
        raise SwError(f"No feature named {', '.join(repr(n) for n in missing)}. Use list_features to see names. Nothing was changed.")
    if comp_names:
        _suppress_components(doc, comp_names, action == "suppress", configurations)
        done += comp_names

    def failed(why: str) -> SwError:
        return SwError(why + (f" Already done: {action} {', '.join(done)}." if done else ""))

    held: dict[str, None] = {}
    for n in features:
        f = g.feature_by_name(doc, n)
        if action == "delete":
            if f is None:  # it went with a feature deleted before it
                done.append(n)
                continue
            doc.ClearSelection2(True)
            f.Select2(False, 0)
            if not doc.Extension.DeleteSelection2(C.swDelete_Absorbed):
                raise failed(f"Could not delete {n}.")
        else:
            suppress = action == "suppress"
            if not f.SetSuppression2(C.swSuppressFeature if suppress else C.swUnSuppressFeature, where, names):
                raise failed(f"Could not {action} {n}.")
            if any(bool(v) != suppress for v in f.IsSuppressed2(where, names) or []):
                raise failed(f"SolidWorks did not {action} {n}.")
            if not suppress:
                held.update((k.Name, None) for k in SW.cast_all(f.GetChildren(), "IFeature") if any(k.IsSuppressed2(where, names) or []))
        done.append(n)
    doc.ClearSelection2(True)
    SW.rebuild(doc)
    out: dict[str, Any] = {action: done}
    if held := [n for n in held if n not in done]:
        out["still_suppressed"] = held
        out["note"] = "The features in still_suppressed depend on the ones brought back; unsuppress them by name if they belong in this variant."
    return out


def _suppress_components(doc: Any, names: list[str], suppress: bool, configurations: list[str] | None) -> None:
    """Component suppression is per configuration and only through the active one (the component's feature
    accepts SetSuppression2 and changes nothing), so each configuration is activated in turn."""
    C = SW.C
    cm = SW.cast(doc.ConfigurationManager, "IConfigurationManager")
    start = SW.cast(cm.ActiveConfiguration, "IConfiguration").Name
    state = C.swComponentSuppressed if suppress else C.swComponentFullyResolved
    try:
        for cfg in configurations or _config_names(doc):
            doc.ShowConfiguration2(cfg)
            for n in names:
                comp = g.find_component(doc, n)
                comp.SetSuppression2(state)
                if g.is_suppressed(comp) != suppress:
                    why = f": its file is missing ({comp.GetPathName()})" if g.is_missing(comp) else ""
                    raise SwError(f"SolidWorks did not {'suppress' if suppress else 'unsuppress'} {n} in {cfg}{why}.")
            SW.rebuild(doc)
    finally:
        doc.ShowConfiguration2(start)


def _config_names(doc: Any) -> list[str]:
    return list(doc.GetConfigurationNames() or [])


def _config_scope(doc: Any, configurations: list[str] | None, all_value: int, specific_value: int) -> tuple[int, Any]:
    """SolidWorks 'which configurations' arguments: all, or the named ones (checked to exist)."""
    if not configurations:
        return all_value, None
    known = _config_names(doc)
    if missing := [c for c in configurations if c not in known]:
        raise SwError(f"No configuration named {missing}. Configurations: {known}")
    return specific_value, _name_array(configurations)


def _name_array(names: list[str]) -> Any:
    """Configuration names for SolidWorks: they must go as a BSTR array, a plain list quietly does nothing."""
    import pythoncom
    from win32com.client import VARIANT

    return VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_BSTR, list(names))


def _value_in(d: Any, configuration: str | None) -> float | None:
    """A dimension's value (m, rad or a count) in a configuration, or in the active one."""
    C = SW.C

    def first(v: Any) -> float | None:
        return (list(v) or [None])[0] if isinstance(v, (tuple, list)) else v

    here = first(d.GetSystemValue3(C.swThisConfiguration, None))
    if configuration is None:
        return here
    which = (C.swSpecifyConfiguration, _name_array([configuration]))
    if v := first(d.GetSystemValue3(*which)):
        return v
    # for a configuration that is not active it also gives 0 when the value is the same in all of them; GetValue3 knows
    # it, in the units of the document
    shown, shown_here = first(d.GetValue3(*which)), first(d.GetValue3(C.swThisConfiguration, None))
    return shown * here / shown_here if shown and here and shown_here else v


@tool(DESTRUCTIVE, changes=lambda a: a["action"] != "list")
def configurations(
    action: Annotated[Literal["list", "add", "activate", "delete"], Field(description="list them, add a new one (it becomes active), activate one, or delete one.")] = "list",
    name: Annotated[str | None, Field(description="Configuration name (add, activate, delete).")] = None,
    description: Annotated[str | None, Field(description="Description for a new configuration (shown in BOMs, e.g. 'Short arm variant').")] = None,
    parent: Annotated[str | None, Field(description="Make the new configuration a derived (child) configuration of this one.")] = None,
) -> dict:
    """Configurations of the active part or assembly: variants of one design in one file. Create one,
    then change it with set_dimensions(..., configurations=[name]) and feature_action(..., configurations=[name])."""
    doc = SW.active()
    if doc_kind(doc) == "drawing":
        raise SwError("Drawings have no configurations; activate the part or assembly.")
    cm = SW.cast(doc.ConfigurationManager, "IConfigurationManager")
    if action != "list" and not name:
        raise SwError(f"{action} needs a configuration name.")
    known = _config_names(doc)
    if action == "add":
        if name in known:
            raise SwError(f"A configuration named '{name}' already exists.")
        if parent and parent not in known:
            raise SwError(f"No configuration named '{parent}'. Configurations: {known}")
        cfg = cm.AddConfiguration2(name, "", "", 0, parent or "", description or "", True)
        if cfg is None:
            raise SwError(f"SolidWorks could not add the configuration '{name}'.")
        doc.ShowConfiguration2(name)
    elif action == "activate":
        if name not in known:
            raise SwError(f"No configuration named '{name}'. Configurations: {known}")
        if not doc.ShowConfiguration2(name):
            raise SwError(f"SolidWorks could not activate '{name}'.")
        SW.rebuild(doc)
    elif action == "delete":
        if name not in known:
            raise SwError(f"No configuration named '{name}'. Configurations: {known}")
        if SW.cast(cm.ActiveConfiguration, "IConfiguration").Name == name:
            raise SwError(f"'{name}' is active; activate another configuration before deleting it.")
        if not doc.DeleteConfiguration2(name):
            raise SwError(f"SolidWorks could not delete '{name}'.")
    rows = []
    for n in _config_names(doc):
        cfg = SW.cast(doc.GetConfigurationByName(n), "IConfiguration")
        row: dict[str, Any] = {"name": n}
        if cfg is not None:
            if cfg.Description and cfg.Description != n:
                row["description"] = cfg.Description
            if cfg.IsDerived():
                row["parent"] = SW.cast(cfg.GetParent(), "IConfiguration").Name
        rows.append(row)
    return {"active": SW.cast(cm.ActiveConfiguration, "IConfiguration").Name, "configurations": rows}


@tool(DESTRUCTIVE)
def undo(steps: Annotated[int, Field(ge=1, le=50)] = 1) -> dict:
    """Undo the last operations in the active document."""
    doc = SW.active()
    doc.EditUndo2(steps)
    last = SW.cast(doc.FeatureByPositionReverse(0), "IFeature")
    return {"undone_steps": steps, "last_feature": last.Name if last else None}


@tool(WRITES)
def rebuild(force: Annotated[bool, Field(description="Rebuild every feature, not only changed ones.")] = False) -> dict:
    """Rebuild the model and report features with errors."""
    doc = SW.active()
    ok = doc.ForceRebuild3(False) if force else SW.rebuild(doc)
    errs = rebuild_errors(doc)
    return {"ok": bool(ok) and not errs, "rebuild_errors": errs}


Tensor = list[list[float]]


def inertia_in(at_com: Tensor, mass: float, arm: list[float], axes: Tensor) -> Tensor:
    """The inertia tensor about a point, along other axes: from the one about the centre of mass (kg m^2, along the model
    axes, products as -sum(x*y*dm)), the way from the point to the centre of mass (m) and the unit vectors of the axes."""
    square = sum(v * v for v in arm)
    here = [[at_com[i][j] + mass * ((i == j) * square - arm[i] * arm[j]) for j in range(3)] for i in range(3)]
    return [[sum(u[i] * here[i][j] * v[j] for i in range(3) for j in range(3)) for v in axes] for u in axes]


def _inertia_row(t: Tensor) -> dict:
    k = 1e6  # kg*m^2 -> kg*mm^2
    return {f"I{'xyz'[i]}{'xyz'[j]}": round(t[i][j] * k, 4) + 0.0 for i in range(3) for j in range(i, 3)}


def _mass_of(doc: Any, items: list[Any] | None) -> Any:
    """Mass properties of a document, or of some of its bodies or components, in SI units and with the hidden ones."""
    doc.ClearSelection2(True)  # the result covers only what is selected, if anything is
    mp = SW.cast(doc.Extension.CreateMassProperty2(), "IMassProperty2")
    if mp is None:
        raise SwError("SolidWorks could not compute mass properties (no solid bodies?).")
    mp.UseSystemUnits = True
    if items is not None:
        mp.SelectedItems = _dispatch_array(items)
    if items is not None or not mp.IncludeHiddenBodiesOrComponents:  # SolidWorks remembers this from the last time, also from its own dialog
        mp.IncludeHiddenBodiesOrComponents = True
        done = mp.Recalculate()
        doc.ClearSelection2(True)  # weighing something leaves it selected
        if not done:
            raise SwError("SolidWorks could not compute the mass properties of that selection (no solid bodies in it?).")
    return mp


def _weighed(doc: Any, components: list[str] | None, bodies: list[str] | None) -> list[Any] | None:
    """The components or bodies to weigh, or None for all."""
    kind = doc_kind(doc)
    if components is not None and kind != "assembly":
        raise SwError("components needs an assembly; of a part give bodies.")
    if bodies is not None and kind != "part":
        raise SwError("bodies needs a part; of an assembly give components.")
    if components == [] or bodies == []:
        raise SwError("Name at least one component or body, or leave the list out for the whole model.")
    if bodies is not None:
        return [g.resolve(doc, b if b.startswith("body:") else f"body:{b}").obj for b in bodies]
    if components is None:
        return None
    comps = [g.find_component(doc, c.removeprefix("comp:").strip()) for c in components]
    if gone := [c.Name2 for c in comps if g.is_suppressed(c)]:
        raise SwError(f"{', '.join(gone)} is suppressed or its file is missing, so it has no mass here.")
    return comps


def _frame(doc: Any, name: str) -> tuple[list[float], Tensor]:
    """Origin (m) and axes of a coordinate system of the document, or of one of its components, in model coordinates."""
    ref = g.resolve(doc, name if name.startswith("coord:") else f"coord:{name}")
    if ref.kind != "feature" or ref.obj.GetTypeName2() != "CoordSys":
        raise SwError(f"{name} is not a coordinate system.")
    arr = list(SW.cast(SW.cast(ref.obj.GetDefinition(), "ICoordinateSystemFeatureData").Transform, "IMathTransform").ArrayData)
    axes, origin = [arr[0:3], arr[3:6], arr[6:9]], arr[9:12]
    if ref.component:
        xf = g.Placement(g.find_component(doc, ref.component), assembled=True)  # masses are those of the assembled state as well
        axes, origin = [xf.direction(v) for v in axes], xf.point(origin)
    return origin, axes


def _assigned_material(model: Any, configuration: str = "") -> str | None:
    m = SW.part(model).GetMaterialPropertyName2(configuration)
    return (m[0] if isinstance(m, tuple) else m) or None


def _doubts(doc: Any, items: list[Any] | None, out: dict[str, Any]) -> list[str]:
    """Why the mass of an assembly, or of some of its components, may not be that of the product."""
    comps = g.components(doc)
    envelopes = g.envelopes(comps)
    comps = [c for c in comps if (g.belongs(c.Name2, [i.Name2 for i in items]) if items else not g.belongs(c.Name2, envelopes))]
    warnings = g.note_missing(comps, out, "it is not in these numbers.")
    seen: dict[tuple[str, str], str | None] = {}
    silent: dict[str, tuple[str, str]] = {}
    for c in comps:
        path = c.GetPathName()
        if g.is_suppressed(c) or not path.lower().endswith(".sldprt"):
            continue
        if (key := (path, c.ReferencedConfiguration)) not in seen:
            if (model := SW.cast(c.GetModelDoc2(), "IModelDoc2")) is None:  # a lightweight one
                silent[c.Name2] = key
            else:
                seen[key] = _assigned_material(model, key[1])
    if bare := sorted({path.rpartition("\\")[2] for (path, _), material in seen.items() if not material}):
        warnings.append(f"No material on {g.some(bare)}: SolidWorks used a default density, unless a mass was set by hand. Open the part and use set_material.")
    if unread := [n for n, key in silent.items() if key not in seen]:
        warnings.append(f"Lightweight components do not tell whether they have a material: {g.some(unread)}. edit_component(action='resolve') loads them.")
    return warnings


@tool(READ_ONLY)
def mass_properties(
    components: Annotated[list[str] | None, Field(description="Assembly: weigh only these components, e.g. ['Payload-1', 'Avionics-1'] (a sub-assembly with all it holds); default everything.")] = None,
    bodies: Annotated[list[str] | None, Field(description="Part: weigh only these bodies (names from list_bodies).")] = None,
    about: Annotated[list[float] | None, Field(description="Also give the inertia about this point [x, y, z] in model mm (a hinge line, a reference point), along the model axes.")] = None,
    coordinate_system: Annotated[str | None, Field(description=(
        "Also give centre of mass and inertia in this coordinate system, about its origin and along its axes: the name of the "
        "feature, e.g. 'Coordinate System1', or 'Bracket-1/Coordinate System1' for one of a component."))] = None,
    by_component: Annotated[bool, Field(description="Assembly: add mass and centre of mass of each of the components (default each at the top level), heaviest first.")] = False,
) -> dict:
    """Mass, volume, surface area, centre of mass and inertia (about the centre of mass, aligned with
    the model axes) of the whole part or assembly, or of some components or bodies, hidden ones included, using the assigned
    material. Units: kg, mm, kg*mm^2. Ixy, Ixz and Iyz are the elements of the inertia tensor: Ixy = -sum(x*y*dm).
    principal_axes are the directions of the three principal moments, in their order. An exploded assembly is weighed as
    assembled. warning names what makes the numbers doubtful: parts without a material, missing files (file_missing)."""
    doc = SW.active()
    if doc_kind(doc) == "drawing":
        raise SwError("Open the part or assembly, not the drawing.")
    if about is not None and coordinate_system is not None:
        raise SwError("Give about or coordinate_system, not both.")
    if about is not None and len(about) != 3:
        raise SwError("about must be [x, y, z] in mm.")
    if by_component and doc_kind(doc) != "assembly":
        raise SwError("by_component needs an assembly; list_bodies gives the bodies of a part.")
    items = _weighed(doc, components, bodies)
    frame = _frame(doc, coordinate_system) if coordinate_system else None
    mp = _mass_of(doc, items)
    C = SW.C
    moi = list(mp.GetMomentOfInertia(C.swMassPropertyMomentAboutCenterOfMass) or [])
    k = 1e6  # kg*m^2 -> kg*mm^2
    # a document option decides whether SolidWorks gives the products as sum(x*y*dm) or with the tensor's minus sign
    positive = doc.Extension.GetUserPreferenceToggle(C.swUsePositiveInertiaTensorNotation, C.swDetailingNoOptionSpecified)
    tensor = [[moi[3 * i + j] * (1 if i == j or not positive else -1) for j in range(3)] for i in range(3)] if len(moi) == 9 else None
    mass, com = mp.Mass, list(mp.CenterOfMass)
    principal = list(mp.PrincipalMomentsOfInertia or [])
    out = {
        "mass_kg": round(mass, 6),
        "volume_mm3": round(mp.Volume * 1e9, 3),
        "surface_area_mm2": round(mp.SurfaceArea * 1e6, 3),
        "density_kg_m3": round(mp.Density, 3),
        "center_of_mass_mm": [round(to_mm(c), 4) for c in com],
        "inertia_at_com_kg_mm2": _inertia_row(tensor) if tensor else None,
        "products_convention": "tensor elements: Ixy = -sum(x*y*dm)",
        "principal_moments_kg_mm2": [round(v * k, 4) for v in principal],
    }
    if principal and mass > 0:
        out["principal_axes"] = [[round(v, 6) + 0.0 for v in mp.PrincipalAxesOfInertia(i)] for i in range(3)]
        out["radii_of_gyration_mm"] = [round(to_mm(math.sqrt(max(v, 0.0) / mass)), 4) for v in principal]
    if tensor and about is not None:
        arm = [c - mm(a) for c, a in zip(com, about)]
        out["about_mm"] = about
        out["inertia_about_point_kg_mm2"] = _inertia_row(inertia_in(tensor, mass, arm, [[1, 0, 0], [0, 1, 0], [0, 0, 1]]))
    if tensor and frame:
        origin, axes = frame
        arm = [c - o for c, o in zip(com, origin)]
        out["in_coordinate_system"] = {
            "name": coordinate_system, "origin_mm": [round(to_mm(v), 4) + 0.0 for v in origin], "axes": [[round(v, 6) + 0.0 for v in a] for a in axes],
            "center_of_mass_mm": [round(to_mm(sum(a * b for a, b in zip(arm, axis))), 4) + 0.0 for axis in axes],
            "inertia_kg_mm2": _inertia_row(inertia_in(tensor, mass, arm, axes))}
    if by_component:
        rows = []
        for c in items or [c for c in g.components(doc) if "/" not in c.Name2 and not g.is_suppressed(c) and not c.IsEnvelope()]:
            one = _mass_of(doc, [c])
            rows.append({"component": c.Name2, "mass_kg": round(one.Mass, 6), "center_of_mass_mm": [round(to_mm(v), 4) + 0.0 for v in one.CenterOfMass]})
        out["by_component"] = sorted(rows, key=lambda r: -r["mass_kg"])
    if doc_kind(doc) == "part":
        out["material"] = _assigned_material(doc)
        if not out["material"]:
            out["warning"] = "No material assigned; SolidWorks used a default density. Use set_material."
        return out
    warnings = _doubts(doc, items, out)
    if about is not None and doc.IsExploded():
        warnings.append("The assembly is shown exploded and weighed as assembled, so about is a point of the assembled state too: the points that "
                        "list_faces and list_edges give now are those of the exploded one. exploded_view(show=False) collapses it.")
    if warnings:
        out["warning"] = " ".join(warnings)
    return out


@tool(READ_ONLY)
def bounding_box() -> dict:
    """Exact axis-aligned bounding box of the visible bodies of the part or assembly (stock size), mm. An exploded
    assembly is measured as assembled, and without its envelopes (reference shapes, named in envelopes_left_out)."""
    doc = SW.active()
    kind = doc_kind(doc)
    hidden: list[str] = []
    envelopes: list[str] = []
    out: dict[str, Any] = {}
    warnings: list[str] = []
    if kind == "part":
        found = [(b, None) for b in g.bodies(doc) + g.surface_bodies(doc)]
        hidden = [b.Name for b in g.bodies(doc, hidden=True) if not b.Visible]
    elif kind == "assembly":
        found, comps = [], g.components(doc)
        envelopes = g.envelopes(comps)
        warnings = g.note_missing([c for c in comps if not g.belongs(c.Name2, envelopes)], out, "it is not in this box.")
        for c in sorted(comps, key=lambda c: c.Name2.count("/")):  # parents first: their parts are hidden with them
            if g.is_suppressed(c) or g.belongs(c.Name2, envelopes):
                continue
            if c.IsHidden(False) or any(c.Name2.startswith(h + "/") for h in hidden):
                hidden.append(c.Name2)
                continue
            solid_and_sheet = [b for t in (0, 1) for b in SW.cast_all(c.GetBodies2(t), "IBody2") if b.Visible]
            if solid_and_sheet:
                xf = g.Placement(c, assembled=True)
                found += [(b, xf) for b in solid_and_sheet]
    else:
        raise SwError("Bounding box needs a part or assembly.")
    box = _extent(found)
    if box is None:
        raise SwError(f"{doc.GetTitle()} has no visible bodies to measure" + (f" besides its envelopes ({g.some(envelopes)})." if envelopes else ".")
                      + "".join(f" {w}" for w in warnings))
    lo, hi = [[round(to_mm(c), 4) + 0.0 for c in side] for side in box]
    out = {"min": lo, "max": hi, "size": [round(b - a, 4) for a, b in zip(lo, hi)], **out}
    if hidden:
        out["hidden_left_out"] = hidden
    if envelopes:
        out["envelopes_left_out"] = envelopes
    if warnings:
        out["warning"] = " ".join(warnings)
    return out


@tool(READ_ONLY)
def check_geometry() -> dict:
    """Validate the solid bodies, hidden ones included (faults such as bad faces, gaps or self-intersections), and
    the rebuild state. Run before release or export."""
    doc = SW.active("part")
    bodies = g.bodies(doc, hidden=True)
    report = []
    for b in bodies:
        fe = SW.cast(b.Check3, "IFaultEntity")
        n = fe.Count if fe is not None else 0
        row = {"body": b.Name, "faults": n, **({} if b.Visible else {"hidden": True})}
        if n:
            row["codes"] = [fe.ErrorCode(i) for i in range(min(n, 20))]
        report.append(row)
    errs = rebuild_errors(doc)
    ok = all(r["faults"] == 0 for r in report) and not errs
    return {"ok": ok, "solid_bodies": len(bodies), "bodies": report, "rebuild_errors": errs}


@tool(READ_ONLY)
def measure(
    refs: Annotated[list[str], Field(description=(
        "One or two entity references: faces, edges, planes, axes, points, in an assembly also those of a component, e.g. "
        "'plane:Bracket-1/Top', 'axis:Bracket-1/Axis1', 'point:Bracket-1/Origin'."))],
) -> dict:
    """Measure entities: distance (distance_mm is the minimum, the clearance between two holes or shafts;
    center_distance_mm goes from centre to centre), normal distance, angle, length, radius and area, whatever applies to
    the selection. Values in mm, mm^2 and degrees."""
    if len(refs) not in (1, 2):
        raise SwError("measure takes one or two references.")
    doc = SW.active()
    doc.ClearSelection2(True)
    for r in refs:
        g.resolve(doc, r).select(doc, append=True)
    m = SW.cast(doc.Extension.CreateMeasure(), "IMeasure")
    m.ArcOption = SW.C.swMeasureArcCircle_MinimumDistance  # or circles and cylinders are measured from their centres
    if not m.Calculate(None):
        doc.ClearSelection2(True)
        raise SwError("SolidWorks could not measure that selection.")
    out: dict[str, Any] = {}
    for key, attr, conv in (("distance_mm", "Distance", to_mm), ("center_distance_mm", "CenterDistance", to_mm), ("normal_distance_mm", "NormalDistance", to_mm),
                            ("angle_deg", "Angle", to_deg), ("length_mm", "Length", to_mm), ("radius_mm", "Radius", to_mm),
                            ("diameter_mm", "Diameter", to_mm), ("area_mm2", "Area", lambda v: round(v * 1e6, 4)),
                            ("dx_mm", "DeltaX", to_mm), ("dy_mm", "DeltaY", to_mm), ("dz_mm", "DeltaZ", to_mm)):
        try:
            v = getattr(m, attr)
        except Exception:
            continue
        if v is not None and v != -1:
            out[key] = round(conv(v), 4)
    doc.ClearSelection2(True)
    if doc_kind(doc) == "assembly" and doc.IsExploded():
        out["warning"] = "The assembly is exploded and was measured that way; collapse it with exploded_view(show=False) for real clearances."
    return out


# swStandardViews_e: the view names ('*Isometric', ...) are translated with SolidWorks' language, the IDs are not
_VIEWS = {"front": 1, "back": 2, "left": 3, "right": 4, "top": 5, "bottom": 6, "isometric": 7, "trimetric": 8, "dimetric": 9}


def fit_crop(im: Any, width: int, height: int, margin: float = 0.06) -> Any:
    """Crop a capture to the rendered model and scale it to width x height.

    SolidWorks' zoom to fit also frames hidden reference geometry, so a model away from the origin ends up
    small and off-centre. The background is a vertical gradient, so a pixel unlike both edge pixels of its
    row belongs to the model; a carbon part is hardly lighter than the dark end of the gradient, so little counts.
    """
    from PIL import Image as PILImage
    from PIL import ImageChops

    w, h = im.size
    left = im.crop((0, 0, 1, h)).resize((w, h))
    right = im.crop((w - 1, 0, w, h)).resize((w, h))
    diff = ImageChops.darker(ImageChops.difference(im, left), ImageChops.difference(im, right)).convert("L")
    box = diff.point(lambda v: 255 if v > 4 else 0).getbbox()
    if box is None:
        return im.resize((width, height), PILImage.LANCZOS)
    x0, y0, x1, y1 = box
    cw, ch = (x1 - x0) * (1 + 2 * margin), (y1 - y0) * (1 + 2 * margin)
    aspect = width / height
    cw, ch = max(cw, ch * aspect), max(ch, cw / aspect)
    if cw > w or ch > h:  # the model already fills the frame
        cw, ch = (w, w / aspect) if w / aspect <= h else (h * aspect, h)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    ax = min(max(cx - cw / 2, 0), w - cw)
    ay = min(max(cy - ch / 2, 0), h - ch)
    return im.crop((round(ax), round(ay), round(ax + cw), round(ay + ch))).resize((width, height), PILImage.LANCZOS)


@tool(READ_ONLY, changes=lambda a: a["save_as"] is not None)
def screenshot(
    view: Annotated[Literal["current", "isometric", "trimetric", "dimetric", "front", "back", "top", "bottom", "left", "right"], Field(description="Standard view orientation.")] = "isometric",
    width: Annotated[int, Field(ge=200, le=2400)] = 1000,
    height: Annotated[int, Field(ge=200, le=2400)] = 700,
    zoom_to_fit: bool = True,
    clean: Annotated[bool, Field(description="Hide planes, axes, origins and sketches for the capture (restored afterwards).")] = True,
    save_as: Annotated[str | None, Field(description="Also save the PNG to this path.")] = None,
) -> list:
    """Image of the active document as SolidWorks shows it, to check the model visually."""
    from PIL import Image as PILImage

    a = app()
    doc = SW.active()
    save_to, said = None, []
    if save_as:
        save_to = a.path(save_as, suffixes=(".png",))
        if doc_kind(doc) == "drawing":  # a picture of a sheet that leaves as a file is an export of the drawing
            from .tools_doc import export_marking

            said = export_marking(doc, ".png", all_sheets=False)[1]
    if view != "current" and doc_kind(doc) != "drawing":
        doc.ShowNamedView2("", _VIEWS[view])
    ext = SW.cast(doc.Extension, "IModelDocExtension")
    C = SW.C
    hide_was = None
    if clean and doc_kind(doc) != "drawing":
        try:
            hide_was = ext.GetUserPreferenceToggle(C.swViewDisplayHideAllTypes, 0)
            ext.SetUserPreferenceToggle(C.swViewDisplayHideAllTypes, 0, True)
        except Exception:
            hide_was = None
    if zoom_to_fit:  # after hiding, so the fit frames only what the capture shows
        doc.ViewZoomtofit2()
        if doc_kind(doc) == "drawing":  # the capture's aspect can differ from the window's: keep the whole sheet in frame, crop after
            doc.ViewZoomout()
    doc.GraphicsRedraw2()
    shots = a.settings.workspace / "screenshots"
    shots.mkdir(parents=True, exist_ok=True)
    bmp = shots / f"_shot_{int(time.time() * 1000)}.bmp"
    model = zoom_to_fit
    k = 2 if model and max(width, height) <= 1200 else 1  # oversample so the crop to the model (or sheet) keeps detail
    try:
        captured = doc.SaveBMP(str(bmp), width * k, height * k)
    finally:
        if hide_was is not None:
            ext.SetUserPreferenceToggle(C.swViewDisplayHideAllTypes, 0, hide_was)
            doc.GraphicsRedraw2()
    if not captured or not bmp.exists():
        raise SwError("SolidWorks could not capture the view.")
    try:
        im = PILImage.open(bmp).convert("RGB")
        if model:
            im = fit_crop(im, width, height, margin=0.02 if doc_kind(doc) == "drawing" else 0.06)
        buf = io.BytesIO()
        im.save(buf, "PNG", optimize=True)
    finally:
        bmp.unlink(missing_ok=True)
    meta: dict[str, Any] = {"document": doc.GetTitle(), "view": view, "size": [im.width, im.height]}
    if save_to:
        save_to.write_bytes(buf.getvalue())
        meta["saved"] = str(save_to)
        if said:
            meta["warning"] = " ".join(said)
    return [meta, Image(data=buf.getvalue(), format="png")]


_GDT_ZONES = ("position", "profile", "runout", "total_runout", "concentricity", "symmetry", "flatness", "parallelism",
              "perpendicularity", "angularity")


def _stack_model(doc_holder: list) -> Any:
    """The model whose dimensions the stack reads (the drawing's model when a drawing is active), opened lazily."""
    if not doc_holder:
        doc = SW.active()
        if doc_kind(doc) == "drawing":
            view = SW.cast(SW.cast(SW.drawing(doc).GetFirstView(), "IView").GetNextView(), "IView")
            model = SW.app.GetOpenDocumentByName(view.GetReferencedModelName()) if view is not None else None
            if model is None:
                raise SwError("The drawing has no model view to read dimensions from.")
            doc = SW.cast(model, "IModelDoc2")
        doc_holder.append(doc)
    return doc_holder[0]


# what each kind of contributor may say, besides what all of them may
_STACK_LIMITS = {"plus", "minus", "lower", "upper"}
_STACK_KEYS = {"gdt": {"gdt", "tolerance", "bonus"}, "dimension": {"dimension"} | _STACK_LIMITS, "nominal": {"nominal"} | _STACK_LIMITS}
_STACK_COMMON = {"name", "direction", "angle", "sensitivity", "distribution", "unit"}


def _check_stack(contributors: list[dict[str, Any]], requirement: dict[str, float] | None) -> tuple[float, float] | None:
    """Refuse keys the stack would not read (a misspelt limit would make every check pass), and give the limits."""
    for i, ct in enumerate(contributors):
        kind = next((k for k in _STACK_KEYS if k in ct), None)
        if kind is None:
            raise SwError(f"contributors[{i}] needs dimension, nominal or gdt.")
        if extra := sorted(set(ct) - _STACK_COMMON - _STACK_KEYS[kind]):
            raise SwError(f"contributors[{i}]: a {kind} contributor has no {', '.join(extra)}; it takes "
                          f"{', '.join(sorted(_STACK_KEYS[kind]))} and {', '.join(sorted(_STACK_COMMON))}.")
    if not requirement:
        return None
    if extra := sorted(set(requirement) - {"min", "max"}):
        raise SwError(f"requirement has no {', '.join(extra)}; give min and/or max.")
    limits = (requirement.get("min", -math.inf), requirement.get("max", math.inf))
    if limits[0] > limits[1]:
        raise SwError(f"requirement: min {limits[0]:g} is above max {limits[1]:g}.")
    return limits


def _given_limits(ct: dict[str, Any], where: str) -> tuple[float, float]:
    """Plus and minus of a contributor that gives its limits. Minus is how far the lower limit lies below nominal, so it is
    negative where both limits lie above (an F7 hole); lower and upper are the same limits as deviations with their sign."""
    signed = "Give lower and upper instead, the deviations from nominal with their sign"
    if "lower" in ct or "upper" in ct:
        if not ("lower" in ct and "upper" in ct):
            raise SwError(f"{where}: lower and upper go together; give both, as deviations from nominal.")
        plus, minus = float(ct["upper"]), 0.0 - float(ct["lower"])
        if any(k in ct and abs(float(ct[k]) - v) > 1e-9 for k, v in (("plus", plus), ("minus", minus))):
            raise SwError(f"{where}: plus and minus say something else than lower and upper; give the one pair or the other.")
        return plus, minus
    plus = float(ct.get("plus", 0))
    if "minus" not in ct:
        if plus < 0:
            raise SwError(f"{where}: plus {plus:g} puts the upper limit below nominal and does not say where the lower one is. {signed}, e.g. lower {2 * plus:g}, upper {plus:g}.")
        return plus, plus
    minus = float(ct["minus"])
    if minus < 0 and -minus < plus:  # both limits above nominal, or a lower deviation written with its sign?
        raise SwError(f"{where}: minus {minus:g} is not clear. For a lower limit {-minus:g} below nominal give minus {-minus:g}; for one above nominal "
                      f"give lower {-minus:g} and upper {plus:g} (deviations from nominal with their sign).")
    return plus, abs(minus)


def _toleranced(dim: Any, where: str, read_tolerance: bool = True) -> tuple[float, float, float, str]:
    """Nominal, plus and minus of a model dimension, and their unit: mm, deg or count."""
    C = SW.C
    kind = dim.GetType()
    conv, unit = {C.swDimensionParamTypeDoubleAngular: (to_deg, "deg"), C.swDimensionParamTypeDoubleLinear: (to_mm, "mm")}.get(kind, (float, "count"))
    nominal = conv(dim.SystemValue)
    tol = SW.cast(dim.Tolerance, "IDimensionTolerance")
    t = tol.Type if tol is not None else C.swTolNONE
    if not read_tolerance or t in (C.swTolNONE, C.swTolBASIC):
        return nominal, 0.0, 0.0, unit
    ask = "Give its limits here with plus and minus."
    if t in (C.swTolMIN, C.swTolMAX):
        raise SwError(f"{where} is toleranced {'MIN' if t == C.swTolMIN else 'MAX'}, which limits it on one side only. {ask}")
    if t in (C.swTolBLOCK, getattr(C, "swTolGeneral", -1)):  # GetMaxValue would give what an earlier tolerance left behind
        plus, minus = conv(tol.GetMaxValue2()[1]), -conv(tol.GetMinValue2()[1])
        if not (plus or minus):
            raise SwError(f"{where} takes a general tolerance that SolidWorks does not give as numbers. {ask}")
        return nominal, plus, minus, unit
    # a fit (H7, g6) gives its deviations for the size here too; only the plus side of a symmetric tolerance counts
    plus = conv(tol.GetMaxValue())
    minus = plus if t == C.swTolSYMMETRIC else -conv(tol.GetMinValue())
    fit = tol.GetHoleFitValue() or tol.GetShaftFitValue() if t in (C.swTolFIT, C.swTolFITWITHTOL, C.swTolFITTOLONLY) else ""
    if fit and not (plus or minus):
        raise SwError(f"SolidWorks gives no limits for the fit {fit} of {where}. {ask}")
    return nominal, plus, minus, unit


@tool(READ_ONLY)
def tolerance_stack(
    contributors: Annotated[list[dict[str, Any]], Field(min_length=1, description=(
        "The chain, each {dimension: 'D1@Sketch1', direction: 1 | -1} (nominal and tolerance read from the model, fits such as "
        "H7 included; set tolerances with view_dimensions, or give plus and minus here), {nominal, plus, minus, direction} in mm (minus as a positive number; "
        "limits that lie both above or both below nominal: lower and upper, the deviations with their sign, instead), or a "
        "geometric tolerance {gdt: 'position' | 'profile' | 'runout' | 'concentricity' | 'symmetry' | 'flatness' | ..., "
        "tolerance: zone mm, bonus: extra zone at MMC mm, direction} (counted as +/- half the zone about nominal). "
        "direction is +1 where the contributor adds to the result and -1 where it takes away. For 2D and 3D stacks give "
        "angle: degrees between the contributor and the result's direction (it counts cos(angle)), or sensitivity: the "
        "partial derivative of the result with respect to the contributor (it replaces direction). An angular dimension is "
        "in degrees and needs sensitivity (mm per degree) or an expression."))],
    requirement: Annotated[dict[str, float] | None, Field(description="Allowed result {min, max} in mm (e.g. a clearance), to check against.")] = None,
    expression: Annotated[str | None, Field(description=(
        "Non-linear result as a formula of the contributors' names, e.g. 'L * cos(radians(theta)) - gap' (numbers, + - * / **, "
        "sin cos tan asin acos atan atan2 sqrt hypot radians degrees exp log abs min max, pi). Each contributor then needs a "
        "name, and may give distribution 'normal' (band = +/-3 sigma) or 'uniform'; sensitivities come from the formula and a "
        "Monte Carlo simulation is added."))] = None,
    samples: Annotated[int, Field(ge=1000, le=200000, description="expression: Monte Carlo samples.")] = 20000,
) -> dict:
    """Tolerance stack-up: worst case and RSS (statistical) limits of a result such as a clearance, gap, edge
    distance or fastener grip, checked against the requirement. One-dimensional chains add the contributors;
    2D and 3D stacks are linearised with each contributor's angle or sensitivity, and position, profile and other
    geometric tolerances (with MMC bonus) count as their zones. With an expression the result can be any formula of
    the contributors (linkages, angles, radii): sensitivities are derived from it and a Monte Carlo run gives the
    spread and the fraction inside the requirement; worst_case is then the range found by a numerical search over all
    contributors within their limits."""
    limits = _check_stack(contributors, requirement)
    holder: list = []
    rows, chain = [], []
    for i, ct in enumerate(contributors):
        d = int(ct.get("direction", 1))
        if d not in (1, -1):
            raise SwError(f"contributors[{i}]: direction must be 1 or -1.")
        if "sensitivity" in ct:
            sens = float(ct["sensitivity"])
        elif "angle" in ct:
            sens = d * math.cos(math.radians(float(ct["angle"])))
        else:
            sens = float(d)
        if "gdt" in ct:
            kind = str(ct["gdt"]).lower()
            if kind not in _GDT_ZONES:
                raise SwError(f"contributors[{i}]: gdt must be one of {', '.join(_GDT_ZONES)}.")
            zone = float(ct.get("tolerance", 0)) + float(ct.get("bonus", 0))
            if zone <= 0:
                raise SwError(f"contributors[{i}]: give the {kind} tolerance zone (mm).")
            nominal, plus, minus, unit = 0.0, zone / 2, zone / 2, "mm"
            label = ct.get("name") or f"{kind} {zone:g}"
        elif "dimension" in ct:
            doc = _stack_model(holder)
            dim = doc.Parameter(str(ct["dimension"]))
            if dim is None:
                raise SwError(f"contributors[{i}]: no dimension '{ct['dimension']}' in {doc.GetTitle()} (names as in the dimensions tool).")
            label = str(ct["dimension"])
            given = bool(_STACK_LIMITS & set(ct))
            nominal, plus, minus, unit = _toleranced(SW.cast(dim, "IDimension"), label, not given)
            if given:
                plus, minus = _given_limits(ct, f"contributors[{i}]")
        else:
            nominal, (plus, minus), unit = float(ct["nominal"]), _given_limits(ct, f"contributors[{i}]"), str(ct.get("unit", "mm"))
            label = ct.get("name") or f"#{i + 1}"
        if plus < -minus:
            raise SwError(f"contributors[{i}]: the upper limit (plus {plus:g}) is below the lower one (minus {minus:g}).")
        if unit != "mm" and not expression and "sensitivity" not in ct:
            raise SwError(f"contributors[{i}]: {label} is {'an angle' if unit == 'deg' else 'a ' + unit}, not a length: give its sensitivity "
                          f"(mm of result per {unit}), or an expression that uses it.")
        chain.append((nominal, plus, minus, sens))
        row = {"name": label, "direction": d, "nominal": round(nominal, 4), "plus": round(plus, 4), "minus": round(minus, 4)}
        if plus < 0 or minus < 0:  # both on one side of nominal
            row["lower"], row["upper"] = -row["minus"], row["plus"]
        if unit != "mm":
            row["unit"] = unit
        if sens != d:
            row["sensitivity"] = round(sens, 6)
        rows.append(row)

    def band(v: tuple[float, float]) -> list[float]:
        return [round(x, 4) + 0.0 for x in v]

    warnings = []
    if untoleranced := [str(ct.get("name") or r["name"]) for ct, r in zip(contributors, rows) if r["plus"] == -r["minus"]]:
        warnings.append(f"No tolerance on {', '.join(untoleranced)}; they count as exact.")
    if expression:
        names = [str(ct.get("name") or "") for ct in contributors]
        if not all(n.isidentifier() for n in names) or len(set(names)) != len(names):
            raise SwError("With an expression every contributor needs its own name (letters, digits and _), used in the formula.")
        dists = [str(ct.get("distribution", "normal")).lower() for ct in contributors]
        if any(d not in ("normal", "uniform") for d in dists):
            raise SwError("distribution must be normal or uniform.")
        fs = shapes.formula_stack(expression, {n: (c[0], c[1], c[2], d) for n, c, d in zip(names, chain, dists)}, samples, 1, limits)
        for row, n in zip(rows, names):
            row["name"] = n
            row["sensitivity"] = round(fs["sensitivity"][n], 6)
            row.pop("direction", None)
        mc = {k: (round(v, 6) if isinstance(v, float) else v) for k, v in fs["monte_carlo"].items()}
        out: dict[str, Any] = {"expression": expression, "contributors": rows, "nominal": round(fs["nominal"], 4) + 0.0,
                               "mean": round(fs["mean"], 4) + 0.0, "worst_case": band(fs["worst_case"]), "rss": band(fs["rss"]), "monte_carlo": mc}
        rss_ok = limits is not None and shapes.within(fs["rss"], limits)
        if fs["nonlinear"]:
            out["worst_case_linear"] = band(fs["worst_case_linear"])
            warnings.append("The result is not linear within the tolerances, so sensitivity, rss and worst_case_linear are rough "
                            "estimates: rely on worst_case and monte_carlo (p00135 to p99865 is its 99.73 % range).")
            rss_ok = rss_ok and shapes.within((fs["monte_carlo"]["p00135"], fs["monte_carlo"]["p99865"]), limits)
        worst = fs["worst_case"]
    else:
        r = shapes.tolerance_stack(chain)
        out = {"contributors": rows, "nominal": round(r["nominal"], 4) + 0.0, "mean": round(r["mean"], 4) + 0.0,
               "worst_case": band(r["worst_case"]), "rss": band(r["rss"])}
        worst, rss_ok = r["worst_case"], limits is not None and shapes.within(r["rss"], limits)
    if warnings:
        out["warning"] = " ".join(warnings)
    if limits:
        out["worst_case_ok"], out["rss_ok"] = shapes.within(worst, limits), rss_ok
    return out


@tool(WRITES, changes=lambda a: bool(a["rows"]) or a["export_csv"] is not None)
def configuration_table(
    rows: Annotated[list[dict[str, Any]] | None, Field(description=(
        "One row per configuration: {config: '-001', description, dimensions: {'D1@Sketch1': 50}, suppress: ['Cut-Extrude2'], "
        "unsuppress: [...], properties: {'PartNo': 'BRK-1001-001'}}. Missing configurations are created. Omit rows to read the table."))] = None,
    columns: Annotated[list[str] | None, Field(description="More dimensions to report for every configuration, besides those named in rows.")] = None,
    export_csv: Annotated[str | None, Field(description="Also write the table to this .csv file (configuration, then one column per dimension).")] = None,
) -> dict:
    """Tabulated configurations, the working part of a design table without Excel: build or update dash-numbered
    variants from rows of dimension values, suppressed features and properties, then read every configuration's
    values back. Use it for part families (lengths, hole counts, thicknesses) and tabulated drawings. The configuration
    that was active stays active."""
    from .tools_doc import custom_properties

    doc = SW.active()
    if doc_kind(doc) == "drawing":
        raise SwError("Configurations belong to parts and assemblies.")
    C = SW.C
    rows = rows or []
    csv_file = app().path(export_csv, suffixes=(".csv",)) if export_csv else None
    cols = list(dict.fromkeys([*(columns or []), *(k for row in rows for k in (row.get("dimensions") or {}))]))
    if missing := [n for n in cols if doc.Parameter(n) is None]:  # everything the rows name is looked up before any is applied
        raise SwError(f"No dimension named {', '.join(repr(n) for n in missing)}. Use dimensions() to list them.")
    comps = {c.Name2 for c in g.components(doc)} if doc_kind(doc) == "assembly" else set()
    for i, row in enumerate(rows):
        if not str(row.get("config") or "").strip():
            raise SwError(f"rows[{i}] needs config (the configuration name).")
        for k, v in (row.get("dimensions") or {}).items():
            try:
                float(v)
            except (TypeError, ValueError):
                raise SwError(f"rows[{i}]: {k} must be a number, not {v!r}.") from None
        if missing := [n for k in ("suppress", "unsuppress") for n in row.get(k) or [] if n not in comps and g.feature_by_name(doc, n) is None]:
            raise SwError(f"rows[{i}]: no feature named {', '.join(repr(n) for n in missing)}.")
    existing = set(_config_names(doc))
    cm = SW.cast(doc.ConfigurationManager, "IConfigurationManager")
    active = lambda: SW.cast(cm.ActiveConfiguration, "IConfiguration").Name
    # SolidWorks copies the active configuration into a new one; start every new row from the configuration
    # that was active when the table was applied, not from the previous row's
    base = active()
    applied: list[str] = []
    try:
        for row in rows:
            name = str(row["config"]).strip()
            if name not in existing:
                if active() != base:
                    configurations(action="activate", name=base)
                configurations(action="add", name=name, description=row.get("description"))
                existing.add(name)
            elif row.get("description") is not None:
                SW.cast(doc.GetConfigurationByName(name), "IConfiguration").Description = str(row["description"])
            if row.get("dimensions"):
                set_dimensions(values={k: float(v) for k, v in row["dimensions"].items()}, configurations=[name])
            for act in ("suppress", "unsuppress"):
                if row.get(act):
                    feature_action(features=list(row[act]), action=act, configurations=[name])
            if row.get("properties"):
                custom_properties(set={k: str(v) for k, v in row["properties"].items()}, configuration=name)
            applied.append(name)
    except SwError as e:
        raise SwError(f"Row {name}: {e} " + (f"Rows applied before it: {', '.join(applied)}. " if applied else "")
                      + f"Correct the row and send it again{'; ' + name + ' exists by now and is updated then' if name in existing else ''}.") from None
    finally:
        if active() != base:
            configurations(action="activate", name=base)
    names = list(doc.GetConfigurationNames() or [])
    table = []
    for cfg in names:
        line: dict[str, Any] = {"config": cfg}
        for col in cols:
            d = SW.cast(doc.Parameter(col), "IDimension")
            v = _value_in(d, cfg)
            kind = d.GetType()
            line[col] = None if v is None else round(to_deg(v) if kind == C.swDimensionParamTypeDoubleAngular else (to_mm(v) if kind == C.swDimensionParamTypeDoubleLinear else v), 6)
        table.append(line)
    mismatch = []
    for row in rows:
        got = next(t for t in table if t["config"] == str(row["config"]).strip())
        mismatch += [f"{got['config']} {k}: {got[k]} instead of {v}" for k, v in (row.get("dimensions") or {}).items() if got.get(k) is None or abs(got[k] - float(v)) > 1e-6]
    if mismatch:
        raise SwError("The configurations did not take these values: " + "; ".join(mismatch))
    out: dict[str, Any] = {"active": base, "configurations": table}
    if csv_file:
        import csv

        with csv_file.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["config", *cols])
            for t in table:
                w.writerow([t["config"], *[t[c] for c in cols]])
        out["exported"] = str(csv_file)
    return out
