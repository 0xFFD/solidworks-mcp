"""Inspection and editing of the model: tree, topology, dimensions, physical properties, images."""

from __future__ import annotations

import difflib
import io
import math
import re
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Image
from pydantic import Field

from . import geometry as g
from . import heal, shapes, tables
from .com import SW, doc_kind, mm, to_deg, to_mm
from .errors import SwError
from .registry import DESTRUCTIVE, READ_ONLY, WRITES, app, tool
from .tools_features import _dispatch_array, _volume, feature_error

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
    for f in g.tree_features(doc):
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
    for f in g.tree_features(doc):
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
    limit: Annotated[int, Field(ge=1, le=2000, description="At most this many rows; count in the result is the number there are.")] = 200,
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
    limit: Annotated[int, Field(ge=1, le=2000, description="At most this many rows; count in the result is the number there are.")] = 200,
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


def _of_a_limit_mate(doc: Any, name: str) -> bool:
    f = g.feature_by_name(doc, name.split("@")[1]) if doc_kind(doc) == "assembly" and "@" in name else None
    return f is not None and "Limit" in f.GetTypeName2()


@tool(WRITES)
def set_dimensions(
    values: Annotated[dict[str, float] | None, Field(description="Full dimension name to new value: mm for lengths, degrees for angles, plain numbers for counts, e.g. {'D1@Boss-Extrude1': 12.5}.")] = None,
    configurations: Annotated[list[str] | None, Field(description="Only change these configurations (names from configurations()); default is all.")] = None,
    tolerances: Annotated[dict[str, dict[str, Any]] | None, Field(description=(
        "Tolerances to put on dimensions of the model, which drawings show and tolerance_stack reads, e.g. {'D1@Sketch1': {type: 'symmetric', "
        "plus: 0.2}, 'D2@Sketch1': {type: 'fit', hole: 'H7'}}; the same as tolerance in view_dimensions, type 'none' takes one away."))] = None,
) -> dict:
    """Change driving dimensions (in all configurations unless some are named) and rebuild, and set their tolerances."""
    doc = SW.active()
    C = SW.C
    if not values and not tolerances:
        raise SwError("Give values (new sizes), tolerances, or both.")
    values = values or {}
    where, names = _config_scope(doc, configurations, C.swSetValue_InAllConfigurations, C.swSetValue_InSpecificConfigurations)
    dims = {n: SW.cast(doc.Parameter(n), "IDimension") for n in [*values, *(tolerances or {})]}
    if missing := [n for n, d in dims.items() if d is None]:
        raise SwError(f"No dimension named {', '.join(repr(n) for n in missing)}. Use dimensions() to list them. Nothing was changed.")
    if below := [n for n, v in values.items() if v < 0 and dims[n].GetType() == C.swDimensionParamTypeDoubleAngular and _of_a_limit_mate(doc, n)]:
        raise SwError(f"SolidWorks ignores the sign of a limit angle: {below[0]} = {values[below[0]]:g} would put the parts where {-values[below[0]]:g} puts them. Nothing was changed. motion_range takes the part "
                      "to that side and back (drive={component, about, to}). To leave it there, delete the mate, turn the part to that side with edit_component and add the mate again with a positive angle, which "
                      "opens to the side where the part stands, and with the limits negated and swapped.")
    undo: list[Any] = []  # what puts the old tolerances back
    if tolerances:
        from .tools_drawing import _set_tolerances, _tolerance_spec

        try:
            _set_tolerances(doc, [(n, dims[n], _tolerance_spec(n, spec)) for n, spec in tolerances.items()], undo)
        except SwError as e:
            for back in reversed(undo):
                back()
            raise SwError(f"{e} Nothing was changed.") from None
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
            for back in reversed(undo):
                back()
            if before:
                SW.rebuild(doc)
            raise SwError(f"SolidWorks rejected {name} = {val}: {why}. Nothing was changed.")
        before += was
        changed[name] = val
    done: dict[str, Any] = {"changed": changed, **({"tolerances": tolerances} if tolerances else {})}
    if doc.SketchManager.ActiveSketch is not None:
        doc.GraphicsRedraw2()  # a rebuild would close the open sketch; it solves on its own
        return {**done, "note": "The open sketch was updated; features update when it is closed."}
    SW.rebuild(doc)
    out = {**done, "rebuild_errors": rebuild_errors(doc)}
    touched = sorted({n.split("@")[1] for n in values if "@" in n}) if doc_kind(doc) == "part" else []
    if plates := [n for n in touched if (f := g.feature_by_name(doc, n)) is not None and f.GetTypeName2() in ("EndCap", "Gusset")]:
        # their thickness is in the text of the cut list
        from .tools_weldment import describe_plates

        if notes := describe_plates(doc, *plates):
            out["note"] = " ".join(notes)
    return out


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
            g.pick_feature(doc, f)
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
            _show_configuration(doc, cfg)  # another one would be changed otherwise
            for n in names:
                comp = g.find_component(doc, n)
                comp.SetSuppression2(state)
                if g.is_suppressed(comp) != suppress:
                    why = f": its file is missing ({comp.GetPathName()})" if g.is_missing(comp) else ""
                    raise SwError(f"SolidWorks did not {'suppress' if suppress else 'unsuppress'} {n} in {cfg}{why}.")
            SW.rebuild(doc)
    finally:
        doc.ShowConfiguration2(start)


def _show_configuration(doc: Any, name: str) -> None:
    doc.ShowConfiguration2(name)
    if SW.cast(SW.cast(doc.ConfigurationManager, "IConfigurationManager").ActiveConfiguration, "IConfiguration").Name != name:
        raise SwError(f"SolidWorks could not activate the configuration '{name}'.")


def _config_names(doc: Any) -> list[str]:
    return list(doc.GetConfigurationNames() or [])


def _table_names(doc: Any, named: Iterable[str] = ()) -> list[str]:
    """The configurations that a table file lists: not those that SolidWorks derives for flat pattern views and SpeedPaks, which are
    no variants, unless they are named."""
    from .tools_doc import _parent_configuration

    return [n for n in _config_names(doc) if n in named or _parent_configuration(doc, n) == n]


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
        _show_configuration(doc, name)  # ShowConfiguration2 itself says False for the one that is active already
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


def _undo_marks(doc: Any) -> dict[str, Any]:
    """What tells that a step was taken back: names in the tree, the stamp that every change of the geometry moves (one of an
    annotation does not), the annotations as they are shown, and what a sketch being drawn, an assembly or a drawing has besides."""
    kind = doc_kind(doc)
    out: dict[str, Any] = {"names": [f.Name for f in g.iter_features(doc)], "stamp": doc.GetUpdateStamp()}
    if kind != "drawing":
        extension = SW.cast(doc.Extension, "IModelDocExtension")
        out["annotations"], out["annotation_views"] = _annotation_marks(extension.GetAnnotations()), extension.AnnotationViewCount
    if (sketch := SW.cast(doc.GetActiveSketch2(), "ISketch")) is not None:
        out["sketch"] = [len(sketch.GetSketchSegments() or ()), len(sketch.GetSketchPoints2() or ())]
    if kind == "assembly":
        out["names"] += [m.Name for m in g.mates(doc)]
        out["places"] = {c.Name2: [round(v, 9) for v in SW.cast(c.Transform2, "IMathTransform").ArrayData] for c in g.components(doc) if c.Transform2 is not None}
    elif kind == "drawing":
        drawing = SW.cast(doc, "IDrawingDoc")
        rows = [SW.cast(v, "IView") for sheet in drawing.GetViews() or () for v in sheet]
        out["views"] = [(v.Name, [round(x, 7) for x in v.GetOutline()]) for v in rows]
        out["annotations"] = {f"{name} in {v.Name}": place for v in rows for name, place in _annotation_marks(v.GetAnnotations()).items()}
        out["names"] += [v.Name for v in rows]
    out["names"] += out["annotations"]
    return out


def _annotation_marks(found: Any) -> dict[str, tuple]:
    """Where annotations are and whether they are shown, by their name and text: DetailItem1 'BREAK SHARP EDGES'."""
    out = {}
    for a in SW.cast_all(found or [], "IAnnotation"):
        data = SW.cast(a.GetDisplayData(), "IDisplayData")
        text = " ".join(data.GetTextAtIndex(i) or "" for i in range(data.GetTextCount() if data is not None else 0))
        out[f"{a.GetName()} '{text}'" if text else a.GetName()] = (a.Visible, [round(v, 7) for v in a.GetPosition() or ()])
    return out


@tool(DESTRUCTIVE)
def undo(steps: Annotated[int, Field(ge=1, le=50, description="How many steps to take back. A tool call can be several of them, or none: the result says what went.")] = 1) -> dict:
    """Undo the last operations in a part, or the last annotations in a drawing. SolidWorks keeps no step for a datum, a custom
    property, a new view, what is drawn in a sketch that is still open, nor for components, mates and moves in an assembly:
    undo then takes back what came before that, or nothing. A whole import made into features (convert_to_features) does not
    come back either, and deleting those features leaves nothing: go back to the saved file. Take those back with feature_action(action='delete'), modify_sketch
    or edit_component."""
    doc = SW.active()
    before = _undo_marks(doc)
    doc.EditUndo2(steps)
    now = _undo_marks(doc)
    last = SW.cast(doc.FeatureByPositionReverse(0), "IFeature")
    out: dict[str, Any] = {"steps_asked": steps, "last_feature": last.Name if last else None}
    if gone := [n for n in before["names"] if n not in now["names"]]:
        out["removed"] = gone
    if back := [n for n in now["names"] if n not in before["names"]]:
        out["restored"] = back
    if now == before:
        out["warning"] = ("Nothing changed in the tree, the geometry, the places of components, the views or the annotations. SolidWorks probably keeps no undo step for what was done "
                          "last: look before you undo again, as that can take back something older. Delete it with feature_action(action='delete') or modify_sketch, or set it back.")
    return out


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
    out: dict[str, Any] = {}
    found, hidden, envelopes, warnings = _visible_bodies(doc, out)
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


def _visible_bodies(doc: Any, out: dict[str, Any], assembled: bool = True) -> tuple[list[tuple[Any, g.Placement | None]], list[str], list[str], list[str]]:
    """The bodies that are shown, each with the place of its component (where the mates hold it, or else where an exploded view
    shows it); what is hidden, the envelopes, and warnings about components that are missing, which `out` names."""
    kind = doc_kind(doc)
    hidden: list[str] = []
    envelopes: list[str] = []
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
                xf = g.Placement(c, assembled=assembled)
                found += [(b, xf) for b in solid_and_sheet]
    else:
        raise SwError("Bounding box needs a part or assembly.")
    return found, hidden, envelopes, warnings


def _spans(bodies: list[tuple[Any, g.Placement | None]], way: list[float]) -> list[tuple[float, float]]:
    """From where to where (m) the bodies reach along a direction, those that touch or overlap as one."""
    out: list[tuple[float, float]] = []
    for b, xf in bodies:
        along = [sum(r * v for r, v in zip(xf.R[j], way)) for j in range(3)] if xf else way  # the direction in the body's coordinates
        ends = []
        for sign in (-1.0, 1.0):
            found, *p = b.GetExtremePoint(*(sign * v for v in along))
            if found:
                ends.append(sum(a * v for a, v in zip(xf.point(p) if xf else p, way)))
        if len(ends) == 2:
            out.append((ends[0], ends[1]))
    merged: list[tuple[float, float]] = []
    for lo, hi in sorted(out):
        if merged and lo <= merged[-1][1] + 1e-7:
            merged[-1] = merged[-1][0], max(merged[-1][1], hi)
        else:
            merged.append((lo, hi))
    return merged


@tool(READ_ONLY)
def check_geometry() -> dict:
    """Validate the bodies, hidden ones included, and the rebuild state. Run before release or export, and after an import.
    Faults such as bad faces or self-intersections come in words with their place ('face@x,y,z'). Surface bodies are listed
    with their openings, as edges for fill_surface or surface(kind='untrim'). Of an import `gaps` names the edges whose faces
    do not meet, the widest first; one that brought open surfaces and no solid is not ok, and `hint` tells of those beside a solid."""
    doc = SW.active("part")
    solids, surfaces, sound, more = heal.report(doc)
    errs = rebuild_errors(doc)
    return {"ok": sound and not errs, "solid_bodies": len(solids), "bodies": solids, **({"surfaces": surfaces} if surfaces else {}), "rebuild_errors": errs, **more}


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


def crop_box(im: Any, width: int, height: int, margin: float = 0.06) -> tuple[int, int, int, int]:
    """The part of a capture with the rendered model in it, in the proportions of width x height.

    SolidWorks' zoom to fit also frames hidden reference geometry, so a model away from the origin ends up
    small and off-centre. The background is a vertical gradient, so a pixel unlike both edge pixels of its
    row belongs to the model; a carbon part is hardly lighter than the dark end of the gradient, so little counts.
    """
    from PIL import ImageChops

    w, h = im.size
    left = im.crop((0, 0, 1, h)).resize((w, h))
    right = im.crop((w - 1, 0, w, h)).resize((w, h))
    diff = ImageChops.darker(ImageChops.difference(im, left), ImageChops.difference(im, right)).convert("L")
    box = diff.point(lambda v: 255 if v > 4 else 0).getbbox()
    if box is None:
        return 0, 0, w, h
    x0, y0, x1, y1 = box
    cw, ch = (x1 - x0) * (1 + 2 * margin), (y1 - y0) * (1 + 2 * margin)
    aspect = width / height
    cw, ch = max(cw, ch * aspect), max(ch, cw / aspect)
    if cw > w or ch > h:  # the model already fills the frame
        cw, ch = (w, w / aspect) if w / aspect <= h else (h * aspect, h)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    ax = min(max(cx - cw / 2, 0), w - cw)
    ay = min(max(cy - ch / 2, 0), h - ch)
    return round(ax), round(ay), round(ax + cw), round(ay + ch)


def fit_crop(im: Any, width: int, height: int, margin: float = 0.06) -> Any:
    """Crop a capture to the rendered model and scale it to width x height."""
    from PIL import Image as PILImage

    return im.crop(crop_box(im, width, height, margin)).resize((width, height), PILImage.LANCZOS)


def _section_data(doc: Any, plane: str, offset: float, flip: bool) -> Any:
    """What a picture is to be cut open with, checked before anything changes."""
    if doc_kind(doc) == "drawing":
        raise SwError("section is for pictures of parts and assemblies. In a drawing use section_view.")
    views = SW.cast(doc.ModelViewManager, "IModelViewManager")
    if views.GetSectionViewData("") is not None:
        raise SwError("A section view is already open in the SolidWorks window, and it would be lost. Close it there first, or take the picture without section: it shows the open one.")
    r = g.resolve(doc, plane)
    if r.kind == "face" and SW.cast(r.obj.GetSurface(), "ISurface").IsPlane():
        at, way = list(r.obj.GetClosestPointOn(0.0, 0.0, 0.0))[:3], list(r.obj.Normal)[:3]
    elif r.kind == "feature" and r.obj.GetTypeName2() == "RefPlane":
        frame = list(SW.cast(SW.cast(r.obj.GetSpecificFeature2(), "IRefPlane").Transform, "IMathTransform").ArrayData)
        at, way = frame[9:12], frame[6:9]
    else:
        raise SwError(f"section needs a plane or a flat face; {plane} is neither.")
    if comp := r.component or g.component_of(plane):
        put = g.Placement(g.find_component(doc, comp))
        at, way = put.point(at), put.direction(way)
    # SolidWorks answers that it cut the model when it did not: the plane has to pass through a body as it is shown
    start = sum(a * n for a, n in zip(at, way))
    spans = [(to_mm(lo - start), to_mm(hi - start)) for lo, hi in _spans(_visible_bodies(doc, {}, assembled=False)[0], way)]
    if not any(lo + 1e-4 < offset < hi - 1e-4 for lo, hi in spans):
        raise SwError(f"{plane}{f' moved by {offset:g} mm' if offset else ''} does not cut the model, " + ("which has no visible bodies." if not spans else
                      f"which lies from {', '.join(f'{lo:.4g} to {hi:.4g} mm' for lo, hi in spans[:6])} along its normal: give section_offset a value between them."))
    d = SW.cast(views.CreateSectionViewData(), "ISectionViewData")
    d.FirstPlane = r.obj
    d.FirstOffset = mm(offset)
    d.FirstReverseDirection = flip
    d.ShowSectionCap = True
    d.Redraw = True  # CreateSectionView then tells whether the plane cuts anything
    d.GraphicsOnlySection = False  # that kind cannot be taken away again: RemoveSectionView returns False for it
    return d


@contextmanager
def _cut_open(doc: Any, cut: Any, plane: str | None) -> Iterator[None]:
    """The section view for as long as the picture takes; nothing without `cut`."""
    if cut is None:
        yield
        return
    views = SW.cast(doc.ModelViewManager, "IModelViewManager")
    try:
        if not views.CreateSectionView(cut):
            raise SwError(f"SolidWorks could not cut the model open along {plane}.")
        yield
    finally:
        if views.GetSectionViewData("") is not None:
            views.RemoveSectionView()
        doc.GraphicsRedraw2()
        if views.GetSectionViewData("") is not None:
            raise SwError("SolidWorks did not take the section view away again. The model is unchanged; switch it off with View > Display > Section View.")


@tool(READ_ONLY, changes=lambda a: a["save_as"] is not None)
def screenshot(
    view: Annotated[Literal["current", "isometric", "trimetric", "dimetric", "front", "back", "top", "bottom", "left", "right"], Field(description="Standard view orientation.")] = "isometric",
    width: Annotated[int, Field(ge=200, le=2400, description="Width of the picture in pixels.")] = 1000,
    height: Annotated[int, Field(ge=200, le=2400, description="Height of the picture in pixels.")] = 700,
    zoom_to_fit: Annotated[bool, Field(description="Fit the whole model into the picture; false keeps the zoom and place of the view.")] = True,
    clean: Annotated[bool, Field(description="Hide planes, axes, origins and sketches for the capture (restored afterwards).")] = True,
    save_as: Annotated[str | None, Field(description="Also save the PNG to this path.")] = None,
    labels: Annotated[Literal["faces", "holes", "components"] | list[str] | None, Field(description=(
        "Number things in the picture; `labels` in the result says what each number is. 'faces' or 'holes' of a part, 'components' of an "
        "assembly, or a list of references, e.g. ['face@10,0,5', 'comp:Bolt-1']. What is hidden from this side gets no number."))] = None,
    section: Annotated[str | None, Field(description=(
        "Cut a part or assembly open for this picture only, to look inside: a plane or flat face, e.g. 'plane:Front'. The model stays as it is."))] = None,
    section_offset: Annotated[float, Field(description="section: move the cut this far along the plane's normal, mm.")] = 0.0,
    section_flip: Annotated[bool, Field(description="section: keep the other side.")] = False,
) -> list:
    """Image of the active document as SolidWorks shows it, to check the model visually. To learn what something in the
    picture is, number it with labels, or give its pixel to selection(action='pick'). To see wall thickness, blind
    holes and fits inside, cut it open with section='plane:Front'. The SolidWorks window keeps the view
    of the picture; to see what the user sees there, without changing it, use view='current', zoom_to_fit=false, clean=false."""
    from PIL import Image as PILImage

    from . import tools_select as sel

    if section is None and (section_offset or section_flip):
        raise SwError("section_offset and section_flip need section, e.g. section='plane:Front'.")
    if section and labels:
        raise SwError("labels cannot be placed in a picture that is cut open. Take two pictures: one with section, one with labels.")
    a = app()
    doc = SW.active()
    cut = _section_data(doc, section, section_offset, section_flip) if section else None
    save_to, said = None, []
    if save_as:
        save_to = a.path(save_as, suffixes=(".png",))
        if doc_kind(doc) == "drawing":  # a picture of a sheet that leaves as a file is an export of the drawing
            from .tools_doc import export_marking

            said = export_marking(doc, ".png", all_sheets=False)[1]
    wanted = sel.wanted_labels(doc, labels) if labels else []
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
        with _cut_open(doc, cut, section):
            captured = doc.SaveBMP(str(bmp), width * k, height * k)
    finally:
        if hide_was is not None:
            ext.SetUserPreferenceToggle(C.swViewDisplayHideAllTypes, 0, hide_was)
            doc.GraphicsRedraw2()
    if not captured or not bmp.exists():
        raise SwError("SolidWorks could not capture the view.")
    try:
        im = PILImage.open(bmp).convert("RGB")
        captured_size, box = im.size, (0, 0, *im.size)
        if model:
            box = crop_box(im, width, height, margin=0.02 if doc_kind(doc) == "drawing" else 0.06)
            im = im.crop(box).resize((width, height), PILImage.LANCZOS)
        picture = sel.remember(doc, captured_size, box, im.size, cut is not None)
        numbered = {}
        if labels:
            if picture is None:
                raise SwError(sel.WHY_NOT)
            picture.window = sel.window_size(doc, shots)
            numbered = sel.put_labels(doc, picture, im, wanted)
        buf = io.BytesIO()
        im.save(buf, "PNG", optimize=True)
    finally:
        bmp.unlink(missing_ok=True)
    meta: dict[str, Any] = {"document": doc.GetTitle(), "view": view, "size": [im.width, im.height], **numbered}
    if section:
        meta["section"] = {"plane": section, "offset": section_offset, **({"flipped": True} if section_flip else {})}
    if save_to:
        replaced = save_to.exists()
        save_to.write_bytes(buf.getvalue())
        meta["saved"] = str(save_to)
        if replaced:
            meta["replaced"] = True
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


def _check_stack(contributors: list[dict[str, Any]], requirement: dict[str, float] | None, expression: str | None, measured: bool = False) -> tuple[float, float] | None:
    """Refuse keys the stack would not read (a misspelt limit would make every check pass), and give the limits. `measured`:
    the result is taken from the model."""
    for i, ct in enumerate(contributors):
        kind = next((k for k in _STACK_KEYS if k in ct), None)
        if kind is None:
            raise SwError(f"contributors[{i}] needs dimension, nominal or gdt.")
        if extra := sorted(set(ct) - _STACK_COMMON - _STACK_KEYS[kind]):
            raise SwError(f"contributors[{i}]: a {kind} contributor has no {', '.join(extra)}; it takes "
                          f"{', '.join(sorted(_STACK_KEYS[kind]))} and {', '.join(sorted(_STACK_COMMON))}.")
        if expression and ("angle" in ct or int(ct.get("direction", 1)) != 1):
            raise SwError(f"contributors[{i}]: with an expression the formula alone says how a contributor counts, so its "
                          f"{'angle' if 'angle' in ct else 'direction'} would not be read; write it into the expression ('a - b', 'a * cos(radians(30))') and leave it out here.")
        if str(ct.get("distribution", "normal")).lower() not in ("normal", "uniform"):
            raise SwError(f"contributors[{i}]: distribution must be normal or uniform.")
        if not (expression or measured) and str(ct.get("distribution", "normal")).lower() != "normal":
            raise SwError(f"contributors[{i}]: distribution {ct['distribution']} counts only with an expression or result, whose simulation draws from it. "
                          "Give the chain as one ('a - b', with a name for each contributor), or leave distribution out.")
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


def check_unit(ct: dict[str, Any], label: str, unit: str, where: str) -> None:
    """Refuse a unit that is not the one the contributor is read in: its limits would be taken for something else."""
    if str(ct.get("unit", unit)).strip().lower() != unit.strip().lower():
        raise SwError(f"{where}: {label} counts in {unit}, not '{ct['unit']}'; give its values in {unit} and leave unit out.")


def _read_contributor(i: int, ct: dict[str, Any], holder: list, expression: str | None = None, into: str = "mm", measured: bool = False) -> tuple[dict[str, Any], tuple[float, float, float, float]]:
    """A contributor as a row of the answer, and as nominal, plus, minus and sensitivity. `into` is the unit of the result,
    `measured` says that this is taken from the model."""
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
    check_unit(ct, label, unit, f"contributors[{i}]")
    if unit.strip().lower() != into and not expression and "sensitivity" not in ct:
        names = {"deg": "an angle", "mm": "a length"}
        bare = "nominal" in ct and "unit" not in ct
        raise SwError(f"contributors[{i}]: {label} is {names.get(unit.strip().lower(), f'a {unit}')}, not {names[into]}: give {f'unit: {into!r} if it is {names[into]}, or ' if bare else ''}its sensitivity "
                      f"({into} of result per {unit}{'; for a zone on a face L mm long that is 57.3 / L' if 'gdt' in ct and into == 'deg' else ''})"
                      f"{'' if measured else ', or an expression that uses it'}.")
    row = {"name": label, "direction": d, "nominal": round(nominal, 4), "plus": round(plus, 4), "minus": round(minus, 4)}
    if plus < 0 or minus < 0:  # both on one side of nominal
        row["lower"], row["upper"] = -row["minus"], row["plus"]
    if unit != "mm" or into != "mm":
        row["unit"] = unit
    if sens != d:
        row["sensitivity"] = round(sens, 6)
    return row, (nominal, plus, minus, sens)


@tool(READ_ONLY, changes=lambda a: a["result"] is not None)
def tolerance_stack(
    contributors: Annotated[list[dict[str, Any]], Field(min_length=1, description=(
        "The chain, each {dimension: 'D1@Sketch1', direction: 1 | -1} (nominal and tolerance read from the model, fits such as "
        "H7 included; set tolerances with set_dimensions, or give plus and minus here), {nominal, plus, minus, direction} in mm (minus as a positive number; "
        "limits that lie both above or both below nominal: lower and upper, the deviations with their sign, instead), or a "
        "geometric tolerance {gdt: 'position' | 'profile' | 'runout' | 'concentricity' | 'symmetry' | 'flatness' | ..., "
        "tolerance: zone mm, bonus: extra zone at MMC mm, direction} (counted as +/- half the zone about nominal). "
        "direction is +1 where the contributor adds to the result and -1 where it takes away. For 2D and 3D stacks give "
        "angle: degrees between the contributor and the result's direction (it counts cos(angle)), or sensitivity: the "
        "partial derivative of the result with respect to the contributor (it replaces direction). An angular dimension is "
        "in degrees and needs sensitivity (mm per degree) or an expression."))],
    requirement: Annotated[dict[str, float] | None, Field(description="Allowed result {min, max} in mm (e.g. a clearance; deg for result value 'angle'), to check against.")] = None,
    expression: Annotated[str | None, Field(description=(
        "Non-linear result as a formula of the contributors' names, e.g. 'L * cos(radians(theta)) - gap' (numbers, + - * / **, "
        "sin cos tan asin acos atan atan2 sqrt hypot radians degrees exp log abs min max, pi). Each contributor then needs a "
        "name, and may give distribution 'normal' (band = +/-3 sigma) or 'uniform'; sensitivities come from the formula and a "
        "Monte Carlo simulation is added. A position tolerance whose MMC bonus grows with the hole: 'edge + u * (0.2 + hole - 10) / 2 - "
        "hole / 2' for a zone of 0.2 at a smallest hole of 10, with u: {nominal: 0, plus: 1}."))] = None,
    samples: Annotated[int, Field(ge=1000, le=200000, description="expression, result: Monte Carlo samples.")] = 20000,
    result: Annotated[dict[str, Any] | None, Field(description=(
        "Take the result from the active part or assembly instead of adding up a chain: {between: [ref, ref], value: 'distance' (default) | "
        "'center_distance' | 'angle' | 'dx' | 'dy' | 'dz'}. Each contributor's dimension (a part's as 'D1@Sketch1@Bracket-1' in an assembly; no "
        "direction, angle or sensitivity) is moved to its limits, the model rebuilt and the gap measured, two rebuilds a dimension, one a limit mate and four "
        "more; then everything is put back. between takes flat and round faces, straight edges, corners (vertex@x,y,z), planes, axes and points. "
        "For an 'angle' the other contributors are in degrees (unit: 'deg') or have a sensitivity (deg per mm). A limit mate counts at the value it "
        "has now, unless its dimension is a contributor too (lower and upper to the ends of its range)."))] = None,
) -> dict:
    """Tolerance stack-up: worst case and RSS (statistical) limits of a result such as a clearance, gap, edge
    distance or fastener grip, checked against the requirement. One-dimensional chains add the contributors;
    2D and 3D stacks are linearised with each contributor's angle or sensitivity, and position, profile and other
    geometric tolerances (with MMC bonus) count as their zones. With an expression the result can be any formula of
    the contributors (linkages, angles, radii): sensitivities are derived from it and a Monte Carlo run gives the
    spread and the fraction inside the requirement; worst_case is then the range found by a numerical search over all
    contributors within their limits. With result the model gives the sensitivities itself, through its sketches, angles, mates
    and equations, and worst_case_measured is the gap measured with every dimension at its worst limit at once. The model comes
    back as it was (restored: true; false names what did not), though SolidWorks then counts it as changed; all instances of a part move together."""
    limits = _check_stack(contributors, requirement, expression, result is not None)
    holder: list = []
    if result is not None:
        if expression:
            raise SwError("Give expression (a formula) or result (measured on the model), not both.")
        from .stack_model import stack

        return stack(SW.active(), contributors, lambda i, ct, unit: _read_contributor(i, ct, holder, into=unit, measured=True), result, limits, samples)
    rows, chain = [], []
    for i, ct in enumerate(contributors):
        row, term = _read_contributor(i, ct, holder, expression)
        rows.append(row)
        chain.append(term)

    def band(v: tuple[float, float]) -> list[float]:
        return [round(x, 4) + 0.0 for x in v]

    warnings = []
    if untoleranced := [str(ct.get("name") or r["name"]) for ct, r in zip(contributors, rows) if r["plus"] == -r["minus"]]:
        warnings.append(f"No tolerance on {', '.join(untoleranced)}; they count as exact.")
    if expression:
        names = [str(ct.get("name") or "") for ct in contributors]
        if not all(n.isidentifier() for n in names) or len(set(names)) != len(names):
            raise SwError("With an expression every contributor needs its own name (letters, digits and _), used in the formula.")
        if other := [f"{n} ({r['unit']})" for n, r in zip(names, rows) if r.get("unit", "mm") not in ("mm", "deg", "count")]:
            warnings.append(f"The formula takes the numbers of {', '.join(other)} as they are given, without converting them.")
        dists = [str(ct.get("distribution", "normal")).lower() for ct in contributors]
        if any(d not in ("normal", "uniform") for d in dists):
            raise SwError("distribution must be normal or uniform.")
        fs = shapes.formula_stack(expression, {n: (c[0], c[1], c[2], d) for n, c, d in zip(names, chain, dists)}, samples, 1, limits)
        for row, n in zip(rows, names):
            row["name"] = n
            if abs(row.get("sensitivity", got := fs["sensitivity"][n]) - got) > 1e-3 * max(1.0, abs(got)):
                warnings.append(f"The sensitivity given for {n} is not used: the expression has {got:.6g} for it.")
            row["sensitivity"] = round(got, 6)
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


# ------------------------------------------------------------------------------------------------ tables of configurations

_BOM_SOURCES = {"$D": "swBOMPartNumber_DocumentName", "$C": "swBOMPartNumber_ConfigurationName", "$P": "swBOMPartNumber_ParentName"}  # in design tables: the name of the document, the configuration or its parent


def _configuration(doc: Any, name: str) -> Any:
    return SW.cast(doc.GetConfigurationByName(name), "IConfiguration")


def _shown(d: Any, value: float | None, digits: int = 6) -> float | None:
    """A dimension's value in mm, degrees or as a count."""
    if value is None:
        return None
    kind, C = d.GetType(), SW.C
    return round(to_deg(value) if kind == C.swDimensionParamTypeDoubleAngular else (to_mm(value) if kind == C.swDimensionParamTypeDoubleLinear else value), digits)


def _is_length(doc: Any, column: tables.Column) -> bool:
    return column.kind == "dimension" and SW.cast(doc.Parameter(column.name), "IDimension").GetType() == SW.C.swDimensionParamTypeDoubleLinear


def _component_names(doc: Any) -> list[str]:
    """An assembly's own components, without those inside its sub-assemblies."""
    return [n for c in g.components(doc) if "/" not in (n := c.Name2)] if doc_kind(doc) == "assembly" else []


def _cell_reader(doc: Any, column: tables.Column, digits: int = 6) -> Callable[[str], Any]:
    """How the value of a table column is read in a configuration: a dimension in mm or degrees, S or U for a state, text for
    the rest, None where nothing is set."""
    C, name, kind = SW.C, column.name, column.kind
    if kind == "dimension":
        d = SW.cast(doc.Parameter(name), "IDimension")
        return lambda c: _shown(d, _value_in(d, c), digits)
    if kind == "state":
        f = g.feature_by_name(doc, name)
        return lambda c: "S" if any(f.IsSuppressed2(C.swSpecifyConfiguration, _name_array([c])) or []) else "U"
    if kind == "component":
        return lambda c: "S" if _configuration(doc, c).GetComponentSuppressionState(name) else "U"
    if kind == "property":
        from .tools_doc import keeping_configuration

        def text(c: str) -> str | None:
            with keeping_configuration(doc):
                return SW.cast(doc.Extension.CustomPropertyManager(c), "ICustomPropertyManager").Get6(name, False)[1] or None

        return text
    if kind == "material":
        def material(c: str) -> str | None:
            got = SW.part(doc).GetMaterialPropertyName2(c)
            name_, library = got if isinstance(got, tuple) else (got, "")
            return f"{library}:{name_}" if name_ else None

        return material
    if kind == "description":
        return lambda c: _configuration(doc, c).Description or None
    if kind == "parent":
        return lambda c: SW.cast(cfg.GetParent(), "IConfiguration").Name if (cfg := _configuration(doc, c)).IsDerived() else None
    sources = {getattr(C, constant): word for word, constant in _BOM_SOURCES.items()}

    def part_number(c: str) -> str | None:
        cfg = _configuration(doc, c)
        return sources.get(cfg.BOMPartNoSource) or cfg.AlternateName or None

    return part_number


def _set_part_number(doc: Any, configuration: str, text: str) -> None:
    """The part number a configuration has in a BOM: a text of its own, or $D, $C or $P (see _BOM_SOURCES)."""
    cfg, source = _configuration(doc, configuration), _BOM_SOURCES.get(text.upper())
    cfg.BOMPartNoSource = getattr(SW.C, source or "swBOMPartNumber_UserSpecified")  # first: any other source empties the text
    if source is None:
        cfg.AlternateName = text
        cfg.UseAlternateNameInBOM = True
    got = _cell_reader(doc, tables.Column("part_number"))(configuration)
    if got != (text.upper() if source else text):
        raise SwError(f"SolidWorks did not take the part number '{text}'; it is {got!r}.")


def _material(text: str) -> str:
    """'library:name' of a material given that way or by its name alone."""
    from .tools_doc import materials

    library, _, name = (x.strip().lower() for x in text.rpartition(":"))
    hits = [m for m in materials() if (m["name"] or "").lower() == name and library in ("", m["database"].lower())]
    if not hits:
        raise SwError(f"no material '{text}'; write 'library:name' with the names list_materials shows")
    return f"{hits[0]['database']}:{hits[0]['name']}"


def _model_column(doc: Any, column: tables.Column, seen: dict[str, list[str]] | None = None) -> tables.Column:
    """A column of a table file under the name the model has for what it drives. `seen` keeps the names in the model from one
    column to the next: to list them, the whole tree is read."""
    seen = {} if seen is None else seen

    def there(what: str, read: Callable[[], list[str]]) -> list[str]:
        if what not in seen:
            seen[what] = read()
        return seen[what]

    def named(names: list[str], what: str) -> SwError:
        listed = f"{', '.join(names[:30])}{', ...' if len(names) > 30 else ''}"
        return SwError(f"the model has no such {what}. It has: {listed}" if names else f"the model has no {what}s")

    name, kind = column.name, column.kind
    if kind == "dimension":
        if doc.Parameter(name) is None:
            names = there("dimensions", lambda: _driving_dimensions(doc))
            name = next((n for n in names if n.lower() == name.lower()), None)
            if name is None:
                raise named(names, "dimension")
        if SW.cast(doc.Parameter(name), "IDimension").DrivenState == SW.C.swDimensionDriven:
            raise SwError("this is a driven (reference) dimension, which follows the others")
        return tables.Column("dimension", name)
    if kind == "state":
        parts = there("components", lambda: _component_names(doc))
        instance = re.sub(r"<(\d+)>$", r"-\1", name).lower()  # SolidWorks writes Bolt<1> there for Bolt-1
        if part := next((n for n in parts if n.lower() == instance), None):
            return tables.Column("component", part)
        if g.feature_by_name(doc, name) is None:
            mates = lambda: [m.Name for m in g.mates(doc)] if doc_kind(doc) == "assembly" else []
            names = there("features", lambda: [f.Name for f in g.tree_features(doc) if f.GetTypeName2() not in _HIDDEN_TYPES] + mates())
            name = next((n for n in names if n.lower() == column.name.lower()), None)
            if name is None:
                raise named([*(re.sub(r"-(\d+)$", r"<\1>", p) for p in parts), *names], "feature")
        return tables.Column("state", name)
    if kind == "material" and doc_kind(doc) != "part":
        raise SwError("only a part has a material of its own")
    return tables.Column(kind, _file_stem(doc) if kind == "material" else name)


def _file_stem(doc: Any) -> str:
    return re.sub(r"\.(sldprt|sldasm)$", "", doc.GetTitle(), flags=re.I)


def _driving_dimensions(doc: Any) -> list[str]:
    """The dimensions a table can drive, as 'D1@Sketch1': neither driven ones nor those an equation sets."""
    mgr = SW.cast(doc.GetEquationMgr(), "IEquationMgr")
    computed = {mgr.Equation(i).partition("=")[0].strip().strip('"').lower() for i in range(mgr.GetCount())} if mgr is not None else set()
    names = dict.fromkeys("@".join(d["name"].split("@")[:2]) for rows in dimensions()["dimensions"].values() for d in rows if not d.get("driven"))
    return [n for n in names if n.lower() not in computed and doc.Parameter(n) is not None]


def _table_unit(doc: Any, given: str | None, stated: str | None = None, file: tables.Table | None = None) -> str:
    """The unit of the lengths in a table file: the one given, the one the file states, or the document's own. Whether a `file`
    that is read means the document's unit is asked when it names another one, and when it names none beside a model that is not in mm."""
    from .tools_doc import _MESH_UNITS

    if given and stated and given != stated:
        raise SwError(f"The file says that its lengths are in {tables.UNIT_NAMES[stated]}, not {tables.UNIT_NAMES[given]}. Leave units out, or correct the text in A1.")
    if unit := given or stated:
        return unit
    code = SW.cast(doc.Extension, "IModelDocExtension").GetUserPreferenceInteger(SW.C.swUnitsLinear, 0)
    own = next((u for u, constant in _MESH_UNITS.items() if getattr(SW.C, constant) == code), None)
    if file is None or (set(file.named) == {own} if file.named else own == "mm"):
        return own or "mm"
    model = f"The model is {f'in {tables.UNIT_NAMES[own]}' if own else 'not in millimetres'}"
    if file.named:
        usable = [u for u in file.named if u in tables.UNITS]
        raise SwError(f"{model}, and in {file.path.name} {'; '.join(file.named.values())}. " + (
            f"Say what its lengths are in: units={' or units='.join(repr(u) for u in dict.fromkeys([*usable, own or 'mm']))}." if usable
            else "Convert its lengths to mm, cm, m, in or ft and pass that as units."))
    if file.exported:
        raise SwError(f"{model}, and the file does not say what its lengths are in. Those that export_csv wrote are in mm: pass units='mm' for one of them.")
    raise SwError(f"{model}, and the file does not say what its lengths are in. Pass units, e.g. units='{own or 'mm'}'.")


def _planned(doc: Any, table: tables.Table, units: str | None) -> tuple[list[tables.Column], dict[str, dict[tables.Column, Any]], str | None]:
    """What a table file asks for in terms of the model: its columns, the values by configuration with lengths in mm, and the
    unit the file has them in (None without any). Whatever does not fit the model is refused together, before anything is changed."""
    columns, bad, seen = {}, [], {}
    drives: dict[Any, str] = {}  # what a column sets in the model: D1@Boss and D1@Boss@Bracket.Part are one dimension
    for column, letter in table.columns.items():
        try:
            own = _model_column(doc, column, seen)
        except SwError as e:
            bad.append(f"Column {letter}, {column.header}: {e}.")
            continue
        key = SW.cast(doc.Parameter(own.name), "IDimension").FullName if own.kind == "dimension" else own
        if (other := drives.setdefault(key, letter)) != letter:
            bad.append(f"Column {letter}, {column.header}: column {other} sets the same in the model; keep one of them.")
        columns[column] = own
    known = _config_names(doc)
    folded = {n.lower(): n for n in known}
    numbered = {int(n): n for n in known if re.fullmatch(r"[+-]?\d{1,15}", n) and n not in table.rows}
    lengths = {c for c, own in columns.items() if _is_length(doc, own)}
    unit = _table_unit(doc, units, table.unit, file=table) if lengths else None
    counts = {c for c, own in columns.items() if c.kind == "dimension" and SW.cast(doc.Parameter(own.name), "IDimension").GetType() == SW.C.swDimensionParamTypeInteger}
    materials_now = {_cell_reader(doc, own)(n) for own in columns.values() if own.kind == "material" for n in known}
    wanted: dict[str, dict[tables.Column, Any]] = {}
    for name, cells in table.rows.items():
        if folded.get(name.lower(), name) != name and name not in known:
            bad.append(f"A{table.lines[name]}: '{name}' and the model's '{folded[name.lower()]}' differ only in capitals; write it as in the model.")
        elif name not in known and table.path.suffix.lower() == ".csv" and re.fullmatch(r"[+-]?\d{1,15}", name) and (twin := numbered.get(int(name))):
            bad.append(f"A{table.lines[name]}: '{name}' is what Excel makes of the model's '{twin}' when it saves a .csv file. Write the names as in the model with a text editor, or keep the family in an .xlsx file (save_as).")
        row = wanted.setdefault(name, {})
        for column, value in cells.items():
            if column not in columns:
                continue
            if column in lengths:
                value *= tables.UNITS[unit]
            elif column in counts and not value.is_integer():
                bad.append(f"{table.cell(name, column)}: {column.name} is a number of instances, not {value:g}.")
            elif column.kind == "material" and value not in materials_now:
                try:
                    value = _material(value)
                except SwError as e:
                    bad.append(f"{table.cell(name, column)}: {e}.")
            row[columns[column]] = value
    if bad:
        raise SwError(f"{table.path.name} does not fit this model, and nothing was changed. " + " ".join(bad[:12]) + (f" And {len(bad) - 12} more." if len(bad) > 12 else ""))
    return list(columns.values()), wanted, unit


def _differences(doc: Any, wanted: dict[str, dict[tables.Column, Any]], configurations: Iterable[str]) -> list[tuple[str, tables.Column, Any]]:
    """Where these configurations differ from what is wanted: name, column and the value in the model."""
    readers = {c: _cell_reader(doc, c) for c in dict.fromkeys(c for cells in wanted.values() for c in cells)}
    return [(n, c, got) for n in configurations for c, v in wanted[n].items() if not tables.same(c.kind, got := readers[c](n), v)]


def _table_row(name: str, cells: dict[tables.Column, Any]) -> dict[str, Any]:
    """Cells of a table file as a row of configuration_table."""
    row: dict[str, Any] = {"config": name}
    for column, value in cells.items():
        if column.kind == "dimension":
            row.setdefault("dimensions", {})[column.name] = value
        elif column.kind in ("state", "component"):
            row.setdefault("suppress" if value == "S" else "unsuppress", []).append(column.name)
        elif column.kind == "property":
            row.setdefault("properties", {})[column.name] = value
        else:
            row[column.kind] = value
    return row


def _row_columns(doc: Any, rows: list[dict[str, Any]]) -> list[tables.Column]:
    """What rows of configuration_table drive, as columns of a table file."""
    out: dict[tables.Column, None] = {}
    parts = _component_names(doc)
    for row in rows:
        out |= dict.fromkeys(tables.Column(k, _file_stem(doc) if k == "material" else "") for k in ("description", "part_number", "parent", "material") if row.get(k))
        out |= dict.fromkeys(tables.Column("dimension", n) for n in row.get("dimensions") or {})
        out |= dict.fromkeys(tables.Column("component" if n in parts else "state", n) for k in ("suppress", "unsuppress") for n in row.get(k) or [])
        out |= dict.fromkeys(tables.Column("property", n) for n in row.get("properties") or {})
    return list(out)


def _kept_columns(doc: Any, path: Any, coming: Iterable[str]) -> dict[tables.Column, bool]:
    """The columns of a table file that is going to be replaced, as the model has them, and whether they hold values. What is
    neither in the model nor among the configurations about to be made would be lost with the file, and is refused."""
    try:
        old = tables.read_table(path, blank=True)
    except SwError as e:
        raise SwError(f"{path} was not replaced, because what it holds cannot be told. {e} Nothing was changed; save under another name.") from None
    there = {n.lower() for n in (*_config_names(doc), *coming)}
    own, seen, lost = {}, {}, [f"the row {n}" for n, cells in old.rows.items() if cells and n.lower() not in there]
    for column, letter in old.columns.items():
        filled = any(column in cells for cells in old.rows.values())
        try:
            named = _model_column(doc, column, seen)
            own[named] = filled or own.get(named, False)
        except SwError:
            if filled:
                lost.append(f"column {letter}, {column.header}")
    if lost:
        raise SwError(f"{path} holds values that this model does not have: {', '.join(lost[:12])}{', ...' if len(lost) > 12 else ''}. Nothing was changed. Apply the file "
                      "with from_file first, delete there what is no longer wanted, or save under another name.")
    return own


def _idle_mates(doc: Any) -> dict[tables.Column, set[str]]:
    """The mates of an assembly, each with the configurations in which a component that it ties is suppressed. The mate counts as
    suppressed there too and comes back with the component; a file that said S would suppress it for itself, and it would stay so."""
    if doc_kind(doc) != "assembly":
        return {}
    from .tools_assembly import _mate_row, _ties

    names, absent = _config_names(doc), {}
    for part in _component_names(doc):
        read = _cell_reader(doc, tables.Column("component", part))
        absent[part] = {n for n in names if read(n) == "S"}
    return {tables.Column("state", row["name"]): {n for part, where in absent.items() if where and _ties(tied, part) for n in where} for row, tied in map(_mate_row, g.mates(doc))}


def _telling_columns(doc: Any, names: list[str]) -> list[tables.Column]:
    """The columns that describe these configurations of a model: their descriptions, part numbers, parents and properties where they have
    any, and the dimensions, states and material that are not the same in all of them. Where no dimension differs, all of
    them: a file to start a family from."""
    Column = tables.Column

    def values(column: tables.Column) -> dict[str, Any]:
        read = _cell_reader(doc, column)
        return {n: read(n) for n in names}

    differs = lambda column: len(set(values(column).values())) > 1
    out = [Column("description")] if any(v not in (None, n) for n, v in values(Column("description")).items()) else []
    if set(values(numbers := Column("part_number")).values()) - {None, "$C", "$D"} or differs(numbers):
        out.append(numbers)
    if any(values(parent := Column("parent")).values()):
        out.append(parent)
    sizes = [Column("dimension", n) for n in _driving_dimensions(doc)]
    out += [c for c in sizes if differs(c)] or sizes
    parts = _component_names(doc)
    out += [c for c in (Column("component", n) for n in parts) if differs(c)]
    out += [c for f in g.tree_features(doc) if f.GetTypeName2() not in _HIDDEN_TYPES and f.Name not in parts and g.feature_by_name(doc, f.Name) is not None and differs(c := Column("state", f.Name))]
    for mate, idle in _idle_mates(doc).items():
        read = _cell_reader(doc, mate)
        if len({read(n) for n in names if n not in idle}) > 1:
            out.append(mate)
    own = (SW.cast(doc.Extension.CustomPropertyManager(n), "ICustomPropertyManager").GetNames() or () for n in names)
    out += dict.fromkeys(Column("property", p) for ps in own for p in ps)
    if doc_kind(doc) == "part" and differs(material := Column("material", _file_stem(doc))):
        out.append(material)
    return out


def _save_table(doc: Any, path: Any, columns: list[tables.Column], unit: str, names: list[str]) -> None:
    """Write these configurations to a table file and read it back."""
    readers = {c: _cell_reader(doc, c, 10) for c in columns}
    size = {c: tables.UNITS[unit] for c in columns if _is_length(doc, c)}
    idle = _idle_mates(doc) if any(c.kind == "state" for c in columns) else {}
    rows = {}
    for name in tables.parents_first({n: _cell_reader(doc, tables.Column("parent"))(n) for n in names}, []):
        cells = {c: read(name) for c, read in readers.items()}
        for c, v in list(cells.items()):
            # SolidWorks gives the name when there is no description
            if v is None or not str(v).strip() or (c.kind == "description" and v == name) or name in idle.get(c, ()):
                del cells[c]
            elif c in size:
                cells[c] = round(v / size[c], 9)
        rows[name] = cells
    tables.write_table(path, _file_stem(doc), unit, columns, rows)
    back = tables.read_table(path)
    got = {n: {c.header: v for c, v in cells.items()} for n, cells in back.rows.items()}
    if wrong := [f"{n} {c.header}" for n, cells in rows.items() for c, v in cells.items() if not tables.same(c.kind, got.get(n, {}).get(c.header), v)]:
        raise SwError(f"{path} was written, but does not read back as the model has it: {', '.join(wrong[:10])}. Do not use it.")


def _built(doc: Any, names: list[str]) -> list[dict]:
    """Each of these configurations rebuilt while active, with its volume and what fails in it: SolidWorks takes a value also
    when a feature cannot be built with it."""
    out = []
    cm = SW.cast(doc.ConfigurationManager, "IConfigurationManager")
    start = SW.cast(cm.ActiveConfiguration, "IConfiguration").Name
    try:
        for name in names:
            row: dict[str, Any] = {"config": name}
            try:
                _show_configuration(doc, name)
            except SwError as e:
                out.append(row | {"error": f"{e} Its volume and rebuild errors are not known."})
                continue
            SW.rebuild(doc)
            if doc_kind(doc) == "part" and (v := _volume(doc)) is not None:
                row["volume_mm3"] = v
            if errors := rebuild_errors(doc):
                row["rebuild_errors"] = errors
            out.append(row)
    finally:
        if SW.cast(cm.ActiveConfiguration, "IConfiguration").Name != start:
            configurations(action="activate", name=start)
    return out


@tool(WRITES, changes=lambda a: a["export_csv"] is not None or a["save_as"] is not None or ((bool(a["rows"]) or a["from_file"] is not None) and not a["compare"]))
def configuration_table(
    rows: Annotated[list[dict[str, Any]] | None, Field(description=(
        "One row per configuration: {config: '-001', description, dimensions: {'D1@Sketch1': 50}, suppress: ['Cut-Extrude2'], "
        "unsuppress: [...], properties: {'PartNo': 'BRK-1001-001'}, part_number (for SolidWorks' own part number column; the tools here go by the property "
        "PartNo), material ('library:name'), parent (when it is created)}. Missing configurations are created. Omit rows to read the table: columns, or without them what differs between the configurations."))] = None,
    columns: Annotated[list[str] | None, Field(description="More to report for every configuration, besides the dimensions named in rows: dimensions, or headers as in a table file ('$STATE@Fillet1', '$PRP@PartNo', '$PARTNUMBER').")] = None,
    export_csv: Annotated[str | None, Field(description="Also write the table that is returned to this .csv file (configuration, then a column for each value, lengths in mm), without the configurations that SolidWorks derives for flat pattern views and SpeedPaks. It replaces a file of that name unless notes or values the model does not have would be lost.")] = None,
    from_file: Annotated[str | None, Field(description=(
        "Apply a table kept in an .xlsx or .csv file, in the layout of a SolidWorks design table: title in A1, headers from B2 on "
        "('D1@Sketch1', '$STATE@Fillet1' with S or U, '$PRP@PartNo', '$DESCRIPTION', '$PARTNUMBER', '$PARENT', '$LIBRARY:MATERIAL@Part1'), configuration "
        "names in column A from row 3. An empty cell leaves the model as it is; configurations the file does not list stay."))] = None,
    compare: Annotated[bool, Field(description="With from_file: change nothing, only list where the model differs from the file.")] = False,
    save_as: Annotated[str | None, Field(description=(
        "Write the table to this .xlsx or .csv file in that layout: the columns of from_file, rows and columns, or without these every dimension, state, "
        "property and description that differs between the configurations, and the columns of a file it replaces."))] = None,
    units: Annotated[Literal["mm", "cm", "m", "in", "ft"] | None, Field(description="Unit of the lengths in from_file and save_as; default as the file says, or the unit of the document (asked for when the file could mean another). Angles are in degrees.")] = None,
    overwrite: Annotated[bool, Field(description="Let save_as replace a file. One with formulas, more sheets, cell formats, notes, or values the model does not have is never replaced.")] = False,
) -> dict:
    """Tabulated configurations, the working part of a design table without Excel: build or update dash-numbered
    variants from rows of dimension values, suppressed features and properties, then read every configuration's
    values back. Use it for part families (lengths, hole counts, thicknesses) and tabulated drawings. The configuration
    that was active stays active. A family kept in a spreadsheet: configuration_table(from_file='BRK-1001.xlsx', compare=true) lists
    the differences, without compare it applies them and rebuilds each changed configuration; save_as writes the file. The file is not linked
    to the model: read it again after it has changed. Results are in mm and degrees whatever the unit of the file."""
    from .tools_doc import table_marking

    doc = SW.active()
    if doc_kind(doc) == "drawing":
        raise SwError("Configurations belong to parts and assemblies.")
    rows = rows or []
    if from_file is not None and rows:
        raise SwError("Give rows or from_file, not both.")
    if compare and from_file is None:
        raise SwError("compare needs from_file, the table to compare the model with.")
    if compare and (save_as is not None or export_csv is not None or columns):
        raise SwError("compare only lists the differences; leave save_as, export_csv and columns out.")
    if units and from_file is None and save_as is None:
        raise SwError("units is the unit of the lengths in a file (from_file, save_as); everything else is in mm.")
    if export_csv is not None and save_as is not None:
        raise SwError("Give export_csv or save_as, not both; save_as writes .csv files as well.")
    csv_file = app().path(export_csv, suffixes=(".csv",)) if export_csv else None
    target = app().path(save_as, suffixes=(".xlsx", ".csv"), overwrite=overwrite) if save_as is not None else None
    written = target or csv_file
    replaced = written is not None and written.exists()
    if replaced and (lost := tables.lost_by_replacing(written)):
        raise SwError(f"{written} holds what this tool would not write again: {'; '.join(lost)}. Nothing was changed; save under another name.")
    if target and (inner := [n for row in rows for k in ("suppress", "unsuppress") for n in row.get(k) or [] if "/" in n]):
        raise SwError(f"A table file holds the states of the assembly's own components, not of {', '.join(inner)} inside a sub-assembly; leave save_as out.")
    asked = {_asked_column(doc, c): c for c in columns or []}
    existing = _config_names(doc)
    if written:  # before anything is changed; the rows can bring the marking with them
        marked = {str(row.get("config") or "").strip() for row in rows if (row.get("properties") or {}).get(app().settings.marking_property)}
        table_marking(doc, [n for n in _table_names(doc) if n not in marked])
    base = SW.cast(SW.cast(doc.ConfigurationManager, "IConfigurationManager").ActiveConfiguration, "IConfiguration").Name
    out: dict[str, Any] = {"active": base}
    wanted: dict[str, dict[tables.Column, Any]] = {}
    in_file: list[tables.Column] = []
    unit = None
    if from_file is not None:
        file = tables.read_table(app().path(from_file, must_exist=True, suffixes=(".xlsx", ".csv")))
        in_file, wanted, unit = _planned(doc, file, units)
        found = _differences(doc, wanted, [n for n in wanted if n in existing])
        out |= {"units": unit} if unit else {}
        out |= {"changes": [{"config": n, "column": c.header, "model": v, "file": wanted[n][c]} for n, c, v in found[:200]],
                "new_configurations": [n for n in wanted if n not in existing], "not_in_table": [n for n in existing if n not in wanted]}
        if len(found) > 200:
            out["changes_total"] = len(found)
        if file.ignored_columns:
            out["ignored_columns"] = file.ignored_columns
        if file.notes:
            out["note"] = " ".join(file.notes)
        parent = tables.Column("parent")
        order = tables.parents_first({n: cells.get(parent) for n, cells in wanted.items()}, existing)
        if compare:
            return out
        if other := [n for n, c, _ in found if c == parent]:
            raise SwError(f"The parent of an existing configuration cannot be changed ({', '.join(other)}). Clear its $PARENT cell, or delete the configuration first. Nothing was changed.")
        differing = {(n, c) for n, c, _ in found}
        todo = {n: {c: v for c, v in wanted[n].items() if n not in existing or (n, c) in differing} for n in order}
        rows = [_table_row(n, cells) for n, cells in todo.items() if cells or n not in existing]
    kept = _kept_columns(doc, written, [*wanted, *(str(row.get("config") or "").strip() for row in rows)]) if replaced else {}
    source = "file" if from_file is not None else "row"
    applied = _apply_rows(doc, rows, base, asked, source)
    if from_file is None:
        for row in rows:
            wanted.setdefault(str(row["config"]).strip(), {}).update({tables.Column("dimension", k): float(v) for k, v in (row.get("dimensions") or {}).items()})
    moved: dict[str, dict[tables.Column, Any]] = {}  # by a row applied after it was right: a derived configuration can follow its parent
    for n, c, _ in _differences(doc, wanted, wanted):
        moved.setdefault(n, {})[c] = wanted[n][c]
    if moved:
        parent_of = _cell_reader(doc, tables.Column("parent"))
        ordered = tables.parents_first({n: parent_of(n) for n in _config_names(doc)}, ())
        applied += [n for n in _apply_rows(doc, [_table_row(n, moved[n]) for n in ordered if n in moved], base, (), source) if n not in applied]
    if from_file is not None:
        out["applied"] = len(applied)
        out["rebuilt"] = _built(doc, applied)
        if left := _differences(doc, wanted, wanted):
            raise SwError("The model did not take every value of the file: " + "; ".join(f"{n} {c.header} is {v} instead of {wanted[n][c]}" for n, c, v in left[:12])
                          + ". An equation, a mate, a feature it depends on or another column may decide it. The other changes are in the model.")
    in_rows = _row_columns(doc, rows) if from_file is None else in_file
    chosen = list(dict.fromkeys([*asked, *in_rows]))
    shown = chosen if from_file is not None or target else [c for c in chosen if c in asked or c.kind == "dimension"]
    listed = _table_names(doc, wanted)
    by_itself = not shown and (written is not None or not (rows or from_file is not None))  # nothing says what to list
    if by_itself:
        shown = chosen = list(dict.fromkeys([*kept, *chosen, *_telling_columns(doc, listed)]))
    readers = {asked.get(c, c.header): _cell_reader(doc, c) for c in shown}
    table = [{"config": cfg, **{header: read(cfg) for header, read in readers.items()}} for cfg in _config_names(doc)]
    mismatch, by_name = [], {t["config"]: t for t in table}
    for row in rows:
        got = by_name[str(row["config"]).strip()]
        mismatch += [f"{got['config']} {k}: {got[k]} instead of {v}" for k, v in (row.get("dimensions") or {}).items() if got.get(k) is None or abs(got[k] - float(v)) > 1e-6]
    if mismatch:
        raise SwError("The configurations did not take these values: " + "; ".join(mismatch))
    notes = [out.pop("note")] if "note" in out else []
    if dropped := [c.header for c, filled in kept.items() if filled and c not in shown]:
        notes.append(f"The replaced file also had {', '.join(dropped)}; name them in columns to keep them in it.")
    if (from_file is not None or target or by_itself) and len(table) * len(shown) > 600:
        notes.append(f"The {len(table) * len(shown)} values of the table are not listed here; columns=[...] by itself reads some of them.")
        if from_file is None and target is None:
            out["configurations"] = [{"config": t["config"]} for t in table]
    else:
        out["configurations"] = table
    if written:
        try:
            mark = table_marking(doc, listed)
        except SwError as e:
            raise SwError(f"{e}" + (" The changes to the model are done." if applied else "")) from None
        if mark:
            out["marking"] = mark
        if derived := [n for n in by_name if n not in listed]:
            notes.append(f"Not in the file: {', '.join(derived)}, which SolidWorks derives for flat pattern views or SpeedPaks.")
    if csv_file:
        idle = _idle_mates(doc) if any(c.kind == "state" for c in shown) else {}
        tables.replace_file(csv_file, tables.csv_bytes([["config", *readers], *([t["config"], *(None if t["config"] in idle.get(c, ()) else t[h] for c, h in zip(shown, readers))] for t in table if t["config"] in listed)]))
        out["exported"] = str(csv_file)
    if target:
        unit = _table_unit(doc, units, unit)
        try:
            _save_table(doc, target, chosen, unit, listed)
        except SwError as e:
            raise SwError(f"{e}" + (" The changes to the model are done; call again with save_as alone." if applied else "")) from None
        out |= {"units": unit, "saved_as": str(target), "saved_columns": [c.header for c in chosen]}
    if written is not None and written.suffix.lower() == ".csv" and any(re.fullmatch(r"[+-]?\d+", n) for n in _config_names(doc)):
        notes.append("Excel reads names such as -001 in a .csv file as numbers and drops their zeros; for editing there, save an .xlsx file (save_as).")
    if replaced:
        out["replaced"] = True
    if notes:
        out["note"] = " ".join(notes)
    return out


def _asked_column(doc: Any, text: str) -> tables.Column:
    """An entry of configuration_table(columns=...): a dimension, or a header as in a table file."""
    if not text.startswith("$"):
        return tables.Column("dimension", text)
    column = tables.parse_header(text)
    if column is None:
        raise SwError(f"{text} is not read from the model. Headers are {tables.HEADERS}.")
    try:
        return _model_column(doc, column)
    except SwError as e:
        raise SwError(f"{text}: {e}.") from None


_ROW_KEYS = ("config", "description", "dimensions", "suppress", "unsuppress", "properties", "part_number", "material", "parent")


def _apply_rows(doc: Any, rows: list[dict[str, Any]], base: str, asked: Iterable[tables.Column], source: str) -> list[str]:
    """Apply rows of configuration_table; `base` is the active configuration, which is active again afterwards. Everything they
    name is looked up before any is applied. Returns the configurations."""
    from .tools_doc import custom_properties, set_material

    cols = dict.fromkeys([*(c.name for c in asked if c.kind == "dimension"), *(k for row in rows for k in (row.get("dimensions") or {}))])
    if missing := [n for n in cols if doc.Parameter(n) is None]:
        raise SwError(f"No dimension named {', '.join(repr(n) for n in missing)}. Use dimensions() to list them.")
    comps = {c.Name2 for c in g.components(doc)} if doc_kind(doc) == "assembly" else set()
    known = _config_names(doc)
    material_of: dict[int, str] = {}
    for i, row in enumerate(rows):
        if strange := [str(k) for k in row if k not in _ROW_KEYS]:
            near = [n[0] for k in strange if (n := difflib.get_close_matches(k, _ROW_KEYS, 1))]
            raise SwError(f"rows[{i}] does not take {', '.join(strange)}{' (did you mean ' + ', '.join(near) + '?)' if near else ''}; it takes {', '.join(_ROW_KEYS)}. Nothing was changed.")
        if not str(row.get("config") or "").strip():
            raise SwError(f"rows[{i}] needs config (the configuration name).")
        for k, v in (row.get("dimensions") or {}).items():
            try:
                float(v)
            except (TypeError, ValueError):
                raise SwError(f"rows[{i}]: {k} must be a number, not {v!r}.") from None
        if missing := [n for k in ("suppress", "unsuppress") for n in row.get(k) or [] if n not in comps and g.feature_by_name(doc, n) is None]:
            raise SwError(f"rows[{i}]: no feature named {', '.join(repr(n) for n in missing)}.")
        if row.get("material"):
            if doc_kind(doc) != "part":
                raise SwError(f"rows[{i}]: only a part has a material of its own.")
            try:
                material_of[i] = _material(str(row["material"]))
            except SwError as e:
                raise SwError(f"rows[{i}]: {e}.") from None
        if parent := row.get("parent"):
            if parent not in known:
                raise SwError(f"rows[{i}]: no configuration '{parent}' to derive this one from; a parent stands in a row above it.")
            if (name := str(row["config"]).strip()) in _config_names(doc) and (now := _cell_reader(doc, tables.Column("parent"))(name)) != parent:
                raise SwError(f"rows[{i}]: {name} exists already, {f'derived from {now}' if now else 'on its own'}; its parent cannot be changed.")
        known.append(str(row["config"]).strip())
    existing = set(_config_names(doc))
    cm = SW.cast(doc.ConfigurationManager, "IConfigurationManager")
    active = lambda: SW.cast(cm.ActiveConfiguration, "IConfiguration").Name
    applied: list[str] = []
    try:
        for i, row in enumerate(rows):
            name = str(row["config"]).strip()
            if name not in existing:
                # SolidWorks copies the active configuration into a new one; start every new row from the configuration
                # that was active when the table was applied (or from its parent), not from the previous row's
                start = row.get("parent") or base
                if active() != start:
                    configurations(action="activate", name=start)
                configurations(action="add", name=name, description=row.get("description"), parent=row.get("parent"))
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
            if row.get("part_number"):
                _set_part_number(doc, name, str(row["part_number"]))
            if i in material_of:
                library, _, material = material_of[i].rpartition(":")
                set_material(name=material, database=library, configuration=name)
            applied.append(name)
    except SwError as e:
        raise SwError(f"Row {name}: {e} " + (f"Rows applied before it: {', '.join(applied)}. " if applied else "")
                      + f"Correct the {source} and {'apply' if source == 'file' else 'send'} it again{'; ' + name + ' exists by now and is updated then' if name in existing else ''}.") from None
    finally:
        if active() != base:
            configurations(action="activate", name=base)
    return applied
