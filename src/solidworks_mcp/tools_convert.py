"""Holes, fillets and pockets of a body without features made again as features, whose dimensions can then be changed. The whole
part in one go is in featureworks.

The faces are deleted, which heals the body, and a feature of the same size is put in their place. The volume and the surfaces
before and after tell whether it is the same shape; where it is not, that replacement is undone and the faces stay as they were."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

import pywintypes
from pydantic import Field

from . import featureworks
from . import geometry as g
from . import tools_recognize as tr
from .com import SW
from .errors import SwError
from .registry import WRITES, _explain, tool
from .tools_features import (
    _DEFINITIONS,
    _HOLE_DEPTH,
    LeftBehind,
    _hole_data,
    _hole_measure,
    _made_since,
    _missing_after,
    _or_nothing,
    _surface_of,
    _tree_end,
    _volume,
    chamfer,
    delete_faces,
    extrude,
    fillet,
    hole,
)
from .tools_inspect import _dims_of
from .tools_recognize import TOL, Edge, Face, Vec, _along, _cross, _dot, _off_axis, _parallel, _sub, _unit
from .tools_select import numbers
from .tools_sketch import finish_sketch, modify_sketch, sketch, start_sketch
from .tools_surface import _LIFT, _hits

Way = Callable[[], dict]  # makes a feature and answers what the tool that makes it answers; what the user has to know of it is under "told"


@dataclass
class _Job:
    """One thing to convert."""

    what: str
    faces: list[int]  # those that go away
    ways: list[Way]  # to make it again, the one that says most about it first; the next is tried when one gives another shape
    count: int = 1
    before: Way | None = None  # what has to be there before the faces go; undoing a way takes it along
    after: Way | None = None  # what follows when it is made
    note: str = ""  # what the user has to know of the feature, whichever way made it
    last_resort: list[Way] = field(default_factory=list)  # tried when all of `ways` failed; why those did is what the user is told


def _clean(v: float) -> float:
    """A size (mm) without the noise of a STEP file."""
    near = round(v, 3)
    return (near if abs(v - near) < 2e-6 else round(v, 6)) + 0.0


def _at(kind: str, p: Vec) -> str:
    return f"{kind}@" + ",".join(f"{c + 0.0:.6f}" for c in p)


def _across(d: Vec) -> Vec:
    """Some direction square to d."""
    return _unit(_off_axis([1.0, 0.0, 0.0] if abs(d[0]) < 0.9 else [0.0, 1.0, 0.0], [0.0] * 3, d))


_size = tr._short


# ---------------------------------------------------------------------------------------------- holes


def _unfit_hole(h: dict, thread: str | None) -> str | None:
    """Why a recognised hole cannot be made again as a feature, None when it can."""
    bottom = h.get("bottom")
    if h["kind"] not in ("plain", "counterbore", "countersink"):
        return f"a {h['kind'].replace('_', ' ')} hole; only plain, counterbored and countersunk ones are made again"
    if "wall_deg" in h or "nearest_wall" in h:
        return "its wall does not go all the way round"
    if "edge_radius" in h:
        return "its edge is rounded; take the rounding away with delete_faces first and put it back with fillet"
    if "note" in h:
        return h["note"].rstrip(".")
    if any(abs(c["angle"] - 90) > 0.01 for c in (h.get("chamfer"), h.get("far_chamfer")) if c):
        return "its edge is broken at another angle than 45 degrees"
    if bottom not in (None, "flat", "118 deg point"):
        return f"its bottom ({bottom}) is neither flat nor a 118 deg point"
    if bottom == "flat" and h["kind"] != "plain":
        return f"a {h['kind']} hole with a flat bottom, where the Hole Wizard drills a point"
    if thread and (h["kind"] != "plain" or bottom == "flat" or "chamfer" in h or "far_chamfer" in h):
        return "a tapped hole is made from a plain one with sharp edges, through or with a 118 deg point"
    return None


def _broken_edges(h: dict) -> Iterator[tuple[float, float, float]]:
    """The 45 degree chamfers at both ends of a hole: (size, place along the hole, radius of the edge to break)."""
    if c := h.get("chamfer"):
        inner = h.get("head_diameter", h["diameter"])
        yield (c["diameter"] - inner) / 2, 0.0, inner / 2
    if c := h.get("far_chamfer"):
        size = (c["diameter"] - h["diameter"]) / 2
        yield size, h["depth"] + size, h["diameter"] / 2


def _goes_on(doc: Any, h: dict) -> bool:
    """Whether a through hole, drilled on, comes to more of the part: the other lug of a clevis, the far wall of a box or tube.
    Looked for along its axis and just outside its wall, as there may be a hole of the same size already."""
    c = h.get("far_chamfer")
    wide = (c or h)["diameter"] / 2
    into = h["direction"]
    end = _along(h["at"], into, h["depth"] + wide - h["diameter"] / 2 + _LIFT * 1000)
    side = _across(into)
    round_ = [_along([(wide + 0.05) * math.cos(t) * c for c in side], _cross(into, side), (wide + 0.05) * math.sin(t)) for t in (math.pi * n / 4 for n in range(8))]
    base = [[(a + b) / 1000 for a, b in zip(end, off)] for off in ([0.0] * 3, *round_)]
    met: dict[int, list[Vec]] = {}
    for n, p in _hits(doc, g.bodies(doc), base, [into] * len(base)):
        met.setdefault(n, []).append(p)
    # one place alone is no wall behind: beside a slanted exit a ray begins in the wall of the hole itself and only leaves that
    return any(math.dist(ps[0], q) > 1e-6 for ps in met.values() for q in ps)


def _hole_job(group: list[dict], thread: str | None, goes_on: bool = False) -> _Job:
    """Holes of one size, direction and level as one feature; `goes_on` when there is more of the part behind one of them."""
    h = group[0]
    at = [[_clean(c) for c in x["at"]] for x in group]
    d = _clean(h["diameter"])
    deep: dict[str, Any] = {} if h["through"] else {"depth": _clean(h["depth"])}
    stop = {"end": "up_to_next"} if goes_on else deep  # through its own wall only

    def circles() -> dict:
        start_sketch(on=_at("face", at[0]))
        sketch(entities=[{"type": "circle", "center": p, "radius": d / 2} for p in at], coords="model")
        name = finish_sketch(fully_define=True)["sketch"]
        return extrude(sketch=name, cut=True, **deep or {"end": "up_to_next"})  # through one wall of a tube, not through both

    what = f"{h['kind']} hole Ø{_size(d)}"
    if h["kind"] == "plain":
        made = [lambda **end: hole(f"Ø{d:g}", at, **end), lambda **end: hole("Ø8", at, diameter=d, **end)] if h.get("bottom") != "flat" else []
        last = [circles]
    else:
        third, unit = ("head_depth", "deep") if h["kind"] == "counterbore" else ("head_angle", "deg")
        own = {"diameter": d, "head_diameter": _clean(h["head_diameter"]), third: _clean(h[third])}
        what += f", head Ø{_size(h['head_diameter'])} x {_size(h[third])} {unit}"
        screw = min(tr._SCREWS, key=lambda s: abs(tr._SCREWS[s][1] - d))  # by its clearance hole
        made, last = [lambda **end: hole(screw, at, kind=h["kind"], **own, **end)], []
        if abs(tr._SCREWS[screw][1] - d) < 1e-3:  # it may be the hole of the table, which then bears its name
            made.insert(0, lambda **end: hole(screw, at, kind=h["kind"], **end))
    if thread:
        what = f"{thread} tapped hole"
        made, last = [lambda **end: hole(thread, at, kind="tapped", standard="ansi_inch" if re.search(r"[#/-]", thread) else "iso", **end)], []

    def one_wall(make: Callable[..., dict]) -> dict:
        out = make(**stop)
        return out | {"told": out["note"]} if goes_on and out.get("note") else out  # how deep it is made to come out of a curved wall

    ways: list[Way] = [*(lambda make=make: one_wall(make) for make in made), *last]
    last_resort: list[Way] = []
    if goes_on:  # better than none, where an opening behind lets it through
        told = ("It is cut through all, so it runs on through the opening behind it in the same line: made wider, it widens that as well. "
                "hole(end='up_to_next') or extrude(cut=true, end='up_to_next') make one that stops.")
        last_resort = [lambda make=make: make() | {"told": told} for make in made]
    broken = list(_broken_edges(h))

    def breaks() -> dict:
        side = _across(h["direction"])
        made = [chamfer(_clean(size), edges=[_at("edge", _along(_along(x["at"], h["direction"], place), side, r)) for x in group]) for size, place, r in broken]
        return {"features": [m["feature"] for m in made]}

    return _Job(what + (", through" if h["through"] else f", {_size(h['depth'])} deep"), [x["face"] for x in group], ways, len(group),
                after=breaks if broken else None, last_resort=last_resort)


# ---------------------------------------------------------------------------------------------- fillets


def _fillet_radius(f: Face) -> float:
    return f.minor if f.kind == "torus" else f.radius if f.kind in ("cylinder", "sphere") else 0.0


def _smooth_into(i: int, faces: list[Face], edges: dict[Any, Edge]) -> list[tuple[Edge, int]]:
    """The edges along which a round face runs smoothly into its neighbours, with the neighbour; the others are its ends."""
    f = faces[i]
    out = []
    for e in (edges[k] for k in f.edges):
        if f.kind == "cylinder":
            along = e.kind == "line" and _parallel(_unit(_sub(e.end, e.start)), f.axis)
        else:
            along = f.kind == "torus" and e.kind == "circle" and _parallel(e.more["axis"], f.axis) and math.hypot(*_off_axis(e.more["center"], f.point, f.axis)) < TOL
        for j in set(e.faces) - {i} if along else ():
            n, m = faces[j].normal(e.start), f.normal(e.start)
            if n is not None and _dot(n, m) > 1 - 1e-6:
                out.append((e, j))
    return out


def _sharp_edge(i: int, faces: list[Face], edges: dict[Any, Edge]) -> Vec | None:
    """A point of the edge that comes back when a fillet face is taken away: where the two faces beside it meet. None when the
    face is no fillet between two faces."""
    f = faces[i]
    beside = _smooth_into(i, faces, edges)
    if len(beside) < 2:
        return None
    # the middle of the round section through the fillet, half way along it, and the ways from there to its two sides
    if f.kind == "cylinder":
        spans = [sorted(_dot(_sub(q, f.point), f.axis) for q in (e.start, e.end)) for e, _ in beside]
        lo, hi = max(s[0] for s in spans), min(s[1] for s in spans)
        if hi - lo < 1e-6:
            return None
        middle = _along(f.point, f.axis, (lo + hi) / 2)
        ways = [(_unit(_off_axis(e.start, f.point, f.axis)), j) for e, j in beside]
    else:
        line = beside[0][0].points()
        out = _unit(_off_axis(line[len(line) // 2], f.point, f.axis))
        middle = _along(f.point, out, f.radius)
        ring = lambda q: _along(_along(f.point, out, math.hypot(*_off_axis(q, f.point, f.axis))), f.axis, _dot(_sub(q, f.point), f.axis))
        ways = [(_unit(_sub(ring(e.start), middle)), j) for e, j in beside]
    a, one = ways[0]
    b, two = next(((w, j) for w, j in ways if _dot(w, a) < 1 - 1e-6), (a, one))
    half = math.hypot(*(x + y for x, y in zip(a, b))) / 2  # cosine of half the angle it turns through
    if b is a or half < 0.05:  # nearly half a turn, like the end of a slot: its sides are parallel and never meet
        return None
    if any(min(math.dist(w, a), math.dist(w, b)) > 1e-3 for w, _ in ways):
        return None
    p = _along(middle, _unit([x + y for x, y in zip(a, b)]), _fillet_radius(f) / half)
    for _ in range(20):  # that is right between two flat faces; beside a round one it takes a few steps
        n, m = faces[one].normal(p), faces[two].normal(p)
        if n is None or m is None or (across := 1 - _dot(n, m) ** 2) < 1e-9:
            return None
        u, v = faces[one].above(p), faces[two].above(p)
        if max(abs(u), abs(v)) < 1e-9:
            return p
        c = _dot(n, m)
        p = _along(_along(p, n, -(u - v * c) / across), m, -(v - u * c) / across)
    return None


def _fillet_chain(i: int, faces: list[Face], edges: dict[Any, Edge], in_holes: set[int]) -> set[int]:
    """The fillet faces that belong together: of one radius, and touching each other."""
    r = _fillet_radius(faces[i])
    out, todo, no = {i}, [i], set(in_holes)
    while todo:
        for j in {j for k in faces[todo.pop()].edges for j in edges[k].faces} - out - no:
            if abs(_fillet_radius(faces[j]) - r) < TOL and (faces[j].kind == "sphere" or _sharp_edge(j, faces, edges)):
                out.add(j)
                todo.append(j)
            else:
                no.add(j)
    return out


def _fillet_job(chain: set[int], faces: list[Face], edges: dict[Any, Edge]) -> _Job:
    r = _clean(_fillet_radius(faces[min(chain)]))
    sharp = [p for i in sorted(chain) if faces[i].kind != "sphere" and (p := _sharp_edge(i, faces, edges))]

    def lines() -> list[str]:
        """The edges that came back, each once: the halves of one fillet have the same."""
        doc, out = SW.active("part"), []
        for p in sharp:
            ref = _at("edge", p)
            e = g.resolve(doc, ref).obj
            if math.dist([c / 1000 for c in p], list(e.GetClosestPointOn(*(c / 1000 for c in p)))[:3]) > 2e-6:
                raise SwError("the sharp edge did not come back where its two faces meet")
            if not any(SW.app.IsSame(e, x) == 1 for x, _ in out):
                out.append((e, ref))
        return [ref for _, ref in out]

    return _Job(f"fillet R{_size(r)}", sorted(chain), [lambda: fillet(r, edges=lines()), lambda: fillet(r, edges=lines(), tangent_propagation=False)], len(chain))


# ---------------------------------------------------------------------------------------------- pockets


def _unfit_pocket(p: dict, in_holes: set[int]) -> str | None:
    if in_holes & set(p["faces"]):
        return "there is a hole in it, or its wall is one; delete_faces and hole make them anew"
    if "levels" in p or isinstance(p.get("floor_radius"), list):
        return f"it has {'floors at several depths' if 'levels' in p else 'fillets of several radii at its floor'}"
    if p["odd"] or "note" in p:
        return p.get("note", "some of its faces are neither straight walls nor a flat floor").rstrip(".")
    return None


def _pocket_job(p: dict, faces: list[Face], edges: dict[Any, Edge], ref: Callable[[int], str]) -> _Job:
    own = set(p["faces"])
    loop = next(x for x in faces[p["rim_face"]].inner if own & {j for k in x for j in edges[k].faces})
    middle = lambda q: [(a + b) / 2 for a, b in zip(*q)] if len(q) == 2 else q[len(q) // 2]
    outline = [_at("edge", middle(edges[k].points())) for k in loop]
    on, depth, name = ref(p["rim_face"]), _clean(p["depth"]), ""

    def drawn() -> dict:
        nonlocal name
        start_sketch(on=on)
        modify_sketch(operations=[{"op": "convert", "refs": outline}])  # it keeps to these edges when the faces are gone, as it comes before that
        name = finish_sketch()["sketch"]
        return {}

    # to the next face first: it goes through one wall of a box, and stays right when the wall behind it changes
    ends = [{"end": "up_to_next"}, {"end": "through_all"}] if p.get("through") else [{"depth": depth}]
    after = None
    if r := p.get("floor_radius"):
        floor = ref(p["end_face"])
        after = lambda: fillet(_clean(r), faces=[floor])
    what = "pocket " + (" x ".join(_size(v) for v in p["size"]) if "size" in p else f"Ø{_size(p['diameter'])}")
    what += f" R{_size(p['corner_radius'])}" if p.get("corner_radius") else ""
    return _Job(what + (", through" if p.get("through") else f", {_size(depth)} deep"), p["faces"],
                [lambda end=end: extrude(sketch=name, cut=True, **end) for end in ends], before=drawn, after=after,
                note=("Its outline follows the edges of the import and has no dimensions of its own" + ("" if p.get("through") else ", only its depth has")
                      + ": to change its length or width move its walls with move_faces."))


# ---------------------------------------------------------------------------------------------- one after the other


def _replace(doc: Any, job: _Job, away: list[str], surfaces: list[tuple]) -> list[dict]:
    """Delete the faces of a job and make a feature in their place; what the tools that made it answered. It raises when none of
    the ways gives the same volume and the same surfaces: with the part as it was, or LeftBehind when it is not."""
    before = _volume(doc)
    if before is None:
        raise SwError("SolidWorks gives no volume for this part, so it cannot be told whether a feature is the same shape")
    solids = len(g.bodies(doc))

    def same(make: Way, removed: float) -> list[dict]:
        made = [make(), *([job.after()] if job.after else [])]
        off = (_volume(doc) or 0.0) - before
        if abs(off) > max(0.01, 1e-5 * removed, 1e-9 * before):
            raise SwError(f"as a feature it would change the volume by {off:.3f} mm3")
        if missing := _missing_after(doc, surfaces):
            raise SwError(f"{missing} of its {len(surfaces)} faces would not be where they were")
        if bad := next((str(m["rebuild"]) for m in made if "error" in str(m.get("rebuild", ""))), None):
            raise SwError(f"the feature has a rebuild error ({bad})")
        if len(g.bodies(doc)) != solids:
            raise SwError("the part would fall into another number of bodies")
        return made

    why = ""
    # A cut that is undone takes its sketch along, and with the faces gone it cannot be drawn again: then each way begins anew.
    for ways in [[w] for w in job.ways] if job.before else [[*job.ways, *job.last_resort]]:
        try:
            with _or_nothing(doc):
                if job.before:
                    job.before()
                removed = abs(delete_faces(away).get("volume_change_mm3") or 0.0)
                for make in ways:
                    try:
                        with _or_nothing(doc):
                            return same(make, removed)
                    except LeftBehind:
                        raise
                    except SwError as e:
                        why = str(e) if make in job.ways else why
                raise SwError(why)
        except LeftBehind:
            raise
        except SwError as e:
            why = str(e)
    raise SwError(why.rstrip("."))


def _not_undone(doc: Any, mark: tuple[str, int], volume: float | None, e: Exception) -> str:
    """What is other than it was before a replacement that failed with `e`; empty when nothing is."""
    try:
        there, now = _made_since(doc, mark), _volume(doc)
    except pywintypes.com_error:  # it still refuses; then it is known whether the undoing went through
        there, now = [e.left] if isinstance(e, LeftBehind) else [], None
    if there:
        return f"{', '.join(there)} {'is' if len(there) == 1 else 'are'} still in the tree"
    if None not in (now, volume) and abs(now - volume) > max(0.01, 1e-9 * volume):
        return f"its volume is {now:.6g} mm3 instead of {volume:.6g}"
    return ""


def _made_by(f: Face) -> str | None:
    """The feature with sizes of its own that made a face; None for an import, or a face that was edited directly."""
    feat = f.obj.GetFeature()
    feat = SW.cast(feat, "IFeature") if feat is not None else None
    # BaseBody is listed as an extrusion, but an imported body is called that too
    return feat.Name if feat is not None and (kind := feat.GetTypeName2()) in _DEFINITIONS and kind not in ("MoveFace", "BaseBody") else None


def _dimensions(f: Any) -> list[dict]:
    """The dimensions of a feature that change it. A cut or a hole that goes through, or to the next face, still lists a depth, and
    nothing follows that."""
    dims = [d for d in _dims_of(f) if not d.get("driven")]
    if f.GetTypeName2() == "HoleWzd" and (data := _hole_data(f)).EndCondition != SW.C.swEndCondBlind:
        deep = _hole_measure(data, ("Depth", *_HOLE_DEPTH))  # Depth: a hole whose size is in no table
        return [d for d in dims if "Depth" not in d["name"].partition("@")[0] or deep is None or abs(d["value"] - deep) > 1e-3]
    if _DEFINITIONS.get(f.GetTypeName2()) != "IExtrudeFeatureData2":
        return dims
    if SW.cast(f.GetDefinition(), "IExtrudeFeatureData2").GetEndCondition(True) == SW.C.swEndCondBlind:
        return dims
    return [d for d in dims if d["name"].rsplit("@", 1)[0] != f"D1@{f.Name}"]


@tool(WRITES)
def convert_to_features(
    faces: Annotated[list[str] | None, Field(min_length=1, description="One face of each hole, fillet or pocket to convert ('face@x,y,z'), e.g. from `faces` in recognize_features; not with what='all'.")] = None,
    what: Annotated[Literal["all", "holes", "fillets", "pockets"], Field(description="all: the whole part, by SolidWorks' FeatureWorks. The others: what the `faces` belong to, one kind in a call; in a part with several take them in this order.")] = "all",
    only_these: Annotated[bool, Field(description="Holes: only the given ones; default is all of the same size, direction and level, as one feature. Fillets: only the given faces; default is all that touch them with the same radius.")] = False,
    thread: Annotated[str | None, Field(description="Holes: make tapped holes of this thread, e.g. 'M6'. The bore must be its tap drill; the file does not say which holes are tapped.")] = None,
    break_references: Annotated[bool, Field(description="all: convert even when an open assembly or drawing uses the part. Its mates and dimensions on the part break, as every face is a new one.")] = False,
    max_faces: Annotated[int, Field(ge=1, description="all: refuse a part with more faces than this, as the time grows with the square of their number: about a minute for 190 faces, 10 for 600. SolidWorks does not answer meanwhile.")] = featureworks.MOST,
) -> dict:
    """Turn an imported part into real features of the same size, so that set_dimensions, edit_feature, configurations and hole
    callouts work on it: the whole part, or single holes, fillets and pockets.

    Whole part: convert_to_features() on a part that holds one imported solid and nothing else, also no cosmetic thread or DimXpert
    scheme. SolidWorks' FeatureWorks (Professional and Premium) puts extrusions, cuts, revolves, wizard holes, fillets and chamfers in
    the place of the import, and the sketches get dimensions; it takes about two seconds for each feature. Volume, outside size and
    every face are compared, and when the shape is another one, as with wing sections, the import is put back. An outline that is not
    quite straight or square stays as it is and gets no dimensions; `not_fully_defined` names those. Lofts and other free-form shapes
    are not recognised and stay under `left_as_import`. Sheet metal comes out as extrusions with fillets, tapped holes as plain ones.
    All faces are new: mates and drawing dimensions on them break, also in files that are not open (release_status(where_used=...)
    finds those). Colours, datums and tolerances are put on the new faces. An import that follows its file (STEP, IGES) loses that
    link. undo does not take a conversion back, so save before it.

    Single things: convert_to_features(faces=['face@-20,5,-21.7'], what='holes') and then set_dimensions with the names in
    `dimensions`. It works beside other features too. The faces are deleted and made again; what does not come out with the same
    volume (within 0.01 mm3 or 0.001 %) and the same surfaces is undone and listed in `skipped` with the reason. Taken are plain, counterbored and
    countersunk holes (through, flat or with a 118 degree point, edges broken at 45 degrees), fillets of one radius, and pockets with
    straight walls and one flat floor, with or without a fillet round it, or none. The outline of a pocket follows the edges of the
    import: only its depth gets a dimension, a window none; move_faces changes length and width. All else stays without features:
    `not_converted` counts what recognize_features still finds of the kind. Read `note` of a row, and `warning`: it says when a
    replacement failed and could not be undone."""
    if thread and what != "holes":
        raise SwError("thread goes with what='holes'.")
    if what == "all":
        if faces or only_these:
            raise SwError("what='all' converts the whole part and takes no faces. For single ones say what they belong to: what='holes', 'fillets' or 'pockets'.")
        return featureworks.convert(SW.active("part"), break_references, max_faces)
    if not faces:
        raise SwError(f"what='{what}' needs `faces`, one of each thing to convert; recognize_features gives those of holes and pockets. Without faces what='all' converts the whole part.")
    if break_references or max_faces != featureworks.MOST:
        raise SwError("break_references and max_faces go with what='all'.")
    doc = SW.active("part")
    picked = [g.resolve(doc, r) for r in faces]
    if stray := [r for r, x in zip(faces, picked) if x.kind != "face"]:
        raise SwError(f"{', '.join(stray)} is no face; recognize_features gives the faces of holes and pockets.")
    read, edges = tr._read(g.bodies(doc), None)
    found = tr.holes(read, edges)[0]
    in_holes = {i for h in found for i in h["own"]}
    pockets = tr.outlines(read, edges, in_holes)[0] if what == "pockets" else []
    ref = lambda i: "face@" + numbers(g.face_info(read[i].obj, 0)["point"])
    indices = [next((n for n, f in enumerate(read) if SW.app.IsSame(f.obj, x.obj) == 1), None) for x in picked]
    taken: set[int] = set()

    def job(i: int | None) -> _Job | str:
        """What is to be done for face i, or why it cannot be."""
        if i is None:
            return "it is on no visible solid body"
        if name := _made_by(read[i]):
            return f"it belongs to {name} already; use edit_feature or set_dimensions on that"
        if what == "holes":
            h = next((h for h in found if i in h["own"]), None)
            if h is None:
                return "it belongs to no round hole" + (" (a fillet or the corner of a pocket?)" if read[i].kind == "cylinder" else "")
            if why := _unfit_hole(h, thread):
                return why
            level = next(o["holes"] for o in tr.grouped(found) if any(o is h for o in o["holes"]))
            group = [o for o in level if not only_these or not set(indices).isdisjoint(o["own"])]
            group = [o for o in group if o is h or taken.isdisjoint(o["own"]) and not _made_by(read[o["face"]])]
            taken.update(*(o["own"] for o in group))
            return _hole_job(group, thread, h["through"] and any(_goes_on(doc, o) for o in group))
        if what == "fillets":
            if i in in_holes and read[i].kind == "torus" and _sharp_edge(i, read, edges):
                return ("it is the rounded edge or floor of a hole, which is no feature yet: take the rounding away with delete_faces, convert the hole "
                        "(what='holes'), then put it back with fillet")
            if i in in_holes or read[i].kind != "sphere" and _sharp_edge(i, read, edges) is None:
                return "it is no fillet: a face of one radius that runs smoothly into the faces on both sides"
            chain = {i} if only_these else {j for j in _fillet_chain(i, read, edges, in_holes) if not _made_by(read[j])}
            taken.update(chain)
            return "a round corner alone; give the fillets that meet there" if all(read[j].kind == "sphere" for j in chain) else _fillet_job(chain, read, edges)
        p = next((p for p in pockets if i in p["faces"]), None)
        if p is None:
            return "it belongs to no pocket; that is what has a closed outline in one flat face"
        taken.update(p["faces"])
        if there := {n for j in p["faces"] if (n := _made_by(read[j]))}:
            return f"{', '.join(sorted(there))} has made part of it already"
        return _unfit_pocket(p, in_holes) or _pocket_job(p, read, edges, ref)

    skipped: list[dict] = []
    jobs = []
    for name, i in zip(faces, indices):
        if i in taken:
            continue
        if isinstance(j := job(i), str):
            skipped.append({"face": name, "why": j})
        else:  # said as points and surfaces: the faces themselves are gone after the first replacement
            whole = {m for h in found if h["face"] in j.faces for m in h["own"]} if what == "holes" else j.faces
            jobs.append((name, j, [ref(m) for m in j.faces], [_surface_of(read[m].obj) for m in whole]))
    before = _volume(doc)
    done: list[dict] = []
    stayed = ""
    for n, (name, j, away, surfaces) in enumerate(jobs):
        mark = None
        try:
            mark, was = _tree_end(doc), _volume(doc)
            answers = _replace(doc, j, away, surfaces)
        except (SwError, pywintypes.com_error) as e:  # an error of SolidWorks itself must not hide what was converted before it
            if SW.session() is None:  # but when it is gone, so is that
                raise
            skipped.append({"face": name, "why": f"{j.what}: {_explain('convert_to_features', e)}"})
            if mark and (stayed := _not_undone(doc, mark, was, e)):
                skipped += [{"face": f, "why": f"{k.what}: not tried, as the part is not as it was"} for f, k, *_ in jobs[n + 1:]]
                break
            continue
        made = [f for m in answers for f in m.get("features") or [m["feature"]]]
        dims = [d for f in made for d in _dimensions(g.feature_by_name(doc, f))]
        row = {"was": j.what, "count": j.count, "features": made, "dimensions": {d["name"].rsplit("@", 1)[0]: tr._rounded(float(d["value"])) for d in dims}}
        if told := [t for t in (j.note, *(m.get("told") for m in answers)) if t]:
            row["note"] = " ".join(told)
        done.append(row)
    whys = " ".join(f"{s['face']}: {s['why'].rstrip('.')}." for s in skipped[:8])
    if stayed:
        stayed = (f"The part is not as it was: a replacement failed and could not be undone, {stayed}. Take that away with "
                  "feature_action(action='delete') or undo, and check the volume and list_features before anything else.")
    if not done:
        raise SwError(f"Nothing was converted. {stayed} {whys}" if stayed else f"Nothing was converted, the part is as it was. {whys}")
    now = _volume(doc)
    out: dict[str, Any] = {**({"warning": stayed} if stayed else {}), "converted": done, "volume_mm3": now}
    if now is not None and before is not None:
        out["volume_change_mm3"] = round(now - before, 3)
    if skipped:
        out["skipped"] = skipped
    if stayed:  # what is left of the kind says nothing now, and SolidWorks may still refuse to be asked
        return out
    if what == "fillets":
        out["note"] = "Any other fillets are as they were; recognize_features does not list them."
        return out
    read, edges = tr._read(g.bodies(doc), None)
    found = tr.holes(read, edges)[0]
    left = [h["face"] for h in found] if what == "holes" else [p["faces"][0] for p in tr.outlines(read, edges, {i for h in found for i in h["own"]})[0]]
    out["not_converted"] = {what: sum(_made_by(read[i]) is None for i in left)}
    return out
