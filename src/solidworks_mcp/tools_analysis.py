"""Strength checks by hand formulas for what is more than one straight member: frames, joints and flat panels.

The mathematics is in frame.py, joints.py and plates.py and needs no SolidWorks; here the arguments are checked, members
and holes are read from the active part, and the results are put into words.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from . import frame as fr
from . import geometry as g
from . import joints, plates, shapes
from . import tools_weldment as tw
from .com import SW, to_deg, to_mm
from .errors import SwError
from .registry import READ_ONLY, tool
from .tools_sketch import SketchFrame

_HAND = "Hand calculation for sizing and cross-checking, not a released stress analysis."


def _rnd(v: float | None, n: int = 4) -> float | None:
    """Rounded to n figures; None for what is not limited."""
    return None if v is None or not math.isfinite(v) else float(f"{v:.{n}g}") + 0.0


def _clean(v: list[float], scale: float) -> list[float]:
    """Numbers of one kind, with what is only rounding noise beside `scale` as 0."""
    return [_rnd(c) if abs(c) > 1e-8 * scale else 0.0 for c in v]


def _ms(v: float) -> float | None:
    return round(v, 3) + 0.0 if math.isfinite(v) else None


def _place(p: list[float]) -> list[float]:
    return [round(c, 2) + 0.0 for c in p]


def _entry(what: str, item: dict, needs: tuple[str, ...], may: tuple[str, ...] = ()) -> dict:
    """An entry of a list parameter, with its names checked."""
    if not isinstance(item, dict):
        raise SwError(f"{what}: expected an entry like {{{', '.join(needs)}}}, got {item!r}.")
    if missing := [k for k in needs if k not in item]:
        raise SwError(f"{what}: {item} lacks {', '.join(missing)}.")
    if unknown := [k for k in item if k not in needs + may]:
        raise SwError(f"{what}: unknown {', '.join(unknown)} in {item}. It takes {', '.join(needs + may)}.")
    return item


def _vector(what: str, v: Any, sizes: tuple[int, ...] = (3,)) -> list[float]:
    try:
        out = [float(c) for c in v]
    except (TypeError, ValueError):
        out = []
    if len(out) not in sizes or not all(map(math.isfinite, out)):
        raise SwError(f"{what}: expected {' or '.join(map(str, sizes))} numbers, got {v!r}.")
    return out


# ---------------------------------------------------------------------------------------------- frames

_SHAPES_ENDS = ("WeldMemberFeat", "WeldCornerFeat", "EndCap", "Gusset", "WeldmentTableFeat", "Weldment")  # features that leave a member's section whole
_FIX = {"fixed": list(fr.DIRECTIONS), "pinned": ["x", "y", "z"]}
_ROUND = ("round_tube", "round_bar")


def _section(shape: Any, size: Any, what: str) -> tuple[dict, str]:
    names = tw.SHAPES.get(shape)
    if names is None:
        raise SwError(f"{what}: unknown shape '{shape}'. Use one of {', '.join(tw.SHAPES)}.")
    d = _vector(f"{what}, size", size, (len(names),))
    if min(d) <= 0:
        raise SwError(f"{what}: a {shape} needs size = [{', '.join(names)}] in mm, all above 0.")
    return shapes.section_properties(shape, d), f"{shape} {'x'.join(f'{v:g}' for v in d)}"


def _across(along: list[float], way: list[float], what: str) -> list[float]:
    """The part of a direction that is square to a member, as a unit vector."""
    dot = sum(a * b for a, b in zip(along, way))
    out = [w - dot * a for a, w in zip(along, way)]
    if math.hypot(*out) < 0.05 * math.hypot(*way) or not any(way):
        raise SwError(f"{what}: x_axis {way} runs along the member. Give a direction across it.")
    return [c / math.hypot(*out) for c in out]


def _given_member(item: dict, number: int) -> fr.Member:
    """A member from the caller's points and size."""
    item = _entry("members", item, ("from", "to", "shape", "size"), ("x_axis", "name"))
    name = str(item.get("name") or f"M{number}")
    start, end = _vector(f"{name}, from", item["from"]), _vector(f"{name}, to", item["to"])
    if math.dist(start, end) < 1:
        raise SwError(f"{name}: from and to are the same point.")
    sec, label = _section(item["shape"], item["size"], name)
    along = [(b - a) / math.dist(start, end) for a, b in zip(start, end)]
    if item.get("x_axis") is None and item["shape"] not in _ROUND:
        raise SwError(f"{name}: say which way the profile faces with x_axis, the model direction of its x axis (width of rect_tube and flat_bar, leg1 of an angle, the way a channel opens).")
    way = item.get("x_axis") or ([0.0, 0.0, 1.0] if abs(along[2]) < 0.9 else [1.0, 0.0, 0.0])
    x = _across(along, _vector(f"{name}, x_axis", way), name)
    return fr.Member(name, start, end, x, tw._cross(along, x), sec, label)


def _profile_of(item: dict) -> tuple[str, tuple[str, tuple[float, ...]]]:
    """(member, (shape, size)) of an entry that only gives the profile of a member of the model."""
    _entry("members", item, ("member", "shape", "size"))
    if item["shape"] not in ("rect_tube", "square_tube", "round_tube", "round_bar", "flat_bar"):
        raise SwError(f"members: how a {item['shape']} faces cannot be read from another profile's file. Give the whole frame with from, to, shape, size and x_axis.")
    return str(item["member"]).removeprefix("body:"), (item["shape"], tuple(_vector("members, size", item["size"], (1, 2, 3))))


def _material_density(doc: Any) -> tuple[float, bool]:
    """Density of the part in kg/m3 as SolidWorks weighs it, and whether a material is assigned."""
    mp = SW.cast(doc.Extension.CreateMassProperty2(), "IMassProperty2")
    mp.UseSystemUnits = True
    mp.Recalculate()
    return mp.Mass / mp.Volume, bool(SW.part(doc).GetMaterialPropertyName2("")[0])


def _profile_size(path: str) -> tuple[str, list[float]] | None:
    """Shape and size of a profile that structural_member made, from its file name; None for any other file."""
    p = Path(path)
    name = p.stem.partition("_at_")[0]
    shape, _, size = name.rpartition("_")
    try:
        d = [float(v) for v in size.split("x")]
    except ValueError:
        return None
    return (shape, d) if p.parent.name == "generated" and len(tw.SHAPES.get(shape, ())) == len(d) else None


def _same_size(sec: dict, reach: list[float]) -> tuple[float, float] | None:
    """The point of a section that the member's line runs through, from how far the body reaches to each side of the line
    (mm); None when the body is not as wide and as high as the section."""
    cx, cy = sec["centroid"]
    xs, ys = ([c + f[k] for f in sec["fibres"]] for k, c in enumerate((cx, cy)))
    if abs(max(xs) - min(xs) - (reach[1] - reach[0])) > 0.02 or abs(max(ys) - min(ys) - (reach[3] - reach[2])) > 0.02:
        return None
    return min(xs) - reach[0], min(ys) - reach[2]


def _has_full_section(body: Any, area: float, length: float) -> bool:
    """Whether a member has its section (mm2) over its whole length (mm), going by the features that made it. trim_members moves the
    face of an end, which leaves the section whole; a wall that was moved shows in the volume."""
    kinds = {f.GetTypeName2() for f in SW.cast_all(body.GetFeatures() or [], "IFeature")} - {*_SHAPES_ENDS}
    if kinds == {"MoveFace"}:
        return abs(body.GetMassProperties(1.0)[3] * 1e9 - area * length) <= 0.005 * area * length
    return not kinds


def _weldment_members(doc: Any, profiles: dict[str, tuple[str, Any]], warnings: list[str]) -> tuple[list[fr.Member], list[dict]]:
    """The straight members of the part's structural member features, with the profile's axes and the point of it that
    follows the line as SolidWorks placed them, and the bodies that are not members. `profiles` gives shape and size for
    members (by body name) whose profile is not one of structural_member's; it holds for all with the same profile file."""
    rest = {b.Name: b for b in g.bodies(doc, hidden=True)}
    seen = {b.Name for b in g.bodies(doc)}
    parts: list[fr.Member] = []
    cut: list[str] = []
    used: set[str] = set()
    for feat in [f for f in g.iter_features(doc) if f.GetTypeName2() == "WeldMemberFeat"]:
        data = SW.cast(feat.GetDefinition(), "IStructuralMemberFeatureData")
        groups = SW.cast_all(data.Groups, "IStructuralMemberGroup")
        paths = [SW.cast_all(grp.Segments, "ISketchSegment") for grp in groups]
        on = {}  # body name -> (sketch line, its ends)
        for name, b in list(rest.items()):
            if (seg := data.GetPathSegmentAt(b)) is not None:
                seg = SW.cast(seg, "ISketchSegment")
                on[name] = (tuple(seg.GetID()), tw._line_ends(seg))
        if not on:
            continue  # suppressed, or its bodies were deleted
        if away := [n for n in on if n not in seen]:
            raise SwError(f"{', '.join(away)} is hidden; show it, or give the frame as members=[...].")
        if bent := [n for n, (_, ends) in on.items() if ends is None]:
            raise SwError(f"{', '.join(bent)} is curved, and only straight members can be worked out. Give the frame as members=[...], with a curve as several straight pieces.")
        lines = [seg for seg, _ in on.values()]
        if parted := [n for n, (seg, _) in on.items() if lines.count(seg) > 1]:
            raise SwError(f"{', '.join(parted)} are pieces of one member that something cut apart. Give the frame as members=[...].")
        file = data.WeldmentProfilePath
        known = _profile_size(file)
        given = {profiles[n] for n in on if n in profiles}
        used |= {n for n in on if n in profiles}
        if known and given:
            raise SwError(f"{next(n for n in on if n in profiles)} has the profile {Path(file).stem}, which is read from the model; leave it out of members.")
        if not known and not given:
            raise SwError(f"The profile {Path(file).name} of {', '.join(on)} is not one that structural_member made, so its size is not known. Give it for one of them: "
                          f"members=[{{member: '{next(iter(on))}', shape: 'square_tube', size: [40, 3]}}] (only rect_tube, square_tube, round_tube, round_bar and flat_bar), or give the whole "
                          "frame as members with from, to, shape, size and x_axis.")
        if len(given) > 1:
            raise SwError(f"members: different sizes for members with the same profile {Path(file).name}.")
        shape, size = known or next((s, list(d)) for s, d in given)
        sec, label = _section(shape, size, feat.Name)
        sketch = SW.cast(paths[0][0].GetSketch(), "ISketch")
        normal = None
        if not sketch.Is3D():
            frame = SketchFrame(sketch)
            normal = [b - a for a, b in zip(frame.to_model([0.0, 0.0, 0.0]), frame.to_model([0.0, 0.0, 1.0]))]
        mirror = "none"
        if groups[0].MirrorProfile:
            mirror = "horizontal" if groups[0].MirrorProfileAxis == getattr(SW.C, tw._MIRROR["horizontal"]) else "vertical"
        _, rows = tw._facing(doc, feat, paths, normal, mirror, [to_deg(grp.Angle) for grp in groups])
        axes = dict(rows)
        for name, (_, ends) in on.items():
            xy, body = axes.get(name), rest.pop(name)
            if xy is None:
                raise SwError(f"Could not tell how the profile lies on {name}: a cut or another feature changed its sides. Give the frame as members=[...], or suppress that feature.")
            at = _same_size(sec, [to_mm(v) for v in tw._reach(body, ends[0], xy)])
            if at is None:
                raise SwError(f"{name} is not as large as {label} across. " + ("Its profile's file was changed; give" if known else "Correct the size, or give") + " the frame as members=[...].")
            start, end = ([to_mm(c) for c in p] for p in ends)
            along = tw._unit([b - a for a, b in zip(start, end)])
            if tw._dot(tw._cross(*xy), along) < 0:  # x, y and the direction must be right-handed
                start, end, along = end, start, [-c for c in along]
            lo, hi = (to_mm(v) - tw._dot(start, along) for v in tw._span(body, along))
            real = [[a + s * u for a, u in zip(start, along)] for s in (lo, hi)]
            parts.append(fr.Member(name, start, end, *(list(v) for v in xy), sec, label, at, (real[0], real[1])))
            if not _has_full_section(body, sec["area"], hi - lo):
                cut.append(name)
    if not parts:
        raise SwError("This part has no structural members. Make them with structural_member, or give the frame as members=[...].")
    if strange := set(profiles) - used:
        raise SwError(f"members: {', '.join(sorted(strange))} is not a structural member of this part. Members: {', '.join(m.name for m in parts[:40])}.")
    if cut:
        warnings.append(f"{', '.join(cut[:10])}{' and others' if len(cut) > 10 else ''}: cuts, holes or other features on the member are not in the calculation, which takes the full section.")
    others = []
    for name, b in rest.items():
        m = b.GetMassProperties(1.0)  # centre of mass, volume, ... in m
        others.append({"body": name, "at": _place([to_mm(c) for c in m[:3]]), "mm3": m[3] * 1e9})
    return parts, others


@tool(READ_ONLY)
def frame_check(
    supports: Annotated[list[dict], Field(min_length=1, description="Where the frame is held: {at: [x, y, z], fix: 'fixed' | 'pinned' (free to turn) | a list from x, y, z, rx, ry, rz}, at a point on a member, in mm.")],
    e_modulus: Annotated[float, Field(gt=0, description="Young's modulus in MPa (71000 aluminium, 200000 steel).")],
    yield_strength: Annotated[float, Field(gt=0, description="Tensile yield allowable Fty in MPa; of the welded condition where the joints are welded (6061-T6 loses about half there).")],
    loads: Annotated[list[dict] | None, Field(description="Limit loads in the model's axes: {at: [x, y, z], force: [N, N, N], moment: [N mm] * 3} at a point on a member, or {member: 'Name', total: [N, N, N]} spread evenly over a member, through its centroid.")] = None,
    masses: Annotated[list[dict] | None, Field(description="Equipment carried: {at: [x, y, z], kg}, for inertia_g and frequencies.")] = None,
    inertia_g: Annotated[list[float] | None, Field(min_length=3, max_length=3, description="Body force on the members' own weight and the masses, in g: [0, -1, 0] is standing weight with Y up, [9, 0, 0] throws everything towards +X with 9 g.")] = None,
    ultimate_strength: Annotated[float | None, Field(gt=0, description="Tensile ultimate allowable Ftu in MPa, for the ultimate margin.")] = None,
    yield_factor: Annotated[float, Field(gt=0, description="Factor on limit load for the yield margin.")] = 1.0,
    ultimate_factor: Annotated[float, Field(gt=0, description="Factor of safety on limit load for the ultimate and buckling margins.")] = 1.5,
    max_deflection: Annotated[float | None, Field(gt=0, description="Allowed movement of any joint or member in mm, to check against.")] = None,
    joints: Annotated[Literal["rigid", "pinned"], Field(description="rigid: welded; pinned: a member that ends at another one is hinged there, as in a bolted truss (a member that runs through stays whole).")] = "rigid",
    links: Annotated[list[list[list[float]]] | None, Field(description="Members that are joined although their lines do not meet (lapped, crossing): pairs of points [[x, y, z], [x, y, z]], one on each member.")] = None,
    members: Annotated[list[dict] | None, Field(description=(
        "Members to use instead of the weldment, also without a model: {from: [x, y, z], to: [x, y, z], shape, size, x_axis: [x, y, z], name}, shape and size as in "
        "structural_member, x_axis the model direction of the profile's x (not needed for round ones); its y, leg2 of an angle, points along (to - from) x x_axis. "
        "The points are on the middle of the section, for an angle on its heel, for a channel on the middle of the web's back. "
        "Or {member: 'Body', shape, size} for members of the weldment whose profile file is not one of structural_member's shapes."))] = None,
    frequencies: Annotated[int, Field(ge=0, le=10, description="How many natural frequencies to work out.")] = 0,
    details: Annotated[list[str] | None, Field(description="Members to list the end forces of, as their joints must carry them (for joint_check).")] = None,
    poisson: Annotated[float, Field(ge=0, lt=0.5, description="Poisson's ratio (0.33 aluminium, 0.3 steel).")] = 0.33,
    density: Annotated[float | None, Field(gt=0, description="Density in kg/m3 for the own weight; default from the part's material.")] = None,
) -> dict:
    """Linear 3D frame analysis of the weldment that is open (or of members=[...]) under supports and loads you give:
    reactions, deflection, forces, stress and margins of safety of every member, buckling factor of the whole frame, natural
    frequencies. Example: frame_check(supports=[{at: [0,0,0], fix: 'fixed'}, {at: [800,0,0], fix: 'fixed'}], loads=[{at: [0,500,0],
    force: [1000,0,0]}], e_modulus=71000, yield_strength=276). Members are read from structural_member features with shape and
    size. MS = allowable / stress at the factored loads - 1, on the deflected frame and the twisted member (second order);
    twist_deg is how far a member turns about its line at the limit loads. ok is null when something could not be checked, or a
    member twists too far for the formulas. A centreline model: joints are rigid or hinged, without their own give; welds,
    bolts, plates, gussets and local stresses at the joints are not checked (joint_check).
    For sizing and cross-checking, not a substitute for a released stress analysis."""
    warnings: list[str] = []
    ignored: list[dict] = []
    own = [m for m in members or [] if not (isinstance(m, dict) and "member" in m)]
    if own:
        if len(own) < len(members):
            raise SwError("members: give either every member with from and to, or only profiles for members of the model ({member, shape, size}).")
        parts = [_given_member(m, i + 1) for i, m in enumerate(own)]
        if len({m.name for m in parts}) < len(parts):
            raise SwError("members: two have the same name.")
    else:
        parts, ignored = _weldment_members(SW.active("part"), dict(_profile_of(m) for m in members or []), warnings)
    if (inertia_g or frequencies) and density is None:
        if own:
            raise SwError("density (kg/m3) is needed for the own weight of the members.")
        density, known = _material_density(SW.active("part"))
        if not known:
            raise SwError("The part has no material, so its weight is not known: set_material, or give density (kg/m3).")
    if ignored:
        for b in ignored:
            volume = b.pop("mm3")
            if density:
                b["kg"] = _rnd(volume * density * 1e-9)
        if inertia_g or frequencies:
            warnings.append("The weight of the bodies in not_in_the_frame is not counted; add it with masses.")
    model = fr.Frame(parts, e_modulus, poisson, (density or 0.0) * 1e-12, joints == "pinned",
                     [(_vector("links", a), _vector("links", b)) for a, b in (_pair(p) for p in links or [])])
    for s in supports:
        s = _entry("supports", s, ("at", "fix"))
        fix = _FIX.get(s["fix"]) if isinstance(s["fix"], str) else s["fix"]
        if not isinstance(fix, list) or not fix or any(d not in fr.DIRECTIONS for d in fix):
            raise SwError(f"supports: fix is 'fixed', 'pinned' or a list from {', '.join(fr.DIRECTIONS)}, not {s['fix']!r}.")
        model.support(_vector("supports, at", s["at"]), fix)
    by_name = {m.name: m for m in parts}
    for load in loads or []:
        if isinstance(load, dict) and "member" in load:
            _entry("loads", load, ("member", "total"))
            m = _named(by_name, load["member"], "loads")
            m.load = [a + b / m.length for a, b in zip(m.load, _vector("loads, total", load["total"]))]
        else:
            _entry("loads", load, ("at",), ("force", "moment"))
            if not ("force" in load or "moment" in load):
                raise SwError(f"loads: {load} has neither force nor moment.")
            model.force(_vector("loads, at", load["at"]), _vector("loads, force", load.get("force", [0, 0, 0])), _vector("loads, moment", load.get("moment", [0, 0, 0])))
    for m in masses or []:
        _entry("masses", m, ("at", "kg"))
        if not isinstance(m["kg"], (int, float)) or m["kg"] <= 0:
            raise SwError(f"masses: kg must be above 0 in {m}.")
        model.lump(_vector("masses, at", m["at"]), float(m["kg"]))
    if masses and not inertia_g and not frequencies:
        warnings.append("The masses do nothing without inertia_g or frequencies.")
    if inertia_g:
        model.inertia(_vector("inertia_g", inertia_g))
    loaded = bool(model.forces) or any(any(m.load) for m in parts)
    if not loaded and not frequencies:
        raise SwError("Nothing loads the frame: give loads, inertia_g, or frequencies.")
    wanted = [_named(by_name, n, "details").name for n in details or []]
    model.solve()
    out: dict[str, Any] = {"members_read": len(parts)}
    if not loaded and (idle := [k for k, given in (("max_deflection", max_deflection is not None), ("details", bool(details)), ("ultimate_strength", ultimate_strength is not None),
                                                   ("yield_factor", yield_factor != 1.0), ("ultimate_factor", ultimate_factor != 1.5)) if given]):
        out |= {"ok": None, "not_checked": [f"{', '.join(idle)}: nothing loads the frame (loads, inertia_g), so only its frequencies were worked out."]}
    if loaded:
        out |= _frame_results(model, yield_strength, ultimate_strength, yield_factor, ultimate_factor, max_deflection, wanted, warnings)
    if frequencies:
        out["frequencies_hz"] = [_rnd(f) for f in model.frequencies(frequencies)]
    if apart := [o for o in model.offsets if o["arm_mm"] > 0.005]:
        out["joined_over_a_distance"] = [{"member": o["member"], "to": o["to"], "at": _place(o["end"]), "arm_mm": round(o["arm_mm"], 2)} for o in apart]
    if model.free_ends:
        out["free_ends"] = [{"member": f["member"], "at": _place(f["at"])} for f in model.free_ends]
        warnings.append("free_ends meet no other member and no support. Where one should, its line misses the other: correct the sketch, or join them with links.")
    if ignored:
        out["not_in_the_frame"] = ignored
    out["assumptions"] = [
        f"Straight members with their full section over the whole length and the profile where it lies beside the line; {'rigid joints' if joints == 'rigid' else 'hinged member ends'} without local give.",
        "Linear elastic, small deflections; the margins include the growth of bending by compression, and that the loads bend a twisted member about its weak axis as well and twist it further (second "
        "order). Shear deformation is left out, in max_deflection_mm also what the twist adds.",
        "max_stress_MPa is von Mises at the limit loads, with the highest shear stress counted at the most stressed point. Loads act at the point given; own weight and loads spread over a member act "
        "through its centroid.",
        "Channels: how far a joint or a fixed support keeps the section from warping is not known. The stresses are the higher ones of both cases; the frame's own movements, twist_deg and sideways "
        "buckling are those without it.",
        "Sideways buckling: every member with the hold that the rest of the frame, unloaded, gives it at its joints and supports, and with loads at its shear centre; one that sits on top of a deep "
        "member and leans with it lowers it (member_check takes that case). twist_held_at are the points where a member is held firmly against turning about its line, twist_held_partly_at "
        "those where the frame gives; past other joints it twists freely.",
        "Not checked: welds, bolts, gussets, plates, tube walls at the joints, stress concentrations, fatigue, crooked members. Strengths near welds must be those of the welded material.",
        _HAND]
    if joints == "pinned":
        out["assumptions"].insert(1, "Hinges lie on the members' lines (as sketched; of members=[...] the middle of the section, the heel of an angle, the back of a channel), so a profile whose centroid is beside "
                                  "the line is bent by its axial force: bolts on another line give another moment. Bolted ends turn freely but hold a member against twist about its own line.")
    if warnings or model.notes:
        out["warnings"] = warnings + model.notes
    return out


def _pair(p: Any) -> tuple[Any, Any]:
    if not isinstance(p, (list, tuple)) or len(p) != 2:
        raise SwError(f"links: expected a pair of points [[x, y, z], [x, y, z]], got {p!r}.")
    return p[0], p[1]


def _named(members: dict[str, fr.Member], name: Any, what: str) -> fr.Member:
    m = members.get(str(name).removeprefix("body:"))
    if m is None:
        raise SwError(f"{what}: no member '{name}'. Members: {', '.join(list(members)[:40])}.")
    return m


_SHOWN = 60  # members in a result


def _before(members: list[dict], key: str, does: str) -> str:
    """Which members buckle before which factor on the limit load, by m[key]."""
    groups = [(f, [m["name"] for m in members if m[key] == f]) for f in sorted({m[key] for m in members})]
    return "; ".join(f"{', '.join(names[:10])}{' and others' if len(names) > 10 else ''}: {does} before {f:g} times the limit load" for f, names in groups)


def _frame_results(model: fr.Frame, fty: float, ftu: float | None, yield_factor: float, ultimate_factor: float, max_deflection: float | None,
                   details: list[str], warnings: list[str]) -> dict[str, Any]:
    r = fr.assess(model, fty, ftu, yield_factor, ultimate_factor)
    total, error = model.balance()
    moved, where = model.largest_move()
    grown = model.grown_deflection(1.0) if math.isfinite(r["critical"]) else moved
    pull, turn = (max(max(abs(v) for v in f[k:k + 3]) for f in model.reactions.values()) for k in (0, 3))  # for telling noise
    pull = max([pull, *(abs(m["axial"]) for m in r["members"]), *(m["shear"] for m in r["members"])])
    turn = max([turn, *(m["moment"] for m in r["members"]), *(abs(m["torque"]) for m in r["members"])])
    turn, pull = max(turn, pull), max(pull, turn / max(m["length"] for m in r["members"]))
    rows = []
    for m in r["members"]:
        buckling = {k: v for k, v in m["margins"].items() if k not in ("yield", "ultimate")}
        by = min(buckling, key=buckling.__getitem__, default=None)
        row = {"member": m["name"], "section": m["section"], "length_mm": round(m["length"], 2), "axial_N": _clean([m["axial"]], pull)[0], "max_moment_Nmm": _clean([m["moment"]], turn)[0],
               "max_shear_N": _clean([m["shear"]], pull)[0], "torque_Nmm": _clean([m["torque"]], turn)[0], "twist_deg": round(math.degrees(m["twist"]), 2), "max_stress_MPa": _rnd(m["stress"]), "at": _place(m["at"]), "ms_yield": _ms(m["margins"]["yield"])}
        if "ultimate" in m["margins"]:
            row["ms_ultimate"] = _ms(m["margins"]["ultimate"])
        if by:
            row |= {"ms_buckling": _ms(buckling[by]), "buckling_by": by}
        member = model.members[m["number"]]
        if member.sec["shape"] == "angle":
            row["y_axis"] = [round(c, 4) + 0.0 for c in member.y]
        for key, firm in (("twist_held_at", True), ("twist_held_partly_at", False)):
            if held := [_place(member.point(s)) for s, f in sorted(m["held"].items()) if f is firm]:
                row[key] = held
        rows.append((min(m["margins"].values()), min(m["margins"], key=m["margins"].__getitem__), row))
    rows.sort(key=lambda t: t[0])
    low, by, worst = rows[0]
    far = sorted((m for m in r["members"] if m["twist_factored"] > math.radians(10)), key=lambda m: -m["twist_factored"])
    ok = low >= 0 and (max_deflection is None or (grown is not None and max(moved, grown) <= max_deflection))
    out: dict[str, Any] = {
        "ok": None if error > 1e-6 or (ok and (r["loose"] or far)) else ok,
        "worst": {"member": worst["member"], "ms": _ms(low), "by": by},
        "max_deflection_mm": _rnd(max(moved, grown) if grown is not None else None), "deflection_at": _place(where),
        "buckling_factor": _rnd(r["critical"]),
        "loads_N": [_rnd(v) for v in total],
        "reactions": [{"at": _place(model.nodes[n]), "force_N": _clean(f[:3], pull), "moment_Nmm": _clean(f[3:], turn)} for n, f in model.reactions.items()],
        "equilibrium_error": float(f"{error:.1e}"),
        "members": [row for _, _, row in rows[:_SHOWN]],
    }
    if len(rows) > _SHOWN:
        out["members_left_out"] = f"{len(rows) - _SHOWN} with higher margins"
    if max_deflection is not None:
        out["deflection_ok"] = grown is not None and max(moved, grown) <= max_deflection
    if grown is None:
        warnings.append("The frame buckles below the limit load (buckling_factor under 1).")
    if error > 1e-6:
        warnings.append(f"Loads and reactions leave {error:.1e} of the loads over: do not use the result.")
    if r["loose"]:
        warnings.append(f"{', '.join(r['loose'][:10])}: no joint or support by itself keeps it from turning about its own line, so sideways buckling is not checked, nor what "
                        "its twist does to its bending. Fix that turn at a support (rx, ry or rz), or join the member to one that is held.")
    def stiffer(members: list[dict]) -> str:  # a rectangular tube is closed as it is
        tubes = {model.members[m["number"]].sec["shape"] == "rect_tube" for m in members}
        return "take a stiffer section or a shorter span" if tubes == {True} else "use a closed profile" + (" or, for a tube, a stiffer section or a shorter span" if True in tubes else "")

    hold = "Hold it against twist at more points than its twist_held_at (a joint with a member that is itself held, or a support that fixes the turn about its line)"
    if early := [m for m in r["members"] if m["sideways_by"] is not None]:
        warnings.append(f"{_before(early, 'sideways_by', 'buckles sideways')}. The margins at that load say how much of it the member stands. {hold}, {stiffer(early)}, or bring the load to its shear centre.")
    if columns := [m for m in r["members"] if m["column_by"] is not None]:
        warnings.append(f"{_before(columns, 'column_by', 'buckles as a column')}: hold it across its weak axis{' and against twist' if any('torsional buckling' in m['margins'] for m in columns) else ''}, "
                        "shorten the span or take a larger section.")
    if low < 0 and by == "sideways buckling" and worst["member"] not in [m["name"] for m in early]:
        m = next(m for m in r["members"] if m["name"] == worst["member"])
        why = (f"{m['name']} twists so far that its load bends it sideways too much." if m["twist_factored"] > math.radians(1) else
               f"{m['name']}: its bending, with any compression and bending about its weak axis, is more than it stands before it buckles sideways.")
        warnings.append(f"{why} {hold}, hold it across its weak axis, {stiffer([m])}, or bring the load to its shear centre.")
    if far:
        warnings.append(f"{', '.join(m['name'] for m in far[:10])}{' and others' if len(far) > 10 else ''}: twisted by more than 10 degrees at the factored loads (up to "
                        f"{math.degrees(far[0]['twist_factored']):.0f}), too much for these formulas. {stiffer(far).capitalize()}, hold it against twist at more points, or bring the loads to the shear centre.")
    if r["short"]:
        warnings.append(f"{', '.join(r['short'][:10])}: parts shorter than five times the profile's depth, which also give by shear, so the real deflection is larger there.")
    if details:
        number = {m.name: i for i, m in enumerate(model.members)}
        out["end_forces"] = {n: [{"at": _place(e["at"]), "force_N": _clean(e["force"], pull), "moment_Nmm": _clean(e["moment"], turn)} for e in model.end_loads(number[n])]
                             for n in details}
    return out


# ---------------------------------------------------------------------------------------------- joints

# what each kind of joint takes, beside the factors
_JOINT_NEEDS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "bolt_group": (("force", "at"), ("points", "holes", "moment", "bolt_shear", "bolt_tension", "threads_in_shear", "thickness", "hole", "diameter", "bearing_strength")),
    "bolted_joint": ((), ("diameter", "torque_nm", "nut_factor", "preload", "preload_scatter", "tension", "shear", "load_share", "bolt_shear", "bolt_tension",
                          "bolt_yield", "threads_in_shear")),
    "weld_group": (("segments", "leg", "force", "at"), ("moment", "weld_strength")),
    "lug": (("width", "edge_distance", "thickness", "hole", "pin", "tension", "yield_strength", "ultimate_strength"), ()),
}
_JOINT_DEFAULTS = {"threads_in_shear": True, "preload_scatter": 0.35}


@tool(READ_ONLY)
def joint_check(
    kind: Annotated[Literal["bolt_group", "bolted_joint", "weld_group", "lug"], Field(description=(
        "bolt_group: which bolt of a pattern carries most (force, at, points or holes); bolted_joint: one preloaded bolt (diameter, torque_nm, nut_factor, tension, shear); "
        "weld_group: fillet welds (segments, leg, force, at); lug: plate with a pin, pulled along its axis (width, edge_distance, thickness, hole, pin, tension, yield_strength, ultimate_strength)."))],
    points: Annotated[list[list[float]] | None, Field(description="bolt_group: bolt centres [x, y] in the plane of the joint, mm.")] = None,
    holes: Annotated[list[str] | None, Field(description="bolt_group: or the bolts' holes in the active part, one round face each ('face@x,y,z' on the wall); force, at and moment are then in the model's axes.")] = None,
    segments: Annotated[list[list[float]] | None, Field(description="weld_group: straight welds [x1, y1, x2, y2] and round ones [x, y, diameter] in the plane of the joint, mm.")] = None,
    leg: Annotated[float | None, Field(gt=0, description="weld_group: leg of the fillet, mm (the throat is 0.707 of it).")] = None,
    force: Annotated[list[float] | None, Field(min_length=2, max_length=3, description="bolt_group, weld_group: limit force [x, y] or [x, y, z] in N on the attached part; z is square to the plane, positive pulls it off.")] = None,
    at: Annotated[list[float] | None, Field(min_length=2, max_length=3, description="Where that force acts, [x, y] or [x, y, z] in mm; z is the height above the plane.")] = None,
    moment: Annotated[list[float] | None, Field(min_length=3, max_length=3, description="A moment [x, y, z] in N mm besides the force.")] = None,
    diameter: Annotated[float | None, Field(gt=0, description="Nominal diameter of the bolt, mm: bolted_joint, and for the bearing stress of a bolt_group.")] = None,
    torque_nm: Annotated[float | None, Field(gt=0, description="bolted_joint: tightening torque in N m, above the running torque of a locking feature.")] = None,
    nut_factor: Annotated[float | None, Field(gt=0, lt=1, description="bolted_joint: K in preload = torque / (K x diameter); about 0.2 dry, 0.12 to 0.16 lubricated, better from a test.")] = None,
    preload: Annotated[float | None, Field(gt=0, description="bolted_joint: nominal preload in N, instead of torque and nut factor.")] = None,
    preload_scatter: Annotated[float, Field(ge=0, lt=1, description="bolted_joint: how far the preload may be off, as a part of it: 0.35 dry, 0.25 lubricated at assembly.")] = 0.35,
    tension: Annotated[float | None, Field(ge=0, description="Limit pull in N on the one bolt, or on the lug.")] = None,
    shear: Annotated[float | None, Field(ge=0, description="bolted_joint: limit shear in N on one shear plane.")] = None,
    load_share: Annotated[float | None, Field(gt=0, le=1, description="bolted_joint: part of the pull that the bolt feels while the joint is closed (n x phi, often 0.1 to 0.3). Without it 1 is used, which is safe.")] = None,
    bolt_shear: Annotated[float | None, Field(gt=0, description="Ultimate shear load of one bolt in N (bolted_joint: for one shear plane).")] = None,
    bolt_tension: Annotated[float | None, Field(gt=0, description="Ultimate tension load of one bolt in N, the lower of bolt, nut and insert.")] = None,
    bolt_yield: Annotated[float | None, Field(gt=0, description="bolted_joint: yield tension load of the bolt in N.")] = None,
    threads_in_shear: Annotated[bool, Field(description="Threads in the shear plane (false: the plain shank).")] = True,
    thickness: Annotated[float | None, Field(gt=0, description="Plate thickness in mm: of the lug, or for the bearing stress of a bolt_group.")] = None,
    hole: Annotated[float | None, Field(gt=0, description="Hole diameter in mm: of the lug, or of a bolt_group whose bolt diameter is not given.")] = None,
    bearing_strength: Annotated[float | None, Field(gt=0, description="bolt_group: ultimate bearing strength Fbru of the plate in MPa, for your edge distance.")] = None,
    weld_strength: Annotated[float | None, Field(gt=0, description="weld_group: ultimate shear strength on the throat in MPa (AISC: 0.6 x the electrode's tensile strength).")] = None,
    width: Annotated[float | None, Field(gt=0, description="lug: width across the hole, mm.")] = None,
    edge_distance: Annotated[float | None, Field(gt=0, description="lug: middle of the hole to the end, mm.")] = None,
    pin: Annotated[float | None, Field(gt=0, description="lug: pin diameter, mm.")] = None,
    yield_strength: Annotated[float | None, Field(gt=0, description="lug: Fty in MPa.")] = None,
    ultimate_strength: Annotated[float | None, Field(gt=0, description="lug: Ftu in MPa.")] = None,
    ultimate_factor: Annotated[float, Field(gt=0, description="Factor of safety on limit load. BTH-1 asks 2 (category A) or 3 (B) for lifting lugs.")] = 1.5,
    yield_factor: Annotated[float, Field(gt=0, description="bolted_joint: factor on limit load for yielding.")] = 1.0,
    separation_factor: Annotated[float, Field(gt=0, description="bolted_joint: factor on limit load for the joint opening.")] = 1.2,
    fitting_factor: Annotated[float, Field(ge=1, description="Multiplies the other factors, for uneven load paths in joints; 1.0 when tests cover them.")] = 1.15,
) -> dict:
    """Joints by hand formulas with their sources: bolt patterns under an off-centre load, preloaded bolts (NASA-STD-5020B), fillet
    weld groups and pin lugs (ASME BTH-1). Strengths are yours; where one is missing the load comes back without a margin and ok is null.
    Example: joint_check(kind='bolt_group', points=[[-30,-20],[30,-20],[30,20],[-30,20]], force=[0,-1000], at=[100,0],
    bolt_shear=5000). Loads at the ends of a frame's members come from frame_check(details=[...]).
    MS = strength / (factors x limit load) - 1. For sizing and cross-checking, not a substitute for a released stress analysis."""
    given = {k: v for k, v in locals().items() if k not in ("kind", "ultimate_factor", "yield_factor", "separation_factor", "fitting_factor") and v is not None
             and v != _JOINT_DEFAULTS.get(k)}
    needs, may = _JOINT_NEEDS[kind]
    if missing := [k for k in needs if k not in given]:
        raise SwError(f"kind='{kind}' needs {', '.join(needs)}; {', '.join(missing)} missing.")
    if other := [k for k in given if k not in needs + may]:
        raise SwError(f"{', '.join(other)} is not used for kind='{kind}', so nothing was worked out. It takes {', '.join(needs + may)} and the factors.")
    if kind != "bolted_joint" and (other := [k for k, v, usual in (("yield_factor", yield_factor, 1.0), ("separation_factor", separation_factor, 1.2)) if v != usual]):
        raise SwError(f"{' and '.join(other)} is for kind='bolted_joint' only, so nothing was worked out. kind='{kind}' goes by ultimate_factor and fitting_factor.")
    factor = ultimate_factor * fitting_factor
    factors = {"ultimate_factor": ultimate_factor, "fitting_factor": fitting_factor}
    if kind == "bolt_group":
        out = _bolt_group(points, holes, force, at, moment, factor, bolt_shear, bolt_tension, threads_in_shear, thickness, hole, diameter, bearing_strength)
    elif kind == "weld_group":
        out = _weld_group(segments, leg, force, at, moment, factor, weld_strength)
    elif kind == "bolted_joint":
        factors |= {"yield_factor": yield_factor, "separation_factor": separation_factor}
        out = _bolted_joint(diameter, torque_nm, nut_factor, preload, preload_scatter, tension or 0.0, shear or 0.0, load_share, factor, yield_factor * fitting_factor,
                            separation_factor * fitting_factor, bolt_tension, bolt_yield, bolt_shear, threads_in_shear)
    else:
        r = joints.lug(width, edge_distance, thickness, hole, pin, tension, yield_strength, ultimate_strength, factor)
        out = {"strength_N": {k: _rnd(v) for k, v in r["strengths"].items()}, "net_stress_MPa": _rnd(r["net_stress"]), "bearing_stress_MPa": _rnd(r["bearing_stress"]),
               "pin_shear_stress_MPa": _rnd(r["pin_shear"]), "cr": _rnd(r["cr"]), "effective_width_mm": _rnd(r["effective_width"]), "margins": r["margins"],
               "source": "ASME BTH-1, 3-3.3 (written for steel lifting lugs), shear planes taken as 2 x (edge distance - half the hole) x thickness",
               "not_covered": "pulls at an angle or sideways, bending and shear strength of the pin (its stress in double shear is given), fatigue, wear, other materials' brittleness"}
        if pin < 0.9 * hole:
            out["warnings"] = [f"The pin is loose in the hole ({pin:g} in {hole:g}): BTH-1's bearing and fracture formulas are for close fits (pin at least 0.9 of the hole)."]
    margins = out.pop("margins")
    low = min(margins, key=margins.__getitem__, default=None)
    # a load that no strength was given for must not pass as checked
    unchecked = []
    for what, load, strength, name in (
            ("shear", out.get("max_shear_N", shear if kind == "bolted_joint" else 0), bolt_shear, "bolt_shear"),
            ("tension", out.get("max_tension_N", tension if kind == "bolted_joint" else 0), bolt_tension, "bolt_tension"),
            ("yielding under tension and preload", kind == "bolted_joint", bolt_yield, "bolt_yield"),
            ("bearing in the plate", out.get("bearing_stress_MPa") if kind == "bolt_group" else 0, bearing_strength, "bearing_strength"),
            ("the welds", kind == "weld_group", weld_strength, "weld_strength")):
        if load and not strength:
            unchecked.append(f"{what} ({name} is not given)")
    if kind == "bolt_group" and not diameter and 0 <= margins.get("bearing", math.inf) < 0.25:  # a loose bolt has up to a fifth less than its hole
        unchecked.append("bearing on the bolt's own diameter (diameter is not given)")
    failed = low is not None and margins[low] < 0
    head: dict[str, Any] = {"kind": kind, "ok": False if failed else None if unchecked or low is None else True}
    if low is not None:
        head |= {"governs": low if math.isfinite(margins[low]) else None, "ms": {k: _ms(v) for k, v in margins.items()}}
    if unchecked:
        head["not_checked"] = unchecked
    return head | out | {"factors": factors, "basis": _HAND}


def _hole(doc: Any, ref: str) -> tuple[list[float], list[float], float]:
    """(point on the axis halfway down, axis, diameter) in mm of a round hole."""
    face = g.resolve(doc, ref)
    if face.kind != "face" or not (s := SW.cast(face.obj.GetSurface(), "ISurface")).IsCylinder():
        raise SwError(f"{ref} is not a round face; give a point on the wall of each hole.")
    p = list(s.CylinderParams)
    box = list(face.obj.GetBox())
    down = sum(((box[k] + box[k + 3]) / 2 - p[k]) * p[3 + k] for k in range(3))
    return [to_mm(p[k] + down * p[3 + k]) for k in range(3)], p[3:6], to_mm(2 * p[6])


def _bolt_group(points: Any, holes: Any, force: Any, at: Any, moment: Any, factor: float, bolt_shear: float | None, bolt_tension: float | None, threads: bool,
                thickness: float | None, hole: float | None, diameter: float | None, bearing_strength: float | None) -> dict:
    if (points is None) == (holes is None):
        raise SwError("Give the bolts as points or as holes, one of them.")
    if holes and (len(force) != 3 or len(at) != 3):
        raise SwError("With holes, force and at are in the model's axes: three numbers each.")
    normal, warnings = [0.0, 0.0, 1.0], []
    out: dict[str, Any] = {}
    if holes:
        doc = SW.active("part")
        found = [_hole(doc, h) for h in holes]
        normal = found[0][1]
        if any(abs(sum(a * b for a, b in zip(normal, axis))) < 0.9999 for _, axis, _ in found):
            raise SwError("The holes are not parallel, so they are not one bolt pattern.")
        spots = [p for p, _, _ in found]
        if any(math.dist(p, q) < 1e-3 for i, p in enumerate(spots) for q in spots[:i]):
            raise SwError("Two of the faces belong to the same hole; give one face for each hole.")
        depth = [sum(a * b for a, b in zip(p, normal)) for p in spots]
        if max(depth) - min(depth) > 1:
            warnings.append(f"The holes are at different depths ({max(depth) - min(depth):.1f} mm); they are treated as in one plane, the average one.")
        out["hole_diameters_mm"] = [round(d, 3) for _, _, d in found]
        if thickness and hole is None:
            hole = min(d for _, _, d in found)
    else:
        spots = [_vector("points", p, (2,)) + [0.0] for p in points]
    if not spots:
        raise SwError("There are no bolts.")
    width = min((d for d in (diameter, hole) if d), default=None)
    if (thickness is None) != (width is None) or (bearing_strength and thickness is None):
        raise SwError("The bearing stress needs thickness and the bolt's diameter.")
    pull = [*map(float, force), 0.0][:3]
    r = joints.bolt_group(spots, normal, pull, [*map(float, at), 0.0][:3], list(moment or [0.0] * 3), factor, bolt_shear, bolt_tension, threads,
                          (width, thickness, bearing_strength) if thickness else None, either_side=bool(holes))
    most = max(r["shear"], r["tension"])
    small = lambda v: _clean([v], most)[0]  # noqa: E731
    out |= {"max_shear_N": small(r["shear"]), "max_tension_N": small(r["tension"]),
            "bolts": [{"at": _place(b["at"] if holes else b["at"][:2]), "shear_N": small(b["shear"]), "tension_N": small(b["tension"])} for b in r["bolts"]],
            "centroid": _place(r["centroid"] if holes else r["centroid"][:2]), "polar_mm2": _rnd(r["polar"], 6)}
    if "bearing" in r:
        out |= {"bearing_stress_MPa": _rnd(r["bearing"]), "bearing_diameter_mm": round(width, 3)}
        if not diameter:
            warnings.append(f"The bearing stress is that on the whole hole ({width:g} mm). A bolt with clearance is thinner and presses harder: give its diameter.")
    if holes:
        warnings.append("Heights are measured from the middle of the holes' depth, and a push on the plate counts as a pull (which side the base is on is not known).")
    if warnings:
        out["warnings"] = warnings
    return out | {"margins": r["margins"], "source": "elastic method (Shigley 8-12; AISC Manual part 7), shear with tension after NASA-STD-5020B eq. 20 and 22",
                  "not_covered": "prying (it adds to the tension of flexible flanges), tear-out to the edge, bolt bending in thick or loose stacks, friction, preload (bolted_joint), fatigue"}


def _weld_group(segments: Any, leg: float, force: Any, at: Any, moment: Any, factor: float, strength: float | None) -> dict:
    lines: list[tuple[list[float], list[float]]] = []
    for s in segments:
        s = _vector("segments", s, (3, 4))
        if len(s) == 3:
            if s[2] <= 0:
                raise SwError(f"segments: the diameter of {s} must be above 0.")
            lines += joints.circle([s[0], s[1], 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], s[2])
        else:
            lines.append(([s[0], s[1], 0.0], [s[2], s[3], 0.0]))
    if not lines:
        raise SwError("There are no welds.")
    r = joints.weld_group(lines, [0.0, 0.0, 1.0], leg, [*map(float, force), 0.0][:3], [*map(float, at), 0.0][:3], list(moment or [0.0] * 3), factor, strength)
    return {"throat_stress_MPa": _rnd(r["throat_stress"]), "line_load_N_per_mm": _rnd(r["line_load"]), "highest_at": _place(r["where"][:2]), "leg_stress_MPa": _rnd(r["leg_stress"]),
            "weld_length_mm": _rnd(r["length"]), "centroid": _place(r["centroid"][:2]), "polar_mm3": _rnd(r["polar"], 6), "margins": r["margins"],
            "source": "welds as lines, elastic vector method (Shigley 9-1, 9-2; Blodgett 7.4); all of the load counts as shear on the throat",
            "not_covered": "the plates beside the weld (leg_stress is the stress on the fused face; aluminium loses strength there), weld quality, start and stop craters, bending of thin walls, fatigue"}


def _bolted_joint(diameter: float | None, torque: float | None, k: float | None, preload: float | None, scatter: float, tension: float, shear: float, share: float | None,
                  ultimate: float, yields: float, separation: float, strength: float | None, yield_load: float | None, shear_strength: float | None, threads: bool) -> dict:
    if (preload is None) == (torque is None):
        raise SwError("Give torque_nm (with diameter and nut_factor) or preload, one of them.")
    if preload is None:
        if diameter is None or k is None:
            raise SwError("torque_nm needs diameter and nut_factor for the preload: torque / (nut_factor x diameter).")
        preload = torque * 1000 / (k * diameter)  # NASA-STD-5020B, eq. 24
    elif diameter is not None or k is not None:
        raise SwError("diameter and nut_factor go with torque_nm, not with preload.")
    relaxation = 0.05
    r = joints.bolted_joint(preload, scatter, 0.0, relaxation, tension, shear, share or 1.0, ultimate, yields, separation, strength, yield_load, shear_strength, threads)
    out = {"nominal_preload_N": _rnd(preload), "max_preload_N": _rnd(r["max_preload"]), "min_preload_N": _rnd(r["min_preload"]), "bolt_load_N": _rnd(r["bolt_load"]),
           "joint_opens_at_N": _rnd(r["opens_at"])}
    if "ultimate tension before separation" in r:
        out["breaks_before_opening"] = r["ultimate tension before separation"]
    if "preload_of_yield" in r:
        out["preload_of_yield"] = _rnd(r["preload_of_yield"])
    if share is None:
        out["warnings"] = ["load_share is not given: all of the pull is added to the preload. With the real share (often 0.1 to 0.3) the margins are higher."]
    return out | {"margins": r["margins"], "assumed": f"preload off by {scatter:.0%} either way, 5 % lost after tightening (metal parts)",
                  "source": "NASA-STD-5020B, 4.3 and 4.4 (eq. 3, 4, 6 to 11, 14 to 17, 19, 20, 22)",
                  "not_covered": "temperature and creep, tolerance of the torque wrench (put it in preload_scatter), prying, bolt bending, thread and insert pull-out (take the lowest as bolt_tension), friction, slip, fatigue"}


# ---------------------------------------------------------------------------------------------- panels


@tool(READ_ONLY)
def plate_check(
    kind: Annotated[Literal["pressure", "buckling", "hole"], Field(description=(
        "pressure: rectangular panel under even pressure (size, pressure, edges); buckling: rectangular panel, simply supported all round, pressed along its length and/or sheared "
        "(size, compression, shear_flow); hole: round hole in the middle of a strip in tension (width, hole, tension)."))],
    thickness: Annotated[float, Field(gt=0, description="Plate thickness, mm.")],
    yield_strength: Annotated[float, Field(gt=0, description="Fty in MPa, from your design allowables.")],
    e_modulus: Annotated[float | None, Field(gt=0, description="Young's modulus in MPa; for pressure and buckling.")] = None,
    size: Annotated[list[float] | None, Field(min_length=2, max_length=2, description="pressure, buckling: panel between its supports [length, width], mm; compression acts along the length.")] = None,
    pressure: Annotated[float | None, Field(description="pressure: limit pressure in MPa (0.1 = 1 bar).")] = None,
    edges: Annotated[Literal["simply_supported", "clamped"], Field(description="pressure: edges held flat but free to turn, or held against turning too (stiff frame, or a panel that goes on beyond).")] = "simply_supported",
    compression: Annotated[float | None, Field(ge=0, description="buckling: limit force pressing on the width in N, in total.")] = None,
    shear_flow: Annotated[float | None, Field(description="buckling: limit shear along the edges in N per mm.")] = None,
    width: Annotated[float | None, Field(gt=0, description="hole: width of the strip, mm.")] = None,
    hole: Annotated[float | None, Field(gt=0, description="hole: diameter, mm.")] = None,
    tension: Annotated[float | None, Field(ge=0, description="hole: limit pull along the strip in N.")] = None,
    ultimate_strength: Annotated[float | None, Field(gt=0, description="Ftu in MPa, for the ultimate margin.")] = None,
    yield_factor: Annotated[float, Field(gt=0, description="Factor on limit load for the yield margin.")] = 1.0,
    ultimate_factor: Annotated[float, Field(gt=0, description="Factor of safety on limit load for the ultimate and buckling margins.")] = 1.5,
    max_deflection: Annotated[float | None, Field(gt=0, description="pressure: allowed deflection in mm, to check against.")] = None,
    poisson: Annotated[float, Field(ge=0, lt=0.5, description="Poisson's ratio (0.33 aluminium, 0.3 steel).")] = 0.33,
) -> dict:
    """Flat panels by hand formulas: covers, tank walls and skins under pressure, buckling of a panel in compression and shear, and the
    stress at a hole. Example: plate_check(kind='pressure', size=[200, 100], thickness=2, pressure=0.02, e_modulus=71000,
    yield_strength=276). MS = allowable / (factor x stress) - 1. Thin plates, linear theory; no stiffeners, other outlines, free edges or
    fatigue life. For sizing and cross-checking, not a substitute for a released stress analysis."""
    uses = {"pressure": ("size", "pressure", "e_modulus"), "buckling": ("size", "e_modulus"), "hole": ("width", "hole", "tension")}
    extra = {"pressure": ("max_deflection", "ultimate_strength"), "buckling": ("compression", "shear_flow"), "hole": ("ultimate_strength",)}
    given = {k: v for k, v in {"size": size, "pressure": pressure, "e_modulus": e_modulus, "compression": compression, "shear_flow": shear_flow, "width": width, "hole": hole,
                               "tension": tension, "max_deflection": max_deflection, "ultimate_strength": ultimate_strength}.items() if v is not None}
    if missing := [k for k in uses[kind] if k not in given]:
        raise SwError(f"kind='{kind}' needs {', '.join(uses[kind])}; {', '.join(missing)} missing.")
    if other := [k for k in given if k not in uses[kind] + extra[kind] + (("e_modulus", "ultimate_strength"))]:
        raise SwError(f"{', '.join(other)} is not used for kind='{kind}', so nothing was worked out. It takes {', '.join(uses[kind] + extra[kind])}.")
    if edges == "clamped" and kind != "pressure":
        raise SwError("edges='clamped' is only worked out for pressure; buckling takes the edges as simply supported, which is safe.")
    if size and min(size) <= 0:
        raise SwError("size needs a length and a width above 0.")
    warnings: list[str] = []
    out: dict[str, Any] = {"kind": kind}
    margins: dict[str, float] = {}
    if size and min(size) < 10 * thickness:
        warnings.append(f"The panel is only {min(size) / thickness:.1f} times as wide as thick; thin-plate formulas are for 10 and more.")
    if kind == "pressure":
        b, q = min(size), abs(pressure)
        if edges == "clamped":
            alpha, beta, middle = plates.clamped_plate(*size, poisson)
            out["middle_stress_MPa"] = _rnd(middle * q * b * b / thickness ** 2)
            where = "middle of the long edges"
        else:
            alpha, beta = plates.supported_plate(*size, poisson)
            where = "middle"
        stress, move = beta * q * b * b / thickness ** 2, alpha * q * b ** 4 / (e_modulus * thickness ** 3)
        out |= {"max_stress_MPa": _rnd(stress), "at": where, "deflection_mm": _rnd(move), "edge_load_N": _rnd(q * size[0] * size[1])}
        margins["yield"] = yield_strength / (yield_factor * stress) - 1 if stress else math.inf
        if ultimate_strength:
            margins["ultimate"] = ultimate_strength / (ultimate_factor * stress) - 1 if stress else math.inf
        if move > thickness / 2:
            warnings.append(f"The deflection is above half the thickness ({thickness / 2:g} mm): the panel then also carries by stretching. The real deflection and bending stress are "
                            "lower than these, but the edges are pulled inwards, which is not in the result.")
        if max_deflection is not None:
            out["deflection_ok"] = move <= max_deflection
        out["source"] = "Navier's series (Timoshenko, Plates and Shells, 30)" if edges == "simply_supported" else "energy method, checked against Roark table 11.4 (all edges fixed)"
        out["not_covered"] = "stretching of the panel at large deflections, edges that give, fasteners along the edges, holes, stiffeners, fatigue"
    elif kind == "buckling":
        if not compression and not shear_flow:
            raise SwError("kind='buckling' needs compression, shear_flow, or both.")
        r = plates.panel_buckling(size[0], size[1], thickness, (compression or 0.0) / (size[1] * thickness), abs(shear_flow or 0.0) / thickness, e_modulus, poisson, yield_strength)
        out |= {"compression_stress_MPa": _rnd(r["press"]), "shear_stress_MPa": _rnd(r["shear"]), "critical_compression_MPa": _rnd(r["press_limit"]),
                "critical_shear_MPa": _rnd(r["shear_limit"]), "k_compression": _rnd(r["k_press"]), "half_waves": r["waves"], "k_shear": _rnd(r["k_shear"])}
        margins["buckling"] = r["factor"] / ultimate_factor - 1
        together = math.sqrt(r["press"] ** 2 + 3 * r["shear"] ** 2)  # decides only with factors far apart: the critical stresses stay below yield
        margins["yield"] = yield_strength / (yield_factor * together) - 1
        if ultimate_strength:
            margins["ultimate"] = ultimate_strength / (ultimate_factor * together) - 1
        out["source"] = "Timoshenko and Gere, 9.2 and 9.7, with Johnson's reduction for yielding; together compression / its limit + (shear / its limit)^2 = 1"
        out["not_covered"] = "what the panel carries after buckling, pressing across the width as well, bending in the plane, free edges (a flange buckles much earlier), stiffeners, holes, dents"
    else:
        ratio = hole / width
        if ratio >= 1:
            raise SwError("The hole is wider than the strip.")
        kt = plates.hole_factor(ratio)
        net = tension / ((width - hole) * thickness)
        out |= {"net_stress_MPa": _rnd(net), "kt_net": _rnd(kt), "peak_stress_MPa": _rnd(kt * net), "gross_stress_MPa": _rnd(tension / (width * thickness))}
        margins["yield"] = yield_strength / (yield_factor * net) - 1 if net else math.inf
        if ultimate_strength:
            margins["ultimate"] = ultimate_strength / (ultimate_factor * net) - 1 if net else math.inf
        if ratio > 0.5:
            warnings.append(f"The hole takes {ratio:.0%} of the width; the factor is confirmed up to 50 %.")
        if kt * net > yield_strength:
            warnings.append("The peak stress at the edge of the hole is above yield at limit load: a ductile metal gives there a little, but it matters for repeated loads and brittle materials.")
        out["source"] = "Roark, table 17.1 (Howland); the margins are for the net section, as for ductile metals, and leave the peak out"
        out["not_covered"] = "a hole off the middle, near another one or loaded by a pin (joint_check, kind='lug'), bending, fatigue life"
    low = min(margins, key=margins.__getitem__)
    out |= {"ms": {k: _ms(v) for k, v in margins.items()}, "ok": margins[low] >= 0 and out.get("deflection_ok", True), "basis": _HAND,
            "factors": {"yield_factor": yield_factor, "ultimate_factor": ultimate_factor}}
    if warnings:
        out["warnings"] = warnings
    return out
