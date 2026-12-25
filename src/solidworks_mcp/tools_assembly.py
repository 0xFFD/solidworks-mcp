"""Assembly tools."""

from __future__ import annotations

import contextlib
import math
import statistics
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from . import geometry as g
from . import motor_laws
from .com import SW, const_name, mm, rad, to_deg, to_mm
from .errors import SwError
from .registry import READ_ONLY, WRITES, app, tool
from .tools_doc import NATIVE, keeping_configuration, known_as, load_failure, same_file
from .tools_features import _dispatch_array, _doubles, feature_error

MATES = {"coincident": "swMateCOINCIDENT", "concentric": "swMateCONCENTRIC", "perpendicular": "swMatePERPENDICULAR",
         "parallel": "swMatePARALLEL", "tangent": "swMateTANGENT", "distance": "swMateDISTANCE", "angle": "swMateANGLE", "lock": "swMateLOCK",
         "cam": "swMateCAMFOLLOWER"}
ALIGN = {"aligned": "swMateAlignALIGNED", "anti_aligned": "swMateAlignANTI_ALIGNED", "closest": "swMateAlignCLOSEST"}


def _component_row(c: Any, exploded: bool = False) -> dict:
    row = {"name": c.Name2, "file": c.GetPathName()}
    if (cfg := c.ReferencedConfiguration) and cfg != "Default":
        row["configuration"] = cfg
    try:
        turned, at = _pose(c)
        row["origin_mm"] = [round(to_mm(v), 3) for v in at]
        if any(turn := g.angles(turned)):
            row["rotation_deg"] = turn
        if exploded and (home := [round(to_mm(v), 3) for v in g.Placement(c, assembled=True).T]) != row["origin_mm"]:
            row["assembled_mm"] = home
    except Exception:
        pass
    if c.IsFixed():
        row["fixed"] = True
    if g.is_missing(c):
        row["file_missing"] = True
    elif g.is_suppressed(c):
        row["suppressed"] = True
    elif "/" not in c.Name2 and not c.IsFixed():
        row["constrained"] = {SW.C.swUnderConstrained: "under", SW.C.swFullyConstrained: "fully", SW.C.swOverConstrained: "over",
                              SW.C.swNoSolution: "no solution", SW.C.swInvalidSolution: "invalid"}.get(c.GetConstrainedStatus(), "unknown")
    if c.GetSuppression2() in (SW.C.swComponentLightweight, SW.C.swComponentFullyLightweight):
        row["lightweight"] = True
    if c.IsHidden(False):
        row["hidden"] = True
    return row


@tool(READ_ONLY)
def list_components() -> dict:
    """Components of the active assembly with file, configuration (left out for 'Default'), position, rotation_deg (turns
    about the assembly's X, then Y, then Z axis, left out when not turned), fixed/suppressed/lightweight/hidden state and mate
    status: constrained is 'fully' when the mates leave a component no movement, 'under' when it can still move, 'over' when
    they contradict each other. limit_mates beside 'fully' names mates that may still let it travel between their limits.
    Components of a sub-assembly are placed by it and have none. file_missing marks one that SolidWorks left out because it did
    not find its file."""
    doc = SW.active("assembly")
    exploded = bool(doc.IsExploded())
    rows = [_component_row(c, exploded) for c in g.components(doc)]
    out: dict[str, Any] = {"assembly": doc.GetTitle(), "components": rows}
    notes = []
    if within := _within_limits(doc):
        for r in rows:
            if r["name"] in within:
                r["limit_mates"] = within[r["name"]]
        notes.append(f"limit_mates: {_WITHIN}")
    if exploded:
        out["exploded"] = True
        notes.append("origin_mm is where a component is shown in the exploded view, and assembled_mm where its mates hold it; "
                     "exploded_view(show=False) collapses the view.")
    if any(r.get("file_missing") for r in rows):
        notes.append("Put a missing file back where 'file' says and open the assembly again, or give another one with "
                     "edit_component(action='replace').")
    if notes:
        out["note"] = " ".join(notes)
    return out


# what list_mates calls the mates: the names add_mate takes, by the constant SolidWorks gives as the type of a mate
_MATE_TYPES = {**MATES, "width": "swMateWIDTH", "symmetric": "swMateSYMMETRIC", "gear": "swMateGEAR", "slot": "swMateSLOT", "hinge": "swMateHINGE",
               "rack_pinion": "swMateRACKPINION", "screw": "swMateSCREW", "universal_joint": "swMateUNIVERSALJOINT"}


def _mate_row(f: Any) -> tuple[dict, set[str]]:
    """What a mate is and ties, and the components it ties by their full names."""
    C = SW.C
    row: dict[str, Any] = {"name": f.Name, "type": f.GetTypeName2().removeprefix("Mate").lower()}
    tied: list[str] = []
    mate = SW.try_cast(f.GetSpecificFeature2(), "IMate2")
    if mate is not None:
        row["type"] = next((n for n, c in _MATE_TYPES.items() if getattr(C, c) == mate.Type), row["type"])
        entity = {C.swSelFACES: "face", C.swSelEDGES: "edge", C.swSelVERTICES: "vertex", C.swSelDATUMPLANES: "plane", C.swSelDATUMAXES: "axis",
                  C.swSelDATUMPOINTS: "point", C.swSelSKETCHPOINTS: "point", C.swSelEXTSKETCHPOINTS: "point", C.swSelSKETCHSEGS: "sketch curve",
                  C.swSelEXTSKETCHSEGS: "sketch curve", C.swSelCOMPONENTS: "component"}
        entities = []
        for e in (SW.cast(mate.MateEntity(i), "IMateEntity2") for i in range(mate.GetMateEntityCount())):
            comp = SW.cast(e.ReferenceComponent, "IComponent2")
            tied.append("assembly" if comp is None or comp.IsRoot() else comp.Name2)
            entities.append("component" if mate.Type == C.swMateLOCK else entity.get(e.ReferenceType2, "other"))
        row["components"], row["entities"] = tied, entities
        shown = SW.cast(mate.DisplayDimension2(0), "IDisplayDimension")
        if mate.Type == C.swMateGEAR:
            data = SW.cast(f.GetDefinition(), "IGearMateFeatureData")
            row["ratio"] = [data.GearRatioDenominator, data.GearRatioNumerator]  # teeth of the first and of the second, as add_mate takes them
            if data.Reverse:
                row["flipped"] = True
        elif shown is not None:
            d = SW.cast(shown.GetDimension2(0), "IDimension")
            unit, conv = ("deg", to_deg) if d.GetType() == C.swDimensionParamTypeDoubleAngular else ("mm", to_mm)
            row["value"], row["unit"], row["dimension"] = round(conv(d.SystemValue), 4), unit, "@".join(d.FullName.split("@")[:2])
            screw = SW.try_cast(f.GetDefinition(), "IScrewMateFeatureData") if mate.Type == C.swMateSCREW else None
            if screw is not None and screw.RevolutionType == C.swRevolutionsPerUnitLength:
                row["value"], row["unit"] = round(d.SystemValue, 6), "turns per unit of length"  # not the lead, which add_mate gives
            if "Limit" in f.GetTypeName2():
                row["type"] = f"limit_{row['type']}"
                row["minimum"], row["maximum"] = (round(conv(d.SystemValue + v), 4) for v in (mate.MinimumVariation, mate.MaximumVariation))
        if mate.Alignment in (C.swMateAlignALIGNED, C.swMateAlignANTI_ALIGNED):
            row["alignment"] = "aligned" if mate.Alignment == C.swMateAlignALIGNED else "anti_aligned"
        if mate.Flipped and mate.Type in (C.swMateDISTANCE, C.swMateANGLE):
            row["flipped"] = True
    if f.IsSuppressed():
        row["suppressed"] = True
    if err := feature_error(f):
        row["error"] = err
    return row, set(tied)


def _ties(tied: set[str], name: str) -> bool:
    """Whether a mate holds a component, by itself or by something inside it."""
    return any(g.belongs(n, [name]) for n in tied)


_WITHIN = ("SolidWorks calls these components fully constrained, but the limit mates named let them travel between their limits, with what is "
           "fastened to them, unless another mate holds them too: motion_range shows how far.")


def _within_limits(doc: Any) -> dict[str, list[str]]:
    """The limit mates of each component that SolidWorks calls fully constrained: it says so where a limit mate leaves some way as
    well as where another mate holds the component besides."""
    limits = [(f.Name, _mate_row(f)[1]) for f in g.mates(doc) if "Limit" in f.GetTypeName2() and not f.IsSuppressed()]
    held = [c.Name2 for c in g.components(doc) if "/" not in c.Name2 and not g.is_suppressed(c) and not c.IsFixed() and c.GetConstrainedStatus() == SW.C.swFullyConstrained] if limits else []
    return {n: names for n in held if (names := [m for m, tied in limits if _ties(tied, n)])}


@tool(READ_ONLY)
def list_mates(
    component: Annotated[str | None, Field(description="Only the mates that hold this component, e.g. 'Bracket-1'; default all.")] = None,
) -> dict:
    """Mates of the active assembly: name (for feature_action), type, the components it ties and what of each (face, plane,
    axis ...; 'assembly' for its own planes and sketches), value in mm or degrees with the dimension that drives it (for
    set_dimensions), the limits of a limit mate, alignment, and the error of a mate that is broken or contradicts others.
    can_move names the components that the mates still leave free, within_limits those that limit mates may let travel. The
    mates inside a sub-assembly are listed with that open."""
    doc = SW.active("assembly")
    name = g.find_component(doc, component.removeprefix("comp:").strip()).Name2 if component else None
    rows = [row for row, tied in map(_mate_row, g.mates(doc)) if name is None or _ties(tied, name)]
    out: dict[str, Any] = {"count": len(rows), "mates": rows}
    if broken := sum("error" in r for r in rows):
        out["in_error"] = broken
    top = [c for c in g.components(doc) if "/" not in c.Name2 and not g.is_suppressed(c) and not c.IsFixed()]
    out["can_move"] = sorted(c.Name2 for c in top if c.GetConstrainedStatus() == SW.C.swUnderConstrained and name in (None, c.Name2))
    if within := {n: m for n, m in _within_limits(doc).items() if name in (None, n)}:
        out["within_limits"], out["note"] = within, f"within_limits: {_WITHIN}"
    return out


def _transform(arr: list[float]) -> Any:
    return SW.math().CreateTransform(_doubles(arr))


def _placed_at(comp: Any, rows: list[list[float]], origin: list[float]) -> bool:
    """Put a component in an orientation with its origin at a point (m); the answer is whether it is there."""
    comp.Transform2 = _transform([*rows[0], *rows[1], *rows[2], *origin, 1, 0, 0, 0])
    return _is_at(comp, rows, origin)


def _is_at(comp: Any, rows: list[list[float]], origin: list[float]) -> bool:
    r, p = _pose(comp)
    return math.dist(p, origin) < 1e-7 and all(math.dist(a, b) < 1e-7 for a, b in zip(r, rows))


def _three(values: list[float], what: str) -> list[float]:
    if len(values) != 3:
        raise SwError(f"{what} needs three numbers [x, y, z]; it has {len(values)}.")
    return [float(v) for v in values]


def _set_fixed(doc: Any, comp: Any, fixed: bool) -> None:
    if comp.IsFixed() == fixed:
        return
    doc.ClearSelection2(True)
    comp.Select4(False, None, False)
    SW.assembly(doc).FixComponent() if fixed else SW.assembly(doc).UnfixComponent()
    doc.ClearSelection2(True)


@contextlib.contextmanager
def _loaded(doc: Any, path: Path) -> Iterator[Any]:
    """A part or assembly file loaded, as SolidWorks needs it to put it into the assembly `doc`. A window opened for that is
    closed again afterwards: the assembly holds the file, and releases it when it is closed itself."""
    was_open = any(d.GetPathName() and same_file(d.GetPathName(), path) for d in SW.cast_all(SW.app.GetDocuments() or [], "IModelDoc2"))
    res = SW.app.OpenDoc6(str(path), NATIVE[path.suffix.lower()], SW.C.swOpenDocOptions_Silent, "", 0, 0)
    model = res[0] if isinstance(res, tuple) else res
    if model is None:
        raise SwError(load_failure(path))
    SW.activate(doc)
    try:
        yield SW.cast(model, "IModelDoc2")
    finally:
        if not was_open:
            SW.app.CloseDoc(str(path))
            SW.activate(doc)


@contextlib.contextmanager
def _keeping_configuration(model: Any) -> Iterator[None]:
    """A configuration used in an assembly can become the active one of its file, and the next instance inserted without
    naming one would be in it: the active one is brought back."""
    manager = SW.cast(model.ConfigurationManager, "IConfigurationManager") if model is not None else None
    was = SW.cast(manager.ActiveConfiguration, "IConfiguration").Name if manager else None
    try:
        yield
    finally:
        if manager and SW.cast(manager.ActiveConfiguration, "IConfiguration").Name != was:
            model.ShowConfiguration2(was)


def _check_configuration(name: str, known: Any, file: str) -> None:
    """SolidWorks takes a name it does not know without a word and uses another configuration."""
    if name not in (known := list(known or [])):
        raise SwError(f"{file} has no configuration '{name}'. Configurations: {known}. Nothing was changed.")


@tool(WRITES)
def insert_component(
    path: Annotated[str, Field(description="Part or sub-assembly file to insert.")],
    position: Annotated[list[float], Field(description="Where the component origin goes, assembly mm [x, y, z].")] = [0.0, 0.0, 0.0],  # noqa: B006
    fix: Annotated[bool, Field(description="Fix the component in place (usually the first, base component).")] = False,
    configuration: Annotated[str | None, Field(description="Configuration of the file to insert, e.g. '-002' of a dash-number family; default the one that is active in it.")] = None,
    rotation: Annotated[list[float] | None, Field(description=(
        "Turn it [rx, ry, rz] degrees about the assembly's X axis, then Y, then Z, e.g. [90, 0, 0]; default as modelled."))] = None,
    positions: Annotated[list[list[float]] | None, Field(description="Insert one instance at each of these origins [[x, y, z], ...], instead of at position.")] = None,
) -> dict:
    """Insert a part or sub-assembly into the active assembly, once or several times. Mates then hold it in place."""
    a = app()
    doc = SW.active("assembly")
    asm = SW.assembly(doc)
    p = known_as(a.path(path, must_exist=True, suffixes=(".sldprt", ".sldasm")))
    if positions is not None and any(position):
        raise SwError("Give position for one instance or positions for several, not both.")
    if positions == []:
        raise SwError("positions is empty; give one [x, y, z] for each instance.")
    spots = [_three(q, f"positions[{i}]") for i, q in enumerate(positions)] if positions else [(list(position) + [0, 0, 0])[:3]]
    rows = g.rotation(_three(rotation, "rotation") if rotation else [0, 0, 0])
    C = SW.C
    made: list[Any] = []
    with _loaded(doc, p) as model, _keeping_configuration(model):
        if configuration:
            _check_configuration(configuration, model.GetConfigurationNames(), p.name)
        try:
            for spot in spots:
                x, y, z = (mm(v) for v in spot)
                comp = asm.AddComponent5(str(p), C.swAddComponentConfigOptions_CurrentSelectedConfig, "", bool(configuration), configuration or "", x, y, z)
                if comp is None:
                    raise SwError(f"SolidWorks could not insert {p.name}.")
                comp = SW.cast(comp, "IComponent2")
                made.append(comp)
                # AddComponent5 centres the component's bounding box on the point; move its origin there instead
                # so positions mean the same thing as in the part.
                if not _placed_at(comp, rows, [x, y, z]):
                    raise SwError(f"SolidWorks did not put {p.name} at {spot}.")
                if configuration and comp.ReferencedConfiguration != configuration:
                    raise SwError(f"SolidWorks inserted {p.name} in configuration '{comp.ReferencedConfiguration}', not '{configuration}'.")
        except Exception:  # a retry would add those before it a second time
            doc.ClearSelection2(True)
            for comp in made:
                comp.Select4(True, None, False)
            if made:
                doc.Extension.DeleteSelection2(C.swDelete_Absorbed)
            raise
    SW.rebuild(doc)
    for comp in made:  # SolidWorks fixes the first component of an assembly by itself
        _set_fixed(doc, comp, fix)
    doc.ClearSelection2(True)
    out = {"component": made[0].Name2, "file": str(p), "fixed": bool(made[0].IsFixed()), "configuration": made[0].ReferencedConfiguration}
    if positions:
        out["components"] = [c.Name2 for c in made]
    return out


ADVANCED = ("limit_distance", "limit_angle", "width", "symmetric", "gear", "slot", "hinge", "rack_pinion", "screw", "universal_joint")


# the options each type of mate takes; the other types take an alignment only
_MATE_OPTIONS = {
    "distance": {"distance", "alignment", "flip"}, "angle": {"angle", "alignment", "flip"}, "lock": set(), "path": {"path_orientation"},
    "limit_distance": {"distance", "minimum", "maximum", "alignment", "flip"}, "limit_angle": {"angle", "minimum", "maximum", "alignment", "flip"},
    "width": {"tab"}, "symmetric": {"plane", "alignment"}, "gear": {"ratio", "flip"}, "slot": {"slot_position", "alignment"}, "hinge": {"faces", "alignment"},
    "rack_pinion": {"distance", "flip"}, "screw": {"distance", "alignment", "flip"}, "universal_joint": set()}


def _check_mate_options(type: str, slot_position: str, given: dict[str, Any]) -> str | None:
    """Refuse a mate that lacks the value it is made for (SolidWorks would take 0), and say which options have no effect on it."""
    kind = f"slot_position='{slot_position}'" if type == "slot" else f"type='{type}'"
    value = type if type in ("distance", "angle") else slot_position if type == "slot" and slot_position == "distance" else None
    if value and given[value] is None:
        raise SwError(f"{kind} needs {value}= ({'degrees' if value == 'angle' else 'mm'}), also when it is 0.")
    if given["percent"] is not None and not 0 <= given["percent"] <= 100:
        raise SwError(f"percent goes from 0 to 100, not {given['percent']:g}.")
    takes = _MATE_OPTIONS.get(type, {"alignment"}) | ({slot_position, "flip"} if type == "slot" and slot_position in ("distance", "percent") else set())
    if type == "path":
        kind += f" with path_orientation='{given['path_orientation']}'"
        takes |= {"forward", "up", "reverse"} if given["path_orientation"] in ("tangent", "two_point") else set()
    if unused := [k for k, v in given.items() if v not in (None, False, 0, "closest", "free") and k not in takes]:
        return (f"{', '.join(unused)} had no effect: {kind} does not take {'it' if len(unused) == 1 else 'them'}."
                + (" A limit_angle mate besides the hinge holds its stops." if type == "hinge" and {"minimum", "maximum", "angle"} & set(unused) else ""))
    return None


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
            start = _start_value(angle, minimum, maximum, "angle")
            if start < 0:
                raise SwError("SolidWorks makes no limit angle that starts below 0 deg. An angle opens to the side where the part stands now, and with flip to the other one, so for the same range give "
                              f"flip={str(not flip).lower()}, angle={-start:g}, minimum={-maximum + 0.0:g}, maximum={-minimum + 0.0:g}.")
            data = SW.cast(asm.CreateMateData(C.swMateANGLE), "IAngleMateFeatureData")
            data.Angle, data.MinimumAngle, data.MaximumAngle = rad(start), rad(minimum), rad(maximum)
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
            data.Percent = float(percent if percent is not None else 50.0)  # 0 to 100, as given
        if flip and slot_position in ("distance", "percent"):
            data.FlipDirection = True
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
    if type in ("slot", "hinge", "screw") and alignment != "closest":  # left alone, SolidWorks takes the nearer side
        data.MateAlignment = getattr(C, ALIGN[alignment])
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


def _spline_through(doc: Any, points: list[list[float]], made: list[str]) -> tuple[Any, str]:
    """A spline through points (m) in a 3D sketch of its own; returns it and the sketch's name, which is added to `made` as well."""
    from .tools_sketch import sketch_name

    sm = doc.SketchManager
    sm.Insert3DSketch(True)
    sm.AddToDB = True
    try:
        spline = sm.CreateSpline2(_doubles([c for p in points for c in p]), True)
    finally:
        sm.AddToDB = False
    name = sketch_name(doc, SW.cast(sm.ActiveSketch, "ISketch"))
    made.append(name)
    sm.Insert3DSketch(True)
    if spline is None:
        raise SwError("Could not fit a spline along the path.")
    return SW.cast(spline, "ISketchSegment"), name


def _path_segments(doc: Any, path: str) -> tuple[Any, list[Any], str | None]:
    """The sketch a path reference names, its curves, and the component it belongs to."""
    ref = g.resolve(doc, path)
    if ref.kind != "feature" or ref.obj.GetTypeName2() not in ("ProfileFeature", "3DProfileFeature"):
        raise SwError(f"{path} is not a sketch.")
    sketch = SW.cast(ref.obj.GetSpecificFeature2(), "ISketch")
    segs = [x for x in SW.cast_all(sketch.GetSketchSegments(), "ISketchSegment") if not x.ConstructionGeometry]
    if not segs:
        raise SwError(f"{path} holds no curves.")
    if ref.component and len(segs) > 1:
        raise SwError(f"{path} holds {len(segs)} curves. A sketch of a component can be a path when it is one line, arc or spline; draw a longer path in the assembly.")
    return sketch, segs, ref.component


def _corner(doc: Any, ref: str, what: str) -> tuple[Any, Any]:
    """The component a 'vertex@Comp-1/x,y,z' reference names, and its corner nearest that point."""
    import re

    m = re.match(r"^vertex@\s*([^/]+)/\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*$", ref.strip())
    if not m:
        raise SwError(f"A path mate needs {what} = 'vertex@Comp-1/x,y,z' (the component corner nearest that point).")
    comp = g.find_component(doc, m.group(1))
    xf = g.Placement(comp)
    target = [mm(float(m.group(k))) for k in (2, 3, 4)]
    verts = [v for b in SW.cast_all(comp.GetBodies2(0), "IBody2") for v in SW.cast_all(b.GetVertices(), "IVertex")]
    if not verts:
        raise SwError(f"{m.group(1)} has no vertices to put on the path.")
    return comp, min(verts, key=lambda v: math.dist(xf.point(v.GetPoint()), target))


def _square_faces(comp: Any) -> list[tuple[Any, str]]:
    """Two planar faces of a component that are square to different assembly axes, each with the plane it faces."""
    planes = {0: "plane:Right", 1: "plane:Top", 2: "plane:Front"}
    out: dict[int, Any] = {}
    place = g.Placement(comp, assembled=True)  # as the mates see it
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


def _path_mate(doc, asm, refs: list[str], orientation: str, forward: str | None, up: str | None, reverse: bool, made: list[str]) -> dict:
    """A path mate as a point-on-curve coincidence: SolidWorks' own path mate has no API (no path mate data in the
    type library, and AddMate5 makes nothing), but a vertex coincident with a curve follows it the same way.
    What it creates is added to `made`."""
    from . import followers

    if orientation in ("tangent", "two_point"):
        return followers.follow(doc, asm, refs, orientation, forward, up, reverse, made)
    comp, vtx = _corner(doc, refs[0], "refs[0]")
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
        segs = _path_segments(doc, path)[1]
        if len(segs) > 1:  # a chain: one spline fitted closely through it, since a point-on-curve mate takes one curve
            doc.ClearSelection2(True)
            track = followers.Track(followers.path_pieces(doc, path)[0])
            curve, fitted = _spline_through(doc, [s.at for s in track.samples], made)
            line = SW.cast(curve.GetCurve(), "ICurve")
            deviation = followers.fitted(track, 1, 0.0, lambda p: math.dist(p, list(line.GetClosestPointOn(*p))[:3]))
            out.update(path_fitted=fitted, fit_deviation_mm=round(to_mm(deviation), 5))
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
            raise SwError(f"Could not lock the orientation of {comp.Name2} to {plane}.")
        made.append(_last_mate(doc))
        out.setdefault("orientation_mates", []).append(made[-1])
    if locks:
        SW.rebuild(doc)
    at = g.Placement(comp, assembled=True).point(vtx.GetPoint())  # the component has moved onto the path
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


def equation_of(doc: Any, dimension: str) -> str | None:
    """The equation that sets a dimension ('D1@Sketch1'), if there is one. SolidWorks calls it driven then, like one that shows a result."""
    mgr = SW.cast(doc.GetEquationMgr(), "IEquationMgr")
    rows = [mgr.Equation(i).strip() for i in range(mgr.GetCount())] if mgr is not None else []
    short = lambda name: name.strip().strip('"').lower().split("@")[:2]  # noqa: E731
    return next((r for r in rows if short(r.partition("=")[0]) == short(dimension)), None)


def _broken_mates(doc: Any) -> dict[str, str]:
    return {m.Name: e for m in g.mates(doc) if (e := feature_error(m))}


@contextlib.contextmanager
def _undone_on_failure(doc: Any) -> Iterator[list[str]]:
    """A mate that turns out not to work is no use in the assembly, and a retry would add to it: when the body fails, the
    features it named in the yielded list are deleted and the components go back to where they were."""
    made: list[str] = []

    def place(c: Any) -> list[float]:  # where its mates hold it, also while the assembly is shown exploded
        return list(SW.cast(c.GetSpecificTransform(True), "IMathTransform").ArrayData)[:12]

    poses = [(c, place(c)) for c in g.components(doc) if "/" not in c.Name2]
    try:
        yield made
    except Exception:
        for name in reversed(made):
            f = g.feature_by_name(doc, name)
            if f is not None:
                f.Select2(False, 0)
                doc.Extension.DeleteSelection2(SW.C.swDelete_Absorbed)
        doc.ClearSelection2(True)
        if moved := [(c, was) for c, was in poses if max(abs(a - b) for a, b in zip(was, place(c))) > 1e-9]:
            with _collapsed(doc):  # what is set is the place where a component is shown
                for c, was in moved:
                    c.Transform2 = _transform([*was, 1, 0, 0, 0])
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
        "the corner nearest that point) on a curve (refs[1]: an assembly sketch of lines, arcs or a spline, a component's sketch of one such curve ('sketch:Comp-1/Sketch2'), or an edge), "
        "for carriages, cable runs and flap tracks."))],
    refs: Annotated[list[str], Field(description=(
        "Two references on different components: 'face:Comp-1/N', 'edge:Comp-1/N', 'face@Comp-1/x,y,z'; a plane, axis, point or "
        "the origin of a component ('plane:Comp-1/Top', 'axis:Comp-1/Axis1', 'point:Comp-1/Origin') or of the assembly "
        "('plane:Front', 'point:Origin'); 'comp:Name' for lock. Width: the two width faces. Symmetric: faces, as SolidWorks takes no planes there."))],
    distance: Annotated[float | None, Field(description="Distance in mm (needed by distance mates; for limit_distance where it starts, default 0 or the limit nearest to it).")] = None,
    angle: Annotated[float | None, Field(description="Angle in degrees (needed by angle mates; for limit_angle where it starts, default 0 or the limit nearest to it).")] = None,
    alignment: Annotated[Literal["aligned", "anti_aligned", "closest"], Field(description=(
        "Whether the normals or axes point the same way or against each other; closest takes what is nearer. Width, gear, rack_pinion, universal_joint, lock and path mates have none."))] = "closest",
    flip: Annotated[bool, Field(description="Flip the dimension side (distance/angle mates; an angle opens to the side where the part stands before, flipped to the other one; a slot at distance or percent counts from its other end) or reverse a gear, rack or screw.")] = False,
    minimum: Annotated[float | None, Field(description="limit_distance (mm) / limit_angle (deg): lower limit.")] = None,
    maximum: Annotated[float | None, Field(description="limit_distance (mm) / limit_angle (deg): upper limit.")] = None,
    plane: Annotated[str | None, Field(description="symmetric: the symmetry plane, e.g. 'plane:Right' or 'plane:Comp-1/Right'.")] = None,
    tab: Annotated[list[str] | None, Field(description="width: the tab's two faces (or one cylindrical face) on the other component.")] = None,
    ratio: Annotated[list[float] | None, Field(description="gear: [first, second] teeth counts or pitch diameters.")] = None,
    faces: Annotated[list[str] | None, Field(description="hinge: the two planar faces that stay in contact.")] = None,
    slot_position: Annotated[Literal["free", "center", "distance", "percent"], Field(description="slot: free along the slot, centred, at distance (mm from the slot end) or at percent.")] = "free",
    percent: Annotated[float | None, Field(description="slot: position along the slot in percent (slot_position='percent'; default 50).")] = None,
    path_orientation: Annotated[Literal["free", "fixed", "tangent", "two_point"], Field(description=(
        "path: free lets the component turn as it moves; fixed keeps its orientation (pitch, yaw and roll locked) with "
        "parallel mates to the assembly planes, as for a carriage that translates along a track; tangent turns it with the path, the "
        "line from refs[0] to forward along the tangent (a path without corners); two_point has refs[0] and forward both ride on the "
        "path, like a carriage on two rollers, which cuts the corner in bends (angle_to_tangent_deg, mid_offset_mm)."))] = "free",
    forward: Annotated[str | None, Field(description="path, tangent or two_point: a second corner of the component ahead of refs[0], 'vertex@Comp-1/x,y,z'.")] = None,
    up: Annotated[str | None, Field(description="path, tangent or two_point: a plane or flat face whose normal is up, e.g. 'plane:Top': the component, upright as it stands now, does not roll. Without it the roll stays free.")] = None,
    reverse: Annotated[bool, Field(description="path, tangent or two_point: look the other way along the path than forward points now.")] = False,
) -> dict:
    """Mate two entities of different components, including limit, width, symmetric and gear mates. A mate that
    over-defines the assembly or cannot be solved is refused, and the assembly stays as it was. A follower with path_orientation
    tangent or two_point is moved onto the path first, and from then on goes along it in steps shorter than half the distance from
    refs[0] to forward: after a longer jump SolidWorks can turn it round."""
    if len(refs) != 2:
        raise SwError("A mate needs exactly two references.")
    unused = _check_mate_options(type, slot_position, {
        "distance": distance, "angle": angle, "alignment": alignment, "flip": flip, "minimum": minimum, "maximum": maximum, "plane": plane, "tab": tab,
        "ratio": ratio, "faces": faces, "slot_position": slot_position, "percent": percent, "path_orientation": path_orientation, "forward": forward, "up": up, "reverse": reverse})
    doc = SW.active("assembly")
    asm = SW.assembly(doc)
    before = _broken_mates(doc)
    with _undone_on_failure(doc) as made:
        if type in ADVANCED:
            _advanced_mate(doc, asm, type, refs, distance, angle, alignment, flip, minimum, maximum, plane, tab, ratio, faces, slot_position, percent, made)
            out: dict[str, Any] = {"mate": made[-1], "type": type}
        elif type == "path":
            out = _path_mate(doc, asm, refs, path_orientation, forward, up, reverse, made)
        else:
            _plain_mate(doc, asm, type, refs, distance, angle, alignment, flip, made)
            out = {"mate": made[-1], "type": type}
        SW.rebuild(doc)
        if warnings := [w for w in (_check_mates(doc, made, before, type), unused) if w]:
            out["warning"] = " ".join(warnings)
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


def _held_by(doc: Any, name: str) -> list[str]:
    return [row["name"] for row, tied in map(_mate_row, g.mates(doc)) if _ties(tied, name) and "suppressed" not in row]


def _move(doc: Any, comps: list[Any], position: list[float] | None, offset: list[float] | None, rotation: list[float] | None) -> None:
    """Put components somewhere else, all of them or none; what is mated to them follows as far as it can."""
    if position is None and offset is None and rotation is None:
        raise SwError("move needs position, offset or rotation.")
    if position is not None and (offset is not None or len(comps) > 1):
        raise SwError("position puts the origin of one component at a point; use offset alone to shift several, or from where they are.")
    if doc.IsExploded():
        raise SwError("The assembly is shown exploded, and components would move from there: collapse it first with exploded_view(show=False).")
    at = [mm(v) for v in _three(position, "position")] if position is not None else None
    by = [mm(v) for v in _three(offset, "offset")] if offset is not None else [0.0] * 3
    turn = g.rotation(_three(rotation, "rotation")) if rotation is not None else None
    goals = []
    for c in comps:
        rows, origin = _pose(c)
        goals.append((c, turn or rows, at or [a + b for a, b in zip(origin, by)]))
    with _undone_on_failure(doc):
        if len(goals) == 1:  # solved like a drag with the mouse: its partners come along
            (c, rows, origin), = goals
            c.SetTransformAndSolve3(_transform([*rows[0], *rows[1], *rows[2], *origin, 1, 0, 0, 0]), True)
        if not all(_is_at(*goal) for goal in goals):
            for goal in goals:
                _placed_at(*goal)
        SW.rebuild(doc)
        for c, rows, origin in goals:
            if not _is_at(c, rows, origin):
                got = [round(to_mm(v), 3) for v in _pose(c)[1]]
                raise SwError(f"{c.Name2} cannot go to {[round(to_mm(v), 3) for v in origin]}"
                              + (f" turned by {[round(v, 3) for v in rotation]}" if rotation is not None else "")
                              + f": its mates hold it ({', '.join(_held_by(doc, c.Name2)) or 'or those of its partners'}; nearest {got}). Nothing was moved. "
                              "Move its partners with it, or change the mate: its value with set_dimensions, or suppress it with feature_action.")


def _anew(doc: Any, old: Any, path: Path, configuration: str | None) -> tuple[Any, list[str]]:
    """Another component of a file in the place of one; returns it and the mates that went with the old one."""
    (rows, origin), fixed, name, number = _pose(old), bool(old.IsFixed()), old.Name2, old.GetID()
    held = _held_by(doc, name)
    new = g.find_component(doc, insert_component(path=str(path), configuration=configuration)["component"])
    _placed_at(new, rows, origin)
    _set_fixed(doc, new, fixed)
    doc.ClearSelection2(True)
    old.Select4(False, None, False)
    doc.Extension.DeleteSelection2(SW.C.swDelete_Absorbed)
    doc.ClearSelection2(True)
    if any(c.GetID() == number for c in g.components(doc) if "/" not in c.Name2):
        raise SwError(f"{new.Name2} stands where {name} was to be replaced, but SolidWorks did not delete {name}: delete one of the two with feature_action.")
    return new, [n for n in held if g.feature_by_name(doc, n) is None]


@contextlib.contextmanager
def _awake(doc: Any, ids: set[int]) -> Iterator[None]:
    """Suppressed components loaded while their file is exchanged. SolidWorks knows files by a number, and a component that sleeps through it
    keeps the number of the old one: once it is brought back, SolidWorks would ask for that file in a dialog."""
    asleep = lambda: [c for c in g.components(doc) if "/" not in c.Name2 and c.GetID() in ids and g.is_suppressed(c) and not g.is_missing(c)]
    numbers = {c.GetID() for c in asleep()}
    try:
        for c in asleep():
            c.SetSuppression2(SW.C.swComponentFullyResolved)
        if left := asleep():
            raise SwError(f"{', '.join(c.Name2 for c in left)} is suppressed, and SolidWorks does not load it, which it has to be to get another file. Nothing was replaced.")
        yield
    finally:
        for c in g.components(doc):
            if "/" not in c.Name2 and c.GetID() in numbers:
                c.SetSuppression2(SW.C.swComponentSuppressed)


def _replace(doc: Any, comps: list[Any], path: str | None, configuration: str | None, all_instances: bool) -> tuple[list[Any], str]:
    """Another file in the place of components; returns the components that hold it now, and what it cost, if anything."""
    if not path:
        raise SwError("replace needs path (the part or sub-assembly file to put there).")
    p = known_as(app().path(path, must_exist=True, suffixes=(".sldprt", ".sldasm")))
    for c in comps:
        old = Path(c.GetPathName())
        if old.name.lower() == p.name.lower():
            raise SwError(f"{c.Name2} already is a {old.name}: SolidWorks does not replace a file by one of the same name. Rename one of them; "
                          "for another configuration of the same file use action='configuration'.")
        model = SW.cast(c.GetModelDoc2(), "IModelDoc2")
        if model is not None and model.GetSaveFlag() and not c.IsVirtual:
            raise SwError(f"{old.name} has changes that are not saved, and SolidWorks closes it when it is replaced: save it first.")
    ids, names = {c.GetID() for c in comps}, ", ".join(c.Name2 for c in comps)
    missing = {c.GetID() for c in comps if g.is_missing(c)}
    same = {c.GetPathName().lower() for c in comps}
    if all_instances:
        ids |= {c.GetID() for c in g.components(doc) if "/" not in c.Name2 and c.GetPathName().lower() in same}
    C = SW.C
    anew, gone = [], []
    with _loaded(doc, p) as model, _keeping_configuration(model), _awake(doc, ids):
        known = list(model.GetConfigurationNames() or [])
        if configuration:
            _check_configuration(configuration, known, p.name)
        doc.ClearSelection2(True)
        for c in comps:
            c.Select4(True, None, False)
        done = SW.assembly(doc).ReplaceComponents2(str(p), configuration or "", all_instances, C.swReplaceComponentsConfiguration_MatchName, True)
        doc.ClearSelection2(True)
        now = [c for c in g.components(doc) if "/" not in c.Name2 and c.GetID() in ids]
        # What was left out for want of its file stays suppressed when it gets one, and comes back only with that file under another name:
        # SolidWorks knows files by a number that they keep. For one of another number it would ask for the right file in a dialog when it
        # is loaded, but not while the file is open; so that is tried here, and what stays suppressed is inserted anew.
        for i, c in enumerate(now):
            if done and g.is_suppressed(c) and (c.GetID() in missing or all_instances and missing):
                c.SetSuppression2(C.swComponentFullyResolved)
                if g.is_suppressed(c):
                    was = c.ReferencedConfiguration
                    now[i], lost = _anew(doc, c, p, configuration or (was if was in known else None))
                    anew.append(now[i].Name2)
                    gone += [n for n in lost if n not in gone]
    SW.rebuild(doc)
    if not done or len(now) != len(ids) or any(not same_file(c.GetPathName(), p) for c in now):
        raise SwError(f"SolidWorks did not replace {names} by {p.name}; list_components shows what is there now.")
    if not anew:
        return now, ""
    return now, (f"{p.name} is not the missing file under another name, and SolidWorks takes no other one in its place: {', '.join(anew)} was inserted anew where {names} stood."
                 + (f" The mates of the missing component went with it ({', '.join(gone)}): add them again." if gone else ""))


@tool(WRITES)
def edit_component(
    components: Annotated[list[str], Field(min_length=1, description="Names from list_components, e.g. ['Bolt-1', 'Bolt-2'].")],
    action: Annotated[Literal["move", "fix", "float", "hide", "show", "configuration", "replace", "resolve"], Field(description=(
        "move: to position, by offset and/or to rotation; fix: hold it where it is; float: leave it to its mates; hide or show "
        "it; configuration: use another configuration of its file; replace: put another file (path) in its place, with its mates; "
        "resolve: load lightweight components fully."))],
    position: Annotated[list[float] | None, Field(description="move one component: where its origin goes, assembly mm [x, y, z].")] = None,
    offset: Annotated[list[float] | None, Field(description="move: shift by [dx, dy, dz] mm along the assembly axes. Several components move together.")] = None,
    rotation: Annotated[list[float] | None, Field(description=(
        "move: orientation as [rx, ry, rz] degrees about the assembly's X, then Y, then Z axis, as in insert_component and "
        "list_components ([0, 0, 0] is as modelled; it is not added to the present one)."))] = None,
    path: Annotated[str | None, Field(description="replace: the part or sub-assembly file.")] = None,
    configuration: Annotated[str | None, Field(description="configuration, replace: name of the configuration, e.g. '-002'.")] = None,
    all_instances: Annotated[bool, Field(description="configuration, replace: do it to every top-level instance of the same file.")] = False,
) -> dict:
    """Change components of the active assembly after they were inserted: move or turn, fix, float, hide, show, swap the
    configuration or the file. A move that the mates do not allow is refused. Returns where the components are now, what else
    moved with them, and mates that no longer work. Suppress or delete them with feature_action."""
    doc = SW.active("assembly")
    comps = [g.find_component(doc, c.removeprefix("comp:").strip()) for c in components]
    if action not in ("hide", "show", "resolve") and (inner := [c.Name2 for c in comps if "/" in c.Name2]):
        raise SwError(f"{', '.join(inner)} belongs to a sub-assembly: open that and change it there, or give the sub-assembly's name.")
    if gone := [c.Name2 for c in comps if g.is_suppressed(c)] if action != "replace" else []:
        why = "its file is missing" if any(g.is_missing(c) for c in comps) else "bring it back first with feature_action(action='unsuppress')"
        raise SwError(f"{', '.join(gone)} is not loaded: {why}. Nothing was changed.")
    C, cost = SW.C, ""
    start = {c.GetID(): _pose(c) for c in g.components(doc) if "/" not in c.Name2}
    broken = _broken_mates(doc)
    if action == "move":
        _move(doc, comps, position, offset, rotation)
    elif action in ("fix", "float"):
        for c in comps:
            _set_fixed(doc, c, action == "fix")
        if stuck := [c.Name2 for c in comps if bool(c.IsFixed()) != (action == "fix")]:
            raise SwError(f"SolidWorks did not {action} {', '.join(stuck)}.")
        SW.rebuild(doc)
    elif action in ("hide", "show"):
        for c in comps:
            c.Visible = C.swComponentHidden if action == "hide" else C.swComponentVisible
        if stuck := [c.Name2 for c in comps if bool(c.IsHidden(False)) != (action == "hide")]:
            raise SwError(f"SolidWorks did not {action} {', '.join(stuck)}.")
        doc.GraphicsRedraw2()
    elif action == "configuration":
        if not configuration:
            raise SwError("Give the name of the configuration.")
        if all_instances:
            files = {c.GetPathName().lower() for c in comps}
            comps = [c for c in g.components(doc) if "/" not in c.Name2 and c.GetPathName().lower() in files]
        for c in comps:
            _check_configuration(configuration, c.GetConfigurationNames(), Path(c.GetPathName()).name)
        for c in comps:
            with _keeping_configuration(SW.cast(c.GetModelDoc2(), "IModelDoc2")):
                c.ReferencedConfiguration = configuration
        SW.rebuild(doc)
        if stuck := [c.Name2 for c in comps if c.ReferencedConfiguration != configuration]:
            raise SwError(f"SolidWorks did not switch {', '.join(stuck)} to '{configuration}'.")
    elif action == "replace":
        comps, cost = _replace(doc, comps, path, configuration, all_instances)
    else:
        for c in comps:
            c.SetSuppression2(C.swComponentFullyResolved)
        if stuck := [c.Name2 for c in comps if c.GetSuppression2() not in (C.swComponentFullyResolved, C.swComponentResolved)]:
            raise SwError(f"SolidWorks did not load {', '.join(stuck)} fully.")
    unsolved = lambda: [c for c in g.components(doc) if "/" not in c.Name2 and not g.is_suppressed(c) and not c.IsFixed() and c.GetConstrainedStatus() == C.swNoSolution]  # noqa: E731
    for c in unsolved():  # what it says of a replaced component until that is placed, be it where it stands
        c.SetTransformAndSolve2(c.Transform2)
    if unsure := unsolved():
        # after a move SolidWorks says this of components whose mates are fine, until it solves them anew: fixing and floating one
        # makes it do so. A forced rebuild would too, but marks every part as changed.
        _set_fixed(doc, unsure[0], True)
        _set_fixed(doc, unsure[0], False)
    out: dict[str, Any] = {"action": action, "components": [_component_row(c) for c in comps]}
    ids = {c.GetID() for c in comps}
    top = [c for c in g.components(doc) if "/" not in c.Name2 and c.GetID() not in ids]  # the ids of a sub-assembly's components start again at 1
    if moved := [c.Name2 for c in top if (was := start.get(c.GetID())) and not _is_at(c, *was)]:
        out["also_moved"] = sorted(moved)
    warnings = [cost] if cost else []
    if errors := {n: e for n, e in _broken_mates(doc).items() if n not in broken}:
        out["mate_errors"] = errors
        warnings.append("The mates in mate_errors no longer find what they held, or contradict others: delete them with feature_action and add them again.")
    if action == "replace" and (asleep := [c.Name2 for c in comps if g.is_suppressed(c)]):
        warnings.append(f"{', '.join(asleep)} has its new file and is suppressed as before; feature_action(action='unsuppress') brings it back.")
    if warnings:
        out["warning"] = " ".join(warnings)
    return out


_AXES = {"x": 0, "y": 1, "z": 2}
_ROT_AXES = {"x": 1, "y": 2, "z": 0}  # rotation ring index of the explode triad for each assembly axis (measured)
_STEP_KEYS = {"components", "direction", "distance", "rotate", "axis", "radial"}


def _explode_plan(doc: Any, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The steps with their defaults, every one of them checked before the first is added to the model."""
    plan = []
    for i, st in enumerate(steps):
        if extra := sorted(set(st) - _STEP_KEYS):
            raise SwError(f"steps[{i}] has no {', '.join(extra)}; it takes {', '.join(sorted(_STEP_KEYS))}.")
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
                raise SwError(f"steps[{i}]: a radial step only moves; rotate in a step of its own about x, y, z or a reference.")
        elif direction.lstrip("-+").lower() not in _AXES:
            if "@" not in direction and ":" not in direction:
                raise SwError(f"steps[{i}]: direction must be x, y, z, -x, -y, -z, or an edge, axis or planar face reference.")
            if angle and st.get("axis"):
                raise SwError(f"steps[{i}]: a step along a reference turns about that direction; leave axis out, or turn about x, y or z in a step of its own.")
            step["ref"] = g.resolve(doc, direction)
            if angle:
                step["way"] = _way_of(doc, direction, step["ref"])
        else:
            direction = direction.lower()
            step["axis"] = str(st.get("axis") or direction.lstrip("-+")).lower()
            if step["axis"] not in _ROT_AXES:
                raise SwError(f"steps[{i}]: axis must be x, y or z.")
        plan.append({**step, "direction": direction})
    return plan


def _way_of(doc: Any, name: str, ref: g.Ref) -> list[float]:
    """The direction of a reference in the assembly: a face's normal, an axis, or an edge from its start to its end."""
    from .tools_motion import _line_of

    way = _line_of(doc, name)[1]
    if ref.kind == "edge" and SW.cast(ref.obj.GetCurve(), "ICurve").IsLine():
        start, end = g.edge_ends(ref.obj, SW.cast(ref.obj.GetCurveParams3(), "ICurveParamData"))
        owner = g.component_of(name)
        run = [b - a for a, b in zip(start, end)]
        run = g.Placement(g.find_component(doc, owner)).direction(run) if owner else run
        if sum(a * b for a, b in zip(run, way)) < 0:
            way = [-c for c in way]
    return way


def _half_turn(deg: float) -> float:
    """An angle as it is seen afterwards: -180 to 180 deg, whole turns left out."""
    return deg - 360 * round(deg / 360)


def _turned_along(doc: Any, i: int, st: dict[str, Any], step: Any, home: dict[str, tuple]) -> dict[str, Any]:
    """Make a step that is to move along a reference and turn about it do so, whatever sense SolidWorks gives the two: both are
    measured from where the components were before the step (`home`), and turned over where they run the other way."""
    way, dist, angle, name = st["way"], st["distance"], st["rotate"], st["direction"]
    turn = _half_turn(math.copysign(1.0, dist or 1.0) * angle)  # right-handed about the way it moves

    def seen() -> dict[str, tuple[float, float]]:
        """How far each component went along the reference (mm) and turned about it (deg, right-handed)."""
        SW.rebuild(doc)
        out = {}
        for n, (rows, at) in home.items():
            r, p = _pose(g.find_component(doc, n))
            deg, axis = _relative_rotation(rows, r)
            about = sum(a * b for a, b in zip(axis, way))
            if deg > 0.01 and abs(about) < 0.9999:
                raise SwError(f"steps[{i}]: SolidWorks turned {n} about {axis} and not about {name}. Give an edge or an axis as the direction.")
            out[n] = to_mm(sum((q - o) * w for o, q, w in zip(at, p, way))), deg * (1 if about >= 0 else -1)
        return out

    def off(got: dict[str, tuple[float, float]], k: int, want: float) -> bool:
        return any(abs(_half_turn(v[k] - want) if k else v[k] - want) > 0.01 for v in got.values())

    step.SetExplodeDirection(st["ref"].obj, 2)
    step.SetRotationAxis(st["ref"].obj, 0)  # after the step exists: selected for it, an entity counts once, as its direction
    got = seen()
    if off(got, 0, dist):
        step.ReverseTranslationDirection = not step.ReverseTranslationDirection
        got = seen()
    if off(got, 1, turn):
        step.ReverseRotationDirection = not step.ReverseRotationDirection
        got = seen()
    if off(got, 0, dist) or off(got, 1, turn):
        n, (far, deg) = next(iter(got.items()))
        raise SwError(f"steps[{i}]: along {name} SolidWorks moved {n} by {far:.3f} mm and turned it by {deg:.3f} deg, instead of {dist:g} mm and {turn:g} deg.")
    out: dict[str, Any] = {"measured": {n: {"moved_mm": round(far, 3) + 0.0, "turned_deg": round(deg, 3) + 0.0} for n, (far, deg) in got.items()}}
    if len(home) > 1 and abs(turn) > 0.1:
        (r0, a0), (_, b0) = list(home.values())[:2]
        (r1, a1), (_, b1) = (_pose(g.find_component(doc, n)) for n in list(home)[:2])
        before, after = ([q - p for p, q in zip(u, v)] for u, v in ((a0, b0), (a1, b1)))
        own = [sum(before[k] * r0[j][k] for k in range(3)) for j in range(3)]  # turned as one the distance between them turns as well
        group = math.dist(after, [sum(own[j] * r1[j][k] for j in range(3)) for k in range(3)]) < 1e-6
        out["turned"] = "together, about one axis" if group else "each about an axis of its own"
    return out


def _explode_step(doc: Any, cfg: Any, i: int, st: dict[str, Any], added: list[str]) -> dict:
    """Add one checked step; its name goes to `added` as soon as it exists."""
    comps, dist, angle, direction = st["components"], st["distance"], st["rotate"], st["direction"]
    home = {}
    if st["ref"] and angle:  # what it does is measured, so what was there before it has to be shown
        SW.assembly(doc).ShowExploded2(True, list(SW.assembly(doc).GetExplodedViewNames() or [""])[0])
        SW.rebuild(doc)
        home = {n: _pose(g.find_component(doc, n)) for n in comps}
    doc.ClearSelection2(True)
    for c in comps:
        g.select(doc, f"comp:{c}", mark=1)
    if st["radial"]:  # SolidWorks takes the axis through the centre of the ring, square to its plane
        res = cfg.AddRadialExplodeStep(mm(dist), 0.0, False)
    elif st["ref"] and angle:
        res = cfg.AddExplodeStep2(mm(abs(dist)), -1, False, math.radians(abs(angle)), 0, False, False, False)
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
    if st["ref"] and angle:
        return {"components": comps, "direction": direction, "distance": dist, "rotate": angle, **_turned_along(doc, i, st, step, home)}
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
        "to its end; 'axis:Comp-1/Axis1') or square to a planar face or a plane ('face@Comp-1/x,y,z', along its normal; "
        "'plane:Comp-1/Top'); a negative distance reverses it "
        "(the result reports how far each component moved). With a reference, rotate turns the parts about that direction, through their own "
        "middle, right-handed seen along the way they move, as a bolt is screwed out (measured says what came of it). A step may only rotate (distance 0). "
        "{components, radial: true, distance} moves a ring of parts "
        "(bolts around a flange, fasteners around a bulkhead) straight out from their common centre axis. Omit steps to "
        "just show or hide the exploded view."))] = None,
    show: Annotated[bool, Field(description="Show the assembly exploded (true) or collapsed (false) afterwards.")] = True,
) -> dict:
    """Exploded view of the active assembly for assembly instructions, manuals and drawings (add_view or
    edit_view with exploded=true shows it on a drawing)."""
    doc = SW.active("assembly")
    asm = SW.assembly(doc)
    cfg = SW.cast(doc.ConfigurationManager.ActiveConfiguration, "IConfiguration")
    plan = _explode_plan(doc, steps or [])
    moved_names = sorted({c for st in plan for c in st["components"]})
    done = []
    if plan:
        new = not list(asm.GetExplodedViewNames() or [])
        if new:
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
            name = list(asm.GetExplodedViewNames() or [""])[0]
            asm.ShowExploded2(False, name)
            if new and doc.Extension.SelectByID2(name, "EXPLODEDVIEWS", 0, 0, 0, False, 0, None, 0):  # an empty view is no use either
                doc.Extension.DeleteSelection2(0)
            doc.ClearSelection2(True)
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
    components are not counted, envelopes and those excluded from the bill are named in excluded, and components whose file
    is missing in file_missing."""
    doc = SW.active("assembly")
    asm = SW.assembly(doc)
    if asm.GetLightWeightComponentCount():
        asm.ResolveAllLightWeightComponents(False)  # they give no properties or material
    mass = SW.cast(doc.Extension.CreateMassProperty2(), "IMassProperty2") if g.components(doc) else None
    if mass is not None:
        mass.UseSystemUnits = True
        mass.IncludeHiddenBodiesOrComponents = True  # SolidWorks remembers this from the last time, also from its own dialog
        mass.Recalculate()
    whole = mass.Mass * 1000 if mass is not None else 0.0
    rows: dict[tuple[str, str], dict] = {}
    bare: dict[tuple[str, str], str] = {}  # parts without a material, also inside sub-assemblies
    excluded, unread, missing = [], [], []
    for c in sorted(g.components(doc), key=lambda c: c.Name2.count("/")):  # a sub-assembly comes before what it holds
        name = c.Name2
        if g.is_missing(c):
            missing.append(name)
            continue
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
            with keeping_configuration(model):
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
    if missing:
        out["file_missing"] = missing
        warnings.append(f"The file of {', '.join(missing)} is missing, so SolidWorks left it out: it is not counted here.")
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


def _box_gap(a: Any, b: Any) -> float:
    """Distance between two boxes (x, y, z of the lower, then of the upper corner): what they hold is at least that far apart."""
    return math.hypot(*(max(0.0, b[i] - a[i + 3], a[i] - b[i + 3]) for i in range(3)))


_MOST_PAIRS = 1000  # pairs of parts measured in one call: each takes about 0.1 s


def _clearances(doc: Any, minimum: float, names: list[str] | None, whole: bool, clashes: list[list[str]], missing: list[str]) -> dict:
    """The distances (mm) between components: of every pair of the named ones, or of what comes closer than `minimum`
    where one or none is named. `missing` are the components that cannot be measured for want of their files."""
    comps = g.components(doc)
    envelopes = g.envelopes(comps)
    parts = [(c.Name2, c, list(c.GetBox(False, False) or [])) for c in comps
             if c.GetPathName().lower().endswith(".sldprt") and not g.is_suppressed(c) and not g.belongs(c.Name2, envelopes)]
    parts = [(n, c, box) for n, c, box in parts if len(box) == 6]

    def inside(name: str) -> list[tuple[str, Any, list[float]]]:
        found = [p for p in parts if _ties({p[0]}, name)]
        if not found:
            raise SwError(f"{name} has no part to measure to ({'its file is missing' if g.belongs(name, missing) else 'suppressed, an envelope, or empty'}).")
        return found

    named = [g.find_component(doc, n.removeprefix("comp:").strip()).Name2 for n in names or []]
    if len(named) != len(set(named)) or any(_ties({a}, b) for a in named for b in named if a != b):
        raise SwError("Name each component once, and none together with a sub-assembly that holds it.")
    others = sorted({n.split("/")[0] if whole else n for n, *_ in parts})
    if len(named) == 1:
        pairs = [(named[0], n) for n in others if not _ties({n}, named[0]) and not _ties({named[0]}, n)]
    else:
        pairs = [(a, b) for i, a in enumerate(named or others) for b in (named or others)[i + 1:]]
    groups = {n: inside(n) for n in {n for pair in pairs for n in pair}}
    todo = []
    for a, b in pairs:
        near = sorted(((_box_gap(p[2], q[2]), p, q) for p in groups[a] for q in groups[b]), key=lambda t: t[0])
        if len(named) > 1 or near[0][0] < mm(minimum):
            todo.append((a, b, near))
    if (n := sum(1 if len(named) > 1 else sum(gap < mm(minimum) for gap, *_ in near) for *_, near in todo)) > _MOST_PAIRS:
        raise SwError(f"{n} pairs of parts lie so close together that they have to be measured one by one, more than the {_MOST_PAIRS} of one call. "
                      "Name the components that matter, or give a smaller minimum_clearance.")

    def clash(p: str, q: str) -> bool:
        return any(any(g.belongs(p, [x]) for x in c) and any(g.belongs(q, [x]) for x in c) for c in clashes)

    rows, touching, unread = [], [], []
    for a, b, near in todo:
        best: tuple[float, Any, Any, str, str, bool] | None = None
        contact = False
        for gap, p, q in sorted(near, key=lambda t: (t[0], not clash(t[1][0], t[2][0]))):  # nothing is closer than parts that clash
            if best is not None and gap >= best[0] or len(named) < 2 and gap >= mm(minimum):
                break
            d, at, to = doc.ClosestDistance(p[1], q[1])
            overlap = 0 <= d < 1e-8 and clash(p[0], q[0])
            if d < 0:
                unread.append([p[0], q[0]])
            elif len(named) < 2 and d < 1e-8 and not overlap:
                contact = True  # a motor on its mount; the propeller on that motor can still come too close
            elif best is None or d < best[0]:
                best = (d, at, to, p[0], q[0], overlap)
        if contact:
            touching.append([a, b])
        if best is None or (len(named) < 2 and best[0] >= mm(minimum)):
            continue
        d, at, to, p, q, overlap = best
        row = {"components": [a, b], "distance_mm": round(to_mm(d), 4), "ok": to_mm(d) >= minimum - 1e-6,
               "nearest_points_mm": [[round(to_mm(v), 3) + 0.0 for v in x] for x in (at, to)]}
        if [p, q] != [a, b]:
            row["between"] = [p, q]
        if overlap:
            row["interferes"] = True
        rows.append(row)
    unknown = [n for n in missing if len(named) < 2 or g.belongs(n, named)]
    out: dict[str, Any] = {"minimum_clearance_mm": minimum, "clearance_ok": all(r["ok"] for r in rows) and not unread and not unknown, "pairs": len(pairs),
                           "clearances": sorted(rows, key=lambda r: r["distance_mm"])}
    if touching:
        out["touching"] = touching
    if unread:
        out["not_measured"] = unread
        out["warning"] = "SolidWorks could not measure the pairs in not_measured (parts without a solid body?)."
    return out


@tool(READ_ONLY)
def interference_check(
    coincident_as_interference: Annotated[bool, Field(description="Report touching faces as interference.")] = False,
    treat_subassemblies_as_components: Annotated[bool, Field(description=(
        "Take each sub-assembly as one component, so clashes between its own parts are not reported."))] = False,
    bodies_within_parts: Annotated[bool, Field(description="Also report overlaps between the bodies of one multibody part.")] = False,
    minimum_clearance: Annotated[float | None, Field(gt=0, description=(
        "Also measure clearances: report components that come closer than this (mm), e.g. 5 for a propeller tip."))] = None,
    components: Annotated[list[str] | None, Field(description=(
        "minimum_clearance: measure between these, each pair of them whatever the distance (sub-assemblies as a whole), or, for "
        "one name, from it to everything else; default all parts."))] = None,
) -> dict:
    """Find interfering components in the active assembly, those inside sub-assemblies included, with the interference
    volume; those that somebody marked as ignored in SolidWorks are listed in ignored and not counted. With minimum_clearance
    also how close components come to each other (clearances, with the nearest points in assembly mm). Parts that touch, as
    mated ones do, are listed in touching and not counted as too close unless both are named. clearance_ok is also false when
    something could not be measured (not_measured, file_missing). An exploded assembly is checked as assembled."""
    if components is not None and minimum_clearance is None:
        raise SwError("components is for the clearance check: give minimum_clearance (mm) with it.")
    doc = SW.active("assembly")
    asm = SW.assembly(doc)
    mgr = SW.cast(asm.InterferenceDetectionManager, "IInterferenceDetectionMgr")
    mgr.TreatCoincidenceAsInterference = coincident_as_interference
    mgr.TreatSubAssembliesAsComponents = treat_subassemblies_as_components
    mgr.IncludeMultibodyPartInterferences = bodies_within_parts
    mgr.ShowIgnoredInterferences = True  # otherwise it leaves them out without a word
    rows, ignored = [], []
    try:
        for it in SW.cast_all(mgr.GetInterferences() or [], "IInterference"):
            comps = [SW.cast(c, "IComponent2").Name2 for c in (it.Components or [])]
            (ignored if it.Ignore else rows).append({"components": comps, "volume_mm3": round(it.Volume * 1e9, 4)})
    finally:
        mgr.Done()
    out: dict[str, Any] = {"interferences": len(rows), "items": rows}
    warnings = []
    if ignored:
        out["ignored"] = ignored
        warnings.append(f"{len(ignored)} more marked as ignored in SolidWorks (listed in ignored) are not counted: see that they are meant, as a press fit is.")
    warnings += g.note_missing(g.components(doc), out, "it was not checked against anything.")
    if minimum_clearance is not None:
        # an overlap that somebody accepted is a contact, unless the two are asked about by name
        clashes = [r["components"] for r in rows + (ignored if len(components or []) > 1 else []) if r["volume_mm3"] > 0]
        with _collapsed(doc):  # distances are measured as shown
            found = _clearances(doc, minimum_clearance, components, treat_subassemblies_as_components, clashes, out.get("file_missing", []))
        warnings += [found.pop("warning")] if "warning" in found else []
        out.update(found)
    if warnings:
        out["warning"] = " ".join(warnings)
    return out


@contextlib.contextmanager
def _collapsed(doc: Any) -> Iterator[None]:
    """The assembly as assembled while the body runs, and exploded again afterwards if it was."""
    asm, exploded = SW.assembly(doc), bool(doc.IsExploded())
    names = list(asm.GetExplodedViewNames() or [""]) if exploded else [""]
    name = names[0] if len(names) == 1 else SW.cast(doc.Extension, "IModelDocExtension").IsExploded()[1]  # of several the one that is shown
    if exploded:
        asm.ShowExploded2(False, name)
        SW.rebuild(doc)
    try:
        yield
    finally:
        if exploded:
            asm.ShowExploded2(True, name)
            SW.rebuild(doc)


def _places(doc) -> list[list[float]]:
    """Where every part instance is and how it is turned, to check that a restructure moved nothing. A lightweight or
    suppressed one tells that too, though it gives no geometry."""
    parts = [c for c in g.components(doc) if c.GetPathName().lower().endswith(".sldprt")]
    return [list(SW.cast(c.GetSpecificTransform(True), "IMathTransform").ArrayData)[:12] for c in parts]


_NO_UNDO = ("SolidWorks keeps no undo step for that: close the assembly without saving, which drops other unsaved work too, or put them back with edit_component "
            "(those inside a sub-assembly with that open) and check their mates.")


def _moved(before: list[list[float]], after: list[list[float]]) -> bool:
    """Whether the instances stand in other places than before; which is which is lost, as they get other names."""
    left = list(after)
    for was in before:
        same = next((i for i, now in enumerate(left) if max(abs(a - b) for a, b in zip(was, now)) < 1e-6), None)
        if same is None:
            return True
        del left[same]
    return bool(left)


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
    before = _places(doc)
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
        if SW.app.GetOpenDocumentByName(str(known_as(target))) is not None:
            raise SwError(f"{target.name} is open in SolidWorks, by itself or in an assembly, so it cannot be replaced; close it or give another path.")
        if not sub.SaveVirtualComponent(str(target)) or not target.exists():
            raise SwError(f"SolidWorks could not save {label} to {target}.")
        SW.rebuild(doc)
        saved = next((c for c in g.components(doc) if not c.IsVirtual and Path(c.GetPathName()).resolve() == target.resolve()), None)
        if saved is None:
            raise SwError(f"{target.name} was written but the assembly does not reference it.")
        if _moved(before, _places(doc)):
            raise SwError(f"Saving out moved components. {_NO_UNDO} {target.name} was written and stays; overwrite=true saves to it again.")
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
    if _moved(before, _places(doc)):
        raise SwError(f"The restructure moved components. {_NO_UNDO}")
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


def _swing(path: list[list[list[float]]], at: list[float] | None = None) -> tuple[list[float], list[float] | None, float]:
    """How far a part has turned (deg) at each of a series of orientations, whole turns included and with a sign about the
    axis, which comes second; third the largest step between two of them (half a turn or more in one step cannot be told
    from a turn the other way). A part that turns about more than one axis has no such count: for that the plain turns from
    the first orientation, and no axis.

    `at` are the positions of a drive (exact, and close together at first) at which the orientations were seen. An orientation
    does not show whole turns, so with them a step counts as the turn that comes nearest to what the steps before it let
    expect: a part geared up counts right however often it goes round. The third is then how far off that was, three times
    over where a step is a good part of a turn, as there a rate that changes can hide a turn: above 120 it is not sure."""
    led = bool(at)
    at, least = at or [0.0] * len(path), 0.05 if led else 1.0  # deg
    seen, total, about, largest, last, steady = [], 0.0, None, 0.0, path[0], True
    base, rates = at[0], []
    for r, v in zip(path, at):
        step, ax = _relative_rotation(last, r)
        guess = statistics.median(rates[-3:]) * (v - base) if rates else 0.0  # a single leap does not spoil it
        if step >= least or abs(guess) > 180:  # less is too little for a reliable axis: it counts with the next ones
            about, last = about or ax, r
            along = sum(a * b for a, b in zip(ax, about))
            steady = steady and (abs(along) >= 0.999 or step < least)
            turn = math.copysign(step, along)
            turn += 360 * round((guess - turn) / 360)
            largest = max(largest, abs(turn - guess) * (3 if abs(guess) > 120 else 1))
            total += turn
            if abs(v - base) > 1e-9:
                rates.append(turn / (v - base))
                base = v
        seen.append((total, *_relative_rotation(path[0], r)))
    if not steady and not led and (jolted := _jolted(path, about)):
        return jolted
    if not steady:
        return [net for _, net, _ in seen], None, 0.0
    about = about or max(seen, key=lambda s: s[1])[2]
    turns = []
    for total, net, axis in seen:
        net = math.copysign(net, sum(a * b for a, b in zip(axis, about)))
        turns.append(net + 360 * round((total - net) / 360))
    return turns, about, largest


def _jolted(path: list[list[list[float]]], about: list[float]) -> tuple[list[float], list[float], float] | None:
    """The turns about an axis, as _swing gives them, of a part that is shaken on its way, as by a stop that it hits: its small steps then go about any axis,
    but its own hardly tips. None for one that does turn about another."""

    def about_it(r0: list[list[float]], r1: list[list[float]]) -> tuple[float, float]:
        """How far r1 is turned from r0 about the axis, and how far the axis is tipped (deg)."""
        ang, ax = _relative_rotation(r0, r1)
        half, along = math.radians(ang) / 2, max(-1.0, min(1.0, sum(a * b for a, b in zip(ax, about))))
        return math.degrees(2 * math.atan2(math.sin(half) * along, math.cos(half))), math.degrees(2 * math.asin(math.sin(half) * math.sqrt(1 - along * along)))

    steps = [about_it(a, b)[0] for a, b in zip(path, path[1:])]
    turns, tipped, total = [0.0], 0.0, 0.0
    for r, step in zip(path[1:], steps):
        net, tip = about_it(path[0], r)
        total += step
        turns.append(net + 360 * round((total - net) / 360))
        tipped = max(tipped, tip)
    return (turns, about, max(map(abs, steps))) if tipped < min(2.0, max(map(abs, turns)) / 10) else None


def _turned(path: list[list[list[float]]]) -> tuple[float, list[float], float]:
    """How far a part has turned at the end of a series of orientations: the angle (deg), its axis, and the largest step."""
    turns, about, largest = _swing(path)
    if not largest or about is None:
        return *_relative_rotation(path[0], path[-1]), 0.0
    return abs(turns[-1]), ([-a + 0.0 for a in about] if turns[-1] < 0 else about), largest


def _check_angle_limit(lim: dict[str, Any], start: dict, frames: list[tuple[float, dict]]) -> None:
    """How far the first component of a limit angle mate turned against the second in a study, and when it passed a limit.
    Nothing tells which way the mate counts up, so what one of the two ways allows is passed only possibly."""
    first, second = lim["components"][:2]
    still = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]

    def turn(at: dict, name: str) -> list[list[float]]:
        return at.get(name) or (start[name][0] if name in start else still)  # one that is fixed, or the assembly itself

    def seen(at: dict) -> list[list[float]]:  # the axes of the first in the coordinates of the second
        return [[sum(a * b for a, b in zip(u, v)) for v in turn(at, second)] for u in turn(at, first)]

    turns, axis, _ = _swing([seen({}), *(seen(at) for _, at in frames)])
    lim["turned_deg"] = [round(min(turns), 3) + 0.0, round(max(turns), 3) + 0.0]
    slack = 0.05  # deg; Basic Motion is no more exact
    if axis and max(map(abs, turns)) > slack:
        lim["axis"] = [round(sum(axis[j] * v[i] for j, v in enumerate(turn({}, second))), 4) + 0.0 for i in range(3)]
    passed = [next((t for (t, _), v in zip(frames, turns[1:]) if not lim["minimum"] - slack <= lim["start"] + way * v <= lim["maximum"] + slack), None) for way in (1, -1)]
    if axis and None not in passed:
        lim["exceeded_at_s"] = round(max(passed), 4)
    elif known := [t for t in passed if t is not None]:
        lim["possibly_exceeded_at_s"] = round(min(known), 4)


@tool(WRITES)
def motion_study(
    motors: Annotated[list[dict[str, Any]] | None, Field(description=(
        "Motors: {face: 'face@Comp-1/x,y,z' (a cylindrical face for rotary, a planar face for linear), kind: 'rotary' | 'linear', reverse, "
        "and one of: rpm (rotary, at most 120: Basic Motion turns no faster) or speed (linear, mm/s); "
        "move {by, duration, start} (a travel, eased in and out); oscillate {amplitude, frequency} (Hz, to either side of the start) or "
        "{travel, frequency} (from the start and back); table [[0, 0], [t, travel], ...] (a smooth curve through the points; "
        "hold: true keeps the last to the end); formula '25*sin(2*pi*t)' (t in s, angles of sin in radians)}. Travel is from the start, "
        "in deg (rotary) or mm (linear)."))] = None,
    duration: Annotated[float, Field(gt=0, description="Study length in seconds.")] = 1.0,
    times: Annotated[list[float] | None, Field(description="Times (s) to report the components at; default the end.")] = None,
    gravity: Annotated[dict[str, Any] | None, Field(description=(
        "{direction, strength}: the way it pulls, '-y' or another axis of the assembly with its sign, or a plane or flat face it pulls square onto; "
        "strength in m/s2, default 9.80665. Parts that neither a mate, 'fix' nor a contact holds fall."))] = None,
    contacts: Annotated[list[list[str]] | None, Field(description=(
        "Components whose solid bodies stop each other, e.g. [['Ball-1', 'Plate-1']]; without it they pass through each other. Each entry names two or more, every "
        "one of which can touch the others. Friction and bounce cannot be set."))] = None,
    springs: Annotated[list[dict[str, Any]] | None, Field(description=(
        "{between: [reference, reference], stiffness (N/mm), free_length (mm, 5 or more)}: pulls when longer than that and pushes when shorter. References: "
        "'vertex@Arm-1/x,y,z', a full round edge (its centre) or 'point:Arm-1/origin'; 'point:origin' is a point of the assembly."))] = None,
) -> dict:
    """Motion study of the active assembly (Basic Motion) driven by motors, gravity and springs, with contact between the
    components that are named: calculates it and reports how far every component has moved and turned at the given times.
    turned_deg counts whole turns: 450 is a turn and a quarter about axis. The study stays in the assembly for playback and
    video; one that fails is taken out again. For a motor with a move, oscillate, table or formula each time also gives its law
    and what the solved pose reached, which lags it by 1/320 s in a study of up to 5 s (more in a longer one). contacts gives
    the gap of each pair and when they first touch, springs the length and force. It shows how things fall, swing, slide to a
    stop and settle, to about 0.3 % (loads_note says what else to expect); friction and bounce cannot be set, dampers and
    forces are not there. For exact positions, ratios and clearances without a time (and with limit mates on) use motion_range."""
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
    motors, laws = motors or [], {}
    if not motors and gravity is None and not springs:
        raise SwError("Nothing would move the parts: give motors, gravity or springs. (Contacts only stop what moves.)")
    for i, m in enumerate(motors):
        if extra := sorted(set(m) - {"face", "kind", "rpm", "speed", "reverse", "hold", *motor_laws.LAWS}):
            raise SwError(f"motors[{i}] has no {', '.join(extra)}; it takes face, kind, reverse and one of rpm, speed, {', '.join(motor_laws.LAWS)}.")
        kind = str(m.get("kind", "rotary")).lower()
        if kind not in ("rotary", "linear") or not m.get("face"):
            raise SwError(f"motors[{i}] needs face and kind 'rotary' or 'linear'.")
        if law := motor_laws.law_of(f"motors[{i}]", m, duration):
            laws[i] = law
            g.resolve(doc, m["face"])
            continue
        try:
            speed = float(m.get("rpm" if kind == "rotary" else "speed") or 0)
        except (TypeError, ValueError):
            speed = 0.0
        if not speed:
            raise SwError(f"motors[{i}]: a {kind} motor needs {'rpm' if kind == 'rotary' else 'speed (mm/s)'}, a number other than 0, or one of {', '.join(motor_laws.LAWS)}.")
        g.resolve(doc, m["face"])  # a wrong reference is reported before there is a study to put it in
    from .study_loads import _STEPS, loads_of

    loads = loads_of(doc, gravity, contacts, springs)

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
            if i in laws:
                motor_laws.put(f"motors[{i}]", md, laws[i], bool(m.get("reverse", False)))
            else:
                speed = float(m["rpm"]) * 2 * math.pi / 60 if kind == "rotary" else mm(float(m["speed"]))  # rad/s or m/s
                md.ReverseDirection = bool(m.get("reverse", False)) != (speed < 0)  # a negative speed is not taken as given
                md.ConstantSpeedMotor(abs(speed))
            if st.CreateFeature(md) is None:
                raise SwError(f"motors[{i}]: SolidWorks could not add the motor on {m['face']} (rotary needs a cylindrical or circular "
                              "reference, linear a planar face or straight edge).")
        if loads:
            loads.put(doc, st)

    def solve(st: Any, length: float) -> float:
        """Solve to `length` and return the time it stopped at (the solver may end on its own step). Calculate
        returns at once and solves in the background, so this waits until it has stopped and stayed stopped. IsPlaying
        is asked last, and later still where the time stands before the end: while it calculates, SolidWorks answers that
        only when all is solved, and GetTime and Stop at once."""
        st.SetDuration(float(length))
        if not st.Calculate():
            raise SwError("The motion study did not calculate; check the mates (an over-constrained or unmated assembly fails).")
        t0 = time.time()
        last, steady, enough, over = None, 0, 10, 0
        while steady < enough:
            if time.time() - t0 > max(120.0, 30 * length):
                over += 1
                if st.GetTime() < length - 1 / 16 or over > 40:  # else it was solved while IsPlaying was waited for, or is about to be
                    st.Stop()  # else it would be deleted while it calculates
                    raise SwError("The motion study did not finish calculating in time. Try a shorter duration, or contacts between fewer or simpler parts.")
            time.sleep(0.15)
            now = st.GetTime()
            enough = 10 if now >= length - 1 / 16 else 60  # a frame with many contacts can take seconds
            steady = steady + 1 if now == last and now > 0 and (steady < enough - 1 or not st.IsPlaying) else 0
            last = now
        return math.floor(last * _STEPS + 1e-6) / _STEPS  # GetTime answers the time it was asked for, but the parts stand where the last whole step left them

    # Basic Motion cannot solve an assembly with limit mates: nothing moves at all. They are switched off for the
    # study and reported with their ranges, so the travel can be checked against them.
    limits = [f for f in g.mates(doc) if "Limit" in f.GetTypeName2() and not f.IsSuppressed()]
    limit_info = []
    for f in limits:
        row, _ = _mate_row(f)
        limit_info.append({"mate": f.Name, "components": row.get("components"), "unit": row.get("unit"), "start": row.get("value"), "minimum": row.get("minimum"), "maximum": row.get("maximum")})
    driven = {i: g.find_component(doc, n).Name2 for i, m in enumerate(motors) if (n := g.component_of(m["face"]))}
    watched = {n for lim in limit_info for n in lim["components"] or []} | set(driven.values()) | (loads.named if loads else set())
    inner = [c for c in g.components(doc) if "/" in c.Name2 and c.Name2 in watched]  # in a flexible sub-assembly they move by themselves
    start.update({c.Name2: _pose(c) for c in inner})
    links = _couplings(doc)
    try:
        for f in limits:
            f.SetSuppression2(C.swSuppressFeature, C.swThisConfiguration, None)
        if limits:
            SW.rebuild(doc)
        return _run_study(doc, mgr, build, solve, comps + inner, start, duration, times, limit_info, motors, driven, laws, links, loads)
    finally:  # on the Model tab again: on a study's tab this would change the study
        for f in limits:
            f.SetSuppression2(C.swUnSuppressFeature, C.swThisConfiguration, None)
        if limits:
            SW.rebuild(doc)


def _show(study: Any, t: float) -> None:
    """Show the frame of a solved study at a time: SolidWorks shows the last one before the time it is asked for."""
    study.SetTime(t + 1e-4)


def _frames(motors: list[dict[str, Any]], duration: float, laws: dict[int, motor_laws.Law] | None = None, gearing: float = 1.0, least: int = 0) -> list[float]:
    """Times at which to look at a solved study, close enough together to follow the motors round (10 deg of the fastest, and
    60 deg of what is geared up from it), and at least so many a second."""
    fastest = max([min(abs(float(m.get("rpm") or 0)), 120) * 6 for m in motors]  # deg/s
                  + [min(law.fastest, motor_laws.TOP_SPEED) for law in (laws or {}).values() if law.unit == "deg"], default=0)
    n = min(400, max(24, math.ceil(fastest * duration * max(1 / 10, gearing / 60)), math.ceil(max(least, 16 if laws else 0) * duration)))
    return [duration * k / n for k in range(1, n + 1)]


def _couplings(doc: Any) -> list[tuple[str, str, str, float]]:
    """The mates that make a component turn at a speed of its own: gear (and lock) mates with the turns of the second component
    for one of the first, screw and rack mates with the travel (mm) of the one for a turn of the other."""
    C, out = SW.C, []
    kinds = {C.swMateGEAR: "gear", C.swMateLOCK: "gear", C.swMateSCREW: "screw", C.swMateRACKPINION: "rack"}
    for f in g.mates(doc):
        mate = SW.try_cast(f.GetSpecificFeature2(), "IMate2")
        kind = kinds.get(mate.Type) if mate is not None and not f.IsSuppressed() else None
        if kind is None or len((row := _mate_row(f)[0])["components"]) != 2:
            continue
        if kind == "gear":
            size = row["ratio"][0] / row["ratio"][1] if "ratio" in row else 1.0
        else:  # the dimension of the mate has the lead or the pitch diameter; without its data that is what it is taken for
            size = row.get("value") or 0.0
            data = SW.try_cast(f.GetDefinition(), "IScrewMateFeatureData" if kind == "screw" else "IRackPinionMateFeatureData")
            if kind == "screw" and data is not None and data.RevolutionType == C.swRevolutionsPerUnitLength:
                size = 1 / data.RevolutionVal if data.RevolutionVal else 0.0  # per mm, the fastest a unit of length makes it
            elif kind == "rack" and (data is None or data.DiameterType == C.swPinionPitchDiameter):
                size *= math.pi
        if size > 0:
            out.append((*row["components"], kind, size))
    return out


def _step_turns(path: list[dict[str, tuple]], links: list[tuple[str, str, str, float]], led: dict[str, float]) -> dict[str, float]:
    """How far (deg) each component turns at most from one of a series of poses to the next. The poses show less than half a
    turn; what turns faster is told by its motor (`led`), or by the gears, screws and racks that tie it to what does show."""
    steps = list(zip(path, path[1:]))
    turns = {n: max([led.get(n, 0.0), *(_relative_rotation(a[n][0], b[n][0])[0] for a, b in steps)]) for n in path[0]}

    def gone(a: dict, b: dict, name: str) -> list[float]:
        return [to_mm(v - u) for u, v in zip(a[name][1], b[name][1])] if name in turns else [0.0, 0.0, 0.0]

    links = [(*(n if n in turns else n.split("/")[0] for n in names), kind, size) for *names, kind, size in links]
    shown = dict(turns)
    for one, other, kind, size in links:
        for p, q in ((one, other), (other, one)):
            if kind == "gear" or p not in turns or shown[p] < 1 <= shown.get(q, 0.0):
                continue  # it is the other one that turns; where neither seems to, both are named
            far = 0.0
            for a, b in steps:
                turned, axis = _relative_rotation(a[p][0], b[p][0])
                way = [v - u for u, v in zip(gone(a, b, p), gone(a, b, q))]
                if turned < 1:
                    far = max(far, math.hypot(*way))
                elif kind == "screw":  # its origin may lie beside the axis and go round it
                    far = max(far, abs(sum(u * v for u, v in zip(way, axis))))
                else:
                    far = max(far, math.hypot(*gone(a, b, q)) or math.hypot(*gone(a, b, p)))
            turns[p] = max(turns[p], 360 * far / size)
    gears = [(a, b, size) for a, b, kind, size in links if kind == "gear" and a in turns and b in turns]
    for _ in gears:  # one after another in a train
        for a, b, size in gears:
            turns[b] = max(turns[b], turns[a] * size)
            turns[a] = max(turns[a], turns[b] / size)
    return turns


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


def _traced(law: motor_laws.Law, start: tuple, path: list[tuple[float, tuple]]) -> tuple[list[float], list[float]] | None:
    """How far a motor has taken its component (deg or mm) at each time of a path of poses, counted the way its law counts,
    and the axis or direction that counts up. Nothing tells which way SolidWorks turns a motor: it is the way that fits the
    law. None for a part that turns about more than one axis, and for one that a linear motor also turns."""
    run, axis, _ = _swing([start[0], *(r for _, (r, _) in path)])
    run = run[1:]
    if law.unit == "mm":
        if max(map(abs, run)) > 0.05:
            return None
        moves = [[to_mm(b - a) for a, b in zip(start[1], p)] for _, (_, p) in path]
        far = max(moves, key=lambda v: math.hypot(*v))
        axis = [v / math.hypot(*far) for v in far] if math.hypot(*far) > 1e-6 else [0.0, 0.0, 0.0]
        run = [sum(a * b for a, b in zip(v, axis)) for v in moves]
    if axis is None:
        return None
    way = -1 if sum(law.value(t) * v for (t, _), v in zip(path, run)) < 0 else 1
    return [way * v for v in run], [round(way * v, 4) + 0.0 for v in axis]


def _follow_laws(laws: dict[int, motor_laws.Law], driven: dict[int, str], start: dict, seen: list[tuple[float, dict]], ends: list[tuple],
                 rows: list[dict]) -> dict:
    """Law and reached travel of every motor that has a law, in the row of each time; what the study says about them."""
    info: list[dict] = []
    held: list[str] = []
    late: set[str] = set()
    for i, law in laws.items():
        name = driven.get(i)
        about: dict[str, Any] = {"motor": i, "component": name, "unit": law.unit, "travel": round(law.travel, 4), "fastest_per_s": round(law.fastest, 2)}
        path = sorted([(t, at[name], -1) for t, at in seen if name in at] + [(solved, poses[name], k) for k, (_, solved, poses) in enumerate(ends) if name in poses],
                      key=lambda p: p[0])
        traced = _traced(law, start[name], [(t, pose) for t, pose, _ in path]) if name and path else None
        if traced:
            about["positive_axis" if law.unit == "deg" else "positive_direction"] = traced[1]
        reached = {k: v for (_, _, k), v in zip(path, traced[0] if traced else [])}
        off = None
        for k, (t, solved, _) in enumerate(ends):
            want, got = law.value(solved), reached.get(k)
            rows[k].setdefault("motors", []).append({"motor": i, f"law_{law.unit}": round(want, 3) + 0.0, f"reached_{law.unit}": None if got is None else round(got, 3) + 0.0})
            if got is None:
                continue
            late |= {law.unit} if abs(got - want) > 0.005 * law.travel else set()
            low, high = law.around(solved)
            if off is None and not low <= got <= high:
                off = f"motors[{i}] had taken {name} to {got:.1f} {law.unit} at {t:g} s, where its law asks for {want:.1f}"
                if law.unit == "deg" and law.fastest > motor_laws.TOP_SPEED:
                    off += f" and for up to {law.fastest:.0f} deg/s: Basic Motion turns no motor faster than 120 rpm, 720 deg/s, so show it slower, over a longer duration"
                else:
                    off += ": look for a mate or a contact that holds the part back"
        if off:
            held.append(off)
        info.append(about)
    out: dict[str, Any] = {"motor_laws": info}
    if late:
        rate = round(1 / next(iter(laws.values())).step)
        out["law_note"] = (f"Basic Motion moves in steps of 1/{rate} s in this study and gives the mean of two of them, so a pose lags the law, by up to 1/{2 * rate} s"
                           + (", and a part on a linear motor stays that far behind where its law comes to rest" if "mm" in late else "")
                           + ". motion_range gives exact positions.")
    if held:
        out["motor_note"] = "; ".join(held) + "."
    return out


def _run_study(doc: Any, mgr: Any, build: Any, solve: Any, comps: list[Any], start: dict, duration: float,
               times: list[float] | None, limit_info: list[dict], motors: list[dict[str, Any]], driven: dict[int, str],
               laws: dict[int, motor_laws.Law] | None = None, links: list[tuple[str, str, str, float]] | None = None, loads: Any = None) -> dict:
    st = SW.cast(mgr.CreateMotionStudy(), "IMotionStudy")
    if st is None:
        raise SwError("SolidWorks could not create a motion study.")
    laws, ends, acts = laws or {}, [], {}
    try:
        build(st, duration)
        rate = motor_laws.set_rate(st, duration)
        for law in laws.values():
            law.step = 1 / rate

        def reached(t: float, solved: float) -> None:
            doc.GraphicsRedraw2()
            ends.append((t, solved, {c.Name2: _pose(c) for c in comps}))
            if loads:
                acts[t] = loads.seen(doc, ends[-1][2])

        # a time that lies between two frames is solved to. The others are read from the frames of the whole study, which is solved last and
        # stays in the assembly for playback and video
        asked = sorted(times or [duration])
        framed = [t for t in asked if t < duration and abs(t * rate - round(t * rate)) < 1e-6]
        for t in asked:
            if t < duration and t not in framed:
                reached(t, solve(st, t))
        solved = solve(st, duration)
        if asked[-1] == duration:
            reached(duration, solved)
        for t in framed:
            _show(st, t)
            reached(t, min(t, solved))
        ends.sort(key=lambda e: e[0])
        # one pose does not tell 90 degrees from 450: the frames show the turns up to it
        loose = [c for c in comps if "/" in c.Name2 or not c.IsFixed()]  # fixed in its sub-assembly is not fixed here
        frames: list[tuple[float, dict]] = []
        led: list[tuple[float, dict]] = []  # the parts of the motors with a law
        path = [{c.Name2: start[c.Name2] for c in loose}]
        gearing = math.prod(max(size, 1 / size) for *_, kind, size in links or [] if kind == "gear")
        looks = sorted({max(1, int(t * rate + 1e-6)) for t in _frames(motors, duration, laws, gearing, loads.looks if loads else 0)})
        for t in (k / rate for k in looks):
            _show(st, t)
            poses = {c.Name2: _pose(c) for c in loose}
            path.append(poses)
            frames.append((t, {n: r for n, (r, _) in poses.items()}))
            if laws:
                led.append((t, {n: poses[n] for i in laws if (n := driven.get(i)) in poses}))
        if loads:
            loads.watch(doc, st, looks, rate, [{**start, **poses} for poses in path])
    except Exception as e:
        left = _drop_study(mgr, st)
        if left and isinstance(e, SwError):
            raise SwError(f"{e}{left}") from e
        raise
    between = max(b - a for a, b in zip([0, *looks], looks)) / rate  # s from one pose to the next
    led_by = {n: min(laws[i].fastest if i in laws else abs(float(motors[i].get("rpm") or 0)) * 6, motor_laws.TOP_SPEED) * between
              for i, n in driven.items() if i not in laws or laws[i].unit == "deg"}
    fast = {n: v for n, v in _step_turns(path, links or [], led_by).items() if v > 120}
    rows, unsure, slow = [], {n for n in fast if "/" not in n or loads and n in loads.inside}, {}
    for t, solved, poses in ends:
        at: dict[str, Any] = {}
        for name, (r1, p1) in poses.items():
            r0, p0 = start[name]
            ang, axis, step = _turned([r0, *(f[name] for s, f in frames if s <= t and name in f), r1])
            for i, m in enumerate(motors):
                asked = abs(float(m.get("rpm") or 0)) * 6 * solved
                if driven.get(i) == name and name not in fast and ang < 0.95 * asked - 1 and (step or ang < 1):
                    slow[i] = f"motors[{i}] turned {name} by {ang:.1f} deg in {t:g} s, not by the {asked:.1f} deg its rpm asks for"
            if "/" in name and not (loads and name in loads.inside):  # moves with its sub-assembly, or is reported with the limit that holds it
                continue
            move = [round(to_mm(p1[k] - p0[k]), 4) + 0.0 for k in range(3)]
            if ang > 1e-3 or any(abs(v) > 1e-4 for v in move):
                at[name] = {"moved_mm": move, "turned_deg": round(ang, 3), "axis": axis}
            if step > 120:
                unsure.add(name)
        rows.append({"time_s": t, **({"solved_time_s": round(solved, 6)} if abs(solved - t) > 1e-6 else {}), "components": at, **acts.get(t, {})})
    st.SetTime(0.0)  # put the components back where they started, so the model reads as before
    # back to the Model tab: left on the study, later mates and edits would go into the study, not the model
    on_model = _to_model_tab(mgr, st)
    doc.GraphicsRedraw2()
    back = [c.Name2 for c in comps if "/" not in c.Name2 and max(abs(a - b) for a, b in zip(_pose(c)[1], start[c.Name2][1])) > 1e-7]
    out = {"study": st.Name, "duration_s": duration, "results": rows}
    if laws:
        out.update(_follow_laws(laws, driven, start, led, ends, rows))
    if loads:
        out.update(loads.tell(start, rows))
    if limit_info:
        whole = sorted(frames + [(t, {n: r for n, (r, _) in poses.items()}) for t, _, poses in ends], key=lambda f: f[0])
        for lim in limit_info:
            if lim["unit"] == "deg":
                _check_angle_limit(lim, start, whole)
        out["limit_mates_off"] = limit_info
        out["note"] = ("Basic Motion cannot solve with limit mates, so they were off during the study (and are back on now). turned_deg is how far the first component "
                       "of an angle limit turned against the second at any time of the study, lowest and highest, from start about axis; exceeded_at_s says when a limit was passed. "
                       "A part does stop at another one that is named with it in contacts.")
        if any("possibly_exceeded_at_s" in lim for lim in limit_info):
            out["note"] += (" possibly_exceeded_at_s: the turn is more than the nearer limit allows and less than the farther one. It passed the limit if it went towards "
                            "the nearer one, which the study cannot tell: compare axis with the way the mate opens.")
    if slow:
        out["motor_note"] = (f"{out['motor_note']} " if "motor_note" in out else "") + ("; ".join(slow.values()) + ". Basic Motion turns no motor faster than 120 rpm: a lower rpm over a longer duration "
                             "shows the same turns and ratios. At a lower rpm, look for a mate or a contact that holds the part back.")
    if loads and loads.pairs and "motor_note" in out:
        out["motor_note"] += (" A motor that runs on against a part in contact pushes its own some mm off its mates, or through the other one: end the study or the law where they meet.")
    if unsure:
        out["turned_note"] = (f"{', '.join(n + (f' (about {fast[n]:.0f} deg from one to the next)' if n in fast else '') for n in sorted(unsure))} turns too fast to count from "
                              "the frames SolidWorks stores: its turned_deg may be whole turns off, or left out where they look alike. A shorter study at a lower motor speed "
                              "gives the ratio, and motion_range counts such turns whole.")
    if back:
        out["warning"] = f"{', '.join(back)} did not return to the start; check list_components before editing further."
    if not on_model:
        out["warning"] = (out.get("warning", "") + f" SolidWorks is still on the tab of {st.Name}: click the Model tab before "
                          "editing further, or mates and edits go into the study instead of the model.").strip()
    return out
